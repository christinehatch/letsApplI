import sys
import os
import hashlib
import json
import re
import importlib.util
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from datetime import datetime
from fastapi.responses import Response, JSONResponse
from urllib.parse import urlparse
from pathlib import Path

# Ensure local project packages under ./src are importable in all environments.
sys.path.append(os.path.join(os.getcwd(), "src"))

from src.phase5.phase5_2.validator_schema import validate_schema

from src.phase5.phase5_2.determinism import compute_structural_hash
from src.phase5.phase5_2.interpreter import Phase52Interpreter
from src.phase5.phase5_2.types import InterpretationInput
from src.phase5.phase5_2.errors import (
    InterpretationNotAuthorizedError,
    InvalidInputSourceError,
    Phase52ValidationError,
)
from src.discovery.summary import summarize_since
from src.discovery.run_state import load_last_run

from ui.read_job import read_job_for_ui, get_fetcher
from src.phase5.phase5_1.types import ConsentPayload

import time
import sqlite3
from playwright.async_api import async_playwright, Browser, Playwright
from typing import Optional, Dict, Tuple, Any
import asyncio
_preview_inflight: dict[str, asyncio.Task] = {}
_preview_lock = asyncio.Lock()
_hydration_inflight: dict[str, asyncio.Task] = {}
_hydration_lock = asyncio.Lock()
_context = None
# Playwright singletons
_playwright: Optional[Playwright] = None
_browser: Optional[Browser] = None
_browser_init_error: Optional[str] = None

# Preview cache: url -> (timestamp, pdf_bytes)
_preview_cache: Dict[str, Tuple[float, bytes]] = {}
PREVIEW_TTL_SECONDS = 300  # 5 minutes

app = FastAPI()


def _load_allowed_origins() -> list[str]:
    raw = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


async def _ensure_browser_context() -> None:
    global _playwright, _browser, _context, _browser_init_error
    if _context is not None:
        return
    try:
        if _playwright is None:
            _playwright = await async_playwright().start()
        if _browser is None:
            _browser = await _playwright.chromium.launch()
        _context = await _browser.new_context()
        _browser_init_error = None
    except Exception as exc:
        _browser_init_error = str(exc)
        raise

@app.on_event("startup")
async def startup_event():
    global _playwright, _browser, _context
    from persistence.db import get_connection
    from persistence.db_init import initialize_database
    from persistence.migrate import migrate
    from state import DB_PATH

    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    migrate(DB_PATH)

    conn = get_connection(DB_PATH)
    try:
        initialize_database(conn)
        print("Database schema initialized")
    finally:
        conn.close()

    # Keep preview browser lazy-initialized on first /api/user-preview request.
    # Eager Playwright startup significantly increases cold-start latency.
    print("Preview browser initialization deferred until /api/user-preview is used.")


@app.on_event("shutdown")
async def shutdown_event():
    global _playwright, _browser, _context

    # Close pages/context first
    if _context:
        try:
            await _context.close()
        except Exception:
            pass
        _context = None

    # Close browser next
    if _browser:
        try:
            await _browser.close()
        except Exception:
            pass
        _browser = None

    # Stop playwright last
    if _playwright:
        try:
            await _playwright.stop()
        except Exception:
            pass
        _playwright = None

