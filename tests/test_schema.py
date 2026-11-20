"""The schema is built by one writer transaction and judged ready against what this code builds.

Each invariant is tested as a class rather than as the cases that found it:
- a database is never written by code older than its stamp, and a build is all or nothing: any failure of
  a build step, but a SQLite without FTS5, ends it with the file as it was;
- each item `statements` yields is exactly one complete statement, whatever the layout of the script;
- ready means the database's schema equals what this code builds, every definition and not a projection of
  it, found by comparison; and no schema an earlier version built is reported not ready;
- `/health` computes `ready` and `schema` from the database alone and answers JSON whatever the document
  holds."""

from __future__ import annotations

import ast
import contextlib
import inspect
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import mcp
import server as srv
import store as st

EVIDENCE_ROW = ("e1", "r1", "2026-01-01T00:00:00+00:00", "anchor docs/x.md no longer resolves", "docs/x.md")


def make_old_database(directory: Path) -> Path:
    """A database as 0.21.0 left it: no stamp, none of the migrated columns, no usage table, and an
    evidence row `report_anchor` filed before evidence carried its anchor."""
    store = st.Store(str(directory / "memory.sqlite"))
    store.db.execute("insert into evidence(id, record_id, at, quote, anchor) values (?,?,?,?,?)", EVIDENCE_ROW)
    for table, (column, _) in st.ADDED_COLUMNS.items():
        store.db.execute(f"alter table {table} drop column {column}")
    store.db.execute("drop table usage")
    store.db.execute("delete from audit where action='usage-start'")
    store.db.execute("pragma user_version=0")
    store.db.close()
    return directory / "memory.sqlite"


def state_of(path: Path) -> dict:
    """Everything a build can change, read straight from the file."""
    conn = sqlite3.connect(path)
    try:
        return {
            "version": conn.execute("pragma user_version").fetchone()[0],
            "objects": conn.execute("select type, name, sql from sqlite_master order by type, name").fetchall(),
            "audit": conn.execute("select action from audit order by seq").fetchall(),
            "evidence": conn.execute("select * from evidence order by id").fetchall(),
        }
    finally:
        conn.close()


def copy_of(source: Path, directory: Path) -> Path:
    directory.mkdir()
    shutil.copy(source, directory / source.name)
    return directory / source.name


# --------------------------------------------------------------------------- the writer transaction


def schema_of(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute("select type, name, sql from sqlite_master order by type, name").fetchall()


STATEMENT_CORPUS = {
    "two on one line": ("create table a(x); create table b(y);", 2),
    "a trailing comment on the last line": ("create table a(x); create table b(y); -- done", 2),
    "a trailing comment line": ("create table a(x);\n-- done\n", 1),
    "a trailing block comment": ("create table a(x); /* later; and more; */", 1),
    "a leading comment": ("-- first\ncreate table a(x);\n", 1),
    "comment between statements": ("create table a(x); -- one; two\ncreate table b(y);", 2),
    "a semicolon in a string": ("create table a(x default ';', y default 'a;b'); create table b(y);", 2),
    "a semicolon in a quoted name": ('create table "a;b"(x); create table [c;d](y); create table e(z);', 3),
    "empty statements": ("create table a(x);;; create table b(y);\n;\n", 2),
    "a trigger body": ("create table a(x); create table log(y);\ncreate trigger t after insert on a begin\n  insert into log values (new.x);\n  insert into log values (1);\nend;", 3),
    "triggers and tables on one line": (
        "create table a(x); create table log(y); create trigger t after insert on a begin insert into log values (1); insert into log values (2); end; create trigger u after delete on a begin delete from log; end; create table b(z);",
        5,
    ),
    "a trigger body with a comment holding a semicolon": (
        "create table a(x); create table log(y);\ncreate trigger t after insert on a begin -- note; here\n insert into log values (1); end; -- end",
        3,
    ),
}


@pytest.mark.parametrize("name", sorted(STATEMENT_CORPUS))
def test_every_item_statements_yields_is_one_whole_statement_with_the_effect_of_executescript(name):
    script, count = STATEMENT_CORPUS[name]
    parts = list(st.statements(script))
    assert len(parts) == count and all(sqlite3.complete_statement(p) for p in parts), parts
    whole, split = sqlite3.connect(":memory:"), sqlite3.connect(":memory:", isolation_level=None)
    whole.executescript(script)
    for part in parts:
        split.execute(part)  # one statement at a time: `execute` refuses two
    assert schema_of(whole) == schema_of(split)


def test_the_two_scripts_of_the_store_split_into_whole_statements_with_the_same_effect():
    for script in (st.SCHEMA, st.FTS):
        parts = list(st.statements(script))
        whole, split = sqlite3.connect(":memory:"), sqlite3.connect(":memory:", isolation_level=None)
        for conn in (whole, split):
            conn.executescript(st.SCHEMA)  # the full-text triggers need the table they index
        whole.executescript(script)
        for part in parts:
            split.execute(part)
        assert schema_of(whole) == schema_of(split)
    triggers = [p for p in st.statements(st.FTS) if p.startswith("create trigger")]
    assert len(triggers) == 3 and all(p.endswith("end;") and p.count(";") > 1 for p in triggers), "a trigger body is not cut at its semicolons"


@pytest.mark.parametrize("script", ["create table half(a", "create table a(x); create table half(a", "create table a(x)", "create table a(x); select 1 -- no end"])
def test_a_statement_that_does_not_end_is_refused_not_dropped(script):
    with pytest.raises(ValueError):
        list(st.statements(script))


def test_the_store_never_commits_part_way_through_a_build(tmp_path, monkeypatch):
    """`executescript` commits the open transaction first, which would end the writer lock mid-build."""
    (tmp_path / "old").mkdir()
    old = make_old_database(tmp_path / "old")

    def forbidden(self, script):
        raise AssertionError("executescript commits")

    monkeypatch.setattr(st.GuardedDB, "executescript", forbidden)
    st.Store(str(tmp_path / "fresh.sqlite")).db.close()
    store = st.Store(str(old))
    assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}


