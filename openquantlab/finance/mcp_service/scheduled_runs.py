"""Read the latest run or follow a live writer in an allowlisted cron log."""

import asyncio
from collections import deque
from datetime import datetime
import os
from pathlib import Path
import re
import stat
from typing import Literal
from zoneinfo import ZoneInfo

import psutil
from pydantic import BaseModel

from finance.mcp_service.jobs import clean_cron_log_line
from finance.mcp_service.operations import CRON, STRATEGIES


ScheduledTask = Literal["cn_stock", "us_stock", "cn_proxy", "overseas_proxy", "cn_actions", "us_actions"]
ScheduledLog = Literal[
    "cn.log", "us.log", "proxy/cn_proxy.log", "proxy/overseas_proxy.log", "cn_actions.log", "us_actions.log",
]
LOG_NAMES: dict[ScheduledTask, ScheduledLog] = {
    "cn_stock": "cn.log",
    "us_stock": "us.log",
    "cn_proxy": "proxy/cn_proxy.log",
    "overseas_proxy": "proxy/overseas_proxy.log",
    "cn_actions": "cn_actions.log",
    "us_actions": "us_actions.log",
}
DATA_RUN_START = {
    "cn_proxy": "🇨🇳 中国大陆代理获取与测试",
    "overseas_proxy": "🌏 海外代理 IP 获取",
    "cn_actions": "[CN] 启动除权分红抓取任务",
    "us_actions": "[US] 启动除权分红抓取任务",
}
PROGRESS = re.compile(r"^doing task:\s*(\d{1,3})%")
DURATION = re.compile(r"\bTime:\s*(\d+:\d{2}:\d{2})")
REPORT = re.compile(r"^\[动态研判\] 报告邮件已发送：[^；\r\n]+ - (\d{4}-\d{2}-\d{2})[；;]")
COVERAGE = re.compile(r"^\[动态研判\] 第 \d+/\d+ 批结束；累计取得 (\d+)/(\d+) 只有效研判。")
ERROR = re.compile(r"^Traceback \(most recent call last\):|^(?:[\w.]*Error|Exception):")
LOG_PREFIX = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)? - [A-Z]+ - ")
PROXY_RESULT = re.compile(r"^(?:✅ 完成！|⚠️\s*)可用代理：(\d+) 个(?:（目标：(\d+)\s*个）)?$")
PROXY_SYNCED = re.compile(r"^(?:没有需要新增的代理|已成功将 \d+ 个新代理同步到 .+ 的开头)$")
ACTIONS_SAVED = re.compile(
    r"^✅ Batch \[(\d+)/(\d+)\] 成功落盘！总体股票进度: (\d+)/(\d+) "
)
ACTIONS_ALREADY_DONE = "所有股票除权分红数据均已抓取完成！"
ACTIONS_NO_WORK = "未检测到待处理的股票，任务终止。"
TAIL_BYTES = 128 * 1024


class ScheduledRunStatus(BaseModel):
    task: ScheduledTask
    source: ScheduledLog
    status: Literal["completed", "error_in_log", "unconfirmed", "unavailable"]
    log_updated_at: str | None = None
    report_date: str | None = None
    progress_percent: int | None = None
    elapsed: str | None = None
    evidence: list[str]


