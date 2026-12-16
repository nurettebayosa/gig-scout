from fastapi.testclient import TestClient

from api.index import app

c = TestClient(app)


def rpc(method, params=None, rid=1):
    return c.post("/mcp", json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}).json()


def test_mcp_handshake_and_tools():
    assert rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"] == "gig-scout"
    names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
    assert names == {"check_post", "check_thread"}


def test_mcp_check_post_blocks_account_trading():
    r = rpc("tools/call", {"name": "check_post", "arguments": {"text": "WTB akun adsense fresh approved, dibeli mahal"}})
    assert r["result"]["structuredContent"]["verdict"] == "block"


def test_mcp_check_thread():
    r = rpc("tools/call", {"name": "check_thread", "arguments": {"messages": [
        {"from": "client", "text": "your first task is to build the application, after that we discuss budget"},
        {"from": "client", "text": "get it at https://example.com/down.php?project=x"}]}})
    assert r["result"]["structuredContent"]["level"] == "high"


def test_thread_endpoint_validates_input():
    assert c.post("/api/check-thread", json={"messages": []}).status_code == 422


def test_dashboard_sends_security_headers():
    r = c.get("/")
    assert r.status_code == 200
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
