"""Live endpoint (Vercel): the dashboard plus on-demand agents.

POST /api/check-post    {"text": "...job post..."}      -> guard + matcher (+ draft if it fits)
POST /api/check-thread  {"messages": [{"from","text"}]}  -> conversation guard
"""
import json
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from gigscout.agents.guard import guard
from gigscout.agents.matcher import match
from gigscout.agents.message_guard import analyse_thread
from gigscout.agents.writer import write_and_review
from gigscout.llm import LLM, LLMError

ROOT = Path(__file__).resolve().parent.parent
PROFILE = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))
app = FastAPI(title="Gig Scout")
_hits: dict = defaultdict(deque)


def limited(req: Request, per_min: int = 6) -> bool:
    ip = (req.headers.get("x-forwarded-for") or (req.client.host if req.client else "?")).split(",")[0].strip()
    q, now = _hits[ip], time.time()
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= per_min:
        return True
    q.append(now)
    return False


class Post(BaseModel):
    title: str = Field("", max_length=300)
    text: str = Field(..., min_length=20, max_length=8000)
    draft: bool = True


class Msg(BaseModel):
    from_: str = Field(..., alias="from", pattern="^(client|me)$")
    text: str = Field(..., max_length=4000)


class Thread(BaseModel):
    messages: list[Msg] = Field(..., min_length=1, max_length=60)


@app.get("/")
def home():
    return FileResponse(ROOT / "public" / "index.html")


@app.get("/data/{name}")
def data(name: str):
    p = (ROOT / "public" / "data" / name).resolve()
    if p.parent != (ROOT / "public" / "data").resolve() or not p.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(p)


@app.post("/api/check-post")
def check_post(body: Post, request: Request):
    if limited(request):
        return JSONResponse({"error": "rate limited, try again in a minute"}, status_code=429)
    llm = LLM(max_calls=6, min_gap_s=0.3)
    job = {"key": "live", "source": "pasted", "title": body.title or body.text[:80], "description": body.text}
    g = guard(job, llm)
    out = {"guard": g, "llm": llm.available}
    if g["verdict"] == "block":
        return out
    try:
        m = match(job, PROFILE, llm)
        out["match"] = m
        if body.draft and m["final"] >= 45 and llm.available:
            out["draft"] = write_and_review(job, PROFILE, m["lang"], llm, rounds=1)
    except LLMError as e:
        out["error"] = str(e)
    out["llm_calls"] = llm.calls
    return out


@app.post("/api/check-thread")
def check_thread(body: Thread, request: Request):
    if limited(request, per_min=20):
        return JSONResponse({"error": "rate limited, try again in a minute"}, status_code=429)
    return analyse_thread([{"from": m.from_, "text": m.text} for m in body.messages])
