"""The installer a computer runs: what it does to settings files people already have, and whole runs of the
served command against a live app, in a home folder of their own."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import random
import re
import signal
import stat
import subprocess
import sys
import threading
import tomllib
import urllib.request
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parent.parent / "agent_memory" / "installer"
sys.path[:0] = [str(INSTALLER.parent), str(INSTALLER)]
import connect
import server as srv
import settings

JSON_KEYS = ["mcpServers", "agent-memory"]
TOML_KEYS = ["mcp_servers", "agent_memory"]
ENTRY = {"type": "http", "url": "http://ha:8765/mcp", "headers": {"Authorization": "Bearer new"}}
VALUES = {"url": "http://ha:8765/mcp", "http_headers": {"Authorization": "Bearer new"}}
DROP = ("url", "http_headers", "bearer_token_env_var", "command", "args", "env")

# What Claude Code really keeps in ~/.claude.json: folders that differ only by case, a cut emoji, numbers past 2**53.
CLAUDE = r"""{
  "numStartups": 412,
  "installMethod": "native",
  "bigNumber": 123456789012345678901234567890,
  "cost": 1.0,
  "tipsHistory": {},
  "projects": {
    "C:/Work/App": {"allowedTools": [], "history": [{"display": "fix it \ud83d", "pastedContents": {}}]},
    "c:/work/app": {
      "allowedTools": ["Bash(git status:*)"],
      "mcpServers": {"agent-memory": {"type": "stdio", "command": "x"}}
    }
  },
  "mcpServers": {
    "github": {
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "server-github"],
      "env": {"GITHUB_TOKEN": "keep-me"}
    }
  },
  "oauthAccount": {"emailAddress": "ünï@example.com"}
}
"""
CODEX = """# My Codex settings
model = "gpt-6"          # the good one
approval_policy = "on-request"
notify = ["python3", "/home/u/notify.py"]
started = 2026-05-27T07:32:00Z

developer_instructions = '''
[mcp_servers.agent_memory]
url = "this is text, not a table"
'''

[projects."/home/u/app"]
trust_level = "trusted"

[mcp_servers.docs]
url = "https://docs.example/mcp"
bearer_token_env_var = "DOCS_TOKEN"

# How I like the screen
[tui]
theme = "dark"

