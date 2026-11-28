"""Milestone 6.5: "How does this line up with me?" cites both sides and never rates the person."""

import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import state as state_module
import user_profile.api as profile_api
from persistence.migrate import migrate
from persistence.repos.job_interpretation_repo import JobInterpretationRepo
from user_profile.vetting import (
    VettingError,
    present,
    profile_hash,
    run_vetting,
    validate,
    where_and_level,
)

SPANS = {
    "span_1": "Software Engineer, New Grad\nSan Jose, CA",
    "span_2": "You will build backend services in Python and SQL. Experience with Kubernetes is a plus.",
    "span_3": "Our team works on payments infrastructure. Hybrid schedule details shared during interviews.",
}
FACT_IDS = {1, 2, 3}


def lines(**kw):
    base = {"lines_up": [], "not_in_profile": [], "ask_them": []}
    base.update(kw)
    return base


# ------------------------------------------------------------
# Validator
# ------------------------------------------------------------

def test_keeps_items_citing_real_spans_and_facts():
    out, dropped = validate(
        lines(
            lines_up=[{"span_id": "span_2", "quote": "backend services in Python", "fact_ids": [1, 2], "note": "Your resume lists Python."}],
            not_in_profile=[{"span_id": "span_2", "quote": "Experience with Kubernetes is a plus.", "note": "Kubernetes is not in your profile."}],
            ask_them=[{"span_id": "span_3", "quote": "Hybrid schedule details shared during interviews", "question": "How many days a week are in the office?"}],
        ),
        SPANS,
        FACT_IDS,
    )
    assert [i["quote"] for i in out["lines_up"]] == ["backend services in Python"]
    assert out["lines_up"][0]["fact_ids"] == [1, 2]
    assert len(out["not_in_profile"]) == 1 and len(out["ask_them"]) == 1
    assert dropped == []


@pytest.mark.parametrize(
    "item,reason",
    [
        ({"span_id": "span_9", "quote": "Python", "fact_ids": [1], "note": "x"}, "unknown span"),
        ({"span_id": "span_2", "quote": "Rust and Go", "fact_ids": [1], "note": "x"}, "quote not in"),
        ({"span_id": "span_2", "quote": "Python", "fact_ids": [99], "note": "x"}, "without a real profile fact"),
        ({"span_id": "span_2", "quote": "Python", "fact_ids": [], "note": "x"}, "without a real profile fact"),
        ({"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": "You are a strong fit."}, "judging"),
        ({"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": "A 90% match."}, "judging"),
        ({"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": "You should apply."}, "judging"),
    ],
)
def test_drops_lines_up_items_that_break_a_rule(item, reason):
    out, dropped = validate(lines(lines_up=[item]), SPANS, FACT_IDS)
    assert out["lines_up"] == []
    assert reason in dropped[0]


@pytest.mark.parametrize("note", ["You lack Kubernetes.", "Unlikely to be qualified here.", "Not a good candidate for this."])
def test_gap_notes_must_be_neutral(note):
    out, _ = validate(
        lines(not_in_profile=[{"span_id": "span_2", "quote": "Kubernetes", "note": note}]), SPANS, FACT_IDS
    )
    assert out["not_in_profile"] == []


def test_questions_must_be_questions():
    out, dropped = validate(
        lines(ask_them=[{"span_id": "span_3", "quote": "Hybrid schedule", "question": "Ask about the schedule."}]),
        SPANS,
        FACT_IDS,
    )
    assert out["ask_them"] == [] and "question mark" in dropped[0]


def test_quotes_may_use_the_postings_own_words():
    # "strong" in the posting is fine; only our notes are checked.
    spans = {"span_1": "We want strong communication skills."}
    out, _ = validate(
        lines(lines_up=[{"span_id": "span_1", "quote": "strong communication skills", "fact_ids": [1], "note": "Your resume mentions leading a team."}]),
        spans,
        {1},
    )
    assert len(out["lines_up"]) == 1


