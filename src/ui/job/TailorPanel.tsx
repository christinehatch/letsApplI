import React, { useCallback, useEffect, useState } from "react";

/**
 * Milestone 6.7 — "Tailor for this job": resume and cover letter drafts made
 * only from confirmed profile facts. Runs only on the button; the user edits
 * the text and downloads Word or PDF.
 */

type Fact = { id: number; kind: string; text: string; from: string };
type Draft = {
  id: number;
  created_at: string;
  profile_changed: boolean;
  resume_text: string;
  letter_text: string;
  resume_edited: boolean;
  letter_edited: boolean;
  sources: {
    summary: Fact[];
    selected_work: { text: string; facts: Fact[] }[];
    cover_letter: { text: string; facts: Fact[] }[];
  };
  gaps: { quote: string; note: string }[];
  has_comparison: boolean;
  dropped: number;
};
type Contact = { name: string; email: string; phone: string; location: string; links: string };

const CONSENT_KEY = "letsappli.tailorConsent.v1";
const EMPTY_CONTACT: Contact = { name: "", email: "", phone: "", location: "", links: "" };

export function TailorPanel({
  apiUrl,
  jobId,
  hasSummary,
  onOpenProfile,
}: {
  apiUrl: (path: string) => string;
  jobId: string;
  hasSummary: boolean;
  onOpenProfile: () => void;
}) {
  const [draft, setDraft] = useState<Draft | null>(null);
  const [versions, setVersions] = useState(0);
  const [contact, setContact] = useState<Contact>(EMPTY_CONTACT);
  const [contactOpen, setContactOpen] = useState(false);
  const [doc, setDoc] = useState<"resume" | "letter">("resume");
  const [text, setText] = useState("");
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showSources, setShowSources] = useState(false);
  const [available, setAvailable] = useState(true);

  const q = new URLSearchParams({ job_id: jobId }).toString();

  const load = useCallback(async () => {
    try {
      const res = await fetch(apiUrl(`/api/profile/tailored?${q}`));
      if (res.status === 404 || res.status === 405) {
        setAvailable(res.status !== 405);
        return;
      }
      const body = await res.json();
      setDraft(body.draft);
      setVersions(body.versions ?? 0);
      setContact({ ...EMPTY_CONTACT, ...(body.contact ?? {}) });
      setAvailable(true);
    } catch {
      setAvailable(false);
    }
  }, [apiUrl, q]);

  useEffect(() => {
    setError(null);
    setDirty(false);
    load();
  }, [load]);

  useEffect(() => {
    if (draft && !dirty) setText(doc === "resume" ? draft.resume_text : draft.letter_text);
  }, [draft, doc, dirty]);

  const saveContact = async () => {
    setBusy("contact");
    try {
      const res = await fetch(apiUrl("/api/profile/contact"), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(contact),
      });
      if (!res.ok) throw new Error("Couldn't save your contact details.");
      setContactOpen(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save your contact details.");
    } finally {
      setBusy(null);
    }
  };

  const tailor = async () => {
    let ok = false;
    try {
      ok = window.localStorage.getItem(CONSENT_KEY) === "yes";
    } catch {
      ok = false;
    }
    if (!ok) {
      setAsking(true);
      return;
    }
    setAsking(false);
    setBusy("tailor");
    setError(null);
    try {
      const res = await fetch(apiUrl("/api/profile/tailored"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_id: jobId, consent: true }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) throw new Error(body?.detail || "Couldn't draft documents for this role.");
      setDraft(body.draft);
      setVersions(body.versions ?? 1);
      setDirty(false);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't draft documents for this role.");
    } finally {
      setBusy(null);
    }
  };

  const saveEdits = async (reset = false) => {
    if (!draft) return;
    setBusy("save");
    try {
      const body = reset ? { reset: true } : doc === "resume" ? { resume_text: text } : { letter_text: text };
      const res = await fetch(apiUrl(`/api/profile/tailored/${draft.id}`), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) throw new Error(data?.detail || "Couldn't save.");
      setDirty(false);
      setDraft(data.draft);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't save.");
    } finally {
      setBusy(null);
    }
  };

  const download = async (fmt: "docx" | "pdf") => {
    if (!draft) return;
    if (dirty) await saveEdits();
    window.location.href = apiUrl(
      `/api/profile/tailored/${draft.id}/export?${new URLSearchParams({ doc, fmt }).toString()}`,
    );
  };

  const removeAll = async () => {
    if (!window.confirm("Delete the drafts for this role? Your edits will be lost.")) return;
    await fetch(apiUrl(`/api/profile/tailored?${q}`), { method: "DELETE" });
    setDraft(null);
    setVersions(0);
    setDirty(false);
  };

  if (!available) return null;

  const contactForm = (
    <div style={contactBox}>
      <div style={{ ...muted, marginBottom: 8 }}>
        Your name and contact lines for the top of each document. Stored on this computer and added to the documents
        here; never sent to the AI.
      </div>
      <div style={grid}>
        {(["name", "email", "phone", "location", "links"] as const).map((k) => (
          <input
            key={k}
            value={contact[k]}
            onChange={(e) => setContact({ ...contact, [k]: e.target.value })}
            placeholder={{ name: "Full name", email: "Email", phone: "Phone", location: "City, State", links: "Website or LinkedIn" }[k]}
            aria-label={k}
            style={input}
          />
        ))}
      </div>
      <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
        <button style={btn} onClick={saveContact} disabled={busy === "contact"}>
          {busy === "contact" ? "Saving…" : "Save"}
        </button>
        <button style={btn} onClick={() => setContactOpen(false)}>Close</button>
      </div>
      {draft && <div style={{ ...muted, marginTop: 6 }}>Unedited drafts pick up changes when you reopen them.</div>}
    </div>
  );

  return (
    <section style={panel} aria-label="Tailor for this job">
      <h3 style={h3}>Tailor for this job</h3>

      {!draft ? (
        <>
          <p style={muted}>
            Drafts a resume and cover letter from the facts you've kept in your profile, chosen and ordered for this
            role. Nothing is added that isn't in your profile; anything the posting asks for that your profile
            doesn't cover is listed, not filled in.
          </p>
          {!contact.name && !contactOpen && (
            <p style={muted}>
              <button style={link} onClick={() => setContactOpen(true)}>Add your name and contact</button> for the top
              of the documents.
            </p>
          )}
          {contactOpen && contactForm}
          {asking && (
            <div style={consentBox} role="dialog" aria-label="Before tailoring">
              <div style={{ fontWeight: 600, marginBottom: 4 }}>Before tailoring</div>
              <div style={{ ...muted, color: "#374151" }}>
                This sends the role's summary and posting text, plus the facts you've confirmed in your profile, to
                OpenAI's API. Your name and contact details are not sent. You'll only see this note once.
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
                    tailor();
                  }}
                >
                  Tailor
                </button>
                <button style={btn} onClick={() => setAsking(false)}>Cancel</button>
              </div>
            </div>
          )}
          {!asking && (
            <button style={btnDark} onClick={tailor} disabled={busy === "tailor" || !hasSummary}>
              {busy === "tailor" ? "Drafting…" : "Tailor resume and cover letter"}
            </button>
          )}
          {!hasSummary && <div style={{ ...muted, marginTop: 6 }}>Summarize the role first.</div>}
        </>
      ) : (
        <>
          <div role="tablist" style={{ display: "flex", gap: 6, marginBottom: 8 }}>
            {(["resume", "letter"] as const).map((d) => (
              <button
                key={d}
                role="tab"
                aria-selected={doc === d}
                style={{ ...tabBtn, ...(doc === d ? tabOn : {}) }}
                onClick={async () => {
                  if (dirty) await saveEdits();
                  setDoc(d);
                }}
              >
                {d === "resume" ? "Resume" : "Cover letter"}
              </button>
            ))}
            <span style={{ flex: 1 }} />
            <button style={link} onClick={() => setContactOpen(!contactOpen)}>
              {contact.name ? "Edit name and contact" : "Add name and contact"}
            </button>
          </div>
          {contactOpen && contactForm}

          <textarea
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setDirty(true);
            }}
            aria-label={doc === "resume" ? "Resume text" : "Cover letter text"}
            style={editor}
          />
          <div style={{ ...muted, marginTop: 4 }}>
            Lines starting with “# ” become the name, “## ” section headings, and “- ” bullets. Check every line before
            you send it; your own edits aren't checked.
          </div>

          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 10 }}>
            <button style={btnDark} onClick={() => download("docx")}>Download Word</button>
            <button style={btn} onClick={() => download("pdf")}>Download PDF</button>
            {dirty && (
              <button style={btn} onClick={() => saveEdits()} disabled={busy === "save"}>
                {busy === "save" ? "Saving…" : "Save edits"}
              </button>
            )}
            {(doc === "resume" ? draft.resume_edited : draft.letter_edited) && !dirty && (
              <button style={{ ...link, alignSelf: "center" }} onClick={() => saveEdits(true)}>
                Undo all my edits
              </button>
            )}
          </div>

          <div style={gapBox}>
            <div style={{ fontWeight: 600, marginBottom: 4 }}>Not in your profile, so not in these drafts</div>
            {!draft.has_comparison ? (
              <div style={muted}>
                Run “How does this line up with me?” above, then tailor again, to see what the posting asks for that your
                profile doesn't mention.
              </div>
            ) : draft.gaps.length === 0 ? (
              <div style={muted}>The comparison found nothing the posting asks for that your profile leaves out.</div>
            ) : (
              <>
                <ul style={{ margin: "4px 0 6px", paddingLeft: 18 }}>
                  {draft.gaps.map((g, i) => (
                    <li key={i} style={{ fontSize: 13, color: "#4b5563", margin: "2px 0" }}>“{g.quote}”</li>
                  ))}
                </ul>
                <div style={muted}>
                  If you have any of these, add them on the{" "}
                  <button style={link} onClick={onOpenProfile}>Profile page</button>, then tailor again.
                </div>
              </>
            )}
          </div>

          <button style={{ ...link, marginTop: 10 }} onClick={() => setShowSources(!showSources)} aria-expanded={showSources}>
            {showSources ? "Hide where each line comes from" : "Where each line comes from"}
          </button>
          {showSources && (
            <div style={{ marginTop: 6 }}>
              {[...draft.sources.selected_work, ...draft.sources.cover_letter].map((s, i) => (
                <div key={i} style={sourceRow}>
                  <div style={{ fontSize: 13, color: "#111827" }}>{s.text}</div>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 4 }}>
                    {s.facts.map((f) => (
                      <span key={f.id} style={chip}>
                        {f.text} <span style={{ color: "#6b7280" }}>({f.from})</span>
                      </span>
                    ))}
                  </div>
                </div>
              ))}
              <div style={muted}>Roles, skills and education appear word for word from your profile.</div>
            </div>
          )}

          <div style={footer}>
            <span>
              {draft.profile_changed ? "Your profile has changed since this draft. " : ""}
              {versions > 1 ? `${versions} drafts for this role · showing the latest` : "Drafted from your profile"}
              {draft.dropped > 0 && ` · ${draft.dropped} line${draft.dropped === 1 ? "" : "s"} left out for not matching your profile`}
            </span>
            <span style={{ display: "flex", gap: 14 }}>
              <button style={{ ...link, fontWeight: draft.profile_changed ? 600 : 400 }} onClick={tailor} disabled={busy === "tailor"}>
                {busy === "tailor" ? "Drafting…" : "Tailor again"}
              </button>
              <button style={{ ...link, color: "#6b7280" }} onClick={removeAll}>Delete drafts</button>
            </span>
          </div>
          {asking && (
            <div style={consentBox} role="dialog" aria-label="Before tailoring">
              <div style={{ ...muted, color: "#374151" }}>
                This sends the role's summary and your confirmed profile facts to OpenAI's API (not your contact
                details).
              </div>
              <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
                <button
                  style={btnDark}
                  onClick={() => {
                    try {
                      window.localStorage.setItem(CONSENT_KEY, "yes");
                    } catch {
                      /* ignore */
                    }
                    setAsking(false);
                    tailor();
                  }}
                >
                  Tailor
                </button>
                <button style={btn} onClick={() => setAsking(false)}>Cancel</button>
              </div>
            </div>
          )}
        </>
      )}
      {error && <div style={{ color: "#b42318", fontSize: 13, marginTop: 8 }}>{error}</div>}
    </section>
  );
}

