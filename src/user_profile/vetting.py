"""
Milestone 6.5: "How does this line up with me?" for one job, on request.

The model sets the role's validated summary (and the posting spans it was
built from) beside the user's confirmed profile facts. Its output is
untrusted. Every item must cite a posting span with a quote that is really
in that span; "lines up" items must also cite real confirmed profile facts.
Scores, grades, fit words and advice are dropped. The person is never rated.

Where you'd work and your level are compared without AI, from the posting's
location and title against the user's preferences.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional

from discovery.search_query import location_patterns, _compiled
from discovery.title_levels import title_level

MAX_ITEMS = 12
MAX_QUOTE = 300
MAX_NOTE = 220

# Never shown: scores, rating the person, fit or chance language, advice.
BANNED = (
    "fit", "qualified", "qualif", "strong", "weak", "candidate", "ideal", "perfect",
    "score", "percent", "%", "rating", "likely", "unlikely", "chance", "should",
    "recommend", "lack", "lacking", "deficien", "impressive", "excellent", "great match",
    "good match", "you're a match", "you are a match", "suited", "shortcoming", "expert",
    "proficien", "mastery",
)
_BANNED_RE = re.compile(
    r"|".join(rf"(?<![a-z]){re.escape(b)}" if b != "%" else re.escape(b) for b in BANNED),
    re.I,
)

SOURCE_LABELS = {"resume": "resume", "linkedin": "LinkedIn", "website": "website", "transcript": "transcript"}


class VettingError(Exception):
    """The comparison couldn't be made; the message is safe to show the user."""


_PUNCT = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " "})


def _norm(text: str) -> str:
    """Compare text ignoring case, spacing, and curly-vs-straight quotes or dash styles."""
    return " ".join(str(text).translate(_PUNCT).split()).lower()


# --------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------


def load_facts(conn) -> list[dict]:
    """Confirmed facts only, with where each came from."""
    rows = conn.execute(
        """
        SELECT f.id, f.kind, f.text, s.kind AS source_kind
        FROM profile_facts f
        LEFT JOIN profile_sources s ON s.id = f.source_id
        WHERE f.status = 'confirmed'
        ORDER BY f.id
        """
    ).fetchall()
    return [
        {
            "id": r["id"],
            "kind": r["kind"],
            "text": r["text"],
            "from": SOURCE_LABELS.get(r["source_kind"] or "", "your skills"),
        }
        for r in rows
    ]


def load_preferences(conn) -> dict[str, list[str]]:
    prefs: dict[str, list[str]] = {}
    for r in conn.execute("SELECT kind, value FROM profile_preferences ORDER BY id").fetchall():
        prefs.setdefault(r["kind"], []).append(r["value"])
    return prefs


