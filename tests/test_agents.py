"""Tests use real messages and listings collected while freelancing (names removed)."""
import json
from pathlib import Path

import pytest

from gigscout.agents.guard import guard, rule_check
from gigscout.agents.matcher import detect_lang, features, to_usd
from gigscout.agents.message_guard import analyse_thread
from gigscout.agents.writer import lint
from gigscout.llm import LLM, LLMError, parse_json
from gigscout.sources import parse_devpost, parse_freelancer, parse_projectscoid, parse_superteam

FIX = Path(__file__).parent / "fixtures"
PROFILE = json.loads((Path(__file__).parent.parent / "profile.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- sources
def test_projectscoid_parser_reads_title_budget_and_bids():
    jobs = parse_projectscoid((FIX / "projectscoid_listing.html").read_text(encoding="utf-8", errors="replace"))
    assert len(jobs) >= 20
    j = next(j for j in jobs if j.id == "52691d")
    assert j.title.startswith("Penulis Konten")
    assert (j.budget_min, j.budget_max, j.currency) == (650000, 850000, "IDR")
    assert j.bids == 12 and j.client["finish_days"] == 5
    assert j.posted_at.startswith("2026-12-07T22:26")  # 05:26 WIB = 22:26 UTC the day before


def test_api_parsers():
    fl = parse_freelancer(json.loads((FIX / "freelancer.json").read_text(encoding="utf-8"))["result"]["projects"])
    assert fl and all(j.url.startswith("https://www.freelancer.com/projects/") for j in fl)
    st = parse_superteam(json.loads((FIX / "superteam.json").read_text(encoding="utf-8")))
    assert st and all(j.source == "superteam" for j in st)
    dp = parse_devpost(json.loads((FIX / "devpost.json").read_text(encoding="utf-8"))["hackathons"])
    assert dp and any(j.budget_max and j.budget_max >= 10000 for j in dp)


# ---------------------------------------------------------------- guard
@pytest.mark.parametrize("text", [
    "Hey there My order have already confirmed for your service I have completed all the details, please check the attached file order.html",
    "Hello! I've submitted my order, and everything is complete on my side. Kindly review the attachment details.html and open it",
    "DI BELI AKUN ADSENSE 2024 KEBAWAH YANG SUDAH PIN PO PLUS BLOG",
    "Cari Akun Shopee, Linkedin tahun 2023",
    "Your first task will be to review it and successfully build the application. After that, let's discuss our budget.",
    "To start you need to pay a small registration fee of $25",
    "Please send your seed phrase so I can verify the wallet",
    "I need a colour prediction game website with a dedicated admin panel. Players choose a colour and see live results.",
])
def test_guard_blocks_real_scams(text):
    assert guard({"title": "", "description": text})["verdict"] == "block"


@pytest.mark.parametrize("text", [
    "Saya membutuhkan penetration test untuk aplikasi web ERP di server uji. Laporan temuan dengan langkah reproduksi.",
    "Need a Telegram bot in Python that posts daily crypto prices from the Binance API. Budget $150.",
    "Penerjemahan dokumen fiksi bahasa Inggris ke bahasa Indonesia 102 halaman, file PDF dikonversi ke docx.",
    "Optimize D1 queries and Astro caching, reduce rows read per page.",
])
def test_guard_allows_normal_jobs(text):
    assert guard({"title": text[:40], "description": text})["verdict"] == "allow"


def test_guard_role_fit_uses_title_not_feature_list():
    _, _, misfit, _ = rule_check("Build a CRM with lead generation and sales pipeline views", title="Build AI-Powered CRM")
    assert misfit == []
    _, _, misfit, _ = rule_check("call clients daily", title="Sales Person for Small Business")
    assert misfit


def test_guard_flags_visa_slot_bots_as_misfit():
    _, _, misfit, _ = rule_check("Preciso de um bot para monitorar e agendar horarios no site da VFS para pedido de visto")
    assert any("visa appointment" in m for m in misfit)


def test_board_recheck_blocks_jobs_that_old_rules_missed(tmp_path, monkeypatch):
    from gigscout import orchestrator
    scam = {"key": "x:1", "source": "x", "id": "1", "title": "Cari yang bisa bantu", "url": "u",
            "description": "jual Akun Rapi*API Yang Rutin Gajian"}
    board = {"jobs": {"x:1": {"first_seen": "2999-01-01T00:00:00+00:00", "job": scam,
                              "guard": {"verdict": "allow", "reasons": [], "misfit": []}, "match": None,
                              "draft": {"proposal": "hi"}}}}
    (tmp_path / "board.json").write_text(json.dumps(board), encoding="utf-8")
    monkeypatch.setattr(orchestrator, "scout", lambda sources, trace: [])
    s = orchestrator.run(tmp_path, use_llm=False)
    e = json.loads((tmp_path / "board.json").read_text(encoding="utf-8"))["jobs"]["x:1"]
    assert s["rechecked"] == 1 and e["guard"]["verdict"] == "block" and e["draft"] is None


def test_guard_never_fails_open_when_llm_breaks():
    class Broken(LLM):
        def json(self, *a, **k):
            raise LLMError("down")
    r = guard({"title": "", "description": "Contact me on whatsapp only, directly outside the platform"},
              Broken(api_key="x"))
    assert r["verdict"] == "review" and "llm_error" in r


# ---------------------------------------------------------------- conversation guard (a real thread, condensed)
CARLOS = [
    {"from": "me", "text": "Hi, saw your Coin Price Tracker post. Is it still open?"},
    {"from": "client", "text": "This software is intended to be a Windows desktop application with python. Do you have experience?"},
    {"from": "client", "text": "I will provide you with the source code developed by the previous developer, and your first task will be "
                               "to review it and successfully build the application. After that, let's discuss our budget and project milestones."},
    {"from": "me", "text": "What rate do you have in mind, and how do you usually handle payment?"},
    {"from": "client", "text": "Crypto"},
    {"from": "me", "text": "What rate or budget do you have in mind?"},
    {"from": "client", "text": "First, you need to prepare a Windows environment with Python properly installed and configured. "
                               "Most developers turned out to be all talk and no action."},
    {"from": "client", "text": "One python file without any dependencies. You should find a project named CryptoTracker inside. "
                               "https://example-team-page.com"},
]


def test_thread_guard_flags_malware_interview():
    r = analyse_thread(CARLOS)
    assert r["level"] == "high"
    assert {"build_their_code", "pay_later", "download_link"} <= set(r["signals"])
    assert r["pay_questions_dodged"] == 2
    assert r["links"] and not r["links"][0]["code_host"]


def test_thread_guard_normal_client():
    r = analyse_thread([{"from": "me", "text": "What budget do you have?"},
                        {"from": "client", "text": "Around $300 fixed. Repo is on https://github.com/acme/app, scope in the README."}])
    assert r["level"] == "low"


# ---------------------------------------------------------------- matcher and writer checks
def test_matcher_features():
    assert to_usd(1630000, "IDR") == pytest.approx(100, abs=1)
    assert detect_lang("Saya membutuhkan website untuk toko dengan katalog yang rapi") == "id"
    good = features({"title": "Telegram bot in Python", "description": "python telegram bot with dashboard",
                     "budget_max": 200, "currency": "USD", "bids": 5}, PROFILE)
    crowded = features({"title": "Telegram bot in Python", "description": "python telegram bot with dashboard",
                        "budget_max": 200, "currency": "USD", "bids": 150}, PROFILE)
    sales = features({"title": "Sales agent", "description": "lead generation and telemarketing", "budget_max": 200,
                      "currency": "USD", "bids": 5}, PROFILE)
    assert good["score"] > crowded["score"] and good["score"] > sales["score"]
    assert "php" not in features({"title": "graphic design", "description": "graphics"}, PROFILE)["skills_hit"]


def test_writer_lint_catches_ai_tells_and_invented_claims():
    issues = lint("I hope this message finds you well. With 7 years of experience I will deliver seamlessly — trust me.",
                  "en", PROFILE["facts"])
    text = " ".join(issues)
    assert "AI-sounding" in text and "em dash" in text and "unsupported claim '7 years'" in text
    assert any("question" in i for i in issues)


def test_parse_json_tolerates_fences():
    assert parse_json('```json\n{"ok": true}\n```') == {"ok": True}
    with pytest.raises(ValueError):
        parse_json("no json here")


# ---------------------------------------------------------------- red team vetting (fake model, no network)
def test_redteam_drops_rules_that_would_block_real_jobs():
    from gigscout.agents import redteam

    class Fake(LLM):
        def json(self, system, user, **k):
            if "red-team" in system:
                return {"messages": [{"family": "pay_to_apply", "text": "Selamat diterima! Tolong lunasi ongkos kirim seragam dulu ya"},
                                     {"family": "pay_to_apply", "text": "Kindly settle the onboarding charge to unlock tasks"}]}
            if "ongkos kirim" in user:
                return {"pattern": r"ongkos kirim.{0,40}seragam", "reason": "shipping fee"}
            return {"pattern": r"\b(to|the)\b", "reason": "too broad"}  # would hit legit jobs

    r = redteam.attack(Fake(api_key="x"), per_family=1)
    statuses = sorted(p["status"] for p in r["proposals"])
    assert statuses == ["queued", "rejected"]
    assert any("legit" in p["why"] for p in r["proposals"] if p["status"] == "rejected")


def test_guard_sends_gift_card_to_crypto_to_a_human():
    score, reasons, _, _ = rule_check("Build a platform where users sell unused gift cards in exchange for cryptocurrency (USDT, BTC)")
    assert 1 <= score < 3 and any("gift cards" in r for r in reasons)
    score, _, _, _ = rule_check("Add a gift card balance page to our Shopify store")
    assert score == 0


def test_reposts_share_one_title():
    from gigscout.orchestrator import same_post
    assert same_post("Homes for Sale Listings Website -- 2") == same_post("Homes for Sale Listings Website")
    assert same_post("Phase - 2 of the app") != same_post("Phase of the app")


def test_budget_from_pasted_text():
    from gigscout.agents.matcher import budget_from_text
    assert budget_from_text("Budget $800, 3 weeks") == (800, "USD")
    assert budget_from_text("Pay: USD 1,200 fixed") == (1200, "USD")
    assert budget_from_text("around 1.5k USD for the MVP") == (1500, "USD")
    assert budget_from_text("Budget Rp 5.000.000 untuk landing page") == (5000000, "IDR")
    assert budget_from_text("dana 5 juta, deadline minggu depan") == (5000000, "IDR")
    assert budget_from_text("$300 to $500 depending on scope") == (500, "USD")
    assert budget_from_text("We pay $25/hour for 10 hours a week") == (None, None)
    assert budget_from_text("$15 per hour, ongoing") == (None, None)
    assert budget_from_text("No budget mentioned, 3 apps needed") == (None, None)
    assert budget_from_text("gaji 8,5 juta per bulan") == (8500000, "IDR")
    assert budget_from_text("Fee 2.5jt") == (2500000, "IDR")
    assert budget_from_text("Python 3.12 dan Django 5") == (None, None)


def test_writer_and_reviewer_see_the_same_skills_as_the_matcher():
    # A Laravel job once scored 100 for skills, then got a draft saying she doesn't work with Laravel.
    from gigscout.agents.writer import write_and_review
    seen = []

    class FakeLLM:
        def json(self, system, prompt, required=(), temperature=0):
            seen.append(system + prompt)
            return {"ok": True} if required == ("ok",) else {"proposal": "word " * 60 + "ok?"}

    profile = {"name": "A", "facts": ["Built a bot."], "skills": {"strong": ["laravel", "php"], "some": []}}
    out = write_and_review({"title": "Laravel fix"}, profile, "en", FakeLLM())
    assert out["status"] == "ready" and len(seen) == 2
    assert all("php" in s for s in seen)