def scheduled_run_status(root: Path, task: ScheduledTask) -> ScheduledRunStatus:
    name = LOG_NAMES[task]
    result = ScheduledRunStatus(task=task, source=name, status="unavailable", evidence=[])
    try:
        descriptor = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as log:
            info = os.fstat(log.fileno())
            if not stat.S_ISREG(info.st_mode):
                return result
            start = max(0, info.st_size - TAIL_BYTES)
            log.seek(start)
            lines = log.read(TAIL_BYTES).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return result
    if start:
        lines = lines[1:]

    result.log_updated_at = datetime.fromtimestamp(info.st_mtime, ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    result.status = "unconfirmed"
    if task in STRATEGIES:
        return _strategy_status(lines, result)
    return _data_status(lines, result)


def _strategy_status(lines, result):
    latest_run = []
    for line in lines:
        if (match := PROGRESS.match(line)) and match[1] == "0":
            latest_run = []
        latest_run.append(line)

    progress_index = next((i for i in range(len(latest_run) - 1, -1, -1) if PROGRESS.match(latest_run[i])), -1)
    last_error = max((i for i, line in enumerate(latest_run) if ERROR.match(line)), default=-1)
    if 0 <= progress_index < last_error and PROGRESS.match(latest_run[progress_index])[1] == "100":
        latest_run = latest_run[progress_index + 1:]
        progress_index = -1
    if progress_index >= 0:
        progress = PROGRESS.match(latest_run[progress_index])
        result.progress_percent = int(progress[1])
        elapsed = DURATION.search(progress.string)
        if elapsed:
            result.elapsed = elapsed[1]
        result.evidence.append(f"任务进度记录：{result.progress_percent}%。")
    if last_error >= 0:
        result.evidence.append("日志中有异常记录。")
        result.status = "error_in_log"
    if result.progress_percent == 100 and progress_index > last_error:
        result.status = "completed"
    if match := next((m for line in reversed(latest_run) if (m := REPORT.match(line))), None):
        result.report_date = match[1]
        result.evidence.append(f"{result.report_date} 动态研判报告邮件已发送。")
    if match := next((m for line in reversed(latest_run) if (m := COVERAGE.match(line))), None):
        result.evidence.append(f"动态研判取得 {match[1]}/{match[2]} 只有效结果。")
    if any(line.startswith("[动态研判] 报告网页版本已更新：") for line in latest_run):
        result.evidence.append("动态研判报告网页已更新。")
    return result


def _data_completion(task, text):
    if task == "cn_proxy":
        return bool(PROXY_SYNCED.fullmatch(text))
    if task == "overseas_proxy":
        return bool(PROXY_RESULT.fullmatch(text))
    if match := ACTIONS_SAVED.match(text):
        batch, batches, saved, symbols = map(int, match.groups())
        return batch == batches and saved == symbols and symbols > 0
    return text == ACTIONS_ALREADY_DONE


def _data_status(lines, result):
    task = result.task
    latest_run = []
    for line in lines:
        text = LOG_PREFIX.sub("", line.strip())
        if text.startswith(DATA_RUN_START[task]):
            latest_run.clear()
        latest_run.append(text)

    for text in latest_run:
        if _data_completion(task, text):
            result.status = "completed"
        elif ERROR.match(text):
            result.status = "error_in_log"

    if result.status == "error_in_log":
        result.evidence.append("日志中有异常记录。")
    if task in ("cn_proxy", "overseas_proxy"):
        if match := next((m for text in reversed(latest_run) if (m := PROXY_RESULT.fullmatch(text))), None):
            result.evidence.append(f"代理池可用数量：{match[1]} 个。")
            if match[2]:
                result.evidence.append(f"未达到目标 {match[2]} 个。")
        if task == "cn_proxy" and result.status == "completed":
            result.evidence.append("可用代理同步步骤已完成。")
    elif ACTIONS_NO_WORK in latest_run:
        result.evidence.append("日志记录本次未检测到待处理的股票。")
    else:
        if match := next((m for text in reversed(latest_run) if (m := ACTIONS_SAVED.match(text))), None):
            saved, symbols = int(match[3]), int(match[4])
            if symbols > 0:
                result.progress_percent = min(100, saved * 100 // symbols)
            result.evidence.append(f"已落盘：{saved}/{symbols} 只股票。")
        elif result.status == "completed" and ACTIONS_ALREADY_DONE in latest_run:
            result.progress_percent = 100
            result.evidence.append("日志记录所有股票的除权分红数据均已抓取完成。")
    return result


def _same_file(path, info):
    try:
        return os.path.samestat(path.stat(), info)
    except OSError:
        return False


def _process_writes_log(process, info):
    proc = Path("/proc")
    if proc.is_dir():
        # Linux cron commonly redirects both stdout and stderr to this file.
        descriptors = proc / str(process.pid) / "fd"
        return any(_same_file(descriptors / str(fd), info) for fd in (1, 2))
    return any(opened.fd in (1, 2) and _same_file(Path(opened.path), info) for opened in process.open_files())


def _market_argument(args):
    market = None
    for index, arg in enumerate(args):
        if arg == "--market":
            market = args[index + 1] if index + 1 < len(args) else None
        elif arg.startswith("--market="):
            market = arg.split("=", 1)[1]
    return market


def _log_writers(script, info):
    writers = []
    for process in psutil.process_iter(("cmdline",)):
        try:
            args = process.info["cmdline"]
            if not args or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", Path(args[0]).name):
                continue
            entry_index = next((i for i in range(1, len(args)) if not args[i].startswith("-")), None)
            if entry_index is None:
                continue
            entry = Path(args[entry_index])
            if entry.name != script.name:
                continue
            if not entry.is_absolute():
                entry = Path(process.cwd()) / entry
            if entry.resolve() == script and _process_writes_log(process, info):
                writers.append((psutil.Process(process.pid), _market_argument(args[entry_index + 1:])))
        except (psutil.Error, OSError):
            continue
    return writers


def _writer_still_holds_log(process, info):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE and _process_writes_log(process, info)
    except psutil.Error:
        return False


def _open_log(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        log = os.fdopen(descriptor, "rb", buffering=0)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
        log.close()
        return None
    return log


async def follow_scheduled_log(root: Path, task: ScheduledTask, *, stream_deltas=False):
    """Follow new output from the current writer, stopping when that run ends."""
    source = LOG_NAMES[task]
    base = {"task": task, "source": source}
    log = _open_log(root / source)
    if log is None:
        yield {**base, "status": "unavailable", "error": "The scheduled execution log is unavailable."}
        return

    with log:
        relative_script, market = CRON[task]
        script = (root / relative_script).resolve()
        strategy = task in STRATEGIES
        identity = os.fstat(log.fileno())
        offset = identity.st_size

        # A checkpoint detects copy-truncation even if the file regrows between reads.
        def checkpoint(position):
            length = min(position, 64)
            return os.pread(log.fileno(), length, position - length)

        anchor = checkpoint(offset)
        try:
            writers = await asyncio.to_thread(_log_writers, script, identity)
        except OSError:
            yield {**base, "status": "unavailable", "error": "Could not inspect scheduled processes."}
            return
        if not writers or (len(writers) == 1 and market and writers[0][1] != market):
            yield {**base, "status": "not_running", "error": "No active scheduled run is writing to this log."}
            return
        if len(writers) != 1:
            yield {**base, "status": "unconfirmed", "error": "More than one run is writing to this log."}
            return
        writer, _ = writers[0]
        discard_partial = bool(anchor and not anchor.endswith((b"\r", b"\n")))
        recent = deque(maxlen=24)
        pending_lines = []
        partial = b""
        last_marker = None
        saw_progress = False
        saw_start = False
        no_work = False

        def add_line(line):
            nonlocal last_marker, saw_progress, saw_start, no_work
            text = line.decode("utf-8", errors="replace").strip()
            message = LOG_PREFIX.sub("", text)
            if strategy and (marker := PROGRESS.match(message)):
                progress = int(marker[1])
                if progress == 0 and (saw_progress or last_marker == "done"):
                    return False
                if progress > 0:
                    saw_progress = True
                if progress == 100:
                    last_marker = "done"
            elif not strategy and message.startswith(DATA_RUN_START[task]):
                if saw_start or last_marker:
                    return False
                saw_start = True
            elif ERROR.match(message):
                last_marker = "failed"
            elif not strategy and _data_completion(task, message):
                last_marker = "done"
            elif not strategy and message == ACTIONS_NO_WORK:
                no_work = True
            scrubbed = clean_cron_log_line(text)
            if scrubbed and (not recent or recent[-1] != scrubbed):
                recent.append(scrubbed)
                if stream_deltas:
                    pending_lines.append(scrubbed)
            return True

        def snapshot(status, error=None):
            state = {**base, "status": status}
            lines = pending_lines if stream_deltas else recent
            if lines:
                state["cron_log"] = {"offset": offset, "text": "\n".join(lines)}
                pending_lines.clear()
            if error:
                state["error"] = error
            return state

        def interrupted(reason, active):
            if last_marker == "done" and (strategy or not active):
                return snapshot("done")
            return snapshot("failed" if last_marker == "failed" else "unconfirmed", reason)

        def poll():
            nonlocal offset, anchor, partial, discard_partial
            active = _writer_still_holds_log(writer, identity)
            # Capture the final bytes after the writer exits, before checking for a replacement.
            end = os.fstat(log.fileno()).st_size
            current = _log_writers(script, identity)
            if any(process != writer for process, _ in current):
                return interrupted("This run's log now has a different writer.", active)
            if end < offset or checkpoint(offset) != anchor:
                return interrupted("The log was truncated during this run.", active)
            read_until = min(end, offset + TAIL_BYTES) if stream_deltas else end
            while offset < read_until:
                chunk = os.pread(log.fileno(), min(read_until - offset, TAIL_BYTES), offset)
                if not chunk or checkpoint(offset) != anchor:
                    return interrupted("The log was truncated during this run.", active)
                offset += len(chunk)
                anchor = checkpoint(offset)
                lines = (partial + chunk).splitlines(keepends=True)
                partial = b""
                if lines and not lines[-1].endswith((b"\r", b"\n")):
                    partial = lines.pop()
                if discard_partial and lines:
                    lines = lines[1:]
                    discard_partial = False
                if len(partial) > TAIL_BYTES:
                    partial = b""
                    discard_partial = True
                for line in lines:
                    if not add_line(line):
                        return interrupted("A new run began in this log.", active)
                    # pbar.finish() is the last statement of both strategy
                    # scripts. Once the writer exits, it bounds the final read.
                    if strategy and not active and last_marker == "done":
                        return snapshot("done")
            if active or offset < end:
                return snapshot("running")
            if partial and not discard_partial:
                add_line(partial)
            if last_marker == "done":
                return snapshot("done")
            if last_marker == "failed":
                return snapshot("failed", "The scheduled process exited after an error was logged.")
            if no_work:
                return snapshot("unconfirmed", "The log reports no stocks to process.")
            return snapshot("unconfirmed", "The scheduled process exited without a completion or error marker.")

        previous = snapshot("running")
        yield previous
        while True:
            try:
                state = await asyncio.to_thread(poll)
            except OSError:
                state = snapshot("unavailable", "The scheduled execution log could not be read.")
            if state != previous:
                yield state
                previous = state
            if state["status"] != "running":
                return
            await asyncio.sleep(1)
