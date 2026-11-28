"""The local MCP server: off by default, read-only, confirmed facts only, no contact details."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import state as state_module
import user_profile.api as profile_api
from letsappli_mcp.server import Store, handle
from persistence.migrate import migrate
from persistence.repos.job_interpretation_repo import JobInterpretationRepo

ROOT = Path(__file__).resolve().parents[2]
JOB = "greenhouse:roku:1"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "db.sqlite3"
    migrate(str(path))
    c = sqlite3.connect(path)
    c.execute(
        "INSERT INTO jobs (provider, external_id, provider_job_key, company, title, location_raw, url, discovered_at) "
        "VALUES ('greenhouse', '1', ?, 'Roku', 'Software Engineer Intern', 'San Jose, California', 'https://x', 'now')",
        (JOB,),
    )
    c.execute("INSERT INTO profile_sources (kind, label, file_path, extracted_text, added_at) VALUES ('resume', 'r.pdf', '/x', 't', 'now')")
    for kind, text, status in [
        ("title", "Software Developer", "confirmed"),
        ("skill", "Python", "confirmed"),
        ("skill", "Rust", "proposed"),
        ("skill", "Go", "rejected"),
    ]:
        c.execute(
            "INSERT INTO profile_facts (source_id, kind, text, status, created_at, updated_at) VALUES (1, ?, ?, ?, 'now', 'now')",
            (kind, text, status),
        )
    c.execute("INSERT INTO profile_preferences (kind, value, updated_at) VALUES ('location', 'South Bay', 'now')")
    c.execute(
        "INSERT INTO profile_contact (id, name, email, phone, location, links, updated_at) "
        "VALUES (1, 'Christine Example', 'chris@example.com', '408-555-0100', 'San Jose, CA', '', 'now')"
    )
    c.execute(
        "INSERT INTO saved_searches (name, role, location, company, new_since, created_at) "
        "VALUES ('Software Developer · South Bay', 'software developer', 'South Bay', '', '', 'now')"
    )
    c.execute("INSERT INTO job_user_state (job_id, state, updated_at) VALUES (?, 'saved', 'now')", (JOB,))
    c.commit()
    JobInterpretationRepo(c).save_interpretation(
        JOB,
        {"RoleSummary": {"summary_text": "Build TV apps."}, "RequirementsAnalysis": {"explicit_requirements": [{"requirement_text": "Python", "modality": "required"}]}},
        "t",
        {"span_1": "Python"},
    )
    c.execute(
        "INSERT INTO tailored_documents (job_id, draft_json, resume_text, letter_text, profile_hash, created_at, updated_at) "
        "VALUES (?, ?, ?, NULL, 'h', 'now', 'now')",
        (JOB, json.dumps({"resume": {}, "cover_letter": []}), "# Christine Example\nchris@example.com · 408-555-0100\n## Skills\nPython"),
    )
    c.commit()
    c.close()
    return str(path)


def turn_on(db, value="on"):
    c = sqlite3.connect(db)
    c.execute("INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES ('outside_ai_access', ?, 'now')", (value,))
    c.commit()
    c.close()


def call(db, name, args=None, msg_id=1):
    reply = handle({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}, Store(db))
    return reply["result"]


def test_initialize_and_list_tools(db):
    init = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}, Store(db))
    assert init["result"]["serverInfo"]["name"] == "letsappli"
    assert "tools" in init["result"]["capabilities"]
    tools = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, Store(db))["result"]["tools"]
    assert {t["name"] for t in tools} == {"get_profile", "list_saved_searches", "search_jobs", "list_my_jobs", "get_job", "get_tailored_drafts"}
    assert all(t["annotations"]["readOnlyHint"] for t in tools)


def test_notifications_get_no_reply(db):
    assert handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, Store(db)) is None


def test_everything_is_off_until_the_user_turns_it_on(db):
    for name in ("get_profile", "search_jobs", "list_my_jobs"):
        r = call(db, name)
        assert r["isError"] is True and "turned off" in r["content"][0]["text"]
    turn_on(db, "off")
    assert call(db, "get_profile")["isError"] is True


def test_profile_has_only_confirmed_facts_and_no_contact(db):
    turn_on(db)
    r = call(db, "get_profile")
    p = r["structuredContent"]
    assert [s["text"] for s in p["skills"]] == ["Python"]
    assert p["roles"][0]["text"] == "Software Developer"
    assert p["preferences"]["location"] == ["South Bay"]
    blob = json.dumps(r)
    assert "chris@example.com" not in blob and "Christine Example" not in blob and "555" not in blob


def test_search_saved_and_my_jobs(db):
    turn_on(db)
    found = call(db, "search_jobs", {"keyword": "software", "places": ["South Bay"]})["structuredContent"]
    # The job is saved, so the feed (undecided roles only) leaves it out.
    assert found["total_open_matches"] == 0
    mine = call(db, "list_my_jobs")["structuredContent"]["jobs"]
    assert [(j["company"], j["status"]) for j in mine] == [("Roku", "saved")]
    searches = call(db, "list_saved_searches")["structuredContent"]["saved_searches"]
    assert searches[0]["places"] == ["South Bay"]


def test_get_job_and_redacted_drafts(db):
    turn_on(db)
    job = call(db, "get_job", {"job_id": JOB})["structuredContent"]
    assert job["summary"]["requirements"][0]["text"] == "Python"
    assert job["has_tailored_drafts"] is True
    drafts = call(db, "get_tailored_drafts", {"job_id": JOB})
    text = drafts["structuredContent"]["resume"]
    assert "Christine Example" not in text and "chris@example.com" not in text and "408-555-0100" not in text
    assert "[Your name]" in text and "[email]" in text


def test_bad_requests_are_tool_errors_not_crashes(db):
    turn_on(db)
    assert call(db, "get_job", {"job_id": "nope"})["isError"] is True
    assert call(db, "get_job", {})["isError"] is True
    assert call(db, "list_my_jobs", {"state": "hired"})["isError"] is True
    bad = handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "drop_tables"}}, Store(db))
    assert bad["error"]["code"] == -32602


def test_database_is_opened_read_only(db):
    conn = Store(db).connect()
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM jobs")
    conn.close()


def test_stdio_round_trip(db):
    turn_on(db)
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_profile", "arguments": {}}},
    ]
    proc = subprocess.run(
        [str(ROOT / "scripts" / "letsappli-mcp")],
        input="\n".join(json.dumps(m) for m in messages) + "\n",
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "DB_PATH": db, "LETSAPPLI_PYTHON": sys.executable},
        timeout=60,
    )
    replies = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
    assert [r["id"] for r in replies] == [1, 2]
    assert replies[1]["result"]["structuredContent"]["skills"][0]["text"] == "Python"


def test_profile_switch_api(db, monkeypatch):
    monkeypatch.setattr(state_module, "DB_PATH", db)
    app = FastAPI()
    app.include_router(profile_api.router)
    c = TestClient(app)
    got = c.get("/api/profile/outside-ai").json()
    assert got["enabled"] is False
    assert "claude mcp add letsappli" in got["setup"]["claude_code_command"]
    assert got["setup"]["claude_desktop_config"]["mcpServers"]["letsappli"]["env"]["DB_PATH"].endswith("db.sqlite3")
    assert c.put("/api/profile/outside-ai", json={"enabled": True}).json()["enabled"] is True
    assert call(db, "get_profile").get("isError") is not True
