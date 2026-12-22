"""Setup with nothing typed: clients listed by name get a token the add-on generates and logs once,
namespaces map without a configured owner, and every place the version is written agrees."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import mcp
import namespaces as ns
import page
import server as srv
import store as st

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS = {"clients": [{"name": "claude-code", "scopes": ["read", "write", "delete"]}, {"name": "codex", "scopes": ["read", "write", "delete"]}]}


def tokens_file(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "client_tokens.json").read_text(encoding="utf-8"))


def test_a_client_listed_by_name_gets_a_generated_token_that_authenticates(tmp_path):
    app = srv.App(DEFAULTS, str(tmp_path))
    assert sorted(app.issued) == ["claude-code", "codex"]
    token = app.issued["codex"]
    assert len(token) >= 40 and app.issued["claude-code"] != token
    assert app.auth.identify(f"Bearer {token}", "192.0.2.7") == ("codex", {"read", "write", "delete"}, True)
    assert app.auth.identify("Bearer not-the-token", "192.0.2.7") is None
    assert app.auth.identify(None, "192.0.2.7") is None, "a generated client never matches by address"
    stored = tokens_file(tmp_path)
    assert stored["codex"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in (tmp_path / "client_tokens.json").read_text(encoding="utf-8"), "only the hash is kept"


def test_a_generated_token_survives_a_restart_and_is_shown_only_once(tmp_path):
    first = srv.App(DEFAULTS, str(tmp_path))
    again = srv.App(DEFAULTS, str(tmp_path))
    assert again.issued == {}
    token = first.issued["claude-code"]
    assert again.auth.identify(f"Bearer {token}", "192.0.2.7")[0] == "claude-code"


def test_removing_a_client_drops_its_token_and_adding_it_back_issues_a_new_one(tmp_path):
    first = srv.App(DEFAULTS, str(tmp_path))
    old = first.issued["codex"]
    srv.App({"clients": DEFAULTS["clients"][:1]}, str(tmp_path))
    assert set(tokens_file(tmp_path)) == {"claude-code"}
    back = srv.App(DEFAULTS, str(tmp_path))
    assert list(back.issued) == ["codex"] and back.issued["codex"] != old
    assert back.auth.identify(f"Bearer {old}", "192.0.2.7") is None


def test_clients_with_an_address_or_a_hash_are_left_as_configured(tmp_path):
    digest = hashlib.sha256(b"a token made elsewhere").hexdigest()
    clients = [{"name": "desk", "ip": "192.0.2.2", "scopes": ["read"]}, {"name": "bridge", "token_sha256": digest, "scopes": ["read", "write"]}]
    app = srv.App({"clients": clients}, str(tmp_path))
    assert app.issued == {} and app.auth.clients == clients
    assert not (tmp_path / "client_tokens.json").exists(), "nothing to generate, nothing written"
    assert [r["by"] for r in app.client_rows()] == ["address", "token"]


def test_the_log_shows_each_new_token_once_with_the_commands(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(srv, "serve", lambda app, port: None)
    monkeypatch.setattr(srv.time, "sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))
    (tmp_path / "options.json").write_text(json.dumps(DEFAULTS), encoding="utf-8")
    with caplog.at_level(logging.INFO, logger="agent-memory"):
        srv.main(["--options", str(tmp_path / "options.json"), "--data", str(tmp_path)])
    text = "\n".join(r.getMessage() for r in caplog.records)
    for name in ("claude-code", "codex"):
        assert f"client {name!r}: new token, shown once: " in text
    assert "claude mcp add --scope user --transport http agent-memory http://<home-assistant-host>:8765/mcp --header 'Authorization: Bearer " in text
    assert 'bearer_token_env_var = "AGENT_MEMORY_TOKEN"' in text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="agent-memory"):
        srv.main(["--options", str(tmp_path / "options.json"), "--data", str(tmp_path)])
    assert "new token" not in "\n".join(r.getMessage() for r in caplog.records)


def test_the_page_says_how_to_connect_and_shows_no_token(tmp_path):
    app = srv.App(DEFAULTS, str(tmp_path))
    html = page.render(app.panel_data(overview=False), computers=app.computers_data("ha.example", False, app.health()["checked_at"]))
    assert "Connect a computer" in html and "http://ha.example:8765/mcp" in html
    assert "generated token" in html
    for token in app.issued.values():
        assert token not in html
    for digest in tokens_file(tmp_path).values():
        assert digest not in html


@pytest.mark.parametrize(
    ("header", "host"),
    [("ha.example:8123", "ha.example"), ("192.0.2.10:8123", "192.0.2.10"), ("[2001:db8::1]:8123", "2001:db8::1"), ("ha.example", "ha.example"), (None, ""), ("<script>", ""), ("a b", "")],
)
def test_the_forwarded_host_is_a_plain_name_or_nothing(header, host):
    assert srv.forwarded_host(header) == host


def test_the_mcp_url_brackets_an_ipv6_host_and_names_a_missing_one():
    assert srv.mcp_url("2001:db8::1") == "http://[2001:db8::1]:8765/mcp"
    assert srv.mcp_url("") == "http://<home-assistant-host>:8765/mcp"


def test_without_owners_a_remote_maps_under_its_own_owner_and_no_forge_is_assumed():
    assert ns.normalize_remote("git@github.com:octo/tools.git", "", "", ()) == "github/octo/tools"
    assert ns.normalize_remote("https://github.com/someone/repo", "", "", ()) == "github/someone/repo"
    assert ns.normalize_remote("ssh://forge.example/octo/tools.git", "", "", ()) is None
    assert ns.normalize_remote("ssh://forge.example/octo/tools.git", "", "", ("forge.example",)) == "gitea/octo/tools"
    assert ns.normalize_remote("ssh://forge.example/other/tools.git", "", "octo", ("forge.example",)) is None
    assert mcp.Memory(None, {}).namespace("git@github.com:octo/tools.git")["namespace"] == "github/octo/tools"


def test_every_place_the_version_is_written_agrees():
    config = re.search(r'^version: "([^"]+)"$', (ROOT / "agent_memory" / "config.yaml").read_text(encoding="utf-8"), re.M).group(1)
    pyproject = re.search(r'^version = "([^"]+)"$', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)
    changelog = re.search(r"^## (\d\S*)(?: - \d{4}-\d\d-\d\d)?$", (ROOT / "agent_memory" / "CHANGELOG.md").read_text(encoding="utf-8"), re.M).group(1)
    assert config == pyproject == changelog == mcp.VERSION
    assert srv.make_handler(None).server_version == f"agent-memory/{mcp.VERSION}"


def test_no_option_default_is_needed_to_start(tmp_path):
    app = srv.App({}, str(tmp_path))
    assert app.auth.clients == [] and app.health()["version"] == mcp.VERSION


def test_health_reports_ready_and_the_schema_the_database_holds(tmp_path):
    app = srv.App({}, str(tmp_path))
    health = app.health()
    assert health["ready"] is True and health["schema"] == st.SCHEMA_VERSION == 4
    assert {
        "version",
        "status",
        "uptime_s",
        "records",
        "candidates",
        "namespaces",
        "fts5",
        "db_bytes",
        "jobs",
        "enrichment",
        "embeddings",
        "anchor_sweep",
        "candidate_review",
        "requests",
        "denied",
        "clients",
    } <= set(health)
    assert app.store.db.execute("pragma user_version").fetchone()[0] == health["schema"]


def test_a_database_made_before_the_schema_number_is_stamped_when_opened(tmp_path):
    app = srv.App({}, str(tmp_path))
    app.store.db.execute("pragma user_version=0")
    assert app.health()["ready"] is False and app.health()["schema"] == 0
    again = srv.App({}, str(tmp_path))
    assert again.health()["ready"] is True and again.health()["schema"] == st.SCHEMA_VERSION


def test_health_is_not_ready_while_the_database_holds_another_schema(tmp_path):
    app = srv.App({}, str(tmp_path))
    app.store.db.execute(f"pragma user_version={st.SCHEMA_VERSION + 1}")
    health = app.health()
    assert health["ready"] is False and health["schema"] == st.SCHEMA_VERSION + 1


def test_health_is_not_ready_when_the_store_cannot_answer(tmp_path):
    store = st.Store(str(tmp_path / "m.sqlite"))
    assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}
    store.db.close()
    answer = store.readiness()
    assert answer["ready"] is False and answer["schema"] is None and "ProgrammingError" in answer["reason"]


def make_newer_database(tmp_path: Path) -> Path:
    path = tmp_path / "memory.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("create table future(x)")
    conn.execute(f"pragma user_version={st.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    return path


def test_a_database_newer_than_the_code_is_refused_and_left_untouched(tmp_path):
    path = make_newer_database(tmp_path)
    before = path.read_bytes()
    with pytest.raises(st.SchemaTooNew) as refused:
        srv.App({}, str(tmp_path))
    assert refused.value.found == st.SCHEMA_VERSION + 1
    conn = sqlite3.connect(path)
    assert conn.execute("pragma user_version").fetchone()[0] == st.SCHEMA_VERSION + 1
    assert [r[0] for r in conn.execute("select name from sqlite_master")] == ["future"]
    conn.close()
    assert path.read_bytes() == before, "not one byte written: no stamp, no schema, no migration"


@contextlib.contextmanager
def started_without_a_store(tmp_path, monkeypatch):
    """`main` run against `tmp_path` until it serves its not-ready routes; yields their base URL."""
    options = tmp_path / "options.json"
    options.write_text("{}", encoding="utf-8")
    served = {}

    class Recorded(ThreadingHTTPServer):
        def __init__(self, address, handler):
            super().__init__(("127.0.0.1", 0), handler)
            served["server"] = self

        def serve_forever(self, poll_interval=0.5):
            threading.Thread(target=super().serve_forever, daemon=True).start()

    monkeypatch.setattr(srv, "ThreadingHTTPServer", Recorded)
    assert srv.main(["--options", str(options), "--data", str(tmp_path), "--port", "0"]) == 1
    server = served["server"]
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def foreign_writer(path: Path) -> sqlite3.Connection:
    """Another process in the middle of a write: it holds the database's write lock."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("begin immediate")
    return conn