def test_a_newer_process_that_upgrades_between_this_ones_read_and_its_writes_is_never_stamped_down(tmp_path, monkeypatch):
    """The race Codex found: an old process reads the stamp, a newer one upgrades the database, then the
    old one writes its schema and stamps its own number. The newer process is made to upgrade at the
    first statement of the old one's schema; the old one must hold the write lock by then (the newer one
    waits and finds the old stamp afterwards, then upgrades) or, had the newer one finished, refuse."""
    path = tmp_path / "memory.sqlite"
    real_connect = sqlite3.connect
    newer = st.SCHEMA_VERSION + 1
    upgraded = []

    def newer_process_upgrades():
        conn = real_connect(path, isolation_level=None, timeout=0.2)
        try:
            conn.execute("begin immediate")
            conn.execute("create table if not exists future(x)")
            conn.execute(f"pragma user_version={newer}")
            conn.execute("commit")
            upgraded.append(True)
        except sqlite3.OperationalError:
            if conn.in_transaction:
                conn.execute("rollback")
        finally:
            conn.close()

    fired = []

    def trace(sql):
        if not fired and sql.lower().startswith("create table if not exists memories"):
            fired.append(True)
            newer_process_upgrades()

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(st.sqlite3, "connect", connect)
    with contextlib.suppress(st.SchemaTooNew):  # the newer process winning the race and the old one refusing is the other correct outcome
        st.Store(str(path)).db.close()
    monkeypatch.undo()
    assert fired, "the newer process had its chance"
    if not upgraded:
        newer_process_upgrades()  # it waited for the old one's commit, as a second opener does
    assert state_of(path)["version"] == newer, "the old process stamped a newer database down"
    assert any(name == "future" for _, name, _ in state_of(path)["objects"])


def test_a_database_newer_than_this_code_is_refused_with_nothing_written(tmp_path):
    path = tmp_path / "memory.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("create table future(x)")
    conn.execute(f"pragma user_version={st.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    before = path.read_bytes()
    with pytest.raises(st.SchemaTooNew):
        st.Store(str(path))
    assert path.read_bytes() == before


def test_an_error_between_an_alter_and_its_backfill_leaves_the_database_as_it_was(tmp_path, monkeypatch):
    path = make_old_database(tmp_path)
    before = state_of(path)
    assert before["version"] == 0 and "anchor" not in {r[1] for r in sqlite3.connect(path).execute("pragma table_info(evidence)")}

    def killed(self):
        raise RuntimeError("killed between the alter and the backfill")

    monkeypatch.setattr(st.Store, "_mark_anchor_evidence", killed)
    with pytest.raises(RuntimeError):
        st.Store(str(path))
    assert state_of(path) == before, "the column, the stamp and every other change were rolled back together"
    monkeypatch.undo()
    store = st.Store(str(path))
    assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}
    assert store.db.execute("select anchor from evidence where id='e1'").fetchone()[0] == "docs/x.md", "the retry backfills"


def test_an_error_at_any_step_of_a_build_leaves_the_database_as_it_was_or_fully_built(tmp_path, monkeypatch):
    """Every statement the build runs takes its turn at failing. Whatever step fails, the file is exactly
    what it was, or (a failure after the commit) the whole build including the backfill and the stamp."""
    base = tmp_path / "base"
    base.mkdir()
    make_old_database(base)
    steps = [0]
    fail_at = [0]
    real_execute, real_script = st.GuardedDB.execute, st.GuardedDB.executescript

    class Boom(Exception):
        pass

    def tick():
        steps[0] += 1
        if steps[0] == fail_at[0]:
            raise Boom

    def execute(self, sql, params=()):
        tick()
        return real_execute(self, sql, params)

    def executescript(self, script):
        tick()
        return real_script(self, script)

    monkeypatch.setattr(st.GuardedDB, "execute", execute)
    monkeypatch.setattr(st.GuardedDB, "executescript", executescript)
    counted = copy_of(base / "memory.sqlite", tmp_path / "count")
    st.Store(str(counted)).db.close()
    total = steps[0]
    assert total > 15, "the build is many statements; each is a place to fail"
    before = state_of(base / "memory.sqlite")
    for k in range(1, total + 1):
        trial = copy_of(base / "memory.sqlite", tmp_path / f"trial{k}")
        steps[0], fail_at[0] = 0, k
        with pytest.raises(Boom):
            st.Store(str(trial))
        after = state_of(trial)
        if after != before:
            assert after["version"] == st.SCHEMA_VERSION, f"failing at step {k} left a half-built database"
            assert [row[-1] for row in after["evidence"]] == ["docs/x.md"], "the backfill came with the column"
            assert {n for t, n, _ in after["objects"] if t == "table"} >= {"usage", "receipts"}


