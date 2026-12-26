"""Writer and Reviewer agents: draft a proposal, then check it before a human sends it.

The writer may only use facts from profile.json (no invented experience). The
reviewer runs deterministic checks (AI-sounding phrases, em dashes, length,
invented numbers, wrong language) plus an LLM read, and sends fixes back to the
writer for at most two rounds. Drafts are never sent automatically.
"""
from __future__ import annotations

import re

from ..llm import LLM, LLMError

AI_TELLS = [
    r"\bi hope this (message|email) finds you well\b", r"\bdelve\b", r"\bi am (thrilled|excited) to\b",
    r"\bas an ai\b", r"\bleverag(e|ing) my\b", r"\bseamless(ly)?\b", r"\bin today's (fast-paced|digital)\b",
    r"\btapestry\b", r"\bunlock (the )?(full )?potential\b", r"\bdengan senang hati saya\b",
    r"\bsemoga pesan ini\b", r"\bperfect fit\b", r"\bi am confident that\b",
]

WRITER = """You write short freelance proposals for {name}. Rules:
- Write in {lang_name}. Plain, friendly, professional; sounds typed by a person, not a template.
- 90-170 words. Open with the client's actual problem, then a concrete 3-5 step plan specific to THIS job,
  a realistic timeline, and end with one specific question. Put the plan as short numbered lines
  ("1. ...") separated by newlines, the rest as 2-3 short paragraphs. The "proposal" text itself must end with the question.
- Use ONLY these facts about the freelancer; never invent clients, years, numbers or tools she did not use:
{facts}
- Skills she works with: {skills}. You may say she works with one of these; never attach a project, client or
  number to a skill unless a fact above says so, and never say she lacks a skill on this list.
- No em dashes, no emoji, no headings, no "I hope this finds you well", no buzzwords.
Return JSON: {{"proposal": "...", "price_suggestion": "...", "question": "the closing question"}}"""

REVIEWER = """You review a freelance proposal before it is sent. Flag: claims supported by neither the facts nor the skills list,
generic text that could fit any job, wrong language, AI-sounding phrasing, missing concrete plan, and anything
that over-promises. Return JSON: {"ok": true|false, "fixes": [short instructions]}."""


def lint(text: str, lang: str, facts: list[str]) -> list[str]:
    issues = []
    low = text.lower()
    for pat in AI_TELLS:
        if re.search(pat, low):
            issues.append(f"remove AI-sounding phrase matching '{pat}'")
    if "—" in text:
        issues.append("replace em dashes with commas or periods")
    words = len(text.split())
    if words > 200:
        issues.append(f"too long ({words} words), cut to under 170")
    if words < 50:
        issues.append(f"too short ({words} words), add a concrete plan")
    fact_text = " ".join(facts).lower()
    for n in re.findall(r"\b(\d+)\+?\s*(years?|tahun|clients?|klien|projects?|proyek)\b", low):
        if f"{n[0]} {n[1]}" not in fact_text:
            issues.append(f"unsupported claim '{n[0]} {n[1]}' not in profile facts")
    id_hits = len(re.findall(r"\b(yang|dan|untuk|saya|dengan)\b", low))
    if lang == "id" and id_hits < 3:
        issues.append("client wrote in Indonesian, write the proposal in Indonesian")
    if lang == "en" and id_hits >= 5:
        issues.append("client wrote in English, write the proposal in English")
    if not text.rstrip().endswith("?"):
        issues.append("end with one specific question for the client")
    return issues


def write_and_review(job: dict, profile: dict, lang: str, llm: LLM, trace=None, rounds: int = 2) -> dict:
    lang_name = "Indonesian" if lang == "id" else "English"
    system = WRITER.format(name=profile["name"], lang_name=lang_name, facts="\n".join("  * " + f for f in profile["facts"]),
                           skills=", ".join(profile["skills"]["strong"]))
    job_text = (f"JOB on {job.get('source')}: {job.get('title')}\nbudget: {job.get('budget_min')}-{job.get('budget_max')} "
                f"{job.get('currency')}\n\n{job.get('description', '')[:3500]}")
    history, fixes = [], []
    draft = {}
    for rnd in range(rounds + 1):
        prompt = job_text if not fixes else f"{job_text}\n\nPrevious draft:\n{draft.get('proposal')}\n\nFix these:\n- " + "\n- ".join(fixes)
        try:
            draft = llm.json(system, prompt, required=("proposal",), temperature=0.6)
        except LLMError as e:
            out = {"status": "error", "error": str(e), "rounds": history}
            if trace:
                trace("writer", job.get("key"), out)
            return out
        text = str(draft["proposal"]).strip()
        q = str(draft.get("question") or "").strip()
        if q.endswith("?") and not text.endswith("?"):
            text = f"{text}\n\n{q}"  # models often return the closing question only in its own field
        fixes = lint(text, lang, profile["facts"])
        if not fixes:
            try:
                rv = llm.json(REVIEWER, f"FACTS:\n{profile['facts']}\n\nSKILLS:\n{profile['skills']['strong']}\n\nJOB:\n{job_text[:1500]}\n\nPROPOSAL:\n{text}",
                              required=("ok",))
                if not rv.get("ok"):
                    fixes = [str(x)[:160] for x in rv.get("fixes", [])][:4] or ["make it more specific to this job"]
            except LLMError as e:
                fixes = []  # lint passed; reviewer outage should not block a clean draft
                history.append({"round": rnd, "reviewer_error": str(e)})
        history.append({"round": rnd, "words": len(text.split()), "fixes": fixes})
        if not fixes:
            break
    status = "ready" if not fixes else "needs_human"
    out = {"status": status, "proposal": text, "price_suggestion": draft.get("price_suggestion"),
           "rounds": history, "open_fixes": fixes}
    if trace:
        trace("writer+reviewer", job.get("key"), {k: v for k, v in out.items() if k != "proposal"})
    return out
