#!/usr/bin/env python3
"""Exercise the actual tp dispatcher in temporary directories, without a network."""
import json
import os
from pathlib import Path
import pty
import shutil
import subprocess as sp
import tempfile
import unittest

KIT = Path(__file__).resolve().parents[1]
TP = KIT / "claude-side/tp"
LIMIT = 1024**3

# Only execute our own origin/lookup/claim commands, pointed at a throwaway workspace.
SSH = r'''#!/usr/bin/python3 -I
from pathlib import Path
import json, os, shlex, subprocess, sys
assert sys.argv[1] == "tp-gpu"
cmd = " ".join(sys.argv[2:])
with open(os.environ["SSH_TRACE"], "a") as log:
    print(json.dumps(cmd), file=log)
if cmd.startswith(("o=", "mkdir -p ", "if [ -r ")):
    cmd = cmd.replace("'/data/", "'" + os.environ["SHARED"] + "/")
    sys.exit(subprocess.call(["/bin/sh", "-c", cmd]))
if cmd.startswith("rsync --server "):
    sys.exit(subprocess.call(shlex.split(cmd)))
sys.exit(98)
'''

# Record both invocations, including exclusions, links and the selected destination.
RSYNC = r'''#!/usr/bin/python3 -I
import os, json, sys
args = sys.argv[1:]
with open(os.environ["TRANSFER_TRACE"], "a") as log:
    print(json.dumps(args), file=log)
if "--stats" in args:
    assert "--dry-run" in args and "--no-h" in args and os.environ["LC_ALL"] == "C"
    print("Total file size: 9876543210 bytes")
    print(os.environ["STATS"])
    sys.exit(int(os.environ.get("TEST_STATUS", "0")))
if "-n" in args and "--delete" in args:
    print("del. previous.txt")
elif "-n" in args:
    print("1073741824 example.dat")
elif "--dry-run" not in args:
    sys.exit(int(os.environ.get("COPY_STATUS", "0")))
'''


