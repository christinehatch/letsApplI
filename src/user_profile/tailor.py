"""
Milestone 6.7: tailored resume and cover letter drafts for one job, on request.

Drafts are built only from the user's confirmed profile facts. The model
chooses, orders and lightly rephrases them; it may not add anything. Its
output is untrusted and checked line by line:

* every line cites the profile facts it comes from;
* roles, skills and education are shown verbatim from those facts;
* a rephrased line may only use words found in its cited facts (and the
  original resume lines they were quoted from), plus a fixed list of
  everyday resume verbs and joining words. A skill, tool, employer or
  number that isn't in the cited facts makes the line fail;
* in the cover letter, sentences about the company may also use the cited
  posting text, but sentences about the person ("I", "my") follow the
  resume rule;
* judging, fit and feelings language is never allowed.

Lines that fail are dropped, never repaired. The greeting and sign-off are a
fixed template, and the user's name and contact details are added locally;
they never reach the model.
"""

from __future__ import annotations

import html
import io
import json
import re
import zipfile
from typing import Any, Callable, Optional

MAX_SUMMARY = 320
MAX_BULLET = 230
MAX_BULLETS = 6
MAX_SKILLS = 16
MAX_PARAGRAPH = 700
MAX_PARAGRAPHS = 4

_PUNCT = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})

# Everyday words a rephrased line may use without a fact behind them.
GENERIC_WORDS = set(
    """
    a an the and or but for with from into onto across through using use used via within without
    to of in on at by as per over under about after before during while when where which that this
    these those it its their them they our we you your my me i i'm i've i'd am is are was were be been
    being have has had do does did can could will would may might also both each every all any some
    more most than then so such other another new own same well very just only not no
    including include includes included based related role roles position team teams project projects
    work worked working works experience experiences skill skills tool tools approach part parts
    build built building builds develop developed developing develops design designed designing
    create created creating led lead leading manage managed managing implement implemented implementing
    improve improved improving analyze analyzed analyzing analyse analysed write wrote written writing
    maintain maintained maintaining deliver delivered delivering collaborate collaborated collaborating
    support supported supporting apply applied applying contribute contributed contributing own owned
    run ran running launch launched launching automate automated automating test tested testing
    document documented documenting review reviewed reviewing coordinate coordinated coordinating
    organize organized organizing plan planned planning teach taught teaching train trained training
    help helped helping partner partnered present presented research researched migrate migrated
    integrate integrated integrating configure configured deploy deployed optimize optimized reduce
    reduced increase increased cut move moved ship shipped handle handled handling serve served
    responsible end hands focused focus areas area along together alongside several multiple various
    involved involving including such worked previously role,
    earlier previously currently recent recently
    who whom whose what how there here
    asks ask asked asking requires require required needs need looking seeks seeking describes mentions
    wants calls involves involving centers centered focuses emphasizes
    dear hiring thank considering consideration application applying apply interest interested
    welcome opportunity discuss sincerely regards role's company company's
    """.split()
)

# Never in generated text: judging, fit, feelings the user didn't state.
BANNED = (
    "fit", "perfect", "ideal", "passion", "excit", "thrill", "love", "dream", "expert",
    "proficien", "world-class", "rockstar", "ninja", "guarantee", "best candidate",
    "strong candidate", "qualified", "outstanding", "exceptional", "impressive", "eager",
)
_BANNED_RE = re.compile(r"|".join(rf"(?<![a-z]){re.escape(b)}" for b in BANNED), re.I)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'+#./-]*", re.I)
_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")


class TailorError(Exception):
    """The draft couldn't be made; the message is safe to show the user."""


# --------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------

SOURCE_LABELS = {"resume": "resume", "linkedin": "LinkedIn", "website": "website", "transcript": "transcript"}


