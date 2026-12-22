"""Agent Memory: shared, bounded context for coding agents, served from Home Assistant.

    python3 server.py --options /data/options.json --data /data --port 8765

One HTTP server carries three things: the MCP endpoint (`POST /mcp`, JSON-RPC over
streamable HTTP with JSON responses), a REST mirror of the same tools (`/api/...`) for
scripts, and the admin page plus `/health`. Clients authenticate by a bearer token whose
sha256 is in the options, by the credential a connected computer was given (connect.py), or by
source address for clients listed with an `ip`; each client carries scopes (read, write, delete, export, admin). A client known by address alone gets
`read` at most. A client with a token is identified by name: what it writes carries that name as
`agent`, whatever the request says. A request with an `Origin` header is refused, and a POST must
be `application/json` of at most `MAX_BODY` bytes. Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connect
import embed
import enrich
import mcp
import page
import review
from store import TYPES, SchemaTooNew, Store

LOG = logging.getLogger("agent-memory")
INGRESS_NETS = ("172.30.32.", "172.30.33.")  # Home Assistant's ingress proxy addresses
INGRESS_PEER = "172.30.32.2"  # Supervisor ingress; a request header alone is not authentication.
# The vendored airgap theme the page links by relative URL, so ingress keeps working.
THEME_DIR = Path(__file__).with_name("airgap-theme")
THEME_FILES = {"/airgap-theme/theme.css": ("theme.css", "text/css; charset=utf-8"), "/airgap-theme/theme.js": ("theme.js", "text/javascript; charset=utf-8")}
# REST reads and the tool whose scope each needs: the same rule as the MCP tool.
REST_GET = {
    "/api/bootstrap": "memory_bootstrap",
    "/api/search": "memory_search",
    "/api/get": "memory_get",
    "/api/timeline": "memory_timeline",
    "/api/context": "memory_project_context",
    "/api/namespaces": "memory_timeline",
}
# A caller known by address alone is any process on that host, or a page in its browser: it reads only.
ADDRESS_SCOPES = frozenset({"read"})
# What the add-on keeps in /data; the service account owns each.
SERVICE_FILES = (
    *("memory.sqlite", "memory.sqlite-wal", "memory.sqlite-shm", "memory.sqlite-journal"),
    *("client_tokens.json", "client_tokens.json.tmp", "computers.json", "computers.json.tmp"),
)
MAX_BODY = 1 << 20  # bytes in one POST body
MAX_FORM = 4096  # bytes in one form the page posts
ADDRESS_RE = re.compile(r"(?:[A-Za-z0-9._-]{1,253}|\[[0-9A-Fa-f:]{2,39}\])(?::[0-9]{1,5})?")


def rest_arguments(path: str, one: dict[str, str]) -> dict:
    """A REST read's query string as its tool's arguments, so it reaches the tool through `mcp.call_tool`
    like every MCP call. A missing namespace reaches the tool empty: a search then searches every namespace, and
    the other reads are refused with the stored namespaces."""
    if path == "/api/bootstrap":
        return {"namespace": one.get("namespace", ""), "topics": one["topics"].split(",") if one.get("topics") else None}
    if path == "/api/search":
        return {"namespace": one.get("namespace", ""), "query": one.get("query", ""), "limit": int(one.get("limit", 12)), "include_candidates": one.get("include_candidates") == "true"}
    if path == "/api/get":
        return {"ids": one.get("ids", "").split(",")}
    if path == "/api/timeline":
        return {"namespace": one.get("namespace", ""), "limit": int(one.get("limit", 20)), "status": one.get("status"), "after": one.get("after")}
    return {"namespace": one.get("namespace", ""), "task": one.get("task", ""), "budget": int(one["budget"]) if one.get("budget") else None}


def review_at(options: dict) -> str:
    """`HH:MM` or `off`. Absent means 03:00: the Supervisor applies option defaults only at install."""
    return str(options.get("review_at") or "03:00").strip()


def load_options(path: str | int) -> dict:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    return doc if isinstance(doc, dict) else {}


def open_service_file(directory: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise ValueError(f"Not a regular service file: {name}")
    return fd


def adopt_service_files(directory: int, uid: int, names: tuple[str, ...]) -> None:
    for name in names:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Not a regular service file: {name}")
        if info.st_uid != uid:
            fd = open_service_file(directory, name)
            try:
                os.fchown(fd, uid, -1)
            finally:
                os.close(fd)


def share_service_directory(directory: int, gid: int, permissions: int) -> None:
    info = os.fstat(directory)
    if info.st_gid != gid:
        os.fchown(directory, -1, gid)
    mode = stat.S_IMODE(info.st_mode)
    shared = mode | permissions
    if shared != mode:
        os.fchmod(directory, shared)


def service_options(data_dir: str, options_path: str, name: str) -> dict:
    from pwd import getpwnam

    user = getpwnam(name)
    if not user.pw_uid or not user.pw_gid or os.path.dirname(options_path) != data_dir:
        raise ValueError("Expected an unprivileged service user and options in its data directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    data = os.open(data_dir, flags)
    try:
        options = load_options(open_service_file(data, os.path.basename(options_path)))
        adopt_service_files(
            data,
            user.pw_uid,
            ("memory.sqlite", "memory.sqlite-wal", "memory.sqlite-shm", "memory.sqlite-journal", "client_tokens.json", "client_tokens.json.tmp", "computers.json", "computers.json.tmp"),
        )
        with contextlib.suppress(FileExistsError):
            os.mkdir("exports", 0o700, dir_fd=data)
        exports = os.open("exports", flags, dir_fd=data)
        try:
            # Replace output files by name and retain their existing ownership until then.
            adopt_service_files(exports, user.pw_uid, ("manifest.json", ".export-pending.json"))
            share_service_directory(exports, user.pw_gid, stat.S_IRWXG)
        finally:
            os.close(exports)
        # SQLite opens the parent to sync it. The sticky bit protects the Supervisor's options.
        share_service_directory(data, user.pw_gid, stat.S_ISVTX | stat.S_IRWXG)
        return options
    finally:
        os.close(data)
        os.setgroups([])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)


def kept_hashes(path: str) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8") as fh:
            return {name: digest for name, digest in json.load(fh).items() if isinstance(digest, str)}
    except FileNotFoundError:
        return {}


def issue_tokens(clients: list[dict], path: str) -> tuple[list[dict], dict[str, str]]:
    """Clients listed by name alone get a token the add-on generates: (the clients with each hash filled in,
    the tokens generated now). Only hashes are kept in `path`; a name dropped from the options loses its token,
    so removing a client and adding it back issues a new one."""
    kept = kept_hashes(path)
    named = {c["name"] for c in clients if not c.get("ip") and not c.get("token_sha256")}
    hashes = {n: h for n, h in kept.items() if n in named}
    issued: dict[str, str] = {}
    for name in sorted(named - hashes.keys()):
        issued[name] = secrets.token_urlsafe(32)
        hashes[name] = hashlib.sha256(issued[name].encode()).hexdigest()
    if hashes != kept:
        connect.write_private(path, hashes)
    filled = [{**c, "token_sha256": hashes[c["name"]]} if c["name"] in named else c for c in clients]
    return filled, issued


def forwarded_host(header: str | None) -> str:
    """The host name in an `X-Forwarded-Host` value, without its port; empty when it is not a plain host name or address."""
    host = (header or "").split(",")[0].strip()
    host = host[1 : host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return host if re.fullmatch(r"[A-Za-z0-9.-]{1,253}|[0-9A-Fa-f:]{2,39}", host) else ""


def mcp_url(host: str = "") -> str:
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host or '<home-assistant-host>'}:8765/mcp"


def token_notice(name: str, token: str) -> list[str]:
    """The log lines that show a generated token once, with what each agent needs to use it."""
    return [
        f"client {name!r}: new token, shown once: {token}",
        f"  Claude Code: claude mcp add --scope user --transport http agent-memory {mcp_url()} --header 'Authorization: Bearer {token}'",
        f'  Codex: set AGENT_MEMORY_TOKEN to the token, then in ~/.codex/config.toml [mcp_servers.agent_memory] set url = "{mcp_url()}" and bearer_token_env_var = "AGENT_MEMORY_TOKEN"',
    ]


class Auth:
    def __init__(self, clients: list[dict], computers: connect.Computers):
        self.clients = clients or []
        self.computers = computers

    def identify(self, header: str | None, peer_ip: str) -> tuple[str, set[str], bool] | None:
        """(name, scopes, by_token). A bearer token must match the hash of a client or a computer; with no token, a client
        listed by `ip` alone matches the source address and gets ADDRESS_SCOPES at most. An unknown token
        never falls back to the address."""
        token = ""
        if header and header.lower().startswith("bearer "):
            token = header[7:].strip()
        if token:
            digest = hashlib.sha256(token.encode()).hexdigest()
            for c in self.clients:
                if c.get("token_sha256") and hmac.compare_digest(c["token_sha256"].lower(), digest):
                    return c["name"], set(c.get("scopes") or ["read"]), True
            computer = self.computers.identify(digest)
            return (computer, set(connect.SCOPES), True) if computer else None
        for c in self.clients:
            if c.get("ip") and c["ip"] == peer_ip and not c.get("token_sha256"):
                return c["name"], set(c.get("scopes") or ["read"]) & ADDRESS_SCOPES, False
        return None


def supervisor_token() -> str:
    """The add-on's own token, carried in the environment by with-contenv."""
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        try:
            with open("/run/s6/container_environment/SUPERVISOR_TOKEN", encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            token = ""
    return token


def supervisor_get(path: str, timeout: float):
    token = supervisor_token()
    if not token:
        raise RuntimeError("no Supervisor token")
    req = urllib.request.Request(f"http://supervisor{path}", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def ha_entity_ids() -> set[str]:
    return {s["entity_id"] for s in supervisor_get("/core/api/states", 60)}


def published_port() -> int | None:
    """The host port Home Assistant maps to this add-on's 8765; None when the person turned it off."""
    try:
        return supervisor_get("/addons/self/info", 5)["data"]["network"]["8765/tcp"]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return 8765


def local_host(browser: str) -> str:
    """The name to suggest for reaching Home Assistant on the local network: the one in the browser, unless that is
    Home Assistant's address from outside, where this port does not answer."""
    try:
        config = supervisor_get("/core/api/config", 5)
        outside, inside = (urlsplit(config.get(key) or "").hostname or "" for key in ("external_url", "internal_url"))
    except (OSError, RuntimeError, ValueError, AttributeError):
        outside = inside = ""
    if browser and browser != outside and not browser.endswith(".ui.nabu.casa"):
        return browser
    return inside or "homeassistant.local"


class App:
    def __init__(self, options: dict, data_dir: str):
        self.options = options
        self.data_dir = data_dir
        self.store = Store(os.path.join(data_dir, "memory.sqlite"))
        # A forge or GitHub owner rename moves its stored namespaces; idempotent, so the option can stay.
        for rename in options.get("namespace_renames") or []:
            moved = self.store.rename_namespaces(rename["from"], rename["to"])
            LOG.info("namespace rename %s -> %s: %s", rename["from"], rename["to"], moved)
        self.memory = mcp.Memory(self.store, options)
        # Then every stored namespace takes the spelling the tools now give it, so nothing is stranded.
        for move in self.store.canonicalize_namespaces(self.memory.canonical):
            LOG.info("namespace %s -> %s: %s", move["from"], move["to"], move)
        self.memory.entity_ids = ha_entity_ids
        listed = options.get("clients") or []
        tokens = os.path.join(data_dir, "client_tokens.json")
        self.codes = connect.Codes()
        self.computers = connect.Computers(os.path.join(data_dir, "computers.json"))
        if self.computers.first_start:  # a list a person wrote says itself who may call
            self.computers.adopt({} if listed else {n: d for n, d in kept_hashes(tokens).items() if n in connect.FORMER_CLIENTS})
        clients, self.issued = issue_tokens(listed, tokens)
        self.generated = [c["name"] for c in listed if not c.get("ip") and not c.get("token_sha256")]
        self.auth = Auth(clients, self.computers)
        self.export_dir = os.path.join(data_dir, "exports")
        self.worker = enrich.Worker(self.store, options)
        # Embedding retrieval, when embed_url is set; search falls back to FTS whenever it cannot use it.
        self.encoder = embed.encoder_from(options)
        self.memory.encoder = self.encoder
        self.indexer = embed.Indexer(self.store, self.encoder) if self.encoder else None
        expiry = options.get("candidate_expiry_days")
        self.reviewer = review.Reviewer(self.store, self.worker, self.memory, self.encoder, review.EXPIRY_DAYS if expiry is None else int(expiry))
        self.started = time.time()
        self.requests = 0
        self.denied = 0

    def health(self) -> dict:
        """The document. `ready` and `schema` come from the database alone, so a worker, indexer or reviewer that
        fails cannot make a healthy add-on read as failing; `version` is this code's constant. Each other section
        is built on its own and, when it fails, is left out with `<section>_error` naming the exception and
        `status` degraded. The routes answer through `guarded`, which cannot fail on it."""
        try:
            ready = self.store.readiness()
        except Exception as err:
            LOG.warning("health: readiness: %s", type(err).__name__)
            ready = {"ready": False, "schema": None, "reason": f"readiness failed ({type(err).__name__})"}
        now = dt.datetime.now(dt.UTC)
        doc: dict = {"version": mcp.VERSION, **ready, "status": "ok", "uptime_s": int(now.timestamp() - self.started), "checked_at": now.isoformat()}
        failed: list[str] = []

        def section(name: str, build: Callable[[], dict]) -> dict | None:
            try:
                return build()
            except Exception as err:
                LOG.warning("health: %s: %s", name, type(err).__name__)
                doc[f"{name}_error"] = type(err).__name__
                failed.append(name)
                return None

        stats = section("stats", lambda: {**self.store.stats(), "queue": self.store.queue_depth()})
        enrichment = section("enrichment", self.worker.state)
        embeddings = section("embeddings", lambda: self.indexer.state() if self.indexer else {"encoder": "off"})
        sweep = section("anchor_sweep", self.memory.sweep_state)
        review = section("candidate_review", lambda: {**self.reviewer.state(), "review_at": review_at(self.options)})
        if stats:
            doc.update(records=stats["memories"], candidates=stats["candidates"], namespaces=stats["namespaces"], fts5=stats["fts5"], db_bytes=stats["db_bytes"], jobs=stats["jobs"])
            if stats["queue"]["queued"] and enrichment and enrichment["ollama"] != "available":
                doc["status"] = "degraded"
        if enrichment is not None:
            doc["enrichment"] = enrichment
        # Not part of `status`: search answers from FTS whenever the encoder does not.
        if embeddings is not None:
            doc["embeddings"] = embeddings
        if sweep is not None:
            doc["anchor_sweep"] = sweep
        if review is not None:
            doc["candidate_review"] = review
        doc.update(requests=self.requests, denied=self.denied, clients=[c.get("name") for c in self.auth.clients])
        if failed:
            doc["status"] = "degraded"
        if not doc["ready"]:
            doc["status"] = "error"
        return doc

    def guarded[T](self, build: Callable[[dict], T], *, fallback: Callable[[dict], T] | None = None) -> T:
        """On failure, render the short error document with the route's fallback or its usual renderer."""
        answer = None
        try:
            answer = self.health()
            return build(answer)
        except Exception as err:
            failed = type(err).__name__
        LOG.warning("health: the document failed: %s", failed)
        if answer is None:
            with contextlib.suppress(Exception):
                answer = self.store.readiness()
        answer = answer if isinstance(answer, dict) else {}
        schema, reason = answer.get("schema"), answer.get("reason")
        doc = {
            "version": str(mcp.VERSION),
            "ready": answer.get("ready") is True,
            "schema": schema if isinstance(schema, int) else None,
            "reason": "; ".join([reason if isinstance(reason, str) else "", f"health failed ({failed})"]).removeprefix("; "),
            "status": "error",
        }
        return (fallback or build)(doc)

    def health_body(self) -> bytes:
        """What /health answers: the document as JSON, whatever it holds."""
        return self.guarded(lambda doc: json.dumps(doc, ensure_ascii=False).encode())

    def panel_html(self, host: str, query: dict[str, list[str]] | None) -> str | None:
        """Render the panel, returning None for an invalid browser filter."""

        def unavailable(doc: dict) -> str:
            return page.render({"health": doc})

        def render(doc: dict) -> str | None:
            if doc["status"] == "error":
                return unavailable(doc)
            if query is None:
                return page.render(self.panel_data(doc))
            if query.get("view") == ["computers"]:
                return page.render(self.panel_data(doc, overview=False), computers=self.computers_data(host, "bad" in query, doc["checked_at"]))
            try:
                browser = self.browser_data(query)
            except ValueError:
                return None
            return page.render(self.panel_data(doc, overview=False), browser)

        return self.guarded(render, fallback=unavailable)

    def count_request(self) -> None:
        """A counter that holds something else must not take a request down."""
        try:
            self.requests += 1
        except Exception:
            LOG.warning("the request counter holds a %s", type(self.requests).__name__)

    def audit_tail(self, n: int = 30) -> list[dict]:
        rows = self.store.db.execute("select * from audit order by seq desc limit ?", (n,)).fetchall()
        return [dict(r) for r in rows]

    def client_rows(self) -> list[dict]:
        """How each client authenticates, for the page: never a hash or a token."""
        generated = set(self.generated)
        return [{"name": c.get("name"), "by": "generated token" if c.get("name") in generated else "token" if c.get("token_sha256") else "address"} for c in self.auth.clients]

    def panel_data(self, health: dict | None = None, *, overview: bool = True) -> dict:
        """`health` is the document the page shows; `panel_html` passes the one `guarded` made."""
        health = self.guarded(lambda doc: doc) if health is None else health
        now = dt.datetime.fromisoformat(health["checked_at"])
        data = {"now": now, "health": health}
        if not overview:
            return data
        since = (now - dt.timedelta(hours=24)).isoformat(timespec="seconds")
        return {**data, "counts": self.store.panel_counts(since), "audit": self.audit_tail(), "unused": self.store.unused_at(now)}

    def computers_data(self, host: str, bad_address: bool, now: str) -> dict:
        """The Computers page. `host` is the name the browser used for Home Assistant, from the ingress proxy's
        forwarded headers. The one-time code is the only secret here; a credential is never shown."""
        port, code = published_port(), self.codes.current(dt.datetime.fromisoformat(now).timestamp())
        named = local_host(host)
        address = self.codes.address if code else f"{f'[{named}]' if ':' in named else named}:{port or 8765}"
        data = {"rows": self.computers.rows(), "clients": self.client_rows(), "address": address, "port_off": port is None, "bad_address": bad_address, "minutes": connect.CODE_MINUTES}
        if code:
            data.update(until=code[1], connect=connect.connect_commands(address, code[0]))
        return {**data, "disconnect": connect.disconnect_commands(address)}

    def computers_form(self, action: str, form: dict[str, str]) -> bool:
        """What the Computers page posts; False when the form does not hold what it should."""
        if action == "new":
            address = form.get("address", "").strip().rstrip("/")
            pasted = re.fullmatch(r"https?://([^/?#]+).*", address)
            if pasted or address.endswith(":8123"):  # the browser's address: Home Assistant's own port is not the app's
                address = re.sub(r":[0-9]+$", "", pasted[1] if pasted else address)
            if not ADDRESS_RE.fullmatch(address):
                return False
            self.codes.new(address if re.search(r":[0-9]+$", address) else f"{address}:{published_port() or 8765}")
            return True
        name = self.computers.remove(key=form.get("id", "")) if action == "disconnect" else None
        if name:
            self.store.audit(name, "disconnected", detail="on the page")
        return action == "disconnect"

    def browser_data(self, query: dict[str, list[str]]) -> dict:
        """Read-only, bounded record review for an authenticated Home Assistant ingress request."""
        one = {key: values[0] for key, values in query.items() if values}
        text = one.get("query", "")
        namespace = self.memory.canonical(one.get("namespace", ""))
        status = one.get("status", "")
        kind = one.get("kind", "")
        page_number = int(one.get("page", "1"))
        result = self.store.browse(text, namespace, status, kind, page_number)
        selected = next((record for record in result["records"] if record["id"] == one.get("id")), None)
        return {
            **result,
            "query": text.strip(),
            "namespace": namespace,
            "status": status,
            "kind": kind,
            "selected": selected or next(iter(result["records"]), None),
            "namespaces": self.store.namespaces(),
            "types": TYPES,
        }


def unready(schema: int | None, failure: str) -> dict:
    """What /health says when the add-on has no store to report on: the database is newer than this version, or
    opening it failed. `failure` is the exception's class name and nothing else: a message can hold a path."""
    return {"version": mcp.VERSION, "status": "error", "ready": False, "schema": schema, "reason": f"the add-on did not start ({failure})"}


def stamped(path: str) -> int | None:
    """The schema number a database file holds, read without writing or waiting; None when it cannot be read."""
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(path, timeout=1)
        try:
            return conn.execute("pragma user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def make_unready_handler(schema: int | None, failure: str):
    """The add-on's only routes while it could not open its store: /health says why, nothing else works."""

    class Handler(BaseHTTPRequestHandler):
        server_version = f"agent-memory/{mcp.VERSION}"

        def log_message(self, fmt, *args):
            LOG.debug(fmt, *args)

        def do_GET(self):
            ok = urlsplit(self.path).path == "/health"
            body = json.dumps(unready(schema, failure)).encode() if ok else b"database not usable\n"
            self.send_response(200 if ok else 503)
            self.send_header("Content-Type", "application/json" if ok else "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    return Handler


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"agent-memory/{mcp.VERSION}"
        _length = 0  # the POST body length, set by _refusal

        def log_message(self, fmt, *args):
            LOG.debug(fmt, *args)

        # ---------------------------------------------------------------- plumbing
        def _send(self, code: int, body: bytes, ctype: str = "application/json", extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, code: int, doc) -> None:
            self._send(code, json.dumps(doc, ensure_ascii=False).encode())

        def _body(self) -> dict:
            raw = self.rfile.read(self._length) if self._length else b""
            return json.loads(raw or b"{}")

        def _refusal(self, post: bool) -> tuple[int, str] | None:
            """Why a request is refused before authentication, or None. A browser sends `Origin` on every
            cross-site request and no agent client does; a page cannot send JSON cross-site without a preflight."""
            if self.headers.get("Origin") is not None:
                return 403, "cross-site requests are refused"
            if not post:
                return None
            if self.headers.get_content_type() != "application/json":
                return 415, "the body must be application/json"
            try:
                self._length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return 400, "bad Content-Length"
            if self._length < 0:
                return 400, "bad Content-Length"
            if self._length > MAX_BODY:
                return 413, f"the body is over {MAX_BODY} bytes"
            return None

        def _client(self) -> tuple[str, set[str], bool] | None:
            peer = self.client_address[0]
            ident = app.auth.identify(self.headers.get("Authorization"), peer)
            self.declared = mcp.declared_identity(self.headers)
            d = self.declared
            LOG.info(
                "request path=%s client=%s estate_client=%s estate_orch=%s estate_sub=%s",
                urlsplit(self.path).path,
                ident[0] if ident else "-",
                d.get("client", "-"),
                d.get("orch", "-"),
                d.get("sub", "-"),
            )
            if ident is None:
                app.denied += 1
                app.store.audit(peer, "denied", detail=self.path)  # masked whole, then cut, by audit
            return ident

        def _ingress(self) -> bool:
            return self.client_address[0].startswith(INGRESS_NETS) or self.headers.get("X-Ingress-Path") is not None

        def _trusted_ingress(self) -> bool:
            return self.client_address[0] == INGRESS_PEER and bool(self.headers.get("X-Ingress-Path"))

        # ---------------------------------------------------------------- routes
        def do_GET(self):
            app.count_request()
            path = urlsplit(self.path).path
            if path == "/healthz":
                self._send(200, b"ok\n", "text/plain; charset=utf-8")
            elif path == "/health":
                self._send(200, app.health_body())
            elif path in ("/", "/index.html"):
                if not self._ingress():
                    self._send(404, b"not found\n", "text/plain; charset=utf-8")
                    return
                query = parse_qs(urlsplit(self.path).query)
                view = query.get("view", ["overview"])[0]
                if view in ("browse", "computers") and not self._trusted_ingress():
                    self._send(404, b"not found\n", "text/plain; charset=utf-8")
                    return
                if view not in ("overview", "browse", "computers"):
                    self._send(404, b"not found\n", "text/plain; charset=utf-8")
                    return
                html = app.panel_html(forwarded_host(self.headers.get("X-Forwarded-Host")), query if view != "overview" else None)
                if html is None:
                    self._send(400, b"invalid browser filter\n", "text/plain; charset=utf-8")
                    return
                self._send(200, html.encode(), "text/html; charset=utf-8")
            elif path in THEME_FILES and self._ingress():
                name, ctype = THEME_FILES[path]
                self._send(200, (THEME_DIR / name).read_bytes(), ctype)
            elif path in ("/connect", "/connect.ps1", "/disconnect", "/disconnect.ps1"):
                self._installer(path)
            elif path == "/connect.pyz":
                self._send(200, connect.payload(), "application/zip")
            elif path == "/mcp":
                self._send(405, b"", extra={"Allow": "POST"})
            elif path.startswith("/api/"):
                refusal = self._refusal(post=False)
                if refusal:
                    self._json(refusal[0], {"error": refusal[1]})
                    return
                ident = self._client()
                if not ident:
                    self._json(401, {"error": "unknown client"})
                    return
                self._api_get(path, parse_qs(urlsplit(self.path).query), ident)
            else:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def _installer(self, path: str) -> None:
            """The script the pasted command runs. It says nothing about the code: only a claim tries one."""
            host = self.headers.get("Host") or ""
            code = parse_qs(urlsplit(self.path).query).get("code", [""])[0]
            action = path.removeprefix("/").removesuffix(".ps1")
            if not ADDRESS_RE.fullmatch(host) or (action == "connect" and not connect.CODE_RE.fullmatch(code)):
                self._send(400, b"copy the whole command from the Computers page\n", "text/plain; charset=utf-8")
                return
            text = connect.script(path.endswith(".ps1"), f"http://{host}", action, code if action == "connect" else "")
            self._send(200, text.encode(), "text/plain; charset=utf-8")

        def _claim(self) -> None:
            """Trade the one-time code for this computer's own credential."""
            try:
                body = self._body()
                code, name = str(body["code"]), str(body["name"])
            except (ValueError, KeyError, TypeError):
                self._json(400, {"error": "code and name are needed"})
                return
            refused = app.codes.take(code, self.client_address[0])
            if refused:
                app.denied += 1
                app.store.audit(self.client_address[0], "denied", detail="/connect/claim")
                self._json(403, {"error": refused})
                return
            name, token = app.computers.add(name, {c["name"] for c in app.auth.clients})
            app.store.audit(name, "connected", detail=self.client_address[0])
            self._json(200, {"name": name, "token": token})

        def _release(self) -> None:
            """A computer ends its own access, with the credential it ends."""
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            name = app.computers.remove(digest=hashlib.sha256(token.encode()).hexdigest())
            if name:
                app.store.audit(name, "disconnected", detail="on the computer")
            self._json(200 if name else 401, {"disconnected": name})

        def _page_form(self, action: str) -> None:
            """A form on the ingress page. Home Assistant's ingress session cookie is SameSite=Strict, so another
            site cannot post one."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not self._trusted_ingress() or not 0 <= length <= MAX_FORM:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")
                return
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode("utf-8", "replace")).items()}
            done = app.computers_form(action, form)
            self._send(303, b"", extra={"Location": "../?" + urlencode({"view": "computers", **({} if done else {"bad": 1})})})

        def _api_get(self, path: str, q: dict, ident: tuple[str, set[str], bool]) -> None:
            name, scopes, verified = ident
            tool = REST_GET.get(path)
            if tool is None:
                self._json(404, {"error": "no such endpoint"})
                return
            needed = mcp.TOOL_SCOPE[tool]
            if not mcp.permits(scopes, needed):
                self._json(403, {"error": f"client {name!r} lacks the {needed!r} scope"})
                return
            one = {k: v[0] for k, v in q.items()}
            if path == "/api/namespaces":
                self._json(200, app.store.namespaces())
                return
            try:
                self._json(200, mcp.call_tool(app.memory, tool, rest_arguments(path, one), name, app.export_dir, verified, declared=self.declared))
            except (mcp.ToolError, KeyError, ValueError, TypeError) as err:
                self._json(400, {"error": str(err)})

        def do_POST(self):
            app.count_request()
            path = urlsplit(self.path).path
            if path.startswith("/computers/"):
                self._page_form(path.removeprefix("/computers/"))
                return
            refusal = self._refusal(post=True)
            if refusal:
                self._json(refusal[0], {"error": refusal[1]})
                return
            if path == "/connect/claim":
                self._claim()
                return
            if path == "/connect/release":
                self._release()
                return
            ident = self._client()
            if not ident:
                self._json(401, {"error": "unknown client"})
                return
            name, scopes, verified = ident
            try:
                body = self._body()
            except ValueError:
                self._json(400, {"error": "body is not JSON"})
                return
            if path == "/mcp":
                refused = mcp.unsupported_header(self.headers.get("MCP-Protocol-Version"), body)
                if refused:
                    self._json(400, refused)
                    return
                messages = body if isinstance(body, list) else [body]
                replies = [r for r in (mcp.jsonrpc(app.memory, m, name, scopes, app.export_dir, verified, self.declared) for m in messages if isinstance(m, dict)) if r]
                if not replies:
                    self._send(202, b"")
                    return
                self._json(200, replies[0] if len(replies) == 1 and not isinstance(body, list) else replies)
            elif path == "/api/review":
                # It forgets records, so it needs what memory_forget needs.
                if not mcp.permits(scopes, mcp.TOOL_SCOPE["memory_forget"]):
                    self._json(403, {"error": f"client {name!r} lacks the {mcp.TOOL_SCOPE['memory_forget']!r} scope"})
                else:
                    self._json(200, app.reviewer.run(int(body.get("limit") or 500)))
            elif path.startswith("/api/"):
                tool = "memory_" + path[len("/api/") :]
                needed = mcp.TOOL_SCOPE.get(tool)
                if needed is None:
                    self._json(404, {"error": "no such endpoint"})
                elif not mcp.permits(scopes, needed):
                    self._json(403, {"error": f"client {name!r} lacks the {needed!r} scope"})
                else:
                    try:
                        self._json(200, mcp.call_tool(app.memory, tool, body, name, app.export_dir, verified, declared=self.declared))
                    except (mcp.ToolError, KeyError, ValueError, TypeError) as err:
                        self._json(err.status if isinstance(err, mcp.ToolError) else 400, mcp.error_body(err))
            else:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def do_DELETE(self):
            self._send(405, b"", extra={"Allow": "GET, POST"})

    return Handler


def serve(app: App, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(app))
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    return server


def housekeeping(app: App, stop: threading.Event) -> None:
    while not stop.wait(6 * 3600):
        try:
            purged = app.store.purge(int(app.options.get("retention_deleted_days") or 30))
            LOG.info("housekeeping: purged %d, integrity %s", purged, app.store.integrity())
        except Exception:
            LOG.exception("housekeeping failed")


def anchor_sweeps(app: App, stop: threading.Event) -> None:
    hours = float(app.options.get("anchor_sweep_hours") or 6)
    while not stop.wait(hours * 3600):
        try:
            LOG.info("anchor sweep: %s", app.memory.anchor_sweep("anchor-sweep"))
        except Exception:
            LOG.exception("anchor sweep failed")


def candidate_reviews(app: App, stop: threading.Event) -> None:
    """The nightly candidate review at `review_at`, local time."""
    at = review_at(app.options)
    if at == "off":
        return
    while not stop.wait(review.seconds_until(at)):
        try:
            app.reviewer.run()
        except Exception:
            LOG.exception("candidate review failed")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--options", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--service-user", help="Drop to this account before starting the add-on server.")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    options = None
    try:
        options = service_options(args.data, args.options, args.service_user) if args.service_user else load_options(args.options)
        app = App(options, args.data)
    except Exception as err:
        if args.service_user and os.geteuid() == 0:
            raise
        failure = type(err).__name__
        if isinstance(err, SchemaTooNew):
            schema = err.found
            LOG.error("%s; it is left untouched, and /health reports it. Restore the add-on's own backup, or update to the version that wrote it", err)
        else:
            schema = stamped(os.path.join(args.data, "memory.sqlite")) if options is not None or not args.service_user else None
            LOG.exception("the add-on could not start; /health reports it as not ready")
        ThreadingHTTPServer(("0.0.0.0", args.port), make_unready_handler(schema, failure)).serve_forever()
        return 1
    serve(app, args.port)
    stop = threading.Event()
    threading.Thread(target=housekeeping, args=(app, stop), name="housekeeping", daemon=True).start()
    threading.Thread(target=app.worker.loop, args=(stop,), name="enrichment", daemon=True).start()
    threading.Thread(target=anchor_sweeps, args=(app, stop), name="anchors", daemon=True).start()
    threading.Thread(target=candidate_reviews, args=(app, stop), name="review", daemon=True).start()
    if app.indexer:
        threading.Thread(target=app.indexer.loop, args=(stop,), name="embeddings", daemon=True).start()
    embedding = f"{app.encoder.model} at {app.encoder.base}" if app.encoder else "off"
    LOG.info("agent-memory %s serving on :%d, fts5 %s, %d clients, %d records, embeddings %s", mcp.VERSION, args.port, app.store.fts, len(app.auth.clients), app.store.stats()["memories"], embedding)
    for name, token in app.issued.items():
        for line in token_notice(name, token):
            LOG.info("%s", line)
    if not app.auth.clients and not app.computers.rows():
        LOG.info("no computer is connected yet: open the Memory page in the sidebar, then Computers")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