# --------------------------------------------------------------------------- the build fails whole

FTS_COLUMNS = "title, content, content='memories', content_rowid='rowid'"


def stale_fts_database(directory: Path) -> Path:
    """The old database with its full-text index made as before stemming, so a build drops and rebuilds it."""
    path = make_old_database(directory)
    conn = sqlite3.connect(path)
    conn.execute("drop table memories_fts")
    conn.execute(f"create virtual table memories_fts using fts5({FTS_COLUMNS}, tokenize='unicode61')")
    conn.commit()
    conn.close()
    return path


@pytest.mark.parametrize("kind", ["fresh index", "stale tokenizer"])
def test_an_error_that_is_not_a_missing_fts5_at_any_index_statement_rolls_the_whole_build_back(tmp_path, monkeypatch, kind):
    """The invariant: any failure of a build step rolls back the whole build. `_index` once took every
    OperationalError for "this SQLite has no FTS5" and went on to commit a stamped, half-built database; the
    one failure a build tolerates is now asked before it begins, so each statement of the index takes a turn at
    failing with a transient error, and the file must be exactly what it was."""
    (tmp_path / "base").mkdir()
    base = (stale_fts_database if kind == "stale tokenizer" else make_old_database)(tmp_path / "base")
    before = state_of(base)
    inside, seen, target = [False], [0], [0]
    real_execute, real_index = st.GuardedDB.execute, st.Store._index

    def index(self, *args):
        inside[0] = True
        try:
            return real_index(self, *args)
        finally:
            inside[0] = False

    def execute(self, sql, params=()):
        if inside[0]:
            seen[0] += 1
            if seen[0] == target[0]:
                raise sqlite3.OperationalError("disk I/O error")
        return real_execute(self, sql, params)

    monkeypatch.setattr(st.Store, "_index", index)
    monkeypatch.setattr(st.GuardedDB, "execute", execute)
    st.Store(str(copy_of(base, tmp_path / "count"))).db.close()
    total = seen[0]
    assert total >= (7 if kind == "stale tokenizer" else 5), "the index is the lookup, the table, three triggers and, when stale, a drop and a rebuild"
    for k in range(1, total + 1):
        trial = copy_of(base, tmp_path / f"trial{k}")
        seen[0], target[0] = 0, k
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            st.Store(str(trial))
        assert state_of(trial) == before, f"an error at index statement {k} left a stamped or partly built database"


def test_a_sqlite_without_fts5_builds_without_the_index_and_is_ready(monkeypatch):
    monkeypatch.setattr(st, "fts5_available", lambda: False)
    st.reference.cache_clear()
    try:
        store = st.Store(":memory:")
        assert store.fts is False and not [r for r in store.db.execute("select name from sqlite_master where name like 'memories_fts%'")]
        assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}
    finally:
        monkeypatch.undo()
        st.reference.cache_clear()


def test_the_fts5_probe_answers_only_for_a_missing_module(monkeypatch):
    assert st.fts5_available() is True
    closed = []

    class Probe:
        def __init__(self, message):
            self.message = message

        def execute(self, sql):
            raise sqlite3.OperationalError(self.message)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(st.sqlite3, "connect", lambda *a, **k: Probe("no such module: fts5"))
    assert st.fts5_available() is False
    monkeypatch.setattr(st.sqlite3, "connect", lambda *a, **k: Probe("disk I/O error"))
    with pytest.raises(sqlite3.OperationalError):
        st.fts5_available()
    assert len(closed) == 2


# --------------------------------------------------------------------------- readiness by comparison


def fresh_store() -> st.Store:
    return st.Store(":memory:")


def test_the_reference_is_what_the_code_builds():
    ref = st.reference()
    assert ("table", "receipts") in ref.objects and ("trigger", "memories_ai") in ref.objects and ("index", "memories_ns") in ref.objects
    assert ref.columns["receipts"]["expired_at"].type == "text" and ref.columns["memories"]["revision"].type == "integer"
    assert ref.columns["memories"]["created_at"].notnull == 1 and ref.columns["memories"]["confidence"].default == "0.8" and ref.columns["memories"]["id"].pk == 1
    assert ref.indexes["questions_key"].unique == 1 and [k[0] for k in ref.indexes["questions_key"].keys] == ["namespace", "norm"]
    assert ref.objects["trigger", "memories_ai"] and ref.objects["table", "memories_fts"].startswith("create virtual table") and ref.objects["table", "memories"] is None
    for table, (column, _) in st.ADDED_COLUMNS.items():
        assert column in ref.columns[table], "a column a migration adds is in the reference without being listed for readiness"


def test_a_database_with_more_than_the_reference_is_ready():
    store = fresh_store()
    store.db.execute("create table spare(x)")
    store.db.execute("alter table receipts add column spare text")
    store.db.execute("create index spare_x on spare(x)")
    store.db.execute("create trigger spare_t after insert on spare begin select 1; end")
    assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}


