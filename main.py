# Import StreamController modules
from src.backend.PluginManager.PluginBase import PluginBase
from src.backend.PluginManager.ActionHolder import ActionHolder
from src.backend.PluginManager.ActionInputSupport import ActionInputSupport
from src.backend.DeckManagement.InputIdentifier import Input

import time
import threading

# Relative imports anchor every module to this plugin's package. Absolute
# top-level names like `actions`/`backend` would collide with the identically
# named packages other installed plugins register in sys.modules.
from .backend.sentry_backend import SentryBackend, RateLimitError, AuthError

from .actions.IssueCount.IssueCount import IssueCount


class SentryPlugin(PluginBase):
    def __init__(self):
        super().__init__()

        self.lm = self.locale_manager
        self.backend = SentryBackend()

        # Generic async value cache. Every backend read hits the network, so it
        # must never run on the UI thread: getters return the cached value
        # immediately and refresh in the background. Keyed by an opaque string
        # so unrelated buttons don't clobber each other and identical ones share
        # a single fetch. Cached values include None (failure) so a broken
        # endpoint isn't hammered every tick.
        self._cache = {}           # key -> {"value": Any, "ts": float}
        self._inflight = set()     # keys with a fetch currently running
        self._cache_lock = threading.Lock()

        # When Sentry rate-limits us, all polling is suspended until this epoch
        # (seconds) so we stop hammering the API; the actions render a countdown
        # to it. 0.0 means "not rate limited".
        self._rate_limit_until = 0.0
        self._rate_limit_lock = threading.Lock()

        # Register actions
        self.issue_count_holder = ActionHolder(
            plugin_base=self,
            action_base=IssueCount,
            action_id_suffix="IssueCount",
            action_name=self.lm.get("actions.issue-count.name"),
            action_support={
                Input.Key: ActionInputSupport.SUPPORTED,
                Input.Dial: ActionInputSupport.UNTESTED,
                Input.Touchscreen: ActionInputSupport.UNTESTED,
            },
        )
        self.add_action_holder(self.issue_count_holder)

        # Register plugin
        self.register(
            plugin_name=self.lm.get("plugin.name"),
            github_repo="https://github.com/benwyrosdick/streamdeck-sentry",
            plugin_version="1.0.0",
            app_version="1.5.0-beta.14",
        )

    # ------------------------------------------------------------------ #
    # Connection config (plugin-global: shared by every button)
    # ------------------------------------------------------------------ #
    def get_connection(self) -> dict:
        """Resolved {org, token, url}: the plugin's global settings, falling
        back to SENTRY_* env vars / ~/.sentryclirc inside the backend."""
        s = self.get_settings() or {}
        return self.backend.resolve_config(
            org=s.get("org", ""), token=s.get("token", ""), url=s.get("url", "")
        )

    def set_connection(self, org=None, token=None, url=None):
        s = self.get_settings() or {}
        if org is not None:
            s["org"] = org
        if token is not None:
            s["token"] = token
        if url is not None:
            s["url"] = url
        self.set_settings(s)
        # Force the next read to re-resolve (e.g. token just changed).
        self.backend.invalidate_host_config()
        with self._cache_lock:
            self._cache.clear()

    # ------------------------------------------------------------------ #
    # Generic asynchronous, cached reads
    # ------------------------------------------------------------------ #
    def _get_async(self, key: str, fetcher, max_age: float):
        """Return the cached value for `key` (or None), refreshing in the
        background when missing or older than max_age. Never blocks.

        While rate limited, no new fetches are started — the last cached value
        (if any) is returned and polling effectively pauses until the reset."""
        if self.rate_limited_until() is not None:
            with self._cache_lock:
                entry = self._cache.get(key)
            return entry["value"] if entry else None

        now = time.monotonic()
        with self._cache_lock:
            entry = self._cache.get(key)
            fresh = entry is not None and (now - entry["ts"]) < max_age
            if not fresh and key not in self._inflight:
                self._inflight.add(key)
                threading.Thread(
                    target=self._refresh, args=(key, fetcher), daemon=True
                ).start()
            return entry["value"] if entry else None

    def _refresh(self, key: str, fetcher):
        try:
            value = fetcher()
        except RateLimitError as e:
            # Suspend all polling until the reset; leave the cached value (and
            # its stale timestamp) untouched so we re-fetch once the limit lifts.
            self._note_rate_limited(e.reset_epoch)
            with self._cache_lock:
                self._inflight.discard(key)
            return
        except AuthError:
            value = False  # an explicit "credentials rejected" sentinel
        except Exception:
            value = None
        with self._cache_lock:
            prev = self._cache.get(key)
            if value is None and prev is not None and prev.get("value") is not None:
                # Transient failure (timeout, flaky network, etc.): keep the
                # last good value on screen instead of blanking it. Reset the
                # timestamp so we back off one max_age window before retrying.
                self._cache[key] = {"value": prev["value"], "ts": time.monotonic()}
            else:
                self._cache[key] = {"value": value, "ts": time.monotonic()}
            self._inflight.discard(key)

    def invalidate(self, key: str):
        """Drop a cached value so the next read re-fetches."""
        with self._cache_lock:
            self._cache.pop(key, None)

    # ------------------------------------------------------------------ #
    # Rate-limit state
    # ------------------------------------------------------------------ #
    def _note_rate_limited(self, reset_epoch: float):
        """Record that we're rate limited until `reset_epoch` (epoch seconds)."""
        with self._rate_limit_lock:
            self._rate_limit_until = max(self._rate_limit_until, reset_epoch or 0.0)

    def rate_limited_until(self):
        """Epoch seconds when the rate limit resets, or None if not limited."""
        with self._rate_limit_lock:
            until = self._rate_limit_until
        if until and time.time() < until:
            return until
        return None

    # ------------------------------------------------------------------ #
    # Typed wrappers used by the actions
    # ------------------------------------------------------------------ #
    @staticmethod
    def _fp(token: str) -> str:
        """Short, non-secret fingerprint of a token so cache keys for different
        credentials never collide (without storing the token in the key)."""
        return token[-6:] if token else ""

    def get_auth_ok(self, conn: dict, max_age: float = 300.0):
        """Cached credential check. True/False, or None until first check."""
        org, token, url = conn["org"], conn["token"], conn["url"]
        if not (org and token):
            return False
        key = f"auth\x00{url}\x00{org}\x00{self._fp(token)}"
        return self._get_async(
            key, lambda: self.backend.auth_ok(org, token, url), max_age
        )

    def get_project_id(self, conn: dict, slug: str, max_age: float = 3600.0):
        """Cached slug -> numeric project id. None until resolved / on failure."""
        org, token, url = conn["org"], conn["token"], conn["url"]
        if not (org and slug):
            return None
        key = f"proj\x00{url}\x00{org}\x00{slug}\x00{self._fp(token)}"
        return self._get_async(
            key, lambda: self.backend.project_id(org, slug, token, url), max_age
        )

    @staticmethod
    def count_key(conn: dict, query: str, project: str, environments, stats_period: str) -> str:
        envs = ",".join(environments or [])
        return (
            f"count\x00{conn['url']}\x00{conn['org']}\x00{project}\x00"
            f"{query}\x00{envs}\x00{stats_period}\x00{SentryPlugin._fp(conn['token'])}"
        )

    def get_count(self, conn: dict, query: str, project: str = "-1",
                  environments=None, stats_period: str = "", max_age: float = 45.0):
        org, token, url = conn["org"], conn["token"], conn["url"]
        if not (org and token):
            return None
        key = self.count_key(conn, query, project, environments, stats_period)
        return self._get_async(
            key,
            lambda: self.backend.issue_count(
                org, query, token, url, project, environments, stats_period
            ),
            max_age,
        )

    def invalidate_count(self, conn: dict, query: str, project: str,
                         environments, stats_period: str):
        self.invalidate(self.count_key(conn, query, project, environments, stats_period))
