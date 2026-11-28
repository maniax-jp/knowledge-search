#!/usr/bin/env python3
"""Set up Claude Code on this Linux machine as a knowledge-search client (session autosave).

    python3 scripts/install_claude_linux.py --label host-b-claude [--api-url http://<server>:9470] [--env-file <file>]
    python3 scripts/install_claude_linux.py --label host-b-claude --dry-run   # show what would happen, change nothing

Stdlib only. Idempotent; re-running resumes. What it does:
  1. Resolve the API key (env, client.env, --env-file, ~/.hermes/.env, or the repo .env).
  2. Write KS_API_URL / KS_API_KEY / KS_HOST_LABEL into ~/.config/knowledge-search/client.env (chmod 600).
  3. Check the API and that the label is not already used by another machine.
  4. Save this machine's past Claude Code sessions (~/.claude/projects/*/*.jsonl) once.
  5. Run scripts/claude_autosave.py every 10 minutes: a systemd user timer when the user
     manager is reachable, otherwise a crontab entry. Only one of the two is left installed.

The key is never printed and never written to the unit files or the crontab;
the autosave reads it from client.env.
"""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from install_client import LABEL_RE, LEDGER_ENV, api, die, read_env, write_env  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
KS_HOME = Path(os.environ.get("KS_HOME") or Path.home() / ".config" / "knowledge-search")
ENV_FILE = KS_HOME / "client.env"
STATE = KS_HOME / "claude_autosave.json"
AUTOSAVE = ROOT / "scripts" / "claude_autosave.py"
INGEST = ROOT / "scripts" / "ingest_claude_sessions.py"
UNIT = "knowledge-search-claude-autosave"
UNIT_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
CRON_MARK = "# knowledge-search claude-autosave"
PASS_ENV = ("KS_HOME", "CLAUDE_CONFIG_DIR")  # custom locations must reach the timer too


def step(n: int, msg: str) -> None:
    print(f"[{n}/5] {msg}", flush=True)


def python() -> str:
    # The real interpreter, not a pyenv shim: systemd and cron start with a bare PATH.
    return os.path.realpath(sys.executable)


def run(*cmd: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), input=stdin, capture_output=True, text=True)


# ---- systemd user timer ----

def systemd_usable() -> bool:
    return bool(shutil.which("systemctl")) and run("systemctl", "--user", "show-environment").returncode == 0


