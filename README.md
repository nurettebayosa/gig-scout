# Gig Scout

Gig Scout is a team of agents that looks for paid freelance work and stops scams before anyone replies. It also drafts proposals for the jobs that fit, but a human reviews and sends every one.

**Live:** https://gig-scout-jet.vercel.app · **Video:** https://youtu.be/SJzZLwAmdOg · **Runs:** four scheduled runs a day on GitHub Actions (GitHub can delay them; 20 runs in the first 8.5 days) · **Data:** [`public/data`](public/data)

![The Blocked tab: posts the Guard stopped, each with the rule or model reason](docs/blocked.png)

## For judges: where each criterion lives

| Criterion | Where to look |
|---|---|
| Technical Architecture & Engineering Depth (35%) | [How it works](#how-it-works) (eight agents, one diagram) and [Reliability](#reliability): an LLM budget per run, model fallback, validated JSON, a trace of every step, and 31 tests with real scam messages as fixtures |
| Innovation & Originality (25%) | The Red Team attacks the Guard every day with new scam variants, and the Rule-smith turns each miss into a regex that must pass all 52 legit jobs before a human can merge it. The thread guard reads a whole client chat, not one message |
| Real-World Utility & Scalability (25%) | [Why](#why) (scams I received), [Does the Guard work?](#does-the-guard-work) (0 of 52 real jobs wrongly blocked), the MCP server any assistant can call, and [Limits](#limits) (what multi-user would take) |
| Execution & Demo Clarity (15%) | The live dashboard, the video, and [Try it](#try-it): "Check a post or chat" runs the agents live on text you paste |

## Why

I freelance on Projects.co.id, Freelancer and Fiverr, and I use Telegram job channels. Within two weeks I got:

- four Fiverr messages saying "my order is already confirmed, check the attached file"
- dozens of "we buy your AdSense / LinkedIn / Play Console account" posts
- a Telegram client with a crypto tracker job

The Telegram client looked normal at first. Over eight messages he ignored every question about pay, asked me to "prepare a Windows environment with Python" and build his code first, and then sent a download link on a copied portfolio site. That is the fake-job-interview pattern used to steal wallets and passwords.

Checking every post and chat by hand takes hours, and one tired click can cost everything. Gig Scout does that checking for me.

## How it works

```mermaid
flowchart LR
  S[Scout<br/>4 boards in parallel] --> G[Guard<br/>layer 1 rules, layer 2 LLM intent]
  G -->|block| B[(Blocked list<br/>with reasons)]
  G -->|allow| M[Matcher<br/>feature score + LLM fit]
  M -->|top jobs| W[Writer<br/>draft in client's language]
  W --> R[Reviewer<br/>lint + LLM review]
  R -->|fixes, max 2 rounds| W
  R --> H[Human reviews and sends]
  C[Client chat] --> TG[Thread guard<br/>signals across turns]
  RT[Red Team<br/>writes new scam variants] -->|attacks daily| G
  RT --> RS[Rule-smith<br/>regex for each miss]
  RS -->|vetted against legit jobs| Q[(Rule proposals<br/>human merges)]
```

| Agent | Job | Tools and state |
|---|---|---|
| **Scout** | Fetches new listings from Projects.co.id (HTML), Freelancer (public API), Superteam Earn (API) and Devpost (API) | Each source runs in its own thread with a timeout. Seen jobs are deduped against a 7-day board. |
| **Guard** | Blocks scams, account trading, pay-to-apply and MLM posts. Marks jobs this profile should skip, such as sales roles, on-camera work and CAPTCHA farms. | Layer 1: about 25 explainable rules. Layer 2: the LLM judges intent when the rules are unsure, when the text has risk hints (fee, wallet, download, KYC...), and always on client chats. The LLM can raise a verdict but never lower a rule block, and an LLM failure never turns a verdict into "allow". |
| **Matcher** | Scores fit from 0 to 100 | Transparent features (skills, budget in USD, competition, freshness, language), blended 50/50 with an LLM judgment so one bad answer cannot push a poor job to the top |
| **Writer** | Drafts a proposal in the client's language | May only use facts from [`profile.json`](profile.json), so it cannot invent experience |
| **Reviewer** | Checks the draft | Deterministic lint catches AI phrases, em dashes, length, invented "N years" claims, wrong language and a missing closing question. An LLM read follows. Fixes go back to the Writer for up to 2 rounds; anything still failing is marked `needs_human`. |
| **Red Team** | Attacks the Guard once a day with fresh scam variants in 7 families, reworded to dodge keywords and mixing Indonesian and English | Reports detection per layer and per family |
| **Rule-smith** | Writes a regex for every variant the rules missed | Tests each regex against the labeled legit jobs and drops any rule that would block a real job. Survivors wait in a queue for a human. |
| **Thread guard** | Reads a whole client chat | Tracks signals turn by turn: build-their-code, pay-later, dodged pay questions, non-repo download links. Returns a risk level and a reply strategy. |

### Does the Guard work?

`python -m gigscout.evals --redteam` writes [`public/data/evals.json`](public/data/evals.json). The dashboard's "Guard report" tab shows it.

| Test | Rules only | Rules + LLM |
|---|---|---|
| 21 fresh Red Team scams in 7 families the rules had never seen, first run | 4 blocked (19%) | **20 blocked (95%), 21 of 21 blocked or sent to a human** |
| The same test with new variants, 8 Dec 2026 | 3 blocked (14%) | **21 blocked (100%)** |
| The same test with new variants, 16 Dec 2026 | 5 blocked (24%) | **21 blocked (100%)** |
| The same test with new variants, 23 Dec 2026 | 4 blocked (19%) | **21 blocked (100%)** |
| 89 labeled real posts and messages (37 scams incl. 6 from Telegram job groups, 52 legit jobs) | 37/37 scams, 0 false blocks | 37/37 scams, **0 legit jobs blocked** |

The labeled set was used to write the rules, so its rules-only score is optimistic. That is exactly why the Red Team exists: it measures the Guard on text the rules have never seen. Rules alone are brittle (14 to 24% across runs, because the variants change every day), so the LLM layer reads intent. Rules stay the first layer because they are free, instant and explainable, and they keep working when the model is down.

**What these numbers don't prove.** The Red Team's attacker and the Guard's LLM layer are the same model family (Gemini), so 21 of 21 partly measures a model grading text written by itself; with n = 21, a 95% Wilson interval still puts the true block rate somewhere above about 85%. The 89 labeled items are real posts and messages written by people, not by the model, and are the fairer test. The Rule-smith has proposed 16 new regexes from the Red Team's misses; each is checked against the 52 legit jobs, and they wait for a human to merge them, so none is counted above.

![The Guard report tab on 23 Dec 2026: the rules alone block 19% of new scam variants, the LLM layer 100%, with results per scam family](docs/guard-report.png)

### Reliability

- **One broken board never stops a run.** Scout errors and timeouts are recorded per source. You can see them on the dashboard's health line.
- **Each run has an LLM budget.** `LLM_MAX_CALLS` defaults to 60, with a minimum gap between calls, retries with backoff on 429 and 5xx, and a fallback from `gemini-2.5-flash` to `gemini-flash-lite-latest`. If the daily Red Team run fails, the last complete report stays on the dashboard, marked as stale. The expensive agents only see jobs that survived the cheaper ones.
- **Structured outputs are validated.** JSON mode is used and required keys are checked. If the output is invalid, there is one repair attempt, then the agent gives up cleanly.
- **Every decision is traced.** Each run writes `public/data/runs/<id>.json` with every agent step, its timing and its reason. The "Agent trace" tab shows it.
- **No automatic sending.** Nothing is sent automatically to a client, platform or chat.
- **One proposal per job.** Boards repost a job as "Title -- 2"; the Writer skips a repost of a job that already has a draft, and the shortlist shows it once, marked "posted N times".
- **Old jobs meet new rules.** Every run re-judges the last 7 days of jobs with today's rules: a new scam rule blocks them, and a new "ask a human" rule (for example gift cards traded for crypto, a common cash-out route for stolen cards) moves them to review with the reason shown.
- **The page is locked down.** The dashboard sends a Content-Security-Policy (its own script, plus GitHub's raw host for the board), refuses to be framed, and sets nosniff and a Referrer-Policy.

## Try it

- **Dashboard**: the shortlist with scores and drafts, the blocked posts with reasons, open hackathons, and agent traces per run.
- **Check a post or chat**: paste a job post to run Guard, Matcher and Writer live, or paste a chat (`client:` / `me:` lines) to run the thread guard. "Try a sample" fills in an ad-cloaking request from the labeled set and a build-it-first chat.

API:

```bash
curl -X POST https://gig-scout-jet.vercel.app/api/check-thread -H "Content-Type: application/json" \
  -d '{"messages":[{"from":"client","text":"your first task is to build the app, after that we discuss budget"},
                   {"from":"me","text":"what rate do you have in mind?"},
                   {"from":"client","text":"download it here https://example.com/down.php?project=X"}]}'
```

### Use it from any AI assistant (MCP)

The Guard is also an MCP server, so an assistant can check a post or chat before it replies for you:

```json
{ "mcpServers": { "gig-scout": { "type": "http", "url": "https://gig-scout-jet.vercel.app/mcp" } } }
```

Tools: `check_post(text)` and `check_thread(messages)`.

![The shortlist: jobs scored for fit, each with its reasons and a draft proposal waiting for a human](docs/shortlist.png)

## Run locally

```bash
pip install -r requirements.txt pytest uvicorn
python -m pytest -q                              # 31 tests, real scam messages as fixtures
GEMINI_API_KEY=... python -m gigscout.evals --redteam  # Guard report: labeled set + red team
GEMINI_API_KEY=... python -m gigscout.orchestrator # one full run, writes public/data
python -m gigscout.orchestrator --no-llm         # rules and features only, no key needed
uvicorn api.index:app --port 8811                # dashboard + live API
```

Any OpenAI-compatible endpoint works. Set `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODELS`.

## Limits

- The board parsers follow the sites' public pages. If a site changes its HTML, that source shows an error until the parser is updated. The other sources keep running.
- The scam rules are tuned on English and Indonesian posts.
- Exchange rates for scoring are fixed approximations.
- The profile is a single freelancer. Making it multi-user would mean moving `profile.json` and the board into a database.

## Credits

Everything in this repository (agents, prompts, rules, evals, dashboard) was written for this project in December 2026. It builds on:

- [FastAPI](https://fastapi.tiangolo.com) and [Pydantic](https://docs.pydantic.dev) for the API, and the Python standard library for everything else (no LLM SDK)
- [Google Gemini](https://ai.google.dev) models (`gemini-2.5-flash`, with `gemini-flash-lite-latest` as fallback) through their OpenAI-compatible endpoint
- Public listings from [Projects.co.id](https://projects.co.id), the [Freelancer.com API](https://developers.freelancer.com), the [Superteam Earn](https://superteam.fun/earn) listings API and the [Devpost](https://devpost.com/hackathons) hackathon API
- [GitHub Actions](https://github.com/features/actions) for the scheduled runs and [Vercel](https://vercel.com) for hosting
- Demo video: music from [Mixkit](https://mixkit.co) (free licence), narration by a synthetic voice

## License

MIT
