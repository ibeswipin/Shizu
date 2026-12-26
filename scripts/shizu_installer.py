#!/usr/bin/env python3
"""Shizu installer — stage 1: Python, venv, dependencies, systemd, then stage 2 login."""
from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
INSTALLER_DIR = ROOT / ".installer"
PY_DIR = INSTALLER_DIR / "python"
CACHE_DIR = INSTALLER_DIR / "cache"
STATE_FILE = INSTALLER_DIR / "state.json"
CONFIG_TOML = ROOT / "shizu-installer.toml"
VENV = ROOT / ".venv"
VENV_NEXT = ROOT / ".venv.next"
START_SH = ROOT / "start.sh"
INSTALL_PY = ROOT / "scripts" / "install.py"

SUPPORTED = ("3.11", "3.12", "3.13", "3.14")
MIN_PY = "3.11"
MAX_PY = "3.14"
DEFAULT_PY = "3.11"


def log(msg: str) -> None:
    print(f"[shizu-installer] {msg}", flush=True)


def die(msg: str) -> None:
    print(f"[shizu-installer] error: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def confirm(prompt: str, yes: bool, non_interactive: bool) -> bool:
    if yes or non_interactive:
        return True
    try:
        ans = input(f"{prompt} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")


def run(cmd: list[str], dry: bool = False, check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    log("+ " + " ".join(cmd))
    if dry:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return subprocess.run(cmd, check=check, env=env or os.environ, text=True)


def load_config() -> dict:
    if not CONFIG_TOML.exists():
        die(f"{CONFIG_TOML} not found")
    if tomllib is None:
        die("tomllib unavailable (need Python 3.11+) to read installer config")
    with CONFIG_TOML.open("rb") as f:
        data = tomllib.load(f)
    py = data.get("python", {})
    matrix = data.get("matrix", {})
    supported = tuple(matrix.get("supported", SUPPORTED))
    return {
        "min": py.get("min", MIN_PY),
        "max": py.get("max", MAX_PY),
        "default": py.get("default", DEFAULT_PY),
        "supported": supported,
    }


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def save_state(state: dict, dry: bool = False) -> None:
    if dry:
        return
    INSTALLER_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def which(cmd: str) -> str | None:
    return shutil.which(cmd)


def uv_bin() -> str:
    uv = os.environ.get("SHIZU_UV") or which("uv")
    if not uv:
        candidate = ROOT / ".installer" / "bin" / "uv"
        if candidate.exists():
            uv = str(candidate)
    if not uv:
        die("uv is required but not found. Run install.sh which bootstraps uv.")
    return uv


def uv_env() -> dict:
    env = dict(os.environ)
    env["UV_PYTHON_INSTALL_DIR"] = str(PY_DIR)
    env["UV_CACHE_DIR"] = str(CACHE_DIR)
    return env


def system_pythons() -> dict[str, str]:
    found: dict[str, str] = {}
    for ver in SUPPORTED:
        for cand in (f"python{ver}", f"python{ver}.0"):
            p = which(cand)
            if p:
                found[ver] = p
                break
    return found


def managed_pythons(uv: str) -> dict[str, str]:
    found: dict[str, str] = {}
    if not PY_DIR.exists():
        return found
    for ver in SUPPORTED:
        cand = PY_DIR / ver / "bin" / "python"
        if cand.exists():
            found[ver] = str(cand)
    return found


def python_version(python: str) -> str | None:
    try:
        out = subprocess.run([python, "-V"], capture_output=True, text=True, check=True).stdout.strip()
        # Python 3.11.0 -> 3.11
        parts = out.split()[1].split(".")
        return f"{parts[0]}.{parts[1]}"
    except Exception:
        return None


def discover_pythons(uv: str) -> dict[str, dict]:
    """ver -> {source, path}"""
    result: dict[str, dict] = {}
    for ver, path in system_pythons().items():
        result[ver] = {"source": "system", "path": path}
    for ver, path in managed_pythons(uv).items():
        if ver not in result:
            result[ver] = {"source": "uv-managed", "path": path}
    return result


def ensure_python(ver: str, uv: str, dry: bool) -> str:
    """Return a usable python path for ver, installing via uv if needed."""
    pythons = discover_pythons(uv)
    if ver in pythons:
        return pythons[ver]["path"]
    log(f"Python {ver} not found locally; installing via uv managed python")
    run([uv, "python", "install", ver], dry=dry, env=uv_env())
    pythons = discover_pythons(uv)
    if ver in pythons:
        return pythons[ver]["path"]
    die(f"Failed to install Python {ver}")


def choose_version(args: argparse.Namespace, cfg: dict, pythons: dict, uv: str, dry: bool) -> str:
    if args.python != "auto":
        ver = args.python
        if ver not in SUPPORTED:
            die(f"--python {ver} not supported. Supported: {', '.join(SUPPORTED)}")
        ensure_python(ver, uv, dry)
        return ver

    # --auto: detect available versions and present a menu if interactive.
    available = [v for v in reversed(cfg["supported"]) if v in pythons]

    if not args.yes and not args.non_interactive and not dry and available:
        print("\nAvailable Python versions:")
        for i, ver in enumerate(available, 1):
            print(f"  {i}) Python {ver}")
        print(f"  {len(available) + 1}) Install default ({DEFAULT_PY})")
        try:
            choice = input(f"\nSelect Python version [1-{len(available) + 1}]: ").strip()
            idx = int(choice) - 1
            if 0 <= idx < len(available):
                ver = available[idx]
                log(f"Using Python {ver}")
                return ver
            elif idx == len(available):
                log(f"Installing default Python {DEFAULT_PY}")
                ensure_python(DEFAULT_PY, uv, dry)
                return DEFAULT_PY
        except (ValueError, EOFError, KeyboardInterrupt):
            pass
        # Fall through to auto on invalid input

    # --auto: best available version, highest to lowest (3.14 -> 3.11)
    for ver in reversed(cfg["supported"]):
        if ver in pythons:
            log(f"--auto: using installed Python {ver}")
            return ver
    # none installed -> install default
    default = cfg["default"] if cfg["default"] in SUPPORTED else DEFAULT_PY
    log(f"--auto: no supported Python installed; installing {default}")
    ensure_python(default, uv, dry)
    return default


def venv_python() -> str | None:
    if VENV.exists():
        cand = VENV / "bin" / "python"
        if cand.exists():
            return str(cand)
    return None


def venv_version() -> str | None:
    py = venv_python()
    if not py:
        return None
    return python_version(py)


def ensure_venv(ver: str, uv: str, rebuild: bool, dry: bool) -> str:
    python = ensure_python(ver, uv, dry)
    current = venv_version()

    if VENV.exists() and not rebuild:
        if current == ver:
            log(f"Existing .venv already on Python {ver}")
            return str(VENV / "bin" / "python")
        log(f"Existing .venv is on Python {current or '?'}; rebuilding to {ver}")
        rebuild = True

    if not VENV.exists():
        log(f"Creating .venv on Python {ver}")
        rebuild = True

    if rebuild:
        if VENV.exists():
            if not dry and VENV_NEXT.exists():
                shutil.rmtree(VENV_NEXT, ignore_errors=True)
            old = ROOT / f".venv.old.{int(time.time())}"
            if not dry:
                VENV.rename(old)
                log(f"Old venv moved to {old}")
        run([uv, "venv", "--managed-python", "--python", ver, "--seed", str(VENV_NEXT)], dry=dry, env=uv_env())
        if not dry:
            if VENV.exists():
                shutil.rmtree(VENV, ignore_errors=True)
            VENV_NEXT.rename(VENV)
            log(f"Created .venv on Python {ver}")
    return str(VENV / "bin" / "python")


def install_deps(venv_py: str, dry: bool) -> None:
    run([venv_py, "-m", "pip", "install", "--upgrade", "pip"], dry=dry)
    
    # Pre-clone and install kurigram with retries to avoid transient network failures
    kurigram_dir = CACHE_DIR / "kurigram"
    if not dry:
        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                if kurigram_dir.exists():
                    shutil.rmtree(kurigram_dir, ignore_errors=True)
                log(f"Cloning kurigram (attempt {attempt}/{max_retries})...")
                subprocess.run(
                    ["git", "clone", "--filter=blob:none", "--quiet", "https://github.com/kurigram-org/kurigram", str(kurigram_dir)],
                    check=True,
                    env=os.environ,
                    text=True,
                )
                log("kurigram cloned successfully")
                break
            except subprocess.CalledProcessError as e:
                if attempt == max_retries:
                    die(f"Failed to clone kurigram after {max_retries} attempts: {e}")
                log(f"Clone failed, retrying in 5s... ({attempt}/{max_retries})")
                time.sleep(5)
        
        # Install kurigram from local clone
        run([venv_py, "-m", "pip", "install", "-e", str(kurigram_dir)], dry=dry)
    
    # Temporarily modify pyproject.toml to use local kurigram
    pyproject_path = ROOT / "pyproject.toml"
    original_content = pyproject_path.read_text()
    modified_content = original_content.replace(
        'kurigram @ git+https://github.com/kurigram-org/kurigram',
        f'kurigram @ file://{kurigram_dir}'
    )
    if not dry:
        pyproject_path.write_text(modified_content)
    
    try:
        # Install main project
        run([venv_py, "-m", "pip", "install", "-e", str(ROOT)], dry=dry)
        run([venv_py, "-m", "pip", "check"], dry=dry)
        log("Dependencies installed and validated")
    finally:
        # Restore original pyproject.toml
        if not dry:
            pyproject_path.write_text(original_content)


UNIT_DESCRIPTION = "Description=Shizu Telegram userbot"


def render_unit(user: str, group: str) -> str:
    venv_py = VENV / "bin" / "python"
    readonly = " ".join(
        f'"{ROOT / relative}"' for relative in (
            "shizu", "scripts", ".venv", "pyproject.toml", "start.sh", "install.sh"
        )
    )
    return f"""[Unit]
{UNIT_DESCRIPTION}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User={user}
Group={group}
WorkingDirectory={ROOT}
ExecStart={venv_py} -u -m shizu --no-web
Environment=PYTHONUNBUFFERED=1
Environment="PATH={venv_py.parent}:{os.defpath}"
Restart=on-failure
RestartSec=10
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
PrivateTmp=yes
ProtectSystem=full
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
LockPersonality=yes
RestrictRealtime=yes
DevicePolicy=strict
KeyringMode=private
SystemCallFilter=@system-service @network-io @io-event @resources @basic-io @file-system
SystemCallErrorNumber=EPERM
ReadOnlyPaths={readonly}
ReadOnlyPaths="{ROOT / '.installer'}"
ReadWritePaths="{ROOT / '.git'}" "{ROOT / 'shizu' / 'modules'}"
ReadOnlyPaths="{ROOT / 'shizu' / 'modules' / 'core'}"

[Install]
WantedBy=multi-user.target
"""


def systemd_available() -> bool:
    return shutil.which("systemctl") is not None and os.path.exists("/etc/systemd/system")


TERMINAL_SANDBOX_USER = "shizu-term"


def ensure_terminal_sandbox(privileged: list[str], bot_user: str, dry: bool) -> None:
    """Create the unprivileged user the terminal commands run as.

    The bot's session, db.json and config.ini are 0600 owned by the service user,
    so a command running as shizu-term cannot read them. The sudoers drop-in lets
    only the bot user escalate to shizu-term, never the reverse. Without it the
    terminal falls back to a systemd scope, which shares the bot's uid and relies
    entirely on the whitelist and the egress governor.
    """
    if not privileged or bot_user == "root":
        return
    if dry:
        log(f"(dry-run) would create {TERMINAL_SANDBOX_USER} and its sudoers drop-in")
        return
    try:
        pwd.getpwnam(TERMINAL_SANDBOX_USER)
    except KeyError:
        run(
            privileged
            + [
                "useradd",
                "--system",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                "--home",
                "/nonexistent",
                TERMINAL_SANDBOX_USER,
            ],
            check=False,
        )
    drop_in = Path("/etc/sudoers.d") / f"{TERMINAL_SANDBOX_USER}-{bot_user}"
    rule = (
        f"# Shizu terminal sandbox: {bot_user} may run commands as {TERMINAL_SANDBOX_USER}.\n"
        f"# The terminal module validates every command against a whitelist first.\n"
        f"{bot_user} ALL=({TERMINAL_SANDBOX_USER}) NOPASSWD: ALL\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".sudoers", delete=False) as handle:
        handle.write(rule)
        staged = Path(handle.name)
    try:
        run(privileged + ["install", "-m", "440", str(staged), str(drop_in)], check=False)
        run(privileged + ["visudo", "-c", "-f", str(drop_in)], check=False)
    finally:
        staged.unlink(missing_ok=True)


def install_systemd(user: str, group: str, dry: bool, privileged: list[str]) -> None:
    if not systemd_available():
        log("systemd not available; skipping unit install")
        return
    unit_name = "shizu.service"
    unit_path = Path("/etc/systemd/system") / unit_name
    if unit_path.exists():
        log(f"{unit_path} already exists; not overwriting")
        return
    content = render_unit(user, group)
    if dry:
        log(f"(dry-run) would write {unit_path}")
        return
    tmp = Path(tempfile.gettempdir()) / unit_name
    tmp.write_text(content)
    if os.geteuid() == 0:
        shutil.copy2(tmp, unit_path)
    elif shutil.which("sudo"):
        run(["sudo", "cp", str(tmp), str(unit_path)])
    else:
        log("sudo not available; skipping systemd unit install (run as root or with sudo)")
        return
    if shutil.which("systemctl"):
        run(["sudo", "systemctl", "daemon-reload"], check=False) if os.geteuid() != 0 else run(["systemctl", "daemon-reload"], check=False)
    ensure_terminal_sandbox(privileged, user, dry)
    log(f"systemd unit file {unit_name} written (enabled/started by stage 2 login)")


def ensure_user(name: str | None, create: str | None, yes: bool, non_interactive: bool, dry: bool, privileged: list[str], allow_root: bool = False) -> tuple[str, str]:
    """Return (user, group) to run the service as."""
    if name:
        try:
            rec = pwd.getpwnam(name)
        except KeyError:
            die(f"--service-user {name} does not exist")
        return rec.pw_name, rec.pw_name or "users"
    if create:
        if not yes and not non_interactive and not confirm(f"Create system user '{create}' for the Shizu service?", yes, non_interactive):
            die(f"--create-user {create} requires confirmation")
        if dry:
            log(f"(dry-run) would create system user {create}")
            return create, create
        try:
            rec = pwd.getpwnam(create)
            log(f"System user {create} already exists")
        except KeyError:
            run([*privileged, "useradd", "--system", "--create-home", "--shell", "/usr/sbin/nologin", create], check=False)
            rec = pwd.getpwnam(create)
        return rec.pw_name, rec.pw_name
    # default: current user, but never root for the service unless --root
    me = pwd.getpwuid(os.geteuid())
    if me.pw_name == "root" and not allow_root:
        die("Refusing to run the Shizu service as root. Use --root, --service-user or --create-user.")
    return me.pw_name, me.pw_name


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="shizu-installer", description="Shizu stage-1 installer")
    p.add_argument("--auto", action="store_true", help="best available tested Python version")
    p.add_argument("--python", default="auto", help="3.11|3.12|3.13|3.14|auto (default: auto)")
    p.add_argument("--rebuild", action="store_true", help="safely rebuild the venv")
    p.add_argument("--no-start", action="store_true", help="stop after dependencies (skip login/start)")
    p.add_argument("--start", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-web", action="store_true", help="terminal setup instead of web setup")
    p.add_argument("--recreate", action="store_true", help="remove old venv/installer and install fresh")
    p.add_argument("--root", action="store_true", help="allow running Shizu service as root (not recommended)")
    p.add_argument("--service-user", help="run service as existing user")
    p.add_argument("--create-user", help="create a new system user for the service")
    p.add_argument("--yes", "-y", action="store_true", help="answer yes to all prompts")
    p.add_argument(
        "--non-interactive",
        action="store_true",
        help="never prompt; take defaults (used by install.sh which already collected answers)",
    )
    p.add_argument("--dry-run", action="store_true", help="print actions without executing")
    p.add_argument("--skip-systemd", action="store_true", help="do not install systemd unit")
    p.add_argument("--systemd-mode", choices=["system", "user", "manual", "skip"], help="systemd mode")
    p.add_argument("--service-user-mode", choices=["root", "current", "create"], help="service user mode")
    p.add_argument("--interface-mode", choices=["web", "terminal"], help="interface mode")
    p.add_argument("--service-name", help="custom systemd service name (default: shizu_<5random>.service)")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config()

    if args.recreate:
        if not args.yes and not args.non_interactive and not args.dry_run:
            print("This will remove .venv, .installer, installer state and systemd unit.", flush=True)
            print("User data (config.ini, data/, sessions, backup.key) is KEPT.", flush=True)
            try:
                ans = input("Recreate installation? [y/N]: ").strip().lower()
            except EOFError:
                ans = "n"
            if ans not in ("y", "yes"):
                log("Aborted by user.")
                return 1
        if not args.dry_run:
            for p in (VENV, INSTALLER_DIR, STATE_FILE):
                if p.exists():
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink(missing_ok=True)
            for old in ROOT.glob(".venv.old.*"):
                shutil.rmtree(old, ignore_errors=True)
            # Remove any shizu systemd units (old and new naming)
            systemd_dir = Path("/etc/systemd/system")
            for unit in systemd_dir.glob("shizu*.service"):
                if os.geteuid() == 0:
                    unit.unlink(missing_ok=True)
                elif shutil.which("sudo"):
                    run(["sudo", "rm", "-f", str(unit)], check=False)
            # Also check user systemd
            user_systemd = Path.home() / ".config" / "systemd" / "user"
            if user_systemd.exists():
                for unit in user_systemd.glob("shizu*.service"):
                    unit.unlink(missing_ok=True)
            log("Old systemd unit(s) removed.")
            log("Old installation removed.")
        else:
            log("(dry-run) would remove .venv, .installer, state.json, systemd unit and old venvs")

    state = load_state()
    uv = uv_bin()
    INSTALLER_DIR.mkdir(parents=True, exist_ok=True)
    PY_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    pythons = discover_pythons(uv)
    ver = choose_version(args, cfg, pythons, uv, args.dry_run)

    venv_py = ensure_venv(ver, uv, args.rebuild, args.dry_run)
    if not args.dry_run:
        install_deps(venv_py, args.dry_run)

    state.update({"python": ver, "venv": str(VENV), "installed_at": time.time()})
    save_state(state, args.dry_run)

    privileged = [] if os.geteuid() == 0 or args.root else ["sudo"]

    do_start = not args.no_start

    if do_start:
        log("Stage 1 complete. Starting Telegram login setup (stage 2)...")
        stage2_args = [str(INSTALL_PY)]
        if args.no_web or args.interface_mode == "terminal":
            stage2_args.append("--no-web")
        if args.root or args.service_user_mode == "root":
            stage2_args.append("--root")
        if args.service_user:
            stage2_args.extend(["--service-user", args.service_user])
        if args.create_user:
            stage2_args.extend(["--create-user", args.create_user])
        if args.skip_systemd or args.systemd_mode in ("manual", "skip"):
            stage2_args.append("--skip-systemd")
        if args.systemd_mode == "user":
            stage2_args.extend(["--systemd-mode", "user"])
        if args.service_name:
            stage2_args.extend(["--service-name", args.service_name])
        os.execv(venv_py, [venv_py] + stage2_args)

    log("Stage 1 complete (--no-start). Dependencies installed. Run: bash start.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
