"""Root-free checks of the published isolation staging and helper contracts."""
import hashlib
import json
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "isolation/install_isolation.sh"
UNINSTALL = ROOT / "isolation/uninstall_isolation.sh"


def load_helper(name):
    path = ROOT / "isolation/bin" / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.stage = self.base / "stage"
        self.claude = self.base / "claude-bridge"
        self.codex = self.base / "codex-bot"
        (self.claude / "isolation/tools").mkdir(parents=True)
        self.codex.mkdir()
        for name in ("account-limits", "list-sessions", "session-title"):
            (self.claude / "isolation/tools" / name).write_text("#!/usr/bin/python3\n")
        for name in ("send_telegram_file_mcp.py", "delegate_to_codex_exchange_mcp.py"):
            (self.claude / name).write_text("#!/usr/bin/python3\n")
        for name in ("codex_send_telegram_file_mcp.py", "codex_rename_session_mcp.py", "delegate_to_claude_exchange_mcp.py"):
            (self.codex / name).write_text("#!/usr/bin/python3\n")
        self.args = [str(INSTALL), "--bridge-user", pwd.getpwuid(os.getuid()).pw_name,
                     "--destdir", str(self.stage), "--claude-bridge", str(self.claude),
                     "--codex-bot", str(self.codex)]

    def run_installer(self, *extra):
        return subprocess.run(self.args + list(extra), text=True, capture_output=True)

    def test_stage_content_and_modes(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        conf = self.stage / "etc/telegram-ai/tenants.conf"
        self.assertEqual(stat.S_IMODE(conf.stat().st_mode), 0o600)
        self.assertIn("REQUIRE_MOUNT=1", conf.read_text())
        self.assertIn("DISK_QUOTA_KB=4194304", conf.read_text())
        self.assertNotIn("@BRIDGE_USER@", conf.read_text())
        self.assertIn("loop,prjquota,nodev,nosuid", (self.stage / "etc/fstab").read_text())
        self.assertEqual(stat.S_IMODE((self.stage / "var/backups/ai-tenants/deleted").stat().st_mode) & 0o777, 0o700)
        for name in ("tenant-provision", "tenant-run", "tenant-firewall", "tenant-backup", "tenant-erase", "relay-instance", "m1-migrate-tenant"):
            path = self.stage / "usr/local/sbin" / name
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
            self.assertTrue(path.read_bytes().startswith(b"#!/usr/bin/python3\n"))
        for name in ("92-tenant-provision", "93-tenant-run", "96-tenant-erase", "97-relay-instance"):
            path = self.stage / "etc/sudoers.d" / name
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o440)
            self.assertIn(pwd.getpwuid(os.getuid()).pw_name, path.read_text())
        self.assertIn("/usr/local/sbin/tenant-erase [0-9]*",
                      (self.stage / "etc/sudoers.d/96-tenant-erase").read_text())
        self.assertIn("/usr/local/sbin/tenant-provision unlock *",
                      (self.stage / "etc/sudoers.d/92-tenant-provision").read_text())
        self.assertIn("/usr/local/sbin/relay-instance ensure-bridge",
                      (self.stage / "etc/sudoers.d/97-relay-instance").read_text())
        self.assertEqual(stat.S_IMODE((self.stage / "var/lib/telegram-ai/relay").stat().st_mode), 0o751)
        self.assertEqual(stat.S_IMODE((self.stage / "var/lib/telegram-ai").stat().st_mode), 0o711)
        self.assertEqual(stat.S_IMODE((self.stage / "var/lib/telegram-ai/relay/_state").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.stage / "var/lib/telegram-ai/relay/_config").stat().st_mode), 0o700)
        for name in ("account-limits", "list-sessions", "session-title"):
            self.assertEqual(stat.S_IMODE((self.stage / "opt/telegram-ai/tools" / name).stat().st_mode), 0o755)
        self.assertTrue((self.stage / "opt/telegram-ai/mcp/delegate_to_claude_exchange_mcp.py").exists())
        self.assertIn("RequiresMountsFor=/srv/ai-tenants", (self.stage / "etc/systemd/system/ai-tenants-backup.service").read_text())

    def test_idempotence_and_check(self):
        self.assertEqual(self.run_installer().returncode, 0)
        files = [p for p in self.stage.rglob("*") if p.is_file()]
        before = {p: (hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns) for p in files}
        self.assertEqual(self.run_installer().returncode, 0)
        self.assertEqual(before, {p: (hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns) for p in files})
        self.assertEqual(self.run_installer("--check").returncode, 0)
        (self.stage / "usr/local/sbin/tenant-run").write_text("changed\n")
        result = self.run_installer("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DIFF /usr/local/sbin/tenant-run", result.stdout)
        self.assertEqual((self.stage / "usr/local/sbin/tenant-run").read_text(), "changed\n")

    def test_relay_service_user_and_parent_mode(self):
        service_user = (pwd.getpwnam("nobody").pw_name if 20000 <= os.getuid() <= 29999
                        else pwd.getpwuid(os.getuid()).pw_name)
        options = ("--relay-service-user", service_user)
        result = self.run_installer(*options, "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"PLAN relay _state/_config owner {service_user}:telegram-relay", result.stdout)
        self.assertIn(f"PLAN add {service_user} to telegram-relay", result.stdout)
        self.assertFalse(self.stage.exists())
        result = self.run_installer(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        conf = self.stage / "etc/telegram-ai/tenants.conf"
        self.assertIn(f"RELAY_SERVICE_USER={service_user}\n", conf.read_text())
        self.assertEqual(self.run_installer(*options, "--check").returncode, 0)
        parent = self.stage / "var/lib/telegram-ai"
        parent.chmod(0o700)
        result = self.run_installer(*options, "--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DIFF /var/lib/telegram-ai mode 0711", result.stdout)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o700)
        self.assertEqual(self.run_installer(*options).returncode, 0)
        self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o711)
        for bad in ("Bad!", "a" * 33):
            result = self.run_installer("--relay-service-user", bad)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("invalid relay service user", result.stderr)
        result = self.run_installer("--relay-service-user", "nonexistent_relay_user_123")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not exist", result.stderr)

    def test_required_user_and_unsafe_config(self):
        result = subprocess.run([str(INSTALL), "--destdir", str(self.stage)], text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--bridge-user", result.stderr)
        self.assertEqual(self.run_installer().returncode, 0)
        conf = self.stage / "etc/telegram-ai/tenants.conf"
        conf.chmod(0o666)
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsafe tenants.conf", result.stderr)

    def test_no_image_and_uninstall_preserves_data(self):
        self.assertEqual(self.run_installer("--image-size", "none").returncode, 0)
        conf = self.stage / "etc/telegram-ai/tenants.conf"
        self.assertIn("REQUIRE_MOUNT=0", conf.read_text())
        self.assertIn("DISK_QUOTA_KB=0", conf.read_text())
        tenant = self.stage / "srv/ai-tenants/12345"
        tenant.mkdir()
        (tenant / "keep.txt").write_text("keep")
        result = subprocess.run([str(UNINSTALL), "--destdir", str(self.stage)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((tenant / "keep.txt").read_text(), "keep")
        self.assertTrue(conf.exists())
        self.assertFalse((self.stage / "usr/local/sbin/tenant-run").exists())
        self.assertFalse((self.stage / "usr/local/sbin/tenant-erase").exists())
        self.assertFalse((self.stage / "etc/sudoers.d/96-tenant-erase").exists())
        self.assertFalse((self.stage / "usr/local/sbin/relay-instance").exists())
        self.assertTrue((self.stage / "var/lib/telegram-ai/relay").exists())

    def test_custom_limits_hidepid_and_dry_run(self):
        options = ("--tenants-root", "/srv/custom-tenants", "--disk-quota-gb", "2",
                   "--inodes", "50000", "--memory-max", "2G", "--tenants-memory-max", "5G", "--hidepid")
        self.assertEqual(self.run_installer(*options, "--dry-run").returncode, 0)
        self.assertFalse(self.stage.exists())
        result = self.run_installer(*options)
        self.assertEqual(result.returncode, 0, result.stderr)
        conf = (self.stage / "etc/telegram-ai/tenants.conf").read_text()
        self.assertIn("TENANTS_ROOT=/srv/custom-tenants", conf)
        self.assertIn("DISK_QUOTA_KB=2097152", conf)
        self.assertIn("DISK_INODES=50000", conf)
        self.assertIn("MEMORY_MAX=2G", conf)
        self.assertIn("hidepid=2,gid=99998", (self.stage / "etc/fstab").read_text())
        self.assertIn("MemoryMax=5G", (self.stage / "etc/systemd/system/ai-tenants.slice.d/10-limits.conf").read_text())

    def test_admin_ids_are_validated_and_rendered(self):
        for bad in ("abc", "123", "123456,", "123456;rm"):
            result = self.run_installer("--admin-ids", bad)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn("--admin-ids", result.stderr)
        self.assertFalse(self.stage.exists())
        result = self.run_installer("--admin-ids", "123456,7654321")
        self.assertEqual(result.returncode, 0, result.stderr)
        conf = (self.stage / "etc/telegram-ai/tenants.conf").read_text()
        self.assertIn("ADMIN_IDS=123456,7654321", conf)
        self.assertIn("ADMIN_GROUP=aitenants-admin", conf)
        self.assertNotIn("@ADMIN_IDS@", conf)
        slice_file = self.stage / "etc/systemd/system/ai-admins.slice.d/10-limits.conf"
        self.assertIn("MemoryMax=9G", slice_file.read_text())
        # without the option the key stays empty: no administrator exists unless the owner asks for one
        other = self.base / "stage2"
        subprocess.run([str(INSTALL), "--bridge-user", pwd.getpwuid(os.getuid()).pw_name, "--destdir", str(other)],
                       text=True, capture_output=True, check=True)
        self.assertIn("ADMIN_IDS=\n", (other / "etc/telegram-ai/tenants.conf").read_text())

    def test_existing_config_only_gets_missing_keys(self):
        self.assertEqual(self.run_installer().returncode, 0)
        path = self.stage / "etc/telegram-ai/tenants.conf"
        original = path.read_text().replace("ALLOW_LOOPBACK_TCP=\n", "ALLOW_LOOPBACK_TCP=8765\n")
        original = original.replace("MEMORY_MAX=3G\n", "")
        path.write_text(original)
        path.chmod(0o600)
        self.assertEqual(self.run_installer().returncode, 0)
        result = path.read_text()
        self.assertIn("ALLOW_LOOPBACK_TCP=8765", result)
        self.assertEqual(result.count("MEMORY_MAX=3G"), 1)
        self.assertTrue(result.startswith(original))

    def test_relay_code_stages_at_service_path(self):
        result = self.run_installer("--relay-source", str(ROOT))
        self.assertEqual(result.returncode, 0, result.stderr)
        target = self.stage / "opt/telegram-ai/relay"
        for name in ("cmd_queue.py", "registry.py", "requirements.txt"):
            self.assertEqual((target / name).read_bytes(), (ROOT / name).read_bytes())
            self.assertEqual(stat.S_IMODE((target / name).stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        self.assertFalse((target / ".venv").exists())
        self.assertIn("/opt/telegram-ai/relay/.venv/bin/python /opt/telegram-ai/relay/cmd_queue.py",
                      (ROOT / "isolation/systemd/telegram-ai-relay.service.example").read_text())
        self.assertEqual(self.run_installer("--relay-source", str(ROOT)).returncode, 0)

    @unittest.skipUnless(shutil.which("visudo"), "visudo unavailable; sudoers syntax check skipped")
    def test_visudo(self):
        self.assertEqual(self.run_installer().returncode, 0)
        for name in ("92-tenant-provision", "93-tenant-run", "96-tenant-erase", "97-relay-instance"):
            path = self.stage / "etc/sudoers.d" / name
            result = subprocess.run(["visudo", "-cf", str(path)], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable; unit verification skipped")
    def test_systemd_units(self):
        self.assertEqual(self.run_installer().returncode, 0)
        units = list((self.stage / "etc/systemd/system").glob("ai-tenants-*.service"))
        units += list((self.stage / "etc/systemd/system").glob("ai-tenants-*.timer"))
        result = subprocess.run(["systemd-analyze", "verify", *map(str, units)], text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("nft"), "nft unavailable; nft syntax check skipped")
    def test_nft_ruleset(self):
        helper = load_helper("tenant-firewall")
        with mock.patch.object(helper.grp, "getgrnam", return_value=mock.Mock(gr_gid=30000)):
            rules = helper.render({"TENANT_GROUP": "aitenants", "ALLOW_LOOPBACK_TCP": ""})
        result = subprocess.run(["nft", "-c", "-f", "-"], input=rules, text=True, capture_output=True)
        if "Operation not permitted" in result.stderr:
            self.skipTest("nft -c requires netlink privileges on this host")
        self.assertEqual(result.returncode, 0, result.stderr)


class ProvisionLogicTests(unittest.TestCase):
    def setUp(self):
        self.helper = load_helper("tenant-provision")

    def test_quota_commands_and_inheritance(self):
        calls = []
        def fake_run(command):
            calls.append(command)
            return mock.Mock(returncode=0, stderr="")
        with mock.patch.object(self.helper, "run", side_effect=fake_run):
            self.assertTrue(self.helper.apply_disk_quota({"_quota_kb": 4096, "_inodes": 100,
                                                           "TENANTS_ROOT": "/tenants"}, "/tenants/12345", 20001, False))
        self.assertEqual(len(calls), 3)
        self.assertIn("+P", calls[1])
        self.assertEqual(calls[2][2:7], ["20001", "3584", "4096", "80", "100"])
        calls.clear()
        with mock.patch.object(self.helper, "run", side_effect=fake_run):
            self.helper.apply_disk_quota({"_quota_kb": 4096, "_inodes": 100,
                                          "TENANTS_ROOT": "/tenants"}, "/tenants/12345", 20001, True)
        self.assertEqual(len(calls), 1)

    def test_mount_requirement_and_config_validation(self):
        conf = dict(self.helper.DEFAULTS, REQUIRE_MOUNT="1", TENANTS_ROOT="/tenants", ADMINS_FILE="")
        with mock.patch.object(self.helper.os.path, "ismount", return_value=False):
            with self.assertRaises(SystemExit):
                self.helper.validate_conf(conf)
        conf["REQUIRE_MOUNT"] = "0"
        conf["DISK_QUOTA_KB"] = "invalid"
        with self.assertRaises(SystemExit):
            self.helper.validate_conf(conf)
        conf["DISK_QUOTA_KB"] = "1024"
        fake_stat = mock.Mock(st_uid=0, st_mode=stat.S_IFDIR | 0o711)
        with mock.patch.object(self.helper.os, "lstat", return_value=fake_stat):
            self.helper.validate_conf(conf)
        self.assertEqual(conf["_quota_kb"], 1024)


class TenantUnlockTests(unittest.TestCase):
    """Exercise account transitions with fake passwd/shadow entries and no system changes."""

    def setUp(self):
        self.provision = load_helper("tenant-provision")
        self.runner = load_helper("tenant-run")
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.conf = dict(self.provision.DEFAULTS, TENANTS_ROOT=str(self.base), REGISTRY_DIR=str(self.base / "registry"),
                         _lo=20000, _hi=29999, _admins=frozenset(), _quota_kb=0, _admin_quota_kb=0,
                         _inodes=0, _bridge_gid=None)
        self.uid = 20001
        self.home = str(self.base / "123456")
        self.password = "!locked"
        self.expiry = ""
        self.exists = True
        self.group = mock.Mock(gr_name="aitenants", gr_gid=20002)
        self.pw = mock.Mock(pw_name="t123456", pw_uid=self.uid, pw_gid=20002, pw_dir=self.home)
        self.groups = []
        self.commands = []
        for target, name, value, use_side_effect in (
                (self.provision.grp, "getgrnam", self.group, False),
                (self.provision.grp, "getgrall", self.groups, False),
                (self.provision.pwd, "getpwnam", self.fake_pw, True),
                (self.provision, "run", self.fake_run, True),
                (self.provision, "log", lambda _message: None, True),
                (self.provision, "apply_sudoers", lambda *_args: None, True)):
            patcher = mock.patch.object(target, name, **({"side_effect": value} if use_side_effect else {"return_value": value}))
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_pw(self, _user):
        if not self.exists:
            raise KeyError("missing")
        return self.pw

    def fake_run(self, command):
        self.commands.append(command)
        if command[:2] == ["/usr/bin/getent", "shadow"]:
            return mock.Mock(returncode=0, stdout=f"t123456:{self.password}:0:0:99999:7::{self.expiry}:\n", stderr="")
        if command[:3] == ["/usr/sbin/usermod", "-L", "-e"]:
            self.password, self.expiry = "!locked", command[3]
        elif command[:3] == ["/usr/sbin/usermod", "-e", ""]:
            self.expiry = ""
        return mock.Mock(returncode=0, stdout="", stderr="")

    def test_lock_unlock_status_and_runner_reuse_same_tenant(self):
        self.expiry = ""
        self.assertFalse(self.provision.shadow_state("t123456")["locked"])
        self.provision.lock(self.conf, "123456", "main")
        self.assertEqual(self.expiry, "1")
        self.assertTrue(self.provision.shadow_state("t123456")["locked"])
        info = self._status()
        self.assertTrue(info["locked"])
        with self.assertRaisesRegex(SystemExit, "2"):
            self._run_check(info)
        result = self.provision.unlock(self.conf, "123456", "main")
        self.assertEqual(result, {"id": "123456", "kind": "main", "user": "t123456",
                                  "unlocked": True, "was_locked": True})
        self.assertEqual(self.expiry, "")
        self.assertEqual(self.password, "!locked")
        info = self._status()
        self.assertFalse(info["locked"])
        self._run_check(info)
        self.assertEqual(self.provision.unlock(self.conf, "123456", "main")["was_locked"], False)
        self.assertEqual(sum(cmd[:3] == ["/usr/sbin/usermod", "-e", ""] for cmd in self.commands), 1)

    def _status(self):
        with mock.patch.object(self.provision.os, "lstat", side_effect=FileNotFoundError):
            return self.provision.status(self.conf, "123456", "main")

    def _run_check(self, info):
        info.update(home_ok=True, group_ok=True, uid_in_range=True, privileged_groups=[],
                    dir_private_ok=True, dir_owner_ok=True, dir_is_symlink=False, sudoers_ok=True)
        result = mock.Mock(returncode=0, stdout=json.dumps(info), stderr="")
        with mock.patch.object(self.runner.subprocess, "run", return_value=result), \
                mock.patch("pwd.getpwuid", return_value=self.pw):
            self.runner.check_tenant({"id": "123456", "kind": "main"})

    def test_refuses_missing_foreign_and_privileged_users(self):
        self.exists = False
        with self.assertRaises(SystemExit):
            self.provision.unlock(self.conf, "123456", "main")
        self.exists = True
        for attr, bad in (("pw_uid", 19999), ("pw_dir", "/other"), ("pw_gid", 9)):
            original = getattr(self.pw, attr)
            setattr(self.pw, attr, bad)
            with self.assertRaises(SystemExit, msg=attr):
                self.provision.unlock(self.conf, "123456", "main")
            setattr(self.pw, attr, original)
        self.groups.append(mock.Mock(gr_name="sudo", gr_mem=["t123456"]))
        with self.assertRaises(SystemExit):
            self.provision.unlock(self.conf, "123456", "main")
        self.assertFalse(any(cmd[:2] == ["/usr/sbin/usermod", "-e"] for cmd in self.commands))

    def test_delegate_and_password_protection(self):
        self.pw.pw_name = "t123456d"
        self.pw.pw_dir = str(self.base / "123456-delegate")
        self.expiry = "1"
        original = self.fake_run
        def delegate_run(command):
            result = original(command)
            if command[:2] == ["/usr/bin/getent", "shadow"]:
                result.stdout = result.stdout.replace("t123456:", "t123456d:")
            return result
        with mock.patch.object(self.provision, "run", side_effect=delegate_run):
            self.assertTrue(self.provision.unlock(self.conf, "123456", "delegate")["was_locked"])
            self.assertEqual(self.expiry, "")
            self.password = "hash"
            with self.assertRaises(SystemExit):
                self.provision.unlock(self.conf, "123456", "delegate")
        self.assertFalse(any("-U" in command for command in self.commands))

    def test_ensure_does_not_clear_expiry(self):
        self.provision.lock(self.conf, "123456", "main")
        with mock.patch.object(self.provision, "open_dir_nofollow", side_effect=lambda *_a, **_k: os.open(self.base, os.O_RDONLY)), \
                mock.patch.object(self.provision, "ensure_dir"), \
                mock.patch.object(self.provision, "share_codex_auth_with_delegate"), \
                mock.patch.object(self.provision, "apply_disk_quota", return_value=False), \
                mock.patch.object(self.provision.os, "stat", return_value=mock.Mock(st_mode=stat.S_IFDIR | 0o700,
                                                                                    st_uid=self.uid, st_gid=20002)), \
                mock.patch.object(self.provision, "acl_exact", return_value=True):
            self.provision.provision(self.conf, "123456", "main")
        self.assertEqual(self.expiry, "1")
        self.assertFalse(any(cmd[:2] == ["/usr/sbin/usermod", "-e"] for cmd in self.commands))


class AdministratorRoleTests(unittest.TestCase):
    """The administrator role: set only by the root-owned configuration, passwordless sudo through a validated
    sudoers entry, outside the tenant firewall group, and with sudo actually usable (no no_new_privs)."""

    def setUp(self):
        self.provision = load_helper("tenant-provision")
        self.run_helper = load_helper("tenant-run")
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.sudoers = Path(self.temp.name)
        patcher = mock.patch.object(self.provision, "SUDOERS_DIR", str(self.sudoers))
        patcher.start()
        self.addCleanup(patcher.stop)
        chown = mock.patch.object(self.provision.os, "chown")
        chown.start()
        self.addCleanup(chown.stop)
        self.visudo_calls = []

    def fake_run(self, command):
        self.visudo_calls.append(command)
        return mock.Mock(returncode=0, stderr="")

    def conf(self, **overrides):
        conf = dict(self.provision.DEFAULTS, TENANTS_ROOT="/tenants", BRIDGE_GROUP="bridgeg", ADMINS_FILE="", **overrides)
        fake_stat = mock.Mock(st_uid=0, st_mode=stat.S_IFDIR | 0o711)
        with mock.patch.object(self.provision.os, "lstat", return_value=fake_stat), \
                mock.patch.object(self.provision.pwd, "getpwnam"), \
                mock.patch.object(self.provision.grp, "getgrnam", return_value=mock.Mock(gr_gid=1234)):
            self.provision.validate_conf(conf)
        return conf

    def test_roles_come_only_from_the_configuration(self):
        conf = self.conf(ADMIN_IDS="123456, 654321")
        self.assertEqual(self.provision.role_of(conf, "123456", "main"), "admin")
        self.assertEqual(self.provision.role_of(conf, "654321", "main"), "admin")
        self.assertEqual(self.provision.role_of(conf, "999999", "main"), "member")
        # the separate delegate user of an administrator is an ordinary tenant
        self.assertEqual(self.provision.role_of(conf, "123456", "delegate"), "member")
        with self.assertRaises(SystemExit):
            self.conf(ADMIN_IDS="12ab")
        for bad in ("sudo", "aitenants", "bridgeg", "Bad Name"):
            with self.assertRaises(SystemExit, msg=bad):
                self.conf(ADMIN_GROUP=bad)

    def test_administrators_may_have_their_own_disk_quota(self):
        conf = self.conf(ADMIN_IDS="123456", DISK_QUOTA_KB="4194304", ADMIN_DISK_QUOTA_KB="12582912")
        self.assertEqual(self.provision.quota_for(conf, "member"), 4194304)
        self.assertEqual(self.provision.quota_for(conf, "admin"), 12582912)
        same = self.conf(ADMIN_IDS="123456", DISK_QUOTA_KB="4194304")
        self.assertEqual(self.provision.quota_for(same, "admin"), 4194304)
        with self.assertRaises(SystemExit):
            self.conf(ADMIN_DISK_QUOTA_KB="-1")
        calls = []
        with mock.patch.object(self.provision, "run", side_effect=lambda c: (calls.append(c) or mock.Mock(returncode=0, stderr="", stdout=""))):
            self.provision.apply_disk_quota(conf, "/tenants/123456", 20005, True, 12582912)
        setquota = next(c for c in calls if c[0].endswith("setquota"))
        self.assertEqual(setquota[3:5], [str(12582912 * 7 // 8), "12582912"])

    def test_administrator_workspace_keeps_the_acl_mask_open(self):
        # regression: ensure ran chmod 0700 on workspace each time, zeroing the ACL mask that carries the service
        # account's access to the repositories placed there
        for sub in ("workspace", ".private"):
            self.assertEqual(self.provision.dir_mode("admin", sub), 0o750)
            self.assertEqual(self.provision.dir_mode("member", sub), 0o700)
        for sub in (".claude-bridge", ".codex-bridge", ".auth", ".claude-delegate"):
            self.assertEqual(self.provision.dir_mode("admin", sub), 0o700)

    def test_sudoers_entry_is_validated_idempotent_and_revocable(self):
        old_umask = os.umask(0o077)  # tenant-provision runs with this umask; it must not weaken the entry's mode
        self.addCleanup(os.umask, old_umask)
        with mock.patch.object(self.provision, "run", side_effect=self.fake_run):
            self.provision.apply_sudoers("t123456", "admin")
            path = self.sudoers / "94-tenant-admin-t123456"
            self.assertEqual(path.read_text(), self.provision.sudoers_text("t123456"))
            self.assertIn("t123456 ALL=(ALL:ALL) NOPASSWD: ALL", path.read_text())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o440)
            self.assertTrue(self.provision.sudoers_ok("t123456", "admin"))
            self.assertFalse(self.provision.sudoers_ok("t123456", "member"))
            checked = len(self.visudo_calls)
            self.provision.apply_sudoers("t123456", "admin")  # already correct: no rewrite
            self.assertEqual(len(self.visudo_calls), checked)
            self.provision.apply_sudoers("t123456", "member")  # revoked
            self.assertFalse(path.exists())
            self.assertTrue(self.provision.sudoers_ok("t123456", "member"))

    def test_rejected_sudoers_entry_leaves_nothing_behind(self):
        refusing = mock.Mock(returncode=1, stderr="syntax error")
        with mock.patch.object(self.provision, "run", return_value=refusing):
            with self.assertRaises(SystemExit):
                self.provision.apply_sudoers("t123456", "admin")
        self.assertEqual(list(self.sudoers.iterdir()), [])

    def test_tenant_run_gives_administrators_sudo_and_their_own_slice(self):
        conf = dict(self.run_helper.DEFAULTS)
        member = {"id": "654321", "product": "bridge", "env": [], "role": "member"}
        admin = dict(member, id="123456", role="admin")
        pw = mock.Mock(pw_dir="/srv/ai-tenants/x", pw_name="tx")
        self.assertEqual(self.run_helper.build_env(conf, member, pw)["PATH"], self.run_helper.SAFE_PATH)
        self.assertEqual(self.run_helper.build_env(conf, admin, pw)["PATH"], self.run_helper.ADMIN_PATH)
        self.assertIn("/usr/sbin", self.run_helper.ADMIN_PATH)
        commands = {}
        for name, opts in (("member", member), ("admin", admin)):
            with mock.patch.object(self.run_helper.os.path, "exists", return_value=True), \
                    mock.patch.object(self.run_helper.os, "execv", side_effect=lambda binary, cmd, n=name: commands.update({n: cmd})):
                self.run_helper.run_scope(conf, ["tenant-run", opts["id"], "--", "claude"], opts)
        self.assertIn("--slice=ai-tenants-654321.slice", commands["member"])
        self.assertIn("MemoryMax=3G", commands["member"])
        self.assertIn("--slice=ai-admins.slice", commands["admin"])
        self.assertIn("MemoryMax=8G", commands["admin"])

    def test_no_new_privs_is_kept_for_members_and_dropped_for_administrators(self):
        for role, expect_call in (("member", True), ("admin", False)):
            libc = mock.Mock()
            libc.prctl.return_value = 0
            pw = mock.Mock(pw_uid=20001, pw_gid=1002, pw_dir="/srv/ai-tenants/x", pw_name="tx")
            with mock.patch.object(self.run_helper.ctypes, "CDLL", return_value=libc), \
                    mock.patch.object(self.run_helper.os, "setgroups"), mock.patch.object(self.run_helper.os, "setgid"), \
                    mock.patch.object(self.run_helper.os, "setuid", side_effect=[None, PermissionError]), \
                    mock.patch.object(self.run_helper.os, "getuid", return_value=20001), \
                    mock.patch.object(self.run_helper.os, "geteuid", return_value=20001), \
                    mock.patch.object(self.run_helper.os, "getgid", return_value=1002), \
                    mock.patch.object(self.run_helper.os, "getppid", return_value=2), \
                    mock.patch.object(self.run_helper.os, "umask"), mock.patch.object(self.run_helper.os, "makedirs"), \
                    mock.patch.object(self.run_helper.os, "chdir"), mock.patch.object(self.run_helper.os, "closerange"), \
                    mock.patch.object(self.run_helper.resource, "setrlimit"), \
                    mock.patch.object(self.run_helper, "resolve_program", return_value="/bin/true"), \
                    mock.patch.object(self.run_helper.os, "execve") as execve:
                self.run_helper.drop_and_exec({}, pw, {"TMPDIR": "/tmp/x"}, "workspace", "claude", [], role)
            called = any(c.args and c.args[0] == self.run_helper.PR_SET_NO_NEW_PRIVS for c in libc.prctl.call_args_list)
            self.assertEqual(called, expect_call, role)
            execve.assert_called_once()


class MigratorOwnershipScopeTests(unittest.TestCase):
    """`copy` must change ownership and modes only of what it wrote (regression: it recursed over the whole workspace,
    taking live repositories away from the services' account in an administrator tenant)."""

    def run_copy(self, project):
        m1 = load_helper("m1-migrate-tenant")
        base = Path(tempfile.mkdtemp(dir=Path(__file__).parent))
        self.addCleanup(shutil.rmtree, base, True)
        home, tenant = base / "home", base / "tenants" / "123456"
        for rel in ("workspace/dev/live-repo", ".claude-bridge", ".codex-bridge"):
            (tenant / rel).mkdir(parents=True)
        (tenant / "workspace/dev/live-repo/code.py").write_text("x")
        account = home / "claude" / "accounts" / "123456"
        (account / "projects").mkdir(parents=True)
        (account / ".credentials.json").write_text("{}")
        if project:
            (account / project).mkdir()
            (account / project / "file.txt").write_text("p")
        m1.HOME, m1.TENANTS_ROOT, m1.BRIDGE_USER = str(home), str(base / "tenants"), pwd.getpwuid(os.getuid()).pw_name
        m1.BRIDGES = {"claude": {"account": str(home / "claude" / "accounts" / "{id}"), "control": str(base / "cc" / "{id}"),
                                 "state": str(base / "s1.json")},
                      "codex": {"account": str(home / "codex" / "accounts" / "{id}"), "control": str(base / "xc" / "{id}"),
                                "state": str(base / "s2.json")}}
        calls = []

        def fake_sh(cmd):
            calls.append(list(cmd))
            if cmd[0].endswith("tenant-provision"):
                return mock.Mock(returncode=0, stdout=json.dumps({"uid": os.getuid(), "gid": os.getgid()}), stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(m1, "sh", side_effect=fake_sh), mock.patch.object(m1.os, "chown"):
            m1.copy("123456", project)
        return calls, str(tenant / "workspace")

    def touched(self, calls):
        return [c[-1] for c in calls if c and c[0] in ("chown", "chmod") and c[-1].startswith("/")]

    def test_workspace_is_not_walked_without_a_project(self):
        calls, workspace = self.run_copy(None)
        offenders = [p for p in self.touched(calls) if p == workspace + "/" or p.startswith(workspace + "/")]
        self.assertEqual(offenders, [])

    def test_only_the_project_directory_is_changed_inside_workspace(self):
        calls, workspace = self.run_copy("SunDay")
        inside = [p for p in self.touched(calls) if p.startswith(workspace + "/")]
        self.assertEqual(sorted(set(inside)), [workspace + "/SunDay"])
        self.assertTrue(all("live-repo" not in p for p in self.touched(calls)))


class TenantRoleTests(unittest.TestCase):
    """grant/revoke: only the root-owned file changes the list, statics are permanent, the home tree is re-grouped
    without following links and without touching the bridge's .exchange."""

    def setUp(self):
        self.role = load_helper("tenant-role")
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.admins = base / "admins"
        self.home = base / "tenants" / "123456"
        (self.home / "work" / "deep").mkdir(parents=True)
        (self.home / ".exchange" / "queue").mkdir(parents=True)
        (self.home / "work" / "deep" / "f.txt").write_text("x")
        self.outside = base / "outside.txt"
        self.outside.write_text("secret")
        (self.home / "work" / "link").symlink_to(self.outside)
        self.conf_template = dict(
            TENANTS_ROOT=str(base / "tenants"), USER_PREFIX="t", ADMIN_GROUP="adm", TENANT_GROUP="mem",
            ADMINS_FILE=str(self.admins), REGISTRY_DIR=str(base / "reg"), _static_admins=frozenset({"999999"}))
        self.calls, self.chowns, self.role_seen = [], [], []

        def read_admins(path):
            return frozenset(x.strip() for x in Path(path).read_text().splitlines() if x.strip() and not x.startswith("#")) \
                if Path(path).exists() else frozenset()

        def load():
            conf = dict(self.conf_template)
            conf["_admins"] = conf["_static_admins"] | read_admins(conf["ADMINS_FILE"])
            return conf

        def provision(conf, tid, kind):
            role = "admin" if tid in conf["_admins"] else "member"
            self.role_seen.append((tid, role))
            return {"id": tid, "role": role}

        def run_cmd(cmd):
            self.calls.append(list(cmd))
            return mock.Mock(returncode=0, stderr="", stdout="")

        patches = [
            mock.patch.object(self.role, "load", side_effect=load),
            mock.patch.object(self.role.P, "provision", side_effect=provision),
            mock.patch.object(self.role, "run_cmd", side_effect=run_cmd),
            mock.patch.object(self.role.pwd, "getpwnam", return_value=mock.Mock()),
            mock.patch.object(self.role.grp, "getgrnam", side_effect=lambda g: mock.Mock(gr_gid={"adm": 7001, "mem": 7002}[g])),
            mock.patch.object(self.role.os, "chown", side_effect=lambda *a, **k: self.chowns.append((a, k))),
            mock.patch.object(self.role.syslog, "syslog"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_grant_adds_the_id_regroups_and_converges(self):
        result = self.role.cmd_grant(self.role.load(), "123456")
        self.assertTrue(result["changed"])
        self.assertEqual(result["role"], "admin")
        self.assertIn("123456", self.admins.read_text().split())
        self.assertEqual(stat.S_IMODE(self.admins.stat().st_mode), 0o600)
        commands = [c[:3] for c in self.calls]
        self.assertIn(["/usr/bin/pkill", "-KILL", "-u"], commands)       # processes stopped first
        self.assertIn(["/usr/sbin/usermod", "-g", "adm"], commands)
        names = {a[0] for a, k in self.chowns if len(a) > 0 and isinstance(a[0], str)}
        self.assertIn("f.txt", names)
        self.assertNotIn("queue", names)                                  # .exchange is skipped completely
        self.assertNotIn(".exchange", names)
        for args, kwargs in self.chowns:
            if args and args[0] != "." and "dir_fd" in kwargs:
                self.assertIs(kwargs.get("follow_symlinks"), False)       # links are never followed
        self.assertTrue(all(str(self.outside) not in str(a) for a, _k in self.chowns))
        # idempotent: a second grant changes nothing
        self.calls.clear()
        self.assertFalse(self.role.cmd_grant(self.role.load(), "123456")["changed"])
        self.assertEqual([c for c in self.calls if "usermod" in c[0]], [])

    def test_revoke_returns_to_member_and_keeps_the_person(self):
        self.role.cmd_grant(self.role.load(), "123456")
        self.calls.clear()
        result = self.role.cmd_revoke(self.role.load(), "123456")
        self.assertTrue(result["changed"])
        self.assertEqual(result["role"], "member")
        self.assertNotIn("123456", self.admins.read_text().split())
        self.assertIn(["/usr/sbin/usermod", "-g", "mem"], [c[:3] for c in self.calls])

    def test_static_administrators_cannot_be_revoked(self):
        with self.assertRaises(SystemExit):
            self.role.cmd_revoke(self.role.load(), "999999")
        listing = self.role.cmd_list(self.role.load(), "")
        self.assertEqual(listing["static"], ["999999"])

    def test_arguments_are_validated(self):
        with mock.patch.object(self.role.os, "geteuid", return_value=0):
            for argv in (["tenant-role"], ["tenant-role", "grant"], ["tenant-role", "grant", "12ab"],
                         ["tenant-role", "grant", "123456", "extra"], ["tenant-role", "list", "1"],
                         ["tenant-role", "delete", "123456"], ["tenant-role", "grant", "../etc"]):
                with self.assertRaises(SystemExit, msg=argv):
                    self.role.main(argv)


class MigratorInputTests(unittest.TestCase):
    """The migrator runs as root and copies into workspace/<project>: the project name must stay one plain component."""

    def run_plan(self, project):
        return subprocess.run(["python3", str(ROOT / "isolation/bin/m1-migrate-tenant"), "plan", "123456",
                               "--bridge-user", "nobody", "--project", project], capture_output=True, text=True)

    def test_project_name_cannot_traverse(self):
        for bad in (".", "..", ".hidden", "a/b"):
            result = self.run_plan(bad)
            self.assertNotEqual(result.returncode, 0, bad)
            self.assertIn("bad project name", result.stderr, bad)
        self.assertNotIn("bad project name", self.run_plan("Project-1.2").stderr)


class BackupGuardTests(unittest.TestCase):
    """Backups share the root disk with the system: they must refuse to eat the last free space."""

    def setUp(self):
        self.helper = load_helper("tenant-backup")
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.helper.ROOT, self.helper.DEST = str(base / "tenants"), str(base / "dest")
        home = base / "tenants" / "123456"
        (home / "workspace").mkdir(parents=True)
        (home / "workspace" / "data.bin").write_bytes(b"x" * 4096)
        (home / "cache").mkdir()
        (home / "cache" / "skipped.bin").write_bytes(b"y" * 1_000_000)

    def test_estimate_skips_cache_dirs(self):
        self.assertEqual(self.helper.estimate_bytes(str(Path(self.helper.ROOT) / "123456")), 4096)

    def test_nobackup_marker_excludes_a_directory_tree(self):
        home = Path(self.helper.ROOT) / "123456"
        (home / "workspace" / "dev" / "repo").mkdir(parents=True)
        (home / "workspace" / "dev" / ".nobackup").write_text("")
        (home / "workspace" / "dev" / "repo" / "code.py").write_bytes(b"c" * 100000)
        self.assertEqual(self.helper.estimate_bytes(str(home)), 4096)
        usage = mock.Mock(free=self.helper.MIN_FREE_BYTES + 10 * 2**20)
        with mock.patch.object(self.helper.shutil, "disk_usage", return_value=usage):
            path = self.helper.snapshot("123456", "20260101-000001")
        import tarfile
        with tarfile.open(path) as archive:
            names = archive.getnames()
        self.assertTrue(any(n.endswith("workspace/data.bin") for n in names))
        self.assertFalse(any("/dev/" in n and n.endswith("code.py") for n in names))
        self.assertFalse(any(n.endswith("workspace/dev/repo") for n in names))

    def test_snapshot_refused_when_free_space_is_short(self):
        usage = mock.Mock(free=self.helper.MIN_FREE_BYTES + 100)  # floor + less than the 4096 bytes of data
        with mock.patch.object(self.helper.shutil, "disk_usage", return_value=usage):
            with self.assertRaises(RuntimeError):
                self.helper.snapshot("123456", "20260101-000000")
        self.assertEqual(list(Path(self.helper.DEST, "123456").glob("*")), [])

    def test_snapshot_written_when_space_is_enough(self):
        usage = mock.Mock(free=self.helper.MIN_FREE_BYTES + 10 * 2**20)
        with mock.patch.object(self.helper.shutil, "disk_usage", return_value=usage):
            path = self.helper.snapshot("123456", "20260101-000000")
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_deleted_archive_retention(self):
        deleted = Path(self.helper.DEST).parent / "deleted"
        deleted.mkdir()
        old = deleted / "123456-old.tar.gz"
        fresh = deleted / "123456-fresh.tar.gz"
        unrelated = deleted / "notes.txt"
        link = deleted / "link.tar.gz"
        for path in (old, fresh, unrelated):
            path.write_text("x")
        link.symlink_to(old)
        now = 2_000_000_000
        os.utime(old, (now - 31 * 86400, now - 31 * 86400))
        os.utime(fresh, (now, now))
        os.utime(unrelated, (now - 31 * 86400, now - 31 * 86400))
        self.helper.prune_deleted(now)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(link.is_symlink())


class TenantEraseTests(unittest.TestCase):
    def setUp(self):
        self.helper = load_helper("tenant-erase")
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "tenants"
        self.home = self.root / "123456"
        self.delegate = self.root / "123456-delegate"
        self.home.mkdir(parents=True)
        self.delegate.mkdir()
        (self.home / "data.txt").write_text("main")
        (self.delegate / "delegate.txt").write_text("delegate")
        (self.home / ".exchange").mkdir()
        (self.home / ".exchange" / "queue.txt").write_text("omit")
        (self.home / ".cache").mkdir()
        (self.home / ".cache" / "cache.txt").write_text("omit")
        (self.home / "work").mkdir()
        (self.home / "work" / ".nobackup").write_text("")
        (self.home / "work" / "save.txt").write_text("include")
        self.outside = base / "outside.txt"
        self.outside.write_text("outside")
        (self.home / "outside-link").symlink_to(self.outside)
        self.daily = base / "backups" / "daily" / "123456"
        self.daily.mkdir(parents=True)
        (self.daily / "old.tar.gz").write_text("old")
        self.helper.BACKUP_DEST = str(self.daily.parent)
        self.conf = {"TENANTS_ROOT": str(self.root), "USER_PREFIX": "t", "_lo": 1, "_hi": 60000,
                     "_admins": frozenset(), "ADMIN_GROUP": "aitenants-admin", "REGISTRY_DIR": str(base / "registry")}
        uid = os.getuid()
        self.pw = {"t123456": mock.Mock(pw_dir=str(self.home), pw_uid=uid, pw_gid=123),
                   "t123456d": mock.Mock(pw_dir=str(self.delegate), pw_uid=uid, pw_gid=123)}
        self.commands = []
        self.events = []
        self.shadow_line = "t123456:!locked:0:0:99999:7::1:"
        self.helper.P.SUDOERS_DIR = str(base / "sudoers")
        Path(self.helper.P.SUDOERS_DIR).mkdir()
        patches = [
            mock.patch.object(self.helper.pwd, "getpwnam", side_effect=lambda user: self.pw[user]),
            mock.patch.object(self.helper.subprocess, "run", side_effect=self.run_command),
            mock.patch.object(self.helper.syslog, "syslog"),
            mock.patch.object(self.helper.shutil, "disk_usage", return_value=mock.Mock(free=10**15)),
            mock.patch.object(self.helper.P.grp, "getgrgid", return_value=mock.Mock(gr_name="aitenants")),
            mock.patch.object(self.helper.P.grp, "getgrall", return_value=[]),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_command(self, cmd, **_kwargs):
        if cmd[:2] == ["/usr/bin/getent", "shadow"]:
            return mock.Mock(returncode=0, stderr="", stdout=self.shadow_line)
        self.commands.append(cmd)
        self.events.append(cmd[0].rsplit("/", 1)[-1])
        if cmd[0] == "/usr/sbin/userdel":
            self.pw.pop(cmd[1])
        if cmd[0] in ("/usr/bin/systemctl", "/usr/sbin/setquota", "/usr/sbin/userdel"):
            return mock.Mock(returncode=0, stderr="", stdout="")
        return mock.Mock(returncode=1, stderr="", stdout="")

    def test_rejects_static_and_dynamic_admins_without_changes(self):
        for admins in (frozenset({"123456"}), frozenset({"999999", "123456"})):
            self.conf["_admins"] = admins
            with self.assertRaises(SystemExit) as error:
                self.helper.erase(self.conf, "123456")
            self.assertEqual(error.exception.code, 2)
            self.assertTrue((self.home / "data.txt").exists())
            self.assertEqual(self.commands, [])

    def test_rejects_unlocked_user(self):
        self.shadow_line = "t123456:plain:0:0:99999:7:::"
        with self.assertRaises(SystemExit) as error:
            self.helper.erase(self.conf, "123456")
        self.assertEqual(error.exception.code, 2)
        self.assertTrue((self.home / "data.txt").exists())
        self.assertEqual(self.commands, [])

    def test_rejects_bad_id_and_symlink_home(self):
        with mock.patch.object(self.helper.os, "geteuid", return_value=0):
            for bad in ("12", "12345x", "../123456", "123456", "123456 7"):
                argv = ["tenant-erase", bad] if bad != "123456" else ["tenant-erase", bad, "extra"]
                with self.assertRaises(SystemExit) as error:
                    self.helper.main(argv)
                self.assertEqual(error.exception.code, 2)
        (self.home / "data.txt").unlink()
        self.home.rmdir() if not any(self.home.iterdir()) else shutil.rmtree(self.home)
        self.home.symlink_to(self.outside)
        with self.assertRaises(SystemExit):
            self.helper.erase(self.conf, "123456")
        self.assertEqual(self.outside.read_text(), "outside")

    def test_space_or_archive_failure_preserves_everything(self):
        with mock.patch.object(self.helper.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            with self.assertRaises(RuntimeError):
                self.helper.erase(self.conf, "123456")
        self.assertTrue((self.home / "data.txt").exists())
        with mock.patch.object(self.helper.tarfile, "open", side_effect=OSError("archive failed")):
            with self.assertRaises(OSError):
                self.helper.erase(self.conf, "123456")
        self.assertTrue((self.home / "data.txt").exists())
        self.assertTrue(self.daily.exists())
        self.assertFalse(any(cmd[0] in ("/usr/sbin/userdel", "/usr/sbin/setquota", "/usr/bin/systemctl")
                             for cmd in self.commands))

    def test_failed_archive_verification_preserves_everything(self):
        real_open = tarfile.open
        calls = 0

        def fail_verify(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise tarfile.ReadError("corrupt")
            return real_open(*args, **kwargs)

        with mock.patch.object(self.helper.tarfile, "open", side_effect=fail_verify):
            with self.assertRaises(tarfile.ReadError):
                self.helper.erase(self.conf, "123456")
        self.assertTrue((self.home / "data.txt").exists())
        self.assertTrue(self.daily.exists())
        self.assertEqual(list((self.daily.parent.parent / "deleted").glob("*")), [])
        self.assertFalse(any(cmd[0] in ("/usr/sbin/userdel", "/usr/sbin/setquota", "/usr/bin/systemctl")
                             for cmd in self.commands))

    def test_failed_tree_cleanup_preserves_identity(self):
        with mock.patch.object(self.helper, "empty_tree", side_effect=OSError("wipe failed")):
            with self.assertRaisesRegex(OSError, "wipe failed"):
                self.helper.erase(self.conf, "123456")
        self.assertEqual(set(self.pw), {"t123456", "t123456d"})
        self.assertFalse(any(cmd[0] in ("/usr/sbin/userdel", "/usr/sbin/setquota", "/usr/bin/systemctl")
                             for cmd in self.commands))

    def test_identity_operations_follow_archived_and_emptied_data(self):
        timeline = self.events
        archive = self.helper.archive_homes
        empty = self.helper.empty_tree
        rmdir = os.rmdir
        sudoers = Path(self.helper.P.sudoers_path("t123456"))
        sudoers.write_text("stale")

        def record_archive(*args):
            timeline.append("archive")
            return archive(*args)

        def record_empty(*args):
            timeline.append("empty")
            return empty(*args)

        def record_rmdir(path, **kwargs):
            if path in (str(self.home), str(self.delegate)):
                timeline.append("rmdir_home")
            return rmdir(path, **kwargs)

        with mock.patch.object(self.helper, "archive_homes", side_effect=record_archive), \
                mock.patch.object(self.helper, "empty_tree", side_effect=record_empty), \
                mock.patch.object(self.helper.os, "rmdir", side_effect=record_rmdir):
            result = self.helper.erase(self.conf, "123456")
        self.assertTrue(result["identity_removed"])
        self.assertLess(timeline.index("archive"), timeline.index("empty"))
        self.assertLess(timeline.index("empty"), timeline.index("systemctl"))
        self.assertLess(timeline.index("systemctl"), timeline.index("setquota"))
        self.assertLess(timeline.index("setquota"), timeline.index("userdel"))
        self.assertLess(timeline.index("userdel"), timeline.index("rmdir_home"))
        self.assertEqual([cmd[1] for cmd in self.commands if cmd[0] == "/usr/sbin/userdel"],
                         ["t123456", "t123456d"])
        self.assertEqual([cmd[2:7] for cmd in self.commands if cmd[0] == "/usr/sbin/setquota"],
                         [[str(os.getuid()), "0", "0", "0", "0"]] * 2)
        self.assertFalse(sudoers.exists())

    def test_userdel_failure_keeps_data_success_and_can_retry(self):
        original = self.run_command

        def fail_userdel(cmd, **kwargs):
            if cmd[:2] == ["/usr/sbin/userdel", "t123456"]:
                self.commands.append(cmd)
                return mock.Mock(returncode=1, stderr="userdel failed", stdout="")
            return original(cmd, **kwargs)

        with mock.patch.object(self.helper.subprocess, "run", side_effect=fail_userdel):
            result = self.helper.erase(self.conf, "123456")
        self.assertIn("archive", result)
        self.assertTrue(result["removed_entries"])
        self.assertFalse(result["identity_removed"])
        self.assertIn("userdel failed", result["identity_error"])
        self.assertTrue(self.home.exists())
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(self.helper.erase(self.conf, "123456"),
                         {"id": "123456", "already_empty": True, "identity_removed": True})

    def test_partial_userdel_failure_can_retry_without_new_archive(self):
        original = self.run_command

        def fail_delegate(cmd, **kwargs):
            if cmd[:2] == ["/usr/sbin/userdel", "t123456d"]:
                return mock.Mock(returncode=1, stderr="delegate failure", stdout="")
            return original(cmd, **kwargs)

        with mock.patch.object(self.helper.subprocess, "run", side_effect=fail_delegate):
            result = self.helper.erase(self.conf, "123456")
        self.assertFalse(result["identity_removed"])
        self.assertNotIn("t123456", self.pw)
        self.assertIn("t123456d", self.pw)
        self.assertEqual(self.helper.erase(self.conf, "123456"),
                         {"id": "123456", "already_empty": True, "identity_removed": True})
        self.assertEqual(len(list(Path(result["archive"]).parent.glob("*.tar.gz"))), 1)

    def test_invalid_uid_and_user_name_never_reach_userdel(self):
        self.pw["t123456"].pw_uid = 60001
        with self.assertRaises(SystemExit):
            self.helper.erase(self.conf, "123456")
        self.assertFalse(any(cmd[0] == "/usr/sbin/userdel" for cmd in self.commands))
        self.pw["t123456"].pw_uid = os.getuid()
        names = self.helper.P.names

        def bad_name(conf, tid, kind):
            user, home = names(conf, tid, kind)
            return ("wrong" if kind == "main" else user), home

        with mock.patch.object(self.helper.P, "names", side_effect=bad_name):
            result = self.helper.remove_identity(self.conf, "123456", ["wrong"], [])
        self.assertFalse(result["identity_removed"])
        self.assertFalse(any(cmd[0] == "/usr/sbin/userdel" for cmd in self.commands))

    def test_privileged_group_blocks_identity_removal(self):
        with mock.patch.object(self.helper.P.grp, "getgrgid", return_value=mock.Mock(gr_name="sudo")):
            result = self.helper.erase(self.conf, "123456")
        self.assertFalse(result["identity_removed"])
        self.assertIn("privileged primary group", result["identity_error"])
        self.assertFalse(any(cmd[0] == "/usr/sbin/userdel" for cmd in self.commands))

    def test_nonempty_home_is_reported_without_recursive_removal(self):
        original = self.run_command

        def write_after_wipe(cmd, **kwargs):
            if cmd[:2] == ["/usr/sbin/userdel", "t123456"]:
                (self.home / "new.txt").write_text("new")
            return original(cmd, **kwargs)

        with mock.patch.object(self.helper.subprocess, "run", side_effect=write_after_wipe):
            result = self.helper.erase(self.conf, "123456")
        self.assertFalse(result["identity_removed"])
        self.assertIn("not empty", result["identity_error"])
        self.assertEqual(result["home_left"], [str(self.home)])
        self.assertEqual((self.home / "new.txt").read_text(), "new")
        self.assertFalse(self.delegate.exists())

    def test_absent_slice_is_not_an_identity_failure(self):
        original = self.run_command

        def absent_slice(cmd, **kwargs):
            if cmd[0] == "/usr/bin/systemctl":
                self.commands.append(cmd)
                return mock.Mock(returncode=5, stderr="Unit ai-tenants-123456.slice not loaded.", stdout="")
            return original(cmd, **kwargs)

        with mock.patch.object(self.helper.subprocess, "run", side_effect=absent_slice):
            result = self.helper.erase(self.conf, "123456")
        self.assertTrue(result["identity_removed"])
        identity_logs = [call.args[1] for call in self.helper.syslog.syslog.call_args_list
                         if len(call.args) > 1 and "removed tenant identity" in call.args[1]]
        self.assertEqual(len(identity_logs), 1)
        self.assertIn("t123456,t123456d", identity_logs[0])
        self.assertNotIn("archive=", identity_logs[0])

    def test_delegate_account_without_home_is_removed(self):
        shutil.rmtree(self.delegate)
        result = self.helper.erase(self.conf, "123456")
        self.assertTrue(result["identity_removed"])
        self.assertEqual(self.pw, {})

    def test_success_then_already_empty(self):
        result = self.helper.erase(self.conf, "123456")
        self.assertEqual(result["id"], "123456")
        self.assertGreater(result["archive_bytes"], 0)
        self.assertGreater(result["removed_entries"], 0)
        self.assertEqual(result["removed_snapshots"], 1)
        self.assertTrue(result["identity_removed"])
        self.assertFalse(self.home.exists())
        self.assertFalse(self.delegate.exists())
        self.assertEqual(self.pw, {})
        self.assertFalse(self.daily.exists())
        self.assertEqual(self.outside.read_text(), "outside")
        with tarfile.open(result["archive"]) as archive:
            names = archive.getnames()
            self.assertIn("main/data.txt", names)
            self.assertIn("delegate/delegate.txt", names)
            self.assertIn("main/work/save.txt", names)
            self.assertIn("main/outside-link", names)
            self.assertNotIn("main/.exchange/queue.txt", names)
            self.assertNotIn("main/.cache/cache.txt", names)
        self.assertEqual(stat.S_IMODE(Path(result["archive"]).stat().st_mode), 0o600)
        self.assertEqual(self.helper.erase(self.conf, "123456"),
                         {"id": "123456", "already_empty": True, "identity_removed": True})
        self.assertEqual(len(list(Path(result["archive"]).parent.glob("*.tar.gz"))), 1)

    def test_empty_home_drops_daily_snapshots_without_archive(self):
        shutil.rmtree(self.home)
        shutil.rmtree(self.delegate)
        self.home.mkdir()
        self.delegate.mkdir()
        self.assertEqual(self.helper.erase(self.conf, "123456"),
                         {"id": "123456", "already_empty": True, "identity_removed": True})
        self.assertFalse(self.daily.exists())
        self.assertFalse((self.daily.parent.parent / "deleted").exists())
        self.assertFalse(self.home.exists())
        self.assertFalse(self.delegate.exists())

    def test_file_appearing_before_process_stop_is_archived(self):
        shutil.rmtree(self.home)
        shutil.rmtree(self.delegate)
        self.home.mkdir()
        self.delegate.mkdir()
        original = self.run_command
        wrote = False

        def write_before_stop(cmd, **kwargs):
            nonlocal wrote
            if cmd[:2] == ["/usr/bin/pkill", "-KILL"] and not wrote:
                (self.home / "late.txt").write_text("late")
                wrote = True
            return original(cmd, **kwargs)

        with mock.patch.object(self.helper.subprocess, "run", side_effect=write_before_stop):
            result = self.helper.erase(self.conf, "123456")
        self.assertTrue(result["identity_removed"])
        with tarfile.open(result["archive"]) as archive:
            self.assertIn("main/late.txt", archive.getnames())

    def test_foreign_filesystem_is_refused(self):
        original = os.stat

        def foreign(name, *args, **kwargs):
            result = original(name, *args, **kwargs)
            if name == "data.txt" and kwargs.get("dir_fd") is not None:
                return mock.Mock(st_dev=result.st_dev + 1, st_mode=result.st_mode, st_size=result.st_size)
            return result

        with mock.patch.object(self.helper.os, "stat", side_effect=foreign):
            with self.assertRaises(RuntimeError):
                self.helper.erase(self.conf, "123456")
        self.assertTrue((self.home / "data.txt").exists())
        self.assertEqual(self.commands, [])


if __name__ == "__main__":
    unittest.main()
