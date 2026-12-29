"""Shared access to application settings stored in llm_config.yaml."""

from pathlib import Path

from finance import FINANCE_ROOT
from ruamel.yaml import YAML


APP_CONFIG_PATH = FINANCE_ROOT / "conf" / "llm_config.yaml"


def load_app_config(path=APP_CONFIG_PATH):
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


def _int_from_mapping(label, settings, key, default, *, minimum, maximum):
    """Shared validation for one integer option in an already-loaded mapping.

    A missing key falls back to ``default``; a value that is present but not an integer in
    range raises, so a typo fails at startup rather than silently disabling a limit. ``bool``
    is rejected because ``True``/``False`` are ints in Python but never an intended limit.
    """
    value = settings.get(key, default)
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        span = f"in [{minimum}, {maximum}]" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{label} must be an integer {span} in llm_config.yaml")
    return value


def get_config_int(section, key, default, *, minimum=1, maximum=None):
    """Read a top-level ``<section>.<key>`` integer from llm_config.yaml with a safe default."""
    config = load_app_config()
    if not isinstance(config, dict):
        raise ValueError("llm_config.yaml must contain a mapping")
    settings = config.get(section, {})
    if not isinstance(settings, dict):
        raise ValueError(f"{section} must be a mapping in llm_config.yaml")
    return _int_from_mapping(f"{section}.{key}", settings, key, default,
                             minimum=minimum, maximum=maximum)


def get_feature_int(feature, key, default, *, minimum=1, maximum=None):
    """Read ``features.<feature>.<key>`` from llm_config.yaml with a safe default."""
    config = load_app_config()
    if not isinstance(config, dict):
        raise ValueError("llm_config.yaml must contain a mapping")
    features = config.get("features") or {}
    if not isinstance(features, dict):
        raise ValueError("features must be a mapping in llm_config.yaml")
    settings = features.get(feature, {})
    if not isinstance(settings, dict):
        raise ValueError(f"features.{feature} must be a mapping in llm_config.yaml")
    return _int_from_mapping(f"features.{feature}.{key}", settings, key, default,
                             minimum=minimum, maximum=maximum)


def get_feature_str(feature, key, default, *, allowed=None):
    """Read ``features.<feature>.<key>`` string from llm_config.yaml with a safe default.

    A missing or empty value falls back to ``default``. When ``allowed`` is given, a
    value outside that set also falls back to ``default`` (lower-cased), so a typo in
    a free-text option like a language code can never wedge the feature at startup --
    unlike the integer limits, which raise so misconfiguration surfaces loudly.
    """
    config = load_app_config()
    if not isinstance(config, dict):
        raise ValueError("llm_config.yaml must contain a mapping")
    features = config.get("features") or {}
    if not isinstance(features, dict):
        raise ValueError("features must be a mapping in llm_config.yaml")
    settings = features.get(feature, {})
    if not isinstance(settings, dict):
        raise ValueError(f"features.{feature} must be a mapping in llm_config.yaml")
    value = settings.get(key)
    value = value.strip().lower() if isinstance(value, str) and value.strip() else default
    if allowed is not None and value not in allowed:
        return default
    return value


def get_positive_config_int(section, key, default):
    return get_config_int(section, key, default, minimum=1)



TASK_LIMIT_DEFAULTS = {
    "per_account_concurrency": 2,
    "global_concurrency": 6,
    "global_backtest_concurrency": 2,
    "cron_concurrency": 1,
    # Planning turns hold an LLM request plus a tool round-trip each; on a
    # small-memory server this is the cheapest knob to turn down.
    "planner_slots": 2,
}

# mcp: keys that predate the tasks section, kept readable as fallbacks.
TASK_LIMIT_ALIASES = {
    "global_concurrency": "analysis_concurrency",
    "cron_concurrency": "cron_concurrency",
}


