"""Keep long-running MCP operations off the HTTP request thread."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from uuid import uuid4

from finance.utility.app_config import get_positive_config_int, get_task_limits


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CREDENTIAL = re.compile(
    r"""["']?\b(?:authorization|password|secret|api[_ -]?key|(?:access[_ -]?)?token|cookie)\b["']?\s*[:=]"""
    r"|\bBearer\s+\S+|://[^/\s@]+@",
    re.IGNORECASE,
)


def clean_cron_log_line(line):
    line = _ANSI_ESCAPE.sub("", line)
    if _CREDENTIAL.search(line):
        return ""
    return re.sub(r"[\x00-\x1f\x7f]|[▏▎▍▌▋▊▉█━─]{4,}", "", line).strip()[:320]


def cron_log_tail(path):
    try:
        with path.open("rb") as log:
            end = log.seek(0, os.SEEK_END)
            start = log.seek(max(0, end - 16_384))
            lines = log.read(end - start).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None

    if start:
        lines = lines[1:]
    output = []
    for line in lines:
        line = clean_cron_log_line(line)
        if line and (not output or line != output[-1]):
            output.append(line)
    return {"offset": end, "text": "\n".join(output[-24:])}


ANALYSIS_PREVIEW_LIMIT = get_positive_config_int("chat_limits", "analysis_preview_limit", 50_000)
ANALYSIS_THINKING_LIMIT = get_positive_config_int("chat_limits", "analysis_thinking_limit", 12_000)
# Receipt retention MUST track the Dash-side window (retention.submission_record_seconds) so the
# two services never diverge on how long a submission/receipt is remembered. It was a bare 86400.
SUBMISSION_RETENTION_SECONDS = get_positive_config_int("retention", "submission_record_seconds", 86400)
# How often a running job flushes its streamed preview/thinking onto the task card.
STREAM_FLUSH_INTERVAL_SECONDS = 0.35

# A job runs on a worker thread, so whoever reads the task card later only ever sees
# this one string. Errors written for that reader are passed through; everything else
# stays in the service journal so an internal fault never leaks into the browser.
DISPLAYABLE_ERROR_TYPES = frozenset({
    "ValueError", "LLMResponseError", "LLMOutputLimitError", "LLMConfigurationError",
    "OpenAIError", "APIError", "APIStatusError", "APIConnectionError",
    "APITimeoutError", "AuthenticationError", "PermissionDeniedError", "RateLimitError",
    "BadRequestError", "NotFoundError", "UnprocessableEntityError",
    "APIResponseValidationError",
})
ERROR_MESSAGE_LIMIT = get_positive_config_int("chat_limits", "error_message_limit", 350)
# Key material must never travel into a task card: a long opaque token, or an
# OpenAI-style secret, is replaced even when the surrounding text is displayable.
_OPAQUE = re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}|\b[A-Za-z0-9+/]{40,}={0,2}")


def displayable_error(exc):
    """Return the caller-facing message for a failure, or None to redact it."""
    if not any(kind.__name__ in DISPLAYABLE_ERROR_TYPES for kind in type(exc).__mro__):
        return None
    message = _CREDENTIAL.sub("[redacted]", str(exc))
    message = _OPAQUE.sub("[redacted]", message).strip()
    return message[:ERROR_MESSAGE_LIMIT] or None


def configured_job_capacities():
    """Server-wide ceilings per job kind.

    ``analysis`` is the global ceiling shared by every account; the per-account
    ceiling is enforced on top of it through the task quota, and both are read from
    the one ``tasks`` section so Dash and MCP cannot diverge.
    """
    limits = get_task_limits()
    return {"analysis": limits["global_concurrency"], "cron": limits["cron_concurrency"]}


_UNSET = object()


