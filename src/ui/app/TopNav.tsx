import React from "react";

export type AppView = "today" | "feed" | "saved" | "profile";

const TABS: { view: AppView; label: string }[] = [
  { view: "today", label: "Today" },
  { view: "feed", label: "Search" },
  { view: "saved", label: "Saved jobs" },
  { view: "profile", label: "Profile" },
];

/** The same navigation on every page. */
export function TopNav({ current, onNavigate }: { current: AppView; onNavigate: (view: AppView) => void }) {
  return (
    <nav style={bar} aria-label="Main">
      {TABS.map((t) =>
        t.view === current ? (
          <span key={t.view} style={{ ...tab, ...tabActive }} aria-current="page">
            {t.label}
          </span>
        ) : (
          <button key={t.view} style={tab} onClick={() => onNavigate(t.view)}>
            {t.label}
          </button>
        ),
      )}
    </nav>
  );
}

const bar: React.CSSProperties = {
  display: "flex",
  gap: 6,
  padding: "14px 24px",
  borderBottom: "1px solid #eee",
  background: "#fff",
  flexShrink: 0,
};
const tab: React.CSSProperties = {
  border: "1px solid transparent",
  background: "transparent",
  borderRadius: 8,
  padding: "6px 12px",
  fontSize: 14,
  fontWeight: 600,
  color: "#4b5563",
  cursor: "pointer",
};
const tabActive: React.CSSProperties = { background: "#f0f7ff", borderColor: "#dbe7f7", color: "#111827" };
