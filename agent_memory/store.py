"""Canonical storage: SQLite in WAL mode, FTS5 over title and content, an append-only audit,
a durable job queue. Everything here works with Ollama absent.

Tokens are approximated as characters / 4 throughout; every packet reports its estimate.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import functools
import hashlib
import itertools
import json
import os
import re
import sqlite3
import stat
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple, TextIO

# The add-on and the tests import modules top-level; the offline eval imports `agent_memory.store`.
if __package__:
    from .filters import masked, screen, screen_fields, secret, url_credentials
    from .namespaces import NAMESPACE_RE, is_legacy_markdown_name
else:
    from filters import masked, screen, screen_fields, secret, url_credentials
    from namespaces import NAMESPACE_RE, is_legacy_markdown_name

EXTRACTION_TAG_PREFIX = "extract"
CLIENT_CANDIDATE_TAG = "client-candidate"
EXPORT_JSONL = "memories.jsonl"
EXPORT_NAME_RE = re.compile(r"namespace-[0-9a-f]{64}\.md")

TYPES = (
    "architectural-decision",
    "constraint",
    "requirement",
    "implementation-change",
    "failure-and-fix",
    "open-question",
    "next-step",
    "repository-fact",
    "operational-procedure",
    "preference",
    "session-summary",
)
TYPE_WEIGHT = {
    "constraint": 1.5,
    "architectural-decision": 1.4,
    "failure-and-fix": 1.3,
    "operational-procedure": 1.2,
    "preference": 1.1,
    "open-question": 1.0,
    "next-step": 1.0,
    "requirement": 1.0,
    "repository-fact": 0.9,
    "implementation-change": 0.8,
    "session-summary": 0.6,
}
ANCHOR_RE = re.compile(r"^(?:entity|path|host|url):\S.{0,300}$")
# Lifecycle, owned by the server. A record is created active or candidate; update moves it between those
# two; only a supersession makes it superseded and only forget makes it deleted.
STATUSES = ("active", "candidate", "superseded", "deleted")
CREATE_STATUSES = ("active", "candidate")
UPDATE_TRANSITIONS = {("candidate", "active"), ("active", "candidate")}
UPDATABLE = ("title", "content", "type", "confidence", "status", "topics", "project_scopes", "expires_at", "sensitivity", "anchors")
ANCHOR_STATES = ("ok", "missing", "unavailable")
ANCHOR_QUOTE = re.compile(r"anchor (.+) (?:no longer resolves|resolves again)")
# A record id as uuid4 writes it, or a prefix of one: what `resolve` takes in place of a full id.
SHORT_REF = re.compile(r"^[0-9a-f][0-9a-f-]{7,35}$")
ID_CHARS = re.compile(r"^[0-9a-f][0-9a-f-]{0,35}$")
SHORT_WIDTH = 8
USE_KINDS = ("returned", "fetched")
SCHEMA = """
create table if not exists memories (
  id text primary key, created_at text not null, updated_at text not null,
  namespace text not null, project_scopes text not null default '[]', topics text not null default '[]',
  type text not null, agent text not null default '', source_session text not null default '',
  repository text not null default '', commit_sha text not null default '',
  title text not null, content text not null, confidence real not null default 0.8,
  status text not null default 'active', sensitivity text not null default 'internal',
  supersedes text, expires_at text, deleted_at text, enrichment text not null default '',
  revision integer not null default 1, source_line integer
);
create table if not exists receipts (
  op_id text primary key, at text not null, client text not null, operation text not null,
  digest text not null, result text not null, expired_at text
);
create index if not exists memories_ns on memories(namespace, status);
create table if not exists audit (
  seq integer primary key autoincrement, at text not null, client text not null, action text not null,
  namespace text not null default '', record_id text not null default '', detail text not null default ''
);
create table if not exists jobs (
  id text primary key, created_at text not null, kind text not null, namespace text not null,
  payload text not null, status text not null default 'queued', attempts integer not null default 0,
  last_error text not null default '', done_at text, model text not null default ''
);
create index if not exists jobs_status on jobs(status, created_at);
create table if not exists evidence (
  id text primary key, record_id text not null, at text not null,
  stance text not null default 'corroborates', quote text not null,
  agent text not null default '', source_session text not null default '', anchor text
);
create index if not exists evidence_record on evidence(record_id, stance);
create table if not exists queries (
  id text primary key, at text not null, namespace text not null, client text not null,
  kind text not null default 'search', query text not null, norm text not null,
  hits integer not null default 0, top_rank real not null default 0.0
);
create index if not exists queries_ns on queries(namespace, norm);
create table if not exists anchors (
  record_id text not null, anchor text not null, last_state text not null default '',
  last_checked text, unavailable_since text, primary key (record_id, anchor)
);
create table if not exists questions (
  id text primary key, created_at text not null, updated_at text not null,
  namespace text not null, question text not null, norm text not null,
  answer text not null default '', answered_at text, model text not null default '',
  source_ids text not null default '[]', basis text not null default '',
  status text not null default 'active', asked integer not null default 0
);
create unique index if not exists questions_key on questions(namespace, norm);
create table if not exists embeddings (
  record_id text primary key, digest text not null, model text not null, vector blob not null
);
create table if not exists usage (
  record_id text primary key, returned integer not null default 0, fetched integer not null default 0,
  last_returned_at text, last_fetched_at text
);
"""
"""`revision` counts mutations of a record: content, anchors, evidence, status, supersession. `memory_update`
applies only at the revision the caller read, because `updated_at` has one-second resolution.

`receipts` holds the result of each operation sent with an operation id, so a replay after a lost
response returns that result instead of acting twice. Only `session_close` takes one. The digest
covers the client that sent it and every input the operation used. Past the retention the result is
dropped and the row stays as a tombstone (`expired_at`), so an id is never executed a second time.

`anchors.last_state` is the last definitive check (`ok` or `missing`, empty when never checked);
`unavailable_since` is set while the checker could not look and cleared by the next definitive check.
"""
"""`usage` counts how often a record was returned by a search, a task context or a prompt recall, and
how often it was fetched whole. It is its own table so a read never touches `memories`, whose update
trigger re-indexes the full text. Bootstrap does not count: every session start returns it unasked.
"""
"""`embeddings` holds one float32 vector per record for embedding retrieval (`embed.py`).

`digest` is sha256 of model, snapshot and the embedded text, so an edited record or a changed model
reads as stale by a string comparison and search falls back to FTS until the worker re-embeds it.
"""
"""`questions` holds a standing answer per question, so reading settled knowledge is a database read.

`memory_bootstrap` returns an index and `memory_project_context` retrieves afresh every time. Neither
is a maintained answer, so a session that needs one rediscovers it. A question here is answered once
in the background and read for nothing afterwards.

`basis` is what makes that safe. It digests the id, the timestamp AND the text of every record the
answer was written from, so staleness is a string comparison with no model and no retrieval: if a
source record changed, or a new record now matches, the answer is known to be behind. `source_ids`
travels with it for the same reason evidence travels with a belief: an answer nobody can trace back
to records is an assertion.
"""
"""`queries` is where standing questions come from.

Reads were not recorded at all, so what sessions actually kept asking was thrown away. Declaring
the questions by hand would guess at the demand; measuring it is the same move as deriving
confidence from evidence rather than asserting it. The OUTCOME is stored beside the query because
hit count and top rank cannot be reconstructed afterwards, and the signal worth acting on is not
"asked often" but "asked often and answered badly": a question the store already answers well
needs no standing answer.

`evidence` exists because `confidence` was a number the writer asserted and nobody could audit.

A later session that saw the same thing again had nowhere to say so, and one that found a record
WRONG could only supersede it, which throws the history away and leaves no trace of the
disagreement. A belief is now earned instead: each row is one observation, quoted, attributed and
dated, that either corroborates or contradicts a record. `effective_confidence` is derived from
those, and a contradiction lowers it in the open rather than replacing the record silently.
"""
# Stemmed, so "restarting" finds "restart" and "checks" finds "check". A database indexed before
# stemming is rebuilt once when opened (`Store._index`).
FTS = """
create virtual table if not exists memories_fts using fts5(title, content, content='memories', content_rowid='rowid', tokenize='porter unicode61 remove_diacritics 2');
create trigger if not exists memories_ai after insert on memories begin
  insert into memories_fts(rowid, title, content) values (new.rowid, new.title, new.content);
end;
create trigger if not exists memories_ad after delete on memories begin
  insert into memories_fts(memories_fts, rowid, title, content) values ('delete', old.rowid, old.title, old.content);
end;
create trigger if not exists memories_au after update on memories begin
  insert into memories_fts(memories_fts, rowid, title, content) values ('delete', old.rowid, old.title, old.content);
  insert into memories_fts(rowid, title, content) values (new.rowid, new.title, new.content);
