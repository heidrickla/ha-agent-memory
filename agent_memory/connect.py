"""Connecting a computer: the one-time code on the page, the script it fetches, and the computers connected so far.

The page makes a code (`Codes`); the command shown there fetches `script` with it, which runs `payload`, the
installer in `installer/`. The installer trades the code for a credential of that computer's own (`Computers`).
The code is held in memory only, works once and for `CODE_MINUTES`. Of the credential only a hash is kept.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import zipfile
from collections import deque
from pathlib import Path

INSTALLER = Path(__file__).with_name("installer")
TOMLI = "tomli-2.5.0-py3-none-any.whl"  # as published on PyPI
CODE_MINUTES = 10
CODE_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
WRONG_LIMIT, WRONG_WINDOW_S = 10, 60  # wrong codes answered in one window, for each address they come from
SEEN_EVERY_S = 60  # how often a computer's last use is written down
FORMER_CLIENTS = ("claude-code", "codex")  # the default clients up to 0.28
SCOPES = ("read", "write", "delete")  # what the former default clients had
# Used on a Windows computer that has no Python; the hash is the one on python.org's release page.
WINDOWS_PYTHON = "https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip"
WINDOWS_PYTHON_SHA256 = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"


def write_private(path: str, doc: object) -> None:
    """Replace a JSON file whole, readable by the add-on alone."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    os.replace(tmp, path)


class Codes:
    """The one code that is out. A new one replaces it, so a command left on a screen stops working."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._code = ""
        self._until = 0.0
        self.address = ""  # where the computer reaches the app, for the command the page shows
        self._wrong: deque[tuple[float, str]] = deque(maxlen=1000)

    def new(self, address: str) -> None:
        with self._lock:
            self._code, self._until, self.address = secrets.token_urlsafe(18), time.time() + CODE_MINUTES * 60, address

    def current(self, now: float) -> tuple[str, float] | None:
        """(the code, when it ends) while it can still be used."""
        with self._lock:
            return (self._code, self._until) if self._code and now < self._until else None

    def take(self, code: str, peer: str) -> str:
        """Use the code up. A guesser is held up alone, so nobody else can keep a right code from working. Answers why not, or nothing when it was right."""
        now = time.time()
        with self._lock:
            if sum(who == peer and now - when < WRONG_WINDOW_S for when, who in self._wrong) >= WRONG_LIMIT:
                return "Too many wrong codes. Wait a minute, then run the command again"
            if self._code and now < self._until and hmac.compare_digest(self._code.encode(), code.encode()):
                self._code = ""
                return ""
            self._wrong.append((now, peer))
            return "This command was already used or is too old. Get a new one on the Computers page and run that"


class Computers:
    """The connected computers, each with a credential that ends alone. Kept as {id: record} in one file."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self.first_start = not os.path.exists(path)
        self._all: dict[str, dict] = {}
        if not self.first_start:
            with open(path, encoding="utf-8") as fh:
                self._all = json.load(fh)
        self._saved = time.time()

    def adopt(self, hashes: dict[str, str]) -> None:
        """Before 0.29 the options listed `claude-code` and `codex` unless a person changed that, and the add-on kept a
        hash for each. Their tokens keep working and are listed as computers, so each can be ended on the page."""
        with self._lock:
            for name, digest in hashes.items():
                self._all[secrets.token_hex(8)] = {"name": name, "token_sha256": digest, "connected": None, "seen": None, "by_hand": True}
            write_private(self._path, self._all)

    def add(self, name: str, taken: set[str]) -> tuple[str, str]:
        """(the name it is listed under, its credential, which is not kept)."""
        base = re.sub(r"[^A-Za-z0-9._-]+", "-", name.split(".")[0]).strip("-.")[:60] or "computer"
        token = secrets.token_urlsafe(32)
        with self._lock:
            taken = taken | {c["name"] for c in self._all.values()}
            name, n = base, 1
            while name in taken:
                n += 1
                name = f"{base}-{n}"
            self._all[secrets.token_hex(8)] = {"name": name, "token_sha256": hashlib.sha256(token.encode()).hexdigest(), "connected": time.time(), "seen": None}
            write_private(self._path, self._all)
        return name, token

    def identify(self, digest: str) -> str | None:
        """The name of the computer whose credential has this hash; its use is noted."""
        with self._lock:
            for computer in self._all.values():
                if hmac.compare_digest(computer["token_sha256"], digest):
                    computer["seen"] = time.time()
                    if computer["seen"] - self._saved > SEEN_EVERY_S:
                        self._saved = computer["seen"]
                        with contextlib.suppress(OSError):  # a full disk must not refuse a good credential
                            write_private(self._path, self._all)
                    return computer["name"]
        return None

    def remove(self, key: str = "", digest: str = "") -> str | None:
        """End one computer's access, by its id or its credential's hash; answers its name."""
        with self._lock:
            found = next((k for k, c in self._all.items() if k == key or (digest and hmac.compare_digest(c["token_sha256"], digest))), None)
            if found is None:
                return None
            name = self._all.pop(found)["name"]
            write_private(self._path, self._all)
        return name

    def rows(self) -> list[dict]:
        """What the page lists, never a hash."""
        with self._lock:
            return [{"id": k, **{f: v for f, v in c.items() if f != "token_sha256"}} for k, c in self._all.items()]