def test_duplicate_quotes_collapse():
    item = {"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": "x"}
    out, _ = validate(lines(lines_up=[item, dict(item)]), SPANS, FACT_IDS)
    assert len(out["lines_up"]) == 1


@pytest.mark.parametrize("raw", [None, [], {"lines_up": "x"}])
def test_wrong_shape_is_an_error(raw):
    with pytest.raises(VettingError):
        validate(raw, SPANS, FACT_IDS)


def test_run_needs_confirmed_facts():
    with pytest.raises(VettingError, match="no confirmed facts"):
        run_vetting({}, SPANS, [], {}, lambda **k: {})


def test_run_retries_once_then_validates():
    calls = []

    def generate(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"nope": 1}
        return lines(lines_up=[{"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": "Python is on your resume."}])

    facts = [{"id": 1, "kind": "skill", "text": "Python", "from": "resume"}]
    out, _ = run_vetting({"RoleSummary": {"summary_text": "x"}}, SPANS, facts, {}, generate)
    assert len(calls) == 2 and len(out["lines_up"]) == 1
    prompt = calls[0]["system_prompt"].lower()
    assert "never judge" in prompt and "never rate the person" in prompt


# ------------------------------------------------------------
# Where and level (no AI)
# ------------------------------------------------------------

def test_where_and_level_uses_preferences():
    prefs = {"location": ["South Bay"], "level": ["intern", "entry"]}
    out = where_and_level("Software Engineer, New Grad", "San Jose, CA", prefs)
    assert [(i["kind"], i["matches"]) for i in out] == [("place", True), ("level", True)]
    out = where_and_level("Senior Software Engineer", "New York, NY", prefs)
    assert [(i["kind"], i["matches"]) for i in out] == [("place", False), ("level", False)]
    assert "isn't one of your places" in out[0]["text"]


def test_where_and_level_says_nothing_without_preferences():
    assert where_and_level("Senior Engineer", "SF", {}) == []


# ------------------------------------------------------------
# Presenting
# ------------------------------------------------------------

def test_deleted_facts_disappear_from_saved_comparisons():
    vetting = lines(lines_up=[
        {"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": "a"},
        {"span_id": "span_2", "quote": "SQL", "fact_ids": [2, 3], "note": "b"},
    ])
    facts = [{"id": 3, "kind": "skill", "text": "SQL", "from": "resume"}]
    shown = present(vetting, facts, SPANS)
    assert [i["quote"] for i in shown["lines_up"]] == ["SQL"]
    assert [f["id"] for f in shown["lines_up"][0]["facts"]] == [3]


def test_profile_hash_changes_with_facts_or_preferences():
    facts = [{"id": 1, "kind": "skill", "text": "Python"}]
    h = profile_hash(facts, {})
    assert h != profile_hash(facts + [{"id": 2, "kind": "skill", "text": "SQL"}], {})
    assert h != profile_hash(facts, {"level": ["entry"]})


# ------------------------------------------------------------
# API
# ------------------------------------------------------------

