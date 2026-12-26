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
from gigscout.agents.matcher import budget_from_text, match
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


# The dashboard runs one inline script and reads the board from GitHub's raw host; nothing else is allowed.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self' https://raw.githubusercontent.com; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    r = await call_next(request)
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    r.headers["X-Frame-Options"] = "DENY"
    if r.headers.get("content-type", "").startswith("text/html"):
        r.headers["Content-Security-Policy"] = CSP
    return r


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
    amount, currency = budget_from_text(body.text)
    if amount:
        job.update(budget_max=amount, currency=currency)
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


# ---------------------------------------------------------------- MCP (streamable HTTP, stateless JSON-RPC)
MCP_TOOLS = [
    {"name": "check_post", "description": "Check a freelance job post for scams and terms violations before replying. "
     "Returns a verdict (allow/review/block) with reasons.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string", "description": "the job post"}},
                     "required": ["text"]}},
    {"name": "check_thread", "description": "Check a whole client chat for scam patterns that only show across turns "
     "(build-their-code first, dodged pay questions, download links). Returns risk level and advice.",
     "inputSchema": {"type": "object", "properties": {"messages": {"type": "array", "items": {"type": "object",
                     "properties": {"from": {"type": "string", "enum": ["client", "me"]}, "text": {"type": "string"}},
                     "required": ["from", "text"]}}}, "required": ["messages"]}},
]


def _mcp_result(rid, result):
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})


@app.post("/mcp")
async def mcp(request: Request):
    try:
        msg = await request.json()
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
    if not isinstance(msg, dict) or not isinstance(msg.get("params") or {}, dict):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}, status_code=400)
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if rid is None:  # notification, e.g. notifications/initialized
        return JSONResponse(None, status_code=202)
    if method == "initialize":
        return _mcp_result(rid, {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                                 "capabilities": {"tools": {}}, "serverInfo": {"name": "gig-scout", "version": "1.0"}})
    if method == "ping":
        return _mcp_result(rid, {})
    if method == "tools/list":
        return _mcp_result(rid, {"tools": MCP_TOOLS})
    if method == "tools/call":
        if limited(request, per_min=20):
            return _mcp_result(rid, {"isError": True, "content": [{"type": "text", "text": "rate limited, try again in a minute"}]})
        name, args = params.get("name"), params.get("arguments") or {}
        try:
            if name == "check_post":
                text = str(args.get("text", ""))[:8000]
                out = guard({"title": text[:80], "description": text}, LLM(max_calls=2, min_gap_s=0.3))
            elif name == "check_thread":
                msgs = [{"from": "me" if m.get("from") == "me" else "client", "text": str(m.get("text", ""))[:4000]}
                        for m in (args.get("messages") or [])[:60]]
                out = analyse_thread(msgs)
            else:
                return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"unknown tool {name}"}})
        except Exception as e:  # report tool failures to the calling agent instead of a 500
            return _mcp_result(rid, {"isError": True, "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}]})
        return _mcp_result(rid, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                                 "structuredContent": out})
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})
