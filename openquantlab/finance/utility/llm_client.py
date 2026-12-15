"""Shared configuration and request helpers for LLM-backed features."""

import copy
import os
import sys
from collections import Counter
from threading import current_thread
from time import monotonic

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


class LLMOutputLimitError(LLMResponseError):
    """The model exhausted its output budget before completing the answer."""

    def __init__(self, message):
        super().__init__(message, retryable=False)


def _load_config():
    return YAML(typ="safe").load(LLM_CONFIG_PATH.read_text(encoding="utf-8"))


def show_full_dash_process():
    """Return whether Dash should show the complete in-flight model activity."""
    dash_settings = _load_config().get("dash") or {}
    return dash_settings.get("show_full_process") is True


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


def request_llm(
    settings,
    prompt,
    on_text_delta=None,
    on_progress=None,
    on_thinking_delta=None,
    on_reasoning_summary_delta=None,
):
    """Call the configured API and emit available stream events to callbacks."""
    streaming = any(
        callback is not None
        for callback in (on_text_delta, on_progress, on_thinking_delta, on_reasoning_summary_delta)
    )

    def emit_progress(message):
        if on_progress and message:
            on_progress(message)

    def emit_thinking(delta):
        if not delta:
            return
        if on_thinking_delta:
            on_thinking_delta(str(delta))
        elif on_progress:
            on_progress(str(delta))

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
                request["extra_headers"] = httpx.Headers(request.get("extra_headers"))
                request["extra_headers"].setdefault("Accept", "text/event-stream")
                request["extra_headers"].setdefault("Accept-Encoding", "identity")
                response = None
                text_parts = []
                search_count = 0
                extractor_count = 0
                reasoning_status_sent = False
                reasoning_parts_with_text = set()
                summary_parts_with_text = set()
                reasoning_items_with_text = set()
                announced_tool_keys = set()
                completed_tool_keys = set()
                answer_status_sent = False
                debug_stream = os.getenv("FINANCE_LLM_STREAM_DEBUG") == "1"
                observed_events = set()

                def event_tool_key(event, item):
                    item_id = _field(event, "item_id") or _field(item, "id")
                    if item_id:
                        return item_id
                    call_id = _field(event, "call_id")
                    return call_id if call_id else _field(event, "output_index")

                def as_list(value):
                    if value is None:
                        return []
                    if isinstance(value, (list, tuple)):
                        return list(value)
                    return [value]

                def event_action(event, item):
                    part = _field(event, "part")
                    return (
                        _field(item, "action")
                        or _field(event, "action")
                        or _field(part, "action")
                        or {}
                    )

                def extract_query(event, item):
                    action = event_action(event, item)
                    part = _field(event, "part")
                    value = (
                        _field(action, "query")
                        or _field(action, "queries")
                        or _field(item, "query")
                        or _field(event, "query")
                        or _field(part, "query")
                    )
                    if isinstance(value, (list, tuple)):
                        value = " / ".join(str(query) for query in value if query)
                    return " ".join(str(value or "").split())[:120]

                def extract_sources(event, item):
                    action = event_action(event, item)
                    part = _field(event, "part")
                    value = (
                        _field(action, "sources")
                        or _field(item, "sources")
                        or _field(event, "sources")
                        or _field(part, "sources")
                        or _field(action, "results")
                        or _field(item, "results")
                        or _field(event, "results")
                        or _field(action, "urls")
                        or _field(item, "urls")
                        or _field(event, "urls")
                    )
                    return as_list(value)

                def extract_urls(event, item):
                    action = event_action(event, item)
                    part = _field(event, "part")
                    value = (
                        _field(item, "urls")
                        or _field(event, "urls")
                        or _field(part, "urls")
                        or _field(action, "urls")
                        or _field(action, "sources")
                    )
                    return as_list(value)

                def emit_search_complete(event, item):
                    sources = extract_sources(event, item)
                    query = extract_query(event, item)
                    detail = f"Search complete: {query}" if query else "Search complete"
                    if sources:
                        detail += f" ({len(sources)} sources)"
                    detail += "."
                    source_labels = []
                    for source in sources:
                        if isinstance(source, str):
                            url = source.strip()
                            title = ""
                        else:
                            url = str(
                                _field(source, "url", "")
                                or _field(source, "link", "")
                            ).strip()
                            title = str(
                                _field(source, "title", "")
                                or _field(source, "page_title", "")
                                or _field(source, "name", "")
                            ).strip()
                        if not url.startswith(("https://", "http://")):
                            url = ""
                        if title and url:
                            source_labels.append(f"{title} — <{url}>")
                        elif title:
                            source_labels.append(title)
                        elif url:
                            source_labels.append(f"<{url}>")
                    if source_labels:
                        detail += " Sources: " + " · ".join(source_labels[:5])
                        if len(source_labels) > 5:
                            detail += f" · and {len(source_labels) - 5} more"
                    emit_progress(detail)

                stream_started = monotonic()
                event_stream = client.responses.create(**request)
                if debug_stream:
                    stage = os.path.basename(settings.get("prompt_file") or "request")
                    stream_label = f"[LLM SSE] {current_thread().name} {stage} {settings['model']}"
                    headers = event_stream.response.headers
                    tool_types = [_field(tool, "type") for tool in (request.get("tools") or [])]
                    effort = _field(request.get("reasoning"), "effort")
                    print(
                        f"{stream_label} +{monotonic() - stream_started:.3f}s "
                        f"headers content-type={headers.get('content-type', '-')} "
                        f"content-encoding={headers.get('content-encoding', 'identity')} "
                        f"tools={tool_types} reasoning_effort={effort}",
                        file=sys.stderr,
                        flush=True,
                    )
                for event in event_stream:
                    event_type = str(_field(event, "type", "") or "")
                    item = _field(event, "item")
                    item_type = _field(item, "type")
                    tool_key = event_tool_key(event, item)
                    if debug_stream:
                        label = f"{event_type} ({item_type})" if item_type else event_type
                        if label not in observed_events:
                            observed_events.add(label)
                            print(
                                f"{stream_label} +{monotonic() - stream_started:.3f}s {label}",
                                file=sys.stderr,
                                flush=True,
                            )
                    event_parts = event_type.split(".")
                    event_tool_type = (
                        event_parts[-2]
                        if len(event_parts) >= 3 and event_parts[0] == "response"
                        else ""
                    )
                    event_tool_status = event_parts[-1] if event_parts else ""

                    if event_type == "response.created":
                        emit_progress("Model response created.")
                    elif event_type == "response.queued":
                        emit_progress("Model response queued.")
                    elif event_type == "response.in_progress":
                        emit_progress("Model response in progress.")
                    elif event_type == "response.output_item.added":
                        if item_type == "web_search_call":
                            search_count += 1
                            query = extract_query(event, item)
                            message = f"Searching the web ({search_count})…"
                            if query:
                                message += f" Query: {query}"
                            emit_progress(message)
                            if tool_key is not None:
                                announced_tool_keys.add(tool_key)
                        elif item_type == "web_extractor_call":
                            extractor_count += 1
                            emit_progress(f"Reading source pages ({extractor_count})…")
                            if tool_key is not None:
                                announced_tool_keys.add(tool_key)
                        elif item_type == "reasoning" and not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Model reasoning started…")
                        elif item_type and item_type.endswith("_call"):
                            if tool_key is None or tool_key not in announced_tool_keys:
                                if tool_key is not None:
                                    announced_tool_keys.add(tool_key)
                                tool_name = str(
                                    _field(item, "name", "") or item_type
                                ).replace("_", " ")
                                emit_progress(f"Using {tool_name}…")
                    elif event_type == "response.output_item.done":
                        if item_type == "web_search_call":
                            if tool_key is None or tool_key not in completed_tool_keys:
                                if tool_key is not None:
                                    completed_tool_keys.add(tool_key)
                                emit_search_complete(event, item)
                        elif item_type == "web_extractor_call":
                            if tool_key is None or tool_key not in completed_tool_keys:
                                if tool_key is not None:
                                    completed_tool_keys.add(tool_key)
                                urls = extract_urls(event, item)
                                goal = str(_field(item, "goal", "") or "").strip()
                                detail = f"Source review complete ({len(urls)} pages)."
                                if goal:
                                    detail += f" Goal: {goal[:120]}"
                                valid_urls = []
                                for source in urls:
                                    url = (
                                        source
                                        if isinstance(source, str)
                                        else _field(source, "url")
                                        or _field(source, "link")
                                    )
                                    url = str(url or "").strip()
                                    if url.startswith(("https://", "http://")):
                                        valid_urls.append(url)
                                if valid_urls:
                                    detail += " Opened: " + " · ".join(
                                        f"<{url}>" for url in valid_urls[:5]
                                    )
                                    if len(valid_urls) > 5:
                                        detail += f" · and {len(valid_urls) - 5} more"
                                emit_progress(detail)
                        elif item_type == "reasoning":
                            if on_reasoning_summary_delta:
                                for index, part in enumerate(_field(item, "summary") or []):
                                    if _field(part, "type") == "summary_text" and (text := _field(part, "text")):
                                        if (tool_key, index) not in summary_parts_with_text:
                                            summary_parts_with_text.add((tool_key, index))
                                            on_reasoning_summary_delta(("\n\n" if index else "") + str(text))
                            if tool_key not in reasoning_items_with_text:
                                parts = _field(item, "summary") or _field(item, "content") or []
                                summary = "\n\n".join(
                                    text
                                    for part in parts
                                    if _field(part, "type") in {"summary_text", "reasoning_text"}
                                    and (text := _field(part, "text"))
                                )
                                if summary:
                                    reasoning_items_with_text.add(tool_key)
                                    emit_thinking(summary)
                        elif item_type and item_type.endswith("_call"):
                            if tool_key is None or tool_key not in completed_tool_keys:
                                if tool_key is not None:
                                    completed_tool_keys.add(tool_key)
                                tool_name = str(
                                    _field(item, "name", "") or item_type
                                ).replace("_", " ")
                                emit_progress(
                                    f"{tool_name.capitalize()} step complete."
                                )
                    elif event_tool_type == "web_search_call":
                        if event_tool_status in {"in_progress", "searching"}:
                            if tool_key is None or tool_key not in announced_tool_keys:
                                search_count += 1
                                query = extract_query(event, item)
                                message = f"Searching the web ({search_count})…"
                                if query:
                                    message += f" Query: {query}"
                                emit_progress(message)
                                if tool_key is not None:
                                    announced_tool_keys.add(tool_key)
                        elif event_tool_status in {"completed", "done"}:
                            if tool_key is None or tool_key not in completed_tool_keys:
                                emit_search_complete(event, item)
                    elif event_tool_type == "web_extractor_call":
                        if event_tool_status in {"in_progress", "extracting"}:
                            if tool_key is None or tool_key not in announced_tool_keys:
                                extractor_count += 1
                                emit_progress(f"Reading source pages ({extractor_count})…")
                                if tool_key is not None:
                                    announced_tool_keys.add(tool_key)
                        elif event_tool_status in {"completed", "done"}:
                            if tool_key is None or tool_key not in completed_tool_keys:
                                urls = extract_urls(event, item)
                                goal = str(_field(event, "goal", "") or "").strip()
                                detail = f"Source review complete ({len(urls)} pages)."
                                if goal:
                                    detail += f" Goal: {goal[:120]}"
                                emit_progress(detail)
                    elif event_type.startswith("response.") and event_type.endswith(".in_progress"):
                        generic_tool = event_type[len("response.") : -len(".in_progress")]
                        if generic_tool.endswith("_call") and (
                            tool_key is None or tool_key not in announced_tool_keys
                        ):
                            if tool_key is not None:
                                announced_tool_keys.add(tool_key)
                            emit_progress(f"Using {generic_tool.replace('_', ' ')}…")
                    elif event_type.startswith("response.") and event_type.endswith(".completed"):
                        generic_tool = event_type[len("response.") : -len(".completed")]
                        if generic_tool.endswith("_call") and (
                            tool_key is None or tool_key not in completed_tool_keys
                        ):
                            if tool_key is not None:
                                completed_tool_keys.add(tool_key)
                            emit_progress(
                                f"{generic_tool.replace('_', ' ').capitalize()} step complete."
                            )
                    elif event_type in {
                        "response.reasoning_text.delta",
                        "response.reasoning_summary_text.delta",
                        "response.reasoning_text.done",
                        "response.reasoning_summary_text.done",
                    }:
                        if not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Model reasoning started…")
                        part_index = _field(
                            event, "summary_index", _field(event, "content_index", 0)
                        )
                        reasoning_key = (tool_key, part_index)
                        delta = _field(event, "delta") or _field(event, "text") or ""
                        if on_reasoning_summary_delta and delta and event_type.startswith("response.reasoning_summary_text."):
                            if event_type.endswith(".delta") or reasoning_key not in summary_parts_with_text:
                                separator = "\n\n" if part_index and reasoning_key not in summary_parts_with_text else ""
                                summary_parts_with_text.add(reasoning_key)
                                on_reasoning_summary_delta(separator + str(delta))
                        if delta and (
                            event_type.endswith(".delta")
                            or reasoning_key not in reasoning_parts_with_text
                        ):
                            reasoning_parts_with_text.add(reasoning_key)
                            reasoning_items_with_text.add(tool_key)
                            emit_thinking(delta)
                    elif event_type == "response.output_item.delta":
                        delta = _field(event, "delta")
                        delta_type = _field(delta, "type")
                        delta_item_type = (
                            _field(event, "item_type")
                            or _field(_field(event, "item"), "type")
                        )
                        if delta_item_type == "reasoning" or delta_type in {
                            "reasoning_text",
                            "reasoning_summary_text",
                        }:
                            if not reasoning_status_sent:
                                reasoning_status_sent = True
                                emit_progress("Model reasoning started…")
                            thinking_delta = (
                                _field(delta, "text")
                                or _field(delta, "delta")
                                or (delta if isinstance(delta, str) else "")
                            )
                            if thinking_delta:
                                if on_reasoning_summary_delta and delta_type == "reasoning_summary_text":
                                    part_index = _field(event, "summary_index", 0)
                                    summary_key = (tool_key, part_index)
                                    separator = "\n\n" if part_index and summary_key not in summary_parts_with_text else ""
                                    summary_parts_with_text.add(summary_key)
                                    on_reasoning_summary_delta(separator + str(thinking_delta))
                                reasoning_parts_with_text.add((tool_key, 0))
                                reasoning_items_with_text.add(tool_key)
                                emit_thinking(thinking_delta)
                    elif event_type == "response.content_part.added":
                        part = _field(event, "part")
                        if (
                            _field(part, "type") in {"output_text", "text"}
                            and not answer_status_sent
                        ):
                            answer_status_sent = True
                            emit_progress("Generating the answer…")

                    if event_type in {
                        "response.output_text.delta",
                        "response.refusal.delta",
                    }:
                        delta = _field(event, "delta", "") or ""
                        if delta:
                            if not answer_status_sent:
                                answer_status_sent = True
                                emit_progress("Model started streaming output…")
                            text_parts.append(delta)
                            if on_text_delta:
                                on_text_delta(delta)
                    elif event_type == "response.output_text.done" and not text_parts:
                        final_text = _field(event, "text", "") or ""
                        if final_text:
                            text_parts.append(final_text)
                            if on_text_delta:
                                on_text_delta(final_text)
                    elif event_type == "error":
                        error = _field(event, "error", {}) or {}
                        error_message = (
                            _field(error, "message")
                            or _field(event, "message")
                            or "LLM stream error"
                        )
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
                        if debug_stream:
                            output_counts = Counter(
                                _field(output_item, "type", "unknown")
                                for output_item in (_field(response, "output") or [])
                            )
                            usage = _field(response, "usage")
                            reasoning_tokens = _field(
                                _field(usage, "output_tokens_details"), "reasoning_tokens"
                            )
                            tool_usage = _field(response, "tool_usage") or _field(
                                usage, "tool_usage"
                            )
                            search_usage = _field(tool_usage, "web_search")
                            search_requests = _field(
                                search_usage, "num_requests", _field(search_usage, "count")
                            )
                            print(
                                f"{stream_label} +{monotonic() - stream_started:.3f}s "
                                f"summary status={_field(response, 'status')} "
                                f"output_items={dict(output_counts)} "
                                f"reasoning_tokens={reasoning_tokens} search_requests={search_requests}",
                                file=sys.stderr,
                                flush=True,
                            )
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
                diagnostics = _empty_response_diagnostics(response, settings, api_type, request)
                if incomplete_reason == "max_output_tokens":
                    raise LLMOutputLimitError(f"LLM output limit reached ({diagnostics})")
                raise LLMResponseError(
                    "LLM response was not complete ("
                    f"{diagnostics})"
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
                finish_reason = None
                for chunk in client.chat.completions.create(**request):
                    choices = _field(chunk, "choices", []) or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta_content = _field(choice, "delta")
                    reasoning = _field(delta_content, "reasoning_content")
                    if reasoning:
                        if not reasoning_status_sent:
                            reasoning_status_sent = True
                            emit_progress("Reviewing retrieved information…")
                        emit_thinking(reasoning)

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
                        if on_text_delta:
                            on_text_delta(delta)
                    if reason := _field(choice, "finish_reason"):
                        finish_reason = reason
                    if reason == "tool_calls":
                        emit_progress("Tool step complete; continuing analysis…")
                response = None
                text = "".join(text_parts)
            else:
                response = client.chat.completions.create(**request)
                choice = response.choices[0]
                text = choice.message.content
                finish_reason = _field(choice, "finish_reason")
            if finish_reason == "length":
                diagnostics = _empty_response_diagnostics(response, settings, api_type, request)
                raise LLMOutputLimitError(f"LLM output limit reached ({diagnostics})")
        else:
            raise ValueError(f"Unsupported LLM api_type: {api_type!r}")

    if not text or not text.strip():
        raise LLMResponseError(
            "LLM response did not contain text ("
            f"{_empty_response_diagnostics(response, settings, api_type, request)})"
        )
    return text.strip()
