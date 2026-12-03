"""The ingress page: the data it counts and the cards it draws."""

from __future__ import annotations

import datetime as dt
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent_memory"))
import page
import server as srv
from test_memory import NS, OPTIONS, call, rec


@pytest.fixture
def panel_http(tmp_path):
    app = srv.App(OPTIONS, str(tmp_path))
    server = srv.serve(app, 0, host="127.0.0.1")
    yield f"http://127.0.0.1:{server.server_address[1]}", app
    server.shutdown()


NOW = dt.datetime(2026, 10, 2, 23, 30, tzinfo=dt.UTC)

HEALTH = {
    "status": "ok",
    "uptime_s": 66105,
    "records": 142,
    "candidates": 59,
    "namespaces": 14,
    "fts5": True,
    "db_bytes": 1196032,
    "jobs": {"done": 69, "failed": 2},
    "enrichment": {
        "configured": True,
        "api": "openai",
        "model": "memory-model",
        "ollama": "available",
        "servers": [
            {"url": "http://router.example:8789/v1", "tier": 0, "live": True, "in_flight": 0},
            {"url": "http://192.0.2.2:8080/v1", "tier": 1, "live": True, "in_flight": 1},
            {"url": "http://192.0.2.20:8080/v1", "tier": 1, "live": False, "in_flight": 0},
        ],
        "prompt": "extract-v1",
        "queued": 0,
        "oldest": None,
        "processed": 1,
        "failed": 0,
    },
    "embeddings": {"encoder": "available", "model": "qwen3-emb-0.6b", "snapshot": "97b0c614be4d", "records": 140, "current": 140, "refused": 0, "error": None},
    "anchor_sweep": {"checked": 3, "missing": 0, "filed": 0, "entities": 4101, "at": "2026-10-02T23:24:48"},
    "candidate_review": {
        "at": "2026-10-02T05:55:11+00:00",
        "version": "review-v1",
        "reviewed": 4,
        "expired": 2,
        "forgotten": {"duplicate": 1, "session-state": 0},
        "kept": 3,
        "failed": 0,
        "servers": {"http://router.example:8789/v1": 4},
        "error": None,
        "seconds": 9.9,
        "review_at": "03:00",
    },
    "requests": 1730,
    "denied": 0,
    "clients": ["desktop", "claude-code", "codex"],
}

COUNTS = {
    "namespaces": {NS: {"status": {"active": 20, "candidate": 9}, "last": "2026-10-02T22:30:00+00:00"}, "global": {"status": {"active": 3}, "last": "2026-09-30T10:00:00+00:00"}},
    "types": {"constraint": {"active": 12, "candidate": 2}, "session-summary": {"candidate": 7, "superseded": 3}, "architectural-decision": {"active": 11}},
    "hours": {"2026-10-02T22": 40, "2026-10-02T23": 12},
    "actions": {"search": 30, "bootstrap": 10, "store": 8, "get": 4, "session_close": 3, "update": 2, "forget": 1, "export": 1},
    "clients": {"claude-code": 48, "codex": 11},
    "searches": {"total": 30, "hits": 24},
}

AUDIT = [{"seq": 2, "at": "2026-10-02T23:20:00+00:00", "client": "claude-code", "action": "search", "namespace": NS, "record_id": "", "detail": "<b>kiosk</b>"}]


def data(**over):
    d = {"now": NOW, "health": HEALTH, "counts": COUNTS, "audit": AUDIT}
    d.update(over)
    return d


def test_page_draws_every_card_from_live_shaped_data():
    out = page.render(data())
    for title in ("Record composition", "Largest namespaces", "Audit, last 24 h", "Model health", "Maintenance"):
        assert title in out
    assert "Overview" in out and "Browse records" in out and "Stored records" in out
    assert 'href="?view=browse&amp;status=candidate"' in out
    assert 'href="?view=browse&amp;kind=constraint"' in out
    assert 'aria-label="active 23, candidate 9, superseded 3"' in out
    assert 'title="active: 23"><b class="f-cyan"' in out
    assert 'title="candidate: 9"><b class="f-warn"' in out
    assert 'title="superseded: 3"><b class="f-unk"' in out
    assert "2 of 3 live" in out  # the model servers tile counts live servers
    assert "1 in flight" in out and "tier 0" in out
    assert "searches that found records" in out and "24 of 30" in out
    assert "vectors current" in out and "140 of 140" in out
    assert "forgotten, duplicate" in out and "expired" in out and "next at 03:00" in out
    assert "3 anchors checked" in out and "4101 entities" in out
    assert "architectural decision" in out  # type names read as words
    assert "59 rows" in out  # 24 h total in the audit card's corner
    assert "other <b>2</b>" in out  # actions past the top six are folded


