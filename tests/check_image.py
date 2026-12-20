"""Check readiness and the actual serving process from inside the add-on container."""

import json
import urllib.request
from pathlib import Path


def check() -> None:
    from pwd import getpwnam

    with urllib.request.urlopen("http://127.0.0.1:8765/health", timeout=2) as response:
        assert json.load(response)["ready"] is True

    account = getpwnam("agent-memory")
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if b"/opt/agent_memory/server.py" not in (proc / "cmdline").read_bytes().split(b"\0"):
                continue
            status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
        except FileNotFoundError:
            continue
        assert status["Uid"].split() == [str(account.pw_uid)] * 4 and account.pw_uid != 0
        assert status["Gid"].split() == [str(account.pw_gid)] * 4 and account.pw_gid != 0
        assert not status["Groups"].strip()
        assert all(int(status[key].strip(), 16) == 0 for key in ("CapEff", "CapPrm", "CapInh", "CapAmb"))
        return
    raise AssertionError("The network-serving Python process is missing")


if __name__ == "__main__":
    check()
