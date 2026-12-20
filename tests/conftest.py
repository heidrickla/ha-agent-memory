"""Shared fixtures for the test suite."""

from http.server import ThreadingHTTPServer

import pytest


@pytest.fixture(autouse=True)
def short_http_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    # shutdown() waits for the selector in serve_forever(). Keep the real HTTP
    # server and use a shorter idle poll for both the app and model test servers.
    serve_forever = ThreadingHTTPServer.serve_forever

    def serve_with_short_poll(server: ThreadingHTTPServer, poll_interval: float = 0.01) -> None:
        serve_forever(server, poll_interval)

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", serve_with_short_poll)
