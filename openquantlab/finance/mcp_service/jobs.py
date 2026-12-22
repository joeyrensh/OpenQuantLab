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

from finance.utility.app_config import get_positive_config_int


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


ANALYSIS_PREVIEW_LIMIT = 50_000
ANALYSIS_THINKING_LIMIT = 12_000


def configured_job_capacities():
    return {
        "analysis": get_positive_config_int("mcp", "analysis_concurrency", 2),
        "cron": get_positive_config_int("mcp", "cron_concurrency", 1),
    }


class Jobs:
    def __init__(self, directory: Path, *, capacities: dict[str, int] | None = None):
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.instance = uuid4().hex
        resolved = capacities or configured_job_capacities()
        self.capacities = {
            kind: max(1, int(resolved.get(kind, 1)))
            for kind in ("analysis", "cron")
        }
        self.executor = ThreadPoolExecutor(
            max_workers=sum(self.capacities.values()),
            thread_name_prefix="openquant-mcp",
        )
        self.slots = {
            kind: threading.BoundedSemaphore(limit)
            for kind, limit in self.capacities.items()
        }

    def start(self, kind, owner, operation, *, stream_output=False):
        if not self.slots[kind].acquire(blocking=False):
            limit = self.capacities[kind]
            raise ValueError(
                f"Another {kind} job is running"
                if limit == 1
                else f"Maximum concurrent {kind} jobs ({limit}) are already running"
            )
        job_id = uuid4().hex
        path = self.directory / f"{job_id}.json"
        state = {"job_id": job_id, "kind": kind, "owner": owner, "status": "queued",
                 "progress": [], "instance": self.instance}
        last_stream_at = {}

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
            if full or now - last_stream_at.get(channel, 0) >= 0.35:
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
                state["error"] = str(exc)[:350] if isinstance(exc, ValueError) else f"{type(exc).__name__}; see service journal"
            finally:
                try:
                    state.pop("analysis_preview", None)
                    state.pop("analysis_reasoning", None)
                    state.pop("analysis_thinking", None)
                    publish()
                finally:
                    self.slots[kind].release()

        try:
            cutoff = time.time() - 86400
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
