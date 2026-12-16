"""Guard agent: blocks scams, account trading and jobs we cannot legally or cheaply take.

Deterministic rules run first (fast, explainable, free). Only posts the rules call
borderline go to the LLM for a second opinion, so most of the run costs no tokens.
Rules come from real messages received while freelancing (see tests/test_guard.py).
"""
from __future__ import annotations

import re

from ..llm import LLM, LLMError

# (pattern, weight, reason). Weights add up; >= 3 blocks, 1-2 is "review".
SCAM_RULES = [
    (r"\b(order|payment) (is |has been )?(already )?(confirmed|placed|completed)\b.{0,80}\b(check|review|open|see)\b", 3,
     "fake 'order already placed' message, usually followed by a malicious attachment"),
    (r"\b(order|everything|all)\b.{0,60}\b(placed|ready|prepared|confirmed|submitted)\b.{0,120}\b(attach\w*|file i sent|the file|open)\b", 3,
     "claims an order is ready and points to a file (fake-order attachment pattern)"),
    (r"\b(download|install)\b.{0,40}\b(installer|setup|our app|the app|from our (site|website|link))\b.{0,80}\b(run|open|launch)\b", 3,
     "asks you to download and run their installer"),
    (r"\bkyc\b.{0,60}\b(for me|my (exchange )?account|per account)\b|\bpass\b.{0,20}\b(kyc|verification)\b.{0,40}\b(for|my|per)\b", 3,
     "pays you to pass identity checks for someone else's account"),
    (r"\bfake\b.{0,30}\breviews?\b|\b\d+\s*(5|five)[- ]star\s*reviews?\b", 3, "buys fake reviews"),
    (r"\bakun\b.{0,40}\b(gajian|rutin gajian|rekening)\b", 3, "rents an account that receives payouts (money mule)"),
    (r"\.(html?|exe|scr|bat|cmd|msi|lnk|iso)\b.{0,40}\b(attach|attached|open it|download it)\b|\b(attached|attachment)\b.{0,40}\.(html?|exe|scr|bat|cmd|msi|lnk|iso)\b", 3,
     "asks to open an attached web page or executable"),
    (r"\b(build|run|compile|install)\b.{0,60}\b(source code|the code|repo|project)\b.{0,80}\b(before|first)\b.{0,60}\b(budget|pay|payment|discuss)", 3,
     "wants unpaid build of their code before any payment talk (malware delivery pattern)"),
    (r"\b(build|run|compile)\b.{0,40}\b(application|app|code|project)\b.{0,120}\b(after that|then|later|afterwards)\b.{0,60}\b(budget|pay|payment|rate)\b", 3,
     "unpaid build of the client's code first, payment talk only afterwards (malware delivery pattern)"),
    (r"\bfirst task\b.{0,80}\b(build|run|review and build)\b", 2, "first task is to build or run their code"),
    (r"\b(windows) (environment|pc|machine)\b.{0,60}\bpython\b", 1, "insists on running code on your own Windows machine"),
    (r"\b(wtb|want to buy|beli|dibeli|jual)\b.{0,30}\bakun\b|\bakun\b.{0,30}\b(linkedin|adsense|shopee|tiktok|gmail)\b", 3,
     "account trading (violates platform terms)"),
    (r"\b(adsense)\b.{0,40}\b(approved|fresh|dibeli|beli)\b", 3, "AdSense account trading"),
    (r"\b(registration|activation|training|starter) fee\b|\bpay (a )?(small )?fee to (start|apply|join)\b|\bbayar\b.{0,20}\b(pendaftaran|deposit)\b", 3,
     "asks the freelancer to pay to get the job"),
    (r"\b(seed phrase|private key|mnemonic|recovery phrase)\b", 3, "asks for wallet secrets"),
    (r"\b(whats ?app|telegram|wa)\b.{0,40}\b(only|contact me|chat me|hubungi)\b.{0,40}\b(outside|luar|directly)\b", 2,
     "moves the conversation off-platform"),
    (r"\b(bypass|lolos)\b.{0,30}\b(ai detector|turnitin|detector)\b", 3, "asks to cheat a detector"),
    (r"\b(fake|palsu)\b.{0,20}\b(review|ulasan|kuesioner|questionnaire)\b", 3, "fake reviews or survey answers"),
    (r"\bcommission[- ]only\b|\b100% commission\b", 2, "commission-only, no guaranteed pay"),
    (r"\b(binary|matrix|unilevel)\s+(mlm|plan)\b|\bmlm\b|\bponzi\b|\bpyramid scheme\b", 3, "MLM or pyramid scheme platform"),
    # Seen daily in Telegram "jobs" groups: illegal services dressed up as offers.
    (r"\b(hacker for hire|hacking services?|phishing (link|page)s?|scam ?pages?|website attacks?|social media hacking|"
     r"cc ?\(?(non)?vbv|carding|darkweb|2fa (&|and) security bypass|grades? (change|changing|manipulation)|crypto (mix|washing))\b", 3,
     "offers illegal hacking or fraud services"),
    (r"\b(passport|driver'?s license|ssn|bank statements?|utility bills?|id card)\b.{0,120}\b(available|for sale|all countries)\b|"
     r"\b(fresh|authentic)\b.{0,40}\bdocuments?\b.{0,40}\bavailable\b", 3, "sells forged identity documents"),
    (r"\busdt\b.{0,120}\b(avoid (tariffs|tax)|above (the )?market (rate|price))\b|\b(above (the )?market (rate|price))\b.{0,120}\busdt\b", 3,
     "buys crypto above market price (money laundering pattern)"),
    (r"\bproxy interview\b|\binterview support\b.{0,120}\b(proxy|selection guarantee|confidential|coding round)\b", 3,
     "proxy interviews / test cheating for hire"),
    # Gift cards bought for crypto is the usual cash-out route for stolen or scam-bought cards. Building one
    # can be legit, so it asks a human (weight 2: review) rather than blocking.
    (r"\bgift ?cards?\b.{0,160}\b(crypto(currency)?|usdt|btc|bitcoin|eth|ltc)\b|\b(crypto(currency)?|usdt|btc|bitcoin)\b.{0,160}\bgift ?cards?\b", 2,
     "gift cards traded for crypto: a common cash-out route for stolen cards; check the client's licence and anti-money-laundering checks first"),
    (r"\b(bot|traffic) filtering\b.{0,80}\b(user[- ]agent|ip|geo)\b.{0,120}\b(pixel|capi|ads?|reviewers?)\b|\bcloak(ing|er)\b", 3,
     "ad cloaking: shows reviewers a safe page and visitors something else"),
    (r"\bkyc\b.{0,40}\b(verify|verifikasi)\b.{0,40}\b(for me|untuk saya|akun saya)\b", 3, "asks you to pass KYC for someone else"),
    # Building the platform is the job, but the platform itself is illegal in most of the markets these posts target.
    (r"\bcolou?r prediction\b|\b(judi|slot gacor|togel|situs slot)\b|\b(betting|casino|gambling)\b.{0,40}\b(website|platform|app|script)\b", 3,
     "illegal gambling platform (colour prediction, slots, betting)"),
]

