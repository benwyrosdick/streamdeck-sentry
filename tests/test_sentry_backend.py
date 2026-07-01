"""Unit tests for the pure Sentry backend (no GTK, no network, no host access).

The action classes import gi/GTK and can't run in CI, so only
``backend.sentry_backend`` is exercised. The network seam is
``urllib.request.urlopen`` inside ``_api_get``; host-config reads go through
``_read_host_rc`` / ``_host_config``. Both are stubbed/monkeypatched so the
suite is fully hermetic.
"""
import io
import time
import urllib.error
import urllib.request

import pytest

from backend.sentry_backend import (
    SentryBackend,
    RateLimitError,
    AuthError,
    DEFAULT_BASE_URL,
)


@pytest.fixture
def backend():
    b = SentryBackend()
    b._sandboxed = False
    # Hermetic host config: no env vars, no ~/.sentryclirc.
    b._host_config = lambda: {"token": "", "org": "", "url": ""}
    return b


# --- resolve_config ------------------------------------------------------- #
def test_resolve_config_explicit_wins_and_normalizes_url(backend):
    cfg = backend.resolve_config(org="acme", token="tok", url="https://s.example.com/")
    assert cfg == {"org": "acme", "token": "tok", "url": "https://s.example.com"}


def test_resolve_config_defaults_base_url(backend):
    cfg = backend.resolve_config(org="acme", token="tok", url="")
    assert cfg["url"] == DEFAULT_BASE_URL


def test_resolve_config_falls_back_to_host(backend):
    backend._host_config = lambda: {
        "token": "htok", "org": "horg", "url": "https://host.example.com",
    }
    assert backend.resolve_config() == {
        "org": "horg", "token": "htok", "url": "https://host.example.com",
    }


# --- ~/.sentryclirc parsing ---------------------------------------------- #
def test_read_host_rc_parses_ini(backend):
    backend._sandboxed = True
    backend._host_run = lambda args: (
        "[auth]\ntoken=rc-token\n[defaults]\norg=rc-org\nurl=https://rc.example.com\n"
    )
    assert backend._read_host_rc() == {
        "token": "rc-token", "org": "rc-org", "url": "https://rc.example.com",
    }


# --- issue_count --------------------------------------------------------- #
def test_issue_count_builds_params_and_parses(backend):
    captured = {}

    def fake_get(base_url, path, token, params=None, timeout=10):
        captured["path"] = path
        captured["params"] = params
        return {"is:unresolved firstSeen:-24h": 7}

    backend._api_get = fake_get
    n = backend.issue_count(
        "acme", "is:unresolved firstSeen:-24h", "tok", "https://sentry.io",
        project="123", environments=["production", "staging"], stats_period="14d",
    )
    assert n == 7
    assert captured["path"] == "organizations/acme/issues-count/"
    p = captured["params"]
    assert ("query", "is:unresolved firstSeen:-24h") in p
    assert ("project", "123") in p
    assert ("environment", "production") in p
    assert ("environment", "staging") in p
    assert ("statsPeriod", "14d") in p


def test_issue_count_returns_endpoint_total(backend):
    # The endpoint caps its own total at 100; the backend returns it verbatim
    # (the "100+" label is applied by the action layer).
    backend._api_get = lambda *a, **k: {"q": 100}
    assert backend.issue_count("acme", "q", "tok", "https://sentry.io") == 100


def test_issue_count_none_on_bad_response(backend):
    backend._api_get = lambda *a, **k: None
    assert backend.issue_count("acme", "q", "tok", "https://sentry.io") is None


# --- project_id ---------------------------------------------------------- #
def test_project_id_resolves_slug(backend):
    backend._api_get = lambda *a, **k: {"id": 456, "slug": "web"}
    assert backend.project_id("acme", "web", "tok", "https://sentry.io") == "456"


# --- _retry_after -------------------------------------------------------- #
def test_retry_after_uses_header_delta(backend):
    err = urllib.error.HTTPError("u", 429, "rl", {"Retry-After": "30"}, io.BytesIO(b""))
    delta = backend._retry_after(err) - time.time()
    assert 25 < delta <= 31


def test_retry_after_defaults_when_missing(backend):
    err = urllib.error.HTTPError("u", 429, "rl", {}, io.BytesIO(b""))
    delta = backend._retry_after(err) - time.time()
    assert 55 < delta <= 61


# --- _api_get error mapping ---------------------------------------------- #
def _raise_http(code, headers=None):
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            getattr(req, "full_url", "u"), code, "err", headers or {}, io.BytesIO(b"")
        )
    return boom


def test_api_get_no_token_raises_auth(backend):
    with pytest.raises(AuthError):
        backend._api_get("https://sentry.io", "organizations/acme/", "")


def test_api_get_401_raises_auth(backend, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _raise_http(401))
    with pytest.raises(AuthError):
        backend._api_get("https://sentry.io", "organizations/acme/", "tok")


def test_api_get_429_raises_rate_limit(backend, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _raise_http(429, {"Retry-After": "5"}))
    with pytest.raises(RateLimitError) as ei:
        backend._api_get("https://sentry.io", "organizations/acme/", "tok")
    assert ei.value.reset_epoch > time.time()


def test_api_get_500_returns_none(backend, monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", _raise_http(500))
    assert backend._api_get("https://sentry.io", "organizations/acme/", "tok") is None
