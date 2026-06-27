"""Thin client for the Sentry REST API.

This module deliberately has NO GTK or StreamController imports so it stays
pure and unit-testable. Network calls use only the Python standard library
(urllib), so the plugin has no third-party dependencies.

Unlike GitHub (which ships a ubiquitous `gh` CLI we can lean on for auth),
Sentry has no such tool, so we talk to the HTTP API directly with a bearer
token. The token / org / base URL are resolved, in order, from:

  1. Explicit values passed in (the plugin's global settings, edited in the UI).
  2. Environment variables ``SENTRY_AUTH_TOKEN`` / ``SENTRY_ORG`` /
     ``SENTRY_URL`` (the same names ``sentry-cli`` honours).
  3. ``~/.sentryclirc`` (the ``sentry-cli`` config file: ``[auth] token`` and
     ``[defaults] org`` / ``url``).

Resolving from the environment / rc file lets power users keep their token out
of StreamController's settings.json entirely, mirroring the GitHub plugin's
"reuse the auth you already have" philosophy.

StreamController runs inside a flatpak sandbox, so the host environment and the
host home directory are reached via ``flatpak-spawn --host``. HTTP itself works
directly from the sandbox (network is allowed); only the env/file reads need
the host.

Counts come from the organization ``issues-count`` endpoint, which returns just
the total (capped at 100) for a search query without fetching any issue rows —
by far the cheapest way to count.
"""

import configparser
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

try:
    from loguru import logger as log
except Exception:  # pragma: no cover - loguru always present inside the app
    import logging

    class _LogShim:
        """Adapt loguru-style "{}" calls to stdlib logging (used only when
        loguru is missing, e.g. standalone tests)."""
        def __init__(self):
            self._log = logging.getLogger("sentry")

        @staticmethod
        def _fmt(msg, args):
            try:
                return msg.format(*args)
            except Exception:
                return msg

        def warning(self, msg, *a):
            self._log.warning(self._fmt(msg, a))

        def error(self, msg, *a):
            self._log.error(self._fmt(msg, a))

        def exception(self, msg, *a):
            self._log.error(self._fmt(msg, a))

    log = _LogShim()


# Network timeouts (seconds). The API is remote, so give reads a generous
# budget; resolving config off the host is local and quick.
HTTP_TIMEOUT = 10
HOST_TIMEOUT = 5

# The issues-count endpoint caps its total here; anything >= this is "lots".
ISSUES_COUNT_MAX = 100

DEFAULT_BASE_URL = "https://sentry.io"


class RateLimitError(Exception):
    """Raised when an API call is rejected for rate limiting (HTTP 429).

    Carries the epoch (seconds) when the limit is expected to reset, so the UI
    can show a countdown and callers can stop polling until then.
    """
    def __init__(self, reset_epoch: float):
        super().__init__("sentry api rate limited")
        self.reset_epoch = reset_epoch


class AuthError(Exception):
    """Raised when an API call is rejected for bad/missing credentials (401/403)."""


