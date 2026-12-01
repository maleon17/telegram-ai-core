"""Exercise the root helper with a temporary tree and mocked identity calls."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock


HELPER = Path(__file__).resolve().parents[1] / "bin/relay-instance"
loader = importlib.machinery.SourceFileLoader("relay_instance_tested", str(HELPER))
spec = importlib.util.spec_from_loader(loader.name, loader)
helper = importlib.util.module_from_spec(spec)
loader.exec_module(helper)
REAL_ROOT_FD = helper.root_fd
REAL_CONFIG = helper.config
REAL_FSTAT = os.fstat
REAL_LSTAT = os.lstat


class RelayInstanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "relay"
        self.root.mkdir()
        self.gid = self.root.stat().st_gid
        self.account = mock.Mock(pw_name="t12345", pw_uid=os.getuid(), pw_gid=self.gid,
                                 pw_dir="/srv/ai-tenants/12345")
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(helper, "ROOT", str(self.root)).start()
        mock.patch.object(helper, "config", return_value={"USER_PREFIX": "t", "UID_MIN": "1001",
                                                          "UID_MAX": "59999", "TENANTS_ROOT": "/srv/ai-tenants",
                                                          "_uid_range": (0, 59999)}).start()
        mock.patch.object(helper.pwd, "getpwnam", return_value=self.account).start()
        mock.patch.object(helper.os, "getgrouplist", return_value=[self.gid]).start()
        mock.patch.object(helper.grp, "getgrgid", return_value=mock.Mock(gr_name="aitenants")).start()
        self.acl = mock.patch.object(helper.subprocess, "run", return_value=mock.Mock(returncode=0)).start()
        mock.patch.object(helper, "root_fd", side_effect=lambda values=None: (os.open(self.root, helper.FLAGS), self.gid)).start()
        mock.patch.object(helper.os, "fchown", return_value=None).start()

    def test_ensure_status_idempotence_and_empty_remove(self):
        helper.run("ensure", "worker", "12345")
        self.assertEqual(len(helper.LEAVES), 10)
        (self.root / "worker/uploads").rmdir()
        helper.run("ensure", "worker", "12345")
        self.assertEqual(self.acl.call_count, 2 * len(helper.LEAVES))
        self.assertTrue(any("d:u:t12345:rwX" in call.args[0] for call in self.acl.call_args_list))
        helper.run("status", "worker")
        for leaf in helper.LEAVES:
            path = self.root / "worker" / leaf
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o2770)
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(path.stat().st_gid, self.gid)
        helper.run("remove", "worker")
        self.assertFalse((self.root / "worker").exists())

    def test_nonempty_and_linked_directories_refused(self):
        helper.run("ensure", "worker", "12345")
        (self.root / "worker/ask_queue/item.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "not empty"):
            helper.run("remove", "worker")
        self.assertTrue((self.root / "worker").exists())
        (self.root / "worker/ask_queue/item.json").unlink()
        (self.root / "worker/tool_context").rmdir()
        (self.root / "worker/tool_context").symlink_to(self.root / "worker/ask_queue")
        with self.assertRaises(OSError):
            helper.run("status", "worker")

    def test_invalid_instance_and_tenant_identity_refused(self):
        for instance in ("../x", "x/y", "_state", "_config", "_bridge"):
            with self.assertRaises(ValueError):
                helper.run("ensure", instance, "12345")
        with self.assertRaises(ValueError):
            helper.run("ensure", "worker", "x")
        with mock.patch.object(helper.pwd, "getpwnam", side_effect=KeyError):
            with self.assertRaisesRegex(ValueError, "does not exist"):
                helper.run("ensure", "worker", "12345")
        self.account.pw_uid = 60000
        with self.assertRaisesRegex(ValueError, "uid outside"):
            helper.run("ensure", "worker", "12345")
        self.account.pw_uid = os.getuid()
        with mock.patch.object(helper.grp, "getgrgid", return_value=mock.Mock(gr_name="sudo")):
            with self.assertRaisesRegex(ValueError, "privileged group"):
                helper.run("ensure", "worker", "12345")
        with mock.patch.object(helper.grp, "getgrgid", return_value=mock.Mock(gr_name="telegram-relay")):
            with self.assertRaisesRegex(ValueError, "privileged group"):
                helper.run("ensure", "worker", "12345")

    def test_ensure_bridge_idempotent_modes_and_unsafe_directories(self):
        helper.config.return_value["RELAY_SERVICE_USER"] = "relay-worker"
        helper.main(["relay-instance", "ensure-bridge"])
        helper.pwd.getpwnam.assert_called_with("relay-worker")
        helper.ensure_bridge()
        for name in ("claude", "codex"):
            for path in (self.root / "_bridge" / name,
                         *(self.root / "_bridge" / name / leaf for leaf in helper.BRIDGE_LEAVES)):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o2770)
                self.assertEqual(path.stat().st_uid, os.getuid())
                self.assertEqual(path.stat().st_gid, self.gid)
        self.assertEqual(stat.S_IMODE((self.root / "_bridge").stat().st_mode), 0o2770)

        leaf = self.root / "_bridge/claude/final"
        leaf.chmod(0o770)
        with self.assertRaisesRegex(ValueError, "unsafe directory"):
            helper.ensure_bridge()
        leaf.chmod(0o2770)
        leaf.rmdir()
        leaf.symlink_to(self.root / "_bridge/codex/final")
        with self.assertRaises(OSError):
            helper.ensure_bridge()
        leaf.unlink()
        leaf.mkdir(mode=0o2770)
        leaf.chmod(0o2770)

        def wrong_owner(fd):
            info = REAL_FSTAT(fd)
            if os.readlink(f"/proc/self/fd/{fd}") == str(leaf):
                return mock.Mock(st_uid=info.st_uid + 1, st_gid=info.st_gid, st_mode=info.st_mode)
            return info
        with mock.patch.object(helper.os, "fstat", side_effect=wrong_owner):
            with self.assertRaisesRegex(ValueError, "unsafe directory"):
                helper.ensure_bridge()

    def test_service_user_config_and_rejections(self):
        conf = self.root.parent / "tenants.conf"
        conf.write_text("RELAY_SERVICE_USER=mishin\n")
        def root_owned_lstat(path):
            st = REAL_LSTAT(path)
            if path == str(conf):
                return mock.Mock(st_uid=0, st_mode=st.st_mode)
            return st
        with mock.patch.object(helper, "config", side_effect=REAL_CONFIG), \
             mock.patch.object(helper, "CONF", str(conf)), \
             mock.patch.object(helper.os, "lstat", side_effect=root_owned_lstat):
            self.assertEqual(helper.config()["RELAY_SERVICE_USER"], "mishin")
            conf.write_text("RELAY_SERVICE_USER=Bad!\n")
            with self.assertRaisesRegex(ValueError, "invalid RELAY_SERVICE_USER"):
                helper.config()
            conf.write_text("# default service user\n")
            self.assertEqual(helper.config()["RELAY_SERVICE_USER"], "telegram-relay")

    def test_custom_service_user_owns_private_directories(self):
        for name in ("_state", "_config"):
            (self.root / name).mkdir(mode=0o700)
            (self.root / name).chmod(0o700)
            (self.root / name).chmod((self.root / name).stat().st_mode & ~stat.S_ISGID)
        self.root.chmod(0o751)
        service = mock.Mock(pw_uid=60000, pw_gid=self.gid)
        values = {"RELAY_SERVICE_USER": "mishin", "_uid_range": (20000, 29999)}
        def owned_stat(fd):
            st = REAL_FSTAT(fd)
            path = os.readlink(f"/proc/self/fd/{fd}")
            owner = 0 if path == str(self.root) else service.pw_uid
            return mock.Mock(st_uid=owner, st_gid=self.gid, st_mode=st.st_mode)
        with mock.patch.object(helper, "root_fd", side_effect=REAL_ROOT_FD), \
             mock.patch.object(helper.grp, "getgrnam", return_value=mock.Mock(gr_gid=self.gid)), \
             mock.patch.object(helper.grp, "getgrgid", return_value=mock.Mock(gr_name="mishin")), \
             mock.patch.object(helper.pwd, "getpwnam", return_value=service) as lookup, \
             mock.patch.object(helper.os, "fstat", side_effect=owned_stat):
            fd, gid = helper.root_fd(values)
            self.assertEqual(gid, self.gid)
            self.assertEqual(lookup.call_args.args[0], "mishin")
            os.close(fd)
            lookup.side_effect = KeyError
            with self.assertRaisesRegex(ValueError, "does not exist"):
                helper.root_fd(values)
            lookup.side_effect = None
            service.pw_uid = 25000
            with self.assertRaisesRegex(ValueError, "inside tenant range"):
                helper.root_fd(values)
            service.pw_uid = 60000
            with self.assertRaisesRegex(ValueError, "invalid RELAY_SERVICE_USER"):
                helper.root_fd({**values, "RELAY_SERVICE_USER": "Bad!"})

    def test_root_mode_and_private_directories(self):
        for name in ("_state", "_config"):
            path = self.root / name
            path.mkdir()
            path.chmod(0o700)

        def root_owned_stat(fd):
            info = REAL_FSTAT(fd)
            if os.readlink(f"/proc/self/fd/{fd}") == str(self.root):
                return mock.Mock(st_uid=0, st_gid=self.gid, st_mode=info.st_mode)
            return info

        service = mock.Mock(pw_uid=os.getuid(), pw_gid=self.gid)
        tenant_range = (30000, 39999) if 20000 <= os.getuid() <= 29999 else (20000, 29999)
        service_config = {"RELAY_SERVICE_USER": "telegram-relay", "_uid_range": tenant_range}
        with mock.patch.object(helper, "root_fd", side_effect=REAL_ROOT_FD), \
             mock.patch.object(helper, "config", return_value=service_config), \
             mock.patch.object(helper.grp, "getgrnam", return_value=mock.Mock(gr_gid=self.gid)), \
             mock.patch.object(helper.grp, "getgrgid", return_value=mock.Mock(gr_name="telegram-relay")), \
             mock.patch.object(helper.pwd, "getpwnam", return_value=service), \
             mock.patch.object(helper.os, "fstat", side_effect=root_owned_stat):
            self.root.chmod(0o751)
            fd, gid = helper.root_fd()
            self.assertEqual(gid, self.gid)
            os.close(fd)
            for mode in (0o750, 0o755, 0o777):
                self.root.chmod(mode)
                with self.assertRaisesRegex(ValueError, "unsafe relay root"):
                    helper.root_fd()
            self.root.chmod(0o751)
            for name in ("_state", "_config"):
                (self.root / name).chmod(0o755)
                with self.assertRaisesRegex(ValueError, "unsafe directory"):
                    helper.root_fd()
                (self.root / name).chmod(0o700)


if __name__ == "__main__":
    unittest.main()
