"""Milestone 6.7: tailored drafts use only confirmed facts; nothing is invented."""

import io
import json
import sqlite3
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import state as state_module
import user_profile.api as profile_api
from persistence.migrate import migrate
from persistence.repos.job_interpretation_repo import JobInterpretationRepo
from user_profile.tailor import (
    TailorError,
    check_draft,
    letter_text,
    make_draft,
    resume_text,
    to_docx,
    to_pdf,
    unsupported_words,
)

FACTS = [
    {"id": 1, "kind": "title", "text": "Software Developer", "quote": "Software Developer", "from": "resume"},
    {"id": 2, "kind": "title", "text": "Swim Instructor at Menlo Swim & Sport (2018 - Present)", "quote": "", "from": "resume"},
    {"id": 3, "kind": "skill", "text": "Python", "quote": "Python", "from": "resume"},
    {"id": 4, "kind": "skill", "text": "SQL", "quote": "SQL", "from": "resume"},
    {"id": 5, "kind": "achievement", "text": "Led development of hour tracking application for City of Morgan Hill",
     "quote": "Led a team tasked with developing an hour tracking application with reporting capabilities for the City of Morgan Hill.", "from": "resume"},
    {"id": 6, "kind": "achievement", "text": "Analyzed large-scale Yelp data",
     "quote": "Analyzed large-scale Yelp data to identify trends in user reviews across different cities.", "from": "resume"},
    {"id": 7, "kind": "education", "text": "B.S. Business Administration, San Jose State University (2017)", "quote": "", "from": "resume"},
]
SPANS = {
    "span_1": "Software Engineer, New Grad",
    "span_2": "You will build internal tools in Python and work with our data platform team on reporting.",
}
JOB = {"title": "Software Engineer, New Grad", "company": "Acme"}


def draft(**over):
    base = {
        "resume": {
            "summary": {"text": "Software developer who has worked with Python and SQL.", "fact_ids": [1, 3, 4]},
            "selected_work": [
                {"text": "Led a team developing an hour tracking application with reporting for the City of Morgan Hill", "fact_ids": [5]},
                {"text": "Analyzed large-scale Yelp data to identify trends in user reviews", "fact_ids": [6]},
            ],
            "experience_ids": [1],
            "skill_ids": [3, 4],
            "education_ids": [7],
        },
        "cover_letter": [
            {"text": "The role asks for building internal tools in Python. I have built an hour tracking application with reporting for the City of Morgan Hill.",
             "fact_ids": [5, 3], "span_ids": ["span_2"]},
        ],
    }
    base.update(over)
    return base


# ------------------------------------------------------------
# Checker
# ------------------------------------------------------------

def test_a_faithful_draft_passes_intact():
    out, dropped = check_draft(draft(), FACTS, SPANS, JOB)
    assert dropped == []
    assert len(out["resume"]["selected_work"]) == 2
    assert out["resume"]["experience_ids"] == [1]
    assert len(out["cover_letter"]) == 1


@pytest.mark.parametrize(
    "text,reason",
    [
        ("Built Kubernetes services for the City of Morgan Hill", "kubernetes"),
        ("Led a team of 12 developing an hour tracking application", "12"),
        ("Led development at Google of hour tracking application", "google"),
        ("Expert in leading development of hour tracking application", "judging"),
        ("Passionately led development of hour tracking application", "judging"),
    ],
)
def test_invented_skills_employers_numbers_and_puffery_are_dropped(text, reason):
    d = draft()
    d["resume"]["selected_work"] = [{"text": text, "fact_ids": [5]}]
    out, dropped = check_draft(d, FACTS, SPANS, JOB)
    assert out["resume"]["selected_work"] == []
    assert reason in dropped[0].lower()


def test_lines_must_cite_facts():
    d = draft()
    d["resume"]["selected_work"] = [{"text": "Analyzed large-scale Yelp data", "fact_ids": []}]
    out, dropped = check_draft(d, FACTS, SPANS, JOB)
    assert out["resume"]["selected_work"] == [] and "no profile fact" in dropped[0]


