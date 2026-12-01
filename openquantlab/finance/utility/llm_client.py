"""Shared configuration and request helpers for LLM-backed features."""

import os

import httpx
from dotenv import load_dotenv
from openai import OpenAI
from ruamel.yaml import YAML

from finance import FINANCE_ROOT


LLM_CONFIG_PATH = FINANCE_ROOT / "conf" / "llm_config.yaml"


class LLMResponseError(ValueError):
    """An API response that cannot be used as a complete model answer."""

    def __init__(self, message, retryable=True):
        super().__init__(message)
        self.retryable = retryable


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


def _field(value, name, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _empty_response_diagnostics(response, settings, api_type, request):
    request_limit = request.get("max_output_tokens", request.get("max_tokens", "unknown"))
    request_reasoning = _field(_field(request, "reasoning"), "effort")
    details = [
        f"provider={settings.get('provider_name', 'unknown')}",
        f"model={settings.get('model', 'unknown')}",
        f"api_type={api_type}",
        f"request_output_limit={request_limit}",
    ]
    request_tool_limit = request.get("max_tool_calls")
    if request_tool_limit is not None:
        details.append(f"request_tool_limit={request_tool_limit}")
    if request_reasoning:
        details.append(f"request_reasoning_effort={request_reasoning}")

    if api_type == "responses":
        details.append(f"status={_field(response, 'status', 'unknown')}")
        response_limit = _field(response, "max_output_tokens")
        if response_limit is not None:
            details.append(f"response_output_limit={response_limit}")
        response_reasoning = _field(_field(response, "reasoning"), "effort")
        if response_reasoning:
            details.append(f"response_reasoning_effort={response_reasoning}")
        incomplete = _field(response, "incomplete_details")
        incomplete_reason = _field(incomplete, "reason")
        if incomplete_reason:
            details.append(f"incomplete_reason={incomplete_reason}")

        output_items = _field(response, "output", []) or []
        output_summary = []
        for item in output_items:
            item_type = _field(item, "type", "unknown")
            item_status = _field(item, "status")
            content = _field(item, "content", []) or []
            content_types = [
                str(_field(part, "type", "unknown")) for part in content
            ]
            item_summary = str(item_type)
            if item_status:
                item_summary += f"/{item_status}"
            if content_types:
                item_summary += f"[{','.join(content_types)}]"
            output_summary.append(item_summary)
        details.append(f"output_items={output_summary or 'none'}")

        usage = _field(response, "usage")
        if usage:
            input_tokens = _field(usage, "input_tokens")
            output_tokens = _field(usage, "output_tokens")
            usage_details = _field(usage, "output_tokens_details")
            reasoning_tokens = _field(usage_details, "reasoning_tokens")
            usage_summary = [
                f"input={input_tokens}",
                f"output={output_tokens}",
                f"reasoning={reasoning_tokens}",
            ]
            server_tool_use = _field(usage, "server_tool_use")
            if server_tool_use:
                usage_summary.append(f"server_tools={server_tool_use}")
            details.append(f"usage=({', '.join(usage_summary)})")
    else:
        choices = _field(response, "choices", []) or []
        choice_summary = []
        for choice in choices:
            finish_reason = _field(choice, "finish_reason", "unknown")
            message = _field(choice, "message")
            tool_calls = _field(message, "tool_calls", []) or []
            tool_names = [
                _field(_field(call, "function"), "name", _field(call, "type", "unknown"))
                for call in tool_calls
            ]
            choice_summary.append(
                f"finish_reason={finish_reason}, tool_calls={tool_names or 'none'}"
            )
        details.append(f"choices={choice_summary or 'none'}")

        usage = _field(response, "usage")
        if usage:
            details.append(
                "usage=(prompt={}, completion={}, total={})".format(
                    _field(usage, "prompt_tokens"),
                    _field(usage, "completion_tokens"),
                    _field(usage, "total_tokens"),
                )
            )

    error = _field(response, "error")
    if error:
        error_code = _field(error, "code")
        error_message = _field(error, "message")
        if error_code:
            details.append(f"error_code={error_code}")
        if error_message:
            safe_message = " ".join(str(error_message).split())[:300]
            details.append(f"error_message={safe_message}")

    return "; ".join(details)


def request_llm(settings, prompt):
    """Call the configured OpenAI-compatible Responses or Chat Completions API."""
    timeout = float(settings.get("timeout_seconds", 120))
    client_kwargs = {
        "api_key": settings["api_key"],
        # Keep SDK retries explicit; feature-level retry_count owns retries.
        "max_retries": int(settings.get("sdk_max_retries", 2)),
    }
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
            text = getattr(response, "output_text", None)
            response_status = _field(response, "status")
            if response_status and response_status != "completed":
                incomplete_reason = _field(
                    _field(response, "incomplete_details"), "reason"
                )
                raise LLMResponseError(
                    "LLM response was not complete ("
                    f"{_empty_response_diagnostics(response, settings, api_type, request)})",
                    retryable=incomplete_reason != "max_output_tokens",
                )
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

    if not text or not text.strip():
        raise LLMResponseError(
            "LLM response did not contain text ("
            f"{_empty_response_diagnostics(response, settings, api_type, request)})"
        )
    return text.strip()
