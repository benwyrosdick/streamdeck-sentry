import urllib.parse

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw

from ..base.SentryActionBase import SentryActionBase
from ...backend.sentry_backend import ISSUES_COUNT_MAX


# Each combo's options as (settings_value, locale_key). The settings value is a
# stable key stored in the button settings; the locale key resolves to the
# human label shown in the dropdown.
STATUS_OPTIONS = [
    ("unresolved", "actions.issue-count.status.unresolved"),
    ("resolved", "actions.issue-count.status.resolved"),
    ("archived", "actions.issue-count.status.archived"),
    ("all", "actions.issue-count.status.all"),
]
# Map a status value to the `is:` search qualifier (empty = no qualifier).
STATUS_QUERY = {
    "unresolved": "is:unresolved",
    "resolved": "is:resolved",
    "archived": "is:archived",
    "all": "",
}

# Relative-time windows shared by First seen / Last seen. The fragment is
# appended to `firstSeen:` / `lastSeen:` in the search query. A leading `-`
# means "within the last …", `+` means "more than … ago".
SEEN_OPTIONS = [
    ("any", "actions.issue-count.seen.any"),
    ("-1h", "actions.issue-count.seen.w1h"),
    ("-24h", "actions.issue-count.seen.w24h"),
    ("-7d", "actions.issue-count.seen.w7d"),
    ("-14d", "actions.issue-count.seen.w14d"),
    ("-30d", "actions.issue-count.seen.w30d"),
    ("+24h", "actions.issue-count.seen.o24h"),
    ("+7d", "actions.issue-count.seen.o7d"),
    ("+30d", "actions.issue-count.seen.o30d"),
]

# Date window for the count (Sentry `statsPeriod`); "" = the API default.
RANGE_OPTIONS = [
    ("", "actions.issue-count.range.default"),
    ("1h", "actions.issue-count.range.h1"),
    ("24h", "actions.issue-count.range.h24"),
    ("7d", "actions.issue-count.range.d7"),
    ("14d", "actions.issue-count.range.d14"),
    ("30d", "actions.issue-count.range.d30"),
    ("90d", "actions.issue-count.range.d90"),
]

DEFAULTS = {
    "name": "",
    "project": "",
    "environment": "",
    "status": "unresolved",
    "first_seen": "any",
    "last_seen": "any",
    "range": "",
    "extra": "",
}