def _unit_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_files(interval: int) -> dict[Path, str]:
    env = "".join(f"Environment={_unit_quote(f'{k}={os.environ[k]}')}\n" for k in PASS_ENV if os.environ.get(k))
    service = (
        "# Written by knowledge-search scripts/install_claude_linux.py; re-run it instead of editing.\n"
        "[Unit]\n"
        "Description=knowledge-search: save Claude Code sessions\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"{env}"
        f"ExecStart={_unit_quote(python())} {_unit_quote(str(AUTOSAVE))}\n"
    )
    timer = (
        "# Written by knowledge-search scripts/install_claude_linux.py; re-run it instead of editing.\n"
        "[Unit]\n"
        "Description=knowledge-search: save Claude Code sessions every "
        f"{interval}s\n\n"
        "[Timer]\n"
        "OnStartupSec=60\n"
        f"OnUnitActiveSec={interval}\n"
        "AccuracySec=30\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return {UNIT_DIR / f"{UNIT}.service": service, UNIT_DIR / f"{UNIT}.timer": timer}


def install_systemd(interval: int) -> None:
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    for path, text in unit_files(interval).items():
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
    for cmd in (("daemon-reload",), ("enable", f"{UNIT}.timer"), ("restart", f"{UNIT}.timer")):
        proc = run("systemctl", "--user", *cmd)
        if proc.returncode != 0:
            die(f"systemctl --user {' '.join(cmd)} failed: {(proc.stdout + proc.stderr).strip()}")
    print(f"      {UNIT_DIR / (UNIT + '.timer')}")
    # Without lingering the user manager (and this timer) stops when the last login session ends.
    user = getpass.getuser()
    if shutil.which("loginctl") and "Linger=yes" not in run("loginctl", "show-user", user, "-p", "Linger").stdout:
        if run("loginctl", "enable-linger", user).returncode == 0:
            print("      lingering enabled: the timer keeps running while you are logged out")
        else:
            print(f"      WARNING: the timer only runs while you are logged in. To keep it running: "
                  f"sudo loginctl enable-linger {user}")


def remove_systemd() -> None:
    if systemd_usable():
        run("systemctl", "--user", "disable", "--now", f"{UNIT}.timer")
    removed = False
    for path in unit_files(600):
        if path.is_file():
            path.unlink()
            removed = True
    if removed and systemd_usable():
        run("systemctl", "--user", "daemon-reload")


# ---- cron ----

def cron_line(interval: int) -> str:
    minutes = max(1, min(59, round(interval / 60)))
    env = "".join(f"{k}={_sh_quote(os.environ[k])} " for k in PASS_ENV if os.environ.get(k))
    # Failures are in ~/.config/knowledge-search/logs/claude_autosave.log; keep cron from mailing.
    return f"*/{minutes} * * * * {env}{_sh_quote(python())} {_sh_quote(str(AUTOSAVE))} >/dev/null 2>&1 {CRON_MARK}"


def _sh_quote(value: str) -> str:
    # % is special in crontab lines.
    return "'" + value.replace("'", "'\\''").replace("%", "\\%") + "'"


def _crontab_lines() -> list[str]:
    proc = run("crontab", "-l")
    return proc.stdout.splitlines() if proc.returncode == 0 else []


def _write_crontab(lines: list[str]) -> None:
    proc = run("crontab", "-", stdin="\n".join(lines) + "\n" if lines else "")
    if proc.returncode != 0:
        die(f"crontab update failed: {(proc.stdout + proc.stderr).strip()}")


def install_cron(interval: int) -> None:
    if not shutil.which("crontab"):
        die("neither a systemd user manager nor crontab is available; "
            f"run this every 10 minutes yourself: {python()} {AUTOSAVE}")
    old = _crontab_lines()
    new = [line for line in old if CRON_MARK not in line] + [cron_line(interval)]
    if new != old:
        _write_crontab(new)
    print(f"      crontab entry ({cron_line(interval).split(' ', 1)[0]} minutes); see crontab -l")


def remove_cron() -> None:
    if not shutil.which("crontab"):
        return
    old = _crontab_lines()
    new = [line for line in old if CRON_MARK not in line]
    if new != old:
        _write_crontab(new)
        print("      removed the old crontab entry")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--label", default="", help="unique label for this machine's Claude Code, e.g. host-b-claude "
                                               "(default: KS_HOST_LABEL already in client.env)")
    p.add_argument("--api-url", default="", help="API base, e.g. http://<server>:9470 (default: existing value or the key file)")
    p.add_argument("--env-file", type=Path, help="file holding KS_API_KEY (and optionally KS_API_URL)")
    p.add_argument("--interval", type=int, default=600, help="autosave interval in seconds")
    p.add_argument("--scheduler", choices=("auto", "systemd", "cron"), default="auto",
                   help="auto: systemd user timer if usable, else cron")
    p.add_argument("--adopt", action="store_true", help="the label already has data and it is this machine's")
    p.add_argument("--skip-initial", action="store_true", help="do not save past sessions now")
    p.add_argument("--dry-run", action="store_true",
                   help="write nothing, send nothing, install nothing; print what would be done")
    args = p.parse_args()
    dry = args.dry_run

    if not sys.platform.startswith("linux"):
        die("this installer is for Linux; on macOS use scripts/install_claude_app.py")
    if args.interval < 60:
        die("--interval must be at least 60 seconds")

    step(1, "API key")
    current = read_env(ENV_FILE)
    label = (args.label or current.get("KS_HOST_LABEL", "")).strip().lower()
    if not label:
        die("--label is required")
    if not LABEL_RE.match(label):
        die("label must match [a-z0-9][a-z0-9-]{0,31}")
    extra: dict[str, str] = {}
    cands = ([args.env_file] if args.env_file else []) + [Path.home() / ".hermes" / ".env"] + LEDGER_ENV
    source = "environment" if os.environ.get("KS_API_KEY") else str(ENV_FILE) if current.get("KS_API_KEY") else ""
    for cand in cands:
        if cand and read_env(cand).get("KS_API_KEY"):
            extra = read_env(cand)
            source = source or str(cand)
            break
    key = os.environ.get("KS_API_KEY") or current.get("KS_API_KEY") or extra.get("KS_API_KEY", "")
    if not key:
        die("KS_API_KEY not found. Pass --env-file with a file that holds it; "
            f"looked in {ENV_FILE} and {', '.join(map(str, cands))}")
    base = (args.api_url or current.get("KS_API_URL") or extra.get("KS_API_URL") or "").rstrip("/")
    if not base:
        die("API URL unknown. Pass --api-url http://<server>:9470 (or put KS_API_URL in the --env-file)")
    print(f"      api={base} label={label} key from {source}")

    step(2, f"write {ENV_FILE}" + (" (dry-run: not written)" if dry else ""))
    if not dry:
        write_env(ENV_FILE, {"KS_API_URL": base, "KS_API_KEY": key, "KS_HOST_LABEL": label})
        os.chmod(KS_HOME, 0o700)

    step(3, "check API and label")
    try:
        stats = api(base, key, "/v1/stats")
        used = api(base, key, "/v1/documents", {"kind": "chat", "agent": "claude", "tag": label, "limit": 1})
    except urllib.error.HTTPError as exc:
        die(f"API rejected the key or failed: HTTP {exc.code}")
    except OSError as exc:
        die(f"API unreachable at {base}: {exc}")
    print(f"      opensearch={stats.get('opensearch')} chunks={stats.get('chunks')}")
    if used.get("total") and not STATE.is_file() and not args.adopt:
        die(f"label '{label}' already has {used['total']} chat chunks from another install. "
            "Pick another label, or pass --adopt if that data came from this machine.")

    step(4, "save past sessions" + (" (skipped)" if args.skip_initial else " (dry-run: count only)" if dry else ""))
    if not args.skip_initial:
        cmd = [python(), str(INGEST), "--host", label, "--state", str(STATE)]
        if dry:
            cmd += ["--dry-run", "--quiet"]
        # The key travels in the environment, not on the command line. In a dry run
        # client.env is not written, so the URL is passed the same way.
        env = {**os.environ, "KS_API_URL": base, "KS_API_KEY": key}
        if subprocess.run(cmd, env=env).returncode != 0:
            die("initial save failed; fix the error above and re-run (it resumes)")

    scheduler = args.scheduler
    if scheduler == "auto":
        scheduler = "systemd" if systemd_usable() else "cron"
    elif scheduler == "systemd" and not systemd_usable():
        die("systemctl --user is not usable here (no user manager); use --scheduler cron")
    step(5, f"{scheduler}: {AUTOSAVE.name} every {args.interval}s" + (" (dry-run: not installed)" if dry else ""))
    if dry:
        if scheduler == "systemd":
            for path, text in unit_files(args.interval).items():
                print(f"      --- {path}")
                print("".join(f"      {line}\n" for line in text.splitlines()), end="")
        else:
            print(f"      {cron_line(args.interval)}")
        print("\nDry run: nothing was written, sent or installed.")
        return
    if scheduler == "systemd":
        install_systemd(args.interval)
        remove_cron()
    else:
        install_cron(args.interval)
        remove_systemd()

    print(f"\nDone. New messages are saved every {args.interval}s. "
          f"Log: {KS_HOME / 'logs' / 'claude_autosave.log'}")
    if scheduler == "systemd":
        print(f"Check: systemctl --user list-timers {UNIT}.timer ; journalctl --user -u {UNIT}.service -n 20")


if __name__ == "__main__":
    main()