THEME_DIR = Path(__file__).resolve().parent.parent / "agent_memory" / "airgap-theme"


def test_the_page_links_the_vendored_theme_before_its_own_styles():
    # `theme-sync check agent_memory/airgap-theme` proves the copy is byte-identical to the pinned theme.
    out = page.render(data())
    assert out.index('href="airgap-theme/theme.css"') < out.index("<style>")
    assert 'src="airgap-theme/theme.js"' in out
    # a text-only toggle: theme.js names the next of dark, light and Home Assistant default in it
    assert "data-theme-toggle>Light theme</button>" in out
    for name in ("theme.css", "theme.js"):
        assert (THEME_DIR / name).read_text(encoding="utf-8").startswith("/* airgap-theme 1."), name
    assert '[data-theme="default"]' in (THEME_DIR / "theme.css").read_text(encoding="utf-8")


def test_the_theme_files_are_served_to_the_ingress_only(panel_http):
    base, _ = panel_http
    for path, ctype in (("/airgap-theme/theme.css", "text/css"), ("/airgap-theme/theme.js", "text/javascript")):
        req = urllib.request.Request(base + path, headers={"X-Ingress-Path": "/api/hassio_ingress/x"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200 and resp.headers["Content-Type"].startswith(ctype)
            assert resp.read() == (THEME_DIR / path.rsplit("/", 1)[1]).read_bytes()
        assert call(base, path)[0] == 404, "a caller without the ingress header gets nothing"


def test_hour_columns_carry_their_count_and_the_busiest_hour():
    out = page.render(data())
    assert "busiest hour 40" in out
    assert ": 40 audit rows</title>" in out and ": 12 audit rows</title>" in out
    assert out.count("<rect") == 24 + 2  # a hover target per hour, a column per hour with calls


def test_colours_in_svg_go_through_style():
    out = page.render(data())
    assert 'fill="var(' not in out and 'stroke="var(' not in out
    assert 'style="fill:var(--cyan)"' in out


def test_denied_calls_and_a_dead_encoder_are_flagged():
    h = {**HEALTH, "denied": 2, "embeddings": {**HEALTH["embeddings"], "encoder": "unavailable", "error": "connection refused"}}
    out = page.render(data(health=h))
    assert "Memory service needs attention" in out
    assert "Needs attention" in out
    assert "connection refused" in out
    assert 'class="v t-bad">Unavailable' in out
    healthy = {**HEALTH, "enrichment": {**HEALTH["enrichment"], "servers": [{**s, "live": True} for s in HEALTH["enrichment"]["servers"]]}}
    assert "Memory service operational" in page.render(data(health=healthy))


def test_stale_vectors_use_attention_colour():
    h = {**HEALTH, "embeddings": {**HEALTH["embeddings"], "current": 126}}
    assert 'class="v t-warn">90%' in page.render(data(health=h))


def test_values_are_escaped():
    out = page.render(data(counts={**COUNTS, "namespaces": {"<script>x</script>": {"status": {"active": 1}, "last": ""}}}))
    assert "<script>x</script>" not in out and "&lt;script&gt;" in out
    assert "<b>kiosk</b>" not in out


def test_empty_store_draws_empty_states():
    empty = {"namespaces": {}, "types": {}, "hours": {}, "actions": {}, "clients": {}, "searches": {"total": 0, "hits": 0}}
    h = {**HEALTH, "enrichment": {"configured": False}, "embeddings": {"encoder": "off"}, "candidate_review": {"review_at": "03:00"}, "anchor_sweep": {"at": None}}
    out = page.render(data(counts=empty, audit=[], health=h))
    assert out.count("Nothing stored yet.") == 2
    assert "No audit rows yet." in out and "busiest hour 0" in out
    assert "Off: no model server configured" in out and "search is full-text only" in out
    assert "No run yet; next at 03:00." in out and "No sweep yet." in out
    assert "<b>-</b>" in out  # the search ring with nothing to count


def test_counts_split_status_and_type_and_keep_to_the_window(panel_http):
    base, app = panel_http
    app.memory.store_record(rec(), "desk")
    app.store.store(rec(title="Candidate fact", content="Something a session found.", status="candidate", type="repository-fact"), "desk")
    app.store.db.execute("insert into audit(at, client, action) values (?,?,?)", ("2026-01-01T00:00:00+00:00", "old", "search"))
    app.memory.search(NS, "restarts")
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    c = app.store.panel_counts(since)
    assert c["namespaces"][NS]["status"] == {"active": 1, "candidate": 1}
    assert c["types"] == {"constraint": {"active": 1}, "repository-fact": {"candidate": 1}}
    assert "old" not in c["clients"]  # older than the window
    assert c["searches"]["total"] >= 1
    s, html_page = call(base, "/", headers={"X-Ingress-Path": "/api/hassio_ingress/x"})
    assert s == 200 and "Largest namespaces" in html_page and NS in html_page


def test_the_unused_card_waits_for_its_window_then_lists_records():
    waiting = {"days": 30, "counting_since": "2026-10-01T12:00:00+00:00", "complete": False, "count": 0, "records": []}
    out = page.render(data(unused=waiting))
    assert "<i></i>Unused records<" in out and "the list starts 2026-10-31" in out
    row = {
        "id": "aaaaaaaa-0000-4000-8000-000000000001",
        "namespace": NS,
        "type": "repository-fact",
        "title": "<b>Old</b> fact",
        "created_at": "2026-08-01T00:00:00+00:00",
        "returned": 0,
        "fetched": 0,
        "last_returned_at": None,
    }
    out = page.render(data(unused={**waiting, "complete": True, "count": 3, "records": [row]}))
    assert "3 active record(s) older than 30 days" in out and "aaaaaaaa<" in out and "repository fact" in out
    assert "2 more not listed." in out and "<b>Old</b>" not in out
    none = page.render(data(unused={**waiting, "complete": True}))
    assert "Every active record older than 30 days was returned" in none
    assert "Unused records" not in page.render(data()), "no card without the data"


def test_the_panel_carries_the_unused_list(panel_http):
    base, app = panel_http
    assert app.panel_data()["unused"]["complete"] is False
    s, html_page = call(base, "/", headers={"X-Ingress-Path": "/api/hassio_ingress/x"})
    assert s == 200 and "<i></i>Unused records<" in html_page


def test_the_overview_uses_the_health_sample_for_its_time_windows(panel_http, monkeypatch):
    _, app = panel_http
    health = {**app.health(), "checked_at": NOW.isoformat()}
    counts, unused = app.store.panel_counts, app.store.unused_at

    def counts_at(since):
        assert since == (NOW - dt.timedelta(hours=24)).isoformat(timespec="seconds")
        return counts(since)

    def unused_at(now):
        assert now == NOW
        return unused(now)

    monkeypatch.setattr(app.store, "panel_counts", counts_at)
    monkeypatch.setattr(app.store, "unused_at", unused_at)
    assert app.panel_data(health=health)["now"] == NOW


def test_record_browser_is_read_only_filtered_and_escaped(panel_http, monkeypatch):
    base, app = panel_http
    active = app.store.store(rec(title="<b>Router</b> restarts", content="Check the gateway before restarting."), "desk")
    candidate = app.store.store(rec(title="Candidate gateway", content="A gateway observation.", status="candidate"), "desk")
    before = app.store.db.execute("select count(*) from audit").fetchone()[0]
    assert call(base, "/?view=browse", headers={"X-Ingress-Path": "/api/hassio_ingress/x"})[0] == 404
    monkeypatch.setattr(srv, "INGRESS_PEER", "127.0.0.1")
    assert call(base, "/?view=browse")[0] == 404  # the proxy path must also be present
    headers = {"X-Ingress-Path": "/api/hassio_ingress/x"}
    status, browser = call(base, "/?view=browse&status=active&query=router", headers=headers)
    assert status == 200 and "Record browser" in browser
    assert "&lt;b&gt;Router&lt;/b&gt; restarts" in browser and "<b>Router</b>" not in browser
    assert active["id"][:8] in browser and candidate["id"][:8] not in browser
    assert "Candidate gateway" not in browser
    assert "Revision" in browser and "read only" in browser
    assert app.store.db.execute("select count(*) from audit").fetchone()[0] == before
    assert app.store.db.execute("select count(*) from usage").fetchone()[0] == 0


def test_record_browser_rejects_invalid_filters_and_bounds(panel_http, monkeypatch):
    base, _ = panel_http
    monkeypatch.setattr(srv, "INGRESS_PEER", "127.0.0.1")
    headers = {"X-Ingress-Path": "/api/hassio_ingress/x"}
    for path in ("/?view=browse&status=deleted", "/?view=browse&page=0", "/?view=browse&page=wat", "/?view=browse&query=" + "x" * 121):
        assert call(base, path, headers=headers)[0] == 400