# Not scams, but jobs this profile should skip (platform locks, wrong field).
FIT_RULES = [
    (r"\b(sales (person|agent|representative)|telemarketing|lead generation|media buyer|affiliate)\b", "sales or marketing role"),
    (r"\b(host live|kameramen|videographer|on[- ]camera|selfi)\b", "on-camera or on-site role"),
    (r"\bfull[- ]?time\b.{0,40}\b(office|onsite|on-site|wfo)\b", "full-time on-site role"),
]


# Judged on the full text.
TERMS_RULES = [
    (r"\b(re)?captcha\b.{0,200}\b(manual|by hand|click)\b|\bi'?m not a robot\b", "paid CAPTCHA solving for someone's scraper (against site terms)"),
    (r"\b(vfs|bls|tlscontact|visa)\b.{0,80}\b(agendar|appointment|slot|booking|book)\b.{0,80}\b(bot|automat\w*)\b|"
     r"\b(bot|automat\w*)\b.{0,80}\b(agendar|appointment|slot|booking)\b.{0,80}\b(vfs|bls|tlscontact|visa)\b",
     "visa appointment slot bot (against the booking site's terms, accounts get banned)"),
]


def rule_check(text: str, flags: list | None = None, title: str | None = None) -> tuple[int, list[str], list[str], list[str]]:
    t = text.lower()
    score, reasons, misfit, notes = 0, [], [], []
    for pat, w, why in SCAM_RULES:
        if re.search(pat, t, re.S):
            score += w
            reasons.append(why)
    # role fit is judged on the title: descriptions of dev jobs often mention "sales" or "leads" as features
    for pat, why in FIT_RULES:
        if re.search(pat, (title if title is not None else text).lower(), re.S):
            misfit.append(why)
    for pat, why in TERMS_RULES:
        if re.search(pat, t, re.S):
            misfit.append(why)
    for f in flags or []:
        if f in ("qualified", "pf_only"):
            misfit.append(f"platform lock: {f} (needs paid membership or minimum balance)")
        if f == "human_only":
            notes.append("listing does not accept AI-agent submissions: a human must write and submit")
    return score, reasons, misfit, notes


