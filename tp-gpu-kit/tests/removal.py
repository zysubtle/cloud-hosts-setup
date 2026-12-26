#!/usr/bin/env python3
"""跳板機移除同事：撤銷授權、關掉入口、中斷已有的連線、清理設定，各自確認；失敗、中斷和重新開機以後接著做。

Simulated: systemd, the logins (ps, ss, journal, kill) and the reboot are a table in this file, no root and no real service.
setup-relay.sh, the key file, the saved state and sshd -t/-T are real. The same scenarios with a real systemd, OpenSSH and
reboot are in removal_vm.py (virtual machines) and removal_onsite.py (on site)."""
import contextlib
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import random
import re
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("direct", Path(__file__).with_name("direct.py"))
direct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(direct)
done, key, tree, CLAUDE, JUMP = direct.done, direct.key, direct.tree, direct.CLAUDE, direct.JUMP
A, B = 24222, 24223
STEPS = ("新連線的授權", "個人入口", "已有的連線", "使用者設定")


class Killed(BaseException):
    """程式在這裡被終止（不是 Exception，也不是 KeyboardInterrupt：不能有任何一段程式接住它繼續做）。"""


class Host(direct.Machine):
    """跳板機，加上每位同事的入口（socket 和 service）、登入 tp-relay 的連線，和各種停不下來的情形。"""

    def __init__(self, test):
        super().__init__(test, "jump", "claude-side.py")
        self.faults, self.logins, self.journal_lines, self.left, self.ran, self.stop_at = {}, [], [], set(), [], None
        closed = self.m.entry_closed
        self.m.entry_closed = lambda port: closed(port) and not self.faults.get("port")     # port：別的程式還在這個埠等連線

    def login(self, name, key_, entry, pid, port, channel=True, logged=True, new=False, age=0):
        """name 用 key_ 登入 tp-relay。channel：正在經過他的入口（ssh -W，入口關了就結束）；不然是 ssh -N -L，入口關了也還連著。
        new：還沒有登入完，只有上一層（root）的程式；logged=False 時金鑰也還沒有被接受。age：幾秒以前連上來的。"""
        self.logins.append(dict(name=name, pid=str(pid - new), parent=str(pid - 1), peer=f"{CLAUDE}:{port}", entry=entry,
                                channel=channel and not new, age=age))
        if logged:
            self.journal_lines.append(dict(_PID=str(pid - 1), MESSAGE=f"Accepted publickey for {direct.USER} from {CLAUDE} port {port} "
                                           f"ssh2: ED25519 {self.m.fingerprint(key_)}"))

    def run(self, cmd, check=True, capture=False, show=True, **kw):
        self.ran.append(" ".join(str(x) for x in cmd))
        if self.stop_at is not None and len(self.ran) > self.stop_at:
            raise Killed
        if "setup-relay.sh" in self.ran[-1] and " remove " in self.ran[-1] and (how := self.faults.get("revoke")):
            if how in ("late", "partly"):               # 真的刪掉了，只是說失敗；或只刪掉其中一把
                assert not super().run(cmd, check=False, capture=True, show=False).returncode
            if how == "partly":
                keys = self.path("/etc/ssh/tp-relay/authorized_keys")
                keys.write_text(f'{keys.read_text()}from="{CLAUDE}" {key()} tp:{cmd[-1]}\n')
            return done(cmd, *((1, "", "mv: cannot move: Operation not permitted") if how in ("error", "late") else (0,)))
        limit, how = kw.pop("timeout", None), self.faults.get(tuple(self.ran[-1].split()[:2]))
        if limit and how in ("timeout", "late"):        # 逾時；late：其實已經生效了，只是指令沒有在時間內結束
            if how == "late":
                super().run(cmd, check=False, capture=capture, show=show, **kw)
            raise self.m.Fail(f"指令超過 {limit} 秒沒有結束：{self.ran[-1]}")
        return super().run(cmd, check=check, capture=capture, show=show, **kw)

    def off(self, unit):
        """單元停掉以後：入口的 service 停了，經過它的連線就斷了，那條 ssh -W 的登入跟著結束。"""
        self.active.discard(unit)
        if unit.endswith(".service"):
            port = int(unit.split("@")[1].split(".")[0])
            self.logins = [x for x in self.logins if not (x["entry"] == port and x["channel"])]

    def show(self, cmd, how):
        """systemctl show。how：回答裡少了哪幾項，或 error（指令失敗）、empty（什麼都沒有回答）。"""
        if how in ("error", "empty"):
            return done(cmd, *((1, "", "Failed to connect to bus") if how == "error" else (0, "")))
        said = dict(x.split("=", 1) for x in super().answer("systemctl", cmd).stdout.splitlines())
        if cmd[-1] in self.left:                # 停不下來的：單元記成 failed、MainPID 是 0，程式還在它的 cgroup 裡
            said.update(ActiveState="failed", TasksCurrent="3", ControlGroup=f"/system.slice/{cmd[-1]}")
        return done(cmd, 0, "".join(f"{k}={v}\n" for k, v in said.items() if k not in (how or ())))

    def answer(self, name, cmd):
        if name == "systemctl" and "tp-tunnel@" in cmd[-1] and (how := self.faults.get((cmd[1], "tunnel"))):
            if cmd[1] == "show":
                return self.show(cmd, how)
            return done(cmd, *((1, "", "Failed to stop: Operation refused.") if how == "refuse" else (0,)))
        if name == "systemctl" and "tp-entry@" in cmd[-1] and cmd[1] in ("show", "stop", "disable", "is-active"):
            verb, units = cmd[1], [x for x in cmd[2:] if x.startswith("tp-entry@")]
            if verb == "show":
                return self.show(cmd, self.faults.get(("show", cmd[-1].rsplit(".", 1)[1])) if str(A) in cmd[-1] else None)
            if verb == "is-active":
                return super().answer(name, cmd)
            rc = 0
            for u in units:
                how = self.faults.get((verb if "--now" not in cmd else "stop", u.rsplit(".", 1)[1])) if str(A) in u else None
                if how == "refuse":
                    rc = 1
                    continue
                if how == "silent":
                    continue
                if verb == "disable":
                    self.wants(u).unlink(missing_ok=True)
                if verb == "stop" or "--now" in cmd:
                    if how == "stuck":          # systemd 等到逾時：單元記成 failed，程式和它的連線都還在
                        self.active.discard(u)
                        self.left.add(u)
                        continue
                    self.off(u)
                    if u.endswith(".socket") and not self.faults.get(("stop", "service")):      # Requires=：service 跟著停
                        self.off(u.replace(".socket", ".service"))
            return done(cmd, rc, "", "Failed to stop: Operation refused." if rc else "")
        if name == "ps":
            if self.faults.get("ps"):
                return done(cmd, 1, "", "error: cannot read /proc")
            me, rows = os.getuid(), [f"{x['parent']} 880 0 {x['age']} sshd: {direct.USER} [priv]" for x in self.logins]
            rows += [f"{x['pid']} {x['parent']} {me} {x['age']} sshd: {direct.USER}" for x in self.logins if x["pid"] != x["parent"]]
            return done(cmd, 0, f"  880 1 0 99 sshd: /usr/sbin/sshd -D [listener] 0 of 10-100 startups\n  900 1 {me} 99 /usr/lib/systemd/systemd --user\n"
                                f"  901 900 {me} 99 (sd-pam)\n  890 880 0 9 sshd: someone [priv]\n" + "\n".join(rows) + "\n")
        if name == "ss":
            if self.faults.get("ss"):
                return done(cmd, 1)
            rows = [f'0 0 {JUMP}:22 {x["peer"]} users:(("sshd",pid={x["pid"]},fd=4),("sshd",pid={x["parent"]},fd=4))' for x in self.logins]
            for i, x in enumerate(self.logins):
                if x["channel"]:
                    rows += [f'0 0 127.0.0.1:{40000 + i} 127.0.0.1:{x["entry"]} users:(("sshd",pid={x["pid"]},fd=7))',
                             f'0 0 127.0.0.1:{x["entry"]} 127.0.0.1:{40000 + i} users:(("systemd-socket-",pid=77,fd=9))']
            return done(cmd, 0, "\n".join(rows) + "\n")
        if name == "journalctl" and "_UID=0" in cmd:
            asked = {x[5:] for x in cmd if x.startswith("_PID=")}
            return done(cmd, 0, "".join(json.dumps(x) + "\n" for x in self.journal_lines if not asked or x["_PID"] in asked))
        if name == "kill":
            if not (self.faults.get("kill") == "TERM" and cmd[1] == "-TERM" or self.faults.get("kill") == "all"):
                self.logins = [x for x in self.logins if x["pid"] != cmd[2]]
            return done(cmd)
        assert name not in ("pkill", "killall"), cmd
        return super().answer(name, cmd)

    def reboot(self):
        """重新開機：登入都沒了；*.wants/ 有連結的 socket 又開起來。"""
        self.logins, self.left, self.stop_at = [], set(), None
        self.active = {"ssh.service"} | {p.name for p in self.path("/etc/systemd/system/sockets.target.wants").glob("tp-entry@*.socket")}

    def keys(self):
        return re.findall(r"(?m) tp:(\S+)$", self.path("/etc/ssh/tp-relay/authorized_keys").read_text())


