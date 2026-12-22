"""Connects this computer's Claude Code and Codex to Agent Memory, or disconnects them.

    python3 connect.pyz connect <app address> <one-time code>
    python3 connect.pyz disconnect <app address>

The app serves this file with a small script that runs it, so it always matches the installed version. It shows
what it will change and asks first; CONNECT_YES=1 answers yes. What it changed is kept in this computer's own
record (`RECORD`), which a second run reads to repair or update, and a disconnect to undo.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import shutil
import socket
import sys
import urllib.error
import urllib.request

import settings
from settings import Refused

APP = "Agent Memory"
LABEL = "agent-memory"
HOME = os.path.expanduser("~")
TOKEN = "Authorization"
RECORD = os.path.join(os.environ.get("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), LABEL, "computer.json")


# ------------------------------------------------------------------------------------------ the programs
def merged(entry: object, program: str, drop: tuple[str, ...], url: str, token: str) -> dict:
    """The server entry with this app's address and credential in it, and whatever else a person put there."""
    old = entry if isinstance(entry, dict) else {}
    headers = old.get("headers", old.get("http_headers"))
    kept = {k: v for k, v in headers.items() if k.lower() != TOKEN.lower()} if isinstance(headers, dict) else {}
    return {
        **{k: v for k, v in old.items() if k not in drop},
        "url": url + "/mcp",
        # Names the program as the writer of a record; the credential names the computer.
        "headers": {"Estate-Client": program, **kept, TOKEN: f"Bearer {token}"},
    }


class ClaudeCode:
    name = "Claude Code"
    keys = ("mcpServers", LABEL)
    drop = ("type", "url", "headers", "headersHelper", "command", "args", "env")

    def __init__(self, path: str = "") -> None:
        folder = os.environ.get("CLAUDE_CONFIG_DIR")
        self.path = path or os.path.join(folder or HOME, ".claude.json")
        self.home = folder or os.path.join(HOME, ".claude")
        self.program = "claude"

    def load(self, text: str | None) -> dict:
        return settings.json_load(self.path, text)

    def entry(self, text: str | None) -> object:
        return settings.at(self.load(text), list(self.keys))

    def raw(self, text: str | None) -> str | None:
        return settings.json_raw(self.path, text, list(self.keys))

    def set(self, text: str | None, url: str, token: str) -> str:
        entry = {"type": "http", **merged(self.entry(text), "claude-code", self.drop, url, token)}
        return settings.json_set(self.path, text, list(self.keys), entry)

    def undo(self, text: str, before: dict) -> str:
        if before["entry"] is None:
            return settings.json_remove(self.path, text, list(self.keys), before["made_parent"])
        return settings.json_restore(self.path, text, list(self.keys), before["entry"])


class Codex:
    name = "Codex"
    keys = ("mcp_servers", LABEL.replace("-", "_"))
    drop = ("url", "http_headers", "bearer_token_env_var", "env_http_headers", "http_headers_helper", "command", "args", "env")

    def __init__(self, path: str = "") -> None:
        self.home = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
        self.path = path or os.path.join(self.home, "config.toml")
        self.program = "codex"

    def load(self, text: str | None) -> dict:
        return settings.toml_load(self.path, text)

    def entry(self, text: str | None) -> object:
        return settings.at(self.load(text), list(self.keys))

    def raw(self, text: str | None) -> str | None:
        return settings.toml_raw(self.path, text, list(self.keys))

    def set(self, text: str | None, url: str, token: str) -> str:
        entry = merged(self.entry(text), "codex", self.drop, url, token)
        return settings.toml_set(self.path, text, list(self.keys), {"url": entry["url"], "http_headers": entry["headers"]}, self.drop)

    def undo(self, text: str, before: dict) -> str:
        return settings.toml_replace(self.path, text, list(self.keys), before["entry"])


def recorded(record: dict) -> list:
    """The programs whose settings this command changed, those of another CLAUDE_CONFIG_DIR or CODEX_HOME included."""
    return [(Codex if path.endswith(".toml") else ClaudeCode)(path) for path in record["files"]]


def programs() -> list:
    return [p for p in (ClaudeCode(), Codex()) if os.path.exists(p.path) or os.path.isdir(p.home) or shutil.which(p.program)]


def holds(p, tokens: list[str]) -> bool:
    """Whether the program's server entry still has one of this computer's accesses in it."""
    return headers_of(p.entry(settings.read(p.path))).get(TOKEN) in [f"Bearer {t}" for t in tokens]


