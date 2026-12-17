"""Storage and FTS, namespaces, the secret filter, budgets, MCP over HTTP, auth and isolation."""

from __future__ import annotations

import hashlib
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import filters
import mcp
import namespaces as ns
import server as srv
from store import SCHEMA_VERSION, BadRef, Store

OPTIONS = {
    "summary_candidates": True,  # these suites cover the kept-summary path
    "clients": [
        {"name": "desk", "ip": "127.0.0.1", "scopes": ["read", "write", "delete", "export"]},
        {"name": "codex", "token_sha256": hashlib.sha256(b"t0ken-for-tests-0123456789").hexdigest(), "scopes": ["read"]},
        {"name": "desk-token", "token_sha256": hashlib.sha256(b"desk-t0ken-for-tests-0123456789").hexdigest(), "scopes": ["read", "write", "delete", "export"]},
    ],
    "github_owner": "heidrickla",
    "forge_owner": "example",
    "forge_hosts": ["forge.example", "192.0.2.20"],
    "project_links": [{"project": "homelab", "namespaces": ["gitea/example/ha-management", "gitea/example/ha-loops"]}],
    "context_budget_tokens": 4000,
    "hard_context_limit_tokens": 8000,
    "retention_deleted_days": 30,
}
NS = "gitea/example/ha-management"


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "m.sqlite"))


@pytest.fixture
def memory(store):
    return mcp.Memory(store, OPTIONS)


def rec(**kw):
    base = {"namespace": NS, "type": "constraint", "title": "Restarts are pre-authorized", "content": "Home Assistant restarts never need permission; they are part of installing anything."}
    base.update(kw)
    return base


def markdown_name(namespace):
    return f"namespace-{hashlib.sha256(namespace.encode()).hexdigest()}.md"