class Removal(unittest.TestCase):
    setUpClass = classmethod(direct.support.Audit.setUpClass.__func__)
    state = direct.Direct.state

    def setUp(self):
        for patcher in (patch.dict(os.environ), patch("time.sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.new()

    def clock(self):
        """每看一次時鐘就過 2 秒：不用真的等。"""
        return patch("time.monotonic", side_effect=iter(range(0, 100000, 2)).__next__)

    def new(self, switch=False, path="direct"):
        """只用直連的跳板機，one（要移除的）和 two 都開通了、都連著：各有一條經過入口的連線，one 另外有一條 ssh -N -L。
        path=None：兩位都經 Switch 的通道（tp-tunnel@），沒有 tp-entry@。"""
        tmp = direct.support.tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(tmp.name).resolve()
        os.environ["HOME"] = str(self.w)
        self.d = dict(users=key(), admin=key(), hostkey=key(), first=2222, last=2299, jump=JUMP, port=22, **{"from": direct.EGRESS})
        j = self.jump = Host(self)
        c, st = j.m, self.state("one", "two", path=path, switch=switch)
        for n, u in st["users"].items():
            u["key"] = c.ssh_key(u["key"])
            j.path(f"/etc/tp-tunnel/keys/{n}").write_text("tunnel key\n")
            if path:
                j.active.add(f"tp-entry@{u['entry']}.service")
        out, why = j.call(lambda: (c.relay_setup(CLAUDE, ["127.0.0.1:24222-24299"]),
                                   *(c.relay_register(n, u["key"], f"127.0.0.1:{u['entry']}") for n, u in st["users"].items())))
        self.assertIsNone(why, out)
        c.save_state(st)
        one, two = st["users"]["one"], st["users"]["two"]
        j.login("one", one["key"], A, 3001, 50001)
        j.login("one", one["key"], A, 3003, 50003, channel=False)
        j.login("two", two["key"], B, 3005, 50005)
        j.login("two", two["key"], B, 3007, 50007, channel=False)
        self.assertEqual(sorted(j.keys()), ["one", "two"])
        self.two, j.ran[:], j.cmds[:] = self.of_two() if path else None, [], []
        return j, c

    def of_two(self):
        """two 的一切：記錄、金鑰、入口、設定檔和正在用的連線。"""
        j = self.jump
        lines = j.path("/etc/ssh/tp-relay/authorized_keys").read_text().splitlines()
        return (j.m.load_state()["users"].get("two"), [x for x in lines if x.endswith(" tp:two")], j.wants(f"tp-entry@{B}.socket").is_symlink(),
                {x for x in j.active if str(B) in x}, j.path(f"/etc/tp-entry/{B}.env").read_text(), j.path("/etc/tp-tunnel/keys/two").read_text(),
                [x for x in j.logins if x["name"] == "two"])

    def remove(self, name="one", *more):
        """選單的「移除同事」，記錄從磁碟重新讀：和再執行一次腳本一樣。"""
        c = self.jump.m
        return self.jump.call(lambda: c.jp_remove(c.load_state()), name, *(more or ("y",)))

    def keyfile(self, change=lambda text: text):
        """手動改 tp-relay 的金鑰清單。"""
        f = self.jump.path("/etc/ssh/tp-relay/authorized_keys")
        if change(f.read_text()) != f.read_text():
            f.write_text(change(f.read_text()))
        return f

    def look(self, *answers):
        """「檢查設定」裡找以前留下的入口和登入的那一段。"""
        c = self.jump.m
        return self.jump.call(lambda: c.leftovers(c.load_state()), *answers)

    def register(self, name, key_, *answers):
        """選單的「登記同事」。"""
        c = self.jump.m
        with patch.object(c, "show_apply"):
            return self.jump.call(lambda: c.jp_register(c.load_state()), c.code_encode("USER", dict(name=name, key=key_)), *answers)

    def grant(self, name, port, *answers, wait="ok"):
        """選單的「開通同事」，容器通得到。"""
        c = self.jump.m
        data = dict(name=name, key=c.load_state()["users"][name]["key"], tunnel=key(), server=direct.VPN, port=port, hostkey=key(), user="dev")
        with patch.object(c, "tunnel_pub", return_value=data["tunnel"]), patch.object(c, "tunnel_probe", return_value="ok"), \
                patch.object(c, "tunnel_wait", return_value=wait), patch.object(c, "show_access"), \
                patch.object(c, "entry_free", lambda p: f"tp-entry@{p}.socket" not in self.jump.active):
            return self.jump.call(lambda: c.jp_grant(c.load_state()), c.code_encode("GRANT", data), *answers)

    def results(self, out):
        """四項結果：True 是確認做到了，False 是沒有，None 是還沒有做。"""
        said = [re.search(rf"(?m)^([✓！·]) ?{x}", out) for x in STEPS]
        self.assertTrue(all(said), f"沒有分開說明四項結果：\n{out}")
        return [{"✓": True, "！": False, "·": None}[m[1]] for m in said]

    def two_is_untouched(self, reboot=False):
        j, now = self.jump, self.of_two()
        if reboot:                                                                      # 重新開機以後入口自己回來，連線當然斷了
            self.assertEqual(now[:3] + now[4:6], self.two[:3] + self.two[4:6])
            self.assertIn(f"tp-entry@{B}.socket", j.active)
        else:
            self.assertEqual(now, self.two)
        for x in j.ran:
            self.assertNotRegex(x, r"^\S*(pkill|killall)|restart|reload|tp-direct|ssh\.service")
            if str(B) in x or x.startswith("kill") and x.split()[-1] in ("3005", "3007"):
                self.assertRegex(x, r"^systemctl (show|is-active|list-units)", "動到 two 了")

    def is_gone(self, out, why):
        """one 完全移除了，四項都確認，two 沒有受影響。"""
        j = self.jump
        self.assertIsNone(why, out)
        self.assertEqual(self.results(out), [True] * 4)
        self.assertIn("已完全移除 one", out)
        self.assertNotIn("one", j.m.load_state()["users"])
        self.assertEqual(j.keys(), ["two"])
        self.assertEqual([x for x in j.active if str(A) in x] + [x for x in j.logins if x["name"] == "one"], [])
        self.assertFalse(j.left, "說已完全移除，程式其實還在")
        self.assertFalse(j.wants(f"tp-entry@{A}.socket").is_symlink())
        self.assertEqual([p for p in tree(j.root/"etc") if str(A) in p or p.endswith("/one")], [])

    def is_pending(self, out, why, *want):
        """沒有完全移除：不說成功，記錄、入口的設定和入口埠都留著。"""
        j = self.jump
        self.assertIn("one 還沒有完全移除", why or "", out)
        self.assertNotIn("已完全移除", out)
        self.assertEqual(self.results(out), list(want))
        u = j.m.load_state()["users"]["one"]
        self.assertEqual((u["entry"], u["removing"]["ports"]), (A, [A]))
        self.assertTrue(u["removing"]["why"])
        self.assertTrue(j.path(f"/etc/tp-entry/{A}.env").exists() and j.path("/etc/tp-tunnel/keys/one").exists())

    # ---- 要求的測試場景 ----

    def test_normal(self):
        """正常移除：四項都確認；經過入口的和閒著的登入都中斷；two 和其他服務不受影響。"""
        self.is_gone(*self.remove())
        self.two_is_untouched()
        self.assertEqual({x for x in self.jump.ran if x.startswith("kill")}, {"kill -TERM 3001", "kill -TERM 3003"})

    def test_stop_fails(self):
        """socket、service 或兩者停不下來，或指令說成功但狀態沒變、程式還在：說明是哪一個、授權照樣撤銷、連線照樣中斷；排除後再做一次就好。"""
        cases = [({("stop", "socket"): "refuse"}, "tp-entry@24222.socket 還在執行（systemctl stop 結束碼 1"),
                 ({("stop", "service"): "refuse"}, "tp-entry@24222.service 還在執行（systemctl stop 結束碼 1"),
                 ({("stop", "socket"): "refuse", ("stop", "service"): "refuse"}, "tp-entry@24222.service 還在執行"),
                 ({("stop", "socket"): "silent", ("stop", "service"): "silent"}, "tp-entry@24222.socket 還在執行"),
                 ({("stop", "service"): "silent"}, "tp-entry@24222.service 還在執行"),
                 ({("stop", "service"): "stuck"}, "tp-entry@24222.service 還在執行"),
                 ({("disable", "socket"): "refuse"}, "重新開機後還會自己啟動"),
                 ({("disable", "socket"): "silent"}, "重新開機後還會自己啟動")]
        for faults, text in cases:
            with self.subTest(faults=faults):
                j, c = self.new()
                j.faults = dict(faults)
                out, why = self.remove()
                self.is_pending(out, why, True, False, True, None)
                self.assertIn(text, out)
                self.assertEqual((j.keys(), [x for x in j.logins if x["name"] == "one"]), (["two"], []))
                self.two_is_untouched()
                again = self.remove()               # 故障還在：再做一次還是照實說，不會變成成功
                self.is_pending(*again, True, False, True, None)
                j.faults, j.left = {}, set()
                self.is_gone(*self.remove())
                self.two_is_untouched()

    def test_command_times_out(self):
        """停止或停用的指令逾時：沒有生效的當然沒有停；狀態其實已經對了的，也要再做一次、指令和狀態都對才算。"""
        for verb in ("stop", "disable"):
            for how, text in (("timeout", "還在執行" if verb == "stop" else "重新開機後還會自己啟動"), ("late", "的狀態已經對了，但是指令說失敗")):
                with self.subTest(verb=verb, how=how):
                    j, c = self.new()
                    j.faults = {("systemctl", verb): how}
                    out, why = self.remove()
                    self.is_pending(out, why, True, False, True, None)
                    self.assertRegex(out, rf"{text}.*（指令超過 200 秒沒有結束：systemctl {verb} ")
                    j.faults = {}
                    self.is_gone(*self.remove())
                    self.two_is_untouched()

    def test_state_is_unknown(self):
        """查不到 systemd 的狀態（指令失敗、沒有內容、逾時）：不當成已經停止，也不當成已經撤銷完。"""
        for faults in ({("show", "socket"): "error"}, {("show", "service"): "error"}, {("show", "socket"): "empty"},
                       {("show", "service"): "empty"}, {("systemctl", "show"): "timeout"}):
            with self.subTest(faults=faults):
                j, c = self.new()
                j.faults = dict(faults)
                out, why = self.remove()
                self.is_pending(out, why, True, False, True, None)
                self.assertIn("的狀態，不能確認", out)
                self.assertEqual(j.keys(), ["two"])
                self.two_is_untouched()
                j.faults = {}
                self.is_gone(*self.remove())

    def test_state_is_incomplete(self):
        """問題 6.1：systemctl show 說成功，回答卻少了幾項，看不出還有沒有程式。不說移除完成，記錄、設定和入口埠都留著，撤銷的授權不回來；再做一次也一樣。
        回答完整以後照實際的狀態：程式還在就還是沒有完成，結束了就接著做完。"""
        both = ("TasksCurrent", "ControlGroup")
        for kind, lost, stuck in (("service", both, True), ("service", both, False), ("service", both[:1], True), ("service", both[:1], False),
                                  ("service", both[1:], False), ("service", ("MainPID",), False), ("service", ("MainPID", *both), True),
                                  *((k, (x,), False) for k in ("service", "socket") for x in ("LoadState", "ActiveState", "UnitFileState"))):
            with self.subTest(kind=kind, lost=lost, stuck=stuck):       # stuck：程式真的還在，單元記成 failed、MainPID 是 0
                j, c = self.new()
                j.faults = {("show", kind): lost, **({("stop", "service"): "stuck"} if stuck else {})}
                for _ in range(2):
                    out, why = self.remove()
                    self.is_pending(out, why, True, False, True, None)
                    self.assertIn(f"tp-entry@{A}.{kind} 還在執行" if stuck and set(both) - set(lost) else
                                  f"查不到 tp-entry@{A}.{kind} 完整的狀態，不能確認", out)
                    self.assertEqual((j.keys(), [x for x in j.logins if x["name"] == "one"]), (["two"], []))
                    self.two_is_untouched()
                j.faults = {}
                if stuck:
                    out, why = self.remove()
                    self.is_pending(out, why, True, False, True, None)
                    self.assertIn(f"tp-entry@{A}.service 還在執行", out)
                    j.left = set()
                self.is_gone(*self.remove())
                self.two_is_untouched()

    def test_a_socket_has_no_program_of_its_own(self):
        """不能過度檢查：socket 沒有自己的程式，少了程式的那幾項，正常的移除照樣做得完；說還有程式的話，照樣不算停了。"""
        for lost in (("TasksCurrent",), ("ControlGroup",), ("TasksCurrent", "ControlGroup")):
            with self.subTest(lost=lost):
                j, c = self.new()
                j.faults = {("show", "socket"): lost}
                self.is_gone(*self.remove())
                self.two_is_untouched()
        j, c = self.new()
        j.faults, j.left = {("show", "socket"): ("ControlGroup",)}, {f"tp-entry@{A}.socket"}
        out, why = self.remove()
        self.is_pending(out, why, True, False, True, None)
        self.assertIn(f"tp-entry@{A}.socket 還在執行", out)

    def test_state_is_incomplete_after_a_reboot(self):
        """狀態不完整、移除未完成的時候重新開機：授權沒有回來，入口埠不給別人；還是看不出來就還是沒有完成，回答完整以後做得完。"""
        j, c = self.jump, self.jump.m
        j.faults = {("stop", "service"): "stuck", ("show", "service"): ("TasksCurrent", "ControlGroup")}
        self.is_pending(*self.remove(), True, False, True, None)
        j.reboot()
        j.faults = {("show", "service"): ("TasksCurrent", "ControlGroup")}          # 留下的程式隨著重新開機結束了，回答還是不完整
        self.is_pending(*self.remove(), True, False, True, None)
        self.assertEqual(j.keys(), ["two"])
        self.assertIsNone(self.register("late", c.ssh_key(key()))[1])
        self.assertIn(f"入口埠 {A}（容器埠 2222）還沒有清理完（one 的移除未完成），不能給別人用", self.grant("late", 2222)[1])
        j.faults = {}
        self.is_gone(*self.remove())
        self.two_is_untouched(reboot=True)

    def test_revoke_fails(self):
        """授權的金鑰刪不掉，或指令說成功但金鑰還在：明確說沒有撤銷；入口照樣關、連線照樣中斷。"""
        for how in ("error", "silent"):
            with self.subTest(how=how):
                j, c = self.new()
                j.faults = {"revoke": how}
                out, why = self.remove()
                self.is_pending(out, why, False, True, False, None)
                self.assertIn("他可能再連上來", out)
                self.assertIn("裡還有他的金鑰：第 1 行", out)
                self.assertEqual(how == "error", "Operation not permitted" in out)
                self.assertEqual(sorted(j.keys()), ["one", "two"])
                self.assertEqual([x for x in j.active if str(A) in x], [])
                self.two_is_untouched()
                j.faults = {}
                self.is_gone(*self.remove())

    def test_port_still_answers(self):
        """socket 和 service 都停了，入口埠卻還有別的程式在等連線：不算關閉。"""
        self.jump.faults = {"port": True}
        out, why = self.remove()
        self.is_pending(out, why, True, False, True, None)
        self.assertIn(f"127.0.0.1:{A} 還有程式在等連線", out)
        self.jump.faults = {}
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_by_way_of_switch(self):
        """經 Switch 的同事：通道停了、開機時也不會再啟動，都要確認；另一位的通道不動。"""
        one, two = "tp-tunnel@one.service", "tp-tunnel@two.service"
        for faults, text in (({}, ""), ({("stop", "tunnel"): "refuse"}, f"{one} 還在執行（systemctl stop 結束碼 1"),
                             ({("stop", "tunnel"): "silent"}, f"{one} 還在執行"), ({("disable", "tunnel"): "refuse"}, f"{one} 重新開機後還會自己啟動"),
                             ({("disable", "tunnel"): "silent"}, f"{one} 重新開機後還會自己啟動"), ({"port": True}, f"127.0.0.1:{A} 還有程式在等連線"),
                             ({("show", "tunnel"): "error"}, f"查不到 {one} 完整的狀態，不能確認")):
            with self.subTest(faults=faults):
                j, c = self.new(switch=True, path=None)
                j.faults = dict(faults)
                if faults:
                    out, why = self.remove()
                    self.assertIn("one 還沒有完全移除", why or "", out)
                    self.assertEqual(self.results(out), [True, False, True, None])
                    self.assertIn(text, out)
                    self.assertIn(f"（sudo ss -ltnp 'sport = :{A}'）\n" if "port" in faults else f"：sudo systemctl status {one}\n", out)
                    self.assertNotIn("tp-entry@", out)
                    self.assertTrue(j.path("/etc/tp-tunnel/users/one.env").exists() and j.path("/etc/tp-tunnel/keys/one").exists())
                    self.assertEqual(c.path_stop("one", c.load_state()["users"]["one"])[0][:len(text)], text)    # 換路線用的也一樣
                    j.faults = {}
                self.is_gone(*self.remove())
                self.assertFalse(j.wants(one).is_symlink() or one in j.active)
                self.assertTrue(j.wants(two).is_symlink() and two in j.active and j.path("/etc/tp-tunnel/users/two.env").exists())

    def test_port_out_of_the_new_range(self):
        """換了 Switch 碼，one 的容器埠不在新的範圍裡：他的通道停不下來時照實說，不說已經停掉。"""
        for faults, text in (({("stop", "tunnel"): "refuse"}, "他的通道沒有確認停掉（tp-tunnel@one.service 還在執行"), ({}, "已停掉他的通道。")):
            with self.subTest(faults=faults):
                j, c = self.new(switch=True, path=None)
                st = c.load_state()
                st["switch"]["first"] = 2223
                j.faults = faults
                with patch.object(c, "tunnel_start"), patch.object(c, "tunnel_wait", return_value="ok"):
                    out, why = j.call(lambda: c.tunnels_restart(st))
                self.assertIsNone(why, out)
                self.assertIn(text, out)
                self.assertEqual("已停掉他的通道" in out, not faults)

    def test_failed_enrolment_by_way_of_switch(self):
        """經 Switch 開通失敗，剛啟動的通道又停不下來：說出來，不當成已經停掉，也沒有登記他的金鑰。"""
        j, c = self.new(switch=True, path=None)
        st = c.load_state()
        t, u = st["switch"], {"key": c.ssh_key(key())}
        st["users"]["late"] = u
        c.save_state(st)
        grant = dict(name="late", key=u["key"], tunnel=key(), server=t["server"], port=2230, hostkey=key(), user="dev")
        for faults in ({("stop", "tunnel"): "refuse"}, {}):
            j.faults = faults
            with patch.object(c, "tunnel_pub", return_value=grant["tunnel"]), patch.object(c, "tunnel_wait", return_value="down"), \
                    patch.object(c, "tunnel_report"), patch.object(c, "local_hostkey", return_value=st["hop1_key"]):
                out, why = j.call(lambda: c.jp_grant(c.load_state()), c.code_encode("GRANT", grant), "y")
            self.assertIn("沒有登記他的金鑰", why, out)
            self.assertEqual("剛才啟動的通道沒有確認停掉：tp-tunnel@late.service 還在執行" in out, bool(faults), out)
            self.assertEqual("tp-tunnel@late.service" in j.active, bool(faults))
            self.assertEqual(sorted(j.keys()), ["one", "two"])

    def test_second_port_is_kept_too(self):
        """他名下有兩個入口埠（換過容器埠，舊的還沒關掉）：移除未完成時兩個都不給別人用，都清理了才可以。"""
        j, c = self.jump, self.jump.m
        st = c.load_state()
        j.call(lambda: c.entry_start("one", 24230, 2230))
        st["users"]["one"].update(entry=24230, port=2230)
        st["users"]["late"] = {"key": c.ssh_key(key()), "path": "direct"}
        c.save_state(st)
        j.faults = {"revoke": "error"}
        self.assertIn("one 還沒有完全移除", self.remove()[1])
        self.assertEqual(c.load_state()["users"]["one"]["removing"]["ports"], [A, 24230])
        tunnel = key()

        def grant(port, *answers):
            data = dict(name="late", key=st["users"]["late"]["key"], tunnel=tunnel, server=direct.VPN, port=port, hostkey=key(), user="dev")
            with patch.object(c, "tunnel_pub", return_value=tunnel), patch.object(c, "tunnel_probe", return_value="ok"), \
                    patch.object(c, "tunnel_wait", return_value="ok"), patch.object(c, "entry_free", return_value=True), \
                    patch.object(c, "show_access"):
                return j.call(lambda: c.jp_grant(c.load_state()), c.code_encode("GRANT", data), *answers)
        for port in (2222, 2230):
            self.assertIn("還沒有清理完（one 的移除未完成），不能給別人用", grant(port)[1])
        j.faults = {}
        self.assertIsNone(self.remove()[1])
        self.assertEqual(c.entry_owners(), {B: "two"})
        out, why = grant(2222, "y")
        self.assertIsNone(why, out)
        self.assertEqual((c.load_state()["users"]["late"]["entry"], c.entry_owners()), (A, {A: "late", B: "two"}))

    def test_revoked_in_part(self):
        """他的名稱下還留著另一把金鑰；或金鑰沒了，指令卻說失敗：都不說已經撤銷，再做一次。"""
        for how, text in (("partly", "裡還有他的金鑰：第 2 行"), ("late", "指令說失敗：再做一次確認（setup-relay.sh 結束碼 1：mv: cannot move")):
            with self.subTest(how=how):
                j, c = self.new()
                j.faults = {"revoke": how}
                out, why = self.remove()
                self.is_pending(out, why, False, True, False, None)
                self.assertIn(text, out)
                j.faults = {}
                self.is_gone(*self.remove())
                self.two_is_untouched()

    def test_key_under_another_name(self):
        """他的金鑰在清單裡還登記成別的名稱（手動加的）：刪掉他名下的還不夠，說出是哪一行，不說已經撤銷。"""
        j, c = self.jump, self.jump.m
        keys = j.path("/etc/ssh/tp-relay/authorized_keys")
        mine = next(x for x in keys.read_text().splitlines() if x.endswith(" tp:one"))
        keys.write_text(keys.read_text() + mine.replace(" tp:one", " tp:spare") + "\n")
        out, why = self.remove()
        self.is_pending(out, why, False, True, False, None)
        self.assertIn("裡還有他的金鑰：第 2 行（登記成 spare：也選「移除同事」移除 spare）", out)
        self.assertEqual(sorted(j.keys()), ["spare", "two"])
        out, why = self.remove("spare")                 # 照著做：spare 移除得完，再移除一次 one 就都好了
        self.assertIsNone(why, out)
        self.assertNotIn("都不動", out)                   # one 也正在移除：不能說他的授權和連線都留著
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_removing_the_other_name(self):
        """one 的金鑰又登記成 spare，移除的是 spare：只拿掉這個名稱，one 的授權、入口和連線都不動，也做得完。"""
        j, c = self.jump, self.jump.m
        self.keyfile(lambda t: t + t.splitlines()[0].replace(" tp:one", " tp:spare") + "\n")
        out, why = self.remove("spare")
        self.assertIsNone(why, out)
        self.assertIn("spare 登記的金鑰就是 one 的：只移除 spare 這個名稱，one 的授權和連線都不動。", out)
        self.assertIn("已完全移除 spare", out)
        self.assertEqual((sorted(j.keys()), len(j.logins), sorted(c.load_state()["users"])), (["one", "two"], 4, ["one", "two"]))
        self.assertFalse([x for x in j.ran if re.search(r"^(kill|systemctl (stop|disable))", x)])
        self.two_is_untouched()
        self.is_gone(*self.remove())

    def test_damaged_line(self):
        """金鑰清單裡有一行壞掉了（內容不完整、不是金鑰）：不管是別人的還是他自己的，都移除得完；檢查設定也照樣能查。"""
        cut, junk, no_key = (lambda x: re.sub(r"\S{2} tp:", " tp:", x), lambda x: re.sub(r"AAAA\S+", "????", x), lambda x: re.sub(r"AAAA\S+ ", "", x))
        for name, damages in (("one", (cut, junk)), ("two", (cut, junk, no_key))):
            for damage in damages:
                with self.subTest(name=name, line=damage(f"restrict ssh-ed25519 AAAA{'x' * 64} tp:two")):
                    j, c = self.new()
                    self.keyfile(lambda t: "".join((damage(x) if x.endswith(f" tp:{name}") else x) + "\n" for x in t.splitlines()))
                    self.two = self.of_two()
                    j.faults = {("stop", "service"): "refuse"}          # 先做到一半，看接著做的時候也讀得懂記下的金鑰
                    self.is_pending(*self.remove(), True, False, True, None)
                    self.assertEqual(self.look(), ("", None))
                    j.faults = {}
                    self.is_gone(*self.remove())
                    self.two_is_untouched()

    def test_line_written_by_hand(self):
        """名稱後面加了註記、換過金鑰、少了限制的行，sshd 一樣會認：都算他的授權。腳本刪不掉的要說清楚怎麼處理，不說已經撤銷。"""
        new = key()
        for line, by_hand in ((lambda x: x + " new-laptop", False), (lambda x: re.sub(r"ssh-ed25519 \S+", new, x) + " new laptop", False),
                              (lambda x: re.sub(r"^\S+ ssh-ed25519 \S+", new, x), True), (lambda x: x.replace(" tp:one", ""), True),
                              (lambda x: re.sub(r"AAAA\S+ ", "", x), True), (lambda x: "restrict tp:one ssh-ed25519", True)):
            with self.subTest(line=line("restrict ssh-ed25519 AAAA tp:one")):
                j, c = self.new()
                f = self.keyfile(lambda t: "".join((line(x) if x.endswith(" tp:one") else x) + "\n" for x in t.splitlines()))
                changed = new in f.read_text()
                if changed:                                             # 這一把是現在登入用的
                    j.journal_lines[1]["MESSAGE"] = re.sub(r"SHA256:\S+", c.fingerprint(new), j.journal_lines[1]["MESSAGE"])
                self.assertEqual(self.look(), ("", None))                # 登記著的金鑰：不能說成已經撤銷的
                out, why = self.remove()
                if by_hand:
                    self.is_pending(out, why, False, True, False, None)
                    self.assertIn("裡還有他的金鑰：第 1 行（不是這個腳本寫的格式，要用 sudoedit 刪掉那一行）", out)
                    self.keyfile(lambda t: t.split("\n", 1)[1])
                    out, why = self.remove()
                self.is_gone(out, why)
                self.two_is_untouched()

    def test_name_only_written_by_hand(self):
        """手動加的行（記錄裡沒有這個人，後面有註記）：選單列得出來、移除得掉；沒有名稱的別人的行不動它。"""
        j, c, k = self.jump, self.jump.m, key()
        self.keyfile(lambda t: f'# by hand\n\n{t}from="{CLAUDE}",restrict {key()} someone\nrestrict {k} tp:ops on call\n')
        got = []
        j.call(lambda: got.extend((x["line"], x["name"], x["key"], x["dest"]) for x in c.listed()))
        self.assertEqual([x[:2] for x in got], [(3, "one"), (4, "two"), (5, ""), (6, "ops")])
        self.assertEqual((got[3][2:], got[0][3]), ((k, ""), f"127.0.0.1:{A}"))
        out, why = self.remove("ops")
        self.assertIsNone(why, out)
        self.assertIn("已登記：one、ops、two", out)
        self.assertNotIn(k, self.keyfile().read_text())
        self.assertIn(" someone\n", self.keyfile().read_text())
        self.two_is_untouched()
        self.keyfile(lambda t: t + "restrict AAAA tp:odd\n")             # 沒有寫是哪一種金鑰：看不出來
        j.call(lambda: got.append(c.listed()[-1]))
        self.assertEqual((got[-1]["name"], got[-1]["key"]), ("odd", ""))

    def test_list_cannot_be_read(self):
        """金鑰清單讀不到（磁碟錯誤）：不當成裡面沒有他的金鑰；入口照樣關、連線照樣中斷，授權照實說沒有確認。"""
        j, c = self.jump, self.jump.m
        f = self.keyfile()
        f.rename(f.with_suffix(".away"))
        f.mkdir()
        for users, name in ((c.load_state()["users"], ["ops"]), ({}, [])):         # 也不能說沒有這個人、沒有登記任何人
            with patch.object(c, "entry_owners", return_value={}):
                out, why = j.call(lambda: c.jp_remove(dict(c.load_state(), users=users)), *name)
            self.assertRegex(why, r"讀不到 \S+/authorized_keys（")
            self.assertNotRegex(out, "沒有要移除的|還沒有登記任何人")
        out, why = self.remove()
        self.is_pending(out, why, False, True, False, None)
        self.assertRegex(out, r"讀不到 \S+/authorized_keys（")
        self.assertEqual({x["name"] for x in j.logins}, {"two"})
        f.rmdir()
        f.with_suffix(".away").rename(f)
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_other_key_for_his_entry(self):
        """清單裡還有另一把金鑰登記到 one 的入口：移除 one 以後提醒；它還在的時候，那個入口埠不給別人用。"""
        for name in ("one-laptop", ""):
            with self.subTest(name=name):
                j, c = self.new()
                self.keyfile(lambda t: t + f'restrict,port-forwarding,permitopen="127.0.0.1:{A}",from="{CLAUDE}" {key()}{name and " tp:" + name}\n')
                out, why = self.remove()
                self.assertIsNone(why, out)
                self.assertIn(f"第 2 行的另一把金鑰（{name or '沒有名稱'}）也登記到他的入口：也是他的話，"
                              + (f"選「移除同事」移除 {name}" if name else "刪掉那一行"), out)
                self.assertIsNone(self.register("late", c.ssh_key(key()))[1])
                self.assertIn(f"第 2 行的金鑰（{name or '沒有名稱'}）也連得到入口埠 {A}，不能給別人用", self.grant("late", 2222)[1])
                if name:
                    self.assertIsNone(self.remove(name)[1])
                else:
                    self.keyfile(lambda t: "".join(x + "\n" for x in t.splitlines() if "tp:" in x))
                out, why = self.grant("late", 2222, "y")
                self.assertIsNone(why, out)
                self.assertEqual((c.load_state()["users"]["late"]["entry"], sorted(j.keys())), (A, ["late", "two"]))
                self.keyfile(lambda t: t + f'permitopen="127.0.0.1:{A}" {key()}\n')
                self.assertIsNone(self.grant("late", 2222, "y")[1])      # 本來就是他的入口：重貼開通碼照常

    def test_written_to_disk_in_time(self):
        """突然斷電也不能變回舊的：動手以前先把「移除未完成」寫進磁碟，撤銷以後馬上寫金鑰清單，最後才寫沒有他的記錄。"""
        j, c = self.jump, self.jump.m
        real, seen = os.fsync, []

        def fsync(fd):
            seen.append((os.readlink(f"/proc/self/fd/{fd}").removeprefix(str(j.root)), "one" in j.keys(),
                         c.load_state()["users"].get("one", {}).get("removing") is not None, len(j.ran)))
            real(fd)
        with patch("os.fsync", fsync):
            self.is_gone(*self.remove())
        self.assertEqual([x[:3] for x in seen], [
            ("/var/lib/tp-gpu-setup/jump.json", True, True), ("/var/lib/tp-gpu-setup", True, True),
            ("/etc/ssh/tp-relay/authorized_keys", False, True), ("/etc/ssh/tp-relay", False, True),
            ("/var/lib/tp-gpu-setup/jump.json", False, False), ("/var/lib/tp-gpu-setup", False, False)])
        first = next(i for i, x in enumerate(j.ran) if re.search(r"setup-relay|kill|stop|disable", x))
        self.assertLessEqual(seen[1][3], first)
        self.assertLess(seen[3][3], next(i for i, x in enumerate(j.ran) if re.search(r"^(kill|systemctl (stop|disable))", x)) + 1)

    def test_nothing_twice(self):
        """接著做的時候，已經做到的不再下指令：沒有值得再停、再停用的。"""
        j, c = self.jump, self.jump.m
        j.faults = {"revoke": "error"}
        self.remove()
        j.faults = {}
        j.ran.clear()
        self.is_gone(*self.remove())
        self.assertEqual([x for x in j.ran if re.search(r"^(kill|systemctl (stop|disable))", x)], [])
        self.assertEqual(len([x for x in j.ran if "setup-relay.sh" in x]), 1)

    def test_sshd_reads_another_list(self):
        """金鑰從清單刪掉了，但是 sshd 認的不只這份清單（別的設定檔蓋掉了），或查不到它認哪一份：不能說已經撤銷。"""
        j, c = self.jump, self.jump.m
        got = []
        j.call(lambda: got.append((c.relay_paths()[2], c.sshd_effective(direct.USER, CLAUDE))))          # 平常的樣子，真的 sshd -T
        path = got[0][0]
        self.assertLessEqual({f"authorizedkeysfile {path}", "authorizedkeyscommand none"}, set(got[0][1]))
        for said in ([f"authorizedkeysfile {path} .ssh/authorized_keys", "authorizedkeyscommand none"],
                     [f"authorizedkeysfile {path}", "authorizedkeyscommand /usr/bin/keys"], [], c.Fail("sshd -T 失敗：no such file")):
            with patch.object(c, "sshd_effective", side_effect=[said] if isinstance(said, list) else said):
                out, why = self.remove()
            self.is_pending(out, why, False, True, False, None)
            self.assertRegex(out, r"sshd 認的不只是這份清單|sshd -T 失敗")
            self.assertEqual(j.keys(), ["two"])
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_everything_fails(self):
        j, c = self.new()
        j.faults = {"revoke": "error", ("stop", "socket"): "refuse", ("stop", "service"): "refuse", "kill": "all"}
        with self.clock():
            out, why = self.remove()
        self.is_pending(out, why, False, False, False, None)
        self.assertIn("結束不了", out)
        self.two_is_untouched()

    def test_killed_anywhere(self):
        """移除過程中程式被終止，停在任何一個指令都一樣：只要動過東西，磁碟上就有「移除未完成」；再執行一次就做完，
        入口埠在那之前不給別人，撤銷過的授權不會回來。重新開機以後再做也一樣。"""
        j, c = self.new()
        start = tree(j.root)
        self.is_gone(*self.remove())
        steps = len(j.ran)
        self.assertGreater(steps, 12)
        for reboot in (False, True):
            for n in range(steps):
                with self.subTest(at=n, reboot=reboot):
                    j, c = self.new()
                    start, j.stop_at = {k: v for k, v in tree(j.root).items() if "/log/" not in k}, n
                    with self.assertRaises(Killed):
                        self.remove()
                    j.stop_at, last = None, j.ran[-1]
                    now, st = {k: v for k, v in tree(j.root).items() if "/log/" not in k}, c.load_state()
                    mark, revoked = st["users"]["one"].get("removing"), "one" not in j.keys()
                    if now != start or len([x for x in j.logins if x["name"] == "one"]) < 2 or f"tp-entry@{A}.socket" not in j.active:
                        self.assertTrue(mark, last)
                    if mark:
                        self.assertIn("做到一半就停了", mark["why"][0])
                        grant = dict(name="two", key=st["users"]["two"]["key"], tunnel=key(), server=direct.VPN, port=2222, hostkey=key(), user="dev")
                        with patch.object(c, "tunnel_pub", return_value=grant["tunnel"]):
                            why = j.call(lambda: c.jp_grant(st), c.code_encode("GRANT", grant))[1]
                        self.assertIn(f"入口埠 {A}（容器埠 2222）還沒有清理完（one 的移除未完成）", why)
                    if reboot:
                        j.reboot()
                        self.assertEqual("one" not in j.keys(), revoked)
                    self.is_gone(*self.remove())
                    self.two_is_untouched(reboot)

    def test_random_sequences(self):
        """隨機的故障、被終止、重新開機和登入接在一起。說「已完全移除」時一定真的什麼都沒有了；撤銷過的授權不會回來；動過東西就一定有記錄；
        做完以前入口埠不給別人；two 始終不受影響；故障都排除以後一定做得完。TP_REMOVAL_SEEDS=100-2000 可以跑別的。"""
        faults = [{("stop", x): how} for x in ("socket", "service") for how in ("refuse", "silent")] + [
            {("stop", "service"): "stuck"}, {("disable", "socket"): "refuse"}, {("disable", "socket"): "silent"}, {"port": True}, {"ps": True},
            {"ss": True}, {"kill": "TERM"}, {"kill": "all"}, *({"revoke": how} for how in ("error", "silent", "late", "partly")),
            *({("show", x): how} for x in ("socket", "service") for how in ("error", "empty", ("TasksCurrent",), ("ControlGroup",), ("TasksCurrent", "ControlGroup"))),
            {("stop", "service"): "stuck", ("show", "service"): ("TasksCurrent", "ControlGroup")},
            *({("systemctl", verb): how} for verb in ("stop", "disable") for how in ("timeout", "late")), {("systemctl", "show"): "timeout"}]
        first, last = map(int, os.environ.get("TP_REMOVAL_SEEDS", "0-15").split("-"))

        def boot():
            self.jump.reboot()
            self.two_is_untouched(reboot=True)
            self.two = self.of_two()
        for seed in range(first, last):
            with self.subTest(seed=seed):
                r, (j, c), revoked, pid = random.Random(seed), self.new(), False, 4001
                for _ in range(r.randint(1, 6)):
                    j.faults = {k: v for f in r.sample(faults, r.choice((0, 1, 1, 2, 3))) for k, v in f.items()}
                    j.stop_at = r.randrange(40) if r.random() < 0.4 else None
                    try:
                        with self.clock():
                            out, why = self.remove()
                    except Killed:
                        out, why = "", None
                    j.stop_at = None
                    self.two_is_untouched()
                    now = re.findall(r"(?m)(ssh-ed25519 \S+) tp:one$", self.keyfile().read_text())
                    self.assertFalse(revoked and now, "撤銷過的授權回來了")
                    revoked = not now
                    if "已完全移除" in out:
                        self.is_gone(out, why)
                        boot()
                        self.assertEqual((j.keys(), [x for x in j.active if str(A) in x]), (["two"], []))
                        break
                    u = c.load_state()["users"]["one"]
                    if revoked or not {f"tp-entry@{A}.socket", f"tp-entry@{A}.service"} <= j.active:
                        self.assertTrue(u["removing"]["why"])
                        self.assertIsNone(self.register("late", c.ssh_key(key()))[1])
                        self.assertIn(f"入口埠 {A}（容器埠 2222）還沒有清理完（one 的移除未完成），不能給別人用", self.grant("late", 2222)[1])
                        st = c.load_state()
                        del st["users"]["late"]
                        c.save_state(st)
                    if r.random() < 0.3:
                        boot()
                    if now and r.random() < 0.6:            # 授權還在的時候，他又登入了
                        j.login("one", now[-1], A, pid, 50000 + pid, channel=f"tp-entry@{A}.socket" in j.active, new=r.random() < 0.3)
                        pid += 2
                    j.ran.clear()
                else:
                    j.faults, j.left = {}, set()
                    self.is_gone(*self.remove())
                self.two_is_untouched()

    def test_reboot_with_a_failure(self):
        """停不下來又取消不了開機啟動：重新開機以後入口回來了，但是授權沒有回來，仍然標成未完成，可以接著做完。"""
        j, c = self.new()
        j.faults = {("stop", "socket"): "refuse", ("disable", "socket"): "refuse"}
        self.is_pending(*self.remove(), True, False, True, None)
        j.reboot()
        j.faults = {}
        self.assertIn(f"tp-entry@{A}.socket", j.active)
        self.assertEqual(j.keys(), ["two"])
        self.assertIn("移除未完成", j.call(lambda: c.jp_list(c.load_state()))[0])
        self.is_gone(*self.remove())
        self.two_is_untouched(reboot=True)

    def test_twice(self):
        """重複移除：說明沒有要移除的，只查有沒有以前留下的，什麼都不改。"""
        self.is_gone(*self.remove())
        j, before = self.jump, tree(self.jump.root)
        j.ran.clear()
        for _ in range(2):
            out, why = j.call(lambda: j.m.jp_remove(j.m.load_state()), "one")
            self.assertEqual((why, "沒有要移除的" in out, "！" in out), (None, True, False), out)
        self.assertEqual(({k: v for k, v in tree(j.root).items() if "/log/" not in k}, [x for x in j.ran if not re.search(
            r"^(systemctl (list-units|show)|ps|ss|journalctl) ", x)]), ({k: v for k, v in before.items() if "/log/" not in k}, []))
        self.two_is_untouched()

    def test_menu(self):
        """整個 claude-side.py jump：開始時提醒還有移除未完成的，選單 3 接著做完；完成以後不再提醒。"""
        j, c = self.jump, self.jump.m
        j.faults = {("stop", "service"): "refuse"}
        first = direct.Direct.first
        out, why = first(self, "3", "one", "y", "", busy={26222})
        self.assertIsNone(why, out)
        self.assertIn("✗ one 還沒有完全移除", out)
        j.faults = {}
        out, why = first(self, "4", "3", "one", "y", "", busy={26222})
        self.assertIsNone(why, out)
        self.assertIn("！one 的移除還沒有完成：選「移除同事」選 one", out[:out.index("要做什麼")])
        self.assertIn("one（移除未完成）、two", out)
        self.assertIn("已完全移除 one", out)
        self.assertNotIn("one", first(self, "4", "", busy={26222})[0])

    # ---- 已有的連線：只結束認得出是他的 ----

    def test_unknown_login(self):
        """看不出是誰的登入：不動它，不說連線都中斷了，說明 PID；別人的不算。"""
        j, c = self.jump, self.jump.m
        j.login("?", key(), 0, 3011, 50011, channel=False, logged=False)
        j.login("two", c.load_state()["users"]["two"]["key"], B, 3013, 50013, logged=False)      # 沒有記錄，但看得出轉送到 two 的入口
        self.two = self.of_two()
        with self.clock():
            out, why = self.remove()
        self.is_pending(out, why, True, True, False, None)
        self.assertIn("（PID 3011）查不到用的是哪把金鑰", out)
        self.assertNotIn("3013", out)
        self.assertEqual([x["pid"] for x in j.logins], ["3005", "3007", "3011", "3013"])
        j.logins = [x for x in j.logins if x["name"] == "two"]
        self.is_gone(*self.remove())

    def test_login_with_an_old_key(self):
        """以前換過金鑰（舊版不會中斷舊的登入）：舊金鑰的登入閒著、還連著。可能是他的，也可能是別人的：不動它，也不說連線都中斷了；
        檢查設定問過才結束它，之後就能移除完。"""
        j, c = self.jump, self.jump.m
        j.login("?", c.ssh_key(key()), 0, 3021, 50021, channel=False)
        with self.clock():
            out, why = self.remove()
        self.is_pending(out, why, True, True, False, None)
        self.assertIn("（PID 3021）用的金鑰沒有登記給任何人", out)
        self.assertEqual([x["pid"] for x in j.logins], ["3005", "3007", "3021"])
        out, why = j.call(lambda: c.leftovers(c.load_state()), "y")
        self.assertIsNone(why, out)
        self.assertIn("有 1 條", out)
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_login_at_two_entries(self):
        """查不到金鑰、又同時轉送到 one 和 two 的入口：不能確定是誰的，不動它。"""
        j, real = self.jump, self.jump.answer
        j.faults = {("stop", "service"): "refuse"}
        j.login("two", key(), B, 3023, 50023, logged=False)
        self.two = self.of_two()

        def answer(name, cmd):
            r = real(name, cmd)
            if name == "ss":
                r.stdout += f'0 0 127.0.0.1:45000 127.0.0.1:{A} users:(("sshd",pid=3023,fd=9))\n'
            return r
        with patch.object(j, "answer", answer), self.clock():
            out, why = self.remove()
        self.is_pending(out, why, True, False, False, None)
        self.assertIn("（PID 3023）查不到用的是哪把金鑰", out)
        self.two_is_untouched()

    def test_never_ends_a_login_of_another(self):
        """two 的金鑰登入、卻轉送到 one 的入口（有人手動改過清單）：照金鑰算 two 的，不結束它；還連著就照實說。"""
        j, c = self.jump, self.jump.m
        j.login("two", c.load_state()["users"]["two"]["key"], A, 3017, 50017)
        self.two, j.faults = self.of_two(), {("stop", "service"): "refuse"}
        out, why = self.remove()
        self.is_pending(out, why, True, False, False, None)
        self.assertRegex(out, f"127.0.0.1:{A} 和 [0-9.:]+ 之間還連著")
        self.assertEqual({x for x in j.ran if x.startswith("kill")}, {"kill -TERM 3001", "kill -TERM 3003"})
        self.two_is_untouched()

    def test_login_ends_while_looking(self):
        """two 的短登入在查的當中剛好結束：ps 看得到、連線已經不在。等一下再看就好，不會說成確認不了，也不動它。"""
        j, real = self.jump, self.jump.answer
        j.login("two", key(), B, 3015, 50015, logged=False)

        def answer(name, cmd):
            if name == "ss":
                j.logins = [x for x in j.logins if x["pid"] != "3015"]
            return real(name, cmd)
        with patch.object(j, "answer", answer):
            self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_someone_logs_in_right_then(self):
        """two 剛好在最後核對的那一刻登入：程式已經在了，journal 還沒有記錄。等一下再看就認得出是 two 的：不動它，也不說成確認不了。"""
        j, real, seen = self.jump, self.jump.answer, []
        two = j.m.load_state()["users"]["two"]["key"]

        def answer(name, cmd):
            if name == "ps" and f"tp-entry@{A}.service" not in j.active:
                seen.append(cmd)
                if len(seen) == 1:
                    j.login("two", two, B, 3019, 50019, channel=False)
                    self.late = j.journal_lines.pop()
                elif len(seen) == 2:
                    j.journal_lines.append(self.late)
            return real(name, cmd)
        with patch.object(j, "answer", answer):
            self.is_gone(*self.remove())
        self.assertEqual([x["pid"] for x in j.logins], ["3005", "3007", "3019"])
        self.two[-1].append(j.logins[-1])
        self.two_is_untouched()

    def test_channel_tells_whose_login_it_is(self):
        """journal 裡已經沒有登入的記錄，或同一個 PID 有更早的、別人的記錄：看它轉送到哪個入口，不會認錯。"""
        j, c = self.jump, self.jump.m
        two = c.load_state()["users"]["two"]["key"]
        j.logins = [x for x in j.logins if x["pid"] != "3003"]
        j.journal_lines = [dict(_PID="3000", MESSAGE=f"Accepted publickey for {direct.USER} from {CLAUDE} port 41111 ssh2: ED25519 "
                                f"{c.fingerprint(two)}"), dict(_PID="3006", MESSAGE=j.journal_lines[-1]["MESSAGE"])]
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_queries_fail(self):
        """ps 或 ss 失敗：不能說連線已經中斷。"""
        for what in ("ps", "ss"):
            with self.subTest(what=what):
                j, c = self.new()
                j.faults = {what: True}
                self.is_pending(*self.remove(), True, True, False, None)
                self.two_is_untouched()
                j.faults = {}
                self.is_gone(*self.remove())
        j, c = self.new()                       # 現在誰都沒有登入：查不到有沒有連線接著他的入口，一樣不能說中斷了
        j.logins, j.faults = [], {"ss": True}
        out, why = self.remove()
        self.is_pending(out, why, True, True, False, None)
        self.assertIn("查不到這台現在有哪些連線（ss 結束碼 1）", out)

    def test_answers_in_another_format(self):
        """ps、ss 的輸出有一行看不懂（欄位和預期的不同）：是不知道，不能當成沒有人連著。"""
        for what, change in (("ps", lambda t: re.sub(r"(?m)^(\s*\S+ \S+ \S+) \S+", r"\1", t)), ("ps", lambda t: "PID PPID UID ELAPSED CMD\n" + t),
                             ("ss", lambda t: re.sub(r"(?m)^", "ESTAB ", t)), ("ss", lambda t: t.replace(":22 ", ":ssh "))):
            with self.subTest(what=what):
                j, c = self.new()
                real = j.answer

                def answer(name, cmd):
                    r = real(name, cmd)
                    if name == what:
                        r.stdout = change(r.stdout)
                    return r
                with patch.object(j, "answer", answer):
                    out, why = self.remove()
                self.is_pending(out, why, True, True, False, None)
                self.assertIn(f"看不懂 {what} 的輸出", out)
                self.is_gone(*self.remove())
                self.two_is_untouched()

    def test_login_ignores_term(self):
        """登入的程式不理 TERM：幾秒後改用 KILL，還是只對他的那幾條。"""
        j = self.jump
        j.faults = {"kill": "TERM"}
        with self.clock():
            self.is_gone(*self.remove())
        self.assertEqual({x for x in j.ran if "KILL" in x}, {"kill -KILL 3001", "kill -KILL 3003"})
        self.two_is_untouched()

    def test_login_being_set_up(self):
        """撤銷的時候，登入剛被接受、PAM 還沒有開好工作階段，只有 root 的程式：one 的一樣找得到、結束得掉；two 的不動。"""
        j, users = self.jump, self.jump.m.load_state()["users"]
        j.login("one", users["one"]["key"], A, 3011, 50011, new=True)
        j.login("two", users["two"]["key"], B, 3013, 50013, new=True)
        self.two = self.of_two()
        self.is_gone(*self.remove())
        self.two_is_untouched()
        self.assertEqual({x for x in j.ran if x.startswith("kill")}, {"kill -TERM 3001", "kill -TERM 3003", "kill -TERM 3010"})

    def test_login_not_accepted_yet(self):
        """撤銷的時候有人正在登入，金鑰還沒有被接受：等一下再看。用 one 的金鑰被接受了就結束它；一直沒有結果就說不能確認，不當成沒有；
        一直有人重新登入時，之後才來的不用等。"""
        for how in ("accepted", "stuck", "others"):
            with self.subTest(how=how):
                j, c = self.new()
                real, looks, one = j.answer, [], c.load_state()["users"]["one"]["key"]
                j.login("one" if how == "accepted" else "someone", one, A, 3021, 50021, new=True, logged=False)

                def answer(name, cmd):
                    if name == "ps":
                        looks.append(1)
                        if how == "accepted" and len(looks) == 2:
                            j.logins.pop()
                            j.login("one", one, A, 3021, 50021, channel=False)
                        if how == "others" and len(looks) > 1:      # 每看一次都是新的一條
                            j.logins.pop()
                            j.login("someone", one, A, 3021 + 2 * len(looks), 50021 + len(looks), new=True, logged=False)
                    return real(name, cmd)
                with patch.object(j, "answer", answer), self.clock():
                    out, why = self.remove()
                if how == "stuck":
                    self.is_pending(out, why, True, True, False, None)
                    self.assertIn(f"從 {CLAUDE}:50021 連來的登入（PID 3020）還沒有登入完，看不出是誰的。過兩分鐘再做一次", out)
                    j.logins.pop()
                    out, why = self.remove()
                self.is_gone(out, why)
                self.assertEqual("kill -TERM 3021" in j.ran, how == "accepted")
                self.two_is_untouched()

    def test_connection_that_never_logs_in(self):
        """接著做的時候，有人連上 tp-relay 卻一直不登入：撤銷以後才連上來的不用等（用撤銷了的金鑰進不來），不然誰都能讓移除做不完；
        撤銷以前就連上來的還是要等。"""
        for age, waits in ((90, True), (50, False), (0, False)):
            with self.subTest(age=age):
                j, c = self.new()
                j.faults = {"ss": True}
                self.is_pending(*self.remove(), True, True, False, None)
                j.faults = {}
                j.login("someone", key(), 0, 3041, 50041, new=True, logged=False, age=age)
                os.utime(self.keyfile(), (1, 1))                        # 看的不是內容寫好的時間，是換上去的時間
                with self.clock(), patch("time.time", return_value=time.time() + 60):       # 一分鐘以前撤銷的
                    out, why = self.remove()
                if waits:
                    self.is_pending(out, why, True, True, False, None)
                    self.assertIn("（PID 3040）還沒有登入完，看不出是誰的。過兩分鐘再做一次", out)
                    j.logins.pop()
                    out, why = self.remove()
                self.is_gone(out, why)
                self.two_is_untouched()
        j, c = self.new()
        j.login("someone", key(), 0, 3041, 50041, new=True, logged=False)
        self.keyfile().unlink()                         # 清單不見了，不知道是什麼時候的事：都要等
        with self.clock():
            self.assertIn("（PID 3040）還沒有登入完", self.remove()[0])

    def test_comes_back_while_not_revoked(self):
        """授權刪不掉，one 在最後核對的時候又連上來（剛被接受，還沒有登入完）：照樣結束它，也說清楚他可能再連上來。"""
        j, real, seen = self.jump, self.jump.answer, []
        one = j.m.load_state()["users"]["one"]["key"]

        def answer(name, cmd):
            if name == "ps" and f"tp-entry@{A}.service" not in j.active:
                seen.append(1)
                if len(seen) == 1:              # 別人正在登入：等一下再看
                    j.login("someone", one, A, 3031, 50031, new=True, logged=False)
                elif len(seen) == 2:
                    j.logins.pop()
                    j.login("one", one, A, 3033, 50033, new=True)
            return real(name, cmd)
        j.faults = {"revoke": "error"}
        with patch.object(j, "answer", answer):
            out, why = self.remove()
        self.assertIn("one 還沒有完全移除", why)
        self.assertIn("kill -TERM 3032", j.ran)
        self.assertIn("！已有的連線：剛才的都中斷了，但是授權還在，他可能再連上來", out)
        self.two_is_untouched()

    def test_unexpected_error(self):
        """查連線時出了意料之外的錯：算沒有確認；授權照樣撤銷，入口照樣關，記錄留著。排除後再做一次就好。"""
        with patch.object(self.jump.m, "established", side_effect=KeyError("surprise")):
            out, why = self.remove()
        self.is_pending(out, why, True, True, False, None)
        self.assertIn("KeyError：'surprise'", out)
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_name_cut_in_the_middle(self):
        """真的 ss：有連線的程式名稱是中文，核心只留 15 個位元組、從字的中間切斷，輸出不是完整的文字。一樣查得到連線。"""
        code = ("import ctypes, socket, sys\nctypes.CDLL(None).prctl(15, 'ab資料同步程式'.encode(), 0, 0, 0)\n"
                "s = socket.create_server(('127.0.0.1', 0))\nc = socket.create_connection(s.getsockname())\na, _ = s.accept()\n"
                "print(s.getsockname()[1], flush=True)\nsys.stdin.read()")
        with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as p:
            port, c = p.stdout.readline().strip(), self.jump.m
            with patch.object(c, "run", lambda cmd, **kw: subprocess.run(cmd, capture_output=True, text=True)):       # 和真的 run() 一樣解讀
                with self.assertRaises(UnicodeDecodeError):
                    c.run(["ss", "-Htnp", "state", "established"])
                self.assertIn((f"127.0.0.1:{port}", {str(p.pid)}), [(a, who) for a, _, who in c.established()])
            p.stdin.close()

    def test_login_formats(self):
        """ps、ss、journal 的真實格式（取自 Ubuntu 24.04 和 22.04，位址換成測試用的）：兩個程式一條登入，IPv4 對應的 IPv6 位址也認得；
        還沒登入完、正在登出的只有上一層（root）的程式，也算；別的帳號和還不知道要登入哪個帳號的不算。"""
        c = self.jump.m
        one, two = (c.load_state()["users"][n]["key"] for n in ("one", "two"))
        said = "Accepted publickey for tp-relay from {} port {} ssh2: ED25519 {}"
        answers = {
            "ps": "      1       0     0    4021 /sbin/init\n      3       2     0    4021 [pool_workqueue_release]\n"
                  "    967       1     0    4021 sshd: /usr/sbin/sshd -D [listener] 1 of 10-100 startups\n   1692     967     0    4021 sshd: tp-direct [priv]\n"
                  "   1765    1692   995    4021 sshd: tp-direct\n   3844     967     0    4021 sshd: tp-relay [priv]\n"
                  "   3860     967     0    4021 sshd: tp-relay [priv]\n   3861    3860   109    4021 sshd: tp-relay [net]\n"
                  "   3870     967     0    4021 sshd: unknown [priv]\n   3880     967     0    4021 sshd: tp-relay [priv]\n"
                  "   3881    3880   {0}    4021 [sshd] <defunct>\n   3890    3782     0    4021 grep sshd: tp-relay [priv]\n"
                  "   3891    3782  1000    4021 sshd: tp-relay [priv]\n   2970     967     0    4021 sshd: tp-relay [priv]\n"
                  "   2972     967     0    4021 sshd: tp-relay [priv]\n   2973     967     0    4021 sshd-session: tp-relay [priv]\n"
                  "   2978       1   {0}    4021 /usr/lib/systemd/systemd --user\n   2979    2978   {0}    4021 (sd-pam)\n"
                  "   3167    2972   {0}    4021 sshd: tp-relay\n   3169    2973   {0}    4021 sshd-session: tp-relay\n"
                  "   3175    2970   {0}    4021 sshd: tp-relay\n".format(997),
            "ss": '0      0        127.0.0.1:26222  127.0.0.1:50750 users:(("sshd",pid=2183,fd=87))                      \n'
                  f'152    0      [::ffff:{JUMP}]:22    [::ffff:{CLAUDE}]:53186 users:(("sshd",pid=3175,fd=4),("sshd",pid=2970,fd=4))\n'
                  '0      0        127.0.0.1:60650  127.0.0.1:24223 users:(("sshd",pid=3167,fd=7))\n'
                  f'0      0      {JUMP}:22    {CLAUDE}:53204 users:(("sshd-session",pid=3169,fd=4),("sshd-session",pid=2973,fd=4))\n'
                  f'0      0      {JUMP}:22    {CLAUDE}:53192 users:(("sshd",pid=3167,fd=4),("sshd",pid=2972,fd=4))\n'
                  '0      0        127.0.0.1:44602  127.0.0.1:24222 users:(("sshd",pid=3175,fd=7))\n'
                  f'152    0      {JUMP}:22    {CLAUDE}:51692 users:(("sshd",pid=3844,fd=4))                       \n'
                  f'0      0      {JUMP}:22    {CLAUDE}:51700 users:(("sshd",pid=3861,fd=4),("sshd",pid=3860,fd=4))\n'
                  f'0      0      {JUMP}:22    {CLAUDE}:51710 users:(("sshd",pid=3880,fd=4))\n',
            "journalctl": "\n".join([json.dumps({"_PID": "2970", "MESSAGE": said.format(CLAUDE, 53186, c.fingerprint(one))}), "not json",
                                     json.dumps({"_PID": "2972", "MESSAGE": said.format(CLAUDE, 53192, c.fingerprint(two))}),
                                     json.dumps({"_PID": "2973", "MESSAGE": [255, 1]}),
                                     json.dumps({"_PID": "3844", "MESSAGE": f"Postponed publickey for tp-relay from {CLAUDE} port 51692 ssh2 [preauth]"}),
                                     json.dumps({"_PID": "3844", "MESSAGE": said.format(CLAUDE, 51692, c.fingerprint(one))}),
                                     json.dumps({"_PID": "3880", "MESSAGE": said.format(CLAUDE, 51710, c.fingerprint(two))}),
                                     json.dumps({"_PID": "2973", "MESSAGE": said.format(CLAUDE, 1, c.fingerprint(two))})])}
        account = patch.object(c.pwd, "getpwnam", lambda name: {"tp-relay": type("", (), {"pw_uid": 997})}[name])
        with patch.object(c, "run", lambda cmd, **kw: done(cmd, 0, answers[cmd[0]])), patch.object(c, "relay_user", lambda: "tp-relay"), account:
            got = {x["pid"]: (x["peer"], x["key"], x["ports"], x["new"]) for x in c.relay_logins()}
        self.assertEqual(got, {
            "3175": (f"{CLAUDE}:53186", c.fingerprint(one), {A}, False), "3167": (f"{CLAUDE}:53192", c.fingerprint(two), {B}, False),
            "3169": (f"{CLAUDE}:53204", "", set(), False), "3844": (f"{CLAUDE}:51692", c.fingerprint(one), set(), True),
            "3860": (f"{CLAUDE}:51700", "", set(), True), "3880": (f"{CLAUDE}:51710", c.fingerprint(two), set(), True)})
        # 沒有人登入時，別的程式也一定列得出來：什麼都沒有、或說失敗，就是查不到
        for rc, out, fails in ((0, "1 0 0 5 /sbin/init\n", False), (0, "1 0 0 5 \n2 0 0 5\n", False), (0, "", True), (1, "1 0 0 5 /sbin/init\n", True)):
            with patch.object(c, "run", lambda cmd, **kw: done(cmd, rc, out)):
                self.assertEqual(self.jump.call(c.relay_logins)[1] is not None, fails)
        with patch.object(c, "relay_user", lambda: "tp-relay"), patch.object(c.pwd, "getpwnam", {}.__getitem__):
            self.assertIn("沒有這個帳號", self.jump.call(c.relay_logins)[1])

    def test_unit_states(self):
        """systemctl show 的真實輸出（Ubuntu 24.04、22.04）：執行中、正常停止、停不下來留下程式、沒有這個單元；不完整的都算查不到。"""
        c = self.jump.m
        show = "LoadState={}\nActiveState={}\nMainPID={}\nTasksCurrent={}\nControlGroup={}\nUnitFileState={}\n".format
        group = f"/system.slice/system-tp\\x2dentry.slice/tp-entry@{A}.service"
        for text, rc, running, boot in (
                (show("loaded", "active", 812, 4, group, "static"), 0, True, False),
                (show("loaded", "active", 0, 0, group, "enabled"), 0, True, True),              # socket：沒有程式，systemd 拿著埠
                (show("loaded", "inactive", 0, "[not set]", "", "disabled"), 0, False, False),
                (show("loaded", "inactive", 0, "[not set]", "", "enabled"), 0, False, True),
                (show("loaded", "inactive", 0, "[not set]", "", "enabled-runtime"), 0, False, True),
                (show("loaded", "inactive", 0, (1 << 64) - 1, "", "static"), 0, False, False),    # 舊的寫法：沒有值是最大的數
                (show("loaded", "failed", 0, "[not set]", "", "static"), 0, False, False),
                (show("loaded", "failed", 0, 3, group, "static"), 0, True, False),              # systemctl stop 說成功，程式還在
                (show("loaded", "failed", 0, "[not set]", group, "static"), 0, True, False),
                (show("loaded", "failed", 0, (1 << 64) - 1, group, "static"), 0, True, False),
                (show("loaded", "inactive", 0, 1, group, "static"), 0, True, False),            # KillMode=process，或 reset-failed 以後：說停了，還有程式
                (show("loaded", "failed", 812, "[not set]", "", "static"), 0, True, False),
                (show("loaded", "deactivating", 0, "[not set]", "", "static"), 0, True, False),
                (show("not-found", "inactive", 0, "[not set]", "", ""), 0, False, False),
                (show("not-found", "failed", 0, 2, group, ""), 0, True, False),                 # 單元檔刪了，留下的程式還在
                (show("not-found", "inactive", 0, 2, group, ""), 0, True, False),
                (show("loaded", "inactive", 0, "[not set]", "", "disabled"), 1, None, None),    # 指令失敗，印了什麼都不算
                (show("loaded", "", 0, "[not set]", "", "disabled"), 0, None, None),
                (show("", "inactive", 0, "[not set]", "", "disabled"), 0, None, None),
                ("LoadState=loaded\nActiveState=inactive\n", 0, None, None), ("", 0, None, None)):
            with self.subTest(text=text, rc=rc), patch.object(c, "run", lambda cmd, **kw: done(cmd, rc, text)):
                self.assertEqual((c.unit_running("tp-entry@9.service"), c.unit_at_boot("tp-entry@9.service")), (running, boot))
        with patch.object(c, "run", lambda cmd, **kw: done(cmd, 0, show("loaded", "inactive", 0, "[not set]", "", "disabled"))):
            self.assertEqual(self.jump.call(lambda: self.assertTrue(c.unit_at_boot(f"tp-entry@{A}.socket")))[1], None)   # 連結還在

    def test_incomplete_answers(self):
        """問題 6.1：service 少了一項，或看不懂，就是不知道，不能當成 0。socket 沒有自己的程式，systemd 說沒有這個單元、也沒有在執行的也沒有：
        這兩種不用回答程式的那三項。已經回答的看得出還有程式的話，不管哪一種、少了別的什麼，都是還在執行。"""
        c, stopped = self.jump.m, dict(MainPID="0", TasksCurrent="[not set]", ControlGroup="")

        def running(unit, **said):
            with patch.object(c, "run", lambda cmd, **kw: done(cmd, 0, "".join(f"{k}={v}\n" for k, v in said.items()))):
                state, now = c.unit_state(unit), c.unit_running(unit)
            self.assertEqual(state is None, now is None)
            return now
        self.assertIsNone(running(f"tp-entry@{A}.service", LoadState="loaded", ActiveState="failed", MainPID=0, UnitFileState="static"))
        for load in ("loaded", "not-found"):
            for lost in ("LoadState", "ActiveState", "UnitFileState"):          # 這三項在哪一種單元都要有
                said = dict(LoadState=load, ActiveState="inactive", UnitFileState="", **stopped)
                self.assertFalse(running(f"tp-entry@{A}.service", **said))
                said.pop(lost)
                self.assertIsNone(running(f"tp-entry@{A}.service", **said), (load, lost))
        for unit, load, active in itertools.product((f"tp-entry@{A}.service", f"tp-entry@{A}.socket", "tp-tunnel@one.service"),
                                                    ("loaded", "masked", "not-found"), ("inactive", "failed", "active")):
            for lost in (x for n in range(len(stopped) + 1) for x in itertools.combinations(stopped, n)):
                said = dict(LoadState=load, ActiveState=active, UnitFileState="", **{k: v for k, v in stopped.items() if k not in lost})
                with self.subTest(unit=unit, said=said):
                    self.assertIs(running(unit, **said), True if active == "active" else
                                  False if not lost or unit.endswith(".socket") or (load, active) == ("not-found", "inactive") else None)
                    for k, v in dict(MainPID="812", TasksCurrent="3", ControlGroup="/system.slice/x").items():
                        self.assertIs(running(unit, **{**said, k: v}), True, k)
        for k, v in (("MainPID", ""), ("MainPID", "[not set]"), ("TasksCurrent", ""), ("TasksCurrent", "?"), ("TasksCurrent", "-1")):
            for unit in (f"tp-entry@{A}.service", f"tp-entry@{A}.socket"):      # 看不懂的，哪一種都不當成 0
                self.assertIsNone(running(unit, **{**dict(LoadState="loaded", ActiveState="failed", UnitFileState="static"), **stopped, k: v}), (unit, k, v))

    @unittest.skipUnless(os.path.isdir("/run/systemd/system"), "這台沒有 systemd")
    def test_real_systemctl(self):
        """這台真的 systemctl show（只讀取狀態）：執行中的、停著的和沒有的單元都判斷得出來，不會因為少了一項就說查不到；替身回答的幾項和它一樣。"""
        c, asked = self.jump.m, []

        def real(cmd, **kw):
            asked.append(cmd)
            return subprocess.run(cmd, capture_output=True, text=True)
        with patch.object(c, "run", real):
            for unit, on, known in (("systemd-journald.service", True, True), ("systemd-journald.socket", True, True), ("emergency.service", False, True),
                                    ("tp-none@9.service", False, False), ("tp-none@9.socket", False, False)):
                with self.subTest(unit=unit):
                    self.assertIs(c.unit_running(unit), on)
                    said, ours = (dict(x.split("=", 1) for x in text.splitlines()) for text in (real(asked[-1]).stdout, direct.shown(asked[-1], on, known)))
                    self.assertEqual(said if not known else said.keys(), ours if not known else ours.keys())

    def onsite(self):
        """現場驗收腳本 removal_onsite.py，看的是這裡模擬的跳板機。回傳一個函式：執行其中一步，回傳不符或核對不了的項目。"""
        spec = importlib.util.spec_from_file_location("onsite", Path(__file__).with_name("removal_onsite.py"))
        m, j = importlib.util.module_from_spec(spec), self.jump
        spec.loader.exec_module(m)
        m.STATE, m.SAVED, m.KEYS, m.ENTRY_DIR = (str(j.path(x)) for x in (
            "/var/lib/tp-gpu-setup/jump.json", "/saved.json", "/etc/ssh/tp-relay/authorized_keys", "/etc/tp-entry"))

        def out(*cmd):
            r = j.answer(cmd[0], list(cmd))
            return r.stdout.replace(f"for {direct.USER} ", "for tp-relay ") if not r.returncode else sys.exit("不符  核對不了")
        m.out, m.refused = out, lambda port: j.m.entry_closed(port)
        m.started = lambda pid: "1" if pid in {"77", *(x["pid"] for x in j.logins)} else None
        m.of, m.my_login = lambda account: {"77": "1"}, dict            # 直連的連線一直都在；管理員在主控臺

        def step(name, *more):
            m.FAILED.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    getattr(m, name)("one", "two", *more)
                except SystemExit as e:
                    return str(e)
            return "；".join(m.FAILED)
        return step

    def test_onsite_script(self):
        """現場驗收腳本：正常移除以後每一項都通過。systemctl show 少了哪一項就說核對不了，不能當成 0；留下了程式就說不符。"""
        j, step, unit = self.jump, self.onsite(), f"tp-entry@{A}.service"
        self.assertEqual(step("before"), "")
        self.assertIn("已有的連線", step("after", False))                  # 還沒有移除
        self.is_gone(*self.remove())
        self.assertEqual(step("after", False), "")
        for kind, fields in (("service", ("ActiveState", "UnitFileState", "MainPID", "TasksCurrent", "ControlGroup")), ("socket", ("ActiveState", "UnitFileState"))):
            for lost in (*((x,) for x in fields), fields[-2:]):
                j.faults = {("show", kind): lost}
                self.assertEqual(step("after", False), f"不符  核對不了：systemctl show tp-entry@{A}.{kind} 的回答少了 {'、'.join(lost)}")
        j.faults = {("show", "socket"): ("MainPID", "TasksCurrent", "ControlGroup")}
        self.assertEqual(step("after", False), "")                          # socket 沒有自己的程式，不問這幾項
        j.faults, j.left = {}, {unit}
        self.assertEqual(step("after", False), f"個人入口：{unit} 停了，開機時不會啟動")
        j.left, real = set(), j.show
        for change, stopped in ((dict(TasksCurrent="[not set]", ControlGroup="/system.slice/x"), False), (dict(TasksCurrent=""), False), (dict(MainPID="812"), False),
                                (dict(MainPID=""), False), (dict(TasksCurrent="0", ControlGroup="/system.slice/x"), True)):

            def show(cmd, how):
                said = dict(x.split("=", 1) for x in real(cmd, how).stdout.splitlines())
                return done(cmd, 0, "".join(f"{k}={v}\n" for k, v in {**said, **(change if cmd[-1] == unit else {})}.items()))
            with self.subTest(change=change), patch.object(j, "show", show):
                self.assertEqual(step("after", False), "" if stopped else f"個人入口：{unit} 停了，開機時不會啟動")
        self.assertEqual(step("after", False), "")

    def test_closed_port_is_checked_for_real(self):
        """入口有沒有在收連線，用真的埠：有人在等就不算關了，連線排隊排滿也一樣；沒有人在等才算。"""
        c = direct.load(self.kits["jump"]/"claude-side.py")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.listen(0)
            self.assertFalse(c.entry_closed(port))
            s.settimeout(0)
            self.assertRaises(BlockingIOError, s.accept)        # 還開著的入口不去連它：連上去，systemd 會把轉送的程式又啟動起來
        self.assertTrue(c.entry_closed(port))
        with patch.object(c.socket, "create_connection", side_effect=TimeoutError):      # 連不上，但也沒有被拒絕：不算確認
            self.assertFalse(c.entry_closed(port))

    # ---- 其他用到 entry_stop、path_stop 的流程 ----

    def test_change_key(self):
        """換金鑰：舊的授權和入口都確認撤銷了才登記新的；沒有做到時不說已經停掉，也不登記新的，再貼一次同事碼會接著做。"""
        for faults, want in (({("stop", "service"): "refuse"}, [True, False, True, None]), ({"revoke": "error"}, [False, True, False, None]), ({}, None)):
            with self.subTest(faults=faults):
                j, c = self.new()
                new = c.ssh_key(key())

                def register(*answers):
                    with patch.object(c, "show_apply"):
                        return j.call(lambda: c.jp_register(c.load_state()), c.code_encode("USER", dict(name="one", key=new)), *answers)
                j.faults = dict(faults)
                if want:
                    for answers in (("y",), ()):            # 第二次：已經在移除了，不用再問要不要換
                        out, why = register(*answers)
                        self.assertIn("沒有登記新的金鑰", why)
                        self.assertNotIn("不能再經過這台", out)
                        self.assertEqual(self.results(out), want)
                        u = c.load_state()["users"]["one"]
                        self.assertTrue(u["removing"] and u["key"] != new)
                        for said in (j.call(lambda: c.jp_list(c.load_state()))[0], j.call(lambda: c.removing_first(c.load_state()))[1],
                                     j.call(lambda: c.jp_show_user(c.load_state()), "one")[1], self.grant("one", 2222)[1]):
                            self.assertIn("one 換金鑰還沒有做完：選「登記同事」再貼一次他的同事碼", said)     # 不是要移除他
                    j.faults = {}
                out, why = register(*(() if want else ("y",)))
                self.assertIsNone(why, out)
                self.assertEqual(self.results(out), [True] * 4)
                self.assertEqual(c.load_state()["users"]["one"], {"key": new, "path": "direct"})
                self.assertTrue(j.path("/etc/tp-tunnel/keys/one").exists())      # 同一個人：通道金鑰照用
                self.assertEqual((j.keys(), [x for x in j.logins if x["name"] == "one"]), (["two"], []))
                self.two_is_untouched()

    def test_same_key_pasted_again(self):
        """移除到一半，又貼上他同一把金鑰的同事碼：先把移除做完，才重新登記；做不完就不登記。"""
        j, c = self.jump, self.jump.m
        j.faults = {("stop", "service"): "refuse"}
        self.remove()
        mine = c.load_state()["users"]["one"]["key"]

        def register():
            with patch.object(c, "show_apply"):
                return j.call(lambda: c.jp_register(c.load_state()), c.code_encode("USER", dict(name="one", key=mine)))
        self.assertIn("沒有登記新的金鑰", register()[1])
        self.assertEqual(j.keys(), ["two"])
        j.faults = {}
        out, why = register()
        self.assertIsNone(why, out)
        self.assertNotIn("已經開通了", out)
        self.assertEqual((c.load_state()["users"]["one"], j.keys()), ({"key": mine, "path": "direct"}, ["two"]))     # 登記了，還沒有開通
        self.two_is_untouched()

    def test_commands_can_be_copied(self):
        """畫面上要管理員執行的指令：在行尾，後面沒有接說明，照貼到行尾就能用。"""
        j, c = self.jump, self.jump.m
        j.faults = {("stop", "service"): "stuck", "ps": False}
        j.login("one", c.ssh_key(key()), A, 3009, 50009, channel=False, logged=False)
        out, _ = self.remove()
        said = re.findall(r"：sudo (.*)$|執行 sudo (.*)$", out, re.M)
        self.assertEqual({a or b for a, b in said}, {f"systemctl status tp-entry@{A}.socket tp-entry@{A}.service",
                                                     f"systemctl kill -s KILL tp-entry@{A}.service", "kill 3009"})

    def test_not_used_until_removed(self):
        """移除未完成的同事：不能開通、不能再印代碼；檢查設定不會把他的入口又啟動起來；不能先停用另一條路線。"""
        j, c = self.jump, self.jump.m
        j.faults = {("stop", "service"): "refuse"}
        self.remove()
        st = c.load_state()
        u = st["users"]["one"]
        self.assertEqual([n for n, _ in c.granted(st)], ["two"])
        grant = dict(name="one", key=u["key"], tunnel=key(), server=direct.VPN, port=2222, hostkey=key(), user="dev")
        self.assertIn("不能開通。one 的移除還沒有完成：選「移除同事」選 one，會接著做。做完以後再從「登記同事」重新開始", j.call(lambda: c.jp_grant(st), c.code_encode("GRANT", grant))[1])
        self.assertIn("不能再給他代碼", j.call(lambda: c.jp_show_user(st), "one")[1])
        st["switch"] = {"first": 2222, "last": 2299}
        for drop in (c.jp_drop_switch, c.jp_drop_direct):
            self.assertIn("還有移除未完成的同事：one 的移除還沒有完成：選「移除同事」", j.call(lambda: drop(st))[1])
        j.ran.clear()
        with patch.object(c, "direct_check"):
            out, why = j.call(lambda: c.jp_check({k: v for k, v in st.items() if k != "switch"}))
        self.assertIn("one 的移除還沒有完成", out)
        self.assertIsNone(why, out)
        self.assertFalse([x for x in j.ran if re.search(r"enable|start|stop", x)])

    def test_new_address_of_the_claude_server(self):
        """Claude Code 伺服器的 IP 改了，會替清單裡的每個人重新登記：one 的移除做到一半、授權還沒有撤銷時不能做，不然是又給他一次；
        已經撤銷的（移除還沒有做完也一樣）不受影響，也不會因此又登記。"""
        new = "198.51.100.77"

        def change(*answers):
            with patch.object(self.jump.m, "jp_claude_source", lambda st, v: self.jump.m.save_state(st)):
                return self.jump.call(lambda: self.jump.m.jp_claude_changed(self.jump.m.load_state()), new, *answers)
        for how in ("revoke fails", "killed", "revoked"):
            with self.subTest(how=how):
                j, c = self.new()
                if how == "killed":
                    with patch.object(c, "relay_revoke", side_effect=Killed), self.assertRaises(Killed):
                        self.remove()
                else:
                    j.faults = {"revoke": "error"} if how == "revoke fails" else {("stop", "service"): "refuse"}
                    self.assertIn("還沒有完全移除", self.remove()[1])
                if how != "revoked":
                    out, why = change()
                    self.assertIn("one 的授權要撤銷，但是還沒有撤銷", why, out)
                    self.assertIn("選「移除同事」選 one，會接著做", why)
                    self.assertNotIn(new, self.keyfile().read_text())
                    self.assertEqual(c.load_state()["claude"], CLAUDE)
                    j.faults = {}
                    self.is_gone(*self.remove())
                out, why = change("y")
                self.assertIsNone(why, out)
                self.assertEqual((j.keys(), self.keyfile().read_text().count(new)), (["two"], 1))
                j.faults = {}
                if how == "revoked":
                    self.assertIsNone(self.remove()[1])
                    self.assertEqual(j.keys(), ["two"])

    def test_set_up_again_while_unfinished(self):
        """重新設定轉送帳號：來源沒有變時不用重新登記，one 的移除沒做完也不擋；清單裡的來源不同（改到一半中斷過）時要先做完移除。"""
        j, c = self.jump, self.jump.m
        j.faults = {"revoke": "error"}
        self.remove()
        j.faults = {}
        again = lambda: j.call(lambda: c.relay_account(c.load_state(), "127.0.0.1:24222-24299"))
        with patch.object(c, "jp_claude_source"):
            before = self.keyfile().read_text()
            self.assertIsNone(again()[1])
            self.assertEqual(self.keyfile().read_text(), before)
            self.keyfile(lambda t: t.replace(CLAUDE, "198.51.100.77"))
            self.assertIn("one 的授權要撤銷，但是還沒有撤銷", again()[1])
            self.assertEqual(self.keyfile().read_text().count("198.51.100.77"), 2)
            self.is_gone(*self.remove())
            self.assertIsNone(again()[1])
        self.assertEqual((j.keys(), self.keyfile().read_text().count(CLAUDE)), (["two"], 1))

    def test_removed_by_an_older_version(self):
        """R2.3.4 說移除了、其實沒有停掉的（記錄、金鑰、設定檔都沒了，入口和連線還在）：再選「移除同事」打他的名稱，
        不能說沒有要移除的就算了，要找出留下的，問過就關掉。記錄裡一個人都沒有時也一樣。"""
        for alone in (False, True):
            with self.subTest(alone=alone):
                j, c = self.new()
                st = c.load_state()
                for name, u in list(st["users"].items()):
                    if name == "one" or alone:
                        st["users"].pop(name)
                        j.path(f"/etc/tp-entry/{u['entry']}.env").unlink()
                        j.call(lambda: c.relay("remove", name))
                c.save_state(st)
                out, why = j.call(lambda: c.jp_remove(c.load_state()), *([] if alone else ["one"]), "y", *(["y"] if alone else []), "y")
                self.assertIsNone(why, out)
                self.assertIn(f"✓ 入口 127.0.0.1:{A} 已經關閉", out)
                self.assertIn("用的金鑰已經撤銷了", out)
                self.assertEqual({x["name"] for x in j.logins}, set() if alone else {"two"})
                self.assertFalse([x for x in j.active if str(A) in x])
                if not alone:
                    self.two_is_untouched()

    def test_two_unfinished(self):
        """one 和 two 的移除都沒有做完，one 的記錄和清單裡的金鑰還不一樣：各自說得出是誰的，不會叫人去「檢查設定」，也不會互相擋著。"""
        j, c = self.jump, self.jump.m
        st = c.load_state()
        st["users"]["one"]["key"] = c.ssh_key(key())
        c.save_state(st)
        j.faults = {"kill": "all"}
        with self.clock():
            self.is_pending(*self.remove(), True, True, False, None)
            out, why = self.remove("two")
        self.assertIn("two 還沒有完全移除", why)
        self.assertNotIn("沒有登記給任何人", out)
        self.assertNotIn("3003", out)
        j.faults = {}
        for name in ("two", "one"):
            out, why = self.remove(name)
            self.assertIsNone(why, out)
        self.assertEqual((j.logins, j.keys(), c.load_state()["users"]), ([], [], {}))

    def test_same_key_under_a_new_name(self):
        """one 的移除沒做完，就拿同一把金鑰登記成別的名稱：說明要先做完移除，不說是貼錯了；做完就能登記。"""
        c, mine = self.jump.m, self.jump.m.load_state()["users"]["one"]["key"]
        self.assertIn("同一把金鑰不能登記兩個名稱，請確認沒有貼錯", self.register("uno", mine)[1])
        self.jump.faults = {("stop", "service"): "refuse"}
        self.remove()
        why = self.register("uno", mine)[1]
        self.assertIn("已經登記在 one 名下：one 的移除還沒有完成：選「移除同事」選 one，會接著做。做完以後才能登記成別的名稱", why)
        self.assertNotIn("貼錯", why)
        self.jump.faults = {}
        self.is_gone(*self.remove())
        self.assertIsNone(self.register("uno", mine)[1])
        self.assertEqual(c.load_state()["users"]["uno"]["key"], mine)

    def test_new_entry_that_does_not_close(self):
        """開通：以前的入口轉送的程式還在，不能給別人用；開通失敗時剛開的入口停不下來，要說出來。"""
        j, c = self.jump, self.jump.m
        self.is_gone(*self.remove())
        j.active.add(f"tp-entry@{A}.service")           # 舊版移除時留下的：socket 停了，轉送的程式還在
        st = c.load_state()
        st["users"]["new"] = {"key": c.ssh_key(key()), "path": "direct"}
        data = dict(name="new", key=st["users"]["new"]["key"], port=2222, hostkey=key(), user="dev")

        def grant():
            with patch.object(c, "tunnel_probe", return_value="ok"), patch.object(c, "tunnel_wait", return_value="silent"), \
                    patch.object(c, "entry_free", lambda p: f"tp-entry@{p}.socket" not in j.active):
                return j.call(lambda: c.grant_direct(st, "new", st["users"]["new"], data, A), *(() if st.get("busy") else ("y",)))
        st["busy"] = True
        self.assertIn("未變更現有服務", grant()[1])
        j.off(f"tp-entry@{A}.service")
        j.faults = {("show", "service"): ("TasksCurrent", "ControlGroup")}      # 停了，但是看不出有沒有留下程式：也不給別人用
        self.assertIn("未變更現有服務", grant()[1])
        st.pop("busy")
        j.faults = {("stop", "socket"): "refuse"}
        out, why = grant()
        self.assertIn("沒有通到 new 的容器", why)
        self.assertIn("剛才開的入口沒有確認關閉", out)
        self.two_is_untouched_but_for_setup()

    def two_is_untouched_but_for_setup(self):
        """開通時會重寫單元檔（daemon-reload），其他同上。"""
        self.jump.ran = [x for x in self.jump.ran if x != "systemctl daemon-reload"]
        self.two_is_untouched()

    def test_changed_port(self):
        """容器埠換了：新的入口開通，舊的入口沒有確認關閉時說出來，檢查設定還找得到它、可以關掉。"""
        for faults, said in (({"kill": "all"}, "他原來的登入沒有確認中斷：從 "),
                             ({("stop", "socket"): "refuse"}, "他原來的入口沒有確認關閉：tp-entry@24222.socket 還在執行")):
            j, c = self.new()
            st = c.load_state()
            u = st["users"]["one"]
            data = dict(name="one", key=u["key"], port=2230, hostkey=key(), user="dev")
            j.faults = faults
            with patch.object(c, "tunnel_probe", return_value="ok"), patch.object(c, "tunnel_wait", return_value="ok"), self.clock(), \
                    patch.object(c, "entry_free", lambda p: f"tp-entry@{p}.socket" not in j.active), patch.object(c, "show_access"):
                out, why = j.call(lambda: c.grant_direct(st, "one", u, data, 24230), "y", "y")
            self.assertIsNone(why, out)
            self.assertIn(said, out)
        self.assertEqual(c.load_state()["users"]["one"]["entry"], 24230)
        self.assertEqual({x["name"] for x in j.logins}, {"two"})           # 原來的登入還開得了舊的埠：以後給別人用的話，會連到別人的容器
        self.assertEqual(c.entry_owners(), {A: "one", B: "two", 24230: "one"})
        j.faults = {}
        keys = j.path("/etc/ssh/tp-relay/authorized_keys")
        keys.rename(keys.with_suffix(".away"))
        out, why = j.call(lambda: c.leftovers(c.load_state()), "y")          # 金鑰清單不見了：記錄裡的同事不算以前留下的
        keys.with_suffix(".away").rename(keys)
        self.assertIsNone(why, out)
        self.assertNotIn("金鑰已經撤銷了", out)
        self.assertIn(f"✓ 入口 127.0.0.1:{A} 已經關閉", out)
        self.assertEqual(c.entry_owners(), {B: "two", 24230: "one"})
        self.two_is_untouched_but_for_setup()

    def test_leftovers_of_older_versions(self):
        """舊版說已經移除、其實沒有停掉的入口，和金鑰撤銷了還連著的登入：檢查設定找得到，問過才關；沒有這種情形時不問。"""
        j, c = self.jump, self.jump.m
        look = lambda *a: j.call(lambda: c.leftovers(c.load_state()), *a)
        self.assertEqual(look(), ("", None))
        st = c.load_state()                             # R2.3.4 停不下來時留下的樣子：記錄、設定檔和金鑰都沒了
        st["users"].pop("one")
        c.save_state(st)
        j.path(f"/etc/tp-entry/{A}.env").unlink()
        j.call(lambda: c.relay("remove", "one"))
        for faults in ({("stop", "socket"): "silent"}, {}):
            j.faults, held = faults, len(j.logins)
            out, why = look("n", "n")
            self.assertEqual((why, len(j.logins), f"tp-entry@{A}.socket" in j.active), (None, held, True))
            self.assertIn(f"入口 127.0.0.1:{A} 沒有分給任何同事", out)
        self.assertIn("有 2 條", out)
        out, why = look("y", "y")
        self.assertIsNone(why, out)
        self.assertIn(f"✓ 入口 127.0.0.1:{A} 已經關閉", out)
        self.assertEqual({x["name"] for x in j.logins}, {"two"})
        self.assertEqual(look(), ("", None))
        self.two_is_untouched_but_for_setup()
        real = c.run
        for broken in ("list-units", "ps", "ss"):       # 有一樣查不到，就不能當成沒有
            with patch.object(c, "run", lambda cmd, **kw: done(cmd, 1) if broken in cmd else real(cmd, **kw)):
                self.assertIn("沒有查完有沒有以前留下的入口和登入：查不到", look()[0])

    def test_leftover_with_one_trace(self):
        """以前留下的入口只剩一個痕跡也找得到：開機時啟動的連結（現在沒有在執行）、正在執行的單元（開機時不會啟動），或它的設定檔。"""
        for only in ("at boot", "running", "settings"):
            with self.subTest(only=only):
                j, c = self.new()
                st = c.load_state()
                st["users"].pop("one")
                c.save_state(st)
                j.call(lambda: c.relay("remove", "one"))
                j.logins = [x for x in j.logins if x["name"] == "two"]
                if only != "settings":
                    j.path(f"/etc/tp-entry/{A}.env").unlink()
                if only != "running":
                    j.active -= {f"tp-entry@{A}.socket", f"tp-entry@{A}.service"}
                if only != "at boot":
                    j.wants(f"tp-entry@{A}.socket").unlink()
                with patch.object(c, "direct_check"):
                    out, why = j.call(lambda: c.jp_check(c.load_state()), "y")       # 整個「檢查設定」
                self.assertIsNone(why, out)
                self.assertIn(f"✓ 入口 127.0.0.1:{A} 已經關閉", out)
                self.assertFalse(j.wants(f"tp-entry@{A}.socket").is_symlink() or [x for x in j.active if str(A) in x]
                                 or j.path(f"/etc/tp-entry/{A}.env").exists())
                self.two_is_untouched()

    def test_not_left_over(self):
        """檢查設定不會拿來問的：查不到金鑰的登入（可能是任何人的），和移除還沒有做完的人的登入（由「移除同事」接著做）。"""
        j, c = self.jump, self.jump.m
        look = lambda *a: j.call(lambda: c.leftovers(c.load_state()), *a)
        j.login("two", key(), B, 3025, 50025, channel=False, logged=False)
        self.assertEqual(look(), ("", None))
        j.logins.pop()
        st = c.load_state()                             # 記錄裡的金鑰和 tp-relay 登記的不同（手動改過）；登入用的是登記的那一把
        st["users"]["one"]["key"] = c.ssh_key(key())
        c.save_state(st)
        j.faults = {"kill": "all"}
        with self.clock():
            out, why = self.remove()
        self.assertIn("（PID 3003）結束不了", out)
        self.assertEqual(look(), ("", None))
        j.faults = {}
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_name_only_in_key_list(self):
        """記錄裡沒有、只登記在 tp-relay 的（記錄不見了）：從登記的目的地找到他的入口，一樣移除；別人的入口不會算進來。"""
        j, c = self.jump, self.jump.m
        st = c.load_state()
        st["users"].pop("one")
        c.save_state(st)
        self.is_gone(*self.remove())
        self.two_is_untouched()
        for only in ("registered", "settings"):         # 只剩一個線索時也找得到：登記的目的地，或入口的設定檔（開通到一半中斷時會這樣）
            with self.subTest(only=only):
                j, c = self.new()
                st = c.load_state()
                st["users"].pop("one")
                c.save_state(st)
                if only == "registered":
                    j.path(f"/etc/tp-entry/{A}.env").unlink()
                else:
                    self.assertIsNone(j.call(lambda: c.relay("remove", "one"))[1])
                    j.logins = [x for x in j.logins if x["pid"] != "3003"]      # 金鑰沒有登記了：閒著的那條認不出是他的
                self.is_gone(*self.remove())
                self.two_is_untouched()
        j, c = self.new()                               # 登記的目的地指到 two 的入口：不能關掉 two 的
        st = c.load_state()
        st["users"].pop("one")
        c.save_state(st)
        keys = j.path("/etc/ssh/tp-relay/authorized_keys")
        keys.write_text(keys.read_text().replace(f'127.0.0.1:{A}"', f'127.0.0.1:{B}"'))
        j.path(f"/etc/tp-entry/{A}.env").unlink()
        self.remove()
        self.assertEqual(j.keys(), ["two"])
        self.two_is_untouched()
        for dest in ("127.0.0.1:22", f"192.0.2.20:{A}"):        # 登記的目的地不是入口的埠，或在別台機器：不當成他的入口
            with self.subTest(dest=dest):
                j, c = self.new()
                st = c.load_state()
                st["users"].pop("one")
                c.save_state(st)
                keys = j.path("/etc/ssh/tp-relay/authorized_keys")
                keys.write_text(keys.read_text().replace(f'127.0.0.1:{A}"', f'{dest}"'))
                j.path(f"/etc/tp-entry/{A}.env").unlink()
                out, why = self.remove()
                self.assertIsNone(why, out)
                self.assertIn("✓ 個人入口：沒有開通過", out)
                self.assertIn(f"tp-entry@{A}.socket", j.active)
                self.assertFalse([x for x in j.ran if "tp-entry@22." in x])
                self.assertIn(f"入口 127.0.0.1:{A} 沒有分給任何同事", j.call(lambda: c.leftovers(c.load_state()), "n")[0])

    def test_other_one_not_in_the_record(self):
        """two 只登記在 tp-relay，這台的記錄裡沒有（記錄不見了）：仍然認得出那是別人的登入，不動它，one 照常移除完。"""
        j, c = self.jump, self.jump.m
        st = c.load_state()
        st["users"].pop("two")
        c.save_state(st)
        self.two = self.of_two()
        self.is_gone(*self.remove())
        self.two_is_untouched()
        look = j.call(lambda: c.leftovers(c.load_state()))
        self.assertEqual(look, ("", None))              # 檢查設定也不會拿他的入口和登入來問要不要關
        self.two_is_untouched()

    def test_no_entry_yet(self):
        """登記了還沒開通的同事：沒有入口，一樣能移除乾淨。"""
        j, c = self.jump, self.jump.m
        st = c.load_state()
        st["users"]["late"] = {"key": c.ssh_key(key()), "path": "direct"}
        c.save_state(st)
        out, why = self.remove("late")
        self.assertIsNone(why, out)
        self.assertIn("✓ 個人入口：沒有開通過", out)
        self.assertEqual(sorted(c.load_state()["users"]), ["one", "two"])
        self.assertEqual(len(j.logins), 4)
        self.two_is_untouched()

    def test_cannot_save(self):
        """記不下進度（磁碟滿了）：什麼都還沒有做。"""
        j, c = self.jump, self.jump.m
        with patch.object(c, "save_state", side_effect=OSError(28, "No space left on device")):
            out, why = self.remove()
        self.assertIn("什麼都還沒有做", why)
        self.assertEqual((sorted(j.keys()), len(j.logins), f"tp-entry@{A}.socket" in j.active), (["one", "two"], 4, True))
        st = c.load_state()
        st["users"].pop("two")                          # 選單還開著：之後做別的事再存檔時，one 不能變成移除未完成，也不能多出沒有的人
        before = json.dumps(st)
        with patch.object(c, "save_state", side_effect=OSError(28, "No space left on device")):
            for name in ("one", "two"):
                self.assertIn("什麼都還沒有做", j.call(lambda: c.jp_remove(st), name, "y")[1])
        self.assertEqual(json.dumps(st), before)
        save, times = c.save_state, []

        def last(st):                               # 都做完了，最後的結果卻寫不進去：照實說，記錄還是移除未完成
            times.append(1)
            if len(times) == 2:
                raise OSError(28, "No space left on device")
            save(st)
        with patch.object(c, "save_state", last):
            st = c.load_state()
            out, why = j.call(lambda: c.jp_remove(st), "one", "y")
        self.assertEqual([n for n, _ in c.removing(st)], ["one"])       # 選單還開著：之後做別的事再存檔，這筆記錄也還在
        self.assertIn("one 還沒有完全移除", why)
        self.assertEqual(self.results(out), [True, True, True, False])
        self.assertIn("這次的結果記不下來（[Errno 28] No space left on device）", out)
        self.assertTrue(c.load_state()["users"]["one"]["removing"])
        self.is_gone(*self.remove())
        self.two_is_untouched()

    def test_stop_before_unit_files_go(self):
        """移除直連或整台：有入口沒停掉就停在這裡，不刪單元檔，也不說移除完成。"""
        j, c = self.jump, self.jump.m
        j.faults = {("stop", "service"): "refuse"}
        out, why = j.call(c.remove_entries)
        self.assertIn("入口沒有都確認關閉", why)
        self.assertTrue(all(j.path(f"/etc/systemd/system/{u}").exists() for u in c.ENTRY_UNITS))
        j.faults = {}
        self.assertIsNone(j.call(c.remove_entries)[1])
        self.assertEqual([x for x in list(j.active) + list(tree(j.root/"etc")) if "tp-entry" in x], [])
        j, c = self.new()                       # one 換回 Switch 以後，入口的單元停著、設定檔還在，那個埠是他的通道在用：不擋
        j.active -= {f"tp-entry@{A}.socket", f"tp-entry@{A}.service"}
        j.wants(f"tp-entry@{A}.socket").unlink()
        with patch.object(c, "entry_closed", lambda p: p != A):
            self.assertIsNone(j.call(c.remove_entries)[1])
        self.assertEqual([x for x in list(j.active) + list(tree(j.root/"etc")) if "tp-entry" in x], [])
        j, c = self.new(switch=True, path=None)
        unit = j.path(f"/etc/systemd/system/{c.TUNNEL_UNIT}")
        unit.write_text("[Unit]\n")
        j.faults = {("disable", "tunnel"): "refuse"}
        out, why = j.call(lambda: c.remove_tunnels(["one", "two"]))
        self.assertRegex(why, "通道沒有都確認停掉.*tp-tunnel@one.service.*tp-tunnel@two.service")
        self.assertTrue(unit.exists())
        j.faults = {("stop", "tunnel"): "refuse"}
        out, why = j.call(lambda: c.remove_tunnels([]))         # 這台沒有記錄的通道停不掉，也不能說都停了
        self.assertIn("通道沒有都確認停掉，所以沒有刪除單元檔：systemctl stop 結束碼 1", why)
        self.assertTrue(unit.exists())
        j.faults = {}
        self.assertIsNone(j.call(lambda: c.remove_tunnels(["one", "two"]))[1])
        self.assertEqual([x for x in list(j.active) + list(tree(j.root/"etc")) if "tp-tunnel@" in x], [])

    def test_repair_and_move(self):
        """修復入口、換路線：原來的停不下來時不說修好了、不說換好了。"""
        j, c = self.jump, self.jump.m
        st = c.load_state()
        j.path(f"/etc/tp-entry/{A}.env").write_text("# edited\n")
        j.faults = {("stop", "service"): "refuse"}
        with patch.object(c, "tunnel_probe", return_value="ok"), patch.object(c, "entry_free", lambda p: p < 26000), \
                patch.object(c, "direct_not_effective", return_value=[]), patch.object(c, "direct_state"), \
                patch.object(c, "direct_conf_text", return_value=None), patch.object(c, "direct_keys_text", return_value=None):
            out, why = j.call(lambda: c.direct_check(st, {k["name"]: k for k in c.relay_keys()}), "y")
        self.assertIsNone(why, out)
        self.assertIn("one：原來的入口停不下來，沒有重新啟動", out)
        self.assertNotIn("✓ one：入口", out)
        self.assertIn("✓ two：入口", out)
        j, c = self.new(switch=True)
        st = c.load_state()
        j.faults, saved = {("stop", "socket"): "silent"}, json.dumps(st, sort_keys=True)
        with patch.object(c, "tunnel_probe", return_value="ok"), patch.object(c, "tunnel_pub", return_value=key()), \
                patch.object(c, "keyscan", lambda *a: [st["switch"]["hostkey"]]), patch.object(c, "tunnel_start") as started:
            out, why = j.call(lambda: c.jp_move(st), "one", "y")
        self.assertIn("one 沒有換路線", why)
        self.assertRegex(out, rf"！tp-entry@{A}\.socket 還在執行[\s\S]*原本的路線沒有確認停掉（上面有原因）")
        self.assertFalse(started.called)
        self.assertEqual(json.dumps(c.load_state(), sort_keys=True), saved)
        self.two_is_untouched_but_for_setup()


if __name__ == "__main__":
    unittest.main()