def test_the_same_definition_in_another_case_or_layout_is_ready():
    """Comparing text must not make a harmless rewrite a failure: keywords in another case, other whitespace and a comment."""
    store = fresh_store()
    sql = object_sql(store, "trigger", "memories_au")
    retyped = re.sub(r"\bbegin\b", "BEGIN  -- a comment", sql, flags=re.I)
    retyped = re.sub(r"\binsert into\b", "INSERT\n    INTO", retyped, flags=re.I).replace("(", " ( ")
    assert retyped != sql
    replace_object(store, "trigger", "memories_au", retyped)
    assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}


def mutate_object(store: st.Store, kind: str, name: str) -> None:
    """Damage one object in the way SQLite allows: rename a table, drop an index, trigger or view; an
    index a constraint made is lost by rebuilding its table without constraints."""
    quoted = name.replace('"', '""')
    if kind == "table":
        try:
            store.db.execute(f'alter table "{quoted}" rename to "{quoted}__gone"')
        except sqlite3.OperationalError:
            store.db.execute(f'drop table "{quoted}"')  # a full-text shadow table cannot be renamed
    elif kind == "index" and name.startswith("sqlite_autoindex_"):
        (owner,) = store.db.execute("select tbl_name from sqlite_master where name=?", (name,)).fetchone()
        store.db.execute(f'alter table "{owner}" rename to "{owner}__old"')
        store.db.execute(f'create table "{owner}" as select * from "{owner}__old"')
        store.db.execute(f'drop table "{owner}__old"')
    else:
        store.db.execute(f'drop {kind} "{quoted}"')


@pytest.mark.parametrize("error", [sqlite3.OperationalError("vtable constructor failed: memories_fts"), sqlite3.DatabaseError("database disk image is malformed")])
def test_a_table_whose_columns_cannot_be_read_is_named_whatever_error_sqlite_raises_for_it(monkeypatch, error):
    """SQLite versions differ in the error a full-text table with a missing shadow table raises (the forge's
    runner raised DatabaseError where others raise OperationalError or nothing), so the error is injected."""
    store = fresh_store()
    st.reference()  # built before the error is injected: the reference is this code's, read without it
    real = st.GuardedDB.execute

    def execute(self, sql, params=()):
        if sql.startswith('pragma table_xinfo("memories_fts")'):
            raise error
        return real(self, sql, params)

    monkeypatch.setattr(st.GuardedDB, "execute", execute)
    answer = store.readiness()
    assert answer["ready"] is False and answer["schema"] == st.SCHEMA_VERSION, answer
    assert "column memories_fts." in answer["reason"] and "did not answer" not in answer["reason"], answer


def test_every_table_index_trigger_and_view_of_the_reference_is_required():
    objects = st.reference().objects
    assert len(objects) > 25
    for kind, name in sorted(objects):
        store = fresh_store()
        assert store.readiness()["ready"] is True
        mutate_object(store, kind, name)
        answer = store.readiness()
        assert answer["ready"] is False and name in answer["reason"], (kind, name, answer)


def test_every_column_of_the_reference_is_required_and_must_keep_its_type():
    columns = st.reference().columns
    full_text = {t for t in columns if t.startswith("memories_fts")}  # SQLite will not rename a column of these
    checked = 0
    for table, have in sorted(columns.items()):
        for column, shape in have.items():
            store = fresh_store()
            try:
                store.db.execute(f'alter table "{table}" rename column "{column}" to "{column}__gone"')
            except sqlite3.OperationalError:
                assert table in full_text, f"{table}.{column} could not be damaged"
                continue
            answer = store.readiness()
            assert answer["ready"] is False and f"{table}.{column}" in answer["reason"], (table, column, answer)
            checked += 1
            if table in full_text:
                continue
            retyped = fresh_store()
            wrong = "integer" if shape.type == "text" else "text"
            defs = ", ".join(f'"{c}" {wrong if c == column else k.type}' for c, k in have.items())
            retyped.db.execute(f'alter table "{table}" rename to "{table}__old"')
            retyped.db.execute(f'create table "{table}" ({defs})')
            retyped.db.execute(f'drop table "{table}__old"')
            answer = retyped.readiness()
            assert answer["ready"] is False and f"column {table}.{column} is {wrong}" in answer["reason"], (table, column, answer)
    assert checked > 60


def test_a_dropped_column_the_old_hand_picked_list_did_not_hold_is_found():
    store = fresh_store()
    store.db.execute("alter table questions drop column answer")
    answer = store.readiness()
    assert answer["ready"] is False and "questions.answer" in answer["reason"] and answer["schema"] == st.SCHEMA_VERSION


def test_a_column_added_to_the_code_later_is_required_without_editing_readiness(tmp_path, monkeypatch):
    path = tmp_path / "memory.sqlite"
    built = st.Store(str(path))
    try:
        monkeypatch.setitem(st.ADDED_COLUMNS, "queries", ("added_later", "text"))
        st.reference.cache_clear()
        answer = built.readiness()
        assert answer["ready"] is False and "queries.added_later" in answer["reason"]
        built.db.close()
        assert st.Store(str(path)).readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}, "opening migrates it"
    finally:
        monkeypatch.undo()
        st.reference.cache_clear()


# ---- a definition changed in place. Readiness once compared (type, name) and (column, declared type), so a trigger
# recreated with another body, a column that lost NOT NULL or its default, an index on other columns under the same
# name and a changed tokenizer all read as ready, and `create ... if not exists` keeps the old object, so a build
# never saw them either. The invariant is that ready means the schema equals what this code builds; each property of
# a definition is mutated on every object of the reference that has it, the mutations generated from the reference.


