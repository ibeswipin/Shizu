"""Shizu stage 2: Telegram login and systemd service installation.

The installer never turns into the bot process. It prepares the account, writes a
systemd unit whose ExecStartPre runs the setup-only login and whose ExecStart runs
the main bot, hands control to systemd, reads the web setup link out of the
journal, prints it and exits with code 0. Ctrl+C in the installer never stops an
already handed-off service.

Each project clone owns exactly one service. The unit name carries a per-clone
suffix (shizu_<folder>_<hex>.service), generated once and persisted in this
folder's .installer/state.json, so several clones of Shizu can run side by side
on one server as separate services for separate owners. The name is reused on
every subsequent run; if the state file is lost, the unit owned by this path on
disk is found and adopted.

Modes:
  system  system-level systemd service (sudo, WantedBy=multi-user.target)
  user    user-level systemd service   (~/.config/systemd/user, default.target)
  manual  detached process via start.sh --bg (fallback, no boot start)
  skip    dependencies only, nothing is launched
"""

from __future__ import annotations

import argparse
import configparser
import getpass
import json
import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / "bin" / "python"
STATE_FILE = ROOT / ".installer" / "state.json"

UNIT_DIR = Path("/etc/systemd/system")
USER_UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
DESCRIPTION = "Description=Shizu Telegram userbot"
# Any suffixed name is a valid per-clone identity; the bare shizu.service is only
# kept when a unit owned by this folder already carries that name.
SUFFIXED_SERVICE = re.compile(r"^shizu_.+\.service$")
VALID_UNIT = re.compile(r"^[A-Za-z0-9:_.@-]+\.service$")

WEB_LINK_MARKER = "Web interface available at"
ONLINE_MARKER = "Shizu is online"
# A cold start with a valid session measured ~3.5 min to "Shizu is online"
# (module load + connection). The link appears almost immediately, so the two
# waits need different budgets.
LINK_WAIT_TIMEOUT = 180
ONLINE_WAIT_TIMEOUT = 420
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

DRY = False
SERVICE_HANDED_OFF = False
HANDOVER_HINT = ""


def log(msg: str) -> None:
    print(f"[install] {msg}", flush=True)


def run(
    *cmd,
    prefix: list[str] | None = None,
    check: bool = True,
    capture: bool = False,
    env: dict | None = None,
    readonly: bool = False,
    quiet: bool = False,
) -> subprocess.CompletedProcess:
    argv = [*(str(p) for p in (prefix or [])), *(str(c) for c in cmd)]
    if not quiet:
        log("+ " + " ".join(argv))
    if DRY and not readonly:
        return subprocess.CompletedProcess(argv, 0, "", "")
    kwargs = {"env": env or os.environ, "text": True}
    if capture:
        kwargs["capture_output"] = True
    try:
        return subprocess.run(argv, check=check, **kwargs)
    except FileNotFoundError:
        if check and not capture:
            raise RuntimeError(f"command not found: {argv[0]}") from None
        return subprocess.CompletedProcess(argv, 127, "", "")


class ServiceCtl:
    """systemctl/journalctl accessor for one scope (system or user)."""

    def __init__(self, privileged: list[str], user_mode: bool):
        self.user_mode = user_mode
        self.prefix = [] if user_mode else list(privileged)
        self.flags = ["--user"] if user_mode else []

    def call(
        self,
        *args,
        check: bool = True,
        capture: bool = False,
        quiet: bool = False,
        readonly: bool = False,
    ):
        return run(
            "systemctl",
            *self.flags,
            *args,
            prefix=self.prefix,
            check=check,
            capture=capture,
            quiet=quiet,
            readonly=readonly,
        )

    def state(self, service_name: str) -> str:
        rc = self.call(
            "is-active", service_name, check=False, capture=True, quiet=True, readonly=True
        )
        return (rc.stdout or "").strip() or "unknown"

    def journal(self, service_name: str, since: float) -> str:
        rc = run(
            "journalctl",
            *self.flags,
            "-u",
            service_name,
            "--since",
            f"@{int(since)}",
            "--no-pager",
            "-n",
            "300",
            prefix=self.prefix,
            check=False,
            capture=True,
            quiet=True,
            readonly=True,
        )
        return ANSI_RE.sub("", rc.stdout or "")


