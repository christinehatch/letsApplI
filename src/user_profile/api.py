"""
Profile API (Milestone 6). Mounted by bridge_server.py.

Uploads are stored under state/profile/ and their text is read on this
machine. The only step that leaves the machine is POST .../read, which the
user triggers per source after agreeing that the text goes to the AI service
(and, for a website, fetches that one page).
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from persistence.db import get_connection
from persistence.repos.profile_repo import ProfileRepo
from user_profile.extract import MAX_UPLOAD_BYTES, ExtractionError, extract_text
from user_profile.facts import FactReadError, propose_facts
from user_profile.website import WebsiteReadError, read_site

router = APIRouter(prefix="/api/profile", tags=["profile"])

UPLOAD_KINDS = ("resume", "linkedin", "transcript", "website")


def _db_path() -> str:
    from state import DB_PATH  # resolved per call so tests can point DB_PATH elsewhere

    return DB_PATH


def _files_dir() -> Path:
    path = Path(_db_path()).parent / "profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _public(source: dict) -> dict:
    return {k: v for k, v in source.items() if k != "file_path"}


def _remove_file(file_path: Optional[str]) -> None:
    if not file_path:
        return
    path = Path(file_path)
    # Only ever delete inside our own folder.
    if path.resolve().parent == _files_dir().resolve():
        path.unlink(missing_ok=True)


@router.get("")
async def get_profile():
    conn = get_connection(_db_path())
    try:
        repo = ProfileRepo(conn)
        return {
            "sources": [_public(s) for s in repo.list_sources()],
            "facts": repo.list_source_facts(),
            "skills": repo.list_skills(),
            "preferences": repo.get_preferences(),
        }
    finally:
        conn.close()


@router.post("/sources/upload")
async def upload_source(
    request: Request,
    kind: str = Query(..., description="resume | linkedin | transcript"),
    filename: str = Query(..., max_length=200),
):
    """The file is the raw request body (no multipart), read locally for text."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(status_code=400, detail="Upload a resume, LinkedIn PDF, transcript, or a PDF of your website.")

    data = await request.body()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="That file is over 10 MB. Upload a smaller copy.")
    try:
        file_type, text = extract_text(filename, data)
    except ExtractionError as e:
        raise HTTPException(status_code=400, detail=str(e))

    stored = _files_dir() / f"{uuid.uuid4().hex}.{file_type}"
    stored.write_bytes(data)

    conn = get_connection(_db_path())
    try:
        source = ProfileRepo(conn).add_source(
            kind=kind,
            label=Path(filename).name,
            file_path=str(stored),
            extracted_text=text,
        )
    except Exception:
        stored.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    return {"source": _public(source)}


def _clean_url(raw: str) -> tuple[str, str]:
    """Return (url, host) for a plain web address, or raise a 400."""
    url = raw.strip()
    if url and "://" not in url:
        url = f"https://{url}"
    parsed = urlparse(url)
    try:
        host = (parsed.hostname or "").lower()
        parsed.port  # raises on a malformed port, e.g. "javascript:alert(1)"
    except ValueError:
        host = ""
    looks_like_host = "." in host and all(part for part in host.split("."))
    if parsed.scheme not in ("http", "https") or not looks_like_host or " " in url or len(url) > 500:
        raise HTTPException(status_code=400, detail="Enter a website address, like yourname.com.")
    return url, host


def _is_linkedin(host: str) -> bool:
    return host == "linkedin.com" or host.endswith(".linkedin.com")


class WebsitePayload(BaseModel):
    url: str
    label: Optional[str] = None


@router.post("/sources/website")
async def add_website(payload: WebsitePayload):
    """Stores the link only. The page is read in 6.2, when the user presses Read it."""
    url, host = _clean_url(payload.url)
    if _is_linkedin(host):
        raise HTTPException(
            status_code=400,
            detail="That's a LinkedIn address. Add it in the LinkedIn section instead.",
        )

    conn = get_connection(_db_path())
    try:
        source = ProfileRepo(conn).add_source(
            kind="website", label=(payload.label or host.removeprefix("www.")), url=url
        )
    finally:
        conn.close()
    return {"source": _public(source)}


class LinkPayload(BaseModel):
    url: str


