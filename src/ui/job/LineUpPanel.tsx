import React, { useCallback, useEffect, useState } from "react";

/**
 * Milestone 6.5 — "How does this line up with me?" on a job's Summary tab.
 * Runs only when the user presses the button. Every item cites the posting
 * (a quote) and, for overlaps, the profile facts it rests on.
 */

type Fact = { id: number; kind: string; text: string; from: string };
type Vetting = {
  lines_up: { span_id: string; quote: string; note: string; facts: Fact[] }[];
  not_in_profile: { span_id: string; quote: string; note: string }[];
  ask_them: { span_id: string; quote: string; question: string }[];
};
type Response = {
  has_profile: boolean;
  has_summary: boolean;
  where_and_level: { kind: string; matches: boolean; text: string }[];
  vetting: Vetting | null;
  created_at: string | null;
  profile_changed: boolean;
  dropped?: number;
};

const CONSENT_KEY = "letsappli.vettingConsent.v1";

const sentence = (s: string) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);

function hasConsent(): boolean {
  try {
    return window.localStorage.getItem(CONSENT_KEY) === "yes";
  } catch {
    return false;
  }
}

export function LineUpPanel({
  apiUrl,
  jobId,
  summaryKey,
  onOpenProfile,
}: {
  apiUrl: (path: string) => string;
  jobId: string;
  summaryKey: string; // changes when the role is summarized again
  onOpenProfile: () => void;
}) {
  const [data, setData] = useState<Response | null>(null);
  const [running, setRunning] = useState(false);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dropped, setDropped] = useState(0);

  const load = useCallback(async () => {
    try {
      const res = await fetch(apiUrl(`/api/profile/vetting?${new URLSearchParams({ job_id: jobId })}`));
      if (res.status === 404 || res.status === 405) {
        setData(null);
        return;
      }
      setData(await res.json());
    } catch {
      setData(null);
    }
  }, [apiUrl, jobId]);

  useEffect(() => {
    setError(null);
    setDropped(0);
    load();
  }, [load, summaryKey]);

  const run = async () => {
    if (!hasConsent()) {
      setAsking(true);
      return;
    }
    setAsking(false);
    setRunning(true);
    setError(null);
    try {
      const res = await fetch(apiUrl("/api/profile/vetting"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_id: jobId, consent: true }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error(body?.detail || "Couldn't compare this role.");
      setData(body);
      setDropped(body.dropped ?? 0);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't compare this role.");
    } finally {
      setRunning(false);
    }
  };

  const remove = async () => {
    await fetch(apiUrl(`/api/profile/vetting?${new URLSearchParams({ job_id: jobId })}`), { method: "DELETE" });
    load();
  };

  if (!data) return null;
  const v = data.vetting;
  const empty = v && v.lines_up.length === 0 && v.not_in_profile.length === 0 && v.ask_them.length === 0;

  return (
    <section style={panel} aria-label="How this role lines up with your profile">
      <h3 style={h3}>How does this line up with you?</h3>

      {data.where_and_level.length > 0 && (
        <ul style={list}>
          {data.where_and_level.map((w) => (
            <li key={w.kind} style={{ ...li, color: w.matches ? "#047857" : "#4b5563" }}>
              <span aria-hidden style={{ marginRight: 6 }}>{w.matches ? "✓" : "○"}</span>
              {w.text}
            </li>
          ))}
        </ul>
      )}

      {!data.has_profile ? (
        <p style={muted}>
          Add your resume on the{" "}
          <button style={link} onClick={onOpenProfile}>Profile page</button> and keep the facts it finds. Then this
          role can be set beside them.
        </p>
      ) : !v ? (
        <>
          <p style={muted}>
            Sets this role's summary beside the facts you've kept in your profile: what lines up, what the posting
            asks for that your profile doesn't mention, and what's worth asking. It doesn't score you.
          </p>
          {asking && (
            <div style={consentBox} role="dialog" aria-label="Before comparing">
              <div style={{ fontWeight: 600, marginBottom: 4 }}>Before comparing</div>
              <div style={{ ...muted, color: "#374151" }}>
                This sends the role's summary and the posting text it came from, plus the facts you've confirmed in your
                profile, to OpenAI's API. Facts you haven't kept are not sent. You'll only see this note once.
              </div>
              <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
                <button
                  style={btnDark}
                  onClick={() => {
                    try {
                      window.localStorage.setItem(CONSENT_KEY, "yes");
                    } catch {
                      /* ask again next time */
                    }
                    setAsking(false);
                    run();
                  }}
                >
                  Compare
                </button>
                <button style={btn} onClick={() => setAsking(false)}>Cancel</button>
              </div>
            </div>
          )}
          {!asking && (
            <button style={btnDark} onClick={run} disabled={running || !data.has_summary}>
              {running ? "Comparing…" : "How does this line up with me?"}
            </button>
          )}
          {!data.has_summary && <div style={{ ...muted, marginTop: 6 }}>Summarize the role first.</div>}
        </>
      ) : (
        <>
          {empty && <p style={muted}>Nothing could be matched to the posting with evidence. Try comparing again.</p>}

          {v.lines_up.length > 0 && (
            <>
              <h4 style={h4}>Lines up</h4>
              <ul style={list}>
                {v.lines_up.map((item, i) => (
                  <li key={i} style={itemBox}>
                    <div style={quote}>“{item.quote}”</div>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 6, alignItems: "center" }}>
                      <span style={{ fontSize: 12, color: "#6b7280" }}>Your profile:</span>
                      {item.facts.map((f) => (
                        <span key={f.id} style={chip}>
                          {f.text} <span style={{ color: "#6b7280" }}>({f.from})</span>
                        </span>
                      ))}
                    </div>
                    {item.note && <div style={note}>{sentence(item.note)}</div>}
                  </li>
                ))}
              </ul>
            </>
          )}

          {v.not_in_profile.length > 0 && (
            <>
              <h4 style={h4}>The posting asks for; not in your profile</h4>
              <ul style={list}>
                {v.not_in_profile.map((item, i) => (
                  <li key={i} style={itemBox}>
                    <div style={quote}>“{item.quote}”</div>
                    {item.note && <div style={note}>{sentence(item.note)}</div>}
                  </li>
                ))}
              </ul>
              <div style={muted}>
                If you do have one of these, add it on the{" "}
                <button style={link} onClick={onOpenProfile}>Profile page</button>, then compare again.
              </div>
            </>
          )}

          {v.ask_them.length > 0 && (
            <>
              <h4 style={h4}>Worth asking them</h4>
              <ul style={list}>
                {v.ask_them.map((item, i) => (
                  <li key={i} style={itemBox}>
                    <div style={{ color: "#111827" }}>{sentence(item.question)}</div>
                    <div style={{ ...quote, marginTop: 4 }}>From the posting: “{item.quote}”</div>
                  </li>
                ))}
              </ul>
            </>
          )}

          <div style={footer}>
            <span>
              {data.profile_changed ? "Your profile has changed since this comparison." : "Compared with your profile"}
              {dropped > 0 && ` · ${dropped} item${dropped === 1 ? "" : "s"} left out for missing evidence`}
            </span>
            <span style={{ display: "flex", gap: 14 }}>
              <button style={{ ...link, fontWeight: data.profile_changed ? 600 : 400 }} onClick={run} disabled={running}>
                {running ? "Comparing…" : "Compare again"}
              </button>
              <button style={{ ...link, color: "#6b7280" }} onClick={remove}>Remove</button>
            </span>
          </div>
        </>
      )}
      {error && <div style={{ color: "#b42318", fontSize: 13, marginTop: 8 }}>{error}</div>}
    </section>
  );
}

