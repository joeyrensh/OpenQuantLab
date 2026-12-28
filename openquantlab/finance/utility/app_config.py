"""Shared access to application settings stored in llm_config.yaml."""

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