def raw_schema() -> dict:
    """The schema this code builds, read with plain pragmas and not through `snapshot`, so the mutations below do
    not shrink with a regression in the thing they test: a projection that forgot NOT NULL would otherwise find
    no NOT NULL column to remove and skip."""
    conn = st.Store(":memory:").db.conn
    tables = {}
    for (name,) in conn.execute("select name from sqlite_master where type='table' and name not like 'sqlite!_%' escape '!' and name not like 'memories!_fts%' escape '!'").fetchall():
        tables[name] = {r[1]: {"type": r[2].lower(), "notnull": r[3], "default": r[4], "pk": r[5]} for r in conn.execute(f'pragma table_xinfo("{name}")')}
    indexes = {}
    for name, table in conn.execute("select name, tbl_name from sqlite_master where type='index' and sql is not null").fetchall():
        keys = [r[2] for r in conn.execute(f'pragma index_xinfo("{name}")') if r[5]]
        unique = next(r[2] for r in conn.execute(f'pragma index_list("{table}")') if r[1] == name)
        indexes[name] = {"table": table, "unique": unique, "keys": keys}
    triggers = [r[0] for r in conn.execute("select name from sqlite_master where type='trigger'")]
    return {"tables": tables, "indexes": indexes, "triggers": sorted(triggers)}


RAW = raw_schema()
TABLES = sorted(RAW["tables"])
TRIGGERS = RAW["triggers"]
CREATED_INDEXES = sorted(RAW["indexes"])
NOT_NULL = [(t, c) for t in TABLES for c, shape in RAW["tables"][t].items() if shape["notnull"]]
DEFAULTS = [(t, c) for t in TABLES for c, shape in RAW["tables"][t].items() if shape["default"] is not None]
PRIMARY_KEYS = [t for t in TABLES if any(shape["pk"] for shape in RAW["tables"][t].values())]


def object_sql(store: st.Store, kind: str, name: str) -> str:
    return store.db.execute("select sql from sqlite_master where type=? and name=?", (kind, name)).fetchone()[0]


def replace_object(store: st.Store, kind: str, name: str, sql: str) -> None:
    store.db.execute(f'drop {kind} "{name}"')
    store.db.execute(sql)


def rebuild_table(store: st.Store, table: str, edit) -> None:
    """The table made again from its own text changed by `edit`, with its indexes and triggers put back."""
    sql = object_sql(store, "table", table)
    dependents = [r[0] for r in store.db.execute("select sql from sqlite_master where tbl_name=? and type in ('index', 'trigger') and sql is not null", (table,))]
    edited = edit(sql)
    assert edited != sql, f"the edit changed nothing in {sql}"
    store.db.execute(re.sub(r"^create table\s+\S+", f'create table "{table}__new"', edited, count=1, flags=re.I))
    store.db.execute(f'drop table "{table}"')
    store.db.execute(f'alter table "{table}__new" rename to "{table}"')
    for dependent in dependents:
        store.db.execute(dependent)


def assert_not_ready_naming(store: st.Store, *names: str) -> None:
    answer = store.readiness()
    assert answer["ready"] is False and all(n in answer["reason"] for n in names), answer


@pytest.mark.parametrize("name", TRIGGERS)
def test_a_trigger_recreated_with_another_body_is_not_ready(name):
    store = fresh_store()
    sql = object_sql(store, "trigger", name)
    other = re.sub(r"\bbegin\b.*\bend\b", "begin select 1; end", sql, flags=re.I | re.S)
    assert other != sql
    replace_object(store, "trigger", name, other)
    assert_not_ready_naming(store, f"trigger {name} is defined differently")


@pytest.mark.parametrize(("table", "column"), NOT_NULL)
def test_a_column_that_lost_not_null_is_not_ready(table, column):
    store = fresh_store()
    rebuild_table(store, table, lambda sql: re.sub(rf"(\b{column}\s+\w+)\s+not null", r"\1", sql, count=1))
    assert_not_ready_naming(store, f"column {table}.{column} is")


@pytest.mark.parametrize(("table", "column"), DEFAULTS)
def test_a_column_that_lost_its_default_is_not_ready(table, column):
    store = fresh_store()
    rebuild_table(store, table, lambda sql: re.sub(rf"(\b{column}\s+\w+(?:\s+not null)?)\s+default\s+(?:'(?:[^']|'')*'|[^\s,)]+)", r"\1", sql, count=1))
    assert_not_ready_naming(store, f"column {table}.{column} is")


@pytest.mark.parametrize("table", PRIMARY_KEYS)
def test_a_table_that_lost_its_primary_key_is_not_ready(table):
    store = fresh_store()
    keyed = [c for c, shape in RAW["tables"][table].items() if shape["pk"]]

    def edit(sql):
        sql = re.sub(r",\s*primary key\s*\([^)]*\)", "", sql, flags=re.I)
        return re.sub(r"\s+primary key(\s+autoincrement)?", "", sql, flags=re.I)

    rebuild_table(store, table, edit)
    assert_not_ready_naming(store, f"column {table}.{keyed[0]} is")