@router.post("/sources/linkedin-link")
async def save_linkedin_link(payload: LinkPayload):
    """
    Save the user's LinkedIn profile address. It is kept as a link only and is
    never fetched: LinkedIn blocks automated reading. Saving again replaces it.
    """
    url, host = _clean_url(payload.url)
    if not _is_linkedin(host):
        raise HTTPException(status_code=400, detail="Enter your LinkedIn profile address, like linkedin.com/in/yourname.")

    conn = get_connection(_db_path())
    try:
        repo = ProfileRepo(conn)
        for old in repo.list_sources():
            if old["kind"] == "linkedin" and old["url"] and not old["has_file"]:
                repo.delete_source(old["id"])
        source = repo.add_source(kind="linkedin", label="LinkedIn profile", url=url)
    finally:
        conn.close()
    return {"source": _public(source)}


@router.get("/sources/{source_id}/text")
async def source_text(source_id: int):
    """Exactly what was read from the source, so the user can check it."""
    conn = get_connection(_db_path())
    try:
        source = ProfileRepo(conn).get_source(source_id, with_text=True)
    finally:
        conn.close()
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found.")
    return {"source": _public(source)}


@router.delete("/sources/{source_id}")
async def delete_source(source_id: int):
    """Deletes the stored file, its text, and every fact that came from it."""
    conn = get_connection(_db_path())
    try:
        source = ProfileRepo(conn).delete_source(source_id)
    finally:
        conn.close()
    if source is None:
        raise HTTPException(status_code=404, detail="Source not found.")
    _remove_file(source.get("file_path"))
    return {"deleted": source_id}


class SkillsPayload(BaseModel):
    skills: list[str]


@router.put("/skills")
async def put_skills(payload: SkillsPayload):
    conn = get_connection(_db_path())
    try:
        return {"skills": ProfileRepo(conn).set_skills(payload.skills)}
    finally:
        conn.close()


class PreferencesPayload(BaseModel):
    location: list[str] = []
    work_mode: list[str] = []
    level: list[str] = []
    company_size: list[str] = []
    industry_in: list[str] = []
    industry_out: list[str] = []


@router.put("/preferences")
async def put_preferences(payload: PreferencesPayload):
    conn = get_connection(_db_path())
    try:
        try:
            prefs = ProfileRepo(conn).set_preferences(payload.model_dump())
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"preferences": prefs}
    finally:
        conn.close()


# ------------------------------------------------------------
# 6.2 — Read it: propose facts from one source, then the user reviews them
# ------------------------------------------------------------

def _generate():
    """The model call. Tests replace this so they never touch the network."""
    from llm.adapter import LLMAdapter

    return LLMAdapter().generate_structured


class ReadPayload(BaseModel):
    consent: bool = False


@router.post("/sources/{source_id}/read")
async def read_source(source_id: int, payload: ReadPayload):
    if not payload.consent:
        raise HTTPException(
            status_code=400,
            detail="Reading sends this source's text to the AI service. Agree to that first.",
        )

    conn = get_connection(_db_path())
    try:
        repo = ProfileRepo(conn)
        source = repo.get_source(source_id, with_text=True)
        if source is None:
            raise HTTPException(status_code=404, detail="Source not found.")

        if source["kind"] == "linkedin" and not source["has_file"]:
            raise HTTPException(
                status_code=400,
                detail="LinkedIn links can't be read. Upload LinkedIn's “Save to PDF” file to add its details.",
            )

        text = source["text"]
        pages_read: list[str] = []
        if source["kind"] == "website" and source["url"]:
            try:
                text, pages_read = await run_in_threadpool(read_site, source["url"])
            except WebsiteReadError as e:
                raise HTTPException(status_code=400, detail=str(e))
            repo.set_source_text(source_id, text)

        try:
            generate = _generate()
        except Exception:
            raise HTTPException(
                status_code=503,
                detail="Reading needs an OpenAI API key. Set OPENAI_API_KEY and restart the API server.",
            )
        try:
            facts, dropped = await run_in_threadpool(propose_facts, text, source["kind"], generate)
        except FactReadError as e:
            raise HTTPException(status_code=502, detail=str(e))

        added = repo.replace_proposals(source_id, facts)
        return {
            "source": _public(repo.get_source(source_id)),
            "facts": [f for f in repo.list_source_facts() if f["source_id"] == source_id],
            "proposed": added,
            "dropped": len(dropped),
            "pages_read": pages_read,
        }
    finally:
        conn.close()