def profile_hash(facts: list[dict], prefs: dict) -> str:
    """Changes whenever a confirmed fact or a preference changes."""
    payload = json.dumps(
        {"facts": [[f["id"], f["kind"], f["text"]] for f in facts], "prefs": prefs},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


# --------------------------------------------------------------------
# Prompt
# --------------------------------------------------------------------


def system_prompt() -> str:
    return (
        "You set a job posting beside a person's profile and list where they overlap and where they "
        "don't. You never judge the person.\n"
        "Return JSON only:\n"
        '{"lines_up": [{"span_id": "...", "quote": "...", "fact_ids": [1, 2], "note": "..."}],\n'
        ' "not_in_profile": [{"span_id": "...", "quote": "...", "note": "..."}],\n'
        ' "ask_them": [{"span_id": "...", "quote": "...", "question": "..."}]}\n\n'
        "Rules:\n"
        "- span_id is one of the posting spans given. quote is copied exactly from that span, "
        "a few words to one sentence.\n"
        "- lines_up: something the posting asks for or describes that the profile facts show. "
        "Roles held (kind 'title') and things done (kind 'achievement') count as evidence, not only "
        "skills: a past 'Data Engineer' role shows data engineering experience. "
        "fact_ids are ids from the profile list, only ones that really show it.\n"
        "- not_in_profile: something the posting asks for that no profile fact mentions. Before "
        "listing an item here, check every fact, including roles and things done. If a fact shows "
        "part of it, put it in lines_up instead and say which part in the note. "
        "Say it plainly as 'not in your profile'. Do not guess whether they have it.\n"
        "- ask_them: something the posting leaves unclear that a person might ask the company "
        "about (team, scope, level, location, tools). A short neutral question ending in '?'.\n"
        "- note: one short neutral sentence connecting the quote to the facts.\n"
        "- Never use: fit, qualified, strong, weak, candidate, ideal, score, percent, likely, "
        "should, recommend, lack, expert, expertise, proficient. Say what the profile shows "
        "(a role, a skill, a thing done), not how good the person is at it. Never rate the "
        "person or advise whether to apply.\n"
        f"- At most {MAX_ITEMS} items per list. Prefer the posting's explicit requirements."
    )


def user_prompt(interpretation: dict, span_map: dict, facts: list[dict], prefs: dict) -> str:
    reqs = (interpretation or {}).get("RequirementsAnalysis", {}) or {}
    explicit = [
        {"text": r.get("requirement_text"), "modality": r.get("modality"), "span_id": r.get("source_span_id")}
        for r in reqs.get("explicit_requirements") or []
    ]
    summary = ((interpretation or {}).get("RoleSummary") or {}).get("summary_text", "")
    return json.dumps(
        {
            "role_summary": summary,
            "explicit_requirements": explicit,
            "posting_spans": span_map,
            "profile_facts": [{"id": f["id"], "kind": f["kind"], "text": f["text"]} for f in facts],
            "profile_preferences": prefs,
        },
        ensure_ascii=False,
    )


# --------------------------------------------------------------------
# Validator
# --------------------------------------------------------------------


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def validate(raw: Any, span_map: dict, fact_ids: set[int]) -> tuple[dict, list[str]]:
    """Keep only items that pass every rule. Raises VettingError if the shape is wrong."""
    keys = ("lines_up", "not_in_profile", "ask_them")
    if (
        not isinstance(raw, dict)
        or not any(k in raw for k in keys)
        or not all(isinstance(raw.get(k, []), list) for k in keys)
    ):
        raise VettingError("The comparison came back in an unexpected shape. Try again.")

    spans = {str(k): _norm(v) for k, v in (span_map or {}).items()}
    dropped: list[str] = []
    out: dict[str, list[dict]] = {"lines_up": [], "not_in_profile": [], "ask_them": []}

    def cited(item: dict) -> Optional[tuple[str, str]]:
        span_id = str(item.get("span_id") or "")
        quote = _clean(item.get("quote"), MAX_QUOTE + 1)
        if span_id not in spans:
            dropped.append(f"unknown span {span_id or '(none)'}")
            return None
        if not quote or len(quote) > MAX_QUOTE or _norm(quote) not in spans[span_id]:
            dropped.append(f"quote not in {span_id}")
            return None
        return span_id, quote

    def neutral(text: str) -> bool:
        if _BANNED_RE.search(text):
            dropped.append(f"judging or advice language: {text[:40]}")
            return False
        return True

    for item in (raw.get("lines_up") or [])[: MAX_ITEMS * 2]:
        if not isinstance(item, dict) or not (c := cited(item)):
            continue
        ids = []
        for v in item.get("fact_ids") or []:
            try:
                ids.append(int(v))
            except (TypeError, ValueError):
                continue
        ids = [i for i in dict.fromkeys(ids) if i in fact_ids]
        note = _clean(item.get("note"), MAX_NOTE)
        if not ids:
            dropped.append("lines up without a real profile fact")
            continue
        if not neutral(note):
            continue
        out["lines_up"].append({"span_id": c[0], "quote": c[1], "fact_ids": ids, "note": note})

    for item in (raw.get("not_in_profile") or [])[: MAX_ITEMS * 2]:
        if not isinstance(item, dict) or not (c := cited(item)):
            continue
        note = _clean(item.get("note"), MAX_NOTE)
        if not neutral(note):
            continue
        out["not_in_profile"].append({"span_id": c[0], "quote": c[1], "note": note})

    for item in (raw.get("ask_them") or [])[: MAX_ITEMS * 2]:
        if not isinstance(item, dict) or not (c := cited(item)):
            continue
        question = _clean(item.get("question"), MAX_NOTE)
        if not question.endswith("?"):
            dropped.append("question without a question mark")
            continue
        if not neutral(question):
            continue
        out["ask_them"].append({"span_id": c[0], "quote": c[1], "question": question})

    # One entry per quote per list; cap each list.
    for key in out:
        seen: set[str] = set()
        unique = []
        for item in out[key]:
            k = _norm(item["quote"])
            if k not in seen:
                seen.add(k)
                unique.append(item)
        out[key] = unique[:MAX_ITEMS]
    return out, dropped


def run_vetting(
    interpretation: dict,
    span_map: dict,
    facts: list[dict],
    prefs: dict,
    generate: Callable[..., dict],
) -> tuple[dict, list[str]]:
    """One model call, validated; one retry if the shape is wrong."""
    if not facts:
        raise VettingError("Your profile has no confirmed facts yet. Read your resume on the Profile page first.")
    if not span_map:
        raise VettingError("This role's summary has no posting text to compare against. Summarize it again.")

    fact_ids = {f["id"] for f in facts}
    last: Optional[VettingError] = None
    for _ in range(2):
        try:
            raw = generate(
                system_prompt=system_prompt(),
                user_prompt=user_prompt(interpretation, span_map, facts, prefs),
                temperature=0.0,
                max_tokens=2500,
            )
        except Exception as e:
            message = str(e)
            if "OPENAI_API_KEY" in message:
                raise VettingError("Comparing needs an OpenAI API key. Set OPENAI_API_KEY and restart the API server.")
            last = VettingError("Couldn't reach the AI service. Check your connection and try again.")
            continue
        try:
            return validate(raw, span_map, fact_ids)
        except VettingError as e:
            last = e
    raise last or VettingError("Couldn't compare this role. Try again.")


# --------------------------------------------------------------------
# Where and level (no AI)
# --------------------------------------------------------------------


def where_and_level(title: str, location: str, prefs: dict) -> list[dict]:
    """Plain comparisons of the posting's location and title against preferences."""
    out: list[dict] = []
    places = prefs.get("location") or []
    if places and location:
        hits = [p for p in places if all(_compiled(pat).search(location) for pat in location_patterns(p))]
        out.append(
            {
                "kind": "place",
                "matches": bool(hits),
                "text": (
                    f"Listed in {location}, which is in your places ({', '.join(hits)})."
                    if hits
                    else f"Listed in {location}, which isn't one of your places ({', '.join(places)})."
                ),
            }
        )
    levels = prefs.get("level") or []
    level = title_level(title or "")
    if levels and level:
        out.append(
            {
                "kind": "level",
                "matches": level in levels,
                "text": (
                    f"The title says {level} level, one of the levels you picked."
                    if level in levels
                    else f"The title says {level} level; you picked {', '.join(levels)}."
                ),
            }
        )
    return out


def present(vetting: dict, facts: list[dict], span_map: dict) -> dict:
    """
    Attach current fact details for display. Facts deleted since the comparison
    are dropped, and "lines up" items left with no facts are dropped too.
    """
    by_id = {f["id"]: f for f in facts}
    lines_up = []
    for item in vetting.get("lines_up", []):
        shown = [by_id[i] for i in item.get("fact_ids", []) if i in by_id]
        if shown:
            lines_up.append({**item, "facts": shown})
    return {
        "lines_up": lines_up,
        "not_in_profile": vetting.get("not_in_profile", []),
        "ask_them": vetting.get("ask_them", []),
    }