def headers_of(entry: object) -> dict:
    found = (entry.get("headers") or entry.get("http_headers")) if isinstance(entry, dict) else None
    return found if isinstance(found, dict) else {}


# ------------------------------------------------------------------------------------------------ the app
def call(url: str, body: dict, headers: dict) -> tuple[int, dict]:
    """POST JSON: (status, answer). Status 0 is no answer."""
    request = urllib.request.Request(url, json.dumps(body).encode(), {**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as reply:
            status, raw = reply.status, reply.read()
    except urllib.error.HTTPError as err:
        status, raw = err.code, err.read()
    except (OSError, ValueError, http.client.HTTPException) as err:
        return 0, {"error": str(getattr(err, "reason", err))}
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        doc = {}
    return status, doc if isinstance(doc, dict) else {}


def tools(url: str, headers: dict) -> int:
    """How many tools the server offers with exactly these headers, asked as an agent asks. 0 when refused."""
    status, _ = call(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, headers)
    if status == 0:
        raise Refused(f"{APP} stopped answering at {url}")
    if status != 200:
        return 0
    _, listed = call(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers)
    return len((listed.get("result") or {}).get("tools") or [])


def works(url: str, token: str) -> bool:
    return bool(token) and tools(url + "/mcp", {TOKEN: f"Bearer {token}"}) > 0


def claim(url: str, code: str) -> dict:
    status, answer = call(url + "/connect/claim", {"code": code, "name": socket.gethostname()}, {})
    if status != 200:
        raise Refused(str(answer.get("error") or f"{APP} answered {status}"))
    return answer


def release(url: str, token: str) -> bool:
    """End this computer's own access. An access already ended on the page is refused as unknown, which is as good."""
    return call(url + "/connect/release", {}, {TOKEN: f"Bearer {token}"})[0] in (200, 401)


def settle(record: dict) -> None:
    """End the earlier accesses. One whose app does not answer is kept for the next run."""
    if record["former"]:
        record["former"] = [f for f in record["former"] if not release(*f)]
        save_record(record)


# ------------------------------------------------------------------------------------------------ the run
def ask(question: str) -> bool:
    if os.environ.get("CONNECT_YES") == "1":
        return True
    try:
        answer = input(f"{question} [Y/n] ").strip().lower()
    except EOFError:
        print("\nThere is no terminal to answer on. Set CONNECT_YES=1 to answer yes.")
        return False
    return answer in ("", "y", "yes")


def load_record() -> dict:
    text = settings.read(RECORD)
    record = settings.json_load(RECORD, text)
    return {"files": {}, "former": [], **record}


def drop_record() -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(RECORD)
    with contextlib.suppress(OSError):  # its folder, when nothing else is in it
        os.rmdir(os.path.dirname(RECORD))


def save_record(record: dict) -> None:
    settings.write(RECORD, json.dumps(record, indent=1) + "\n")


def connect(url: str, code: str) -> int:
    earlier = settings.read(RECORD)
    record = load_record()
    found = programs()
    here = {p.path for p in found}
    # One access serves them all, so a new one has to reach the settings of another profile too.
    found += [p for p in recorded(record) if p.path not in here and p.entry(settings.read(p.path))]
    if not found:
        raise Refused("Neither Claude Code nor Codex was found for this user. Install one, open it once, then run the command again")
    # Its access is for the app that gave it and is sent to no other.
    token = record.get("token", "") if record.get("url") == url else ""
    kept = works(url, token)
    token = token if kept else "x" * 43
    texts = {p: settings.read(p.path) for p in found}
    todo = [p for p in found if p.set(texts[p], url, token) != texts[p]]  # refuses a file it cannot edit before asking
    if not todo:
        print("This computer is already connected, so nothing was changed.")
        report(found)
        settle(record)
        return 0
    print(f"This connects your agents on this computer to {APP} at {url}.\n\nIt will:")
    for p in todo:
        verb = "add the server to" if p.raw(texts[p]) is None else "update the server entry in"
        print(f"  {p.name + ':':13}{verb} {p.path}" + ("" if texts[p] is None else ", keeping a copy beside it"))
        if settings.mode_of(p.path) not in (None, 0o600) and os.name != "nt":
            print(" " * 15 + "and make it readable only by you, since it will hold this computer's access")
        if settings.in_git(p.path):
            print(" " * 15 + "NOTE: it lies in a git repository. Do not commit it afterwards: it will hold this computer's access")
    print(f"  {'Record:':13}keep what was changed in {RECORD}\n\nNothing else in those files changes.")
    if not ask("Go ahead?"):
        print("Nothing was changed.")
        return 1
    written: list[tuple] = []
    claimed = False
    try:
        save_record(record)  # first: a record that cannot be kept must not use the code up
        if not kept:
            answer = claim(url, code)
            token, claimed = answer["token"], True
            if record.get("token"):
                record["former"].append([record["url"], record["token"]])
            record.update(answer, url=url)
            save_record(record)  # before any change, so a run that is cut off can be repaired or undone
        for p in todo:
            with settings.held(p.path):
                text = settings.read(p.path)  # a running agent may have changed it since
                mode = settings.mode_of(p.path)
                after = p.set(text, url, token)
                parent = p.keys[0] not in p.load(text)
                was = {"entry": p.raw(text), "made_file": text is None, "made_parent": parent, "mode": mode}
                if p.path not in record["files"]:
                    record["files"][p.path] = was
                    save_record(record)
                if text is not None:
                    settings.back_up(p.path, LABEL)
                settings.write(p.path, after)
                written.append((p, text, after, was))
        report(found)
        settle(record)
        print("Done. Restart any agent that is open, so it reads its settings again.")
        return 0
    except BaseException:
        if claimed:
            release(url, token)
        left = []
        for p, text, after, was in written:
            try:
                with settings.held(p.path):
                    if settings.read(p.path) == after and text is not None:
                        settings.write(p.path, text, was["mode"] or 0o600)
                    elif holds(p, [token]):  # the program has changed the file since
                        take_out(p, was)
            except (OSError, Refused) as err:
                left.append(str(err))
        if left:
            # The record stays, so the disconnect command can finish this.
            print(f"It did not work, and not every change could be undone: {'; '.join(left)}. Run the disconnect command from the Computers page.")
            raise
        if earlier is None:
            drop_record()
        else:
            settings.write(RECORD, earlier)
        if written:
            print("It did not work, so the changes were undone.")
        raise


def take_out(p, before: dict) -> None:
    """The settings file as it would be had this command not changed it."""
    after = p.undo(settings.read(p.path) or "", before)
    if before["made_file"] and not p.load(after):
        os.remove(os.path.realpath(p.path))
    else:
        settings.write(p.path, after, before["mode"] or 0o600)


def report(found: list) -> None:
    """Read each entry back from its file and use it as the agent will."""
    for p in found:
        entry = p.entry(settings.read(p.path))
        count = tools(entry.get("url", ""), headers_of(entry)) if isinstance(entry, dict) else 0
        if not count:
            raise Refused(f"{APP} did not accept what {p.path} now holds")
        print(f"  {p.name}: connected, {count} memory tools")


def disconnect() -> int:
    record = load_record()
    accesses = [f for f in [*record["former"], [record.get("url", ""), record.get("token", "")]] if f[1]]
    if not accesses:
        print(f"This computer was not connected to {APP} with its command, so there is nothing to remove.")
        return 0
    mine = recorded(record)
    todo = [p for p in mine if holds(p, [token for _, token in accesses])]
    print(f"This disconnects this computer from {APP}.\n\nIt will:")
    for p in todo:
        earlier = record["files"][p.path]["entry"] is not None
        print(f"  {p.name + ':':13}{'put back the earlier server entry in' if earlier else 'take the server out of'} {p.path}")
    for p in mine:
        if p not in todo:
            print(f"  {p.name + ':':13}leave {p.path} alone: its entry is no longer the one this command made")
    print(f"  {'Access:':13}end this computer's access and delete {RECORD}\n\nNothing else changes, and no stored memory is deleted.")
    if not ask("Go ahead?"):
        print("Nothing was changed.")
        return 1
    for p in todo:
        with settings.held(p.path):
            take_out(p, record["files"][p.path])
    ended = all([release(*access) for access in accesses])
    drop_record()
    if not ended:
        print(f"{APP} did not answer, so also press Disconnect for this computer on its Computers page.")
    print("Done. Restart any agent that is open. The copies named *.before-agent-memory-* are yours to keep or delete.")
    return 0


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        if len(argv) == 3 and argv[0] == "connect":
            return connect(argv[1], argv[2])
        if len(argv) == 2 and argv[0] == "disconnect":
            return disconnect()
        print(__doc__)
        return 2
    except Refused as err:
        print(f"{err}.")
        return 1
    except OSError as err:
        print(f"{err.filename or 'A file'} could not be changed ({err.strerror}).")
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
