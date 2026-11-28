-- Milestone 6.5: "How does this line up with me?", one per job.
-- Replaced when the user runs it again. profile_hash tells the UI the
-- profile has changed since, so the user can choose to compare again.
CREATE TABLE role_vettings (
    job_id TEXT PRIMARY KEY,
    profile_hash TEXT NOT NULL,
    vetting_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