class SentryBackend:
    def __init__(self):
        # The flatpak sandbox always has /.flatpak-info; the host does not.
        self._sandboxed = os.path.exists("/.flatpak-info")
        # Host-derived config (env + ~/.sentryclirc) is cached briefly so we
        # don't shell out to the host on every count.
        self._host_cfg = None
        self._host_cfg_ts = 0.0
        self._host_cfg_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Host environment / rc-file access (for config fallback)
    # ------------------------------------------------------------------ #
    def _host_run(self, args: list) -> Optional[str]:
        """Run a command on the host (or locally outside the sandbox) and
        return its stdout, or None on any failure."""
        if self._sandboxed:
            cmd = ["flatpak-spawn", "--host", "--directory=/", *args]
        else:
            exe = shutil.which(args[0]) or args[0]
            cmd = [exe, *args[1:]]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=HOST_TIMEOUT
            )
            return proc.stdout if proc.returncode == 0 else None
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None

    def _read_host_env(self, name: str) -> str:
        if not self._sandboxed:
            return os.environ.get(name, "") or ""
        out = self._host_run(["printenv", name])
        return (out or "").strip()

    def _read_host_rc(self) -> dict:
        """Parse the host's ~/.sentryclirc into {token, org, url}."""
        if self._sandboxed:
            raw = self._host_run(["sh", "-c", 'cat "$HOME/.sentryclirc" 2>/dev/null'])
        else:
            path = os.path.expanduser("~/.sentryclirc")
            try:
                with open(path, "r") as f:
                    raw = f.read()
            except OSError:
                raw = None
        if not raw:
            return {}
        parser = configparser.ConfigParser()
        try:
            parser.read_string(raw)
        except configparser.Error:
            return {}
        return {
            "token": parser.get("auth", "token", fallback="").strip(),
            "org": parser.get("defaults", "org", fallback="").strip(),
            "url": parser.get("defaults", "url", fallback="").strip(),
        }

    def _host_config(self) -> dict:
        """Cached {token, org, url} resolved from env vars then ~/.sentryclirc."""
        now = time.monotonic()
        with self._host_cfg_lock:
            if self._host_cfg is not None and (now - self._host_cfg_ts) < 30.0:
                return self._host_cfg
        rc = self._read_host_rc()
        cfg = {
            "token": self._read_host_env("SENTRY_AUTH_TOKEN") or rc.get("token", ""),
            "org": self._read_host_env("SENTRY_ORG") or rc.get("org", ""),
            "url": self._read_host_env("SENTRY_URL") or rc.get("url", ""),
        }
        with self._host_cfg_lock:
            self._host_cfg = cfg
            self._host_cfg_ts = time.monotonic()
        return cfg

    def resolve_config(self, org: str = "", token: str = "", url: str = "") -> dict:
        """Merge explicit settings with the host fallback. Returns a dict with
        ``org``, ``token`` and a normalized ``url`` (no trailing slash)."""
        org = (org or "").strip()
        token = (token or "").strip()
        url = (url or "").strip()
        if not (org and token and url):
            host = self._host_config()
            org = org or host.get("org", "")
            token = token or host.get("token", "")
            url = url or host.get("url", "")
        url = (url or DEFAULT_BASE_URL).rstrip("/")
        return {"org": org, "token": token, "url": url}

    def invalidate_host_config(self):
        with self._host_cfg_lock:
            self._host_cfg = None

    # ------------------------------------------------------------------ #
    # Low-level HTTP
    # ------------------------------------------------------------------ #
    def _api_get(self, base_url: str, path: str, token: str, params=None,
                 timeout: int = HTTP_TIMEOUT):
        """GET an API path and return parsed JSON.

        ``path`` is relative to ``{base_url}/api/0/``. ``params`` is a list of
        (key, value) pairs (so repeated keys like ``project`` work) or a dict.
        Raises RateLimitError / AuthError on 429 / 401-403; returns None on any
        other failure.
        """
        if not token:
            raise AuthError("no auth token configured")
        query = ""
        if params:
            items = params.items() if isinstance(params, dict) else params
            query = "?" + urllib.parse.urlencode(list(items))
        url = f"{base_url}/api/0/{path.lstrip('/')}{query}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
            return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise RateLimitError(self._retry_after(e)) from e
            if e.code in (401, 403):
                raise AuthError(f"http {e.code}") from e
            log.warning("[sentry] GET {} -> http {}", path, e.code)
            return None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            log.error("[sentry] GET {} -> {}", path, e)
            return None

    @staticmethod
    def _retry_after(err: urllib.error.HTTPError) -> float:
        """Epoch when a 429 is expected to clear, from Retry-After / Sentry
        rate-limit headers. Falls back to 60s out."""
        hdr = err.headers or {}
        for name in ("Retry-After", "x-sentry-rate-limit-reset"):
            val = hdr.get(name)
            if not val:
                continue
            try:
                num = float(val)
            except (ValueError, TypeError):
                continue
            # Retry-After is a delta; the Sentry reset header is also a delta
            # (seconds remaining) in practice. Treat both as seconds-from-now.
            return time.time() + max(0.0, num)
        return time.time() + 60

    # ------------------------------------------------------------------ #
    # Read operations
    # ------------------------------------------------------------------ #
    def auth_ok(self, org: str, token: str, base_url: str) -> bool:
        """True if the token can read the organization. Used to tell a missing/
        bad credential apart from a transient fetch failure."""
        if not (org and token):
            return False
        data = self._api_get(base_url, f"organizations/{org}/", token,
                             timeout=HOST_TIMEOUT)
        return bool(data)

    def project_id(self, org: str, slug: str, token: str, base_url: str):
        """Numeric id for a project slug, or None on failure."""
        if not (org and slug):
            return None
        data = self._api_get(base_url, f"projects/{org}/{slug}/", token,
                             timeout=HOST_TIMEOUT)
        if not data:
            return None
        pid = data.get("id")
        return str(pid) if pid is not None else None

    def list_projects(self, org: str, token: str, base_url: str):
        """List of (slug, id) for the org's projects (first page), or None."""
        if not org:
            return None
        data = self._api_get(base_url, f"organizations/{org}/projects/", token,
                             params=[("per_page", "100")])
        if not isinstance(data, list):
            return None
        return [(p.get("slug"), str(p.get("id"))) for p in data if p.get("slug")]

    def issue_count(self, org: str, query: str, token: str, base_url: str,
                    project: str = "-1", environments=None, stats_period: str = ""):
        """Number of issues matching ``query`` in the org, capped at
        ISSUES_COUNT_MAX. ``project`` is a numeric id or "-1" (all). Returns
        None on any failure.

        Uses the org ``issues-count`` endpoint, which returns only the total
        (no issue rows) for one or more queries.
        """
        if not org:
            return None
        params = [("query", query or ""), ("project", project or "-1")]
        for env in (environments or []):
            env = (env or "").strip()
            if env:
                params.append(("environment", env))
        if stats_period:
            params.append(("statsPeriod", stats_period))
        data = self._api_get(base_url, f"organizations/{org}/issues-count/",
                             token, params=params)
        if not isinstance(data, dict) or not data:
            return None
        # The endpoint echoes each query as a key; we sent exactly one.
        try:
            return int(next(iter(data.values())))
        except (StopIteration, ValueError, TypeError):
            return None

    # ------------------------------------------------------------------ #
    # Side effects
    # ------------------------------------------------------------------ #
    def open_in_browser(self, url: str) -> None:
        """Open ``url`` in the host's default browser; fire-and-forget."""
        if not url:
            return

        def worker():
            if self._sandboxed:
                cmd = ["flatpak-spawn", "--host", "--directory=/", "xdg-open", url]
            else:
                cmd = [shutil.which("xdg-open") or "xdg-open", url]
            try:
                subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            except Exception as e:  # never let a browser launch crash a key press
                log.error("[sentry] open_in_browser failed: {}", e)

        threading.Thread(target=worker, daemon=True).start()
