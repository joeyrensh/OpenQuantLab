"""Initialize project environment variables and the six Dash cron entries."""

from argparse import ArgumentParser
from dataclasses import dataclass
import fcntl
from getpass import GetPassWarning, getpass
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import warnings

from dotenv.parser import parse_stream

from finance import FINANCE_ROOT
from finance.dashreport.pages.cron_manager import CronManager
from finance.mcp_service.scheduled_runs import LOG_NAMES


SETTINGS_FILE = FINANCE_ROOT / "utility/scoring_weights.json"
DEFAULT_SETTINGS_FILE = SETTINGS_FILE.with_name("default_scoring_weights.json")
CRON_ASSIGNMENT = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
CRON_VARIABLES = ("JAVA_HOME", "PATH", "PYSPARK_PYTHON", "PYSPARK_DRIVER_PYTHON")
CRON_DEFAULT_ARGUMENTS = {
    "cn_proxy_cron": ("--target", "200", "--workers", "20"),
    "oversea_proxy_cron": ("--target", "1000", "--workers", "20"),
    "cn_actions_cron": ("--incremental", "--lookback", "2w"),
    "us_actions_cron": ("--incremental", "--lookback", "2w"),
}
CRON_SYSTEM_PATH = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")


@dataclass(frozen=True)
class CronPlan:
    before: str
    after: str
    variables: tuple[str, ...]
    jobs: dict[str, str]


def _read_dotenv(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return b"", None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular dotenv file at {path}.")
        return stream.read(), info


def _dotenv_setting(name, default, *, non_interactive):
    default = os.environ.get(name, default)
    if name == "API_KEY":
        if non_interactive:
            return default
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            try:
                return getpass("API_KEY (hidden; Enter to leave empty): ")
            except GetPassWarning:
                raise ValueError("Use an interactive terminal or --non-interactive to configure API_KEY.") from None
    if default not in {"0", "1"}:
        raise ValueError(f"{name} must be 0 or 1.")
    if non_interactive:
        return default
    while True:
        value = input(f"{name} (0 = off, 1 = on) [{default}]: ").strip() or default
        if value in {"0", "1"}:
            return value
        print("Enter 0 or 1.")


def _dotenv_assignment(name, value):
    if name != "API_KEY" or not value:
        return f"{name}={value}"
    # Produce a single dotenv value without expanding or printing credential text.
    if not value.isprintable() or "${" in value:
        raise ValueError("API_KEY must be a single printable value without dotenv interpolation.")
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"API_KEY='{escaped}'"


def _write_dotenv(path: Path, data: bytes, original):
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".dotenv-", delete=False) as stream:
            staged = Path(stream.name)
            if original is not None:
                current = os.fstat(stream.fileno())
                if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
                    os.fchown(stream.fileno(), original.st_uid, original.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(original.st_mode))
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if original is None:
            # Publish a new file without replacing a file created while prompting.
            os.link(staged, path)
        else:
            latest = path.lstat()
            if (latest.st_dev, latest.st_ino, latest.st_ctime_ns) != (
                original.st_dev, original.st_ino, original.st_ctime_ns,
            ):
                raise ValueError(f"{path} changed during setup. Run the bootstrap again.")
            staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def configure_dotenv(path: Path, *, non_interactive: bool, dry_run: bool) -> tuple[str, ...]:
    """Append missing settings and return their names without revealing values."""
    content, original = _read_dotenv(path)
    try:
        entries = list(parse_stream(StringIO(content.decode("utf-8-sig"))))
    except UnicodeError:
        raise ValueError(f"{path} must be valid UTF-8.") from None
    defaults = {"API_KEY": "", "FINANCE_LLM_STREAM_DEBUG": "0", "OPENQUANT_MOBILE_CHAT_ENABLED": "1"}
    defined = {entry.key for entry in entries if entry.key is not None}
    missing = tuple(name for name in defaults if name not in defined)
    if not missing:
        return missing
    if invalid := next((entry for entry in entries if entry.error), None):
        raise ValueError(f"Fix the dotenv syntax at line {invalid.original.line} of {path} before adding settings.")
    if dry_run:
        return missing
    assignments = [
        _dotenv_assignment(name, _dotenv_setting(name, defaults[name], non_interactive=non_interactive))
        for name in missing
    ]
    newline = b"\r\n" if b"\r\n" in content else b"\n"
    separator = newline if content and not content.endswith((b"\n", b"\r")) else b""
    _write_dotenv(path, content + separator + newline.join(line.encode() for line in assignments) + newline, original)
    return missing