def built_database(tmp_path: Path) -> Path:
    path = tmp_path / "memory.sqlite"
    st.Store(str(path)).db.close()
    return path


def corrupt_database(tmp_path: Path) -> Path:
    path = tmp_path / "memory.sqlite"
    path.write_bytes(b"this is not a database " * 400)
    return path


# What stops the add-on opening its store, the schema its /health then reports (the number the file holds when
# it can be read), and the exception class it names. A start failure of any kind has to report on /health: the
# updater waits on `ready`, and an add-on that serves nothing gives it no reason, only a timeout.
START_FAILURES = {
    "a database newer than this version": (make_newer_database, st.SCHEMA_VERSION + 1, "SchemaTooNew"),
    "a foreign writer holding the lock past the wait": (built_database, st.SCHEMA_VERSION, "OperationalError"),
    "a corrupt file": (corrupt_database, None, "DatabaseError"),
    "a full disk": (built_database, st.SCHEMA_VERSION, "OperationalError"),
}


@pytest.mark.parametrize("failure", sorted(START_FAILURES))
def test_whatever_stops_the_store_opening_the_add_on_answers_health_as_not_ready_and_nothing_else(tmp_path, monkeypatch, failure):
    prepare, schema, cls = START_FAILURES[failure]
    path = prepare(tmp_path)
    holder = None
    if failure == "a foreign writer holding the lock past the wait":
        monkeypatch.setattr(st, "OPEN_WAIT_S", 0.2)
        holder = foreign_writer(path)
    if failure == "a full disk":

        def full(self):
            raise sqlite3.OperationalError("database or disk is full: /data/memory.sqlite")

        monkeypatch.setattr(st.Store, "_build", full)
    try:
        with started_without_a_store(tmp_path, monkeypatch) as base:
            with urllib.request.urlopen(base + "/health", timeout=10) as resp:
                assert resp.status == 200 and resp.headers["Content-Type"].startswith("application/json")
                raw = resp.read()
            assert json.loads(raw) == {"version": mcp.VERSION, "status": "error", "ready": False, "schema": schema, "reason": f"the add-on did not start ({cls})"}
            assert b"/data" not in raw and b"full:" not in raw, "the class name only, never the message"
            for route in ("/healthz", "/api/search", "/"):
                with pytest.raises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(base + route, timeout=10)
                assert err.value.code == 503
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(urllib.request.Request(base + "/mcp", data=b"{}", headers={"Content-Type": "application/json"}), timeout=10)
            assert err.value.code == 503
    finally:
        if holder:
            holder.close()


def test_a_newer_database_is_left_exactly_as_it_was_by_the_not_ready_add_on(tmp_path, monkeypatch):
    path = make_newer_database(tmp_path)
    before = path.read_bytes()
    with started_without_a_store(tmp_path, monkeypatch) as base:
        urllib.request.urlopen(base + "/health", timeout=10).read()
    assert path.read_bytes() == before
