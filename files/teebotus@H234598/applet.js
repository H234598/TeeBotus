const Applet = imports.ui.applet;
const ModalDialog = imports.ui.modalDialog;
const PopupMenu = imports.ui.popupMenu;
const Settings = imports.ui.settings;
const Clutter = imports.gi.Clutter;
const St = imports.gi.St;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const Pango = imports.gi.Pango;
const ByteArray = imports.byteArray || { toString: function(value) { return String(value || ""); } };
const Mainloop = imports.mainloop;

const UUID = "teebotus@H234598";
const DEFAULT_REPO_PATH = GLib.build_filenamev([GLib.get_home_dir(), "TeeBotus"]);
const SYSTEM_PYTHON = "/usr/bin/python3";
const DEFAULT_VENV_BIN = GLib.build_filenamev([DEFAULT_REPO_PATH, ".venv-py313", "bin"]);
const DEFAULT_PYTHON = GLib.build_filenamev([DEFAULT_VENV_BIN, "python"]);
const DEFAULT_UNIT = "teebotus.service";
const DEFAULT_CHANNELS = "telegram,signal";
const DEFAULT_QDRANT_UNIT = "teebotus-qdrant.service";
const DEFAULT_QDRANT_URL = "http://127.0.0.1:6333";
const REQUIRED_QDRANT_COLLECTIONS = ["teebotus_user_memory", "teebotus_bibliothekar_chunks"];
const DEFAULT_CODEX_USAGE_PATH = GLib.build_filenamev([GLib.get_home_dir(), "codex-usage"]);
const DEFAULT_CODEX_USAGE_COMMAND = "codex-usage";
const DEFAULT_HISTORY_DISPATCHER_RUNTIME_PATH = GLib.build_filenamev([(GLib.getenv ? GLib.getenv("XDG_RUNTIME_DIR") : "") || GLib.build_filenamev(["/run", "user", String(0)]), "history-dispatcher"]);
const DEFAULT_HISTORY_DISPATCHER_COMMAND = GLib.build_filenamev([GLib.get_home_dir(), "History-Dispatcher", ".venv-py313", "bin", "history-dispatcher"]);
const DEFAULT_HISTORY_DISPATCHER_CONFIG = GLib.build_filenamev([GLib.get_home_dir(), ".config", "history-dispatcher", "config.toml"]);
const MAX_HISTORY_DISPATCHER_SNAPSHOT_BYTES = 65536;
const HISTORY_DISPATCHER_STALE_AFTER_SECONDS = 120;
const HISTORY_DISPATCHER_FUTURE_SKEW_TOLERANCE_SECONDS = 300;
const DEFAULT_GITHUB_URL = "https://github.com/H234598/TeeBotus";
const DEFAULT_COMMITS_URL = "https://github.com/H234598/TeeBotus/commits/main";
const DEFAULT_STATUS_REFRESH_SECONDS = 60;
const DEFAULT_STATUS_TIMEOUT_SECONDS = 30;
const STATUS_REFRESH_MIN_SECONDS = 15;
const STATUS_REFRESH_MAX_SECONDS = 3600;
const STATUS_TIMEOUT_MIN_SECONDS = 1;
const STATUS_TIMEOUT_MAX_SECONDS = 300;
const STATUS_TIMEOUT_GRACE_SECONDS = 5;
const STATUS_HELPER_OVERHEAD_SECONDS = 30;
const CODEX_USAGE_STALE_WARNING_HOURS = 24;
// The Python helper caps raw runtime output at 80,000 characters; JSON escaping
// and copied summary lines can expand a valid payload substantially.
const MAX_HELPER_JSON_CHARS = 1000000;
const MAX_SUBPROCESS_STDOUT_CHARS = MAX_HELPER_JSON_CHARS;
const MAX_SUBPROCESS_STDERR_CHARS = 20000;
const SUBPROCESS_READ_CHUNK_BYTES = 65536;
const MAX_COMMAND_ARG_CHARS = 4096;
const MAX_COMMAND_ARG_COUNT = 128;
const MAX_COMMAND_CHARS = 32768;
const MENU_MIN_WIDTH_EM = 34;
const MENU_LABEL_WIDTH_EM = 42;
const SUBMENU_MIN_WIDTH_EM = 44;
const SUBMENU_LABEL_WIDTH_EM = 48;
const MENU_LINE_LIMIT = 14;
const MENU_LINE_WRAP_THRESHOLD = 110;
const MAX_MENU_LINE_CHARS = 2000;
const MAX_PANEL_STATUS_CHARS = 500;
const ALLOWED_CHANNELS = ["telegram", "signal", "matrix"];
const SAFE_PYTHON_PREFIX_FLAGS = ["-B", "-u", "-E", "-q", "-O", "-OO"];
const PROBLEM_STATUSES = [
  "broken",
  "config_conflict",
  "cooldown",
  "degraded",
  "empty",
  "error",
  "failed",
  "fallback_defaults",
  "invalid",
  "missing",
  "missing_key",
  "never",
  "needed",
  "no_limits_found",
  "partial",
  "schema_mismatch",
  "stale",
  "unknown",
  "unavailable",
  "unreachable",
  "unsupported",
  "warning"
];
const SECONDARY_PROBLEM_STATUS_FIELDS = [
  "effective_status",
  "models_feed",
  "route_status",
  "semantic"
];
const CONFIRMED_ACTIVE_SUBSTATES = {
  active: true,
  elapsed: true,
  exited: true,
  listening: true,
  mounted: true,
  plugged: true,
  running: true,
  waiting: true
};
const STATUS_FIELD_BOUNDARY_KEYS = {
  status: true,
  effective_status: true,
  models_feed: true,
  route_status: true,
  semantic: true
};
const STATUS_FIELD_NEUTRAL_BOUNDARY_VALUES = {
  accepted: true,
  available: true,
  configured: true,
  disabled: true,
  enabled: true,
  healthy: true,
  installed: true,
  not_applicable: true,
  not_configured: true,
  none: true,
  ok: true,
  planned: true,
  queued: true,
  reachable: true,
  ready: true,
  rebuilt: true,
  registered: true,
  routable: true,
  skipped: true
};
const FREE_TEXT_STATUS_FIELDS = {
  action: true,
  command: true,
  error: true,
  fallback_error: true,
  message: true,
  offload_error: true,
  route_error: true
};
const FREE_TEXT_STATUS_FIELD_BOUNDARIES = {
  action: { warning: true },
  command: { apply_command: true },
  error: { warning: true },
  fallback_error: { remote_fallback: true, route_error: true, warning: true },
  message: { action: true, warning: true },
  offload_error: { warning: true },
  route_error: {
    fallback: true,
    fallback_api_key: true,
    fallback_base_url: true,
    fallback_model: true,
    fallback_models: true,
    fallback_profile: true,
    remote_fallback: true,
    warning: true
  }
};
const FLAG_PROBLEM_STATUS_FIELDS = [
  "warning"
];
const NEUTRAL_FLAG_VALUES = {
  "0": true,
  "false": true,
  "no": true,
  "none": true,
  "off": true
};
const FALLBACK_SENTINEL_VALUES = {
  "0": true,
  "false": true,
  "no": true,
  "none": true,
  "off": true,
  "disabled": true,
  "missing": true,
  "unknown": true,
  "unavailable": true,
  "unconfigured": true,
  "not_configured": true,
  "not_applicable": true
};
const FORCED_PROBLEM_STATUS_FIELDS = {
  account_identity_warning: "warning"
};
const QUICK_COMMANDS = [
  "/status",
  "/info",
  "/help",
  "/voicemodel",
  "/mimic_voice",
  "/register",
  "/memory_reset"
];
const MAX_UNIT_TOKEN_CHARS = 96;
const TRUSTED_SPAWN_DIRS = ["/usr/bin", "/usr/local/bin", "/bin", DEFAULT_VENV_BIN, GLib.build_filenamev([GLib.get_home_dir(), "History-Dispatcher", ".venv-py313", "bin"])];
const TRUSTED_USER_LOCAL_SPAWN_DIR = GLib.build_filenamev([GLib.get_home_dir(), ".local", "bin"]);
const TRUSTED_USER_LOCAL_COMMANDS = {
  "codex-usage": true
};
const TERMINAL_CANDIDATES = [
  "gnome-terminal",
  "x-terminal-emulator",
  "kgx",
  "konsole",
  "xterm"
];

function _(text) {
  return text;
}

