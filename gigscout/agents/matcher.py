"""Matcher agent: scores how well a job fits the freelancer's profile.

A transparent feature score (skills, budget, competition, freshness, language) is
computed first. The LLM then judges fit from the full text; the final score blends
both, so one bad model answer cannot push a poor job to the top.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from ..llm import LLM, LLMError

USD_PER = {"USD": 1, "USDC": 1, "USDT": 1, "IDR": 1 / 16300, "INR": 1 / 84.5, "EUR": 1.08, "GBP": 1.27,
           "CAD": 0.72, "AUD": 0.65, "SGD": 0.75, "SOL": 140}


def to_usd(amount, currency):
    if amount is None:
        return None
    rate = USD_PER.get((currency or "USD").upper().replace("$", "").strip() or "USD")
    return round(amount * rate, 2) if rate else None


def detect_lang(text: str) -> str:
    id_words = len(re.findall(r"\b(yang|dan|untuk|dengan|saya|kami|tidak|akan|bisa|dalam|membuat|proyek)\b", text.lower()))
    return "id" if id_words >= 3 else "en"


def features(job: dict, profile: dict) -> dict:
    text = f"{job.get('title', '')} {job.get('description', '')} {' '.join(job.get('tags') or [])}".lower()
    has = lambda kw: re.search(r"(?<![a-z0-9])" + re.escape(kw) + r"(?![a-z0-9])", text) is not None
    strong = [s for s in profile["skills"]["strong"] if has(s)]
    some = [s for s in profile["skills"]["some"] if has(s)]
    avoid = [a for a in profile["preferences"]["avoid"] if has(a)]
    budget = to_usd(job.get("budget_max") or job.get("budget_min"), job.get("currency"))
    bids = job.get("bids")
    age_h = None
    if job.get("posted_at"):
        try:
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(job["posted_at"])).total_seconds() / 3600
        except ValueError:
            pass
    lang = detect_lang(text)
    s = 30
    s += min(30, 10 * len(strong) + 4 * len(some))
    s -= 25 * len(avoid)
    if budget is not None:
        if budget < profile["preferences"]["min_budget_usd"]:
            s -= 15
        elif budget > 5000:  # usually a full product or a full-time salary: out of reach for a solo gig
            s -= 10
        else:
            s += 10
    if bids is not None and job.get("source") != "devpost":
        cap = profile["preferences"]["max_competition_bids"]
        s += 15 if bids <= 10 else 5 if bids <= 25 else 0 if bids <= cap else -20 if bids <= 2 * cap else -35
    if age_h is not None:
        s += 10 if age_h <= 12 else 5 if age_h <= 48 else -5
    if lang in profile["languages"]:
        s += 5
    return {"score": max(0, min(100, s)), "skills_hit": strong + some, "avoid_hit": avoid, "budget_usd": budget,
            "bids": bids, "age_h": round(age_h, 1) if age_h is not None else None, "lang": lang}


SYSTEM = """You match freelance jobs to one freelancer. Be strict and honest: a job fits only if the freelancer
can deliver it with the listed skills and facts, remotely, without a paid membership. Penalise vague scope,
unrealistic budgets for the scope, and roles outside the profile.
Return JSON: {"fit": 0-100, "why": "one sentence", "risks": [short strings], "deliverable": "what would be handed over"}."""


def match(job: dict, profile: dict, llm: LLM | None = None, trace=None, use_llm: bool = True) -> dict:
    f = features(job, profile)
    result = {**f, "final": f["score"], "by": "features"}
    if use_llm and llm and llm.available:
        prompt = (f"PROFILE:\nheadline: {profile['headline']}\nskills: {profile['skills']}\nfacts: {profile['facts']}\n\n"
                  f"JOB ({job.get('source')}): {job.get('title')}\nbudget: {job.get('budget_min')}-{job.get('budget_max')} "
                  f"{job.get('currency')} (~${f['budget_usd']})\nbids so far: {job.get('bids')}\n\n{job.get('description', '')[:3500]}")
        try:
            r = llm.json(SYSTEM, prompt, required=("fit", "why"))
            fit = max(0, min(100, int(float(r["fit"]))))
            result.update(llm_fit=fit, why=str(r["why"])[:300], risks=[str(x)[:120] for x in r.get("risks", [])][:4],
                          deliverable=str(r.get("deliverable", ""))[:200], final=round(0.5 * f["score"] + 0.5 * fit),
                          by="features+llm")
        except (LLMError, ValueError, TypeError) as e:
            result["llm_error"] = str(e)
    if trace:
        trace("matcher", job.get("key"), result)
    return result
