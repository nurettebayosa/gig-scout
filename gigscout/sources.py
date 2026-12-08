"""Scout agent's tools: one fetcher per job board, all returning the same Job shape.

Each fetcher is isolated: a board that is down, slow or changed its HTML gives an
error entry in the trace, never a crashed run.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36 gig-scout"


@dataclass
class Job:
    source: str
    id: str
    title: str
    url: str
    description: str = ""
    budget_min: float | None = None
    budget_max: float | None = None
    currency: str = ""
    posted_at: str = ""          # ISO 8601 UTC
    bids: int | None = None
    tags: list = field(default_factory=list)
    client: dict = field(default_factory=dict)
    flags: list = field(default_factory=list)  # platform facts, e.g. "min_balance_required"

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        return d


def get(url: str, timeout: float = 25, accept: str = "*/*") -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _text(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _num(s: str) -> float | None:
    s = s.replace(",", "").strip()
    return float(s) if re.fullmatch(r"\d+(\.\d+)?", s) else None


# ---------------------------------------------------------------- Projects.co.id
def parse_projectscoid(page: str) -> list[Job]:
    jobs = []
    for block in re.split(r'<div class="row">\s*<div class="col-lg-2 align-left">', page)[1:]:
        m = re.search(r'<h2><a href="(https://projects\.co\.id/public/browse_projects/view/([0-9a-z]+)/[^"]+)">(.*?)</a></h2>', block, re.S)
        if not m:
            continue
        url, pid, title = m.group(1), m.group(2), _text(m.group(3))
        desc = re.search(r"</h2><p>(.*?)</p>", block, re.S)
        t = _text(block)
        budget = re.search(r"Published Budget:\s*Rp\s*([\d,]+)(?:\s*-\s*([\d,]+))?", t)
        date = re.search(r"Published Date:\s*(\d\d)/(\d\d)/(\d{4}) (\d\d):(\d\d):(\d\d) WIB", t)
        bids = re.search(r"Bid Count:\s*(\d+)", t)
        days = re.search(r"Finish Days:\s*(\d+)", t)
        owner = re.search(r'class="short-username"[^>]*><strong>\s*(.*?)</strong>', block, re.S)
        rating = re.search(r"([\d.]+)/10\.00", t)
        nproj = re.search(r"(\d+) projects", t)
        posted = ""
        if date:
            d, mo, y, hh, mi, ss = map(int, date.groups())
            posted = datetime(y, mo, d, hh, mi, ss).replace(tzinfo=timezone.utc).timestamp() - 7 * 3600  # WIB = UTC+7
            posted = datetime.fromtimestamp(posted, timezone.utc).isoformat()
        jobs.append(Job(
            source="projects.co.id", id=pid, title=title, url=url,
            description=_text(desc.group(1)) if desc else "",
            budget_min=_num(budget.group(1)) if budget else None,
            budget_max=_num(budget.group(2) or budget.group(1)) if budget else None,
            currency="IDR", posted_at=posted, bids=int(bids.group(1)) if bids else None,
            tags=[_text(x) for x in re.findall(r'<span class="tag label[^"]*">(.*?)</span>', block, re.S)],
            client={"name": _text(owner.group(1)) if owner else "", "rating": float(rating.group(1)) if rating else None,
                    "projects": int(nproj.group(1)) if nproj else None, "finish_days": int(days.group(1)) if days else None},
        ))
    return jobs


def fetch_projectscoid(pages: int = 2) -> list[Job]:
    out, seen = [], set()
    for p in range(1, pages + 1):
        page = get(f"https://projects.co.id/public/browse_projects/listing?page={p}").decode("utf-8", "replace")
        for j in parse_projectscoid(page):
            if j.id not in seen:
                seen.add(j.id)
                out.append(j)
        time.sleep(1.5)  # be polite
    return out


# ---------------------------------------------------------------- Freelancer.com (official public API)
FREELANCER_QUERIES = ("python", "laravel", "react", "telegram bot", "web scraping", "dashboard", "api", "solana")


def parse_freelancer(projects: list[dict]) -> list[Job]:
    jobs = []
    for p in projects:
        up = p.get("upgrades") or {}
        flags = [k for k in ("NDA", "sealed", "fulltime", "qualified", "pf_only") if up.get(k)]
        b = p.get("budget") or {}
        jobs.append(Job(
            source="freelancer", id=str(p["id"]), title=p.get("title", ""),
            url="https://www.freelancer.com/projects/" + p.get("seo_url", str(p["id"])),
            description=(p.get("description") or p.get("preview_description") or "")[:4000],
            budget_min=b.get("minimum"), budget_max=b.get("maximum"),
            currency=(p.get("currency") or {}).get("code", ""),
            posted_at=datetime.fromtimestamp(p.get("time_submitted", 0), timezone.utc).isoformat(),
            bids=(p.get("bid_stats") or {}).get("bid_count"),
            tags=[j.get("name") for j in p.get("jobs") or []][:8],
            client={"language": p.get("language"), "type": p.get("type")},
            flags=flags,
        ))
    return jobs


def fetch_freelancer(max_age_h: float = 48) -> list[Job]:
    seen = {}
    for q in FREELANCER_QUERIES:
        u = "https://www.freelancer.com/api/projects/0.1/projects/active/?" + urllib.parse.urlencode(
            {"query": q, "limit": 30, "full_description": "true", "job_details": "true", "compact": "true",
             "sort_field": "time_updated"})
        for p in json.loads(get(u, accept="application/json"))["result"]["projects"]:
            seen[p["id"]] = p
        time.sleep(0.5)
    cutoff = time.time() - max_age_h * 3600
    return parse_freelancer([p for p in seen.values() if p.get("time_submitted", 0) >= cutoff])


# ---------------------------------------------------------------- Superteam Earn (web3 bounties & projects)
def parse_superteam(items: list[dict]) -> list[Job]:
    jobs = []
    for it in items:
        if it.get("status") not in (None, "OPEN"):
            continue
        jobs.append(Job(
            source="superteam", id=str(it.get("id") or it.get("slug")), title=it.get("title", ""),
            url="https://earn.superteam.fun/listing/" + it.get("slug", ""),
            budget_min=it.get("minRewardAsk") or it.get("rewardAmount"),
            budget_max=it.get("maxRewardAsk") or it.get("rewardAmount"),
            currency=it.get("token") or "USDC",
            posted_at=it.get("publishedAt") or "",
            description=f"{it.get('type', 'listing').title()} by {(it.get('sponsor') or {}).get('name', '?')}, "
                        f"deadline {it.get('deadline', '?')}.",
            bids=it.get("_count", {}).get("Submission") if isinstance(it.get("_count"), dict) else None,
            tags=[it.get("type", "")],
            flags=["human_only"] if it.get("agentAccess") == "HUMAN_ONLY" else [],
            client={"name": (it.get("sponsor") or {}).get("name", ""),
                    "verified": (it.get("sponsor") or {}).get("isVerified"),
                    "deadline": it.get("deadline"), "region": it.get("region")},
        ))
    return jobs


def fetch_superteam() -> list[Job]:
    data = json.loads(get("https://earn.superteam.fun/api/listings/?take=40", accept="application/json"))
    items = data if isinstance(data, list) else data.get("listings") or data.get("data") or []
    return parse_superteam(items)


# ---------------------------------------------------------------- Devpost (online hackathons)
def parse_devpost(items: list[dict]) -> list[Job]:
    jobs = []
    for h in items:
        prize = _text(h.get("prize_amount", ""))
        amt = _num(re.sub(r"[^\d.]", "", prize)) if re.search(r"\d", prize) else None
        cur = "USD" if prize.startswith("$") and not prize.startswith("$CAD") else re.sub(r"[\d,.\s]", "", prize)[:4]
        jobs.append(Job(
            source="devpost", id=str(h["id"]), title=h.get("title", ""), url=h.get("url", ""),
            description=f"Online hackathon. Themes: {', '.join(t['name'] for t in h.get('themes', []))}. "
                        f"Submission period: {h.get('submission_period_dates', '')}.",
            budget_min=amt, budget_max=amt, currency=cur or "USD",
            bids=h.get("registrations_count"), tags=[t["name"] for t in h.get("themes", [])],
            client={"name": h.get("organization_name", ""), "period": h.get("submission_period_dates", ""),
                    "eligibility": h.get("eligibility_requirement_invite_only_description") or ""},
        ))
    return jobs


def fetch_devpost(pages: int = 2) -> list[Job]:
    items = []
    for p in range(1, pages + 1):
        u = ("https://devpost.com/api/hackathons?status[]=open&challenge_type[]=online"
             f"&order_by=prize-amount&page={p}")
        items += json.loads(get(u, accept="application/json"))["hackathons"]
    return parse_devpost(items)


SOURCES = {
    "projects.co.id": fetch_projectscoid,
    "freelancer": fetch_freelancer,
    "superteam": fetch_superteam,
    "devpost": fetch_devpost,
}