[[hooks.Stop]]
matcher = "x"
"""


@pytest.mark.parametrize(
    "text",
    [
        CLAUDE,
        CLAUDE.replace("\n", "\r\n"),
        "\ufeff" + CLAUDE,
        CLAUDE.replace("  ", "\t"),
        json.dumps(json.loads(CLAUDE)),
        '{"a": 1}',
        "{}",
        '{\n  "mcpServers": {}\n}\n',
        '{\n  "mcpServers": {},\n  "z": [1, 2]\n}',
    ],
    ids=["written by claude", "crlf", "bom", "tabs", "one line", "small", "empty", "no servers", "no servers, more after"],
)
def test_adding_to_json_changes_only_the_entry_and_removing_it_gives_back_the_same_bytes(text):
    made_parent = "mcpServers" not in settings.json_load("f", text)
    after = settings.json_set("f", text, JSON_KEYS, ENTRY)
    doc = json.loads(after.lstrip("\ufeff"))
    assert doc["mcpServers"].pop("agent-memory") == ENTRY
    if made_parent:
        assert doc.pop("mcpServers") == {}
    assert doc == json.loads(text.lstrip("\ufeff"))
    assert settings.json_set("f", after, JSON_KEYS, ENTRY) == after, "a second run changes nothing"
    assert ("\r\n" in after) == ("\r\n" in text) and ("\r\n" not in after or "\n" not in after.replace("\r\n", ""))
    assert settings.json_remove("f", after, JSON_KEYS, made_parent) == text


def test_an_entry_made_by_hand_is_put_back_as_it_was():
    raw = '{ "type":"http", "url":"http://old:8765/mcp",   "headers": {"Authorization": "Bearer old"} }'
    text = CLAUDE.replace('"mcpServers": {\n    "github"', f'"mcpServers": {{\n    "agent-memory": {raw},\n    "github"')
    assert settings.json_raw("f", text, JSON_KEYS) == raw
    after = settings.json_set("f", text, JSON_KEYS, ENTRY)
    assert json.loads(after)["mcpServers"]["agent-memory"] == ENTRY and "keep-me" in after
    assert settings.json_restore("f", after, JSON_KEYS, raw) == text


def test_half_a_character_pair_in_an_entry_stays_an_escape():
    after = settings.json_set("f", CLAUDE, JSON_KEYS, {**ENTRY, "note": "\ud83d"})
    assert after.encode() and json.loads(after)["mcpServers"]["agent-memory"]["note"] == "\ud83d"


@pytest.mark.parametrize("text", ["{", "[1]", '{"a": 1,}', '{"a": 1} // note', '{"a": NaN}', '{"mcpServers": []}', '{"mcpServers": {}, "mcpServers": {}}', "\x00"])
def test_json_that_does_not_parse_or_has_no_place_for_the_entry_is_refused(text):
    with pytest.raises(settings.Refused):
        settings.json_set("f", text, JSON_KEYS, ENTRY)


@pytest.mark.parametrize("text", [CODEX, CODEX.replace("\n", "\r\n"), "", 'model = "x"\n', 'model = "x"\n\n\n', "[mcp_servers]\n"], ids=["real", "crlf", "empty", "small", "blank end", "bare parent"])
def test_adding_to_toml_changes_only_the_table_and_removing_it_gives_back_the_same_bytes(text):
    after = settings.toml_set("f", text, TOML_KEYS, VALUES, DROP)
    assert after.startswith(text), "comments, order and every other line stay"
    assert tomllib.loads(after)["mcp_servers"]["agent_memory"] == VALUES
    assert settings.toml_set("f", after, TOML_KEYS, VALUES, DROP) == after, "a second run changes nothing"
    assert ("\r\n" in after) == ("\r\n" in text)
    assert settings.toml_replace("f", after, TOML_KEYS, None) == text


HAND = """[mcp_servers.agent_memory]  # shared
# from the add-on's log
url = "http://old:8765/mcp"
bearer_token_env_var = "AGENT_MEMORY_TOKEN"
tool_timeout_sec = 120
[mcp_servers.agent_memory.tools.memory_forget]
approval_mode = "prompt"
"""


def test_a_codex_table_made_by_hand_keeps_its_own_settings_and_comes_back_whole():
    text = CODEX.replace("# How I like", HAND + "\n# How I like")
    raw = settings.toml_raw("f", text, TOML_KEYS)
    assert raw == HAND
    after = settings.toml_set("f", text, TOML_KEYS, VALUES, DROP)
    assert tomllib.loads(after)["mcp_servers"]["agent_memory"] == {**VALUES, "tool_timeout_sec": 120, "tools": {"memory_forget": {"approval_mode": "prompt"}}}
    assert "# from the add-on's log" in after and "# How I like the screen\n[tui]" in after
    assert settings.toml_replace("f", after, TOML_KEYS, raw) == text


@pytest.mark.parametrize(
    "text",
    [
        "model = ",
        'mcp_servers = { agent_memory = { url = "x" } }\n',
        'mcp_servers.agent_memory.url = "x"\n',
        '[mcp_servers]\nagent_memory = { url = "x" }\n',
        '[mcp_servers.agent_memory]\nurl = """\nx"""\n',
        "a = 1\na = 2\n",
    ],
)
def test_toml_that_does_not_parse_or_is_written_another_way_is_refused(text):
    with pytest.raises(settings.Refused):
        settings.toml_set("f", text, TOML_KEYS, VALUES, DROP)


def test_an_entry_codex_rewrote_with_its_headers_in_a_table_is_left_alone_repaired_and_removed():
    ours = settings.toml_set("f", CODEX, TOML_KEYS, VALUES, DROP)
    headers = VALUES["http_headers"]
    rewritten = CODEX + "\n[mcp_servers.agent_memory]\nurl = " + json.dumps(VALUES["url"]) + "\n\n[mcp_servers.agent_memory.http_headers]\n"
    rewritten += "".join(f"{k} = {json.dumps(v)}\n" for k, v in headers.items()) + '\n[mcp_servers.other]\ncommand = "echo"\n'
    assert settings.toml_set("f", rewritten, TOML_KEYS, VALUES, DROP) == rewritten, "nothing to repair"
    moved = settings.toml_set("f", rewritten, TOML_KEYS, {**VALUES, "url": "http://other/mcp"}, DROP)
    assert tomllib.loads(moved)["mcp_servers"]["agent_memory"] == {**VALUES, "url": "http://other/mcp"}
    assert settings.toml_replace("f", rewritten, TOML_KEYS, None) == CODEX + '\n[mcp_servers.other]\ncommand = "echo"\n'
    assert settings.toml_replace("f", ours, TOML_KEYS, None) == CODEX


def test_a_table_inside_the_entry_goes_with_it_wherever_it_stands():
    ours = settings.toml_set("f", 'model = "m"\n', TOML_KEYS, VALUES, DROP)
    apart = ours + '\n# mine\n[tui]\ntheme = "x"\n\n[mcp_servers.agent_memory.tools.memory_forget]\napproval_mode = "prompt"\n'
    assert tomllib.loads(settings.toml_replace("f", apart, TOML_KEYS, None)) == {"model": "m", "tui": {"theme": "x"}}
    raw = settings.toml_raw("f", apart, TOML_KEYS)
    changed = settings.toml_set("f", apart, TOML_KEYS, {**VALUES, "url": "http://other/mcp"}, DROP)
    assert tomllib.loads(changed)["mcp_servers"]["agent_memory"]["tools"] == {"memory_forget": {"approval_mode": "prompt"}}
    assert tomllib.loads(settings.toml_replace("f", changed, TOML_KEYS, raw)) == tomllib.loads(apart)


def test_random_json_survives_any_edit_byte_for_byte_outside_the_entry():
    rng = random.Random(7)

    def value(depth):
        kind = rng.randrange(7 if depth else 5)
        if kind < 5:
            return [None, True, rng.randrange(-(10**20), 10**20), rng.random() * 1e9, "".join(rng.choice('a"\\{}[],: \n\té\U0001f600') for _ in range(6))][kind]
        items = [value(depth - 1) for _ in range(rng.randrange(4))]
        return items if kind == 5 else {f"k{i}{rng.choice(['', '"', ' {'])}": v for i, v in enumerate(items)}

    for _ in range(400):
        doc = {f"key {i}": value(3) for i in range(rng.randrange(5))}
        servers = rng.choice([None, {}, {"other": value(2)}])
        if servers is not None:
            doc["mcpServers"] = servers
        text = json.dumps(doc, indent=rng.choice([None, 2, 4, "\t"]), ensure_ascii=rng.random() < 0.5)
        after = settings.json_set("f", text, JSON_KEYS, ENTRY)
        assert json.loads(after)["mcpServers"]["agent-memory"] == ENTRY
        assert settings.json_remove("f", after, JSON_KEYS, servers is None) == text


def test_the_installer_is_code_python_3_8_reads():
    for path in INSTALLER.rglob("*.py"):
        ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 8))


def test_the_bundled_tomli_is_the_one_published():
    assert hashlib.sha256((INSTALLER / connect.TOMLI).read_bytes()).hexdigest() == "32a7b79ac57a2e83670ce329ccf675798bc5a2094783a63676866b70503f2e2b"


# ------------------------------------------------------------------------------------------- whole runs
@pytest.fixture
def ha(tmp_path):
    (tmp_path / "data").mkdir()
    app = srv.App({}, str(tmp_path / "data"))
    server = srv.serve(app, 0, host="127.0.0.1")
    app.address = f"127.0.0.1:{server.server_address[1]}"
    yield app
    server.shutdown()


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    (folder / ".codex").mkdir(parents=True)
    (folder / ".claude").mkdir()
    (folder / ".claude.json").write_text(CLAUDE, encoding="utf-8")
    (folder / ".claude.json").chmod(0o600)
    (folder / ".codex" / "config.toml").write_text(CODEX, encoding="utf-8")
    (folder / ".codex" / "config.toml").chmod(0o644)
    return folder


def run(home: Path, command: str, yes: bool = True) -> subprocess.CompletedProcess:
    """The command as pasted, in a session with no terminal."""
    env = {"HOME": str(home), "PATH": os.environ["PATH"], **({"CONNECT_YES": "1"} if yes else {})}
    return subprocess.run(["sh", "-c", command], env=env, cwd=home, capture_output=True, text=True, timeout=60, start_new_session=True)


def new_command(app) -> str:
    app.codes.new(app.address)
    return connect.connect_commands(app.address, app.codes.current(connect.time.time())[0])["Linux or macOS"]


def snapshot(home: Path) -> dict[str, tuple[bytes, int]]:
    return {str(p.relative_to(home)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode)) for p in home.rglob("*") if p.is_file()}


def test_one_command_connects_both_programs_and_another_takes_exactly_that_out(ha, home):
    before = snapshot(home)
    done = run(home, new_command(ha))
    assert done.returncode == 0, done.stdout + done.stderr
    assert re.search(r"Claude Code: connected, \d+ memory tools", done.stdout) and re.search(r"Codex: connected, \d+ memory tools", done.stdout)
    record = json.loads((home / ".config/agent-memory/computer.json").read_text())
    claude = json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
    codex = tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"]
    assert claude["agent-memory"]["headers"] == {"Estate-Client": "claude-code", "Authorization": f"Bearer {record['token']}"}
    assert codex["agent_memory"]["http_headers"] == {"Estate-Client": "codex", "Authorization": f"Bearer {record['token']}"}
    assert claude["github"]["env"] == {"GITHUB_TOKEN": "keep-me"} and codex["docs"]["bearer_token_env_var"] == "DOCS_TOKEN"
    assert record["token"] not in done.stdout + done.stderr
    for name, (_, mode) in snapshot(home).items():
        assert mode == 0o600, name
    assert [r["name"] for r in ha.computers.rows()] == [record["name"]] and ha.computers.rows()[0]["seen"]
    done = run(home, connect.disconnect_commands(ha.address)["Linux or macOS"])
    assert done.returncode == 0, done.stdout + done.stderr
    after = snapshot(home)
    copies = {n for n in after if ".before-agent-memory-" in n}
    assert len(copies) == 2 and {n: after[n] for n in after if n not in copies} == before
    assert ha.computers.rows() == []


def test_a_program_without_a_settings_file_gets_one_and_loses_it_again(ha, home):
    (home / ".claude.json").unlink()
    (home / ".codex/config.toml").unlink()
    assert run(home, new_command(ha)).returncode == 0
    assert (home / ".claude.json").exists() and (home / ".codex/config.toml").exists()
    assert run(home, connect.disconnect_commands(ha.address)["Linux or macOS"]).returncode == 0
    assert snapshot(home) == {} and not (home / ".config/agent-memory").exists()


def test_the_same_command_again_repairs_and_a_later_one_keeps_the_access(ha, home):
    command = new_command(ha)
    run(home, command)
    again = run(home, command)
    assert again.returncode == 0 and "already connected" in again.stdout
    (home / ".codex/config.toml").write_text(CODEX, encoding="utf-8")
    fixed = run(home, command)
    assert fixed.returncode == 0 and "agent_memory" in (home / ".codex/config.toml").read_text()
    later = run(home, new_command(ha))
    assert later.returncode == 0 and len(ha.computers.rows()) == 1 and ha.codes.current(connect.time.time()), "the new code is not spent on a computer that has access"


def test_a_computer_disconnected_on_the_page_is_refused_and_can_be_connected_again(ha, home):
    before = snapshot(home)
    command = new_command(ha)
    run(home, command)
    old = json.loads((home / ".config/agent-memory/computer.json").read_text())["token"]
    assert ha.computers_form("disconnect", {"id": ha.computers.rows()[0]["id"]}) and ha.auth.identify(f"Bearer {old}", "1.2.3.4") is None
    spent = run(home, command)
    assert spent.returncode == 1 and "already used" in spent.stdout
    done = run(home, new_command(ha))
    assert done.returncode == 0, done.stdout
    assert old not in (home / ".claude.json").read_text(encoding="utf-8") + (home / ".codex/config.toml").read_text()
    run(home, connect.disconnect_commands(ha.address)["Linux or macOS"])
    assert {n: v for n, v in snapshot(home).items() if ".before-" not in n} == before


def test_a_computers_access_goes_to_no_other_app(ha, home, tmp_path):
    """The command of a second Agent Memory gets an access of its own, and the first one's ends."""
    run(home, new_command(ha))
    (tmp_path / "second").mkdir()
    other = srv.App({}, str(tmp_path / "second"))
    server = srv.serve(other, 0, host="127.0.0.1")
    other.address = f"127.0.0.1:{server.server_address[1]}"
    try:
        done = run(home, new_command(other))
        assert done.returncode == 0, done.stdout
        assert len(other.computers.rows()) == 1 and ha.computers.rows() == []
        run(home, connect.disconnect_commands(ha.address)["Linux or macOS"])
        assert other.computers.rows() == [], "the access ends where it is from, whichever app the command came from"
    finally:
        server.shutdown()


