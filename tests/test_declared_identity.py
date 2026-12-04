"""The identity a caller declares in Estate-Client, Estate-Orch and Estate-Sub: recorded as attribution
and in the request log, shape-checked, never refused, and never a source of authority."""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import mcp
import server as srv

NS = "gitea/heidrickla/ha-management"
TOKEN = "[redacted credential-field 39 chars]"
OPTIONS = {
    "summary_candidates": True,
    "clients": [
        {"name": "desktop", "ip": "127.0.0.1", "scopes": ["read", "write", "delete", "export"]},
        {"name": "claude", "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(), "scopes": ["read", "write"]},
    ],
    "github_owner": "heidrickla",
    "forge_owner": "heidrickla",
    "forge_hosts": ["forge.example", "192.0.2.20"],
    "project_links": [],
    "retention_deleted_days": 30,
}
ESTATE = {"Estate-Client": "codex", "Estate-Orch": "019a-thread", "Estate-Sub": "sub-7"}


@pytest.fixture
def live(tmp_path):
    app = srv.App({**OPTIONS, "ollama_url": "http://127.0.0.1:9"}, str(tmp_path))
    server = srv.serve(app, 0, host="127.0.0.1")
    yield f"http://127.0.0.1:{server.server_address[1]}", app
    server.shutdown()


def post(base, path, body, token=TOKEN, headers=None):
    h = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
    host, port = base.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request("POST", path, json.dumps(body).encode(), h)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        conn.close()


def record(**kw):
    return {"namespace": NS, "type": "constraint", "title": "Restarts are pre-authorized", "content": "Home Assistant restarts never need permission.", **kw}


def test_the_declared_client_wins_over_the_token_clients_name_for_agent(live):
    base, app = live
    status, out = post(base, "/api/store", record(agent="codex"), headers={"Estate-Client": "opencode"})
    assert status == 200 and out["stored"]["agent"] == "opencode"
    status, closed = post(base, "/api/session_close", {"namespace": NS, "summary": "Did things.", "session": "s1"}, headers={"Estate-Client": "opencode"})
    assert status == 200 and app.store.get(closed["stored"])["agent"] == "opencode"
    rid = out["stored"]["id"]
    status, _ = post(base, "/api/corroborate", {"id": rid, "quote": "seen again"}, headers={"Estate-Client": "opencode"})
    assert status == 200 and app.store.evidence(rid)[0]["agent"] == "opencode"


def test_the_declared_orchestrator_fills_a_missing_session_and_never_replaces_the_body_one(live):
    base, app = live
    orch = {"Estate-Orch": "019a-thread"}
    for body, expected in (({}, "019a-thread"), ({"session": ""}, "019a-thread"), ({"session": "from-body"}, "from-body")):
        status, closed = post(base, "/api/session_close", {"namespace": NS, "summary": "Did things.", **body}, headers=orch)
        assert status == 200 and app.store.get(closed["stored"])["source_session"] == expected, body
    for extra, expected in (({}, "019a-thread"), ({"source_session": "from-body"}, "from-body")):
        status, out = post(base, "/api/store", record(title=f"T {expected}", **extra), headers=orch)
        assert status == 200 and app.store.get(out["stored"]["id"])["source_session"] == expected


def test_without_the_headers_agent_and_session_are_as_before(live):
    base, app = live
    status, out = post(base, "/api/store", record(agent="codex", source_session="from-body"))
    stored = app.store.get(out["stored"]["id"])
    assert status == 200 and (stored["agent"], stored["source_session"]) == ("claude", "from-body")
    status, closed = post(base, "/api/session_close", {"namespace": NS, "summary": "Did things.", "agent": "x", "session": "s1"})
    assert status == 200 and app.store.get(closed["stored"])["source_session"] == "s1"


@pytest.mark.parametrize("bad", ["has space", "x" * 129, "semi;colon", "tab\there", ""])
def test_a_malformed_header_is_ignored_and_the_request_is_served(live, bad):
    base, app = live
    status, out = post(base, "/api/store", record(source_session="from-body"), headers={"Estate-Client": bad, "Estate-Orch": bad, "Estate-Sub": bad})
    stored = app.store.get(out["stored"]["id"]) if status == 200 else None
    assert status == 200 and (stored["agent"], stored["source_session"]) == ("claude", "from-body")


def test_declared_identity_reads_three_headers_and_drops_what_is_not_a_short_token():
    assert mcp.declared_identity(ESTATE) == {"client": "codex", "orch": "019a-thread", "sub": "sub-7"}
    assert mcp.declared_identity({"Estate-Client": "host:shell", "Estate-Orch": "a b"}) == {"client": "host:shell"}
    assert mcp.declared_identity({}) == {}


def test_the_request_log_names_the_declared_identity_never_a_token(live, caplog):
    base, _ = live
    with caplog.at_level(logging.INFO, logger="agent-memory"):
        post(base, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=ESTATE)
        post(base, "/api/search", {"namespace": NS, "query": "x"}, token=None)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("request ")]
    assert any("path=/mcp" in m and "client=claude" in m and "estate_client=codex" in m and "estate_orch=019a-thread" in m and "estate_sub=sub-7" in m for m in lines), lines
    assert any("path=/api/search" in m and "estate_client=-" in m and "estate_orch=-" in m and "estate_sub=-" in m for m in lines), lines
    assert TOKEN not in " ".join(lines)


def test_the_headers_change_no_authority(live):
    base, _ = live
    status, refused = post(base, "/api/store", record(), token=None, headers={"Estate-Client": "claude"})
    assert status == 403 and "'desktop'" in refused["error"], "the address client stays capped at read"
    status, refused = post(base, "/api/forget", {"id": "x"}, headers={"Estate-Client": "desktop"})
    assert status == 403 and "lacks" in refused["error"]
