"""Orchestrator: Scout -> Guard -> Matcher -> Writer/Reviewer, with a trace of every step.

Run: python -m gigscout.orchestrator [--no-llm] [--sources a,b] [--out public/data]

Guardrails:
- each source runs in its own thread with a timeout; a failing board is logged, not fatal
- the LLM has a per-run call budget; expensive agents only see the jobs that survive cheaper ones
- every agent decision is written to the run trace so a human can audit why a job was picked
- nothing is ever sent to a client: drafts wait for a human
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .agents.guard import guard, rule_check
from .agents.matcher import match
from .agents.writer import write_and_review
from .llm import LLM, BudgetExceeded
from .sources import SOURCES

ROOT = Path(__file__).resolve().parent.parent


class Trace:
    def __init__(self):
        self.t0 = time.monotonic()
        self.steps = []

    def __call__(self, agent, subject, data, ms=None):
        self.steps.append({"t": round(time.monotonic() - self.t0, 2), "agent": agent, "subject": subject,
                           "ms": ms, "data": data})


def scout(sources: dict, trace: Trace, timeout_s: float = 90) -> list[dict]:
    jobs = []
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futs = {name: (pool.submit(fn), time.monotonic()) for name, fn in sources.items()}
        for name, (fut, start) in futs.items():
            try:
                got = fut.result(timeout=max(1, timeout_s - (time.monotonic() - start)))
                jobs += [j.to_dict() for j in got]
                trace("scout", name, {"ok": True, "jobs": len(got)}, ms=int((time.monotonic() - start) * 1000))
            except FutTimeout:
                trace("scout", name, {"ok": False, "error": f"timeout after {timeout_s}s"})
            except Exception as e:  # one broken board must not stop the run
                trace("scout", name, {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"})
    return jobs


def same_post(title: str) -> str:
    """A title as boards repeat it: Freelancer reposts a job as "Title -- 2", "Title -- 3"."""
    t = re.sub(r"\s+", " ", title.lower()).strip()
    return re.sub(r"\s*--\s*\d+$", "", t)


def run(out_dir: Path, use_llm: bool = True, source_names=None, llm_match_top: int = 15, write_top: int = 5,
        profile_path: Path = ROOT / "profile.json") -> dict:
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "runs").mkdir(exist_ok=True)
    board_path = out_dir / "board.json"
    board = json.loads(board_path.read_text(encoding="utf-8")) if board_path.exists() else {"jobs": {}}
    trace = Trace()
    llm = LLM() if use_llm else None
    started = datetime.now(timezone.utc)

    sources = {k: v for k, v in SOURCES.items() if not source_names or k in source_names}
    jobs = scout(sources, trace)
    new = [j for j in jobs if j["key"] not in board["jobs"]]
    # refresh fast-changing fields (bid counts) for jobs we already know
    for j in jobs:
        if j["key"] in board["jobs"]:
            board["jobs"][j["key"]]["job"]["bids"] = j.get("bids")
    trace("orchestrator", "dedupe", {"fetched": len(jobs), "new": len(new)})

    # Guard: rules for all new jobs, LLM only for borderline ones
    for j in new:
        j["_guard"] = guard(j, llm, trace)
    allowed = [j for j in new if j["_guard"]["verdict"] != "block" and not j["_guard"]["misfit"]]

    # Matcher: cheap features for all, LLM opinion for the best few
    for j in allowed:
        j["_match"] = match(j, profile, use_llm=False)
    allowed.sort(key=lambda j: j["_match"]["score"], reverse=True)
    for j in allowed[:llm_match_top]:
        try:
            j["_match"] = match(j, profile, llm, trace, use_llm=use_llm)
        except BudgetExceeded as e:
            trace("orchestrator", "budget", {"stopped": "matcher", "reason": str(e)})
            break
    allowed.sort(key=lambda j: j["_match"]["final"], reverse=True)

    # Writer + Reviewer: drafts for the top jobs that are not hackathons. A repost of a job that already
    # has a draft (this run or an earlier one) gets none: one proposal per job, and no model calls spent twice.
    drafted = 0
    has_draft = {(e["job"].get("source"), same_post(e["job"].get("title", ""))) for e in board["jobs"].values() if e.get("draft")}
    for j in allowed:
        if drafted >= write_top or not (use_llm and llm and llm.available):
            break
        if j["source"] == "devpost" or j["_match"]["final"] < 55:
            continue
        twin = (j["source"], same_post(j.get("title", "")))
        if twin in has_draft:
            trace("orchestrator", j["key"], {"skipped": "repost of a job that already has a draft"})
            continue
        try:
            j["_draft"] = write_and_review(j, profile, j["_match"]["lang"], llm, trace)
            drafted += 1
            has_draft.add(twin)
        except BudgetExceeded as e:
            trace("orchestrator", "budget", {"stopped": "writer", "reason": str(e)})
            break

    now = started.isoformat()
    for j in new:
        board["jobs"][j["key"]] = {"first_seen": now, "job": {k: v for k, v in j.items() if not k.startswith("_")},
                                   "guard": j.get("_guard"), "match": j.get("_match"), "draft": j.get("_draft")}
    # Rules improve every day (red team, rule-smith). Re-judge stored jobs with today's rules so a scam that
    # slipped past an older rule set does not stay on the shortlist. Rules only: free and deterministic.
    rechecked = 0
    for key, e in board["jobs"].items():
        g, jb = e.get("guard") or {}, e["job"]
        score, reasons, misfit, _ = rule_check(f"{jb.get('title', '')}\n{jb.get('description', '')}", jb.get("flags"),
                                               jb.get("title", ""))
        new_reasons = [r for r in reasons if r not in g.get("reasons", [])]
        new_misfit = [m for m in misfit if m not in g.get("misfit", [])]
        if (score >= 3 and g.get("verdict") != "block") or new_misfit:
            g = {**g, "reasons": g.get("reasons", []) + new_reasons, "misfit": g.get("misfit", []) + new_misfit,
                 "rechecked": now}
            if score >= 3:
                g["verdict"] = "block"
                e["draft"] = None  # never keep a proposal for a job we now consider a scam
            e["guard"] = g
            rechecked += 1
            trace("guard", key, {"recheck": g["verdict"], "reasons": new_reasons, "misfit": new_misfit})
        elif 1 <= score < 3 and g.get("verdict") == "allow" and new_reasons:
            # a newer rule says a human should look first
            e["guard"] = {**g, "verdict": "review", "reasons": g.get("reasons", []) + new_reasons, "rechecked": now}
            rechecked += 1
            trace("guard", key, {"recheck": "review", "reasons": new_reasons})
    cutoff = (started - timedelta(days=7)).isoformat()
    board["jobs"] = {k: v for k, v in board["jobs"].items() if v["first_seen"] >= cutoff}
    board["updated"] = now

    summary = {"run_at": now, "duration_s": round(time.monotonic() - trace.t0, 1), "fetched": len(jobs), "new": len(new),
               "blocked": sum(1 for j in new if j["_guard"]["verdict"] == "block"),
               "misfit": sum(1 for j in new if j["_guard"]["verdict"] != "block" and j["_guard"]["misfit"]),
               "llm_calls": llm.calls if llm else 0, "llm_tokens": llm.tokens if llm else 0, "drafts": drafted, "rechecked": rechecked,
               "sources": {s["subject"]: s["data"] for s in trace.steps if s["agent"] == "scout"}}
    run_id = started.strftime("%Y%m%dT%H%M%SZ")
    (out_dir / "runs" / f"{run_id}.json").write_text(json.dumps({"summary": summary, "trace": trace.steps}, ensure_ascii=False, indent=1), encoding="utf-8")
    board_path.write_text(json.dumps(board, ensure_ascii=False, indent=1), encoding="utf-8")
    runs = sorted(p.stem for p in (out_dir / "runs").glob("*.json"))
    for old in runs[:-60]:  # keep the last 60 traces
        (out_dir / "runs" / f"{old}.json").unlink()
    idx_path = out_dir / "runs.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else []
    idx = ([{"id": run_id, **summary}] + idx)[:60]
    idx_path.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--sources", default="")
    ap.add_argument("--out", default=str(ROOT / "public" / "data"))
    a = ap.parse_args()
    s = run(Path(a.out), use_llm=not a.no_llm, source_names=[x for x in a.sources.split(",") if x])
    print(json.dumps(s, indent=1))


if __name__ == "__main__":
    main()
