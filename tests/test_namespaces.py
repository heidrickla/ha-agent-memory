"""Canonical repository namespaces: lowercase owner and repository, and with `github_is_mirror` a GitHub
repository under the forge's namespace. Remotes, every tool argument, REST reads, the options and the
stored rows all end in the one form."""

from __future__ import annotations

import hashlib
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import mcp
import namespaces as ns
import server as srv
from store import Store

HOSTS = ("forge.example",)
TOKEN = "octo-token-for-tests-0123456789abcdef"
OPTIONS = {
    "clients": [
        {"name": "desk", "ip": "127.0.0.1", "scopes": ["read"]},
        {"name": "writer", "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(), "scopes": ["read", "write", "delete", "export"]},
    ],
    "github_owner": "Octo",
    "forge_owner": "octo-forge",
    "forge_hosts": list(HOSTS),
    "github_is_mirror": True,
    "project_links": [],
}
RAW = "github/Octo/Tools"
CANON = "gitea/octo-forge/tools"


def rec(**kw):
    base = {"namespace": CANON, "type": "constraint", "title": "Releases are tagged on the forge", "content": "Every release tag is pushed to the forge first."}
    base.update(kw)
    return base


# ------------------------------------------------------------------ remotes


def test_a_remote_maps_to_its_lowercase_namespace_with_the_mirror_off():
    for remote in ("git@github.com:Octo/Tools.git", "https://github.com/Octo/Tools", "ssh://git@github.com/Octo/Tools.git"):
        assert ns.normalize_remote(remote, "", "", HOSTS) == "github/octo/tools", remote
        assert ns.normalize_remote(remote, "octo", "octo-forge", HOSTS) == "github/octo/tools", remote
    assert ns.normalize_remote("ssh://forge.example/Octo/Tools.git", "", "", HOSTS) == "gitea/octo/tools"
    assert ns.normalize_remote("ssh://forge.example/OCTO-FORGE/Tools.git", "Octo", "octo-forge", HOSTS) == "gitea/octo-forge/tools"
    assert ns.normalize_remote("git@github.com:someone/tools.git", "Octo", "octo-forge", HOSTS) is None


def test_a_github_remote_maps_to_the_forge_namespace_with_the_mirror_on():
    configured = ("Octo", "octo-forge", HOSTS, True)
    for remote in ("git@github.com:Octo/Tools.git", "https://github.com/octo/TOOLS.git", "ssh://git@github.com/Octo/Tools.git", "ssh://forge.example/octo-forge/tools.git"):
        assert ns.normalize_remote(remote, *configured) == CANON, remote
    # An owner other than the configured one is refused, as with the mirror off.
    assert ns.normalize_remote("git@github.com:someone/tools.git", *configured) is None
    # No forge owner: the configured GitHub owner keeps its name. No GitHub owner: every owner keeps its own.
    assert ns.normalize_remote("git@github.com:Octo/Tools.git", "Octo", "", HOSTS, True) == "gitea/octo/tools"
    assert ns.normalize_remote("git@github.com:Someone/Repo.git", "", "", HOSTS, True) == "gitea/someone/repo"


def test_canonical_namespace_moves_only_the_configured_owner_and_leaves_other_kinds():
    canon = ns.canonicalizer(OPTIONS)
    assert canon(RAW) == CANON
    assert canon("GitHub/OCTO/tools") == CANON
    assert canon("gitea/Octo-Forge/Tools") == CANON
    assert canon("github/Other/Repo") == "github/other/repo"
    for other in ("global", "projects/Home", "topics/Networking", "local/Desk", "github/octo"):
        assert canon(other) == other
    assert ns.canonical_namespace("github/Other/Repo", "", "", True) == "gitea/other/repo"
    assert ns.canonical_namespace("github/Other/Repo") == "github/other/repo"


# ------------------------------------------------------------------ the tool boundary


def strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings(v)]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [s for v in value for s in strings(v)]
    return []


class SpyStore:
    """The store, recording every string argument a method call passes it."""

    def __init__(self, store: Store):
        self._store = store
        self.seen: list[str] = []

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            self.seen += strings(args) + strings(kwargs)
            return attr(*args, **kwargs)

        return call