class Jobs:
    def __init__(self, directory: Path, *, capacities: dict[str, int] | None = None, quota=_UNSET):
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.instance = uuid4().hex
        resolved = capacities or configured_job_capacities()
        self.capacities = {
            kind: max(1, int(resolved.get(kind, 1)))
            for kind in ("analysis", "cron")
        }
        self.per_account_limit = get_task_limits()["per_account_concurrency"]
        self.executor = ThreadPoolExecutor(
            max_workers=sum(self.capacities.values()),
            thread_name_prefix="openquant-mcp",
        )
        self.slots = {
            kind: threading.BoundedSemaphore(limit)
            for kind, limit in self.capacities.items()
        }
        # Resolved on first use: importing the MCP server should not pay for the
        # account database, and tests can pass quota=None to skip the account ceiling.
        self._quota = quota

    @property
    def quota(self):
        if self._quota is _UNSET:
            from finance.dashreport.chat_state import ChatState

            self._quota = ChatState()
        return self._quota

    def start(self, kind, account, operation, *, stream_output=False):
        """Refuse an account over its own ceiling, then the server over its global one.

        Neither limit can be widened by another browser, device, tab or by choosing
        the Dash page instead of MCP: the account ceiling is shared with backtests in
        the task quota, and the global ceiling lives on this single MCP process.

        ``cron`` is exempt from the per-account quota. A scheduled rerun is serial by
        design and already guarded against concurrent batch or backtest work.
        """
        job_id = uuid4().hex
        path = self.directory / f"{job_id}.json"
        state = {"job_id": job_id, "kind": kind, "owner": account, "status": "queued",
                 "progress": [], "instance": self.instance}
        last_stream_at = {}
        held = False

        if kind == "analysis" and account and self.quota is not None:
            claim = self.quota.reserve_task(
                account, job_id, "analysis", limit=self.per_account_limit,
            )
            if not claim["reserved"]:
                raise ValueError(
                    f"This account already has {claim['active']} task(s) running "
                    f"(limit {claim['limit']}, shared with backtests); retry when one finishes"
                )
            held = True

        if not self.slots[kind].acquire(blocking=False):
            if held:
                self.quota.release_task(job_id)
            limit = self.capacities[kind]
            raise ValueError(
                f"Another {kind} job is running"
                if limit == 1
                else f"Maximum concurrent {kind} jobs ({limit}) are already running"
            )

        def publish():
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps(state, ensure_ascii=False, allow_nan=False), encoding="utf-8")
            pending.replace(path)

        def progress(message):
            if message:
                state["progress"] = (state["progress"] + [str(message)[:1200]])[-30:]
                publish()

        def publish_stream(channel, *, full=False):
            now = time.monotonic()
            if full or now - last_stream_at.get(channel, 0) >= STREAM_FLUSH_INTERVAL_SECONDS:
                publish()
                last_stream_at[channel] = now

        def text_delta(delta):
            preview = state.get("analysis_preview", "")
            if not delta or len(preview) >= ANALYSIS_PREVIEW_LIMIT:
                return
            preview = (preview + delta)[:ANALYSIS_PREVIEW_LIMIT]
            state["analysis_preview"] = preview
            publish_stream("preview", full=len(preview) == ANALYSIS_PREVIEW_LIMIT)

        def reasoning_delta(phase, delta):
            if not delta:
                return
            summaries = state.setdefault("analysis_reasoning", {})
            summaries[phase] = (summaries.get(phase, "") + delta)[-4_000:]
            publish_stream(phase)

        def thinking_delta(delta):
            if not delta:
                return
            thinking = (state.get("analysis_thinking", "") + str(delta))[-ANALYSIS_THINKING_LIMIT:]
            state["analysis_thinking"] = thinking
            publish_stream("thinking")

        def run():
            try:
                state["status"] = "running"
                publish()
                state["result"] = (
                    operation(job_id, progress, text_delta, reasoning_delta, thinking_delta)
                    if stream_output else operation(job_id, progress)
                )
                state["status"] = "done"
            except Exception as exc:
                logging.getLogger(__name__).exception("%s job failed: %s", kind, job_id)
                state["status"] = "failed"
                state["error"] = displayable_error(exc) or f"{type(exc).__name__}; see service journal"
            finally:
                try:
                    state.pop("analysis_preview", None)
                    state.pop("analysis_reasoning", None)
                    state.pop("analysis_thinking", None)
                    publish()
                finally:
                    self.slots[kind].release()
                    if held:
                        # Releasing the account slot is best effort: a quota failure
                        # must not mask the finished job's outcome.
                        try:
                            self.quota.release_task(job_id)
                        except Exception:
                            logging.getLogger(__name__).exception(
                                "Could not release the task quota for %s", job_id,
                            )

        try:
            cutoff = time.time() - SUBMISSION_RETENTION_SECONDS
            for saved in self.directory.iterdir():
                if saved.is_file() and saved.suffix in {".log", ".json", ".tmp"}:
                    try:
                        if saved.stat().st_mtime < cutoff:
                            saved.unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
            publish()
            self.executor.submit(run)
        except Exception:
            self.slots[kind].release()
            if held:
                # A job that never reached the pool must not keep its account slot.
                self.quota.release_task(job_id)
            raise
        return {"job_id": job_id, "kind": kind, "status": "queued"}

    async def watch(self, job_id, owner, *, include_cron_log=False):
        from finance.utility.task_stream import stream_state

        filenames = {f"{job_id}.json"}
        if include_cron_log:
            filenames.add(f"{job_id}.log")
        async for state in stream_state(
            self.directory, partial(self.get, job_id, owner, include_cron_log=include_cron_log),
            active={"queued", "running"}, matches=lambda path: Path(path).name in filenames,
        ):
            yield state

    def get(self, job_id, owner, *, include_cron_log=False):
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise ValueError("Invalid job ID")
        try:
            result = json.loads((self.directory / f"{job_id}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"status": "not_found"}
        if result.pop("owner") != owner:
            return {"status": "not_found"}
        if result.pop("instance") != self.instance and result["status"] in ("queued", "running"):
            result["status"] = "failed"
            result["error"] = "Service restarted before the job completed"
        if include_cron_log and result["kind"] == "cron":
            tail = cron_log_tail(self.directory / f"{job_id}.log")
            if tail is not None:
                result["cron_log"] = tail
        return result