def load_facts(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT f.id, f.kind, f.text, f.quote, s.kind AS source_kind
        FROM profile_facts f
        LEFT JOIN profile_sources s ON s.id = f.source_id
        WHERE f.status = 'confirmed'
        ORDER BY f.id
        """
    ).fetchall()
    return [
        {
            "id": r["id"],
            "kind": r["kind"],
            "text": r["text"],
            "quote": r["quote"] or "",
            "from": SOURCE_LABELS.get(r["source_kind"] or "", "your skills"),
        }
        for r in rows
    ]


# --------------------------------------------------------------------
# Prompt
# --------------------------------------------------------------------


def system_prompt() -> str:
    return (
        "You draft a resume and a cover letter for one job using ONLY the person's profile facts. "
        "You may choose, order and lightly rephrase facts. You may not add anything.\n"
        "Return JSON only:\n"
        "{\n"
        '  "resume": {\n'
        '    "summary": {"text": "...", "fact_ids": [1, 2]} or null,\n'
        '    "selected_work": [{"text": "...", "fact_ids": [3]}],\n'
        '    "experience_ids": [10, 11],\n'
        '    "skill_ids": [4, 5],\n'
        '    "education_ids": [7]\n'
        "  },\n"
        '  "cover_letter": [{"text": "...", "fact_ids": [3], "span_ids": ["span_2"]}]\n'
        "}\n\n"
        "Rules:\n"
        "- Every summary, bullet and paragraph lists the fact ids it uses. Use only words that appear "
        "in those facts, plus everyday verbs and joining words. Never add a skill, tool, employer, "
        "title, degree, date or number that is not in the cited facts.\n"
        "- selected_work: up to 6 bullets rephrased from 'achievement' facts, most relevant to the "
        "posting first. One achievement per bullet.\n"
        "- experience_ids: ids of 'title' facts, most relevant first; leave out ones unrelated to "
        "the job. They are shown word for word.\n"
        "- skill_ids: up to 16 'skill' facts, most relevant to the posting first. education_ids: "
        "'education' facts.\n"
        "- summary: one or two plain sentences, or null.\n"
        "- cover_letter: 2 to 4 short paragraphs. Each paragraph follows this pattern:\n"
        "  1. One sentence about the role, in the third person, using the posting's words "
        "(cite its span id). Example: 'The role centers on building backend services in Python.'\n"
        "  2. One or two sentences about the person, in the first person, using ONLY words from "
        "profile facts. Example: 'As a Software Developer, I built an hour tracking application "
        "with reporting for the City of Morgan Hill.'\n"
        "  Never put posting words in a sentence about the person: not years of experience, not "
        "duties, not tools the profile doesn't list. Do not say what the person will do or looks "
        "forward to. No greeting or sign-off (added separately).\n"
        "- Never use: fit, perfect, ideal, passionate, excited, love, dream, expert, proficient, "
        "qualified, strong candidate. No feelings or enthusiasm, no claims about culture.\n"
        "- Plain, specific, first person in the letter; no first person in the resume."
    )


def user_prompt(job: dict, interpretation: dict, span_map: dict, facts: list[dict], vetting: Optional[dict]) -> str:
    reqs = ((interpretation or {}).get("RequirementsAnalysis") or {}).get("explicit_requirements") or []
    return json.dumps(
        {
            "job": {"title": job.get("title"), "company": job.get("company")},
            "role_summary": ((interpretation or {}).get("RoleSummary") or {}).get("summary_text", ""),
            "explicit_requirements": [
                {"text": r.get("requirement_text"), "span_id": r.get("source_span_id")} for r in reqs
            ],
            "posting_spans": span_map,
            "what_lines_up": [
                {"quote": i.get("quote"), "fact_ids": i.get("fact_ids")} for i in (vetting or {}).get("lines_up", [])
            ],
            "profile_facts": [
                {"id": f["id"], "kind": f["kind"], "text": f["text"], "original_line": f["quote"]} for f in facts
            ],
        },
        ensure_ascii=False,
    )


# --------------------------------------------------------------------
# Checker
# --------------------------------------------------------------------


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").translate(_PUNCT).split())[: limit + 1]


def _words(text: str) -> list[str]:
    return [w.strip(".,;:!?()\"'").lower() for w in _WORD_RE.findall(text.translate(_PUNCT))]


def _stem(word: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _vocab(texts: list[str]) -> set[str]:
    out: set[str] = set()
    for t in texts:
        for w in _words(t):
            out.add(w)
            out.add(_stem(w))
            for part in re.split(r"[/.-]", w):  # "ETL/ELT" -> etl, elt
                if part:
                    out.add(part)
                    out.add(_stem(part))
    return out


def unsupported_words(text: str, allowed: set[str]) -> list[str]:
    """Words in text that neither the cited sources nor the everyday list allow."""
    bad = []
    for w in _words(text):
        if not w or w in GENERIC_WORDS or w in allowed or _stem(w) in allowed:
            continue
        if all(p in allowed or p in GENERIC_WORDS for p in re.split(r"[/.-]", w) if p):
            continue
        bad.append(w)
    return bad


def unsupported_numbers(text: str, sources: list[str]) -> list[str]:
    have = set(_NUM_RE.findall(" ".join(sources)))
    return [n for n in _NUM_RE.findall(text) if n not in have]


def _ids(values: Any, allowed: dict[int, dict], kinds: tuple[str, ...]) -> list[int]:
    out: list[int] = []
    for v in values or []:
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if i in allowed and allowed[i]["kind"] in kinds and i not in out:
            out.append(i)
    return out


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def _first_person(sentence: str) -> bool:
    return re.search(r"(?<![a-z])(i|i'm|i've|i'd|my|me)(?![a-z])", sentence.lower()) is not None


def check_draft(raw: Any, facts: list[dict], span_map: dict, job: dict) -> tuple[dict, list[str]]:
    """Keep only lines that pass every rule. Raises TailorError if nothing usable is left."""
    if not isinstance(raw, dict) or not isinstance(raw.get("resume"), dict):
        raise TailorError("The draft came back in an unexpected shape. Try again.")

    by_id = {f["id"]: f for f in facts}
    dropped: list[str] = []
    job_words = _vocab([job.get("title") or "", job.get("company") or ""])

    def fact_sources(ids: list[int]) -> list[str]:
        return [t for i in ids for t in (by_id[i]["text"], by_id[i]["quote"]) if t]

    def check_line(text: str, ids: list[int], extra_allowed: set[str], label: str, limit: int) -> Optional[str]:
        text = _clean(text, limit)
        if not text:
            return None
        if len(text) > limit:
            dropped.append(f"{label}: too long")
            return None
        if not ids:
            dropped.append(f"{label}: no profile fact cited")
            return None
        if _BANNED_RE.search(text):
            dropped.append(f"{label}: judging or feelings language")
            return None
        sources = fact_sources(ids)
        bad = unsupported_words(text, _vocab(sources) | extra_allowed)
        if bad:
            dropped.append(f"{label}: not in your profile: {', '.join(bad[:4])}")
            return None
        nums = unsupported_numbers(text, sources)
        if nums:
            dropped.append(f"{label}: number not in your profile: {nums[0]}")
            return None
        return text

    resume = raw["resume"]
    out_resume: dict[str, Any] = {"summary": None, "selected_work": [], "experience_ids": [], "skill_ids": [], "education_ids": []}

    summary = resume.get("summary")
    if isinstance(summary, dict):
        ids = _ids(summary.get("fact_ids"), by_id, ("title", "skill", "domain", "education", "achievement", "location"))
        text = check_line(summary.get("text"), ids, set(), "summary", MAX_SUMMARY)
        if text:
            out_resume["summary"] = {"text": text, "fact_ids": ids}

    for b in (resume.get("selected_work") or [])[: MAX_BULLETS * 2]:
        if not isinstance(b, dict):
            continue
        ids = _ids(b.get("fact_ids"), by_id, ("achievement", "title", "skill", "domain"))
        text = check_line(b.get("text"), ids, set(), "bullet", MAX_BULLET)
        if text and len(out_resume["selected_work"]) < MAX_BULLETS:
            out_resume["selected_work"].append({"text": text, "fact_ids": ids})

    out_resume["experience_ids"] = _ids(resume.get("experience_ids"), by_id, ("title",))
    out_resume["skill_ids"] = _ids(resume.get("skill_ids"), by_id, ("skill",))[:MAX_SKILLS]
    out_resume["education_ids"] = _ids(resume.get("education_ids"), by_id, ("education",))

    letter: list[dict] = []
    # Sentences about the person may use any confirmed fact's words (never the
    # posting's); sentences about the role may also use the posting's own text.
    fact_vocab = _vocab(fact_sources(list(by_id))) | job_words
    posting_vocab = _vocab(list(span_map.values()))
    all_fact_text = fact_sources(list(by_id))
    for p in (raw.get("cover_letter") or [])[: MAX_PARAGRAPHS * 2]:
        if not isinstance(p, dict):
            continue
        ids = _ids(p.get("fact_ids"), by_id, ("title", "skill", "domain", "education", "achievement", "location"))
        spans = [s for s in (str(x) for x in p.get("span_ids") or []) if s in span_map]
        # Citations sometimes leak into the prose ("(span_2)"); they aren't words.
        text = re.sub(r"\(?\bspan_\d+\b\)?", "", str(p.get("text") or ""))
        text = re.sub(r"\s+([.,;:!?])", r"\1", _clean(text, MAX_PARAGRAPH))
        if not text or len(text) > MAX_PARAGRAPH or not ids:
            dropped.append("paragraph: empty, too long, or no profile fact cited")
            continue
        kept_sentences: list[str] = []
        about_me = 0
        for sentence in _sentences(text):
            if _BANNED_RE.search(sentence):
                dropped.append("sentence: judging or feelings language")
                continue
            mine = _first_person(sentence)
            allowed = fact_vocab if mine else fact_vocab | posting_vocab
            sources = all_fact_text + ([] if mine else list(span_map.values()))
            bad = unsupported_words(sentence, allowed) + unsupported_numbers(sentence, sources)
            if bad:
                dropped.append(f"sentence: not in your profile: {', '.join(bad[:4])}")
                continue
            kept_sentences.append(sentence)
            about_me += 1 if mine else 0
        if about_me and len(letter) < MAX_PARAGRAPHS:
            letter.append({"text": " ".join(kept_sentences), "fact_ids": ids, "span_ids": spans})

    has_resume = out_resume["summary"] or out_resume["selected_work"] or out_resume["experience_ids"] or out_resume["skill_ids"]
    if not has_resume and not letter:
        raise TailorError("Nothing in the draft could be traced to your profile. Try again.")
    return {"resume": out_resume, "cover_letter": letter}, dropped


def make_draft(
    job: dict,
    interpretation: dict,
    span_map: dict,
    facts: list[dict],
    vetting: Optional[dict],
    generate: Callable[..., dict],
) -> tuple[dict, list[str]]:
    if not facts:
        raise TailorError("Your profile has no confirmed facts yet. Read your resume on the Profile page first.")
    if not interpretation:
        raise TailorError("Summarize this role first.")
    last: Optional[TailorError] = None
    best: Optional[tuple[dict, list[str]]] = None
    correction = ""
    for _ in range(2):
        try:
            raw = generate(
                system_prompt=system_prompt(),
                user_prompt=user_prompt(job, interpretation, span_map, facts, vetting) + correction,
                temperature=0.0,
                max_tokens=3000,
            )
        except Exception as e:
            if "OPENAI_API_KEY" in str(e):
                raise TailorError("Tailoring needs an OpenAI API key. Set OPENAI_API_KEY and restart the API server.")
            last = TailorError("Couldn't reach the AI service. Check your connection and try again.")
            continue
        try:
            result = check_draft(raw, facts, span_map, job)
        except TailorError as e:
            last = e
            correction = "\n\nThe previous draft had nothing traceable to the profile. Use only the profile facts' words."
            continue
        if best is None or _kept(result[0]) > _kept(best[0]):
            best = result
        if not result[1] and result[0]["cover_letter"]:
            break  # clean draft: no need to retry
        # One corrective retry, telling the model exactly what was removed and why.
        correction = (
            "\n\nThese lines were removed because they used words, numbers or claims that are not in "
            "the profile facts. Rewrite without them, using only the facts' own words:\n- "
            + "\n- ".join(result[1][:10])
        )
    if best is not None:
        return best
    raise last or TailorError("Couldn't draft documents for this role. Try again.")


def _kept(draft: dict) -> int:
    r = draft["resume"]
    return (
        (1 if r.get("summary") else 0)
        + len(r.get("selected_work", []))
        + 2 * len(draft.get("cover_letter", []))
    )


# --------------------------------------------------------------------
# Plain text (what the user edits) and exports
# --------------------------------------------------------------------


def _contact_line(contact: dict) -> str:
    return " · ".join(v for v in (contact.get(k, "").strip() for k in ("email", "phone", "location", "links")) if v)


def resume_text(draft: dict, facts: list[dict], contact: dict) -> str:
    by_id = {f["id"]: f for f in facts}
    r = draft["resume"]
    lines = [f"# {contact.get('name') or 'Your Name'}"]
    if _contact_line(contact):
        lines.append(_contact_line(contact))
    if r.get("summary"):
        lines += ["", "## Summary", r["summary"]["text"]]
    if r.get("selected_work"):
        lines += ["", "## Selected work"] + [f"- {b['text']}" for b in r["selected_work"]]
    exp = [by_id[i]["text"] for i in r.get("experience_ids", []) if i in by_id]
    if exp:
        lines += ["", "## Experience"] + [f"- {t}" for t in exp]
    skills = [by_id[i]["text"] for i in r.get("skill_ids", []) if i in by_id]
    if skills:
        lines += ["", "## Skills", " · ".join(skills)]
    edu = [by_id[i]["text"] for i in r.get("education_ids", []) if i in by_id]
    if edu:
        lines += ["", "## Education"] + [f"- {t}" for t in edu]
    return "\n".join(lines)


def letter_text(draft: dict, job: dict, contact: dict) -> str:
    name = contact.get("name") or "Your Name"
    head = [name] + ([_contact_line(contact)] if _contact_line(contact) else [])
    body = [p["text"] for p in draft.get("cover_letter", [])] or [
        "[Nothing in the draft letter could be traced to your profile. Write your paragraphs here, or tailor again.]"
    ]
    company = job.get("company") or "the"
    return "\n".join(
        head
        + ["", f"Dear {company} hiring team,", ""]
        + [line for p in body for line in (p, "")]
        + ["Thank you for your time and consideration.", "", "Sincerely,", name]
    )


def _lines(text: str) -> list[tuple[str, str]]:
    """(style, text) per line: title, heading, bullet, or body."""
    out = []
    for line in text.splitlines():
        if line.startswith("# "):
            out.append(("title", line[2:]))
        elif line.startswith("## "):
            out.append(("heading", line[3:]))
        elif line.startswith("- "):
            out.append(("bullet", line[2:]))
        else:
            out.append(("body", line))
    return out


def to_docx(text: str) -> bytes:
    """A minimal Word document (no extra libraries)."""
    def run(t: str, bold: bool = False, size: Optional[int] = None) -> str:
        props = ""
        if bold or size:
            props = "<w:rPr>" + ("<w:b/>" if bold else "") + (f'<w:sz w:val="{size}"/>' if size else "") + "</w:rPr>"
        return f'<w:r>{props}<w:t xml:space="preserve">{html.escape(t)}</w:t></w:r>'

    paras = []
    for style, t in _lines(text):
        if style == "title":
            paras.append(f"<w:p>{run(t, True, 32)}</w:p>")
        elif style == "heading":
            paras.append(f'<w:p><w:pPr><w:spacing w:before="200"/></w:pPr>{run(t, True, 24)}</w:p>')
        elif style == "bullet":
            paras.append(f'<w:p><w:pPr><w:ind w:left="360" w:hanging="200"/></w:pPr>{run("• " + t)}</w:p>')
        else:
            paras.append(f"<w:p>{run(t)}</w:p>")
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        + "".join(paras)
        + '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080"/></w:sectPr>'
        "</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        z.writestr("word/document.xml", document)
    return buf.getvalue()


def to_pdf(text: str) -> bytes:
    """A simple US Letter PDF via PyMuPDF."""
    try:
        import pymupdf  # type: ignore
    except ImportError:
        import fitz as pymupdf  # type: ignore

    parts = []
    bullets: list[str] = []

    def flush():
        if bullets:
            parts.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    for style, t in _lines(text):
        t = html.escape(t)
        if style == "bullet":
            bullets.append(t)
            continue
        flush()
        if style == "title":
            parts.append(f"<h1>{t}</h1>")
        elif style == "heading":
            parts.append(f"<h2>{t}</h2>")
        elif t:
            parts.append(f"<p>{t}</p>")
        else:
            parts.append("<p>&#160;</p>")
    flush()
    css = (
        "body{font-family:sans-serif;font-size:10.5pt;line-height:1.35}"
        "h1{font-size:18pt;margin:0 0 2pt}h2{font-size:11.5pt;margin:10pt 0 3pt}"
        "p{margin:0 0 3pt}ul{margin:0 0 3pt 14pt}li{margin:0 0 2pt}"
    )
    story = pymupdf.Story(html="<body>" + "".join(parts) + "</body>", user_css=css)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    page = pymupdf.paper_rect("letter")
    area = page + (54, 54, -54, -54)
    more = True
    while more:
        device = writer.begin_page(page)
        more, _ = story.place(area)
        story.draw(device)
        writer.end_page()
    writer.close()
    return buf.getvalue()