const panel: React.CSSProperties = { marginTop: 22, paddingTop: 16, borderTop: "1px solid #eee" };
const h3: React.CSSProperties = { fontSize: 15, fontWeight: 600, margin: "0 0 8px", color: "#111827" };
const muted: React.CSSProperties = { fontSize: 13, color: "#6b7280", lineHeight: 1.5, margin: "4px 0 8px" };
const link: React.CSSProperties = { border: "none", background: "transparent", color: "#185fa5", fontSize: 13, cursor: "pointer", padding: 0 };
const btn: React.CSSProperties = { padding: "8px 13px", borderRadius: 8, border: "1px solid #d1d5db", background: "#fff", fontWeight: 600, fontSize: 13, cursor: "pointer" };
const btnDark: React.CSSProperties = { ...btn, background: "#111827", color: "#fff", borderColor: "#111827" };
const tabBtn: React.CSSProperties = { ...btn, padding: "6px 12px", fontWeight: 600, color: "#4b5563" };
const tabOn: React.CSSProperties = { background: "#f0f7ff", borderColor: "#dbe7f7", color: "#111827" };
const editor: React.CSSProperties = { width: "100%", boxSizing: "border-box", minHeight: 360, padding: 12, borderRadius: 8, border: "1px solid #d1d5db", font: "13.5px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace", resize: "vertical" };
const consentBox: React.CSSProperties = { padding: "12px 14px", border: "1px solid #bfdbfe", background: "#eff6ff", borderRadius: 10, margin: "8px 0" };
const contactBox: React.CSSProperties = { padding: "12px 14px", border: "1px solid #e5e7eb", background: "#f9fafb", borderRadius: 10, margin: "6px 0 10px" };
const grid: React.CSSProperties = { display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(180px, 1fr))", gap: 8 };
const input: React.CSSProperties = { padding: "7px 9px", borderRadius: 7, border: "1px solid #d1d5db", fontSize: 13.5 };
const gapBox: React.CSSProperties = { marginTop: 14, padding: "10px 12px", border: "1px solid #fde68a", background: "#fffbeb", borderRadius: 8, fontSize: 13 };
const sourceRow: React.CSSProperties = { padding: "8px 10px", border: "1px solid #eef0f2", borderRadius: 8, background: "#fff", marginBottom: 6 };
const chip: React.CSSProperties = { fontSize: 12, padding: "2px 9px", borderRadius: 999, background: "#eef2f7", color: "#1f2937" };
const footer: React.CSSProperties = { display: "flex", justifyContent: "space-between", gap: 12, flexWrap: "wrap", fontSize: 12.5, color: "#6b7280", marginTop: 12 };