end;
"""


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def tokens(text: str) -> int:
    return max(1, len(text) // 4)


STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "do",
        "does",
        "did",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "where",
        "when",
        "why",
        "how",
        "of",
        "for",
        "to",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "about",
        "into",
        "over",
        "and",
        "or",
        "not",
        "no",
        "yes",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "i",
        "we",
        "you",
        "they",
        "he",
        "she",
        "our",
        "your",
        "their",
        "my",
        "me",
        "us",
        "any",
        "some",
        "can",
        "could",
        "should",
        "would",
        "will",
        "there",
        "here",
        "as",
        "if",
        "then",
        "than",
        "so",
        "such",
        "have",
        "has",
        "had",
        "get",
        "got",
        "need",
        "want",
        "know",
        "tell",
        "show",
        "find",
    ]
)


def normalise(text: str) -> str:
    """Fold case and spacing and strip punctuation around words, preserving each word in order."""
    words = []
    for word in text.casefold().split():
        punctuation = {char for char in word if unicodedata.category(char).startswith("P")}
        if not punctuation.issuperset(word):
            words.append(word.strip("".join(punctuation - {"-", "_"})))
    return " ".join(words)


def demand_terms(words: list[str]) -> frozenset[str]:
    return frozenset(word for word in words if word not in STOPWORDS and any(char.isalnum() for char in word))


def jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class Rejected(ValueError):
    """A write refused by a rule; the message says which and is safe to return."""


class BadRef(ValueError):
    """A record reference that names no single record: too short a prefix, or one several records share.
    The message says which and is safe to return."""


class Refused(Rejected):
    """A write whose field screens as a secret or carries the do-not-store marker. Names the field and the
    pattern, never the text."""

    def __init__(self, field: str, reason: str):
        super().__init__(f"{reason} in {field}")
        self.field, self.reason = field, reason


class Duplicate(Rejected):
    def __init__(self, matching_id: str):
        super().__init__("the content matches an active record or pending candidate")
        self.matching_id = matching_id


class Conflict(Exception):
    """`update` at a revision that is no longer current; carries the record as it stands."""

    def __init__(self, current: dict):
        super().__init__(f"revision conflict: the record is at revision {current['revision']}")
        self.current = current


WRITE_RE = re.compile(r"^\s*(?:(?:insert|replace)(?:\s+or\s+\w+)?\s+into\s+(\w+)|update(?:\s+or\s+\w+)?\s+(\w+)|delete\s+from\s+(\w+))", re.IGNORECASE)


class Rows:
    """One statement's result, fetched in full while the store lock was held."""

    def __init__(self, cursor: sqlite3.Cursor):
        self._rows = cursor.fetchall() if cursor.description else []
        self.rowcount = cursor.rowcount
        self._next = 0

    def fetchone(self):
        if self._next >= len(self._rows):
            return None
        self._next += 1
        return self._rows[self._next - 1]

    def fetchall(self) -> list:
        rest, self._next = self._rows[self._next :], len(self._rows)
        return rest

    def __iter__(self):
        return iter(self.fetchall())


class GuardedDB:
    """The store's one connection, and the only way to it.

    Every statement runs under the store lock and returns its rows fetched in full, so a read never
    sees rows of a transaction another thread holds open: that thread holds the lock until it commits
    or rolls back. Every write passes each string parameter through the secret screen before it runs,
    so nothing carrying a credential or the do-not-store marker reaches the database, whichever method
    wrote it; the refusal names the table and the pattern."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self.conn = conn
        self.lock = lock

    def execute(self, sql: str, params: tuple | list = ()) -> Rows:
        write = WRITE_RE.match(sql)
        if write:
            for value in params:
                reason = secret(value) if isinstance(value, str) else None
                if reason:
                    raise Refused(next(t for t in write.groups() if t), reason)
        with self.lock:
            return Rows(self.conn.execute(sql, params))

    def executescript(self, script: str) -> None:
        """Commits any open transaction first, so the store never uses it: `statements` runs a script inside one."""
        with self.lock:
            self.conn.executescript(script)

    def close(self) -> None:
        self.conn.close()


def _strings(name: str, value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        # A client with a stale tool schema sends a list as one string; iterating it kept single characters.
        raise Rejected(f"{name} must be a list of strings, got {type(value).__name__}")
    return sorted({v.strip() for v in value if v.strip()})


def _confidence(value: object) -> float:
    try:
        c = float(value)
    except (TypeError, ValueError) as err:
        raise Rejected("confidence must be a number from 0 to 1") from err
    if isinstance(value, bool) or not 0.0 <= c <= 1.0:
        raise Rejected("confidence must be a number from 0 to 1")
    return c


def _expiry(value: object) -> str | None:
    if value in (None, ""):
        return None
    try:
        dt.datetime.fromisoformat(str(value))
    except ValueError as err:
        raise Rejected("expires_at must be an ISO 8601 date or time") from err
    return str(value)


# The schema `SCHEMA` plus `_migrate` produces, kept in `pragma user_version`; each migration raises it.
SCHEMA_VERSION = 4
LEGACY_QUESTION_TEXT_LIMIT = 300
# Columns added after a database was created, by table: what `_migrate` adds to an older database.
ADDED_COLUMNS = {
    ("memories", "revision"): "integer not null default 1",
    ("anchors", "unavailable_since"): "text",
    ("receipts", "expired_at"): "text",
    ("evidence", "anchor"): "text",
    ("memories", "source_line"): "integer",
}
# Seconds a second opener waits for the first to finish building the schema.
OPEN_WAIT_S = 30


class SchemaTooNew(Exception):
    """The database was written by a newer add-on than this one. It is never written: an older
    schema's code would stamp it down and write rows its newer readers do not expect."""

    def __init__(self, found: int):
        super().__init__(f"the database holds schema {found}, newer than the {SCHEMA_VERSION} this version builds")
        self.found = found


def statements(script: str):
    """A script's statements one at a time, so they run inside the caller's transaction (`executescript`
    commits). Each item is exactly one complete statement: a `;` ends one only where SQLite's own tokenizer
    says the text so far is complete, so a trigger's body, a quoted `;` and a comment keep it whole, and
    several statements on one line come apart. Comments and blanks after the last statement are dropped."""
    start = 0
    for end, char in enumerate(script):
        if char == ";" and sqlite3.complete_statement(script[start : end + 1]):
            item = script[start : end + 1].strip()
            start = end + 1
            if _WORDS.sub("", item):  # a lone ";" or a comment with one is no statement
                yield item
    rest = script[start:]
    if _COMMENTS.sub("", rest).strip():
        raise ValueError(f"a statement does not end: {rest.strip()[:60]!r}")


_COMMENTS = re.compile(r"--[^\n]*|/\*.*?(?:\*/|$)", re.S)
_WORDS = re.compile(r"--[^\n]*|/\*.*?(?:\*/|$)|[\s;]+", re.S)
# One token of stored SQL: a comment, a quoted name or string, a punctuation mark, or a word.
_TOKEN = re.compile(r"""--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\]|[(),;=]|[^\s'"`\[(),;=]+""", re.S)


def normalized(sql: str) -> str:
    """Stored SQL as readiness compares it: comments dropped, whitespace collapsed, and words in lower case,
    all outside quoted text, which stays as written. The same definition typed in another case or layout is
    equal; a changed word, name, number or literal is not."""
    parts: list[tuple[str, bool]] = []
    for token in _TOKEN.findall(sql):
        if token.startswith(("--", "/*")):
            continue
        punct = token in "(),;="
        parts.append((token if token[0] in "'\"`[" else token.lower(), punct))
    out = ""
    for i, (text, punct) in enumerate(parts):
        out += text if i == 0 or punct or parts[i - 1][1] else " " + text
    return out


class Column(NamedTuple):
    """One column as `pragma table_xinfo` reports it."""

    type: str
    notnull: int
    default: str | None
    pk: int
    hidden: int

    def __str__(self) -> str:
        return (
            self.type
            + (" not null" if self.notnull else "")
            + ("" if self.default is None else f" default {self.default}")
            + (f" primary key #{self.pk}" if self.pk else "")
            + (" hidden" if self.hidden else "")
        )


class IndexShape(NamedTuple):
    """One index as `pragma index_list` and `index_xinfo` report it: the table, whether it is unique, what made it
    (`c` create index, `u` unique constraint, `pk` primary key), whether it is partial, and its key columns."""

    table: str
    unique: int
    origin: str
    partial: int
    keys: tuple[tuple[str | None, int, str], ...]

    def __str__(self) -> str:
        keys = ", ".join(f"{name}{' desc' if desc else ''}{'' if coll == 'BINARY' else f' collate {coll}'}" for name, desc, coll in self.keys)
        return f"{'unique ' if self.unique else ''}{'partial ' if self.partial else ''}index ({self.origin}) on {self.table}({keys})"


class Shape(NamedTuple):
    """What a database's schema is, as readiness compares it. `objects` maps (type, name) to the normalized
    text of an index, trigger, view or virtual table, and to None for the rest: a table's own text is not
    compared, because `alter table add column` rewrites it, and SQLite's own objects (autoindexes, the
    full-text shadow tables) are known by name, columns and keys alone."""

    objects: dict[tuple[str, str], str | None]
    columns: dict[str, dict[str, Column]]
    indexes: dict[str, IndexShape]


def differences(have: Shape, want: Shape) -> list[str]:
    """What `have` lacks or defines otherwise than `want`, one line per thing, each naming the object.
    What `have` holds beyond `want` does not count."""
    wrong: list[str] = []
    for (kind, name), sql in sorted(want.objects.items(), key=str):
        if (kind, name) not in have.objects:
            wrong.append(f"{kind} {name} is missing")
        elif have.objects[kind, name] != sql:
            wrong.append(f"{kind} {name} is defined differently")
    for table, columns in sorted(want.columns.items()):
        if table not in have.columns:
            continue  # reported as a missing table
        for column, shape in columns.items():
            if column not in have.columns[table]:
                wrong.append(f"column {table}.{column} is missing")
            elif have.columns[table][column] != shape:
                wrong.append(f"column {table}.{column} is {have.columns[table][column]}, not {shape}")
    for name, shape in sorted(want.indexes.items()):
        if name not in have.indexes:
            if not any(w.startswith(f"index {name} ") for w in wrong):
                wrong.append(f"index {name} is missing")
        elif have.indexes[name] != shape:
            wrong.append(f"index {name} is {have.indexes[name]}, not {shape}")
    return wrong


@functools.cache
def reference() -> Shape:
    """What a database this code built holds. Made once by building a store in memory, so it is this code's
    `SCHEMA`, `_migrate` and `FTS` and cannot drift from them."""
    ref = Store(":memory:")
    try:
        return ref.snapshot()
    finally:
        ref.db.close()


