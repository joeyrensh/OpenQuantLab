"""Shared configuration and request helpers for LLM-backed features."""

import os

import httpx
from dotenv import load_dotenv
from openai import OpenAI
from ruamel.yaml import YAML

from finance import FINANCE_ROOT


LLM_CONFIG_PATH = FINANCE_ROOT / "conf" / "llm_config.yaml"


def _load_config():
    return YAML(typ="safe").load(LLM_CONFIG_PATH.read_text(encoding="utf-8"))


def get_llm_feature_settings(feature):
    """Resolve a feature's prompt/API/model settings without loading secrets."""
    config = _load_config()
    feature_settings = config.get("features", {}).get(feature)
    if not feature_settings:
        raise KeyError(f"No LLM feature configuration found for {feature!r}")

    provider_name = feature_settings.get("provider", config.get("default_provider"))
    provider = config.get("providers", {}).get(provider_name)
    if not provider:
        raise KeyError(f"No LLM provider configuration found for {provider_name!r}")

    return {**provider, **feature_settings, "provider_name": provider_name}


def get_llm_settings(feature, feature_settings=None):
    """Resolve feature settings and load its API key from the configured env var."""
    settings = feature_settings or get_llm_feature_settings(feature)
    api_key_env = settings.get("api_key_env")
    if not api_key_env:
        raise ValueError(
            f"LLM provider {settings.get('provider_name')!r} has no api_key_env configured"
        )

    load_dotenv()
    settings["api_key"] = os.getenv(api_key_env)
    if not settings["api_key"]:
        raise RuntimeError(f"Missing API key in environment variable {api_key_env}")
    return settings


def load_llm_prompt(feature, **values):
    """Load a feature prompt file selected by llm_config.yaml."""
    feature_settings = _load_config().get("features", {}).get(feature)
    if not feature_settings:
        raise KeyError(f"No LLM feature configuration found for {feature!r}")
    prompt_file = feature_settings.get("prompt_file")
    if not prompt_file:
        raise ValueError(f"LLM feature {feature!r} has no prompt_file configured")

    prompt_path = FINANCE_ROOT / "conf" / prompt_file
    prompt = prompt_path.read_text(encoding="utf-8")
    for name, value in values.items():
        prompt = prompt.replace(f"[[{name}]]", str(value))
    return prompt


def request_llm(settings, prompt):
    """Call the configured OpenAI-compatible Responses or Chat Completions API."""
    timeout = float(settings.get("timeout_seconds", 120))
    client_kwargs = {"api_key": settings["api_key"]}
    if settings.get("base_url"):
        client_kwargs["base_url"] = settings["base_url"]

    with httpx.Client(timeout=timeout) as http_client:
        client_kwargs["http_client"] = http_client
        client = OpenAI(**client_kwargs)
        api_type = settings.get("api_type", "responses")
        request_params = dict(settings.get("request_params", {}))

        if api_type == "responses":
            request = {
                "model": settings["model"],
                "input": prompt,
                "max_output_tokens": int(settings["max_output_tokens"]),
            }
            if settings.get("tools"):
                request["tools"] = settings["tools"]
            if settings.get("extra_body"):
                request["extra_body"] = settings["extra_body"]
            request.update(request_params)
            response = client.responses.create(**request)
            text = response.output_text
        elif api_type == "chat_completions":
            request = {
                "model": settings["model"],
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": int(settings["max_output_tokens"]),
            }
            if settings.get("tools"):
                request["tools"] = settings["tools"]
            if settings.get("extra_body"):
                request["extra_body"] = settings["extra_body"]
            request.update(request_params)
            response = client.chat.completions.create(**request)
            text = response.choices[0].message.content
        else:
            raise ValueError(f"Unsupported LLM api_type: {api_type!r}")

    if not text:
        raise ValueError("LLM response did not contain text")
    return text.strip()