@pytest.mark.parametrize("name", CREATED_INDEXES)
def test_an_index_on_other_columns_under_the_same_name_is_not_ready(name):
    store = fresh_store()
    shape = RAW["indexes"][name]
    other = next(c for c in RAW["tables"][shape["table"]] if c not in shape["keys"])
    replace_object(store, "index", name, f'create index "{name}" on "{shape["table"]}"("{other}")')
    assert_not_ready_naming(store, f"index {name} is")


@pytest.mark.parametrize("name", CREATED_INDEXES)
def test_an_index_whose_uniqueness_changed_is_not_ready(name):
    store = fresh_store()
    shape = RAW["indexes"][name]
    columns = ", ".join(f'"{k}"' for k in shape["keys"])
    replace_object(store, "index", name, f'create {"" if shape["unique"] else "unique "}index "{name}" on "{shape["table"]}"({columns})')
    assert_not_ready_naming(store, f"index {name} is")


FTS_MUTATIONS = {
    "tokenizer": lambda sql: re.sub(r"tokenize\s*=\s*'[^']*'", "tokenize='unicode61'", sql),
    "tokenizer option": lambda sql: sql.replace(" remove_diacritics 2", " remove_diacritics 1"),
    "prefix index": lambda sql: sql.rstrip(")") + ", prefix='2')",
    "columns": lambda sql: sql.replace("(title, content,", "(title,"),
    "content table": lambda sql: sql.replace("content='memories'", "content='audit'"),
}


@pytest.mark.parametrize("name", sorted(FTS_MUTATIONS))
def test_a_full_text_table_made_with_other_options_is_not_ready(name):
    store = fresh_store()
    sql = object_sql(store, "table", "memories_fts")
    other = FTS_MUTATIONS[name](sql)
    assert other != sql
    replace_object(store, "table", "memories_fts", other)
    assert_not_ready_naming(store, "table memories_fts is defined differently")


@pytest.fixture
def view_schema(monkeypatch):
    """The code builds a view, which today it does not: the reference then holds one."""
    monkeypatch.setattr(st, "SCHEMA", st.SCHEMA + "create view if not exists titles as select id, title from memories;\n")
    st.reference.cache_clear()
    yield
    monkeypatch.undo()
    st.reference.cache_clear()


def test_a_view_with_another_body_is_not_ready(view_schema):
    store = fresh_store()
    assert store.readiness()["ready"] is True and ("view", "titles") in st.reference().objects
    replace_object(store, "view", "titles", "create view titles as select id, content from memories")
    assert_not_ready_naming(store, "view titles is defined differently")


def test_the_mutations_above_found_something_to_mutate_and_cover_every_kind_of_object():
    """An empty list would skip its parametrized test without a word."""
    assert len(TRIGGERS) == 3 and len(CREATED_INDEXES) == 5 and len(NOT_NULL) > 40 and len(DEFAULTS) > 30 and len(PRIMARY_KEYS) >= 8
    assert {k for k, _ in st.reference().objects} <= {"table", "index", "trigger"}, "an object kind (a view?) the mutations above do not cover"
    assert any(i["unique"] for i in RAW["indexes"].values()) and any(not i["unique"] for i in RAW["indexes"].values())


# ---- no schema an earlier version built is reported not ready. The comparison is only safe to tighten while this holds;
# a definition changed in the code needs a migration, and these tests fail until it has one.

SCHEMAS = Path(__file__).resolve().parent / "schemas"
ROOT = Path(__file__).resolve().parent.parent


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(ROOT), *args], capture_output=True, check=False)


def revisions() -> list[str]:
    done = git("log", "--format=%h", "--", "agent_memory/store.py")
    return done.stdout.decode().split() if done.returncode == 0 else []


def build_with(rev: str, directory: Path) -> Path:
    """A database made by `agent_memory/store.py` as it was at `rev`, in a process of its own."""
    for name in ("store.py", "filters.py", "namespaces.py"):
        shown = git("show", f"{rev}:agent_memory/{name}")
        if shown.returncode == 0:
            (directory / name).write_bytes(shown.stdout)
    path = directory / "memory.sqlite"
    code = f"import sys; sys.path.insert(0, {str(directory)!r}); import store; store.Store({str(path)!r}).db.close()"
    subprocess.run([sys.executable, "-I", "-B", "-c", code], check=True, capture_output=True)
    return path


def dump_schema(path: Path) -> str:
    """The statements that make a database's tables, indexes, triggers and virtual tables, as it holds them."""
    conn = sqlite3.connect(path)
    try:
        rows = conn.execute("select sql from sqlite_master where sql is not null and name not like 'sqlite!_%' escape '!' and name not like 'memories!_fts!_%' escape '!' order by rowid").fetchall()
    finally:
        conn.close()
    return "".join(f"{sql};\n" for (sql,) in rows)


@pytest.mark.parametrize("rev", ["f8d7e66", "491d568"])
def test_the_database_the_first_and_the_0_21_0_version_built_is_ready_when_this_version_opens_it(tmp_path, rev):
    """The schema each of those versions built, stored as `tests/schemas/<rev>.sql`, run here without git."""
    path = tmp_path / "memory.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript((SCHEMAS / f"{rev}.sql").read_text(encoding="utf-8"))
    conn.close()
    store = st.Store(str(path))
    assert store.readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}
    assert store.db.execute("select count(*) from memories_fts").fetchone()[0] == 0, "the full-text index answers"