def get_task_limits(section_name="tasks"):
    """Resolve the task concurrency limits shared by Dash, Chat and MCP.

    Missing keys fall back to the built-in defaults so a server that upgraded
    from a release without a ``tasks`` section keeps working without editing
    its own configuration. A key that is present but invalid still raises, the
    same way ``get_positive_config_int`` behaves, so a typo fails at startup
    instead of silently widening a concurrency limit.
    """
    config = load_app_config()
    if not isinstance(config, dict):
        raise ValueError("llm_config.yaml must contain a mapping")
    primary = config.get(section_name)
    primary = primary if isinstance(primary, dict) else {}
    legacy = config.get("mcp")
    legacy = legacy if isinstance(legacy, dict) else {}
    limits = {}
    for key, default in TASK_LIMIT_DEFAULTS.items():
        alias = TASK_LIMIT_ALIASES.get(key)
        if key in primary:
            value = primary[key]
        elif alias is not None and alias in legacy:
            value = legacy[alias]
        else:
            value = default
        if type(value) is not int or value < 1:
            raise ValueError(
                f"{section_name}.{key} must be a positive integer in llm_config.yaml"
            )
        limits[key] = value
    if limits["per_account_concurrency"] > limits["global_concurrency"]:
        raise ValueError(
            f"{section_name}.per_account_concurrency must not exceed "
            f"{section_name}.global_concurrency in llm_config.yaml"
        )
    return limits


# ---------------------------------------------------------------------------
# Runtime (session / concurrency) schema — single source of truth.
#
# The ``runtime`` section lives in scoring_weights.json so the Settings page and the MCP
# ``get_settings`` tool both report the same applied values, but the values the app actually
# reads live in llm_config.yaml. Every save must therefore write both files. Both the Dash
# settings page and the MCP adapter import this mapping so the accepted keys, their bounds and
# the concurrency ceiling rule can never drift apart between the two entry points.
# ---------------------------------------------------------------------------
RUNTIME_LLM_PATHS = {
    "per_account_concurrency": ("tasks", "per_account_concurrency"),
    "global_concurrency": ("tasks", "global_concurrency"),
    "global_backtest_concurrency": ("tasks", "global_backtest_concurrency"),
    "cron_concurrency": ("tasks", "cron_concurrency"),
    "planner_slots": ("tasks", "planner_slots"),
    "login_session_seconds": ("retention", "login_session_seconds"),
    "submission_record_seconds": ("retention", "submission_record_seconds"),
    "session_idle_seconds": ("features", "mobile_chat", "session_idle_seconds"),
    "max_conversations": ("features", "mobile_chat", "max_conversations"),
    "max_history_turns": ("features", "mobile_chat", "max_history_turns"),
}
RUNTIME_KEYS = tuple(RUNTIME_LLM_PATHS)
# (min, max, step, integer) bounds per runtime key, for input rendering + validation.
RUNTIME_BOUNDS = {
    "per_account_concurrency": (1, 64, 1, True),
    "global_concurrency": (1, 64, 1, True),
    "global_backtest_concurrency": (1, 64, 1, True),
    "cron_concurrency": (1, 64, 1, True),
    "planner_slots": (1, 64, 1, True),
    "login_session_seconds": (60, 604800, 60, True),
    "submission_record_seconds": (60, 2592000, 60, True),
    "session_idle_seconds": (60, 604800, 60, True),
    "max_conversations": (1, 100000, 1, True),
    "max_history_turns": (1, 200, 1, True),
}
RUNTIME_DEFAULTS = {
    "per_account_concurrency": 2,
    "global_concurrency": 4,
    "global_backtest_concurrency": 2,
    "cron_concurrency": 2,
    "planner_slots": 2,
    "login_session_seconds": 86400,
    "submission_record_seconds": 86400,
    "session_idle_seconds": 7200,
    "max_conversations": 128,
    "max_history_turns": 10,
}

