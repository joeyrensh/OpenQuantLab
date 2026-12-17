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