class Uploads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.project = self.base/"home"/"trial"
        self.project.mkdir(parents=True)
        self.shared = self.base/"approved"
        self.shared.mkdir()
        self.dest = self.base/"space"/"trial"
        self.origin = self.dest/".tp/origin"
        self.origin.parent.mkdir(parents=True)
        self.origin.write_text(str(self.project)+"\n")
        self.transfer = self.base/"transfers"
        self.ssh = self.base/"ssh-log"
        self.shim = self.base/"bin"
        self.shim.mkdir()
        for path, body in [(self.base/"fake-ssh", SSH), (self.shim/"rsync", RSYNC)]:
            path.write_text(body)
            path.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.project.parent), TP_HOST="tp-gpu",
                        TP_BASE=str(self.dest.parent), TP_SSH=str(self.base/"fake-ssh"),
                        PATH=str(self.shim)+":"+os.environ["PATH"], TP_PROJECT="trial",
                        SHARED=str(self.shared), TRANSFER_TRACE=str(self.transfer),
                        SSH_TRACE=str(self.ssh))
        self.data = self.project/"data"/"ecg-v2"
        self.data.mkdir(parents=True)
        (self.data/"record").write_text("dummy")

    def calls(self):
        if not self.transfer.exists():
            return []
        return [json.loads(row) for row in self.transfer.read_text().splitlines()]

    def cli(self, *args, size=1, code=0, reply=None, **extra):
        self.transfer.unlink(missing_ok=True)
        self.ssh.unlink(missing_ok=True)
        env = dict(self.env, STATS=f"Total transferred file size: {size} bytes")
        env.update(extra)
        cmd = ["/bin/sh", TP, *args]
        if reply is None:
            result = sp.run(cmd, cwd=self.project, env=env, input="", text=True,
                            capture_output=True, timeout=10)
            msg = result.stdout + result.stderr
        else:
            master, slave = pty.openpty()
            try:
                os.write(master, (reply+"\n").encode())
                result = sp.run(cmd, cwd=self.project, env=env, stdin=slave, stderr=slave,
                                stdout=slave, timeout=10)
                msg = os.read(master, 8192).decode()
            finally:
                os.close(master)
                os.close(slave)
        self.assertEqual(result.returncode, code, msg)
        return msg

    def test_small_increment_of_large_project(self):
        # The total file size in the trial report is >9 GB, the delta alone matters.
        (self.project/".tpignore").write_text("*.npy\n")
        for size in (0, 1, LIMIT-1):
            self.cli("sync", size=size)
            trial, actual = self.calls()
            self.assertIn("--dry-run", trial)
            self.assertEqual([v for v in trial if v not in ("--dry-run","--stats","--no-h")], actual)
            self.assertIn("--exclude=/data", actual)
            self.assertIn("--exclude-from="+str(self.project/".tpignore"), actual)

    def test_block_at_and_above_limit_all_paths(self):
        for size in (LIMIT, LIMIT+1, 100*LIMIT):
            for args in (["sync"], ["run","echo NEVER"], ["bg","test","echo NEVER"],
                         ["push","data/ecg-v2"], ["prune","--yes"]):
                with self.subTest(amount=size, args=args):
                    msg = self.cli(*args, size=size, code=2)
                    self.assertIn(str(size), msg)
                    self.assertIn("是否請 GPU", msg)
                    self.assertIn("未同意", msg)
                    self.assertTrue(all("--dry-run" in a or "-n" in a for a in self.calls()))
                    self.assertEqual(len(self.ssh.read_text().splitlines()), 1)
                    self.assertNotIn("NEVER", self.ssh.read_text())

    def test_first_sync_and_moved_have_no_early_claim(self):
        shutil.rmtree(self.dest)
        self.cli("sync", size=LIMIT, code=2)
        self.assertFalse(self.dest.exists())
        self.cli("sync","--check")
        self.assertFalse(self.dest.exists())
        self.cli("sync")
        self.assertEqual(self.origin.read_text().strip(), str(self.project))
        self.origin.write_text("/another/project\n")
        self.cli("sync", code=2)
        self.assertEqual(self.calls(), [])
        self.cli("sync","--moved", size=LIMIT, code=2)
        self.assertEqual(self.origin.read_text(), "/another/project\n")
        for args in (["--check","--moved"], ["--moved","--check"]):
            self.assertIn("僅比對", self.cli("sync", *args))
            self.assertEqual(self.origin.read_text(), "/another/project\n")
        self.cli("sync","--moved","extra", code=2)
        self.assertEqual(self.calls(), [])

    def test_user_choices_never_upload(self):
        for reply, line in (("y","沒有傳送通知"),("n","另行安排"),("","另行安排")):
            msg = self.cli("push","data", size=LIMIT+1, code=2, reply=reply)
            self.assertIn(line, msg)
            self.assertEqual(len(self.calls()), 1)
            self.assertIn("--dry-run", self.calls()[0])

    def test_bad_stats_or_failed_preflight_cannot_proceed(self):
        for raw in ("", "Total transferred file size: -1 bytes", "Total transferred file size: 1 GB",
                    "Total transferred file size: 0 bytes\nTotal transferred file size: 3 bytes"):
            self.cli("sync", STATS=raw, code=2)
            self.assertEqual(len(self.calls()), 1)
        for status in ("23","24","255"):
            self.cli("run","echo NEVER",TEST_STATUS=status,code=255 if status=="255" else 2)
            self.assertEqual(len(self.calls()), 1)
            self.assertNotIn("NEVER", self.ssh.read_text())

    def test_preflight_and_copy_failure_messages(self):
        self.assertIn(".tpignore", self.cli("sync", TEST_STATUS="23", code=2))
        msg = self.cli("push", "data/ecg-v2", TEST_STATUS="23", code=2)
        self.assertIn("讀不到", msg)
        self.assertNotIn(".tpignore", msg)    # tp push does not read .tpignore
        self.assertIn("重試", self.cli("sync", TEST_STATUS="24", code=2))
        for args in (["sync"], ["push", "data/ecg-v2"]):
            self.assertIn("tp up", self.cli(*args, TEST_STATUS="255", code=255))
            self.assertNotIn("mkdir", self.ssh.read_text())
            # A connection lost during the copy itself keeps the documented 255.
            self.assertIn("tp up", self.cli(*args, COPY_STATUS="255", code=255))

    def test_push_preview_link_and_exclusions(self):
        dest = self.data/"target"
        dest.symlink_to(self.base/"input")
        (self.base/"input").write_text("data")
        msg = self.cli("push","--check","data/ecg-v2/target",size=4)
        self.assertIn("4 bytes", msg)
        self.assertEqual(len(self.calls()), 1)
        preview = self.calls()[0]
        self.assertIn("--copy-links", preview)
        self.assertIn("--exclude=.env", preview)
        # --mkpath needs rsync 3.2.3+. The parent is created after the check instead.
        self.assertNotIn("--mkpath", preview)
        self.assertNotIn("mkdir", self.ssh.read_text())
        self.assertFalse((self.dest/"data").exists())
        self.cli("push","data/ecg-v2/target",size=4)
        self.assertEqual(self.calls()[0], preview)
        self.assertNotIn("--dry-run", self.calls()[1])
        self.assertTrue((self.dest/"data/ecg-v2").is_dir())
        self.assertEqual(sum("mkdir -p" in json.loads(row) for row in self.ssh.read_text().splitlines()), 1)

    def test_info_does_not_send_manifest_or_claim(self):
        shutil.rmtree(self.dest)
        msg=self.cli("info")
        self.assertIn("tp sync --check", msg)
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn("tp-gpu:", self.calls()[0][-1])
        self.assertFalse(self.dest.exists())

    def test_lookup_same_name_does_not_confirm_version(self):
        (self.dest/"data"/"ecg-v2").mkdir(parents=True)
        self.assertIn(str(self.dest/"data"/"ecg-v2"), self.cli("data","ecg-v2"))
        self.origin.write_text("/unrelated")
        self.assertIn("未找到", self.cli("data","ecg-v2"))
        shutil.rmtree(self.dest)
        (self.shared/"ecg-v2").mkdir()
        msg = self.cli("data","ecg-v2")
        self.assertIn("/data/ecg-v2", msg)
        self.assertIn("核對版本", msg)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.calls(), [])
        for bad in (".", "..", "../dataset", "/data", "a;rm", "a/b"):
            self.cli("data",bad,code=2)
            self.assertFalse(self.ssh.exists())

    def test_local_is_offline_and_big_is_pull_only(self):
        for args in (["push","--big","data"], ["sync","--big"]):
            self.cli(*args,code=2)
            self.assertEqual(self.calls(), [])
        self.cli("mode","local",reply="")  # typed in a terminal
        for args in (["data","ecg"],["push","--check","data"],["sync","--check"]):
            self.cli(*args,code=2)
            self.assertFalse(self.ssh.exists())
            self.assertEqual(self.calls(), [])

    @unittest.skipUnless(shutil.which("rsync"), "requires real rsync")
    def test_real_rsync_delta_and_aggregate(self):
        # A local remote-shell adapter invokes the actual rsync sender and receiver.
        self.env["PATH"] = os.environ["PATH"]
        a, b = self.project/"a", self.project/"b"
        for path in (a, b):
            with path.open("wb") as fd:
                fd.truncate(LIMIT//2)
        self.assertIn(str(LIMIT), self.cli("sync",code=2))
        self.assertFalse((self.dest/"a").exists())
        for path in (a,b):
            os.link(path, self.dest/path.name)
        (self.project/"readme").write_text("init")
        self.assertIn("4 bytes",self.cli("sync","--check"))
        self.cli("sync")
        self.assertEqual((self.dest/"readme").read_text(), "init")
        self.cli("push","--check","data/ecg-v2")
        self.assertFalse((self.dest/"data").exists())
        self.cli("push","data/ecg-v2")
        self.assertEqual((self.dest/"data/ecg-v2/record").read_text(),"dummy")


    @unittest.skipUnless(shutil.which("rsync"), "requires real rsync")
    def test_real_first_sync_changed_data_and_prune(self):
        self.env["PATH"] = os.environ["PATH"]
        shutil.rmtree(self.dest)
        item = self.project/"input.txt"
        item.write_text("test")
        self.cli("sync","--check")
        self.assertFalse(self.dest.exists())
        self.cli("sync")
        self.assertEqual(self.origin.read_text().strip(), str(self.project))
        self.assertEqual((self.dest/item.name).read_text(), "test")
        with item.open("wb") as fd:
            fd.truncate(LIMIT+1)
        extra = self.dest/"stale.txt"
        extra.write_text("must remain")
        for args in (["sync"], ["run","echo NEVER"], ["bg","test","echo NEVER"], ["prune","--yes"]):
            self.assertIn(str(LIMIT+1), self.cli(*args,code=2))
            self.assertTrue(extra.exists())
            self.assertEqual((self.dest/item.name).read_text(), "test")
        (self.project/".tpignore").write_text("input.txt\n")
        self.cli("sync")
        self.assertEqual((self.dest/item.name).read_text(), "test")

    @unittest.skipUnless(shutil.which("rsync"), "requires real rsync")
    def test_real_push_creates_missing_parents_after_check(self):
        self.env["PATH"] = os.environ["PATH"]
        deep = self.project/"data"/"a"/"b"
        deep.mkdir(parents=True)
        (deep/"c.txt").write_text("nested")
        self.assertIn("6 bytes", self.cli("push", "--check", "data/a/b/c.txt"))
        self.assertFalse((self.dest/"data").exists())
        self.cli("push", "data/a/b/c.txt")
        self.assertEqual((self.dest/"data/a/b/c.txt").read_text(), "nested")
        self.assertFalse((self.dest/"data/ecg-v2").exists())
        self.cli("push", "data/ecg-v2")
        self.assertEqual((self.dest/"data/ecg-v2/record").read_text(), "dummy")
        (self.project/"top.txt").write_text("root")
        self.cli("push", "top.txt")
        self.assertEqual((self.dest/"top.txt").read_text(), "root")

    @unittest.skipUnless(shutil.which("rsync"), "requires real rsync")
    def test_real_push_external_link_and_exclusions(self):
        self.env["PATH"] = os.environ["PATH"]
        outside = self.base/"external"
        with outside.open("wb") as fd:
            fd.truncate(LIMIT)
        (self.data/"record").unlink()
        (self.data/".env").symlink_to(outside)
        (self.data/"linked").symlink_to(outside)
        for args in (["push","data"],["push","data/ecg-v2/linked"]):
            self.assertIn(str(LIMIT),self.cli(*args,code=2))
            self.assertFalse((self.dest/"data").exists())
        (self.data/"linked").unlink()
        (self.data/"record").write_text("small")
        self.cli("push","data")
        self.assertFalse((self.dest/"data/ecg-v2/.env").exists())
        self.assertEqual((self.dest/"data/ecg-v2/record").read_text(),"small")


if __name__ == "__main__":
    unittest.main(verbosity=2)
