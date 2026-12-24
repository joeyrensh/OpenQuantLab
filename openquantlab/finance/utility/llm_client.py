"""Shared configuration and request helpers for LLM-backed features."""

import copy
from dataclasses import dataclass, field
import json
import os
import sys
from collections import Counter
from threading import current_thread
from time import monotonic
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from openai import OpenAI

from finance import FINANCE_ROOT
from finance.utility.app_config import APP_CONFIG_PATH, load_app_config


LLM_CONFIG_PATH = APP_CONFIG_PATH


class LLMResponseError(ValueError):
    """An API response that cannot be used as a complete model answer."""

    def __init__(self, message, retryable=True):
        super().__init__(message)
        self.retryable = retryable


class LLMOutputLimitError(LLMResponseError):
    """The model exhausted its output budget before completing the answer."""

    def __init__(self, message):
        super().__init__(message, retryable=False)


class LLMConfigurationError(RuntimeError):
    """This server cannot reach the model because of its own settings.

    The message names the environment variable or provider an operator has to
    fix, so it is safe — and far more useful — to show the signed-in reader than
    a blanket "see service journal".
    """


@dataclass(frozen=True)
class ToolCall:
    """Provider-neutral representation of one model-emitted function call."""

    id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class ToolTurnResult:
    """Normalized result of one multi-turn tool-calling round."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    reasoning_summary: str = ""


def _load_config():
    return load_app_config(LLM_CONFIG_PATH)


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
        raise LLMConfigurationError(
            f"LLM provider {settings.get('provider_name')!r} has no api_key_env configured"
        )

    load_dotenv()
    settings["api_key"] = os.getenv(api_key_env)
    if not settings["api_key"]:
        raise LLMConfigurationError(f"Missing API key in environment variable {api_key_env}")
    return settings


def classify_llm_failure(exc):
    """Name the operator-level reason behind a failed model request.

    Returns ``"credentials"`` (the configured key is refused), ``"quota"`` (budget or
    rate limit spent), ``"unreachable"`` (the endpoint never answered), or ``None``
    when the failure is not one the reader can act on. Callers keep their generic
    wording for ``None``; the other three deserve their own message.
    """
    names = {kind.__name__ for kind in type(exc).__mro__}
    if names & {"AuthenticationError", "PermissionDeniedError"}:
        return "credentials"
    if "RateLimitError" in names:
        return "quota"
    if names & {"APIConnectionError", "APITimeoutError"}:
        return "unreachable"
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return "credentials"
    if status == 429:
        return "quota"
    if status in (408, 500, 502, 503, 504) or isinstance(exc, (httpx.TransportError, OSError)):
        return "unreachable"
    text = str(exc).lower()
    if any(marker in text for marker in ("insufficient_quota", "insufficient quota",
                                         "quota", "credit", "billing", "arrearage")):
        return "quota"
    if any(marker in text for marker in ("api key", "unauthorized", "authentication",
                                         "invalid access token")):
        return "credentials"
    return None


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


def _parse_tool_arguments(raw_arguments, tool_name):
    if raw_arguments is None or raw_arguments == "":
        return {}
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if isinstance(raw_arguments, str):
        text = raw_arguments.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise LLMResponseError(
                f"Model emitted invalid JSON arguments for tool {tool_name!r}: {text[:200]}"
            ) from exc
        if isinstance(parsed, dict):
            return parsed
    raise LLMResponseError(f"Tool arguments for {tool_name!r} must decode to a JSON object.")


def _clean_tool_parameters(schema):
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    cleaned = dict(schema)
    cleaned.setdefault("type", "object")
    cleaned.setdefault("properties", {})
    return cleaned


def _resolve_tool_call_mode(settings, api_type):
    explicit = str(settings.get("tool_call_mode", "") or "").strip().lower()
    if explicit in {"native", "json_envelope"}:
        return explicit
    if explicit and explicit != "auto":
        raise ValueError(f"Unsupported tool_call_mode: {explicit!r}")
    capabilities = (settings.get("capabilities") or {}).get(api_type, {}) or {}
    allowlist = capabilities.get("tool_call_models")
    if allowlist is not None:
        model = settings.get("model")
        return "native" if (model in allowlist or "*" in allowlist) else "json_envelope"
    if "tool_calling" in capabilities:
        return "native" if capabilities["tool_calling"] else "json_envelope"
    return "native"


def _format_native_tools(tools, api_type):
    formatted = []
    for tool in tools or ():
        name = tool["name"]
        description = tool.get("description") or ""
        parameters = _clean_tool_parameters(tool.get("schema") or tool.get("inputSchema") or tool.get("parameters"))
        if api_type == "responses":
            formatted.append({
                "type": "function",
                "name": name,
                "description": description,
                "parameters": parameters,
                "strict": False,
            })
        else:
            formatted.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": parameters,
                },
            })
    return formatted


def _format_responses_input(messages):
    items = []
    for msg in messages:
        role = msg["role"]
        if role in {"system", "developer", "user"}:
            items.append({"role": role, "content": str(msg.get("content") or "")})
        elif role == "assistant":
            if content := str(msg.get("content") or "").strip():
                items.append({"role": "assistant", "content": content})
            for call in msg.get("tool_calls") or ():
                args = call.arguments if isinstance(call, ToolCall) else call.get("arguments", {})
                call_id = call.id if isinstance(call, ToolCall) else call["id"]
                name = call.name if isinstance(call, ToolCall) else call["name"]
                items.append({
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                })
        elif role == "tool":
            output = msg.get("content", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            items.append({
                "type": "function_call_output",
                "call_id": msg["tool_call_id"],
                "output": output,
            })
    return items


def _format_chat_messages(messages):
    items = []
    for msg in messages:
        role = msg["role"]
        if role in {"system", "developer", "user"}:
            mapped_role = "system" if role == "developer" else role
            items.append({"role": mapped_role, "content": str(msg.get("content") or "")})
        elif role == "assistant":
            entry = {"role": "assistant", "content": msg.get("content") or None}
            raw_calls = msg.get("tool_calls") or ()
            if raw_calls:
                entry["tool_calls"] = [
                    {
                        "id": call.id if isinstance(call, ToolCall) else call["id"],
                        "type": "function",
                        "function": {
                            "name": call.name if isinstance(call, ToolCall) else call["name"],
                            "arguments": json.dumps(
                                call.arguments if isinstance(call, ToolCall) else call.get("arguments", {}),
                                ensure_ascii=False,
                            ),
                        },
                    }
                    for call in raw_calls
                ]
            items.append(entry)
        elif role == "tool":
            output = msg.get("content", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            items.append({
                "role": "tool",
                "tool_call_id": msg["tool_call_id"],
                "content": output,
            })
    return items


def _request_json_envelope_turn(settings, messages, tools, *, on_reasoning_summary=None):
    """Fallback tool-calling adapter using plain JSON output for models without native tool support."""
    envelope_schema = {
        "type": "object",
        "properties": {
            "thought": {"type": "string"},
            "reply": {"type": "string"},
            "tool_calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "arguments": {"type": "object"},
                    },
                    "required": ["name", "arguments"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["thought", "reply", "tool_calls"],
        "additionalProperties": False,
    }
    tool_catalog = [
        {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "parameters": _clean_tool_parameters(
                tool.get("schema") or tool.get("inputSchema") or tool.get("parameters")
            ),
        }
        for tool in (tools or ())
    ]
    transcript = []
    for msg in messages:
        role = msg["role"]
        if role in {"system", "developer"}:
            transcript.append(f"[SYSTEM]\n{msg.get('content') or ''}")
        elif role == "user":
            transcript.append(f"[USER]\n{msg.get('content') or ''}")
        elif role == "assistant":
            calls = [
                {
                    "id": c.id if isinstance(c, ToolCall) else c["id"],
                    "name": c.name if isinstance(c, ToolCall) else c["name"],
                    "arguments": c.arguments if isinstance(c, ToolCall) else c.get("arguments", {}),
                }
                for c in (msg.get("tool_calls") or ())
            ]
            transcript.append(
                "[ASSISTANT]\n" + json.dumps({"reply": msg.get("content") or "", "tool_calls": calls}, ensure_ascii=False)
            )
        elif role == "tool":
            output = msg.get("content", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            transcript.append(f"[TOOL RESULT id={msg['tool_call_id']}]\n{output}")

    envelope_prompt = (
        "You are operating in JSON tool-envelope mode.\n"
        "Available tools:\n"
        f"{json.dumps(tool_catalog, ensure_ascii=False)}\n\n"
        "Conversation:\n"
        + "\n\n".join(transcript)
        + "\n\nReturn a single JSON object with keys `thought` (brief user-safe summary), "
        "`reply` (assistant message when not calling tools or alongside results), and "
        "`tool_calls` (array of `{\"name\": ..., \"arguments\": {...}}`)."
    )
    configured = copy.deepcopy(settings)
    configured["tools"] = []
    configured, mode = configure_structured_output(configured, envelope_schema)
    if mode in {"disabled", "unsupported-by-provider", "unsupported-api"}:
        # Try json_object if supported by provider, otherwise plain text JSON.
        fallback_cfg = copy.deepcopy(configured)
        fallback_cfg["structured_output"] = {"mode": "auto"}
        capabilities = (fallback_cfg.get("capabilities") or {}).get(fallback_cfg.get("api_type", "responses"), {}) or {}
        if fallback_cfg.get("model") in (capabilities.get("json_object_models") or ()):
            fallback_cfg["structured_output"] = {"mode": "json_object"}
            configured, _ = configure_structured_output(fallback_cfg)

    summary_parts = []

    def collect_summary(delta):
        summary_parts.append(str(delta))
        if on_reasoning_summary:
            on_reasoning_summary("".join(summary_parts))

    raw = request_llm(
        configured,
        envelope_prompt,
        on_reasoning_summary_delta=collect_summary if on_reasoning_summary else None,
    ).strip()
    if raw.startswith("```"):
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise LLMResponseError(f"Model did not return valid JSON tool envelope: {raw[:240]}") from exc
    if not isinstance(parsed, dict):
        raise LLMResponseError("Tool envelope must be a JSON object.")
    thought = str(parsed.get("thought") or "").strip()
    if thought and on_reasoning_summary and not summary_parts:
        on_reasoning_summary(thought)
    calls = []
    for index, entry in enumerate(parsed.get("tool_calls") or ()):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise LLMResponseError("Invalid tool_calls entry in JSON tool envelope.")
        calls.append(ToolCall(
            id=f"call_{uuid4().hex[:16]}_{index}",
            name=entry["name"],
            arguments=_parse_tool_arguments(entry.get("arguments"), entry["name"]),
        ))
    return ToolTurnResult(
        text=str(parsed.get("reply") or "").strip(),
        tool_calls=tuple(calls),
        reasoning_summary="".join(summary_parts).strip() or thought,
    )


def request_tool_turn(
    settings,
    messages,
    tools=(),
    *,
    on_reasoning_summary=None,
    on_tool_call=None,
):
    """Execute one model turn with MCP-compatible tool definitions across providers.

    Supports native function calling on both OpenAI/Alibaba `responses` and
    `chat_completions` APIs, plus an automatic `json_envelope` mode for models
    that do not support native tool calling.
    """
    api_type = settings.get("api_type", "responses")
    if api_type not in {"responses", "chat_completions"}:
        raise ValueError(f"Unsupported LLM api_type: {api_type!r}")

    mode = _resolve_tool_call_mode(settings, api_type)
    if mode == "json_envelope":
        return _request_json_envelope_turn(
            settings, messages, tools, on_reasoning_summary=on_reasoning_summary,
        )

    timeout = float(settings.get("timeout_seconds", 120))
    client_kwargs = {
        "api_key": settings["api_key"],
        "max_retries": int(settings.get("sdk_max_retries", 2)),
    }
    if settings.get("base_url"):
        client_kwargs["base_url"] = settings["base_url"]

    native_tools = _format_native_tools(tools, api_type)
    request_params = copy.deepcopy(settings.get("request_params") or {})
    # Ensure structured text formats from unrelated features do not block tool calls.
    if isinstance(request_params.get("text"), dict):
        request_params["text"].pop("format", None)
        if not request_params["text"]:
            request_params.pop("text", None)
    request_params.pop("response_format", None)

    with httpx.Client(timeout=timeout) as http_client:
        client_kwargs["http_client"] = http_client
        client = OpenAI(**client_kwargs)

        if api_type == "responses":
            request = {
                "model": settings["model"],
                "input": _format_responses_input(messages),
                "max_output_tokens": int(settings["max_output_tokens"]),
            }
            if native_tools:
                request["tools"] = native_tools
            if settings.get("extra_body"):
                request["extra_body"] = copy.deepcopy(settings["extra_body"])
            request.update(request_params)

            response = client.responses.create(**request)
            response_status = _field(response, "status")
            if response_status and response_status != "completed":
                incomplete_reason = _field(_field(response, "incomplete_details"), "reason")
                diagnostics = _empty_response_diagnostics(response, settings, api_type, request)
                if incomplete_reason == "max_output_tokens":
                    raise LLMOutputLimitError(f"LLM output limit reached ({diagnostics})")
                raise LLMResponseError(f"LLM response was not complete ({diagnostics})")

            text_parts = []
            summary_parts = []
            calls = []
            for item in _field(response, "output", []) or []:
                item_type = _field(item, "type")
                if item_type == "function_call":
                    name = _field(item, "name") or ""
                    call_id = _field(item, "call_id") or _field(item, "id") or f"call_{uuid4().hex[:16]}"
                    args = _parse_tool_arguments(_field(item, "arguments"), name)
                    call = ToolCall(id=str(call_id), name=str(name), arguments=args)
                    calls.append(call)
                    if on_tool_call:
                        on_tool_call(call)
                elif item_type == "reasoning":
                    for part in _field(item, "summary") or ():
                        if _field(part, "type") == "summary_text" and (summary_text := _field(part, "text")):
                            summary_parts.append(str(summary_text))
                elif item_type == "message":
                    for part in _field(item, "content") or ():
                        if _field(part, "type") in {"output_text", "text"} and (part_text := _field(part, "text")):
                            text_parts.append(str(part_text))

            text = "".join(text_parts).strip() or (getattr(response, "output_text", None) or "").strip()
            summary = "\n\n".join(summary_parts).strip()
            if summary and on_reasoning_summary:
                on_reasoning_summary(summary)
            if not text and not calls:
                raise LLMResponseError(
                    "LLM response contained neither text nor tool calls ("
                    f"{_empty_response_diagnostics(response, settings, api_type, request)})"
                )
            return ToolTurnResult(text=text, tool_calls=tuple(calls), reasoning_summary=summary)

        request = {
            "model": settings["model"],
            "messages": _format_chat_messages(messages),
            "max_tokens": int(settings["max_output_tokens"]),
        }
        if native_tools:
            request["tools"] = native_tools
        if settings.get("extra_body"):
            request["extra_body"] = copy.deepcopy(settings["extra_body"])
        request.update(request_params)
        # Strip Responses-only `reasoning` dict if switching a provider to chat_completions.
        request.pop("reasoning", None)

        response = client.chat.completions.create(**request)
        choices = _field(response, "choices") or []
        if not choices:
            raise LLMResponseError(
                "LLM response contained no choices ("
                f"{_empty_response_diagnostics(response, settings, api_type, request)})"
            )
        choice = choices[0]
        finish_reason = _field(choice, "finish_reason")
        if finish_reason == "length":
            diagnostics = _empty_response_diagnostics(response, settings, api_type, request)
            raise LLMOutputLimitError(f"LLM output limit reached ({diagnostics})")

        message = _field(choice, "message")
        text = (_field(message, "content") or "").strip()
        reasoning = (_field(message, "reasoning_content") or "").strip()
        if reasoning and on_reasoning_summary:
            on_reasoning_summary(reasoning)
        calls = []
        for index, raw_call in enumerate(_field(message, "tool_calls") or ()):
            fn = _field(raw_call, "function") or {}
            name = _field(fn, "name") or ""
            call_id = _field(raw_call, "id") or f"call_{uuid4().hex[:16]}_{index}"
            call = ToolCall(
                id=str(call_id),
                name=str(name),
                arguments=_parse_tool_arguments(_field(fn, "arguments"), name),
            )
            calls.append(call)
            if on_tool_call:
                on_tool_call(call)
        if not text and not calls:
            raise LLMResponseError(
                "LLM response contained neither text nor tool calls ("
                f"{_empty_response_diagnostics(response, settings, api_type, request)})"
            )
        return ToolTurnResult(text=text, tool_calls=tuple(calls), reasoning_summary=reasoning)
