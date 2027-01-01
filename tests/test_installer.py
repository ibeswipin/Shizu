"""Installer behaviour tests (no root, no real systemd mutation).

Run: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
INSTALL_PY = ROOT / "scripts" / "install.py"
SHIZU_INSTALLER_PY = ROOT / "scripts" / "shizu_installer.py"
AUTH_PY = ROOT / "shizu" / "auth.py"

sys.path.insert(0, str(ROOT / "scripts"))
import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location("shizu_install", INSTALL_PY)
install = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(install)


def run_main(*argv):
    old_argv = sys.argv
    old_cwd = os.getcwd()
    buf = io.StringIO()
    sys.argv = ["install.py", *argv]
    try:
        with contextlib.redirect_stdout(buf):
            rc = install.main()
    finally:
        sys.argv = old_argv
        os.chdir(old_cwd)
    return rc, buf.getvalue()


class RenderUnitTests(unittest.TestCase):
    def render(self, **kw):
        params = dict(
            user="sh",
            group="sh",
            mode="system",
            interface="web",
            setup_port=None,
            allow_root=False,
            service_home=str(Path.home()),
        )
        params.update(kw)
        return install.render_unit(**params)

    def test_web_setup_separates_setup_from_main_process(self):
        text = self.render(interface="web")
        pre = [ln for ln in text.splitlines() if ln.startswith("ExecStartPre=")]
        start = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        self.assertEqual(len(pre), 1)
        self.assertEqual(len(start), 1)
        self.assertIn("--setup-only", pre[0])
        self.assertNotIn("--setup-only", start[0])
        self.assertIn("--no-web", start[0])

    def test_web_setup_port_is_auto_unless_pinned(self):
        self.assertNotIn("--port", self.render(interface="web"))
        pre = [ln for ln in self.render(interface="web", setup_port=9090).splitlines()
               if ln.startswith("ExecStartPre=")][0]
        self.assertIn("--port 9090", pre)

    def test_terminal_setup_refused_inside_a_service(self):
        # A service has no TTY: terminal login would hit EOF instantly.
        with self.assertRaises(ValueError):
            self.render(interface="terminal")

    def test_no_interface_means_no_exec_start_pre(self):
        text = self.render(interface=None)
        self.assertNotIn("ExecStartPre=", text)

    def test_system_mode_identity_and_boot(self):
        text = self.render(mode="system")
        self.assertIn("User=sh", text)
        self.assertIn("Group=sh", text)
        self.assertIn("WantedBy=multi-user.target", text)

    def test_user_mode_has_no_user_line_and_default_target(self):
        text = self.render(mode="user")
        self.assertNotIn("\nUser=", text)
        self.assertNotIn("\nGroup=", text)
        self.assertIn("WantedBy=default.target", text)

    def test_root_refused_without_override(self):
        with self.assertRaises(ValueError):
            self.render(user="root", group="root", allow_root=False)

    def test_root_override_sets_allow_env(self):
        text = self.render(user="root", group="root", allow_root=True)
        self.assertIn("Environment=SHIZU_ALLOW_ROOT=1", text)

    def test_hardening_and_writable_paths(self):
        text = self.render()
        self.assertIn("UMask=0077", text)
        self.assertIn("Restart=on-failure", text)
        self.assertIn("RestartSec=5", text)
        rw = [ln for ln in text.splitlines() if ln.startswith("ReadWritePaths=")][0]
        # The checkout itself stays read-only: .git must never be writable by
        # the service, or a module could rewrite the repository history.
        for expected in ("data", "modules", ".config/shizu"):
            self.assertIn(expected, rw)
        self.assertNotIn(".git", rw)
        self.assertIn(str(install.ROOT), text)

    def test_no_device_policy_that_would_break_stdin(self):
        # DevicePolicy=strict without DeviceAllow denies /dev/null and kills the
        # service in status=208/STDIN before Python starts.
        text = self.render()
        self.assertNotIn("DevicePolicy=", text)
        self.assertNotIn("DeviceAllow=", text)

    def test_web_setup_gets_start_timeout_headroom(self):
        # The default 90s TimeoutStartSec would kill the web login before a human
        # can open the link, scan the QR code and enter 2FA.
        text = self.render(interface="web")
        self.assertIn("TimeoutStartSec=3600", text)

    def test_working_directory_is_project_root(self):
        text = self.render()
        self.assertIn(f"WorkingDirectory={install.ROOT}", text)


class ServiceNameTests(unittest.TestCase):
    def ns(self, **kw):
        return mock.Mock(service_name=kw.get("service_name"))

    def test_generated_name_carries_folder_slug_and_suffix(self):
        name = install.generate_service_name(Path("/srv/instances/Alice"))
        self.assertRegex(name, r"^shizu_alice_[0-9a-f]{6}\.service$")

    def test_non_ascii_slug_falls_back_to_suffix_only(self):
        name = install.generate_service_name(Path("/home/sh/Проекты"))
        self.assertRegex(name, r"^shizu_[0-9a-f]{6}\.service$")

    def test_shizu_folder_does_not_double_the_word(self):
        name = install.generate_service_name(Path("/home/sh/Проекты/Shizu"))
        self.assertRegex(name, r"^shizu_[0-9a-f]{6}\.service$")

    def test_generated_names_are_unique(self):
        names = {install.generate_service_name(Path("/srv/alice")) for _ in range(50)}
        self.assertGreater(len(names), 40)

    def test_saved_suffixed_name_is_reused_stably(self):
        state = {"service_name": "shizu_alice_a1b2c3.service"}
        self.assertEqual(
            install.resolve_service_name(self.ns(), state, {}),
            "shizu_alice_a1b2c3.service",
        )

    def test_legacy_suffixless_name_is_reused_stably(self):
        state = {"service_name": "shizu_18ef2f0e.service"}
        self.assertEqual(
            install.resolve_service_name(self.ns(), state, {}),
            "shizu_18ef2f0e.service",
        )

    def test_bare_stable_name_regenerates_when_no_owned_unit(self):
        state = {"service_name": "shizu.service"}
        name = install.resolve_service_name(self.ns(), state, {})
        self.assertRegex(name, r"^shizu(_[a-z0-9-]+)?_[0-9a-f]{6}\.service$")

    def test_bare_stable_name_kept_when_owned_unit_exists(self):
        owned = {"shizu.service": Path("/etc/systemd/system/shizu.service")}
        state = {"service_name": "shizu.service"}
        self.assertEqual(
            install.resolve_service_name(self.ns(), state, owned), "shizu.service"
        )

    def test_state_loss_adopts_owned_unit_from_disk(self):
        owned = {"shizu_bob_deadbeef.service": Path("x")}
        self.assertEqual(
            install.resolve_service_name(self.ns(), {}, owned),
            "shizu_bob_deadbeef.service",
        )

    def test_explicit_custom_name_respected(self):
        self.assertEqual(
            install.resolve_service_name(self.ns(service_name="shizu-bot"), {}, {}),
            "shizu-bot.service",
        )

    def test_invalid_custom_name_refused(self):
        with self.assertRaises(ValueError):
            install.resolve_service_name(self.ns(service_name="bad name!"), {}, {})

    def test_other_clones_names_do_not_leak(self):
        # A saved name from another folder is this folder's identity; resolve
        # trusts the folder-local state and never scans foreign units.
        state = {"service_name": "shizu_carol_0a1b2c.service"}
        owned = {"shizu_dave_9f8e7d.service": Path("x")}
        self.assertEqual(
            install.resolve_service_name(self.ns(), state, owned),
            "shizu_carol_0a1b2c.service",
        )


class OwnedUnitTests(unittest.TestCase):
    def test_detects_own_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "shizu.service"
            unit.write_text(
                f"{install.DESCRIPTION}\nWorkingDirectory={install.ROOT}\n", encoding="utf-8"
            )
            self.assertTrue(install.owned_by_shizu(unit))

    def test_foreign_unit_not_claimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "shizu.service"
            unit.write_text("Description=Some other service\n", encoding="utf-8")
            self.assertFalse(install.owned_by_shizu(unit))

    def test_missing_unit_is_not_owned(self):
        self.assertFalse(install.owned_by_shizu(Path("/nonexistent/shizu.service")))


class DryRunTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(install, "find_owned_units", lambda: {})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_manual_web_dry_run_changes_nothing(self):
        state_before = install.STATE_FILE.read_text() if install.STATE_FILE.exists() else None
        with (
            mock.patch.object(install, "guard_no_running_instance", lambda name, owned: None),
        ):
            rc, out = run_main(
                "--systemd-mode", "manual", "--interface-mode", "web", "--dry-run"
            )
        self.assertEqual(rc, 0)
        self.assertIn("(dry-run)", out)
        self.assertIn("+ bash start.sh --bg", out)
        state_after = install.STATE_FILE.read_text() if install.STATE_FILE.exists() else None
        self.assertEqual(state_before, state_after)

    def test_systemd_user_web_dry_run_prints_unit_and_commands(self):
        with (
            mock.patch.object(install, "guard_no_running_instance", lambda name, owned: None),
            mock.patch.object(install, "has_sudo", lambda: False),
        ):
            rc, out = run_main(
                "--systemd-mode", "user", "--interface-mode", "web", "--dry-run"
            )
        self.assertEqual(rc, 0)
        self.assertIn("ExecStartPre=", out)
        self.assertIn("--setup-only", out)
        self.assertIn("+ systemctl --user enable --now shizu", out)
        self.assertIn("+ systemctl --user daemon-reload", out)


class SourceContractTests(unittest.TestCase):
    """Guards for the installer contracts from the design document."""

    def test_installer_clears_start_limit_before_enable(self):
        source = INSTALL_PY.read_text(encoding="utf-8")
        self.assertIn('ctl.call("reset-failed", service_name, check=False)', source)
        # enable --now must not raise blindly; diagnostics handle the failure
        self.assertIn(
            'enable = ctl.call("enable", "--now", service_name, check=False)', source
        )
        reset_pos = source.index('ctl.call("reset-failed"')
        enable_pos = source.index('ctl.call("enable", "--now"')
        self.assertLess(reset_pos, enable_pos)

    def test_online_wait_budget_exceeds_measured_cold_start(self):
        # Observed cold start to "Shizu is online": ~3.5 min. A 180s wait would
        # falsely report timeout on every healthy re-install.
        self.assertGreater(install.ONLINE_WAIT_TIMEOUT, 210)
        self.assertLessEqual(install.LINK_WAIT_TIMEOUT, 180)

    def test_linger_is_actually_probed_not_just_advised(self):
        source = INSTALL_PY.read_text(encoding="utf-8")
        self.assertIn('run(\n        "loginctl",\n        "show-user",', source)
        self.assertIn('"Linger"', source)
        self.assertIn('value == "yes"', source)
        # no unconditional promise of boot start for user services
        self.assertNotIn("starts on boot and survives logout", source)

    def test_no_dead_resolved_service_name(self):
        source = INSTALL_PY.read_text(encoding="utf-8")
        self.assertNotIn("RESOLVED_SERVICE_NAME", source)

    def test_guard_warns_in_dry_run_but_aborts_for_real(self):
        active = subprocess.CompletedProcess([], 0, "active", "")
        saved_dry = install.DRY
        try:
            with (
                mock.patch.object(install, "DRY", True),
                mock.patch.object(install.ServiceCtl, "call", return_value=active),
            ):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    install.guard_no_running_instance("shizu_x1y2z3.service", {})
                self.assertIn("(dry-run)", buf.getvalue())
            with (
                mock.patch.object(install, "DRY", False),
                mock.patch.object(install.ServiceCtl, "call", return_value=active),
            ):
                with self.assertRaises(RuntimeError):
                    install.guard_no_running_instance("shizu_x1y2z3.service", {})
        finally:
            install.DRY = saved_dry

    def test_installers_never_exec_into_bot(self):
        for path in (INSTALL_PY, SHIZU_INSTALLER_PY):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("os.execv", source, f"{path.name} must not replace itself")
            self.assertNotIn("execvp", source, f"{path.name} must not replace itself")

    def test_single_unit_builder(self):
        source = SHIZU_INSTALLER_PY.read_text(encoding="utf-8")
        self.assertNotIn("render_unit", source)
        self.assertNotIn("ExecStartPre", source)
        self.assertNotIn("ExecStart=", source)

    def test_install_sh_never_invents_service_name(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("generate_service_suffix", source)
        self.assertNotIn("RANDOM", source)
        self.assertNotIn("SERVICE_STABLE_NAME", source)
        self.assertNotIn('--service-name', source)

    def test_install_sh_dry_run_skips_existing_menu_and_state_writes(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn('[[ -z "${DRY_RUN:-}" ]]', source)
        self.assertIn('if [[ -n "${DRY_RUN:-}" ]]; then', source)

    def test_start_sh_checks_only_this_folders_services(self):
        source = (ROOT / "start.sh").read_text(encoding="utf-8")
        self.assertIn("Description=Shizu Telegram userbot", source)
        self.assertIn('grep -qF "$root"', source)

    def test_install_sh_prompts_for_sudo_password(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("ensure_sudo()", source)
        self.assertIn("sudo -v && return 0", source)
        # passwordless check first, interactive prompt only on a real terminal
        self.assertIn("sudo -n true 2>/dev/null", source)
        self.assertIn('[[ -t 0 && -t 2 ]]', source)
        # the old silent-skip wording must be gone
        self.assertNotIn("sudo требует пароль, пропускаем", source)

    def test_remove_owned_units_verifies_and_reports_failures(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        block = source.split("remove_owned_units()")[1].split("\n}\n")[0]
        self.assertIn('if [[ -f "$unit" ]]; then', block)
        self.assertIn("failed=$((failed + 1))", block)
        self.assertIn("return $failed", block)
        # the success message must live in the else-branch, never unconditionally
        self.assertLess(block.index('if [[ -f "$unit" ]]'), block.index("Удалён принадлежащий юнит"))

    def test_reinstall_aborts_before_db_reset_when_unit_removal_fails(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        block = source.split("reinstall_cleanup()")[1].split("\n}\n")[0]
        self.assertIn("if ! remove_owned_units; then", block)
        self.assertIn('die "Не удалось удалить systemd-юнит', block)
        # the guard must come before the database is moved aside
        self.assertLess(block.index("if ! remove_owned_units"), block.index('mv "$SHIZU_ROOT/db.json"'))

    def test_install_sh_reinstall_keeps_session_and_service_identity(self):
        source = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("reinstall_cleanup", source)
        self.assertIn("saved_service=$(get_service_name)", source)
        # The reinstall path must fall through to the fresh stages, never
        # re-exec itself (that would re-open the menu and lose the name).
        self.assertNotIn('exec bash "$SHIZU_ROOT/install.sh"', source)
        block = source.split("reinstall_cleanup()")[1].split("\n}\n")[0]
        # db.json is archived with mv, never removed
        self.assertIn('mv "$SHIZU_ROOT/db.json"', block)
        # session, config, key and the archive dir must not be rm-targeted
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith("rm "):
                for protected in (
                    "db.json",
                    "shizu.session",
                    "telethon_sessions",
                    "config.ini",
                    "backup.key",
                    "$SHIZU_ROOT/data",
                ):
                    self.assertNotIn(protected, stripped)
        # the recovery key is explicitly checked and kept
        self.assertIn("backup.key", block)

    def test_auth_web_setup_only_exits_instead_of_restart(self):
        tree = ast.parse(AUTH_PY.read_text(encoding="utf-8"))
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == "web_auth"
        )
        seg = ast.get_source_segment(AUTH_PY.read_text(encoding="utf-8"), fn)
        self.assertIn("setup_only", seg)
        self.assertIn("sys.exit(0)", seg)
        self.assertLess(seg.index("sys.exit(0)"), seg.index("utils.restart()"))


class RestartFlagTests(unittest.TestCase):
    """utils.restart() re-execs the bot; it must carry the launch flags over."""

    def _load_restart(self):
        src = (ROOT / "shizu" / "utils.py").read_text(encoding="utf-8")
        fn = next(
            n
            for n in ast.parse(src).body
            if isinstance(n, ast.FunctionDef) and n.name == "restart"
        )
        ns = {
            "contextlib": contextlib,
            "sys": sys,
            "os": os,
            "SafeMode": mock.Mock(),
            "database": mock.Mock(),
        }
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<restart>", "exec"), ns)
        return ns["restart"]

    def _exec_args(self, argv):
        restart = self._load_restart()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(os, "execl") as execl,
        ):
            restart()
        # execl(path, arg0, *argv): drop the interpreter path and its argv[0]
        return [str(a) for a in execl.call_args.args[2:]]

    def test_no_web_survives_restart(self):
        self.assertEqual(
            self._exec_args(["/x/shizu/__main__.py", "--no-web"]),
            ["-u", "-m", "shizu", "--no-web"],
        )

    def test_port_survives_restart(self):
        self.assertEqual(
            self._exec_args(["/x/shizu/__main__.py", "--port", "8080"]),
            ["-u", "-m", "shizu", "--port", "8080"],
        )

    def test_setup_only_never_reinstalls(self):
        self.assertEqual(
            self._exec_args(["/x/shizu/__main__.py", "--setup-only", "--no-web"]),
            ["-u", "-m", "shizu", "--no-web"],
        )

    def test_bare_launch_stays_bare(self):
        self.assertEqual(
            self._exec_args(["/x/shizu/__main__.py"]), ["-u", "-m", "shizu"]
        )


class ShellSyntaxTests(unittest.TestCase):
    @unittest.skipUnless(subprocess.run(["which", "bash"], capture_output=True).returncode == 0, "bash missing")
    def test_bash_scripts_parse(self):
        for script in ("install.sh", "start.sh"):
            rc = subprocess.run(["bash", "-n", str(ROOT / script)], capture_output=True, text=True)
            self.assertEqual(rc.returncode, 0, f"{script}: {rc.stderr}")

    def test_start_sh_help(self):
        rc = subprocess.run(
            ["bash", str(ROOT / "start.sh"), "--help"], capture_output=True, text=True
        )
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("manual fallback", rc.stdout)

    def test_save_state_recreates_missing_installer_dir(self):
        # Regression: reinstall wipes .installer, then stage_user saves state.
        lib = (ROOT / "install.sh").read_text(encoding="utf-8").replace('main "$@"', "")
        with tempfile.TemporaryDirectory() as tmp:
            lib_path = Path(tmp) / "lib.sh"
            lib_path.write_text(lib, encoding="utf-8")
            state = Path(tmp) / "lib" / ".installer" / "state.json"
            script = (
                f"source {lib_path}; "
                f"STATE_FILE='{state}'; "
                f"rm -rf '{Path(tmp) / 'lib' / '.installer'}'; "
                f"save_state '{{\"service_name\":\"shizu_1a2b3c.service\"}}'"
            )
            rc = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual(rc.returncode, 0, rc.stderr)
            self.assertTrue(state.exists())
            self.assertEqual(
                json.loads(state.read_text())["service_name"], "shizu_1a2b3c.service"
            )


if __name__ == "__main__":
    unittest.main()