class FactPatch(BaseModel):
    status: Optional[str] = None
    text: Optional[str] = None


@router.patch("/facts/{fact_id}")
async def patch_fact(fact_id: int, payload: FactPatch):
    """Keep, edit, or reject one proposed fact."""
    conn = get_connection(_db_path())
    try:
        try:
            fact = ProfileRepo(conn).update_fact(fact_id, status=payload.status, text=payload.text)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if fact is None:
            raise HTTPException(status_code=404, detail="Fact not found.")
        return {"fact": fact}
    finally:
        conn.close()


@router.post("/sources/{source_id}/confirm-all")
async def confirm_all(source_id: int):
    conn = get_connection(_db_path())
    try:
        repo = ProfileRepo(conn)
        if repo.get_source(source_id) is None:
            raise HTTPException(status_code=404, detail="Source not found.")
        confirmed = repo.confirm_all(source_id)
        return {
            "confirmed": confirmed,
            "facts": [f for f in repo.list_source_facts() if f["source_id"] == source_id],
        }
    finally:
        conn.close()


# ------------------------------------------------------------
# 6.3 — Suggested searches from the profile (deterministic, no AI)
# ------------------------------------------------------------

@router.get("/suggested-searches")
async def suggested_searches():
    from discovery.today import count_visible
    from persistence.repos.jobs_repo import JobsRepo
    from persistence.repos.saved_searches_repo import SavedSearchesRepo
    from user_profile.match import is_empty, load_profile, suggest_searches

    conn = get_connection(_db_path())
    try:
        jobs = JobsRepo(conn)
        profile = load_profile(conn)
        filters = None if is_empty(profile) else profile

        def count_open(search: dict) -> int:
            # Counted the way Today shows them: levels and industries you ruled out aren't counted.
            return count_visible(jobs, search, filters)

        suggestions = suggest_searches(profile, count_open, SavedSearchesRepo(conn).list())
        return {
            "suggestions": suggestions,
            "has_roles": bool(profile["titles"]),
            "has_locations": bool(profile["locations"] or profile["location_facts"] or "remote" in profile["work_mode"]),
            "levels": profile["levels"],
        }
    finally:
        conn.close()


# ------------------------------------------------------------
# 6.5 — How does this line up with me? (one job, on request)
# ------------------------------------------------------------

def _vetting_context(conn, job_id: str) -> dict:
    from persistence.repos.job_interpretation_repo import JobInterpretationRepo
    from user_profile.vetting import load_facts, load_preferences, profile_hash

    job = conn.execute(
        "SELECT title, location_raw FROM jobs WHERE provider_job_key = ?", (job_id,)
    ).fetchone()
    record = JobInterpretationRepo(conn).get_interpretation_record(job_id)
    facts = load_facts(conn)
    prefs = load_preferences(conn)
    return {
        "job": job,
        "interpretation": (record or {}).get("interpretation"),
        "span_map": (record or {}).get("span_map") or {},
        "facts": facts,
        "prefs": prefs,
        "hash": profile_hash(facts, prefs),
    }


def _vetting_response(ctx: dict, row) -> dict:
    from user_profile.vetting import present, where_and_level

    job = ctx["job"]
    return {
        "has_profile": bool(ctx["facts"]),
        "has_summary": bool(ctx["interpretation"]),
        "where_and_level": where_and_level(job["title"] if job else "", job["location_raw"] if job else "", ctx["prefs"]),
        "vetting": present(json.loads(row["vetting_json"]), ctx["facts"], ctx["span_map"]) if row else None,
        "created_at": row["created_at"] if row else None,
        "profile_changed": bool(row) and row["profile_hash"] != ctx["hash"],
    }


@router.get("/vetting")
async def get_vetting(job_id: str = Query(..., max_length=300)):
    """The saved comparison for this job, if any. Never runs the model."""
    conn = get_connection(_db_path())
    try:
        ctx = _vetting_context(conn, job_id)
        if ctx["job"] is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        row = conn.execute(
            "SELECT profile_hash, vetting_json, created_at FROM role_vettings WHERE job_id = ?", (job_id,)
        ).fetchone()
        return _vetting_response(ctx, row)
    finally:
        conn.close()


class VettingPayload(BaseModel):
    job_id: str
    consent: bool = False


