"""Shared access to application settings stored in llm_config.yaml."""

from finance import FINANCE_ROOT
from ruamel.yaml import YAML


APP_CONFIG_PATH = FINANCE_ROOT / "conf" / "llm_config.yaml"


def load_app_config(path=APP_CONFIG_PATH):
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


def get_positive_config_int(section, key, default):
    config = load_app_config()
    if not isinstance(config, dict):
        raise ValueError("llm_config.yaml must contain a mapping")
    settings = config.get(section, {})
    if not isinstance(settings, dict):
        raise ValueError(f"{section} must be a mapping in llm_config.yaml")
    value = settings.get(key, default)
    if type(value) is not int or value < 1:
        raise ValueError(f"{section}.{key} must be a positive integer in llm_config.yaml")
    return value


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

