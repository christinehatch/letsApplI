import React, { useCallback, useEffect, useMemo, useState } from "react";

/**
 * Milestone 6.4 — the Search sidebar: your saved searches first, then
 * clearly labelled filters that start from your profile's places and levels.
 */

export type SearchFilters = {
  role: string;
  location: string; // several places separated by ";"
  company: string;
  levels: string[];
};

type SavedSearch = {
  id: number;
  name: string;
  role: string;
  location: string;
  company: string;
  open_count: number;
  new_count: number;
};

const LEVELS: [string, string][] = [
  ["intern", "Intern"],
  ["entry", "Entry"],
  ["mid", "Mid"],
  ["senior", "Senior"],
  ["staff", "Staff"],
  ["principal", "Principal"],
  ["manager", "Manager"],
  ["director", "Director"],
];

const PLACE_PICKS = ["South Bay", "Peninsula", "SF Bay Area", "San Francisco", "East Bay", "Remote"];
const PROFILE_APPLIED_KEY = "letsappli.search.profileApplied";

const norm = (s: string) => s.trim().toLowerCase();
export const splitPlaces = (location: string) =>
  location
    .split(";")
    .map((p) => p.trim())
    .filter(Boolean);
const joinPlaces = (places: string[]) => places.join(";");
const sameSearch = (a: { role: string; location: string; company: string }, b: SearchFilters) =>
  norm(a.role) === norm(b.role) &&
  norm(splitPlaces(a.location).join(";")) === norm(splitPlaces(b.location).join(";")) &&
  norm(a.company) === norm(b.company);
const sameSet = (a: string[], b: string[]) =>
  a.length === b.length && a.every((x) => b.map(norm).includes(norm(x)));