def test_a_bullet_cannot_borrow_words_from_a_fact_it_doesnt_cite():
    d = draft()
    # "Yelp" is in fact 6, but the bullet only cites fact 5.
    d["resume"]["selected_work"] = [{"text": "Led development of hour tracking application with Yelp data", "fact_ids": [5]}]
    out, _ = check_draft(d, FACTS, SPANS, JOB)
    assert out["resume"]["selected_work"] == []


def test_verbatim_sections_only_take_facts_of_the_right_kind():
    d = draft()
    d["resume"]["experience_ids"] = [1, 3, 99]  # 3 is a skill, 99 doesn't exist
    d["resume"]["skill_ids"] = [3, 1]           # 1 is a title
    out, _ = check_draft(d, FACTS, SPANS, JOB)
    assert out["resume"]["experience_ids"] == [1]
    assert out["resume"]["skill_ids"] == [3]


def test_letter_sentences_about_me_cannot_use_posting_words():
    d = draft(cover_letter=[{
        "text": "I have worked with data platform teams on reporting.",  # "platform" only in the posting
        "fact_ids": [5], "span_ids": ["span_2"],
    }])
    out, dropped = check_draft(d, FACTS, SPANS, JOB)
    assert out["cover_letter"] == [] and "platform" in dropped[0]


def test_letter_sentences_about_the_role_can_use_posting_words():
    d = draft(cover_letter=[{
        "text": "The role works with the data platform team on reporting. I led development of an hour tracking application with reporting.",
        "fact_ids": [5], "span_ids": ["span_2"],
    }])
    out, _ = check_draft(d, FACTS, SPANS, JOB)
    assert len(out["cover_letter"]) == 1


def test_letter_feelings_are_dropped():
    d = draft(cover_letter=[{"text": "I am excited to apply.", "fact_ids": [1], "span_ids": []}])
    out, _ = check_draft(d, FACTS, SPANS, JOB)
    assert out["cover_letter"] == []


def test_nothing_usable_is_an_error():
    bad = {"resume": {"selected_work": [{"text": "Wrote Rust", "fact_ids": [5]}]}, "cover_letter": []}
    with pytest.raises(TailorError):
        check_draft(bad, FACTS, SPANS, JOB)


def test_plural_and_tense_variants_of_fact_words_are_fine():
    assert unsupported_words("Analyzed reviews across cities", {"analyzed", "review", "city", "cities"}) == []


def test_make_draft_needs_facts_and_summary():
    with pytest.raises(TailorError, match="no confirmed facts"):
        make_draft(JOB, {"x": 1}, SPANS, [], None, lambda **k: {})
    with pytest.raises(TailorError, match="Summarize"):
        make_draft(JOB, None, SPANS, FACTS, None, lambda **k: {})


def test_prompt_never_contains_contact_details():
    calls = []

    def gen(**kw):
        calls.append(kw)
        return draft()

    make_draft(JOB, {"RoleSummary": {"summary_text": "x"}}, SPANS, FACTS, None, gen)
    sent = calls[0]["user_prompt"] + calls[0]["system_prompt"]
    assert "@" not in sent and "phone" not in sent.lower()


# ------------------------------------------------------------
# Text and exports
# ------------------------------------------------------------

CONTACT = {"name": "Jordan Lee", "email": "jordan@example.com", "phone": "", "location": "San Jose, CA", "links": ""}


def test_resume_text_shows_verbatim_facts_and_contact():
    out, _ = check_draft(draft(), FACTS, SPANS, JOB)
    text = resume_text(out, FACTS, CONTACT)
    assert text.splitlines()[0] == "# Jordan Lee"
    assert "jordan@example.com · San Jose, CA" in text
    assert "- Software Developer" in text
    assert "Python · SQL" in text
    assert "Swim Instructor" not in text  # not chosen for this job