@pytest.mark.parametrize("rev", ["f8d7e66", "491d568"])
def test_the_stored_schema_is_what_that_commits_store_py_builds(tmp_path, rev):
    if rev not in revisions():
        pytest.skip(f"{rev} is not in this checkout's history")
    assert dump_schema(build_with(rev, tmp_path)) == (SCHEMAS / f"{rev}.sql").read_text(encoding="utf-8")


@pytest.mark.parametrize("rev", revisions() or [None])
def test_a_database_built_by_every_earlier_version_of_store_py_is_ready_when_this_version_opens_it(tmp_path, rev):
    if rev is None:
        pytest.skip("this checkout has no git history to build the earlier versions from")
    path = build_with(rev, tmp_path)
    assert st.Store(str(path)).readiness() == {"ready": True, "schema": st.SCHEMA_VERSION}, rev


# --------------------------------------------------------------------------- /health


def boom(*args, **kwargs):
    raise RuntimeError("not the database")


SECTIONS = {
    "stats": lambda app: setattr(app.store, "stats", boom),
    "queue": lambda app: setattr(app.store, "queue_depth", boom),
    "enrichment": lambda app: setattr(app.worker, "state", boom),
    "embeddings": lambda app: setattr(app, "indexer", SimpleNamespace(state=boom)),
    "anchor_sweep": lambda app: setattr(app.memory, "sweep_state", boom),
    "candidate_review": lambda app: setattr(app.reviewer, "state", boom),
}


@pytest.mark.parametrize("name", sorted(SECTIONS))
def test_an_optional_section_failing_does_not_make_a_healthy_database_not_ready(tmp_path, name):
    app = srv.App({}, str(tmp_path))
    SECTIONS[name](app)
    health = app.health()
    assert health["ready"] is True and health["schema"] == st.SCHEMA_VERSION and health["version"] == mcp.VERSION
    assert health["status"] == "degraded"
    assert health[("stats" if name == "queue" else name) + "_error"] == "RuntimeError"
    json.dumps(health)


def test_a_database_that_fails_gives_not_ready_and_the_rest_of_the_document(tmp_path):
    app = srv.App({}, str(tmp_path))
    app.store.db.close()
    health = app.health()
    assert health["ready"] is False and health["schema"] is None and health["status"] == "error" and health["version"] == mcp.VERSION
    assert "ProgrammingError" in health["reason"] and "stats_error" in health
    json.dumps(health)


def test_readiness_raising_anything_reads_as_not_ready(tmp_path, monkeypatch):
    app = srv.App({}, str(tmp_path))
    monkeypatch.setattr(app.store, "readiness", boom)
    health = app.health()
    assert health["ready"] is False and health["schema"] is None and health["status"] == "error"


def get_health(app: srv.App) -> dict:
    server = srv.serve(app, 0, host="127.0.0.1")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/health", timeout=10) as resp:
            assert resp.status == 200 and resp.headers["Content-Type"].startswith("application/json")
            return json.loads(resp.read())
    finally:
        server.shutdown()
        server.server_close()


def test_the_health_route_answers_json_whatever_fails(tmp_path):
    app = srv.App({}, str(tmp_path))
    app.worker.state = boom
    assert get_health(app)["ready"] is True
    app.store.db.close()
    assert get_health(app)["ready"] is False


# ---- `/health` answers JSON whatever the document holds. It was guarded expression by expression, so a client
# that is None, a counter that is not a number, a start time that is None or a stats value that does not
# serialize dropped the connection. The route now answers for the whole of it, serialization included; every
# attribute `health` reads is found in its source and broken, one at a time, in each way a value can be wrong.


