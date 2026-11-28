-- Small app-wide settings. First use: "outside_ai_access" ('on' / 'off'),
-- the user's switch for letting their own AI apps (via the local MCP server)
-- read their profile and jobs. Off unless the user turns it on.
CREATE TABLE app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
