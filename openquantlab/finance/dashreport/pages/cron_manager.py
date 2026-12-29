from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile


class CronManager:
    FINANCE_ROOT = Path(__file__).resolve().parents[2]
    SCRIPT_MAPPING = {
        "cnstock_main.py": "cn_stock_cron",
        "usstock_main.py": "us_stock_cron",
        "fetch_cn_proxies.py": "cn_proxy_cron",
        "fetch_overseas_proxies.py": "oversea_proxy_cron",
        "fetch_symbol_actions.py --market cn": "cn_actions_cron",
        "fetch_symbol_actions.py --market us": "us_actions_cron",
    }
    ENTRY = re.compile(r"^(\s*)((?:[^\s]+[ \t]+){5})(.+)$")
    MACRO_ENTRY = re.compile(r"^\s*@[A-Za-z]+[ \t]+(.+)$")
    FIELD = re.compile(r"[A-Za-z0-9*,/\-]+")

    @classmethod
    def normalize_schedule(cls, value):
        fields = value.split() if isinstance(value, str) and "\n" not in value and "\r" not in value else []
        if len(fields) != 5 or any(not cls.FIELD.fullmatch(field) for field in fields):
            raise ValueError("Enter a five-field cron expression.")
        return " ".join(fields)

    @staticmethod
    def read_crontab():
        return subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True, check=True, timeout=10,
        ).stdout

    @staticmethod
    def install_crontab(content):
        subprocess.run(
            ["crontab", "-"], input=content, text=True, capture_output=True, check=True, timeout=10,
        )

    @classmethod
    def script_entry(cls, script: str) -> tuple[Path, list[str]]:
        """Resolve a configured task's script path and identifying arguments."""
        key = cls.SCRIPT_MAPPING[script]
        name, *args = script.split()
        folder = cls.FINANCE_ROOT / "proxy" if key in {"cn_proxy_cron", "oversea_proxy_cron"} else cls.FINANCE_ROOT
        return folder / name, args

    @classmethod
    def _schedule_keys(cls, command, selected=None):
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
        except ValueError:
            return
        for script, key in cls.SCRIPT_MAPPING.items():
            if selected is not None and key not in selected:
                continue
            expected, args = cls.script_entry(script)
            for index, token in enumerate(tokens):
                script_path = Path(token)
                if script_path.name != expected.name:
                    continue
                if script_path.is_absolute() and script_path.resolve() != expected:
                    continue
                if args:
                    market_args = tokens[index + 1:index + 3]
                    if market_args != args and market_args[:1] != [f"--market={args[-1]}"]:
                        continue
                yield key
                break

    @classmethod
    def active_schedule_keys(cls, content: str) -> set[str]:
        """Find installed strategy tasks without changing their schedule or command."""
        installed = set()
        for line in content.splitlines():
            if line.lstrip().startswith("#"):
                continue
            macro = cls.MACRO_ENTRY.match(line)
            if macro:
                installed.update(cls._schedule_keys(macro[1]))
            elif (entry := cls.ENTRY.match(line)) and "=" not in entry[2]:
                installed.update(cls._schedule_keys(entry[3]))
        return installed

    @classmethod
    def replace_schedules(cls, content, schedules, required):
        counts = dict.fromkeys(schedules, 0)
        lines = []
        for line in content.splitlines(keepends=True):
            match = cls.ENTRY.match(line)
            if match and not line.lstrip().startswith("#") and "=" not in match[2]:
                if key := next(cls._schedule_keys(match[3], schedules), None):
                    counts[key] += 1
                    line = line[:match.start(2)] + schedules[key] + " " + line[match.end(2):]
            lines.append(line)
        for key in required:
            if counts.get(key) != 1:
                raise ValueError(f"Expected exactly one active crontab entry for {key}.")
        return "".join(lines)

    @classmethod
    def save_config(cls, path, config, *, schedules=None, required=(), expected_revision=None):
        """Save active JSON and the requested crontab entries as one operation.

        ``expected_revision`` is the sha256 of the JSON bytes the caller last read. It only guards
        against losing a write inside this same process's lock window; configuration is
        superadmin-only and effectively single-writer, so callers that would rather have the newest
        submit win outright (the settings page, MCP update_settings) pass None.
        """
        path = Path(path)
        schedules = {key: cls.normalize_schedule(value) for key, value in (schedules or {}).items() if value or key in required}
        if schedules:
            config = {**config, "schedule_settings": {**config["schedule_settings"], **schedules}}
        raw = (json.dumps(config, ensure_ascii=False, indent=4, allow_nan=False) + "\n").encode()
        lock_path = path.with_name(f".{path.name}.lock")
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = path.read_bytes()
            if expected_revision is not None and sha256(before).hexdigest() != expected_revision:
                raise ValueError("Active settings changed. Read them again before saving.")
            cron_status = "not_requested"
            original = updated = None
            if schedules:
                try:
                    original = cls.read_crontab()
                except (OSError, subprocess.SubprocessError) as exc:
                    if required:
                        raise ValueError("Could not read the active crontab. Settings were not saved.") from exc
                    cron_status = "unavailable"
                else:
                    updated = cls.replace_schedules(original, schedules, required)
                    cron_status = "unchanged"
            staged = None
            cron_changed = False
            try:
                if json.loads(before) != config:
                    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as file:
                        staged = Path(file.name)
                        file.write(raw)
                        file.flush()
                        os.fsync(file.fileno())
                    staged.chmod(stat.S_IMODE(path.stat().st_mode))
                else:
                    raw = before
                if updated is not None and updated != original:
                    if cls.read_crontab() != original:
                        raise ValueError("The crontab changed. Read it again before saving.")
                    try:
                        cls.install_crontab(updated)
                    except subprocess.CalledProcessError as exc:
                        raise ValueError("The system rejected the cron expression. Settings were not saved.") from exc
                    cron_changed = True
                    if cls.read_crontab() != updated:
                        raise RuntimeError("Could not verify the new crontab.")
                    cron_status = "updated"
                if staged:
                    staged.replace(path)
            except Exception:
                if cron_changed and cls.read_crontab() == updated:
                    cls.install_crontab(original)
                raise
            finally:
                if staged:
                    staged.unlink(missing_ok=True)
        return {"revision": sha256(raw).hexdigest(), "cron_status": cron_status}
