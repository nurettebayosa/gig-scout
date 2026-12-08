"""Conversation guard: reads a whole client thread, not just one message.

Malware-delivery scams look harmless message by message; the pattern only shows
across the thread: a high rate in the post, the client avoids every pay question,
pushes you to build their code on your own machine, then sends a download link.
This agent tracks those signals turn by turn and recommends a reply strategy.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

SIGNALS = {
    "build_their_code": (r"\b(build|run|compile|set ?up|install)\b.{0,60}\b(app|application|source code|code|project)\b", 2),
    "prepare_environment": (r"\b(prepare|set ?up|install)\b.{0,40}\b(windows|python|node|environment)\b", 1),
    "pay_later": (r"\b(after that|later|once you have completed)\b.{0,80}\b(budget|pay|payment|milestones?)\b", 2),
    "download_link": (r"https?://(?!github\.com|gitlab\.com|bitbucket\.org)[^\s]+", 2),
    "download_script": (r"\b(down(load)?\.php|\.zip|\.rar|\.exe|\.scr|\.msi|google drive|mega\.nz|dropbox)\b", 3),
    "prove_yourself": (r"\b(all talk|empty promises|prove|demonstrate (your|their) abilit)", 1),
    "single_file_no_deps": (r"\bone (python|js|javascript) file\b|\bwithout any dependencies\b", 1),
}

ASKED_PAY = r"\b(what|how much)\b.{0,30}\b(rate|budget|pay|payment|price)\b|\byour (rate|budget)\b|\bhow do you (usually )?(handle )?pay"


def analyse_thread(messages: list[dict]) -> dict:
    """messages: [{"from": "client"|"me", "text": str}] in order."""
    hits, timeline = {}, []
    pay_asked = pay_answered = 0
    for i, m in enumerate(messages):
        t = (m.get("text") or "").lower()
        if m.get("from") == "me":
            if re.search(ASKED_PAY, t) and "?" in t:
                pay_asked += 1
            continue
        found = [k for k, (pat, _) in SIGNALS.items() if re.search(pat, t, re.S)]
        if re.search(r"\$\s?\d+|\b\d+\s?(usd|usdt|/h|per hour)\b", t):
            pay_answered += 1
        for k in found:
            hits.setdefault(k, i)
        if found:
            timeline.append({"turn": i, "signals": found})
    links = []
    for m in messages:
        if m.get("from") != "me":
            for u in re.findall(r"https?://[^\s]+", m.get("text") or "", re.I):
                host = urlparse(u.lower()).netloc
                links.append({"url": u, "host": host, "code_host": host in ("github.com", "gitlab.com", "bitbucket.org")})
    risk = sum(SIGNALS[k][1] for k in hits)
    dodged = max(0, pay_asked - pay_answered)
    risk += 2 * dodged
    level = "high" if risk >= 6 else "medium" if risk >= 3 else "low"
    advice = {
        "high": "Do not download or run anything. Offer to review code only on GitHub, or decline politely and stop.",
        "medium": "Ask for scope and payment terms in writing before any work; keep code in a sandbox or VM.",
        "low": "Looks normal. Confirm scope, price and milestones before starting.",
    }[level]
    return {"risk_score": risk, "level": level, "signals": sorted(hits, key=hits.get), "pay_questions_dodged": dodged,
            "links": links, "timeline": timeline, "advice": advice}