class IssueCount(SentryActionBase):
    """Shows a live count of Sentry issues matching a configurable filter.

    Pressing the key opens the equivalent Sentry issue stream in the browser.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.has_configuration = True

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    def on_ready(self):
        self.reset_render_state()
        self.render()
        self.commit_render()

    def on_tick(self):
        # The count refreshes asynchronously in the plugin; polling here picks
        # up the new value within ~1s of the background fetch completing.
        self.render()
        self.commit_render()

    def render(self):
        settings = self._settings()
        name = settings["name"].strip()
        top = name[:12] if name else "Issues"
        # Icon stays centered; the count/status goes in the bottom label so it
        # doesn't sit on top of the icon. Keep the center clear every tick.
        self.set_icon("issue.png", size=0.45)
        self.safe_set_label("top", top, font_size=12)
        self.safe_set_label("center", "", font_size=1)

        conn = self.plugin_base.get_connection()
        if not (conn["org"] and conn["token"]):
            # No organization / token configured anywhere.
            self.safe_set_background([0, 0, 0, 0])
            self.safe_set_label("bottom", "set up", font_size=13)
            self.show_error(1)
            return

        # When rate limited, stop polling and show a countdown to the reset.
        until = self.plugin_base.rate_limited_until()
        if until is not None:
            self.render_rate_limited(until)
            return

        project = self._project_param(conn, settings)
        if project is None:
            # A project slug was given but hasn't resolved yet (or failed).
            self.safe_set_background([0, 0, 0, 0])
            if self.plugin_base.get_auth_ok(conn) is False:
                self.safe_set_label("bottom", "auth", font_size=14)
            else:
                self.safe_set_label("bottom", "...", font_size=16)
            self.show_error(1)
            return

        query = self._build_query(settings)
        envs = self._environments(settings)
        count = self.plugin_base.get_count(
            conn, query, project=project, environments=envs,
            stats_period=settings["range"],
        )

        if count is False or (count is None and self.plugin_base.get_auth_ok(conn) is False):
            # Credentials rejected (or no value yet and the org read failed).
            self.safe_set_background([0, 0, 0, 0])
            self.safe_set_label("bottom", "auth", font_size=14)
            self.show_error(1)
            return
        if count is None:
            # No value yet — loading or a transient failure.
            self.safe_set_background([0, 0, 0, 0])
            self.safe_set_label("bottom", "...", font_size=16)
            self.show_error(1)
            return

        self.hide_error()
        label = f"{ISSUES_COUNT_MAX}+" if count >= ISSUES_COUNT_MAX else str(count)
        self.safe_set_label("bottom", label, font_size=18)
        # Sentry's brand purple when there's something to look at.
        self.safe_set_background([54, 45, 89, 255] if count > 0 else [0, 0, 0, 0])

    def on_key_down(self):
        conn = self.plugin_base.get_connection()
        if not (conn["org"] and conn["token"]):
            self.show_error(2)
            return
        settings = self._settings()
        project = self._project_param(conn, settings)
        query = self._build_query(settings)
        envs = self._environments(settings)
        # Invalidate so reopening reflects any change immediately on next tick.
        self.plugin_base.invalidate_count(
            conn, query, project if project is not None else "-1", envs, settings["range"]
        )
        self.plugin_base.backend.open_in_browser(
            self._build_url(conn, settings, query, project, envs)
        )

    # ------------------------------------------------------------------ #
    # Settings / query building
    # ------------------------------------------------------------------ #
    def _settings(self) -> dict:
        merged = dict(DEFAULTS)
        merged.update(self.get_settings() or {})
        return merged

    def _environments(self, settings: dict) -> list:
        return [e.strip() for e in (settings.get("environment") or "").split(",") if e.strip()]

    def _project_param(self, conn: dict, settings: dict):
        """Numeric project id to filter on, "-1" for all projects, or None when
        a configured slug hasn't resolved yet."""
        slug = (settings.get("project") or "").strip()
        if not slug:
            return "-1"
        pid = self.plugin_base.get_project_id(conn, slug)
        if not pid:  # None (loading/failure) or False (auth)
            return None
        return pid

    def _build_query(self, settings: dict) -> str:
        terms = []

        status = STATUS_QUERY.get(settings.get("status", "unresolved"), "is:unresolved")
        if status:
            terms.append(status)

        first = settings.get("first_seen", "any")
        if first and first != "any":
            terms.append(f"firstSeen:{first}")

        last = settings.get("last_seen", "any")
        if last and last != "any":
            terms.append(f"lastSeen:{last}")

        extra = (settings.get("extra") or "").strip()
        if extra:
            terms.append(extra)

        return " ".join(terms)

    def _build_url(self, conn: dict, settings: dict, query: str, project, envs: list) -> str:
        params = [("query", query), ("statsPeriod", settings.get("range") or "")]
        params.append(("project", project if project not in (None, "-1") else "-1"))
        for env in envs:
            params.append(("environment", env))
        params = [(k, v) for k, v in params if v != ""]
        return (
            f"{conn['url']}/organizations/{conn['org']}/issues/?"
            + urllib.parse.urlencode(params)
        )

    # ------------------------------------------------------------------ #
    # Configuration UI
    # ------------------------------------------------------------------ #
    def get_config_rows(self) -> list:
        lm = self.plugin_base.lm

        # --- Connection (plugin-global: shared by every Sentry button) ---- #
        self.url_row = Adw.EntryRow(title=lm.get("config.url.label"))
        self.org_row = Adw.EntryRow(title=lm.get("config.org.label"))
        self.token_row = self._make_password_row(lm.get("config.token.label"))

        # --- Filters (per button) ----------------------------------------- #
        self.name_row = Adw.EntryRow(title=lm.get("actions.issue-count.name-row.label"))
        self.project_row = Adw.EntryRow(title=lm.get("actions.issue-count.project.label"))
        self.environment_row = Adw.EntryRow(title=lm.get("actions.issue-count.environment.label"))
        self.status_row = self._combo("actions.issue-count.status.label", STATUS_OPTIONS)
        self.first_seen_row = self._combo("actions.issue-count.first-seen.label", SEEN_OPTIONS)
        self.last_seen_row = self._combo("actions.issue-count.last-seen.label", SEEN_OPTIONS)
        self.range_row = self._combo("actions.issue-count.range.label", RANGE_OPTIONS)
        self.extra_row = Adw.EntryRow(title=lm.get("actions.issue-count.extra.label"))

        self._rows = [
            self.url_row, self.org_row, self.token_row,
            self.name_row, self.project_row, self.environment_row,
            self.status_row, self.first_seen_row, self.last_seen_row,
            self.range_row, self.extra_row,
        ]

        self.load_configs()
        self.connect_signals()
        return self._rows

    def _make_password_row(self, title):
        # PasswordEntryRow masks the token; fall back to a plain row on older
        # libadwaita where it isn't available.
        try:
            return Adw.PasswordEntryRow(title=title)
        except (AttributeError, TypeError):
            return Adw.EntryRow(title=title)

    def _combo(self, title_key, options):
        model = Gtk.StringList()
        for _value, label_key in options:
            model.append(self.plugin_base.lm.get(label_key))
        return Adw.ComboRow(model=model, title=self.plugin_base.lm.get(title_key))

    # --- signal wiring ------------------------------------------------- #
    def connect_signals(self):
        self.url_row.connect("changed", self._on_connection_change)
        self.org_row.connect("changed", self._on_connection_change)
        self.token_row.connect("changed", self._on_connection_change)

        self.name_row.connect("changed", self._on_entry_change)
        self.project_row.connect("changed", self._on_entry_change)
        self.environment_row.connect("changed", self._on_entry_change)
        self.extra_row.connect("changed", self._on_entry_change)
        self.status_row.connect("notify::selected", self._on_combo_change)
        self.first_seen_row.connect("notify::selected", self._on_combo_change)
        self.last_seen_row.connect("notify::selected", self._on_combo_change)
        self.range_row.connect("notify::selected", self._on_combo_change)

    def disconnect_signals(self):
        for row, fn in (
            (self.url_row, self._on_connection_change),
            (self.org_row, self._on_connection_change),
            (self.token_row, self._on_connection_change),
            (self.name_row, self._on_entry_change),
            (self.project_row, self._on_entry_change),
            (self.environment_row, self._on_entry_change),
            (self.extra_row, self._on_entry_change),
            (self.status_row, self._on_combo_change),
            (self.first_seen_row, self._on_combo_change),
            (self.last_seen_row, self._on_combo_change),
            (self.range_row, self._on_combo_change),
        ):
            try:
                row.disconnect_by_func(fn)
            except TypeError:
                pass

    # --- load / save --------------------------------------------------- #
    def load_configs(self):
        self.disconnect_signals()

        # Connection comes from the plugin-global settings (raw, so a value
        # supplied only via env / ~/.sentryclirc shows as blank with a hint).
        conn_raw = self.plugin_base.get_settings() or {}
        self.url_row.set_text(conn_raw.get("url", ""))
        self.org_row.set_text(conn_raw.get("org", ""))
        self.token_row.set_text(conn_raw.get("token", ""))

        settings = self._settings()
        self.name_row.set_text(settings["name"])
        self.project_row.set_text(settings["project"])
        self.environment_row.set_text(settings["environment"])
        self.extra_row.set_text(settings["extra"])
        self._select(self.status_row, STATUS_OPTIONS, settings["status"])
        self._select(self.first_seen_row, SEEN_OPTIONS, settings["first_seen"])
        self._select(self.last_seen_row, SEEN_OPTIONS, settings["last_seen"])
        self._select(self.range_row, RANGE_OPTIONS, settings["range"])

    def _select(self, row, options, value):
        keys = [v for v, _ in options]
        row.set_selected(keys.index(value) if value in keys else 0)

    def _on_connection_change(self, *args):
        self.plugin_base.set_connection(
            url=self.url_row.get_text(),
            org=self.org_row.get_text(),
            token=self.token_row.get_text(),
        )

    def _on_entry_change(self, *args):
        settings = self.get_settings() or {}
        settings["name"] = self.name_row.get_text()
        settings["project"] = self.project_row.get_text()
        settings["environment"] = self.environment_row.get_text()
        settings["extra"] = self.extra_row.get_text()
        self.set_settings(settings)

    def _on_combo_change(self, *args):
        settings = self.get_settings() or {}
        settings["status"] = STATUS_OPTIONS[self.status_row.get_selected()][0]
        settings["first_seen"] = SEEN_OPTIONS[self.first_seen_row.get_selected()][0]
        settings["last_seen"] = SEEN_OPTIONS[self.last_seen_row.get_selected()][0]
        settings["range"] = RANGE_OPTIONS[self.range_row.get_selected()][0]
        self.set_settings(settings)