NAMESPACE_TOOLS = [name for name, _d, props, _r, _s in mcp.TOOLS if "namespace" in props]


def test_the_namespace_tools_are_the_ones_expected():
    assert set(NAMESPACE_TOOLS) >= {
        "memory_bootstrap",
        "memory_search",
        "memory_timeline",
        "memory_project_context",
        "memory_store",
        "memory_answer",
        "memory_question_add",
        "memory_questions",
        "memory_session_close",
    }


@pytest.mark.parametrize("tool", NAMESPACE_TOOLS)
def test_every_tool_sees_only_the_canonical_namespace(tool, tmp_path):
    spy = SpyStore(Store(str(tmp_path / "m.sqlite")))
    memory = mcp.Memory(spy, OPTIONS)  # type: ignore[arg-type]
    _n, _d, props, required, _s = next(t for t in mcp.TOOLS if t[0] == tool)
    args: dict = {"namespace": RAW}
    for key in required:
        if key not in args:
            args[key] = [] if props[key].get("type") == "array" else "Which host builds the release tags?"
    if "repository" in props:
        args["repository"] = RAW
    result = mcp.call_tool(memory, tool, args, "writer", str(tmp_path / "exports"), verified=True)
    assert RAW not in spy.seen
    assert CANON in spy.seen
    if "namespace" in result:
        assert result["namespace"] == CANON
    if "scopes" in result:
        assert result["scopes"][0] == CANON
    if tool == "memory_store":
        stored = spy._store.get(result["stored"]["id"])
        assert stored["namespace"] == CANON and stored["repository"] == CANON


def test_hubs_and_project_links_are_canonical_when_loaded(tmp_path):
    store = Store(str(tmp_path / "m.sqlite"))
    other = store.store(rec(namespace="gitea/octo-forge/other"), "writer")
    memory = mcp.Memory(store, {**OPTIONS, "project_links": [{"project": "tools", "namespaces": [RAW]}], "hubs": ["GitHub/Octo/Hub"]})
    assert memory.scopes(CANON)[:2] == [CANON, "projects/tools"]
    assert memory.hubs == {"gitea/octo-forge/hub"}
    found = mcp.call_tool(memory, "memory_search", {"namespace": "github/octo/hub", "query": "release tag"}, "writer", "")
    assert found["reach"] and [h["id"] for h in found["hits"]] == [other["id"]]


@pytest.fixture
def http(tmp_path):
    app = srv.App(OPTIONS, str(tmp_path))
    server = srv.serve(app, 0, host="127.0.0.1")
    yield f"http://127.0.0.1:{server.server_address[1]}", app
    server.shutdown()


def get(base, path, **query):
    with urllib.request.urlopen(f"{base}{path}?{urllib.parse.urlencode(query)}", timeout=10) as resp:
        return json.loads(resp.read())


def test_rest_reads_answer_a_github_namespace_under_the_canonical_one(http):
    base, app = http
    stored = app.store.store(rec(), "writer")
    boot = get(base, "/api/bootstrap", namespace=RAW)
    assert boot["namespace"] == CANON and [i["title"] for i in boot["items"]] == [stored["title"]]
    assert get(base, "/api/timeline", namespace=RAW)["namespace"] == CANON
    assert get(base, "/api/context", namespace=RAW, task="release tags")["namespace"] == CANON
    assert [h["id"] for h in get(base, "/api/search", namespace=RAW, query="release tags")["hits"]] == [stored["id"]]


# ------------------------------------------------------------------ stored rows


