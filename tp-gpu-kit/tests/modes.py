#!/usr/bin/env python3
"""R2.2.1 integration tests. Isolated homes, real client scripts, no external SSH."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch
import zipfile

KIT = Path(__file__).resolve().parents[1]
ROLES = "up down info data sync run bg log wait ps kill pull push prune sh".split()


class Modes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        base = Path(tmp.name)
        sp.run(["/usr/bin/python3", "-IB", KIT/"build-roles.py", "--out", base/"zips"],
               check=True, capture_output=True)
        with zipfile.ZipFile(base/"zips/tp-claude.zip") as z:
            z.extractall(base)
        cls.src = base/"tp-gpu-kit/claude-side"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(tmp.name)
        self.home = self.w / "user"
        self.root = self.w / "my projects" / "project"
        self.sub = self.root / "src"
        self.sub.mkdir(parents=True)
        self.home.mkdir()
        sp.run(["git", "init", "-q", self.root], check=True)
        self.db = self.home/".config/tp/modes.json"
        self.settings = self.home/".claude/settings.json"
        self.trace = self.w/"calls"
        shim = self.w/"no-ssh"
        shim.write_text('#!/bin/sh\necho invoked >> "$TEST_TRACE"\nexit 255\n')
        shim.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.home), TP_SSH=str(shim), TEST_TRACE=str(self.trace))
        self.tp = self.src/"tp"
        self.runner = self.src/"tp-mode.py"
        with patch.dict(os.environ, self.env):
            spec = importlib.util.spec_from_file_location("installer", self.src/"install-tp.py")
            self.u = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.u)

    def cli(self, *args, cwd=None, home=None, stdin="", ok=True, **extra):
        env = dict(self.env, HOME=str(home or self.home), **extra)
        r = sp.run(["/bin/sh", self.tp, *args], input=stdin, env=env, cwd=cwd or self.root,
                   text=True, capture_output=True, timeout=7)
        self.assertEqual(r.returncode == 0, ok, (args, r.stdout, r.stderr))
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout + r.stderr

    def event(self, cmd=None, *, cwd=None, tool="Bash", via_settings=False):
        name = "SessionStart" if cmd is None else "PreToolUse"
        payload = {"hook_event_name": name, "cwd": str(cwd or self.sub),
                   "session_id": "test", "tool_name": tool, "tool_input": {"command": cmd}}
        if via_settings:
            hook = json.loads(self.settings.read_text())["hooks"][name][-1]["hooks"][0]
            args = ["/bin/sh", "-c", hook["command"]]
        else:
            args = ["/usr/bin/python3", "-IB", self.runner, "hook"]
        r = sp.run(args, input=json.dumps(payload), env=self.env, cwd=self.w, timeout=7,
                   capture_output=True, text=True, check=True)
        self.assertFalse(r.stderr)
        if not r.stdout:
            return {}
        response = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(response.pop("hookEventName"), name)
        return response

    def install(self):
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()):
            plan = self.u.settings_plan()
            self.u.install_tp()
            self.u.ensure_claude_md()
            self.u.install_hooks(plan)
        self.tp = self.home/".local/bin/tp"

    def test_default_no_writes_or_network(self):
        self.assertIn("auto", self.cli("mode", "show"))
        self.assertIn("auto", self.event()["additionalContext"])
        self.assertIn("tp mode", self.cli("help"))
        self.assertFalse(list(self.home.iterdir()))
        self.assertFalse(self.trace.exists())

    def test_menu(self):
        for key, mode in enumerate(("local", "gpu", "auto"), 1):
            self.assertIn("目前模式：" + mode, self.cli("mode", stdin=f"X\n{key}\n"))
            self.assertEqual(json.loads(self.db.read_text()), {str(self.root): mode})
        self.assertFalse(self.trace.exists())

    def test_menu_cancel_invalid_and_eof(self):
        self.cli("mode", "local")
        original = self.db.read_bytes()
        for value in ("0\n", "\n", "", "abc\n"):
            self.assertIn("未修改", self.cli("mode", stdin=value))
        for args in (["bad"], ["gpu", "more"], ["show", "local"]):
            self.cli("mode", *args, ok=False)
        self.assertEqual(original, self.db.read_bytes())

    def test_git_subdir_symlink_and_alias(self):
        self.cli("mode", "local", cwd=self.sub)
        alias = self.w/"alias"
        alias.symlink_to(self.sub)
        self.assertIn("local", self.cli("mode", "show", cwd=alias, TP_PROJECT="another"))
        self.assertIn("local", self.event(cwd=alias)["additionalContext"])
        self.assertEqual(set(p.name for p in self.root.iterdir()), {".git", "src"})

    def test_tp_project_marker(self):
        self.cli("mode", "local")
        (self.sub/".tp-project").write_text("different-name\n")
        inner = self.sub/"child"
        inner.mkdir()
        self.cli("mode", "gpu", cwd=inner)
        self.assertIn("gpu", self.event(cwd=self.sub)["additionalContext"])
        self.assertIn("local", self.cli("mode", "show"))
        self.assertEqual(json.loads(self.db.read_text()), {str(self.root):"local", str(self.sub):"gpu"})

    def test_users_paths_and_no_repo(self):
        other = self.w/"other/project"
        other.mkdir(parents=True)
        second = self.w/"user2"
        second.mkdir()
        self.cli("mode", "local")
        self.cli("mode", "gpu", cwd=other)
        self.assertIn("gpu", self.cli("mode", "show", cwd=other))
        self.assertIn("auto", self.cli("mode", "show", home=second))
        self.cli("mode", "gpu", home=second)
        self.assertIn("local", self.cli("mode", "show"))
        self.assertIn("gpu", self.cli("mode", "show", home=second))
        self.cli("mode", "local", cwd=self.home, ok=False)

    def test_plain_subfolder_inherits_without_extending_transfers(self):
        top = self.w/"plain"
        leaf = top/"scripts"
        leaf.mkdir(parents=True)
        self.cli("mode", "local", cwd=top)
        self.cli("sync", cwd=leaf, ok=False)
        self.assertIn("local", self.event(cwd=leaf)["additionalContext"])
        self.assertFalse(self.trace.exists())
        self.cli("mode", "gpu", cwd=leaf)
        self.assertIn("gpu", self.cli("mode", "show", cwd=top))
        out = sp.check_output(["/usr/bin/python3", "-IB", self.runner, "check", "sync"],
                              env=self.env, cwd=leaf, text=True)
        self.assertEqual(out.strip(), str(leaf))
        (leaf/".tp-project").touch()
        self.assertIn("auto", self.cli("mode", "show", cwd=leaf))

    def test_atomic_concurrent_saves(self):
        dirs = [self.w/f"repo-{n}" for n in range(12)]
        for p in dirs:
            p.mkdir()
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda p: self.cli("mode", "local", cwd=p), dirs))
        self.assertEqual(json.loads(self.db.read_text()), {str(p):"local" for p in dirs})
        self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.db.parent.stat().st_mode), 0o700)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_no_remote_in_local(self):
        self.cli("mode", "local")
        for cmd in ROLES:
            with self.subTest(cmd=cmd):
                self.assertIn("local", self.cli(cmd, "demo", cwd=self.sub, ok=False))
        self.assertFalse(self.trace.exists())
        self.assertIsNone(self.event("python3 test.py").get("permissionDecision"))
        self.assertEqual(self.event("tp sync")["permissionDecision"], "deny")
        self.assertEqual(self.event("tp mode show"), {})

    def test_offline_gpu_has_no_local_fallback(self):
        self.cli("mode", "gpu")
        for args in (["run", "touch never"], ["bg", "demo", "touch never"], ["sh", "touch never"]):
            self.cli(*args, ok=False)
        self.assertEqual(len(self.trace.read_text().splitlines()), 3)
        self.assertFalse((self.root/"never").exists())
        self.cli("mode", "auto")
        self.cli("run","touch never",ok=False)
        self.assertEqual(len(self.trace.read_text().splitlines()), 4)
        self.assertFalse((self.root/"never").exists())

    def test_gpu_pretool_and_context(self):
        self.cli("mode", "gpu")
        ctx = self.event()["additionalContext"]
        self.assertIn("tp mode = gpu", ctx)
        self.assertIn("tp info", ctx)
        self.assertIn("tp data", ctx)
        self.assertIn("1 GB", ctx)
        self.assertIn("備份", ctx)
        self.assertIn("公開資料", ctx)
        self.assertIn("未同意", ctx)
        self.assertNotIn(str(self.root), ctx)
        for cmd in ("python train.py", "make", "pytest", "gcc a.c", "bash train.sh", "./run",
                    "ls; ./run", "git status && make", "tp ps | sh", "tp run foo && make",
                    'tp run "echo $(make)"', "tp mode auto", "env python eval.py", "tp ps\npytest"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd)["permissionDecision"], "deny")
        for cmd in ("git status", "git diff", "git -C . --no-pager log", "rg test", "cat main.c", "tp info", "tp data ecg-v2", "tp mode show",
                    "tp sync", 'tp run "make && ./run"', 'tp bg learn "python train.py"',
                    "tp wait learn", "tp pull outputs/metrics.json"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        self.assertEqual(self.event("cmd", tool="Edit"), {})

    def test_mode_change_is_manual_and_auto_is_permissive(self):
        self.assertEqual(self.event("tp mode gpu")["permissionDecision"], "deny")
        self.assertEqual(self.event("python3 -m pytest && echo done"), {})
        self.cli("mode", "gpu")
        self.assertEqual(self.event("make")["permissionDecision"], "deny")
        self.cli("mode", "auto")
        self.assertIn("auto", self.event()["additionalContext"])
        self.assertEqual(self.event("make"), {})

    def test_bad_mode_config_does_not_fall_back(self):
        self.cli("mode", "local")
        for text in ("{", "[]", '{"/tmp":"other"}', '{"relative":"gpu"}',
                     '{"/x":"gpu","/x":"auto"}'):
            self.db.write_text(text)
            self.cli("mode", "auto", ok=False)
            self.cli("sync", ok=False)
            self.assertEqual(self.db.read_text(), text)
        self.assertIn("modes.json", self.event()["additionalContext"])
        self.assertEqual(self.event("pytest")["permissionDecision"], "deny")
        self.assertFalse(self.trace.exists())

    def test_links_rejected(self):
        self.db.parent.mkdir(parents=True)
        target = self.w/"protected"
        target.write_text("{}")
        self.db.symlink_to(target)
        self.cli("mode", "gpu", ok=False)
        self.cli("run", "true", ok=False)
        self.assertEqual(target.read_text(), "{}")
        self.assertFalse(self.trace.exists())

    def test_personal_install_idempotency_hook_and_removal(self):
        existing = {"permissions":{"deny":["Bash(other *)"]}, "hooks":{
            "SessionStart":[{"hooks":[{"type":"command","command":"echo mine"}]}],
            "PreToolUse":[{"matcher":"Edit","hooks":[{"type":"command","command":"true"}]}]}}
        self.settings.parent.mkdir()
        self.settings.write_text(json.dumps(existing))
        self.install()
        self.cli("mode", "gpu")
        before = self.settings.read_bytes()
        self.install()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertIn("gpu", self.event(via_settings=True)["additionalContext"])
        self.assertEqual(self.event("python train.py",via_settings=True)["permissionDecision"], "deny")
        self.assertEqual(self.event('tp run "make"', via_settings=True), {})
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.u.remove_main(True), 0)
        self.assertEqual(json.loads(self.settings.read_text()), existing)
        self.assertFalse(self.tp.exists())
        self.assertFalse(Path(self.u.MODE_HELPER).exists())
        self.assertTrue(self.db.exists())

    def test_invalid_settings_preserved(self):
        self.settings.parent.mkdir()
        for s in ("not json", "[]", '{"timeout":NaN}', '{"a":1,"a":2}', '{"hooks":[]}', '{"hooks":{"PreToolUse":[5]}}'):
            self.settings.write_text(s)
            with self.assertRaises(self.u.Fail):
                self.install()
            self.assertEqual(self.settings.read_text(), s)
            self.assertFalse((self.home/".local/bin/tp").exists())

    def test_no_settings_clobber(self):
        self.settings.parent.mkdir()
        self.settings.write_text('{"disableAllHooks":true,"other":2}')
        with contextlib.redirect_stdout(io.StringIO()):
            plan = self.u.settings_plan()
        self.settings.write_text('{"new":1}')
        with self.assertRaises(self.u.Fail):
            self.u.install_hooks(plan)
        self.assertEqual(json.loads(self.settings.read_text()), {"new":1})
        self.settings.unlink()
        self.settings.symlink_to(self.w/"elsewhere")
        with self.assertRaises(self.u.Fail):
            self.install()


if __name__ == "__main__":
    unittest.main(verbosity=2)
