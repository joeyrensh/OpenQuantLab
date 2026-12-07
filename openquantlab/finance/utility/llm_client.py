"""Shared configuration and request helpers for LLM-backed features."""

import copy
import logging
import os
import time

import httpx
from dotenv import load_dotenv
from openai import OpenAI
from ruamel.yaml import YAML

from finance import FINANCE_ROOT


LLM_CONFIG_PATH = FINANCE_ROOT / "conf" / "llm_config.yaml"
logger = logging.getLogger(__name__)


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
                search_call_keys = set()
                finished_search_signatures = {}
                anonymous_search_active = False
                extractor_call_keys = set()
                # Load .env here as well as in get_llm_settings so direct callers can
                # enable the opt-in stream diagnostics consistently.
                load_dotenv()
                stream_debug_enabled = os.getenv("LLM_STREAM_DEBUG", "").strip().lower() in {
                    "1", "true", "yes", "on"
                }
                stream_started_at = time.monotonic()
                stream_event_count = 0
                text_delta_count = 0

                if stream_debug_enabled:
                    tool_types = [
                        str(_field(tool, "type", "unknown"))
                        for tool in (settings.get("tools") or [])
                        if isinstance(tool, dict)
                    ]
                    logger.warning(
                        "llm_stream_debug start provider=%s model=%s api_type=responses "
                        "tools=%s",
                        settings.get("provider_name", "unknown"),
                        settings.get("model", "unknown"),
                        tool_types,
                    )

                def log_stream_event(event, event_type, item_type):
                    nonlocal stream_event_count, text_delta_count
                    if not stream_debug_enabled:
                        return
                    stream_event_count += 1
                    delta_length = 0
                    if event_type in {
                        "response.output_text.delta",
                        "response.refusal.delta",
                        "response.reasoning_text.delta",
                        "response.reasoning_summary_text.delta",
                    }:
                        text_delta_count += 1
                        delta_length = len(str(_field(event, "delta", "") or ""))
                        # Sample text deltas; never log their content.
                        if text_delta_count != 1 and text_delta_count % 25:
                            return
                    response_obj = _field(event, "response")
                    logger.warning(
                        "llm_stream_debug event provider=%s model=%s elapsed=%.3fs "
                        "event=%s item=%s item_status=%s output_index=%s "
                        "response_status=%s delta_chars=%s event_count=%s text_delta_count=%s",
                        settings.get("provider_name", "unknown"),
                        settings.get("model", "unknown"),
                        time.monotonic() - stream_started_at,
                        event_type or "unknown",
                        item_type or "-",
                        _field(_field(event, "item"), "status", "-"),
                        _field(event, "output_index", "-"),
                        _field(response_obj, "status", "-"),
                        delta_length,
                        stream_event_count,
                        text_delta_count,
                    )

                def call_key(event, item):
                    for value in (
                        _field(event, "output_index"),
                        _field(item, "id"),
                        _field(event, "item_id"),
                        _field(event, "call_id"),
                    ):
                        if value is not None:
                            return str(value)
                    return None

                def announce_search_start(event, item):
                    nonlocal search_count, anonymous_search_active
                    key = call_key(event, item)
                    if key is not None:
                        if key not in search_call_keys:
                            search_count += 1
                            search_call_keys.add(key)
                    elif not anonymous_search_active:
                        search_count += 1
                        anonymous_search_active = True

                    action = _field(item, "action", {}) or _field(event, "action", {}) or {}
                    query = _field(action, "query", "") or _field(event, "query", "")
                    if isinstance(query, list):
                        query = "; ".join(str(value) for value in query)
                    query = " ".join(str(query or "").split())[:120]
                    message = f"Searching the web ({search_count})…"
                    if query:
                        message += f" Query: {query}"
                    emit_progress(message)

                def finish_search(event, item, item_has_details=False):
                    nonlocal anonymous_search_active
                    key = call_key(event, item)
                    if key is None:
                        anonymous_search_active = False

                    result_item = item if (item_has_details or item is not None) else event
                    action = (
                        _field(result_item, "action", {})
                        or _field(event, "action", {})
                        or {}
                    )
                    sources = (
                        _field(action, "sources", [])
                        or _field(result_item, "sources", [])
                        or _field(result_item, "pages", [])
                        or _field(event, "sources", [])
                        or _field(event, "pages", [])
                        or []
                    )
                    if isinstance(sources, dict):
                        sources = [sources]
                    elif isinstance(sources, str):
                        sources = [sources]
                    elif not isinstance(sources, (list, tuple)):
                        try:
                            sources = list(sources)
                        except TypeError:
                            sources = []

                    source_count = len(sources)
                    source_labels = []
                    source_title_count = 0
                    source_url_count = 0
                    for source in sources:
                        source_url = (
                            source
                            if isinstance(source, str)
                            else _field(source, "url", "")
                            or _field(source, "link", "")
                        )
                        source_url = str(source_url or "").strip()
                        if not source_url.startswith(("https://", "http://")):
                            source_url = ""
                        else:
                            source_url_count += 1
                        source_title = ""
                        if not isinstance(source, str):
                            source_title = str(
                                _field(source, "title", "")
                                or _field(source, "page_title", "")
                                or _field(source, "name", "")
                                or ""
                            ).strip()
                        if source_title:
                            source_title_count += 1
                        if source_title and source_url:
                            source_labels.append(f"{source_title} — <{source_url}>")
                        elif source_title:
                            source_labels.append(source_title)
                        elif source_url:
                            source_labels.append(f"<{source_url}>")

                    query = (
                        _field(action, "query", "")
                        or _field(result_item, "query", "")
                        or _field(result_item, "queries", "")
                    )
                    if isinstance(query, list):
                        query = "; ".join(str(value) for value in query)
                    query = " ".join(str(query or "").split())[:120]

                    # Some compatible Responses endpoints emit a sparse tool lifecycle
                    # completion before the richer output_item.done event. Only suppress
                    # identical results; allow the later event to add source details.
                    signature = (query, source_count, tuple(source_labels))
                    if key is not None:
                        if finished_search_signatures.get(key) == signature:
                            return
                        finished_search_signatures[key] = signature

                    if stream_debug_enabled:
                        logger.warning(
                            "llm_stream_debug search_result provider=%s model=%s "
                            "elapsed=%.3fs event=%s output_index=%s query_present=%s "
                            "sources=%s titled_sources=%s linked_sources=%s",
                            settings.get("provider_name", "unknown"),
                            settings.get("model", "unknown"),
                            time.monotonic() - stream_started_at,
                            _field(event, "type", "unknown"),
                            _field(event, "output_index", "-"),
                            bool(query),
                            source_count,
                            source_title_count,
                            source_url_count,
                        )

                    if not source_count and not query and not item_has_details:
                        emit_progress(
                            f"Web search step {search_count or 1} completed."
                        )
                        return

                    detail = f"Search complete: {query} " if query else "Search complete "
                    detail += f"({source_count} sources)."
                    if source_labels:
                        shown_sources = source_labels[:10]
                        detail += " Sources: " + " · ".join(shown_sources)
                        if source_count > len(shown_sources):
                            detail += f" · and {source_count - len(shown_sources)} more"
                    emit_progress(detail)

                def announce_extractor_start(event, item):
                    nonlocal extractor_count
                    key = call_key(event, item)
                    if key is None or key not in extractor_call_keys:
                        extractor_count += 1
                        if key is not None:
                            extractor_call_keys.add(key)
                    emit_progress(f"Reading source pages ({extractor_count})…")

                def finish_extractor(event, item):
                    urls = _field(item, "urls", []) or _field(event, "urls", []) or []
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

                for event in client.responses.create(**request):
                    event_type = str(_field(event, "type", "") or "")
                    item = _field(event, "item")
                    item_type = _field(item, "type")
                    log_stream_event(event, event_type, item_type)

                    # Responses streams share lifecycle and output-item events. Server
                    # tool lifecycle events vary by provider, so inspect the event name
                    # generically instead of branching on model/provider identifiers.
                    event_parts = event_type.split(".")
                    if len(event_parts) == 3 and event_parts[0] == "response":
                        tool_call_type = event_parts[1]
                        tool_state = event_parts[2]
                        if tool_call_type == "web_search_call":
                            if tool_state in {"in_progress", "searching", "started"}:
                                announce_search_start(event, item)
                            elif tool_state in {"completed", "done", "succeeded"}:
                                finish_search(event, item)
                            elif tool_state in {"failed", "error"}:
                                emit_progress(
                                    f"Web search step {search_count or 1} failed; "
                                    "continuing with available information…"
                                )
                        elif tool_call_type == "web_extractor_call":
                            if tool_state in {"in_progress", "searching", "started"}:
                                announce_extractor_start(event, item)
                            elif tool_state in {"completed", "done", "succeeded"}:
                                finish_extractor(event, item)
                        elif tool_call_type.endswith("_call"):
                            tool_label = tool_call_type.removesuffix("_call").replace("_", " ")
                            if tool_state in {"in_progress", "searching", "interpreting", "started"}:
                                emit_progress(f"Using {tool_label}…")
                            elif tool_state in {"completed", "done", "succeeded"}:
                                emit_progress(f"{tool_label.capitalize()} step complete.")
                            elif tool_state in {"failed", "error"}:
                                emit_progress(f"{tool_label.capitalize()} step failed.")

                    if event_type == "response.output_item.added":
                        if item_type == "web_search_call":
                            announce_search_start(event, item)
                        elif item_type == "web_extractor_call":
                            announce_extractor_start(event, item)
                        elif item_type == "reasoning" and not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Reviewing retrieved information…")
                        elif item_type and item_type.endswith("_call"):
                            tool_label = item_type.removesuffix("_call").replace("_", " ")
                            emit_progress(f"Using {tool_label}…")
                    elif event_type == "response.output_item.done":
                        if item_type == "web_search_call":
                            finish_search(event, item, item_has_details=True)
                        elif item_type == "web_extractor_call":
                            finish_extractor(event, item)
                        elif item_type and item_type.endswith("_call"):
                            tool_label = item_type.removesuffix("_call").replace("_", " ")
                            emit_progress(f"{tool_label.capitalize()} step complete.")
                    elif event_type in {"response.created", "response.in_progress"}:
                        emit_progress("Provider accepted the request; processing…")
                    elif event_type in {
                        "response.reasoning_text.delta",
                        "response.reasoning_summary_text.delta",
                    }:
                        # Display only a phase marker; never expose private reasoning text.
                        if not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Reviewing retrieved information…")
                    elif event_type == "response.content_part.added":
                        part = _field(event, "part")
                        if _field(part, "type") in {"output_text", "text"}:
                            emit_progress("Generating the answer…")

                    if event_type in {
                        "response.output_text.delta",
                        "response.refusal.delta",
                    }:
                        delta = _field(event, "delta", "") or ""
                        if delta:
                            text_parts.append(delta)
                            on_text_delta(delta)
                    elif event_type == "response.output_text.done" and not text_parts:
                        # Preserve text when a compatible endpoint emits only the final
                        # text event and omits incremental output_text.delta events.
                        final_text = _field(event, "text", "") or ""
                        if final_text:
                            text_parts.append(final_text)
                            on_text_delta(final_text)
                    elif event_type == "error":
                        error = _field(event, "error", {}) or {}
                        error_message = _field(error, "message", "LLM stream error")
                        raise LLMResponseError(
                            f"LLM stream error (provider={settings.get('provider_name', 'unknown')}; "
                            f"model={settings.get('model', 'unknown')}): {error_message}"
                        )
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
                if stream_debug_enabled:
                    output_summary = []
                    for output_item in _field(response, "output", []) or []:
                        output_type = _field(output_item, "type", "unknown")
                        output_status = _field(output_item, "status", "unknown")
                        if output_type == "web_search_call":
                            action = _field(output_item, "action", {}) or {}
                            sources = _field(action, "sources", []) or []
                            output_summary.append(
                                f"{output_type}/{output_status}(sources={len(sources)})"
                            )
                        else:
                            output_summary.append(f"{output_type}/{output_status}")
                    usage = _field(response, "usage")
                    tool_usage = (
                        _field(response, "tool_usage")
                        or _field(usage, "x_tools")
                        or _field(usage, "server_tool_use")
                        or "unavailable"
                    )
                    logger.warning(
                        "llm_stream_debug complete provider=%s model=%s elapsed=%.3fs "
                        "status=%s output_items=%s tool_usage=%s events=%s text_deltas=%s",
                        settings.get("provider_name", "unknown"),
                        settings.get("model", "unknown"),
                        time.monotonic() - stream_started_at,
                        _field(response, "status", "unknown"),
                        output_summary,
                        tool_usage,
                        stream_event_count,
                        text_delta_count,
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