export function SearchSidebar({
  apiUrl,
  filters,
  hasArea,
  onChange,
  onOpenProfile,
  onOpenToday,
}: {
  apiUrl: (path: string) => string;
  filters: SearchFilters;
  hasArea: boolean;
  onChange: (patch: Partial<SearchFilters>) => void;
  onOpenProfile: () => void;
  onOpenToday: () => void;
}) {
  const [searches, setSearches] = useState<SavedSearch[] | null>(null);
  const [loadedId, setLoadedId] = useState<number | null>(null);
  const [profileDefaults, setProfileDefaults] = useState<{ places: string[]; levels: string[] } | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadSearches = useCallback(async () => {
    try {
      const res = await fetch(apiUrl("/api/saved-searches"));
      if (!res.ok) throw new Error();
      setSearches((await res.json()).searches ?? []);
    } catch {
      setSearches([]);
    }
  }, [apiUrl]);

  useEffect(() => {
    loadSearches();
  }, [loadSearches]);

  // Start from the profile's places and levels the first time Search opens
  // with no filters (once per browser session, so clearing them sticks).
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(apiUrl("/api/profile"));
        if (!res.ok) return;
        const prefs = (await res.json()).preferences ?? {};
        const defaults = { places: prefs.location ?? [], levels: prefs.level ?? [] };
        if (cancelled) return;
        setProfileDefaults(defaults);
        const empty = !filters.role && !filters.location && !filters.company && filters.levels.length === 0 && !hasArea;
        let applied = false;
        try {
          applied = window.sessionStorage.getItem(PROFILE_APPLIED_KEY) === "1";
          window.sessionStorage.setItem(PROFILE_APPLIED_KEY, "1");
        } catch {
          /* storage unavailable */
        }
        if (empty && !applied && (defaults.places.length || defaults.levels.length)) {
          onChange({ location: joinPlaces(defaults.places), levels: defaults.levels });
        }
      } catch {
        /* profile unavailable: start empty */
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [apiUrl]);

  const places = splitPlaces(filters.location);
  const loaded = searches?.find((s) => s.id === loadedId) ?? null;
  const active = useMemo(
    () => (searches ?? []).find((s) => sameSearch(s, filters)) ?? null,
    [searches, filters],
  );
  const changedFromLoaded = loaded && !sameSearch(loaded, filters);
  const fromProfile =
    profileDefaults &&
    (profileDefaults.places.length > 0 || profileDefaults.levels.length > 0) &&
    sameSet(places, profileDefaults.places) &&
    sameSet(filters.levels, profileDefaults.levels);
  const hasSearch = Boolean(filters.role.trim() || places.length || filters.company.trim());

  const load = (s: SavedSearch) => {
    setLoadedId(s.id);
    setNote(null);
    onChange({ role: s.role, location: s.location, company: s.company });
  };

  const save = async (mode: "new" | "update") => {
    setError(null);
    setNote(null);
    try {
      const body = JSON.stringify({
        role: filters.role.trim(),
        location: joinPlaces(places),
        company: filters.company.trim(),
        include_existing: true,
      });
      const res =
        mode === "update" && loaded
          ? await fetch(apiUrl(`/api/saved-searches/${loaded.id}`), {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body,
            })
          : await fetch(apiUrl("/api/saved-searches"), {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body,
            });
      const data = await res.json().catch(() => null);
      if (res.status === 405) throw new Error("Restart bridge_server.py to update saved searches.");
      if (!res.ok) throw new Error(data?.detail || "Couldn't save this search.");
      setLoadedId(data.search.id);
      setNote(mode === "update" ? `Updated “${data.search.name}”.` : `Saved “${data.search.name}”.`);
      loadSearches();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save this search.");
    }
  };

  return (
    <aside style={side} aria-label="Search filters">
      <section style={sec0}>
        <h2 style={h5}>Your searches</h2>
        {searches === null ? (
          <div style={muted}>Loading…</div>
        ) : searches.length === 0 ? (
          <div style={muted}>None saved yet.</div>
        ) : (
          searches.map((s) => {
            const on = active?.id === s.id;
            return (
              <button key={s.id} type="button" onClick={() => load(s)} style={{ ...savedRow, ...(on ? savedOn : {}) }} aria-pressed={on}>
                <span style={{ fontWeight: 500, textAlign: "left", minWidth: 0 }}>{s.name}</span>
                <span style={s.new_count > 0 ? badge : countMuted} title={`${s.open_count} open`}>
                  {s.new_count > 0 ? `${s.new_count} new` : s.open_count}
                </span>
              </button>
            );
          })
        )}
        <button type="button" style={{ ...link, marginTop: 6 }} onClick={onOpenProfile}>
          + Suggestions from your profile
        </button>
      </section>

      <section style={sec}>
        <h2 style={h5}>Filters</h2>

        <Label htmlFor="search-keyword">Keyword</Label>
        <DebouncedInput
          id="search-keyword"
          value={filters.role}
          onCommit={(v) => onChange({ role: v })}
          placeholder="Role or company, e.g. software developer"
        />

        <Label>Places</Label>
        <PlacesInput places={places} onChange={(next) => onChange({ location: joinPlaces(next) })} />

        <Label>Level</Label>
        <div style={row}>
          {LEVELS.map(([value, label]) => {
            const on = filters.levels.includes(value);
            return (
              <button
                key={value}
                type="button"
                aria-pressed={on}
                onClick={() => onChange({ levels: on ? filters.levels.filter((l) => l !== value) : [...filters.levels, value] })}
                style={{ ...pill, ...(on ? pillOn : {}) }}
              >
                {label}
              </button>
            );
          })}
        </div>
        <div style={from}>
          {filters.levels.length === 0
            ? "All levels. "
            : "Titles that clearly say another level are hidden. "}
          {fromProfile ? (
            <>Places and levels are from your profile.</>
          ) : profileDefaults && (profileDefaults.places.length > 0 || profileDefaults.levels.length > 0) ? (
            <button
              type="button"
              style={link}
              onClick={() => onChange({ location: joinPlaces(profileDefaults.places), levels: profileDefaults.levels })}
            >
              Use my profile's places and levels
            </button>
          ) : null}
        </div>

        <Label htmlFor="search-company">Company</Label>
        <DebouncedInput
          id="search-company"
          value={filters.company}
          onCommit={(v) => onChange({ company: v })}
          placeholder="Any company"
        />

        {(hasSearch || filters.levels.length > 0) && (
          <button
            type="button"
            style={{ ...link, color: "#6b7280", marginTop: 10 }}
            onClick={() => {
              setLoadedId(null);
              onChange({ role: "", location: "", company: "", levels: [] });
            }}
          >
            Clear all filters
          </button>
        )}
      </section>

      <section style={sec}>
        {hasSearch && !active && (
          <button type="button" style={btnDark} onClick={() => save("new")}>
            Save as a new search
          </button>
        )}
        {changedFromLoaded && loaded && (
          <div style={{ ...muted, textAlign: "center", marginTop: 8 }}>
            Changed “{loaded.name}”.{" "}
            <button type="button" style={link} onClick={() => save("update")}>
              Update it
            </button>
          </div>
        )}
        {active && <div style={{ ...muted, textAlign: "center" }}>This is your saved search “{active.name}”.</div>}
        {!hasSearch && <div style={{ ...muted, textAlign: "center" }}>Add a keyword, place or company to save a search.</div>}
        {note && (
          <div style={{ ...muted, color: "#047857", textAlign: "center", marginTop: 8 }}>
            {note}{" "}
            <button type="button" style={link} onClick={onOpenToday}>
              Open Today
            </button>
          </div>
        )}
        {error && <div style={{ ...muted, color: "#b42318", marginTop: 8 }}>{error}</div>}
        <div style={{ ...muted, marginTop: 8, textAlign: "center" }}>
          Saved searches fill Today. Levels apply to Search; Today uses your profile's levels.
        </div>
      </section>
    </aside>
  );
}