function _hasOwn(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

function TeeBotusApplet(metadata, orientation, panelHeight, instanceId) {
  this._init(metadata, orientation, panelHeight, instanceId);
}

TeeBotusApplet.prototype = {
  __proto__: Applet.TextIconApplet.prototype,

  _init: function(metadata, orientation, panelHeight, instanceId) {
    Applet.TextIconApplet.prototype._init.call(this, orientation, panelHeight, instanceId);
    this.metadata = metadata;
    this.repoPath = DEFAULT_REPO_PATH;
    this.pythonCommand = DEFAULT_PYTHON;
    this.channels = DEFAULT_CHANNELS;
    this.runtimeUnit = DEFAULT_UNIT;
    this.qdrantUnit = DEFAULT_QDRANT_UNIT;
    this.qdrantUrl = DEFAULT_QDRANT_URL;
    this.defaultInstance = "Depressionsbot";
    this.statusRefreshSeconds = DEFAULT_STATUS_REFRESH_SECONDS;
    this.statusTimeoutSeconds = DEFAULT_STATUS_TIMEOUT_SECONDS;
    this.showPanelLabel = true;
    this.panelLabelMode = "health";
    this.autoRefresh = true;
    this.showMessengerSection = true;
    this.showLlmSection = true;
    this.showApiSection = true;
    this.showMemorySection = true;
    this.showBibliothekarSection = true;
    this.showProactiveSection = true;
    this.showActionsSection = true;
    this.showQuickCommandsSection = true;
    this.showProjectSection = true;
    this.enableServiceActions = true;
    this.confirmServiceActions = true;
    this.terminalCommand = "";
    this.bibliothekarInstance = "Depressionsbot";
    this.libraryPath = GLib.build_filenamev([DEFAULT_REPO_PATH, "instances", "Depressionsbot", "data", "Bibliothek"]);
    this.proactiveInstance = "Depressionsbot";
    this.proactiveCommand = DEFAULT_PYTHON + " -m TeeBotus.proactive --instance Depressionsbot --dispatch --plan --tool-plan";
    this.githubUrl = DEFAULT_GITHUB_URL;
    this.commitsUrl = DEFAULT_COMMITS_URL;
    this.codexUsagePath = DEFAULT_CODEX_USAGE_PATH;
    this.codexUsageCommand = DEFAULT_CODEX_USAGE_COMMAND;
    this.showHistoryDispatcherSection = false;
    this.historyDispatcherRuntimePath = DEFAULT_HISTORY_DISPATCHER_RUNTIME_PATH;
    this.historyDispatcherCommandPath = DEFAULT_HISTORY_DISPATCHER_COMMAND;
    this.historyDispatcherConfigPath = DEFAULT_HISTORY_DISPATCHER_CONFIG;
    this.historyDispatcherPayload = null;
    this.historyDispatcherError = "";
    this.historyDispatcherRunning = false;
    this.historyDispatcherRefreshPending = false;
    this.historyDispatcherCancellable = Gio.Cancellable ? new Gio.Cancellable() : null;
    this.historyDispatcherCollectorEnabled = true;
    this.historyDispatcherCollectorIntervalSeconds = 300;
    this.historyDispatcherCollectorScanLimit = 25;
    this.historyDispatcherLogLevel = "INFO";
    this.historyDispatcherStatusHeartbeatSeconds = 30;
    this.historyDispatcherDispatchEnabled = true;
    this.historyDispatcherDispatchPaused = false;
    this.historyDispatcherDispatchBatchSize = 20;
    this.historyDispatcherClaimTtlSeconds = 900;
    this.historyDispatcherMaxAttempts = 12;
    this.historyDispatcherCompletedRetentionDays = 30;
    this.historyDispatcherAuditRetentionDays = 365;
    this.clipboard = St.Clipboard.get_default();
    this.statusPayload = null;
    this.statusText = "";
    this.statusTimer = 0;
    this.statusRunning = false;
    this.statusRefreshPending = false;
    this.menuRenderFingerprint = "";
    this.lastError = "";
    this.appletRemoved = false;
    this.spawnGeneration = 0;
    this.spawnProcesses = [];
    this.spawnOperations = [];
    this.activeDialogs = [];

    this.set_applet_icon_path(this.metadata.path + "/icon.svg");
    this.set_applet_tooltip(_("TB"));
    this.set_applet_label("TB");
    this.menuManager = new PopupMenu.PopupMenuManager(this);
    this.menu = new Applet.AppletPopupMenu(this, orientation);
    this.menuManager.addMenu(this.menu);

    this.settings = new Settings.AppletSettings(this, UUID, instanceId);
    this._bindSettings();
    this._buildMenu();
    this._refreshStatus();
    this._scheduleRefresh();
  },

  _bindSettings: function() {
    this.settings.bindProperty(Settings.BindingDirection.IN, "repo-path", "repoPath", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "python-command", "pythonCommand", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "channels", "channels", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "runtime-unit", "runtimeUnit", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "qdrant-unit", "qdrantUnit", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "qdrant-url", "qdrantUrl", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "default-instance", "defaultInstance", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "status-refresh-seconds", "statusRefreshSeconds", this._onRefreshSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "status-timeout-seconds", "statusTimeoutSeconds", this._onSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-panel-label", "showPanelLabel", this._updatePanel, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "panel-label-mode", "panelLabelMode", this._updatePanel, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "auto-refresh", "autoRefresh", this._onRefreshSettingsChanged, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-messenger-section", "showMessengerSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-llm-section", "showLlmSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-api-section", "showApiSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-memory-section", "showMemorySection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-bibliothekar-section", "showBibliothekarSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-proactive-section", "showProactiveSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-actions-section", "showActionsSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-quick-commands-section", "showQuickCommandsSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-project-section", "showProjectSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "enable-service-actions", "enableServiceActions", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "confirm-service-actions", "confirmServiceActions", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "terminal-command", "terminalCommand", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "bibliothekar-instance", "bibliothekarInstance", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "library-path", "libraryPath", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "proactive-instance", "proactiveInstance", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "proactive-command", "proactiveCommand", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "github-url", "githubUrl", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "commits-url", "commitsUrl", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "codex-usage-path", "codexUsagePath", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "codex-usage-command", "codexUsageCommand", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "show-history-dispatcher-section", "showHistoryDispatcherSection", this._rebuildFromSettings, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-runtime-path", "historyDispatcherRuntimePath", this._refreshHistoryDispatcherStatus, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-command-path", "historyDispatcherCommandPath", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-config-path", "historyDispatcherConfigPath", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-collector-enabled", "historyDispatcherCollectorEnabled", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-collector-interval-seconds", "historyDispatcherCollectorIntervalSeconds", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-collector-scan-limit", "historyDispatcherCollectorScanLimit", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-log-level", "historyDispatcherLogLevel", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-status-heartbeat-seconds", "historyDispatcherStatusHeartbeatSeconds", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-dispatch-enabled", "historyDispatcherDispatchEnabled", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-dispatch-paused", "historyDispatcherDispatchPaused", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-dispatch-batch-size", "historyDispatcherDispatchBatchSize", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-claim-ttl-seconds", "historyDispatcherClaimTtlSeconds", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-max-attempts", "historyDispatcherMaxAttempts", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-completed-retention-days", "historyDispatcherCompletedRetentionDays", null, null);
    this.settings.bindProperty(Settings.BindingDirection.IN, "history-dispatcher-audit-retention-days", "historyDispatcherAuditRetentionDays", null, null);
  },

  _refreshMenuContents: function() {
    if (!this.menu || !this.statusMenu || !this.runtimeMenu || !this.historyDispatcherMenu || !this.messengerMenu || !this.llmMenu || !this.apiMenu || !this.memoryMenu || !this.bibliothekarMenu || !this.proactiveMenu || !this.actionsMenu || !this.quickCommandsMenu || !this.projectMenu) {
      this._buildMenu();
      return;
    }
    let fingerprint = this._menuContentFingerprint();
    if (fingerprint === this.menuRenderFingerprint) {
      return;
    }
    this._populateDynamicMenus();
    this._updateHeader();
    this.menuRenderFingerprint = fingerprint;
  },

  _menuContentFingerprint: function() {
    try {
      return JSON.stringify([
        this.statusPayload || null,
        String(this.statusText || ""),
        String(this.lastError || ""),
        this.historyDispatcherPayload || null,
        String(this.historyDispatcherError || "")
      ]);
    } catch (error) {
      return "unserializable:" + String(error);
    }
  },

  _buildMenu: function() {
    this.menu.removeAll();
    this.headerItem = this._menuLine(_("TB"), false);
    this.headerItem.actor.add_style_class_name("teebotus-status-label");
    this.menu.addMenuItem(this.headerItem);
    this.summaryItem = this._menuLine(_("Status wird geladen..."), false);
    this._styleMenuItemLabel(this.summaryItem, { maxWidthEm: SUBMENU_LABEL_WIDTH_EM, wrap: true });
    this.menu.addMenuItem(this.summaryItem);
    this.versionItem = this._menuLine("", false);
    this._styleMenuItemLabel(this.versionItem, { maxWidthEm: SUBMENU_LABEL_WIDTH_EM, wrap: true });
    this.menu.addMenuItem(this.versionItem);
    this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

    this.statusMenu = new PopupMenu.PopupSubMenuMenuItem(_("Status & Diagnose"));
    this.menu.addMenuItem(this.statusMenu);
    this.runtimeMenu = new PopupMenu.PopupSubMenuMenuItem(_("Runtime Details"));
    this.menu.addMenuItem(this.runtimeMenu);
    this.historyDispatcherMenu = new PopupMenu.PopupSubMenuMenuItem(_("History-Dispatcher"));
    this.messengerMenu = new PopupMenu.PopupSubMenuMenuItem(_("Messenger"));
    this.llmMenu = new PopupMenu.PopupSubMenuMenuItem(_("LLM & Dienste"));
    this.apiMenu = new PopupMenu.PopupSubMenuMenuItem(_("API Keys & Usage"));
    this.memoryMenu = new PopupMenu.PopupSubMenuMenuItem(_("Memory & Speicher"));
    this.bibliothekarMenu = new PopupMenu.PopupSubMenuMenuItem(_("Bibliothekar"));
    this.proactiveMenu = new PopupMenu.PopupSubMenuMenuItem(_("Proaktiv"));
    this.actionsMenu = new PopupMenu.PopupSubMenuMenuItem(_("Bot-Steuerung"));
    this.quickCommandsMenu = new PopupMenu.PopupSubMenuMenuItem(_("Schnellbefehle"));
    this.projectMenu = new PopupMenu.PopupSubMenuMenuItem(_("Projekt"));
    if (this.showHistoryDispatcherSection) this.menu.addMenuItem(this.historyDispatcherMenu);
    if (this.showMessengerSection) this.menu.addMenuItem(this.messengerMenu);
    if (this.showLlmSection) this.menu.addMenuItem(this.llmMenu);
    if (this.showApiSection) this.menu.addMenuItem(this.apiMenu);
    if (this.showMemorySection) this.menu.addMenuItem(this.memoryMenu);
    if (this.showBibliothekarSection) this.menu.addMenuItem(this.bibliothekarMenu);
    if (this.showProactiveSection) this.menu.addMenuItem(this.proactiveMenu);
    if (this.showActionsSection) this.menu.addMenuItem(this.actionsMenu);
    if (this.showQuickCommandsSection) this.menu.addMenuItem(this.quickCommandsMenu);
    if (this.showProjectSection) this.menu.addMenuItem(this.projectMenu);
    this._applyMenuLayout();
    this._populateStaticMenus();
    this._populateDynamicMenus();
    this._updateHeader();
    this.menuRenderFingerprint = this._menuContentFingerprint();
  },

  _applyMenuLayout: function() {
    this._stylePopupMenu(this.menu, MENU_MIN_WIDTH_EM);
    this._styleSubmenu(this.statusMenu);
    this._styleSubmenu(this.runtimeMenu);
    this._styleSubmenu(this.historyDispatcherMenu);
    this._styleSubmenu(this.messengerMenu);
    this._styleSubmenu(this.llmMenu);
    this._styleSubmenu(this.apiMenu);
    this._styleSubmenu(this.memoryMenu);
    this._styleSubmenu(this.bibliothekarMenu);
    this._styleSubmenu(this.proactiveMenu);
    this._styleSubmenu(this.actionsMenu);
    this._styleSubmenu(this.quickCommandsMenu);
    this._styleSubmenu(this.projectMenu);
  },

  _stylePopupMenu: function(menu, widthEm) {
    let style = "min-width: " + String(widthEm) + "em;";
    if (menu && menu.box && menu.box.set_style) {
      menu.box.set_style(style);
    }
    if (menu && menu.actor && menu.actor.set_style) {
      menu.actor.set_style(style);
    }
  },

  _styleSubmenu: function(menuItem) {
    if (!menuItem || !menuItem.menu) {
      return;
    }
    this._styleMenuItemLabel(menuItem, { maxWidthEm: MENU_LABEL_WIDTH_EM });
    this._stylePopupMenu(menuItem.menu, SUBMENU_MIN_WIDTH_EM);
  },

  _styleMenuItemLabel: function(item, options) {
    options = options || {};
    if (!item || !item.label) {
      return item;
    }
    let maxWidth = Number(options.maxWidthEm || SUBMENU_LABEL_WIDTH_EM);
    item._teebotusLabelMaxWidthEm = maxWidth;
    if (item.label.set_style) {
      item.label.set_style("max-width: " + String(maxWidth) + "em;");
    }
    try {
      if (item.label.clutter_text) {
        if (options.wrap && Pango && Pango.WrapMode) {
          item.label.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
        }
        item.label.clutter_text.line_wrap = Boolean(options.wrap);
        if (Pango && Pango.EllipsizeMode) {
          item.label.clutter_text.ellipsize = options.wrap ? Pango.EllipsizeMode.NONE : Pango.EllipsizeMode.END;
        }
      }
    } catch (err) {
      global.logError(err);
    }
    return item;
  },

  _populateStaticMenus: function() {
    this.statusMenu.menu.removeAll();
    this.statusMenu.menu.addMenuItem(this._actionItem(_("Status aktualisieren"), () => this._refreshStatus()));
    this.statusMenu.menu.addMenuItem(this._actionItem(_("Runtime-Status im Terminal"), () => this._openRuntimeStatusTerminal()));
    this.statusMenu.menu.addMenuItem(this._actionItem(_("Qdrant-Status im Terminal"), () => this._openQdrantStatusTerminal()));
    this.statusMenu.menu.addMenuItem(this._actionItem(_("Status JSON kopieren"), () => this._copyStatusJson()));
    this.statusMenu.menu.addMenuItem(this._actionItem(_("Applet-Einstellungen"), () => this._openAppletSettings()));
    this.statusMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this._ensureLinePool(this.statusMenu.menu);
    if (this.showHistoryDispatcherSection) {
      this.historyDispatcherMenu.menu.removeAll();
      this.historyDispatcherMenu.menu.addMenuItem(this._actionItem(_("Dispatcher-Status aktualisieren"), () => this._refreshHistoryDispatcherStatus()));
      this.historyDispatcherMenu.menu.addMenuItem(this._actionItem(_("Dispatcher-Collector jetzt"), () => this._runHistoryDispatcherAction("collect")));
      this.historyDispatcherMenu.menu.addMenuItem(this._actionItem(_("Dispatcher-Konfiguration anwenden"), () => this._runHistoryDispatcherConfigApply()));
      this.historyDispatcherMenu.menu.addMenuItem(this._actionItem(_("Dispatcher-Dienst starten"), () => this._runHistoryDispatcherAction("service-start")));
      this.historyDispatcherMenu.menu.addMenuItem(this._actionItem(_("Dispatcher-Dienst neu starten"), () => this._runHistoryDispatcherAction("service-restart")));
      this.historyDispatcherMenu.menu.addMenuItem(this._actionItem(_("Dispatcher-Dienst stoppen"), () => this._runHistoryDispatcherAction("service-stop")));
    }

    this.runtimeMenu.menu.removeAll();
    this._ensureLinePool(this.runtimeMenu.menu);
    this.messengerMenu.menu.removeAll();
    this._ensureLinePool(this.messengerMenu.menu);
    this.llmMenu.menu.removeAll();
    this._ensureLinePool(this.llmMenu.menu);
    this.apiMenu.menu.removeAll();
    this._ensureLinePool(this.apiMenu.menu);
    this._appendCodexUsageActions();
    this.memoryMenu.menu.removeAll();
    this._ensureLinePool(this.memoryMenu.menu);
    this._appendQdrantActions();

    this.actionsMenu.menu.removeAll();
    if (!this.enableServiceActions) {
      this.actionsMenu.menu.addMenuItem(this._menuLine(_("Service-Actions sind in den Einstellungen deaktiviert."), false));
    } else {
      this.actionsMenu.menu.addMenuItem(this._actionItem(_("Bot starten"), () => this._serviceAction("start")));
      this.actionsMenu.menu.addMenuItem(this._actionItem(_("Bot neu starten"), () => this._serviceAction("restart")));
      this.actionsMenu.menu.addMenuItem(this._actionItem(_("Bot stoppen"), () => this._serviceAction("stop")));
    }
    this.actionsMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this.actionsMenu.menu.addMenuItem(this._actionItem(_("Logs im Terminal"), () => this._openLogsTerminal()));

    this.bibliothekarMenu.menu.removeAll();
    this.bibliothekarMenu.menu.addMenuItem(this._actionItem(_("Bibliothekar-Status im Terminal"), () => this._openBibliothekarStatus()));
    this.bibliothekarMenu.menu.addMenuItem(this._actionItem(_("Bibliothek-Ordner öffnen"), () => this._openPath(this._libraryPath())));
    this.bibliothekarMenu.menu.addMenuItem(this._actionItem(_("Bibliothekar-Hilfe im Terminal"), () => this._openTerminalForCommand(this._repoPath(), this._pythonArgs().concat(["-m", "TeeBotus.bibliothekar", "--help"]))));
    this.bibliothekarMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this._ensureLinePool(this.bibliothekarMenu.menu);

    this.proactiveMenu.menu.removeAll();
    this.proactiveMenu.menu.addMenuItem(this._actionItem(_("Proaktiv einmal ausführen"), () => this._runProactiveOnce()));
    this.proactiveMenu.menu.addMenuItem(this._actionItem(_("Proaktiv-Timer Status"), () => this._openTerminalForCommand(this._repoPath(), ["systemctl", "--user", "status", "teebotus-proactive-" + this._safeUnitToken(this.proactiveInstance) + ".timer"])));
    this.proactiveMenu.menu.addMenuItem(this._actionItem(_("Proaktiv-Logs"), () => this._openTerminalForCommand(this._repoPath(), ["journalctl", "--user", "-u", "teebotus-proactive-" + this._safeUnitToken(this.proactiveInstance) + ".service", "-n", "80", "--no-pager"])));
    this.proactiveMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this._ensureLinePool(this.proactiveMenu.menu);

    this.quickCommandsMenu.menu.removeAll();
    for (let command of QUICK_COMMANDS) {
      this.quickCommandsMenu.menu.addMenuItem(this._actionItem(_("Kopieren: ") + command, () => this._copyText(command)));
    }
    this.quickCommandsMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this.quickCommandsMenu.menu.addMenuItem(this._actionItem(_("Alle Schnellbefehle kopieren"), () => this._copyText(QUICK_COMMANDS.join("\n"))));

    this.projectMenu.menu.removeAll();
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Repo-Ordner öffnen"), () => this._openPath(this._repoPath())));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("GitHub öffnen"), () => this._openUri(this._githubUrl())));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Commits öffnen"), () => this._openUri(this._commitsUrl())));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("README im Terminal"), () => this._openTerminalForCommand(this._repoPath(), ["sed", "-n", "1,140p", "README.md"])));
    this.projectMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Codex-History Report"), () => this._openCodexHistoryReport()));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Codex-History Index jetzt"), () => this._openCodexHistoryIndex()));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Codex-History Strategie jetzt"), () => this._openCodexHistoryStrategy()));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Codex-History Timer aktivieren"), () => this._openCodexHistoryTimerEnable()));
    this.projectMenu.menu.addMenuItem(this._actionItem(_("Codex-History Timer Status"), () => this._openCodexHistoryTimerStatus()));
    this.projectMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this._ensureLinePool(this.projectMenu.menu);
  },

  _populateDynamicMenus: function() {
    let payload = this.statusPayload || {};
    if (this.showHistoryDispatcherSection) {
      this._populateHistoryDispatcherMenu();
    }
    let runtime = payload.runtime || {};
    let sections = runtime.sections || {};
    let summary = runtime.summary || {};
    this._populateLines(this.statusMenu.menu, this._statusDetailLines(payload), this._dynamicEmptyText(_("Statusdaten werden geladen.")));
    let runtimeLines = [];
    if (summary.instances || summary.channels) {
      runtimeLines.push("Instanzen: " + String(summary.instances || "?") + " | Kanaele: " + String(summary.channels || this._channels()));
    }
    runtimeLines = runtimeLines.concat(this._formatLines((sections["Konfiguration"] || []).concat(sections["Start"] || []), (line) => this._formatRuntimeLine(line)));
    this._populateLines(this.runtimeMenu.menu, runtimeLines, this._dynamicEmptyText(_("Runtime-Konfiguration wird geladen.")));

    let messengerLines = [];
    if (summary.telegram_slots || summary.signal_accounts || summary.matrix_homeservers) {
      messengerLines.push(
        "Uebersicht: Telegram-Slots " + String(summary.telegram_slots || 0)
        + " | Signal-Accounts " + String(summary.signal_accounts || 0)
        + " | Matrix-Homeserver " + String(summary.matrix_homeservers || 0)
        + this._sectionHealthText(summary.messenger_actionable_problem_status_count, summary.messenger_informational_status_count, summary.messenger_problem_status_count)
      );
    }
    messengerLines = messengerLines.concat(this._formatLines(sections["Messenger"] || [], (line) => this._formatMessengerLine(line)));
    this._populateLines(this.messengerMenu.menu, messengerLines, this._dynamicEmptyText(_("Messenger-Diagnose wird geladen.")));

    let llmLines = [];
    if (summary.llm_routes || summary.hf_pool || summary.gemini_free_tier) {
      llmLines.push("Uebersicht: LLM-Routen " + String(summary.llm_routes || 0) + this._sectionHealthText(summary.llm_actionable_problem_status_count, summary.llm_informational_status_count, summary.llm_problem_status_count));
    }
    let llmStatusGroups = this._splitProblemStatusLines((sections["LLM-Routen und Backends"] || []).concat(sections["Accounts und Entscheidungen"] || []));
    let localServiceLines = this._problemStatusLines(sections["Lokale Dienste"] || []);
    llmLines = llmLines.concat(this._formatLines(llmStatusGroups.problem, (line) => this._formatLlmLine(line)));
    llmLines = llmLines.concat(this._formatLines(localServiceLines, (line) => this._formatLlmLine(line)));
    llmLines = llmLines.concat(this._formatLines(llmStatusGroups.normal, (line) => this._formatLlmLine(line)));
    this._populateLines(this.llmMenu.menu, llmLines, this._dynamicEmptyText(_("LLM-Diagnose wird geladen.")));

    if (this.showApiSection) {
      let apiLines = [];
      if (summary.api_budgets || summary.codex_usage_accounts) {
        apiLines.push(
          "Uebersicht: API-Routen " + String(summary.api_budgets || 0)
          + " | codex-usage Accounts " + String(summary.codex_usage_accounts || 0)
          + this._sectionHealthText(summary.api_actionable_problem_status_count, summary.api_informational_status_count, summary.api_problem_status_count)
        );
      }
      apiLines = apiLines.concat(this._formatLines(this._problemStatusLines(sections["API Keys, Limits und Kosten"] || []), (line) => this._formatApiBudgetLine(line)));
      this._populateLines(this.apiMenu.menu, apiLines, this._dynamicEmptyText(_("API-/Usage-Diagnose wird geladen.")));
    }

    let projectHistory = sections["Projekt-History"] || [];
    if (this.showProjectSection && (summary.codex_history_instances || projectHistory.length)) {
      let projectHistoryLines = [];
      projectHistoryLines.push(
        "Uebersicht: Codex-History Instanzen " + String(summary.codex_history_instances || 0)
        + " | Repos " + String(summary.codex_history_repos || 0)
        + " | Runs " + String(summary.codex_history_run_summaries || 0)
        + " | Strategie " + String(summary.codex_history_strategies || 0)
        + " | Graphen " + String(summary.codex_history_graphs || 0)
        + this._sectionHealthText(summary.codex_history_actionable_problem_status_count, summary.codex_history_informational_status_count, summary.codex_history_problem_status_count)
      );
      let dispatcherQueueLine = this._historyDispatcherQueueLine();
      if (dispatcherQueueLine) {
        projectHistoryLines.push(dispatcherQueueLine);
      }
      projectHistoryLines = projectHistoryLines.concat(this._formatLines(this._problemStatusLines(projectHistory), (line) => this._formatProjectHistoryLine(line)));
      this._populateLines(this.projectMenu.menu, projectHistoryLines, _("Keine Codex-History-Statuszeilen."));
      this._populateProjectHistoryDrilldown(projectHistory);
    } else if (this.showProjectSection) {
      this._hideLinePool(this.projectMenu.menu);
      this._populateProjectHistoryDrilldown([]);
    }

    let memoryLines = [];
    let qdrant = payload.qdrant || {};
    let qdrantCollections = qdrant.collections || {};
    let userMemoryPoints = this._qdrantCollectionCount(qdrantCollections, "teebotus_user_memory");
    let bibliothekarPoints = this._qdrantCollectionCount(qdrantCollections, "teebotus_bibliothekar_chunks");
    if (summary.memory_accounts || summary.qdrant || summary.qdrant_collections) {
      memoryLines.push(
        "Uebersicht: Account-Memorys " + String(summary.memory_accounts || 0)
        + " | Qdrant-Collections " + String(summary.qdrant_ready_collections || 0) + "/" + String(summary.qdrant_collections || 0)
        + " | Usermemory-Vektoren " + String(userMemoryPoints)
        + this._sectionHealthText(summary.memory_actionable_problem_status_count, summary.memory_informational_status_count, summary.memory_problem_status_count)
      );
    }
    if (qdrant.unit) {
      memoryLines.push("Qdrant-Service " + String(qdrant.unit.name || this._qdrantUnit()) + ": " + this._statusWord(qdrant.unit.active_state || "unknown") + " / " + String(qdrant.unit.sub_state || "unknown"));
    }
    if (bibliothekarPoints > 0) {
      memoryLines.push("Bibliothekar-Vektoren: " + String(bibliothekarPoints));
    }
    let accountStatusGroups = this._splitProblemStatusLines(sections["Tools und Account-Memory"] || []);
    let memoryStatusLines = this._problemStatusLines(sections["Memory und semantische Suche"] || []);
    memoryLines = memoryLines.concat(this._formatLines(accountStatusGroups.problem, (line) => this._formatAccountLine(line)));
    memoryLines = memoryLines.concat(this._formatLines(memoryStatusLines, (line) => this._formatMemoryLine(line)));
    memoryLines = memoryLines.concat(this._formatLines(accountStatusGroups.normal, (line) => this._formatAccountLine(line)));
    this._populateLines(this.memoryMenu.menu, memoryLines, this._dynamicEmptyText(_("Memory-Diagnose wird geladen.")));
    if (this.showBibliothekarSection) {
      this._populateLines(this.bibliothekarMenu.menu, this._filterLines(sections["Lokale Dienste"] || [], ["bibliothekar="]), _("Keine Bibliothekar-Statuszeilen."));
    }
    if (this.showProactiveSection) {
      this._populateLines(this.proactiveMenu.menu, this._formatLines(sections["Agenten-Piloten"] || [], (line) => this._formatAgentPilotLine(line)), _("Keine Agenten-Pilot-Zeilen."));
    }
  },

  _statusDetailLines: function(payload) {
    if (!this._isJsonObject(payload) || !this._isJsonObject(payload.health)) {
      return [];
    }
    let health = payload.health;
    let runtime = this._isJsonObject(payload.runtime) ? payload.runtime : {};
    let summary = this._isJsonObject(runtime.summary) ? runtime.summary : {};
    let counts = this._isJsonObject(runtime.status_counts) ? runtime.status_counts : {};
    let unit = this._isJsonObject(payload.unit) ? payload.unit : {};
    let qdrant = this._isJsonObject(payload.qdrant) ? payload.qdrant : {};
    let repo = this._isJsonObject(payload.repo) ? payload.repo : {};
    let dispatcherProblems = this._historyDispatcherProblemCount();
    let healthStatus = String(health.status || (payload.ok ? "ok" : "unknown")).trim().toLowerCase();
    if (dispatcherProblems > 0 && healthStatus === "ok") {
      healthStatus = "warning";
    }
    let lines = [];
    lines.push("Health: " + this._statusWord(healthStatus) + this._healthDetailText(health, summary, counts, healthStatus, dispatcherProblems) + this._actionableRuntimeDetailsText(payload));
    let unitName = String(unit.name || this._runtimeUnit() || "teebotus.service");
    let unitReturncode = unit.returncode === undefined || unit.returncode === null ? "?" : String(unit.returncode);
    lines.push("Unit: " + unitName + " " + String(unit.active_state || "unknown") + " / " + String(unit.sub_state || "unknown") + "; Returncode " + unitReturncode);
    let collections = this._isJsonObject(qdrant.collections) ? qdrant.collections : {};
    let readyCollections = 0;
    let knownCollections = 0;
    for (let name of REQUIRED_QDRANT_COLLECTIONS) {
      if (!_hasOwn(collections, name)) {
        continue;
      }
      knownCollections += 1;
      let item = collections[name];
      if (this._isJsonObject(item) && String(item.status || "").trim().toLowerCase() === "ready" && !String(item.error || "").trim()) {
        readyCollections += 1;
      }
    }
    let qdrantError = String(qdrant.error || "").trim();
    let qdrantLine = "Qdrant: " + String(qdrant.url || this._qdrantUrl()) + "; Collections " + String(readyCollections) + "/" + String(knownCollections);
    if (qdrantError) {
      qdrantLine += "; Fehler " + this._shortText(qdrantError, 80);
    }
    lines.push(qdrantLine);
    let instances = String(summary.instances || "?");
    let channels = String(summary.channels || this._channels());
    let version = String(payload.version || "?");
    let commit = String(repo.short_commit || "?");
    let runtimeVersion = this._runtimeVersionText(payload.runtime_version);
    let versionText = "Version " + version;
    if (runtimeVersion) {
      versionText += " | Runtime-Version " + runtimeVersion;
    }
    lines.push("Runtime: " + instances + " | Kanaele " + channels + " | " + versionText + " | Commit " + commit);
    let runtimeDiagnostics = this._runtimeDiagnosticsText(payload);
    if (runtimeDiagnostics) {
      lines.push(runtimeDiagnostics.slice(3));
    }
    return lines;
  },

  _formatLines: function(lines, formatter) {
    let result = [];
    for (let line of lines || []) {
      result.push(formatter(String(line || "")));
    }
    return result;
  },

  _problemStatusLines: function(lines, isForcedProblem) {
    let groups = this._splitProblemStatusLines(lines, isForcedProblem);
    return groups.problem.concat(groups.normal);
  },

  _splitProblemStatusLines: function(lines, isForcedProblem) {
    let problem = [];
    let normal = [];
    for (let line of lines || []) {
      let fields = this._parseFields(line);
      if ((isForcedProblem && isForcedProblem(fields)) || this._lineHasProblemStatus(fields)) {
        problem.push(line);
      } else {
        normal.push(line);
      }
    }
    return { problem: problem, normal: normal };
  },

  _dynamicEmptyText: function(loadingText) {
    if (this.statusRunning || !this.statusPayload) {
      return loadingText;
    }
    return _("Keine passenden Statuszeilen im Runtime-Status.");
  },

  _historyDispatcherSnapshotPath: function() {
    let runtime = this._safeLocalPath(this.historyDispatcherRuntimePath, DEFAULT_HISTORY_DISPATCHER_RUNTIME_PATH);
    return GLib.build_filenamev([runtime, "status-v1.json"]);
  },

  _historyDispatcherConfig: function() {
    return this._safeLocalPath(this.historyDispatcherConfigPath, DEFAULT_HISTORY_DISPATCHER_CONFIG);
  },

  _historyDispatcherCommand: function() {
    let args = this._safeExecutableArgs(this.historyDispatcherCommandPath, [DEFAULT_HISTORY_DISPATCHER_COMMAND]);
    return args.length ? args[0] : DEFAULT_HISTORY_DISPATCHER_COMMAND;
  },

  _refreshHistoryDispatcherStatus: function() {
    if (!this.showHistoryDispatcherSection || this.appletRemoved) {
      return;
    }
    if (this.historyDispatcherRunning) {
      this.historyDispatcherRefreshPending = true;
      return;
    }
    this.historyDispatcherRefreshPending = false;
    this.historyDispatcherRunning = true;
    let generation = this.spawnGeneration;
    let file = Gio.file_new_for_path(this._historyDispatcherSnapshotPath());
    try {
      file.query_info_async("standard::size", Gio.FileQueryInfoFlags.NONE, GLib.PRIORITY_DEFAULT, this.historyDispatcherCancellable, (source, result) => {
        if (this.appletRemoved || generation !== this.spawnGeneration) {
          return;
        }
        try {
          let info = source.query_info_finish(result);
          if (info.get_size() > MAX_HISTORY_DISPATCHER_SNAPSHOT_BYTES) {
            throw new Error(_("Dispatcher-Snapshot zu groß"));
          }
          source.load_contents_async(this.historyDispatcherCancellable, (loadedSource, loadedResult) => {
            if (this.appletRemoved || generation !== this.spawnGeneration) {
              return;
            }
            try {
              let loaded = loadedSource.load_contents_finish(loadedResult);
              let text = ByteArray.toString(loaded[1]);
              if (text.length > MAX_HISTORY_DISPATCHER_SNAPSHOT_BYTES) {
                throw new Error(_("Dispatcher-Snapshot zu groß"));
              }
              let payload = JSON.parse(text);
              if (!this._historyDispatcherSnapshotIsValid(payload)) {
                throw new Error(_("Ungültiger Dispatcher-Snapshot"));
              }
              this.historyDispatcherPayload = payload;
              this.historyDispatcherError = "";
            } catch (error) {
              this.historyDispatcherError = String(error);
            }
            this._finishHistoryDispatcherStatusRefresh();
          });
        } catch (error) {
          this.historyDispatcherError = String(error);
          this._finishHistoryDispatcherStatusRefresh();
        }
      });
    } catch (error) {
      this.historyDispatcherError = String(error);
      this._finishHistoryDispatcherStatusRefresh();
    }
  },

  _finishHistoryDispatcherStatusRefresh: function() {
    this.historyDispatcherRunning = false;
    if (this.statusPayload) {
      this._setStatusText(this._statusSummary(this.statusPayload));
      this._refreshMenuContents();
    } else {
      this._populateHistoryDispatcherMenu();
    }
    if (this.historyDispatcherRefreshPending && !this.appletRemoved && this.showHistoryDispatcherSection) {
      this.historyDispatcherRefreshPending = false;
      this._refreshHistoryDispatcherStatus();
    }
  },

  _historyDispatcherSnapshotHasError: function(payload) {
    if (this.historyDispatcherError) {
      return true;
    }
    if (!this._historyDispatcherSnapshotIsValid(payload)) {
      return true;
    }
    let generated = Date.parse(payload.generated_at);
    let age = Date.now() - generated;
    return payload.ok === false
      || Boolean(String(payload.last_error || "").trim())
      || age < -HISTORY_DISPATCHER_FUTURE_SKEW_TOLERANCE_SECONDS * 1000;
  },

  _historyDispatcherSnapshotIsStale: function(payload) {
    if (!this._historyDispatcherSnapshotIsValid(payload)) {
      return false;
    }
    let age = Date.now() - Date.parse(payload.generated_at);
    return age > HISTORY_DISPATCHER_STALE_AFTER_SECONDS * 1000;
  },

  _historyDispatcherProblemCount: function() {
    if (!this.showHistoryDispatcherSection || (!this.historyDispatcherPayload && !this.historyDispatcherError)) {
      return 0;
    }
    return this._historyDispatcherSnapshotHasError(this.historyDispatcherPayload)
      || this._historyDispatcherSnapshotIsStale(this.historyDispatcherPayload) ? 1 : 0;
  },

  _historyDispatcherHealthText: function() {
    if (this._historyDispatcherProblemCount() <= 0) {
      return "";
    }
    return this._historyDispatcherSnapshotIsStale(this.historyDispatcherPayload)
      && !this._historyDispatcherSnapshotHasError(this.historyDispatcherPayload)
      ? " | Dispatcher veraltet"
      : " | Dispatcher Warnung";
  },

  _historyDispatcherQueueLine: function() {
    if (!this.showHistoryDispatcherSection || !this._historyDispatcherSnapshotIsValid(this.historyDispatcherPayload)) {
      return "";
    }
    let payload = this.historyDispatcherPayload;
    let state = this._historyDispatcherSnapshotHasError(payload)
      ? "Warnung"
      : (this._historyDispatcherSnapshotIsStale(payload) ? "veraltet" : "bereit");
    return "Zentraler Dispatcher: Queue " + String(payload.queued)
      + " / gesamt " + String(payload.total) + " (" + state + ")";
  },

  _populateHistoryDispatcherMenu: function() {
    if (!this.historyDispatcherMenu || !this.historyDispatcherMenu.menu) {
      return;
    }
    try {
      let payload = this.historyDispatcherPayload || {};
      let stale = this._historyDispatcherSnapshotIsStale(payload);
      let lastError = String(payload.last_error || "").trim();
      let hasSnapshotError = this._historyDispatcherSnapshotHasError(payload);
      let pool = this._ensureHistoryDispatcherPool();
      this._setMenuLineText(pool.status, hasSnapshotError ? _("Status: Warnung") : (stale ? _("Status: veraltet") : _("Status: bereit")));
      let readError = String(this.historyDispatcherError || "").trim();
      if (readError) {
        this._setMenuLineText(pool.error, this._shortText(readError, 160));
      }
      this._setMenuLineVisible(pool.error, Boolean(readError));
      if (lastError) {
        this._setMenuLineText(pool.lastError, _("Letzter Fehler: ") + this._shortText(lastError, 160));
      }
      this._setMenuLineVisible(pool.lastError, Boolean(lastError));
      this._setMenuLineText(pool.queue, _("Queue: ") + String(payload.queued || 0) + _(" / gesamt ") + String(payload.total || 0));
      let collector = payload.collector || {};
      this._setMenuLineText(pool.collector, _("Collector: ") + (collector.enabled ? _("aktiv") : _("aus")) + _(" / Sources ") + String(collector.sources || 0));
      let dispatch = payload.dispatch || {};
      this._setMenuLineText(pool.dispatch, _("Dispatch: ") + (dispatch.paused ? _("pausiert") : (dispatch.enabled ? _("aktiv") : _("aus"))));
      this._setMenuLineText(pool.version, _("Version: ") + String(payload.version || "?"));
      let preview = Array.isArray(payload.queue_preview) ? payload.queue_preview : [];
      for (let i = 0; i < pool.preview.length; i++) {
        let item = preview[i] || {};
        let itemId = String(item.id || "");
        let entry = pool.preview[i];
        let visible = Boolean(itemId);
        entry.itemId = visible ? itemId : "";
        let state = String(item.status || "unknown");
        if (visible) {
          this._setMenuLineText(entry.line, _("Eintrag ") + this._shortText(itemId, 24) + ": " + state);
          this._setMenuLineText(entry.retry, _("Retry ") + this._shortText(itemId, 20));
          this._setMenuLineText(entry.remove, _("Löschen ") + this._shortText(itemId, 20));
        }
        this._setMenuLineVisible(entry.line, visible);
        this._setMenuLineVisible(entry.retry, visible && state === "failed");
        this._setMenuLineVisible(entry.remove, visible);
      }
    } catch (error) {
      try { global.logError(error); } catch (_) {}
    }
  },

  _ensureHistoryDispatcherPool: function() {
    let menu = this.historyDispatcherMenu.menu;
    let existing = this.historyDispatcherPool;
    if (existing && existing.menu === menu) {
      return existing;
    }
    let separator = new PopupMenu.PopupSeparatorMenuItem();
    menu.addMenuItem(separator);
    let status = this._menuLine("", false);
    let error = this._menuLine("", false);
    let lastError = this._menuLine("", false);
    let queue = this._menuLine("", false);
    let collector = this._menuLine("", false);
    let dispatch = this._menuLine("", false);
    let version = this._menuLine("", false);
    for (let line of [status, error, lastError, queue, collector, dispatch, version]) {
      menu.addMenuItem(line);
    }
    this._setMenuLineVisible(error, false);
    this._setMenuLineVisible(lastError, false);
    let preview = [];
    for (let i = 0; i < 10; i++) {
      let entry = { itemId: "" };
      entry.line = this._menuLine("", false);
      entry.retry = this._actionItem("", () => {
        if (entry.itemId) {
          this._runHistoryDispatcherAction("retry", entry.itemId);
        }
      });
      entry.remove = this._actionItem("", () => {
        if (entry.itemId) {
          this._confirmHistoryDispatcherDelete(entry.itemId);
        }
      });
      menu.addMenuItem(entry.line);
      menu.addMenuItem(entry.retry);
      menu.addMenuItem(entry.remove);
      this._setMenuLineVisible(entry.line, false);
      this._setMenuLineVisible(entry.retry, false);
      this._setMenuLineVisible(entry.remove, false);
      preview.push(entry);
    }
    this.historyDispatcherPool = {
      menu: menu,
      separator: separator,
      status: status,
      error: error,
      lastError: lastError,
      queue: queue,
      collector: collector,
      dispatch: dispatch,
      version: version,
      preview: preview
    };
    return this.historyDispatcherPool;
  },

  _runHistoryDispatcherAction: function(action, itemId) {
    let allowed = ["collect", "retry", "service-start", "service-stop", "service-restart"];
    if (allowed.indexOf(String(action || "")) < 0 || this.appletRemoved) {
      return;
    }
    let args = [this._historyDispatcherCommand(), "--config", this._historyDispatcherConfig()];
    args.push("applet-action", "--action", action);
    if (action === "retry") {
      args.push("--item-id", String(itemId || ""));
    }
    this._spawn(args, (stdout, stderr, ok) => {
      if (!ok) {
        this.historyDispatcherError = this._shortText(stderr || stdout || _("Dispatcher-Aktion fehlgeschlagen"), 160);
      } else {
        this.historyDispatcherError = "";
      }
      this._populateHistoryDispatcherMenu();
      this._refreshHistoryDispatcherStatus();
    }, this._repoPath(), { timeoutMs: 30000, maxStdoutChars: 65536, maxStderrChars: 10000 });
  },

  _runHistoryDispatcherConfigApply: function() {
    let values = {
      collector_enabled: Boolean(this.historyDispatcherCollectorEnabled),
      collector_interval_seconds: this._boundedInt(this.historyDispatcherCollectorIntervalSeconds, 300, 60, 86400),
      collector_scan_limit: this._boundedInt(this.historyDispatcherCollectorScanLimit, 25, 1, 10000),
      log_level: ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"].indexOf(String(this.historyDispatcherLogLevel || "INFO").toUpperCase()) >= 0 ? String(this.historyDispatcherLogLevel || "INFO").toUpperCase() : "INFO",
      status_heartbeat_seconds: this._boundedInt(this.historyDispatcherStatusHeartbeatSeconds, 30, 1, 3600),
      dispatch_enabled: Boolean(this.historyDispatcherDispatchEnabled),
      dispatch_paused: Boolean(this.historyDispatcherDispatchPaused),
      dispatch_batch_size: this._boundedInt(this.historyDispatcherDispatchBatchSize, 20, 1, 1000),
      claim_ttl_seconds: this._boundedInt(this.historyDispatcherClaimTtlSeconds, 900, 1, 604800),
      max_attempts: this._boundedInt(this.historyDispatcherMaxAttempts, 12, 1, 1000),
      completed_retention_days: this._boundedInt(this.historyDispatcherCompletedRetentionDays, 30, 1, 3650),
      audit_retention_days: this._boundedInt(this.historyDispatcherAuditRetentionDays, 365, 1, 3650)
    };
    this._spawn([
      this._historyDispatcherCommand(),
      "--config",
      this._historyDispatcherConfig(),
      "config-apply",
      "--values-json",
      JSON.stringify(values)
    ], (stdout, stderr, ok) => {
      this.historyDispatcherError = ok ? "" : this._shortText(stderr || stdout || _("Dispatcher-Konfiguration fehlgeschlagen"), 160);
      this._populateHistoryDispatcherMenu();
      this._refreshHistoryDispatcherStatus();
    }, this._repoPath(), { timeoutMs: 30000, maxStdoutChars: 65536, maxStderrChars: 10000 });
  },

  _trackDialog: function(dialog) {
    if (!dialog || this.appletRemoved) {
      return false;
    }
    if (!Array.isArray(this.activeDialogs)) {
      this.activeDialogs = [];
    }
    if (this.activeDialogs.indexOf(dialog) < 0) {
      this.activeDialogs.push(dialog);
    }
    return true;
  },

  _releaseDialog: function(dialog) {
    if (!Array.isArray(this.activeDialogs)) {
      return;
    }
    let index = this.activeDialogs.indexOf(dialog);
    if (index >= 0) {
      this.activeDialogs.splice(index, 1);
    }
  },

  _destroyDialog: function(dialog) {
    this._releaseDialog(dialog);
    try {
      if (dialog && dialog.close) {
        dialog.close();
      }
    } catch (error) {
      try { global.logError(error); } catch (_) {}
    }
    try {
      if (dialog && dialog.destroy) {
        dialog.destroy();
      }
    } catch (error) {
      try { global.logError(error); } catch (_) {}
    }
  },

  _destroyActiveDialogs: function() {
    let dialogs = Array.isArray(this.activeDialogs) ? this.activeDialogs.slice() : [];
    this.activeDialogs = [];
    for (let dialog of dialogs) {
      this._destroyDialog(dialog);
    }
  },

  _confirmHistoryDispatcherDelete: function(itemId) {
    if (this.appletRemoved) {
      return;
    }
    let dialog = new ModalDialog.ModalDialog();
    if (!this._trackDialog(dialog)) {
      return;
    }
    let completed = false;
    let finish = (confirmed) => {
      if (completed) {
        return;
      }
      completed = true;
      this._releaseDialog(dialog);
      if (confirmed && !this.appletRemoved) {
        this._runHistoryDispatcherDelete(itemId);
      }
    };
    try {
      dialog.contentLayout.add_child(new St.Label({ text: _("Queue-Eintrag endgültig löschen?"), x_expand: true }));
      dialog.contentLayout.add_child(new St.Label({ text: String(itemId).slice(0, 96) + " / LOESCHEN 1", x_expand: true }));
      dialog.setButtons([
        {
          label: _("Abbrechen"),
          key: Clutter.KEY_Escape,
          action: () => {
            if (this.appletRemoved) return;
            dialog.close();
            finish(false);
          }
        },
        {
          label: _("LOESCHEN 1"),
          action: () => {
            if (this.appletRemoved) return;
            dialog.close();
            finish(true);
          }
        }
      ]);
      if (!dialog.open()) {
        this._setStatusText(_("Dispatcher-Bestätigungsdialog konnte nicht geöffnet werden."));
        finish(false);
        this._destroyDialog(dialog);
      }
    } catch (error) {
      try { global.logError(error); } catch (_) {}
      finish(false);
      this._destroyDialog(dialog);
    }
  },

  _runHistoryDispatcherDelete: function(itemId) {
    if (this.appletRemoved) {
      return;
    }
    this._spawn([
      this._historyDispatcherCommand(),
      "--config",
      this._historyDispatcherConfig(),
      "delete-item",
      "--item-id",
      String(itemId)
    ], (stdout, stderr, ok) => {
      this.historyDispatcherError = ok ? "" : this._shortText(stderr || stdout || _("Dispatcher-Löschen fehlgeschlagen"), 160);
      this._populateHistoryDispatcherMenu();
      this._refreshHistoryDispatcherStatus();
    }, this._repoPath(), { timeoutMs: 30000, maxStdoutChars: 65536, maxStderrChars: 10000 });
  },

  _sectionProblemText: function(value) {
    let count = this._nonNegativeInt(value, 0);
    return count > 0 ? " | Probleme " + String(count) : "";
  },

  _sectionHealthText: function(actionableValue, informationalValue, legacyProblemValue) {
    let hasClassification = actionableValue !== undefined || informationalValue !== undefined;
    let actionable = this._nonNegativeInt(hasClassification ? actionableValue : legacyProblemValue, 0);
    let informational = this._nonNegativeInt(informationalValue, 0);
    let text = actionable > 0 ? " | Handlungsbedarf " + String(actionable) : "";
    return informational > 0 ? text + " | Hinweise " + String(informational) : text;
  },

  _formatRuntimeLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.instances) {
      return "Instanzen: " + fields.instances;
    }
    if (fields.channels) {
      return "Kanaele: " + fields.channels;
    }
    if (fields.instances_dir) {
      return "Instanzen-Verzeichnis: " + fields.instances_dir;
    }
    return line;
  },

  _formatAgentPilotLine: function(line) {
    let fields = this._parseFields(line);
    if (!fields.crew_pilot) {
      return line;
    }
    let dependency = fields.dependency ? "; Abhaengigkeit " + this._statusWord(fields.dependency) : "";
    let enabled = fields.enabled_by_default ? "; Standard " + this._booleanWord(fields.enabled_by_default) : "";
    let roles = fields.roles ? "; Rollen " + fields.roles.replace(/,/g, ", ") : "";
    let workflow = fields.workflow ? "; Ablauf " + fields.workflow.replace(/,/g, " -> ") : "";
    return "Agenten-Pilot " + fields.crew_pilot + ": " + this._statusWord(fields.status) + dependency + enabled + roles + workflow + this._errorText(fields);
  },

  _formatMessengerLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.telegram_slot) {
      return "Telegram " + fields.telegram_slot + ": " + this._statusWord(fields.status) + "; Token " + String(fields.token || "unbekannt") + this._errorText(fields);
    }
    if (fields.signal_account) {
      let phone = fields.phone ? "; Telefon " + fields.phone : "";
      return "Signal " + fields.signal_account + ": " + this._statusWord(fields.status) + phone + "; REST " + String(fields.target || "unbekannt") + this._errorText(fields);
    }
    if (fields.signal_service) {
      return "Signal-REST " + fields.signal_service + ": " + this._statusWord(fields.status) + " auf " + String(fields.target || "unbekannt") + this._errorText(fields);
    }
    if (fields.matrix_homeserver) {
      return "Matrix " + fields.matrix_homeserver + ": " + this._statusWord(fields.status) + "; " + String(fields.target || "") + this._errorText(fields);
    }
    return line;
  },

  _formatLlmLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.runtime_slot) {
      let reason = fields.reason ? "; Grund " + fields.reason : "";
      return "Runtime-Slot " + fields.runtime_slot + ": " + this._statusWord(fields.status) + reason + this._errorText(fields);
    }
    if (fields.hf_pool) {
      if (fields.target) {
        let text = "HF-Pool " + fields.hf_pool + " / " + fields.target + ": " + this._statusWord(fields.status);
        if (fields.model) {
          text += "; Modell " + fields.model;
        }
        if (fields.models_feed) {
          text += "; Feed " + this._statusWord(fields.models_feed);
        }
        if (fields.context_length) {
          text += "; Kontext " + fields.context_length;
        }
        if (fields.tools) {
          text += "; Tools " + fields.tools;
        }
        if (fields.structured_output) {
          text += "; Struktur " + fields.structured_output;
        }
        return text + this._errorText(fields);
      }
      return "HF-Pool " + fields.hf_pool + ": " + this._statusWord(fields.status) + this._errorText(fields);
    }
    if (line.indexOf("gemini_free_tier_limits ") === 0 || fields.gemini_free_tier_limits !== undefined) {
      let source = fields.source ? "; Quelle " + fields.source : "";
      let models = fields.models ? "; Modelle " + fields.models : "";
      return "Gemini Free-Tier-Limits: " + this._statusWord(fields.status) + models + source + this._errorText(fields);
    }
    if (fields.llm_route) {
      let primary = String(fields.provider || "provider?") + " / " + String(fields.model || "model?");
      let text = "Route " + fields.llm_route + ": " + primary + " (" + this._statusWord(fields.status) + ")";
      if (fields.profile) {
        text += "; Profil " + fields.profile;
      }
      if (fields.api_key_env && (fields.status === "missing_key" || fields.fallback_api_key === "missing")) {
        text += "; Key fehlt: " + fields.api_key_env;
      }
      if (fields.key_scope) {
        let keyScope = {
          instance_fallback: "instanzbezogener Fallback",
          route_env: "Route-Umgebungsvariable"
        }[fields.key_scope] || fields.key_scope;
        text += "; Quelle " + keyScope;
      }
      if (fields.free_tier_guard) {
        text += "; Free-Tier-Waechter " + fields.free_tier_guard;
      }
      let fallbackName = fields.fallback_profile || fields.fallback || "";
      let fallbackModel = fields.fallback_model || "";
      if (fallbackName || fallbackModel) {
        text += "; Ersatz bei Modell-/Key-/Limitfehlern: " + String(fallbackName || "Fallback");
        if (fallbackModel) {
          text += " -> " + fallbackModel;
        }
      }
      return text + this._errorText(fields);
    }
    if (fields.llm) {
      return "Account-LLM " + fields.llm + ": " + String(fields.provider || "?") + " / " + String(fields.model || "?") + " (" + this._statusWord(fields.status) + ")" + this._errorText(fields);
    }
    if (fields.structured_decision) {
      let source = fields.source ? "; Quelle " + fields.source : "";
      let profile = fields.profile ? "; Profil " + fields.profile : "";
      let backend = fields.provider || fields.model ? "; Backend " + String(fields.provider || "?") + " / " + String(fields.model || "?") : "";
      let routeStatus = fields.route_status ? "; Route " + this._statusWord(fields.route_status) : "";
      let fallbackName = fields.fallback_profile || fields.fallback || "";
      let fallbackModel = fields.fallback_model || "";
      let fallback = "";
      if (fallbackName || fallbackModel) {
        fallback = "; Ersatz " + String(fallbackName || "Fallback");
        if (fallbackModel) {
          fallback += " -> " + fallbackModel;
        }
      }
      return "Account-Entscheider " + fields.structured_decision + ": " + this._statusWord(fields.status) + source + profile + backend + routeStatus + fallback + this._errorText(fields);
    }
    if (fields.local_transcription) {
      let backend = fields.backend ? "; Backend " + fields.backend : "";
      let model = fields.model ? "; Modell " + fields.model : "";
      let engine = fields.engine ? "; Engine " + fields.engine : "";
      return "Lokale Transkription " + fields.local_transcription + ": " + this._statusWord(fields.status) + backend + model + engine + this._errorText(fields);
    }
    if (fields.bibliothekar) {
      let backend = fields.backend ? "; Backend " + fields.backend : "";
      let store = fields.store ? "; Speicher " + fields.store : "";
      let collection = fields.collection ? "; Collection " + fields.collection : "";
      return "Bibliothekar " + fields.bibliothekar + ": " + this._statusWord(fields.status) + backend + store + collection + this._errorText(fields);
    }
    return line;
  },

  _formatApiBudgetLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.api_budget) {
      let text = "Route " + fields.api_budget + ": " + String(fields.provider || "?") + " / " + String(fields.model || "?") + " (" + this._statusWord(fields.status) + ")";
      if (fields.profile) {
        text += "; Profil " + fields.profile;
      }
      text += "; Key " + String(fields.key || "?");
      if (fields.key_env) {
        text += " via " + fields.key_env;
      }
      if (fields.key_scope) {
        let keyScope = {
          instance_fallback: "instanzbezogener Fallback",
          route_env: "Route-Umgebungsvariable"
        }[fields.key_scope] || fields.key_scope;
        text += "; Quelle " + keyScope;
      }
      if (fields.key_ring) {
        text += "; Ring " + fields.key_ring;
      }
      if (fields.key_instances) {
        text += "; Instanzen " + fields.key_instances;
      }
      if (fields.google_mode) {
        text += "; Google " + fields.google_mode;
      }
      if (fields.store) {
        text += "; Store " + this._booleanWord(fields.store);
      }
      if (fields.billing) {
        text += "; Abrechnung " + fields.billing;
      }
      if (fields.limits) {
        text += "; Limits " + fields.limits;
      }
      if (fields.costs) {
        text += "; Kosten " + fields.costs;
      }
      if (fields.tokens) {
        text += "; Tokens " + fields.tokens;
      }
      if (fields.max_output_tokens) {
        text += "; Max-Output " + fields.max_output_tokens;
      }
      return text + this._errorText(fields);
    }
    if (fields.codex_usage) {
      let stale = fields.stale_hours ? "; Alter " + fields.stale_hours + "h" : "";
      let status = this._codexUsageIsStale(fields) ? "stale" : fields.status;
      return "codex-usage: " + this._statusWord(status) + "; Snapshots " + String(fields.snapshots || "0") + stale + this._errorText(fields);
    }
    if (fields.codex_usage_account) {
      return "codex-usage " + fields.codex_usage_account + ": " + this._statusWord(fields.status) + "; 5h " + String(fields.five_hour || "?") + "; Woche " + String(fields.weekly || "?") + this._errorText(fields);
    }
    return line;
  },

  _formatProjectHistoryLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.codex_history_repo) {
      let repo = fields.repo || "?";
      let latestPrefix = fields.latest_prefix ? "; zuletzt " + String(fields.latest_prefix).replace(/_/g, " ") : "";
      let latestTitle = fields.latest_title ? " " + String(fields.latest_title).replace(/_/g, " ") : "";
      let latestStatus = fields.latest_status ? "; letzter Status " + this._statusWord(fields.latest_status) : "";
      let latestKind = fields.latest_kind ? "; Typ " + this._codexHistoryKindLabel(fields.latest_kind) : "";
      return "Repo-History " + repo + " (" + fields.codex_history_repo + "): " + this._statusWord(fields.status)
        + "; " + this._codexHistoryQueueLabel(fields) + " " + String(fields.queued || "0")
        + "; fehlgeschlagen " + String(fields.failed || "0")
        + "; gesamt " + String(fields.total || "0")
        + this._codexHistoryProblemText(fields)
        + this._codexHistoryMixText(fields)
        + latestPrefix + latestTitle + latestStatus + latestKind + this._errorText(fields);
    }
    if (fields.codex_history) {
      let latestRepo = fields.latest_repo ? "; zuletzt " + fields.latest_repo : "";
      let latestPrefix = fields.latest_prefix ? " " + String(fields.latest_prefix).replace(/_/g, " ") : "";
      let latestKind = fields.latest_kind ? "; Typ " + this._codexHistoryKindLabel(fields.latest_kind) : "";
      return "Codex-History " + fields.codex_history + ": " + this._statusWord(fields.status)
        + "; " + this._codexHistoryQueueLabel(fields) + " " + String(fields.queued || "0")
        + "; fehlgeschlagen " + String(fields.failed || "0")
        + "; gesamt " + String(fields.total || "0")
        + this._codexHistoryProblemText(fields)
        + this._codexHistoryMixText(fields)
        + latestRepo + latestPrefix + latestKind + this._errorText(fields);
    }
    return line;
  },

  _codexHistoryQueueLabel: function(fields) {
    return fields && fields.dispatch_mode === "bridge" && fields.dispatch_role === "source"
      ? "lokale Outbox offen"
      : "offen";
  },

  _codexHistoryProblemText: function(fields) {
    let parts = [];
    let skipped = this._nonNegativeInt((fields || {}).skipped, 0);
    if (skipped > 0) {
      parts.push("uebersprungen " + String(skipped));
    }
    if (fields && fields.skip_reasons) {
      parts.push("Grund " + String(fields.skip_reasons).replace(/_/g, " "));
    } else if (fields && fields.problem_statuses) {
      parts.push("Status " + String(fields.problem_statuses).replace(/_/g, " "));
    }
    return parts.length > 0 ? "; " + parts.join("; ") : "";
  },

  _codexHistoryMixText: function(fields) {
    let parts = [];
    let runSummaries = this._nonNegativeInt((fields || {}).run_summaries, 0);
    let strategies = this._nonNegativeInt((fields || {}).strategies, 0);
    let graphs = this._nonNegativeInt((fields || {}).graphs, 0);
    let other = this._nonNegativeInt((fields || {}).other, 0);
    if (runSummaries > 0) {
      parts.push("Runs " + String(runSummaries));
    }
    if (strategies > 0) {
      parts.push("Strategie " + String(strategies));
    }
    if (graphs > 0) {
      parts.push("Graphen " + String(graphs));
    }
    if (other > 0) {
      parts.push("Sonstige " + String(other));
    }
    return parts.length > 0 ? "; " + parts.join(" / ") : "";
  },

  _codexHistoryKindLabel: function(kind) {
    let value = String(kind || "");
    let kindLabels = {
      codex_run_summary: "Run-Summary",
      codex_strategy_analysis: "Strategieanalyse",
      codex_graph_artifact: "Graph-Artefakt"
    };
    return _hasOwn(kindLabels, value) ? kindLabels[value] : value.replace(/_/g, " ");
  },

  _populateProjectHistoryDrilldown: function(lines) {
    let repos = this._codexHistoryRepoDetails(lines);
    let pool = this._ensureProjectHistoryDrilldownPool();
    let hasRepos = repos.length > 0;
    this._setMenuLineVisible(pool.separator, hasRepos);
    this._setMenuLineVisible(pool.header, hasRepos);
    for (let i = 0; i < pool.items.length; i++) {
      let visible = i < repos.length;
      let entry = pool.items[i];
      if (visible) {
        let repo = repos[i];
        this._setMenuLineText(entry.item, this._shortText("Repo " + repo.repo + " (" + repo.instance + ")", 72));
        this._setMenuLineText(entry.lines[0], "Status: " + this._statusWord(repo.status));
        this._setMenuLineText(entry.lines[1], "Queue: " + repo.queueLabel + " " + String(repo.queued) + " | fehlgeschlagen " + String(repo.failed) + " | gesamt " + String(repo.total));
        this._setMenuLineText(entry.lines[2], "Typen: " + repo.mix);
        this._setMenuLineText(entry.lines[3], "Letzter Eintrag: " + repo.latest);
      }
      this._setMenuLineVisible(entry.item, visible);
    }
    let overflow = repos.length > MENU_LINE_LIMIT;
    if (overflow) {
      this._setMenuLineText(pool.overflow, _("Weitere Repos: ") + String(repos.length - MENU_LINE_LIMIT));
    }
    this._setMenuLineVisible(pool.overflow, overflow);
  },

  _ensureProjectHistoryDrilldownPool: function() {
    let menu = this.projectMenu.menu;
    let existing = this.projectHistoryDrilldownPool;
    if (existing && existing.menu === menu) {
      return existing;
    }
    let separator = new PopupMenu.PopupSeparatorMenuItem();
    let header = this._menuLine(_("Codex-History Drilldown"), false);
    this._setMenuLineVisible(separator, false);
    this._setMenuLineVisible(header, false);
    menu.addMenuItem(separator);
    menu.addMenuItem(header);
    let items = [];
    for (let i = 0; i < MENU_LINE_LIMIT; i++) {
      let item = new PopupMenu.PopupSubMenuMenuItem("");
      this._styleSubmenu(item);
      let detailLines = [];
      for (let detailIndex = 0; detailIndex < 4; detailIndex++) {
        let detail = this._menuLine("", false);
        item.menu.addMenuItem(detail);
        detailLines.push(detail);
      }
      this._setMenuLineVisible(item, false);
      menu.addMenuItem(item);
      items.push({ item: item, lines: detailLines });
    }
    let overflow = this._menuLine("", false);
    this._setMenuLineVisible(overflow, false);
    menu.addMenuItem(overflow);
    this.projectHistoryDrilldownPool = {
      menu: menu,
      separator: separator,
      header: header,
      items: items,
      overflow: overflow
    };
    return this.projectHistoryDrilldownPool;
  },

  _codexHistoryRepoDetails: function(lines) {
    let repos = [];
    for (let line of lines || []) {
      let fields = this._parseFields(line);
      if (!fields.codex_history_repo) {
        continue;
      }
      let latestParts = [];
      if (fields.latest_prefix) {
        latestParts.push(String(fields.latest_prefix).replace(/_/g, " "));
      }
      if (fields.latest_title) {
        latestParts.push(String(fields.latest_title).replace(/_/g, " "));
      }
      if (fields.latest_status) {
        latestParts.push(this._statusWord(fields.latest_status));
      }
      if (fields.latest_kind) {
        latestParts.push(this._codexHistoryKindLabel(fields.latest_kind));
      }
      repos.push({
        instance: fields.codex_history_repo || "?",
        repo: fields.repo || "?",
        status: fields.status || "unknown",
        queued: this._nonNegativeInt(fields.queued, 0),
        failed: this._nonNegativeInt(fields.failed, 0),
        total: this._nonNegativeInt(fields.total, 0),
        queueLabel: this._codexHistoryQueueLabel(fields),
        mix: (this._codexHistoryMixText(fields).replace(/^; /, "") || "keine Typdaten"),
        latest: latestParts.join(" | ") || "kein Eintrag"
      });
    }
    repos.sort((left, right) => {
      let severity = this._statusValueIsProblem(right.status) - this._statusValueIsProblem(left.status);
      if (severity !== 0) {
        return severity;
      }
      return String(left.repo).localeCompare(String(right.repo)) || String(left.instance).localeCompare(String(right.instance));
    });
    return repos;
  },

  _formatMemoryLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.qdrant) {
      let fallback = fields.fallback ? "; Ersatzsuche: " + fields.fallback : "";
      return "Semantischer Index " + fields.qdrant + ": " + this._statusWord(fields.status) + fallback + this._errorText(fields);
    }
    if (fields.qdrant_collection) {
      return "Qdrant Collection " + fields.qdrant_collection + ": " + this._statusWord(fields.status) + "; Vektor " + String(fields.vector_size || "?") + "; Embedding " + String(fields.embedding_model || "?") + this._errorText(fields);
    }
    if (fields.memory_index) {
      return "Memory Index " + fields.memory_index + ": " + this._statusWord(fields.status) + "; Backend " + String(fields.backend || "?") + "; Semantik " + String(fields.semantic || "?") + this._errorText(fields);
    }
    return line;
  },

  _accountStatusLines: function(lines) {
    return this._problemStatusLines(lines);
  },

  _lineHasProblemStatus: function(fields) {
    let values = fields || {};
    if (this._codexUsageIsStale(values)) {
      return true;
    }
    if (this._statusFlagIsSet(values.error)) {
      return true;
    }
    if (this._statusFieldHasProblem(values, "status")) {
      return true;
    }
    for (let key of SECONDARY_PROBLEM_STATUS_FIELDS) {
      if (this._statusFieldHasProblem(values, key)) {
        return true;
      }
    }
    for (let key of FLAG_PROBLEM_STATUS_FIELDS) {
      if (this._statusFlagIsSet(values[key])) {
        return true;
      }
    }
    for (let key in FORCED_PROBLEM_STATUS_FIELDS) {
      if (this._statusFlagIsSet(values[key])) {
        return true;
      }
    }
    return false;
  },

  _statusFlagIsSet: function(value) {
    let normalized = this._stripOuterStatusQuotes(value).toLowerCase();
    return Boolean(normalized) && !_hasOwn(NEUTRAL_FLAG_VALUES, normalized);
  },

  _statusFieldHasProblem: function(fields, key) {
    let value = (fields || {})[key];
    if (!value) {
      return false;
    }
    return this._statusValueIsProblem(value);
  },

  _statusValueIsProblem: function(value) {
    let normalized = this._stripOuterStatusQuotes(value).toLowerCase();
    for (let status of PROBLEM_STATUSES) {
      if (normalized === status) {
        return true;
      }
    }
    return false;
  },

  _fallbackReferenceIsSet: function(fields) {
    for (let key of ["fallback", "fallback_profile", "fallback_model", "offload_profile"]) {
      let value = this._stripOuterStatusQuotes((fields || {})[key]).toLowerCase();
      if (!value) {
        continue;
      }
      return !_hasOwn(FALLBACK_SENTINEL_VALUES, value);
    }
    return false;
  },

  _codexUsageIsStale: function(fields) {
    let staleHours = this._strictInt((fields || {}).stale_hours);
    return Boolean((fields || {}).codex_usage) && staleHours >= CODEX_USAGE_STALE_WARNING_HOURS;
  },

  _formatAccountLine: function(line) {
    let fields = this._parseFields(line);
    if (fields.account_identity_notice) {
      if (String(fields.code || "").trim() === "runtime_channel_without_identity" && String(fields.channel || "").trim() === "signal") {
        return "Signal-Verknuepfung " + fields.account_identity_notice
          + ": Hinweis; 1. in einem bereits verknuepften privaten Chat /register oder /rotate_secret ausfuehren"
          + "; 2. im privaten Signal-Chat /login <account_id> <secret> senden"
          + "; /register in Signal nur fuer ein absichtlich getrenntes Konto verwenden";
      }
      let message = fields.message ? "; " + fields.message : "";
      let action = fields.action ? "; Aktion " + fields.action : "";
      return "Account-Identitaet " + fields.account_identity_notice + ": Hinweis" + message + action;
    }
    if (fields.account_identity_warning) {
      if (String(fields.code || "").trim() === "runtime_channel_without_identity" && String(fields.channel || "").trim() === "signal") {
        return "Signal-Verknuepfung " + fields.account_identity_warning
          + ": erforderlich; 1. in einem bereits verknuepften privaten Chat /register oder /rotate_secret ausfuehren"
          + "; 2. im privaten Signal-Chat /login <account_id> <secret> senden"
          + "; /register in Signal nur fuer ein absichtlich getrenntes Konto verwenden";
      }
      let message = fields.message ? "; " + fields.message : "";
      let action = fields.action ? "; Aktion " + fields.action : "";
      return "Account-Identitaet " + fields.account_identity_warning + ": Warnung" + message + action;
    }
    if (fields.admin_accounts) {
      let source = fields.source ? "; Quelle " + fields.source : "";
      let counts = "; Accounts " + String(fields.accounts || "?")
        + "; Lokal " + String(fields.local || "?")
        + "; Cross-Instanz " + String(fields.cross_instance || "?")
        + "; Nicht-lokal " + String(fields.not_local || "?")
        + "; Routbar " + String(fields.routable || "?")
        + "; Warnungen " + String(fields.warnings || "0")
        + "; Ungueltig " + String(fields.invalid || "0");
      return "Admin-Gruppe " + fields.admin_accounts + ": " + this._statusWord(fields.status) + counts + source + this._errorText(fields);
    }
    if (fields.admin_account) {
      let channel = fields.channel ? "; Kanal " + fields.channel : "";
      let slot = fields.slot ? "; Slot " + fields.slot : "";
      let sourceInstance = fields.source_instance ? "; Quelle " + fields.source_instance : "";
      return "Admin-Konto " + this._shortText(fields.admin_account, 56) + ": " + this._statusWord(fields.status) + channel + slot + sourceInstance + this._errorText(fields);
    }
    if (fields.account_identity) {
      return "Account-Identitaet " + fields.account_identity + ": " + this._statusWord(fields.status) + "; Runtime " + String(fields.runtime_slots || "?") + "; Identitaeten " + String(fields.identities || "?") + this._errorText(fields);
    }
    if (fields.account_memory_recovery) {
      let command = fields.command ? "; Kommando " + fields.command : "";
      return "Account-Memory-Recovery " + fields.account_memory_recovery + ": " + this._statusWord(fields.status) + command + this._errorText(fields);
    }
    if (fields.account_memory_recovery_legacy) {
      let command = fields.command ? "; Preflight " + fields.command : "";
      let applyCommand = fields.apply_command ? "; Import " + fields.apply_command : "";
      let sourceCount = fields.sources ? "; Quellen " + fields.sources : "";
      let entryCount = fields.entries ? "; Eintraege " + fields.entries : "";
      return "Account-Memory-Legacy-Recovery " + fields.account_memory_recovery_legacy + ": " + this._statusWord(fields.status) + sourceCount + entryCount + command + applyCommand + this._errorText(fields);
    }
    if (fields.account_memory) {
      return "Account-Memory " + fields.account_memory + ": " + this._statusWord(fields.status) + this._errorText(fields);
    }
    if (fields.account_crypto) {
      return "Account-Crypto " + fields.account_crypto + ": " + this._statusWord(fields.status) + "; Mapping " + String(fields.mapping || "?") + "; Memory " + String(fields.memory || "?") + "; Keyring " + String(fields.keyring || "?") + this._errorText(fields);
    }
    if (fields.account_storage_preflight) {
      return "Account-Storage: " + this._statusWord(fields.status) + this._errorText(fields);
    }
    if (fields.mcp_tools) {
      return "MCP-Tools " + fields.mcp_tools;
    }
    return line;
  },

  _errorText: function(fields) {
    let values = ["error", "route_error", "fallback_error", "offload_error"];
    let value = "";
    for (let key of values) {
      let candidate = String((fields || {})[key] || "").trim();
      if (candidate) {
        value = candidate;
        break;
      }
    }
    let warning = String((fields || {}).warning || "").trim();
    if (!this._statusFlagIsSet(warning)) {
      warning = "";
    }
    let text = value ? "; Fehler " + value : "";
    return warning ? text + "; Warnung " + warning : text;
  },

  _statusWord: function(status) {
    let value = String(status || "unknown").trim().toLowerCase();
    let labels = {
      acknowledged: "bestaetigt",
      accepted: "akzeptiert",
      available: "verfuegbar",
      broken: "defekt",
      cancelled: "abgebrochen",
      configured: "konfiguriert",
      config_conflict: "Konfigurationskonflikt",
      cooldown: "Cooldown",
      degraded: "eingeschraenkt",
      disabled: "deaktiviert",
      delivered: "zugestellt",
      dispatching: "wird gesendet",
      enabled: "aktiv",
      empty: "leer",
      error: "Fehler",
      failed: "fehlgeschlagen",
      fallback_defaults: "konservative Ersatzwerte",
      healthy: "gesund",
      installed: "installiert",
      duplicate: "Duplikat",
      imported: "importiert",
      invalid: "ungueltig",
      missing_key: "Key fehlt",
      missing: "fehlt",
      never: "noch nie aktualisiert",
      needed: "benoetigt",
      no_limits_found: "keine Limits gefunden",
      not_applicable: "nicht anwendbar",
      not_configured: "nicht konfiguriert",
      none: "nicht vorhanden",
      ok: "ok",
      planned: "geplant",
      mixed: "gemischt",
      partial: "teilweise",
      queued: "wartet",
      reachable: "erreichbar",
      ready: "bereit",
      rebuilt: "neu aufgebaut",
      registered: "registriert",
      routable: "routbar",
      schema_mismatch: "Schema passt nicht",
      review_pending: "Pruefung offen",
      sent: "gesendet",
      skipped: "uebersprungen",
      stale: "veraltet",
      unknown: "unbekannt",
      unavailable: "nicht verfuegbar",
      unreachable: "nicht erreichbar",
      unsupported: "nicht unterstuetzt",
      unreadable: "nicht lesbar",
      readable: "lesbar",
      warning: "Warnung"
    };
    return _hasOwn(labels, value) ? labels[value] : value;
  },

  _runtimeVersionText: function(payload) {
    if (!this._isJsonObject(payload)) {
      return "";
    }
    let version = String(payload.version || "").trim();
    let status = String(payload.status || "").trim().toLowerCase();
    if (status === "matched" && version) {
      return version;
    }
    if (version) {
      return version + " (" + this._statusWord(status || "unknown") + ")";
    }
    if (status === "missing") {
      return "nicht ermittelt";
    }
    return status ? this._statusWord(status) : "unbekannt";
  },

  _booleanWord: function(value) {
    let normalized = String(value || "").trim().toLowerCase();
    if (["1", "true", "yes", "on"].indexOf(normalized) >= 0) {
      return "ja";
    }
    if (["0", "false", "no", "off"].indexOf(normalized) >= 0) {
      return "nein";
    }
    return String(value || "?");
  },

  _appendCodexUsageActions: function() {
    this.apiMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this.apiMenu.menu.addMenuItem(this._actionItem(_("codex-usage latest"), () => this._openCodexUsage(["latest"])));
    this.apiMenu.menu.addMenuItem(this._actionItem(_("codex-usage latest JSON"), () => this._openCodexUsage(["latest", "--format", "json"])));
    this.apiMenu.menu.addMenuItem(this._actionItem(_("codex-usage paths"), () => this._openCodexUsage(["paths"])));
    this.apiMenu.menu.addMenuItem(this._actionItem(_("codex-usage Repo oeffnen"), () => this._openPath(this._codexUsagePath())));
  },

  _parseFields: function(line) {
    let fields = Object.create(null);
    let text = String(line || "");
    let matches = [];
    let quoted = this._quotedCharacterIndexes(text);
    let pattern = /(^|\s)([A-Za-z_][A-Za-z0-9_-]*)=/g;
    let match = null;
    while ((match = pattern.exec(text)) !== null) {
      let keyStart = match.index + String(match[1] || "").length;
      let key = String(match[2] || "").trim();
      if (key && !quoted[keyStart]) {
        matches.push({
          key: key,
          keyStart: keyStart,
          valueStart: keyStart + key.length + 1
        });
      }
    }
    for (let i = 0; i < matches.length; i++) {
      let valueEnd = this._fieldValueEnd(text, matches, i);
      let value = text.slice(matches[i].valueStart, valueEnd).trim();
      if (_hasOwn(STATUS_FIELD_BOUNDARY_KEYS, matches[i].key)) {
        value = value.toLowerCase();
      }
      fields[matches[i].key] = value;
      while (i + 1 < matches.length && matches[i + 1].keyStart < valueEnd) {
        i++;
      }
    }
    return fields;
  },

  _quotedCharacterIndexes: function(text) {
    let indexes = {};
    for (let i = 0; i < text.length; i++) {
      let value = text.charAt(i);
      let quoteIndex = i + 1;
      if (value === "=") {
        while (quoteIndex < text.length && (text.charAt(quoteIndex) === " " || text.charAt(quoteIndex) === "\t")) {
          quoteIndex++;
        }
      }
      let nextValue = quoteIndex < text.length ? text.charAt(quoteIndex) : "";
      if (value === "=" && (nextValue === "\"" || nextValue === "'" || nextValue === "`")) {
        let quote = nextValue;
        let openingQuoteIndex = quoteIndex;
        let candidate = {};
        let closed = false;
        while (quoteIndex < text.length) {
          candidate[quoteIndex] = true;
          if (text.charAt(quoteIndex) === "\\" && quoteIndex + 1 < text.length) {
            candidate[quoteIndex + 1] = true;
            quoteIndex += 2;
            continue;
          }
          if (quoteIndex > openingQuoteIndex && text.charAt(quoteIndex) === quote) {
            closed = true;
            break;
          }
          quoteIndex++;
        }
        if (closed) {
          for (let key in candidate) {
            indexes[key] = true;
          }
          i = quoteIndex;
        }
      }
    }
    return indexes;
  },

  _fieldValueEnd: function(text, matches, index) {
    let key = String((matches[index] || {}).key || "");
    if (!_hasOwn(FREE_TEXT_STATUS_FIELDS, key)) {
      return index + 1 < matches.length ? matches[index + 1].keyStart : text.length;
    }
    let boundaries = _hasOwn(FREE_TEXT_STATUS_FIELD_BOUNDARIES, key) ? FREE_TEXT_STATUS_FIELD_BOUNDARIES[key] : {};
    for (let i = index + 1; i < matches.length; i++) {
      if (_hasOwn(boundaries, matches[i].key) || this._fieldMatchIsStructuredBoundary(text, matches, i)) {
        return matches[i].keyStart;
      }
    }
    return text.length;
  },

  _fieldMatchIsStructuredBoundary: function(text, matches, index) {
    let match = matches[index] || {};
    if (!_hasOwn(STATUS_FIELD_BOUNDARY_KEYS, match.key)) {
      return false;
    }
    let valueEnd = index + 1 < matches.length ? matches[index + 1].keyStart : text.length;
    let value = text.slice(match.valueStart, valueEnd).trim().toLowerCase();
    return this._statusValueIsProblem(value) || _hasOwn(STATUS_FIELD_NEUTRAL_BOUNDARY_VALUES, value);
  },

  _populateLines: function(menu, lines, emptyText) {
    let pool = this._ensureLinePool(menu);
    let values = (lines || []).slice(0, MENU_LINE_LIMIT);
    if ((lines || []).length > MENU_LINE_LIMIT) {
      values.push(_("Weitere Zeilen: ") + String(lines.length - MENU_LINE_LIMIT));
    }
    if (values.length === 0) {
      values.push(emptyText);
    }
    for (let i = 0; i < pool.length; i++) {
      let visible = i < values.length;
      if (visible) {
        this._setMenuLineText(pool[i], values[i]);
      }
      this._setMenuLineVisible(pool[i], visible);
    }
  },

  _ensureLinePool: function(menu) {
    if (Array.isArray(menu._teebotusLinePool)) {
      return menu._teebotusLinePool;
    }
    let pool = [];
    for (let i = 0; i <= MENU_LINE_LIMIT; i++) {
      let item = this._menuLine("", false);
      this._setMenuLineVisible(item, false);
      menu.addMenuItem(item);
      pool.push(item);
    }
    menu._teebotusLinePool = pool;
    return pool;
  },

  _setMenuLineText: function(item, text) {
    if (!item || !item.label) {
      return;
    }
    let value = this._shortText(String(text), MAX_MENU_LINE_CHARS);
    if (item.label.set_text) {
      item.label.set_text(value);
    } else {
      item.label.text = value;
    }
    this._styleMenuItemLabel(item, {
      maxWidthEm: Number(item._teebotusLabelMaxWidthEm || SUBMENU_LABEL_WIDTH_EM),
      wrap: value.length > MENU_LINE_WRAP_THRESHOLD
    });
  },

  _hideLinePool: function(menu) {
    let pool = this._ensureLinePool(menu);
    for (let item of pool) {
      this._setMenuLineVisible(item, false);
    }
  },

  _setMenuLineVisible: function(item, visible) {
    if (!item || !item.actor) {
      return;
    }
    if (visible && item.actor.show) {
      item.actor.show();
    } else if (!visible && item.actor.hide) {
      item.actor.hide();
    } else {
      item.actor.visible = Boolean(visible);
    }
  },

  _appendLines: function(menu, lines, emptyText) {
    let values = lines || [];
    if (values.length === 0) {
      menu.addMenuItem(this._menuLine(emptyText, false));
      return;
    }
    for (let i = 0; i < values.length && i < MENU_LINE_LIMIT; i++) {
      menu.addMenuItem(this._menuLine(values[i], false));
    }
    if (values.length > MENU_LINE_LIMIT) {
      menu.addMenuItem(this._menuLine(_("Weitere Zeilen: ") + String(values.length - MENU_LINE_LIMIT), false));
    }
  },

  _refreshStatus: function() {
    if (this.appletRemoved) {
      return;
    }
    this._refreshHistoryDispatcherStatus();
    if (this.statusRunning) {
      this.statusRefreshPending = true;
      return;
    }
    this.statusRunning = true;
    this.statusRefreshPending = false;
    this._setPanelState("refreshing");
    this._spawnJson(this._statusCommand(), (payload, error) => {
      this.statusRunning = false;
      if (error) {
        this.lastError = error;
        if (this.statusPayload) {
          this.statusText = this._statusSummary(this.statusPayload) + " | " + _("Statusfehler: ") + this._shortText(error, 80);
        } else {
          this.statusPayload = null;
          this.statusText = _("Statusfehler: ") + this._shortText(error, 80);
        }
      } else {
        this.statusPayload = payload;
        this.lastError = "";
        this.statusText = this._statusSummary(payload);
      }
      this._refreshMenuContents();
      this._updatePanel();
      if (this.statusRefreshPending && !this.appletRemoved) {
        this.statusRefreshPending = false;
        this._refreshStatus();
      }
    }, this._repoPath(), { timeoutMs: (this._statusTimeoutSeconds() + STATUS_HELPER_OVERHEAD_SECONDS + STATUS_TIMEOUT_GRACE_SECONDS) * 1000 });
  },

  _statusCommand: function() {
    return this._pythonArgs().concat([
      "-m",
      "TeeBotus.cinnamon_applet",
      "status",
      "--repo-root",
      this._repoPath(),
      "--channels",
      this._channels(),
      "--unit",
      this._runtimeUnit(),
      "--qdrant-unit",
      this._qdrantUnit(),
      "--qdrant-url",
      this._qdrantUrl(),
      "--python",
      this._pythonPath(),
      "--timeout",
      String(this._statusTimeoutSeconds())
    ]);
  },

  _statusSummary: function(payload) {
    let unit = payload.unit || {};
    let health = payload.health || {};
    let runtime = payload.runtime || {};
    let summary = runtime.summary || {};
    let counts = runtime.status_counts || {};
    let dispatcherProblems = this._historyDispatcherProblemCount();
    let bad = this._healthProblemTotal(health, summary, counts) + dispatcherProblems;
    let state = this._shortText(String(unit.active_state || "unknown"), 80);
    let instances = this._shortText(String(summary.instances || "?"), 160);
    let channels = this._shortText(String(summary.channels || this._channels()), 160);
    let qdrant = payload.qdrant || {};
    let vectors = this._qdrantCollectionCount(qdrant.collections || {}, "teebotus_user_memory");
    let vectorText = vectors > 0 ? " | Vektoren " + String(vectors) : "";
    let healthStatus = String(health.status || (payload.ok ? "ok" : "warning")).trim().toLowerCase();
    if (dispatcherProblems > 0 && healthStatus === "ok") {
      healthStatus = "warning";
    }
    let healthText = this._statusWord(healthStatus);
    let dispatcherText = this._historyDispatcherHealthText();
    let breakdown = this._actionableProblemBreakdownText(health, summary, counts);
    let informational = this._informationalHealthText(health, summary);
    let actionableDetails = this._actionableRuntimeDetailsText(payload);
    let commandBreakdown = this._commandProblemBreakdownText(health);
    let qdrantBreakdown = this._qdrantProblemBreakdownText(health);
    let runtimeDiagnostics = this._runtimeDiagnosticsText(payload);
    let result;
    if (bad > 0) {
      let problemLabel = health.status === "broken" ? "Probleme " : "Warnungen ";
      result = problemLabel + String(bad) + breakdown + actionableDetails + informational + commandBreakdown + qdrantBreakdown + dispatcherText + " | Health " + healthText + " | Unit " + state + " | " + instances + " | " + channels + vectorText + runtimeDiagnostics;
    } else {
      result = "Health " + healthText + informational + actionableDetails + " | Unit " + state + " | " + instances + " | " + channels + vectorText + breakdown + commandBreakdown + qdrantBreakdown + dispatcherText + runtimeDiagnostics;
    }
    return this._shortText(result, MAX_PANEL_STATUS_CHARS);
  },

  _healthProblemTotal: function(health, summary, counts) {
    let total = this._nonNegativeInt((health || {}).total_problem_count, null);
    if (this._nonNegativeInt((health || {}).classification_version, 0) >= 2 && total !== null) {
      let actionableCount = Math.max(
        this._nonNegativeInt((health || {}).actionable_problem_count, 0),
        this._nonNegativeInt((summary || {}).actionable_problem_status_count, 0),
        this._problemBreakdownCount((health || {}).actionable_problem_statuses),
        this._problemBreakdownCount((summary || {}).actionable_problem_statuses)
      );
      if (!this._healthV2HasClassification(health, summary)) {
        actionableCount = Math.max(
          actionableCount,
          this._problemBreakdownCount(this._healthV2FallbackActionableStatuses(health, summary, counts))
        );
      }
      let commandTotal = this._nonNegativeInt((health || {}).command_problem_count, 0);
      let qdrantRuntimeTotal = this._nonNegativeInt((health || {}).qdrant_runtime_problem_count, 0);
      let qdrantTotal = Math.max(
        this._nonNegativeInt((health || {}).qdrant_problem_count, 0),
        qdrantRuntimeTotal,
        this._nonNegativeInt((health || {}).qdrant_probe_problem_count, 0),
        this._nonNegativeInt((health || {}).qdrant_unit_problem_count, 0)
      );
      let runtimeTotal = this._nonNegativeInt((health || {}).runtime_problem_count, 0);
      runtimeTotal = Math.max(runtimeTotal, Math.max(0, actionableCount - qdrantRuntimeTotal));
      let derivedTotal = commandTotal + runtimeTotal + qdrantTotal;
      let healthStatus = String((health || {}).status || "").trim().toLowerCase();
      if (healthStatus === "broken" || healthStatus === "warning") {
        derivedTotal = Math.max(derivedTotal, 1);
      }
      return Math.max(total, actionableCount, derivedTotal);
    }
    let qdrantRuntimeTotal = this._nonNegativeInt((health || {}).qdrant_runtime_problem_count, 0);
    let textProblemTotal = Math.max(
      this._problemBreakdownCount((health || {}).problem_statuses),
      this._problemBreakdownCount((summary || {}).problem_statuses)
    );
    if (total !== null && total > 0) {
      return Math.max(total, Math.max(0, textProblemTotal - qdrantRuntimeTotal));
    }
    let runtimeTotal = this._nonNegativeInt((health || {}).runtime_problem_count, null);
    let runtimeDerived = false;
    if (runtimeTotal === null || runtimeTotal <= 0) {
      let healthProblemCount = this._nonNegativeInt((health || {}).problem_status_count, null);
      let summaryProblemCount = this._nonNegativeInt((summary || {}).problem_status_count, 0);
      runtimeTotal = Math.max(healthProblemCount === null ? 0 : healthProblemCount, summaryProblemCount);
      runtimeDerived = true;
      runtimeTotal = Math.max(runtimeTotal, this._problemStatusCount(counts));
    }
    if (runtimeDerived) {
      runtimeTotal = Math.max(0, runtimeTotal - qdrantRuntimeTotal);
    }
    let commandTotal = this._nonNegativeInt((health || {}).command_problem_count, 0);
    let qdrantTotal = this._nonNegativeInt((health || {}).qdrant_problem_count, 0);
    qdrantTotal = Math.max(
      qdrantTotal,
      this._nonNegativeInt((health || {}).qdrant_runtime_problem_count, 0),
      this._nonNegativeInt((health || {}).qdrant_probe_problem_count, 0),
      this._nonNegativeInt((health || {}).qdrant_unit_problem_count, 0)
    );
    let derivedTotal = runtimeTotal + commandTotal + qdrantTotal;
    if ((summary || {}).output_truncated === true) {
      derivedTotal = Math.max(derivedTotal, 1);
    }
    let healthStatus = String((health || {}).status || "").trim().toLowerCase();
    if (healthStatus === "broken" || healthStatus === "warning") {
      derivedTotal = Math.max(derivedTotal, 1);
    }
    return Math.max(derivedTotal, Math.max(0, textProblemTotal - qdrantRuntimeTotal));
  },

  _healthV2HasClassification: function(health, summary) {
    return [health || {}, summary || {}].some(function(source) {
      return Object.prototype.hasOwnProperty.call(source, "actionable_problem_count")
        || Object.prototype.hasOwnProperty.call(source, "actionable_problem_statuses")
        || Object.prototype.hasOwnProperty.call(source, "informational_problem_count")
        || Object.prototype.hasOwnProperty.call(source, "informational_problem_statuses");
    });
  },

  _healthV2FallbackActionableStatuses: function(health, summary, counts) {
    let rawCounts = this._problemStatusCountsFromSources(health, summary, counts);
    let actionable = [];
    for (let status of PROBLEM_STATUSES) {
      let rawCount = this._nonNegativeInt(rawCounts[status], 0);
      let informationalCount = Math.max(
        this._problemBreakdownCountForStatus((health || {}).informational_problem_statuses, status),
        this._problemBreakdownCountForStatus((summary || {}).informational_problem_statuses, status)
      );
      let count = Math.max(0, rawCount - informationalCount);
      if (count > 0) {
        actionable.push(status + ":" + String(count));
      }
    }
    return actionable.join(",");
  },

  _problemStatusCountsFromSources: function(health, summary, counts) {
    let merged = {};
    let sources = [
      counts || {},
      this._problemCountsFromBreakdown((health || {}).problem_statuses),
      this._problemCountsFromBreakdown((summary || {}).problem_statuses)
    ];
    for (let source of sources) {
      for (let status of PROBLEM_STATUSES) {
        let value = this._nonNegativeInt(source[status], 0);
        merged[status] = Math.max(this._nonNegativeInt(merged[status], 0), value);
      }
    }
    return merged;
  },

  _problemCountsFromBreakdown: function(value) {
    let result = {};
    for (let part of this._stripOuterStatusQuotes(value).split(",")) {
      let index = part.indexOf(":");
      if (index < 1) {
        continue;
      }
      let status = this._stripOuterStatusQuotes(part.slice(0, index)).toLowerCase();
      if (PROBLEM_STATUSES.indexOf(status) < 0) {
        continue;
      }
      let count = this._nonNegativeInt(part.slice(index + 1), 0);
      result[status] = Math.max(this._nonNegativeInt(result[status], 0), count);
    }
    return result;
  },

  _problemBreakdownCountForStatus: function(value, status) {
    let counts = this._problemCountsFromBreakdown(value);
    return this._nonNegativeInt(counts[this._stripOuterStatusQuotes(status).toLowerCase()], 0);
  },

  _problemBreakdownText: function(value) {
    let pairs = [];
    for (let part of this._stripOuterStatusQuotes(value).split(",")) {
      let index = part.indexOf(":");
      if (index < 1) {
        continue;
      }
      let status = this._stripOuterStatusQuotes(part.slice(0, index)).toLowerCase();
      if (PROBLEM_STATUSES.indexOf(status) < 0) {
        continue;
      }
      let count = this._nonNegativeInt(part.slice(index + 1), 0);
      if (!status || !(count > 0)) {
        continue;
      }
      pairs.push({ status: status, count: count });
    }
    if (pairs.length === 0) {
      return "";
    }
    pairs.sort((left, right) => right.count - left.count || left.status.localeCompare(right.status));
    let rendered = [];
    for (let i = 0; i < pairs.length && i < 4; i++) {
      rendered.push(this._statusWord(pairs[i].status) + ":" + String(pairs[i].count));
    }
    if (pairs.length > 4) {
      rendered.push("+" + String(pairs.length - 4));
    }
    return " | Probleme " + rendered.join(", ");
  },

  _problemBreakdownCount: function(value) {
    let total = 0;
    for (let part of this._stripOuterStatusQuotes(value).split(",")) {
      let index = part.indexOf(":");
      if (index < 1) {
        continue;
      }
      let status = this._stripOuterStatusQuotes(part.slice(0, index)).toLowerCase();
      if (PROBLEM_STATUSES.indexOf(status) < 0) {
        continue;
      }
      let count = this._nonNegativeInt(part.slice(index + 1), 0);
      if (count > 0) {
        total += count;
      }
    }
    return total;
  },

  _problemStatusesFromCounts: function(counts) {
    let pairs = [];
    for (let status of Object.keys(counts || {}).sort()) {
      if (PROBLEM_STATUSES.indexOf(status) < 0) {
        continue;
      }
      let count = this._nonNegativeInt((counts || {})[status], 0);
      if (count > 0) {
        pairs.push(status + ":" + String(count));
      }
    }
    return pairs.join(",");
  },

  _commandProblemBreakdownText: function(health) {
    let count = this._nonNegativeInt((health || {}).command_problem_count, 0);
    return count > 0 ? " | Kommando:" + String(count) : "";
  },

  _qdrantProblemBreakdownText: function(health) {
    let runtimeCount = this._nonNegativeInt((health || {}).qdrant_runtime_problem_count, 0);
    let probeCount = this._nonNegativeInt((health || {}).qdrant_probe_problem_count, 0);
    let unitCount = this._nonNegativeInt((health || {}).qdrant_unit_problem_count, 0);
    if (runtimeCount <= 0 && probeCount <= 0 && unitCount <= 0) {
      return "";
    }
    let parts = [];
    if (runtimeCount > 0) {
      parts.push("Runtime:" + String(runtimeCount));
    }
    if (probeCount > 0) {
      parts.push("Probe:" + String(probeCount));
    }
    if (unitCount > 0) {
      parts.push("Service:" + String(unitCount));
    }
    return " | Qdrant " + parts.join(", ");
  },

  _healthDetailText: function(health, summary, counts, effectiveStatus, additionalProblemCount) {
    let total = this._healthProblemTotal(health, summary, counts || {}) + this._nonNegativeInt(additionalProblemCount, 0);
    let status = effectiveStatus || (health || {}).status;
    let text = total > 0 ? " | " + this._healthCountLabel(status) + " " + String(total) : "";
    text += this._healthProblemDetailsText(health, summary, counts);
    return text;
  },

  _healthCountLabel: function(status) {
    return String(status || "").trim().toLowerCase() === "warning" ? "Warnungen" : "Probleme";
  },

  _healthProblemDetailsText: function(health, summary, counts) {
    let text = "";
    text += this._actionableProblemBreakdownText(health, summary, counts);
    text += this._informationalHealthText(health, summary);
    text += this._commandProblemBreakdownText(health);
    text += this._qdrantProblemBreakdownText(health);
    text += this._historyDispatcherHealthText();
    return text;
  },

  _actionableRuntimeDetailsText: function(payload) {
    let runtime = payload && payload.runtime && typeof payload.runtime === "object" ? payload.runtime : {};
    let health = payload && payload.health && typeof payload.health === "object" ? payload.health : {};
    let summary = runtime.summary && typeof runtime.summary === "object" ? runtime.summary : {};
    if (this._nonNegativeInt(health.classification_version, 0) >= 2) {
      let actionableCount = this._nonNegativeInt(health.actionable_problem_count, null);
      if (actionableCount === null) {
        actionableCount = Math.max(
          this._problemBreakdownCount(health.actionable_problem_statuses),
          this._problemBreakdownCount(summary.actionable_problem_statuses)
        );
      }
      if (actionableCount <= 0) {
        return "";
      }
    }
    let sections = runtime.sections && typeof runtime.sections === "object" ? runtime.sections : {};
    let details = [];
    let seen = {};
    for (let section of Object.keys(sections)) {
      let lines = Array.isArray(sections[section]) ? sections[section] : [];
      for (let line of lines) {
        let fields = this._parseFields(String(line || ""));
        let forced = false;
        for (let key in FORCED_PROBLEM_STATUS_FIELDS) {
          if (this._statusFlagIsSet(fields[key])) {
            forced = true;
            break;
          }
        }
        let fallbackCovered = Boolean(
          fields.effective_status
          && !this._statusValueIsProblem(fields.effective_status)
          && this._fallbackReferenceIsSet(fields)
        );
        if (!forced && (fallbackCovered || !this._lineHasProblemStatus(fields))) {
          continue;
        }
        let detail = "";
        if (fields.account_identity_warning) {
          detail = "Signal-Verknuepfung " + fields.account_identity_warning + " erforderlich";
        } else if (fields.api_budget) {
          detail = "API " + fields.api_budget + ": " + this._statusWord(fields.status || fields.effective_status);
        } else if (fields.structured_decision) {
          detail = "Entscheider " + fields.structured_decision + ": " + this._statusWord(fields.status || fields.route_status);
        } else if (fields.llm_route) {
          detail = "LLM-Route " + fields.llm_route + ": " + this._statusWord(fields.status || fields.route_status);
        } else if (fields.account_memory || fields.account_identity) {
          detail = "Account-Memory " + String(fields.account_memory || fields.account_identity) + ": " + this._statusWord(fields.status);
        } else if (fields.qdrant || fields.qdrant_collection || fields.memory_index) {
          detail = "Memory-Index: " + this._statusWord(fields.status || fields.semantic);
        } else {
          let key = Object.keys(fields).find(function(candidate) {
            return candidate !== "status" && candidate !== "warning" && candidate !== "error";
          });
          detail = key ? String(key) + ": " + this._statusWord(fields.status) : "Runtime-Problem";
        }
        detail = this._shortText(detail, 96);
        if (detail && !seen[detail]) {
          seen[detail] = true;
          details.push(detail);
        }
        if (details.length >= 3) {
          break;
        }
      }
      if (details.length >= 3) {
        break;
      }
    }
    if (details.length === 0) {
      return "";
    }
    return " | Details " + details.join("; ");
  },

  _actionableProblemBreakdownText: function(health, summary, counts) {
    let classificationVersion = this._nonNegativeInt((health || {}).classification_version, 0);
    if (classificationVersion >= 2) {
      let statuses = (health || {}).actionable_problem_statuses;
      if (!statuses) {
        statuses = (summary || {}).actionable_problem_statuses;
      }
      if (!this._healthV2HasClassification(health, summary)) {
        statuses = this._healthV2FallbackActionableStatuses(health, summary, counts);
      }
      return this._problemBreakdownText(statuses || "");
    }
    return this._problemBreakdownText(
      (health || {}).problem_statuses || (summary || {}).problem_statuses || this._problemStatusesFromCounts(counts || {})
    );
  },

  _informationalHealthText: function(health, summary) {
    let count = this._nonNegativeInt((health || {}).informational_problem_count, null);
    if (count === null) {
      count = this._nonNegativeInt((summary || {}).informational_problem_status_count, 0);
    }
    if (count <= 0) {
      return "";
    }
    let details = this._problemBreakdownText(
      (health || {}).informational_problem_statuses || (summary || {}).informational_problem_statuses || ""
    ).replace(" | Probleme ", " | Hinweise ");
    return details || " | Hinweise " + String(count);
  },

  _runtimeDiagnosticsText: function(payload) {
    let runtime = payload && payload.runtime && typeof payload.runtime === "object" ? payload.runtime : {};
    let parts = [];
    if (Object.prototype.hasOwnProperty.call(runtime, "returncode") && !this._returncodeIsSuccessful(runtime.returncode)) {
      parts.push("Returncode " + this._shortText(String(runtime.returncode), 32));
    }
    let stderr = typeof runtime.stderr === "string" ? runtime.stderr.trim() : "";
    if (stderr) {
      parts.push("Meldung " + this._shortText(stderr, 120));
    }
    return parts.length > 0 ? " | Runtime " + parts.join("; ") : "";
  },

  _problemStatusCount: function(counts) {
    let total = 0;
    for (let status of PROBLEM_STATUSES) {
      total += this._nonNegativeInt((counts || {})[status], 0);
    }
    return total;
  },

  _updateHeader: function() {
    let payload = this.statusPayload || {};
    let repo = payload.repo || {};
    let unit = payload.unit || {};
    let health = payload.health || {};
    let runtime = payload.runtime || {};
    let summary = runtime.summary || {};
    let counts = runtime.status_counts || {};
    this.headerItem.label.set_text("TB " + String(payload.version || "?"));
    this.summaryItem.label.set_text(this._shortText(this.statusText || _("Status unbekannt"), MAX_PANEL_STATUS_CHARS));
    let commit = repo.short_commit ? " | " + repo.short_commit : "";
    let dispatcherProblems = this._historyDispatcherProblemCount();
    let problemTotal = this._healthProblemTotal(health, summary, counts) + dispatcherProblems;
    let healthStatus = String(health.status || "unknown").trim().toLowerCase();
    if (dispatcherProblems > 0 && healthStatus === "ok") {
      healthStatus = "warning";
    }
    let healthWord = this._statusWord(healthStatus);
    let prefix = problemTotal > 0 ? this._healthCountLabel(healthStatus) + " " + String(problemTotal) + " | " : "";
    this.versionItem.label.set_text(
      prefix +
        "Health: " +
        healthWord +
        this._healthProblemDetailsText(health, summary, counts) +
        this._actionableRuntimeDetailsText(payload) +
        " | Unit: " +
        String(unit.active_state || "unknown") +
        " / " +
        String(unit.sub_state || "unknown") +
        commit +
        " | LLM-Routen: " +
        String(summary.llm_routes || 0)
    );
  },

  _updatePanel: function() {
    this.set_applet_label("TB");
    this.set_applet_tooltip(this._shortText(this.statusText || _("TB"), MAX_PANEL_STATUS_CHARS));
  },

  _setStatusText: function(text) {
    this.statusText = String(text || "");
    this._updatePanel();
    if (this.headerItem && this.summaryItem && this.versionItem) {
      this._updateHeader();
    }
  },

  _setPanelState: function(state) {
    if (state === "refreshing") {
      this.set_applet_label("TB");
    }
  },

  _spawnJson: function(argv, callback, cwd, options) {
    let spawnOptions = Object.assign({}, options || {}, {
      maxStdoutChars: MAX_HELPER_JSON_CHARS,
      maxStderrChars: MAX_SUBPROCESS_STDERR_CHARS,
      outputLimitError: _("Helper JSON output too large")
    });
    this._spawn(argv, (stdout, stderr, ok) => {
      if (!ok) {
        callback(null, stderr || _("Command failed"));
        return;
      }
      let text = String(stdout || "");
      if (text.length > MAX_HELPER_JSON_CHARS) {
        callback(null, _("Helper JSON output too large"));
        return;
      }
      let payload = null;
      try {
        payload = JSON.parse(text);
      } catch (err) {
        callback(null, _("Invalid JSON from helper: ") + String(err));
        return;
      }
      if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
        callback(null, _("Invalid JSON object from helper"));
        return;
      }
      if (!this._isStatusPayload(payload)) {
        callback(null, _("Invalid status payload from helper"));
        return;
      }
      callback(payload, null);
    }, cwd, spawnOptions);
  },

  _isJsonObject: function(value) {
    return Boolean(value) && typeof value === "object" && !Array.isArray(value);
  },

  _historyDispatcherSnapshotIsValid: function(payload) {
    return this._isJsonObject(payload)
      && payload.schema_version === 1
      && typeof payload.ok === "boolean"
      && typeof payload.generated_at === "string"
      && Number.isFinite(Date.parse(payload.generated_at))
      && this._historyDispatcherSnapshotNonNegativeInt(payload.queued)
      && this._historyDispatcherSnapshotNonNegativeInt(payload.total)
      && this._isJsonObject(payload.collector)
      && typeof payload.collector.enabled === "boolean"
      && this._historyDispatcherSnapshotNonNegativeInt(payload.collector.sources)
      && this._isJsonObject(payload.dispatch)
      && typeof payload.dispatch.enabled === "boolean"
      && typeof payload.dispatch.paused === "boolean"
      && Array.isArray(payload.queue_preview);
  },

  _historyDispatcherSnapshotNonNegativeInt: function(value) {
    return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
  },

  _isStatusPayload: function(payload) {
    if (!this._isJsonObject(payload)) {
      return false;
    }
    if (typeof payload.ok !== "boolean") {
      return false;
    }
    if (!this._isJsonObject(payload.health) || ["ok", "warning", "broken"].indexOf(payload.health.status) < 0) {
      return false;
    }
    if (payload.ok !== (payload.health.status === "ok")) {
      return false;
    }
    if (typeof payload.command_ok !== "boolean" || typeof payload.health.command_ok !== "boolean") {
      return false;
    }
    if (payload.command_ok !== payload.health.command_ok) {
      return false;
    }
    if (this._nonNegativeInt(payload.health.classification_version, 0) >= 2 && payload.health.status !== "ok") {
      let declaredTotal = this._nonNegativeInt(payload.health.total_problem_count, null);
      if (declaredTotal === null || declaredTotal <= 0) {
        return false;
      }
    }
    if (payload.health.status === "ok" && !payload.command_ok) {
      return false;
    }
    for (let key of ["repo", "unit", "health", "qdrant", "runtime"]) {
      if (!this._isJsonObject(payload[key])) {
        return false;
      }
    }
    if (payload.health.status === "ok" && !this._unitStateIsHealthy(payload.unit)) {
      return false;
    }
    if (payload.health.status === "ok" && !this._unitStateIsHealthy(payload.qdrant.unit)) {
      return false;
    }
    if (payload.health.status === "ok" && !this._qdrantCollectionsAreHealthy(payload.qdrant.collections)) {
      return false;
    }
    if (payload.health.status === "ok" && String(payload.qdrant.error || "").trim()) {
      return false;
    }
    if (payload.health.status === "ok" && !this._runtimeStatusIsHealthy(payload.runtime)) {
      return false;
    }
    if (!this._isJsonObject(payload.qdrant.collections)) {
      return false;
    }
    for (let key of ["sections", "summary", "status_counts"]) {
      if (!this._isJsonObject(payload.runtime[key])) {
        return false;
      }
    }
    if (payload.health.status === "ok" && this._healthProblemTotal(payload.health, payload.runtime.summary, payload.runtime.status_counts) > 0) {
      return false;
    }
    for (let key in payload.runtime.sections) {
      if (_hasOwn(payload.runtime.sections, key) && !Array.isArray(payload.runtime.sections[key])) {
        return false;
      }
    }
    return true;
  },

  _unitStateIsHealthy: function(unit) {
    let activeState = String((unit || {}).active_state || "").trim().toLowerCase();
    let subState = String((unit || {}).sub_state || "").trim().toLowerCase();
    return this._returncodeIsSuccessful((unit || {}).returncode) && activeState === "active" && _hasOwn(CONFIRMED_ACTIVE_SUBSTATES, subState);
  },

  _runtimeStatusIsHealthy: function(runtime) {
    return this._returncodeIsSuccessful((runtime || {}).returncode);
  },

  _returncodeIsSuccessful: function(value) {
    return (typeof value === "number" && Number.isInteger(value) && value === 0) ||
      (typeof value === "string" && value.trim() === "0");
  },

  _qdrantCollectionsAreHealthy: function(collections) {
    for (let name of REQUIRED_QDRANT_COLLECTIONS) {
      let item = (collections || {})[name];
      if (!this._isJsonObject(item) || String(item.status || "").trim().toLowerCase() !== "ready" || String(item.error || "").trim()) {
        return false;
      }
    }
    return true;
  },

  _spawn: function(argv, callback, cwd, options) {
    if (this.appletRemoved) {
      return;
    }
    options = options || {};
    let applet = this;
    let spawnGeneration = this.spawnGeneration;
    let process = null;
    let cancellable = null;
    try {
      cancellable = Gio.Cancellable ? new Gio.Cancellable() : null;
    } catch (error) {
      try { global.logError(error); } catch (_) {}
    }
    let operation = {
      process: null,
      timeoutId: 0,
      cancellable: cancellable,
      requestsCancelled: false,
      done: false,
      finish: null,
      cancelRequests: null
    };
    if (!Array.isArray(this.spawnOperations)) {
      this.spawnOperations = [];
    }
    this.spawnOperations.push(operation);
    let untrackProcess = () => {
      let index = applet.spawnProcesses.indexOf(process);
      if (index >= 0) {
        applet.spawnProcesses.splice(index, 1);
      }
    };
    let untrackOperation = () => {
      let index = applet.spawnOperations.indexOf(operation);
      if (index >= 0) {
        applet.spawnOperations.splice(index, 1);
      }
    };
    let cancelRequests = () => {
      if (operation.requestsCancelled) {
        return;
      }
      operation.requestsCancelled = true;
      try {
        if (operation.cancellable) {
          operation.cancellable.cancel();
        }
      } catch (error) {
        try { global.logError(error); } catch (_) {}
      }
    };
    let finish = function(stdout, stderr, ok) {
      if (operation.done) {
        return;
      }
      operation.done = true;
      if (operation.timeoutId) {
        try {
          Mainloop.source_remove(operation.timeoutId);
        } catch (error) {
          try { global.logError(error); } catch (_) {}
        }
        operation.timeoutId = 0;
      }
      untrackProcess();
      untrackOperation();
      if (applet.appletRemoved || applet.spawnGeneration !== spawnGeneration) {
        return;
      }
      callback(stdout, stderr, ok);
    };
    operation.finish = finish;
    operation.cancelRequests = cancelRequests;
    try {
      let resolvedArgv = this._resolveSpawnArgv(argv);
      let launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
      if (cwd) {
        launcher.set_cwd(String(cwd));
      }
      process = launcher.spawnv(resolvedArgv);
      operation.process = process;
      applet.spawnProcesses.push(process);
      let timeoutMs = Number(options.timeoutMs || 0);
      if (timeoutMs > 0) {
        operation.timeoutId = Mainloop.timeout_add(Math.max(250, timeoutMs), () => {
          if (operation.done) {
            return false;
          }
          cancelRequests();
          try {
            if (process) {
              process.force_exit();
            }
          } catch (err) {
            global.logError(err);
          }
          finish("", _("Command timed out"), false);
          return false;
        });
      }
      let stdoutLimit = this._boundedInt(options.maxStdoutChars, MAX_SUBPROCESS_STDOUT_CHARS, 1, MAX_SUBPROCESS_STDOUT_CHARS);
      let stderrLimit = this._boundedInt(options.maxStderrChars, MAX_SUBPROCESS_STDERR_CHARS, 1, MAX_SUBPROCESS_STDERR_CHARS);
      let streams = {
        stdout: {stream: process.get_stdout_pipe(), limit: stdoutLimit, chunks: [], capturedBytes: 0, truncated: false, done: false},
        stderr: {stream: process.get_stderr_pipe(), limit: stderrLimit, chunks: [], capturedBytes: 0, truncated: false, done: false}
      };
      let processDone = false;
      let processSuccessful = false;
      let outputLimitTriggered = false;
      let stopForOutputLimit = () => {
        if (outputLimitTriggered || operation.done) {
          return;
        }
        outputLimitTriggered = true;
        try {
          if (process) {
            process.force_exit();
          }
        } catch (err) {
          global.logError(err);
        }
      };
      let fail = (err) => {
        if (operation.done) {
          return;
        }
        cancelRequests();
        try {
          if (process) {
            process.force_exit();
          }
        } catch (forceError) {
          global.logError(forceError);
        }
        finish("", String(err), false);
      };
      let decode = (state) => {
        let data = new Uint8Array(state.capturedBytes);
        let offset = 0;
        for (let chunk of state.chunks) {
          data.set(chunk, offset);
          offset += chunk.length;
        }
        return new TextDecoder().decode(data);
      };
      let maybeFinish = () => {
        if (!processDone || !streams.stdout.done || !streams.stderr.done) {
          return;
        }
        if (streams.stdout.truncated || streams.stderr.truncated) {
          finish("", String(options.outputLimitError || _("Command output too large")), false);
          return;
        }
        try {
          finish(decode(streams.stdout), decode(streams.stderr), processSuccessful);
        } catch (err) {
          fail(err);
        }
      };
      let readStream = (name) => {
        let state = streams[name];
        if (operation.done) {
          return;
        }
        if (!state.stream) {
          fail("Missing " + name + " pipe");
          return;
        }
        state.stream.read_bytes_async(SUBPROCESS_READ_CHUNK_BYTES, GLib.PRIORITY_DEFAULT, operation.cancellable, (stream, result) => {
          if (operation.done) {
            return;
          }
          try {
            let bytes = stream.read_bytes_finish(result);
            let size = bytes ? bytes.get_size() : 0;
            if (!size) {
              state.done = true;
              maybeFinish();
              return;
            }
            if (!state.truncated) {
              let raw = bytes.get_data();
              if (!raw) {
                fail("Invalid " + name + " pipe data");
                return;
              }
              let remaining = state.limit - state.capturedBytes;
              if (size > remaining) {
                if (remaining > 0) {
                  state.chunks.push(raw.slice(0, remaining));
                  state.capturedBytes += remaining;
                }
                state.truncated = true;
                stopForOutputLimit();
              } else {
                state.chunks.push(raw);
                state.capturedBytes += size;
              }
            }
            readStream(name);
          } catch (err) {
            fail(err);
          }
        });
      };
      readStream("stdout");
      readStream("stderr");
      process.wait_async(operation.cancellable, (proc, result) => {
        if (operation.done) {
          return;
        }
        try {
          proc.wait_finish(result);
          processSuccessful = proc.get_successful();
          processDone = true;
          maybeFinish();
        } catch (err) {
          if (operation.done) {
            return;
          }
          fail(err);
        }
      });
    } catch (err) {
      cancelRequests();
      finish("", String(err), false);
    }
  },

  _serviceAction: function(action) {
    if (this.appletRemoved || !this.enableServiceActions) {
      return;
    }
    let unit = this._runtimeUnit();
    if (!unit) {
      return;
    }
    let run = () => {
      if (this.appletRemoved) {
        return;
      }
      this._spawn(["systemctl", "--user", action, unit], (stdout, stderr, ok) => {
        this._setStatusText(ok ? _("Service action completed: ") + action : _("Service action failed: ") + (stderr || stdout));
        this._refreshStatus();
      });
    };
    if (!this.confirmServiceActions) {
      run();
      return;
    }
    this._confirmServiceAction(action, unit, (confirmed) => {
      if (confirmed) {
        run();
      }
    });
  },

  _confirmServiceAction: function(action, unit, completionCallback) {
    if (this.appletRemoved) {
      return;
    }
    let dialog = new ModalDialog.ModalDialog();
    if (!this._trackDialog(dialog)) {
      return;
    }
    let completed = false;
    let complete = (result) => {
      if (completed) {
        return;
      }
      completed = true;
      this._releaseDialog(dialog);
      if (!this.appletRemoved && typeof completionCallback === "function") {
        completionCallback(result === true);
      }
    };
    try {
      dialog.contentLayout.add_child(new St.Label({
        text: _("Service action ausfuehren?"),
        x_expand: true
      }));
      dialog.contentLayout.add_child(new St.Label({
        text: String(action || "") + " " + String(unit || ""),
        x_expand: true
      }));
      dialog.setButtons([
        {
          label: _("Abbrechen"),
          key: Clutter.KEY_Escape,
          action: function() {
            if (this.appletRemoved) return;
            dialog.close();
            this._setStatusText(_("Service action cancelled."));
            complete(false);
          }.bind(this),
        },
        {
          label: _("Ausfuehren"),
          action: function() {
            if (this.appletRemoved) return;
            dialog.close();
            complete(true);
          }.bind(this),
        }
      ]);
      if (dialog.open()) {
        return;
      }
      this._setStatusText(_("Service confirmation dialog could not be opened."));
      complete(false);
      this._destroyDialog(dialog);
    } catch (error) {
      try { global.logError(error); } catch (_) {}
      complete(false);
      this._destroyDialog(dialog);
    }
  },

  _openRuntimeStatusTerminal: function() {
    this._openTerminalForCommand(this._repoPath(), this._pythonArgs().concat(["-m", "TeeBotus", "--runtime-status", "--channels", this._channels()]));
  },

  _openQdrantStatusTerminal: function() {
    this._openTerminalForCommand(this._repoPath(), ["systemctl", "--user", "status", this._qdrantUnit(), "--no-pager"]);
  },

  _openCodexHistoryReport: function() {
    this._openTerminalForCommand(this._repoPath(), this._codexHistoryAdminArgs(["report"]));
  },

  _openCodexHistoryIndex: function() {
    this._openTerminalForCommand(
      this._repoPath(),
      this._codexHistoryAdminArgs(["index", "--qdrant", "--qdrant-ensure", "--graph", "--graph-svg"])
    );
  },

  _openCodexHistoryStrategy: function() {
    this._openTerminalForCommand(
      this._repoPath(),
      this._codexHistoryAdminArgs(["strategic-analysis", "--profile", "local_ollama"])
    );
  },

  _openCodexHistoryTimerEnable: function() {
    this._openTerminalForCommand(
      this._repoPath(),
      this._pythonArgs().concat([
        "-m",
        "TeeBotus.codex_history_systemd",
        "--repo-root",
        this._repoPath(),
        "--index-timer",
        "--index-graph",
        "--index-graph-svg",
        "--index-graph-svg-engine",
        "auto",
        "--index-graph-queue-svg",
        "--index-strategic-analysis",
        "--index-dispatch",
        "--enable"
      ])
    );
  },

  _openCodexHistoryTimerStatus: function() {
    this._openTerminalForCommand(
      this._repoPath(),
      ["systemctl", "--user", "status", "teebotus-codex-history-index.timer", "teebotus-codex-history-index.service", "--no-pager"]
    );
  },

  _codexHistoryAdminArgs: function(args) {
    return this._pythonArgs().concat([
      "-m",
      "TeeBotus.admin",
      "codex-history",
    ]).concat(args || []).concat([
      "--instances-dir",
      GLib.build_filenamev([this._repoPath(), "instances"])
    ]);
  },

  _appendQdrantActions: function() {
    this.memoryMenu.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
    this.memoryMenu.menu.addMenuItem(this._actionItem(_("Qdrant-Status"), () => this._openQdrantStatusTerminal()));
    this.memoryMenu.menu.addMenuItem(this._actionItem(_("Qdrant-Collections JSON"), () => this._openTerminalForCommand(this._repoPath(), ["curl", "-fsS", this._qdrantUrl() + "/collections"])));
    this.memoryMenu.menu.addMenuItem(this._actionItem(_("Usermemory-Vektoranzahl"), () => this._openTerminalForCommand(this._repoPath(), ["curl", "-fsS", "-X", "POST", this._qdrantUrl() + "/collections/teebotus_user_memory/points/count", "-H", "Content-Type: application/json", "-d", "{\"exact\":true}"])));
    this.memoryMenu.menu.addMenuItem(this._actionItem(_("Usermemory-Vektoren rebuilden"), () => this._openTerminalForCommand(this._repoPath(), this._pythonArgs().concat(["-m", "TeeBotus.embedding", "memory-rebuild"]))));
  },

  _openCodexUsage: function(args) {
    this._openTerminalForCommand(this._codexUsagePath(), this._codexUsageArgs().concat(args || []));
  },

  _openLogsTerminal: function() {
    this._openTerminalForCommand(this._repoPath(), ["journalctl", "--user", "-u", this._runtimeUnit(), "-n", "120", "-f"]);
  },

  _openBibliothekarStatus: function() {
    this._openTerminalForCommand(
      this._repoPath(),
      this._pythonArgs().concat(["-m", "TeeBotus.bibliothekar", "--instance", String(this.bibliothekarInstance || this.defaultInstance || "Depressionsbot"), "status"])
    );
  },

  _runProactiveOnce: function() {
    let args = this._commandArgs(this.proactiveCommand, []);
    if (args.length === 0) {
      args = this._pythonArgs().concat([
        "-m",
        "TeeBotus.proactive",
        "--instance",
        String(this.proactiveInstance || "Depressionsbot"),
        "--dispatch",
        "--plan",
        "--tool-plan"
      ]);
    }
    this._openTerminalForCommand(this._repoPath(), args);
  },

  _openTerminalForCommand: function(cwd, argv) {
    let resolvedArgv;
    try {
      resolvedArgv = this._resolveSpawnArgv(argv);
    } catch (err) {
      this._setStatusText(_("Terminal command unavailable: ") + String(err));
      return;
    }
    this._openTerminalShell(cwd, resolvedArgv.map((part) => this._safeShellWord(part)).join(" "));
  },

  _openTerminalShell: function(cwd, command) {
    let terminal = this._terminalArgs();
    if (!terminal) {
      this._setStatusText(_("No terminal found."));
      return;
    }
    let shell = this._trustedExecutablePath("bash");
    if (!shell) {
      this._setStatusText(_("No trusted shell found."));
      return;
    }
    let shellCommand = "cd " + this._safeShellWord(cwd) + " && " + command + "; printf '\\n'; read -r -p 'Enter zum Schliessen...'";
    let argv = terminal.concat([shell, "-lc", shellCommand]);
    this._spawn(argv, (stdout, stderr, ok) => {
      if (!ok) {
        this._setStatusText(_("Terminal launch failed: ") + (stderr || stdout || _("Command failed")));
      }
    });
  },

  _terminalArgs: function() {
    let configured = String(this.terminalCommand || "").trim();
    if (configured) {
      let parsed = this._safeExecutableArgs(configured, []);
      if (parsed.length > 0) {
        let resolvedCommand = this._trustedExecutablePath(parsed[0]);
        if (!resolvedCommand) {
          parsed = [];
        } else {
          parsed[0] = resolvedCommand;
        }
      }
      if (parsed.length > 0) {
        let terminalArgs = this._terminalCommandArgs(parsed);
        if (terminalArgs) {
          return terminalArgs;
        }
      }
    }
    for (let candidate of TERMINAL_CANDIDATES) {
      let resolved = this._findTrustedProgramInPath(candidate);
      if (!resolved) {
        continue;
      }
      if (candidate === "xterm") {
        return [resolved, "-e"];
      }
      if (candidate === "konsole") {
        return [resolved, "-e"];
      }
      return [resolved, "--"];
    }
    return null;
  },

  _terminalCommandArgs: function(parsed) {
    let argv = (parsed || []).slice();
    if (argv.length === 0) {
      return null;
    }
    if (this._terminalCommandHasEmbeddedCommand(argv)) {
      return null;
    }
    let last = String(argv[argv.length - 1] || "");
    if (last === "--" || last === "-e") {
      return argv;
    }
    let binary = String(argv[0] || "").split("/").pop();
    if (binary === "xterm" || binary === "konsole") {
      return argv.concat(["-e"]);
    }
    return argv.concat(["--"]);
  },

  _terminalCommandHasEmbeddedCommand: function(argv) {
    for (let index = 1; index < (argv || []).length; index++) {
      let value = String(argv[index] || "");
      let isFinal = index === argv.length - 1;
      if ((value === "--" || value === "-e") && isFinal) {
        continue;
      }
      if (value === "--" || value === "-e" || value === "-x" || value === "--execute" || value.indexOf("--execute=") === 0 || value === "--command" || value.indexOf("--command=") === 0) {
        return true;
      }
    }
    return false;
  },

  _copyStatusJson: function() {
    this._copyText(JSON.stringify(this.statusPayload || {}, null, 2));
  },

  _copyText: function(text) {
    this.clipboard.set_text(St.ClipboardType.CLIPBOARD, String(text || ""));
    this._setStatusText(_("Kopiert."));
  },

  _openAppletSettings: function() {
    this._spawnAndReportFailure(["cinnamon-settings", "applets", UUID], _("Settings launch failed: "));
  },

  _openPath: function(path) {
    this._spawnAndReportFailure(["gio", "open", this._safeLocalPath(path, this._repoPath())], _("Open path failed: "));
  },

  _openUri: function(uri) {
    this._spawnAndReportFailure(["gio", "open", this._safeProjectUrl(uri, DEFAULT_GITHUB_URL)], _("Open link failed: "));
  },

  _spawnAndReportFailure: function(argv, failurePrefix) {
    this._spawn(argv, (stdout, stderr, ok) => {
      if (!ok) {
        this._setStatusText(String(failurePrefix || _("Command failed: ")) + (stderr || stdout || _("Command failed")));
      }
    });
  },

  _menuLine: function(label, reactive) {
    let text = this._shortText(String(label || ""), MAX_MENU_LINE_CHARS);
    return this._styleMenuItemLabel(
      new PopupMenu.PopupMenuItem(text, { reactive: Boolean(reactive) }),
      { maxWidthEm: SUBMENU_LABEL_WIDTH_EM, wrap: text.length > MENU_LINE_WRAP_THRESHOLD }
    );
  },

  _actionItem: function(label, callback) {
    let item = new PopupMenu.PopupMenuItem(String(label || ""));
    this._styleMenuItemLabel(item, { maxWidthEm: SUBMENU_LABEL_WIDTH_EM });
    item.connect("activate", callback);
    return item;
  },

  _filterLines: function(lines, prefixes) {
    let result = [];
    for (let line of lines || []) {
      for (let prefix of prefixes || []) {
        if (String(line).indexOf(prefix) === 0) {
          result.push(line);
          break;
        }
      }
    }
    return result;
  },

  _pythonArgs: function() {
    let configured = String(this.pythonCommand || "").trim();
    // Migrate the old applet default to the interpreter used by teebotus.service.
    // An explicitly configured non-default interpreter remains untouched.
    if ((configured === "" || configured === SYSTEM_PYTHON) && GLib.file_test(DEFAULT_PYTHON, GLib.FileTest.IS_EXECUTABLE)) {
      return [DEFAULT_PYTHON];
    }
    let fallback = GLib.file_test(DEFAULT_PYTHON, GLib.FileTest.IS_EXECUTABLE) ? [DEFAULT_PYTHON] : [SYSTEM_PYTHON];
    return this._safePythonArgs(configured, fallback);
  },

  _pythonPath: function() {
    return this._pythonArgs().map((part) => this._safeShellWord(part)).join(" ");
  },

  _repoPath: function() {
    return this._safeLocalPath(this.repoPath, DEFAULT_REPO_PATH);
  },

  _libraryPath: function() {
    return this._safeLocalPath(this.libraryPath, GLib.build_filenamev([this._repoPath(), "instances", "Depressionsbot", "data", "Bibliothek"]));
  },

  _runtimeUnit: function() {
    return this._safeSystemdUnit(this.runtimeUnit, DEFAULT_UNIT);
  },

  _qdrantUnit: function() {
    return this._safeSystemdUnit(this.qdrantUnit, DEFAULT_QDRANT_UNIT);
  },

  _channels: function() {
    let result = [];
    let seen = {};
    for (let part of String(this.channels || DEFAULT_CHANNELS).split(",")) {
      let channel = String(part || "").trim().toLowerCase();
      if (ALLOWED_CHANNELS.indexOf(channel) < 0 || seen[channel]) {
        continue;
      }
      seen[channel] = true;
      result.push(channel);
    }
    return result.length > 0 ? result.join(",") : DEFAULT_CHANNELS;
  },

  _codexUsagePath: function() {
    return this._safeLocalPath(this.codexUsagePath, DEFAULT_CODEX_USAGE_PATH);
  },

  _githubUrl: function() {
    return this._safeProjectUrl(this.githubUrl, DEFAULT_GITHUB_URL);
  },

  _commitsUrl: function() {
    return this._safeProjectUrl(this.commitsUrl, DEFAULT_COMMITS_URL);
  },

  _codexUsageCommand: function() {
    return this._codexUsageArgs().join(" ");
  },

  _codexUsageArgs: function() {
    return this._safeExecutableArgs(this.codexUsageCommand, [DEFAULT_CODEX_USAGE_COMMAND]);
  },

  _commandArgs: function(value, fallback) {
    let fallbackArgs = (fallback || []).slice();
    let raw = String(value || "").trim();
    if (!raw || this._hasCommandControlChars(raw)) {
      return fallbackArgs;
    }
    try {
      let [, argv] = GLib.shell_parse_argv(raw);
      if (argv && argv.length > 0) {
        return this._normalizeCommandArgv(argv, false);
      }
    } catch (err) {
      return fallbackArgs;
    }
    return fallbackArgs;
  },

  _hasCommandControlChars: function(value) {
    let text = String(value || "").toLowerCase();
    if (text.indexOf("\\n") >= 0 || text.indexOf("\\r") >= 0 || text.indexOf("\\u000a") >= 0 || text.indexOf("\\u000d") >= 0) {
      return true;
    }
    for (let index = 0; index < text.length; index++) {
      let code = text.charCodeAt(index);
      if (code < 0x20 || code === 0x7f) {
        return true;
      }
    }
    return false;
  },

  _safeExecutableArgs: function(value, fallback) {
    let fallbackArgs = (fallback || []).slice();
    let args = this._commandArgs(value, fallbackArgs);
    if (args.length === 0 || !this._isSafeExecutable(args[0])) {
      return fallbackArgs;
    }
    return args;
  },

  _safePythonArgs: function(value, fallback) {
    let fallbackArgs = (fallback || []).slice();
    let args = this._commandArgs(value, fallbackArgs);
    if (args.length === 0 || !this._isSafeExecutable(args[0])) {
      return fallbackArgs;
    }
    for (let index = 1; index < args.length; index++) {
      if (SAFE_PYTHON_PREFIX_FLAGS.indexOf(String(args[index] || "")) < 0) {
        return fallbackArgs;
      }
    }
    return args;
  },

  _resolveSpawnArgv: function(argv) {
    let normalized = this._normalizeCommandArgv(argv, true);
    let command = String(normalized[0] || "").trim();
    if (!this._isSafeExecutable(command)) {
      throw new Error("Command is not executable");
    }
    let resolvedCommand = this._trustedExecutablePath(command);
    if (!resolvedCommand) {
      throw new Error("Command is not in a trusted system path");
    }
    normalized[0] = resolvedCommand;
    return normalized;
  },

  _normalizeCommandArgv: function(argv, throwOnError) {
    let fail = function(message) {
      if (throwOnError) {
        throw new Error(message);
      }
      return [];
    };
    if (!Array.isArray(argv) || argv.length === 0 || argv.length > MAX_COMMAND_ARG_COUNT) {
      return fail(!Array.isArray(argv) || argv.length === 0 ? "Command arguments are empty" : "Too many command arguments");
    }
    let normalized = [];
    let totalChars = 0;
    for (let index = 0; index < argv.length; index++) {
      if (argv[index] === null || argv[index] === undefined) {
        return fail("Command argument is missing");
      }
      let value = String(argv[index]);
      if (index === 0) {
        value = value.trim();
      }
      if (this._hasCommandControlChars(value) || value.length > MAX_COMMAND_ARG_CHARS) {
        return fail(this._hasCommandControlChars(value) ? "Command argument contains invalid control character" : "Command argument is too large");
      }
      totalChars += value.length;
      if (totalChars > MAX_COMMAND_CHARS) {
        return fail("Command is too large");
      }
      normalized.push(value);
    }
    return normalized;
  },

  _trustedExecutablePath: function(command) {
    let value = String(command || "").trim();
    if (!this._isSafeExecutable(value)) {
      return null;
    }
    if (value.indexOf("/") < 0) {
      return this._findTrustedProgramInPath(value);
    }
    return this._trustedAbsoluteExecutablePath(value);
  },

  _trustedAbsoluteExecutablePath: function(path) {
    let name = String(path || "").split("/").pop();
    if (!name || this._hasCommandControlChars(name) || !/^[A-Za-z0-9._+-]+$/.test(name)) {
      return null;
    }
    for (let directory of TRUSTED_SPAWN_DIRS) {
      if (path === GLib.build_filenamev([directory, name])) {
        return path;
      }
    }
    if (Object.prototype.hasOwnProperty.call(TRUSTED_USER_LOCAL_COMMANDS, name)) {
      let userLocalPath = GLib.build_filenamev([TRUSTED_USER_LOCAL_SPAWN_DIR, name]);
      if (path === userLocalPath) {
        return path;
      }
    }
    return null;
  },

  _findTrustedProgramInPath: function(command) {
    let name = String(command || "").trim();
    if (!name || name.indexOf("/") >= 0 || this._hasCommandControlChars(name) || !/^[A-Za-z0-9._+-]+$/.test(name)) {
      return null;
    }
    for (let directory of TRUSTED_SPAWN_DIRS) {
      let path = GLib.build_filenamev([directory, name]);
      if (GLib.file_test(path, GLib.FileTest.IS_EXECUTABLE)) {
        return path;
      }
    }
    if (Object.prototype.hasOwnProperty.call(TRUSTED_USER_LOCAL_COMMANDS, name)) {
      let path = GLib.build_filenamev([TRUSTED_USER_LOCAL_SPAWN_DIR, name]);
      if (GLib.file_test(path, GLib.FileTest.IS_EXECUTABLE)) {
        return path;
      }
    }
    return null;
  },

  _isSafeExecutable: function(value) {
    let command = String(value || "").trim();
    if (!command || command.charAt(0) === "-" || command.indexOf("\u0000") >= 0 || command.length > 4096) {
      return false;
    }
    if (/^[A-Za-z][A-Za-z0-9+.-]*:\/\//.test(command)) {
      return false;
    }
    if (command.indexOf("/") >= 0) {
      return command.charAt(0) === "/" && GLib.file_test(command, GLib.FileTest.IS_EXECUTABLE);
    }
    if (command === "." || command === "..") {
      return false;
    }
    return /^[A-Za-z0-9._+-]+$/.test(command);
  },

  _qdrantUrl: function() {
    return this._safeLocalHttpUrl(this.qdrantUrl, DEFAULT_QDRANT_URL);
  },

  _safeLocalHttpUrl: function(value, fallback) {
    let defaultValue = String(fallback || DEFAULT_QDRANT_URL).trim() || DEFAULT_QDRANT_URL;
    let raw = String(value || defaultValue).trim() || defaultValue;
    let match = raw.match(/^(https?):\/\/(\[[^\]]+\]|[^/:?#]+):([0-9]+)(\/[^?#]*)?(\?[^#]*)?(#.*)?$/i);
    if (!match) {
      return defaultValue;
    }
    let host = String(match[2] || "").toLowerCase();
    let normalizedHost = host.replace(/^\[/, "").replace(/\]$/, "");
    if (["127.0.0.1", "localhost", "::1"].indexOf(normalizedHost) < 0) {
      return defaultValue;
    }
    if ((match[4] || "") && match[4] !== "/") {
      return defaultValue;
    }
    if (match[5] || match[6]) {
      return defaultValue;
    }
    let port = parseInt(match[3], 10);
    if (!(port > 0 && port <= 65535)) {
      return defaultValue;
    }
    return String(match[1]).toLowerCase() + "://" + host + ":" + String(port);
  },

  _qdrantCollectionCount: function(collections, name) {
    let item = collections ? collections[name] : null;
    if (!item) {
      return 0;
    }
    let parsed = this._nonNegativeInt(item.count, 0);
    return parsed > 0 ? parsed : 0;
  },

  _positiveInt: function(value, fallback) {
    let parsed = this._strictInt(value);
    return parsed > 0 ? parsed : fallback;
  },

  _nonNegativeInt: function(value, fallback) {
    let parsed = this._strictInt(value);
    return parsed !== null && parsed >= 0 ? parsed : fallback;
  },

  _boundedInt: function(value, fallback, minValue, maxValue) {
    let parsed = this._strictInt(value);
    if (!(parsed >= minValue)) {
      parsed = fallback;
    }
    if (parsed < minValue) {
      parsed = minValue;
    }
    if (parsed > maxValue) {
      parsed = maxValue;
    }
    return parsed;
  },

  _strictInt: function(value) {
    let text = this._stripOuterStatusQuotes(value);
    if (!/^[0-9]+$/.test(text)) {
      return null;
    }
    let parsed = parseInt(text, 10);
    return Number.isSafeInteger(parsed) ? parsed : null;
  },

  _stripOuterStatusQuotes: function(value) {
    let text = String(value === null || value === undefined ? "" : value).trim();
    if (text.length >= 2 && text.charAt(0) === text.charAt(text.length - 1) && ["\"", "'", "`"].indexOf(text.charAt(0)) >= 0) {
      return text.slice(1, -1).trim();
    }
    return text;
  },

  _statusTimeoutSeconds: function() {
    return this._boundedInt(this.statusTimeoutSeconds, DEFAULT_STATUS_TIMEOUT_SECONDS, STATUS_TIMEOUT_MIN_SECONDS, STATUS_TIMEOUT_MAX_SECONDS);
  },

  _safeUnitToken: function(value) {
    let token = String(value || "").trim().toLowerCase().replace(/[^a-z0-9_.@-]+/g, "-").replace(/[-.]{2,}/g, "-").replace(/^[^a-z0-9]+|[^a-z0-9]+$/g, "");
    if (token.length > MAX_UNIT_TOKEN_CHARS) {
      token = token.slice(0, MAX_UNIT_TOKEN_CHARS).replace(/[^a-z0-9]+$/g, "");
    }
    return token || "depressionsbot";
  },

  _safeSystemdUnit: function(value, fallback) {
    let fallbackUnit = String(fallback || DEFAULT_UNIT).trim() || DEFAULT_UNIT;
    let unit = String(value || fallbackUnit).trim() || fallbackUnit;
    if (unit.charAt(0) === "-" || unit.indexOf("/") >= 0 || unit.length > 256) {
      return fallbackUnit;
    }
    if (!/^[A-Za-z0-9_.@:-]+\.(service|timer|socket|target|path)$/.test(unit)) {
      return fallbackUnit;
    }
    return unit;
  },

  _safeLocalPath: function(value, fallback) {
    let fallbackPath = String(fallback || DEFAULT_REPO_PATH).trim() || DEFAULT_REPO_PATH;
    let path = String(value || fallbackPath).trim() || fallbackPath;
    if (path.charAt(0) !== "/" || /[\u0000-\u001F\u007F]/.test(path) || path.length > 4096) {
      return fallbackPath;
    }
    if (/^[A-Za-z][A-Za-z0-9+.-]*:\/\//.test(path)) {
      return fallbackPath;
    }
    return path;
  },

  _safeProjectUrl: function(value, fallback) {
    let fallbackUrl = String(fallback || DEFAULT_GITHUB_URL).trim() || DEFAULT_GITHUB_URL;
    let url = String(value || fallbackUrl).trim() || fallbackUrl;
    if (url.length > 2048 || /[\u0000-\u001F\u007F\s]/.test(url)) {
      return fallbackUrl;
    }
    if (!/^https:\/\/github\.com\/H234598\/TeeBotus(?:\/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*)?(?:\?[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*)?$/.test(url)) {
      return fallbackUrl;
    }
    if (this._projectUrlHasUnsafePathSegment(url)) {
      return fallbackUrl;
    }
    return url;
  },

  _projectUrlHasUnsafePathSegment: function(url) {
    let base = "https://github.com/H234598/TeeBotus";
    let path = String(url || "").split("?")[0].slice(base.length);
    for (let segment of path.split("/")) {
      if (!segment) {
        continue;
      }
      let decoded = segment;
      try {
        decoded = decodeURIComponent(segment);
      } catch (err) {
        return true;
      }
      if (segment === "." || segment === ".." || decoded === "." || decoded === ".." || decoded.indexOf("/") >= 0 || decoded.indexOf("\\") >= 0) {
        return true;
      }
    }
    return false;
  },

  _safeShellWord: function(value) {
    return "'" + String(value || "").replace(/'/g, "'\\''") + "'";
  },

  _shortText: function(value, limit) {
    let text = String(value || "").replace(/\s+/g, " ").trim();
    let max = limit || 80;
    if (text.length <= max) {
      return text;
    }
    return text.slice(0, max - 1) + "…";
  },

  _onSettingsChanged: function() {
    this._refreshStatus();
  },

  _onRefreshSettingsChanged: function() {
    this._scheduleRefresh();
    this._refreshStatus();
  },

  _rebuildFromSettings: function() {
    this._buildMenu();
  },

  _scheduleRefresh: function() {
    if (this.statusTimer) {
      Mainloop.source_remove(this.statusTimer);
      this.statusTimer = 0;
    }
    if (!this.autoRefresh) {
      return;
    }
    let seconds = this._boundedInt(this.statusRefreshSeconds, DEFAULT_STATUS_REFRESH_SECONDS, STATUS_REFRESH_MIN_SECONDS, STATUS_REFRESH_MAX_SECONDS);
    this.statusTimer = Mainloop.timeout_add_seconds(seconds, () => {
      this._refreshStatus();
      if (!this.autoRefresh) {
        this.statusTimer = 0;
        return false;
      }
      return true;
    });
  },

  on_applet_clicked: function() {
    this._refreshStatus();
    if (this.menu) {
      this.menu.toggle();
    }
  },

  on_applet_removed_from_panel: function() {
    this.appletRemoved = true;
    this.spawnGeneration += 1;
    this._destroyActiveDialogs();
    try {
      if (this.historyDispatcherCancellable) this.historyDispatcherCancellable.cancel();
    } catch (err) {
      try { global.logError(err); } catch (_) {}
    }
    let runningOperations = Array.isArray(this.spawnOperations) ? this.spawnOperations.slice() : [];
    for (let operation of runningOperations) {
      try {
        if (operation && operation.cancelRequests) {
          operation.cancelRequests();
        } else if (operation && operation.cancellable) {
          operation.cancellable.cancel();
        }
      } catch (err) {
        try { global.logError(err); } catch (_) {}
      }
      try {
        if (operation && operation.process) {
          operation.process.force_exit();
        }
      } catch (err) {
        try { global.logError(err); } catch (_) {}
      }
      try {
        if (operation && operation.finish) {
          operation.finish("", _("Applet removed"), false);
        }
      } catch (err) {
        try { global.logError(err); } catch (_) {}
      }
    }
    this.spawnOperations = [];
    let runningProcesses = this.spawnProcesses || [];
    this.spawnProcesses = [];
    for (let process of runningProcesses) {
      try {
        if (process) {
          process.force_exit();
        }
      } catch (err) {
        try { global.logError(err); } catch (_) {}
      }
    }
    this.statusRunning = false;
    this.statusRefreshPending = false;
    this.historyDispatcherRunning = false;
    this.historyDispatcherRefreshPending = false;
    if (this.statusTimer) {
      Mainloop.source_remove(this.statusTimer);
      this.statusTimer = 0;
    }
    let menu = this.menu;
    if (menu && this.menuManager && this.menuManager.removeMenu) {
      try {
        this.menuManager.removeMenu(menu);
      } catch (err) {
        try { global.logError(err); } catch (_) {}
      }
    }
    if (menu) {
      menu.destroy();
    }
    if (this.settings && this.settings.finalize) {
      try {
        this.settings.finalize();
      } catch (err) {
        try { global.logError(err); } catch (_) {}
      }
    }
    this.menu = null;
    this.menuManager = null;
    this.settings = null;
    this.historyDispatcherCancellable = null;
    this.statusPayload = null;
    this.historyDispatcherPayload = null;
    this.projectHistoryDrilldownPool = null;
    this.historyDispatcherPool = null;
    this.headerItem = null;
    this.summaryItem = null;
    this.versionItem = null;
    for (let name of [
      "statusMenu", "runtimeMenu", "historyDispatcherMenu", "messengerMenu",
      "llmMenu", "apiMenu", "memoryMenu", "bibliothekarMenu", "proactiveMenu",
      "actionsMenu", "quickCommandsMenu", "projectMenu"
    ]) {
      this[name] = null;
    }
  }
};

function main(metadata, orientation, panelHeight, instanceId) {
  return new TeeBotusApplet(metadata, orientation, panelHeight, instanceId);
}
