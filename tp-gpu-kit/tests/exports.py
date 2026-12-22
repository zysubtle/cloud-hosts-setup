#!/usr/bin/env python3
"""VM 的指定資料夾和「放入資料」：container/tp-gpu-export.py、VM 選單 13、移除同事和移除整台時的處理。

No root and no real mount: the mount table, mount, umount and systemctl are simulated. Whether the VM supports the
idmapped mount is checked on the VM itself with sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check."""
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

if os.getuid() == 0 or not __debug__:
    raise RuntimeError("Use an isolated non-root Linux account without -O")
spec = importlib.util.spec_from_file_location("support", Path(__file__).with_name("regression.py"))
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
KIT, load = support.ROOT, support.load
OPTS = "rw,nosuid,nodev,noexec,relatime,nosymfollow,idmapped"
SAME_IDS = os.getuid() >= 1000 and os.getuid() == os.getgid() and os.getuid() != 65534


def done(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(args, rc, out, err)


def listing(folder):
    """The command in the manuals: the manifest of a folder."""
    return subprocess.run("find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum", shell=True,
                          cwd=folder, capture_output=True, check=True).stdout


class Helper(unittest.TestCase):
    """container/tp-gpu-export.py：掛載表、mount 和 umount 是模擬的。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = os.path.realpath(tmp.name)
        x = self.x = load(KIT/"container/tp-gpu-export.py")
        self.real_mounts, self.real_run = x.mounts, x.run
        self.table, self.calls = [], []
        self.good = None            # the idmap spec that gives the right owner; True: any
        self.mount_rc, self.leave, self.umount_rc, self.sticky, self.view = 0, False, 0, False, False
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(x, "mounts", side_effect=lambda: [dict(m) for m in self.table]))
        stack.enter_context(patch.object(x, "run", side_effect=self.cmd))
        self.out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.err = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def entry(self, point, spec="", opts=OPTS):
        self.table.append({"point": point, "root": "/", "opts": opts.split(","), "fstype": "ext4",
                           "source": "/dev/vda1", "spec": spec})

    def cmd(self, args):
        x = self.x
        self.calls.append(args)
        if args[:2] == [x.MOUNT, "--version"]:
            return done(args, out="mount from util-linux 2.39.3 (libmount 2.39.3: idmapping, debug)\n")
        if args[0] == x.MOUNT:
            self.assertEqual(args[:3], [x.MOUNT, "--bind", "-o"])
            spec = re.fullmatch(r"X-mount\.idmap=([^,]*),nosymfollow,noexec,nosuid,nodev", args[3]).group(1)
            if self.mount_rc:
                if self.leave:          # a failed mount that still left a plain bind behind
                    self.entry(args[5], "half", "rw,relatime")
                return done(args, self.mount_rc, err="mount: failed")
            self.entry(args[5], spec)
            if self.view == "link":     # the same files as the source, like a bind mount without any option
                os.rmdir(args[5])
                os.symlink(args[4], args[5])
            elif self.view:             # what the mount shows: a copy of the source's files
                shutil.copytree(args[4], args[5], symlinks=True, dirs_exist_ok=True)
            return done(args)
        if args[0] == x.UMOUNT:
            if self.umount_rc:
                return done(args, self.umount_rc, err="umount: target is busy.")
            top = [m for m in self.table if m["point"] == args[1]]
            if top and not self.sticky:
                self.table.remove(top[-1])
                if self.view == "link":
                    os.unlink(args[1])
                    os.mkdir(args[1])
                elif self.view:
                    for p in Path(args[1]).iterdir():
                        shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
            return done(args)
        raise AssertionError(args)

    def problem(self, src, dst, shown):
        m = self.x.mounted_at(dst)
        return "" if m and (self.good is True or m["spec"] == self.good) else "擁有者不對"

    def colleague(self, **change):
        """A colleague in a users.json under a temporary ROOT, owned by this account (the test's tpadmin too)."""
        x = self.x
        root = Path(self.t)/"srv"
        (root/"user1/workspace/proj").mkdir(parents=True, exist_ok=True)
        os.chmod(root/"user1/workspace", 0o750)
        entry = dict(n=1, name="alice", active=True, export=True, uid=os.getuid())
        entry.update(change)
        (root/"users.json").write_text(json.dumps({"users": [entry]}))
        for name, value in (("ROOT", str(root)), ("REGISTRY", str(root/"users.json")),
                            ("EXPORT", str(root/"export")), ("OWNER", pwd.getpwuid(os.getuid()).pw_name)):
            p = patch.object(x, name, value)
            p.start()
            self.addCleanup(p.stop)
        return root

    def test_mountinfo_parsing(self):
        info = Path(self.t)/"mountinfo"
        info.write_text("25 1 252:1 / / rw,relatime shared:1 - ext4 /dev/vda1 rw\n"
                        "120 25 252:1 /srv/tp-gpu/user1/workspace /srv/tp-gpu/export/user\\0401 " + OPTS +
                        " shared:1 master:2 - ext4 /dev/vda1 rw\n"
                        "121 25 0:5 / /dev rw - devtmpfs udev rw\n"
                        "garbage\n")
        with patch.object(self.x, "MOUNTINFO", str(info)):
            got = self.real_mounts()
        self.assertEqual([(m["point"], m["root"], m["fstype"], m["source"]) for m in got],
                         [("/", "/", "ext4", "/dev/vda1"),
                          ("/srv/tp-gpu/export/user 1", "/srv/tp-gpu/user1/workspace", "ext4", "/dev/vda1"),
                          ("/dev", "/", "devtmpfs", "udev")])
        self.assertIn("idmapped", got[1]["opts"])
        self.assertEqual(self.x.unescape("a\\040b\\011c\\134d"), "a b\tc\\d")
        real = self.real_mounts()               # this machine's own table
        self.assertIn("/", [m["point"] for m in real])
        self.assertTrue(all(m["opts"] and "?" not in (m["fstype"], m["source"]) for m in real))

    def test_run_and_said(self):
        x, run = self.x, self.real_run
        r = run(["/bin/sh", "-c", "echo out; echo err >&2; exit 3"])
        self.assertEqual((r.returncode, x.said(r)), (3, "err"))
        r = run(["/bin/sh", "-c", "echo out"])
        self.assertEqual((r.returncode, x.said(r)), (0, "out"))
        r = run(["/bin/sh", "-c", "read line; exit 5"])     # nothing to read: it never waits for the keyboard
        self.assertEqual((r.returncode, x.said(r)), (5, "結束碼 5"))
        r = run([f"{self.t}/missing"])                      # a command that is not there is an answer too
        self.assertEqual(r.returncode, 127)
        self.assertIn("No such file", x.said(r))
        with patch.object(x.subprocess, "run", side_effect=subprocess.TimeoutExpired(["mount"], 60)):
            r = run(["mount"])
        self.assertEqual(r.returncode, 127)
        self.assertIn("timed out after 60 seconds", x.said(r))

    def test_unused_id(self):
        x = self.x
        users, groups = {60999, 60997}, {60998, 60996}

        def user(i):
            if i not in users:
                raise KeyError(i)

        def group(i):
            if i not in groups:
                raise KeyError(i)
        with patch.object(x.pwd, "getpwuid", side_effect=user), patch.object(x.grp, "getgrgid", side_effect=group):
            self.assertEqual(x.unused_id(), 60995)
            users.update(range(60900, 61000))
            with self.assertRaisesRegex(x.Fail, "找不到沒有人用的 UID"):
                x.unused_id()

    def test_idmap_specs_both_orders(self):
        # First the ID on disk, then the ID seen through the mount: mount writes "u:A:B:1" to uid_map as "A B 1" and
        # the kernel shows files that belong to A on disk as B. The other order is tried too.
        self.assertEqual(self.x.idmap_specs((61001, 61001), (1000, 1001)),
                         ["u:61001:1000:1 g:61001:1001:1", "u:1000:61001:1 g:1001:61001:1"])

    def test_attach_tries_the_other_order(self):
        x = self.x
        specs = x.idmap_specs((61001, 61001), (1000, 1000))
        self.good = specs[1]
        with patch.object(x, "problem", side_effect=self.problem):
            spec, tried = x.attach("/s", "/d", (61001, 61001), (1000, 1000))
        self.assertEqual(spec, specs[1])
        self.assertEqual(len(tried), 1)
        self.assertIn(f"X-mount.idmap={specs[0]}：擁有者不對", tried[0])
        self.assertEqual(self.calls, [[x.MOUNT, "--bind", "-o", f"X-mount.idmap={specs[0]},nosymfollow,noexec,nosuid,nodev",
                                       "/s", "/d"], [x.UMOUNT, "/d"],
                                      [x.MOUNT, "--bind", "-o", f"X-mount.idmap={specs[1]},nosymfollow,noexec,nosuid,nodev",
                                       "/s", "/d"]])
        self.assertEqual([m["spec"] for m in self.table], [specs[1]])

    def test_attach_failure_leaves_nothing_mounted(self):
        x = self.x
        with patch.object(x, "problem", side_effect=self.problem), self.assertRaisesRegex(x.Fail, "掛不上"):
            x.attach("/s", "/d", (61001, 61001), (1000, 1000))
        self.assertEqual((self.table, [c[0] for c in self.calls]), ([], [x.MOUNT, x.UMOUNT] * 2))
        # mount fails: nothing to take down, unless it left a mount without the options.
        self.calls.clear()
        self.mount_rc = 32
        with self.assertRaisesRegex(x.Fail, "mount: failed"):
            x.attach("/s", "/d", (61001, 61001), (1000, 1000))
        self.assertEqual([c[0] for c in self.calls], [x.MOUNT] * 2)
        self.calls.clear()
        self.leave = True
        with self.assertRaises(x.Fail):
            x.attach("/s", "/d", (61001, 61001), (1000, 1000))
        self.assertEqual((self.table, [c[0] for c in self.calls]), ([], [x.MOUNT, x.UMOUNT] * 2))
        # A wrong mount that cannot be taken down stops at once.
        self.calls.clear()
        self.mount_rc, self.umount_rc = 0, 32
        with patch.object(x, "problem", side_effect=self.problem), \
                self.assertRaisesRegex(x.Fail, "卸載也失敗：umount: target is busy"):
            x.attach("/s", "/d", (61001, 61001), (1000, 1000))
        self.assertEqual([c[0] for c in self.calls], [x.MOUNT, x.UMOUNT])

    def test_problem_checks_options_source_and_owner(self):
        x = self.x
        src, other = Path(self.t)/"src", Path(self.t)/"other"
        src.mkdir()
        other.mkdir()
        me = (src.stat().st_uid, src.stat().st_gid)
        self.assertIn("找不到這個掛載", x.problem(str(src), str(src), me))
        self.entry(str(src), opts="rw,nosuid,noexec,nosymfollow")
        self.assertEqual(x.problem(str(src), str(src), me), "缺少掛載選項 nodev")
        self.entry(str(src))                    # the top mount counts
        self.assertEqual(x.problem(str(src), str(src), me), "")
        self.assertIn("擁有者是", x.problem(str(src), str(src), (me[0] + 1, me[1])))
        self.entry(str(other))
        self.assertIn("掛的不是", x.problem(str(src), str(other), me))

    def test_detach(self):
        x = self.x
        self.assertEqual((x.detach("/p"), self.calls), ("", []))
        self.entry("/p")
        self.entry("/p")
        self.assertEqual(x.detach("/p"), "")
        self.assertEqual(self.calls, [[x.UMOUNT, "/p"]] * 2)
        self.entry("/p")
        self.sticky = True
        self.assertEqual(x.detach("/p"), "卸載了幾次都還在")
        self.assertEqual(len(self.calls), 2 + 8)
        self.sticky, self.umount_rc = False, 32
        self.assertEqual(x.detach("/p"), "umount: target is busy.")

    @unittest.skipUnless(SAME_IDS, "needs an account whose UID equals its GID, 1000 or more")
    def test_mount_and_umount(self):
        x = self.x
        root = self.colleague()
        point = f"{root}/export/user1"
        me = (os.getuid(), os.getgid())
        self.good = x.idmap_specs(me, me)[0]
        with patch.object(x, "problem", side_effect=self.problem):
            x.cmd_mount(1)
            self.assertEqual(stat.S_IMODE(os.stat(root/"export").st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(point).st_mode), 0o755)
            self.assertIn(f"已掛上 {point}（alice 的 /workspace；X-mount.idmap={self.good}）", self.out.getvalue())
            self.assertEqual(self.calls, [[x.MOUNT, "--bind", "-o",
                                           f"X-mount.idmap={self.good},nosymfollow,noexec,nosuid,nodev",
                                           f"{root}/user1/workspace", point]])
            x.cmd_mount(1)                      # already mounted right: nothing to do
            self.assertIn(f"已經掛著：{point}", self.out.getvalue())
            self.assertEqual(len(self.calls), 1)
            self.table[-1]["spec"] = "other"    # mounted, but wrong: mounted again
            x.cmd_mount(1)
            self.assertEqual([c[0] for c in self.calls], [x.MOUNT, x.UMOUNT, x.MOUNT])
        x.cmd_umount(1)
        self.assertEqual(self.table, [])
        self.assertFalse(os.path.lexists(point))
        self.assertIn(f"已卸載 {point}", self.out.getvalue())
        os.chmod(root/"export", 0o755)          # a wrong mode is put back
        with patch.object(x, "problem", side_effect=self.problem):
            x.cmd_mount(1)
        self.assertEqual(stat.S_IMODE(os.stat(root/"export").st_mode), 0o700)
        self.umount_rc = 32
        with self.assertRaisesRegex(x.Fail, "還有程式在用這個資料夾"):
            x.cmd_umount(1)
        self.assertTrue(os.path.isdir(point))
        # Mounted wrong and it cannot be taken down: said, and nothing is mounted on top of it.
        self.table[-1]["spec"] = "other"
        self.calls.clear()
        with patch.object(x, "problem", side_effect=self.problem), \
                self.assertRaisesRegex(x.Fail, "掛著的不對，卸載失敗：umount: target is busy"):
            x.cmd_mount(1)
        self.assertEqual(self.calls, [[x.UMOUNT, point]])
        # Only an empty mount point is removed; with a file in it the next mount is refused.
        self.umount_rc = 0
        Path(point, "stray").write_text("x")
        x.cmd_umount(1)
        self.assertEqual((self.table, os.listdir(point)), ([], ["stray"]))
        with self.assertRaisesRegex(x.Fail, "裡有檔案"):
            x.cmd_mount(1)
        os.unlink(f"{point}/stray")
        with patch.object(x.os, "chown") as chown:      # the export's owner is put back like its mode
            x.export_root((me[0] + 1, me[1]))
        chown.assert_called_once_with(f"{root}/export", me[0] + 1, me[1])

    @unittest.skipUnless(SAME_IDS, "needs an account whose UID equals its GID, 1000 or more")
    def test_mount_refusals(self):
        x = self.x
        root = self.colleague()
        for change, why in ((dict(export=False), "沒有開啟指定資料夾"), (dict(active=False), "沒有 user1"),
                            (dict(uid=True), "UID 不對"), (dict(uid=0), "UID 不對"), (dict(uid=65534), "UID 不對"),
                            (dict(uid=str(os.getuid())), "UID 不對"), (dict(uid=os.getuid() + 1), "擁有者是")):
            self.colleague(**change)
            with self.assertRaisesRegex(x.Fail, why):
                x.cmd_mount(1)
        self.colleague()
        with self.assertRaisesRegex(x.Fail, "沒有 user2"):
            x.cmd_mount(2)
        (root/"users.json").write_text("{")
        with self.assertRaisesRegex(x.Fail, "讀不到"):
            x.cmd_mount(1)
        self.colleague()
        # The workspace and the export may not be symlinks; a file in the empty mount point stops it.
        ws = root/"user1/workspace"
        ws.rename(root/"user1/real")
        ws.symlink_to(root/"user1/real")
        with self.assertRaisesRegex(x.Fail, "符號連結"):
            x.cmd_mount(1)
        ws.unlink()
        (root/"user1/real").rename(ws)
        (root/"elsewhere").mkdir()
        (root/"export").symlink_to(root/"elsewhere")
        with self.assertRaisesRegex(x.Fail, "符號連結"):
            x.cmd_mount(1)
        (root/"export").unlink()
        (root/"export/user1").mkdir(parents=True)
        (root/"export/user1/stray").write_text("x")
        with self.assertRaisesRegex(x.Fail, "裡有檔案"):
            x.cmd_mount(1)
        (root/"export/user1/stray").unlink()
        with patch.object(x.pwd, "getpwnam", return_value=types.SimpleNamespace(pw_uid=0, pw_gid=os.getgid())), \
                self.assertRaisesRegex(x.Fail, "不能是 root"):
            x.cmd_mount(1)
        with patch.object(x, "OWNER", "tp-no-such-account"), \
                self.assertRaisesRegex(x.Fail, "這台沒有 tp-no-such-account 帳號"):
            x.cmd_mount(1)
        shutil.rmtree(ws)
        with self.assertRaisesRegex(x.Fail, "找不到 " + re.escape(str(ws))):
            x.cmd_mount(1)
        self.assertEqual((self.calls, self.table, os.listdir(root/"elsewhere")), ([], [], []))

    def test_main_arguments(self):
        x = self.x
        for args in ([], ["mount"], ["mount", "0"], ["mount", "01"], ["mount", "1", "2"], ["umount", "10000"],
                     ["check", "1"], ["status"], ["mount", "-1"], ["mount", "１"], ["mount", "1 "]):
            self.assertEqual(x.main(["tp-gpu-export.py", *args]), 2, args)
        self.assertIn("用法", self.err.getvalue())
        self.assertEqual(x.main(["tp-gpu-export.py", "mount", "1"]), 2)          # not root
        self.assertIn("請以 root 執行", self.err.getvalue())
        with patch.object(x.os, "geteuid", return_value=0), \
                patch.object(x, "cmd_mount", side_effect=x.Fail("測試")) as m, \
                patch.object(x, "cmd_umount") as um, patch.object(x, "cmd_check", return_value=1):
            self.assertEqual(x.main(["tp-gpu-export.py", "mount", "12"]), 1)
            m.assert_called_once_with(12)
            self.assertIn("tp-gpu-export：測試", self.err.getvalue())
            self.assertEqual(x.main(["tp-gpu-export.py", "umount", "3"]), 0)
            um.assert_called_once_with(3)
            self.assertEqual(x.main(["tp-gpu-export.py", "check"]), 1)
        # An error nobody expected is one line too, not a traceback; Ctrl-C says so.
        with patch.object(x.os, "geteuid", return_value=0), \
                patch.object(x, "cmd_mount", side_effect=OSError(errno.EROFS, "Read-only file system", "/srv/x")), \
                patch.object(x, "cmd_umount", side_effect=KeyboardInterrupt):
            self.assertEqual(x.main(["tp-gpu-export.py", "mount", "1"]), 1)
            self.assertIn("tp-gpu-export：[Errno 30] Read-only file system: '/srv/x'", self.err.getvalue())
            self.assertEqual(x.main(["tp-gpu-export.py", "umount", "1"]), 130)
            self.assertIn("tp-gpu-export：已中斷", self.err.getvalue())
        self.assertEqual(self.calls, [])

    def test_as_user_runs_in_a_child(self):
        x = self.x
        # Not root here: dropping the groups fails in the child, and that is reported.
        with self.assertRaisesRegex(x.Fail, r"以 UID 1234 試的時候出錯：PermissionError"):
            x.as_user((1234, 1234), lambda: 1)
        parent = os.getpid()
        with patch.object(x.os, "setgroups") as sg, patch.object(x.os, "setgid"), patch.object(x.os, "setuid"):
            self.assertNotEqual(x.as_user((1234, 1234), os.getpid), parent)
            self.assertEqual(x.as_user((1234, 1234), lambda a, b: {"got": [a, b]}, 1, "x"), {"got": [1, "x"]})
            with self.assertRaisesRegex(x.Fail, "FileNotFoundError"):
                x.as_user((1234, 1234), x.read, f"{self.t}/missing")
            # A child that says nothing, or half of it, is an error too.
            with patch.object(x.json, "dump", side_effect=lambda data, f: None), \
                    self.assertRaisesRegex(x.Fail, "子行程沒有回應"):
                x.as_user((1234, 1234), lambda: 1)
            with patch.object(x.json, "dump", side_effect=lambda data, f: f.write('{"res')), \
                    self.assertRaisesRegex(x.Fail, "子行程的回應不完整"):
                x.as_user((1234, 1234), lambda: 1)
        sg.assert_not_called()                  # only in the child

    def probe(self, **bad):
        """Run probe() on made-up results of the two probes: [(passed, text)]."""
        x = self.x
        t = Path(self.t)
        (t/"src/proj/outputs/sub").mkdir(parents=True, exist_ok=True)
        (t/"src/proj/outputs/a.txt").write_text("hello\nvm\n")
        (t/"src/proj/outputs/sub/b.txt").write_text("from vm\n")
        owner = {"direct": ["EACCES", ""], "read": ["ok", "hello\n"], "append": ["ok", True], "change": ["ok", True],
                 "link": ["ELOOP", ""], "dirlink": ["ELOOP", ""], "readlink": ["ok", "/x"], "exec": ["EACCES", ""]}
        owner.update(bad)
        a = (t/"src/proj/outputs/a.txt").stat()
        me, res = (a.st_uid, a.st_gid), []
        with patch.object(x, "as_user", side_effect=lambda ids, fn, *a: owner if fn is x.probe_owner
                          else {"modify": ["ok", True]}):
            x.probe(str(t), me, me, lambda good, text: res.append((good, text)))
        return res

    def test_probe_verdicts(self):
        res = self.probe()
        self.assertEqual(len(res), 8)
        self.assertTrue(all(good for good, _ in res), res)
        for key, value in (("direct", ["ok", "hello\n"]), ("read", ["EACCES", ""]), ("append", ["EROFS", ""]),
                           ("link", ["ok", "secret\n"]), ("dirlink", ["ok", "secret\n"]), ("exec", ["ok", 0])):
            res = self.probe(**{key: value})
            self.assertEqual([good for good, _ in res].count(False), 1, (key, res))
        res = self.probe(change=["EACCES", ""])         # nothing created: the container probe is skipped
        self.assertEqual((len(res), [good for good, _ in res].count(False)), (7, 2))

    def test_check_runs_in_a_temporary_folder(self):
        x = self.x
        t = Path(self.t)
        self.view = True
        with patch.object(x, "ROOT", str(t)), patch.object(x, "OWNER", pwd.getpwuid(os.getuid()).pw_name), \
                patch.object(x.os, "chown"), patch.object(x.os, "lchown"), \
                patch.object(x, "problem", side_effect=self.problem), patch.object(x, "probe") as probe:
            self.good = True
            os.chmod(t, 0o755)          # like /srv/tp-gpu
            self.assertEqual(x.cmd_check(), 0)
            probe.assert_called_once()
            self.assertIn("✓ 掛得上：mount --bind -o \"X-mount.idmap=", self.out.getvalue())
            self.assertIn("結論：支援。", self.out.getvalue())
            self.assertEqual(os.listdir(t), [])
            # A folder on the way that others cannot pass is pointed out (the script makes them 755); only a note.
            self.assertNotIn(f"！{t} 的權限", self.out.getvalue())
            os.chmod(t, 0o750)
            self.assertEqual(x.cmd_check(), 0)
            self.assertIn(f"  ！{t} 的權限是 750（腳本建立時是 755）：{x.OWNER} 可能進不去", self.out.getvalue())
            os.chmod(t, 0o755)
            self.out.seek(0)
            self.out.truncate()
            self.good = None
            self.assertEqual(x.cmd_check(), 1)
            self.assertIn("✗ 掛不上", self.out.getvalue())
            self.assertIn("結論：不支援或沒有通過（見 ✗ 的項目）：先不要開啟指定資料夾。", self.out.getvalue())
            self.assertEqual(os.listdir(t), [])
            self.good, self.sticky = True, True     # cannot be unmounted: the folder is kept, not deleted
            self.assertEqual(x.cmd_check(), 1)
            left, = os.listdir(t)
            self.assertTrue(left.startswith(x.CHECK_PREFIX))
            self.assertIn(f"✗ 暫存資料夾 {t}/{left} 還掛著，沒有刪除（卸載了幾次都還在）。", self.out.getvalue())
            self.assertTrue(self.out.getvalue().endswith("先不要開啟指定資料夾。\n"))
            self.table.clear()
            shutil.rmtree(t/left)
            # An error nobody expected is a ✗ line too: the folder is removed and the last line is the verdict.
            self.sticky = False
            for name, why in (("symlink", "建立連結"), ("mkdir", "建立資料夾")):
                self.out.seek(0)
                self.out.truncate()
                with patch.object(x.os, name, side_effect=OSError(errno.EPERM, why)):
                    self.assertEqual(x.cmd_check(), 1)
                self.assertIn(f"✗ 檢查沒有做完：[Errno 1] {why}", self.out.getvalue())
                self.assertTrue(self.out.getvalue().endswith("先不要開啟指定資料夾。\n"))
                self.assertEqual(os.listdir(t), [])
            self.out.seek(0)
            self.out.truncate()
            with patch.object(x, "OWNER", "tp-no-such-account"):
                self.assertEqual(x.cmd_check(), 1)
            self.assertIn("✗ 檢查沒有做完：這台沒有 tp-no-such-account 帳號", self.out.getvalue())
            self.assertTrue(self.out.getvalue().endswith("先不要開啟指定資料夾。\n"))
            self.assertEqual(os.listdir(t), [])
            # The first way of writing the mapping shows the wrong owner: said, and the other one is used.
            first, second = x.idmap_specs((x.unused_id(),) * 2, x.owner())
            self.good = second
            self.out.seek(0)
            self.out.truncate()
            self.assertEqual(x.cmd_check(), 0)
            self.assertIn(f"  （先試的不對：X-mount.idmap={first}：擁有者不對）\n"
                          f"✓ 掛得上：mount --bind -o \"X-mount.idmap={second},nosymfollow,noexec,nosuid,nodev\"\n",
                          self.out.getvalue())
            self.assertEqual((os.listdir(t), self.table), ([], []))
            # Reading and writing could not be tried: a ✗ line, and the folder is still removed.
            self.good = True
            probe.side_effect = x.Fail("以 UID 1000 試的時候出錯：測試")
            self.assertEqual(x.cmd_check(), 1)
            self.assertIn("✗ 以 UID 1000 試的時候出錯：測試\n", self.out.getvalue())
            self.assertTrue(self.out.getvalue().endswith("先不要開啟指定資料夾。\n"))
            self.assertEqual((os.listdir(t), self.table), ([], []))

    @unittest.skipUnless(SAME_IDS, "needs an account whose UID equals its GID, 1000 or more")
    def test_check_reads_and_writes_for_real(self):
        """The whole check with its own probes, each in a child process, on a mount that is only a link to the source
        (no ID mapping and none of the options), this account being tpadmin and the colleague: reading and writing
        pass, and each protection that is not there is a ✗."""
        x = self.x
        t = Path(self.t)
        self.view = "link"
        me, uid = pwd.getpwuid(os.getuid()).pw_name, os.getuid()
        script = t/"try.sh"
        script.write_text("#!/bin/sh\n")
        os.chmod(script, 0o755)
        try:
            subprocess.run([str(script)], check=True)
            execs = True
        except PermissionError:                 # the temporary folder itself is on a noexec file system
            execs = False
        script.unlink()
        with patch.object(x, "ROOT", str(t)), patch.object(x, "OWNER", me), \
                patch.object(x, "unused_id", return_value=uid), \
                patch.object(x.os, "chown"), patch.object(x.os, "lchown"), \
                patch.object(x.os, "setgroups"), patch.object(x.os, "setgid"), patch.object(x.os, "setuid"):
            os.chmod(t, 0o755)
            self.assertEqual(x.cmd_check(), 1)
        lines = self.out.getvalue().splitlines()
        self.assertEqual([line for line in lines if line[:1] in "✓✗"], [
            f"✓ 掛得上：mount --bind -o \"X-mount.idmap=u:{uid}:{uid}:1 g:{uid}:{uid}:1,nosymfollow,noexec,nosuid,nodev\"",
            f"✓ 從指定資料夾看，同事的檔案屬於 {me}（{uid}:{uid}）",
            f"✗ {me} 不用 sudo 讀不到原來的路徑，和現在相同（ok）",
            f"✓ {me} 不用 sudo 經指定資料夾讀得到（ok）",
            f"✓ {me} 能修改、新建、改名、刪除（修改 ok，其他 ok）",
            f"✓ {me} 新建的檔案，磁碟上屬於同事的 UID（{uid}:{uid}）",
            f"✓ {me} 修改過的檔案，擁有者不變（{uid}:{uid}）",
            f"✓ 容器（同事的 UID）能修改 {me} 新建的檔案（ok）",
            "✗ 符號連結不會被跟隨（nosymfollow：ok、ok）",
            "✗ 不能直接執行（noexec：ok）" if execs else "✓ 不能直接執行（noexec：EACCES）"])
        self.assertIn("  讀得到連結本身指向哪裡（readlink：ok）", lines)
        self.assertIn("  root 經指定資料夾新建檔案：可以（「放入資料」用原來的路徑寫入，不經過指定資料夾）", lines)
        self.assertEqual(lines[-1], "結論：不支援或沒有通過（見 ✗ 的項目）：先不要開啟指定資料夾。")
        self.assertRegex(lines[-2], "^  已卸載並刪除暫存資料夾 " + re.escape(str(t)) + "/" + re.escape(x.CHECK_PREFIX))
        self.assertEqual((os.listdir(t), self.table), ([], []))

    def test_cleanup_old_check_folders(self):
        x = self.x
        t = Path(self.t)
        old, busy, other = t/(x.CHECK_PREFIX + "a"), t/(x.CHECK_PREFIX + "b"), t/"keep"
        for d in (old, busy, other):
            (d/"src").mkdir(parents=True)
        (t/(x.CHECK_PREFIX + "link")).symlink_to(other)
        self.entry(f"{busy}/exp/user")
        self.sticky = True
        with patch.object(x, "ROOT", str(t)):
            x.cleanup_old()
        self.assertFalse(old.exists())
        self.assertTrue(busy.exists() and (other/"src").exists() and (t/(x.CHECK_PREFIX + "link")).is_symlink())
        self.assertIn(f"上次檢查留下的 {busy} 還掛著，沒有刪除", self.out.getvalue())

    def test_fs_of_takes_the_deepest_mount(self):
        self.table += [dict(point="/", fstype="ext4", source="/dev/vda1"), dict(point="/srv", fstype="xfs", source="/dev/vdb"),
                       dict(point="/srv/tp", fstype="tmpfs", source="none")]
        self.assertEqual(self.x.fs_of("/srv/tp-gpu")["source"], "/dev/vdb")
        self.assertEqual(self.x.fs_of("/srv/tp/x")["fstype"], "tmpfs")


class VM(unittest.TestCase):
    """gpu-side.py on the VM (TEST mode): systemctl, umount and the mount table are simulated."""
    setUpClass = classmethod(support.Audit.setUpClass.__func__)
    client = support.Audit.client

    def setUp(self):
        support.Audit.setUp(self)
        g = self.g
        self.assertTrue(g.TEST and Path(g.TEST).is_relative_to(self.w))
        g.ROLE = g.STATE_NAME = "vm"
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.calls, self.mounted = [], []
        self.mount_works, self.busy, self.disable_works = True, False, True
        self.containers = []        # what docker container inspect answers
        self.stack.enter_context(patch.object(g, "run", side_effect=self.cmd))
        self.stack.enter_context(patch.object(g, "vm_kit_pending", return_value=False))
        self.yes = self.stack.enter_context(patch.object(g, "yes", return_value=True))
        self.progs = self.stack.enter_context(patch.object(g, "programs", return_value=None))
        self.stack.enter_context(patch.object(g, "PUT_RESERVE", 0))
        os.makedirs(g.P("/var/log"))
        g.reg_save({"users": [dict(n=1, name="alice", uid=61001, active=True, port=2222),
                              dict(n=2, name="bob", uid=61002, active=True, port=2223)]})
        self.table()

    def out(self):
        return self.quiet._new_target.getvalue()

    def reg(self):
        return {u["name"]: u for u in self.g.reg_load()["users"]}

    def wants(self, unit):
        return Path(self.g.P(f"/etc/systemd/system/multi-user.target.wants/{unit}"))

    def table(self):
        p = Path(self.g.P("/proc/self/mountinfo"))
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = ["25 1 252:1 / / rw,relatime shared:1 - ext4 /dev/vda1 rw",
                 "26 25 252:17 / /srv/tp-gpu/exported rw,relatime shared:2 - ext4 /dev/vdb1 rw"]
        for i, point in enumerate(self.mounted):
            lines.append(f"{100 + i} 25 252:1 /srv/tp-gpu/user1/workspace " + point.replace(" ", "\\040")
                         + f" {OPTS} shared:1 - ext4 /dev/vda1 rw")
        p.write_text("\n".join(lines) + "\n")

    def unmount(self, point):
        if point in self.mounted and not self.busy:
            self.mounted.remove(point)

    def cmd(self, args, **kw):
        g = self.g
        if args[:3] == ["docker", "container", "inspect"]:      # a question, not an action: not in self.calls
            found = [c for c in self.containers if c["Name"].lstrip("/") in args[3:]]
            return done(args, 0 if len(found) == len(args[3:]) else 1, json.dumps(found))
        self.calls.append(list(args))
        m = re.fullmatch(r"tp-gpu-export@(\d+)\.service", args[-1]) if args[0] == "systemctl" else None
        point = f"{g.EXPORT}/user{m.group(1)}" if m else None
        if args[:2] == ["systemctl", "enable"] and m:
            self.wants(args[-1]).parent.mkdir(parents=True, exist_ok=True)
            os.symlink("/etc/systemd/system/tp-gpu-export@.service", self.wants(args[-1]))
        elif args[:2] == ["systemctl", "restart"] and m and self.mount_works and point not in self.mounted:
            self.mounted.append(point)
        elif args[:3] == ["systemctl", "disable", "--now"] and m:
            if not self.disable_works:
                return done(args, 1, err="Failed to disable unit: Access denied")
            if os.path.lexists(self.wants(args[-1])):
                os.unlink(self.wants(args[-1]))
            self.unmount(point)
        elif args[:2] == ["python3", "-I"] and args[-2:-1] == ["umount"]:
            self.assertEqual(args[2], g.P(f"{g.BUILD}/tp-gpu-export.py"))
            self.unmount(f"{g.EXPORT}/user{args[-1]}")
        elif args[0] == "umount":
            self.unmount(args[1])
        self.table()
        return done(args)

    def open(self, name="alice"):
        with patch("builtins.input", side_effect=[name]):
            self.g.export_open()


class Export(VM):
    def test_open_status_close(self):
        g = self.g
        point = f"{g.EXPORT}/user1"
        g.export_status()
        self.assertRegex(self.out(), r"alice +關閉")
        self.assertEqual(g.export_mounts(), [])             # /srv/tp-gpu/exported is something else
        self.open()
        self.assertTrue(self.reg()["alice"]["export"])
        self.assertEqual(self.calls, [["systemctl", "enable", "tp-gpu-export@1.service"],
                                      ["systemctl", "restart", "tp-gpu-export@1.service"]])
        self.assertIn(f"已開啟：{point}", self.out())
        self.assertEqual((g.export_mounts(), g.export_enabled()), ([point], {1}))
        self.calls.clear()
        self.open()
        self.assertEqual(self.calls, [])
        self.assertIn(f"alice 的指定資料夾已經開啟：{point}", self.out())
        g.export_status()
        self.assertRegex(self.out(), "alice +開啟：" + re.escape(point))
        with patch("builtins.input", side_effect=["bob", "alice"]):     # only colleagues with it open are offered
            g.export_close()
        self.assertIn("開啟了指定資料夾的同事：alice\n", self.out())
        self.assertFalse(self.reg()["alice"]["export"])
        self.assertEqual(self.calls, [["systemctl", "disable", "--now", "tp-gpu-export@1.service"]])
        self.assertEqual((g.export_mounts(), g.export_enabled()), ([], set()))
        self.assertIn(f"已關閉 alice 的指定資料夾（{point} 已卸載", self.out())
        with patch("builtins.input", side_effect=AssertionError):
            g.export_close()
        self.assertIn("（沒有開啟的指定資料夾）", self.out())

    def test_enter_cancels_and_an_empty_registry(self):
        g = self.g
        with patch("builtins.input", side_effect=[""]):         # Enter at the name: nothing is asked or done
            g.export_open()
        self.yes.assert_not_called()
        self.open()
        self.calls.clear()
        with patch("builtins.input", side_effect=[""]):
            g.export_close()
        self.assertEqual(self.calls, [])
        self.assertTrue(self.reg()["alice"]["export"])
        self.assertEqual(g.export_mounts(), [f"{g.EXPORT}/user1"])
        with patch("builtins.input", side_effect=["alice"]):
            g.export_close()
        # Nobody registered yet: said, and no question.
        reg = g.reg_load()
        g.reg_save({"users": []})
        before = self.out()
        with patch("builtins.input", side_effect=AssertionError):
            g.export_status()
            g.export_open()
            g.export_close()
            g.put_data()
        said = self.out()[len(before):]
        self.assertIn("  （還沒有同事）\n", said)
        self.assertEqual(said.count("（還沒有同事）"), 3)
        self.assertIn("（沒有開啟的指定資料夾）", said)
        g.reg_save(reg)
        self.assertEqual(self.calls[1:], [])                    # only alice's close above

    def test_remove_everything_when_disable_fails(self):
        # systemctl could not disable the unit: its link is deleted anyway, after the unmount.
        g = self.g
        self.open()
        unit = "tp-gpu-export@1.service"
        self.disable_works = False
        (_, remove, _), = g.export_remove_items()
        remove()
        self.assertEqual([c for c in self.calls if c[0] != "systemctl" or c[1] == "disable"],
                         [["systemctl", "disable", "--now", unit], ["umount", f"{g.EXPORT}/user1"]])
        self.assertFalse(os.path.lexists(self.wants(unit)))
        self.assertIn(f"  刪除 /etc/systemd/system/multi-user.target.wants/{unit}\n", self.out())
        self.assertFalse(os.path.lexists(g.P(g.EXPORT)))
        self.assertEqual((g.export_mounts(), g.unit_wants(["tp-gpu-export@"])), ([], []))

    def test_menu(self):
        g = self.g
        for choice, fn in (("1", "export_open"), ("2", "export_close"), ("3", "export_status"), ("4", "put_data")):
            with patch("builtins.input", side_effect=[choice]), patch.object(g, fn) as f:
                g.vm_export()
            f.assert_called_once_with()
        with patch("builtins.input", side_effect=[""]):
            g.vm_export()
        self.assertEqual(self.calls, [])
        # The VM's own menu: 13 is the last item and leads here.
        with patch.object(g, "begin"), patch.object(g, "load_state", return_value={}), \
                patch.object(g, "configure_server"), patch.object(g, "offer_remove_other_kits"), \
                patch.object(g, "run_steps"):
            with patch.object(g, "menu_loop") as menu:
                g.vm_role()
            (title, items), = [c.args for c in menu.call_args_list]
            self.assertEqual((title, [k for k, _, _ in items]), ("VM", [str(i) for i in range(1, 14)]))
            self.assertEqual(items[-1][1:], ("指定資料夾（GPU 管理員不用 sudo 讀寫同事的檔案）、放入資料", g.vm_export))
            before = self.out()
            with patch("builtins.input", side_effect=["13", "3", ""]):      # 13, then 3 (the status), then leave
                g.vm_role()
        said = self.out()[len(before):]
        self.assertIn("  13. 指定資料夾（GPU 管理員不用 sudo 讀寫同事的檔案）、放入資料\n", said)
        self.assertIn(f"指定資料夾（{g.EXPORT}，只有 tpadmin 能進入）：\n", said)
        self.assertRegex(said, r"alice +關閉")
        self.assertEqual(self.calls, [])

    def test_status_reports_inconsistent_states(self):
        g = self.g
        reg = g.reg_load()
        reg["users"][1]["export"] = True                    # bob: registered, but neither mounted nor enabled
        reg["users"].append(dict(n=3, name="carol", uid=61003, active=False, port=2224))
        g.reg_save(reg)
        self.mounted += [f"{g.EXPORT}/user3", f"{g.EXPORT}/user9", f"{g.EXPORT}/user 1"]
        self.table()
        g.export_status()
        out = self.out()
        self.assertRegex(out, r"alice +關閉")
        self.assertIn("bob：指定資料夾的狀態不一致（沒有掛著、開機時不會掛上）：選 1 再開啟一次，或選 2 關閉", out)
        self.assertIn("carol：指定資料夾的狀態不一致（同事已經移除、登記的是關閉、開機時不會掛上）：選 2 關閉", out)
        self.assertIn(f"{g.EXPORT}/user9 掛著，但不是登記的同事的指定資料夾", out)
        self.assertIn(f"{g.EXPORT}/user 1 掛著，但不是", out)  # mountinfo escapes are decoded
        self.assertNotRegex(out, "carol +關閉")

    def test_open_failure_turns_it_back_off(self):
        g = self.g
        self.mount_works = False
        with self.assertRaisesRegex(g.Fail, "sudo python3 -I " + re.escape(f"{g.BUILD}/tp-gpu-export.py") + " check"):
            self.open()
        self.assertFalse(self.reg()["alice"]["export"])
        self.assertEqual([c[:2] for c in self.calls], [["systemctl", "enable"], ["systemctl", "restart"],
                                                       ["journalctl", "-u"], ["systemctl", "disable"]])
        self.assertEqual(g.export_enabled(), set())

    def test_an_interrupted_open_is_turned_back_off(self):
        """Ctrl-C (or a command that cannot run) after the yes: not left registered as open and mounted at boot
        with nothing checked or written to the log."""
        g = self.g
        real = self.cmd

        def cmd(args, **kw):
            r = real(args, **kw)            # what the command did stays done: the unit is enabled, the folder mounted
            if args[:2] == ["systemctl", stop_at]:
                raise error
            return r
        for stop_at, error in (("enable", KeyboardInterrupt()), ("restart", KeyboardInterrupt()),
                               ("restart", g.Fail("指令超過 120 秒沒有結束"))):
            with self.subTest(at=stop_at, error=type(error).__name__):
                self.calls.clear()
                with patch.object(g, "run", side_effect=cmd), self.assertRaises(type(error)):
                    self.open()
                self.assertFalse(self.reg()["alice"]["export"])
                self.assertEqual((g.export_mounts(), g.export_enabled()), ([], set()))
                self.assertEqual(self.calls[-1], ["systemctl", "disable", "--now", "tp-gpu-export@1.service"])
                self.assertEqual("journalctl" in [c[0] for c in self.calls], False)
        self.assertEqual(self.out().count("開啟沒有完成：已經把 alice 的指定資料夾改回關閉"), 3)
        log = Path(g.P(g.LOG_FILE)).read_text()
        # Written down before anything changes, so that every outcome can be traced; then how it ended.
        self.assertEqual(log.count("開啟 user1 的指定資料夾：開始\n"), 3)
        self.assertEqual(log.count("開啟 user1 的指定資料夾沒有完成：改回關閉\n"), 3)
        self.assertNotIn("開啟 user1 的指定資料夾\n", log)
        # Still mounted after the unit was stopped (the start was cut short): unmounted directly.
        self.calls.clear()
        stop_at, error, self.disable_works = "restart", KeyboardInterrupt(), False
        with patch.object(g, "run", side_effect=cmd), self.assertRaises(KeyboardInterrupt):
            self.open()
        self.assertEqual(self.calls[-2:], [["systemctl", "disable", "--now", "tp-gpu-export@1.service"],
                                           ["python3", "-I", g.P(f"{g.BUILD}/tp-gpu-export.py"), "umount", "1"]])
        self.assertEqual(g.export_mounts(), [])
        self.assertFalse(self.reg()["alice"]["export"])     # registered as closed: a reboot does not mount it
        self.assertEqual(g.export_enabled(), {1})           # this systemctl could not disable it: still offered
        self.disable_works = True
        with patch("builtins.input", side_effect=["alice"]):
            g.export_close()
        self.assertEqual(g.export_enabled(), set())
        self.open()                                         # and it opens normally afterwards
        self.assertTrue(self.reg()["alice"]["export"])
        self.assertEqual(g.export_mounts(), [f"{g.EXPORT}/user1"])
        self.assertRegex(Path(g.P(g.LOG_FILE)).read_text(), r"開啟 user1 的指定資料夾：開始\n(.*\n)*.*開啟 user1 的指定資料夾\n\Z")
        # Interrupted while the registry is being written: the same way back.
        with patch("builtins.input", side_effect=["alice"]):
            g.export_close()
        with patch.object(g, "reg_save", side_effect=[KeyboardInterrupt(), None]) as save, \
                self.assertRaises(KeyboardInterrupt):
            self.open()
        self.assertEqual(save.call_args.args[0]["users"][0]["export"], False)
        self.assertEqual((g.export_mounts(), g.export_enabled()), ([], set()))

    def test_open_needs_the_new_kit_and_a_yes(self):
        g = self.g
        self.yes.return_value = False
        self.open()
        self.assertEqual(self.calls, [])
        self.assertNotIn("export", self.reg()["alice"])
        self.yes.assert_called_once_with("開啟 alice 的指定資料夾？", False)       # Enter means no
        # Before asking: what goes in reaches the container, and what is in there came from the container.
        for text in ("只放核准給這位同事用的內容", "在這裡卻顯示成 tpadmin 的：只查看和複製。不要在裡面執行 git、make、python",
                     "也不要用 IDE 開啟", "不要用 sudo 改原來的路徑（/srv/tp-gpu/user1/workspace）"):
            self.assertIn(text, self.out())
        with patch.object(g, "vm_kit_pending", return_value=True), self.assertRaisesRegex(g.Fail, "先選 12"):
            g.export_open()

    def test_close_when_busy(self):
        g = self.g
        self.open()
        self.busy = True
        self.calls.clear()
        with patch("builtins.input", side_effect=["alice"]), self.assertRaisesRegex(g.Fail, "還掛著"):
            g.export_close()
        self.assertEqual(self.calls, [["systemctl", "disable", "--now", "tp-gpu-export@1.service"],
                                      ["python3", "-I", g.P(f"{g.BUILD}/tp-gpu-export.py"), "umount", "1"]])
        self.assertFalse(self.reg()["alice"]["export"])     # a reboot does not mount it again
        self.busy = False
        with patch("builtins.input", side_effect=["alice"]):   # still offered: it is still mounted
            g.export_close()
        self.assertEqual(g.export_mounts(), [])

    def test_remove_colleague_closes_export_first(self):
        g = self.g
        self.open()
        self.busy = True
        self.calls.clear()
        with patch("builtins.input", side_effect=["alice"]), self.assertRaisesRegex(g.Fail, "還掛著"):
            g.vm_remove()
        self.assertTrue(self.reg()["alice"]["active"])
        self.assertFalse(any(c[:2] == ["docker", "compose"] for c in self.calls))
        self.busy = False
        self.yes.side_effect = [True, False]                # remove the container, keep the files
        with patch("builtins.input", side_effect=["alice"]):
            g.vm_remove()
        self.assertFalse(self.reg()["alice"]["active"])
        self.assertEqual(g.export_mounts(), [])
        self.assertIn(["docker", "compose", "stop", "tp-gpu-user1"], self.calls)
        # bob never opened it: nothing about the export runs.
        self.calls.clear()
        self.yes.side_effect = [True, False]
        with patch("builtins.input", side_effect=["bob"]):
            g.vm_remove()
        self.assertFalse(any("tp-gpu-export" in " ".join(c) for c in self.calls), self.calls)

    def test_remove_everything_unmounts_first(self):
        g = self.g
        self.assertEqual(g.export_remove_items(), [])
        self.open()
        for d in (g.EXPORT + "/user2", "/srv/tp-gpu/user1/incoming/ecg-v2"):
            os.makedirs(g.P(d), exist_ok=True)
        os.makedirs(g.P(g.EXPORT + "/user1"), exist_ok=True)
        (label, remove, q), = g.export_remove_items()
        self.assertIsNone(q)
        self.assertIn(f"{g.EXPORT}/user1 先卸載", label)
        self.assertIn("user*/incoming", label)
        self.busy = True
        with self.assertRaisesRegex(g.Fail, "還沒刪任何檔案"):
            remove()
        self.assertTrue(os.path.isdir(g.P("/srv/tp-gpu/user1/incoming/ecg-v2")))
        self.assertTrue(os.path.isdir(g.P(g.EXPORT + "/user2")))
        self.busy = False
        remove()
        self.assertFalse(os.path.lexists(g.P(g.EXPORT)))
        self.assertFalse(os.path.lexists(g.P("/srv/tp-gpu/user1/incoming")))
        self.assertEqual((g.export_mounts(), g.unit_wants(["tp-gpu-export@"])), ([], []))
        self.assertEqual(g.export_remove_items(), [])
        # Something tp did not put there is kept.
        os.makedirs(g.P(g.EXPORT + "/user3"))
        Path(g.P(g.EXPORT + "/notes.txt")).write_text("x")
        (_, remove, _), = g.export_remove_items()
        remove()
        self.assertTrue(os.path.isfile(g.P(g.EXPORT + "/notes.txt")))
        self.assertFalse(os.path.lexists(g.P(g.EXPORT + "/user3")))
        self.assertIn(f"{g.EXPORT} 裡還有別的檔案", self.out())

    def test_remove_everything_lists_the_export_once(self):
        g = self.g
        os.makedirs(g.P(g.EXPORT + "/user1"))
        os.makedirs(g.P("/srv/tp-gpu/datasets"))
        got = {}

        def capture(what, items, notes):
            got.update(items=items, notes=notes)
            return False
        with patch.object(g, "remove_all", side_effect=capture), patch.object(g, "tp_containers", return_value=[]), \
                patch.object(g, "nft_table", return_value=False), patch.object(g.shutil, "which", return_value=None):
            g.vm_remove_all()
        self.assertTrue(got["items"][0][0].startswith("指定資料夾："))
        self.assertTrue(any("datasets" in n for n in got["notes"]), got["notes"])
        self.assertFalse(any("export" in n for n in got["notes"]), got["notes"])

    def container(self, n, data, running=True):
        mounts = [dict(Type="bind", Source=f"/srv/tp-gpu/user{n}/workspace", Destination="/workspace", RW=True)]
        if data:
            mounts.append(dict(Type="bind", Source=data, Destination="/data", RW=False))
        return dict(Name=f"/tp-gpu-user{n}", State=dict(Running=running), Mounts=mounts)

    def test_new_kit_waits_while_data_is_under_the_export(self):
        # R2.2.4 accepted a data directory under /srv/tp-gpu/export; the new check-containers.py stops every
        # container that mounts it. Menu 12 refuses before it installs anything.
        g = self.g
        for d in (g.EXPORT + "/ecg", "/srv/tp-gpu/datasets"):
            os.makedirs(g.P(d))
        reg = g.reg_load()
        reg["data"] = g.EXPORT + "/ecg"
        g.reg_save(reg)
        with self.assertRaisesRegex(g.Fail, f"核准的資料目錄 {g.EXPORT}/ecg 在 {g.EXPORT} 底下：.*還沒有更新任何檔案。"
                                            "先把資料搬到 .*選 8 改成新的路徑並重新啟動所有容器，再選 12$"):
            g.vm_kit()
        self.yes.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.lexists(g.P(g.BUILD)))
        # The path is changed (menu 8), but bob's container was not restarted: it still mounts the old folder.
        reg["data"] = "/srv/tp-gpu/datasets"
        g.reg_save(reg)
        self.containers = [self.container(1, "/srv/tp-gpu/datasets"), self.container(2, g.EXPORT + "/ecg")]
        with self.assertRaisesRegex(g.Fail, f"^tp-gpu-user2 還掛著 {g.EXPORT} 底下的資料目錄.*先選 11 重新啟動這些容器，再選 12$"):
            g.vm_kit()
        self.yes.assert_not_called()
        self.assertFalse(os.path.lexists(g.P(g.BUILD)))
        # A stopped container does not count (the check only looks at running ones), nor does a missing one.
        self.containers = [self.container(2, g.EXPORT + "/ecg", running=False)]
        self.assertEqual(g.export_bound(reg), [])
        self.containers = [self.container(1, "/srv/tp-gpu/datasets"), self.container(2, "/srv/tp-gpu/datasets")]
        self.assertIsNone(g.export_data_conflict(reg))
        self.yes.return_value = False                       # now it gets as far as asking
        g.vm_kit()
        self.yes.assert_called_once_with("執行？")
        self.assertFalse(os.path.lexists(g.P(g.BUILD)))
        # No colleagues: docker is not asked. Output that is not a list of containers finds nothing.
        with patch.object(g, "run", side_effect=AssertionError):
            self.assertEqual(g.export_bound(dict(users=[])), [])
        for text in ("", "not json", "{}", '[1, {"State": null}, {"State": {"Running": true}, "Mounts": [null, {}]}]'):
            with patch.object(g, "run", return_value=done([], 1, text)):
                self.assertEqual(g.export_bound(reg), [], text)

    def test_export_holds_follows_links_like_the_container_check(self):
        g = self.g
        for d in (g.EXPORT + "/ecg", "/srv/tp-gpu/datasets", "/srv/tp-gpu/exported"):
            os.makedirs(g.P(d), exist_ok=True)
        os.symlink(g.P(g.EXPORT + "/ecg"), g.P("/srv/tp-gpu/datasets/link"))
        for path in (g.EXPORT, g.EXPORT + "/", g.EXPORT + "/ecg", g.EXPORT + "/gone/deeper", "/srv/tp-gpu/datasets/link"):
            self.assertTrue(g.export_holds(path), path)
        for path in ("", "-", "export", "/srv/tp-gpu", "/srv/tp-gpu/exported", "/srv/tp-gpu/datasets", "/srv/export",
                     "/export", "/srv/tp-gpu/user1/workspace"):
            self.assertFalse(g.export_holds(path), path)

    def test_first_install_step_stops_mounting_data_under_the_export(self):
        # Doing the install step again with a registry already there restarts every container: a data directory
        # under the export would make the new check stop them all, and the menu could not be reached to fix it.
        g = self.g
        os.makedirs(g.P(g.EXPORT + "/ecg"))
        reg = g.reg_load()
        reg["data"] = g.EXPORT + "/ecg/"
        g.reg_save(reg)
        with patch.object(g, "ask_mem", return_value=16):
            g.vm_build({})
        self.assertEqual(g.reg_load()["data"], "")
        self.assertIn(f"！核准的資料目錄 {g.EXPORT}/ecg 在 {g.EXPORT} 底下", self.out())
        self.assertIn("先改成不掛 /data；", self.out())
        compose = Path(g.P(g.BUILD + "/compose.yaml")).read_text(encoding="utf-8")
        self.assertIn("/srv/tp-gpu/user1/workspace:/workspace", compose)
        self.assertNotIn(":/data", compose)
        self.assertIn(["systemctl", "restart", "tp-gpu.service"], self.calls)
        # A data directory anywhere else is kept, and nothing is said.
        os.makedirs(g.P("/srv/tp-gpu/datasets"))
        reg = g.reg_load()
        reg["data"] = "/srv/tp-gpu/datasets"
        g.reg_save(reg)
        before = self.out()
        with patch.object(g, "ask_mem", return_value=16):
            g.vm_build({})
        self.assertEqual(g.reg_load()["data"], "/srv/tp-gpu/datasets")
        self.assertNotIn("核准的資料目錄", self.out()[len(before):])
        self.assertIn("/srv/tp-gpu/datasets:/data:ro", Path(g.P(g.BUILD + "/compose.yaml")).read_text(encoding="utf-8"))

    def test_shared_data_cannot_be_the_export(self):
        g = self.g
        for d in (g.EXPORT + "/user1/proj", "/srv/tp-gpu/datasets"):
            os.makedirs(g.P(d))
        for x in (g.EXPORT, g.EXPORT + "/", g.EXPORT + "/user1", g.EXPORT + "/user1/proj"):
            self.assertIn("不能是 export", g.check_data_dir(x) or "", x)
        self.assertIsNone(g.check_data_dir("/srv/tp-gpu/datasets"))


class PutBase(VM):
    """The colleague's workspace and a source folder for「放入資料」."""

    def setUp(self):
        super().setUp()
        g = self.g
        self.ws = Path(g.P("/srv/tp-gpu/user1/workspace"))
        for name in ("proj", "other", ".tp-cache"):
            (self.ws/name/".tp").mkdir(parents=True)
            (self.ws/name/".tp/origin").write_text("/home/alice/" + name + "\n")
        (self.ws/"plain").mkdir()
        (self.ws/"linked").symlink_to(self.ws/"proj")
        (self.ws/"elsewhere").mkdir()
        self.src = Path(g.P("/home/tpadmin/ecg-v2"))
        self.files = {"a.csv": b"x,y\n1,2\n", "sub/b.bin": bytes(range(256)) * 9, "sub/deep/c.txt": b"c\n",
                      "run.sh": b"#!/bin/sh\necho hi\n", "name with space.txt": b"s\n", "中文.txt": "資料\n".encode(),
                      "Z.txt": b"", ".hidden": b"h\n"}
        for rel, data in self.files.items():
            (self.src/rel).parent.mkdir(parents=True, exist_ok=True)
            (self.src/rel).write_bytes(data)
        (self.src/"empty").mkdir()
        os.chmod(self.src/"run.sh", 0o755)
        os.chmod(self.src/"a.csv", 0o600)
        os.utime(self.src/"a.csv", ns=(1_600_000_000_000_000_000, 1_600_000_000_123_456_789))
        self.inc = Path(g.P("/srv/tp-gpu/user1/incoming"))
        self.data = self.ws/"proj/data"
        self.u1 = self.reg()["alice"]
        for n in (1, 2):                    # vm_add makes it: root's, read-only in the container at /etc/tp-gpu/keys
            Path(g.P(f"/srv/tp-gpu/user{n}/keys")).mkdir(parents=True, exist_ok=True)
        self.rec = Path(g.P("/srv/tp-gpu/user1/keys/put/proj"))

    def put(self, name="ecg-v2", proj="proj", src="/home/tpadmin/ecg-v2"):
        return self.g.put_run(self.u1, proj, src, name)

    def staged(self):
        return os.listdir(self.inc) if self.inc.is_dir() else []

    def refused(self, why, **kw):
        with self.assertRaisesRegex(self.g.Fail, why):
            self.put(**kw)
        self.assertFalse((self.data/"ecg-v2").exists())
        self.assertEqual(self.staged(), [])
        self.assertEqual(os.listdir(self.ws/"elsewhere"), [])


class Put(PutBase):
    """「放入資料」：複製到容器看不到的暫存區、核對，再一次改名放進同事專案的 data/。"""

    def test_projects_and_sources(self):
        g = self.g
        self.assertEqual(g.put_projects("/srv/tp-gpu/user1/workspace"), ["other", "proj"])
        self.assertEqual(g.put_projects("/srv/tp-gpu/user2/workspace"), [])
        for d in ("/srv/tp-gpu/datasets/ecg", g.EXPORT + "/user1", "/srv/tp-gpu/.tp-export-check-x",
                  "/srv/tp-gpu/build/x", "/srv/tp-gpu/extra-new/x"):
            os.makedirs(g.P(d))
        Path(g.P("/home/link")).symlink_to(g.P("/home/tpadmin"))
        for v, why in (("ecg-v2", "完整路徑"), ("", "完整路徑"), ("/home/tpadmin/a\\b", "完整路徑"), ("/", "不能是 /"),
                       ("//", "不能是 /"), ("/./", "不能是 /"), ("/proc/1", "虛擬目錄"), ("//proc", "虛擬目錄"),
                       ("/run", "虛擬目錄"), ("/home/tpadmin/missing", "已經存在的資料夾"),
                       ("/home/tpadmin/ecg-v2/a.csv", "已經存在的資料夾"), ("/home/link/ecg-v2", "符號連結"),
                       ("/srv", "或它的上層"), ("/srv/tp-gpu", "或它的上層"), ("//srv/tp-gpu", "或它的上層"),
                       ("/srv/tp-gpu/user1/workspace/proj", "同事的檔案"), ("//srv/tp-gpu/user1/workspace", "同事的檔案"),
                       ("/srv/tp-gpu/datasets/../user1", "同事的檔案"), (g.EXPORT + "/user1", "同事的檔案"),
                       ("/srv/tp-gpu/.tp-export-check-x", "同事的檔案"), ("/srv/tp-gpu/build/x", "同事的檔案"),
                       ("/srv/tp-gpu/extra-new/x", "同事的檔案"),
                       # One level short of the data folder: the admin's whole home (.ssh, shell history).
                       ("/home/tpadmin", "tpadmin 的家目錄或它的上層"), ("//home/tpadmin/", "tpadmin 的家目錄或它的上層"),
                       ("/home/tpadmin/ecg-v2/..", "tpadmin 的家目錄或它的上層"), ("/home", "tpadmin 的家目錄或它的上層"),
                       ("/etc", "系統的目錄"), ("/etc/ssh", "系統的目錄"), ("/root", "系統的目錄"), ("/boot/grub", "系統的目錄"),
                       ("/usr/share/x", "系統的目錄"), ("/bin", "系統的目錄"), ("/sbin", "系統的目錄"), ("/lib64", "系統的目錄"),
                       ("/var", "系統的目錄"), ("/var/lib", "系統的目錄"), ("/var/lib/tp-gpu-setup", "系統的目錄"),
                       ("/var/log", "系統的目錄"),
                       # The rest of /var too (old password files in /var/backups, mail, spools); /var/tmp itself.
                       ("/var/backups", "系統的目錄"), ("/var/spool/cron", "系統的目錄"), ("/var/mail", "系統的目錄"),
                       ("/var/tmp", "系統的目錄"), ("/var/tmp/", "系統的目錄"), ("/var/tmpx/ecg", "系統的目錄")):
            self.assertIn(why, g.put_source(v) or "", v)
        os.makedirs(g.P("/var/tmp/ecg"))
        os.makedirs(g.P("/home/tpadmin2/ecg"))
        # Folders whose name starts with a dot hold settings and keys, wherever they are.
        for d in ("/home/tpadmin/.ssh", "/home/tpadmin/.cache/pip/x", "/home/tpadmin2/.config", "/mnt/.snap/ecg",
                  "/var/tmp/.hidden"):
            os.makedirs(g.P(d))
            self.assertIn("名稱以 . 開頭的資料夾", g.put_source(d) or "", d)
        self.assertIn("名稱以 . 開頭的資料夾", g.put_source("/home/tpadmin/.cache") or "")
        self.assertIn("已經存在的資料夾", g.put_source("/home/tpadmin/.missing") or "")
        for v in ("/home/tpadmin/ecg-v2", "/home/tpadmin/ecg-v2/", "//home/tpadmin/./ecg-v2", "/srv/tp-gpu/datasets/ecg",
                  "/var/tmp/ecg", "/home/tpadmin2/ecg", "/home/tpadmin2"):
            self.assertIsNone(g.put_source(v), v)

    def test_put_copies_checks_and_records(self):
        g = self.g
        count, total, digest = self.put()
        dest = self.data/"ecg-v2"
        self.assertEqual((count, total), (len(self.files), sum(len(d) for d in self.files.values())))
        for rel, data in self.files.items():
            self.assertEqual((dest/rel).read_bytes(), data, rel)
        self.assertTrue((dest/"empty").is_dir())
        modes = {str(p.relative_to(dest)): stat.S_IMODE(p.lstat().st_mode) for p in [dest, *dest.rglob("*")]}
        self.assertEqual((modes.pop("."), modes.pop("run.sh")), (0o755, 0o755))
        for rel, mode in modes.items():
            self.assertEqual(mode, 0o755 if (dest/rel).is_dir() else 0o644, rel)
        self.assertEqual((dest/"a.csv").stat().st_mtime_ns, 1_600_000_000_123_456_789)
        man = self.data/".tp-manifest"
        manifest = (man/"ecg-v2.sha256").read_bytes()
        self.assertEqual(manifest, listing(dest))           # the same list as /data and tp data --verify use
        self.assertEqual(digest, hashlib.sha256(manifest).hexdigest())
        self.assertEqual(len(manifest.splitlines()), count)
        record = (man/"ecg-v2.source").read_text()
        for text in ("資料：ecg-v2\n", "（GPU 管理員用 VM 選單「放入資料」放入）\n", "來源：VM 上的資料夾 ecg-v2\n",
                     f"檔案數：{count}，共 {total} bytes\n"):
            self.assertIn(text, record)
        # The container and the Claude server can read the record: the VM's path stays in the VM's own log.
        self.assertNotIn("/home", record)
        self.assertEqual(len(record.splitlines()), 4)
        for p in (man, self.data):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o755)
        for p in man.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
        self.assertEqual((stat.S_IMODE(self.inc.stat().st_mode), self.staged()), (0o700, []))
        self.assertEqual((self.src/"a.csv").read_bytes(), self.files["a.csv"])     # the source stays
        self.assertIn(f"放入資料：/home/tpadmin/ecg-v2 → user1 的 /workspace/proj/data/ecg-v2（{count} 個檔案",
                      Path(g.P(g.LOG_FILE)).read_text())
        # R2.2.6: the same two files next to the keys, which the container mounts read-only (tp data --verify uses
        # them without a digest). Root's on the VM: neither is handed to the colleague.
        self.assertEqual(((self.rec/"ecg-v2.sha256").read_bytes(), (self.rec/"ecg-v2.source").read_text()),
                         (manifest, record))
        for p in (self.rec.parent, self.rec):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o755)
        self.assertEqual(sorted(os.listdir(self.rec)), ["ecg-v2.sha256", "ecg-v2.source"])
        for p in self.rec.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o644)
        # The same name again is refused: nothing is replaced or merged.
        with self.assertRaisesRegex(g.Fail, "已經有了：放入不會覆蓋或合併"):
            self.put()
        self.assertEqual(self.staged(), [])
        self.put("ecg-v2b")
        self.assertEqual(sorted(os.listdir(man)), ["ecg-v2.sha256", "ecg-v2.source", "ecg-v2b.sha256", "ecg-v2b.source"])
        self.assertEqual(sorted(os.listdir(self.rec)), ["ecg-v2.sha256", "ecg-v2.source", "ecg-v2b.sha256", "ecg-v2b.source"])
        # The colleague deleted it; put in again under the same name, the record is the new one.
        shutil.rmtree(dest)
        (self.src/"a.csv").write_bytes(b"new\n")
        self.put()
        self.assertEqual((self.rec/"ecg-v2.sha256").read_bytes(), listing(dest))
        self.assertNotEqual((self.rec/"ecg-v2.sha256").read_bytes(), manifest)
        self.assertEqual(sorted(os.listdir(self.rec)), ["ecg-v2.sha256", "ecg-v2.source", "ecg-v2b.sha256", "ecg-v2b.source"])

    def test_record_only_when_put_in(self):
        """No record for data that did not get in; a record folder that is a symlink is not followed."""
        g = self.g
        real = os.rename

        def rename(a, b, **kw):
            if a == "ecg-v2":
                raise OSError(errno.EIO, "Input/output error")
            return real(a, b, **kw)
        with patch.object(g.os, "rename", side_effect=rename):
            self.refused("放入失敗，沒有放入")
        self.assertEqual(os.listdir(self.rec), [])
        self.rec.rmdir()
        self.rec.symlink_to(self.ws/"elsewhere")
        self.refused("開不了 proj")
        self.rec.unlink()
        self.put()
        self.assertEqual(sorted(os.listdir(self.rec)), ["ecg-v2.sha256", "ecg-v2.source"])

    def test_put_refusals_leave_nothing_behind(self):
        g = self.g
        link = self.src/"link"
        link.symlink_to("a.csv")
        self.refused("符號連結 link")
        link.unlink()
        os.mkfifo(self.src/"sub/pipe")
        self.refused("特殊檔案 sub/pipe")
        os.unlink(self.src/"sub/pipe")
        for bad in ("a\\b", "a\nb", "a\tb"):
            (self.src/bad).write_text("x")
            self.refused("含反斜線、換行或其他控制字元")
            (self.src/bad).unlink()
        weird = os.fsencode(self.src) + b"/\xff.txt"
        with open(weird, "wb"):
            pass
        self.refused("不是 UTF-8 的檔名")
        os.unlink(weird)
        # The source, the project, data/ and data/.tp-manifest are opened without following symlinks.
        Path(g.P("/home/tpadmin/alias")).symlink_to(self.src)
        self.refused("開不了", src="/home/tpadmin/alias")
        self.refused("開不了 linked", proj="linked")
        Path(g.P("/home/tpadmin/nothing/dir")).mkdir(parents=True)
        self.refused("裡沒有檔案", src="/home/tpadmin/nothing")
        self.data.symlink_to(self.ws/"elsewhere")
        self.refused("開不了 data")
        self.data.unlink()
        self.data.mkdir()
        (self.data/".tp-manifest").symlink_to(self.ws/"elsewhere")
        self.refused("開不了 .tp-manifest")
        (self.data/".tp-manifest").unlink()
        (self.data/".tp-manifest/ecg-v2.sha256").mkdir(parents=True)
        self.refused("ecg-v2.sha256 不是一般檔案")
        shutil.rmtree(self.data/".tp-manifest")
        self.inc.rmdir()                    # made by the refusals above, which got as far as copying
        self.inc.symlink_to(self.ws/"elsewhere")
        self.refused("incoming 不是資料夾")
        self.inc.unlink()
        self.put()

    def test_put_cleans_up_failed_and_old_staging(self):
        (self.inc/"ecg-old/sub").mkdir(parents=True)
        (self.inc/".ecg-old.sha256").write_text("x")
        with patch.object(self.g, "put_hash", return_value="0" * 64):
            self.refused("暫存區裡的檔案和來源不同")
        self.assertIn("  上次沒有完成的暫存：\n", self.out())
        self.assertIn("  清掉這次留在暫存區的：\n", self.out())
        self.assertFalse(self.data.exists())
        # Declining copies nothing. Enter means no: what is put in can be read in the container.
        self.yes.reset_mock()
        self.yes.return_value = False
        self.assertIsNone(self.put())
        self.yes.assert_called_once_with("確認放進 alice 的專案 proj？", False)
        self.assertIn("\n要放入：\n  資料夾：/home/tpadmin/ecg-v2（8 個檔案，共 2.3 KiB）\n  同事：alice\n  專案：proj\n"
                      "  放進：/workspace/proj/data/ecg-v2\n", self.out())
        self.assertIn("請確認上面列的是核准給這位同事用的資料。", self.out())
        self.assertIn("沒有放入。", self.out())
        self.assertEqual(self.staged(), [])
        self.yes.return_value = True
        # Programs running in the container are named before asking.
        self.progs.return_value = [("01:02:03", "python train.py --epochs 9")]
        self.put()
        self.assertIn("alice 的容器裡有程式在跑：python train.py --epochs 9（已執行 01:02:03）。", self.out())

    def test_put_stops_when_the_source_changes(self):
        """The source may change between the inventory, the administrator's yes and the copy: nothing reaches data/
        then, and the staging area is emptied."""
        g = self.g

        def late(*a):                       # while the question is on the screen: one more file
            (self.src/"late.csv").write_text("x")
            return True
        self.yes.side_effect = late
        self.refused("在清點以後有變動")
        (self.src/"late.csv").unlink()

        def grown(*a):                      # the copy is complete, but it is not what was listed
            with open(self.src/"sub/b.bin", "ab") as fd:
                fd.write(b"more")
            return True
        self.yes.side_effect = grown
        self.refused("在清點以後有變動")
        (self.src/"sub/b.bin").write_bytes(self.files["sub/b.bin"])

        def gone(*a):
            (self.src/"Z.txt").unlink()
            return True
        self.yes.side_effect = gone
        self.refused("在清點以後有變動")
        (self.src/"Z.txt").write_bytes(b"")
        self.yes.side_effect = None
        # Replaced between listing its folder and opening it: another file under the same name.
        real, seen = g.put_entries, []

        def swap(fd, rel):
            out = real(fd, rel)
            seen.append(rel)
            if rel == "sub" and seen.count("sub") == 2:     # the copy's listing (the first was the inventory's)
                (self.src/"sub/new").write_bytes(self.files["sub/b.bin"])
                os.replace(self.src/"sub/new", self.src/"sub/b.bin")
            return out
        with patch.object(g, "put_entries", side_effect=swap):
            self.refused("來源的 sub/b.bin 在放入時被換掉了")
        self.assertEqual(seen.count("sub"), 2)
        # Written to while it is being copied.
        changed = []

        def progress(total, label):
            def step(n):
                if not changed:
                    changed.append(label)
                    with open(self.src/".hidden", "ab") as fd:
                        fd.write(b"more\n")
            return step
        with patch.object(g, "put_progress", side_effect=progress):
            self.refused("來源的 .hidden 在放入時有變動")
        self.assertEqual(changed, ["已複製"])
        (self.src/".hidden").write_bytes(self.files[".hidden"])
        # A folder replaced by another one between listing it and opening it.
        seen.clear()

        def swap_dir(fd, rel):
            out = real(fd, rel)
            seen.append(rel)
            if rel == "" and seen.count("") == 3:           # after the inventory's and the one shown on the screen
                (self.src/"sub").rename(self.src/"sub-old")
                (self.src/"sub").mkdir()
            return out
        with patch.object(g, "put_entries", side_effect=swap_dir):
            self.refused("sub 在放入時被換掉了")
        (self.src/"sub").rmdir()
        (self.src/"sub-old").rename(self.src/"sub")
        count, total, _ = self.put()
        self.assertEqual((count, total), (len(self.files), sum(len(d) for d in self.files.values())))

    def test_put_limits_the_depth(self):
        g = self.g
        with patch.object(g, "PUT_DEPTH", 1):
            self.refused("資料夾超過 1 層：sub/deep")
        self.yes.assert_not_called()

        def deeper(*a):                     # deeper only after the inventory: the copy stops as well
            (self.src/"sub/deep/er").mkdir()
            return True
        self.yes.side_effect = deeper
        with patch.object(g, "PUT_DEPTH", 2):
            self.refused("資料夾超過 2 層：sub/deep/er")
        self.yes.side_effect = None
        (self.src/"sub/deep/er").rmdir()
        with patch.object(g, "PUT_DEPTH", 2):
            self.put()

    def test_put_shows_progress(self):
        g = self.g
        clock = iter(range(0, 1 << 20, 11))                 # 11 seconds between two looks at the clock
        with patch.object(g.time, "monotonic", side_effect=lambda: next(clock)):
            self.put()
        total = g.put_size(sum(len(d) for d in self.files.values()))
        self.assertEqual(total, "2.3 KiB")
        self.assertIn(f"  已複製 2 B / {total}（0%）\n", self.out())            # .hidden is the first file
        self.assertIn(f"  已核對 {total} / {total}（100%）\n", self.out())
        before = self.out()
        self.put("quiet")                                   # a real clock: done long before the first 10 seconds
        self.assertNotIn("%）", self.out()[len(before):])

    def test_put_stops_on_late_problems(self):
        g = self.g
        # The staging area has to be on the workspace's file system: one rename puts the folder in.
        real_dir, real_fstat, inc = g.put_dir, os.fstat, []

        def put_dir(fd, name, st=None):
            sub = real_dir(fd, name, st)
            if name == g.P("/srv/tp-gpu/user1/incoming"):
                inc.append(sub)
            return sub

        def fstat(fd):
            st = real_fstat(fd)
            return types.SimpleNamespace(st_dev=st.st_dev + 1) if fd in inc else st
        with patch.object(g, "put_dir", side_effect=put_dir), patch.object(g.os, "fstat", side_effect=fstat):
            self.refused("/srv/tp-gpu/user1/incoming 和 alice 的專案不在同一個檔案系統，不能一次改名放進去")
        self.assertEqual(len(inc), 1)
        self.yes.assert_not_called()
        # A program of the colleague makes the same folder while the copy is being checked: nothing is merged.
        real_manifest = g.put_manifest

        def meanwhile(sums):
            (self.data/"ecg-v2").mkdir(parents=True)
            return real_manifest(sums)
        with patch.object(g, "put_manifest", side_effect=meanwhile), \
                self.assertRaisesRegex(g.Fail, "alice 的 /workspace/proj/data/ecg-v2 剛剛被建立了：沒有放入"):
            self.put()
        self.assertEqual((os.listdir(self.data/"ecg-v2"), self.staged()), ([], []))
        self.assertEqual(os.listdir(self.data/".tp-manifest"), [])
        (self.data/"ecg-v2").rmdir()
        # Any other error of the system is one line: nothing put in, the staging area emptied.
        with patch.object(g.os, "fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            self.refused("放入失敗，沒有放入：\\[Errno 28\\] No space left on device")
        self.assertNotIn("Traceback", self.out())
        self.put()

    def test_put_stops_when_the_project_or_its_data_was_swapped(self):
        """The copy takes long. A program of the colleague may rename or replace the project or its data/ meanwhile;
        the folders opened at the start are then somewhere else, and the path on the screen would be wrong."""
        g = self.g
        real = g.put_copy
        proj, old = self.ws/"proj", self.ws/"proj.old"

        def during(change):
            def copy(sfd, dfd, rel, *a, **kw):
                real(sfd, dfd, rel, *a, **kw)
                if rel == "":
                    change()
            return patch.object(g, "put_copy", side_effect=copy)

        def data_renamed():
            self.data.rename(proj/"data.old")

        def data_replaced():
            data_renamed()
            self.data.mkdir()

        def data_linked():
            data_renamed()
            self.data.symlink_to(self.ws/"elsewhere")

        def project_replaced():
            proj.rename(old)
            (proj/".tp").mkdir(parents=True)

        why = "alice 的 /workspace/proj 或它的 data 在複製的這段時間被改名或換掉了：沒有放入"
        for change in (data_renamed, data_replaced, data_linked):
            with self.subTest(change=change.__name__):
                self.data.mkdir()
                with during(change):
                    self.refused(why)
                self.assertEqual(os.listdir(proj/"data.old"), [])       # not in the renamed folder either
                for p in (self.data, proj/"data.old"):
                    p.unlink() if p.is_symlink() else p.exists() and p.rmdir()
        for had_data in (True, False):
            with self.subTest(change="project_replaced", had_data=had_data):
                if had_data:
                    self.data.mkdir()
                with during(project_replaced):
                    self.refused(why)
                # Nothing in the renamed project, not even a new data/; nothing in the new one.
                self.assertEqual(sorted(os.listdir(old)), [".tp"] + ["data"] * had_data)
                self.assertEqual(os.listdir(old/"data") if had_data else [], [])
                self.assertEqual(os.listdir(proj), [".tp"])
                shutil.rmtree(proj)
                old.rename(proj)
                if had_data:
                    self.data.rmdir()
        # A data/ the colleague makes during the copy is simply used: it is opened by name at the end.
        with during(self.data.mkdir):
            count, _, _ = self.put()
        self.assertEqual(count, len(self.files))
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())

    def test_everything_put_in_is_handed_to_the_colleague(self):
        """Not root here, so nothing is chowned: every new file and folder has to go through put_own with the
        colleague's IDs (on the VM that is the chown), or the container could not change or delete it."""
        g = self.g
        real, owned = g.put_own, {}

        def put_own(fd, ids, mode):
            st = os.fstat(fd)
            owned[st.st_dev, st.st_ino] = ids
            return real(fd, ids, mode)
        with patch.object(g, "put_own", side_effect=put_own):
            self.put()
        new = [self.data, *self.data.rglob("*")]
        self.assertEqual(len(new), 1 + 3 + 1 + len(self.files) + 3)     # data, .tp-manifest + 2, ecg-v2, files, folders
        for p in new:
            st = p.lstat()
            self.assertEqual(owned.get((st.st_dev, st.st_ino)), (61001, 61001), p)
        inc = self.inc.stat()
        self.assertNotIn((inc.st_dev, inc.st_ino), owned)       # the staging area stays root's: 700, not the container's
        # The one line that differs on the VM.
        fd = os.open(self.src/"a.csv", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with patch.object(g, "TEST", ""), patch.object(g.os, "fchown") as chown:
            g.put_own(fd, (61001, 61001), 0o640)
        chown.assert_called_once_with(fd, 61001, 61001)
        self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o640)

    def test_put_needs_space(self):
        g = self.g
        real = os.statvfs

        def small(**kw):
            def fake(p):
                s = real(p)
                v = dict(f_bavail=s.f_bavail, f_frsize=s.f_frsize, f_files=s.f_files, f_favail=s.f_favail)
                v.update(kw)
                return types.SimpleNamespace(**v)
            return fake
        with patch.object(g.os, "statvfs", side_effect=small(f_bavail=0)):
            self.refused("磁碟只剩 0 B 可用")
        with patch.object(g.os, "statvfs", side_effect=small(f_files=1000, f_favail=5)):
            self.refused("inode")
        with patch.object(g, "PUT_RESERVE", 1 << 62):
            self.refused("以後至少要留")
        self.put()

    def test_put_reports_a_missing_manifest_precisely(self):
        g = self.g
        real = os.rename

        def rename(a, b, **kw):
            if a.startswith(".") and a.endswith(".source"):
                raise OSError(errno.EIO, "Input/output error")
            return real(a, b, **kw)
        with patch.object(g.os, "rename", side_effect=rename), \
                self.assertRaisesRegex(g.Fail, "資料已經放進 /workspace/proj/data/ecg-v2（8 個檔案，摘要值 [0-9a-f]{64}），"
                                               "但檔案清單沒有放進 data/.tp-manifest/.*請刪掉 /workspace/proj/data/ecg-v2 再放一次"):
            self.put()
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())
        self.assertEqual(self.staged(), [])

    def test_menu_prompts(self):
        """No terminal: the folder's full path, then the colleague and the project by number or name; the name is the
        folder's own, asked only when it cannot be used; one question at the end."""
        g = self.g
        for answers in ([""], ["/home/tpadmin/ecg-v2", ""], ["/home/tpadmin/ecg-v2", "alice", ""]):
            with patch("builtins.input", side_effect=answers) as inp:     # Enter at any question: cancelled
                g.put_data()
            self.assertEqual(inp.call_count, len(answers))
            self.assertTrue(self.out().endswith("沒有放入。\n"), answers)
        self.assertFalse(self.inc.exists())
        self.yes.assert_not_called()
        self.yes.return_value = False                                       # No at the question: nothing is reported
        with patch("builtins.input", side_effect=["/home/tpadmin/ecg-v2", "1", "proj"]):
            g.put_data()
        self.yes.assert_called_once_with("確認放進 alice 的專案 proj？", False)
        out = self.out()
        for text in ("選同事：\n  1. alice（2 個專案）\n  2. bob（還沒有 tp 同步過的專案）\n同事：alice\n",
                     "選 alice 的專案：\n  1. other\n  2. proj\n專案：proj\n",
                     "\n要放入：\n  資料夾：/home/tpadmin/ecg-v2（8 個檔案，共 2.3 KiB）\n  同事：alice\n  專案：proj\n"
                     "  放進：/workspace/proj/data/ecg-v2\n", "沒有放入。"):
            self.assertIn(text, out)
        self.assertNotIn("已放入", out)
        self.assertFalse(self.data.exists())
        self.yes.return_value = True
        # A colleague without a project cannot be picked; numbers and names both work; no question about the name.
        with patch("builtins.input", side_effect=["/home/tpadmin/ecg-v2", "3", "bob", "alice", "2"]) as inp:
            g.put_data()
        self.assertEqual(inp.call_count, 5)
        out = self.out()
        digest = hashlib.sha256((self.data/".tp-manifest/ecg-v2.sha256").read_bytes()).hexdigest()
        for text in ("  沒有這個同事", "  bob 的 /workspace 裡還沒有 tp 同步過的專案",
                     f"已放入 alice 的 /workspace/proj/data/ecg-v2：{len(self.files)} 個檔案",
                     f"摘要值：{digest}", "告訴同事資料的名稱 ecg-v2 就好", "用 tp data --verify ecg-v2 自己核對",
                     "不用轉告摘要值；Claude 角色 R2.2.6 起", "同事的 tp 還是舊版（R2.2.5）時才要轉告",
                     "tp data --verify ecg-v2 <摘要值>"):
            self.assertIn(text, out)
        self.assertNotIn("檔案清單：", out)
        # Only one project: it is taken without asking. A folder name that cannot be used is asked for, and so is one
        # already in data/.
        (self.ws/"other/.tp/origin").unlink()
        os.rename(self.src, self.src.with_name("ecg v3"))
        with patch("builtins.input", side_effect=["/home/tpadmin/ecg v3", "alice", "ecg v3", "ecg-v2", "ecg-v3"]):
            g.put_data()
        self.assertTrue((self.data/"ecg-v3/a.csv").is_file())
        out = self.out()
        for text in ("專案：proj（只有這一個）", "  資料夾的名稱 ecg v3 不能直接當作 data/ 裡的名稱",
                     "  只能用英數字和 . _ + -", "  alice 的 /workspace/proj/data/ecg-v2 已經有了：放入不會覆蓋或合併"):
            self.assertIn(text, out)
        # Only one colleague, and that one has no project yet; no colleague at all.
        reg = g.reg_load()
        reg["users"][0]["active"] = False
        g.reg_save(reg)
        with patch("builtins.input", side_effect=["/home/tpadmin/ecg v3"]), \
                self.assertRaisesRegex(g.Fail, "bob 的 /workspace 裡還沒有 tp 同步過的專案"):
            g.put_data()
        reg["users"][1]["active"] = False
        g.reg_save(reg)
        with patch("builtins.input", side_effect=[]):
            g.put_data()
        self.assertTrue(self.out().endswith("（還沒有同事）\n"))

    def test_name_already_in_shared_data_is_refused(self):
        """tp data looks in /data first: with the same name there, the colleague would never reach the project's copy."""
        g = self.g
        os.makedirs(g.P("/srv/tp-gpu/datasets/ecg-v2"))
        answers = ["/home/tpadmin/ecg-v2", "alice", "proj"]                 # the name: the source folder's own
        with patch("builtins.input", side_effect=answers):                  # /data is not set: nothing to shadow
            g.put_data()
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())
        shutil.rmtree(self.data)
        reg = g.reg_load()
        reg["data"] = "/srv/tp-gpu/datasets/"
        g.reg_save(reg)
        with patch("builtins.input", side_effect=answers + ["ecg-v2", "ecg-v2-alice"]):
            g.put_data()
        self.assertIn("核准的資料目錄（/data）裡已經有 ecg-v2", self.out())
        self.assertEqual(sorted(os.listdir(self.data)), [".tp-manifest", "ecg-v2-alice"])
        self.assertEqual(sorted(os.listdir(self.data/".tp-manifest")), ["ecg-v2-alice.sha256", "ecg-v2-alice.source"])


