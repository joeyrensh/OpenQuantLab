"""Summarize the latest observable run in an allowlisted strategy cron log."""

from datetime import datetime
import os
from pathlib import Path
import re
import stat
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel


StrategyTask = Literal["cn_stock", "us_stock"]
LOG_NAMES = {"cn_stock": "cn.log", "us_stock": "us.log"}
PROGRESS = re.compile(r"^doing task:\s*(\d{1,3})%")
DURATION = re.compile(r"\bTime:\s*(\d+:\d{2}:\d{2})")
REPORT = re.compile(r"^\[动态研判\] 报告邮件已发送：[^；\r\n]+ - (\d{4}-\d{2}-\d{2})[；;]")
COVERAGE = re.compile(r"^\[动态研判\] 第 \d+/\d+ 批结束；累计取得 (\d+)/(\d+) 只有效研判。")
ERROR = re.compile(r"^Traceback \(most recent call last\):|^(?:RuntimeError|TimeoutError|ValueError|OSError|Exception):")
TAIL_BYTES = 128 * 1024


class ScheduledRunStatus(BaseModel):
    task: StrategyTask
    source: Literal["cn.log", "us.log"]
    status: Literal["completed", "error_in_log", "unconfirmed", "unavailable"]
    log_updated_at: str | None = None
    report_date: str | None = None
    progress_percent: int | None = None
    elapsed: str | None = None
    evidence: list[str]


def strategy_run_status(root: Path, task: StrategyTask) -> ScheduledRunStatus:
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

    latest_run = []
    for line in lines:
        if (match := PROGRESS.match(line)) and match[1] == "0":
            latest_run = []
        latest_run.append(line)

    result.log_updated_at = datetime.fromtimestamp(info.st_mtime, ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    result.status = "unconfirmed"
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