const panel: React.CSSProperties = { marginTop: 22, paddingTop: 16, borderTop: "1px solid #eee" };
const h3: React.CSSProperties = { fontSize: 15, fontWeight: 600, margin: "0 0 8px", color: "#111827" };
const h4: React.CSSProperties = { fontSize: 13, fontWeight: 600, margin: "16px 0 6px", color: "#374151" };
const list: React.CSSProperties = { listStyle: "none", padding: 0, margin: "0 0 4px" };
const li: React.CSSProperties = { fontSize: 13.5, margin: "3px 0" };
const itemBox: React.CSSProperties = { padding: "9px 11px", border: "1px solid #eef0f2", borderRadius: 8, background: "#fff", marginBottom: 6 };
const quote: React.CSSProperties = { fontSize: 13, color: "#4b5563", fontStyle: "italic" };
const note: React.CSSProperties = { fontSize: 13, color: "#374151", marginTop: 5 };
const chip: React.CSSProperties = { fontSize: 12.5, padding: "2px 9px", borderRadius: 999, background: "#eef2f7", color: "#1f2937" };
const muted: React.CSSProperties = { fontSize: 13, color: "#6b7280", lineHeight: 1.5, margin: "4px 0 10px" };
const link: React.CSSProperties = { border: "none", background: "transparent", color: "#185fa5", fontSize: 13, cursor: "pointer", padding: 0 };
const btn: React.CSSProperties = { padding: "8px 13px", borderRadius: 8, border: "1px solid #d1d5db", background: "#fff", fontWeight: 600, fontSize: 13, cursor: "pointer" };
const btnDark: React.CSSProperties = { ...btn, background: "#111827", color: "#fff", borderColor: "#111827" };
const consentBox: React.CSSProperties = { padding: "12px 14px", border: "1px solid #bfdbfe", background: "#eff6ff", borderRadius: 10, margin: "8px 0 4px" };
const footer: React.CSSProperties = { display: "flex", justifyContent: "space-between", gap: 12, flexWrap: "wrap", fontSize: 12.5, color: "#6b7280", marginTop: 12 };