class HostPut(PutBase):
    """python3 -I gpu-side.py put <資料夾> on the GPU server: ssh, sudo and tar are fakes, and the VM side is the same
    release's put-vm run for real (TEST mode) in the VM's home, where tp-gpu-kit is."""

    def setUp(self):
        super().setUp()
        g = self.g
        t = g.TEST
        self.stack.enter_context(patch.dict(os.environ, TP_SETUP_TEST_PUT_RESERVE="0"))
        self.stack.enter_context(patch.object(g.pwd, "getpwuid",
                                              return_value=types.SimpleNamespace(pw_dir="/home/gpuadmin")))
        self.vmhome = Path(g.P("/home/tpadmin"))
        (self.vmhome/"tp-gpu-kit").symlink_to(self.kits["gpu"])
        self.host = Path(g.P("/home/gpuadmin/ecg-v2"))
        shutil.copytree(self.src, self.host, symlinks=True)
        shutil.rmtree(self.src)             # only the GPU server has it
        bin = Path(g.P("/bin"))
        bin.mkdir(parents=True, exist_ok=True)
        tar = shutil.which("tar")
        self.ssh_log = Path(t)/"ssh.log"
        fakes = {
            "ssh": f"""#!{os.path.realpath(__import__("sys").executable)} -I
import json, os, sys
a = sys.argv[1:]
with open({str(self.ssh_log)!r}, "a") as f:
    f.write(json.dumps(a) + "\\n")
if "-O" in a:
    sys.exit(0)
if "-M" in a:
    rc = os.path.join({t!r}, "ssh-master-rc")
    sys.exit(int(open(rc).read()) if os.path.exists(rc) else 0)
os.chdir({str(self.vmhome)!r})
os.execv("/bin/sh", ["sh", "-c", a[-1]])
""",
            "sudo": '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n',
            "tar": f'#!/bin/sh\nexec {tar} "$@"\n',
            "docker": f'#!/bin/sh\n[ -f {t}/docker-top ] || exit 1\ncat {t}/docker-top\n',
        }
        for name, text in fakes.items():
            (bin/name).write_text(text)
            os.chmod(bin/name, 0o755)

    def host_put(self, *answers, folder="/home/gpuadmin/ecg-v2", keys=""):
        """put on the GPU server: answers for input(), keys for the menus (when TP_SETUP_TEST_MENU is set)."""
        with patch("builtins.input", side_effect=list(answers)) as self.inp, \
                patch.object(self.g.sys, "stdin", io.StringIO(keys)):
            return self.g.put_main(["put"] + ([folder] if folder else []))

    def ssh_calls(self):
        return [json.loads(x) for x in self.ssh_log.read_text().splitlines()] if self.ssh_log.exists() else []

    def temp(self):
        top = self.vmhome/"tp-gpu-put"
        return sorted(os.listdir(top)) if top.exists() else None

    def test_one_command_puts_and_records(self):
        g = self.g
        self.assertEqual(self.host_put("alice", "proj"), 0)                # the name: the folder's own
        dest = self.data/"ecg-v2"
        for rel, data in self.files.items():
            self.assertEqual((dest/rel).read_bytes(), data, rel)
        self.assertTrue((dest/"empty").is_dir())
        self.assertEqual(stat.S_IMODE((dest/"run.sh").stat().st_mode), 0o755)
        manifest = (self.data/".tp-manifest/ecg-v2.sha256").read_bytes()
        self.assertEqual(manifest, listing(dest))
        self.assertEqual((self.rec/"ecg-v2.sha256").read_bytes(), manifest)
        record = (self.rec/"ecg-v2.source").read_text()
        for text in ("資料：ecg-v2\n", "（GPU 管理員在 GPU 伺服器用 put 放入）\n", "來源：GPU 伺服器上的資料夾 ecg-v2\n",
                     f"檔案數：{len(self.files)}，共 {sum(len(d) for d in self.files.values())} bytes\n"):
            self.assertIn(text, record)
        self.assertNotIn("/home", record)
        self.assertEqual((self.data/".tp-manifest/ecg-v2.source").read_text(), record)
        log = Path(g.P(g.LOG_FILE)).read_text()
        self.assertRegex(log, r"放入資料：GPU 伺服器上的 /home/gpuadmin/ecg-v2（暫存在 /home/tpadmin/tp-gpu-put/"
                              r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}/ecg-v2） → user1 的 /workspace/proj/data/ecg-v2")
        # The temporary copy on the VM is gone; so is the SSH control folder here.
        self.assertIsNone(self.temp())
        self.assertEqual(self.staged(), [])
        out = self.out()
        digest = hashlib.sha256(manifest).hexdigest()
        for text in ("選同事：\n  1. alice（2 個專案）\n  2. bob（還沒有 tp 同步過的專案）\n同事：alice\n",
                     "選 alice 的專案：\n  1. other\n  2. proj\n專案：proj\n", "清點 /home/gpuadmin/ecg-v2 …",
                     "\n要放入：\n  資料夾：/home/gpuadmin/ecg-v2（8 個檔案，共 2.3 KiB）\n  同事：alice\n  專案：proj\n"
                     "  放進：/workspace/proj/data/ecg-v2\n",
                     "請確認上面列的是核准給這位同事用的資料。", "複製到暫存區",    # the VM's output, shown here
                     f"已放入 alice 的 /workspace/proj/data/ecg-v2：{len(self.files)} 個檔案", f"摘要值：{digest}",
                     "用 tp data --verify ecg-v2 自己核對"):
            self.assertIn(text, out)
        self.assertNotIn(g.PUT_MARK, out)
        self.yes.assert_called_once_with("確認放進 alice 的專案 proj？", False)
        self.assertEqual(self.inp.call_count, 2)                            # the colleague and the project
        # One login: the master first, then every call through it, and no forwarding of any kind.
        calls = self.ssh_calls()
        master, *rest, close = calls
        self.assertEqual(master[:2], ["-M", "-S"])
        self.assertTrue({"-f", "-N", "ControlPersist=1800"} <= set(master))
        ctl = master[2]
        self.assertFalse(os.path.exists(os.path.dirname(ctl)))
        self.assertEqual(close, ["-S", ctl, "-O", "exit", "tpadmin@172.31.251.2"])
        ops = []
        for c in [master] + rest:
            for opt in ("ClearAllForwardings=yes", "ForwardAgent=no", "ForwardX11=no", "PermitLocalCommand=no"):
                self.assertIn(opt, c)
        for c in rest:
            self.assertEqual(c[:4], ["-S", ctl, "-o", "ControlMaster=no"])
            self.assertIn("RemoteCommand=none", c)
            self.assertEqual(c[-2], "tpadmin@172.31.251.2")
            words = c[-1].split()
            ops.append(" ".join(words[:words.index("put-vm") + 2]))
        self.assertEqual(ops, ["sudo -n python3 -I tp-gpu-kit/gpu-side.py put-vm info",
                               "sudo -n python3 -I tp-gpu-kit/gpu-side.py put-vm check",
                               "python3 -I tp-gpu-kit/gpu-side.py put-vm recv",          # tpadmin itself
                               "sudo -n python3 -I tp-gpu-kit/gpu-side.py put-vm apply",
                               "python3 -I tp-gpu-kit/gpu-side.py put-vm clean"])

    def test_name_programs_and_cancel(self):
        g = self.g
        (self.data/"ecg-v2").mkdir(parents=True)
        Path(g.TEST, "docker-top").write_text("PID ELAPSED COMMAND\n1 01:00 /sbin/docker-init -- sshd\n"
                                              "7 01:02:03 python train.py --epochs 9\n")
        self.assertEqual(self.host_put("carol", "1", "nope", "proj", "ecg v2", "ecg-v2b"), 0)
        out = self.out()
        for text in ("  沒有這個同事", "  沒有這個專案", "  alice 的 /workspace/proj/data/ecg-v2 已經有了：放入不會覆蓋或合併",
                     "  只能用英數字和 . _ + -", "alice 的容器裡有程式在跑：python train.py --epochs 9（已執行 01:02:03）。"):
            self.assertIn(text, out)
        self.assertTrue((self.data/"ecg-v2b/a.csv").is_file())
        self.assertEqual(os.listdir(self.data/"ecg-v2"), [])
        # Enter at the colleague, Enter at the name (asked because data/ecg-v2 is there), and No at the question:
        # nothing sent, nothing left.
        n = len(self.ssh_calls())
        self.assertEqual(self.host_put(""), 3)
        self.assertEqual(self.host_put("alice", "2", ""), 3)
        self.assertIn("已經有了：放入不會覆蓋或合併", self.out())
        asked = [c.args[0] for c in self.inp.call_args_list]
        self.assertEqual(asked, ["選哪一個（輸入編號或名稱；直接按 Enter 取消）："] * 2
                         + ["放進 data/ 的名稱（英數字和 . _ + -；直接按 Enter 取消）："])
        self.yes.return_value = False
        self.assertEqual(self.host_put("alice", "proj", "ecg-v2c"), 3)
        self.assertIn("沒有放入。", self.out())
        self.assertFalse((self.data/"ecg-v2c").exists())
        self.assertFalse(any("recv" in c[-1] for c in self.ssh_calls()[n:]))
        self.assertIsNone(self.temp())
        # bob has no project yet and cannot be picked.
        self.yes.return_value = True
        self.assertEqual(self.host_put("bob", ""), 3)
        self.assertIn("  bob 的 /workspace 裡還沒有 tp 同步過的專案", self.out())
        # Without a folder and without a terminal, put says how to run it and does nothing.
        n = len(self.ssh_calls())
        with patch.object(g.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(self.host_put(folder=None), 2)
        self.assertIn("用法：python3 -I gpu-side.py put [資料夾]", err.getvalue())
        self.assertEqual(len(self.ssh_calls()), n)

    def test_pick_the_folder_with_the_arrow_keys(self):
        """put without a folder, in a terminal: the folder is picked from your home. One that cannot be read is
        refused before logging in to the VM; going back after logging in does not log in again."""
        g = self.g
        bad = self.host.parent/"aaa"
        (bad/"deep").mkdir(parents=True)
        (bad/"x.csv").write_text("x")
        os.chmod(bad/"deep", 0)
        self.addCleanup(os.chmod, bad/"deep", 0o755)
        with patch.dict(os.environ, TP_SETUP_TEST_MENU="1"):
            self.assertEqual(self.host_put(folder=None, keys="\r\x1b[B\r\x1b[D\r\r\x1b[B\r"), 0)
        out = self.out()
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())
        for text in ("位置：/home/gpuadmin", "資料夾：/home/gpuadmin/aaa\n", "✗ 你的帳號讀不到來源裡的 deep",
                     "資料夾：/home/gpuadmin/ecg-v2\n", "同事：alice\n", "專案：proj\n"):
            self.assertIn(text, out)
        self.assertEqual(out.count("清點 /home/gpuadmin/ecg-v2 …"), 2)     # counted again when picked again
        self.assertEqual(out.count("登入 VM"), 1)
        self.assertEqual([c[0] for c in self.ssh_calls()].count("-M"), 1)
        self.yes.assert_called_once_with("確認放進 alice 的專案 proj？", False)
        self.assertEqual(self.inp.call_count, 0)

    def test_source_checked_here(self):
        g = self.g
        for folder, why in (("/home/gpuadmin", "不能是你的家目錄或它的上層：請給裡面放資料的那個資料夾，例如 /home/gpuadmin/ecg-v2"),
                            ("/home/gpuadmin/missing", "要是已經存在的資料夾"), ("/etc/ssh", "系統的目錄")):
            self.assertEqual(self.host_put(folder=folder), 1)
            self.assertIn(why, self.out())
        (self.host/"link").symlink_to("a.csv")
        self.assertEqual(self.host_put(), 1)
        self.assertIn("符號連結 link", self.out())
        (self.host/"link").unlink()
        os.chmod(self.host/"sub/deep", 0)
        self.addCleanup(os.chmod, self.host/"sub/deep", 0o755)
        self.assertEqual(self.host_put(), 1)
        self.assertIn("你的帳號讀不到來源裡的 sub/deep", self.out())
        self.assertEqual(self.ssh_calls(), [])                  # nothing reaches the VM before the folder is fine

    def test_vm_side_refusals_clean_up(self):
        g = self.g
        # The source changes after it was counted here: the VM counts it again and puts nothing in.
        def late(*a):
            (self.host/"late.csv").write_text("x")
            return True
        self.yes.side_effect = late
        self.assertEqual(self.host_put("alice", "proj"), 1)
        self.assertIn("傳到 VM 的資料（9 個檔案", self.out())
        self.assertIn("和 GPU 伺服器上清點的（8 個檔案", self.out())
        self.yes.side_effect = None
        (self.host/"late.csv").unlink()
        self.assertFalse((self.data/"ecg-v2").exists())
        self.assertEqual((self.temp(), self.staged(), os.listdir(self.rec) if self.rec.exists() else []), (None, [], []))
        # The VM's menu is open (it holds the lock): nothing is put in, and the copy is deleted.
        lock = Path(g.P(g.LOCK_FILE))
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        g.fcntl.flock(fd, g.fcntl.LOCK_EX)
        self.assertEqual(self.host_put("alice", "proj"), 1)
        self.assertIn("✗ VM：VM 上有另一個設定腳本正在執行（例如 VM 的選單還開著）", self.out())
        self.assertIn("刪掉 VM 上的暫存", self.out())
        self.assertIsNone(self.temp())
        g.fcntl.flock(fd, g.fcntl.LOCK_UN)
        # Not enough room on the VM for the two copies: stopped before anything is sent.
        n = len(self.ssh_calls())
        with patch.dict(os.environ, TP_SETUP_TEST_PUT_RESERVE=str(1 << 62)):
            self.assertEqual(self.host_put("alice", "proj"), 1)
        self.assertIn("所在的磁碟只剩", self.out())
        self.assertFalse(any("recv" in c[-1] for c in self.ssh_calls()[n:]))
        self.assertIsNone(self.temp())
        self.assertEqual(self.host_put("alice", "proj"), 0)

    def test_leftovers_old_kit_and_no_login(self):
        g = self.g
        old = self.vmhome/"tp-gpu-put/20261201-000000-deadbeef/ecg"
        old.mkdir(parents=True)
        (old/"x").write_text("x")
        (self.vmhome/"tp-gpu-put/not-an-id").mkdir()
        self.yes.side_effect = [False, False]           # keep the leftover; then No at the question
        self.assertEqual(self.host_put("alice", "proj"), 3)
        self.assertIn("VM 上有之前沒有完成的放入留下的暫存（~/tp-gpu-put/）：20261201-000000-deadbeef（2026-12-01 00:00 UTC 開始）",
                      self.out())
        self.assertEqual(self.temp(), ["20261201-000000-deadbeef", "not-an-id"])
        self.yes.side_effect = None
        self.assertEqual(self.host_put("alice", "proj"), 0)
        self.assertEqual(self.temp(), ["not-an-id"])    # only what put made is deleted
        # The VM still has an older kit: it does not answer put-vm.
        (self.vmhome/"tp-gpu-kit").unlink()
        (self.vmhome/"tp-gpu-kit").mkdir()
        (self.vmhome/"tp-gpu-kit/gpu-side.py").write_text("import sys\nprint('用法：…')\nsys.exit(2)\n")
        self.assertEqual(self.host_put(), 1)
        self.assertIn("VM 沒有回覆 put 的結果（info，結束碼 2：用法：…）", self.out())
        self.assertIn("要和這台是同一版", self.out())
        Path(g.TEST, "ssh-master-rc").write_text("255")
        self.assertEqual(self.host_put(), 1)
        self.assertIn("登入不了 VM（ssh 結束碼 255）", self.out())

    def test_put_vm_rejects_bad_requests(self):
        g = self.g
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(g.put_main(["put-vm", "info"]), 2)
            self.assertEqual(g.put_main(["put-vm", "rm", "7b7d"]), 2)
            self.assertEqual(g.put_main(["put-vm", "info", "zz"]), 2)
        self.assertIn("不用自己執行", err.getvalue())

        def reply(op, **params):
            before = len(self.out())
            rc = g.put_vm(op, params)
            line = self.out()[before:].strip().splitlines()[-1]
            self.assertTrue(line.startswith(g.PUT_MARK), line)
            return rc, json.loads(line[len(g.PUT_MARK):])
        rc, res = reply("info")
        self.assertEqual((rc, res["proto"], [u["name"] for u in res["users"]]), (0, 1, ["alice", "bob"]))
        for params, why in (({"id": "../x", "base": "ecg"}, "暫存的編號或資料夾名稱不對"),
                            ({"id": "20261201-000000-deadbeef", "base": ".."}, "暫存的編號或資料夾名稱不對"),
                            ({"id": "20261201-000000-deadbeef", "base": "a/b"}, "暫存的編號或資料夾名稱不對")):
            rc, res = reply("recv", **params)
            self.assertEqual((rc, res["error"]), (1, why))
        rc, res = reply("check", user="carol", proj="proj", name="x", files=1, bytes=1)
        self.assertEqual((rc, res["error"]), (1, "VM 上沒有同事 carol"))
        rc, res = reply("check", user="alice", proj="plain", name="x", files=1, bytes=1)
        self.assertIn("沒有 tp 同步過的專案 plain", res["error"])
        rc, res = reply("check", user="alice", proj="proj", name="-x", files=1, bytes=1)
        self.assertEqual(rc, 0)
        self.assertIn("name_error", res)
        rc, res = reply("clean", ids=["../../srv", "20261201-000000-deadbeef"])
        self.assertEqual((rc, res["removed"]), (0, []))
        self.assertIn("put check 沒有完成：VM 上沒有同事 carol", Path(g.P(g.LOG_FILE)).read_text())