def seed(path: Path) -> dict:
    """Rows written under non-canonical namespaces, as before 0.21.0, straight into the store."""
    store = Store(str(path / "memory.sqlite"))
    ids = {
        "github": store.store(rec(namespace=RAW, repository=RAW), "writer")["id"],
        "mixed": store.store(rec(namespace="gitea/Octo-Forge/Tools", title="Builds run on the forge runner", content="The forge runner builds every tag."), "writer")["id"],
        "forgotten": store.store(rec(namespace="github/Octo/Old", title="The old tool is retired", content="Nothing builds the old tool."), "writer")["id"],
        "project": store.store(rec(namespace="projects/Home", title="A project record", content="Projects keep their spelling."), "writer")["id"],
    }
    store.forget(ids["forgotten"], "writer")
    store.note_query(RAW, "writer", "search", "release tags", 1, 0.5)
    store.enqueue("extract", RAW, {"notes": "release tags"}, "writer")
    store.add_question(RAW, "Which host builds the release tags?", "writer")
    store.add_question(CANON, "Which host builds the release tags?", "writer")
    store.add_question("gitea/Octo-Forge/Tools", "When do builds run?", "writer")
    store.db.close()
    return ids


def canonical_everywhere(store: Store) -> None:
    for table, column in (*Store.NAMESPACE_COLUMNS, ("questions", "namespace")):
        values = {r[0] for r in store.db.execute(f"select distinct {column} from {table}")}
        assert values <= {CANON, "gitea/octo-forge/old", "projects/Home", ""}, (table, column, values)


def test_start_moves_every_stored_row_to_the_canonical_namespace_once(tmp_path):
    ids = seed(tmp_path)
    app = srv.App(OPTIONS, str(tmp_path))
    canonical_everywhere(app.store)
    assert app.store.get(ids["github"])["repository"] == CANON
    assert app.store.get(ids["project"])["namespace"] == "projects/Home"
    forgotten = app.store.get(ids["forgotten"], include_deleted=True)
    assert forgotten["namespace"] == "gitea/octo-forge/old" and forgotten["status"] == "deleted"
    assert app.store.db.execute("select count(*) from questions").fetchone()[0] == 2
    audit = [json.loads(r[0]) for r in app.store.db.execute("select detail from audit where action='canonical-namespace' order by seq")]
    assert sorted(a["from"] for a in audit) == ["gitea/Octo-Forge/Tools", "github/Octo/Old", RAW]
    by_from = {a["from"]: a for a in audit}
    assert by_from[RAW]["memories.namespace"] == 1 and by_from[RAW]["memories.repository"] == 1
    assert by_from[RAW]["jobs.namespace"] == 1 and by_from[RAW]["queries.namespace"] == 1
    assert by_from[RAW]["questions.duplicates_dropped"] == 1
    titles = {i["title"] for i in mcp.call_tool(app.memory, "memory_bootstrap", {"namespace": CANON}, "writer", "")["items"]}
    assert titles == {"Releases are tagged on the forge", "Builds run on the forge runner"}
    app.store.db.close()

    again = srv.App(OPTIONS, str(tmp_path))
    assert again.store.db.execute("select count(*) from audit where action='canonical-namespace'").fetchone()[0] == 3
    canonical_everywhere(again.store)


def test_renames_run_before_canonicalization_and_match_any_case(tmp_path):
    store = Store(str(tmp_path / "memory.sqlite"))
    rid = store.store(rec(namespace="gitea/example/tools"), "writer")["id"]
    store.db.close()
    app = srv.App({**OPTIONS, "namespace_renames": [{"from": "gitea/Example/", "to": "gitea/Octo-Forge/"}]}, str(tmp_path))
    assert app.store.get(rid)["namespace"] == CANON
    actions = [r[0] for r in app.store.db.execute("select action from audit where action in ('rename-namespaces', 'canonical-namespace') order by seq")]
    assert actions == ["rename-namespaces", "canonical-namespace"]


def test_a_github_checkout_and_a_forge_checkout_share_one_namespace(tmp_path):
    app = srv.App(OPTIONS, str(tmp_path))

    def call(name, args):
        return mcp.call_tool(app.memory, name, args, "writer", "", verified=True)

    from_github = call("memory_namespace", {"remote_url": "git@github.com:Octo/Tools.git"})["namespace"]
    from_forge = call("memory_namespace", {"remote_url": "ssh://forge.example/octo-forge/tools.git"})["namespace"]
    assert from_github == from_forge == CANON
    stored = call("memory_store", rec(namespace=from_github))["stored"]
    assert [i["title"] for i in call("memory_bootstrap", {"namespace": from_forge})["items"]] == [stored["title"]]