def test_without_an_answer_nothing_changes_and_the_code_is_not_spent(ha, home):
    before = snapshot(home)
    done = run(home, new_command(ha), yes=False)
    assert done.returncode == 1 and "Nothing was changed" in done.stdout and str(home / ".claude.json") in done.stdout
    assert snapshot(home) == before and ha.codes.current(connect.time.time()) and ha.computers.rows() == []


@pytest.mark.parametrize("broken", [".claude.json", ".codex/config.toml"])
def test_a_settings_file_that_does_not_parse_stops_everything_before_a_change(ha, home, broken):
    (home / broken).write_text("{ not settings", encoding="utf-8")
    before = snapshot(home)
    done = run(home, new_command(ha))
    assert done.returncode == 1 and f"{home / broken} is not valid" in done.stdout
    assert snapshot(home) == before and ha.computers.rows() == []


def test_a_failure_halfway_puts_everything_back(ha, home, monkeypatch):
    before = snapshot(home)
    monkeypatch.setattr(ha.auth, "identify", lambda *_: None)  # both files are written, then the app refuses them
    done = run(home, new_command(ha))
    assert done.returncode == 1 and "undone" in done.stdout, done.stdout
    after = snapshot(home)
    assert len([n for n in after if ".before-" in n]) == 2, "both files were changed"
    assert {n: v for n, v in after.items() if ".before-" not in n} == before and ha.computers.rows() == []