def payload() -> bytes:
    """The installer as one file Python runs: a zip of `installer/`, with the package inside the tomli wheel there
    beside it, for a computer whose Python is older than 3.11 and has no tomllib."""
    files = {path.name: path.read_bytes() for path in INSTALLER.glob("*.py")}
    with zipfile.ZipFile(INSTALLER / TOMLI) as wheel:
        files.update((name, wheel.read(name)) for name in wheel.namelist())
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in sorted(files.items()):
            bundle.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
    return out.getvalue()


# Each script is one call at its end, so a download that is cut short runs nothing.
SH = """#!/bin/sh
# Agent Memory: fetches the installer from the app and runs it. It shows every change and asks before making it.
main() {
  set -eu
  url='@URL@'
  python=''
  for p in python3 python; do
    if "$p" -c 'import sys; sys.exit(sys.version_info < (3, 8))' > /dev/null 2>&1; then python=$p; break; fi
  done
  if [ -z "$python" ]; then
    echo 'Python 3.8 or newer is needed. Install it (macOS: xcode-select --install; Debian or Ubuntu: sudo apt install python3), then run the command again.' >&2
    exit 1
  fi
  dir=$(mktemp -d)
  trap 'rm -rf "$dir"' EXIT
  trap 'exit 130' INT TERM
  if command -v curl > /dev/null 2>&1; then curl -fsS -o "$dir/connect.pyz" "$url/connect.pyz"; else wget -qO "$dir/connect.pyz" "$url/connect.pyz"; fi || {
    echo "The installer could not be fetched from $url, so nothing was changed." >&2
    exit 1
  }
  # This script arrives on standard input, so the question is answered on the terminal itself.
  if (: < /dev/tty) 2> /dev/null; then "$python" -I "$dir/connect.pyz" @ARGS@ < /dev/tty; else "$python" -I "$dir/connect.pyz" @ARGS@ < /dev/null; fi
}
main
"""
PS1 = """# Agent Memory: fetches the installer from the app and runs it. It shows every change and asks before making it.
& {
  $ErrorActionPreference = 'Stop'
  $ProgressPreference = 'SilentlyContinue'
  $url = '@URL@'
  $dir = Join-Path ([IO.Path]::GetTempPath()) ('agent-memory-' + [guid]::NewGuid())
  New-Item -ItemType Directory -Path $dir | Out-Null
  try {
    $python = @()
    foreach ($try in @('py', '-3'), @('python'), @('python3')) {
      if (-not (Get-Command $try[0] -ErrorAction SilentlyContinue)) { continue }
      $flags = @($try | Select-Object -Skip 1)
      try { & $try[0] @flags -c 'import sys; sys.exit(sys.version_info < (3, 8))' *> $null } catch { continue }
      if ($LASTEXITCODE -eq 0) { $python = $try; break }
    }
    if (-not $python) {
      Write-Host 'Python was not found, so a temporary copy from python.org is used (12 MB). It is deleted afterwards.'
      [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
      Invoke-WebRequest -UseBasicParsing -Uri '@PYTHON@' -OutFile "$dir\\python.zip"
      if ((Get-FileHash "$dir\\python.zip" -Algorithm SHA256).Hash -ne '@PYTHON_SHA256@') { throw 'The copy of Python did not match its checksum, so it was not run.' }
      Expand-Archive "$dir\\python.zip" "$dir\\python"
      $python = @("$dir\\python\\python.exe")
    }
    Invoke-WebRequest -UseBasicParsing -Uri "$url/connect.pyz" -OutFile "$dir\\connect.pyz"
    $flags = @($python | Select-Object -Skip 1)
    & $python[0] @flags -I "$dir\\connect.pyz" @ARGS@
  } catch {
    Write-Host "It did not work: $($_.Exception.Message)"
  } finally {
    Remove-Item -Recurse -Force $dir
  }
}
"""


def script(windows: bool, url: str, action: str, code: str = "") -> str:
    """`url` and `code` are checked by the caller: neither holds a quote or a space."""
    args = f"'{action}' '{url}'" + (f" '{code}'" if code else "")
    text = PS1.replace("@PYTHON@", WINDOWS_PYTHON).replace("@PYTHON_SHA256@", WINDOWS_PYTHON_SHA256) if windows else SH
    return text.replace("@URL@", url).replace("@ARGS@", args)


def connect_commands(address: str, code: str) -> dict[str, str]:
    """The one line to paste, for each kind of computer."""
    return {"Linux or macOS": f'curl -fsS "http://{address}/connect?code={code}" | sh', "Windows, in PowerShell": f'irm "http://{address}/connect.ps1?code={code}" | iex'}


def disconnect_commands(address: str) -> dict[str, str]:
    return {"Linux or macOS": f'curl -fsS "http://{address}/disconnect" | sh', "Windows, in PowerShell": f'irm "http://{address}/disconnect.ps1" | iex'}