app.add_middleware(
    CORSMiddleware,
    allow_origins=_load_allowed_origins(),
    allow_origin_regex=os.getenv("ALLOW_ORIGIN_REGEX"),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Milestone 6: the user's profile (local only; see docs/PROFILE_PLAN.md).
from user_profile.api import router as profile_router  # noqa: E402

app.include_router(profile_router)


class HandoffPayload(BaseModel):
    job_id: str
    consent: dict


class JobStatePayload(BaseModel):
    job_id: str
    state: str


class ReadJobPayload(BaseModel):
    job_id: str


class ManualInterpretPayload(BaseModel):
    raw_content: str


class JobIgnorePayload(BaseModel):
    job_id: str

VALID_STATES = {
    "saved",
    "applied",
    "interview",
    "offer",
    "rejected",
    "archived",
}



ALLOWED_PREVIEW_HOSTS = {
    "boards.greenhouse.io",
    "jobs.lever.co",
    "www.figma.com",  # optional if you want it
    "careers.airbnb.com",   # 👈 add this

}

async def _render_pdf(url: str) -> bytes:
    if _context is None:
        await _ensure_browser_context()
    if _context is None:
        raise RuntimeError("Browser context not initialized")

    page = await _context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(800)
        print(f"[RENDER] real render for {url}")
        return await page.pdf(
            format="A4",
            print_background=True,
            margin={"top": "12mm", "bottom": "12mm", "left": "12mm", "right": "12mm"},
        )
    finally:
        await page.close()



def _prune_cache(now: float) -> None:
    expired = [k for k, (ts, _) in _preview_cache.items() if (now - ts) >= PREVIEW_TTL_SECONDS]
    for k in expired:
        _preview_cache.pop(k, None)


def _parse_levels(value: Optional[str]) -> Optional[list[str]]:
    from discovery.title_levels import LEVELS

    chosen = [v.strip().lower() for v in (value or "").split(",") if v.strip().lower() in LEVELS]
    return chosen or None


def _normalize_filter(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.lower() == "all":
        return None
    return normalized


def _normalize_signal_filters(value: Optional[str]) -> list[str]:
    if value is None:
        return []
    normalized = [part.strip().lower() for part in value.split(",")]
    out: list[str] = []
    for signal in normalized:
        if not signal or signal == "all":
            continue
        if signal not in out:
            out.append(signal)
    return out


def _normalize_role_and_experience(
    role: Optional[str], experience: Optional[str]
) -> tuple[Optional[str], Optional[str]]:
    normalized_role = _normalize_filter(role)
    normalized_experience = _normalize_filter(experience)
    if not normalized_role:
        return normalized_role, normalized_experience

    working_role = normalized_role
    junior_patterns = [
        r"\bnew\s+grad\b",
        r"\bentry\s+level\b",
        r"\bearly\s+career\b",
        r"\bjunior\b",
        r"\bentry\b",
        r"\bassociate\b",
    ]

    has_junior_intent = False
    for pattern in junior_patterns:
        if re.search(pattern, working_role, flags=re.IGNORECASE):
            has_junior_intent = True
            working_role = re.sub(pattern, " ", working_role, flags=re.IGNORECASE)

    normalized_role = _normalize_filter(" ".join(working_role.split()))
    if has_junior_intent and not normalized_experience:
        normalized_experience = "junior"

    return normalized_role, normalized_experience


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        # Support common UTC "Z" suffix.
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return dt
    except ValueError:
        return None


def _normalize_whitespace(text: str) -> str:
    return " ".join((text or "").split()).strip().lower()


def _is_cached_interpretation_stale(
    span_map: Optional[dict[str, str]],
    resolved_content: Optional[str],
) -> bool:
    if not span_map or not resolved_content:
        return False

    normalized_content = _normalize_whitespace(resolved_content)
    if not normalized_content:
        return False

    checked = 0
    matched = 0
    for value in span_map.values():
        if not isinstance(value, str):
            continue
        candidate = _normalize_whitespace(value)
        if len(candidate) < 24:
            continue
        checked += 1
        if candidate in normalized_content:
            matched += 1

    if checked == 0:
        return False
    return matched == 0


def _persist_hydration_if_present(
    db_path: str,
    job_db_id: int,
    raw_content: Optional[str],
    hydrator_version: str,
) -> None:
    from ui.blocked_page import looks_blocked

    if not raw_content or not raw_content.strip():
        return
    if looks_blocked(raw_content):
        return  # a bot-check page is not the posting

    from persistence.db import get_connection
    from persistence.repos.hydrations_repo import HydrationsRepo

    hydration_hash = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()
    hydrator_config_hash = hashlib.sha256(hydrator_version.encode("utf-8")).hexdigest()

    conn = get_connection(db_path)
    try:
        repo = HydrationsRepo(conn)
        repo.create_hydration(
            job_id=job_db_id,
            hydration_hash=hydration_hash,
            raw_content=raw_content,
            content_type="text/plain",
            hydrator_version=hydrator_version,
            hydrator_config_hash=hydrator_config_hash,
            created_at=datetime.utcnow().isoformat() + "Z",
        )
        conn.commit()
    finally:
        conn.close()


async def _read_job_for_ui_deduped(consent: ConsentPayload, job_url: str):
    """
    Deduplicate concurrent hydration fetches for the same canonical job_id.
    """
    async with _hydration_lock:
        task = _hydration_inflight.get(consent.job_id)
        if task is None:
            fetcher = get_fetcher(consent.job_id, job_url)
            task = asyncio.create_task(read_job_for_ui(consent, fetcher))
            _hydration_inflight[consent.job_id] = task

    try:
        return await task
    finally:
        async with _hydration_lock:
            if _hydration_inflight.get(consent.job_id) is task:
                _hydration_inflight.pop(consent.job_id, None)


def classify_discovery_jobs(jobs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """
    Deterministically group discovery jobs for future UI consumption.

    Rules:
    - new_today_high:
      within last 24h and has >=1 strong signal.
    - new_today_low:
      within last 24h and has no strong signal.
    - skipped:
      older than 48h OR user state is ignored/archived.
    """
    now = datetime.now().astimezone()
    strong_signals = {
        "ai",
        "machine_learning",
        "product",
        "backend",
        "frontend",
        "platform",
    }

    grouped: dict[str, list[dict[str, Any]]] = {
        "new_today_high": [],
        "new_today_low": [],
        "skipped": [],
    }

    for job in jobs:
        first_seen_raw = job.get("first_seen_at")
        first_seen = _parse_iso_datetime(first_seen_raw)
        state = str(job.get("state") or "").strip().lower()
        job_signals = {
            str(signal).strip().lower()
            for signal in (job.get("signals") or [])
            if str(signal).strip()
        }

        has_strong_signal = len(job_signals.intersection(strong_signals)) > 0
        age_hours: Optional[float] = None
        if first_seen:
            age_hours = (now - first_seen).total_seconds() / 3600.0

        is_skipped = state in {"ignored", "archived"} or (
            age_hours is not None and age_hours > 48.0
        )
        if is_skipped:
            grouped["skipped"].append(job)
            continue

        is_new_today = age_hours is not None and age_hours <= 24.0
        if is_new_today and has_strong_signal:
            grouped["new_today_high"].append(job)
            continue
        if is_new_today:
            grouped["new_today_low"].append(job)

    return grouped


@app.get("/api/discovery-feed")
async def discovery_feed(
    page: int = Query(1, ge=1, description="1-based page number"),
    page_size: int = Query(50, ge=1, le=500, description="Page size"),
    location: Optional[str] = Query(None, description="Optional location substring"),
    role: Optional[str] = Query(None, description="Optional title keyword"),
    experience: Optional[str] = Query(
        None, description="Optional experience filter: junior | mid | senior"
    ),
    company: Optional[str] = Query(None, description="Optional company substring"),
    ai_filter: Optional[str] = Query(None, description="Optional AI filter: ai_only"),
    signal: Optional[str] = Query(None, description="Optional title-signal bucket"),
    signals: Optional[str] = Query(None, description="Optional comma-separated title-signal buckets"),
    levels: Optional[str] = Query(None, description="Comma-separated levels to keep, e.g. intern,entry"),
):
    from analysis.ai_relevance import score_ai_relevance
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        repo = JobsRepo(conn)
        selected_signals = _normalize_signal_filters(signals)
        normalized_signal = _normalize_filter(signal)
        normalized_role, normalized_experience = _normalize_role_and_experience(
            role, experience
        )
        # Synonyms are applied inside the repo as alternatives, not extra words.
        jobs, total_jobs = repo.list_discovery_feed_jobs(
            page=page,
            page_size=page_size,
            location=_normalize_filter(location),
            role=normalized_role,
            experience=normalized_experience,
            company=_normalize_filter(company),
            ai_filter=_normalize_filter(ai_filter),
            signal=normalized_signal,
            signals=selected_signals or None,
            levels=_parse_levels(levels),
        )

        # "Matches: ..." from the user's profile, when there is one (no AI).
        from user_profile.match import is_empty, load_profile, reasons

        profile = load_profile(conn)
        if not is_empty(profile):
            for job in jobs:
                job["why"] = reasons(
                    {"title": job.get("title"), "company": job.get("company"), "locations": [job.get("location") or ""]},
                    profile,
                )

        job_ids = [job.get("job_id") for job in jobs if job.get("job_id")]
        interpretation_map: dict[str, dict] = {}
        if job_ids:
            placeholders = ",".join(["?"] * len(job_ids))
            rows = conn.execute(
                f"""
                SELECT job_id, interpretation_json
                FROM job_interpretations
                WHERE job_id IN ({placeholders})
                """,
                tuple(job_ids),
            ).fetchall()

            for row in rows:
                interpretation_json = row["interpretation_json"]
                if not interpretation_json:
                    continue
                try:
                    interpretation_map[row["job_id"]] = json.loads(interpretation_json)
                except json.JSONDecodeError:
                    continue

        for job in jobs:
            interpretation = interpretation_map.get(job.get("job_id", ""))
            if interpretation:
                ai_score = score_ai_relevance(interpretation)
                job["ai_relevance_score"] = ai_score["ai_relevance_score"]
                job["ai_relevance_level"] = ai_score["ai_relevance_level"]
            else:
                job["ai_relevance_score"] = None
                job["ai_relevance_level"] = None

        return {
            "page": page,
            "page_size": page_size,
            "total_jobs": total_jobs,
            "jobs": jobs,
        }
    finally:
        conn.close()


@app.get("/api/new-jobs-count")
async def new_jobs_count():
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from src.state import DB_PATH
    from src.user_session import get_last_seen, update_last_seen

    last_seen_at = get_last_seen()
    new_jobs = 0

    conn = get_connection(DB_PATH)
    try:
        repo = JobsRepo(conn)
        if last_seen_at:
            new_jobs = repo.count_jobs_since(last_seen_at)
    finally:
        conn.close()

    update_last_seen()
    return {"new_jobs": new_jobs}


@app.get("/api/resume-signals")
async def get_resume_signals():
    module_path = Path(__file__).resolve().parent / "src" / "state" / "resume_signals.py"
    if not module_path.exists():
        return {"signals": []}

    try:
        spec = importlib.util.spec_from_file_location("resume_signals_module", module_path)
        if spec is None or spec.loader is None:
            return {"signals": []}
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        load_fn = getattr(module, "load_resume_signals", None)
        if not callable(load_fn):
            return {"signals": []}
        return {"signals": load_fn()}
    except Exception:
        return {"signals": []}


@app.get("/api/market-alignment")
async def get_market_alignment(
    location: Optional[str] = Query(None),
    role: Optional[str] = Query(None, description="Keyword search, same as the feed"),
    company: Optional[str] = Query(None),
    experience: Optional[str] = Query(None),
    ai_filter: Optional[str] = Query(None),
    levels: Optional[str] = Query(None),
):
    """Counts per area for the roles that match the current filters."""
    from analysis.market_alignment import compute_market_alignment
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from state import DB_PATH

    # Load resume signals safely (same fallback semantics as /api/resume-signals).
    module_path = Path(__file__).resolve().parent / "src" / "state" / "resume_signals.py"
    resume_signals: list[str] = []
    if module_path.exists():
        try:
            spec = importlib.util.spec_from_file_location("resume_signals_module", module_path)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                load_fn = getattr(module, "load_resume_signals", None)
                if callable(load_fn):
                    resume_signals = load_fn()
        except Exception:
            resume_signals = []

    if not resume_signals:
        return {"alignment": {}}

    normalized_role, normalized_experience = _normalize_role_and_experience(role, experience)

    conn = get_connection(DB_PATH)
    try:
        repo = JobsRepo(conn)
        page = 1
        page_size = 500
        all_jobs: list[dict[str, Any]] = []

        while True:
            jobs, total_jobs = repo.list_discovery_feed_jobs(
                page=page,
                page_size=page_size,
                location=_normalize_filter(location),
                role=normalized_role,
                experience=normalized_experience,
                company=_normalize_filter(company),
                ai_filter=_normalize_filter(ai_filter),
                levels=_parse_levels(levels),
            )
            all_jobs.extend(jobs)
            if len(all_jobs) >= total_jobs or not jobs:
                break
            page += 1
    finally:
        conn.close()

    alignment = compute_market_alignment(all_jobs, resume_signals)
    return {"alignment": alignment}


@app.get("/api/discovery-summary")
async def discovery_summary(
    location: str = Query("bay_area", description="Location filter: bay_area | all")
):
    try:
        since = load_last_run()

        text = summarize_since(
            since_iso=since,
            location_mode=location,
        )

        return {
            "summary": text
        }

    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/saved-jobs")
async def saved_jobs():
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        jobs_repo = JobsRepo(conn)
        jobs = jobs_repo.list_saved_jobs()
    finally:
        conn.close()

    return {"jobs": jobs}


@app.get("/api/hydrated-job")
async def get_hydrated_job(
    job_id: str = Query(..., description="Canonical job id"),
):
    from persistence.db import get_connection
    from state import DB_PATH

    conn = get_connection(DB_PATH)

    try:
        job_row = conn.execute(
            """
            SELECT id, raw_provider_payload_json, url
            FROM jobs
            WHERE provider_job_key = ?
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()

        if job_row and job_row["raw_provider_payload_json"]:
            try:
                payload = json.loads(job_row["raw_provider_payload_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = None

            if isinstance(payload, dict):
                description_text = payload.get("description_text")
                if isinstance(description_text, str) and description_text.strip():
                    return {
                        "job_id": job_id,
                        "content": description_text,
                        "content_source": "discovery",
                    }

                description_html = payload.get("description_html")
                if isinstance(description_html, str) and description_html.strip():
                    return {
                        "job_id": job_id,
                        "content": description_html,
                        "content_source": "discovery",
                    }

        row = conn.execute(
            """
            SELECT h.raw_content
            FROM hydrations h
            JOIN jobs j
              ON j.id = h.job_id
            WHERE j.provider_job_key = ?
            ORDER BY h.created_at DESC
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()

        if not row:
            return {
                "job_id": job_id,
                "content": None,
                "content_source": None,
            }

        return {
            "job_id": job_id,
            "content": row["raw_content"],
            "content_source": "hydration",
        }

    finally:
        conn.close()


@app.get("/api/job-interpretation")
async def job_interpretation(
    job_id: str = Query(..., description="Canonical job id"),
):
    from analysis.ai_relevance import score_ai_relevance
    from persistence.db import get_connection
    from persistence.repos.job_interpretation_repo import JobInterpretationRepo
    from phase5.phase5_2.span_indexer import build_spans
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        repo = JobInterpretationRepo(conn)
        record = repo.get_interpretation_record(job_id)
        interpretation = record["interpretation"] if record else None
        span_map = record["span_map"] if record else {}

        job_row = conn.execute(
            """
            SELECT raw_provider_payload_json
            FROM jobs
            WHERE provider_job_key = ?
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()

        hydration_row = conn.execute(
            """
            SELECT h.raw_content
            FROM hydrations h
            JOIN jobs j
              ON j.id = h.job_id
            WHERE j.provider_job_key = ?
            ORDER BY h.created_at DESC
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()

        resolved_content: str | None = None
        blocked_read = False
        if job_row and job_row["raw_provider_payload_json"]:
            try:
                provider_payload = json.loads(job_row["raw_provider_payload_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                provider_payload = None

            if isinstance(provider_payload, dict):
                description_html = provider_payload.get("description_html")
                description_text = provider_payload.get("description_text")

                if isinstance(description_html, str) and description_html.strip():
                    resolved_content = description_html
                elif isinstance(description_text, str) and description_text.strip():
                    resolved_content = description_text

        from ui.blocked_page import looks_blocked

        if resolved_content is None and hydration_row and hydration_row["raw_content"]:
            if not looks_blocked(hydration_row["raw_content"]):
                resolved_content = hydration_row["raw_content"]

        if resolved_content is None and job_row and job_row["url"]:
            consent = ConsentPayload(
                job_id=job_id,
                scope="hydrate",
                granted_at=datetime.utcnow(),
            )
            fetcher = get_fetcher(job_id, job_row["url"])
            read_result = await read_job_for_ui(consent, fetcher)
            if read_result.content and looks_blocked(read_result.content):
                blocked_read = True
            elif read_result.content:
                resolved_content = read_result.content
                _persist_hydration_if_present(
                    DB_PATH,
                    int(job_row["id"]),
                    read_result.content,
                    "phase5.1-interpret-fallback",
                )

        # Only a real, different posting makes a saved summary stale.
        if interpretation is not None and resolved_content and _is_cached_interpretation_stale(
            span_map, resolved_content
        ):
            repo.delete_interpretation(job_id)
            interpretation = None
            span_map = {}

        if interpretation is not None:
            if not span_map and resolved_content:
                span_map = {
                    span["span_id"]: span["text"]
                    for span in build_spans(resolved_content)
                }
            ai_score = score_ai_relevance(interpretation)
            result = {
                "job_id": job_id,
                "interpretation": interpretation,
                "span_map": span_map,
                "ai_relevance": ai_score,
            }
            print("===== INTERPRETATION SENT TO UI =====")
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return result

        if not resolved_content and blocked_read:
            raise HTTPException(
                status_code=409,
                detail="The job site showed a bot check instead of the posting. Paste the description to summarize it.",
            )

        if not resolved_content:
            result = {
                "job_id": job_id,
                "interpretation": None,
                "span_map": {},
                "ai_relevance": score_ai_relevance({}),
            }
            print("===== INTERPRETATION SENT TO UI =====")
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return result

        job_text = resolved_content

        interpreter = Phase52Interpreter()
        interpretation_input = InterpretationInput(
            job_id=job_id,
            raw_content=job_text,
            read_at=datetime.utcnow(),
        )
        interpreter.set_input(interpretation_input)
        try:
            interpretation = interpreter.interpret()
        except Phase52ValidationError as e:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "validation_failed",
                    "reason": str(e),
                },
            )
        span_map = interpreter.get_last_span_map()

        repo.save_interpretation(
            job_id,
            interpretation,
            "phase52-placeholder",
            span_map=span_map,
        )
    finally:
        conn.close()

    result = {
        "job_id": job_id,
        "interpretation": interpretation,
        "span_map": span_map,
        "ai_relevance": score_ai_relevance(interpretation),
    }
    print("===== INTERPRETATION SENT TO UI =====")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return result

@app.delete("/api/job-interpretation")
async def clear_job_interpretation(
    job_id: str = Query(..., description="Canonical job id"),
):
    from persistence.db import get_connection
    from persistence.repos.job_interpretation_repo import JobInterpretationRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        repo = JobInterpretationRepo(conn)
        repo.delete_interpretation(job_id)
    finally:
        conn.close()

    return {"success": True, "job_id": job_id}


@app.get("/api/applyai-envelope")
async def applyai_envelope(
    job_id: str = Query(..., description="Canonical job id"),
):
    """
    Build the applyAI handoff envelope (docs/APPLYAI_HANDOFF_CONTRACT.md §3)
    from the stored, validated interpretation. Read-only: no LLM, no network,
    no writes, and a stale interpretation is reported, not deleted.
    The UI adds handoff_id when the user confirms.
    """
    from handoff.applyai_envelope import EnvelopeBuildError, build_applyai_envelope
    from persistence.db import get_connection
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        record = conn.execute(
            """
            SELECT interpretation_json, span_map_json, created_at
            FROM job_interpretations
            WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        job_row = conn.execute(
            """
            SELECT company, title, url, raw_provider_payload_json
            FROM jobs
            WHERE provider_job_key = ?
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        hydration_row = conn.execute(
            """
            SELECT h.raw_content
            FROM hydrations h
            JOIN jobs j ON j.id = h.job_id
            WHERE j.provider_job_key = ?
            ORDER BY h.created_at DESC
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
    finally:
        conn.close()

    if not record or not record["interpretation_json"]:
        raise HTTPException(status_code=404, detail="This job has no saved interpretation.")
    if not job_row:
        raise HTTPException(status_code=404, detail="Job not found.")

    interpretation = json.loads(record["interpretation_json"])
    span_map = json.loads(record["span_map_json"]) if record["span_map_json"] else {}

    # Staleness, using only content already stored locally (never fetched).
    local_content: Optional[str] = None
    if job_row["raw_provider_payload_json"]:
        try:
            provider_payload = json.loads(job_row["raw_provider_payload_json"])
        except (TypeError, ValueError):
            provider_payload = None
        if isinstance(provider_payload, dict):
            for key in ("description_html", "description_text"):
                value = provider_payload.get(key)
                if isinstance(value, str) and value.strip():
                    local_content = value
                    break
    if local_content is None and hydration_row and hydration_row["raw_content"]:
        local_content = hydration_row["raw_content"]

    if _is_cached_interpretation_stale(span_map, local_content):
        raise HTTPException(
            status_code=409,
            detail="This interpretation no longer matches the posting. Re-run it before sending.",
        )

    try:
        envelope = build_applyai_envelope(
            job_id=job_id,
            company=job_row["company"],
            title=job_row["title"],
            job_url=job_row["url"],
            interpretation=interpretation,
            span_map=span_map,
            interpreted_at=record["created_at"],
        )
    except EnvelopeBuildError as e:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Can't prepare this role for applyAI ({e}). "
                "Revoking and re-running the analysis usually fixes this."
            ),
        )

    return {"job_id": job_id, "envelope": envelope}


# ============================================================
# Saved searches and Today
# ============================================================
# Deterministic, user-driven: the user defines the searches, every role
# leaves Today only by an explicit decision, and discovery runs only when
# the user presses "Check for new roles".

class SavedSearchPayload(BaseModel):
    role: Optional[str] = None
    location: Optional[str] = None
    company: Optional[str] = None
    name: Optional[str] = None
    include_existing: bool = False


class TodayDecisionPayload(BaseModel):
    job_ids: list[str]
    decision: str


TODAY_DECISIONS = {"saved", "ignored", "later"}
_discovery_refresh_lock = asyncio.Lock()


@app.get("/api/saved-searches")
async def list_saved_searches():
    from discovery.today import summarize_search
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from persistence.repos.saved_searches_repo import SavedSearchesRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        from user_profile.match import is_empty, load_profile

        repo = JobsRepo(conn)
        searches = SavedSearchesRepo(conn).list()
        profile = load_profile(conn)
        profile = None if is_empty(profile) else profile
        return {"searches": [summarize_search(repo, s, profile) for s in searches]}
    finally:
        conn.close()


@app.post("/api/saved-searches")
async def create_saved_search(payload: SavedSearchPayload):
    from discovery.today import summarize_search
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from persistence.repos.saved_searches_repo import SavedSearchesRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        try:
            search = SavedSearchesRepo(conn).create(
                role=payload.role,
                location=payload.location,
                company=payload.company,
                name=payload.name,
                include_existing=payload.include_existing,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        from user_profile.match import is_empty, load_profile

        profile = load_profile(conn)
        return {"search": summarize_search(JobsRepo(conn), search, None if is_empty(profile) else profile)}
    finally:
        conn.close()


@app.put("/api/saved-searches/{search_id}")
async def update_saved_search(search_id: int, payload: SavedSearchPayload):
    from discovery.today import summarize_search
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from persistence.repos.saved_searches_repo import SavedSearchesRepo
    from state import DB_PATH
    from user_profile.match import is_empty, load_profile

    conn = get_connection(DB_PATH)
    try:
        try:
            search = SavedSearchesRepo(conn).update(
                search_id,
                role=payload.role,
                location=payload.location,
                company=payload.company,
                name=payload.name,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if search is None:
            raise HTTPException(status_code=404, detail="Saved search not found.")
        profile = load_profile(conn)
        return {"search": summarize_search(JobsRepo(conn), search, None if is_empty(profile) else profile)}
    finally:
        conn.close()


@app.delete("/api/saved-searches/{search_id}")
async def delete_saved_search(search_id: int):
    from persistence.db import get_connection
    from persistence.repos.saved_searches_repo import SavedSearchesRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        if not SavedSearchesRepo(conn).delete(search_id):
            raise HTTPException(status_code=404, detail="Saved search not found.")
        return {"deleted": search_id}
    finally:
        conn.close()


@app.get("/api/today")
async def today(limit: int = Query(15, ge=1, le=50)):
    from discovery.today import build_today
    from persistence.db import get_connection
    from persistence.repos.jobs_repo import JobsRepo
    from persistence.repos.saved_searches_repo import SavedSearchesRepo
    from state import DB_PATH

    from user_profile.match import is_empty, load_profile

    conn = get_connection(DB_PATH)
    try:
        searches = SavedSearchesRepo(conn).list()
        profile = load_profile(conn)
        return build_today(
            JobsRepo(conn), searches, limit=limit, profile=None if is_empty(profile) else profile
        )
    finally:
        conn.close()


@app.post("/api/today/decide")
async def today_decide(payload: TodayDecisionPayload):
    from persistence.db import get_connection
    from persistence.repos.job_user_state_repo import JobUserStateRepo
    from state import DB_PATH

    decision = (payload.decision or "").strip().lower()
    if decision not in TODAY_DECISIONS:
        raise HTTPException(status_code=400, detail="Decision must be saved, ignored, or later.")
    job_ids = [j for j in dict.fromkeys(payload.job_ids) if isinstance(j, str) and j.strip()]
    if not job_ids:
        raise HTTPException(status_code=400, detail="No jobs given.")

    conn = get_connection(DB_PATH)
    try:
        repo = JobUserStateRepo(conn)
        for job_id in job_ids:
            repo.set_state(job_id, decision)
        conn.commit()
        return {"decision": decision, "job_ids": job_ids}
    finally:
        conn.close()


@app.post("/api/discovery/refresh")
async def discovery_refresh():
    """User-initiated: poll the company job boards once and report what's new."""
    from discovery.loop import poll_all
    from state import DB_PATH

    if _discovery_refresh_lock.locked():
        raise HTTPException(status_code=409, detail="Already checking for new roles.")

    async with _discovery_refresh_lock:
        def count_jobs() -> int:
            conn = sqlite3.connect(DB_PATH)
            try:
                return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            finally:
                conn.close()

        before = count_jobs()
        started = time.time()
        await asyncio.to_thread(poll_all, DB_PATH)
        after = count_jobs()

    return {
        "new_roles": max(0, after - before),
        "elapsed_seconds": round(time.time() - started, 1),
        "checked_at": datetime.utcnow().isoformat() + "Z",
    }


@app.post("/api/job-state")
async def set_job_state(payload: JobStatePayload):
    from persistence.db import get_connection
    from persistence.repos.job_user_state_repo import JobUserStateRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        if payload.state not in VALID_STATES:
            raise HTTPException(status_code=400, detail="Invalid job state")
        repo = JobUserStateRepo(conn)
        repo.set_state(payload.job_id, payload.state)
        conn.commit()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    finally:
        conn.close()

    return {"success": True}


@app.delete("/api/job-state")
async def clear_job_state(job_id: str = Query(..., description="Job id to clear user state")):
    from persistence.db import get_connection
    from persistence.repos.job_user_state_repo import JobUserStateRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        repo = JobUserStateRepo(conn)
        repo.clear_state(job_id)
        conn.commit()
    finally:
        conn.close()

    return {"success": True}


@app.post("/api/job-ignore")
async def ignore_job(payload: JobIgnorePayload):
    from persistence.db import get_connection
    from persistence.repos.job_user_state_repo import JobUserStateRepo
    from state import DB_PATH

    conn = get_connection(DB_PATH)
    try:
        repo = JobUserStateRepo(conn)
        repo.set_state(payload.job_id, "ignored")
        conn.commit()
    finally:
        conn.close()

    return {"status": "ignored"}

@app.get("/api/user-preview")
async def user_preview(url: str = Query(..., description="Job listing URL")):
    # --- Validate URL ---
    print(f"[REQ] url param = {repr(url)}")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Invalid URL scheme.")
    if parsed.netloc not in ALLOWED_PREVIEW_HOSTS:
        raise HTTPException(status_code=400, detail=f"Host not allowed: {parsed.netloc}")

    if _context is None:
        try:
            await _ensure_browser_context()
        except Exception:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Preview browser is unavailable on this instance."
                    + (f" Last error: {_browser_init_error}" if _browser_init_error else "")
                ),
            )

    # --- Server-side cache (fast path) ---
    now = time.time()
    _prune_cache(now)
    cached = _preview_cache.get(url)
    if cached and (now - cached[0]) < PREVIEW_TTL_SECONDS:
        print(f"[PREVIEW] {url} (cached=True)")
        return Response(
            content=cached[1],
            media_type="application/pdf",
            headers={
                "Cache-Control": "private, max-age=300",
                "Content-Disposition": 'inline; filename="job-preview.pdf"',
                "X-Content-Type-Options": "nosniff",
                "X-Preview-Cache": "HIT",
            },
        )

    # --- Inflight dedupe (prevent stampede) ---
    async with _preview_lock:
        task = _preview_inflight.get(url)
        if task is None:
            print(f"[PREVIEW] {url} (cached=False, starting render)")
            task = asyncio.create_task(_render_pdf(url))
            _preview_inflight[url] = task
        else:
            print(f"[PREVIEW] {url} (waiting on inflight render)")

    try:
        pdf_bytes = await task
    finally:
        # Clear inflight task (only if still the same one)
        async with _preview_lock:
            if _preview_inflight.get(url) is task:
                _preview_inflight.pop(url, None)

    # Store in server-side cache
    _preview_cache[url] = (time.time(), pdf_bytes)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": 'inline; filename="job-preview.pdf"',
            "X-Content-Type-Options": "nosniff",
            "X-Preview-Cache": "MISS",
        },
    )


@app.post("/api/hydrate-job")
async def handle_hydrate_job(payload: HandoffPayload):
    try:
        consent = ConsentPayload(
            job_id=payload.job_id,
            scope=payload.consent["scope"],
            granted_at=datetime.fromisoformat(
                payload.consent["granted_at"].replace("Z", "+00:00")
            ),
        )

        # 🔒 Explicit single-scope enforcement
        if consent.scope != "hydrate":
            raise HTTPException(
                status_code=400,
                detail="This endpoint only accepts 'hydrate' scope."
            )

        # 🔒 Canonical job_id enforcement
        parts = payload.job_id.split(":")

        if len(parts) != 3:
            raise HTTPException(
                status_code=400,
                detail="Invalid job_id format. Expected 'provider:company:external_id'."
            )

        provider, company, external_id = parts

        if not provider or not company or not external_id:
            raise HTTPException(
                status_code=400,
                detail="Invalid job_id components."
            )

        from persistence.db import get_connection
        from state import DB_PATH

        # Lookup job URL from DB
        conn = get_connection(DB_PATH)
        row = conn.execute(
            "SELECT id, url FROM jobs WHERE provider_job_key = ?",
            (consent.job_id,)
        ).fetchone()
        if not row:
            conn.close()
            raise HTTPException(status_code=404, detail="Job not found.")

        job_db_id = int(row[0])
        job_url = row[1]

        # Fast path: return latest persisted hydration if available.
        hydrated_row = conn.execute(
            """
            SELECT raw_content
            FROM hydrations
            WHERE job_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (job_db_id,),
        ).fetchone()
        conn.close()

        if hydrated_row and hydrated_row[0]:
            return {
                "job_id": consent.job_id,
                "content": hydrated_row[0],
                "availability": "available",
                "content_source": "cache",
            }

        read_result = await _read_job_for_ui_deduped(consent, job_url)
        _persist_hydration_if_present(
            DB_PATH,
            job_db_id,
            read_result.content,
            "phase5.1-hydrate-job",
        )

        raw_availability = read_result.source.availability
        if raw_availability not in {"available", "unavailable"}:
            print(f"[WARN] Unexpected availability value: {raw_availability}")

        if raw_availability == "available":
            availability = "available"
        else:
            # Covers None, "", unexpected values, and explicit "unavailable"
            availability = "unavailable"

        return {
            "job_id": read_result.job_id,
            "content": read_result.content,
            "availability": availability,
        }

    except HTTPException:
        raise
    except Exception as e:
        print(f"Bridge Error: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/read-job")
async def read_job(payload: ReadJobPayload):
    from persistence.db import get_connection
    from persistence.repos.hydrations_repo import HydrationsRepo
    from state import DB_PATH

    job_id = payload.job_id
    if not job_id:
        raise HTTPException(status_code=400, detail="Missing job_id")

    conn = get_connection(DB_PATH)
    try:
        row = conn.execute(
            """
            SELECT h.raw_content
            FROM hydrations h
            JOIN jobs j
              ON j.id = h.job_id
            WHERE j.provider_job_key = ?
            ORDER BY h.created_at DESC
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()

        if row:
            return {"content": row["raw_content"]}

        job = conn.execute(
            "SELECT id, url FROM jobs WHERE provider_job_key = ?",
            (job_id,),
        ).fetchone()
    finally:
        conn.close()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")

    consent = ConsentPayload(
        job_id=job_id,
        scope="hydrate",
        granted_at=datetime.utcnow(),
    )

    fetcher = get_fetcher(job_id, job["url"])
    read_result = await read_job_for_ui(consent, fetcher)

    if read_result.content:
        hydration_hash = hashlib.sha256(
            read_result.content.encode("utf-8")
        ).hexdigest()
        hydrator_config_hash = hashlib.sha256(
            b"phase5.1:read-job"
        ).hexdigest()

        conn = get_connection(DB_PATH)
        try:
            repo = HydrationsRepo(conn)
            repo.create_hydration(
                job_id=job["id"],
                hydration_hash=hydration_hash,
                raw_content=read_result.content,
                content_type="text/plain",
                hydrator_version="phase5.1-read-job",
                hydrator_config_hash=hydrator_config_hash,
                created_at=datetime.utcnow().isoformat() + "Z",
            )
            conn.commit()
        finally:
            conn.close()

    return {"content": read_result.content}



@app.post("/api/interpret-job")
async def handle_interpret_job(payload: HandoffPayload):

    try:
        scope = payload.consent.get("scope")

        if scope != "interpret_job_posting":
            raise HTTPException(
                status_code=400,
                detail="This endpoint only accepts 'interpret_job_posting' scope."
            )

        job_id = payload.job_id

        if not job_id:
            raise HTTPException(status_code=400, detail="Missing job_id")

        from phase5.phase5_1.types import ConsentPayload
        from persistence.db import get_connection
        from persistence.repos.job_interpretation_repo import JobInterpretationRepo
        from state import DB_PATH

        consent = ConsentPayload(
            job_id=job_id,
            scope="hydrate",
            granted_at=datetime.utcnow()
        )

        # Lookup job + latest persisted hydration first (fast path).
        conn = get_connection(DB_PATH)
        row = conn.execute(
            """
            SELECT
              j.id AS job_db_id,
              j.url AS url,
              h.raw_content AS raw_content
            FROM jobs j
            LEFT JOIN hydrations h
              ON h.job_id = j.id
            WHERE j.provider_job_key = ?
            ORDER BY h.created_at DESC
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail="Job not found.")

        job_db_id = int(row["job_db_id"] if "job_db_id" in row.keys() else row[0])
        job_url = row["url"] if "url" in row.keys() else row[1]
        cached_raw_content = (
            row["raw_content"] if "raw_content" in row.keys() else (row[2] if len(row) > 2 else None)
        )

        from ui.blocked_page import looks_blocked

        if isinstance(cached_raw_content, str) and cached_raw_content.strip() and not looks_blocked(cached_raw_content):
            content = cached_raw_content
            read_at = datetime.utcnow()
        else:
            read_result = await _read_job_for_ui_deduped(consent, job_url)
            content = read_result.content
            read_at = read_result.read_at
            _persist_hydration_if_present(
                DB_PATH,
                job_db_id,
                content,
                "phase5.1-interpret-job",
            )

        print("---- INTERPRET DEBUG ----")
        print("Content length:", len(content) if content else 0)
        print("--------------------------")

        if content and looks_blocked(content):
            # The site served a bot check, not the posting. Never summarize it,
            # and never let it replace a good saved summary.
            conn = get_connection(DB_PATH)
            try:
                saved = JobInterpretationRepo(conn).get_interpretation_record(job_id)
            finally:
                conn.close()
            if saved and saved["interpretation"]:
                return {
                    "job_id": job_id,
                    "interpretation": saved["interpretation"],
                    "span_map": saved["span_map"] or {},
                    "reused": True,
                }
            raise HTTPException(
                status_code=409,
                detail="The job site showed a bot check instead of the posting. Paste the description to summarize it.",
            )

        if not content:
            raise HTTPException(
                status_code=400,
                detail="Hydrated content missing"
            )

        # Reuse a saved interpretation when it still matches the posting.
        # The LLM only runs when there is none, or the saved one is stale.
        # (Revoking consent deletes the saved interpretation, which is how a
        # user asks for a fresh run.)
        conn = get_connection(DB_PATH)
        try:
            saved = JobInterpretationRepo(conn).get_interpretation_record(job_id)
        finally:
            conn.close()

        if saved and saved["interpretation"] and not _is_cached_interpretation_stale(
            saved["span_map"], content
        ):
            from phase5.phase5_2.span_indexer import build_spans

            span_map = saved["span_map"] or {
                span["span_id"]: span["text"] for span in build_spans(content)
            }
            return {
                "job_id": job_id,
                "interpretation": saved["interpretation"],
                "span_map": span_map,
                "reused": True,
            }

        interpretation_input = InterpretationInput(
            job_id=job_id,
            raw_content=content,
            read_at=read_at,
        )

        interpreter = Phase52Interpreter()
        interpreter.set_input(interpretation_input)

        result = interpreter.interpret()
        span_map = interpreter.get_last_span_map()

        conn = get_connection(DB_PATH)
        try:
            repo = JobInterpretationRepo(conn)
            repo.save_interpretation(
                job_id,
                result,
                "phase52-placeholder",
                span_map=span_map,
            )
        finally:
            conn.close()

        return {
            "job_id": job_id,
            "interpretation": result,
            "span_map": span_map,
            "reused": False,
        }

    except InterpretationNotAuthorizedError as e:
        raise HTTPException(status_code=403, detail=str(e))

    except InvalidInputSourceError as e:
        raise HTTPException(status_code=400, detail=str(e))

    except Phase52ValidationError as e:
        from persistence.db import get_connection
        from persistence.repos.interpretation_attempts_repo import InterpretationAttemptsRepo
        from state import DB_PATH

        conn = get_connection(DB_PATH)
        try:
            repo = InterpretationAttemptsRepo(conn)
            repo.create_attempt(
                job_id=payload.job_id,
                raw_llm_output=e.raw_excerpt,
                validation_error=f"{e.reason_code}: {e.violation_detail}",
                timestamp=datetime.utcnow().isoformat() + "Z",
            )
            conn.commit()
        finally:
            conn.close()

        raise HTTPException(status_code=400, detail=str(e))

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/interpret-manual")
async def handle_interpret_manual(payload: ManualInterpretPayload):
    try:
        raw_content = (payload.raw_content or "").strip()
        if not raw_content:
            raise HTTPException(status_code=400, detail="raw_content is required")

        interpretation_input = InterpretationInput(
            job_id="manual:input:adhoc",
            raw_content=raw_content,
            read_at=datetime.utcnow(),
        )

        interpreter = Phase52Interpreter()
        interpreter.set_input(interpretation_input)
        result = interpreter.interpret()
        span_map = interpreter.get_last_span_map()

        return {
            "interpretation": result,
            "span_map": span_map,
        }

    except InterpretationNotAuthorizedError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except InvalidInputSourceError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Phase52ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