def unit_quote(value) -> str:
    # systemd specifiers are expanded even inside quotes.
    value = str(value)
    if any(ord(c) < 32 for c in value):
        raise ValueError("The path contains control characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def unit_value(value) -> str:
    # User= and WorkingDirectory= take the raw value: quotes would become part of it.
    value = str(value)
    if any(ord(c) < 32 for c in value):
        raise ValueError("The path contains control characters")
    return value.replace("%", "%%")


def owned_by_shizu(unit_path: Path) -> bool:
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError:
        return False
    return DESCRIPTION in text and str(ROOT) in text


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(updates: dict) -> None:
    if DRY:
        return
    data = load_state()
    data.update(updates)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def find_owned_units() -> dict[str, Path]:
    """Units on disk that belong to THIS project folder (by Description + path)."""
    units: dict[str, Path] = {}
    for unit_dir in (UNIT_DIR, USER_UNIT_DIR):
        if not unit_dir.is_dir():
            continue
        for unit in sorted(unit_dir.glob("shizu*.service")):
            if owned_by_shizu(unit):
                units[unit.name] = unit
    return units


def folder_slug(root: Path) -> str:
    """ASCII slug of the clone folder, identifies the owner at a glance."""
    slug = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")
    return slug[:24].strip("-")


def generate_service_name(root: Path) -> str:
    slug = folder_slug(root)
    suffix = secrets.token_hex(3)
    if slug and slug != "shizu":
        return f"shizu_{slug}_{suffix}.service"
    return f"shizu_{suffix}.service"


def resolve_service_name(
    args: argparse.Namespace, state: dict, owned: dict[str, Path], root: Path = ROOT
) -> str:
    """Per-clone service name, stable across runs.

    Priority: explicit --service-name > saved suffixed name in this folder's
    state > an owned unit already on disk > a freshly generated suffixed name.
    """
    if args.service_name:
        name = args.service_name
        name = name if name.endswith(".service") else name + ".service"
        if not VALID_UNIT.match(name):
            raise ValueError(f"Invalid systemd unit name: {name!r}")
        return name
    saved = str(state.get("service_name") or "")
    if SUFFIXED_SERVICE.match(saved):
        return saved
    if owned:
        return sorted(owned)[0]
    return generate_service_name(root)


def guard_no_running_instance(service_name: str, owned: dict[str, Path]) -> None:
    """Refuse a second instance of THIS clone; other clones may run untouched.

    In dry-run the clash is only reported, not fatal: the preview must still
    show the full plan without touching the live service.
    """
    names = set(owned) | {service_name}
    for ctl in (ServiceCtl([], False), ServiceCtl([], True)):
        for name in sorted(names):
            probe = ctl.call(
                "is-active",
                "--quiet",
                name,
                check=False,
                capture=True,
                quiet=True,
                readonly=True,
            )
            if probe.returncode == 0:
                scope = "user" if ctl.user_mode else "system"
                flag = "--user " if ctl.user_mode else ""
                message = (
                    f"This Shizu clone is already running as {name} ({scope}-level). "
                    f"Stop it first: systemctl {flag}stop {name}, "
                    f"or restart it: systemctl {flag}restart {name}. "
                    f"Services of other Shizu clones are not affected."
                )
                if DRY:
                    log(f"(dry-run) {message}")
                    return
                raise RuntimeError(message)


def systemd_present() -> bool:
    return (
        sys.platform.startswith("linux")
        and Path("/run/systemd/system").is_dir()
        and shutil.which("systemctl") is not None
    )


def has_sudo() -> bool:
    """Check if sudo is available: passwordless, or authenticatable in this terminal."""
    if os.geteuid() == 0:
        return True
    if not shutil.which("sudo"):
        return False
    try:
        if subprocess.run(["sudo", "-n", "-v"], capture_output=True).returncode == 0:
            return True
    except Exception:
        return False
    if not sys.stdin.isatty():
        return False
    try:
        return subprocess.run(["sudo", "-v"]).returncode == 0
    except Exception:
        return False


def choose_mode_interactive(systemd_ok: bool, sudo_ok: bool) -> str:
    if not systemd_ok:
        print("systemd was not found. Shizu can only be started manually.")
        return "manual"
    if sudo_ok:
        print("\nHow should Shizu run after setup?")
        print("  1) System systemd service (starts on boot, requires sudo)")
        print("  2) User systemd service (starts on login, no sudo)")
        print("  3) Manual detached process (fallback, no auto-restart)")
        while True:
            choice = input("Choose [1-3]: ").strip()
            if choice == "1":
                return "system"
            if choice == "2":
                return "user"
            if choice == "3":
                return "manual"
            print("Invalid choice")
    print("\nHow should Shizu run after setup? (sudo is unavailable)")
    print("  1) User systemd service (starts on login, no sudo)")
    print("  2) Manual detached process (fallback, no auto-restart)")
    while True:
        choice = input("Choose [1-2]: ").strip()
        if choice == "1":
            return "user"
        if choice == "2":
            return "manual"
        print("Invalid choice")


def account_config() -> None:
    if DRY:
        log("(dry-run) would collect the API ID/API Hash and write config.ini")
        return
    cfg = configparser.ConfigParser()
    path = ROOT / "config.ini"
    cfg.read(path)
    api_id = cfg.get("pyrogram", "api_id", fallback="")
    api_hash = cfg.get("pyrogram", "api_hash", fallback="")
    if (
        api_id.isdigit()
        and int(api_id) > 0
        and len(api_hash) == 32
        and all(c in "0123456789abcdefABCDEF" for c in api_hash)
    ):
        return
    print("\nEnter the API ID and API Hash from https://my.telegram.org/apps")
    while True:
        api_id = input("API ID: ").strip()
        if api_id.isdigit() and int(api_id) > 0:
            break
        print("API ID must be a positive number.")
    while True:
        api_hash = getpass.getpass("API Hash (hidden): ").strip()
        if len(api_hash) == 32 and all(c in "0123456789abcdefABCDEF" for c in api_hash):
            break
        print("API Hash must be 32 hexadecimal characters.")
    if not cfg.has_section("pyrogram"):
        cfg.add_section("pyrogram")
    cfg.set("pyrogram", "api_id", api_id)
    cfg.set("pyrogram", "api_hash", api_hash)
    if DRY:
        log("(dry-run) would write config.ini with the API credentials")
        return
    with path.open("w", encoding="utf-8") as stream:
        cfg.write(stream)
    path.chmod(0o600)


def foreground_setup(env: dict) -> None:
    """Run the setup-only login in this terminal and wait for it to succeed.

    The setup-only interface never contains the main bot loop: shizu exits after
    authorization (see shizu/main.py and shizu/auth.py web_auth).
    """
    log("Terminal login: scan the QR code or enter your phone number, code and 2FA.")
    run(PYTHON, "-u", "-m", "shizu", "--setup-only", "--no-web", env=env)


def render_unit(
    *,
    user: str,
    group: str,
    mode: str,
    interface: str | None,
    setup_port: int | None,
    allow_root: bool,
    service_home: str,
) -> str:
    """The single unit builder used by every install path.

    interface: "web" -> ExecStartPre runs the web setup-only login (the port is
               chosen by Shizu itself unless setup_port pins it); the login then
               happens inside the service and the journal carries the link
               None -> no ExecStartPre, setup already finished in the installer
               "terminal" -> rejected: a service has no TTY, so terminal login
               cannot run as ExecStartPre (input() hits EOF immediately)
    """
    if user == "root" and not allow_root:
        raise ValueError(
            "The hardened userbot service must run as an ordinary user. Use --root to override."
        )
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\$?", user):
        raise ValueError(f"Unsupported user name for systemd: {user!r}")

    readonly = " ".join(
        unit_quote(ROOT / relative)
        for relative in (
            "shizu", "scripts", ".venv", "pyproject.toml", "start.sh", "install.sh"
        )
    )
    rw_paths = [
        unit_quote(ROOT / "data"),
        unit_quote(ROOT / ".git"),
        unit_quote(ROOT / "shizu" / "modules"),
    ]
    if service_home and service_home not in ("/nonexistent", "/"):
        rw_paths.append(unit_quote(Path(service_home) / ".config" / "shizu"))
        rw_paths.append(unit_quote(Path(service_home) / ".cache"))

    exec_start_pre = ""
    if interface == "web":
        port_arg = f" --port {int(setup_port)}" if setup_port else ""
        exec_start_pre = (
            f"ExecStartPre={unit_quote(PYTHON)} -u -m shizu --setup-only{port_arg}\n"
        )
    elif interface is not None:
        raise ValueError(
            "Only web setup can run inside a service; terminal setup needs an "
            "interactive TTY and is performed by the installer before enabling."
        )

    identity = ""
    if mode == "system":
        identity = f"User={unit_value(user)}\nGroup={unit_value(group)}\n"

    extra_env = ""
    if user == "root":
        extra_env = "Environment=SHIZU_ALLOW_ROOT=1\n"

    wanted_by = "default.target" if mode == "user" else "multi-user.target"

    # DevicePolicy is deliberately left at its default (autoclosed). A strict
    # device allow-list denies /dev/null, so systemd cannot wire stdin and the
    # service dies in status=208/STDIN before Python even starts; the pseudo
    # devices a userbot needs (null, urandom, ptmx, dynamic /dev/pts/N) are not
    # enumerable reliably across systemd versions. Unprivileged User= plus the
    # filesystem permissions bound device access anyway.
    return f"""[Unit]
{DESCRIPTION}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
{identity}WorkingDirectory={unit_value(ROOT)}
{exec_start_pre}ExecStart={unit_quote(PYTHON)} -u -m shizu --no-web
Environment=PYTHONUNBUFFERED=1
Environment={unit_quote("PATH=" + str(PYTHON.parent) + ":" + os.defpath)}
{extra_env}Restart=on-failure
RestartSec=5
TimeoutStartSec=3600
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
KeyringMode=private
SystemCallFilter=@system-service @network-io @io-event @resources @basic-io @file-system
SystemCallErrorNumber=EPERM
ReadOnlyPaths={readonly}
ReadOnlyPaths={unit_quote("-" + str(ROOT / ".installer"))}
ReadWritePaths={" ".join(rw_paths)}
ReadOnlyPaths={unit_quote(ROOT / "shizu" / "modules" / "core")}

[Install]
WantedBy={wanted_by}
"""


def resolve_service_user(args: argparse.Namespace, privileged: list[str]) -> tuple[str, str, str]:
    """Return (user, group, home) the service runs as."""
    if args.root:
        rec = pwd.getpwnam("root")
        return "root", "root", rec.pw_dir
    if args.create_user:
        name = args.create_user
        try:
            rec = pwd.getpwnam(name)
        except KeyError:
            if DRY:
                log(f"(dry-run) would create system user {name}")
                return name, name, f"/home/{name}"
            run(
                "useradd",
                "--system",
                "--create-home",
                "--shell",
                "/usr/sbin/nologin",
                name,
                prefix=privileged,
            )
            rec = pwd.getpwnam(name)
        return rec.pw_name, rec.pw_name, rec.pw_dir
    if args.service_user:
        try:
            rec = pwd.getpwnam(args.service_user)
        except KeyError:
            raise RuntimeError(f"--service-user {args.service_user} does not exist") from None
        return rec.pw_name, rec.pw_name, rec.pw_dir
    me = pwd.getpwuid(os.getuid())
    if me.pw_name == "root":
        raise RuntimeError(
            "Install Shizu as an ordinary user; a root service is refused. "
            "Use --root, --service-user, or --create-user."
        )
    return me.pw_name, me.pw_name, me.pw_dir


def hand_over_files(user: str, group: str, home: str, privileged: list[str]) -> None:
    """Make the real writable directories exist and belong to the service user."""
    targets = [ROOT / "data"]
    if home and home not in ("/nonexistent", "/"):
        targets += [Path(home) / ".config" / "shizu", Path(home) / ".cache"]
    current = pwd.getpwuid(os.getuid()).pw_name
    if user != current:
        run("chown", "-R", f"{user}:{group}", str(ROOT), prefix=privileged)
    for target in targets:
        if user != current:
            run("mkdir", "-p", str(target), prefix=privileged)
            run("chown", f"{user}:{group}", str(target), prefix=privileged)
        else:
            run("mkdir", "-p", str(target))


def install_unit(ctl: ServiceCtl, content: str, service_name: str, user_mode: bool) -> Path:
    if user_mode:
        path = USER_UNIT_DIR / service_name
        if DRY:
            log(f"(dry-run) would write {path}")
            print(content)
        else:
            USER_UNIT_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    else:
        path = UNIT_DIR / service_name
        if DRY:
            log(f"(dry-run) would write {path}")
            print(content)
        else:
            with tempfile.TemporaryDirectory(prefix="shizu-service-") as folder:
                staged = Path(folder) / service_name
                staged.write_text(content, encoding="utf-8")
                run("install", "-m", "644", str(staged), str(path), prefix=ctl.prefix)
    ctl.call("daemon-reload", check=False)
    return path


def dump_diagnostics(ctl: ServiceCtl, service_name: str, since: float) -> None:
    print(f"\n--- systemctl status {service_name} ---", flush=True)
    ctl.call("--no-pager", "status", service_name, check=False)
    print(f"--- journalctl -u {service_name} (tail) ---", flush=True)
    print(ctl.journal(service_name, since))


def watch_setup(
    ctl: ServiceCtl,
    service_name: str,
    since: float,
    want_link: bool,
) -> tuple[str, str]:
    """Poll the journal for the web link or the main process coming online.

    Web mode reports as soon as the setup link appears (the login then continues
    inside the service). Otherwise the wait is for "Shizu is online", which only
    the main ExecStart process emits — the setup-only stage prints a different,
    intermediate line and must not be mistaken for a running bot. The cold-start
    budget differs per mode (LINK_WAIT_TIMEOUT vs ONLINE_WAIT_TIMEOUT).
    Returns ("link", url) | ("done", line) | ("failed", "") | ("timeout", "").
    """
    timeout = LINK_WAIT_TIMEOUT if want_link else ONLINE_WAIT_TIMEOUT
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        text = ctl.journal(service_name, since)
        for line in text.splitlines():
            if want_link and WEB_LINK_MARKER in line:
                url = line.split(WEB_LINK_MARKER, 1)[1].lstrip(" :").strip()
                return "link", url
            if ONLINE_MARKER in line:
                return "done", line.strip()
        if ctl.state(service_name) == "failed":
            return "failed", ""
        time.sleep(2)
    return "timeout", ""


def diagnostics_block(ctl: ServiceCtl, service_name: str) -> str:
    flag = "--user " if ctl.user_mode else ""
    sudo = "" if ctl.user_mode else ("sudo " if ctl.prefix else "")
    journal_flag = "--user " if ctl.user_mode else ""
    return (
        f"  Status:  systemctl {flag}status {service_name}\n"
        f"  Logs:    journalctl {journal_flag}-u {service_name} -f\n"
        f"  Restart: {sudo}systemctl {flag}restart {service_name}\n"
        f"  Stop:    {sudo}systemctl {flag}stop {service_name}"
    )


def linger_note() -> str:
    """Actual Linger state for the current user (user-service mode only)."""
    user = pwd.getpwuid(os.getuid()).pw_name
    rc = run(
        "loginctl",
        "show-user",
        user,
        "-p",
        "Linger",
        "--value",
        check=False,
        capture=True,
        quiet=True,
        readonly=True,
    )
    value = (rc.stdout or "").strip()
    if value == "yes":
        return (
            "\nLinger подтверждён: служба переживает logout и стартует при загрузке.\n"
        )
    if value == "no":
        return (
            "\nLinger НЕ включён: служба работает только во время активного login-сеанса.\n"
            "Чтобы она пережила logout и стартовала при загрузке: sudo loginctl enable-linger $USER\n"
        )
    return (
        "\nНе удалось проверить Linger (loginctl недоступен). Без подтверждённого Linger\n"
        "пользовательская служба не гарантирована после logout: sudo loginctl enable-linger $USER\n"
    )


def start_systemd_service(
    args: argparse.Namespace,
    service_name: str,
    interface: str,
    mode: str,
) -> int:
    user_mode = mode == "user"
    privileged = [] if user_mode else ([] if os.geteuid() == 0 else ["sudo"])
    if mode == "system" and not DRY and os.geteuid() != 0 and not has_sudo():
        raise RuntimeError(
            "A system-level systemd service needs sudo, and no working sudo was found. "
            "Choose the user-level service or a manual start, or run the installer "
            "from a sudo-capable account."
        )
    ctl = ServiceCtl(privileged, user_mode)

    if user_mode:
        me = pwd.getpwuid(os.getuid())
        user, group, home = me.pw_name, me.pw_name, me.pw_dir
    else:
        user, group, home = resolve_service_user(args, privileged)

    # Terminal login happens in this terminal BEFORE the unit is enabled, so the
    # main bot process only ever starts after a successful authorization. A
    # service has no TTY, so the terminal unit carries no ExecStartPre at all.
    unit_interface = interface
    if interface == "terminal":
        env = os.environ.copy()
        if args.root:
            env["SHIZU_ALLOW_ROOT"] = "1"
        account_config()
        foreground_setup(env)
        unit_interface = None

    hand_over_files(user, group, home, privileged)
    content = render_unit(
        user=user,
        group=group,
        mode=mode,
        interface=unit_interface,
        setup_port=args.setup_port,
        allow_root=args.root,
        service_home=home,
    )
    install_unit(ctl, content, service_name, user_mode)

    # From here the unit is ours on disk: an interrupt must never delete it.
    global SERVICE_HANDED_OFF, HANDOVER_HINT
    SERVICE_HANDED_OFF = True
    reset_hint = (
        f"{'systemctl --user ' if user_mode else 'sudo systemctl '}reset-failed {service_name}"
    )
    HANDOVER_HINT = (
        f"The unit {service_name} stays installed; it was not removed.\n"
        f"{diagnostics_block(ctl, service_name)}\n"
        f"  If it stopped with start-limit-hit: {reset_hint}"
    )

    # Clear a stale start-limit from an earlier failed attempt, otherwise the
    # first start after a reinstall dies with start-limit-hit.
    ctl.call("reset-failed", service_name, check=False)

    since = time.time()
    enable = ctl.call("enable", "--now", service_name, check=False)
    scope = "user-level" if user_mode else "system-level"

    if enable.returncode != 0:
        dump_diagnostics(ctl, service_name, since)
        raise RuntimeError(
            f"The Shizu service ({service_name}) could not be enabled or started. "
            f"Diagnosis above. Retry by hand: "
            f"{'systemctl --user ' if user_mode else 'sudo systemctl '}restart {service_name}; "
            f"if it refuses to start again, run "
            f"{'systemctl --user ' if user_mode else 'sudo systemctl '}reset-failed {service_name} first."
        )

    log(f"{scope} service {service_name} enabled and starting")

    if DRY:
        log("(dry-run) no changes were made to the system")
        return 0

    result, payload = watch_setup(ctl, service_name, since, want_link=(interface == "web"))
    linger = linger_note() if user_mode else ""

    if result == "link":
        print(
            f"\nShizu is waiting for Telegram login inside the {scope} service.\n"
            f"Open this link to authorize: {payload}\n"
            f"When the login completes, the main bot process starts automatically.\n"
            f"This terminal is free again; Ctrl+C here does not stop Shizu.\n"
            f"{linger}\n"
            f"{diagnostics_block(ctl, service_name)}\n",
            flush=True,
        )
    elif result == "done":
        print(
            f"\nShizu is configured and running as a {scope} service.\n"
            f"{payload}\n{linger}\n"
            f"{diagnostics_block(ctl, service_name)}\n",
            flush=True,
        )
    elif result == "failed":
        dump_diagnostics(ctl, service_name, since)
        raise RuntimeError(
            f"The Shizu service ({service_name}) failed to start. Diagnosis above. "
            f"See the log: journalctl {'--user ' if user_mode else ''}-u {service_name} -e; "
            f"after fixing it, clear the start limit: "
            f"{'systemctl --user ' if user_mode else 'sudo systemctl '}reset-failed {service_name}"
        )
    else:
        print(
            f"\nShizu is still setting up after the wait timeout; the service keeps working.\n"
            f"Follow the progress: journalctl {'--user ' if user_mode else ''}-u {service_name} -f\n"
            f"{linger}\n"
            f"{diagnostics_block(ctl, service_name)}\n",
            flush=True,
        )

    save_state(
        {
            "service_name": service_name,
            "systemd_mode": mode,
            "interface_mode": interface,
            "service_user": user,
            "setup_port": args.setup_port,
        }
    )
    return 0


def start_manual_service(args: argparse.Namespace, interface: str) -> int:
    env = os.environ.copy()
    if args.root:
        env["SHIZU_ALLOW_ROOT"] = "1"
    if interface == "terminal":
        account_config()
        foreground_setup(env)
        cmd = ["bash", "start.sh", "--bg", "--no-web"]
    else:
        cmd = ["bash", "start.sh", "--bg"]
    log("Manual mode is a fallback: no boot start, no automatic restart.")
    run(*cmd, env=env, check=False)
    print(
        "\nShizu runs as a detached process (manual fallback, not a systemd service).\n"
        "  Status: bash start.sh status\n"
        "  Stop:   bash start.sh stop\n"
        "  Console log: data/console.log\n",
        flush=True,
    )
    save_state({"interface_mode": interface, "systemd_mode": "manual"})
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-start", action="store_true", help="Only prepare, do not launch anything")
    parser.add_argument("--no-web", action="store_true", help="Terminal setup instead of web setup")
    parser.add_argument("--interface-mode", choices=["web", "terminal"], help="Telegram login interface")
    parser.add_argument("--root", action="store_true", help="allow running Shizu service as root (not recommended)")
    parser.add_argument("--service-user", help="run service as existing system user")
    parser.add_argument("--create-user", help="create a new system user for the service")
    parser.add_argument("--skip-systemd", action="store_true", help="skip systemd service installation")
    parser.add_argument("--systemd-mode", choices=["system", "user", "manual", "skip"], help="run mode")
    parser.add_argument(
        "--service-name",
        help="override the per-clone service name (default: shizu_<folder>_<suffix>.service, generated once and kept in .installer/state.json)",
    )
    parser.add_argument(
        "--setup-port",
        type=int,
        default=None,
        help="pin the web setup port (default: Shizu picks a free port itself, as before)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the exact actions without changing the system")
    return parser.parse_args()


def main() -> int:
    global DRY
    args = parse_args()
    DRY = args.dry_run
    os.chdir(ROOT)
    os.umask(0o077)

    state = load_state()
    owned = find_owned_units()
    service_name = resolve_service_name(args, state, owned)
    interface = args.interface_mode or ("terminal" if args.no_web else "web")

    if DRY:
        log("(dry-run) planned actions only, nothing is executed or written")
        log(f"(dry-run) this clone's service name: {service_name}")

    if args.no_start:
        log(f"Setup stage skipped (--no-start). Service name: {service_name}")
        return 0

    if not DRY and not PYTHON.exists():
        raise RuntimeError("Shizu is not installed yet (missing .venv). Run: bash install.sh")

    if args.skip_systemd or args.systemd_mode == "skip":
        print(
            "\nDependencies are ready. Start Shizu manually with: bash start.sh\n"
            "Or run the installer again and choose a systemd service mode.",
            flush=True,
        )
        return 0

    systemd_ok = systemd_present()
    if args.systemd_mode in ("system", "user") and not systemd_ok:
        raise RuntimeError("systemd was requested but is not available on this system")

    mode = args.systemd_mode or choose_mode_interactive(systemd_ok, has_sudo())
    if mode not in ("system", "user", "manual", "skip"):
        raise RuntimeError(f"unknown mode: {mode}")

    if not systemd_ok and mode in ("system", "user"):
        raise RuntimeError("systemd was requested but is not available on this system")

    # Persist the per-clone name before anything is created, so an interrupted
    # run never orphans a unit under an unnamed identity or regenerates a new one.
    save_state({"service_name": service_name})
    guard_no_running_instance(service_name, owned)

    if mode == "manual":
        return start_manual_service(args, interface)
    return start_systemd_service(args, service_name, interface, mode)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        if SERVICE_HANDED_OFF:
            print(
                "\nInstaller interrupted. Shizu was already handed to systemd, "
                "so nothing of the service was rolled back.\n"
                f"{HANDOVER_HINT}",
                file=sys.stderr,
            )
            sys.exit(0)
        print(
            "\nInstallation stopped. Nothing was left half-configured. "
            "Run it again with: bash install.sh",
            file=sys.stderr,
        )
        sys.exit(130)
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"\nError: {error}", file=sys.stderr)
        sys.exit(1)