# Which service has to restart before a runtime change is actually picked up. Concurrency and
# retention values are read once at import/startup (frozen semaphores or module-level constants),
# while the chat context limits are re-read from llm_config.yaml on every message.
RUNTIME_RESTART_REQUIRED = (
    "per_account_concurrency",
    "global_concurrency",
    "global_backtest_concurrency",
    "cron_concurrency",
    "planner_slots",
    "login_session_seconds",
    "submission_record_seconds",
)
RUNTIME_LIVE_KEYS = (
    "session_idle_seconds",
    "max_conversations",
    "max_history_turns",
)


def validate_runtime_values(runtime: dict) -> dict:
    """Check a runtime patch's keys and per-key bounds, returning an ``{key: int}`` copy.

    Raises ``ValueError`` for an unknown key, a non-integer, a ``bool`` (never an intended limit),
    or a value outside its documented bounds.
    """
    if not isinstance(runtime, dict):
        raise ValueError("runtime must be an object of known keys to integer values")
    unknown = sorted(set(runtime) - set(RUNTIME_LLM_PATHS))
    if unknown:
        raise ValueError(
            "Unknown runtime setting(s): " + ", ".join(unknown)
            + f". Writable keys: {', '.join(RUNTIME_KEYS)}"
        )
    cleaned = {}
    for key, value in runtime.items():
        minimum, maximum, _step, _integer = RUNTIME_BOUNDS[key]
        if type(value) is bool or not isinstance(value, int):
            raise ValueError(f"{key} must be an integer in [{minimum}, {maximum}]")
        if not minimum <= value <= maximum:
            raise ValueError(f"{key} must be an integer in [{minimum}, {maximum}]")
        cleaned[key] = value
    return cleaned


def validate_runtime_patch(runtime: dict, current: dict | None = None) -> dict:
    """Return a normalised ``{key: int}`` copy of a runtime patch, or raise ``ValueError``.

    Accepts a partial patch (only the keys being changed). Every key must be one the app knows and
    every value a real integer inside its bounds. The per-account quota is then checked against the
    merged view (``current`` overridden by the patch) so a partial patch cannot smuggle in an
    impossible pair, while still being measured against the limits actually in force rather than
    the shipped defaults.
    """
    cleaned = validate_runtime_values(runtime)
    base = dict(RUNTIME_DEFAULTS)
    for key, value in (current or {}).items():
        if key in base and type(value) is int:
            base[key] = value
    merged = {**base, **cleaned}
    if merged["per_account_concurrency"] > merged["global_concurrency"]:
        raise ValueError(
            "per_account_concurrency must not exceed global_concurrency"
        )
    return cleaned


def _revision_bytes(path) -> bytes:
    """Read a revision input given either as a path or as an already-captured snapshot."""
    read = getattr(path, "read", None)
    if callable(read):
        position = getattr(path, "tell", None)
        data = read()
        if callable(position):  # rewind so a snapshot can be hashed more than once
            path.seek(position())
        return data if isinstance(data, bytes) else str(data).encode("utf-8")
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def config_revision(json_path, yaml_path=None) -> str:
    """SHA-256 over the settings JSON together with llm_config.yaml.

    The runtime section lives in both files, so this digest is deliberately taken across the pair: a
    caller that only hashed the JSON could not tell that llm_config.yaml moved underneath it. Saves
    are last-write-wins (configuration is superadmin-only), so this is purely a change indicator and
    never vetoes a write. Note that a runtime save realigns both files to the submitted values by
    design, so an out-of-band edit of a runtime key in llm_config.yaml is expected to be overwritten
    by the next runtime save; edits to any other part of the YAML are untouched.

    ``yaml_path`` may be a path or an already-read snapshot (anything with ``read``); the default is
    resolved from this module at call time (not bound at import) so a caller or test that retargets
    APP_CONFIG_PATH gets a revision over the file it will actually read.
    """
    from hashlib import sha256

    if yaml_path is None:
        yaml_path = APP_CONFIG_PATH
    digest = sha256()
    for path in (json_path, yaml_path):
        digest.update(_revision_bytes(path))
        digest.update(b"\x00")
    return digest.hexdigest()

