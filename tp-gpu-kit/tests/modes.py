#!/usr/bin/env python3
"""R2.2.4 integration tests. Isolated homes, real client scripts, no external SSH."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pty
import re
import stat
import subprocess as sp
import tempfile
import termios
import unittest
from unittest.mock import patch
import zipfile

KIT = Path(__file__).resolve().parents[1]
ROLES = "up down info data import-script sync run bg log wait ps kill pull push prune sh env".split()
# Claude Code sets CLAUDECODE for the commands it runs, and tp then treats them as not typed by the user.
# These tests play the user, also when they are run from Claude Code.
os.environ.pop("CLAUDECODE", None)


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

    def cli(self, *args, cwd=None, home=None, stdin="", ok=True, tty=False, **extra):
        env = dict(self.env, HOME=str(home or self.home), **extra)
        cmd = ["/bin/sh", self.tp, *args]
        if not tty:
            r = sp.run(cmd, input=stdin, env=env, cwd=cwd or self.root,
                       text=True, capture_output=True, timeout=7)
        else:
            # Only a terminal may change modes. Ctrl-D after the typed lines ends the input.
            master, slave = pty.openpty()
            try:
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                os.write(master, (stdin + "\x04").encode())
                r = sp.run(cmd, stdin=slave, env=env, cwd=cwd or self.root,
                           text=True, capture_output=True, timeout=7)
            finally:
                os.close(master)
                os.close(slave)
        self.assertEqual(r.returncode == 0, ok, (args, r.stdout, r.stderr))
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout + r.stderr

    def mode(self, *args, **kw):
        """tp mode as the user types it in a terminal."""
        return self.cli("mode", *args, tty=True, **kw)

    def event(self, cmd=None, *, cwd=None, tool="Bash", tool_input=None, via_settings=False):
        name = "SessionStart" if cmd is None and tool_input is None else "PreToolUse"
        payload = {"hook_event_name": name, "cwd": str(cwd or self.sub), "session_id": "test",
                   "tool_name": tool, "tool_input": {"command": cmd} if tool_input is None else tool_input}
        if via_settings:
            # The group Claude Code would pick for this event and tool.
            groups = json.loads(self.settings.read_text())["hooks"][name]
            hook = next(g["hooks"][0] for g in groups if "tp-mode.py" in json.dumps(g)
                        and (name == "SessionStart" or re.fullmatch(g["matcher"], tool)))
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
        shown = self.cli("mode", "show")
        self.assertIn("目前模式：gpu", shown)
        self.assertIn("尚未設定，使用預設的 gpu", shown)
        self.assertIn("tp mode = gpu（預設）", self.event()["additionalContext"])
        self.assertIn("tp mode", self.cli("help"))
        self.assertNotIn("auto", self.cli("help"))
        self.assertFalse(list(self.home.iterdir()))
        self.assertFalse(self.trace.exists())

    def test_menu(self):
        out = self.mode(stdin="0\n")
        self.assertIn("1. 僅在 Claude 伺服器執行（local）", out)
        self.assertIn("2. 專案程式在 GPU 容器執行（gpu，預設）", out)
        self.assertNotIn("3.", out)
        self.assertNotIn("auto", out)
        for key, mode in enumerate(("local", "gpu"), 1):
            out = self.mode(stdin=f"X\n3\n{key}\n")
            self.assertEqual(out.count("請輸入 1、2 或 0。"), 2)
            self.assertIn("目前模式：" + mode, out)
            self.assertEqual(json.loads(self.db.read_text()), {str(self.root): mode})
        self.assertFalse(self.trace.exists())

    def test_auto_is_gone_and_saved_auto_reads_as_gpu(self):
        for args, why in ((["auto"], "取消了 auto"), ([], "請輸入 1、2 或 0。")):
            self.assertIn(why, self.mode(*args, stdin="3\n", ok=not args))
            self.assertFalse(self.db.exists())
        # R2.2.3 and earlier could save auto. It reads as gpu, and the next save writes gpu back.
        other = self.w/"other"
        fresh = self.w/"fresh"
        other.mkdir()
        fresh.mkdir()
        self.mode("local", cwd=other)
        self.db.write_text(json.dumps({str(self.root): "auto", str(other): "local"}))
        shown = self.cli("mode", "show")
        self.assertIn("目前模式：gpu", shown)
        self.assertNotIn("尚未設定", shown)
        self.assertIn("tp mode = gpu。", self.event()["additionalContext"])
        self.assertEqual(self.event("make")["permissionDecision"], "deny")
        self.assertEqual(self.event("tp sync"), {})
        out = sp.check_output(["/usr/bin/python3", "-IB", self.runner, "check", "sync"],
                              env=self.env, cwd=self.sub, text=True)
        self.assertEqual(out.strip(), str(self.root))
        self.mode("local", cwd=fresh)
        self.assertEqual(json.loads(self.db.read_text()),
                         {str(self.root): "gpu", str(other): "local", str(fresh): "local"})
        self.assertFalse(self.trace.exists())

    def test_home_is_not_a_project(self):
        ctx = self.event(cwd=self.home)["additionalContext"]
        self.assertIn("tp mode = gpu（預設）", ctx)
        self.assertIn("家目錄", ctx)
        self.assertNotIn("家目錄", self.event()["additionalContext"])
        for cmd in ("cd ../my\\ projects/project", "mkdir new-project", "git clone https://example.org/r.git",
                    "rm -rf old-project", "ls -la"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd, cwd=self.home), {})
        for cmd in ("chmod -R 700 .", "mv .config .config-old", "rm -rf .local", "python3 a.py"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd, cwd=self.home)["permissionDecision"], "deny")
        self.assertIn("專案目錄", self.mode("local", cwd=self.home, ok=False))
        self.assertFalse(self.db.exists())

    def test_menu_cancel_invalid_and_eof(self):
        self.mode("local")
        original = self.db.read_bytes()
        for value in ("0\n", "\n", "", "abc\n"):
            self.assertIn("未修改", self.mode(stdin=value))
        for args in (["bad"], ["gpu", "more"], ["show", "local"]):
            self.cli("mode", *args, ok=False)
        self.assertEqual(original, self.db.read_bytes())

    def test_git_subdir_symlink_and_alias(self):
        self.mode("local", cwd=self.sub)
        alias = self.w/"alias"
        alias.symlink_to(self.sub)
        self.assertIn("local", self.cli("mode", "show", cwd=alias, TP_PROJECT="another"))
        self.assertIn("local", self.event(cwd=alias)["additionalContext"])
        self.assertEqual(set(p.name for p in self.root.iterdir()), {".git", "src"})

    def test_tp_project_marker(self):
        self.mode("local")
        (self.sub/".tp-project").write_text("different-name\n")
        inner = self.sub/"child"
        inner.mkdir()
        self.mode("gpu", cwd=inner)
        self.assertIn("gpu", self.event(cwd=self.sub)["additionalContext"])
        self.assertIn("local", self.cli("mode", "show"))
        self.assertEqual(json.loads(self.db.read_text()), {str(self.root):"local", str(self.sub):"gpu"})

    def test_users_paths_and_no_repo(self):
        other = self.w/"other/project"
        other.mkdir(parents=True)
        second = self.w/"user2"
        second.mkdir()
        self.mode("local")
        self.mode("gpu", cwd=other)
        self.assertIn("目前模式：gpu", self.cli("mode", "show", cwd=other))
        self.assertIn("使用預設的 gpu", self.cli("mode", "show", home=second))
        self.mode("local", home=second, cwd=other)
        self.assertIn("目前模式：local", self.cli("mode", "show"))
        self.assertIn("目前模式：local", self.cli("mode", "show", home=second, cwd=other))
        self.assertIn("目前模式：gpu", self.cli("mode", "show", cwd=other))
        self.mode("local", cwd=self.home, ok=False)

    def test_plain_subfolder_inherits_without_extending_transfers(self):
        top = self.w/"plain"
        leaf = top/"scripts"
        leaf.mkdir(parents=True)
        self.mode("local", cwd=top)
        self.cli("sync", cwd=leaf, ok=False)
        self.assertIn("local", self.event(cwd=leaf)["additionalContext"])
        self.assertFalse(self.trace.exists())
        self.mode("gpu", cwd=leaf)
        self.assertIn("gpu", self.cli("mode", "show", cwd=top))
        out = sp.check_output(["/usr/bin/python3", "-IB", self.runner, "check", "sync"],
                              env=self.env, cwd=leaf, text=True)
        self.assertEqual(out.strip(), str(leaf))
        (leaf/".tp-project").touch()
        shown = self.cli("mode", "show", cwd=leaf)
        self.assertIn("目前模式：gpu", shown)
        self.assertIn(f"沿用上層 {top} 的設定", shown)

    def test_atomic_concurrent_saves(self):
        dirs = [self.w/f"repo-{n}" for n in range(12)]
        for p in dirs:
            p.mkdir()
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda p: self.mode("local", cwd=p), dirs))
        self.assertEqual(json.loads(self.db.read_text()), {str(p):"local" for p in dirs})
        self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.db.parent.stat().st_mode), 0o700)
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_no_remote_in_local(self):
        self.mode("local")
        for cmd in ROLES:
            with self.subTest(cmd=cmd):
                self.assertIn("local", self.cli(cmd, "demo", cwd=self.sub, ok=False))
        self.assertFalse(self.trace.exists())
        self.assertIsNone(self.event("python3 test.py").get("permissionDecision"))
        self.assertEqual(self.event("tp sync")["permissionDecision"], "deny")
        self.assertEqual(self.event("tp mode show"), {})

    def test_offline_gpu_has_no_local_fallback(self):
        # No setting means gpu: no local fallback either.
        for args in (["run", "touch never"], ["bg", "demo", "touch never"], ["sh", "touch never"]):
            self.cli(*args, ok=False)
        self.assertEqual(len(self.trace.read_text().splitlines()), 3)
        self.assertFalse((self.root/"never").exists())
        self.assertFalse(self.db.exists())
        self.mode("gpu")
        self.cli("run","touch never",ok=False)
        self.assertEqual(len(self.trace.read_text().splitlines()), 4)
        self.assertFalse((self.root/"never").exists())

    def test_gpu_pretool_and_context(self):
        self.mode("gpu")
        ctx = self.event()["additionalContext"]
        self.assertIn("tp mode = gpu", ctx)
        self.assertIn("tp info", ctx)
        self.assertIn("tp data", ctx)
        self.assertIn("tp data --verify", ctx)                    # verify /data datasets before first use
        self.assertIn("備份", ctx)
        self.assertIn("公開資料", ctx)
        self.assertIn("tp import-script", ctx)
        # Data stays on the GPU side; uploads have no size limit but tp push still needs the user's consent.
        self.assertIn("資料集放在 GPU 端", ctx)
        self.assertIn("tp push 上傳資料前先問使用者", ctx)
        self.assertIn("沒有大小上限", ctx)
        self.assertIn("run_in_background", ctx)
        # Missing packages: requirements.txt, apt.txt and tp env, not the administrator.
        for text in ("requirements.txt", "apt.txt", "tp env", "500 MB", "tp-env.lock"):
            self.assertIn(text, ctx)
        self.assertNotIn("1 GB", ctx)
        self.assertNotIn(str(self.root), ctx)
        for cmd in ("python train.py", "make", "pytest", "gcc a.c", "bash train.sh", "./run",
                    "ls; ./run", "git status && make", "tp ps | sh", "tp run foo && make",
                    'tp run "echo $(make)"', "tp mode auto", "env python eval.py", "tp ps\npytest"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd)["permissionDecision"], "deny")
        for cmd in ("git status", "git diff", "git -C . --no-pager log", "rg test", "cat main.c", "tp info", "tp data ecg-v2", "tp mode show",
                    "tp data --verify ecg-v2 " + "ab" * 32,
                    "tp sync", 'tp run "make && ./run"', 'tp bg learn "python train.py"',
                    "tp wait learn", "tp pull outputs/metrics.json",
                    "tp import-script --extract mnist https://example.org/m.tar.gz -",
                    "tp env", "tp env --check", "tp env --yes"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        self.assertEqual(self.event("cmd", tool="Edit"), {})

    def test_default_gpu_allows_file_commands_but_no_programs(self):
        self.assertIn("tp mode = gpu（預設）", self.event()["additionalContext"])
        self.assertIn("mkdir", self.event()["additionalContext"])
        allowed = ("mkdir -p outputs/plots", "rmdir empty", "touch notes.md", "rm -rf build", "mv a.py b.py",
                   "cp -r src backup", "ln -s ../shared data", "chmod +x run.sh", "cd ..", "cd",
                   "git init", "git init -q sub", "git clone https://example.org/repo.git",
                   "git clone -b dev --depth 1 https://example.org/repo.git work",
                   "cp ~/.config/other.json .", "mkdir -p ~/.local/share/x", "rm -rf 'my tp'",
                   "mkdir -p src/{models,data}", "rm -rf ~/.cache/{pip,torch}", "mkdir -p runs/exp{1..3}",
                   "rm -rf ckpt/{01..10..3}", "touch {a..c}.txt")
        for cmd in allowed:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        programs = ("python3 a.py", "sed -i s/a/b/ main.c", "find . -name '*.pyc' -delete", "tar xf a.tar",
                    "unzip a.zip", "mkdir a && cd a", "rm -rf build; make", "cp a b | sh", "cd src && make",
                    "git clone -u ./x https://example.org/r.git", "git clone --upload-pack=./x u",
                    "git clone --template=./t u", "git clone -c core.sshCommand=./x u",
                    "git clone --config=core.fsmonitor=./x u", "git init --template ./t", "git config core.pager x")
        for cmd in programs:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd)["permissionDecision"], "deny")
        (self.home/".config").mkdir()        # as on a real account; the mode store itself is not there yet
        tp_files = ("rm -rf ~/.config", "rm ~/.local/bin/tp", "cp x ~/.local/bin/", "mv ~/.local/bin/tp-mode.py .",
                    "rm ~/.local/bin/tp-env.py", "cp x.py ~/.local/bin/tp-env.py",
                    "ln -sf ./x ~/.local/bin/tp", "chmod -R 755 ~", "rm -rf ~/.c*", "rm -rf /",
                    "rm -rf ~/.{config,cache}", "mv ~/.{cfg,con{f,fig}} x", "rm -rf ~/{.,x}local",
                    "cp --target-directory=~/.local/bin x", "mv -t ~/.local/bin x", f"touch {self.home}/.config/tp/x",
                    "rm -rf ~/.conf{i..i}g", "rm -rf ~/.loca{k..m}", "rm ~/.local/bin/t{o..q}",
                    "rm x{0..99999999999999999999999}",    # too many words to check: refused, not crashed
                    "rm -rf ~-", "cp notes.md ~", "mv a.txt ~/")      # the home folder holds the tp files
        for cmd in tp_files:
            with self.subTest(cmd=cmd):
                result = self.event(cmd)
                self.assertEqual(result["permissionDecision"], "deny")
                self.assertIn("tp 程式", result["permissionDecisionReason"])
        local_bin = self.home/".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        for name in ("tp", "tp-mode.py", "tp-env.py"):         # as installed, so that * finds them
            (local_bin/name).touch()
        for cmd in ("rm ~+/tp", "rm tp", "chmod 000 .", "rm *"):
            with self.subTest(cmd=cmd, cwd=local_bin):
                self.assertIn("包含它們的資料夾", self.event(cmd, cwd=local_bin)["permissionDecisionReason"])
        self.assertFalse(self.db.exists())

    def test_mode_change_is_manual_and_local_is_permissive(self):
        self.assertEqual(self.event("tp mode gpu")["permissionDecision"], "deny")
        self.assertEqual(self.event("make")["permissionDecision"], "deny")
        self.mode("local")
        self.assertIn("tp mode = local", self.event()["additionalContext"])
        self.assertEqual(self.event("python3 -m pytest && echo done"), {})
        self.assertEqual(self.event("make"), {})
        self.mode("gpu")
        self.assertEqual(self.event("make")["permissionDecision"], "deny")

    def test_bad_mode_config_does_not_fall_back(self):
        self.mode("local")
        for text in ("{", "[]", '{"/tmp":"other"}', '{"relative":"gpu"}', '{"/x":"Auto"}',
                     '{"/x":"gpu","/x":"local"}'):
            self.db.write_text(text)
            self.mode("gpu", ok=False)
            self.cli("sync", ok=False)
            self.assertEqual(self.db.read_text(), text)
        self.assertIn("modes.json", self.event()["additionalContext"])
        self.assertIn("不會改用預設的 gpu", self.event()["additionalContext"])
        self.assertEqual(self.event("pytest")["permissionDecision"], "deny")
        self.assertFalse(self.trace.exists())
        for cmd in ("tp sync", "python3 test.py", "tp mode gpu", "ls; make", "rm ~/.local/bin/tp"):
            self.assertIn("modes.json", self.event(cmd)["permissionDecisionReason"])
        for cmd in ("git status", "ls -la", "cat main.c", "tp mode show", "mkdir -p outputs", "mv a b"):
            self.assertEqual(self.event(cmd), {})

    def test_links_rejected(self):
        self.db.parent.mkdir(parents=True, mode=0o700)
        target = self.w/"protected"
        target.write_text("{}")
        self.db.symlink_to(target)
        self.assertIn("符號連結", self.mode("gpu", ok=False))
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
        self.assertEqual(stat.S_IMODE(Path(self.u.ENV_HELPER).stat().st_mode), 0o600)
        self.mode("gpu")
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
        self.assertFalse(Path(self.u.ENV_HELPER).exists())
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
        (self.home/".claude").rmdir()
        (self.home/".claude").symlink_to(self.w/"dotfiles", target_is_directory=True)
        (self.w/"dotfiles").mkdir()
        with self.assertRaises(self.u.Fail):
            self.install()
        self.assertEqual(list((self.w/"dotfiles").iterdir()), [])


    def test_mode_change_needs_terminal(self):
        for args in (["gpu"], ["local"], []):
            out = self.cli("mode", *args, ok=False)
            self.assertIn("終端", out)
            self.assertNotIn("請輸入選項", out)
        self.assertIn("目前模式：gpu", self.cli("mode", ok=False))
        r = sp.run(["/bin/sh", self.tp, "mode", "local"], stdin=sp.DEVNULL, env=self.env, cwd=self.root,
                   capture_output=True, text=True, timeout=7)
        self.assertEqual(r.returncode, 2)
        self.assertFalse(self.db.exists())
        self.assertIn("尚未設定", self.cli("mode", "show"))
        self.mode("local")
        self.assertIn("目前模式：local", self.cli("mode", "show"))
        # A terminal opened by Claude Code (script, expect ...) is not the user's.
        out = self.mode("gpu", ok=False, CLAUDECODE="1")
        self.assertIn("Claude Code", out)
        self.assertIn("目前模式：local", self.cli("mode", "show"))

    def test_no_fake_terminal_for_tp_in_any_mode(self):
        fake = ("script -qc 'tp sync' /dev/null", "cd src && script -q -c \"tp push data\" /dev/null",
                "TERM=xterm /usr/bin/script -qec 'tp prune --yes' /dev/null", "sudo -u me script -c 'tp sync'",
                "timeout 60 expect -c 'spawn tp sync; expect 選項; send 1\\r'", "tmux new -d 'tp sync'",
                "tmux send-keys -t main 'tp push data' Enter", "printf '1\\n' | unbuffer -p tp sync",
                "bash -c \"script -q -c 'tp sync' /dev/null\"", "screen -dm tp push data",
                "python3 -c \"import pty; pty.spawn(['tp', 'sync'])\"", "socat - EXEC:'tp sync',pty",
                "python3 - <<'EOF'\nimport pexpect\npexpect.spawn('tp sync')\nEOF",
                "ssh -tt localhost 'cd /p && tp sync'", "ssh -o RequestTTY=force localhost tp sync")
        plain = ('git commit -m "tp: fix script"', "grep -rn script tp/", "tmux ls", "screen -ls",
                 "rg -n 'pty.spawn' src", "ssh -T git@example.org", "mv tp tp-old")
        for value in ("default", "gpu", "local", "broken"):
            if value == "broken":
                self.db.write_text("{")
            elif value != "default":
                self.mode(value)
            for cmd in fake:
                with self.subTest(mode=value, cmd=cmd):
                    result = self.event(cmd)
                    self.assertEqual(result["permissionDecision"], "deny")
                    if value != "broken":
                        self.assertIn("模擬終端", result["permissionDecisionReason"])
            for cmd in plain:
                with self.subTest(mode=value, cmd=cmd):
                    result = self.event(cmd)
                    self.assertNotIn("模擬終端", result.get("permissionDecisionReason", ""))
                    if value == "local":
                        self.assertEqual(result, {})
            if value in ("default", "gpu"):
                self.assertEqual(self.event('tp run "python -c \'import pty\'"'), {})

    def test_gpu_quoting_rules(self):
        self.mode("gpu")
        self.assertIn("單引號", self.event()["additionalContext"])
        for cmd in ("tp run 'for f in a b; do echo $f; done'", "tp sh 'echo $PATH'", "grep -n 'foo$' a.py",
                    "git commit -m 'fix $x'", "grep '|' a", "rg 'a|b' src", "tp run 'line1\nline2'",
                    "tp bg learn 'python a.py > outputs/log 2>&1'", 'tp run "echo \\$HOME"',
                    "~/.local/bin/tp ps", f"{self.home}/.local/bin/tp ps", "git rebase -i HEAD~2"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        for cmd, why in (('tp run "echo $HOME"', "單引號"), ("echo `id`", "單引號"), ("ls $HOME", "單引號"),
                         ("tp ps | sh", "只能連接唯讀指令"), ("tp run 'x' 2>&1", "不加轉向"), ("(tp ps)", "( ) 串接"),
                         ("tp ps\npytest", "換行"), ("tp run \\\n x", "換行"), ("tp run 'open", "引號"),
                         ("./tp run x", "tp run"), ("FOO=1 tp ps", "tp run"),
                         ("git rebase -x make HEAD~1", "tp run"), ("git rebase --exec=make HEAD~1", "tp run"),
                         ("git -c core.pager=sh log", "tp run"), ("git fetch --upload-pack=x origin", "tp run")):
            with self.subTest(cmd=cmd):
                result = self.event(cmd)
                self.assertEqual(result["permissionDecision"], "deny")
                self.assertIn(why, result["permissionDecisionReason"])

    def test_gpu_reads_pipes_and_redirects(self):
        """Read-only commands, | between them, and 2>&1 or 2>/dev/null pass in gpu mode.

        Options that write a file or start a program do not, nor tp in a pipe or with a redirect.
        """
        self.mode("gpu")
        ctx = self.event()["additionalContext"]
        for text in ("| 連接唯讀指令", "tp log、tp ps", "2>&1、2>/dev/null"):
            self.assertIn(text, ctx)
        allowed = (
            "sha256sum tp-env.lock", "sha1sum a", "sha512sum a", "md5sum a b", "b2sum a", "cksum a", "cmp a b",
            "diff -u a b", "diff -ru old new", "diff -Lold -Lnew a b", "realpath ../x", "readlink -f x",
            "basename a/b.py", "dirname a/b.py", "date -Iseconds", "id", "whoami", "uname -a", "hostname",
            "nproc", "free -h", "uptime", "ps aux", "pgrep -af python", "pgrep -f train | head",
            "pgrep --signal KILL -f x", "cut -d, -f1 a.csv", "tr a-z A-Z", "nl a.py", "tac log",
            "jq .version package.json", "find . -name '*.py' -newer x", "sort -k2,2n -t, a.csv", "sort -to a",
            "uniq -c a", "uniq -f 2 a", "sed -n '10,20p' a.py", "sed -n 5p a.py", "sed -n '$p' a.py",
            "sed -n '1,3p;10,$p' a b", "file a.bin", "rg --pretty x", "rg --no-pre x",
            "grep -rn x src 2>/dev/null", "ls 2> /dev/null", "rm -rf build 2>/dev/null", "git status 2>&1",
            "cat a.py | grep -n def | head -20", "grep x a|wc -l", "find . -name '*.py' | sort | uniq -c",
            "sha256sum a | cut -c1-16", "ps aux | grep python", "jq -r .x a.json | sort -u",
            "ls 2>/dev/null | head", "grep x a 2>&1 | head", "grep '2>&1' a", "grep -n 'a|b' x | head",
            "git log --oneline | head -20", "git -C . --no-pager diff | head", "git show HEAD:a.py | sed -n '1,5p'",
            "git ls-files | wc -l", "git blame a.py | head", "git rev-parse HEAD | cut -c1-7",
            "tp log learn 200 | grep -i error", "tp ps | head -5", "tp ps|grep GPU",
            "tp run 'python a.py 2>&1 | tail -20'")
        for cmd in allowed:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        # pgrep goes by the name it was started under: with pkill's --signal it still only prints.
        sleeper = sp.Popen(["sleep", "300.25"])
        try:
            r = sp.run(["pgrep", "--signal", "KILL", "-f", "^sleep 300.25$"], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout.split()), (0, [str(sleeper.pid)]))
            with self.assertRaises(sp.TimeoutExpired):
                sleeper.wait(timeout=0.5)               # still running
        except FileNotFoundError:
            pass                                        # no pgrep on this server
        finally:
            sleeper.kill()
            sleeper.wait()
        option, pipe, tp, operator = "會寫入檔案或執行其他程式", "只能連接唯讀指令", "tp 指令不加轉向", "轉向只接受"
        denied = (
            ("sort -o out a", option), ("sort -ro out a", option), ("sort -oout a", option),
            ("sort --out=x a", option), ("sort --output x a", option), ("sort --compress-prog=sh a", option),
            ("sort --co=sh a", option), ("sort -T /tmp a", option), ("diff -l a b", option), ("diff -rl a b", option),
            ("diff --pag a b", option), ("diff --paginate a b", option), ("file -C -m magic", option),
            ("file --comp -m magic", option), ("find . -delete", option), ("find . -name x -exec rm {} +", option),
            ("find . -execdir sh \\;", option), ("find . -ok rm {} \\;", option), ("find . -okdir rm {} \\;", option),
            ("find . -fprint x", option), ("find . -fprint0 x", option), ("find . -fprintf x %p", option),
            ("find . -fls x", option), ("sed -i s/a/b/ a.py", option), ("sed -n 1p -i a.py", option),
            ("sed -i -n 1p a.py", option), ("sed -n '1e sh' a", option), ("sed -n '1w out' a", option),
            ("sed -n -e 1p a", option), ("sed 's/a/b/' a", option), ("sed -n 1p -- a", option),
            ("uniq a b", option), ("uniq -c a b", option), ("uniq -f2 a b", option), ("uniq - out", option),
            ("uniq -- -a -b", option), ("uniq *.txt", option), ("uniq -c log{1,2}", option), ("uniq a?", option),
            ("rg --pre=cat x", option), ("rg --pre cat x", option),
            ("rg --pre-glob '*' x", option), ("rg --hostname-bin=sh x", option),
            ("cat a | sort -o x", option), ("cat a | sed -i 1d", option), ("cat a | find . -delete", option),
            ("tp ps | sh", pipe), ("cat a | python3 x.py", pipe), ("cat a | bash", pipe), ("cat a | xargs rm", pipe),
            ("ls | tee out", pipe), ("git push | cat", pipe), ("git branch | cat", pipe), ("git commit | cat", pipe),
            ("mkdir x | cat", pipe), ("cd src | ls", pipe), ("cat a | rm b", pipe),
            ("python a.py | head", "專案程式"), ("echo x | cat", "專案程式"), ("./run | grep x", "專案程式"),
            ("pkill -f train", "專案程式"), ("pidwait train", "專案程式"), ("pgrep x | pkill -f x", pipe),
            ("tp run 'x' | tail", tp), ("tp sh 'ls' | head", tp), ("tp bg a 'x' | cat", tp),
            ("tp wait learn | tail", tp), ("tp sync | tail", tp), ("cat x | tp run 'python -'", tp),
            ("tp ps | tp ps", tp), ("tp run 'x' 2>&1", tp), ("tp run 'x' 2>/dev/null", tp),
            ("tp log x 2>&1 | grep e", tp), ("tp ps 2>/dev/null", tp),
            ("ls 2>/dev/null.txt", operator), ("ls 2>&3", operator), ("ls 2>&10", operator),
            ("ls 2>&1x", operator), ("ls >/dev/null", operator), ("ls 1>/dev/null", operator),
            ("ls &>/dev/null", operator), ("ls > out", operator), ("ls 2> out", operator), ("ls 2>>/dev/null", operator),
            ("a2>&1", operator), ("ls \\ 2>&1", operator), ("cat <(ls)", operator), ("ls || true", operator),
            ("ls |& head", operator), ("ls & head", operator), ("ls |", operator), ("| ls", operator),
            ("ls | | wc", operator), ("2>&1", operator))
        for cmd, why in denied:
            with self.subTest(cmd=cmd):
                result = self.event(cmd)
                self.assertEqual(result["permissionDecision"], "deny")
                self.assertIn(why, result["permissionDecisionReason"])
        # Read-only commands may read the mode store, also through a pipe; nothing else may touch it.
        for cmd in ("cat ~/.config/tp/modes.json | jq .", "ls -la ~/.config/tp 2>/dev/null",
                    "grep -c gpu ~/.config/tp/modes.json | head", "find ~/.config/tp -type f"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        for value in ("gpu", "local"):
            self.mode(value)
            for cmd in ("cat a | python3 ~/.local/bin/tp-env.py env", "sort -o ~/.config/tp/modes.json x",
                        "find ~/.config/tp -delete", "uniq x ~/.config/tp/modes.json",
                        "cat x | sed -i s/gpu/local/ ~/.config/tp/modes.json"):
                with self.subTest(mode=value, cmd=cmd):
                    self.assertIn("tp mode", self.event(cmd)["permissionDecisionReason"])
            with self.subTest(mode=value):
                self.assertIn("tp 程式", self.event("cat x | rm ~/.local/bin/tp")["permissionDecisionReason"])
        # local: tp stays off in a pipe too; everything else runs here as before.
        for cmd in ("tp ps | head", "tp log learn | tail", "cat x | tp sync"):
            with self.subTest(mode="local", cmd=cmd):
                self.assertIn("禁止連線", self.event(cmd)["permissionDecisionReason"])
        for cmd in ("python3 a.py | head", "sort -o out a", "cat a | sed -i 1d", "make 2>&1 | tail"):
            with self.subTest(mode="local", cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        # Broken mode store: only what both local and gpu allow.
        self.db.write_text("{")
        for cmd in ("cat a.py | grep -n def | head", "git log --oneline | head", "sha256sum a", "ls 2>/dev/null"):
            with self.subTest(mode="broken", cmd=cmd):
                self.assertEqual(self.event(cmd), {})
        for cmd in ("tp ps | head", "sort -o out a", "cat a | python3 x.py", "tp run 'x' 2>&1", "make 2>&1 | tail"):
            with self.subTest(mode="broken", cmd=cmd):
                self.assertIn("modes.json", self.event(cmd)["permissionDecisionReason"])

    def test_mode_change_text_is_manual_in_every_mode(self):
        commands = ("cd . && tp mode auto", "sh -c 'tp mode gpu'", "script -qc \"tp mode local\" /dev/null",
                    "python3 ~/.local/bin/tp-mode.py mode auto", "x=1; tp 'mode' 'auto'", "tp mode")
        for value in ("default", "local", "gpu"):
            if value != "default":
                self.mode(value)
            for cmd in commands:
                with self.subTest(mode=value, cmd=cmd):
                    result = self.event(cmd)
                    self.assertEqual(result["permissionDecision"], "deny")
                    self.assertIn("tp mode", result["permissionDecisionReason"])
            self.assertEqual(self.event("tp mode show"), {})
            self.assertIn("Grep", self.event('rg "tp mode auto" docs')["permissionDecisionReason"])
        self.assertEqual(json.loads(self.db.read_text()), {str(self.root): "gpu"})

    def test_nested_projects_follow_saved_parent(self):
        nested = self.root/"tools"
        nested.mkdir()
        (nested/".tp-project").touch()
        repo = self.root/"vendor"
        sp.run(["git", "init", "-q", repo], check=True)
        self.mode("local")
        for path in (nested, repo):
            with self.subTest(path=path):
                self.assertIn("tp mode = local（沿用上層資料夾的設定）", self.event(cwd=path)["additionalContext"])
                self.assertEqual(self.event("tp sync", cwd=path)["permissionDecision"], "deny")
                out = self.cli("sync", cwd=path, ok=False)
                self.assertIn(f"沿用 {self.root} 的設定", out)
                shown = self.cli("mode", "show", cwd=path)
                self.assertIn(f"專案路徑：{path}", shown)
                self.assertIn(f"沿用上層 {self.root} 的設定", shown)
        self.assertFalse(self.trace.exists())
        self.mode("gpu", cwd=nested)
        self.assertNotIn("沿用", self.cli("mode", "show", cwd=nested))
        self.assertEqual(json.loads(self.db.read_text()), {str(self.root): "local", str(nested): "gpu"})
        self.assertIn("tp mode = gpu。", self.event(cwd=nested)["additionalContext"])
        self.assertIn("local", self.cli("mode", "show", cwd=repo))
        fresh = self.w/"fresh"
        fresh.mkdir()
        self.assertIn("尚未設定", self.cli("mode", "show", cwd=fresh))

    def test_file_tools_and_shell_cannot_rewrite_mode_store(self):
        self.mode("local")
        (self.w/"link").symlink_to(self.home/".config/tp", target_is_directory=True)
        bin_dir = self.home/".local/bin"
        guarded = (("Edit", {"file_path": str(self.db)}), ("Write", {"file_path": ".config/tp/modes.json"}),
                   ("MultiEdit", {"file_path": "~/.config/tp/new.json"}), ("Write", {"file_path": str(self.db.parent)}),
                   ("Edit", {"file_path": str(self.w/"link/modes.json")}), ("Write", {"file_path": "relative"}),
                   ("NotebookEdit", {"notebook_path": str(bin_dir/"tp-mode.py")}),
                   ("Edit", {"file_path": str(bin_dir/"tp")}), ("Write", {"file_path": str(bin_dir/"tp-env.py")}))
        allowed = (("Edit", {"file_path": str(self.root/"main.py")}), ("Write", {"file_path": str(self.home/".config/x")}),
                   ("Edit", {}), ("Read", {"file_path": str(self.db)}), ("Edit", {"file_path": str(bin_dir/"tpx")}))
        for broken in (False, True):
            if broken:
                self.db.write_text("{")
            for tool, data in guarded:
                with self.subTest(tool=tool, data=data, broken=broken):
                    cwd = self.home if data.get("file_path") in (".config/tp/modes.json", "relative") else None
                    if data.get("file_path") == "relative":
                        cwd = self.home/".config/tp"
                    result = self.event(tool=tool, tool_input=data, cwd=cwd)
                    self.assertEqual(result["permissionDecision"], "deny")
                    self.assertIn("tp mode", result["permissionDecisionReason"])
            for tool, data in allowed:
                with self.subTest(tool=tool, data=data, broken=broken):
                    self.assertEqual(self.event(tool=tool, tool_input=data), {})
        for value in ("local", "gpu"):
            self.db.write_text(json.dumps({str(self.root): value}))
            for cmd in ("rm ~/.config/tp/modes.json", "echo {} > ~/.config/tp/modes.json", "mv ~/.config/tp x",
                        "sed -i s/local/gpu/ ~/.config/tp/modes.json", "chmod 777 ~/.config/tp",
                        "python3 ~/.local/bin/tp-mode.py check sync", "rm ~/.local/bin/tp", "mv ~/.config ~/.cfg",
                        "cp ./tp ~/.local/bin/tp", "ln -sf ~/x ~/.local/bin/tp-mode.py", "rm -rf ~/.local/bin",
                        "python3 ~/.local/bin/tp-env.py env . /w /w tp-gpu ssh",
                        "sed -i s/500/5000/ ~/.local/bin/tp-env.py"):
                with self.subTest(mode=value, cmd=cmd):
                    self.assertEqual(self.event(cmd)["permissionDecision"], "deny")
            self.assertEqual(self.event("rm -rf .config/tp", cwd=self.home)["permissionDecision"], "deny")
            for cmd in ("cat ~/.config/tp/modes.json", "ls -la ~/.config/tp", "grep -rn '.config/tp' src",
                        "mkdir -p ~/.config/other", "rm -rf build"):
                with self.subTest(mode=value, cmd=cmd):
                    self.assertEqual(self.event(cmd), {})

    def test_mode_store_errors_are_specific(self):
        self.mode("local")
        good = self.db.read_text()
        cases = (("{", "第 1 行"), ('{\n"a":', "第 2 行"), ("[]", "內容不符"), ('{"/x":"gpu","/x":"local"}', "重複"),
                 (b"\xff\xfe", "UTF-8"), ('{"/x":"fast"}', "內容不符"))
        for text, why in cases:
            with self.subTest(text=text):
                (self.db.write_bytes if isinstance(text, bytes) else self.db.write_text)(text)
                for out in (self.cli("mode", "show", ok=False), self.cli("sync", ok=False)):
                    self.assertIn(why, out)
                    self.assertIn("modes.json", out)
                self.assertIn(why, self.event()["additionalContext"])
                self.assertIn(why, self.event("make")["permissionDecisionReason"])
        self.db.write_text(good)
        os.chmod(self.db, 0o666)
        self.assertIn("chmod 600", self.cli("sync", ok=False))
        os.chmod(self.db, 0o600)
        os.chmod(self.db.parent, 0o777)
        self.assertIn("chmod 700", self.cli("sync", ok=False))
        os.chmod(self.db.parent, 0o700)
        os.link(self.db, self.w/"hard")
        self.assertIn("硬連結", self.cli("sync", ok=False))
        (self.w/"hard").unlink()
        self.db.unlink()
        self.db.mkdir()
        self.assertIn("不是一般檔案", self.cli("sync", ok=False))
        self.assertIn("不是一般檔案", self.event()["additionalContext"])
        self.db.rmdir()
        self.assertIn("使用預設的 gpu", self.cli("mode", "show"))
        self.assertFalse(self.trace.exists())

    def test_upgrade_adds_file_tool_hook_and_keeps_user_hooks(self):
        entry = {"type": "command", "command": self.u.HOOK_COMMAND}
        mine = {"type": "command", "command": "echo mine"}
        r221 = {"hooks": {"SessionStart": [{"hooks": [mine]}, {"hooks": [entry]}],
                          "PreToolUse": [{"matcher": "Bash", "hooks": [entry, entry]},
                                         {"matcher": "Edit", "hooks": [mine]}]}}
        self.settings.parent.mkdir()
        self.settings.write_text(json.dumps(r221))
        self.install()
        hooks = json.loads(self.settings.read_text())["hooks"]
        self.assertEqual(hooks["SessionStart"], r221["hooks"]["SessionStart"])
        self.assertEqual(hooks["PreToolUse"], [{"matcher": "Bash", "hooks": [entry]},
                                               {"matcher": "Edit", "hooks": [mine]},
                                               {"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [entry]}])
        before = self.settings.read_bytes()
        self.install()
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertEqual(self.event(tool="Write", tool_input={"file_path": str(self.db)}, via_settings=True)
                         ["permissionDecision"], "deny")
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.u.remove_main(True), 0)
        self.assertEqual(json.loads(self.settings.read_text()),
                         {"hooks": {"SessionStart": [{"hooks": [mine]}], "PreToolUse": [{"matcher": "Edit", "hooks": [mine]}]}})
        changed = {"hooks": {"PreToolUse": [{"matcher": "Bash|Edit", "hooks": [entry]}]}}
        self.settings.write_text(json.dumps(changed))
        with self.assertRaises(self.u.Fail):
            self.install()
        self.assertEqual(json.loads(self.settings.read_text()), changed)

    def test_linked_settings_installs_tp_and_prints_hooks(self):
        self.settings.parent.mkdir()
        real = self.w/"dotfiles-settings.json"
        real.write_text('{"theme":"dark"}\n')
        self.settings.symlink_to(real)
        out = io.StringIO()
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(out):
            plan = self.u.settings_plan()
            self.u.install_tp()
            self.u.ensure_claude_md()
            self.u.install_hooks(plan)
        self.assertIsNone(plan)
        self.assertEqual(real.read_text(), '{"theme":"dark"}\n')
        self.assertTrue(self.settings.is_symlink())
        self.assertTrue((self.home/".local/bin/tp").exists())
        self.assertIn("tp mode", (self.home/".claude/CLAUDE.md").read_text())
        text = out.getvalue()
        self.assertIn("符號連結", text)
        snippet = json.loads(text[text.index("{"):text.rindex("}") + 1])
        self.assertEqual([g.get("matcher") for g in snippet["hooks"]["PreToolUse"]],
                         ["Bash", "Edit|Write|MultiEdit|NotebookEdit"])
        self.assertEqual(snippet["hooks"]["SessionStart"][0]["hooks"][0]["command"], self.u.HOOK_COMMAND)
        # The user merged the hooks by hand; removal must keep the helper they still point to.
        real.write_text(json.dumps({"theme": "dark", **snippet}))
        out = io.StringIO()
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(out):
            self.u.remove_main(True)
        self.assertIn("tp-mode.py", out.getvalue())
        self.assertTrue(Path(self.u.MODE_HELPER).exists())
        self.assertEqual(json.loads(real.read_text())["hooks"], snippet["hooks"])

    def test_linked_claude_md_has_specific_message(self):
        (self.home/".claude").mkdir()
        target = self.w/"dotfiles-claude.md"
        target.write_text("# mine\n")
        (self.home/".claude/CLAUDE.md").symlink_to(target)
        with patch.dict(os.environ, self.env), self.assertRaises(self.u.Fail) as caught:
            self.u.check_old_ssh_files()
        self.assertIn("CLAUDE.md 是符號連結", str(caught.exception))
        self.assertEqual(target.read_text(), "# mine\n")

if __name__ == "__main__":
    unittest.main(verbosity=2)