function Label({ children, htmlFor }: { children: React.ReactNode; htmlFor?: string }) {
  return (
    <label htmlFor={htmlFor} style={lbl}>
      {children}
    </label>
  );
}

/** Updates the search after a short pause, so typing doesn't reload on every key. */
function DebouncedInput({
  id,
  value,
  onCommit,
  placeholder,
}: {
  id: string;
  value: string;
  onCommit: (v: string) => void;
  placeholder: string;
}) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  useEffect(() => {
    if (draft === value) return;
    const t = window.setTimeout(() => onCommit(draft), 450);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft]);
  return (
    <input
      id={id}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onKeyDown={(e) => {
        if (e.key === "Enter") onCommit(draft);
      }}
      placeholder={placeholder}
      style={input}
    />
  );
}

function PlacesInput({ places, onChange }: { places: string[]; onChange: (next: string[]) => void }) {
  const [draft, setDraft] = useState("");
  const add = (raw: string) => {
    const fresh = raw
      .split(/[;,]/)
      .map((p) => p.trim())
      .filter((p) => p && !places.some((x) => norm(x) === norm(p)));
    if (fresh.length) onChange([...places, ...fresh]);
    setDraft("");
  };
  const picks = PLACE_PICKS.filter((p) => !places.some((x) => norm(x) === norm(p)));
  return (
    <>
      <div style={chipBox}>
        {places.map((p) => (
          <span key={p} style={tag}>
            {p}
            <button type="button" style={tagX} onClick={() => onChange(places.filter((x) => x !== p))} aria-label={`Remove ${p}`}>
              ×
            </button>
          </span>
        ))}
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === ",") {
              e.preventDefault();
              add(draft);
            } else if (e.key === "Backspace" && !draft && places.length) {
              onChange(places.slice(0, -1));
            }
          }}
          onBlur={() => draft.trim() && add(draft)}
          placeholder={places.length ? "" : "Anywhere"}
          aria-label="Add a place"
          style={{ border: "none", outline: "none", flex: 1, minWidth: 80, fontSize: 14, padding: "3px 2px", background: "transparent" }}
        />
      </div>
      {picks.length > 0 && (
        <div style={{ ...row, marginTop: 6 }}>
          {picks.map((p) => (
            <button key={p} type="button" style={{ ...pill, borderStyle: "dashed", color: "#4b5563" }} onClick={() => onChange([...places, p])}>
              + {p}
            </button>
          ))}
        </div>
      )}
      <div style={from}>Any of these. Regions include their cities (South Bay: San Jose, Cupertino, Sunnyvale…).</div>
    </>
  );
}

