-- Milestone 6.7: tailored resume and cover letter drafts, one row per
-- "Tailor for this job" run. draft_json is the checked draft with the
-- profile facts each line came from; resume_text / letter_text hold the
-- user's edits (NULL until they edit). Kept until the user deletes them.
CREATE TABLE tailored_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    draft_json TEXT NOT NULL,
    resume_text TEXT,
    letter_text TEXT,
    profile_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_tailored_documents_job ON tailored_documents(job_id);

-- Name and contact lines for the top of documents. Stored on this computer
-- and added to documents locally; never sent to the AI service.
CREATE TABLE profile_contact (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    links TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