def test_letter_uses_a_fixed_greeting_and_sign_off():
    out, _ = check_draft(draft(), FACTS, SPANS, JOB)
    text = letter_text(out, JOB, CONTACT)
    assert "Dear Acme hiring team," in text
    assert text.rstrip().endswith("Sincerely,\nJordan Lee")


def test_docx_export_is_a_word_document():
    data = to_docx("# Jordan Lee\n## Skills\n- Python & SQL <3")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode()
        assert "[Content_Types].xml" in z.namelist()
    assert "Jordan Lee" in xml and "Python &amp; SQL &lt;3" in xml


def test_pdf_export_contains_the_text():
    import pymupdf

    data = to_pdf("# Jordan Lee\n## Selected work\n- Analyzed large-scale Yelp data\nThank you.")
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        text = "".join(p.get_text() for p in doc)
    assert data.startswith(b"%PDF") and "Analyzed large-scale Yelp data" in text


# ------------------------------------------------------------
# API
# ------------------------------------------------------------

JOB_ID = "greenhouse:acme:1"


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = tmp_path / "db.sqlite3"
    migrate(str(db))
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO jobs (provider, external_id, provider_job_key, company, title, location_raw, url, discovered_at) "
        "VALUES ('greenhouse', '1', ?, 'Acme', 'Software Engineer, New Grad', 'San Jose, CA', 'https://x', 'now')",
        (JOB_ID,),
    )
    conn.execute("INSERT INTO profile_sources (kind, label, file_path, extracted_text, added_at) VALUES ('resume', 'r.pdf', '/x', 't', 'now')")
    for f in FACTS:
        conn.execute(
            "INSERT INTO profile_facts (id, source_id, kind, text, quote, status, created_at, updated_at) VALUES (?, 1, ?, ?, ?, 'confirmed', 'now', 'now')",
            (f["id"], f["kind"], f["text"], f["quote"]),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr(state_module, "DB_PATH", str(db))
    app = FastAPI()
    app.include_router(profile_api.router)
    c = TestClient(app)
    c.db = db
    c.calls = []

    def fake(**kw):
        c.calls.append(kw)
        return draft()

    monkeypatch.setattr(profile_api, "_generate", lambda: fake)
    return c


def summarize(c):
    conn = sqlite3.connect(c.db)
    JobInterpretationRepo(conn).save_interpretation(JOB_ID, {"RoleSummary": {"summary_text": "x"}}, "t", SPANS)
    conn.close()


def test_needs_consent_and_a_summary(client):
    assert client.post("/api/profile/tailored", json={"job_id": JOB_ID}).status_code == 400
    res = client.post("/api/profile/tailored", json={"job_id": JOB_ID, "consent": True})
    assert res.status_code == 400 and "Summarize" in res.json()["detail"]
    assert client.calls == []


def test_tailor_edit_export_flow(client):
    summarize(client)
    client.put("/api/profile/contact", json={"name": "Jordan Lee", "email": "jordan@example.com"})
    body = client.post("/api/profile/tailored", json={"job_id": JOB_ID, "consent": True}).json()
    d = body["draft"]
    assert d["resume_text"].startswith("# Jordan Lee")
    assert "jordan@example.com" not in json.dumps(client.calls)  # contact never sent
    assert d["sources"]["selected_work"][0]["facts"][0]["id"] == 5
    assert d["gaps"] == [] and body["has_comparison"] is False

    edited = d["resume_text"] + "\n- A line I wrote myself"
    saved = client.put(f"/api/profile/tailored/{d['id']}", json={"resume_text": edited}).json()["draft"]
    assert saved["resume_text"] == edited and saved["resume_edited"] is True

    docx = client.get(f"/api/profile/tailored/{d['id']}/export", params={"doc": "resume", "fmt": "docx"})
    assert docx.status_code == 200 and "Jordan-Lee-Acme-Resume.docx" in docx.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(docx.content)) as z:
        assert "A line I wrote myself" in z.read("word/document.xml").decode()
    pdf = client.get(f"/api/profile/tailored/{d['id']}/export", params={"doc": "letter", "fmt": "pdf"})
    assert pdf.content.startswith(b"%PDF")

    reset = client.put(f"/api/profile/tailored/{d['id']}", json={"reset": True}).json()["draft"]
    assert reset["resume_edited"] is False