// ------------------------------------------------------------
// Styles
// ------------------------------------------------------------

const side: React.CSSProperties = {
  width: 290,
  flexShrink: 0,
  background: "#fff",
  borderRight: "1px solid #e5e7eb",
  padding: "18px 18px 28px",
  overflowY: "auto",
  boxSizing: "border-box",
};
const sec0: React.CSSProperties = { paddingBottom: 14 };
const sec: React.CSSProperties = { padding: "14px 0", borderTop: "1px solid #f1f1f1" };
const h5: React.CSSProperties = { fontSize: 11, letterSpacing: "0.06em", textTransform: "uppercase", color: "#6b7280", margin: "0 0 8px", fontWeight: 600 };
const lbl: React.CSSProperties = { display: "block", fontSize: 12, fontWeight: 600, color: "#374151", margin: "12px 0 4px" };
const muted: React.CSSProperties = { fontSize: 12, color: "#6b7280", lineHeight: 1.5 };
const from: React.CSSProperties = { fontSize: 12, color: "#6b7280", marginTop: 5, lineHeight: 1.5 };
const row: React.CSSProperties = { display: "flex", flexWrap: "wrap", gap: 6 };
const input: React.CSSProperties = { width: "100%", boxSizing: "border-box", padding: "8px 10px", borderRadius: 8, border: "1px solid #d1d5db", fontSize: 14 };
const pill: React.CSSProperties = { padding: "4px 10px", borderRadius: 999, border: "1px solid #d1d5db", background: "#fff", fontSize: 12.5, color: "#374151", cursor: "pointer" };
const pillOn: React.CSSProperties = { background: "#111827", color: "#fff", borderColor: "#111827" };
const chipBox: React.CSSProperties = { display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center", border: "1px solid #d1d5db", borderRadius: 8, padding: "5px 8px", background: "#fff" };
const tag: React.CSSProperties = { display: "inline-flex", alignItems: "center", gap: 2, fontSize: 13, padding: "2px 2px 2px 9px", borderRadius: 999, background: "#eef2f7" };
const tagX: React.CSSProperties = { border: "none", background: "transparent", cursor: "pointer", color: "#6b7280", fontSize: 15, lineHeight: 1, padding: "0 5px" };
const savedRow: React.CSSProperties = { display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, width: "100%", padding: "7px 9px", borderRadius: 8, border: "none", background: "transparent", cursor: "pointer", fontSize: 14, color: "#111827" };
const savedOn: React.CSSProperties = { background: "#f0f7ff" };
const badge: React.CSSProperties = { fontSize: 12, padding: "1px 8px", borderRadius: 8, background: "#e6f1fb", color: "#185fa5", fontWeight: 600, whiteSpace: "nowrap" };
const countMuted: React.CSSProperties = { fontSize: 12, color: "#6b7280", whiteSpace: "nowrap" };
const link: React.CSSProperties = { border: "none", background: "transparent", color: "#185fa5", fontSize: 13, cursor: "pointer", padding: 0, textAlign: "left" };
const btnDark: React.CSSProperties = { display: "block", width: "100%", padding: "9px 12px", borderRadius: 8, border: "1px solid #111827", background: "#111827", color: "#fff", fontWeight: 600, fontSize: 13, cursor: "pointer" };
