# Shizu Copyright (C) 2023-2026  Ibeswipin

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Command policy for the terminal.

The old guard was a blacklist of first tokens, and the command was handed to
``asyncio.create_subprocess_shell`` — a real shell — so every bypass was
trivial: ``echo rm | sh``, ``bash -c "rm -rf …"``, ``$(…)``, backticks,
``base64 -d | sh``, ``python -c``, ``xargs``, ``find -exec``,
``sed 'e cmd'``, ``tar --checkpoint-action=exec:``, ``git config core.pager``,
``systemctl edit``, ``env``, ``cat /proc/self/environ``, ``sudo``, and
``timeout 5 rm -rf`` to dodge a first-token check.

This module is a whitelist over *parsed argv*, not a filter over a string:

* no shell is involved, so metacharacters have nothing to act on;
* wrapper prefixes are unwrapped recursively, so ``timeout 5 rm -rf /`` is
  judged as ``rm``;
* programs that turn one allowed argv into an arbitrary one (interpreters,
  ``xargs``, ``awk``, ``sed``, ``env``) are refused outright;
* per-binary verb and flag lists block the RCE and write options that survive
  argv parsing;
* every argument is path-checked, so a command cannot name the session file,
  ``db.json``, ``config.ini``, ``/proc/*/environ`` — and a mutating command
  cannot name the bot's own checkout either.

This is defence in depth, not a jail. The jail is the OS: run the command as an
unprivileged user in a throwaway directory (:func:`sandbox_prefix`) and keep the
bot's files unreadable to that user.
"""

import logging
import os
import re
import shlex
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

SERVICE_CHAT = 777000

# Metacharacters a shell would act on. Without a shell they are inert, but their
# presence means a shell pipeline was typed, so the command is refused rather
# than quietly passed to the program as literal text.
SHELL_METACHARS = (
    "|",
    ";",
    "&",
    "<",
    ">",
    "`",
    "$(",
    "${",
    "(",
    ")",
    "\n",
    "\r",
)

# Refused, grouped so the message says why. Nothing here is re-enabled by config.
DENY_REASONS = {
    "privilege escalation or container escape": (
        "sudo",
        "su",
        "doas",
        "pkexec",
        "runuser",
        "chroot",
        "unshare",
        "nsenter",
        "machinectl",
        "setpriv",
        "capsh",
        "runcon",
        "useradd",
        "userdel",
        "usermod",
        "groupadd",
        "groupdel",
        "gpasswd",
        "visudo",
        "crontab",
        "at",
        "batch",
        "insmod",
        "rmmod",
        "modprobe",
        "systemd-run",
        "docker",
        "podman",
        "kubectl",
        "crictl",
        "lxc",
        "qemu",
        "virsh",
    ),
    "process or kernel memory, which holds the session key": (
        "strace",
        "ltrace",
        "gdb",
        "perf",
        "valgrind",
        "ptrace",
        "dd",
        "mkfs",
        "mkfs.ext4",
        "fdisk",
        "sfdisk",
        "parted",
        "nvme",
    ),
    "power or process control, which can stop Shizu itself": (
        "shutdown",
        "reboot",
        "poweroff",
        "halt",
        "suspend",
        "hibernate",
        "init",
        "telinit",
        "kill",
        "pkill",
        "killall",
    ),
    "the process environment, which holds the API credentials": (
        "env",
        "printenv",
        "export",
        "unset",
    ),
    "a second command builder: one allowed argv becomes arbitrary code": (
        "sh",
        "bash",
        "dash",
        "zsh",
        "fish",
        "csh",
        "ksh",
        "tcsh",
        "ash",
        "busybox",
        "gnuplot",
        "awk",
        "gawk",
        "mawk",
        "nawk",
        "sed",
        "jq",
        "yq",
        "xargs",
        "parallel",
    ),
    "raw network or key material": (
        "nc",
        "ncat",
        "socat",
        "netcat",
        "ssh",
        "scp",
        "sftp",
        "openssl",
        "gpg",
        "gpg2",
        "tsocks",
        "proxychains",
    ),
}
DENY_ALWAYS = frozenset(name for names in DENY_REASONS.values() for name in names)

# Interpreters and downloaders the owner may re-enable individually.
INTERPRETERS = frozenset(
    {"python", "python2", "python3", "pypy", "pypy3", "perl", "ruby", "php", "node", "deno", "bun", "lua"}
)
DOWNLOADERS = frozenset({"curl", "wget", "aria2c", "rsync", "axel"})

# Inspection only: no writes, no command building.
READ_ONLY = frozenset(
    {
        "ls",
        "cat",
        "head",
        "tail",
        "tac",
        "wc",
        "stat",
        "file",
        "du",
        "df",
        "find",
        "tree",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "fd",
        "ag",
        "sort",
        "uniq",
        "cut",
        "tr",
        "paste",
        "diff",
        "sdiff",
        "comm",
        "cmp",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "sha512sum",
        "b2sum",
        "base64",
        "date",
        "uptime",
        "uname",
        "hostname",
        "domainname",
        "id",
        "whoami",
        "groups",
        "users",
        "w",
        "who",
        "last",
        "ps",
        "top",
        "free",
        "vmstat",
        "iostat",
        "mpstat",
        "lscpu",
        "lsmem",
        "lspci",
        "lsusb",
        "lsblk",
        "blkid",
        "findmnt",
        "getconf",
        "nproc",
        "sysctl",
        "locale",
        "which",
        "whereis",
        "man",
        "info",
        "echo",
        "printf",
        "seq",
        "column",
        "nl",
        "rev",
        "fold",
        "fmt",
        "expand",
        "unexpand",
        "hexdump",
        "xxd",
        "od",
        "strings",
        "cal",
        "true",
        "false",
        "sleep",
        "realpath",
        "basename",
        "dirname",
        "ip",
        "ss",
        "netstat",
        "dig",
        "nslookup",
        "host",
        "ping",
        "ping6",
        "traceroute",
        "mtr",
        "git",
        "systemctl",
        "journalctl",
        "loginctl",
        "resolvectl",
        "timedatectl",
        "localectl",
        "hostnamectl",
        "pip",
        "pip3",
        "uv",
        "ruff",
        "black",
        "mypy",
        "pytest",
        "pgrep",
        "dmesg",
        "yes",
    }
)

# Filesystem mutators: allowed, but each one is confirmed and path-checked.
MUTATORS = frozenset(
    {
        "rm",
        "mv",
        "cp",
        "mkdir",
        "touch",
        "ln",
        "chmod",
        "chown",
        "chgrp",
        "tar",
        "unzip",
        "gzip",
        "gunzip",
        "bzip2",
        "xz",
        "zstd",
    }
)

# Prefixes that only wrap another command. They are unwrapped so the inner
# command is the one judged.
PREFIXES = {
    "timeout": {
        "values": ("-k", "--kill-after", "-s", "--signal"),
        "duration": True,
    },
    "nice": {"values": ("-n", "--adjustment")},
    "ionice": {"values": ("-c", "-n", "-p", "--class", "--classdata", "--priority")},
    "nohup": {"values": ()},
    "stdbuf": {"values": ()},
    "command": {"values": ()},
    "time": {"values": ("-o", "-f", "--output", "--format")},
}

# Values that follow a wrapper flag and must be skipped while unwrapping.
DURATION_RE = re.compile(r"^(\d+(\.\d+)?[smhd]?|inf|infinity)$", re.I)

# Per-binary options that build a command, read a payload or write outside argv.
FLAG_DENY = {
    "find": ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fls", "-L", "-D"),
    "tar": (
        "--checkpoint",
        "--checkpoint-action",
        "--to-command",
        "-I",
        "--use-compress-program",
        "--sparse",
        "--listed-incremental",
        "--xattrs-include",
        "-T",
        "--files-from",
        "--anchored",
        "--null",
    ),
    "git": (
        "config",
        "clone",
        "pull",
        "push",
        "apply",
        "am",
        "init",
        "archival",
        "daemon",
        "svn",
        "filter-branch",
        "replace",
        "notes",
        "send-email",
        "request-pull",
        "credential",
        "credential-cache",
        "credential-store",
        "worktree",
        "submodule",
        "grep",
        "p4",
        "instaweb",
        "gui",
        "tzset",
        "fast-import",
    ),
    "systemctl": (
        "edit",
        "set-property",
        "revert",
        "link",
        "preset",
        "preset-all",
        "mask",
        "unmask",
        "switch",
        "reenable",
        "daemon-reload",
        "daemon-reexec",
        "import",
        "import-td",
        "enqueue",
        "capture",
        "get-default",
        "set-default",
        "interactive-start",
        "start",
        "stop",
        "restart",
        "reload",
        "reload-or-restart",
        "try-restart",
        "enable",
        "disable",
        "kill",
        "reset-failed",
        "suspend",
        "hibernate",
        "poweroff",
        "reboot",
        "default",
        "halt",
    ),
    "pip": ("--index-url", "--extra-index-url", "-i", "--find-links", "-f", "--target", "--prefix", "-e", "--editable", "--no-build-isolation"),
    "pip3": ("--index-url", "--extra-index-url", "-i", "--find-links", "-f", "--target", "--prefix", "-e", "--editable", "--no-build-isolation"),
    "uv": ("--index-url", "--extra-index-url", "-i", "--find-links", "--python", "--python-preference", "--no-build-isolation", "-e", "--requirements", "-r", "--directory", "-C"),
    "dmesg": ("-w", "--follow", "-f", "--raw", "-x", "--console-level"),
    "journalctl": ("-f", "--follow", "--root", "--new", "--setup-keys", "--flush", "--sync", "--smart-reboot", "--force-file-sync"),
    "base64": ("-o", "--output"),
    "rg": ("--pre", "--pre-glob", "-z", "--search-zip"),
    "findmnt": (),
}

# Verb grammars: what a multi-command binary may actually do. Only inspection
# verbs are listed; anything that mutates is refused here and reached through the
# core module that owns it (ShizuSystemd for units, ShizuUpdater for git).
SUBCOMMAND_ALLOW = {
    "git": frozenset(
        {
            "status",
            "log",
            "diff",
            "show",
            "blame",
            "shortlog",
            "describe",
            "rev-parse",
            "rev-list",
            "ls-files",
            "ls-remote",
            "reflog",
            "cat-file",
            "for-each-ref",
        }
    ),
    "systemctl": frozenset(
        {
            "status",
            "show",
            "is-active",
            "is-enabled",
            "is-failed",
            "list-units",
            "list-unit-files",
            "list-sockets",
            "list-timers",
            "list-machines",
            "cat",
            "help",
        }
    ),
    "pip": frozenset({"list", "show", "freeze", "outdated", "check", "info", "index", "cache", "debug"}),
    "pip3": frozenset({"list", "show", "freeze", "outdated", "check", "info", "index", "cache", "debug"}),
    "uv": frozenset({"version", "help", "pip", "python", "list", "show", "freeze", "outdated"}),
}

# ``uv`` nests a second grammar: ``uv pip <verb>``.
UV_PIP_VERBS = frozenset({"list", "show", "freeze", "outdated", "check"})

TRUSTED_INDEX_HOSTS = frozenset(
    {
        "pypi.org",
        "www.pypi.org",
        "pypi.python.org",
        "files.pythonhosted.org",
        "test.pypi.org",
    }
)

BIN_DIRS = ("/usr/bin", "/bin", "/usr/sbin", "/sbin", "/usr/local/bin", "/usr/local/sbin")

# Argument markers: the account, the token, the bot's own launcher.
PROTECTED_MARKERS = (
    ".session",
    "session-journal",
    "telethon_sessions",
    "config.ini",
    "db.json",
    "backup.key",
    ".shizu-backup",
    "shizu.log",
    "install.sh",
    "start.sh",
    "pyproject.toml",
    "shizu-installer.toml",
    "docker-compose.yml",
    "dockerfile",
    ".git",
    "/proc/",
    ".ssh",
    "authorized_keys",
    ".gnupg",
    "shadow",
    "sudoers",
)

# Directories of the checkout a mutator may never name.
OWNED_DIRS = ("shizu", ".git", "scripts", ".venv", ".installer", ".kilo", "assets", "web-resources")
OWNED_FILES = (
    "install.sh",
    "start.sh",
    "pyproject.toml",
    "shizu-installer.toml",
    "docker-compose.yml",
    "Dockerfile",
    ".dockerignore",
    "uv.lock",
    ".python-version",
    "db.json",
    "config.ini",
    "shizu.log",
)


@dataclass(frozen=True)
class Verdict:
    """Outcome of :func:`check`"""

    ok: bool
    argv: tuple = ()
    tier: str = "denied"
    reason: str = ""
    needs_confirm: bool = False
    binary: str = ""
    sandbox_note: str = ""
    warnings: tuple = field(default_factory=tuple)


def _normalize(token) -> str:
    text = str(token)
    try:
        return os.path.realpath(text).lower()
    except OSError:
        return os.path.abspath(text).lower()


def _protected_marker(token) -> str | None:
    """The account/bot marker this argument names, if any"""
    text = str(token).strip().lower()
    if not text:
        return None
    candidates = (text, _normalize(text))
    for marker in PROTECTED_MARKERS:
        if any(marker in candidate for candidate in candidates):
            return marker
    return None


def _owned_target(token, project: str) -> str | None:
    """The owned checkout path this argument names, if any"""
    if not project:
        return None
    normalized = _normalize(token)
    root = _normalize(project)
    if normalized == root:
        return os.path.basename(root.rstrip(os.sep)) or project
    if not normalized.startswith(root + os.sep):
        return None
    head, sep, _rest = normalized[len(root) + 1 :].partition(os.sep)
    if head in OWNED_DIRS:
        return head
    if not sep and head in OWNED_FILES:
        return head
    return None


def _unwrap(argv: list, depth: int = 0):
    """Strip wrapper prefixes so the real command is the one judged"""
    if depth > 8:
        return [], "command nesting is too deep"
    if not argv:
        return [], None
    head = Path(argv[0]).name
    spec = PREFIXES.get(head)
    if spec is None:
        return argv, None

    tail = argv[1:]
    values = spec.get("values", ())
    index = 0

    if spec.get("duration"):
        # `timeout [-s SIG|-k DUR] DURATION COMMAND…`
        while index < len(tail):
            token = tail[index]
            if not token.startswith("-"):
                break
            index += 1
            base = token.split("=", 1)[0]
            if base in values and "=" not in token:
                index += 1
        if index < len(tail) and DURATION_RE.match(tail[index]):
            index += 1

    while index < len(tail):
        token = tail[index]
        if not token.startswith("-"):
            break
        index += 1
        base = token.split("=", 1)[0]
        if base in values and "=" not in token:
            index += 1

    if index >= len(tail):
        return [], f"{head} has no command to run"
    return _unwrap(tail[index:], depth + 1)


def _resolve_binary(name: str, project: str, trusted_dirs: bool = False):
    """Absolute path of the binary, plus the reason it is unacceptable.

    ``trusted_dirs`` relaxes the directory requirement for binaries the owner
    added by hand (``uv`` and ``ruff`` commonly live in ``~/.local/bin``). The
    setuid and inside-the-checkout rules still apply to them.
    """
    if "/" in name:
        path = Path(name)
        if not path.is_absolute():
            return "", "a relative path is not a whitelisted binary"
        resolved = path.resolve()
        if not resolved.is_file():
            return "", f"{name} does not exist"
        if not os.access(resolved, os.X_OK):
            return "", f"{name} is not executable"
        mode = resolved.stat().st_mode
        if mode & (stat.S_ISUID | stat.S_ISGID):
            return "", "setuid/setgid binaries are refused"
        text = str(resolved).lower()
        if not trusted_dirs and not any(
            text.startswith(directory + os.sep) for directory in BIN_DIRS
        ):
            return "", f"{name} is outside the trusted bin directories"
        return str(resolved), None

    found = shutil.which(name)
    if not found:
        return "", f"{name} is not installed"
    resolved = Path(found).resolve()
    text = str(resolved).lower()
    if not trusted_dirs and not any(
        text.startswith(directory + os.sep) for directory in BIN_DIRS
    ):
        return "", f"{name} resolves outside the trusted bin directories ({resolved})"
    mode = resolved.stat().st_mode
    if mode & (stat.S_ISUID | stat.S_ISGID):
        return "", "setuid/setgid binaries are refused"
    if project and text.startswith(_normalize(project) + os.sep):
        return "", f"{name} lives inside the bot's own checkout"
    return str(resolved), None


def _verbs(argv: list) -> list:
    return [token for token in argv[1:] if not token.startswith("-")]


def _grammar(binary: str, argv: list):
    """Check the verb grammar of the multi-command binaries.

    Returns ``(reason, side_effects)``. These binaries are inspection-only, so
    the second value is always False; the mutating tier comes from MUTATORS.
    """
    name = Path(binary).name
    allow = SUBCOMMAND_ALLOW.get(name)
    if allow is None:
        return None, name in MUTATORS
    verbs = _verbs(argv)
    if not verbs:
        return f"{name} needs an explicit subcommand", False
    verb = verbs[0]
    if verb not in allow:
        return f"{name} {verb} is not allowed", False
    if name == "uv" and verb == "pip":
        if len(verbs) < 2 or verbs[1] not in UV_PIP_VERBS:
            return "uv pip only accepts " + ", ".join(sorted(UV_PIP_VERBS)), False
    return None, False


def _index_host(argv: list) -> str | None:
    """An untrusted package index named by the command, if any"""
    urls = []
    for index, token in enumerate(argv):
        if token in {"-i", "--index-url", "--extra-index-url", "--find-links", "-f"}:
            if index + 1 < len(argv):
                urls.append(argv[index + 1])
            continue
        for flag in ("--index-url=", "--extra-index-url=", "--find-links="):
            if token.startswith(flag):
                urls.append(token[len(flag) :])
    for url in urls:
        host = re.sub(r"^[a-z+]+://", "", str(url)).split("/", 1)[0].split("@")[-1].lower()
        if host and host not in TRUSTED_INDEX_HOSTS:
            return host
    return None


def check(
    command: str,
    *,
    allow_extra=(),
    allow_interpreters: bool = False,
    allow_downloaders: bool = False,
    project: str = "",
) -> Verdict:
    """Judge one command line against the whitelist.

    ``allow_extra`` is the owner's own list of binaries. ``project`` is the bot's
    checkout: a mutator may not name it, and a binary may not live inside it.

    There is no ``allow_shell`` on purpose. Permitting a shell would make every
    rule in this module decorative, because the shell re-interprets the arguments
    the whitelist just validated. An owner who wants a real shell uses the
    ``INSECURE_SHELL`` path in the terminal module, which runs the raw string in
    the OS sandbox and says so in the output.
    """
    raw = (command or "").strip()
    if not raw:
        return Verdict(False, reason="no command was given")

    for meta in SHELL_METACHARS:
        if meta in raw:
            return Verdict(
                False,
                reason=(
                    f"shell operator {meta!r} is refused: commands run without a shell, "
                    "so a pipeline would only reach the program as literal text"
                ),
            )

    try:
        parsed = shlex.split(raw, posix=True)
    except ValueError as error:
        return Verdict(False, reason=f"the command does not parse: {error}")
    if not parsed:
        return Verdict(False, reason="no command was given")

    argv, problem = _unwrap(parsed)
    if problem:
        return Verdict(False, reason=problem)
    if not argv:
        return Verdict(False, reason="no command was left after unwrapping")

    name = Path(argv[0]).name
    for reason, names in DENY_REASONS.items():
        if name in names:
            return Verdict(False, reason=f"{name} is refused: it is needed for {reason}")
    if name in INTERPRETERS and not allow_interpreters:
        return Verdict(
            False,
            reason=f"{name} is refused: an interpreter turns one allowed argv into arbitrary code",
        )
    if name in DOWNLOADERS and not allow_downloaders:
        return Verdict(False, reason=f"{name} is refused: it uploads and downloads arbitrary data")

    extra = {Path(item).name for item in allow_extra}
    permitted = READ_ONLY | MUTATORS | extra
    if allow_interpreters:
        permitted |= INTERPRETERS
    if allow_downloaders:
        permitted |= DOWNLOADERS
    if name not in permitted:
        return Verdict(False, reason=f"{name} is not in the terminal whitelist")

    binary, problem = _resolve_binary(argv[0], project, trusted_dirs=name in extra)
    if problem:
        return Verdict(False, reason=problem)

    mutating = (
        name in MUTATORS
        or name in DOWNLOADERS
        or _grammar(binary, argv)[1]
    )
    for token in argv[1:]:
        marker = _protected_marker(token)
        if marker:
            return Verdict(
                False,
                reason=(
                    f"the argument {token!r} names {marker}, which holds the account "
                    "session, the bot token or the bot's own source"
                ),
            )
        if mutating:
            owned = _owned_target(token, project)
            if owned:
                return Verdict(
                    False,
                    reason=(
                        f"the argument {token!r} names {owned!r} inside Shizu's own checkout; "
                        "a mutating command may not touch the bot's source or history"
                    ),
                )

    for token in argv[1:]:
        for flag in FLAG_DENY.get(name, ()):
            if token == flag or token.startswith(f"{flag}="):
                return Verdict(
                    False,
                    reason=f"{name} {flag} is refused: it builds a command, loads a payload or writes outside argv",
                )

    problem, side_effects = _grammar(binary, argv)
    if problem:
        return Verdict(False, reason=problem)

    if Path(binary).name in {"pip", "pip3", "uv"}:
        host = _index_host(argv)
        if host:
            return Verdict(
                False,
                reason=(
                    f"a package index outside {sorted(TRUSTED_INDEX_HOSTS)} is a supply-chain "
                    f"swap ({host})"
                ),
            )

    warnings = []
    if name == "top" and "-b" not in argv:
        warnings.append("top needs -b, otherwise it waits for a terminal that never answers")
    if name == "yes":
        warnings.append("yes produces endless output; the output buffer is capped")

    tier = "maintenance" if (mutating or side_effects) else "read-only"
    return Verdict(
        True,
        argv=tuple(argv),
        tier=tier,
        needs_confirm=tier == "maintenance",
        binary=binary,
        warnings=tuple(warnings),
    )


def sandbox_prefix(
    *,
    user: str = "",
    workdir: str = "",
    sudo_available: bool | None = None,
    systemd_available: bool | None = None,
):
    """The strongest isolation wrapper available, and a note naming it.

    The bot's files belong to the bot's user; terminal commands belong to
    somebody else. If the OS cannot provide that, the whitelist and the argument
    path check are all that stands, and the owner is told so in the output.
    """
    import pwd

    has_sudo = shutil.which("sudo") is not None if sudo_available is None else sudo_available
    has_systemd = (
        shutil.which("systemd-run") is not None
        if systemd_available is None
        else systemd_available
    )
    home = workdir or "/tmp"

    if user and user != os.environ.get("USER"):
        try:
            pwd.getpwnam(user)
        except KeyError:
            logger.warning("terminal sandbox user %s does not exist; falling back", user)
        else:
            if has_sudo:
                env = [
                    "env",
                    "-i",
                    f"PATH={os.defpath}",
                    "LANG=C.UTF-8",
                    f"HOME={home}",
                    f"TMPDIR={home}",
                ]
                return (
                    ["sudo", "-n", "-u", user, "--set-home", "--"] + env,
                    f"unprivileged user {user}",
                )
            logger.warning("terminal sandbox user %s requested but sudo is unavailable", user)

    if has_systemd:
        return (
            [
                "systemd-run",
                "--quiet",
                "--wait",
                "--pipe",
                "--scope",
                "-p",
                "PrivateTmp=yes",
                "-p",
                "ProtectSystem=strict",
                "-p",
                "ProtectHome=yes",
                "-p",
                "NoNewPrivileges=yes",
                "-p",
                "CapabilityBoundingSet=",
                "-p",
                "RestrictSUIDSGID=yes",
                "-p",
                "RestrictNamespaces=yes",
                "-p",
                "MemoryDenyWriteExecute=yes",
                "-p",
                "ProtectKernelTunables=yes",
                "-p",
                "ProtectKernelModules=yes",
                "-p",
                "ProtectControlGroups=yes",
                "-p",
                "LockPersonality=yes",
                "-p",
                "UMask=0077",
                "-p",
                f"WorkingDirectory={home}",
                "-p",
                f"BindPaths={home}",
            ],
            "systemd scope with ProtectSystem=strict",
        )

    return [], "no OS isolation: the whitelist and argument checks are the only wall"


def minimal_env(workdir: str = "") -> dict:
    """The environment a sandboxed command actually sees"""
    home = workdir or "/tmp"
    return {
        "PATH": os.defpath,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
        "HOME": home,
        "TMPDIR": home,
        "PYTHONUNBUFFERED": "1",
    }
