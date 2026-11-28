# src/persistence/repos/jobs_repo.py

import json
from sqlite3 import IntegrityError
from typing import Optional
from persistence.models import JobRecord
from persistence.errors import JobNotFoundError
from scoring.ai_relevance_explainer import generate_ai_relevance_explanation
from discovery.title_signal_extractor import extract_title_signals
from discovery.search_query import location_patterns, register_regexp, role_term_patterns
from discovery.title_levels import title_level


# Newest first: the company's posted date when the board gives one, else
# when letsA(ppl)I first saw the role. All are UTC ISO text, so they sort.
FRESHNESS_SQL = "COALESCE(jobs.posted_at, jobs.first_seen_at, jobs.discovered_at)"


class JobsRepo:

    def __init__(self, conn):
        self.conn = conn
        register_regexp(conn)
        # Same area definition everywhere: stored signals, else signals read
        # from the title. Lets SQL filter exactly what the counts count.
        conn.create_function(
            "JOB_SIGNALS",
            2,
            lambda payload, title: json.dumps(
                self._extract_persisted_signals(
                    raw_provider_payload_json=payload, title=title or ""
                )
            ),
            deterministic=True,
        )
        # Level a title states outright ("Senior", "New Grad", "II"), or NULL.
        conn.create_function("TITLE_LEVEL", 1, lambda t: title_level(t or ""), deterministic=True)

    def mark_board_closures(self, board_prefix: str, seen_keys: list[str], checked_at: str) -> int:
        """
        After a successful check of one board, close its jobs that the board
        no longer lists. board_prefix is e.g. "greenhouse:stripe:". An empty
        result is never trusted (a board briefly returning nothing would
        otherwise close every role), so nothing is closed then.
        """
        if not board_prefix or not seen_keys:
            return 0
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS _seen_keys (k TEXT PRIMARY KEY)")
        self.conn.execute("DELETE FROM _seen_keys")
        self.conn.executemany("INSERT OR IGNORE INTO _seen_keys (k) VALUES (?)", [(k,) for k in seen_keys])
        cur = self.conn.execute(
            """
            UPDATE jobs SET closed_at = ?
            WHERE substr(provider_job_key, 1, ?) = ?
              AND closed_at IS NULL
              AND provider_job_key NOT IN (SELECT k FROM _seen_keys)
            """,
            (checked_at, len(board_prefix), board_prefix),
        )
        return cur.rowcount

    def close_jobs_outside_boards(self, board_prefixes: list[str], checked_at: str) -> int:
        """Close jobs from boards letsA(ppl)I no longer checks (they can't be confirmed open)."""
        if not board_prefixes:
            return 0
        clauses = " OR ".join(["substr(provider_job_key, 1, ?) = ?"] * len(board_prefixes))
        params: list = [checked_at]
        for p in board_prefixes:
            params.extend([len(p), p])
        cur = self.conn.execute(
            f"UPDATE jobs SET closed_at = ? WHERE closed_at IS NULL AND NOT ({clauses})",
            tuple(params),
        )
        return cur.rowcount

    def list_new_jobs_since(self, since_iso: str) -> list[JobRecord]:
        rows = self.conn.execute(
            """
            SELECT *
            FROM jobs
            WHERE first_seen_at IS NOT NULL
              AND first_seen_at > ?
              AND is_archived = 0
              AND closed_at IS NULL
            ORDER BY first_seen_at DESC
            """,
            (since_iso,),
        ).fetchall()

        return [JobRecord(**row) for row in rows]

    def count_jobs_since(self, timestamp: str) -> int:
        row = self.conn.execute(
            """
            SELECT COUNT(*)
            FROM jobs
            WHERE is_archived = 0
              AND closed_at IS NULL
              AND discovered_at > ?
            """,
            (timestamp,),
        ).fetchone()
        return int(row[0]) if row else 0

    def upsert_discovered_job(
        self,
        provider: str,
        external_id: str,
        provider_job_key: str,
        company: str,
        title: str,
        location_raw: Optional[str],
        location_norm: Optional[str],
        url: str,
        posted_at: Optional[str],
        discovered_at: str,
        raw_provider_payload_json: Optional[str],
        seen_at: Optional[str] = None,
    ) -> JobRecord:

        try:
            self.conn.execute(
                """
                INSERT INTO jobs (
                    provider, external_id, provider_job_key,
                    company, title, location_raw, location_norm,
                    url, posted_at, discovered_at,
                    raw_provider_payload_json,
                    first_seen_at, last_seen_at, closed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    provider,
                    external_id,
                    provider_job_key,
                    company,
                    title,
                    location_raw,
                    location_norm,
                    url,
                    posted_at,
                    discovered_at,
                    raw_provider_payload_json,
                    discovered_at,  # first_seen_at set only on insert
                    discovered_at,  # last_seen_at
                ),
            )
        except IntegrityError:
            # update metadata only
            self.conn.execute(
                """
                UPDATE jobs
                SET company = ?,
                    title = ?,
                    location_raw = ?,
                    location_norm = ?,
                    url = ?,
                    posted_at = ?,
                    raw_provider_payload_json = ?,
                    last_seen_at = ?,
                    closed_at = NULL
                WHERE provider_job_key = ?
                """,
                (
                    company,
                    title,
                    location_raw,
                    location_norm,
                    url,
                    posted_at,
                    raw_provider_payload_json,
                    seen_at or discovered_at,
                    provider_job_key,
                ),
            )

        row = self.conn.execute(
            "SELECT * FROM jobs WHERE provider_job_key = ?",
            (provider_job_key,),
        ).fetchone()

        return JobRecord(**row)

    def list_discovery_feed_jobs(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        location: Optional[str] = None,
        role: Optional[str] = None,
        experience: Optional[str] = None,
        company: Optional[str] = None,
        ai_filter: Optional[str] = None,
        signal: Optional[str] = None,
        signals: Optional[list[str]] = None,
        levels: Optional[list[str]] = None,
    ) -> tuple[list[dict], int]:
        where, params = self._build_discovery_where_and_params(
            levels=levels,
            location=location,
            role=role,
            experience=experience,
            company=company,
            ai_filter=ai_filter,
            signal=signal,
            signals=signals,
        )
        ranking_expr, ranking_params = self._build_role_ranking_expression(role)

        page = max(1, page)
        page_size = max(1, page_size)
        offset = (page - 1) * page_size

        count_row = self.conn.execute(
            f"""
            SELECT COUNT(*)
            FROM jobs
            LEFT JOIN job_user_state
              ON jobs.provider_job_key = job_user_state.job_id
            WHERE {' AND '.join(where)}
              AND (
                job_user_state.state IS NULL
                OR job_user_state.state = 'discovered'
              )
            """,
            tuple(params),
        ).fetchone()
        total_jobs = int(count_row[0]) if count_row else 0

        paged_params = list(params)
        paged_params.extend(ranking_params)
        paged_params.extend([page_size, offset])
        order_by = (
            f"({ranking_expr}) DESC, {FRESHNESS_SQL} DESC"
            if ranking_expr
            else f"{FRESHNESS_SQL} DESC"
        )

        rows = self.conn.execute(
            f"""
            SELECT
              jobs.provider_job_key,
              jobs.company,
              jobs.title,
              jobs.location_raw,
              jobs.url,
              jobs.posted_at,
              jobs.provider,
              job_user_state.state,
              jobs.raw_provider_payload_json,
              ji.interpretation_json,
              jobs.discovered_at
            FROM jobs
            LEFT JOIN job_user_state
              ON jobs.provider_job_key = job_user_state.job_id
            LEFT JOIN job_interpretations ji
              ON jobs.provider_job_key = ji.job_id
            WHERE {' AND '.join(where)}
              AND (
                job_user_state.state IS NULL
                OR job_user_state.state = 'discovered'
              )
            ORDER BY {order_by}
            LIMIT ?
            OFFSET ?
            """,
            tuple(paged_params),
        ).fetchall()

        jobs: list[dict] = []
        for row in rows:
            raw_provider_payload_json = row[8]
            interpretation_json = row[9]

            ai_relevance_score = self._extract_ai_relevance_score(raw_provider_payload_json)
            interpretation = self._safe_json_loads(interpretation_json)
            ai_relevance_explanation = generate_ai_relevance_explanation(
                interpretation if isinstance(interpretation, dict) else {},
                ai_relevance_score,
            )
            signals = self._extract_persisted_signals(
                raw_provider_payload_json=raw_provider_payload_json,
                title=row[2] or "",
            )

            jobs.append(
                {
                    "job_id": row[0],
                    "company": row[1],
                    "title": row[2],
                    "location": row[3],
                    "url": row[4],
                    "posted_at": row[5],
                    "first_seen_at": row[10],
                    "provider": row[6],
                    "state": row[7],
                    "ai_relevance_score": ai_relevance_score,
                    "ai_relevance_explanation": ai_relevance_explanation,
                    "signals": signals,
                }
            )
        return jobs, total_jobs

    def list_saved_jobs(self) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT
              jobs.provider_job_key,
              jobs.company,
              jobs.title,
              jobs.location_raw,
              jobs.url,
              jobs.posted_at,
              jobs.provider,
              job_user_state.state,
              jobs.discovered_at,
              jobs.closed_at
            FROM jobs
            JOIN job_user_state
              ON jobs.provider_job_key = job_user_state.job_id
            WHERE job_user_state.state IN ('saved', 'applied', 'interview', 'offer')
            ORDER BY job_user_state.updated_at DESC
            """
        ).fetchall()

        jobs: list[dict] = []
        for row in rows:
            jobs.append(
                {
                    "job_id": row[0],
                    "company": row[1],
                    "title": row[2],
                    "location": row[3],
                    "url": row[4],
                    "posted_at": row[5],
                    "provider": row[6],
                    "state": row[7],
                    "first_seen_at": row[8],
                    "closed_at": row[9],
                }
            )
        return jobs

    @staticmethod
    def _build_role_ranking_expression(role: Optional[str]) -> tuple[str, list[str]]:
        """
        Relevance for a keyword search: the whole phrase in the title ranks
        highest, then each term matched in the title, then in the company.
        """
        patterns = role_term_patterns(role)
        if not patterns:
            return "", []

        parts = ["CASE WHEN LOWER(jobs.title) LIKE ? THEN 10 ELSE 0 END"]
        params: list[str] = [f"%{role.strip().lower()}%"]

        for pattern in patterns:
            parts.append("CASE WHEN jobs.title REGEXP ? THEN 3 ELSE 0 END")
            params.append(pattern)
            parts.append("CASE WHEN jobs.company REGEXP ? THEN 1 ELSE 0 END")
            params.append(pattern)

        return " + ".join(parts), params

    @staticmethod
    def _experience_tokens(experience: str) -> list[str]:
        mapping = {
            "junior": ["junior", "new grad", "entry"],
            "mid": ["engineer", "developer"],
            "senior": ["senior", "staff", "principal"],
        }
        return mapping.get(experience, [])

    @staticmethod
    def _safe_json_loads(payload: Optional[str]):
        if not payload:
            return None
        try:
            return json.loads(payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    def _extract_ai_relevance_score(self, raw_provider_payload_json: Optional[str]) -> float:
        payload = self._safe_json_loads(raw_provider_payload_json)
        if not isinstance(payload, dict):
            return 0.0

        score = payload.get("ai_relevance_score")
        if isinstance(score, (int, float)):
            return float(score)

        return 0.0

    def _build_discovery_where_and_params(
        self,
        *,
        location: Optional[str],
        role: Optional[str],
        experience: Optional[str],
        company: Optional[str],
        ai_filter: Optional[str],
        signal: Optional[str],
        signals: Optional[list[str]],
        levels: Optional[list[str]] = None,
    ) -> tuple[list[str], list]:
        where = ["is_archived = 0", "closed_at IS NULL"]
        params: list = []

        # Several places are separated by ";" and any of them may match
        # ("South Bay;Peninsula"). Within one place, every term group must
        # match; synonyms/regions are alternatives (discovery/search_query.py).
        place_clauses: list[str] = []
        for place in [p for p in (location or "").split(";") if p.strip()]:
            parts: list[str] = []
            for pattern in location_patterns(place):
                parts.append(
                    "("
                    "COALESCE(location_raw, '') REGEXP ? "
                    "OR REPLACE(COALESCE(location_norm, ''), '_', ' ') REGEXP ?"
                    ")"
                )
                params.extend([pattern, pattern])
            if parts:
                place_clauses.append("(" + " AND ".join(parts) + ")")
        if place_clauses:
            where.append("(" + " OR ".join(place_clauses) + ")")

        # Levels: hide titles that clearly state another level; titles that
        # don't state one are always kept.
        chosen_levels = [l for l in (levels or []) if l]
        if chosen_levels:
            placeholders = ", ".join(["?"] * len(chosen_levels))
            where.append(f"(TITLE_LEVEL(title) IS NULL OR TITLE_LEVEL(title) IN ({placeholders}))")
            params.extend(chosen_levels)

        # Keyword search covers job titles and company names.
        for pattern in role_term_patterns(role):
            where.append("(title REGEXP ? OR company REGEXP ?)")
            params.extend([pattern, pattern])

        if company:
            params.append(f"%{company.strip().lower()}%")
            where.append("LOWER(company) LIKE ?")

        if experience:
            exp = experience.strip().lower()
            tokens = self._experience_tokens(exp)
            if tokens:
                clauses = []
                for token in tokens:
                    clauses.append("LOWER(title) LIKE ?")
                    params.append(f"%{token}%")
                where.append("(" + " OR ".join(clauses) + ")")
            else:
                where.append("LOWER(title) LIKE ?")
                params.append(f"%{exp}%")

        if ai_filter and ai_filter.strip().lower() == "ai_only":
            where.append(
                "COALESCE("
                "CASE "
                "WHEN json_valid(raw_provider_payload_json) "
                "THEN CAST(json_extract(raw_provider_payload_json, '$.ai_relevance_score') AS REAL) "
                "ELSE 0 "
                "END, "
                "0"
                ") > 0.0"
            )

        selected_signals: list[str] = []
        if signals:
            selected_signals.extend(
                [s.strip().lower() for s in signals if isinstance(s, str) and s.strip()]
            )
        if signal and signal.strip():
            selected_signals.append(signal.strip().lower())
        selected_signals = list(dict.fromkeys(selected_signals))

        if selected_signals:
            placeholders = ", ".join(["?"] * len(selected_signals))
            where.append(
                "EXISTS ("
                "SELECT 1 "
                "FROM json_each(JOB_SIGNALS(raw_provider_payload_json, title)) "
                f"WHERE LOWER(CAST(json_each.value AS TEXT)) IN ({placeholders})"
                ")"
            )
            params.extend(selected_signals)

        return where, params

    def _extract_persisted_signals(
        self,
        *,
        raw_provider_payload_json: Optional[str],
        title: str,
    ) -> list[str]:
        payload = self._safe_json_loads(raw_provider_payload_json)
        if isinstance(payload, dict):
            raw_signals = payload.get("signals")
            if isinstance(raw_signals, list):
                normalized = [
                    str(signal).strip().lower()
                    for signal in raw_signals
                    if str(signal).strip()
                ]
                if normalized:
                    return normalized

        # Backward compatibility for older rows that predate stored title signals.
        return extract_title_signals(title)