def test_a_failure_takes_the_entry_out_of_a_file_its_program_changed_meanwhile(ha, home, monkeypatch):
    path, before = home / ".claude.json", (home / ".claude.json").read_text(encoding="utf-8")

    def refused(*_):
        text = path.read_text(encoding="utf-8")
        if "agent-memory" in text and '"new"' not in text:
            path.write_text(text.replace("{", '{"new": 1,', 1), encoding="utf-8")

    monkeypatch.setattr(ha.auth, "identify", refused)
    done = run(home, new_command(ha))
    assert done.returncode == 1 and "undone" in done.stdout, done.stdout
    assert path.read_text(encoding="utf-8") == before.replace("{", '{"new": 1,', 1)
    assert not (home / ".config/agent-memory").exists()


def test_a_run_stopped_while_it_moves_to_another_app_loses_no_access(ha, home, tmp_path, monkeypatch):
    before = snapshot(home)
    assert run(home, new_command(ha)).returncode == 0
    (tmp_path / "second").mkdir()
    other = srv.App({}, str(tmp_path / "second"))
    server = srv.serve(other, 0, host="127.0.0.1")
    other.address = f"127.0.0.1:{server.server_address[1]}"
    asked, go_on = threading.Event(), threading.Event()
    monkeypatch.setattr(other.codes, "take", lambda *_: (asked.set(), go_on.wait(30), "stopped")[2])
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "CONNECT_YES": "1"}
    stopped = subprocess.Popen(["sh", "-c", new_command(other)], env=env, cwd=home, stdout=subprocess.DEVNULL, start_new_session=True)
    try:
        assert asked.wait(30)
        os.killpg(stopped.pid, signal.SIGKILL)
        stopped.wait()
        assert len(ha.computers.rows()) == 1
        assert run(home, connect.disconnect_commands(ha.address)["Linux or macOS"]).returncode == 0
        assert ha.computers.rows() == [] and {n: v for n, v in snapshot(home).items() if ".before-" not in n} == before
    finally:
        go_on.set()
        server.shutdown()