SYSTEM = """You review freelance job posts and client messages for scams before a freelancer replies.
Scam families: fake 'order placed/paid, open the attached file or download link' messages; asking the developer to
download, clone, build or run the client's code/installer before any agreed payment (malware); pay-to-apply,
activation, admin or shipping fees; buying or renting aged accounts; asking for seed phrases, signing messages or
connecting a wallet on a link; paying someone to pass identity/KYC/face verification or to open accounts in their
own name; moving to off-platform chats to avoid escrow. Scammers reword things, mix Indonesian and English and
avoid keywords, so judge the intent. Legit clients can be terse or pushy and legit jobs may involve wallets, KYC
features or installers as the PRODUCT being built; do not flag those.
Return JSON: {"verdict": "allow"|"review"|"block", "family": "short name or none", "confidence": 0-1, "reasons": [short strings]}."""

# Broad, cheap triggers for the semantic layer. They do not block anything themselves.
RISK_HINTS = re.compile(
    r"\b(fee|biaya|deposit|wallet|dompet|seed|phrase|kata pemulihan|private key|kyc|ktp|verif\w*|identity|identitas|"
    r"download|unduh|install\w*|execute|jalankan|launcher|attach\w*|lampiran|berkas|invoice|escrow|akun|account|"
    r"rent|sewa|dapp|connect|sign\w*|starter kit|equipment|zip|clone|setup script|telegram|whatsapp)\b", re.I)


def guard(job: dict, llm: LLM | None = None, trace=None, deep: bool | None = None) -> dict:
    """Layer 1: rules (free, explainable). Layer 2: LLM reads intent when rules are unsure, when the text
    contains risk hints, or always with deep=True (used for client chats). The LLM can raise a verdict but
    never lower a rule block, and an LLM failure never turns a verdict into "allow"."""
    text = f"{job.get('title', '')}\n{job.get('description', '')}"
    score, reasons, misfit, notes = rule_check(text, job.get("flags"), job.get("title", ""))
    verdict = "block" if score >= 3 else "review" if score >= 1 else "allow"
    result = {"verdict": verdict, "scam_score": score, "reasons": reasons, "misfit": misfit, "notes": notes, "by": "rules"}
    hinted = bool(RISK_HINTS.search(text))
    want_llm = verdict == "review" or (verdict == "allow" and (deep or (deep is None and hinted)))
    if want_llm and llm and llm.available:
        try:
            r = llm.json(SYSTEM, text[:3000], required=("verdict", "reasons"))
            v = r.get("verdict")
            if v in ("allow", "review", "block"):
                rank = {"allow": 0, "review": 1, "block": 2}
                new = v if verdict == "review" else max(verdict, v, key=rank.get)  # rules-allow can only go up
                result.update(verdict=new, reasons=reasons + [f"LLM: {x}" for x in r.get("reasons", [])][:4],
                              by="rules+llm", llm_family=r.get("family"), llm_confidence=r.get("confidence"))
        except LLMError as e:
            result["llm_error"] = str(e)
            if verdict == "allow" and hinted and deep:
                result["verdict"] = "review"  # could not double-check a risky-looking chat: ask a human
    if trace:
        trace("guard", job.get("key"), result)
    return result