def read_crontab():
    result = subprocess.run(
        ["crontab", "-l"], capture_output=True, text=True, timeout=10, env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode == 0:
        return result.stdout
    if result.returncode == 1 and result.stderr.strip().lower().startswith("no crontab for "):
        return ""
    raise ValueError("Unable to read this user's crontab. Check cron permissions before running setup.")


def cron_settings():
    def schedules(path):
        config = json.loads(path.read_text(encoding="utf-8"))
        section = config.get("schedule_settings", {}) if isinstance(config, dict) else None
        if not isinstance(section, dict):
            raise ValueError(f"Expected a schedule_settings object in {path.name}.")
        return section

    return {**schedules(DEFAULT_SETTINGS_FILE), **(schedules(SETTINGS_FILE) if SETTINGS_FILE.exists() else {})}


def cron_variables(content):
    result = {}
    for line in content.splitlines():
        match = CRON_ASSIGNMENT.fullmatch(line)
        if match and match[1] in CRON_VARIABLES:
            value = match[2]
            if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                value = value[1:-1]
            result[match[1]] = value
    return result


def java_directory(explicit=None):
    def usable(value):
        if value:
            home = Path(value).expanduser().absolute()
            binary = home / "bin/java"
            if binary.is_file() and os.access(binary, os.X_OK):
                return home
        return None

    if explicit is not None:
        if home := usable(explicit):
            return home
        raise ValueError("The selected Java directory must contain an executable bin/java.")
    if home := usable(os.environ.get("JAVA_HOME")):
        return home
    if sys.platform == "darwin" and Path("/usr/libexec/java_home").is_file():
        result = subprocess.run(["/usr/libexec/java_home"], capture_output=True, text=True, timeout=8)
        if result.returncode == 0 and (home := usable(result.stdout.strip())):
            return home
    if java := shutil.which("java"):
        if home := usable(Path(java).resolve().parent.parent):
            return home
    raise ValueError("Java was not found. Install a JDK or supply --java-home, or run --env-only.")


def cron_path(value):
    path = str(value)
    if any(char in path for char in ("%", "\r", "\n", "\0")):
        raise ValueError("Cron paths must be single-line paths without percent signs.")
    return path


def cron_environment(python, java_home):
    inherited = (item for item in os.environ.get("PATH", "").split(os.pathsep) if Path(item).is_absolute())
    directories = dict.fromkeys((str(java_home / "bin"), str(python.parent), *inherited, *CRON_SYSTEM_PATH))
    return {
        "JAVA_HOME": str(java_home),
        "PATH": os.pathsep.join(directories),
        "PYSPARK_PYTHON": str(python),
        "PYSPARK_DRIVER_PYTHON": str(python),
    }


def plan_crontab(before, *, java_home=None):
    existing = CronManager.active_schedule_keys(before)
    missing = {script: key for script, key in CronManager.SCRIPT_MAPPING.items() if key not in existing}
    if not missing:
        return CronPlan(before, before, (), {})

    settings = cron_settings()
    actual_python = Path(sys.executable).absolute()
    if not actual_python.is_file() or not os.access(actual_python, os.X_OK):
        raise ValueError("Activate the deployed Python environment before configuring cron.")
    existing_variables = cron_variables(before)
    if "JAVA_HOME" in existing_variables:
        if not Path(existing_variables["JAVA_HOME"]).is_absolute():
            raise ValueError("The current crontab JAVA_HOME must be an absolute JDK path before adding jobs.")
        java = java_directory(existing_variables["JAVA_HOME"])
    else:
        java = java_directory(java_home)
    new_variables = {
        name: value for name, value in cron_environment(actual_python, java).items() if name not in existing_variables
    }
    lines = ["# OpenQuantLab scheduled jobs"]
    for name, value in new_variables.items():
        if '"' in value:
            raise ValueError(f"{name} contains quotes that cron cannot use.")
        lines.append(f'{name}="{cron_path(value)}"')

    jobs = {}
    for script, key in missing.items():
        schedule = CronManager.normalize_schedule(settings.get(key))
        target, script_args = CronManager.script_entry(script)
        if not target.is_file():
            raise ValueError(f"The project script {target.name} was not found.")
        job_name = "overseas_proxy" if key == "oversea_proxy_cron" else key.removesuffix("_cron")
        log = FINANCE_ROOT / LOG_NAMES[job_name]
        command = shlex.join([cron_path(actual_python), "-u", cron_path(target), *script_args,
                              *CRON_DEFAULT_ARGUMENTS.get(key, ())])
        lines.append(f"{schedule} cd {shlex.quote(cron_path(target.parent))} && {command} "
                     f"> {shlex.quote(cron_path(log))} 2>&1")
        jobs[key] = schedule
    after = before + ("" if not before or before.endswith("\n") else "\n") + "\n".join(lines) + "\n"
    return CronPlan(before, after, tuple(new_variables), jobs)


def install_cron(plan):
    if not plan.jobs:
        return None
    lock_path = SETTINGS_FILE.with_name(f".{SETTINGS_FILE.name}.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if read_crontab() != plan.before:
            raise ValueError("The crontab changed during setup. Run the bootstrap again.")
        backup = None
        if plan.before:
            directory = Path.home() / ".local/state/openquantlab/crontab-backups"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(dir=directory, prefix="crontab-", delete=False) as stream:
                stream.write(plan.before.encode())
                backup = Path(stream.name)
        try:
            CronManager.install_crontab(plan.after)
        except subprocess.CalledProcessError:
            raise ValueError("The cron service rejected the generated crontab.") from None
        if read_crontab() != plan.after:
            detail = f" Previous entries were saved to {backup}." if backup else ""
            raise ValueError(f"Could not verify the installed crontab.{detail}")
    return backup


def main():
    parser = ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--env-only", action="store_true", help="configure only the project .env")
    scope.add_argument("--cron-only", action="store_true", help="install only missing crontab entries")
    parser.add_argument("--non-interactive", action="store_true", help="use environment values or defaults")
    parser.add_argument("--dry-run", action="store_true", help="show proposed changes without writing or prompting")
    parser.add_argument("--java-home", type=Path, help="JDK directory when creating cron entries")
    args = parser.parse_args()
    action = "Would add" if args.dry_run else "Added"
    try:
        cron = None if args.env_only else plan_crontab(read_crontab(), java_home=args.java_home)
        if not args.cron_only:
            fields = configure_dotenv(FINANCE_ROOT.parent / ".env", non_interactive=args.non_interactive,
                                      dry_run=args.dry_run)
            print(f"{action} to .env: {', '.join(fields)}" if fields else ".env already configured.")
        if cron is not None:
            if not cron.jobs:
                print("All six OpenQuantLab jobs are already present in this user's crontab.")
                return
            if not args.dry_run and (backup := install_cron(cron)):
                print(f"Previous crontab: {backup}")
            if cron.variables:
                print(f"{action} to crontab: {', '.join(cron.variables)}")
            for name, schedule in cron.jobs.items():
                print(f"{action} {name} · {schedule}")
    except FileNotFoundError as exc:
        if exc.filename == "crontab":
            parser.error("crontab is unavailable. Install cron or run --env-only.")
        parser.error(str(exc))
    except (OSError, ValueError, subprocess.TimeoutExpired, EOFError) as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        parser.exit(130, "Setup stopped.\n")


if __name__ == "__main__":
    main()