@router.post("/vetting")
async def run_vetting_endpoint(payload: VettingPayload):
    from datetime import datetime, timezone

    from user_profile.vetting import VettingError, run_vetting

    if not payload.consent:
        raise HTTPException(
            status_code=400,
            detail="Comparing sends this role's summary and your confirmed profile facts to the AI service. Agree to that first.",
        )
    conn = get_connection(_db_path())
    try:
        ctx = _vetting_context(conn, payload.job_id)
        if ctx["job"] is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        if not ctx["interpretation"]:
            raise HTTPException(status_code=400, detail="Summarize this role first, then compare it with your profile.")
        try:
            generate = _generate()
        except Exception:
            raise HTTPException(
                status_code=503,
                detail="Comparing needs an OpenAI API key. Set OPENAI_API_KEY and restart the API server.",
            )
        try:
            vetting, dropped = await run_in_threadpool(
                run_vetting, ctx["interpretation"], ctx["span_map"], ctx["facts"], ctx["prefs"], generate
            )
        except VettingError as e:
            raise HTTPException(status_code=400 if "profile" in str(e).lower() or "Summarize" in str(e) else 502, detail=str(e))

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO role_vettings (job_id, profile_hash, vetting_json, created_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET profile_hash = excluded.profile_hash,
                vetting_json = excluded.vetting_json, created_at = excluded.created_at
            """,
            (payload.job_id, ctx["hash"], json.dumps(vetting), now),
        )
        conn.commit()
        row = conn.execute(
            "SELECT profile_hash, vetting_json, created_at FROM role_vettings WHERE job_id = ?", (payload.job_id,)
        ).fetchone()
        return {**_vetting_response(ctx, row), "dropped": len(dropped)}
    finally:
        conn.close()


@router.delete("/vetting")
async def delete_vetting(job_id: str = Query(..., max_length=300)):
    conn = get_connection(_db_path())
    try:
        conn.execute("DELETE FROM role_vettings WHERE job_id = ?", (job_id,))
        conn.commit()
        return {"deleted": job_id}
    finally:
        conn.close()


# ------------------------------------------------------------
# 6.7 — Tailored resume and cover letter (one job, on request)
# ------------------------------------------------------------

CONTACT_FIELDS = ("name", "email", "phone", "location", "links")


def _contact(conn) -> dict:
    row = conn.execute("SELECT * FROM profile_contact WHERE id = 1").fetchone()
    return {k: (row[k] if row else "") for k in CONTACT_FIELDS}


class ContactPayload(BaseModel):
    name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    links: str = ""


@router.get("/contact")
async def get_contact():
    conn = get_connection(_db_path())
    try:
        return {"contact": _contact(conn)}
    finally:
        conn.close()


@router.put("/contact")
async def put_contact(payload: ContactPayload):
    """Name and contact lines for documents. Stored here; never sent to the AI."""
    from datetime import datetime, timezone

    values = {k: " ".join(str(getattr(payload, k) or "").split())[:200] for k in CONTACT_FIELDS}
    conn = get_connection(_db_path())
    try:
        conn.execute(
            """
            INSERT INTO profile_contact (id, name, email, phone, location, links, updated_at)
            VALUES (1, :name, :email, :phone, :location, :links, :now)
            ON CONFLICT(id) DO UPDATE SET name = :name, email = :email, phone = :phone,
                location = :location, links = :links, updated_at = :now
            """,
            {**values, "now": datetime.now(timezone.utc).isoformat()},
        )
        conn.commit()
        return {"contact": _contact(conn)}
    finally:
        conn.close()


def _tailored_view(conn, row, job: dict) -> dict:
    from user_profile.tailor import letter_text, load_facts, resume_text
    from user_profile.vetting import load_preferences, profile_hash

    facts = load_facts(conn)
    by_id = {f["id"]: f for f in facts}
    draft = json.loads(row["draft_json"])
    contact = _contact(conn)
    current_hash = profile_hash(
        [{"id": f["id"], "kind": f["kind"], "text": f["text"]} for f in facts], load_preferences(conn)
    )

    def sources(ids):
        return [{"id": i, "kind": by_id[i]["kind"], "text": by_id[i]["text"], "from": by_id[i]["from"]} for i in ids if i in by_id]

    r = draft["resume"]
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "profile_changed": row["profile_hash"] != current_hash,
        "resume_text": row["resume_text"] if row["resume_text"] is not None else resume_text(draft, facts, contact),
        "letter_text": row["letter_text"] if row["letter_text"] is not None else letter_text(draft, job, contact),
        "resume_edited": row["resume_text"] is not None,
        "letter_edited": row["letter_text"] is not None,
        "sources": {
            "summary": sources(r["summary"]["fact_ids"]) if r.get("summary") else [],
            "selected_work": [{"text": b["text"], "facts": sources(b["fact_ids"])} for b in r.get("selected_work", [])],
            "cover_letter": [{"text": p["text"], "facts": sources(p["fact_ids"])} for p in draft.get("cover_letter", [])],
        },
        "gaps": draft.get("gaps", []),
        "has_comparison": bool(draft.get("has_comparison")),
        "dropped": draft.get("dropped", 0),
    }


def _job_basics(conn, job_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT title, company, location_raw FROM jobs WHERE provider_job_key = ?", (job_id,)
    ).fetchone()
    return dict(row) if row else None


@router.get("/tailored")
async def get_tailored(job_id: str = Query(..., max_length=300)):
    """The latest draft for this job, if any. Never runs the model."""
    conn = get_connection(_db_path())
    try:
        job = _job_basics(conn, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        row = conn.execute(
            "SELECT * FROM tailored_documents WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
        ).fetchone()
        versions = conn.execute("SELECT COUNT(*) FROM tailored_documents WHERE job_id = ?", (job_id,)).fetchone()[0]
        return {
            "draft": _tailored_view(conn, row, job) if row else None,
            "versions": versions,
            "contact": _contact(conn),
        }
    finally:
        conn.close()


class TailorPayload(BaseModel):
    job_id: str
    consent: bool = False


@router.post("/tailored")
async def tailor_for_job(payload: TailorPayload):
    from datetime import datetime, timezone

    from persistence.repos.job_interpretation_repo import JobInterpretationRepo
    from user_profile.tailor import TailorError, load_facts, make_draft
    from user_profile.vetting import load_preferences, profile_hash

    if not payload.consent:
        raise HTTPException(
            status_code=400,
            detail="Tailoring sends this role's summary and your confirmed profile facts to the AI service. Agree to that first.",
        )
    conn = get_connection(_db_path())
    try:
        job = _job_basics(conn, payload.job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        record = JobInterpretationRepo(conn).get_interpretation_record(payload.job_id) or {}
        if not record.get("interpretation"):
            raise HTTPException(status_code=400, detail="Summarize this role first, then tailor your documents.")
        facts = load_facts(conn)
        vet_row = conn.execute("SELECT vetting_json FROM role_vettings WHERE job_id = ?", (payload.job_id,)).fetchone()
        vetting = json.loads(vet_row["vetting_json"]) if vet_row else None

        try:
            generate = _generate()
        except Exception:
            raise HTTPException(status_code=503, detail="Tailoring needs an OpenAI API key. Set OPENAI_API_KEY and restart the API server.")
        try:
            draft, dropped = await run_in_threadpool(
                make_draft, job, record["interpretation"], record.get("span_map") or {}, facts, vetting, generate
            )
        except TailorError as e:
            raise HTTPException(status_code=400 if "profile" in str(e).lower() or "Summarize" in str(e) else 502, detail=str(e))

        # Gaps come from the comparison (6.5): shown beside the draft, never filled in.
        draft["gaps"] = [{"quote": g["quote"], "note": g.get("note", "")} for g in (vetting or {}).get("not_in_profile", [])]
        draft["has_comparison"] = vetting is not None
        draft["dropped"] = len(dropped)

        now = datetime.now(timezone.utc).isoformat()
        h = profile_hash([{"id": f["id"], "kind": f["kind"], "text": f["text"]} for f in facts], load_preferences(conn))
        cur = conn.execute(
            "INSERT INTO tailored_documents (job_id, draft_json, profile_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (payload.job_id, json.dumps(draft), h, now, now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM tailored_documents WHERE id = ?", (cur.lastrowid,)).fetchone()
        versions = conn.execute("SELECT COUNT(*) FROM tailored_documents WHERE job_id = ?", (payload.job_id,)).fetchone()[0]
        return {"draft": _tailored_view(conn, row, job), "versions": versions, "contact": _contact(conn), "has_comparison": vetting is not None}
    finally:
        conn.close()


class TailoredEdit(BaseModel):
    resume_text: Optional[str] = None
    letter_text: Optional[str] = None
    reset: bool = False


@router.put("/tailored/{draft_id}")
async def save_tailored_edits(draft_id: int, payload: TailoredEdit):
    """The user's own edits, saved exactly as typed. reset=true goes back to the draft."""
    from datetime import datetime, timezone

    conn = get_connection(_db_path())
    try:
        row = conn.execute("SELECT * FROM tailored_documents WHERE id = ?", (draft_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Draft not found.")
        if payload.reset:
            resume, letter = None, None
        else:
            resume = payload.resume_text[:40000] if payload.resume_text is not None else row["resume_text"]
            letter = payload.letter_text[:40000] if payload.letter_text is not None else row["letter_text"]
        conn.execute(
            "UPDATE tailored_documents SET resume_text = ?, letter_text = ?, updated_at = ? WHERE id = ?",
            (resume, letter, datetime.now(timezone.utc).isoformat(), draft_id),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM tailored_documents WHERE id = ?", (draft_id,)).fetchone()
        return {"draft": _tailored_view(conn, row, _job_basics(conn, row["job_id"]) or {})}
    finally:
        conn.close()


@router.delete("/tailored")
async def delete_tailored(job_id: str = Query(..., max_length=300)):
    """Deletes every draft for this job."""
    conn = get_connection(_db_path())
    try:
        conn.execute("DELETE FROM tailored_documents WHERE job_id = ?", (job_id,))
        conn.commit()
        return {"deleted": job_id}
    finally:
        conn.close()


@router.get("/tailored/{draft_id}/export")
async def export_tailored(draft_id: int, doc: str = Query(..., pattern="^(resume|letter)$"), fmt: str = Query(..., pattern="^(docx|pdf)$")):
    from fastapi.responses import Response

    from user_profile.tailor import to_docx, to_pdf

    conn = get_connection(_db_path())
    try:
        row = conn.execute("SELECT * FROM tailored_documents WHERE id = ?", (draft_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Draft not found.")
        job = _job_basics(conn, row["job_id"]) or {}
        view = _tailored_view(conn, row, job)
        contact = _contact(conn)
    finally:
        conn.close()

    text = view["resume_text"] if doc == "resume" else view["letter_text"]
    data = to_docx(text) if fmt == "docx" else to_pdf(text)
    base = "-".join(
        w for w in re.split(r"[^A-Za-z0-9]+", f"{contact.get('name') or 'Resume'} {job.get('company') or ''}") if w
    )
    name = f"{base}-{'Resume' if doc == 'resume' else 'Cover-Letter'}.{fmt}"
    media = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document" if fmt == "docx" else "application/pdf"
    )
    return Response(content=data, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ------------------------------------------------------------
# Use with your own AI (local MCP server) — the user's switch
# ------------------------------------------------------------

def _outside_ai_setup() -> dict:
    import sys

    root = Path(__file__).resolve().parents[2]
    script = str(root / "scripts" / "letsappli-mcp")
    db = str(Path(_db_path()).resolve())
    env = {"DB_PATH": db, "LETSAPPLI_PYTHON": sys.executable}
    return {
        "script": script,
        "claude_code_command": (
            f"claude mcp add letsappli --scope user -e DB_PATH={json.dumps(db)} "
            f"-e LETSAPPLI_PYTHON={json.dumps(sys.executable)} -- {json.dumps(script)}"
        ),
        "claude_desktop_config": {"mcpServers": {"letsappli": {"command": script, "env": env}}},
    }


@router.get("/outside-ai")
async def get_outside_ai():
    conn = get_connection(_db_path())
    try:
        row = conn.execute("SELECT value, updated_at FROM app_settings WHERE key = 'outside_ai_access'").fetchone()
        return {
            "enabled": bool(row) and row["value"] == "on",
            "changed_at": row["updated_at"] if row else None,
            "setup": _outside_ai_setup(),
        }
    finally:
        conn.close()


class OutsideAiPayload(BaseModel):
    enabled: bool


@router.put("/outside-ai")
async def put_outside_ai(payload: OutsideAiPayload):
    from datetime import datetime, timezone

    conn = get_connection(_db_path())
    try:
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES ('outside_ai_access', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            ("on" if payload.enabled else "off", datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    return await get_outside_ai()
