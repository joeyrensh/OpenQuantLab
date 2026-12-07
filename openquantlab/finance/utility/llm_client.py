"""Shared configuration and request helpers for LLM-backed features."""

import copy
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


def _deep_merge(base, override):
    """Merge nested configuration maps while letting the feature override a provider."""
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if (
            key not in {"format", "response_format"}
            and isinstance(merged.get(key), dict)
            and isinstance(value, dict)
        ):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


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

    settings = _deep_merge(provider, feature_settings)
    settings["provider_name"] = provider_name
    return settings


def configure_structured_output(settings, schema=None):
    """Apply configured structured output only when the API route supports it.

    A format explicitly placed in request_params always wins. Automatic mode is
    conservative: absent capability metadata means no format parameter is sent.
    """
    configured = copy.deepcopy(settings)
    api_type = configured.get("api_type", "responses")
    request_params = configured.setdefault("request_params", {})

    if api_type == "responses":
        explicit_format = (
            isinstance(request_params.get("text"), dict)
            and "format" in request_params["text"]
        )
    elif api_type == "chat_completions":
        explicit_format = "response_format" in request_params
    else:
        return configured, "unsupported-api"

    if explicit_format:
        return configured, "explicit-config"

    output_config = configured.get("structured_output", {}) or {}
    requested_mode = str(output_config.get("mode", "auto")).strip().lower()
    mode = requested_mode
    if mode == "off":
        return configured, "disabled"
    if mode not in {"auto", "json_schema", "json_object"}:
        raise ValueError(f"Unsupported structured_output.mode: {mode!r}")

    capabilities = (configured.get("capabilities") or {}).get(api_type, {}) or {}
    model = configured.get("model")

    def supports(format_mode):
        model_allowlist = capabilities.get(f"{format_mode}_models")
        if model_allowlist is not None:
            return model in model_allowlist or "*" in model_allowlist
        # A boolean is an explicit provider config override. Missing metadata
        # remains unsupported so a newly selected model is safe by default.
        return bool(capabilities.get(format_mode, False))

    if mode == "auto":
        if not supports("json_schema"):
            return configured, "unsupported-by-provider"
        mode = "json_schema"

    if not supports(mode):
        if requested_mode == "auto":
            return configured, "unsupported-by-provider"
        raise ValueError(
            f"Provider {configured.get('provider_name')!r} does not declare "
            f"{mode} support for api_type={api_type!r}"
        )

    if api_type == "responses":
        if mode == "json_object":
            response_format = {"type": "json_object"}
        else:
            if not isinstance(schema, dict):
                raise ValueError("JSON Schema mode requires a market report schema")
            schema_name = output_config.get("schema_name", "market_report")
            schema_style = capabilities.get("schema_style", "openai")
            if schema_style == "alibaba":
                response_format = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": schema,
                    },
                }
            elif schema_style == "openai":
                response_format = {
                    "type": "json_schema",
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                }
            else:
                raise ValueError(
                    f"Unsupported Responses JSON Schema style: {schema_style!r}"
                )

        request_params.setdefault("text", {})["format"] = response_format
    else:
        if mode == "json_object":
            response_format = {"type": "json_object"}
        else:
            if not isinstance(schema, dict):
                raise ValueError("JSON Schema mode requires a market report schema")
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": output_config.get("schema_name", "market_report"),
                    "strict": True,
                    "schema": schema,
                },
            }
        request_params["response_format"] = response_format

    return configured, mode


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