def test_export_keeps_markdown_for_both_namespaces(store, tmp_path):
    records = {}
    for namespace in ("gitea/octo__labs/tools", "gitea/octo/labs__tools"):
        assert ns.valid_namespace(namespace)
        records[namespace] = store.store(rec(namespace=namespace, content=f"Notes for {namespace}."), "desk")

    out = tmp_path / "exports"
    assert store.export(str(out))["namespaces"] == len(records)
    exported = [json.loads(line) for line in (out / "memories.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {row["id"] for row in exported} == {row["id"] for row in records.values()}
    markdown = [path.read_text(encoding="utf-8") for path in out.glob("*.md")]
    assert {doc.splitlines()[0] for doc in markdown} == {f"# {namespace}" for namespace in records}
    for doc in markdown:
        row = records[doc.splitlines()[0].removeprefix("# ")]
        assert row["id"] in doc and row["content"] in doc


def test_export_replaces_legacy_markdown_for_live_namespaces(store, tmp_path):
    namespaces = ("gitea/octo/tools", "gitea/octo/labs")
    out = tmp_path / "exports"
    out.mkdir()
    for namespace in namespaces:
        row = store.store(rec(namespace=namespace, content=f"Notes for {namespace}."), "desk")
        (out / (namespace.replace("/", "__") + ".md")).write_text(f"# {namespace}\n\n## {row['title']}\n", encoding="utf-8")
    unrelated = {"README.md": "# Guide\n", "gitea__octo.md": "# Notes\n", "local__☃.md": "# Winter\n", "notes.txt": "Keep these notes.\n"}
    for name, content in unrelated.items():
        (out / name).write_text(content, encoding="utf-8")

    assert store.export(str(out))["namespaces"] == 2
    current = {markdown_name(namespace): namespace for namespace in namespaces}
    assert {p.name for p in out.iterdir()} == {*current, *unrelated, "memories.jsonl", "manifest.json"}
    assert json.loads((out / "manifest.json").read_text(encoding="utf-8"))["files"] == sorted([*current, "memories.jsonl"])
    for name, namespace in current.items():
        assert (out / name).read_text(encoding="utf-8").startswith(f"# {namespace}\n\n")
    for name, content in unrelated.items():
        assert (out / name).read_text(encoding="utf-8") == content


def test_export_cleans_a_legacy_filename_collision_and_preserves_symlinks(store, tmp_path):
    store.store(rec(namespace="gitea/octo__labs/tools"), "desk")
    store.store(rec(namespace="gitea/octo/labs"), "desk")
    collision = tmp_path / "gitea__octo__labs__tools.md"
    content = b"# gitea/octo/labs__tools\n\n## Notes for another namespace\n"
    collision.write_bytes(content)
    target = tmp_path / "target.md"
    target.write_bytes(b"# gitea/octo/labs\n")
    link = tmp_path / "gitea__octo__labs.md"
    link.symlink_to(target)

    assert store.export(str(tmp_path))["namespaces"] == 2
    assert not collision.exists()
    assert link.is_symlink() and target.read_bytes() == b"# gitea/octo/labs\n"


def test_export_retires_legacy_markdown_without_live_records(store, tmp_path):
    row = store.store(rec(), "desk")
    long_owner = "a" * ns.MAX_NAMESPACE
    store.rename_namespaces("gitea/example/", f"gitea/{long_owner}/")
    renamed = store.get(row["id"])["namespace"]
    assert len(renamed) > ns.MAX_NAMESPACE
    store.forget(row["id"], "desk")
    names = (NS, renamed, "global", "local/é__scope", "topics/topic", "projects/proj", "github/owner/repo")
    legacy = {tmp_path / (name.replace("/", "__") + ".md"): name for name in names}
    for path, name in legacy.items():
        path.write_text(f"# {name}\n\n## Archived notes\n", encoding="utf-8")

    assert store.export(str(tmp_path))["namespaces"] == 0
    assert all(not path.exists() for path in legacy)

    later = tmp_path / "local__later.md"
    later.write_text("Files created after migration are outside it.\n", encoding="utf-8")
    store.export(str(tmp_path))
    assert later.is_file()


def test_export_preserves_a_legacy_shaped_note_with_a_different_heading(store, tmp_path):
    legacy = tmp_path / "topics__retired.md"
    legacy.write_text("# topics/retired\n\n## Archived notes\n", encoding="utf-8")
    note = tmp_path / "topics__personal.md"
    content = "# topics/other\n\nPersonal notes.\n"
    note.write_text(content, encoding="utf-8")

    assert store.export(str(tmp_path))["namespaces"] == 0
    assert not legacy.exists()
    assert note.read_text(encoding="utf-8") == content


def test_export_prunes_the_manifest_when_a_namespace_disappears(store, tmp_path):
    row = store.store(rec(), "desk")
    store.export(str(tmp_path))
    markdown = tmp_path / markdown_name(NS)
    assert markdown.is_file()

    store.forget(row["id"], "desk")
    assert store.export(str(tmp_path))["namespaces"] == 0
    assert not markdown.exists()
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == {"files": ["memories.jsonl"]}


def test_export_preserves_unrelated_files(store, tmp_path):
    store.store(rec(), "desk")
    notes = tmp_path / "notes.md"
    notes.write_bytes(b"Unrelated notes\n")
    unlisted = tmp_path / markdown_name("local/unlisted")
    unlisted.write_bytes(b"Unlisted Markdown\n")
    markdown = tmp_path / markdown_name(NS)
    markdown.symlink_to(notes)

    store.export(str(tmp_path))
    store.export(str(tmp_path))
    assert notes.read_bytes() == b"Unrelated notes\n"
    assert unlisted.read_bytes() == b"Unlisted Markdown\n"
    assert markdown.read_text(encoding="utf-8").startswith(f"# {NS}\n")


def test_export_rejects_manifest_paths_outside_the_export_names(store, tmp_path):
    out = tmp_path / "exports"
    out.mkdir()
    notes = tmp_path / "notes.md"
    notes.write_bytes(b"Unrelated notes\n")
    (out / "manifest.json").write_text(json.dumps({"files": ["../notes.md"]}), encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid export manifest"):
        store.export(str(out))
    assert notes.read_bytes() == b"Unrelated notes\n"


@pytest.mark.parametrize("previous_export", [False, True])
def test_export_recovers_after_interruption_before_manifest_commit(store, tmp_path, monkeypatch, previous_export):
    out = tmp_path / "exports"
    if previous_export:
        store.export(str(out))
    row = store.store(rec(), "desk")
    markdown = out / markdown_name(NS)
    manifest = out / "manifest.json"
    replace = Path.replace

    def interrupt_manifest(source, target):
        if target == manifest and markdown.is_file():
            raise RuntimeError("interrupted after writing Markdown")
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt_manifest)
        with pytest.raises(RuntimeError, match="interrupted after writing Markdown"):
            store.export(str(out))
    assert markdown.is_file()
    if previous_export:
        assert json.loads(manifest.read_text(encoding="utf-8")) == {"files": ["memories.jsonl"]}
    else:
        assert not manifest.exists()

    store.db.close()
    reopened = Store(str(tmp_path / "m.sqlite"))
    reopened.forget(row["id"], "desk")
    assert reopened.export(str(out))["namespaces"] == 0
    assert {path.name for path in out.iterdir()} == {"manifest.json", "memories.jsonl"}
    assert json.loads(manifest.read_text(encoding="utf-8")) == {"files": ["memories.jsonl"]}


def test_namespace_normalisation_accepts_ours_and_refuses_others():
    args = ("heidrickla", "example", ("forge.example", "192.0.2.20"))
    assert ns.normalize_remote("git@github.com:heidrickla/homelab.git", *args) == "github/heidrickla/homelab"
    assert ns.normalize_remote("https://user:pw@github.com/heidrickla/homelab.git?x=1#f", *args) == "github/heidrickla/homelab"
    assert ns.normalize_remote("ssh://forge.example/example/ha-loops.git", *args) == "gitea/example/ha-loops"
    assert ns.normalize_remote("ssh://git@192.0.2.20:2222/example/ai-research.git", *args) == "gitea/example/ai-research"
    assert ns.normalize_remote("git@github.com:someoneelse/homelab.git", *args) is None
    assert ns.normalize_remote("https://github.com/heidrickla/a/b.git", *args) is None
    assert ns.normalize_remote("not a remote", *args) is None
    assert ns.scopes_for(NS, {"homelab": [NS]}, ["networking"]) == [NS, "projects/homelab", "topics/networking", "global"]


def test_an_owner_rename_moves_every_namespace_under_it_once(store):
    old, new = "gitea/example/", "gitea/heidrickla/"
    a = store.store(rec(repository="gitea/example/ha-management"), "desk")
    b = store.store(rec(namespace="gitea/example/ha-loops", title="Nightly checks", content="The loops add-on runs the nightly checks."), "desk")
    gh = store.store(rec(namespace="github/heidrickla/ha-glkvm", title="GitHub copy", content="A GitHub namespace is not the forge."), "desk")
    store.note_query(NS, "desk", "search", "nightly checks", 1, 0.5)
    store.enqueue("enrich", NS, {"id": a["id"]})
    store.add_question(NS, "Which host runs the HA VM?", "desk")
    store.add_question("gitea/heidrickla/ha-management", "Which host runs the HA VM?", "desk")
    store.add_question("gitea/example/ha-loops", "When do the loops run?", "desk")

    moved = store.rename_namespaces(old, new, "desk")
    assert moved == {
        "memories.namespace": 2,
        "memories.repository": 1,
        "jobs.namespace": 1,
        "queries.namespace": 1,
        "questions.namespace": 1,
        "questions.duplicates_dropped": 1,
    }
    assert store.get(a["id"])["namespace"] == "gitea/heidrickla/ha-management"
    assert store.get(a["id"])["repository"] == "gitea/heidrickla/ha-management"
    assert store.get(b["id"])["namespace"] == "gitea/heidrickla/ha-loops"
    assert store.get(gh["id"])["namespace"] == "github/heidrickla/ha-glkvm"
    assert [h["id"] for h in store.search("nightly", ["gitea/heidrickla/ha-loops"])] == [b["id"]]
    assert store.search("nightly", ["gitea/example/ha-loops"]) == []
    for table in ("memories", "jobs", "queries", "questions"):
        assert store.db.execute(f"select count(*) from {table} where namespace like 'gitea/example/%'").fetchone()[0] == 0, table
    assert store.db.execute("select count(*) from questions").fetchone()[0] == 2
    audit = store.db.execute("select detail from audit where action='rename-namespaces'").fetchall()
    assert len(audit) == 1 and json.loads(audit[0][0])["from"] == old

    assert not any(store.rename_namespaces(old, new, "desk").values())
    assert store.db.execute("select count(*) from audit where action='rename-namespaces'").fetchone()[0] == 1
    for bad in (("gitea/example", new), ("gitea/", new), (old, old), ("local/x/", new)):
        with pytest.raises(ValueError):
            store.rename_namespaces(*bad)


def test_the_add_on_applies_namespace_renames_from_its_options(tmp_path):
    first = srv.App(OPTIONS, str(tmp_path))
    rid = first.store.store(rec(), "desk")["id"]
    first.store.db.close()
    renamed = srv.App({**OPTIONS, "forge_owner": "heidrickla", "namespace_renames": [{"from": "gitea/example/", "to": "gitea/heidrickla/"}]}, str(tmp_path))
    assert renamed.store.get(rid)["namespace"] == "gitea/heidrickla/ha-management"


def test_secret_filter_refuses_credentials_and_marker():
    assert filters.screen("-----BEGIN RSA PRIVATE KEY-----\nabc") == "private_key"
    assert filters.screen("token: uk1_" + "Q" * 39) in ("kuma_key", "assignment")
    assert filters.screen("password=hunter2hunter2") == "assignment"
    assert filters.screen("https://user:secretpw@host/x") == "url_credentials"
    assert filters.screen("this line is do-not-store") == "do_not_store_marker"
    assert filters.screen("x" * 30000) == "too_large"
    assert filters.screen("The forge admin credential lives in OpenBao project rack as FORGE_ADMIN_PASSWORD.") is None
    assert "[redacted:openai_key]" in filters.redact("key sk-abcdefghijklmnopqrstuvwxyz0123")


def test_purge_reads_the_clock_once(store, monkeypatch):
    """The cutoff and the tombstone stamp come from one reading, so a purge cannot stamp a time that its own cutoff disagrees with."""
    import datetime as real
    import types

    import store as store_module

    readings = iter(real.datetime(2026, 12, 6, 12, minute, tzinfo=real.UTC) for minute in range(0, 59))

    class Clock(real.datetime):
        @classmethod
        def now(cls, tz=None):
            return next(readings)

    store.db.execute("insert into receipts(op_id, at, client, operation, digest, result) values ('op-clock-000001', '2000-01-01T00:00:00+00:00', 'desk', 'close', 'd', '{\"x\": 1}')")
    monkeypatch.setattr(store_module, "dt", types.SimpleNamespace(datetime=Clock, UTC=real.UTC, timedelta=real.timedelta))
    store.purge(30)
    stamp = store.db.execute("select expired_at from receipts where op_id='op-clock-000001'").fetchone()[0]
    assert stamp == "2026-12-06T12:00:00+00:00", "the stamp is the same reading the cutoff came from"


def test_store_search_supersede_forget_and_purge(store):
    a = store.store(rec(), "desk")
    b = store.store(rec(type="failure-and-fix", title="Heredocs are blocked", content="Bash heredocs fail on this estate; write files with Write or Edit."), "desk")
    assert store.fts is True
    hits = store.search("heredocs blocked", [NS, "global"])
    assert hits and hits[0]["id"] == b["id"] and "why" in hits[0]
    assert store.search("zebra quantum", [NS]) == []
    c = store.store(rec(title="Restarts are pre-authorized, batched", content="Restart once for several pending changes.", supersedes=a["id"]), "desk")
    assert store.get(a["id"])["status"] == "superseded" and store.get(c["id"])["status"] == "active"
    assert [h["id"] for h in store.search("restarts", [NS])] == [c["id"]]
    assert store.forget(b["id"], "desk") and store.get(b["id"]) is None and store.get(b["id"], include_deleted=True)["status"] == "deleted"
    assert store.purge(30) == 0  # too recent to purge
    assert store.integrity() == "ok"
    stats = store.stats()
    assert stats["memories"] == 2 and stats["namespaces"] == 1


def test_search_matches_other_forms_of_a_word(store):
    """Stemmed: a query in one form of a word finds a record written in another."""
    a = store.store(rec(title="Reboot the gateway from the router page", content="A reboot takes two minutes."), "desk")
    b = store.store(rec(title="Nightly check of backup age", content="The loops add-on looks at the newest backup."), "desk")
    assert [h["id"] for h in store.search("rebooting", [NS])] == [a["id"]]
    assert [h["id"] for h in store.search("checks", [NS])] == [b["id"]]


def test_an_index_made_before_stemming_is_rebuilt_on_open(tmp_path):
    """A database indexed without stemming is rebuilt once when opened: every record stays findable
    and other word forms find it afterwards."""
    path = str(tmp_path / "old.sqlite")
    old = Store(path)
    r = old.store(rec(title="Reboot the gateway from the router page", content="A reboot takes two minutes."), "desk")
    old.db.executescript("""
        drop table memories_fts;
        create virtual table memories_fts using fts5(title, content, content='memories', content_rowid='rowid');
        insert into memories_fts(memories_fts) values ('rebuild');
    """)
    assert old.search("rebooting", [NS]) == [], "the plain index should not see other word forms"
    old.db.close()
    reopened = Store(path)
    assert "porter" in reopened.db.execute("select sql from sqlite_master where name='memories_fts'").fetchone()[0]
    assert [h["id"] for h in reopened.search("reboot", [NS])] == [r["id"]]
    assert [h["id"] for h in reopened.search("rebooting", [NS])] == [r["id"]]
    assert reopened.integrity() == "ok"


def test_scope_order_and_isolation(memory, store):
    store.store(rec(namespace="gitea/example/ha-loops", title="Loops runs at 03:30", content="The nightly run is at 03:30 local."), "desk")
    store.store(rec(namespace="projects/homelab", title="Shared: forge is 192.0.2.20", content="The personal forge answers on 192.0.2.20:3000."), "desk")
    store.store(rec(namespace="global", title="Dark mode by default", content="Every UI starts dark."), "desk")
    store.store(rec(namespace="gitea/example/ai-research", title="Codex is the proposer", content="Codex CLI proposes primitives."), "desk")
    out = memory.search(NS, "forge dark loops codex")
    found = {h["namespace"] for h in out["hits"]}
    assert "projects/homelab" in found and "global" in found
    assert "gitea/example/ai-research" not in found  # another repository, not linked
    assert "gitea/example/ha-loops" not in found  # a sibling repository is not in scope by default
    assert out["scopes"] == [NS, "projects/homelab", "global"]
    with pytest.raises(mcp.ToolError):
        memory.bootstrap("not/a/namespace")


def test_bootstrap_counts_candidates_instead_of_showing_them(memory, store):
    """An unreviewed candidate never appears at the start of a session as if settled; it is counted
    so it gets reviewed. An active record of the same kind still appears."""
    settled = store.store(rec(type="session-summary", title="Deployed the add-on", content="Version 0.4.2 is running."), "desk")
    pending = store.store(rec(type="session-summary", title="Fix F1 is required before proceeding", content="Stale note.", status="candidate"), "desk")
    boot = memory.bootstrap(NS)
    shown = [store.resolve(i["id"]) for i in boot["items"]]
    assert settled["id"] in shown
    assert pending["id"] not in shown
    assert boot["candidates_pending"] == 1
    assert {r["id"] for r in store.timeline(NS)} == {pending["id"], settled["id"]}, "the review list keeps candidates"


def test_the_review_list_reaches_candidates_behind_active_records(memory, store):
    """The timeline's token budget shows about nine records; status=candidate reaches a candidate that
    thirty active records would hide, and every call counts what is still pending."""
    pending = store.store(rec(title="Older candidate", content="Waiting for review.", status="candidate"), "desk")
    for n in range(30):
        store.store(rec(title=f"Settled {n}", content=f"Active record {n}."), "desk")
    review = mcp.call_tool(memory, "memory_timeline", {"namespace": NS, "status": "candidate"}, "desk", "")
    assert [i["id"] for i in review["items"]] == [pending["id"]]
    assert review["candidates_pending"] == 1
    active = memory.timeline(NS, 100, "active")
    assert pending["id"] not in {i["id"] for i in active["items"]} and active["truncated"]
    assert memory.timeline(NS)["candidates_pending"] == 1
    with pytest.raises(mcp.ToolError):
        memory.timeline(NS, 20, "deleted")
    assert "status" in dict(mcp.tool_list()[[t["name"] for t in mcp.tool_list()].index("memory_timeline")])["inputSchema"]["properties"]


def test_the_review_list_pages_past_undecided_candidates(memory, store):
    """A page holds about nine; candidates left undecided at the top must not hide the rest. Paging
    with `next` reaches every candidate once, ties in created_at included, and stops with next None."""
    made = [store.store(rec(title=f"Candidate {n}", content=f"Waiting {n}.", status="candidate"), "desk")["id"] for n in range(25)]
    with store.lock:
        store.db.execute("update memories set created_at=? where id in (" + ",".join("?" for _ in made[:12]) + ")", ("2026-10-25T06:33:10+00:00", *made[:12]))
    seen: list[str] = []
    after = None
    for _ in range(25):
        page = mcp.call_tool(memory, "memory_timeline", {"namespace": NS, "status": "candidate", "limit": 100, **({"after": after} if after else {})}, "desk", "")
        seen += [i["id"] for i in page["items"]]
        after = page["next"]
        if after is None:
            break
    assert sorted(seen) == sorted(made) and len(seen) == len(set(seen))
    assert mcp.call_tool(memory, "memory_timeline", {"namespace": NS, "status": "candidate", "limit": 100}, "desk", "")["next"] is not None
    with pytest.raises(mcp.ToolError):
        memory.timeline(NS, 20, "candidate", "not-a-record")
    first = memory.timeline(NS, 3, "candidate")
    assert not first["truncated"] and first["next"] == first["items"][-1]["id"], "a page cut by limit, not by budget, still says more remain"
    rest = [i["id"] for i in memory.timeline(NS, 100, "candidate", first["next"])["items"]]
    assert rest and not set(rest) & {i["id"] for i in first["items"]}
    store.forget(first["next"], "desk")
    assert [i["id"] for i in memory.timeline(NS, 100, "candidate", first["next"])["items"]] == rest, "a cursor forgotten after it was read still pages"


def test_anchors_are_stored_validated_and_replaced(store):
    r = store.store(rec(anchors=["entity:sensor.b", "path:D:/x/y.txt", "entity:sensor.a"]), "desk")
    assert store.get(r["id"])["anchors"] == ["entity:sensor.a", "entity:sensor.b", "path:D:/x/y.txt"]
    with pytest.raises(ValueError):
        store.store(rec(anchors=["sensor.a"]), "desk")
    before = store.stats()["memories"]
    with pytest.raises(ValueError, match="must be a list"):
        store.store(rec(anchors='["entity:sensor.a"]'), "desk")
    with pytest.raises(ValueError):
        store.store(rec(anchors=["nope"]), "desk")
    assert store.stats()["memories"] == before, "a refused store writes nothing"
    store.report_anchor(r["id"], "entity:sensor.a", "missing", "sweep")
    store.update(r["id"], {"anchors": ["entity:sensor.a", "host:10.0.0.1"]}, "desk", store.get(r["id"])["revision"])
    assert store.get(r["id"])["anchors"] == ["entity:sensor.a", "host:10.0.0.1"]
    kept = [a for a in store.anchors("entity") if a["record_id"] == r["id"]]
    assert kept == [dict(kept[0], anchor="entity:sensor.a", last_state="missing")], "an anchor that stays keeps its state"


def test_anchor_reports_file_evidence_only_on_transitions(store):
    r = store.store(rec(anchors=["entity:sensor.gone"]), "desk")
    assert store.report_anchor(r["id"], "entity:sensor.gone", "missing", "sweep")["filed"] == "contradicts"
    assert store.get(r["id"])["refutation_count"] == 1
    assert store.report_anchor(r["id"], "entity:sensor.gone", "missing", "sweep")["filed"] == ""
    assert store.get(r["id"])["refutation_count"] == 1, "a repeated sweep does not pile contradictions"
    assert store.report_anchor(r["id"], "entity:sensor.gone", "ok", "sweep")["filed"] == "corroborates"
    assert store.report_anchor(r["id"], "entity:sensor.gone", "ok", "sweep")["filed"] == ""
    assert sorted(e["stance"] for e in store.evidence(r["id"])) == ["contradicts", "corroborates"], "the trail keeps both transitions"
    assert (store.get(r["id"])["proof_count"], store.get(r["id"])["refutation_count"]) == (0, 0), "a resolved anchor is no witness"
    fresh = store.store(rec(anchors=["entity:sensor.new"]), "desk")
    assert store.report_anchor(fresh["id"], "entity:sensor.new", "ok", "sweep")["filed"] == "", "a first ok files nothing"


def test_anchor_sweep_checks_entities_and_trusts_no_failed_read(memory, store):
    here = store.store(rec(title="Here", anchors=["entity:sensor.here"]), "desk")
    gone = store.store(rec(title="Gone", anchors=["entity:sensor.gone"]), "desk")
    assert memory.anchor_sweep("sweep")["could_not_check"] == "no Home Assistant connection"
    memory.entity_ids = lambda: {"sensor.here", "light.x"}
    first = memory.anchor_sweep("sweep")
    assert (first["checked"], first["missing"], first["filed"]) == (2, 1, 1)
    assert store.get(gone["id"])["refutation_count"] == 1 and store.get(here["id"])["refutation_count"] == 0
    assert memory.anchor_sweep("sweep")["filed"] == 0

    def broken() -> set[str]:
        raise OSError("down")

    memory.entity_ids = broken
    assert memory.anchor_sweep("sweep") == {"checked": 0, "missing": 0, "filed": 0, "unavailable": 2, "could_not_check": "OSError"}
    assert store.get(here["id"])["refutation_count"] == 0, "an unreadable source is not evidence"


def test_anchor_tools_and_forgotten_records(memory, store):
    r = store.store(rec(anchors=["path:D:/a.txt"]), "desk")
    listed = mcp.call_tool(memory, "memory_anchors", {"kind": "path"}, "desk", "")
    assert [a["anchor"] for a in listed["anchors"]] == ["path:D:/a.txt"]
    out = mcp.call_tool(memory, "memory_anchor_report", {"id": r["id"], "anchor": "path:D:/a.txt", "state": "missing"}, "desk", "")
    assert out["filed"] == "contradicts"
    got = memory.get([r["id"]])["records"][0]
    assert got["anchors"] == ["path:D:/a.txt"] and got["refutation_count"] == 1, "memory_get shows anchors and evidence"
    assert "anchors" in dict(mcp.tool_list()[[t["name"] for t in mcp.tool_list()].index("memory_store")])["inputSchema"]["properties"]
    assert mcp.TOOL_SCOPE["memory_anchor_report"] == "write" and mcp.TOOL_SCOPE["memory_anchors"] == "read"
    store.forget(r["id"], "desk")
    assert mcp.call_tool(memory, "memory_anchors", {"kind": "path"}, "desk", "")["anchors"] == []


def test_a_hub_reaches_other_repositories_below_its_own_scopes(store):
    """A hub's sessions work on other repositories, whose records are filed there. Search and the
    task match reach them below every scope of the hub; bootstrap and a plain namespace do not."""
    hub, plain = mcp.Memory(store, {**OPTIONS, "hubs": [NS]}), mcp.Memory(store, OPTIONS)
    same = {"title": "Rebuild the installer after a change", "content": "The installer is rebuilt after every change; an earlier copy is out of date."}
    own = store.store(rec(**same), "desk")
    shared = store.store(rec(namespace="global", **same), "desk")
    sibling = store.store(rec(namespace="gitea/example/web-access", **same), "desk")
    store.store(rec(namespace="topics/windows", **same), "desk")
    found = hub.search(NS, "installer rebuilt")
    assert [h["id"] for h in found["hits"]] == [own["id"], shared["id"], sibling["id"]]
    assert found["reach"] == ["gitea/example/web-access"], "only repository namespaces are reached"
    assert found["hits"][2]["why"].startswith("reach gitea/example/web-access")
    assert [h["id"] for h in plain.search(NS, "installer rebuilt")["hits"]] == [own["id"], shared["id"]]
    assert sibling["id"] in [r["id"] for r in hub.project_context(NS, "installer rebuilt")["records"]]
    assert sibling["id"] not in [r["id"] for r in plain.project_context(NS, "installer rebuilt")["records"]]
    assert sibling["id"] not in [store.resolve(i["id"]) for i in hub.bootstrap(NS)["items"]]
    assert [h["id"] for h in hub.search("gitea/example/web-access", "installer rebuilt")["hits"]] == [sibling["id"], shared["id"]], "a namespace not in hubs keeps its scopes"


def test_budgets_are_enforced_and_reported(memory, store):
    for i in range(60):
        store.store(rec(title=f"Fact {i} about the kiosk" + " and its display" * 6, content="The office kiosk " * 40 + f"number {i}."), "desk")
    boot = memory.bootstrap(NS)
    assert boot["approx_tokens"] <= 500 and boot["truncated"] is True
    ctx = memory.project_context(NS, "kiosk", budget=1500)
    assert ctx["approx_tokens"] <= 1500 and ctx["truncated"] is True and ctx["records"]
    assert all("why" in r for r in ctx["records"])
    big = memory.project_context(NS, "kiosk", budget=99999)
    assert big["budget"] == 8000  # the hard limit wins
    got = memory.get([r["id"] for r in ctx["records"]][:3])
    assert len(got["records"]) == 3 and got["missing"] == []


@pytest.fixture
def http(tmp_path):
    app = srv.App(OPTIONS, str(tmp_path))
    server = srv.serve(app, 0, host="127.0.0.1")
    yield f"http://127.0.0.1:{server.server_address[1]}", app
    server.shutdown()


def call(base: str, path: str, body=None, headers=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method or ("POST" if data is not None else "GET"), headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, _decode(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, _decode(err.read())


def _decode(raw: bytes):
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw.decode("utf-8", "replace")


def rpc(base, method, params=None, mid=1, headers=None):
    return call(base, "/mcp", {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, headers)


INIT = {"capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}


@pytest.mark.parametrize("asked", ["2026-07-28", "1900-01-01", "2024-11-05", None])
def test_initialize_answers_the_newest_supported_version_for_one_it_does_not_implement(http, asked):
    base, _ = http
    s, init = rpc(base, "initialize", {**INIT, "protocolVersion": asked})
    assert s == 200 and init["result"]["protocolVersion"] == mcp.PROTOCOLS[0]


@pytest.mark.parametrize("asked", mcp.PROTOCOLS)
def test_initialize_echoes_a_supported_version(http, asked):
    base, _ = http
    s, init = rpc(base, "initialize", {**INIT, "protocolVersion": asked})
    assert s == 200 and init["result"]["protocolVersion"] == asked


def test_a_request_naming_an_unimplemented_version_in_its_header_is_refused_as_legacy(http):
    """A dual-era client's first modern request must fail with no modern error, so it falls back."""
    base, _ = http
    s, body = rpc(base, "tools/list", headers={"MCP-Protocol-Version": "2026-07-28"})
    assert s == 400 and body["supported"] == list(mcp.PROTOCOLS) and body["requested"] == "2026-07-28"
    assert "jsonrpc" not in body  # not an UnsupportedProtocolVersionError (-32022), which marks a modern server
    s, init = rpc(base, "initialize", {**INIT, "protocolVersion": "2026-07-28"}, headers={"MCP-Protocol-Version": "2026-07-28"})
    assert s == 200 and init["result"]["protocolVersion"] == mcp.PROTOCOLS[0]


@pytest.mark.parametrize("asked", ["2026-07-28", "1900-01-01", *mcp.PROTOCOLS])
def test_every_negotiated_version_passes_the_header_gate(http, asked):
    base, _ = http
    _, init = rpc(base, "initialize", {**INIT, "protocolVersion": asked})
    agreed = init["result"]["protocolVersion"]
    s, tools = rpc(base, "tools/list", headers={"MCP-Protocol-Version": agreed})
    assert s == 200 and tools["result"]["tools"]


def test_mcp_over_http_end_to_end(http):
    base, app = http
    desk = {"Authorization": "Bearer desk-t0ken-for-tests-0123456789"}  # writes need a token
    s, init = rpc(base, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    assert s == 200 and init["result"]["serverInfo"]["name"] == "agent-memory"
    s, _ = call(base, "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert s == 202
    s, tools = rpc(base, "tools/list")
    names = {t["name"] for t in tools["result"]["tools"]}
    assert {
        "memory_bootstrap",
        "memory_search",
        "memory_get",
        "memory_store",
        "memory_project_context",
        "memory_session_close",
        "memory_forget",
        "memory_export",
        "memory_namespace",
        "memory_timeline",
        "memory_update",
    } <= names
    s, stored = rpc(base, "tools/call", {"name": "memory_store", "arguments": rec()}, headers=desk)
    doc = json.loads(stored["result"]["content"][0]["text"])
    assert stored["result"]["isError"] is False and doc["stored"]["type"] == "constraint"
    s, found = rpc(base, "tools/call", {"name": "memory_search", "arguments": {"namespace": NS, "query": "restarts permission"}})
    hits = json.loads(found["result"]["content"][0]["text"])["hits"]
    assert hits and hits[0]["id"] == doc["stored"]["id"]
    s, refused = rpc(base, "tools/call", {"name": "memory_store", "arguments": rec(content="the token is uk1_" + "Q" * 39)}, headers=desk)
    assert refused["result"]["isError"] is True and "not stored" in refused["result"]["content"][0]["text"]
    assert any(a["action"] == "rejected" for a in app.audit_tail())
    s, closed = rpc(
        base,
        "tools/call",
        {"name": "memory_session_close", "arguments": {"namespace": NS, "summary": "Built the loops add-on.", "agent": "claude-code", "session": "s1", "notes": "details", "enrich": True}},
        headers=desk,
    )
    assert json.loads(closed["result"]["content"][0]["text"])["enrichment"] == "off"  # no ollama_url configured
    s, unknown = rpc(base, "nothing/here")
    assert unknown["error"]["code"] == -32601
    s, health = call(base, "/health")
    assert s == 200 and health["records"] == 2 and health["fts5"] is True
    assert health["ready"] is True and health["schema"] == SCHEMA_VERSION, "the route carries readiness and the schema version"
    s, exported = rpc(base, "tools/call", {"name": "memory_export", "arguments": {}}, headers=desk)
    out = json.loads(exported["result"]["content"][0]["text"])
    assert out["records"] == 2 and (Path(out["dir"]) / "memories.jsonl").exists()


def test_auth_by_token_hash_and_scopes(http):
    base, app = http
    bad = {"Authorization": "Bearer wrong-token-value-0000000000"}
    s, _ = rpc(base, "tools/list", headers=bad)
    assert s == 401 and app.denied == 1
    good = {"Authorization": "Bearer t0ken-for-tests-0123456789"}
    s, _ = rpc(base, "tools/list", headers=good)
    assert s == 200
    s, denied = rpc(base, "tools/call", {"name": "memory_store", "arguments": rec()}, headers=good)
    assert denied["result"]["isError"] is True and "lacks the 'write' scope" in denied["result"]["content"][0]["text"]
    s, ok = rpc(base, "tools/call", {"name": "memory_bootstrap", "arguments": {"namespace": NS}}, headers=good)
    assert ok["result"]["isError"] is False
    s, rest = call(base, f"/api/bootstrap?namespace={NS}", headers=good)
    assert s == 200 and rest["namespace"] == NS
    s, _ = call(base, "/api/store", rec(), headers=good)
    assert s == 403
    s, _ = call(base, "/")
    assert s == 404  # the page is for ingress only


def test_restart_preserves_writes(tmp_path):
    app = srv.App(OPTIONS, str(tmp_path))
    app.memory.store_record(rec(), "desk")
    del app
    again = srv.App(OPTIONS, str(tmp_path))
    assert again.store.stats()["memories"] == 1 and again.memory.search(NS, "restarts")["hits"]


# ------------------------------------------------------------------ 0.18.0: short ids, usage, context order, sweep state


def test_bootstrap_lists_titles_under_short_ids_that_memory_get_takes(memory, store):
    ids = [store.store(rec(title=f"Constraint {i}: the office kiosk reloads its dashboard nightly"), "desk")["id"] for i in range(15)]
    boot = memory.bootstrap(NS)
    assert all(set(i) == {"id", "revision", "type", "title"} and len(i["id"]) == 8 and i["revision"] == 1 for i in boot["items"]), "titles with IDs and revisions fit without snippets"
    assert len(boot["items"]) == 12, "every constraint the bootstrap reads fits as a title"
    got = memory.get([i["id"] for i in boot["items"][:3]])
    assert [r["id"] for r in got["records"]] == [store.resolve(i["id"]) for i in boot["items"][:3]] and got["missing"] == []
    assert set(r["id"] for r in got["records"]) <= set(ids)


def test_a_short_id_grows_until_no_other_live_record_shares_it(memory, store):
    a = store.store(rec(id="aaaaaaaa-0000-4000-8000-000000000001"), "desk")["id"]
    b = store.store(rec(id="aaaaaaaa-0000-4000-8000-000000000002", title="Another"), "desk")["id"]
    c = store.store(rec(id="bbbbbbbb-1111-4000-8000-000000000001", title="Third"), "desk")["id"]
    assert store.short_id(c) == "bbbbbbbb"
    assert store.short_id(a) == a and store.short_id(b) == b, "the ids differ only in their last character"
    with pytest.raises(BadRef, match=f"{a}.*{b}"):
        store.resolve("aaaaaaaa")
    assert store.resolve("bbbbbbbb") == c and store.resolve(c) == c
    with pytest.raises(BadRef, match="at least 8"):
        store.resolve("bbbbbbb")
    assert store.resolve("bbbbbbbb%") is None and store.resolve("bbbb_bbb") is None, "no pattern characters"
    store.forget(b, "desk")
    assert store.resolve("aaaaaaaa") == a and store.short_id(a) == "aaaaaaaa", "a forgotten record no longer competes"
    got = memory.get(["aaaaaaaa", "cccccccc", c])
    assert [r["id"] for r in got["records"]] == [a, c] and got["missing"] == ["cccccccc"]


def test_returns_and_fetches_are_counted_and_bootstrap_is_not(memory, store):
    rid = store.store(rec(), "desk")["id"]
    memory.bootstrap(NS)
    assert store.usage(rid)["returned"] == 0
    memory.search(NS, "restarts")
    memory.project_context(NS, "restarts")
    u = store.usage(rid)
    assert u["returned"] == 2 and u["fetched"] == 0 and u["last_returned_at"]
    memory.get([rid, rid[:8]])
    assert store.usage(rid)["fetched"] == 1, "one read of one record counts once"
    memory.timeline(NS)
    assert store.usage(rid)["returned"] == 2, "the review list is not a return"


def test_usage_rows_leave_with_their_records(store):
    gone = store.store(rec(), "desk")["id"]
    kept = store.store(rec(title="Kept"), "desk")["id"]
    store.note_use([gone, kept], "returned")
    store.forget(gone, "desk", hard=True)
    assert {r["record_id"] for r in store.db.execute("select record_id from usage").fetchall()} == {kept}, "a hard forget drops its row at once"
    soft = store.store(rec(title="Soft"), "desk")["id"]
    store.note_use([soft], "fetched")
    store.forget(soft, "desk")
    store.db.execute("update memories set deleted_at='2000-01-01T00:00:00+00:00' where id=?", (soft,))
    store.purge(30)
    assert [r["record_id"] for r in store.db.execute("select record_id from usage").fetchall()] == [kept]


def test_unused_waits_for_a_full_window_then_lists_what_nothing_returned(memory, store):
    old = "2026-01-01T00:00:00+00:00"
    quiet = store.store(rec(title="Quiet"), "desk")["id"]
    asked = store.store(rec(title="Asked about restarts"), "desk")["id"]
    fresh = store.store(rec(title="Fresh"), "desk")["id"]
    for rid in (quiet, asked):
        store.db.execute("update memories set created_at=? where id=?", (old, rid))
    first = store.unused()
    assert first["complete"] is False and first["counting_since"], "counting began with this database"
    store.db.execute("update audit set at=? where action='usage-start'", (old,))
    store.note_use([asked], "returned")
    out = store.unused()
    assert out["complete"] is True and out["count"] == 1 and [r["id"] for r in out["records"]] == [quiet]
    assert fresh not in [r["id"] for r in out["records"]], "a record younger than the window is not unused"
    store.db.execute("update usage set last_returned_at=? where record_id=?", (old, asked))
    assert {r["id"] for r in store.unused()["records"]} == {quiet, asked}, "a return older than the window does not count"


def test_project_context_puts_task_matches_before_the_standing_constraints(memory, store):
    store.store(rec(title="Restarts are pre-authorized", content="Restarts never need permission. " * 30), "desk")
    match = store.store(rec(type="repository-fact", title="Kiosk dashboard", content="The kiosk dashboard reloads nightly."), "desk")["id"]
    ctx = memory.project_context(NS, "kiosk dashboard", budget=120)
    assert [r["id"] for r in ctx["records"]] == [match] and ctx["truncated"], "a tight budget keeps the task match"
    assert ctx["records"][0]["why"] == "matches the task"


def test_the_last_anchor_sweep_survives_a_restart(store):
    first = mcp.Memory(store, OPTIONS)
    result = first.anchor_sweep("sweep")
    later = mcp.Memory(store, OPTIONS).sweep_state()
    assert {k: v for k, v in later.items() if k != "at"} == result and later["at"][:15] == first.last_sweep["at"][:15]
    assert mcp.Memory(Store(store.path), OPTIONS).sweep_state()["at"], "a new process reads it back"
    assert mcp.Memory(Store(store.path + "-empty"), OPTIONS).sweep_state() == {"at": None}


# ------------------------------------------------------------------ every id tool takes the short ids memory_get takes


def _two_with_shared_prefix(store):
    a = store.store(rec(id="aaaaaaaa-0000-4000-8000-000000000001"), "desk")["id"]
    b = store.store(rec(id="aaaaaaaa-0000-4000-8000-000000000002", title="Another"), "desk")["id"]
    c = store.store(rec(id="bbbbbbbb-1111-4000-8000-000000000001", title="Third"), "desk")["id"]
    return a, b, c


def test_forget_takes_a_unique_eight_character_prefix(memory, store):
    _, _, c = _two_with_shared_prefix(store)
    assert memory.forget("bbbbbbbb", "desk")["forgotten"] == c
    assert store.get(c) is None and store.get(c, include_deleted=True)["status"] == "deleted"


def test_forget_refuses_an_ambiguous_prefix_and_names_the_ids(memory, store):
    a, b, _ = _two_with_shared_prefix(store)
    with pytest.raises(mcp.ToolError) as err:
        memory.forget("aaaaaaaa", "desk")
    assert a in str(err.value) and b in str(err.value)
    assert store.get(a) and store.get(b), "nothing changed"


def test_forget_refuses_a_seven_character_prefix(memory, store):
    _, _, c = _two_with_shared_prefix(store)
    with pytest.raises(mcp.ToolError, match="at least 8"):
        memory.forget("bbbbbbb", "desk")
    assert store.get(c)


def test_forget_of_an_unknown_id_says_no_record(memory, store):
    with pytest.raises(mcp.ToolError, match="no record cccccccc"):
        memory.forget("cccccccc", "desk")


def test_update_corroborate_and_anchor_report_take_a_prefix(memory, store):
    _, _, c = _two_with_shared_prefix(store)
    rev = store.get(c)["revision"]
    assert memory.update("bbbbbbbb", {"title": "Renamed"}, "desk", rev)["updated"]["id"] == c
    assert memory.corroborate("bbbbbbbb", "seen again", "corroborates", "desk", "", "")["corroborates"]["id"] == c
    with pytest.raises(mcp.ToolError, match="at least 8"):
        memory.update("bbbbbbb", {"title": "X"}, "desk", rev)
    with pytest.raises(mcp.ToolError):
        memory.corroborate("aaaaaaaa", "q", "corroborates", "desk", "", "")
    store.update(c, {"anchors": ["path:README.md"]}, "desk", store.get(c)["revision"])
    got = mcp.call_tool(memory, "memory_anchor_report", {"id": "bbbbbbbb", "anchor": "path:README.md", "state": "ok"}, "desk", "", False, lambda d: 0)
    assert got["record_id"] == c