def test_gaps_come_from_the_comparison(client):
    summarize(client)
    conn = sqlite3.connect(client.db)
    conn.execute(
        "INSERT INTO role_vettings (job_id, profile_hash, vetting_json, created_at) VALUES (?, 'h', ?, 'now')",
        (JOB_ID, json.dumps({"lines_up": [], "not_in_profile": [{"span_id": "span_2", "quote": "data platform", "note": "Not in your profile."}], "ask_them": []})),
    )
    conn.commit()
    conn.close()
    body = client.post("/api/profile/tailored", json={"job_id": JOB_ID, "consent": True}).json()
    assert body["draft"]["gaps"] == [{"quote": "data platform", "note": "Not in your profile."}]


def test_versions_are_kept_and_get_never_runs_the_model(client):
    summarize(client)
    client.post("/api/profile/tailored", json={"job_id": JOB_ID, "consent": True})
    client.post("/api/profile/tailored", json={"job_id": JOB_ID, "consent": True})
    calls = len(client.calls)
    got = client.get("/api/profile/tailored", params={"job_id": JOB_ID}).json()
    assert got["versions"] == 2 and len(client.calls) == calls
    client.delete("/api/profile/tailored", params={"job_id": JOB_ID})
    assert client.get("/api/profile/tailored", params={"job_id": JOB_ID}).json()["draft"] is None


def test_deleted_facts_leave_unedited_drafts(client):
    summarize(client)
    client.post("/api/profile/tailored", json={"job_id": JOB_ID, "consent": True})
    conn = sqlite3.connect(client.db)
    conn.execute("DELETE FROM profile_facts WHERE id = 3")  # Python
    conn.commit()
    conn.close()
    text = client.get("/api/profile/tailored", params={"job_id": JOB_ID}).json()["draft"]["resume_text"]
    assert "Python ·" not in text and "SQL" in text


def test_dropped_lines_get_one_corrective_retry_and_the_better_draft_wins():
    calls = []
    bad = draft()
    bad["resume"]["selected_work"] = [{"text": "Led a team of 12 on Kubernetes", "fact_ids": [5]}]
    bad["cover_letter"] = []

    def gen(**kw):
        calls.append(kw)
        return bad if len(calls) == 1 else draft()

    out, dropped = make_draft(JOB, {"RoleSummary": {"summary_text": "x"}}, SPANS, FACTS, None, gen)
    assert len(calls) == 2
    assert "were removed" in calls[1]["user_prompt"] and "kubernetes" in calls[1]["user_prompt"].lower()
    assert len(out["cover_letter"]) == 1 and len(out["resume"]["selected_work"]) == 2


def test_a_clean_first_draft_is_not_retried():
    calls = []

    def gen(**kw):
        calls.append(kw)
        return draft()

    make_draft(JOB, {"RoleSummary": {"summary_text": "x"}}, SPANS, FACTS, None, gen)
    assert len(calls) == 1


def test_an_empty_letter_says_so():
    out, _ = check_draft(draft(cover_letter=[]), FACTS, SPANS, JOB)
    assert "Write your paragraphs here" in letter_text(out, JOB, CONTACT)


def test_only_failing_sentences_are_removed_from_a_paragraph():
    d = draft(cover_letter=[{
        "text": "The role builds internal tools in Python (span_2). I have 8 years of platform work. "
                "I led development of an hour tracking application with reporting.",
        "fact_ids": [5], "span_ids": ["span_2"],
    }])
    out, dropped = check_draft(d, FACTS, SPANS, JOB)
    assert out["cover_letter"][0]["text"] == (
        "The role builds internal tools in Python. I led development of an hour tracking application with reporting."
    )
    assert any("8" in r for r in dropped)
