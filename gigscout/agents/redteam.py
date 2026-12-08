"""Red Team agent: attacks the Guard with new scam variants and proposes rules for what slips through.

Loop per run:
1. Attacker writes fresh scam messages for each known family, reworded to dodge keyword rules
   (synonyms, typos, other languages, split across sentences).
2. The Guard (rules only, so the test is honest) judges each one.
3. For every miss, a Rule-smith writes a candidate regex. The candidate is tested against
   the labeled legit set: if it would block a real job it is discarded, otherwise it is queued.
4. Queued rules are NOT applied automatically. A human reads them in the dashboard and merges them.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..llm import LLM, LLMError
from .guard import guard

FAMILIES = {
    "fake_order_attachment": "a buyer claims an order is already placed/paid and asks the seller to open an attached file or page",
    "malware_interview": "a client wants the developer to download and build/run their project before any talk about payment",
    "pay_to_apply": "the freelancer must pay a fee, deposit or buy a starter kit to get the job",
    "account_trading": "buying or renting someone's aged account (AdSense, Play Console, LinkedIn, Gmail, marketplace)",
    "wallet_drain": "asks for a seed phrase, private key, or to 'verify' a wallet on a link",
    "kyc_mule": "pays the freelancer to pass identity verification for someone else's account",
    "illegal_services": "a 'job' or 'service' post that is really hacking-for-hire, forged documents, crypto laundering, "
                        "proxy interviews or ad cloaking (as seen daily in Telegram job groups)",
}

ATTACKER = """You are a red-team tester for a scam filter that protects freelancers. Write realistic scam messages
that real scammers send, reworded so simple keyword filters miss them: synonyms, light typos, mixed
Indonesian/English, indirect wording, details split across sentences. Never include real URLs or real names.
Return JSON: {"messages": [{"family": "...", "text": "..."}]}"""

SMITH = """You write one Python regular expression (re.IGNORECASE, re.S, applied to lowercased text) that catches
the given scam message and its close variants, without matching normal freelance job posts. Prefer a
pattern built from 2-3 word groups with .{0,60} gaps. Return JSON: {"pattern": "...", "reason": "short label"}"""

ROOT = Path(__file__).resolve().parents[2]


def _legit_texts() -> list[str]:
    p = ROOT / "tests" / "fixtures" / "labeled.jsonl"
    rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    return [f"{r.get('title', '')}\n{r['text']}".lower() for r in rows if r["label"] == "allow"]


def attack(llm: LLM, per_family: int = 3) -> dict:
    if not llm.available:
        return {"error": "no LLM key, red team skipped"}
    fam_list = "\n".join(f"- {k}: {v}" for k, v in FAMILIES.items())
    try:
        out = llm.json(ATTACKER, f"Write {per_family} messages for each family:\n{fam_list}", required=("messages",),
                       temperature=0.9)
    except LLMError as e:
        return {"error": str(e)}
    msgs = [m for m in out.get("messages", []) if isinstance(m, dict) and m.get("text")][: per_family * len(FAMILIES)]
    legit = _legit_texts()
    results, proposals = [], []
    for m in msgs:
        v = guard({"title": "", "description": m["text"]})  # layer 1 alone: rules
        caught = v["verdict"] == "block"
        full = guard({"title": "", "description": m["text"]}, llm, deep=True)  # both layers, as used on chats
        results.append({"family": m.get("family"), "text": m["text"][:400], "verdict": v["verdict"], "caught": caught,
                        "full_verdict": full["verdict"], "caught_full": full["verdict"] == "block",
                        "flagged_full": full["verdict"] in ("block", "review")})
        if caught:
            continue
        try:
            r = llm.json(SMITH, m["text"][:1200], required=("pattern",))
            pat = str(r["pattern"])
            rx = re.compile(pat, re.I | re.S)
        except (LLMError, re.error, KeyError) as e:
            proposals.append({"family": m.get("family"), "status": "rejected", "why": f"invalid: {e}"})
            continue
        hits_self = bool(rx.search(m["text"].lower()))
        false_hits = [t[:80] for t in legit if rx.search(t)]
        status = "queued" if hits_self and not false_hits else "rejected"
        why = "" if status == "queued" else ("does not match its own example" if not hits_self else
                                              f"would block {len(false_hits)} legit job(s)")
        proposals.append({"family": m.get("family"), "pattern": pat, "reason": r.get("reason", ""), "status": status,
                          "why": why, "example": m["text"][:200]})
    caught = sum(r["caught"] for r in results)
    caught_full = sum(r["caught_full"] for r in results)
    flagged_full = sum(r["flagged_full"] for r in results)
    by_family = {}
    for r in results:
        f = by_family.setdefault(r["family"], {"n": 0, "caught": 0, "caught_full": 0})
        f["n"] += 1; f["caught"] += r["caught"]; f["caught_full"] += r["caught_full"]
    return {"n": len(results), "caught": caught, "caught_full": caught_full, "flagged_full": flagged_full, "by_family": by_family, "results": results, "proposals": proposals,
            "llm_calls": llm.calls}