def test_a_record_that_cannot_be_kept_stops_before_the_code_is_used(ha, home):
    (home / ".config").write_text("a file where the folder should be")
    before = snapshot(home)
    command = new_command(ha)
    done = run(home, command)
    assert done.returncode == 1 and "cannot be" in done.stdout and "Traceback" not in done.stderr, done.stdout + done.stderr
    assert snapshot(home) == before and ha.computers.rows() == [] and ha.codes.current(connect.time.time())
    (home / ".config").unlink()
    assert run(home, command).returncode == 0, "the code still works"


def test_every_profile_a_computer_connected_is_updated_and_disconnected(ha, home):
    texts = {}
    for name in ("a", "b"):
        (home / name).mkdir()
        (home / name / ".claude.json").write_text(CLAUDE, encoding="utf-8")
        assert run(home, f"export CLAUDE_CONFIG_DIR={home / name}; " + new_command(ha)).returncode == 0
    ha.computers.remove(ha.computers.rows()[0]["id"])
    assert run(home, f"export CLAUDE_CONFIG_DIR={home / 'a'}; " + new_command(ha)).returncode == 0
    for name in ("a", "b"):
        texts[name] = json.loads((home / name / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["agent-memory"]
    assert texts["a"] == texts["b"], "one access serves both"
    run(home, f"export CLAUDE_CONFIG_DIR={home / 'a'}; " + connect.disconnect_commands(ha.address)["Linux or macOS"])
    assert all((home / name / ".claude.json").read_text(encoding="utf-8") == CLAUDE for name in ("a", "b"))


def test_a_setup_made_by_hand_is_taken_over_and_given_back(ha, home):
    (home / ".codex/config.toml").write_text(CODEX + "\n" + HAND, encoding="utf-8")
    before = snapshot(home)
    done = run(home, new_command(ha))
    assert done.returncode == 0 and "update the server entry in" in done.stdout
    run(home, connect.disconnect_commands(ha.address)["Linux or macOS"])
    assert {n: v for n, v in snapshot(home).items() if ".before-" not in n} == before


def test_an_entry_changed_since_is_left_alone_when_disconnecting(ha, home):
    run(home, new_command(ha))
    path = home / ".claude.json"
    changed = re.sub(r"(agent-memory.*?Bearer )[A-Za-z0-9_-]+", r"\1mine", path.read_text(encoding="utf-8"), count=1, flags=re.S)
    path.write_text(changed, encoding="utf-8")
    done = run(home, connect.disconnect_commands(ha.address)["Linux or macOS"])
    assert done.returncode == 0 and "leave" in done.stdout and path.read_text(encoding="utf-8") == changed


def test_a_linked_settings_file_stays_a_link_and_one_in_git_is_pointed_out(ha, home):
    dots = home / "dotfiles"
    (dots / ".git").mkdir(parents=True)
    (home / ".codex/config.toml").rename(dots / "config.toml")
    (home / ".codex/config.toml").symlink_to(dots / "config.toml")
    done = run(home, new_command(ha))
    assert done.returncode == 0 and "NOTE: it lies in a git repository" in done.stdout
    assert (home / ".codex/config.toml").is_symlink() and "agent_memory" in (dots / "config.toml").read_text()


def test_nothing_to_connect_says_so(ha, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    env = {"HOME": str(empty), "PATH": f"{os.path.dirname(sys.executable)}:/usr/bin:/bin", "CONNECT_YES": "1"}
    done = subprocess.run(["sh", "-c", new_command(ha)], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "Neither Claude Code nor Codex was found" in done.stdout


def test_a_script_cut_short_does_nothing(ha):
    ha.codes.new(ha.address)
    with urllib.request.urlopen(f"http://{ha.address}/connect?code={ha.codes.current(connect.time.time())[0]}", timeout=10) as reply:
        lines = reply.read().decode().splitlines()
    assert lines[-1] == "main"
    done = subprocess.run(["sh"], input="\n".join(lines[:-2]) + "\n", capture_output=True, text=True, timeout=10)
    assert done.returncode != 0 and done.stdout == ""