def request_llm(settings, prompt, on_text_delta=None, on_progress=None):
    """Call the configured API; optionally emit visible answer text as it streams."""
    streaming = on_text_delta is not None

    def emit_progress(message):
        if on_progress and message:
            on_progress(message)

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
            if streaming:
                request["stream"] = True
                response = None
                text_parts = []
                search_count = 0
                extractor_count = 0
                reasoning_status_sent = False
                searched_source_urls = set()
                for event in client.responses.create(**request):
                    event_type = _field(event, "type")
                    item = _field(event, "item")
                    item_type = _field(item, "type")
                    if event_type == "response.output_item.added":
                        if item_type == "web_search_call":
                            search_count += 1
                            emit_progress(f"Searching the web ({search_count})…")
                        elif item_type == "web_extractor_call":
                            extractor_count += 1
                            emit_progress(f"Reading source pages ({extractor_count})…")
                        elif item_type == "reasoning" and not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Reviewing retrieved information…")
                    elif event_type == "response.output_item.done":
                        if item_type == "web_search_call":
                            action = _field(item, "action", {}) or {}
                            sources = _field(action, "sources", []) or []
                            source_urls = []
                            for source in sources:
                                source_url = (
                                    source
                                    if isinstance(source, str)
                                    else _field(source, "url", "")
                                )
                                source_url = str(source_url or "").strip()
                                if source_url.startswith(("https://", "http://")):
                                    source_urls.append(source_url)
                                    searched_source_urls.add(source_url)
                            query = " ".join(
                                str(_field(action, "query", "") or "").split()
                            )[:120]
                            detail = (
                                f"Search complete: {query} "
                                if query
                                else "Search complete "
                            )
                            detail += (
                                f"({len(source_urls)} source pages; "
                                f"{len(searched_source_urls)} unique so far)."
                            )
                            if source_urls:
                                shown_urls = source_urls[:10]
                                detail += " Pages: " + " · ".join(
                                    f"<{url}>" for url in shown_urls
                                )
                                if len(source_urls) > len(shown_urls):
                                    detail += f" · and {len(source_urls) - len(shown_urls)} more"
                            emit_progress(detail)
                        elif item_type == "web_extractor_call":
                            urls = _field(item, "urls", []) or []
                            valid_urls = [
                                str(url).strip()
                                for url in urls
                                if str(url).strip().startswith(("https://", "http://"))
                            ]
                            detail = f"Source review complete ({len(urls)} pages)."
                            if valid_urls:
                                shown_urls = valid_urls[:10]
                                detail += " Opened: " + " · ".join(
                                    f"<{url}>" for url in shown_urls
                                )
                                if len(valid_urls) > len(shown_urls):
                                    detail += f" · and {len(valid_urls) - len(shown_urls)} more"
                            emit_progress(detail)
                    elif event_type == "response.reasoning_text.delta":
                        if not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Reviewing retrieved information…")

                    if event_type == "response.output_text.delta":
                        delta = _field(event, "delta", "") or ""
                        if delta:
                            text_parts.append(delta)
                            on_text_delta(delta)
                    elif event_type in {
                        "response.completed",
                        "response.incomplete",
                        "response.failed",
                    }:
                        response = _field(event, "response")
                if response is None:
                    raise LLMResponseError(
                        "LLM stream ended without a final response "
                        f"(provider={settings.get('provider_name', 'unknown')}; "
                        f"model={settings.get('model', 'unknown')}; api_type={api_type})"
                    )
                text = "".join(text_parts) or getattr(response, "output_text", None)
            else:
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
            if streaming:
                request["stream"] = True
                text_parts = []
                announced_tools = set()
                reasoning_status_sent = False
                for chunk in client.chat.completions.create(**request):
                    choices = _field(chunk, "choices", []) or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta_content = _field(choice, "delta")
                    reasoning = _field(delta_content, "reasoning_content")
                    if reasoning and not reasoning_status_sent:
                        reasoning_status_sent = True
                        emit_progress("Reviewing retrieved information…")

                    tool_calls = _field(delta_content, "tool_calls", []) or []
                    for tool_call in tool_calls:
                        function = _field(tool_call, "function")
                        name = _field(function, "name")
                        if name and name not in announced_tools:
                            announced_tools.add(name)
                            emit_progress(f"Using tool: {name}…")

                    delta = _field(delta_content, "content") or ""
                    if delta:
                        text_parts.append(delta)
                        on_text_delta(delta)
                    if _field(choice, "finish_reason") == "tool_calls":
                        emit_progress("Tool step complete; continuing analysis…")
                response = None
                text = "".join(text_parts)
            else:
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