class PutMenu(PutBase):
    """R2.2.7: with a terminal, the folder, the colleague and the project are picked with the arrow keys (TEST mode:
    TP_SETUP_TEST_MENU reads the keys from sys.stdin and leaves the terminal settings alone)."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.dict(os.environ, TP_SETUP_TEST_MENU="1", COLUMNS="100", LINES="30"))
        home = self.src.parent
        (home/"a-first").mkdir()
        (home/".secret").mkdir()
        (home/"notes.txt").write_text("n")
        (home/"link-dir").symlink_to(self.src)

    def keys(self, keys):
        """Run the VM menu's「放入資料」with these keys; return what it printed."""
        before = len(self.out())
        with patch.object(self.g.sys, "stdin", io.StringIO(keys)), patch("builtins.input", side_effect=[]):
            self.g.put_data()
        return self.out()[before:]

    def test_pick_with_the_arrow_keys(self):
        out = self.keys("\x1b[B\r\r\x1b[B\r")      # ecg-v2, alice, proj; the name is the folder's
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())
        self.yes.assert_called_once_with("確認放進 alice 的專案 proj？", False)
        for text in ("選要放入的資料夾（↑↓ 移動、→ 進入、← 上一層、Enter 選定、q 取消）", "位置：/home/tpadmin",
                     "a-first/", "\x1b[7m> 2. ecg-v2/\x1b[0m", "資料夾：/home/tpadmin/ecg-v2\n", "1. alice（2 個專案）",
                     "2. bob（還沒有 tp 同步過的專案）", "同事：alice\n", "選 alice 的專案（↑↓ 移動、Enter 選定、← 回上一步、q 取消；",
                     "專案：proj\n", "已放入 alice 的 /workspace/proj/data/ecg-v2"):
            self.assertIn(text, out)
        for text in (".secret", "notes.txt", "link-dir"):        # only folders that can be put in are listed
            self.assertNotIn(text, out)
        self.assertEqual(out.count("\x1b[?25l"), 3)              # the cursor is hidden in each menu, and shown again
        self.assertEqual(out.count("\x1b[?25h"), 3)

    def test_back_and_refusals(self):
        # a-first is empty; ← goes up with the cursor on it; bob has no project; ← in the project menu goes back to
        # the colleague; a number jumps to that line.
        out = self.keys("\x1b[C\x1b[D\x1b[B\r\x1b[B\r\x1b[A\r\x1b[D\r2\r")
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())
        for text in ("位置：/home/tpadmin/a-first", "（這裡沒有資料夾）",
                     "✗ bob 的 /workspace 裡還沒有 tp 同步過的專案（有 .tp/origin 的資料夾）"):
            self.assertIn(text, out)
        self.assertEqual(out.count("同事：alice\n"), 3)                # picked twice, and in the summary
        # ← in the colleague menu goes back to the folder, with the cursor on the one picked before.
        shutil.rmtree(self.data)
        out = self.keys("\x1b[B\r\x1b[D\r\r\x1b[B\r")
        self.assertTrue((self.data/"ecg-v2/a.csv").is_file())
        self.assertEqual(out.count("資料夾：/home/tpadmin/ecg-v2\n"), 2)

    def test_cancel_and_folders_that_cannot_be_put_in(self):
        for keys in ("q", "\x1b", "\x1b[B\rq", "\x1b[B\r\rq", ""):     # q, Esc, or no more input
            self.assertTrue(self.keys(keys).endswith("沒有放入。\n"), keys)
        self.assertFalse(self.data.exists())
        self.yes.assert_not_called()
        # Up from the home: the home itself cannot be put in (.ssh and the shell history would go into the container).
        out = self.keys("\x1b[D\rq")
        self.assertIn("位置：/home\n", out)
        self.assertIn("✗ 不能是 tpadmin 的家目錄或它的上層", out)
        # ← at / stays there; a folder that cannot be read says so.
        out = self.keys("\x1b[D" * 4 + "q")
        self.assertIn("位置：/\n", out)
        os.chmod(self.src.parent/"a-first", 0)
        self.addCleanup(os.chmod, self.src.parent/"a-first", 0o755)
        out = self.keys("\x1b[Cq")
        self.assertIn("（讀不到這個資料夾：Permission denied）", out)
        self.assertFalse(self.data.exists())

    def test_keys_and_drawing(self):
        g = self.g

        with patch.object(g.sys, "stdin", io.StringIO("\x1b[A\x1bOB\x1b[C\x1b[D\x1b[5~\x1b[6~\x1b[H\x1b[4~\x1b[1;5A"
                                                      "\x7f\n\rq\x047x\x1bx\x1b[Z")):
            k = g.PutKeys()
            self.assertEqual([k.key() for _ in range(19)],
                             ["up", "down", "right", "left", "pgup", "pgdn", "home", "end", "up", "left", "enter", "enter",
                              "quit", "quit", "7", None, None, None, "quit"])     # the last: no more input

        def menu(text, rows, **kw):
            with patch.object(g.sys, "stdin", io.StringIO(text)), contextlib.redirect_stdout(io.StringIO()) as o:
                return g.put_menu("標題", rows, **kw), o.getvalue()
        rows = [f"第 {i} 項" for i in range(1, 16)]
        self.assertEqual(menu("12\r", rows)[0], ("enter", 11))         # 1, 2: line 12
        self.assertEqual(menu("16\r", rows)[0], ("enter", 5))          # no line 16: 6
        self.assertEqual(menu("0\x1b[B\r", rows)[0], ("enter", 1))
        self.assertEqual(menu("\x1b[A\x1b[6~\x1b[4~\x1b[B\r", rows)[0], ("enter", 14))     # no wrapping round
        self.assertEqual(menu("\x1b[C", rows, pos=3)[0], ("right", 3))
        with patch.dict(os.environ, LINES="10", COLUMNS="24"):
            (act, pos), out = menu("\x1b[4~\r", rows)
            self.assertEqual((act, pos), ("enter", 14))
            last = out.split("\x1b[J")[-2]                             # the last drawing (the last one is erased)
            self.assertIn("...（上面還有 10 項）", last)
            self.assertIn("> 15. 第 15 項", last)
            self.assertNotIn("第 10 項", last)
            self.assertLessEqual(last.count("\n"), 8)                  # it fits: no line is pushed off the screen
            (act, pos), out = menu("\r", ["很長的名稱" * 10])
            for line in out.split("\x1b[J")[-2].splitlines():
                self.assertLessEqual(g.put_cells(line.replace("\x1b[7m", "").replace("\x1b[0m", "")), 23, line)
            self.assertIn("...", out)
        self.assertEqual((g.put_cells("中文ab"), g.put_cells("↑"), g.put_cells("e\u0301")), (6, 2, 1))
        # The menu is erased and the cursor shown again also when Ctrl-C stops it.

        class Stopped:
            def read(self, n):
                raise KeyboardInterrupt
        with patch.object(g.sys, "stdin", Stopped()), contextlib.redirect_stdout(io.StringIO()) as o, \
                self.assertRaises(KeyboardInterrupt):
            g.put_menu("標題", rows)
        self.assertTrue(o.getvalue().endswith("\x1b[J\x1b[?25h"))


class CheckFiles(unittest.TestCase):
    def test_export_helper_is_checked_when_present(self):
        check = load(KIT/"container/check-containers.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))/"srv"
            build = root/"build"
            build.mkdir(parents=True)
            for n in ("firewall.sh", "check-containers.py", "compose.yaml", "sshd_config", "Dockerfile"):
                (build/n).write_text("")
                os.chmod(build/n, 0o644)
            conf = Path(tmp)/"tp-gpu-firewall"
            conf.write_text("")
            os.chmod(conf, 0o644)
            for d in (root, build):
                os.chmod(d, 0o755)
            with patch.object(check, "ROOT", str(root)), patch.object(check, "BUILD", str(build)), \
                    patch.object(check, "CONF", str(conf)), patch.object(check, "OWNER_UID", os.getuid()):
                self.assertEqual(check.check_files(), [])           # a kit before R2.2.5 has no helper
                (build/"tp-gpu-export.py").write_text("")
                os.chmod(build/"tp-gpu-export.py", 0o666)
                bad, = check.check_files()
                self.assertIn("tp-gpu-export.py 要屬於 root", bad)
                os.chmod(build/"tp-gpu-export.py", 0o644)
                self.assertEqual(check.check_files(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