def fts5_available() -> bool:
    """Whether this SQLite has FTS5, asked of a connection of its own so no build is involved. A failure that
    is not a missing module is raised: it is not an answer."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("create virtual table probe using fts5(x)")
        return True
    except sqlite3.OperationalError as err:
        if "no such module" in str(err):
            return False
        raise
    finally:
        conn.close()


class Store:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.lock = threading.RLock()
        self._export_lock = threading.Lock()
        # Set on every write that can change a record's text; the embedding worker waits on it.
        self.changed = threading.Event()
        self._savepoints = itertools.count()
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=OPEN_WAIT_S)
        conn.row_factory = sqlite3.Row
        self.db = GuardedDB(conn, self.lock)
        self.db.execute("pragma synchronous=normal")
        try:
            self.fts = self._build()
        except BaseException:
            conn.close()
            raise
        # After the commit: WAL cannot be entered inside a transaction, and a refused database is never touched.
        self.db.execute("pragma journal_mode=wal")

    def _build(self) -> bool:
        """The schema, its migrations and the version stamp as one writer transaction, from the version
        read to the commit. `begin immediate` takes the write lock first, so a newer process that has
        upgraded the database is seen, never raced: this one refuses it with nothing written, and one
        that has not waits. Any error rolls the whole of it back, so a migration is all or nothing.
        Returns whether the full-text index exists: false only for a SQLite without FTS5, and any other failure
        of a step ends the build, because a build that went on without a step would be stamped as complete."""
        fts = fts5_available()  # asked first: the one failure a build tolerates, so no build step may be mistaken for it
        self.db.execute("begin immediate")
        try:
            found = self.db.execute("pragma user_version").fetchone()[0]
            if found > SCHEMA_VERSION:
                raise SchemaTooNew(found)
            for sql in statements(SCHEMA):
                self.db.execute(sql)
            self._migrate()
            if found < 3:
                self._rekey_questions()
            if fts:
                self._index(FTS, "memories_fts", "porter")
            self.db.execute(f"pragma user_version={SCHEMA_VERSION}")
            self.db.execute("commit")
        except BaseException:
            if self.db.conn.in_transaction:
                self.db.execute("rollback")
            raise
        return fts

    def _migrate(self) -> None:
        """Columns added after a database was created. Existing records start at revision 1."""
        for (table, column), decl in ADDED_COLUMNS.items():
            if column not in self._columns(table):
                self.db.execute(f"alter table {table} add column {column} {decl}")
                if table == "evidence":
                    self._mark_anchor_evidence()
        # When usage counting began: before that, "not returned in 30 days" would mean "not counted yet".
        if not self.db.execute("select 1 from audit where action='usage-start' limit 1").fetchone():
            self.audit("system", "usage-start")

    def _columns(self, table: str) -> set[str]:
        return {r[1] for r in self.db.execute(f"pragma table_info({table})")}

    def _rekey_questions(self) -> None:
        # Keep capped legacy text and any duplicate answers under their original keys with a reserved prefix.
        # A normalised key cannot start with a space, so an incomplete question cannot match by mistake.
        for table, column in (("questions", "question"), ("queries", "query")):
            self.db.execute(f"update {table} set norm=' ' || id || ' ' || norm")
            rows = self.db.execute(f"select id, {column} from {table} where length({column}) < ? order by rowid", (LEGACY_QUESTION_TEXT_LIMIT,)).fetchall()
            for rid, original in rows:
                self.db.execute(f"update or ignore {table} set norm=? where id=?", (normalise(original), rid))

    def _mark_anchor_evidence(self) -> None:
        """Rows `report_anchor` filed before evidence carried its anchor, known by the quote it writes."""
        rows = self.db.execute("select id, quote from evidence where anchor is null and quote like 'anchor %'").fetchall()
        for row in rows:
            m = ANCHOR_QUOTE.fullmatch(row["quote"])
            if m:
                self.db.execute("update evidence set anchor=? where id=?", (m.group(1), row["id"]))

    @contextlib.contextmanager
    def transaction(self):
        """One transaction under the store lock; nested use becomes a savepoint inside the outer one."""
        with self.lock:
            name = f"sp{next(self._savepoints)}"
            self.db.execute(f"savepoint {name}")
            try:
                yield
            except BaseException:
                self.db.execute(f"rollback to {name}")
                self.db.execute(f"release {name}")
                raise
            self.db.execute(f"release {name}")

    def refuse(self, client: str, namespace: str, record_id: str, fields: dict) -> None:
        """Screen every value about to be persisted, and URL anchors for credentials. A hit is audited
        by field and pattern name, never the text (`audit` masks a namespace that carries one), and
        raises Refused. Call it outside a transaction, so the audit row survives the refusal."""
        hit = screen_fields(fields)
        anchors = fields.get("anchors") if isinstance(fields.get("anchors"), (list, tuple)) else []
        for a in anchors:
            reason = url_credentials(str(a).strip()[4:]) if str(a).strip().startswith("url:") else None
            if hit is None and reason:
                hit = ("anchors", reason)
        if hit:
            self.audit(client, "rejected", namespace, record_id, f"{hit[0]}: {hit[1]}")
            raise Refused(*hit)

    def _index(self, ddl: str, table: str, tokenizer: str) -> None:
        """Create the full-text index, or rebuild one made with another tokenizer. Only called when this
        SQLite has FTS5, so an error here is an error of the build and is raised."""
        row = self.db.execute("select sql from sqlite_master where type='table' and name=?", (table,)).fetchone()
        stale = row is not None and tokenizer not in row[0]
        if stale:
            self.db.execute(f"drop table {table}")
        for sql in statements(ddl):
            self.db.execute(sql)
        if stale:
            self.db.execute(f"insert into {table}({table}) values ('rebuild')")

    # ------------------------------------------------------------- helpers
    def _row(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        with self.lock:
            rows = self.db.execute("select anchor, last_state, last_checked, unavailable_since from anchors where record_id=? order by anchor", (d["id"],)).fetchall()
        d["anchors"] = [a["anchor"] for a in rows]
        if rows:
            d["anchor_states"] = [{"anchor": a["anchor"], "state": a["last_state"] or "unchecked", "checked_at": a["last_checked"], "unavailable_since": a["unavailable_since"]} for a in rows]
        missing = [a["anchor"] for a in rows if a["last_state"] == "missing"]
        if missing:
            d["missing_anchors"] = missing
        d["project_scopes"] = json.loads(d.pop("project_scopes") or "[]")
        d["topics"] = json.loads(d.pop("topics") or "[]")
        d["commit"] = d.pop("commit_sha")
        if d["source_line"] is None:
            del d["source_line"]
        d.update(self.weight(d["id"], d["confidence"]))
        return d

    def weight(self, rid: str, asserted: float) -> dict:
        """What the evidence says about one record: counts, and a confidence derived from them.

        An unwitnessed record keeps the confidence its writer asserted, so nothing already stored
        changes meaning. From the first corroboration the asserted number stops deciding: each one
        closes a third of the remaining distance to certainty, and each contradiction takes half of
        what is left, so one credible refusal outweighs two agreements. Both counts travel with the
        record, because a 0.9 standing on four witnesses and a 0.9 somebody typed are not the same
        claim and the reader has to be able to tell them apart.

        An anchor counts once, by its state now: one contradiction while it is missing, nothing once
        it resolves. Its transitions stay in the trail but are not witnesses; counted, an anchor that
        flapped ten times held a true record at 0.001 (2026-09-28, relative paths judged against
        each checker's working directory).
        """
        with self.lock:
            rows = self.db.execute("select stance, count(*) n from evidence where record_id=? and anchor is null group by stance", (rid,)).fetchall()
            missing = self.db.execute("select count(*) from anchors where record_id=? and last_state='missing'", (rid,)).fetchone()[0]
        counts = {r["stance"]: r["n"] for r in rows}
        pro, con = counts.get("corroborates", 0), counts.get("contradicts", 0) + missing
        if not pro and not con:
            return {"proof_count": 0, "refutation_count": 0, "effective_confidence": round(float(asserted), 4)}
        conf = 0.5
        for _ in range(pro):
            conf += (1.0 - conf) / 3.0
        for _ in range(con):
            conf /= 2.0
        return {"proof_count": pro, "refutation_count": con, "effective_confidence": round(conf, 4)}

    def corroborate(
        self, rid: str, quote: str, stance: str, client: str, agent: str = "", source_session: str = "", *, revision: int | None = None, receipt: tuple[str, str] | None = None
    ) -> dict | None:
        """Attach one observation to an existing record instead of storing a near-duplicate.

        A revision binds the observation to the record the witness saw. When requested, its replay
        receipt commits with the evidence and contains only the record ID and applied revision.
        """
        if stance not in ("corroborates", "contradicts"):
            raise ValueError("stance must be corroborates or contradicts")
        rec = self.get(rid)
        if rec is None:
            return None
        fields = {"quote": quote, "agent": agent, "source_session": source_session}
        if receipt is not None:
            fields["op_id"] = receipt[0]
        self.refuse(client, rec["namespace"], rid, fields)
        with self.transaction():
            current = self.db.execute("select revision from memories where id=? and deleted_at is null", (rid,)).fetchone()
            if current is None:
                return None  # forgotten since it was read
            if revision is not None and current["revision"] != revision:
                raise Conflict(self.get(rid) or rec)
            self._evidence(rid, rec["namespace"], quote, stance, client, agent, source_session)
            self.db.execute("update memories set updated_at=?, revision=revision+1 where id=?", (now_iso(), rid))
            if receipt is not None:
                op_id, digest = receipt
                self.put_receipt(op_id, client, "corroborate", digest, {"id": rid, "revision": current["revision"] + 1})
            return self.get(rid)

    def _evidence(self, rid: str, namespace: str, quote: str, stance: str, client: str, agent: str = "", source_session: str = "", anchor: str | None = None) -> None:
        """One observation on a record, inside the caller's transaction; the caller advances the revision.
        `anchor` marks a transition `report_anchor` filed, which `weight` does not count as a witness."""
        self.db.execute(
            "insert into evidence(id, record_id, at, stance, quote, agent, source_session, anchor) values (?,?,?,?,?,?,?,?)",
            (str(uuid.uuid4()), rid, now_iso(), stance, quote.strip()[:1000], agent or client, source_session, anchor),
        )
        self.audit(client, stance, namespace, rid, quote.strip()[:200])

    def evidence(self, rid: str, limit: int = 20) -> list[dict]:
        with self.lock:
            rows = self.db.execute("select stance, quote, agent, source_session, at from evidence where record_id=? order by at desc limit ?", (rid, limit)).fetchall()
        return [dict(r) for r in rows]

    def audit(self, client: str, action: str, namespace: str = "", record_id: str = "", detail: str = "") -> None:
        """An audit row is kept whatever it describes, so each value carrying a secret is replaced by
        `[screened:<pattern>]`, judged on the whole value before it is cut to length."""
        values = [masked(str(v or "")) for v in (client, action, namespace, record_id, detail)]
        values[4] = values[4][:500]
        self.db.execute("insert into audit(at, client, action, namespace, record_id, detail) values (?,?,?,?,?,?)", (now_iso(), *values))

    # ------------------------------------------------------------- writes
    def store(self, rec: dict, client: str, *, reject_duplicate: bool = False) -> dict:
        """The internal create. `status` must be active or candidate; the service boundary
        (`mcp.Memory.store_record`) always passes active, and extraction and import go through
        `store_candidate`. Everything is validated and screened before the transaction, so a refused
        store writes nothing."""
        status = rec.get("status") or "active"
        if status not in CREATE_STATUSES:
            raise Rejected(f"a record is created {' or '.join(CREATE_STATUSES)}, not {status!r}")
        typ = rec.get("type") or "repository-fact"
        if typ not in TYPES:
            raise Rejected(f"type must be one of {', '.join(TYPES)}")
        title, content = str(rec.get("title") or "").strip(), str(rec.get("content") or "").strip()
        if not title or not content:
            raise Rejected("title and content are required")
        line = rec.get("source_line")
        if line is not None and (type(line) is not int or not 1 <= line <= 2**63 - 1):
            raise Rejected("source_line must be a positive integer within the SQLite integer range")
        fields = {
            "namespace": rec["namespace"],
            "project_scopes": _strings("project_scopes", rec.get("project_scopes")),
            "topics": _strings("topics", rec.get("topics")),
            "type": typ,
            "agent": str(rec.get("agent") or client),
            "source_session": str(rec.get("source_session") or ""),
            "repository": str(rec.get("repository") or ""),
            "commit": str(rec.get("commit") or ""),
            "title": title,
            "content": content,
            "sensitivity": str(rec.get("sensitivity") or "internal"),
            "supersedes": str(rec["supersedes"]) if rec.get("supersedes") else None,
            "expires_at": _expiry(rec.get("expires_at")),
            "enrichment": str(rec.get("enrichment") or ""),
            "anchors": self.valid_anchors(rec.get("anchors") or []),
        }
        self.refuse(client, str(fields["namespace"]), "", fields)
        confidence = _confidence(rec.get("confidence") if rec.get("confidence") is not None else 0.8)
        rid = rec.get("id") or str(uuid.uuid4())
        ts = now_iso()
        row = (
            rid,
            ts,
            ts,
            fields["namespace"],
            json.dumps(fields["project_scopes"]),
            json.dumps(fields["topics"]),
            typ,
            fields["agent"],
            fields["source_session"],
            fields["repository"],
            fields["commit"],
            title,
            content,
            confidence,
            status,
            fields["sensitivity"],
            fields["supersedes"],
            fields["expires_at"],
            None,
            fields["enrichment"],
            line,
        )
        insert = "insert into memories(id, created_at, updated_at, namespace, project_scopes, topics, type, agent, source_session, repository, commit_sha, title, content, confidence, status, sensitivity, supersedes, expires_at, deleted_at, enrichment, source_line, revision) select ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1"
        with self.transaction():
            if reject_duplicate:
                statuses = ("active", "candidate")
                match = f"select id from memories where content=? and {self._live(statuses)}"
                params = (content, *statuses)
                # A single write statement takes the SQLite writer lock before checking for a match.
                if not self.db.execute(f"{insert} where not exists ({match})", (*row, *params)).rowcount:
                    existing = self.db.execute(f"{match} order by status, created_at, id limit 1", params).fetchone()
                    raise Duplicate(existing["id"])
            else:
                self.db.execute(insert, row)
            if fields["supersedes"]:
                self._supersede(rid, fields["supersedes"], str(fields["namespace"]), status, ts)
            self._set_anchors(rid, fields["anchors"])
            self.audit(client, "store", str(fields["namespace"]), rid, typ)
        self.changed.set()
        return self.get(rid)

    def store_candidate(self, rec: dict, client: str, *, submitted: bool = False) -> dict:
        """Always a candidate. Client submissions are exact-deduped and eligible for expiry."""
        if rec.get("supersedes"):
            raise Rejected("a candidate cannot supersede a record")
        candidate = {**rec, "status": "candidate"}
        if submitted:
            candidate["enrichment"] = CLIENT_CANDIDATE_TAG
        return self.store(candidate, client, reject_duplicate=submitted)

    def _supersede(self, new_id: str, target_id: str, namespace: str, new_status: str, ts: str) -> None:
        """Retire `target_id` in favour of `new_id`, inside the caller's transaction. Refused unless the
        replacement is active, the target is a different live active record in the same namespace, and
        the target's own chain of supersessions does not lead back to the replacement."""
        if new_status != "active":
            raise Rejected("only an active record can supersede another")
        if target_id == new_id:
            raise Rejected("a record cannot supersede itself")
        target = self.db.execute("select namespace, status, deleted_at, supersedes from memories where id=?", (target_id,)).fetchone()
        if target is None or target["deleted_at"]:
            raise Rejected(f"supersedes names no live record: {target_id}")
        if target["status"] != "active":
            raise Rejected(f"supersedes names a {target['status']} record; only an active one can be superseded")
        if target["namespace"] != namespace:
            raise Rejected("supersedes names a record in another namespace")
        seen, link = {target_id}, target["supersedes"]
        while link and link not in seen:
            if link == new_id:
                raise Rejected("supersedes would form a cycle")
            seen.add(link)
            nxt = self.db.execute("select supersedes from memories where id=?", (link,)).fetchone()
            link = nxt["supersedes"] if nxt else None
        self.db.execute("update memories set status='superseded', updated_at=?, revision=revision+1 where id=? and status='active'", (ts, target_id))

    @staticmethod
    def valid_anchors(anchors: object) -> list[str]:
        if not isinstance(anchors, (list, tuple)):
            # A client with a stale tool schema sends the list as one string; iterating it
            # validated single characters.
            raise Rejected(f"anchors must be a list of strings, got {type(anchors).__name__}")
        wanted = sorted({str(a).strip() for a in anchors})
        bad = [a for a in wanted if not ANCHOR_RE.match(a)]
        if bad:
            raise Rejected(f"anchors must be entity:, path:, host: or url: followed by a value: {bad}")
        return wanted

    def _set_anchors(self, rid: str, wanted: list[str]) -> None:
        """Replace a record's anchors, keeping the check state of those that stay. Caller holds the lock."""
        if wanted:
            marks = ",".join("?" for _ in wanted)
            self.db.execute(f"delete from anchors where record_id=? and anchor not in ({marks})", (rid, *wanted))
        else:
            self.db.execute("delete from anchors where record_id=?", (rid,))
        for a in wanted:
            self.db.execute("insert or ignore into anchors(record_id, anchor) values (?, ?)", (rid, a))

    def anchors(self, kind: str) -> list[dict]:
        """Anchors of one kind on live active records, with the record's namespace and the last check:
        `state` is unchecked, ok or missing, and `unavailable_since` is set while the checker could not
        look. A checker resolves a relative `path:` anchor against the namespace's own checkout."""
        rows = self.db.execute(
            "select a.record_id, m.namespace, a.anchor, a.last_state, a.last_checked, a.unavailable_since from anchors a join memories m on m.id = a.record_id "
            "where m.status='active' and m.deleted_at is null and a.anchor like ? order by a.record_id, a.anchor",
            (kind + ":%",),
        ).fetchall()
        return [dict(r, state=r["last_state"] or "unchecked") for r in rows]

    def report_anchor(self, rid: str, anchor: str, state: str, client: str) -> dict:
        """Record one check, in one transaction: the previous state is read, the anchor updated, any
        evidence filed and the revision advanced together, so a failure leaves nothing and two reports
        cannot both see the same previous state.

        `unavailable` means the checker could not look: it keeps the last definitive state and files
        nothing. Evidence is filed only on a transition between ok and missing, so a sweep repeated
        every few hours does not pile contradictions onto one record. A change of state advances the
        record's revision; a check that finds the state unchanged only moves `last_checked`."""
        if state not in ANCHOR_STATES:
            raise Rejected(f"state must be one of {', '.join(ANCHOR_STATES)}")
        with self.transaction():
            row = self.db.execute(
                "select a.last_state, a.unavailable_since, m.namespace from anchors a join memories m on m.id = a.record_id where a.record_id=? and a.anchor=?",
                (rid, anchor),
            ).fetchone()
            if row is None:
                raise Rejected(f"record {rid} has no anchor {anchor}")
            before, ts, filed = row["last_state"], now_iso(), ""
            if state == "unavailable":
                changed = row["unavailable_since"] is None
                if changed:
                    self.db.execute("update anchors set unavailable_since=? where record_id=? and anchor=?", (ts, rid, anchor))
            else:
                changed = before != state or row["unavailable_since"] is not None
                self.db.execute("update anchors set last_state=?, last_checked=?, unavailable_since=null where record_id=? and anchor=?", (state, ts, rid, anchor))
                if state == "missing" and before != "missing":
                    filed = "contradicts"
                    self._evidence(rid, row["namespace"], f"anchor {anchor} no longer resolves", filed, client, anchor=anchor)
                elif state == "ok" and before == "missing":
                    filed = "corroborates"
                    self._evidence(rid, row["namespace"], f"anchor {anchor} resolves again", filed, client, anchor=anchor)
            if changed:
                bump = ", updated_at=?" if filed else ""
                self.db.execute(f"update memories set revision=revision+1{bump} where id=?", (ts, rid) if filed else (rid,))
        return {"record_id": rid, "anchor": anchor, "state": state, "was": before or "unchecked", "filed": filed}

    def update(self, rid: str, changes: dict, client: str, revision: int) -> dict | None:
        """Apply `changes` only if the record is still at `revision`, in one transaction with its anchors
        and status. Every change advances the revision and `updated_at`. Raises Conflict with the current
        record on a mismatch; None when there is no live record."""
        unknown = sorted(set(changes) - set(UPDATABLE))
        if unknown:
            raise Rejected(f"cannot change {', '.join(unknown)}; changeable: {', '.join(UPDATABLE)}")
        if not changes:
            raise Rejected("no changes given")
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise Rejected("revision must be the integer revision the record was read at")
        values: dict = {}
        for k, v in changes.items():
            if k in ("topics", "project_scopes"):
                values[k] = json.dumps(_strings(k, v))
            elif k == "anchors":
                values[k] = self.valid_anchors(v or [])
            elif k == "confidence":
                values[k] = _confidence(v)
            elif k == "expires_at":
                values[k] = _expiry(v)
            elif k == "type":
                if v not in TYPES:
                    raise Rejected(f"type must be one of {', '.join(TYPES)}")
                values[k] = v
            elif k == "status":
                if v not in STATUSES:
                    raise Rejected(f"status must be one of {', '.join(STATUSES)}")
                values[k] = v
            elif k in ("title", "content"):
                values[k] = str(v or "").strip()
                if not values[k]:
                    raise Rejected(f"{k} cannot be empty")
            else:
                values[k] = str(v or "")
        current = self.get(rid)
        if current is None:
            return None
        self.refuse(client, current["namespace"], rid, changes)
        with self.transaction():
            row = self.db.execute("select status, revision from memories where id=? and deleted_at is null", (rid,)).fetchone()
            if row is None:
                return None
            if row["revision"] != revision:
                raise Conflict(self.get(rid) or current)
            if "status" in values and values["status"] != row["status"] and (row["status"], values["status"]) not in UPDATE_TRANSITIONS:
                raise Rejected(f"status cannot move from {row['status']} to {values['status']} by update")
            sets = [f"{k}=?" for k in values if k != "anchors"] + ["updated_at=?", "revision=revision+1"]
            vals = [v for k, v in values.items() if k != "anchors"] + [now_iso(), rid, revision]
            cur = self.db.execute(f"update memories set {', '.join(sets)} where id=? and revision=? and deleted_at is null", vals)
            if cur.rowcount == 0:
                raise Conflict(self.get(rid) or current)
            if "anchors" in values:
                self._set_anchors(rid, values["anchors"])
            self.audit(client, "update", current["namespace"], rid, ",".join(sorted(values)))
        self.changed.set()
        return self.get(rid)

    def forget(self, rid: str, client: str, hard: bool = False) -> bool:
        with self.transaction():
            if hard:
                cur = self.db.execute("delete from memories where id=?", (rid,))
            else:
                cur = self.db.execute("update memories set deleted_at=?, status='deleted', revision=revision+1 where id=? and deleted_at is null", (now_iso(), rid))
            if cur.rowcount:
                self.db.execute("delete from embeddings where record_id=?", (rid,))
                if hard:
                    self.db.execute("delete from usage where record_id=?", (rid,))
                self.audit(client, "forget_hard" if hard else "forget", record_id=rid)
        return bool(cur.rowcount)

    def forget_candidate(self, rid: str, revision: int, client: str, detail: str) -> bool:
        """Forget a record only while it is a live candidate at `revision`: the state a reviewer read."""
        with self.transaction():
            cur = self.db.execute(
                "update memories set deleted_at=?, status='deleted', revision=revision+1 where id=? and status='candidate' and revision=? and deleted_at is null",
                (now_iso(), rid, revision),
            )
            if cur.rowcount:
                self.db.execute("delete from embeddings where record_id=?", (rid,))
                self.audit(client, "forget", record_id=rid, detail=detail)
        return bool(cur.rowcount)

    def pending_candidates(self, limit: int = 500, *, expire_before: str | None = None) -> list[dict]:
        """Live candidates in every namespace, oldest first, optionally eligible for expiry."""
        where = self._live(("candidate",))
        params = ["candidate"]
        if expire_before is not None:
            where += " and created_at < ? and (instr(enrichment, ?) = 1 or enrichment = ?)"
            params.extend((expire_before, EXTRACTION_TAG_PREFIX, CLIENT_CANDIDATE_TAG))
        with self.lock:
            rows = self.db.execute(f"select * from memories where {where} order by created_at, id limit ?", (*params, limit))
            return [self._row(r) for r in rows]

    def purge(self, deleted_days: int) -> int:
        now = dt.datetime.now(dt.UTC)  # one reading: the cutoff and the tombstone stamp must agree
        cutoff = (now - dt.timedelta(days=deleted_days)).isoformat(timespec="seconds")
        with self.transaction():
            cur = self.db.execute("delete from memories where deleted_at is not null and deleted_at < ?", (cutoff,))
            # A vector outlives nothing it was made from: purged, forgotten or never-live records lose theirs.
            self.db.execute("delete from embeddings where record_id not in (select id from memories where deleted_at is null)")
            self.db.execute("delete from usage where record_id not in (select id from memories)")
            # Queries age out on the same clock. They are a demand signal, not a record.
            self.db.execute("delete from queries where at < ?", (cutoff,))
            # A receipt past the retention keeps its id, client and digest as a tombstone: a replay after
            # that is refused as expired, never run as a new operation.
            self.db.execute("update receipts set result='{}', expired_at=? where at < ? and expired_at is null", (now.isoformat(timespec="seconds"), cutoff))
        return cur.rowcount

    def put_embedding(self, rid: str, digest: str, model: str, vector: bytes) -> int:
        """Store one record's vector, replacing its previous one. 0 when the record is gone by now."""
        cur = self.db.execute(
            "insert or replace into embeddings(record_id, digest, model, vector) select ?, ?, ?, ? where exists (select 1 from memories where id=? and deleted_at is null)",
            (rid, digest, model, vector, rid),
        )
        return cur.rowcount

    def note_query(self, namespace: str, client: str, kind: str, query: str, hits: int, top_rank: float) -> None:
        """Record one read and how well it was answered. A query that screens is counted as
        `[redacted]`, never quoted; a namespace or client that carries a secret is not recorded at all.
        Never raises: a failure to measure demand must not fail the search a session is waiting on."""
        try:
            if secret(namespace) or secret(client):
                return
            query = "[redacted]" if screen(query) else query
            n = normalise(query)
            if not demand_terms(n.split()):
                return
            self.db.execute(
                "insert into queries(id, at, namespace, client, kind, query, norm, hits, top_rank) values (?,?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), now_iso(), namespace, client, kind, query.strip()[:300], n, int(hits), float(top_rank)),
            )
        except (sqlite3.Error, Rejected):
            pass

    def add_question(self, namespace: str, question: str, client: str, asked: int = 0) -> dict:
        """Declare a standing question. Asking the same thing twice returns the existing one. The question
        and its namespace are screened like a record's fields."""
        n = normalise(question)
        if not demand_terms(n.split()):
            raise ValueError("a question of nothing but filler is not a question")
        self.refuse(client, namespace, "", {"namespace": namespace, "question": question})
        ts = now_iso()
        with self.transaction():
            row = self.db.execute("select * from questions where namespace=? and norm=?", (namespace, n)).fetchone()
            if row:
                if asked > row["asked"]:
                    self.db.execute("update questions set asked=?, updated_at=? where id=?", (asked, ts, row["id"]))
                return self.get_question(row["id"])
            qid = str(uuid.uuid4())
            self.db.execute(
                "insert into questions(id, created_at, updated_at, namespace, question, norm, asked) values (?,?,?,?,?,?,?)",
                (qid, ts, ts, namespace, question.strip(), n, int(asked)),
            )
            self.audit(client, "question", namespace, qid, question.strip()[:200])
        return self.get_question(qid)

    def get_question(self, qid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("select * from questions where id=?", (qid,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["source_ids"] = json.loads(d["source_ids"] or "[]")
        d["stale"] = d["basis"] != self.basis_for(d["namespace"], d["question"])
        return d

    def find_question(self, scopes: list[str], question: str) -> dict | None:
        n = normalise(question)
        if not n or not scopes:
            return None
        marks = ",".join("?" for _ in scopes)
        with self.lock:
            rows = self.db.execute(f"select namespace, id from questions where namespace in ({marks}) and norm=? and status='active'", (*scopes, n)).fetchall()
            by_namespace = {row["namespace"]: row["id"] for row in rows}
            match = next((by_namespace[namespace] for namespace in scopes if namespace in by_namespace), None)
            return self.get_question(match) if match is not None else None

    def sources_for(self, namespace: str, question: str, limit: int = 8) -> list[dict]:
        """The records a standing answer is written from: the same search a session would run."""
        return self.search(question, [namespace], limit=limit)

    def basis_for(self, namespace: str, question: str) -> str:
        """A digest of the records that answer this question, as they stand right now."""
        return self.source_basis(self.sources_for(namespace, question))

    @staticmethod
    def source_basis(rows: list[dict]) -> str:
        """Digest the same source records that the answer cites."""
        # The CONTENT is digested, not just the id and the timestamp. `now_iso` has second
        # resolution, so a record edited within the same second keeps its `updated_at`, and a
        # timestamp-only basis would call the answer fresh while the material under it had changed.
        material = "|".join(f"{r['id']}:{r['updated_at']}:{r['title']}:{r['content']}" for r in sorted(rows, key=lambda r: r["id"]))
        return hashlib.sha256(material.encode()).hexdigest()[:16]

    def set_answer(self, qid: str, answer: str, model: str, source_ids: list[str], basis: str) -> dict | None:
        ts = now_iso()
        with self.lock:
            self.db.execute(
                "update questions set answer=?, answered_at=?, model=?, source_ids=?, basis=?, updated_at=? where id=?",
                (answer.strip()[:4000], ts, model, json.dumps(source_ids), basis, ts, qid),
            )
        return self.get_question(qid)

    def stale_questions(self, limit: int = 20) -> list[dict]:
        """Questions never answered, or whose sources have moved since they were."""
        with self.lock:
            rows = self.db.execute("select id from questions where status='active' and substr(norm, 1, 1)<>' ' order by answered_at is not null, updated_at, id").fetchall()
        stale = (q for r in rows if (q := self.get_question(r["id"])) and q["stale"])
        return list(itertools.islice(stale, limit))

    def question_candidates(self, scopes: list[str], min_asked: int = 2, limit: int = 20) -> list[dict]:
        """Recurring questions the store answers badly, worst first, with the queries as evidence.

        Queries with the same ordered numeric terms can group by vocabulary overlap. Keep a
        representative phrasing so the candidate can be used to declare a standing question.

        `need` rises with how often it is asked and how poorly it came back. A question already
        answered well scores near zero however popular it is -- a standing answer would add nothing.
        """
        if not scopes:
            return []
        marks = ",".join("?" for _ in scopes)
        with self.lock:
            rows = self.db.execute(
                f"select norm, query, namespace, hits, at from queries where namespace in ({marks}) and substr(norm, 1, 1)<>' ' order by at desc, rowid desc limit 5000",
                scopes,
            ).fetchall()
        groups_by_number: dict[tuple[str, ...], dict[frozenset[str], dict]] = {}
        for r in rows:
            words = r["norm"].split()
            key = demand_terms(words)
            if not key:
                continue
            numbers = tuple(word for word in words if any(char.isnumeric() for char in word))
            groups = groups_by_number.setdefault(numbers, {})
            match = next((k for k in groups if jaccard(k, key) >= 0.6), key)
            g = groups.setdefault(match, {"question": r["norm"], "asked": 0, "zero": 0, "hits": 0, "days": set(), "examples": [], "namespace": r["namespace"]})
            g["asked"] += 1
            g["zero"] += 1 if r["hits"] == 0 else 0
            g["hits"] += r["hits"]
            g["days"].add(r["at"][:10])
            if r["query"] not in g["examples"] and len(g["examples"]) < 4:
                g["examples"].append(r["query"])
        out = []
        for g in itertools.chain.from_iterable(groups.values() for groups in groups_by_number.values()):
            if g["asked"] < min_asked:
                continue
            mean_hits = g["hits"] / g["asked"]
            # 1.0 when every ask came back empty, 0.0 once a few records answer it every time
            poverty = g["zero"] / g["asked"] if g["zero"] else max(0.0, 1.0 - mean_hits / 3.0)
            out.append(
                {
                    "question": g["question"],
                    "namespace": g["namespace"],
                    "asked": g["asked"],
                    "distinct_days": len(g["days"]),
                    "zero_hit_asks": g["zero"],
                    "mean_hits": round(mean_hits, 2),
                    "need": round(g["asked"] * poverty, 3),
                    "examples": g["examples"],
                }
            )
        out.sort(key=lambda c: (-c["need"], -c["asked"]))
        return out[:limit]

    # ------------------------------------------------------------- reads
    def get(self, rid: str, include_deleted: bool = False) -> dict | None:
        with self.lock:
            r = self.db.execute("select * from memories where id=?", (rid,)).fetchone()
            if not r or (r["deleted_at"] and not include_deleted):
                return None
            return self._row(r)

    def browse(self, query: str = "", namespace: str = "", status: str = "", kind: str = "", page: int = 1) -> dict:
        """A bounded, side-effect-free ingress read. The count and rows use the same filters."""
        query = query.strip()
        if len(query) > 120 or len(namespace) > 160 or page < 1 or page > 1000:
            raise ValueError("browser filter out of range")
        if status and status not in ("active", "candidate", "superseded"):
            raise ValueError("unknown record status")
        if kind and kind not in TYPES:
            raise ValueError("unknown record type")
        conditions = ["deleted_at is null"]
        params: list = []
        if query:
            conditions.append("(instr(lower(title), lower(?)) > 0 or instr(lower(content), lower(?)) > 0)")
            params.extend((query, query))
        if namespace:
            conditions.append("namespace=?")
            params.append(namespace)
        if status:
            conditions.append("status=?")
            params.append(status)
        if kind:
            conditions.append("type=?")
            params.append(kind)
        where = " and ".join(conditions)
        size = 20
        with self.lock:
            total = self.db.execute(f"select count(*) from memories where {where}", params).fetchone()[0]
            rows = self.db.execute(
                f"select * from memories where {where} order by updated_at desc, id desc limit ? offset ?",
                (*params, size, (page - 1) * size),
            ).fetchall()
            records = [self._row(row) for row in rows]
        return {"total": total, "page": page, "page_size": size, "records": records}

    def resolve(self, ref: str) -> str | None:
        """The one function that turns a caller's record reference into an id: a full id, or a prefix
        of at least 8 characters that exactly one live record has, as bootstrap prints them. None when
        nothing matches. Raises BadRef for a shorter prefix, and for an ambiguous one with the ids it
        matches, so no caller acts on a guess."""
        ref = str(ref).strip()
        with self.lock:
            if self.db.execute("select 1 from memories where id=?", (ref,)).fetchone():
                return ref
            if not ID_CHARS.fullmatch(ref):
                return None
            if len(ref) < SHORT_WIDTH:
                raise BadRef(f"{ref} is too short: give at least {SHORT_WIDTH} characters of the id, or the whole id")
            rows = self.db.execute("select id from memories where substr(id, 1, ?)=? and deleted_at is null order by id limit 6", (len(ref), ref)).fetchall()
        if len(rows) > 1:
            more = ", and more" if len(rows) > 5 else ""
            raise BadRef(f"{ref} matches several records, give more of the id: {', '.join(r['id'] for r in rows[:5])}{more}")
        return rows[0]["id"] if rows else None

    def short_id(self, rid: str) -> str:
        """The shortest prefix of `rid`, from 8 characters, that no other live record shares; the
        whole id when it is not one `resolve` takes a prefix of."""
        if not SHORT_REF.fullmatch(rid):
            return rid
        with self.lock:
            for width in range(SHORT_WIDTH, len(rid)):
                if self.db.execute("select count(*) from memories where substr(id, 1, ?)=? and deleted_at is null", (width, rid[:width])).fetchone()[0] <= 1:
                    return rid[:width]
        return rid

    def note_use(self, ids: list[str], kind: str) -> None:
        """Count each record once per read as `returned` (a search, task context or recall hit) or
        `fetched` (read whole). Never raises: counting must not fail the read it counts."""
        if kind not in USE_KINDS or not ids:
            return
        at = now_iso()
        try:
            with self.transaction():
                for rid in dict.fromkeys(ids):
                    self.db.execute(
                        f"insert into usage(record_id, {kind}, last_{kind}_at) values (?, 1, ?) on conflict(record_id) do update set {kind}={kind}+1, last_{kind}_at=excluded.last_{kind}_at",
                        (rid, at),
                    )
        except (sqlite3.Error, Rejected):
            pass

    def unused(self, days: int = 30, limit: int = 20) -> dict:
        return self.unused_at(dt.datetime.now(dt.UTC), days, limit)

    def unused_at(self, now: dt.datetime, days: int = 30, limit: int = 20) -> dict:
        """Active records created more than `days` ago that nothing returned in that time, oldest
        first. `complete` is False until counting has run for `days`: before that the list would
        name records that were not counted, not records nobody asked for."""
        cutoff = (now - dt.timedelta(days=days)).isoformat(timespec="seconds")
        started = self.db.execute("select min(at) from audit where action='usage-start'").fetchone()[0]
        where = "m.status='active' and m.deleted_at is null and m.created_at < ? and (u.last_returned_at is null or u.last_returned_at < ?)"
        with self.lock:
            n = self.db.execute(f"select count(*) from memories m left join usage u on u.record_id = m.id where {where}", (cutoff, cutoff)).fetchone()[0]
            rows = self.db.execute(
                f"select m.id, m.namespace, m.type, m.title, m.created_at, coalesce(u.returned, 0) as returned, coalesce(u.fetched, 0) as fetched, u.last_returned_at "
                f"from memories m left join usage u on u.record_id = m.id where {where} order by m.created_at, m.id limit ?",
                (cutoff, cutoff, limit),
            ).fetchall()
        return {"days": days, "counting_since": started, "complete": bool(started) and started <= cutoff, "count": n, "records": [dict(r) for r in rows]}

    def usage(self, rid: str) -> dict:
        r = self.db.execute("select returned, fetched, last_returned_at, last_fetched_at from usage where record_id=?", (rid,)).fetchone()
        return dict(r) if r else {"returned": 0, "fetched": 0, "last_returned_at": None, "last_fetched_at": None}

    def _live(self, statuses: tuple[str, ...]) -> str:
        marks = ",".join("?" for _ in statuses)
        return f"deleted_at is null and status in ({marks}) and (expires_at is null or expires_at > '{now_iso()}')"

    def search(
        self,
        query: str,
        scopes: list[str],
        limit: int = 20,
        statuses: tuple[str, ...] = ("active",),
        types: tuple[str, ...] = (),
        reach: tuple[str, ...] = (),
        *,
        seen: dict[str, set[int]] | None = None,
    ) -> list[dict]:
        """Ranked hits: FTS relevance times scope, type and confidence weights. Snippets, not records.

        `reach` namespaces are searched too at weight 1.0, below every scope, so adding them
        leaves the order among scope hits as it was."""
        spaces = [*scopes, *(n for n in reach if n not in scopes)]
        marks = ",".join("?" for _ in spaces)
        live = self._live(statuses)
        params: list = []
        if self.fts and query.strip():
            sql = f"select m.*, bm25(memories_fts, 2.0, 1.0) as score from memories_fts join memories m on m.rowid = memories_fts.rowid where memories_fts match ? and m.namespace in ({marks}) and {live}"
            params = [fts_query(query), *spaces, *statuses]
        else:
            like = f"%{query.strip()}%"
            sql = f"select m.*, 0.0 as score from memories m where (m.title like ? or m.content like ?) and m.namespace in ({marks}) and {live}"
            params = [like, like, *spaces, *statuses]
        if types:
            sql += " and m.type in (" + ",".join("?" for _ in types) + ")"
            params += list(types)
        with self.lock:  # the rows and their anchors and evidence as of one moment
            rows = [(r, self._row(r)) for r in self.db.execute(sql, params).fetchall() if not seen or r["revision"] not in seen.get(r["id"], ())]
        hits = []
        for r, d in rows:
            base = -float(r["score"]) if self.fts else 1.0  # bm25 is negative, better is lower
            scope_rank = scopes.index(d["namespace"]) if d["namespace"] in scopes else len(scopes)
            scope_w = 1.0 + 0.5 * max(0, len(scopes) - scope_rank) / max(1, len(scopes))
            # Rank on the EARNED confidence, so a contradicted record sinks and a witnessed one
            # rises. An unwitnessed record is unaffected: effective_confidence is then the asserted
            # number and this is the expression it always was.
            d["rank"] = round((base + 0.1) * scope_w * TYPE_WEIGHT.get(d["type"], 1.0) * (0.5 + d["effective_confidence"]), 4)
            witnessed = f", {d['proof_count']} for/{d['refutation_count']} against" if d["proof_count"] or d["refutation_count"] else " (asserted, unwitnessed)"
            where = f"scope #{scope_rank + 1}" if d["namespace"] in scopes else "reach"
            d["why"] = f"{where} {d['namespace']}, type {d['type']}, confidence {d['effective_confidence']:.2f}{witnessed}"
            hits.append(d)
        hits.sort(key=lambda h: -h["rank"])
        return hits[:limit]

    def by_namespace(self, scopes: list[str], types: tuple[str, ...] = (), limit: int = 50, statuses: tuple[str, ...] = ("active",)) -> list[dict]:
        marks = ",".join("?" for _ in scopes)
        sql = f"select * from memories where namespace in ({marks}) and {self._live(statuses)}"
        params: list = [*scopes, *statuses]
        if types:
            sql += " and type in (" + ",".join("?" for _ in types) + ")"
            params += list(types)
        sql += " order by updated_at desc limit ?"
        params.append(limit)
        with self.lock:
            return [self._row(r) for r in self.db.execute(sql, params).fetchall()]

    def timeline(self, namespace: str, limit: int = 30, statuses: tuple[str, ...] = (), after: str | None = None) -> list[dict]:
        """Newest first, every status unless `statuses` names some: the review of candidates reads
        this, and bootstrap asks for active records only. `after` is the id of the last row a caller
        saw; the rows older than it follow. created_at has one-second resolution, so insertion order
        (rowid, ascending as the unordered sort left it) breaks ties."""
        sql = "select * from memories where namespace=? and deleted_at is null"
        params: list = [namespace]
        if statuses:
            sql += " and status in (" + ",".join("?" for _ in statuses) + ")"
            params += list(statuses)
        with self.lock:
            if after is not None:
                mark = self.db.execute("select created_at, rowid from memories where id=?", (after,)).fetchone()
                if mark is None:
                    raise KeyError(after)
                sql += " and (created_at < ? or (created_at = ? and rowid > ?))"
                params += [mark["created_at"], mark["created_at"], mark["rowid"]]
            return [self._row(r) for r in self.db.execute(sql + " order by created_at desc, rowid asc limit ?", (*params, limit)).fetchall()]

    def count_status(self, namespace: str, status: str) -> int:
        return self.db.execute("select count(*) from memories where namespace=? and status=? and deleted_at is null", (namespace, status)).fetchone()[0]

    def namespaces(self) -> list[dict]:
        rows = self.db.execute("select namespace, count(*) as n, max(updated_at) as last from memories where deleted_at is null group by namespace order by namespace").fetchall()
        return [dict(r) for r in rows]

    def panel_counts(self, since: str) -> dict:
        """Counts for the ingress page: live records by namespace, status and type; audit rows and searches since `since`."""
        namespaces: dict[str, dict] = {}
        for r in self.db.execute("select namespace, status, count(*) as n, max(updated_at) as last from memories where deleted_at is null group by namespace, status"):
            ns = namespaces.setdefault(r["namespace"], {"status": {}, "last": ""})
            ns["status"][r["status"]] = r["n"]
            ns["last"] = max(ns["last"], r["last"] or "")
        types: dict[str, dict[str, int]] = {}
        for r in self.db.execute("select type, status, count(*) as n from memories where deleted_at is null group by type, status"):
            types.setdefault(r["type"], {})[r["status"]] = r["n"]
        hours = {r[0]: r[1] for r in self.db.execute("select substr(at, 1, 13), count(*) from audit where at >= ? group by 1", (since,))}
        actions = {r[0]: r[1] for r in self.db.execute("select action, count(*) from audit where at >= ? group by 1", (since,))}
        clients = {r[0]: r[1] for r in self.db.execute("select client, count(*) from audit where at >= ? group by 1", (since,))}
        total, hits = self.db.execute("select count(*), coalesce(sum(hits > 0), 0) from queries where at >= ?", (since,)).fetchone()
        return {"namespaces": namespaces, "types": types, "hours": hours, "actions": actions, "clients": clients, "searches": {"total": total, "hits": hits}}

    RENAME_PREFIX_RE = re.compile(r"(github|gitea)/[\w.-]+/")
    # Where a namespace is stored. `audit` is history and keeps what it recorded; `questions` is apart,
    # because its (namespace, norm) is unique.
    NAMESPACE_COLUMNS = (("memories", "namespace"), ("memories", "repository"), ("jobs", "namespace"), ("queries", "namespace"))

    def _stored_namespaces(self) -> list[str]:
        """Every distinct value in a namespace column, soft-deleted records included."""
        parts = [f"select {column} from {table}" for table, column in self.NAMESPACE_COLUMNS] + ["select namespace from questions"]
        return [r[0] for r in self.db.execute(" union ".join(parts) + " order by 1")]

    def _move_namespace(self, old: str, new: str) -> dict[str, int]:
        """Rows under exactly `old` move to `new`; the caller holds the transaction. A question already
        under `new` keeps that copy and the moving one is dropped."""
        moved: dict[str, int] = {}
        for table, column in self.NAMESPACE_COLUMNS:
            bump = ", revision = revision + 1" if table == "memories" else ""
            moved[f"{table}.{column}"] = self.db.execute(f"update {table} set {column} = ?{bump} where {column} = ?", (new, old)).rowcount
        moved["questions.namespace"] = self.db.execute("update or ignore questions set namespace = ? where namespace = ?", (new, old)).rowcount
        moved["questions.duplicates_dropped"] = self.db.execute("delete from questions where namespace = ?", (old,)).rowcount
        return moved

    def rename_namespaces(self, old: str, new: str, client: str = "system") -> dict[str, int]:
        """Move every namespace under `old` (`gitea/old-owner/`) to `new`, for an owner rename. The prefix
        matches whatever its case, as repository namespaces do.

        Idempotent: once applied nothing carries `old`, so a rerun moves 0. `audit` keeps its
        history and gains one row. A question already under the new namespace keeps that copy.
        """
        if not (self.RENAME_PREFIX_RE.fullmatch(old) and self.RENAME_PREFIX_RE.fullmatch(new)) or old.lower() == new.lower():
            raise ValueError(f"rename needs two distinct owner prefixes like gitea/<owner>/, got {old!r} -> {new!r}")
        n = len(old)
        total = dict.fromkeys([f"{t}.{c}" for t, c in self.NAMESPACE_COLUMNS] + ["questions.namespace", "questions.duplicates_dropped"], 0)
        with self.transaction():
            for ns in self._stored_namespaces():
                if ns[:n].lower() == old.lower():
                    for key, count in self._move_namespace(ns, new + ns[n:]).items():
                        total[key] += count
            if any(total.values()):
                self.audit(client, "rename-namespaces", new, "", json.dumps({"from": old, "to": new, **total}))
        return total

    def canonicalize_namespaces(self, canonical: Callable[[str], str], client: str = "system") -> list[dict]:
        """Move every stored namespace to `canonical(namespace)` where that differs: one move and one audit
        row per namespace that changed. Idempotent: a rerun finds every namespace canonical and moves nothing."""
        moves = []
        with self.transaction():
            for ns in self._stored_namespaces():
                to = canonical(ns)
                if to != ns:
                    move = {"from": ns, "to": to, **self._move_namespace(ns, to)}
                    self.audit(client, "canonical-namespace", to, "", json.dumps(move))
                    moves.append(move)
        return moves

    def stats(self) -> dict:
        n = self.db.execute("select count(*) from memories where deleted_at is null").fetchone()[0]
        cand = self.db.execute("select count(*) from memories where deleted_at is null and status='candidate'").fetchone()[0]
        q = self.db.execute("select status, count(*) from jobs group by status").fetchall()
        size = os.path.getsize(self.path) if os.path.exists(self.path) else 0
        return {"memories": n, "candidates": cand, "jobs": {r[0]: r[1] for r in q}, "db_bytes": size, "fts5": self.fts, "namespaces": len(self.namespaces())}

    def snapshot(self) -> Shape:
        """This database's schema in the shape `reference` has."""
        objects: dict[tuple[str, str], str | None] = {}
        columns: dict[str, dict[str, Column]] = {}
        indexes: dict[str, IndexShape] = {}
        with self.lock:
            rows = self.db.execute("select type, name, sql from sqlite_master where name not like 'sqlite!_%' escape '!' or name like 'sqlite!_autoindex!_%' escape '!'").fetchall()
            for r in rows:
                text = normalized(r["sql"]) if r["sql"] else None
                keeps = r["type"] in ("index", "trigger", "view") or (r["type"] == "table" and (text or "").startswith("create virtual table"))
                objects[r["type"], r["name"]] = text if keeps else None
            for kind, name in sorted(objects):
                if kind != "table":
                    continue
                quoted = name.replace('"', '""')
                try:
                    columns[name] = {r["name"]: Column(r["type"].lower(), r["notnull"], r["dflt_value"], r["pk"], r["hidden"]) for r in self.db.execute(f'pragma table_xinfo("{quoted}")')}
                    listed = self.db.execute(f'pragma index_list("{quoted}")').fetchall()
                    for ix in listed:
                        iq = ix["name"].replace('"', '""')
                        keys = tuple((k["name"], k["desc"], k["coll"]) for k in self.db.execute(f'pragma index_xinfo("{iq}")') if k["key"])
                        indexes[ix["name"]] = IndexShape(name, ix["unique"], ix["origin"], ix["partial"], keys)
                except sqlite3.DatabaseError:
                    # A virtual table whose shadow tables are gone: its columns cannot be read. Which error SQLite
                    # raises for it depends on its version and on the shadow table (an OperationalError, or a
                    # DatabaseError for a corrupt virtual table), so every database error of this one table is the
                    # same answer; the missing objects are named by the comparison.
                    columns.setdefault(name, {})
        return Shape(objects, columns, indexes)

    def readiness(self) -> dict:
        """`schema`: the version the database holds. `ready`: it is the version this code builds and its schema
        equals what this code builds (`reference`): every table, index, trigger, view and virtual table, every
        column with its type, NOT NULL, default and primary key, every index with its uniqueness and keys, and
        the text of every index, trigger, view and virtual table. A definition changed in place is not ready.
        Anything the database holds beyond that does not count. `reason` names what is wrong. The build does not
        repair a changed definition: `create ... if not exists` keeps it, and a table rebuild to put it right
        copies data on a schema someone else edited, so it is reported and the updater stops."""
        try:
            with self.lock:
                version = self.db.execute("pragma user_version").fetchone()[0]
                have = self.snapshot()
        except sqlite3.Error as err:
            return {"ready": False, "schema": None, "reason": f"the database did not answer ({type(err).__name__})"}
        wrong = [] if version == SCHEMA_VERSION else [f"schema {version}, not {SCHEMA_VERSION}"]
        wrong += differences(have, reference())
        return {"ready": not wrong, "schema": version, **({"reason": "; ".join(wrong)} if wrong else {})}

    def integrity(self) -> str:
        return self.db.execute("pragma integrity_check").fetchone()[0]

    def rebuild_fts(self) -> None:
        if self.fts:
            with self.lock:
                self.db.execute("insert into memories_fts(memories_fts) values ('rebuild')")

    # ------------------------------------------------------------- jobs
    def enqueue(self, kind: str, namespace: str, payload: dict, client: str = "system") -> str:
        """Queue a job. Its payload and namespace are persisted, so they pass the same screen as a record."""
        self.refuse(client, namespace, "", {"namespace": namespace, **{f"payload.{k}": v for k, v in payload.items()}})
        jid = str(uuid.uuid4())
        self.db.execute("insert into jobs(id, created_at, kind, namespace, payload) values (?,?,?,?,?)", (jid, now_iso(), kind, namespace, json.dumps(payload)))
        return jid

    # ------------------------------------------------------------- receipts
    def receipt(self, op_id: str) -> dict | None:
        """The receipt for an operation id: `expired` once only its tombstone is left."""
        r = self.db.execute("select * from receipts where op_id=?", (op_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["result"] = json.loads(d["result"])
        d["expired"] = d["expired_at"] is not None
        return d

    def put_receipt(self, op_id: str, client: str, operation: str, digest: str, result: dict) -> None:
        self.db.execute(
            "insert into receipts(op_id, at, client, operation, digest, result) values (?,?,?,?,?,?)",
            (op_id, now_iso(), client, operation, digest, json.dumps(result)),
        )

    def next_job(self) -> dict | None:
        r = self.db.execute("select * from jobs where status='queued' order by created_at limit 1").fetchone()
        if not r:
            return None
        d = dict(r)
        d["payload"] = json.loads(d["payload"])
        return d

    def job_done(self, jid: str, model: str = "") -> None:
        self.db.execute("update jobs set status='done', done_at=?, model=? where id=?", (now_iso(), model, jid))

    def job_failed(self, jid: str, error: str, give_up: bool) -> None:
        self.db.execute("update jobs set status=?, attempts=attempts+1, last_error=? where id=?", ("failed" if give_up else "queued", masked(error)[:300], jid))

    def job_attempts(self, jid: str) -> int:
        r = self.db.execute("select attempts from jobs where id=?", (jid,)).fetchone()
        return int(r[0]) if r else 0

    def queue_depth(self) -> dict:
        r = self.db.execute("select count(*), min(created_at) from jobs where status='queued'").fetchone()
        return {"queued": r[0], "oldest": r[1]}

    # ------------------------------------------------------------- export
    def export(self, out_dir: str) -> dict:
        with self._export_lock:
            with self.lock:
                rows = [self._row(r) for r in self.db.execute("select * from memories where deleted_at is null order by namespace, created_at").fetchall()]
            by_ns: dict[str, list[dict]] = {}
            for d in rows:
                by_ns.setdefault(d["namespace"], []).append(d)
            self._write_export(Path(out_dir), rows, by_ns)
        return {"records": len(rows), "namespaces": len(by_ns), "dir": out_dir}

    @staticmethod
    def _write_export(out_dir: Path, rows: list[dict], by_ns: dict[str, list[dict]]) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest = out_dir / "manifest.json"
        journal = out_dir / ".export-pending.json"
        previous = _read_export_manifest(manifest)
        pending = _read_export_manifest(journal) or set()
        # Namespace components can contain underscores and Unicode, and exceed a filesystem's byte limit.
        names = {ns: f"namespace-{hashlib.sha256(ns.encode('utf-8')).hexdigest()}.md" for ns in by_ns}
        current = {EXPORT_JSONL, *names.values()}

        # Register names before publishing any output. Retain names from interrupted attempts until cleanup succeeds.
        _write_export_manifest(journal, pending | current)
        with _write_export_file(out_dir / EXPORT_JSONL) as fh:
            for d in rows:
                fh.write(json.dumps(d, ensure_ascii=False) + "\n")
        for ns, items in by_ns.items():
            with _write_export_file(out_dir / names[ns]) as fh:
                fh.write(f"# {ns}\n\n")
                for d in items:
                    fh.write(f"## {d['title']}\n\n{d['type']} · {d['status']} · confidence {d['confidence']:.2f} · {d['updated_at']} · {d['id']}\n\n{d['content']}\n\n")

        for name in (pending | (previous or set())) - current:
            (out_dir / name).unlink(missing_ok=True)
        if previous is None:
            for path in out_dir.iterdir():
                if _is_legacy_markdown_export(path):
                    path.unlink(missing_ok=True)
        _write_export_manifest(manifest, current)
        journal.unlink()


def _is_legacy_markdown_export(path: Path) -> bool:
    if not is_legacy_markdown_name(path.name):
        return False
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with path.open(encoding="utf-8", errors="replace") as fh:
            heading = fh.readline(len(path.name) + 1).removesuffix("\n")
    except OSError:
        return False

    # The filename alone cannot distinguish namespace separators from literal underscores.
    namespace = heading.removeprefix("# ")
    return heading.startswith("# ") and NAMESPACE_RE.fullmatch(namespace) is not None and path.name == namespace.replace("/", "__") + ".md"


@contextlib.contextmanager
def _write_export_file(path: Path) -> Iterator[TextIO]:
    # A process interruption can leave this staging file behind. Replace directory entries atomically.
    staging = path.with_name(".export-write.tmp")
    staging.unlink(missing_ok=True)
    with staging.open("x", encoding="utf-8") as fh:
        yield fh
    staging.replace(path)


def _read_export_manifest(path: Path) -> set[str] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    names = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(names, list) or any(not isinstance(name, str) or (name != EXPORT_JSONL and not EXPORT_NAME_RE.fullmatch(name)) for name in names):
        raise ValueError(f"Invalid export manifest: {path.name}")
    return set(names)


def _write_export_manifest(path: Path, names: set[str]) -> None:
    with _write_export_file(path) as fh:
        fh.write(json.dumps({"files": sorted(names)}) + "\n")


def fts_query(text: str) -> str:
    """Plain words become an OR-joined FTS5 query; quotes and operators from the caller are escaped."""
    words = [w.strip('"').replace('"', "") for w in text.split()]
    words = [w for w in words if w]
    if not words:
        return '""'
    return " OR ".join(f'"{w}"' for w in words[:24])
