"""The argument mistakes agents make most at the MCP tool interface, each answered so the next call is right:
no namespace, a bare repository name for one, an empty namespace on a store, and an update without its revision."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import mcp
from store import Store

OPTIONS = {"github_owner": "heidrickla", "forge_owner": "example", "forge_hosts": ["forge.example"]}
NS = "gitea/example/ha-management"
LOOPS = "gitea/example/ha-loops"


@pytest.fixture
def memory(tmp_path):
    mem = mcp.Memory(Store(str(tmp_path / "m.sqlite")), OPTIONS)
    mem.export_dir = str(tmp_path / "export")
    return mem


def call(mem, name, args):
    """One tools/call over the JSON-RPC handler, as an agent sends it: (is_error, result)."""
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    out = mcp.jsonrpc(mem, msg, "desk", {"admin"}, mem.export_dir)
    return out["result"]["isError"], json.loads(out["result"]["content"][0]["text"])


def put(mem, namespace, title, content):
    err, out = call(mem, "memory_store", {"namespace": namespace, "type": "repository-fact", "title": title, "content": content})
    assert not err, out
    return out["stored"]


def test_a_search_without_a_namespace_searches_every_namespace(memory):
    put(memory, NS, "Panel wiring", "The alarm panel is wired through the Envisalink module.")
    put(memory, LOOPS, "Loop timing", "The alarm loop polls every second.")
    err, out = call(memory, "memory_search", {"query": "alarm"})
    assert not err, out
    assert {h["namespace"] for h in out["hits"]} == {NS, LOOPS}
    assert out["namespace"] == "global" and set(out["reach"]) >= {NS, LOOPS}


@pytest.mark.parametrize("given", ["ha-management", "repo/ha-management", "HA-Management"])
def test_a_bare_repository_name_resolves_to_its_one_namespace_and_says_so(memory, given):
    put(memory, NS, "Panel wiring", "The alarm panel is wired through the Envisalink module.")
    put(memory, LOOPS, "Loop timing", "The alarm loop polls every second.")
    err, out = call(memory, "memory_search", {"namespace": given, "query": "alarm"})
    assert not err, out
    assert out["namespace"] == NS and out["scopes"][0] == NS
    err, out = call(memory, "memory_bootstrap", {"namespace": given})
    assert not err and out["namespace"] == NS


def test_a_bare_name_two_namespaces_share_is_refused_with_both(memory):
    put(memory, NS, "Panel wiring", "The alarm panel is wired through the Envisalink module.")
    put(memory, "github/someone/ha-management", "A fork", "Someone else's copy of the repository.")
    err, out = call(memory, "memory_search", {"namespace": "ha-management", "query": "alarm"})
    assert err and "bad arguments" not in out["error"]
    assert out["candidates"] == [NS, "github/someone/ha-management"]


def test_an_unknown_name_is_refused_with_the_existing_namespaces(memory):
    put(memory, NS, "Panel wiring", "The alarm panel is wired through the Envisalink module.")
    err, out = call(memory, "memory_search", {"namespace": "decision-oracle", "query": "alarm"})
    assert err and NS in out["namespaces"]


def test_a_store_with_an_empty_namespace_takes_it_from_the_repository_or_lists_the_namespaces(memory):
    put(memory, NS, "Panel wiring", "The alarm panel is wired through the Envisalink module.")
    record = {"namespace": "", "type": "repository-fact", "title": "Deploys", "content": "Deploys go through the forge."}
    err, out = call(memory, "memory_store", {**record, "repository": "ha-management"})
    assert not err, out
    assert out["stored"]["namespace"] == NS
    err, out = call(memory, "memory_store", record)
    assert err and "bad arguments" not in out["error"] and out["namespaces"] == [NS]
    err, out = call(memory, "memory_bootstrap", {})
    assert err and "bad arguments" not in out["error"] and out["namespaces"] == [NS]


def test_an_update_without_its_revision_answers_like_a_conflict_so_one_retry_succeeds(memory):
    rid = put(memory, NS, "Panel wiring", "The alarm panel is wired through the Envisalink module.")["id"]
    err, missing = call(memory, "memory_update", {"id": rid, "changes": {"content": "Wired through the EVL-4."}})
    assert err and missing["revision"] == 1 and missing["current"]["content"].startswith("The alarm panel")
    err, ok = call(memory, "memory_update", {"id": rid, "revision": missing["revision"], "changes": {"content": "Wired through the EVL-4."}})
    assert not err and ok["updated"]["revision"] == 2
    err, clash = call(memory, "memory_update", {"id": rid, "revision": 1, "changes": {"content": "Stale."}})
    assert err and clash.keys() == missing.keys() and clash["revision"] == 2 and clash["current"]["content"] == "Wired through the EVL-4."