JOB = "greenhouse:acme:1"


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite3"
    migrate(str(db))
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (provider, external_id, provider_job_key, company, title, location_raw, url, discovered_at) "
        "VALUES ('greenhouse', '1', ?, 'Acme', 'Software Engineer, New Grad', 'San Jose, CA', 'https://x', 'now')",
        (JOB,),
    )
    conn.execute(
        "INSERT INTO profile_sources (kind, label, file_path, extracted_text, added_at) VALUES ('resume', 'r.pdf', '/x', 't', 'now')"
    )
    for text, status in (("Python", "confirmed"), ("SQL", "confirmed"), ("Rust", "proposed")):
        conn.execute(
            "INSERT INTO profile_facts (source_id, kind, text, status, created_at, updated_at) VALUES (1, 'skill', ?, ?, 'now', 'now')",
            (text, status),
        )
    conn.execute("INSERT INTO profile_preferences (kind, value, updated_at) VALUES ('location', 'South Bay', 'now')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(state_module, "DB_PATH", str(db))
    app = FastAPI()
    app.include_router(profile_api.router)
    c = TestClient(app)
    c.db = db
    c.calls = []

    def fake_generate(**kwargs):
        c.calls.append(kwargs)
        return lines(
            lines_up=[{"span_id": "span_2", "quote": "Python and SQL", "fact_ids": [1, 2], "note": "Both are on your resume."}],
            not_in_profile=[{"span_id": "span_2", "quote": "Kubernetes", "note": "Kubernetes is not in your profile."}],
            ask_them=[{"span_id": "span_3", "quote": "Hybrid schedule details", "question": "Which days are in the office?"}],
        )

    monkeypatch.setattr(profile_api, "_generate", lambda: fake_generate)
    return c


def summarize(client):
    conn = sqlite3.connect(client.db)
    JobInterpretationRepo(conn).save_interpretation(JOB, {"RoleSummary": {"summary_text": "Backend role."}}, "test", SPANS)
    conn.close()


def test_get_never_runs_the_model(client):
    body = client.get("/api/profile/vetting", params={"job_id": JOB}).json()
    assert body["vetting"] is None and body["has_summary"] is False and body["has_profile"] is True
    assert body["where_and_level"][0]["matches"] is True  # San Jose is in the South Bay
    assert client.calls == []


def test_needs_consent_and_a_summary(client):
    assert client.post("/api/profile/vetting", json={"job_id": JOB}).status_code == 400
    res = client.post("/api/profile/vetting", json={"job_id": JOB, "consent": True})
    assert res.status_code == 400 and "Summarize" in res.json()["detail"]
    assert client.calls == []


def test_run_store_and_reuse(client):
    summarize(client)
    body = client.post("/api/profile/vetting", json={"job_id": JOB, "consent": True}).json()
    assert [f["text"] for f in body["vetting"]["lines_up"][0]["facts"]] == ["Python", "SQL"]
    assert body["vetting"]["not_in_profile"][0]["quote"] == "Kubernetes"
    assert body["profile_changed"] is False
    # Only confirmed facts are sent.
    sent = json.loads(client.calls[0]["user_prompt"])
    assert [f["text"] for f in sent["profile_facts"]] == ["Python", "SQL"]

    again = client.get("/api/profile/vetting", params={"job_id": JOB}).json()
    assert again["vetting"] == body["vetting"]
    assert len(client.calls) == 1  # reopening doesn't re-run


def test_profile_change_is_flagged(client):
    summarize(client)
    client.post("/api/profile/vetting", json={"job_id": JOB, "consent": True})
    client.put("/api/profile/skills", json={"skills": ["Go"]})
    assert client.get("/api/profile/vetting", params={"job_id": JOB}).json()["profile_changed"] is True


def test_new_summary_clears_the_comparison(client):
    summarize(client)
    client.post("/api/profile/vetting", json={"job_id": JOB, "consent": True})
    summarize(client)  # summarized again: spans may differ
    assert client.get("/api/profile/vetting", params={"job_id": JOB}).json()["vetting"] is None


def test_unknown_job(client):
    assert client.get("/api/profile/vetting", params={"job_id": "nope"}).status_code == 404


def test_quotes_match_despite_curly_apostrophes_and_dashes():
    spans = {"span_1": "As a developer, you’ll own our integrations — end to end."}
    out, _ = validate(
        lines(not_in_profile=[{"span_id": "span_1", "quote": "you'll own our integrations - end to end", "note": "Not in your profile."}]),
        spans,
        set(),
    )
    assert len(out["not_in_profile"]) == 1


@pytest.mark.parametrize("note", ["SQL skill indicates expertise.", "Shows proficiency in Python.", "Expert in dbt."])
def test_notes_say_what_the_profile_shows_not_how_good(note):
    out, _ = validate(
        lines(lines_up=[{"span_id": "span_2", "quote": "Python", "fact_ids": [1], "note": note}]), SPANS, FACT_IDS
    )
    assert out["lines_up"] == []
