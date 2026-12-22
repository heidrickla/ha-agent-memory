"""Connecting a computer, the app's side: the one-time code, each computer's own credential, the page and who may
use it, and tokens issued before there were computers."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import connect
import server as srv

INGRESS = {"X-Ingress-Path": "/api/hassio_ingress/x", "X-Forwarded-Host": "ha.example:8123"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def ask(app, path, body=None, headers=None, form=None) -> tuple[int, str, dict]:
    data = json.dumps(body).encode() if body is not None else urllib.parse.urlencode(form).encode() if form is not None else None
    kind = {"Content-Type": "application/json"} if body is not None else {}
    request = urllib.request.Request(f"http://{app.address}{path}", data, {**kind, **(headers or {})})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as reply:
            return reply.status, reply.read().decode(), dict(reply.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode(), dict(err.headers)


@pytest.fixture
def ha(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "INGRESS_PEER", "127.0.0.1")
    monkeypatch.setattr(
        srv,
        "supervisor_get",
        lambda path, timeout: {"data": {"network": {"8765/tcp": 8765}}} if "addons" in path else {"external_url": "https://out.example", "internal_url": "http://192.0.2.10:8123"},
    )
    app = srv.App({}, str(tmp_path))
    server = srv.serve(app, 0, host="127.0.0.1")
    app.address = f"127.0.0.1:{server.server_address[1]}"
    yield app
    server.shutdown()


def claim(app, code, name="Lap Top.local"):
    status, body, _ = ask(app, "/connect/claim", {"code": code, "name": name})
    return status, json.loads(body)


def new_code(app) -> str:
    assert ask(app, "/computers/new", form={"address": "192.0.2.10"}, headers=INGRESS)[0] == 303
    return app.codes.current(connect.time.time())[0]


def test_the_page_makes_a_code_and_shows_one_command_for_each_system(ha):
    page = ask(ha, "/?view=computers", headers=INGRESS)[1]
    assert "No computer is connected yet" in page and "value='ha.example:8765'" in page and "code=" not in page
    status, _, headers = ask(ha, "/computers/new", form={"address": " http://192.0.2.10/ "}, headers=INGRESS)
    assert status == 303 and headers["Location"] == "../?view=computers"
    code = ha.codes.current(connect.time.time())[0]
    page = ask(ha, "/?view=computers", headers=INGRESS)[1]
    assert f"curl -fsS &quot;http://192.0.2.10:8765/connect?code={code}&quot; | sh" in page
    assert f"irm &quot;http://192.0.2.10:8765/connect.ps1?code={code}&quot; | iex" in page
    assert "curl -fsS &quot;http://192.0.2.10:8765/disconnect&quot; | sh" in page


@pytest.mark.parametrize("address", ["", "a b", "x'; rm -rf ~; '", "$(id)", "host:port", "`id`", "a/b"])
def test_an_address_that_is_not_one_makes_no_code(ha, address):
    status, _, headers = ask(ha, "/computers/new", form={"address": address}, headers=INGRESS)
    assert status == 303 and headers["Location"].endswith("bad=1") and ha.codes.current(connect.time.time()) is None
    assert "That is not an address" in ask(ha, "/?view=computers&bad=1", headers=INGRESS)[1]


def test_the_page_and_its_forms_answer_home_assistants_ingress_alone(ha, monkeypatch):
    monkeypatch.setattr(srv, "INGRESS_PEER", "172.30.32.2")
    assert ask(ha, "/?view=computers", headers=INGRESS)[0] == 404
    assert ask(ha, "/computers/new", form={"address": "192.0.2.10"}, headers=INGRESS)[0] == 404
    assert ask(ha, "/computers/disconnect", form={"id": "x"}, headers=INGRESS)[0] == 404
    assert ha.codes.current(connect.time.time()) is None


def test_a_code_works_once_and_gives_a_credential_that_is_kept_nowhere(ha, tmp_path, caplog):
    with caplog.at_level(logging.DEBUG, logger="agent-memory"):
        code = new_code(ha)
        status, answer = claim(ha, code)
        token = answer["token"]
        assert status == 200 and answer["name"] == "Lap-Top" and len(token) >= 40
        assert claim(ha, code)[0] == 403
        bearer = {"Authorization": f"Bearer {token}"}
        assert ask(ha, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, bearer)[0] == 200
        page = ask(ha, "/?view=computers", headers=INGRESS)[1]
    assert "Lap-Top" in page and code not in page and token not in page
    kept = (tmp_path / "computers.json").read_text(encoding="utf-8")
    assert token not in kept and code not in kept and stat.S_IMODE((tmp_path / "computers.json").stat().st_mode) == 0o600
    assert token not in caplog.text and token not in json.dumps(ha.audit_tail())
    again = srv.App({}, str(tmp_path))
    assert again.auth.identify(f"Bearer {token}", "192.0.2.7") == ("Lap-Top", {"read", "write", "delete"}, True), "it survives a restart"
    assert again.codes.current(connect.time.time()) is None


def test_a_code_ends_after_its_minutes_and_when_a_newer_one_is_made(ha, monkeypatch):
    first = new_code(ha)
    second = new_code(ha)
    assert claim(ha, first)[0] == 403
    now = connect.time.time()
    monkeypatch.setattr(connect.time, "time", lambda: now + connect.CODE_MINUTES * 60 + 1)
    assert ha.codes.current(connect.time.time()) is None and claim(ha, second)[0] == 403 and ha.computers.rows() == []


def test_wrong_codes_are_limited_then_allowed_again(ha, monkeypatch):
    code = new_code(ha)
    for _ in range(connect.WRONG_LIMIT):
        assert "already used or is too old" in claim(ha, "x" * 24)[1]["error"]
    assert "Too many wrong codes" in claim(ha, code)[1]["error"], "a right one from there waits as well"
    now = connect.time.time()
    monkeypatch.setattr(connect.time, "time", lambda: now + connect.WRONG_WINDOW_S + 1)
    assert claim(ha, code)[0] == 200


def test_wrong_codes_from_one_address_hold_up_no_other():
    codes = connect.Codes()
    codes.new("ha.local:8765")
    code = codes.current(connect.time.time())[0]
    for _ in range(connect.WRONG_LIMIT + 1):
        refused = codes.take("x" * 24, "192.0.2.66")
    assert "Too many" in refused and codes.take(code, "192.0.2.7") == ""


@pytest.mark.parametrize("pasted", ["http://192.0.2.1:8123", "https://192.0.2.1/agent-memory?x=1", "192.0.2.1:8123", "192.0.2.1", "http://192.0.2.1:8123/"])
def test_the_browsers_address_becomes_the_apps(ha, pasted):
    assert ha.computers_form("new", {"address": pasted}) and ha.codes.address == "192.0.2.1:8765"


def test_the_empty_code_never_works(ha):
    assert claim(ha, "")[0] == 403
    claim(ha, new_code(ha))
    assert claim(ha, "")[0] == 403 and len(ha.computers.rows()) == 1


@pytest.mark.parametrize("path", ["/connect", "/connect?code=", "/connect?code=a%27%3Bid%3B%27aaaaaaaaaaaaaaaa", "/connect.ps1?code=$(id)aaaaaaaaaaaaaaa"])
def test_a_script_is_made_only_for_a_plain_code(ha, path):
    assert ask(ha, path)[0] == 400


def test_a_script_is_not_made_for_a_strange_host_header(ha):
    assert ask(ha, "/disconnect", headers={"Host": "x';id;'"})[0] == 400
    assert "url='http://ha.example:8765'" in ask(ha, "/disconnect", headers={"Host": "ha.example:8765"})[1]


def test_each_computer_ends_alone_from_the_page_or_from_itself(ha):
    tokens = [claim(ha, new_code(ha))[1] for _ in range(3)]
    assert [t["name"] for t in tokens] == ["Lap-Top", "Lap-Top-2", "Lap-Top-3"]
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    bearer = [{"Authorization": f"Bearer {t['token']}"} for t in tokens]
    key = next(r["id"] for r in ha.computers.rows() if r["name"] == "Lap-Top-2")
    assert ask(ha, "/computers/disconnect", form={"id": key}, headers=INGRESS)[0] == 303
    assert [ask(ha, "/mcp", ping, b)[0] for b in bearer] == [200, 401, 200]
    assert ask(ha, "/connect/release", {}, bearer[0])[0] == 200 and ask(ha, "/connect/release", {}, bearer[0])[0] == 401
    assert [ask(ha, "/mcp", ping, b)[0] for b in bearer] == [401, 401, 200]
    assert ask(ha, "/connect/release", {})[0] == 401 and len(ha.computers.rows()) == 1


def test_a_computer_never_takes_the_name_of_a_client_in_the_options(tmp_path):
    app = srv.App({"clients": [{"name": "desk", "ip": "192.0.2.2", "scopes": ["read"]}]}, str(tmp_path))
    assert app.computers.add("desk", {"desk"})[0] == "desk-2" and app.computers.add("../é", set())[0] == "computer"


def test_the_last_use_is_written_down_at_most_once_a_minute(tmp_path, monkeypatch):
    computers = connect.Computers(str(tmp_path / "c.json"))
    _, token = computers.add("a", set())
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = connect.time.time()
    seen = lambda: json.loads((tmp_path / "c.json").read_text())[computers.rows()[0]["id"]]["seen"]  # noqa: E731
    computers.identify(digest)
    assert computers.rows()[0]["seen"] and seen() is None
    monkeypatch.setattr(connect.time, "time", lambda: now + 61)
    computers.identify(digest)
    assert seen() == now + 61


OLD_DEFAULTS = [{"name": "claude-code", "scopes": ["read", "write", "delete"]}, {"name": "codex", "scopes": ["read", "write", "delete"]}]


def test_tokens_of_the_former_default_clients_keep_working_after_the_update(tmp_path):
    before = srv.App({"clients": OLD_DEFAULTS}, str(tmp_path))
    (tmp_path / "computers.json").unlink()  # the version before had none
    after = srv.App({"clients": []}, str(tmp_path))
    for name, token in before.issued.items():
        assert after.auth.identify(f"Bearer {token}", "192.0.2.7") == (name, {"read", "write", "delete"}, True)
    assert [(r["name"], r["by_hand"]) for r in after.computers.rows()] == [("claude-code", True), ("codex", True)]
    key = after.computers.rows()[0]["id"]
    after.computers.remove(key)
    later = srv.App({"clients": []}, str(tmp_path))
    assert [r["name"] for r in later.computers.rows()] == ["codex"], "one ended on the page does not come back"


@pytest.mark.parametrize(("gone", "left"), [("codex", [{"name": "other"}]), ("laptop", [])])
def test_a_client_taken_out_of_a_written_list_does_not_come_back_with_the_update(tmp_path, gone, left):
    before = srv.App({"clients": [{"name": gone, "scopes": ["read"]}, *left]}, str(tmp_path))
    (tmp_path / "computers.json").unlink()
    after = srv.App({"clients": left}, str(tmp_path))
    assert after.auth.identify(f"Bearer {before.issued[gone]}", "192.0.2.7") is None and after.computers.rows() == []


def test_clients_still_in_the_options_stay_there_and_keep_their_tokens(tmp_path):
    before = srv.App({"clients": OLD_DEFAULTS}, str(tmp_path))
    (tmp_path / "computers.json").unlink()
    after = srv.App({"clients": OLD_DEFAULTS}, str(tmp_path))
    assert after.computers.rows() == [] and after.issued == {}
    assert after.auth.identify(f"Bearer {before.issued['codex']}", "192.0.2.7")[0] == "codex"


@pytest.mark.parametrize(("browser", "suggested"), [("ha.local", "ha.local"), ("out.example", "192.0.2.10"), ("abc.ui.nabu.casa", "192.0.2.10"), ("", "192.0.2.10")])
def test_the_suggested_address_is_one_the_local_network_reaches(ha, browser, suggested):
    assert srv.local_host(browser) == suggested


def test_a_port_that_is_off_is_said(ha, monkeypatch):
    monkeypatch.setattr(srv, "published_port", lambda: None)
    page = ask(ha, "/?view=computers", headers=INGRESS)[1]
    assert "Port 8765 is turned off" in page and ":None" not in page


def test_the_scripts_hold_no_marker_and_check_what_they_download(ha):
    code = "a" * 24
    for path in (f"/connect?code={code}", f"/connect.ps1?code={code}", "/disconnect", "/disconnect.ps1"):
        text = ask(ha, path)[1]
        assert not re.search(r"@[A-Z0-9_]+@", text) and text.isascii()
    assert connect.WINDOWS_PYTHON_SHA256 in ask(ha, "/disconnect.ps1")[1]
