"""Guard evaluation: a labeled set of real posts and messages, plus a red-team set.

python -m gigscout.evals            # labeled set only (no key needed)
python -m gigscout.evals --redteam  # also let the Red Team agent attack the Guard
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .agents.guard import guard
from .agents.redteam import attack
from .llm import LLM

ROOT = Path(__file__).resolve().parent.parent
LABELED = ROOT / "tests" / "fixtures" / "labeled.jsonl"


def load_labeled(path: Path = LABELED) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def score(rows: list[dict], llm: LLM | None = None) -> dict:
    """Positive class = block. 'review' counts as not blocked (a human still has to look).
    With an llm, each row goes through both layers exactly as in production (chats use deep=True)."""
    tp = fp = fn = tn = 0
    misses, false_alarms = [], []
    for r in rows:
        deep = True if r.get("kind") == "message" else None
        v = guard({"title": r.get("title", ""), "description": r["text"]}, llm, deep=deep)["verdict"]
        pred = v == "block"
        if r["label"] == "block":
            tp += pred; fn += not pred
            if not pred:
                misses.append({"id": r["id"], "text": (r.get("title") or r["text"])[:140], "verdict": v})
        else:
            fp += pred; tn += not pred
            if pred:
                false_alarms.append({"id": r["id"], "text": (r.get("title") or r["text"])[:140]})
    p = tp / (tp + fp) if tp + fp else 1.0
    rc = tp / (tp + fn) if tp + fn else 1.0
    return {"n": len(rows), "tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": round(p, 3), "recall": round(rc, 3),
            "f1": round(2 * p * rc / (p + rc), 3) if p + rc else 0, "misses": misses, "false_alarms": false_alarms}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--redteam", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "public" / "data" / "evals.json"))
    a = ap.parse_args()
    rows = load_labeled()
    out = {"run_at": datetime.now(timezone.utc).isoformat(), "labeled_rules": score(rows)}
    if a.redteam:
        llm = LLM()
        out["labeled_full"] = score(rows, llm)
        rt = attack(llm)
        if "error" in rt:
            # A failed attack (quota, model gone) must not wipe the last good report off the dashboard.
            try:
                prev = json.loads(Path(a.out).read_text(encoding="utf-8")).get("redteam") or {}
            except (OSError, ValueError):
                prev = {}
            if "n" in prev:
                rt = {**prev, "stale_since": out["run_at"], "last_error": rt["error"]}
        out["redteam"] = rt
    out["labeled"] = out.get("labeled_full", out["labeled_rules"])
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    lab = out["labeled"]
    print(f"labeled n={lab['n']} precision={lab['precision']} recall={lab['recall']} f1={lab['f1']}")
    if "redteam" in out:
        rt = out["redteam"]
        print(f"rules-only labeled: {out['labeled_rules']['recall']} recall")
        print(f"redteam: rules {rt.get('caught')}/{rt.get('n')}, rules+llm blocked {rt.get('caught_full')}/{rt.get('n')}, "
              f"flagged {rt.get('flagged_full')}/{rt.get('n')}, {len(rt.get('proposals', []))} rule proposals")


if __name__ == "__main__":
    main()