def attributes_read_by_health() -> list[str]:
    """The dotted names `App.health` reads off `self`, each with every prefix: `store`, `store.stats`, ..."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(srv.App.health)))
    inner = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and id(node) not in inner:
            chain = []
            while isinstance(node, ast.Attribute):
                chain.append(node.attr)
                node = node.value
            if isinstance(node, ast.Name) and node.id == "self":
                chain.reverse()
                names |= {".".join(chain[: i + 1]) for i in range(len(chain))}
    return sorted(names)


READ = attributes_read_by_health()
WRONG = {
    "none": lambda: None,
    "an object that does not serialize": lambda: object(),
    "a string": lambda: "text",
    "a list of None": lambda: [None],
}


def test_the_attributes_health_reads_are_all_found():
    assert {
        "store.readiness",
        "store.stats",
        "store.queue_depth",
        "worker.state",
        "indexer.state",
        "memory.sweep_state",
        "reviewer.state",
        "options",
        "started",
        "requests",
        "denied",
        "auth.clients",
    } <= set(READ), READ


def break_attribute(app: srv.App, dotted: str, how: str) -> None:
    *parents, last = dotted.split(".")
    owner = app
    for name in parents:
        owner = getattr(owner, name)
    if owner is None:  # `indexer` is None without an encoder
        owner = SimpleNamespace()
        setattr(app, parents[-1], owner)
    original = getattr(owner, last, None)
    bad = WRONG[how]()
    # a method is replaced by one that returns the wrong value, or raises
    setattr(owner, last, (lambda *a, **k: bad) if callable(original) else bad)


@pytest.mark.parametrize("how", sorted(WRONG))
@pytest.mark.parametrize("dotted", READ)
def test_health_answers_json_whatever_an_attribute_it_reads_holds(tmp_path, dotted, how):
    app = srv.App({}, str(tmp_path))
    break_attribute(app, dotted, how)
    doc = get_health(app)
    assert isinstance(doc["ready"], bool) and doc["status"] in ("ok", "degraded", "error") and isinstance(doc["version"], str)


@pytest.mark.parametrize("dotted", [d for d in READ if "." in d])
def test_health_answers_json_when_a_method_it_calls_raises(tmp_path, dotted):
    app = srv.App({}, str(tmp_path))
    *parents, last = dotted.split(".")
    owner = app
    for name in parents:
        owner = getattr(owner, name)
    if owner is None:
        owner = SimpleNamespace()
        setattr(app, parents[-1], owner)
    if callable(getattr(owner, last, None)):
        setattr(owner, last, boom)
    doc = get_health(app)
    assert isinstance(doc["ready"], bool) and doc["status"] in ("ok", "degraded", "error")


def test_health_answers_json_when_the_version_constant_is_not_a_string(tmp_path, monkeypatch):
    app = srv.App({}, str(tmp_path))
    for value in (None, object()):
        monkeypatch.setattr(mcp, "VERSION", value)
        doc = get_health(app)
        assert doc["ready"] is True and "version" in doc


@pytest.mark.parametrize(
    ("dotted", "how"), [("started", "none"), ("requests", "an object that does not serialize"), ("denied", "an object that does not serialize"), ("auth.clients", "a list of None")]
)
def test_a_document_that_cannot_be_built_is_answered_with_the_short_error_document(tmp_path, dotted, how):
    app = srv.App({}, str(tmp_path))
    break_attribute(app, dotted, how)
    doc = get_health(app)
    assert doc["status"] == "error" and doc["ready"] is True and doc["schema"] == st.SCHEMA_VERSION and doc["version"] == mcp.VERSION
    assert set(doc) == {"version", "ready", "schema", "reason", "status"} and "health failed" in doc["reason"]


def test_a_stats_value_that_does_not_serialize_is_answered_with_the_short_error_document(tmp_path):
    app = srv.App({}, str(tmp_path))
    real = app.store.stats
    app.store.stats = lambda: {**real(), "db_bytes": object()}
    doc = get_health(app)
    assert doc["status"] == "error" and "health failed (TypeError)" in doc["reason"] and doc["ready"] is True


def test_the_short_error_document_says_not_ready_when_readiness_is_unavailable_too(tmp_path):
    app = srv.App({}, str(tmp_path))
    app.started = None
    app.store.readiness = boom
    doc = get_health(app)
    assert doc["ready"] is False and doc["schema"] is None and doc["status"] == "error" and "health failed" in doc["reason"]


# ---- the panel is the other route built from the health document (`panel_data` was the only other caller of
# `health()`). Both now answer through `App.guarded`, so a document that fails reaches neither as a dropped
# connection; the panel draws itself from the short error document, as "needs attention".

# What the panel reads for itself, outside the health document: the clients it lists and the store it counts.
PANEL_OWN = {"store", "auth", "auth.clients"}


def get_panel(app: srv.App, view: str = "overview") -> str:
    server = srv.serve(app, 0, host="127.0.0.1")
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/?view={view}", headers={"X-Ingress-Path": "/api/hassio_ingress/x"})
        with urllib.request.urlopen(request, timeout=10) as resp:
            assert resp.status == 200 and resp.headers["Content-Type"].startswith("text/html")
            return resp.read().decode()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("how", sorted(WRONG))
@pytest.mark.parametrize("dotted", [d for d in READ if d not in PANEL_OWN])
def test_the_panel_answers_whatever_an_attribute_the_health_document_reads_holds(tmp_path, dotted, how):
    app = srv.App({}, str(tmp_path))
    break_attribute(app, dotted, how)
    assert "Memory service" in get_panel(app)


def test_the_panel_says_it_needs_attention_when_the_health_document_fails(tmp_path):
    app = srv.App({}, str(tmp_path))
    assert "Memory service operational" in get_panel(app)
    app.started = None
    assert "Memory service needs attention" in get_panel(app)


@pytest.mark.parametrize("view", ["overview", "browse"])
def test_the_panel_answers_when_the_database_is_closed(tmp_path, monkeypatch, view):
    app = srv.App({}, str(tmp_path))
    monkeypatch.setattr(srv, "INGRESS_PEER", "127.0.0.1")
    app.store.db.close()

    health = get_health(app)
    assert health["ready"] is False and "ProgrammingError" in health["reason"]
    html = get_panel(app, view)
    assert "Memory service needs attention" in html
    assert "ProgrammingError" in html


def test_the_panel_does_not_retry_a_failed_panel_query(tmp_path, monkeypatch):
    app = srv.App({}, str(tmp_path))
    calls = 0

    def failed_counts(_since):
        nonlocal calls
        calls += 1
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(app.store, "panel_counts", failed_counts)
    assert get_health(app)["ready"] is True
    assert "OperationalError" in get_panel(app)
    assert calls == 1


def test_a_request_counter_that_is_not_a_number_does_not_take_a_request_down(tmp_path):
    app = srv.App({}, str(tmp_path))
    for value in (None, "text", object()):
        app.requests = value
        assert get_health(app)["version"] == mcp.VERSION  # a document, whatever it makes of the value
        assert app.requests is value
