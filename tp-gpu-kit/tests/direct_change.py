#!/usr/bin/env python3
"""直連：換設定、換金鑰、換新版的服務，連不上時自動換回原來的（R2.3.2 起，host/tp-direct-change.py）。
真的 ssh 和 sshd 的演練在 direct_undo.py。

The real script and the real program run against a simulated systemd, simulated jump hosts and a simulated clock, so
every moment can be tried: a crash or a power cut before each single step, and each single request that systemd does not
accept, or accepts without answering (R2.3.3). No root, no real service."""
import contextlib
import errno
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import random
import re
import shutil
import stat
import subprocess
import types
import unittest
from unittest.mock import patch

if os.getuid() == 0 or not __debug__:
    raise RuntimeError("Use an isolated non-root Linux account without -O")
spec = importlib.util.spec_from_file_location("direct", Path(__file__).with_name("direct.py"))
direct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(direct)
support, load, done, EGRESS, JUMP, KIT = direct.support, direct.load, direct.done, direct.EGRESS, direct.JUMP, direct.KIT
KINDS = ("users", "admin")
LINKS = tuple(f"tp-direct@{k}.service" for k in KINDS)
CHANGE = "tp-direct-change.service"
OTHER = "100.64.3.99"
TP = 990                # 帳號 tp-direct 的 uid、gid（測試時不是 root，擁有者記在檔案的 xattr 裡）
HOWS = ("killed", "power cut", "shutdown")
DEAF = ("refused", "late", "hung", "lost", "deaf")      # 要求 systemd 做的事沒有成功
FAULTS = ("disk full", *DEAF)                   # 程式沒有停掉，是這台出了問題（見 World.run）
A_GONE = ("old dies", "drops", "old dead", "replaced")      # 換的時候，原來的跳板機也連不上（見 stories）
STANDARD = ["admin.conf", "admin.key", "known_hosts", "last.json", "users.conf", "users.key"]
UNIT = "/etc/systemd/system/tp-direct@.service"
# 設定過以後哪些檔案不能用了（寫法見 lose）。前一組補得回來；LOST_KEYS 的私鑰補不回來
DAMAGE = {"users.conf": ["users.conf"], "admin.conf": ["admin.conf"], "known_hosts": ["known_hosts"], "service": [UNIT],
          "both settings": ["users.conf", "admin.conf"], "all but the keys": ["users.conf", "admin.conf", "known_hosts", UNIT],
          "half of users.conf": ["~users.conf"], "half of admin.conf": ["~admin.conf"], "half of known_hosts": ["~known_hosts"],
          "half of the service": ["~" + UNIT], "a mistake in users.conf": ["? users.conf"], "a mistake in admin.conf": ["? admin.conf"],
          "a line of admin.conf": ["-IdentityFile admin.conf"], "another line of users.conf": ["-UserKnownHostsFile users.conf"],
          "users.conf put back by root": ["!0:0:640 users.conf"], "admin.conf only for root": ["!0:990:600 admin.conf"],
          "known_hosts only for root": ["!0:0:600 known_hosts"], "users.key put back by root": ["!0:0:600 users.key"],
          "admin.key open to others": ["!990:990:640 admin.key"], "the folder": ["!0:0:750 /etc/tp-direct/"],
          "all kinds": ["admin.conf", "? users.conf", "!0:0:640 known_hosts", "!0:0:600 admin.key"]}
# 檔案都在、ssh 也讀得懂，但是指到別的地方，斷線以後連不回來（R2.3.4 起）。前三個是 R2.3.3 獨立複審回報的
NO_KEY, WRONG_KEY, WRONG_HOST = ["=/admin.key>/gone.key admin.conf"], ["=/admin.key>/users.key admin.conf"], ["*known_hosts"]
ASTRAY = {"a key that is not there": NO_KEY, "the key of the other connection": WRONG_KEY, "another host key": WRONG_HOST,
          "users.conf with the other key": ["=/users.key>/admin.key users.conf"],
          "a second key": ["=IdentitiesOnly yes>identityfile /etc/tp-direct/other.key admin.conf"],
          "another known_hosts": ["=/known_hosts>/known_hosts.old users.conf"],
          "another alias": ["=HostKeyAlias tp-jump>HostKeyAlias jump admin.conf"],
          "new host keys accepted": ["=StrictHostKeyChecking yes>StrictHostKeyChecking accept-new users.conf"],
          "host keys from elsewhere": ["=GlobalKnownHostsFile /dev/null>GlobalKnownHostsFile /etc/ssh/ssh_known_hosts admin.conf"],
          "another name in known_hosts": ["=tp-jump>jump known_hosts"], "ports that may fail": ["=ExitOnForwardFailure yes>ExitOnForwardFailure no users.conf"],
          "another address": [f"=HostName {JUMP}>HostName {OTHER} admin.conf"],
          "another SSH port": ["=Port 22>Port 2200 users.conf"], "another account": ["=User tp-direct>User tp-other admin.conf"],
          "another container": ["=172.31.251.2:2230>172.31.251.2:2231 users.conf"],
          "another port on the jump host": ["=127.0.0.1:26230>127.0.0.1:26330 users.conf"],
          "not this host's sshd": ["=127.0.0.1:22>127.0.0.1:2200 admin.conf"],
          "a service that may not connect": [f"=IPAddressAllow={JUMP}>IPAddressAllow={OTHER} {UNIT}"],
          "a service with other settings": [f"=-F /etc/tp-direct/%i.conf>-F /etc/tp-direct/%i.old {UNIT}"]}
# 這幾個和別的檔案沒有矛盾，只有和記下的直連碼比才看得出來
ONLY_THE_RECORD = {"another host key": WRONG_HOST, "the administrators' port": ["=127.0.0.1:26022>127.0.0.1:26023 admin.conf"],
                   "another jump host": [*(f"=HostName {JUMP}>HostName {OTHER} {x}" for x in ("users.conf", "admin.conf")),
                                         f"=IPAddressAllow={JUMP}>IPAddressAllow={OTHER} {UNIT}", "*known_hosts"]}
WHY = {"": "不見了", "~": "不完整", "-": "不完整", "?": "ssh 讀不懂（line", "!": "擁有者或權限不對", "=": "內容不對，",
       "*": "主機金鑰和這台記下的直連碼不同，", "@": "是另一條連線的"}
LOST_KEYS = {"users.key": ["users.key"], "admin.key": ["admin.key"], "both keys": ["users.key", "admin.key"], "half of users.key": ["~users.key"],
             "admin.key is users.key": ["@users.key admin.key"], "each has the other's key": ["@admin.key users.key", "@users.key admin.key"]}


class Killed(BaseException):
    """The program is gone at this moment (kill -9, or the machine lost power)."""


class Paused(BaseException):
    """The simulated time given to the program is over; it would go on waiting."""


class Jump:
    """一台跳板機的 sshd：主機金鑰、接受哪兩把金鑰、哪些埠被誰佔用。"""

    def __init__(self, hostkey, keys=None):
        self.hostkey, self.keys, self.up = hostkey, dict(keys or {}), True
        self.ports, self.refusals, self.logins = {}, 0, 0
        self.lasts = None       # 每條連線連上幾秒以後就斷掉


class Unit:
    def __init__(self):
        self.state, self.enter, self.due, self.step, self.ports, self.jump, self.used = "inactive", 0.0, None, None, [], None, None
        self.run = ""           # InvocationID：每次真的啟動時換一個；等著重試時還是上一次的


class World:
    """systemd、時間和跳板機。服務真的照單元檔和設定檔連線：位址、IPAddressAllow、主機金鑰、私鑰、埠都看。"""

    def __init__(self, root):
        self.root, self.now, self.boots = Path(root), 100.0, 1
        self.jumps, self.units, self.loaded, self.messages, self.calls, self.events = {}, {}, {}, [], [], []
        self.pubs, self.steps, self.stop_at, self.limit, self.watch = {}, 0, None, None, lambda: None
        self.silent = False     # systemctl 沒有回應
        self.faults, self.trouble = {}, None    # 程式做到第幾步時這台出什麼問題（FAULTS）：見 step、reply
        self.fault = lambda args: None      # 也可以指定哪些 systemctl 要求會出問題
        self.deaf = 0           # systemd 不接受任何要求，到這個時間為止
        self.nameless = False   # systemctl show 沒有 InvocationID
        self.torn = False       # 這個測試弄丟了設定檔：服務啟動時讀不到，算連不上（平常不應該發生，直接當成錯誤）
        self.blind = False      # ss 看不出連著哪一台
        self.fds = (3, 5)       # ssh 的連線的編號：到跳板機的，和轉送進來以後再連出去的
        self.runs, self.needless = 0, []    # needless：重新啟動了本來就用著現在這組設定、連著的連線：(時間, 服務)
        self.full = 0           # 磁碟滿了，到這個時間為止
        self.ups = []           # 每一次連上：(時間, 服務)
        self.trace, self.changed, self.how, self.down = None, True, "killed", False
        boot = self.path("/proc/sys/kernel/random/boot_id")
        boot.parent.mkdir(parents=True, exist_ok=True)
        boot.write_text("boot-1\n")
        self.program = None

    def path(self, p):
        return self.root/str(p).lstrip("/")

    # -- 時間 --

    def at(self, seconds, action):
        """seconds 秒以後發生的事（跳板機的管理員做了什麼、線路斷了）。"""
        self.events.append((self.now + seconds, action))

    def advance(self, to):
        while True:
            due = [(u.due, 1, n) for n, u in self.units.items() if u.due is not None] + [(t, 0, a) for t, a in self.events]
            due = [x for x in due if x[0] <= to]
            if not due:
                break
            when, unit, what = min(due, key=lambda x: x[:2])
            self.now = max(self.now, when)
            if unit:
                self.tick(what)
            else:
                self.events = [x for x in self.events if x[1] is not what]
                what()
        self.now = max(self.now, to)

    def sleep(self, seconds):
        if self.down:
            raise Killed
        if self.limit is not None and self.now + seconds > self.limit:
            raise Paused
        self.advance(self.now + seconds)
        self.check()

    def check(self):
        """檢查隨時都要成立的條件；上次檢查以後什麼都沒有變的話不用再看一次。"""
        if self.changed and not self.down:
            self.watch()
            self.changed = False

    # -- 檔案的擁有者 --

    def owner(self, path):
        """(uid, gid)：程式寫的檔案照它 fchown 的；gpu-side.py 放的照 test_request_owners、direct_write 查過的。"""
        try:
            return tuple(map(int, os.getxattr(path, "user.tp-owner").split(b":")))
        except OSError:
            name = os.path.basename(path)
            return (TP, TP) if ".key" in name else (0, 0) if name.startswith("unit") or name.endswith(".service") else (0, TP)

    def readable(self, path):
        """帳號 tp-direct 讀得到這個檔案（或進得了這個資料夾），別的一般帳號讀不到。"""
        mode, (uid, gid) = stat.S_IMODE(path.stat().st_mode), self.owner(path)
        assert mode & 0o007 == 0, (path, oct(mode))
        return bool(uid == TP and mode & 0o400 or gid == TP and mode & 0o040)

    # -- 連線 --

    def pub(self, path):
        data = path.read_bytes()
        if data not in self.pubs:
            r = subprocess.run(["ssh-keygen", "-y", "-f", str(path)], capture_output=True, text=True, check=True)
            self.pubs[data] = " ".join(r.stdout.split()[:2])
        return self.pubs[data]

    def settings(self, name, text=None):
        """這個服務現在啟動的話用的設定：單元檔、設定檔和它們指到的檔案。"""
        template, kind = re.fullmatch(r"(tp-direct(?:-try)?@)(\w+)\.service", name).groups()
        text = self.loaded[template + ".service"] if text is None else text
        path = self.path(re.search(r"^ExecStart=/usr/bin/ssh -F (\S+) -f -N -y tp-jump$", text, re.M)[1].replace("%i", kind))
        conf = path.read_text()
        if self.torn:
            subprocess.run(["ssh", "-G", "-F", str(path), "tp-jump"], capture_output=True, check=True)

        def get(key):
            return re.findall(rf"^  {key} (.*)$", conf, re.M)
        key, hosts = Path(get("IdentityFile")[0]), Path(get("UserKnownHostsFile")[0])
        for p in {path, path.parent, hosts, hosts.parent, key}:
            mode, owner = stat.S_IMODE(p.stat().st_mode), self.owner(p)
            if not self.readable(p) or p == key and (mode, owner) != (0o600, (TP, TP)):
                raise PermissionError(errno.EACCES, f"Can't open user config file: Permission denied ({owner}, {mode:o})", str(p))
        return dict(host=get("HostName")[0], port=int(get("Port")[0]), pub=self.pub(key), kind=kind,
                    hostkey=hosts.read_text().removeprefix(get("HostKeyAlias")[0] + " ").strip(),
                    listen=[int(x.split()[0].rsplit(":", 1)[1]) for x in get("RemoteForward")],
                    to=[x.split()[1] for x in get("RemoteForward")],
                    allowed=re.search(r"^IPAddressAllow=(.*)$", text, re.M)[1].split())

    def outcome(self, name, s=None):
        """這次連線的結果：(幾秒後, 訊息或 None 表示連上, 設定)。"""
        s = s or self.settings(name)
        jump = self.jumps.get((s["host"], s["port"]))
        if s["host"] not in s["allowed"] or jump is None or not jump.up:
            return 15, f"error: ssh: connect to host {s['host']} port {s['port']}: Connection timed out", s
        if jump.hostkey != s["hostkey"]:
            return 1, "fatal: Host key verification failed.", s
        if s["pub"] not in jump.keys.values():
            jump.refusals += 1                          # MaxAuthTries 1 的 sshd 是第一種；兩種 ssh 都會寫
            return 1, (f"error: Received disconnect from {s['host']} port {s['port']}:2: Too many authentication failures\n"
                       f"Disconnected from {s['host']} port {s['port']}" if jump.refusals % 2 == 0 else
                       f"fatal: tp-direct@{s['host']}: Permission denied (publickey)."), s
        # 另一條連線的金鑰登入得了，但是不准開這一條的埠（permitlisten），看起來和埠被佔用一樣
        taken = [p for p in s["listen"] if jump.ports.get(p) not in (None, name) or jump.keys.get(s["kind"]) != s["pub"]]
        if taken:
            return 1, f"fatal: Error: remote port forwarding failed for listen port {taken[0]}", s
        return 1, None, s

    def start(self, name):
        u = self.units.setdefault(name, Unit())
        self.halt(name)
        self.runs += 1
        u.run = f"{self.runs:032x}"
        try:
            delay, message, s = self.outcome(name)
        except (OSError, IndexError, subprocess.CalledProcessError) as e:
            if not self.torn:
                raise
            delay, message, s = 1, f"fatal: {e}", None
        u.state, u.due, u.step = "activating", self.now + delay, ("result", message, s)

    def halt(self, name):
        """ssh 結束：跳板機馬上放掉它的埠。"""
        u, self.changed = self.units.setdefault(name, Unit()), True
        for p in u.ports:
            if u.jump.ports.get(p) == name:
                del u.jump.ports[p]
        u.state, u.due, u.step, u.ports, u.used = "inactive", None, None, [], None

    def tick(self, name):
        u, self.changed = self.units[name], True
        if u.step == "again":
            return self.start(name)
        _, message, s = u.step
        if message is None:                     # 登入到一半時跳板機變了（關掉、換了金鑰）
            message = self.outcome(name, s)[1]
        self.messages.append((self.now, name, f"Starting {name} - tp GPU: direct SSH connection to the jump host..."))
        if message is None:
            jump = self.jumps[(s["host"], s["port"])]
            jump.logins += 1
            u.state, u.enter, u.due, u.step, u.jump, u.ports, u.used = "active", self.now, None, None, jump, s["listen"], s
            jump.ports.update({p: name for p in s["listen"]})
            self.messages.append((self.now, name, f"Started {name} - tp GPU: direct SSH connection to the jump host."))
            self.ups.append((self.now, name))
            if jump.lasts:
                self.at(jump.lasts, lambda at=self.now: u.state == "active" and u.enter == at and self.drop(name))
            return None
        for x in (message.splitlines()
                  + [f"{name}: Control process exited, code=exited, status=255/EXCEPTION", f"{name}: Failed with result 'exit-code'.",
                     f"Failed to start {name} - tp GPU: direct SSH connection to the jump host."]):
            self.messages.append((self.now, name, x))
        return self.drop(name)

    def drop(self, name):
        """斷線了。照 systemd 現在讀到的單元檔決定要不要重試：單元檔不見了、又重新讀取過的話，就不會再啟動。"""
        self.halt(name)
        u, text = self.units[name], self.loaded.get(re.sub(r"@.*(?=\.)", "@", name), "")
        u.state, u.due, u.step = ("activating", self.now + 10, "again") if "\nRestart=always\n" in text else ("failed", None, None)

    def kick(self, jump, message="Connection to the jump closed."):
        """跳板機中斷了所有直連（換金鑰，或它關掉了）。"""
        for name, u in list(self.units.items()):
            if u.state == "active" and u.jump is jump:
                self.messages.append((self.now, name, message))
                self.drop(name)

    def switch_off(self, jump):
        jump.up = False
        self.kick(jump, "Timeout, server not responding.")

    def up(self):
        return [k for k, n in zip(KINDS, LINKS) if n in self.units and self.units[n].state == "active"]

    def where(self):
        """兩條連線真正連著的是哪一台；沒有連著的是 None。"""
        return [self.units[n].jump if n in self.units and self.units[n].state == "active" else None for n in LINKS]

    def pid(self, name):
        u = self.units.get(name, Unit())
        return 1000 + int(u.run, 16) if u.state == "active" else 0

    def sockets(self):
        """ss -Htnp state established：連到跳板機的（ssh 最先開的），和從跳板機轉送進來、再連到 VM 或這台 sshd 的。"""
        rows = []
        for n in LINKS:
            if self.pid(n) and not self.blind:
                s = self.units[n].used
                rows += [f"0      0      192.168.50.4:50{fd}  {x}  users:((\"ssh\",pid={self.pid(n)},fd={fd}))"
                         for fd, x in ((self.fds[1], s["to"][0]), (self.fds[0], f"{s['host']}:{s['port']}"))]
        return "".join(x + "\n" for x in rows)

    # -- systemd --

    def wants(self, name):
        return self.path("/etc/systemd/system/multi-user.target.wants")/name

    def reload(self):
        self.loaded = {p.name: p.read_text() for p in self.path("/etc/systemd/system").glob("tp-direct*.service")}

    def reboot(self):
        """停電再開機：啟用的服務照磁碟上的檔案啟動。斷電時連線沒有好好結束，跳板機 30 秒後才放掉它的埠。"""
        for name in list(self.units):
            jump, ports = self.units[name].jump, self.units[name].ports
            self.halt(name)
            self.units[name].run = ""
            if ports and jump.up:
                jump.ports.update({p: "stale" for p in ports})
                self.at(30, lambda jump=jump, ports=ports: [jump.ports.pop(p) for p in ports if jump.ports.get(p) == "stale"])
        self.full = max(0, self.full - self.now + 30) if self.full > self.now else self.full and 1     # 磁碟還是滿的；systemd 重新來過
        self.boots, self.now, self.events = self.boots + 1, 30.0, [(max(30.0, t - self.now + 30), a) for t, a in self.events]
        self.deaf = 0
        self.messages = []
        self.path("/proc/sys/kernel/random/boot_id").write_text(f"boot-{self.boots}\n")
        self.reload()
        self.down = False
        for name in LINKS:
            if self.wants(name).is_symlink():       # 和 tp-direct-change 同時啟動：它第一次看的時候可能還沒開始連
                self.units[name].due, self.units[name].step = self.now + 0.5, "again"

    def due(self):
        """tp-direct-change.service 的 ConditionPathExists。"""
        d = self.path("/etc/tp-direct")
        return (d/"request").is_dir() or (d/"change.json").exists()

    def command(self, cmd):
        """腳本和程式執行的 systemctl、journalctl。"""
        name, args = os.path.basename(cmd[0]), [str(x) for x in cmd[1:]]
        if name == "journalctl":
            unit, since = args[args.index("-u") + 1], 0.0
            if "--since" in args:
                since = float(args[args.index("--since") + 1].removeprefix("@")) - self.epoch(0)
            return done(cmd, 0, "".join(m + "\n" for t, u, m in self.messages if u == unit and t >= since - 1e-3))
        assert name == "systemctl", cmd
        verb, units = args[0], [x for x in args[1:] if not x.startswith("-")]
        if self.silent:
            return done(cmd, 1, "", "Failed to get properties: Connection timed out")
        if verb == "show":
            out = []
            for n in units[1:]:             # 第一個是 -p 的值
                u = self.units.get(n, Unit())
                out.append(f"Id={n}\nActiveState={u.state}\nActiveEnterTimestampMonotonic={int(u.enter * 1e6)}\n"
                           + ("" if self.nameless else f"InvocationID={u.run}\n") + f"MainPID={self.pid(n)}\n")
            return done(cmd, 0, "\n".join(out))
        if verb == "is-active":
            return done(cmd, 0 if units[-1] in self.units and self.units[units[-1]].state == "active" else 3)
        if verb == "daemon-reload":
            self.reload()
        if self.down and verb in ("start", "restart"):
            return done(cmd, 1, "", "Transaction for this unit is destructive (shutdown.target has 'start' job queued).")
        for n in units:
            file = re.sub(r"@.*(?=\.)", "@", n)          # enable 看的是磁碟上的檔案，其他的看 systemd 讀到的
            if verb in ("start", "restart") and file not in self.loaded or verb == "enable" and not self.path(f"/etc/systemd/system/{file}").exists():
                return done(cmd, 5, "", f"Unit {n} not found.")
            if verb == "enable":
                self.wants(n).parent.mkdir(parents=True, exist_ok=True)
                self.wants(n).unlink(missing_ok=True)
                self.wants(n).symlink_to("/etc/systemd/system/" + re.sub(r"@.*(?=\.)", "@", n))
            elif verb == "disable":
                self.wants(n).unlink(missing_ok=True)
            if verb == "start" and n in self.units and self.units[n].state == "active":
                continue                                # 連著的不受影響
            if verb in ("start", "restart") and "--no-block" in args:
                u = self.units.setdefault(n, Unit())    # systemd 晚一點才做：在那之前看到的還是原來連著的樣子
                if u.state == "active" and not self.torn and self.same(u.used, self.settings(n)):
                    self.needless.append((self.now, n))
                u.due, u.step = self.now + 0.05, "again"
            elif verb in ("start", "restart"):
                self.start(n)
                self.advance(self.units[n].due)         # 等第一次的結果
                if self.units[n].state != "active":
                    return done(cmd, 1, "", f"Job for {n} failed.")
            elif verb == "stop" or verb == "disable" and "--now" in args:
                for x in [x for x in self.units if re.fullmatch(re.escape(n).replace(r"\*", ".*"), x)]:
                    self.halt(x)
                    if not self.wants(x).is_symlink():      # 沒有啟用的，停掉以後 systemd 就不再記得它
                        self.units[x].run = ""
        return done(cmd)

    @staticmethod
    def same(a, b):
        return all(a[k] == b[k] for k in ("host", "port", "pub", "hostkey", "listen"))

    def reply(self, cmd, limit):
        """回答程式的指令。出問題的方式：refused：systemd 沒有接受；late：照做了，可是沒有回答；hung：沒有回答，也沒有做；
        lost：說接受了，卻沒有做（排好的工作後來被取消），只有不等結果的要求（--no-block）會這樣；deaf：90 秒內都不接受。"""
        args = [str(x) for x in cmd[1:]]
        how, self.trouble = self.trouble or self.fault(args), None
        if os.path.basename(cmd[0]) != "systemctl":
            how = None
        elif self.now < self.deaf and args[0] in ("start", "restart", "stop", "enable", "daemon-reload"):
            how = "refused"
        if how in ("refused", "deaf"):
            return done(cmd, 1, "", f"Failed to {args[0]} unit: Transport endpoint is not connected")
        if how == "lost" and "--no-block" in args:
            return done(cmd)
        if how == "late":
            self.command(cmd)
        if how in ("late", "hung"):
            self.sleep(min(limit, 25) if how == "late" else limit)
            if how == "hung":
                raise subprocess.TimeoutExpired(cmd, limit)
            return done(cmd, 1, "", f"Failed to {args[0]} unit: Connection timed out")
        return self.command(cmd)

    def epoch(self, at=None):
        return 1.8e9 + self.boots * 1e6 + (self.now if at is None else at)

    # -- 執行 tp-direct-change.py --

    def step(self, what):
        """程式每做一個動作（執行指令、改檔案）以前。"""
        self.check()
        self.steps += 1
        if self.trace is not None:          # 這時磁碟上的樣子；時間和說明文字不算
            disk = {k: v for k, v in direct.tree(self.path("/etc")).items() if "tp-direct" in k}
            rec = self.path("/etc/tp-direct/change.json")
            if rec.exists():
                disk["tp-direct/change.json"] = {k: v for k, v in json.loads(rec.read_text()).items() if k not in ("log", "since", "boot")}
            self.trace.append((os.path.basename(what[0]) == "systemctl", repr((what, sorted(self.up()), sorted(disk.items())))))
        self.trouble = self.faults.get(self.steps)
        if self.trouble == "disk full":
            self.full = self.now + 90
        elif self.trouble == "deaf":
            self.deaf = self.now + 90
        if self.stop_at and self.steps >= self.stop_at:
            late = self.steps - self.stop_at
            if self.how != "shutdown" or late == 8:
                raise Killed
            if late < 2:                    # 正常關機：連線一條一條停掉，這個程式可能還來得及再看一眼、記下什麼
                self.down = True
                self.halt(LINKS[late])
        self.changed = what[1] not in ("show", "-u")

    def load(self, path):
        world = self
        with patch.dict(os.environ, TP_SETUP_TEST=str(self.root)):
            m = load(path)
        assert m.DIR == f"{self.root}/etc/tp-direct" and m.UNIT.startswith(f"{self.root}/")

        class Files:
            """os：會改到檔案的動作各算一步。擁有者記在 xattr，和真的一樣跟著檔案走。"""
            def __getattr__(self, name):
                if name == "fchown":
                    return lambda fd, uid, gid: os.setxattr(fd, "user.tp-owner", f"{uid}:{gid}".encode())
                if name == "fstat":
                    def fstat(fd):
                        uid, gid = world.owner(os.readlink(f"/proc/self/fd/{fd}"))
                        return types.SimpleNamespace(st_mode=os.fstat(fd).st_mode, st_uid=uid, st_gid=gid)
                    return fstat
                if name == "open":
                    def opened(path, flags, *mode):
                        fd = os.open(path, flags, *mode)
                        if flags & os.O_CREAT and world.now < world.full:       # 開得了新的檔案，寫不進去
                            os.close(fd)
                            raise OSError(errno.ENOSPC, "No space left on device")
                        return fd
                    return opened
                real = getattr(os, name)
                if name not in ("replace", "rename", "remove", "mkdir"):
                    return (lambda fd: None) if name == "fsync" else real

                def act(*a, **k):
                    world.step((name, *map(str, a)))
                    return real(*a, **k)
                return act

        def rmtree(path):
            for p in sorted(Path(path).rglob("*"), reverse=True):   # 停在刪到一半
                world.step(("unlink", str(p)))
                p.unlink()
            os.rmdir(path)

        def run(cmd, **k):
            world.step(tuple(str(x) for x in cmd if not str(x).startswith("@")))
            world.calls.append(" ".join([os.path.basename(cmd[0]), *map(str, cmd[1:])]))
            return world.reply(cmd, k["timeout"])
        m.TEST = None                       # 和 root 執行時一樣設定擁有者（路徑在載入時已經定了）
        m.os, m.shutil = Files(), types.SimpleNamespace(rmtree=rmtree)
        m.subprocess = types.SimpleNamespace(run=run, DEVNULL=None, SubprocessError=subprocess.SubprocessError,
                                             CompletedProcess=subprocess.CompletedProcess)
        m.time = types.SimpleNamespace(monotonic=lambda: world.now, time=world.epoch, sleep=world.sleep,
                                       strftime=lambda f: "2026-12-25 12:00")
        self.program = m
        return m

    def run(self, seconds=3600, stop_at=None, how="killed", faults=None):
        """執行程式，最多給它 seconds 秒（模擬的時間）。做完是 True，還在等是 False；stop_at：做到第幾步時停掉。
        how 是 shutdown：從那一步開始正常關機，兩條連線也停掉，比這個程式早一點。
        faults：{第幾步: 這台出什麼問題}。disk full：從那一步起磁碟滿了 90 秒；deaf：從那一步起 systemd 90 秒不接受任何要求；
        其他的只有那一步（見 reply）。"""
        self.limit, self.stop_at, self.steps, self.how, self.faults = self.now + seconds, stop_at, 0, how, faults or {}
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.program.main()
            return True
        except Paused:
            self.advance(self.limit)
            return False
        finally:
            self.limit = self.stop_at = None
            self.said = out.getvalue()


class Host(direct.Machine):
    """GPU 伺服器：gpu-side.py 是真的；直連的服務和 tp-direct-change 由 World 執行。"""

    def __init__(self, test):
        super().__init__(test, "gpu", "gpu-side.py")
        self.world = World(self.root)
        self.auto, self.patience, self.broken = True, 900, False     # auto：restart 時就把程式執行到有結果
        self.m.direct_ids = lambda: (TP, TP)    # 測試時不是 root：擁有者照 World 的
        self.m.direct_owner = lambda p: (*self.world.owner(self.path(p)), stat.S_IMODE(self.path(p).stat().st_mode))
        if hasattr(self.m, "direct_put"):
            self.m.direct_put = self.as_root(self.m.direct_put)

    def as_root(self, real):
        """和 root 執行時一樣設定檔案的擁有者（記在 xattr，見 World.owner）。"""
        def act(*a, **k):
            with patch.object(self.m, "TEST", None), patch.object(self.m, "P", lambda p: str(self.root) + p), \
                    patch.object(self.m, "direct_account", lambda: (TP, TP)), \
                    patch("os.chown", lambda p, uid, gid: os.setxattr(p, "user.tp-owner", f"{uid}:{gid}".encode())):
                return real(*a, **k)
        return act

    def answer(self, name, cmd):
        units = [x for x in cmd[2:] if x.startswith("tp-direct")]
        if name == "journalctl" and cmd[cmd.index("-u") + 1].startswith("tp-direct"):
            return self.world.command(cmd)
        if name == "ss":
            return done(cmd, 0, self.world.sockets())
        if name == "systemctl" and cmd[1] == "daemon-reload":
            self.world.reload()
        if name != "systemctl" or not units or cmd[1] == "daemon-reload":
            return super().answer(name, cmd)
        if units == [CHANGE]:
            if cmd[1] == "is-active":
                return done(cmd, 0 if self.world.due() else 3)
            if cmd[1] in ("restart", "start"):
                if self.broken:
                    return done(cmd, 1, "", "Job for tp-direct-change.service failed.")
                self.world.load(self.path("/srv/tp-vm/tp-direct-change.py"))
                if self.auto:
                    self.world.run(self.patience)
                return done(cmd)
        return self.world.command(cmd)


class Change(unittest.TestCase):
    setUpClass = classmethod(support.Audit.setUpClass.__func__)

    def setUp(self):
        tmp = support.tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.w))
        env.start()
        self.addCleanup(env.stop)

    def site(self, switch_off=False):
        """已經設定好直連、兩條都連著的 GPU 伺服器。"""
        h = self.h = Host(self)
        g, w = h.m, h.world
        g.SERVER = direct.VPN
        h.sshd(first="PasswordAuthentication no\nKbdInteractiveAuthentication no\n")
        for sub in ("srv/tp-vm", "etc/default", "etc/systemd/system", "etc/wireguard"):
            h.path(sub).mkdir(parents=True, exist_ok=True)
        h.path("srv/tp-vm/vm-firewall.sh").write_bytes((self.kits["gpu"]/"host/vm-firewall.sh").read_bytes())
        h.path("etc/wireguard/wg0.conf").write_text("not to be touched\n")
        scan = patch.object(g, "keyscan", lambda host, port, kind: [h.hostkey] if host == "127.0.0.1" else
                            [w.jumps[(host, port)].hostkey] if (host, port) in w.jumps and w.jumps[(host, port)].up else [])
        scan.start()
        self.addCleanup(scan.stop)
        self.st = {"done": ["check"], "switch_ip": direct.SWITCH, "vpn_server": direct.VPN, **({"switch_off": 1} if switch_off else {})}
        self.assertIsNone(h.call(lambda: g.direct_begin(self.st), EGRESS)[1])
        self.a = Jump(support.key(), self.keys())
        w.jumps[(JUMP, 22)] = self.a
        out, why = h.call(lambda: g.direct_connect(self.st), self.code(JUMP, 22), "y")
        self.assertEqual((why, w.up()), (None, ["users", "admin"]), out)
        w.advance(w.now + 1000)
        self.d = h.path("/etc/tp-direct")
        return h, g, w

    def keys(self, new=""):
        d = self.h.path("/etc/tp-direct")
        return {k: self.h.world.pub(d/f"{k}.key{new}") for k in KINDS}

    def code(self, host, port, **change):
        return self.h.m.code_encode("DIRECT", dict(dict(jump=host, port=port, hostkey=self.h.world.jumps[(host, port)].hostkey,
                                                        user="tp-direct", listen=26222, admin=26022), **change))

    def paste(self, host, port, *answers, **change):
        return self.h.call(lambda: self.h.m.direct_connect(self.st), self.code(host, port, **change), *answers)

    def agree(self, code):
        """貼上直連碼，其他問什麼都答應。"""
        return self.h.call(lambda: self.h.m.direct_connect(self.st), lambda prompt: code if "貼上直連碼" in prompt else "y")

    def checked(self):
        """腳本說直連的檔案齊不齊全、對不對得上（用這台測試用的 sshd 設定）。"""
        with patch.dict(os.environ, self.h.env):
            return self.h.m.direct_check(self.st)

    def files(self):
        """正在用的設定、金鑰和服務。"""
        got = {p.name: p.read_bytes() for p in self.d.iterdir() if p.is_file() and p.name in STANDARD and p.name != "last.json"}
        return {**got, "unit": self.h.path("/etc/systemd/system/tp-direct@.service").read_bytes()}

    def outside(self):
        """直連以外的檔案（不算這個腳本自己的記錄）。"""
        return {k: v for k, v in direct.tree(self.h.root).items()
                if "tp-direct" not in k and not k.startswith(("var/lib/tp-gpu-setup/", "var/log/", "proc/"))}

    def clean(self, last=True):
        """沒有留下換到一半的東西。"""
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), [x for x in STANDARD if last or x != "last.json"])
        self.assertEqual(sorted(p.name for p in self.h.path("/etc/systemd/system").glob("tp-direct*")),
                         ["tp-direct-change.service", "tp-direct@.service"])
        self.assertTrue(all(self.h.world.wants(n).is_symlink() for n in LINKS))
        unit = UNIT.rsplit("/", 1)[1]
        self.assertEqual(self.h.world.loaded[unit], self.h.path(UNIT).read_text())      # systemd 讀到的就是磁碟上的
        owners = {p.name: (self.h.world.owner(p), oct(stat.S_IMODE(p.stat().st_mode)))
                  for p in (*self.d.iterdir(), self.h.path("/etc/systemd/system/tp-direct@.service"))}
        owners.pop("last.json", None)
        self.assertEqual(owners, {"tp-direct@.service": ((0, 0), "0o644"), **{f"{k}.key": ((TP, TP), "0o600") for k in KINDS},
                                  **{x: ((0, TP), "0o640") for x in ("known_hosts", "users.conf", "admin.conf")}})

    def result(self):
        return json.loads((self.d/"last.json").read_text())["result"]

    def runs(self):
        """兩條連線各是哪一次啟動的：沒有變的話，中間一次都沒有斷過。"""
        return [self.h.world.units[n].run for n in LINKS]

    def enter(self):
        return [self.h.world.units[n].enter for n in LINKS]

    @contextlib.contextmanager
    def beside(self):
        """換設定的程式和腳本同時執行（平常在 restart 的時候就執行到有結果）：腳本每等一下，時間往前走；程式自己停掉的話，
        systemd 5 秒後再啟動它。"""
        g, w, self.h.auto, again = self.h.m, self.h.world, False, [0]

        def sleep(seconds):
            w.advance(w.now + seconds)
            if w.due() and w.now >= again[0]:
                try:
                    w.run(self.h.patience)
                    again[0] = float("inf")         # 有結果了，或還在執行
                except (OSError, RuntimeError, ValueError):
                    again[0] = w.now + 5
        clock = types.SimpleNamespace(monotonic=lambda: w.now, sleep=sleep, strftime=g.time.strftime, time=g.time.time)
        with patch.object(g, "time", clock):
            yield
        self.h.auto = True

    def dkey(self, out):
        """印出來的直連金鑰碼裡的兩把金鑰；沒有印出來時是 None。"""
        m = re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)
        code = self.h.m.code_decode(m[0], "DKEY")[1] if m else {}
        return {k: code[k] for k in KINDS} if m else None

    # ---- 換設定 ----

    def test_first_setup_has_nothing_to_undo(self):
        """第一次設定照舊直接寫入、啟動：不裝換設定的服務，連不上時說清楚，之後自己連上。"""
        h = self.h = Host(self)
        g, w = h.m, h.world
        for sub in ("srv/tp-vm", "etc/systemd/system"):
            h.path(sub).mkdir(parents=True, exist_ok=True)
        a = w.jumps[(JUMP, 22)] = Jump(support.key())
        st = self.st = {"done": []}
        with patch.object(g, "keyscan", lambda host, port, kind: [h.hostkey if host == "127.0.0.1" else a.hostkey]):
            self.assertIsNone(h.call(lambda: g.direct_begin(st), EGRESS)[1])
            out, why = self.paste(JUMP, 22, "y")
            self.assertIsNone(why, out)
            self.assertIn("第一次設定直連，沒有原來的設定要恢復", out)
            self.assertIn("跳板機不接受這台的金鑰", out)
            a.keys = self.keys()
            w.advance(w.now + 30)
            self.assertEqual(w.up(), ["users", "admin"])
            # 同一個直連碼再貼一次：連著的不動
            before = self.enter() if hasattr(self, "d") else [w.units[n].enter for n in LINKS]
            out, why = self.paste(JUMP, 22)
            self.assertIn("不用換", out)
            self.assertEqual([w.units[n].enter for n in LINKS], before)
        self.assertEqual([p.name for p in h.path("/srv/tp-vm").iterdir()], [])
        self.assertEqual(sorted(p.name for p in h.path("/etc/systemd/system").glob("tp-direct*")), ["tp-direct@.service"])

    def test_request_only_prepares(self):
        """腳本只準備：正在用的檔案和連線都不動；準備的設定，真的 ssh 讀得懂，試登入用的不開埠、只試一次。"""
        h, g, w = self.site()
        w.jumps[(OTHER, 2200)] = Jump(support.key())
        h.auto, before, enter = False, self.files(), self.enter()
        with patch.object(g, "direct_follow", lambda ident: "same"):
            out, why = self.paste(OTHER, 2200, "y")
        self.assertIsNone(why, out)
        self.assertEqual((self.files(), self.enter(), w.up()), (before, enter, ["users", "admin"]))
        r = self.d/"request"
        self.assertEqual(sorted(p.name for p in r.iterdir()), sorted(
            ["change.json", "known_hosts", "unit", "unit.fin", "unit.try"] + [f"{k}.{x}" for k in KINDS for x in ("conf", "fin", "try")]))
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in r.iterdir()}, {0o640, 0o644})
        self.assertEqual({p.name for p in r.iterdir() if stat.S_IMODE(p.stat().st_mode) == 0o644}, {"unit", "unit.fin", "unit.try"})
        self.assertEqual(stat.S_IMODE(r.stat().st_mode), 0o750)

        def ssh(name):
            return subprocess.run(["ssh", "-G", "-F", str(r/name), "tp-jump"], capture_output=True, text=True, check=True).stdout.splitlines()
        for k in KINDS:
            now, fin, first = ssh(f"{k}.conf"), ssh(f"{k}.fin"), ssh(f"{k}.try")
            same = {x for x in now if not x.startswith("remoteforward")}
            self.assertIn(f"userknownhostsfile {self.d}/next/known_hosts", now)
            self.assertIn(f"userknownhostsfile {self.d}/known_hosts", fin)
            self.assertIn(f"hostname {OTHER}", now)
            self.assertEqual(set(first), same)
            self.assertEqual(len([x for x in now if x.startswith("remoteforward")]), {"users": 78, "admin": 1}[k])
            self.assertEqual({x for x in now if "knownhosts" not in x}, {x for x in fin if "knownhosts" not in x})
        self.assertEqual((r/"known_hosts").read_text(), f"tp-jump {w.jumps[(OTHER, 2200)].hostkey}\n")
        both, fin, first = ((r/x).read_text() for x in ("unit", "unit.fin", "unit.try"))
        self.assertIn(f"\nIPAddressAllow={JUMP} {OTHER} 172.31.251.2 127.0.0.1\n", both)
        self.assertIn(f"\nIPAddressAllow={OTHER} 172.31.251.2 127.0.0.1\n", fin)
        self.assertEqual(both.replace(f"{JUMP} {OTHER}", OTHER), fin)
        self.assertEqual([(a, b) for a, b in zip(fin.splitlines(), first.splitlines()) if a != b],
                         [("ExecStart=/usr/bin/ssh -F /etc/tp-direct/%i.conf -f -N -y tp-jump",
                           "ExecStart=/usr/bin/ssh -F /etc/tp-direct/next/%i.try -f -N -y tp-jump"), ("Restart=always", "Restart=no")])
        # 主機金鑰的權限、私鑰都沒有放進去
        self.assertNotIn("PRIVATE", "".join(p.read_text() for p in r.iterdir()))
        self.assertEqual([x for x in h.cmds if "tp-direct@" in x and "restart" in x and "users" in x][1:], [])

    def test_request_owners(self):
        """準備好的檔案：帳號 tp-direct 只讀得到設定，改不了；單元檔是 root 的。"""
        h, g, w = self.site()
        w.jumps[(JUMP, 2200)] = self.a
        h.auto, got = False, {}

        def chown(f, uid, gid):
            got[os.path.basename(os.readlink(f"/proc/self/fd/{f}") if isinstance(f, int) else f)] = (uid, gid)
        root, jump, new = str(h.root), g.code_decode(self.code(JUMP, 2200), "DIRECT")[1], []
        self.assertIsNone(h.call(lambda: new.append(g.direct_texts(jump)))[1])
        with patch.object(g, "TEST", None), patch.object(g, "P", lambda p: root + p), patch.object(g, "direct_follow", lambda ident: ""), \
                patch.object(g, "direct_account", lambda: (TP, TP)), patch("os.fchown", chown), patch("os.chown", chown):
            self.assertIsNone(h.call(lambda: g.direct_request(new[0], jump))[1])
        self.assertEqual(got.pop("request.tp-new"), (0, TP))
        got = {k: v for k, v in got.items() if (self.d/"request"/k).exists()}
        self.assertEqual({k for k, v in got.items() if v == (0, 0)}, {"unit", "unit.fin", "unit.try"})
        self.assertEqual({k for k, v in got.items() if v == (0, TP)}, {p.name for p in (self.d/"request").iterdir()} - {"unit", "unit.fin", "unit.try"})

    def test_changes_that_work(self):
        """同一台換埠、換主機金鑰，換成另一台：先試、再換，先換同事用的；換好後只留正式的檔案。"""
        h, g, w = self.site()
        self.a.hostkey_new = support.key()
        w.jumps[(JUMP, 2200)] = self.a
        outside = self.outside()
        out, why = self.paste(JUMP, 2200, "y")
        self.assertIsNone(why, out)
        self.assertEqual((self.result(), w.up(), w.units[LINKS[0]].used["port"]), ("new", ["users", "admin"], 2200), out)
        self.assertLess(self.enter()[0], self.enter()[1])
        self.assertIn("✓ 直連換好了", out)
        self.assertIn("請跳板機的管理員在那台選「檢查」", out)
        self.assertNotIn("另一台跳板機", out)
        self.clean()
        self.assertEqual((self.st["direct"]["jump"]["port"], g.load_state()["direct"]["jump"]["port"]), (2200, 2200))
        # 換好的就是第一次設定時會寫的那些檔案
        self.assertEqual(self.files()["users.conf"].decode(), g.direct_conf_text("users", self.st["direct"]["jump"]))
        self.assertIn(f"\nIPAddressAllow={JUMP} 172.31.251.2 127.0.0.1\n", self.files()["unit"].decode())
        self.assertEqual({p.name: oct(stat.S_IMODE(p.stat().st_mode)) for p in self.d.iterdir()},
                         {"known_hosts": "0o640", "users.conf": "0o640", "admin.conf": "0o640", "users.key": "0o600",
                          "admin.key": "0o600", "last.json": "0o600"})
        # 只換主機金鑰：連著的不受影響，換過去才核對新的
        self.a.hostkey = self.a.hostkey_new
        out, why = self.paste(JUMP, 2200, "y")
        self.assertEqual((why, self.result(), w.up()), (None, "new", ["users", "admin"]), out)
        self.assertIn("跳板機的位址不變", out)
        self.assertNotIn("另一台跳板機", out)
        # 同一台（主機金鑰相同）換了位址，也不是另一台
        w.jumps[("100.64.3.21", 2200)] = self.a
        out, why = self.paste("100.64.3.21", 2200, "y")
        self.assertEqual((why, self.result(), w.up()), (None, "new", ["users", "admin"]), out)
        self.assertNotIn("另一台跳板機", out)
        # 換成另一台：先說後果，預設不換
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        before, enter = self.files(), self.enter()
        out, why = self.paste(OTHER, 22, "")
        self.assertIn("現在連的是另一台跳板機 100.64.3.21", out)
        self.assertIn("先確認你在新的那台有帳號", out)
        self.assertEqual((self.files(), self.enter()), (before, enter))
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), w.up(), w.units[LINKS[1]].jump), (None, "new", ["users", "admin"], b), out)
        self.assertIn(f"\nIPAddressAllow={OTHER} 172.31.251.2 127.0.0.1\n", self.files()["unit"].decode())
        self.assertEqual(self.a.ports, {})
        self.clean()
        self.assertEqual(self.outside(), outside)

    def test_login_fails(self):
        """登入不了（來源 IP、金鑰、主機金鑰、連不到）：到此為止，原來的連線一次都沒有斷，說明原因。"""
        h, g, w = self.site()
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        good, before, enter = b.hostkey, self.files(), self.enter()
        for change, text, tries in ((lambda: b.keys.clear(), "登記的出口 IP 和實際的不同", 1),
                                    (lambda: b.keys.pop("admin"), "登記的出口 IP 和實際的不同", 1),
                                    (lambda: setattr(b, "hostkey", support.key()), "主機金鑰和直連碼裡的不同", 0),
                                    (lambda: setattr(b, "up", False), "連不到跳板機", 0)):
            b.keys, b.hostkey, b.up, b.refusals = self.keys(), good, True, 0
            code = self.code(OTHER, 22)
            h.cmds.clear()

            def yes_then(prompt, default=True, change=change):      # 核對主機金鑰以後才發生
                change()
                return True
            with patch.object(g, "yes", yes_then):
                out, why = h.call(lambda: g.direct_connect(self.st), code)
            self.assertIsNone(why, out)
            self.assertIn(text, out)
            self.assertIn("✗ 沒有換。原來的設定和連線都沒有動過", out)
            self.assertEqual((self.result(), self.files(), self.enter(), w.up()), ("same", before, enter, ["users", "admin"]))
            self.assertEqual(b.refusals, tries)         # 被拒絕只試一次：不要被跳板機的 fail2ban 擋下來
            self.assertEqual(b.ports, {})
            self.clean()
        self.assertEqual(self.st["direct"]["jump"]["jump"], JUMP)

    def test_ports_taken(self):
        """登入得了，可是埠開不起來：換回原來的設定。同事用的不行時，管理用的連線一次都沒有斷。"""
        h, g, w = self.site()
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        before = self.files()
        for port, moved in ((26230, ["users"]), (26022, ["users", "admin"])):
            b.ports, enter = {port: "something else"}, dict(zip(KINDS, self.enter()))
            t = w.now
            out, why = self.paste(OTHER, 22, "y")
            self.assertIsNone(why, out)
            self.assertEqual((self.result(), self.files(), w.up()), ("back", before, ["users", "admin"]), out)
            self.assertEqual([k for k, x in zip(KINDS, self.enter()) if x != enter[k]], moved)
            self.assertIn("跳板機上的埠還被佔用", out)
            self.assertIn(f"✓ 已經恢復原來的設定：兩條都連回 {JUMP}:22 了", out)
            self.assertNotIn("✓ 直連換好了", out)
            self.assertLess(w.now - t, 200)
            self.assertEqual(b.ports, {port: "something else"})
            self.clean()
        # 上一條連線留在同一台跳板機上的埠：等它放掉，不算失敗
        w.jumps[(JUMP, 2200)] = self.a
        real = w.halt

        def stale(name):
            held = list(w.units[name].ports) if name in w.units else []
            real(name)
            if held and w.units.get(name) and self.a.ports is not None:
                self.a.ports.update({p: "the old connection" for p in held})
                w.at(30, lambda: [self.a.ports.pop(p, None) for p in held if self.a.ports.get(p) == "the old connection"])
        with patch.object(w, "halt", stale):
            out, why = self.paste(JUMP, 2200, "y")
        self.assertEqual((why, self.result()), (None, "new"), out)

    def test_restore_fails(self):
        """換的時候原來的跳板機也不見了：不說恢復成功；兩組輪流試，哪一組先連上就留下哪一組。"""
        for winner in ("old", "new"):
            with self.subTest(winner=winner):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                b.ports = {26230: "something else", 26022: "something else"}
                before = self.files()
                w.at(5, lambda: w.switch_off(self.a))
                out, why = self.paste(OTHER, 22, "y")
                self.assertIsNone(why, out)
                self.assertIn("✗ 恢復失敗：已經換回原來的設定，但是同事用、管理用的連線沒有連回 " + JUMP, out)
                self.assertNotIn("✓ 已經恢復", out)
                self.assertNotIn("✓ 直連換好了", out)
                self.assertIn("現在沒有一組設定是兩條都連上的", out)
                self.assertFalse((self.d/"last.json").exists())
                self.assertEqual(w.up(), [])
                # 狀態說得清楚；這時不能停用 Switch 的入口、不能換金鑰
                out, _ = h.call(lambda: g.direct_state(self.st))
                self.assertIn("正在輪流試", out)
                self.assertEqual(out.count("（現在試的是這一組）"), 1)
                self.assertIn("跳板機上的埠還被佔用", out)
                self.assertIn("連不到跳板機", out)
                self.assertNotIn("連上跳板機了", out)
                st = dict(self.st)
                st.pop("switch_off")
                self.assertIn("沒有還在換的設定", h.call(lambda: g.direct_drop_switch(st))[1])
                self.assertIn("等連上了再換金鑰", h.call(lambda: g.direct_begin(self.st), "", "y")[1])
                self.assertFalse(w.run(1800))
                # 過了很久，其中一邊好了
                if winner == "old":
                    self.a.up = True
                else:
                    b.ports.clear()
                self.assertTrue(w.run(400))
                self.assertEqual((self.result(), w.up()), ({"old": "back", "new": "new"}[winner], ["users", "admin"]))
                self.clean()
                self.assertEqual(self.files() == before, winner == "old")
                # 下次執行時才看得到結果，只說一次
                out, _ = h.call(lambda: g.direct_next(self.st))
                self.assertIn({"old": "✓ 已經恢復原來的設定", "new": "✓ 直連換好了"}[winner], out)
                self.assertEqual(h.call(lambda: g.direct_next(self.st))[0], "")
                self.assertEqual(self.st["direct"]["jump"]["jump"], {"old": JUMP, "new": OTHER}[winner])

    def test_only_one_connects(self):
        """兩組都不完整時，連著的那一條不會被程式中斷（管理員可能正沿著它登入）；說得出另一條的原因，好了就算換好。"""
        for port, side in ((26230, "new"), (26022, "new"), (26230, "old")):
            with self.subTest(port=port, side=side):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                b.ports = {port: "something else", **({26022: "something else"} if side == "old" else {})}
                if side == "new":
                    w.at(5, lambda: w.switch_off(self.a))
                else:                       # 原來那台：換回來時，同事用的埠被別的程式佔走了
                    w.at(5, lambda: self.a.ports.update({port: "something else"}))
                out, why = self.paste(OTHER, 22, "y")
                self.assertIsNone(why, out)
                left = ["admin"] if port == 26230 else ["users"]
                self.assertIn(f"✗ 恢復失敗：已經換回原來的設定，但是{'同事用、管理用' if side == 'new' else '同事用'}的連線沒有連回", out)
                self.assertFalse(w.run(600))
                kept = w.units[LINKS[KINDS.index(left[0])]].enter
                self.assertFalse(w.run(3600))
                self.assertEqual((w.up(), w.units[LINKS[KINDS.index(left[0])]].enter), (left, kept))
                out, _ = h.call(lambda: g.direct_state(self.st))
                here = out.split({"new": "  新的", "old": "  原來的"}[side])[1].split("  原來的")[0]
                self.assertIn("（現在用的是這一組）", here)
                self.assertIn("跳板機上的埠還被佔用", here)
                self.assertEqual(out.count("連上跳板機了"), 1)
                self.assertIn(f"只連上了{ {'admin': '管理用', 'users': '同事用'}[left[0]] }的這一條。不會為了試另一組設定而中斷它", out)
                self.assertNotIn("輪流試", out)
                self.assertEqual(f"先確認 {JUMP}:22 已經恢復，再貼一次它的直連碼，就會換回去" in out, side == "new")
                (b if side == "new" else self.a).ports.pop(port)
                self.assertTrue(w.run(60))
                self.assertEqual((self.result(), w.up()), ({"new": "new", "old": "back"}[side], ["users", "admin"]))
                self.assertEqual(w.units[LINKS[KINDS.index(left[0])]].enter, kept)
                self.clean()

    def test_short_lived_connections(self):
        """連上幾秒又斷的不算連上：不說換好了，也不說恢復了；輪流試的時候不會一直停在那一組。"""
        h, g, w = self.site(switch_off=True)
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        b.lasts, before = 12, self.files()
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), self.files() == before, w.up()), (None, "back", True, ["users", "admin"]), out)
        self.assertNotIn("✓ 直連換好了", out)
        self.a.lasts = 6                    # 原來的也變成這樣
        out, why = self.paste(OTHER, 22, "y")
        self.assertIsNone(why, out)
        self.assertIn("✗ 恢復失敗", out)
        self.assertNotIn("✓ 已經恢復", out)
        self.assertFalse(w.run(1800))
        self.a.lasts = None
        self.assertTrue(w.run(300))
        self.assertEqual((self.result(), self.files() == before, w.up()), ("back", True, ["users", "admin"]))
        self.clean()

    def test_connections_that_drop_in_turns(self):
        """兩條都是連上 16 秒就斷，又剛好錯開，隨時都有一條連著：一樣會輪到另一組。"""
        h, g, w = self.site(switch_off=True)
        w.switch_off(self.a)
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        b.lasts, h.patience = 16, 150
        out, why = self.paste(OTHER, 22, "y")
        self.assertIn("本來就沒有連上", out)
        for n in LINKS:
            w.drop(n)
        w.units[LINKS[1]].due += 13
        self.assertFalse(w.run(12))
        seen = set()
        w.watch = lambda: seen.add(tuple(w.up()))
        self.assertFalse(w.run(100))
        self.assertEqual(seen, {("users",), ("admin",), ("users", "admin")})
        w.watch = lambda: None
        self.a.up = True
        self.assertTrue(w.run(400))
        self.assertEqual((self.result(), w.up(), {w.units[n].jump for n in LINKS}), ("back", ["users", "admin"], {self.a}))
        self.clean()

    def test_connection_that_just_came_up(self):
        """輪流試，剛好在該換另一組的時候連上了：不中斷它。不管跳板機在哪一刻好了都一樣，兩條都只連一次就好。"""
        for wait in range(60, 200, 5):
            with self.subTest(wait=wait):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                w.switch_off(self.a)
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                b.ports = {26230: "something else", 26022: "something else"}
                w.at(wait, b.ports.clear)
                w.ups.clear()
                out, why = self.paste(OTHER, 22, "y")
                self.assertEqual((why, self.result(), sorted(n for _, n in w.ups if n in LINKS)), (None, "new", sorted(LINKS)), out)

    def test_state_cannot_be_read(self):
        """有新的金鑰在等的時候，systemctl 好幾分鐘沒有回應：不知道有沒有連著，就不動連著的連線。"""
        h, g, w = self.site(switch_off=True)
        h.patience = 60
        h.call(lambda: g.direct_begin(self.st), "", "y")
        before, since = self.files(), self.enter()
        w.watch = lambda: self.assertEqual(self.files(), before)
        w.silent = True
        w.at(900, lambda: setattr(w, "silent", False))
        self.assertFalse(w.run(1200))
        self.assertEqual((w.up(), self.enter()), (["users", "admin"], since))
        self.a.keys = self.keys(".new")
        w.watch = lambda: None
        w.kick(self.a)
        self.assertTrue(w.run(120))
        self.assertEqual((self.result(), w.up()), ("new", ["users", "admin"]))
        self.clean()

    def test_newer_code_after_the_last_step(self):
        """上一次的兩條都連上了，停在收尾的時候又交來一次：先收尾。之後換不成的話，回到剛換好的那一組，不是更早的。"""
        for record in (False, True):            # 腳本知道更早的那一組時，也不拿它來核對剛換好的這一組
            with self.subTest(record=record):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                w.jumps[(JUMP, 2200)] = self.a
                c = w.jumps[("100.64.3.50", 22)] = Jump(support.key(), self.keys())
                c.ports, h.auto = {26022: "something else"}, False

                def stop():
                    rec = self.d/"change.json"
                    if rec.exists() and '"phase": "keep"' in rec.read_text():
                        raise Killed
                with patch.object(g, "direct_follow", lambda ident: "same"):
                    self.paste(JUMP, 2200, "y")
                    w.watch = stop
                    self.assertRaises(Killed, w.run)
                    w.watch = lambda: None
                    self.assertIn("等它做完再", h.call(lambda: g.direct_connect(self.st))[1])
                    j = g.code_decode(self.code("100.64.3.50", 22), "DIRECT")[1]
                    self.assertIsNone(h.call(lambda: g.direct_request(
                        g.direct_texts(j), j, **({"trust": self.st["direct"]["jump"]} if record else {})))[1])
                self.assertTrue(w.run())
                self.assertEqual((self.result(), w.up(), [w.units[n].used["port"] for n in LINKS]), ("back", ["users", "admin"], [2200, 2200]))
                self.clean()

    def test_not_in_the_middle_of_a_change(self):
        """兩條都連上了，但是還沒維持夠久：還不算換好，不能停用 Switch 的入口。這台的 sshd 沒有在等連線時不開始換。"""
        h, g, w = self.site()
        w.jumps[(JUMP, 2200)] = self.a
        real = g.keyscan
        with patch.object(g, "keyscan", lambda host, port, kind: [] if host == "127.0.0.1" else real(host, port, kind)):
            out, why = self.paste(JUMP, 2200)
        self.assertIn("這台的 sshd 沒有在 127.0.0.1", why)
        self.assertFalse(w.due())
        h.auto = False
        with patch.object(g, "direct_follow", lambda ident: "same"):
            self.paste(JUMP, 2200, "y")
        self.assertFalse(w.run(12))
        self.assertEqual((w.up(), json.loads((self.d/"change.json").read_text())["phase"]), (["users", "admin"], "new"))
        self.assertIn("沒有還在換的設定", h.call(lambda: g.direct_drop_switch(self.st))[1])
        self.assertTrue(w.run())            # 停在這裡再接著做：不知道維持得住維持不住，換回原來的
        self.assertEqual((self.result(), w.up()), ("back", ["users", "admin"]))

    def test_damaged_request(self):
        """準備好的設定不完整（例如寫到一半停電）：不換，連線不動，也不會一直重新啟動。"""
        h, g, w = self.site()
        w.jumps[(JUMP, 2200)] = self.a
        h.auto = False
        with patch.object(g, "direct_follow", lambda ident: "same"):
            self.paste(JUMP, 2200, "y")
        before, enter = self.files(), self.enter()
        for text in ("", "{", None):
            if text is None:
                (self.d/"request").mkdir()
            else:
                (self.d/"request").mkdir(exist_ok=True)
                (self.d/"request/change.json").write_text(text)
            self.assertTrue(w.run())
            self.assertEqual((self.files(), self.enter(), w.due()), (before, enter, False))
        self.clean(last=False)

    def test_old_link_was_down(self):
        """原來的本來就連不上：不說恢復；新的一直試到連上，不會停在連不上的舊設定。"""
        h, g, w = self.site(switch_off=True)
        w.switch_off(self.a)
        b = w.jumps[(OTHER, 22)] = Jump(support.key())
        out, why = self.paste(OTHER, 22, "y")
        self.assertIsNone(why, out)
        self.assertIn(f"原來的設定（{JUMP}:22）本來就沒有連上", out)
        self.assertNotIn("恢復", out.split("執行？")[-1].split("先試試看")[-1].replace("恢復失敗", ""))
        self.assertIn("現在沒有一組設定是兩條都連上的", out)
        self.assertFalse(w.run(3600))
        self.assertLess(b.refusals, 3600/10*2)          # 不比原本每 10 秒重試一次更頻繁
        # 對方補登記以後自己連上
        b.keys = self.keys()
        t = w.now
        self.assertTrue(w.run(600))
        self.assertLess(w.now - t, 120)
        self.assertEqual((self.result(), w.up()), ("new", ["users", "admin"]))
        self.clean()

    def test_newer_code_replaces_a_waiting_one(self):
        """兩組都連不上時可以再貼一個直連碼：以原來的設定為底，不是以那個連不上的為底。"""
        for record in (True, False):
            with self.subTest(record=record):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                if not record:
                    self.st["direct"].pop("jump")
                before = self.files()
                w.switch_off(self.a)
                w.jumps[(OTHER, 22)] = Jump(support.key())
                c = w.jumps[("100.64.3.50", 22)] = Jump(support.key())
                h.patience = 130                                # 停在輪到新的設定時
                out, why = self.paste(OTHER, 22, "y")
                self.assertIn("現在沒有一組設定是兩條都連上的", out)
                for answer, works in (("y", False), ("y", True)):
                    c.keys = self.keys() if works else {}
                    out, why = self.paste("100.64.3.50", 22, answer)
                    self.assertIsNone(why, out)
                    rec = json.loads((self.d/"change.json").read_text()) if (self.d/"change.json").exists() else {}
                    self.assertEqual(rec.get("from"), None if works else f"{JUMP}:22")
                    if not works:
                        self.assertEqual({p.name: p.read_bytes() for p in (self.d/"old").iterdir()},
                                         {"users.conf": before["users.conf"], "admin.conf": before["admin.conf"], "unit": before["unit"]})
                self.assertEqual((self.result(), w.up(), w.units[LINKS[0]].jump), ("new", ["users", "admin"], c))
                self.clean()

    def test_newer_code_after_the_original_is_gone(self):
        """換的時候原來的跳板機也不見了，正在試的是新的那一組：再貼一個直連碼時照最初的設定核對，不是照檔案裡現在這一組的，所以換得過去。
        returns：這時原來的跳板機又好了，先連回去，再換。"""
        for record, returns in itertools.product((True, False), repeat=2):
            with self.subTest(record=record, returns=returns):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                if not record:
                    self.st["direct"].pop("jump")
                b, c = Jump(support.key(), self.keys()), Jump(support.key(), self.keys())
                w.jumps.update({(OTHER, 22): b, ("100.64.3.50", 22): c})
                b.ports = {26222: "something else"}

                def look():
                    rec = json.loads((self.d/"change.json").read_text())
                    w.limit = w.now if (rec["phase"], rec["side"]) == ("wait", "new") else w.limit
                    w.at(1, look)
                w.at(1, look)
                w.at(20, lambda: w.switch_off(self.a))
                self.paste(OTHER, 22, "y")
                rec, w.events = json.loads((self.d/"change.json").read_text()), []
                self.assertEqual((rec["phase"], rec["side"], rec["was"]), ("wait", "new", [*KINDS]))
                self.a.up = returns
                out, why = self.paste("100.64.3.50", 22, "y")
                self.assertEqual((why, self.result(), w.where()), (None, "new", [c, c]), out)
                self.clean()

    def test_session_gone(self):
        """腳本在交出去以後馬上停掉（SSH 連線斷了）：服務照樣做完，下次登入看得到結果。"""
        h, g, w = self.site(switch_off=True)
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        b.ports = {26022: "something else"}
        before, h.auto = self.files(), False

        class Hangup(BaseException):
            pass

        def gone(ident):
            raise Hangup
        with patch.object(g, "direct_follow", gone), self.assertRaises(Hangup):
            self.paste(OTHER, 22, "y")
        self.assertTrue(w.run())
        self.assertEqual((self.result(), self.files(), w.up()), ("back", before, ["users", "admin"]))
        st = g.load_state()
        out, _ = h.call(lambda: g.direct_next(st))
        self.assertIn("上次換直連設定的結果（2026-12-25 12:00）", out)
        self.assertIn("✓ 已經恢復原來的設定", out)
        # 停在交出去以前：什麼都沒有發生
        before = direct.tree(self.d)
        with patch.object(g.os, "rename", side_effect=Hangup), self.assertRaises(Hangup):
            self.paste(OTHER, 22, "y")
        self.assertFalse(w.due())
        self.assertEqual({k: v for k, v in direct.tree(self.d).items() if not k.startswith("request.tp-new")}, before)
        # 停在交出去和啟動之間：下次執行腳本時接著做
        b.ports = {}
        with patch.object(h, "answer", side_effect=lambda name, cmd, real=h.answer: (_ for _ in ()).throw(Hangup())
                          if cmd[-1] == CHANGE and cmd[1] == "restart" else real(name, cmd)), self.assertRaises(Hangup):
            self.paste(OTHER, 22, "y")
        self.assertTrue(w.due())
        self.assertIn("等它做完再", h.call(lambda: g.direct_connect(self.st))[1])
        self.assertIn("等它做完再", h.call(lambda: g.direct_begin(self.st))[1])
        h.auto = True
        with patch.object(w, "due", lambda: False):     # 服務沒有在跑
            h.call(lambda: g.direct_state(self.st))
        self.assertEqual((self.result(), w.up()), ("new", ["users", "admin"]))

    def test_only_one_connects_then_back_by_hand(self):
        """停在新的那一台、只連上一條，後來原來那台恢復了：照畫面說的再貼一次它的直連碼，兩條都換回去。
        還沒有恢復時貼的話，連著的那一條不受影響。"""
        for port in (26230, 26022):
            with self.subTest(port=port):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before, b = self.files(), Jump(support.key(), self.keys())
                w.jumps[(OTHER, 22)], b.ports = b, {port: "something else"}
                w.at(5, lambda: w.switch_off(self.a))
                self.paste(OTHER, 22, "y")
                self.assertFalse(w.run(1800))
                there, i = w.where(), 1 if port == 26230 else 0
                self.assertEqual(there, [None, b] if i else [b, None])
                run = self.runs()[i]
                self.assertIn("等連得到跳板機並完成主機金鑰核對後", self.paste(JUMP, 22)[1])
                self.assertEqual((w.where(), self.runs()[i], w.due()), (there, run, True))
                self.a.up = True
                out, why = self.paste(JUMP, 22, "y")
                self.assertIn(f"上一次換成 {OTHER}:22 還沒有結果：先都換回原來的設定（{JUMP}:22），再從下面開始。現在用新的設定連著的會先中斷", out)
                self.assertEqual((why, self.result(), w.where(), self.files()), (None, "new", [self.a, self.a], before), out)
                self.clean()

    def test_service_cannot_start(self):
        """換設定的服務啟動不了：什麼都沒有動過，也沒有留下之後會突然做的變更。"""
        h, g, w = self.site()
        w.jumps[(JUMP, 2200)] = self.a
        before, enter, h.broken = self.files(), self.enter(), True
        out, why = self.paste(JUMP, 2200, "y")
        self.assertIn("直連的設定和連線都沒有動過", why)
        self.assertEqual((self.files(), self.enter(), w.due()), (before, enter, False))
        self.clean(last=False)
        # 啟動了，可是一直沒有接手（例如磁碟滿了，程式一開始就停掉）：一分鐘後收回，不會之後突然開始換
        h.broken, h.auto = False, False
        clock = types.SimpleNamespace(monotonic=lambda: w.now, sleep=w.sleep, strftime=g.time.strftime, time=g.time.time)
        with patch.object(g, "time", clock):
            start = w.now
            out, why = self.paste(JUMP, 2200, "y")
        self.assertIn("一分鐘還沒有開始，直連的設定和連線都沒有動過", why)
        self.assertLess(w.now - start, 70)
        self.assertEqual((self.files(), self.enter(), w.due()), (before, enter, False))
        self.clean(last=False)

    def test_service_is_not_held_back(self):
        """換設定的服務不排在兩條連線後面。跳板機沒有回應時，它們一直在重試，每次 15 秒，中間停 10 秒；systemd 要等到兩條都沒有在試，
        才會啟動排在後面的服務。兩條的時間錯開的話，就永遠等不到：正需要換回來的時候，它反而不會啟動。"""
        text = (KIT/"host/systemd"/CHANGE).read_text()
        order = [x for x in text.splitlines() if x.startswith(("After=", "Before=", "Requires=", "BindsTo=", "PartOf=", "Wants="))]
        self.assertEqual(order, ["After=network-online.target", "Wants=network-online.target"])
        self.assertNotIn("change", (KIT/"host/systemd/tp-direct@.service").read_text())

    def test_stopped_link_stays_stopped(self):
        """換以前自己停掉的那一條：換回來以後也是停掉的，只看原來連著的有沒有連回來。"""
        h, g, w = self.site()
        w.command(["systemctl", "stop", LINKS[0]])
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        b.ports = {26022: "something else"}
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), w.up(), w.units[LINKS[0]].state), (None, "back", ["admin"], "inactive"), out)
        self.assertIn(f"✓ 已經恢復原來的設定：管理用的連線連回 {JUMP}:22 了", out)

    # ---- 換回來的時候，systemd 沒有接受要求 ----

    def taken(self, how, until=lambda n: n == 1):
        """換成另一台，那台管理用的埠被佔用，所以要換回來；這時要求重新啟動同事用那一條沒有成功（how）。
        until(n)：換回來以後的第 n 次要求也會失敗。回傳 (輸出, 為什麼停下來, 每次要求的時間)。"""
        w = self.h.world
        self.b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        self.b.ports, asked = {26022: "something else"}, []

        def fault(args):
            if args[0] == "restart" and LINKS[0] in args:
                asked.append(w.now)
                if len(asked) > 1 and until(len(asked) - 1):
                    return how
            return None
        w.fault = fault
        w.ups.clear()
        out, why = self.paste(OTHER, 22, "y")
        return out, why, asked

    def test_undo_is_refused_once(self):
        """換回來的時候，systemd 剛好有一次沒有接受重新啟動同事用那一條的要求，之後都正常（R2.3.2 會停在一條連新的、一條連原來的，
        兩條都顯示連上，再也不動）：自己再要求，兩條都回到原來那台。已經恢復的管理用那一條，不會跟著一起重新啟動。"""
        for how in ("refused", "late", "hung"):
            with self.subTest(how=how):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before = self.files()
                out, why, asked = self.taken(how)
                self.assertIsNone(why, out)
                self.assertEqual((w.where(), self.files(), w.due(), self.result()), ([self.a, self.a], before, False, "back"), out)
                self.assertEqual("！systemd 沒有接受重新啟動同事用連線的要求，會一直再試：" in out, how != "hung" or "timed out" in out)
                self.assertIn(f"✓ 已經恢復原來的設定：兩條都連回 {JUMP}:22 了", out)
                self.assertNotIn("恢復失敗", out)
                # 同事用：連上新的、換回來，各一次。管理用：在新的那台沒有連上，換回來一次
                self.assertEqual([n for _, n in w.ups if n == LINKS[1]], [LINKS[1]])
                self.assertEqual((len([n for _, n in w.ups if n == LINKS[0]]), w.needless), (2, []))
                self.assertEqual(len(asked), {"refused": 3, "late": 2, "hung": 3}[how])
                self.clean()

    def test_undo_is_refused_for_an_hour(self):
        """systemd 一直不接受重新啟動同事用那一條：說的是真的（那一條還連著新的那台），不說恢復了；恢復正常的管理用那一條不受影響。
        程式停掉再接著做也一樣。過一小時 systemd 正常了，不用人做什麼就換好；重新開機也可以。"""
        for reboot in (False, True):
            with self.subTest(reboot=reboot):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before = self.files()
                out, why, asked = self.taken("refused", lambda n: w.now < 5000)
                self.assertIsNone(why, out)
                self.assertIn("✗ 恢復失敗：已經換回原來的設定，但是同事用的連線沒有連回 " + JUMP, out)
                self.assertIn("  → 同事用：還沒有重新啟動，用的還是換以前的那一組設定。會一直要求 systemd，不用操作", out)
                self.assertIn("Transport endpoint is not connected", out)
                self.assertIn("現在沒有一組設定是兩條都連上的", out)
                self.assertNotIn("✓ 已經恢復", out)
                self.assertEqual((w.where(), self.files()), ([self.b, self.a], before))
                kept = self.runs()
                for n in range(3):          # 停掉、再接著做
                    self.assertFalse(w.run(400))
                    w.blind = n == 1        # ss 看不出連著哪一台的時候，也不說連上了
                    out, _ = h.call(lambda: g.direct_state(self.st))
                    self.assertEqual(out.count("連上跳板機了"), 1, out)
                    self.assertIn(f"同事用的連線：還沒有換成現在的設定（{JUMP}:22），連著的是"
                                  + ("換以前的那一組" if w.blind else f" {OTHER}:22"), out)
                    self.assertIn("會一直要求 systemd 重新啟動它，不用操作", out)
                    self.assertIn("沒有還在換的設定", h.call(lambda: g.direct_drop_switch(dict(self.st, switch_off=0)))[1])
                    self.assertEqual((w.where(), self.runs()), ([self.b, self.a], kept))
                self.assertLess(len(asked), (w.now - asked[0]) / 5 + 5)         # 每 5 秒最多要求一次
                if reboot:
                    w.reboot()
                self.assertTrue(w.run(6000))
                self.assertEqual((w.where(), self.files(), self.result()), ([self.a, self.a], before, "back"))
                if not reboot:
                    self.assertEqual(self.runs()[1], kept[1])                   # 管理用那一條從頭到尾沒有再斷過
                self.assertEqual(w.needless, [])
                self.clean()
                out, _ = h.call(lambda: g.direct_state(self.st))
                self.assertEqual(out.count("連上跳板機了"), 2)

    def test_undo_is_refused_and_the_original_is_gone(self):
        """同事用那一條還留在新的那台（systemd 不接受要求），這時原來的跳板機也不見了：不會因為有一條連著，就停在這裡不試。
        新的那台好了以後，兩條都用新的。"""
        h, g, w = self.site(switch_off=True)
        out, why, asked = self.taken("refused", lambda n: True)
        self.assertEqual(w.where(), [self.b, self.a], out)
        kept = self.runs()[0]
        w.switch_off(self.a)
        w.at(200, lambda: self.b.ports.pop(26022))
        self.assertTrue(w.run(900))
        self.assertEqual((w.where(), self.result(), self.runs()[0]), ([self.b, self.b], "new", kept))    # 同事用的一次都沒有斷
        self.clean()

    def test_change_is_refused(self):
        """要換成新的時候，systemd 一直不接受重新啟動同事用那一條的要求：它用的一直是原來的設定，換回來時不用重新啟動，也沒有斷過。"""
        for how in ("refused", "hung"):
            with self.subTest(how=how):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                b, before, runs = Jump(support.key(), self.keys()), self.files(), self.runs()
                w.jumps[(OTHER, 22)] = b
                w.fault = lambda args: how if args[0] == "restart" else None
                out, why = self.paste(OTHER, 22, "y")
                self.assertEqual((why, self.result(), w.where(), self.runs(), self.files()), (None, "back", [self.a, self.a], runs, before), out)
                self.assertIn("  → 同事用：還沒有重新啟動，用的還是換以前的那一組設定", out)
                self.assertNotIn("管理用的連線…", out)       # 同事用的還沒換好，就不動管理用的
                self.clean()

    def test_link_restarts_while_its_file_is_replaced(self):
        """換回原來的設定、正要換掉設定檔的那一刻，那一條剛好斷線、自己重新連上（用的還是新的那一組）：不能當成已經換回來了。"""
        for k, n in zip(KINDS, LINKS):
            with self.subTest(k=k):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                before, seen = self.files(), []

                def fault(args):
                    if args[0] == "restart" and n in args:      # 換成新的：systemd 不接受，所以它一直用著原來的那一組
                        return "refused" if not seen else None
                    if args[0] == "show" and not seen and "換回原來的設定" in str(self.log(h)):
                        seen.append(w.now)                      # move 看狀態的時候：看完以後它就斷線，照磁碟上新的設定連上新的那台
                        return "drops"
                    return None
                real = w.reply

                def reply(cmd, limit, n=n):
                    if fault([str(x) for x in cmd[1:]]) != "drops":
                        return real(cmd, limit)
                    r = real(cmd, limit)
                    w.start(n)
                    w.units[n].due = w.now
                    w.advance(w.now)
                    self.assertIs(w.units[n].jump, b)
                    return r
                w.fault, w.reply = fault, reply
                out, why = self.paste(OTHER, 22, "y")
                self.assertTrue(seen)
                self.assertEqual((why, self.result(), w.where(), self.files()), (None, "back", [self.a, self.a], before), out)
                self.clean()

    def log(self, h):
        """程式到現在為止說過的話。"""
        with contextlib.suppress(OSError, ValueError):
            return json.loads((self.d/"change.json").read_text())["log"]
        return []

    def test_new_code_while_a_stop_is_refused(self):
        """換以前就停著的那一條還沒有停掉（systemd 不接受要求），這時又貼了一個直連碼：最後還是停掉它，不會反而啟動起來。"""
        h, g, w = self.site()
        w.command(["systemctl", "stop", LINKS[0]])
        b, c = Jump(support.key(), self.keys()), Jump(support.key(), self.keys())
        w.jumps.update({(OTHER, 22): b, ("100.64.3.50", 22): c})
        b.ports, limit = {26022: "something else"}, 10**9
        w.fault = lambda args: "refused" if args[:2] == ["stop", "--no-block"] and w.now < limit else None
        out, why = self.paste(OTHER, 22, "y")
        self.assertIn("  → 同事用：還沒有停掉，用的還是換以前的那一組設定", out)
        self.assertEqual(w.where(), [b, self.a], out)
        limit = w.now + 300
        out, why = self.paste("100.64.3.50", 22, "y")
        self.assertIn("✗ 沒有換。同事用的連線還沒有從上一次的變更換回原來的設定。", out)
        self.assertEqual((why, self.result(), w.where(), w.units[LINKS[0]].state, c.logins), (None, "back", [None, self.a], "inactive", 0), out)
        self.clean()

    def test_link_was_stopped_meanwhile(self):
        """換到一半有人停掉其中一條：不是連著，也還沒有用現在的設定啟動過，要再要求一次，不會一直停著。
        in_between：這時換設定的程式剛好也停了，之後才接著做。"""
        for wanted, in_between in itertools.product((True, False), repeat=2):
            with self.subTest(enabled=wanted, in_between=in_between):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before, limit = self.files(), 10**9
                self.taken("refused", lambda n: w.now < limit)

                def stop():
                    if not wanted:                  # 沒有設成開機時啟動的，停掉以後 systemd 就不記得它執行過
                        w.wants(LINKS[0]).unlink()
                    w.command(["systemctl", "stop", LINKS[0]])
                if in_between:
                    stop()
                else:
                    w.at(52, stop)
                self.assertFalse(w.run(100))
                self.assertEqual(w.where(), [None, self.a])
                limit = 0
                self.assertTrue(w.run(300))
                self.assertEqual((w.where(), self.result(), self.files()), ([self.a, self.a], "back", before))

    def test_new_code_while_one_link_is_left_behind(self):
        """同事用那一條還留在上一次的新跳板機上（systemd 一直沒有接受要求），這時又貼了一個直連碼：上一次的新設定不當成這一次的。
        換得成就換過去；換不成的話，兩條都回到最初那一台。systemd 還是不接受，或連狀態都讀不到時不換，繼續換回來。"""
        for works in (True, False, "still refused", "cannot be read"):
            with self.subTest(works=works):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before, limit = self.files(), 10**9
                out, why, asked = self.taken("refused", lambda n: w.now < limit)
                self.assertEqual(w.where(), [self.b, self.a], out)
                c = w.jumps[("100.64.3.50", 22)] = Jump(support.key(), self.keys() if works else {})
                limit = w.now + (300 if works == "still refused" else 45)
                if works == "still refused":        # 接受了以後還要一陣子才連得上：兩條都連回去，才說恢復了
                    self.a.ports[26222] = "stale"
                    w.at(500, lambda: self.a.ports.pop(26222))
                if works == "cannot be read":
                    since, limit, refuse = w.now, w.now + 400, w.fault
                    w.fault = lambda args: "refused" if args[0] == "show" and since + 20 < w.now < since + 300 else refuse(args)
                h.patience = 260 if isinstance(works, str) else 900
                out, why = self.paste("100.64.3.50", 22, "y")
                self.assertIsNone(why, out)
                if isinstance(works, str):
                    self.assertIn("✗ 沒有換。", out)
                    self.assertNotIn("都沒有動過", out)
                    self.assertNotIn("指到別的地方", out)
                    self.assertEqual((w.where(), c.logins), ([self.b, self.a], 0), out)
                if w.due():
                    self.assertTrue(w.run())
                self.assertEqual((w.where(), self.result()),
                                 ([c, c], "new") if works is True else ([self.a, self.a], "back" if works else "same"), out)
                self.assertEqual(self.files() == before, works is not True)
                self.clean()

    def test_record_of_the_version_before(self):
        """R2.3.2 停在一條連新的、一條連原來的（另見 test_version_before_took_another_code）：檔案都是原來的，記錄裡沒有還沒做的事。選單上說得出來；換了新版的設定包（選單 6），
        新的程式接著做就會換好，不用人做別的，連著原來那台的那一條不動。"""
        h, g, w = self.site(switch_off=True)
        before = self.files()
        limit = 10**9
        self.taken("refused", lambda n: w.now < limit)
        self.assertFalse(w.run(100))
        rec = json.loads((self.d/"change.json").read_text())
        for k in ("at", "todo"):
            rec.pop(k)
        rec.update(phase="wait", side="old", todo=[], boot=w.path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                   since={"users": w.now - 300, "admin": w.units[LINKS[1]].enter - 2})
        (self.d/"change.json").write_text(json.dumps(rec))
        h.path("/srv/tp-vm/tp-direct-change.py").write_text("raise SystemExit  # the version before\n")
        kept = self.runs()
        out, _ = h.call(lambda: g.direct_state(self.st))
        self.assertEqual(out.count("連上跳板機了"), 1, out)
        self.assertIn(f"連著的是 {OTHER}:22", out)
        self.assertIn("先選 6「套用新版的設定包」", out)
        limit = 0
        with patch.object(g, "gpu_status"):
            out, why = h.call(lambda: g.gpu_kit(self.st), "y")
        self.assertIsNone(why, out)
        self.assertEqual((w.where(), self.files(), self.result(), w.due()), ([self.a, self.a], before, "back", False))
        self.assertEqual((self.runs()[1], w.needless), (kept[1], []))
        self.clean()

    def test_new_kit_in_the_middle_of_a_change(self):
        """正在換設定的時候換了新版的設定包（選單 6）：不管做到哪一步，都由新的程式接著做完；舊的不會留著繼續做。"""
        for phase in ("request", "try", "new", "old", "wait"):
            with self.subTest(phase=phase):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before, h.auto = self.files(), False
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                b.ports = {26022: "something else"} if phase in ("old", "wait") else {}
                asked = lambda: sum(" restart " in x and LINKS[0] in x for x in w.calls)        # 第一次是換過去
                w.fault = lambda args: "refused" if phase == "wait" and args[0] == "restart" and LINKS[0] in args and asked() > 1 else None
                with patch.object(g, "direct_follow", lambda ident: "same"):
                    self.paste(OTHER, 22, "y")

                def there():
                    rec = self.d/"change.json"
                    return rec.exists() and json.loads(rec.read_text())["phase"] == phase
                if phase != "request":
                    w.watch = lambda: (_ for _ in ()).throw(Killed) if there() else None
                    with self.assertRaises(Killed):
                        w.run()
                    w.watch, w.fault = lambda: None, lambda args: None
                h.path("/srv/tp-vm/tp-direct-change.py").write_text("raise SystemExit  # the version before\n")
                h.auto = True
                with patch.object(g, "gpu_status"):
                    out, why = h.call(lambda: g.gpu_kit(self.st), "y")
                self.assertIsNone(why, out)
                self.assertFalse(w.due(), out)
                if phase in ("request", "try"):
                    self.assertEqual((self.result(), w.where()), ("new", [b, b]))
                else:
                    self.assertEqual((self.result(), w.where(), self.files()), ("back", [self.a, self.a], before))
                self.clean()

    def test_version_before_took_another_code(self):
        """R2.3.2 停在一條連新的、一條連原來的，又接了另一個直連碼、還沒有開始換：這時它的記錄裡已經沒有上一次的情形。
        新的程式接著做：不當成兩條都連著原來那台。"""
        h, g, w = self.apart(["users"])
        before, runs, begin = self.files(), self.runs(), w.now
        h.auto, self.c.ports = False, {26022: "something else"}
        with patch.object(g, "direct_follow", lambda ident: "same"):
            self.paste("100.64.3.50", 22, "y")
        (self.d/"request").rename(self.d/"next")
        (self.d/"old").mkdir()
        for name, path in (("users.conf", self.d/"users.conf"), ("admin.conf", self.d/"admin.conf"), ("unit", h.path(UNIT))):
            shutil.copy2(path, self.d/"old"/name)
        rec = json.loads((self.d/"next/change.json").read_text())
        rec.pop("apart")
        (self.d/"change.json").write_text(json.dumps({**rec, "todo": []}))
        w.fault = lambda args: "refused" if args[0] == "restart" and LINKS[0] in args and w.now < begin + 65 else None
        self.assertTrue(w.run())
        self.assertEqual((self.result(), w.where(), self.files(), self.runs()[1]), ("back", [self.a, self.a], before, runs[1]), w.said)
        self.clean()

    def test_no_invocation_id(self):
        """systemctl show 沒有回答 InvocationID：用連上的時間分辨。換得成、換得回來，也不會一直重新啟動連著的。"""
        h, g, w = self.site(switch_off=True)
        w.nameless, before = True, self.files()
        out, why, asked = self.taken("refused")
        self.assertEqual((why, self.result(), w.where(), self.files()), (None, "back", [self.a, self.a], before), out)
        self.b.ports.clear()
        w.fault = lambda args: None
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), w.where(), w.needless), (None, "new", [self.b, self.b], []), out)
        # 同事用：換過去、換回來、再換過去；管理用：換回來、再換過去
        self.assertEqual([len([n for _, n in w.ups if n == x]) for x in LINKS], [3, 2])
        self.clean()

    def test_unit_files_are_not_read_again(self):
        """systemd 不肯重新讀取單元檔：還沒動到連線的話就不換，連線一次都不斷；換回來的時候照樣換回來，之後再讀。"""
        h, g, w = self.site(switch_off=True)
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        before, runs = self.files(), self.runs()
        w.fault = lambda args: "refused" if args[0] == "daemon-reload" else None
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), self.runs(), self.files()), (None, "same", runs, before), out)
        self.assertIn("✗ 沒有換，原來的設定和連線都沒有動過", out)
        w.fault = lambda args: "refused" if args[0] == "daemon-reload" and b.logins == 2 and w.now < end else None
        end = w.now + 60                    # 試著登入都成功了，要換的時候才不肯：照舊的服務重新啟動的話，連不到新的位址
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), self.runs(), self.files(), b.logins), (None, "back", runs, before, 2), out)
        self.assertIn("！換到一半這台出了問題：systemctl daemon-reload 沒有成功", out)
        b.ports = {26022: "something else"}
        w.fault = lambda args: "refused" if args[0] == "daemon-reload" and w.units[LINKS[0]].jump is b else None
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), w.where(), self.files()), (None, "back", [self.a, self.a], before), out)
        self.clean()

    def test_stop_is_refused(self):
        """換以前就停著的那一條，換回來時也要停掉；systemd 沒有接受的話再要求，停掉了才算做完，不會讓它一直連著新的那台。"""
        h, g, w = self.site()
        w.command(["systemctl", "stop", LINKS[0]])
        b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        b.ports, asked = {26022: "something else"}, []

        def fault(args):
            if args[:2] == ["stop", "--no-block"]:
                asked.append(args)
                return "refused" if len(asked) < 9 else None         # 比管理用那一條連回去、維持住的時間還久
            return None
        w.fault = fault
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), w.where(), len(asked)), (None, "back", [None, self.a], 9), out)
        self.assertEqual(w.units[LINKS[0]].state, "inactive")
        self.clean()

    def test_program_checks_the_originals(self):
        """換設定的程式自己也看一次：原來的設定、主機金鑰、單元檔或私鑰缺了，或指到別的地方，就換不回來，所以不換；連著的連線不動。"""
        lost = {f: [f] for f in ("users.conf", "admin.conf", "known_hosts", UNIT, "users.key", "admin.key")}
        for name, files in {**lost, **ASTRAY, **ONLY_THE_RECORD}.items():
            said = "換了以後會換不回來" + ("，缺了" if name in lost else "")
            with self.subTest(name=name):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                h.auto = False
                with patch.object(g, "direct_follow", lambda ident: "same"):
                    self.paste(OTHER, 22, "y")
                self.lose(*files)           # 交出去以後才不見的（或被改過的）
                runs = self.runs()
                self.assertTrue(w.run())
                self.assertEqual((self.result(), self.runs(), w.where(), b.logins), ("same", runs, [self.a, self.a], 0))
                log = json.loads((self.d/"last.json").read_text())["log"][-1]
                self.assertIn(f"{said}：/{self.part(files[0])[1].relative_to(h.root)}", log)
                for f in files:
                    self.assertIn(f"/{self.part(f)[1].relative_to(h.root)}", log)
                self.assertIn(UNIT.rsplit("/", 1)[1], w.loaded)         # 沒有讓 systemd 忘記連著的那兩條
                if name.endswith(".key"):
                    continue
                # 只換金鑰也一樣：不換，也就不印出新的直連金鑰碼
                shutil.rmtree(self.w/"gpu")
                h, g, w = self.site(switch_off=True)
                runs, real = self.runs(), h.answer

                def answer(name, cmd):
                    if cmd[1:] == ["restart", CHANGE]:
                        self.lose(*files)
                    return real(name, cmd)
                with patch.object(h, "answer", answer):
                    out, why = h.call(lambda: g.direct_begin(self.st), "", "y")
                self.assertIn("沒有換金鑰，照用原來的", why)
                self.assertIn(f"{said}：", out)
                self.assertEqual((self.dkey(out), self.result(), self.runs(), w.where()), (None, "same", runs, [self.a, self.a]))
                self.assertFalse(list(self.d.glob("*.new")))

    def test_changed_while_the_script_asks(self):
        """腳本檢查過以後，停在問題上的時候檔案才被改過（known_hosts 換成別的主機金鑰）：交給程式的是記下的直連碼說的，所以程式看得出來，不換。"""
        h, g, w = self.damaged([])

        def answer(prompt):
            if re.search("改連到|換成新的？|執行？", prompt):
                self.lose(*WRONG_HOST)
                return "y"
            return self.code(OTHER, 22) if "貼上直連碼" in prompt else ""
        old = h.path(UNIT).read_text().replace("RestartSec=10", "RestartSec=30")
        for name, act, unit in (("another code", g.direct_connect, None), ("new keys", g.direct_begin, None), ("new kit", g.gpu_kit, old)):
            with self.subTest(name=name):
                h, g, w = self.damaged([])
                h.path(UNIT).write_text(unit or h.path(UNIT).read_text())
                w.reload()
                runs = self.runs()
                with patch.object(g, "gpu_status"):
                    out, why = h.call(lambda: getattr(g, act.__name__)(self.st), answer)
                self.assertIn("✗ 沒有換。原來的設定和連線都沒有動過。原來的設定指到別的地方", out)
                self.assertIn(f"/etc/tp-direct/known_hosts 裡不是 {JUMP}:22 的主機金鑰", out)
                self.assertEqual((self.result(), self.runs(), self.b.logins, self.dkey(out)), ("same", runs, 0, None))

    def test_two_host_keys(self):
        """known_hosts 裡有兩把主機金鑰，ssh 哪一把都接受：只能有一把。沒有記下直連碼時也說得出來。"""
        for record in (True, False):
            with self.subTest(record=record):
                h, g, w = self.damaged([])
                if not record:
                    self.st["direct"].pop("jump")
                (self.d/"known_hosts").write_text((self.d/"known_hosts").read_text() + f"tp-jump {support.key()}\n")
                how, bad, lost = self.checked()
                self.assertEqual((how, list(bad), lost), ("broken", ["known_hosts"], []))
                self.assertIn("主機金鑰和這台記下的直連碼不同" if record else "有 2 把主機金鑰", bad["known_hosts"])
                runs = self.runs()
                out, why = h.call(lambda: g.direct_connect(self.st), "", "") if record else self.agree(self.code(JUMP, 22))
                self.assertEqual((why, self.files(), self.runs(), self.checked()[0]), (None, self.whole, runs, "ready"), out)

    def test_record_of_another_jump(self):
        """這台記下的是別台的（以前的），設定檔和連線都是現在這一台：照檔案比，不會因為和記下的不同就說壞了，也不照它補。"""
        h, g, w = self.damaged([])
        self.st["direct"]["jump"] = dict(self.st["direct"]["jump"], jump=OTHER, hostkey=self.b.hostkey)
        self.assertEqual(self.checked(), ("ready", {}, []))
        for files in (NO_KEY, WRONG_KEY):
            with self.subTest(files=files):
                self.lose(*files)
                self.assertEqual((self.checked()[0], list(self.checked()[1])), ("broken", ["admin"]))
                before, runs = direct.tree(self.d), self.runs()
                out, why = h.call(lambda: g.direct_connect(self.st), self.code(OTHER, 22))
                self.assertIn("先貼上現在這台跳板機的直連碼", why)
                self.assertEqual((direct.tree(self.d), self.runs()), (before, runs))
                out, why = h.call(lambda: g.direct_connect(self.st), self.code(JUMP, 22), "")
                self.assertEqual((why, self.files(), self.runs(), self.st["direct"]["jump"]["jump"]), (None, self.whole, runs, JUMP), out)
                self.st["direct"]["jump"] = dict(self.st["direct"]["jump"], jump=OTHER, hostkey=self.b.hostkey)
        out, why = self.paste(OTHER, 22, "y")           # 照樣換得過去：程式也不拿那一台的來核對
        self.assertEqual((why, self.result(), w.where()), (None, "new", [self.b, self.b]), out)

    def test_other_ways_to_write_the_same(self):
        """ssh 也接受的寫法（大小寫、等號、引號、方括號、true、註解、空行）：腳本和換設定的程式都當成一樣，不會一個說齊全、另一個不肯換。"""
        for name, old, new in (("users.conf", "  StrictHostKeyChecking yes", "\tstricthostkeychecking = \"True\""),
                               ("admin.conf", "  ExitOnForwardFailure yes", "  EXITONFORWARDFAILURE=Yes  "),
                               ("admin.conf", " 127.0.0.1:22", " [127.0.0.1]:22"), ("users.conf", " 172.31.251.2:2222", " [172.31.251.2]:2222"),
                               ("users.conf", "  LogLevel INFO", "# HostName 192.0.2.1\n\n  LogLevel VERBOSE\n  ServerAliveInterval 20"),
                               ("users.conf", "  LogLevel INFO", "  LogLevel INFO\n  StrictHostKeyChecking no"),     # ssh 只看第一個
                               ("known_hosts", "\n", " jump host\n\n# another line\n")):
            with self.subTest(new=new):
                h, g, w = self.damaged([])
                text = (self.d/name).read_text()
                self.assertEqual(len(re.findall(re.escape(old) + "$", text, re.M)) if old != "\n" else text.count(old), 1)
                (self.d/name).write_text(re.sub(re.escape(old) + ("$" if old != "\n" else ""), lambda m: new, text, flags=re.M))
                self.assertEqual(self.checked(), ("ready", {}, []))
                out, why = self.paste(OTHER, 22, "y")
                self.assertEqual((why, self.result()), (None, "new"), out)

    def test_program_without_a_record(self):
        """這台沒有記下連到哪一台：和交出去的時候比，之後才被改過的照樣不換。R2.3.3 的腳本交出去的沒有說要比什麼：照以前的方式換。"""
        for old in (False, True):
            for name, files in {"changed later": WRONG_HOST, "the key": NO_KEY, "nothing": []}.items():
                with self.subTest(old=old, name=name):
                    shutil.rmtree(self.w/"gpu", ignore_errors=True)
                    h, g, w = self.site(switch_off=True)
                    b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                    self.st["direct"].pop("jump")
                    h.auto = False
                    with patch.object(g, "direct_follow", lambda ident: "same"):
                        self.paste(OTHER, 22, "y")
                    if old:
                        path = self.d/"request/change.json"
                        rec = json.loads(path.read_text())
                        self.assertIsInstance(rec.pop("check"), dict)
                        path.write_text(json.dumps(rec))
                    self.lose(*files)
                    self.assertTrue(w.run())
                    same = bool(files) and not old
                    self.assertEqual((self.result(), w.where()), ("same", [self.a, self.a]) if same else ("new", [b, b]), w.said)

    def test_program_does_not_check_what_was_not_connected(self):
        """原來就沒有連著的那一條，沒有連線要換回去：它的設定指到別的地方，不會擋住換到新的跳板機。連著的那一條才要換得回來。"""
        for down, files, result in ((KINDS, NO_KEY, "new"), (KINDS, WRONG_HOST, "new"), (("admin",), NO_KEY, "new"),
                                    (("admin",), WRONG_HOST, "same"), (("users",), NO_KEY, "same")):
            with self.subTest(down=down, files=files):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                self.a.keys = {k: v for k, v in self.a.keys.items() if k not in down}       # 原來的跳板機不收這幾把了
                w.kick(self.a)
                w.advance(w.now + 60)
                h.auto = False
                with patch.object(g, "direct_follow", lambda ident: "same"):
                    self.paste(OTHER, 22, "y")
                self.lose(*files)
                self.assertTrue(w.run())
                there = [b, b] if result == "new" else [None if k in down else self.a for k in KINDS]
                self.assertEqual((self.result(), w.where()), (result, there), w.said)

    # ---- 設定過，但是檔案不完整，或指到別的地方 ----

    def part(self, f):
        """lose 的寫法：(怎麼了, 檔案, 其他的)。"""
        how = f[0] if f[0] in WHY else ""
        what, _, name = f[len(how):].rpartition(" ")
        return how, self.h.path(name) if "/" in name else self.d/name, what

    def lose(self, *files):
        """弄丟這些檔案。連著的連線不受影響：ssh 只在啟動時讀它們。~ 開頭的只剩一半；-X 少了有 X 的那一行；? 多了一行 ssh 不認得的；
        !uid:gid:mode 內容沒有壞，但是擁有者和權限變成這樣（帳號 tp-direct 是 990:990）；=A>B 有 A 的地方變成 B；* 換成另一把主機金鑰；@F 內容是原來的 F。"""
        self.h.world.torn = True
        for how, p, what in map(self.part, files):
            if how == "~":
                p.write_bytes(p.read_bytes()[:p.stat().st_size // 2])
            elif how == "-":
                p.write_text("".join(x for x in p.read_text().splitlines(True) if f"  {what} " not in x))
            elif how == "?":
                p.write_text(p.read_text() + "  Compresion yes\n")
            elif how == "=":
                old, new = what.split(">")
                self.assertEqual(len(re.findall(re.escape(old) + r"\b", p.read_text())), 1)
                p.write_text(re.sub(re.escape(old) + r"\b", new, p.read_text()))
            elif how == "*":
                p.write_text(f"tp-jump {support.key()}\n")
            elif how == "@":
                p.write_bytes(self.whole[what])
            elif how == "!":
                uid, gid, mode = what.split(":")
                os.setxattr(p, "user.tp-owner", f"{uid}:{gid}".encode())
                p.chmod(int(mode, 8))
            else:
                p.unlink()

    def named(self, f):
        """腳本怎樣說這個檔案。"""
        how, p, _ = self.part(f)
        why = "不完整，或和其他設定檔對不上" if how == "=" and p.suffix != ".conf" else WHY[how]
        return f"/{p.relative_to(self.h.root)}{'/' if p.is_dir() else ''}：{why}"

    def damaged(self, files, **k):
        """設定好直連、兩條都連著，然後缺了 files。另一台跳板機是 self.b，接受這台的金鑰。"""
        shutil.rmtree(self.w/"gpu", ignore_errors=True)
        h, g, w = self.site(switch_off=True)
        self.b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
        self.whole = self.files()
        self.lose(*files)
        return h, g, w

    def reported(self, files, name, why):
        """R2.3.3 獨立複審回報的情形：檔案都在、格式也對，兩條都連著，但是 files 指到別的地方，斷線以後連不回來。說得出是哪一個檔案；沒有補就
        不換，連著的一次都沒有斷；補回來也不會斷，之後新的跳板機管理用的埠被佔用時，兩條都連回原來那台；換得過去的照樣換。"""
        with self.subTest("found"):
            h, g, w = self.damaged(files)
            how, bad, lost = self.checked()
            self.assertEqual((how, list(bad), lost), ("broken", [name], []))
            self.assertIn(why, bad[name])
            self.assertIn(why, h.call(lambda: g.direct_state(self.st))[0])
        with self.subTest("not repaired"):
            h, g, w = self.damaged(files)
            self.b.ports = {26022: "something else"}
            runs, before = self.runs(), direct.tree(h.path("/etc"))
            out, stop = h.call(lambda: g.direct_connect(self.st), lambda prompt: self.code(OTHER, 22) if "貼上直連碼" in prompt else
                               "n" if "現在補回來" in prompt else "y")
            self.assertIn("沒有換。原來的設定檔不完整，或指到別的地方", stop or out)
            self.assertEqual((self.runs(), w.where(), self.b.logins, direct.tree(h.path("/etc"))), (runs, [self.a, self.a], 0, before))
        for ports, result in (({26022: "something else"}, "back"), ({}, "new")):
            with self.subTest("repaired", result=result):
                h, g, w = self.damaged(files)
                self.b.ports, runs, seen = dict(ports), self.runs(), []
                real = g.direct_request
                with patch.object(g, "direct_request", lambda *a, **k: (seen.append((self.runs(), self.files())), real(*a, **k))[1]):
                    out, stop = self.agree(self.code(OTHER, 22))
                there = self.a if result == "back" else self.b
                self.assertEqual({k: x and x.hostkey for k, x in zip(KINDS, w.where())}, dict.fromkeys(KINDS, there.hostkey), out)
                self.assertEqual((stop, self.result()), (None, result), out)
                self.assertEqual(seen, [(runs, self.whole)])            # 交給程式以前就補好了，連線沒有斷
                if result == "back":
                    self.assertEqual(self.files(), self.whole)
                    self.assertIn("✓ 已經恢復原來的設定：兩條都連回", out)
                w.torn = False
                w.reboot()                  # 之後重新開機，兩條都連得回來
                w.advance(w.now + 60)
                self.assertEqual(w.where(), [there, there])

    def test_reported_key_file_is_not_there(self):
        """複審的情形 1：admin.conf 的 IdentityFile 指到不存在的私鑰，標準位置的 admin.key 還在。"""
        self.reported(NO_KEY, "admin", "/etc/tp-direct/gone.key，應該是 ")

    def test_reported_key_of_the_other_connection(self):
        """複審的情形 2：admin.conf 的 IdentityFile 指到同事用的 users.key。"""
        self.reported(WRONG_KEY, "admin", "/etc/tp-direct/users.key，應該是 ")

    def test_reported_another_host_key(self):
        """複審的情形 3：known_hosts 的格式正確，但是存的主機金鑰和這台記下的（可信的）直連碼不同。"""
        self.reported(WRONG_HOST, "known_hosts", "主機金鑰和這台記下的直連碼不同")

    def test_host_key_conflict_is_not_guessed(self):
        """known_hosts 和記下的直連碼不同（或不見了），跳板機現在用的又不是記下的那一把，或連不到它：不知道是哪一邊舊了，不寫、不換，也不接受
        別的主機金鑰。貼上現在這台跳板機的直連碼才補得回來，連線不斷；之後換不成時兩條都換得回來。"""
        for files in (WRONG_HOST, ["*known_hosts", "? known_hosts"], ["known_hosts"], ["~known_hosts"]):
            for live in ("the one in the file", "a third one", "out of reach"):
                with self.subTest(files=files, live=live):
                    h, g, w = self.damaged(files)
                    text, runs = (self.d/"known_hosts").read_text() if files != ["known_hosts"] else "", self.runs()
                    if "known_hosts" in files[0] and "*" not in files[0]:       # 不見了，或只剩一半
                        if live == "the one in the file":
                            continue
                        if live == "out of reach":          # 只有記下的可以用：照它補
                            self.a.up = False
                            out, why = h.call(lambda: g.direct_connect(self.st), "", "")
                            self.assertEqual((why, self.files(), self.runs()), (None, self.whole, runs), out)
                            continue
                    if live == "out of reach":              # 連著的還在，只是現在連不進去
                        self.a.up = False
                    else:                                   # 跳板機換過主機金鑰
                        self.a.hostkey = support.key() if live == "a third one" else " ".join(text.split()[1:3])
                    before = direct.tree(self.d)
                    out, why = self.agree(self.code(OTHER, 22))
                    self.assertIn("沒有換。原來的設定檔不完整，或指到別的地方", why)
                    self.assertIn("現在連不到跳板機" if live == "out of reach" else g.fingerprint(self.a.hostkey), out)
                    self.assertIn("先不補", out)
                    self.assertNotIn("現在補回來", out)
                    self.assertIn("不能換金鑰", h.call(lambda: g.direct_begin(self.st), "", "y")[1])
                    self.assertEqual((direct.tree(self.d), self.runs(), self.b.logins), (before, runs, 0))
                    if live == "out of reach":
                        self.assertIsNotNone(self.agree(self.code(JUMP, 22))[1])
                        self.assertEqual((direct.tree(self.d), self.runs()), (before, runs))
                        continue
                    out, why = self.agree(self.code(JUMP, 22))
                    self.assertEqual((why, self.runs(), self.checked()[0]), (None, runs, "ready"), out)
                    self.assertIn("和這台現在的設定相同，不用換", out)
                    self.assertEqual((self.d/"known_hosts").read_text(), f"tp-jump {self.a.hostkey}\n")
                    self.assertEqual(self.st["direct"]["jump"]["hostkey"], self.a.hostkey)
                    self.b.ports = {26022: "something else"}
                    out, why = self.paste(OTHER, 22, "y")
                    self.assertEqual((why, self.result(), w.where()), (None, "back", [self.a, self.a]), out)

    def test_astray_and_the_old_jump_is_gone(self):
        """檔案指到別的地方，原來的跳板機也已經連不上了：照樣換得到新的那一台。先補回來再換，或不補、另外答應以後從頭設定。"""
        for files in (NO_KEY, WRONG_KEY, WRONG_HOST):
            for mend in ("y", "n"):
                with self.subTest(files=files, mend=mend):
                    h, g, w = self.damaged(files)
                    w.switch_off(self.a)
                    w.advance(w.now + 60)
                    out, why = h.call(lambda: g.direct_connect(self.st), lambda prompt: self.code(OTHER, 22) if "貼上直連碼" in prompt else
                                      mend if "現在補回來" in prompt else "y")
                    self.assertEqual((why, w.where(), self.st["direct"]["jump"]["jump"]), (None, [self.b, self.b], OTHER), out)
                    self.assertEqual("放棄原來的設定" in out, mend == "n" or files == WRONG_HOST)
                    self.assertEqual(self.checked(), ("ready", {}, []))

    def test_result_that_is_not_recorded_yet(self):
        """跳板機換了主機金鑰，背景剛換好，這台還沒有記下來（腳本先結束了）：照剛換好的比，不會說主機金鑰不對。"""
        h, g, w = self.site(switch_off=True)
        self.a.hostkey = support.key()
        with patch.object(g, "direct_news"):
            out, why = self.paste(JUMP, 22, "y")
        self.assertEqual((why, self.result(), w.where()), (None, "new", [self.a, self.a]), out)
        self.assertNotEqual(self.st["direct"]["jump"]["hostkey"], self.a.hostkey)
        self.assertEqual(self.checked(), ("ready", {}, []))
        self.assertIn("上次換直連設定的結果", h.call(lambda: g.direct_next(self.st))[0])
        self.assertEqual((self.st["direct"]["jump"]["hostkey"], self.checked()[0]), (self.a.hostkey, "ready"))

    def test_ssh_port_of_this_host_changed(self):
        """這台的 SSH 換了埠，管理用的還轉到舊的埠：說得出來。補回來只寫設定檔、連線不斷；再貼一次同樣的直連碼才重新連過，轉到新的埠。
        沒有記下直連碼時，貼上現在這台的也一樣。沒有再貼就換到別台的話，換不成也是照新的埠連回來。"""
        for record, then in ((True, "same"), (False, "same"), (True, "other")):
            with self.subTest(record=record, then=then):
                h, g, w = self.damaged([])
                h.sshd(first="Port 2222\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n")
                if not record:
                    self.st["direct"].pop("jump")
                runs, new = self.runs(), "RemoteForward 127.0.0.1:26022 127.0.0.1:2222\n"
                self.assertIn("應該是 127.0.0.1:26022 127.0.0.1:2222", h.call(lambda: g.direct_state(self.st))[0])
                if record:
                    out, why = h.call(lambda: g.direct_connect(self.st), "y", "")
                    self.assertIsNone(why, out)
                    self.assertIn("再貼一次現在這台跳板機的直連碼", out)
                    self.assertEqual((self.runs(), w.units[LINKS[1]].used["to"]), (runs, ["127.0.0.1:22"]))
                    self.assertIn(new, (self.d/"admin.conf").read_text())
                    self.assertEqual(self.checked()[0], "ready")
                self.b.ports = {26022: "something else"}
                out, why = self.agree(self.code(JUMP if then == "same" else OTHER, 22))
                self.assertEqual((why, self.result(), w.where()), (None, "new" if then == "same" else "back", [self.a, self.a]), out)
                self.assertEqual(w.units[LINKS[1]].used["to"], ["127.0.0.1:2222"])
                self.assertIn(new, (self.d/"admin.conf").read_text())
                if then == "same":          # 已經重新連過了：再貼就不用換
                    runs = self.runs()
                    out, why = self.paste(JUMP, 22)
                    self.assertIn("和這台現在的設定相同，不用換", out)
                    self.assertEqual((why, self.runs()), (None, runs))

    def test_ssh_ports_that_are_right(self):
        """這台的 sshd 有兩個埠時，管理用的轉到哪一個都對；它的設定寫錯了、看不出來時，不說設定檔有問題。
        最後是手冊的做法：新的埠寫在前面、兩個都開著，再貼一次直連碼，之後才關掉原來的埠。"""
        h, g, w = self.site(switch_off=True)
        for text in ("Port 22\nPort 2222\n", "Port 2222\nPort 22\n"):
            h.sshd(first=text)
            self.assertEqual(self.checked(), ("ready", {}, []))
        h.config.write_text("NoSuchOption yes\n")
        path = self.d/"admin.conf"
        for text in (path.read_text(), path.read_text().replace(" 127.0.0.1:22", " [127.0.0.1]:22")):
            path.write_text(text)
            self.assertEqual(self.checked(), ("ready", {}, []))
        h.sshd(first="Port 2222\nPort 22\n")
        out, why = self.agree(self.code(JUMP, 22))
        self.assertEqual((why, self.result(), w.where()), (None, "new", [self.a, self.a]), out)
        self.assertEqual(w.units[LINKS[1]].used["to"], ["127.0.0.1:2222"])
        h.sshd(first="Port 2222\n")
        self.assertEqual(self.checked(), ("ready", {}, []))

    def test_damaged_then_another_jump(self):
        """直連正常連著，但是設定檔缺了一部分，或指到別的地方，這時貼上另一台的直連碼：不當成第一次設定。先照原來的補回來（連線不斷），
        再照平常的方式換；新的那台不接受金鑰時原來的連線一次都沒有斷，埠被佔用時換回來。"""
        for name, files in {**DAMAGE, **ASTRAY, **ONLY_THE_RECORD}.items():
            for case, result in (("refused", "same"), ("taken", "back"), ("works", "new")):
                with self.subTest(name=name, case=case):
                    h, g, w = self.damaged(files)
                    runs = self.runs()
                    self.b.keys = {} if case == "refused" else self.b.keys
                    self.b.ports = {26022: "something else"} if case == "taken" else {}
                    out, why = self.agree(self.code(OTHER, 22))
                    there = self.b if case == "works" else self.a
                    self.assertEqual((why, w.where(), w.due()), (None, [there, there], False), out)
                    self.assertEqual(self.result(), result, out)
                    self.assertIn("這台設定過直連，但是有檔案不能用了", out)
                    self.assertEqual("擁有者和權限可以改回來，檔案的內容不動" in out, any(f[0] == "!" for f in files))
                    self.assertEqual("Bad configuration option: compresion）" in out, any(f[0] == "?" for f in files))
                    for f in files:
                        self.assertIn(self.named(f), out)
                    if case == "refused":
                        self.assertEqual(self.runs(), runs)
                    if case != "works":
                        self.assertEqual(self.files(), self.whole)
                    self.assertEqual(self.st["direct"]["jump"]["jump"], OTHER if case == "works" else JUMP)
                    for how, p, _ in map(self.part, files):             # 內容不對的那一份留著
                        self.assertEqual(p.with_name(p.name + ".tp-bak").exists(), how in ("~", "-", "?", "=", "*"), p)
                        p.with_name(p.name + ".tp-bak").unlink(missing_ok=True)
                    self.clean()
                    # 之後重新開機，兩條都連得回來
                    w.torn = False
                    w.reboot()
                    w.advance(w.now + 60)
                    self.assertEqual(w.where(), [there, there])
                    self.assertEqual([w.units[n].used["to"] for n in LINKS],
                                     [[f"172.31.251.2:{x}" for x in range(2222, 2300)], ["127.0.0.1:22"]])

    def test_damaged_and_not_repaired(self):
        """選擇先不補：什麼都不換、不寫，連著的連線不動；換金鑰也不行。單元檔缺了的時候，選單 6 也停下來。"""
        for name, files in {**DAMAGE, **ASTRAY, **ONLY_THE_RECORD}.items():
            with self.subTest(name=name):
                h, g, w = self.damaged(files)
                if UNIT not in files and "~" + UNIT not in files:       # 服務是舊版的：選單 6 本來會換它，再重新連線
                    h.path(UNIT).write_text(h.path(UNIT).read_text().replace("RestartSec=10", "RestartSec=30"))
                runs, before = self.runs(), direct.tree(h.path("/etc"))
                out, why = h.call(lambda: g.direct_connect(self.st), "n", self.code(OTHER, 22))
                self.assertIn("沒有換。原來的設定檔不完整", why)
                why = h.call(lambda: g.direct_begin(self.st), "n", "", "y")[1]
                self.assertIn("不能換金鑰", why)
                h.path("srv/tp-vm/tp-vm-check.py").write_text("old\n")
                with patch.object(g, "gpu_status"):
                    out, why = h.call(lambda: g.gpu_kit(self.st), "n", *([] if any(UNIT in f for f in files) else ["y"]))
                if any(UNIT in f for f in files):
                    self.assertIn("補回來以前先不換其他檔案", why)
                    self.assertEqual(h.path("srv/tp-vm/tp-vm-check.py").read_text(), "old\n")
                else:
                    self.assertIsNone(why, out)
                    self.assertIn("直連的服務這次不換", out)
                    self.assertNotEqual(h.path("srv/tp-vm/tp-vm-check.py").read_text(), "old\n")
                after = {k: v for k, v in direct.tree(h.path("/etc")).items() if not re.search("tp-direct-change|tp-vm-", k)}
                self.assertEqual(after, {k: v for k, v in before.items() if not re.search("tp-direct-change|tp-vm-", k)})
                self.assertEqual((self.runs(), w.where()), (runs, [self.a, self.a]))

    def test_damaged_then_new_keys_or_new_kit(self):
        """缺了檔案的時候換金鑰、換新版的設定包（選單 6）：一樣先補回來。正在用的金鑰不會被覆寫，連著的連線不會重新啟動。"""
        for name, files in {**DAMAGE, **ASTRAY, **ONLY_THE_RECORD}.items():
            with self.subTest(name=name):
                h, g, w = self.damaged(files)
                runs, old = self.runs(), self.keys()
                h.patience = 100
                out, why = h.call(lambda: g.direct_begin(self.st), "", "", "y")
                self.assertIsNone(why, out)
                self.assertEqual((self.runs(), self.keys(), self.files()), (runs, old, self.whole))
                new = self.keys(".new")
                self.assertEqual(len({*old.values(), *new.values()}), 4)
                self.a.keys = new
                w.kick(self.a)
                self.assertTrue(w.run(200))
                self.assertEqual((w.where(), self.keys()), ([self.a, self.a], new))
                # 選單 6
                h, g, w = self.damaged(files)
                runs = self.runs()
                h.path("srv/tp-vm/tp-vm-check.py").write_text("old\n")
                with patch.object(g, "gpu_status"):
                    out, why = h.call(lambda: g.gpu_kit(self.st), "", "y")
                self.assertIsNone(why, out)
                self.assertEqual((self.runs(), self.files(), w.where()), (runs, self.whole, [self.a, self.a]), out)
                self.assertNotEqual(h.path("srv/tp-vm/tp-vm-check.py").read_text(), "old\n")
                self.assertIn("\nRestart=always\n", w.loaded["tp-direct@.service"])      # 斷線的話還會自己連回來

    def test_lost_keys(self):
        """私鑰不見了，或檔案裡是另一條連線的：沒有東西可以補。不能換到另一台（換不成的話換不回來），也不會直接產生一把蓋上去。準備一組新的放在旁邊，
        現在這台跳板機的管理員貼上以後，兩條都換成新的，之後才能換。中間連著的連線一次都沒有斷。"""
        for name, files in LOST_KEYS.items():
            for drops in (False, True):
                with self.subTest(name=name, drops=drops):
                    h, g, w = self.damaged(files)
                    runs, left = self.runs(), {p.name: p.read_bytes() for p in self.d.iterdir()}
                    lost = [k for k in KINDS if any(f.endswith(f"{k}.key") for f in files)]
                    out, why = h.call(lambda: g.direct_connect(self.st))
                    self.assertIn(f"{'、'.join({'users': '同事用', 'admin': '管理用'}[k] for k in lost)}的私鑰不見了或讀不出來", why or out)
                    self.assertEqual({p.name: p.read_bytes() for p in self.d.iterdir()}, left)
                    h.patience = 60
                    out, why = h.call(lambda: g.direct_begin(self.st), "")
                    self.assertIsNone(why, out)
                    self.assertIn("請對方儘快貼上", out)
                    new = self.keys(".new")
                    code = g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1]
                    self.assertEqual({k: code[k] for k in KINDS}, new)
                    self.assertEqual({k: v for k, v in left.items() if (self.d/k).read_bytes() != v}, {})
                    self.b.keys = new
                    self.assertIn("沒有換。", h.call(lambda: g.direct_connect(self.st))[1])      # 還沒問直連碼就停了
                    self.assertEqual((self.runs(), w.where()), (runs, [self.a, self.a]))
                    if drops:               # 對方還沒貼上就斷線了：有私鑰的那一條連得回來
                        w.kick(self.a)
                        self.assertFalse(w.run(120))
                        self.assertEqual(w.where(), [None if k in lost else self.a for k in KINDS])
                    self.a.keys = new
                    w.kick(self.a)
                    self.assertTrue(w.run(200))
                    self.assertEqual((w.where(), self.keys()), ([self.a, self.a], new))
                    w.torn = False
                    self.clean()
                    out, why = self.paste(OTHER, 22, "y")
                    self.assertEqual((why, self.result(), w.where()), (None, "new", [self.b, self.b]), out)

    def test_key_is_lost_and_its_link_is_down(self):
        """同事用的私鑰不見了，那一條也斷了；新的一組已經準備好。要換到的跳板機登記的就是新的那一組：沒有連著的那一條不用換得回來，
        所以可以換；換不成的話，管理用那一條照樣連回原來那台。"""
        for works in (True, False):
            with self.subTest(works=works):
                h, g, w = self.damaged(LOST_KEYS["users.key"])
                h.patience = 60
                h.call(lambda: g.direct_begin(self.st), "")
                self.b.keys = self.keys(".new")
                w.drop(LINKS[0])
                self.assertFalse(w.run(60))
                self.assertEqual(w.where(), [None, self.a])
                self.b.ports, h.patience = {} if works else {26022: "something else"}, 900
                out, why = self.paste(OTHER, 22, "y")
                self.assertEqual((why, self.result(), w.where()),
                                 (None, "new", [self.b, self.b]) if works else (None, "back", [None, self.a]), out)

    def test_files_lost_while_taking_turns(self):
        """兩組設定輪流試的時候（原來的跳板機不見了，新的還連不上）設定檔不見了：換設定的程式自己有兩組的備份，會補回來；
        選單不把它當成設定壞了，再貼一個直連碼照樣換得了。case 是之後連得上的是哪一台：新的、另外再貼的，或原來的（另外再貼的不接受金鑰）。"""
        for case, side in (("new", "new"), ("another", "new"), ("another", "old"), ("original", "old")):
            with self.subTest(case=case, side=side):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before, b, c = self.files(), Jump(support.key()), Jump(support.key(), self.keys() if case == "another" else {})
                w.jumps.update({(OTHER, 22): b, ("100.64.3.50", 22): c})
                w.switch_off(self.a)
                self.paste(OTHER, 22, "y")

                def look():                             # 輪到 side 這一組的時候不見的
                    if json.loads((self.d/"change.json").read_text())["side"] != side:
                        return w.at(1, look)
                    self.lose("users.conf")
                    if case == "new":
                        b.keys = self.keys()
                    else:
                        w.limit, self.a.up = w.now, case == "original"
                w.at(1, look)
                self.assertEqual(w.run(600), case == "new", w.said)
                if case != "new":
                    self.assertEqual(self.checked()[0], "ready")
                    self.assertNotIn("有檔案不能用了", h.call(lambda: g.direct_next(self.st))[0])
                    out, why = self.paste("100.64.3.50", 22, "y")
                    self.assertIsNone(why, out)
                there = {"new": b, "another": c, "original": self.a}[case]
                self.assertEqual((self.result(), w.where()), ("same" if case == "original" else "new", [there, there]))
                self.assertEqual(self.files() == before, case == "original")
                self.clean()

    def test_only_the_record_is_left(self):
        """只剩這台記下的直連碼，設定檔和私鑰全部不見了，連線還連著：設定檔補回來，再換一組新的金鑰；中間連線不斷。"""
        h, g, w = self.damaged([*DAMAGE["all but the keys"], *LOST_KEYS["both keys"]])
        runs = self.runs()
        out, why = h.call(lambda: g.direct_connect(self.st), "")
        self.assertIn("同事用、管理用的私鑰不見了", why)
        h.patience = 60
        out, why = h.call(lambda: g.direct_begin(self.st), "")
        self.assertIsNone(why, out)
        self.assertEqual((self.runs(), w.where()), (runs, [self.a, self.a]))
        self.a.keys = self.keys(".new")
        w.kick(self.a)
        self.assertTrue(w.run(200))
        self.assertEqual(w.where(), [self.a, self.a])
        self.assertEqual({k: v for k, v in self.files().items() if ".key" not in k}, {k: v for k, v in self.whole.items() if ".key" not in k})
        self.clean()

    def test_damaged_and_no_record(self):
        """缺了檔案，或檔案彼此對不上，也沒有記下連到哪一台：只有現在這台跳板機的直連碼能用來補，要和還在的設定、連著的位址對得上；
        貼別台的不會寫入，也不會動到連線。"""
        astray = {k: v for k, v in ASTRAY.items() if k not in ("another host key", "not this host's sshd")}     # 見各自的測試
        for name, files in {**DAMAGE, "blind": DAMAGE["admin.conf"], "nothing to compare": DAMAGE["all but the keys"], **astray}.items():
            with self.subTest(name=name):
                h, g, w = self.damaged(files)
                if all(f[0] == "!" for f in files):         # 內容沒有壞：不用直連碼就改得回來（後面那個 Enter 是先不貼）
                    self.st["direct"].pop("jump")
                    runs = self.runs()
                    out, why = h.call(lambda: g.direct_connect(self.st), "", "")
                    self.assertEqual((why, self.checked()[0], self.files(), self.runs()), (None, "ready", self.whole, runs), out)
                    continue
                w.blind = name in ("blind", "nothing to compare")
                self.st["direct"].pop("jump")
                g.save_state(self.st)
                runs, before = self.runs(), direct.tree(self.d)
                gone = " ".join(files) + (" users.conf admin.conf" if name in ("another address", "another SSH port", "another account")
                                          else "")      # 兩個設定檔不同，看不出是哪一個錯了
                for f, wrong in (("", self.code(OTHER, 22)), ("users.conf", self.code(JUMP, 22, listen=26300)),
                                 ("admin.conf", self.code(JUMP, 22, admin=26023)), ("known_hosts", self.code(JUMP, 22, hostkey=self.b.hostkey))):
                    if f and f in gone:             # 不同的地方只寫在不見了的那個檔案裡：看不出來
                        continue
                    with patch.object(g, "verify_hostkey"):
                        why = h.call(lambda: g.direct_connect(self.st), wrong)[1]
                    self.assertIn("先貼上現在這台跳板機的直連碼，把設定檔補回來", why)
                    self.assertEqual((direct.tree(self.d), self.runs()), (before, runs))
                if name == "nothing to compare":    # 沒有東西可以核對：對的也不收
                    self.assertIn("沒有換", h.call(lambda: g.direct_connect(self.st), self.code(JUMP, 22))[1])
                    self.assertEqual((direct.tree(self.d), self.runs()), (before, runs))
                    continue
                out, why = h.call(lambda: g.direct_connect(self.st), self.code(JUMP, 22), "")
                self.assertIsNone(why, out)
                self.assertIn("和這台現在的設定相同，不用換", out)
                self.assertEqual((self.files(), self.runs(), w.where()), (self.whole, runs, [self.a, self.a]))
                self.assertEqual(g.load_state()["direct"]["jump"]["jump"], JUMP)

    def test_any_trace_of_an_earlier_setup(self):
        """記下了連到哪一台、有換過設定的記錄、設成開機時啟動、正在連著：只剩其中一樣，也不是第一次設定。都沒有才是。"""
        for kept in ("the jump in the record", "the last result", "enabled", "connected", None):
            with self.subTest(kept=kept):
                h, g, w = self.damaged(["admin.conf"])
                if kept != "the jump in the record":
                    self.st["direct"].pop("jump")
                if kept == "the last result":
                    (self.d/"last.json").write_text(json.dumps({"id": "0", "result": "same", "jump": None, "from": "", "to": "", "log": [], "end": ""}))
                if kept != "enabled":
                    for n in LINKS:
                        w.wants(n).unlink()
                if kept != "connected":
                    for n in LINKS:
                        w.command(["systemctl", "stop", n])
                before = direct.tree(self.d)
                out, why = h.call(lambda: g.direct_connect(self.st), *([""] if kept == "the jump in the record" else []))
                self.assertEqual("這台設定過直連，但是有檔案不能用了" in out, kept is not None, out)
                if kept != "the jump in the record":
                    self.assertEqual(direct.tree(self.d), before)

    def test_damaged_and_not_connected(self):
        """缺了檔案，兩條也都沒有連著，又沒有原來那台的直連碼：可以放棄原來的設定、從頭設定，但是要另外答應；原來的檔案留一份。"""
        h, g, w = self.damaged(["admin.conf"])
        self.st["direct"].pop("jump")
        w.switch_off(self.a)
        w.advance(w.now + 60)
        before = direct.tree(self.d)
        out, why = h.call(lambda: g.direct_connect(self.st), self.code(OTHER, 22), "")
        self.assertIsNone(why, out)
        self.assertIn("原來那台只是暫時連不上的話先不要放棄", out)
        self.assertEqual(direct.tree(self.d), before)
        out, why = h.call(lambda: g.direct_connect(self.st), self.code(OTHER, 22), "y", "y")
        self.assertIsNone(why, out)
        self.assertEqual((w.where(), self.st["direct"]["jump"]["jump"]), ([self.b, self.b], OTHER), out)
        self.assertEqual((self.d/"users.conf.tp-bak").read_bytes(), self.whole["users.conf"])
        # 連私鑰也沒有了：缺的補一把新的，還在的不動
        h, g, w = self.damaged(["admin.conf", "admin.key", "~users.key"])
        self.st["direct"].pop("jump")
        w.switch_off(self.a)
        w.advance(w.now + 60)
        half = (self.d/"users.key").read_bytes()
        self.assertIn("先選「產生直連金鑰碼」", h.call(lambda: g.direct_connect(self.st), self.code(OTHER, 22))[1])
        out, why = h.call(lambda: g.direct_begin(self.st), "")
        self.assertIsNone(why, out)
        self.assertEqual((self.d/"users.key.tp-bak").read_bytes(), half)
        self.b.keys = self.keys()
        out, why = h.call(lambda: g.direct_connect(self.st), self.code(OTHER, 22), "y", "y")
        self.assertEqual((why, w.where()), (None, [self.b, self.b]), out)

    def test_damaged_is_reported(self):
        """缺了檔案，或檔案指到別的地方時，選單、「檢查」都說得出是哪些、會怎樣；不能停用 Switch 的入口。連線本身照樣說連著。"""
        damage = {**DAMAGE, **ASTRAY, **ONLY_THE_RECORD}
        for name, files in {**damage, **LOST_KEYS}.items():
            with self.subTest(name=name):
                h, g, w = self.damaged(files)
                st, elsewhere = dict(self.st, switch_off=0), [f for f in files if f.startswith(("=HostName", "=Port"))]
                for fn in (lambda: g.direct_state(self.st), lambda: g.direct_drop_switch(st)):
                    out, why = h.call(fn)
                    for f in files:
                        self.assertIn(self.named(f) if name in damage else self.named(f).split("：")[0] + "：", out)
                    self.assertEqual((out.count("連上跳板機了"), out.count("是這個設定檔的內容不對，見下面")),
                                     (2 - len(elsewhere), len(elsewhere)), out)
                    self.assertIn("斷線或重新開機以後，會連不回來", out)
                self.assertIn("檔案都齊全", why)
                self.assertIn("請現在就選 7 處理", h.call(lambda: g.direct_next(self.st))[0])
                self.assertNotIn("再貼一次", out)
                got = []
                with patch.object(g, "menu_loop"):          # 進選單 7 就先問要不要補
                    out, why = h.call(lambda: got.append(g.gpu_direct(self.st)), *([""] if name in damage else []))
                self.assertIsNone(why, out)
                if name in damage:
                    self.assertEqual((self.files(), w.where()), (self.whole, [self.a, self.a]))
                    self.assertNotIn("不能用了", h.call(lambda: g.direct_state(self.st))[0])
                    self.assertEqual(h.call(lambda: g.direct_next(self.st))[0], "")

    def test_connected_somewhere_else(self):
        """設定檔被改回原來那台的，連線其實還連著後來換的那一台（沒有變更在進行）：狀態說得出來，不叫人直接重新啟動；
        再貼一次直連碼不會說「不用換」，照平常的方式先試再換。這台記下的就是連著的那一台時（R2.3.4 起），設定檔才是錯的：
        先補回來，不然換不成的時候會改連另一台。"""
        for record in (None, "the one in the files", "the connected one"):
            with self.subTest(record=record):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                first = self.st["direct"]["jump"]
                files = {p: p.read_bytes() for p in (*(self.d/f for f in ("users.conf", "admin.conf", "known_hosts")), h.path(UNIT))}
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
                self.paste(OTHER, 22, "y")
                self.assertEqual(w.where(), [b, b])
                whole = self.files()
                for p, data in files.items():
                    p.write_bytes(data)
                if record != "the connected one":
                    self.st["direct"]["jump"] = first if record else None
                wrong = record == "the connected one"
                out, _ = h.call(lambda: g.direct_state(self.st))
                self.assertEqual((out.count(f"還沒有換成現在的設定（{JUMP}:22），連著的是 {OTHER}:22"), out.count("連上跳板機了")), (2, 0), out)
                self.assertEqual(("會先試過才換" in out, "有檔案不能用了" in out), (not wrong, wrong), out)
                self.assertNotIn("sudo systemctl", out)
                self.a.keys, runs = {}, self.runs()
                if wrong:
                    out, why = h.call(lambda: g.direct_connect(self.st), "n", self.code(JUMP, 22))
                    self.assertIn("沒有換", why)
                    self.assertEqual((w.where(), self.runs(), h.path(UNIT).read_bytes()), ([b, b], runs, files[h.path(UNIT)]), out)
                    out, why = h.call(lambda: g.direct_connect(self.st), "", "")
                    self.assertEqual((why, self.files(), self.runs()), (None, whole, runs), out)
                out, why = self.paste(JUMP, 22, "y")            # 那台現在不收這台的金鑰：連著的不動
                self.assertEqual((why, self.result(), w.where(), self.runs()), (None, "same", [b, b], runs), out)
                self.a.keys = self.keys()
                if wrong:
                    self.a.ports = {26022: "something else"}
                    out, why = self.paste(JUMP, 22, "y")
                    self.assertEqual((why, self.result(), w.where(), self.files()), (None, "back", [b, b], whole), out)
                    self.a.ports = {}
                out, why = self.paste(JUMP, 22, "y")
                self.assertEqual((why, self.result(), w.where()), (None, "new", [self.a, self.a]), out)
                for p in (*self.d.glob("*.tp-bak"), *h.path("/etc/systemd/system").glob("*.tp-bak")):
                    p.unlink()
                self.clean()

    def test_status_while_the_sshd_settings_are_wrong(self):
        """這台的 sshd_config 寫錯了（sshd 還照原來的執行）：直連的狀態照樣看得到。同一個 ssh 也連著 VM 和這台的 sshd，
        不論編號的先後，都不會當成跳板機。"""
        h, g, w = self.site(switch_off=True)
        for settings, w.fds in itertools.product((h.config.read_text(), "NoSuchOption yes\n"), ((3, 5), (5, 3))):
            with self.subTest(settings=settings, fds=w.fds):
                h.config.write_text(settings)
                why = h.call(g.local_ssh_port)[1]
                self.assertEqual("sshd -T 失敗" in (why or ""), "NoSuchOption" in settings, why)
                out, why = h.call(lambda: g.direct_state(self.st))
                self.assertEqual((why, out.count("連上跳板機了")), (None, 2), out)
                self.assertEqual({k: x[1] for k, x in g.direct_links().items()}, dict.fromkeys(KINDS, f"{JUMP}:22"))

    def apart(self, kinds):
        """kinds 這幾條連著的是另一台（self.b），設定檔裡是原來那台；沒有變更在進行（R2.3.2 會留下這個樣子）。"""
        shutil.rmtree(self.w/"gpu", ignore_errors=True)
        h, g, w = self.site(switch_off=True)
        files = {p: p.read_bytes() for p in (*(self.d/f for f in ("users.conf", "admin.conf", "known_hosts")), h.path(UNIT))}
        self.b, self.c = Jump(support.key(), self.keys()), Jump(support.key(), self.keys())
        w.jumps.update({(OTHER, 22): self.b, ("100.64.3.50", 22): self.c, (JUMP, 2200): self.a})
        record = self.st["direct"]["jump"]
        self.paste(OTHER, 22, "y")
        self.st["direct"]["jump"] = record
        for p, data in files.items():
            p.write_bytes(data)
        w.reload()
        for k, n in zip(KINDS, LINKS):
            if k not in kinds:
                w.drop(n)
        w.advance(w.now + 60)
        self.assertEqual(w.where(), [self.b if k in kinds else self.a for k in KINDS])
        return h, g, w

    def test_connected_somewhere_else_then_another_jump(self):
        """連著的不是設定檔裡那一台，這時換成第三台：先提醒，預設不換。不當成它本來就連著設定檔裡的那一台：換過再換回來的一定
        重新啟動；沒有動到的就讓它連著，也不說它連回原來的了。"""
        for kinds, case in ((("users",), "admin port taken"), (("users",), "not accepted"), (("admin",), "users port taken"),
                            (("admin",), "admin drops meanwhile"), (KINDS, "works"), (("admin",), "refused"),
                            (("users",), "the one in the files")):
            with self.subTest(kinds=kinds, case=case):
                h, g, w = self.apart(kinds)
                before, runs, begin = self.files(), self.runs(), w.now
                if case == "the one in the files":          # 換不成也是回到這一台：照平常的方式問
                    out, why = self.paste(JUMP, 22, "")
                    self.assertEqual((why, self.result(), w.where()), (None, "new", [self.a, self.a]), out)
                    self.assertNotIn("不是設定檔裡的", out)
                    continue
                for where in (("100.64.3.50", 22), (JUMP, 2200)):
                    out, why = self.paste(*where, "")
                    self.assertIn(f"的連線現在連著的是 {OTHER}:22，不是設定檔裡的 {JUMP}:22", out)
                    self.assertEqual((why, self.files(), self.runs(), w.due()), (None, before, runs, False), out)
                self.c.ports = {"admin port taken": {26022: "x"}, "users port taken": {26222: "x"}}.get(case, {})
                if case == "admin drops meanwhile":         # 自己重新連過以後，用的就是設定檔裡的了
                    self.c.ports = {26222: "x"}
                    w.at(10, lambda: w.drop(LINKS[1]))
                self.c.keys = {} if case == "refused" else self.c.keys
                if case == "not accepted":      # 換過去的要求一直沒有被接受：同事用那一條其實還連著原來連著的那一台
                    w.fault = lambda args: "refused" if args[0] == "restart" and LINKS[0] in args and w.now < begin + 65 else None
                out, why = self.paste("100.64.3.50", 22, "y")
                self.assertIsNone(why, out)
                if case == "works":
                    self.assertEqual((self.result(), w.where()), ("new", [self.c, self.c]), out)
                elif case == "refused":
                    self.assertEqual((self.result(), self.runs(), self.files()), ("same", runs, before), out)
                    continue
                elif kinds == ("users",) or case == "admin drops meanwhile":
                    self.assertEqual((self.result(), w.where(), self.files()), ("back", [self.a, self.a], before), out)
                    self.assertIn("✓ 已經恢復原來的設定：兩條都連回", out)
                else:
                    self.assertEqual((self.result(), w.where(), self.files()), ("back", [self.a, self.b], before), out)
                    self.assertEqual(self.runs()[1], runs[1])
                    self.assertIn(f"✓ 已經恢復原來的設定：同事用的連線連回 {JUMP}:22 了。新的設定沒有留下。"
                                  "管理用的連線沒有動過，連著的還是換以前的那一台。", out)
                self.clean()

    def test_connected_somewhere_else_and_astray(self):
        """連著的不是設定檔裡那一台，設定檔又指到別的地方：照這台記下的補回來（設定檔就是那一台的），連著的不動。"""
        for kinds in (("users",), ("admin",), KINDS):
            for files in (NO_KEY, WRONG_KEY, WRONG_HOST):
                with self.subTest(kinds=kinds, files=files):
                    h, g, w = self.apart(kinds)
                    whole, runs = self.files(), self.runs()
                    self.lose(*files)
                    self.assertEqual(self.checked()[0], "broken")
                    out, why = h.call(lambda: g.direct_connect(self.st), "", "")
                    self.assertEqual((why, self.files(), self.runs(), self.checked()[0]), (None, whole, runs, "ready"), out)
                    if files != WRONG_HOST:             # 沒有記下連到哪一台：檔案和連線說的不同，不知道哪一邊才對
                        self.lose(*files)
                        self.st["direct"].pop("jump")
                        before = direct.tree(self.d)
                        out, why = h.call(lambda: g.direct_connect(self.st), self.code(JUMP, 22))
                        self.assertIn("沒有換", why)
                        self.assertEqual((direct.tree(self.d), self.runs()), (before, runs))

    def test_link_drops_while_the_service_file_is_missing(self):
        """單元檔不見了，systemd 又重新讀取過（例如裝了別的套件），這時斷線的連線不會自己再啟動：補回來的時候一起啟動。"""
        h, g, w = self.damaged([UNIT])
        w.reload()
        kept = self.runs()[1]
        w.drop(LINKS[0])
        w.advance(w.now + 60)
        self.assertEqual(w.where(), [None, self.a])
        out, _ = h.call(lambda: g.direct_state(self.st))
        self.assertIn("！同事用的連線：服務沒有在執行，不會自己重試\n", out)
        out, why = h.call(lambda: g.direct_connect(self.st), "", "")
        self.assertIsNone(why, out)
        w.advance(w.now + 5)
        self.assertEqual((w.where(), self.runs()[1], self.files()), ([self.a, self.a], kept, self.whole))

    def test_keys_lost_while_taking_turns(self):
        """兩組設定正在輪流試的時候私鑰不見了：補一把新的，哪一台的管理員貼上，就連到哪一台。不會卡住。"""
        for f in ("users.key", "~users.key"):
            with self.subTest(f=f):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                w.switch_off(self.a)
                b = w.jumps[(OTHER, 22)] = Jump(support.key())
                h.patience = 100
                out, why = self.paste(OTHER, 22, "y")
                self.assertIn("現在沒有一組設定是兩條都連上的", out)
                other = (self.d/"admin.key").read_bytes()
                self.lose(f)
                self.assertIn("私鑰不見了", h.call(lambda: g.direct_connect(self.st))[1])
                out, why = h.call(lambda: g.direct_begin(self.st), "")
                self.assertIsNone(why, out)
                self.assertEqual((self.d/"admin.key").read_bytes(), other)
                b.keys = self.keys()
                w.torn = False
                self.assertTrue(w.run(400))
                self.assertEqual((w.where(), self.result()), ([b, b], "new"))

    def test_first_setup_is_interrupted(self):
        """第一次設定（金鑰產生了，還沒有連過跳板機）停在任何一步：再貼一次就接著做完，不會被當成「設定過但是不完整」。"""
        n, done_at = 0, None
        while done_at is None:
            n += 1
            shutil.rmtree(self.w/"gpu", ignore_errors=True)
            h = self.h = Host(self)
            g, w = h.m, h.world
            for sub in ("srv/tp-vm", "etc/systemd/system"):
                h.path(sub).mkdir(parents=True, exist_ok=True)
            a = w.jumps[(JUMP, 22)] = Jump(support.key())
            self.st, count = {"done": [], "switch_off": 1}, [0]
            self.d = h.path("/etc/tp-direct")

            class Hangup(BaseException):
                pass

            def until(real):
                def act(*args, **k):
                    count[0] += 1
                    if count[0] == n:
                        raise Hangup
                    return real(*args, **k)
                return act
            with patch.object(g, "keyscan", lambda host, port, kind: [h.hostkey if host == "127.0.0.1" else a.hostkey]):
                self.assertIsNone(h.call(lambda: g.direct_begin(self.st), EGRESS)[1])
                self.assertEqual(sorted(p.name for p in self.d.iterdir()), ["admin.key", "users.key"])
                a.keys = keys = self.keys()
                self.assertIn("要設定直連，同事和管理員才連得進來", h.call(lambda: g.direct_next(self.st))[0])
                real, st = (g._put, g.direct_put if hasattr(g, "direct_put") else None, g.run, g.save_state), self.st
                try:
                    with patch.object(g, "_put", until(g._put)), patch.object(g, "save_state", until(g.save_state)), \
                            patch.object(g, "run", until(g.run)):
                        out, why = self.paste(JUMP, 22, "y")
                    done_at = n
                except Hangup:
                    pass
                self.st = g.load_state()                    # 重新登入，再執行一次腳本
                self.st.setdefault("switch_off", 1)
                h.call(lambda: g.direct_next(self.st))
                again = all(h.path(f).exists() for f in ("/etc/tp-direct/users.conf", "/etc/tp-direct/admin.conf", UNIT))
                w.torn = True
                out, why = self.paste(JUMP, 22, *([] if again else ["y"]))
                self.assertIsNone(why, (n, out))
                self.assertNotIn("不能用了", out)
                w.advance(w.now + 30)
                self.assertEqual((w.where(), self.keys(), all(w.wants(x).is_symlink() for x in LINKS)), ([a, a], keys, True), (n, out))
                self.assertEqual(g.load_state()["direct"]["jump"]["jump"], JUMP, n)
                self.assertEqual(h.call(lambda: g.direct_state(self.st))[0].count("連上跳板機了"), 2)
        self.assertGreater(done_at, 15)

    # ---- 換金鑰 ----

    def test_rotate(self):
        """換金鑰：新的放在旁邊，跳板機改收新的以後才換；在那之前斷線、重新開機，都還是用原來的連回來。"""
        h, g, w = self.site(switch_off=True)
        old, before, enter = self.keys(), self.files(), self.enter()
        h.patience = 600
        out, why = h.call(lambda: g.direct_begin(self.st), "", "y")
        self.assertIsNone(why, out)
        self.assertNotIn("PRIVATE", out)
        new = self.keys(".new")
        code = g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1]
        self.assertEqual({k: code[k] for k in KINDS}, new)
        self.assertEqual(len({*old.values(), *new.values()}), 4)
        self.assertEqual((self.files(), self.enter(), w.up()), (before, enter, ["users", "admin"]))
        self.assertIn("一直用原來的", out)
        self.assertEqual(json.loads((self.d/"change.json").read_text())["phase"], "wait")       # 程式接手了，才印出直連金鑰碼
        self.assertEqual({stat.S_IMODE((self.d/f"{k}.key.new").stat().st_mode) for k in KINDS}, {0o600})
        # 再印一次是同一個，不會再換一組
        out, _ = h.call(lambda: g.direct_begin(self.st), "")
        self.assertEqual(g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1], code)
        self.assertIn("上次產生的新金鑰還在等", out)
        # 線路斷了 100 秒、跳板機還沒有收新的金鑰：回到原來的金鑰
        self.a.up = False
        w.kick(self.a)
        w.at(100, lambda: setattr(self.a, "up", True))
        self.assertFalse(w.run(300))
        self.assertEqual((w.up(), w.units[LINKS[0]].used["pub"]), (["users", "admin"], old["users"]))
        # 重新開機
        w.reboot()
        self.assertFalse(w.run(300))
        self.assertEqual((w.up(), w.units[LINKS[0]].used["pub"], self.files()), (["users", "admin"], old["users"], before))
        out, _ = h.call(lambda: g.direct_state(self.st))
        self.assertIn("有一組新的金鑰在等", out)
        self.assertEqual(out.count("連上跳板機了"), 2)

        # 跳板機的管理員貼上：原來的馬上被拒絕、連線中斷
        def accept():
            self.a.keys = new
            w.kick(self.a)
        w.at(50, accept)
        t = w.now + 50
        self.assertTrue(w.run(300))
        self.assertEqual((self.result(), w.up(), w.units[LINKS[1]].used["pub"]), ("new", ["users", "admin"], new["admin"]))
        self.assertLess(self.enter()[1] - t, 40)
        self.assertEqual(self.keys(), new)
        self.clean()
        self.assertEqual({k: v for k, v in self.files().items() if not k.endswith(".key")},
                         {k: v for k, v in before.items() if not k.endswith(".key")})
        out, _ = h.call(lambda: g.direct_next(self.st))
        self.assertIn("兩條都用新的金鑰連到", out)
        self.assertEqual(self.st["direct"]["jump"]["jump"], JUMP)

    def test_new_key_is_lost_while_it_waits(self):
        """新的金鑰還在等的時候不見了（或壞了）：再產生一把，直連金鑰碼跟著換；正在用的金鑰和連線不動。"""
        for f in ("users.key.new", "~users.key.new"):
            with self.subTest(f=f):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                h.patience = 60
                h.call(lambda: g.direct_begin(self.st), "", "y")
                first, before, runs = self.keys(".new"), self.files(), self.runs()
                self.lose(f)
                out, why = h.call(lambda: g.direct_begin(self.st), "")
                self.assertIsNone(why, out)
                new = self.keys(".new")
                self.assertEqual((new["admin"] == first["admin"], new["users"] == first["users"]), (True, False))
                code = g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1]
                self.assertEqual({k: code[k] for k in KINDS}, new)
                self.assertEqual((self.files(), self.runs()), (before, runs))
                self.a.keys = new
                w.kick(self.a)
                self.assertTrue(w.run(200))
                self.assertEqual((w.where(), self.keys()), ([self.a, self.a], new))

    def test_new_keys_are_not_announced_too_early(self):
        """跳板機的管理員貼上新的直連金鑰碼以後，原來的金鑰就連不上了，全靠換設定的程式換過去。它沒有接手，或換不了的話：
        不印出新的直連金鑰碼，新的金鑰也不留下，連線不受影響。原因排除以後再選一次就換得了。"""
        def no_space(w):
            w.full = w.now + 1000

        def damaged(w):
            (self.d/"change.json").write_bytes(b"")

        def no_service(w):
            self.h.broken = True

        def refused(*verbs):
            return lambda w: setattr(w, "fault", lambda args: "refused" if not verbs or args[0] in verbs else None)
        never, trouble = "直連的設定和連線都沒有動過", "沒有換金鑰，照用原來的"
        for name, spoil, text in (("no space", no_space, never), ("change.json is empty", damaged, never), ("service", no_service, never),
                                  ("systemd", refused(), trouble), ("daemon-reload", refused("daemon-reload"), trouble),
                                  ("state", refused("show"), trouble)):
            with self.subTest(name=name):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                before, runs, old = self.files(), self.runs(), self.keys()
                spoil(w)
                with self.beside():
                    out, why = h.call(lambda: g.direct_begin(self.st), "", "y")
                self.assertIn(text, why)
                self.assertIsNone(self.dkey(out), out)
                self.assertEqual((self.files(), self.runs(), w.where()), (before, runs, [self.a, self.a]))
                self.assertEqual(list(self.d.glob("*.new")), [])
                # 照舊印得出原來的那一組
                out, why = h.call(lambda: g.direct_begin(self.st), "", "")
                self.assertEqual((why, self.dkey(out)), (None, old))
                w.full, w.fault, h.broken, h.patience = 0, lambda args: None, False, 60
                if name == "change.json is empty":
                    (self.d/"change.json").unlink()
                out, why = h.call(lambda: g.direct_begin(self.st), "", "y")
                self.assertIsNone(why, out)
                self.assertEqual(self.dkey(out), self.keys(".new"))
                self.a.keys = self.dkey(out)
                w.kick(self.a)
                self.assertTrue(w.run(200))
                self.assertEqual((w.where(), self.keys(), self.result()), ([self.a, self.a], self.a.keys, "new"))
                self.clean()

    def test_menu_stops_during_a_key_change(self):
        """換金鑰時腳本停在任何一步（登入斷線了）：正在用的金鑰和連線都不動。再選一次，印出來的一定是等著換過去的那一組。"""
        class Hangup(BaseException):
            pass
        n, done_at, seen = 0, None, set()
        while done_at is None:
            n += 1
            shutil.rmtree(self.w/"gpu", ignore_errors=True)
            h, g, w = self.site(switch_off=True)
            before, runs, h.patience, count = self.files(), self.runs(), 60, [0]

            def until(real):
                def act(*a, **k):
                    count[0] += 1
                    if count[0] == n:
                        raise Hangup
                    return real(*a, **k)
                return act
            try:
                with patch.object(g, "run", until(g.run)), patch.object(g, "save_state", until(g.save_state)), \
                        patch.object(g, "direct_follow", until(g.direct_follow)):
                    out, why = h.call(lambda: g.direct_begin(self.st), "", "y")
                done_at = n
            except Hangup:
                pass
            self.assertEqual((self.files(), self.runs()), (before, runs), n)
            self.st = g.load_state()                    # 重新登入，再執行一次腳本
            rec = g.direct_pending()
            seen.add(rec and rec["phase"])
            if rec and rec["phase"] == "try":           # 交出去了，還沒有啟動服務
                h.auto = False
                self.assertIn("正在準備換直連的金鑰", h.call(lambda: g.direct_state(self.st))[0])
                self.assertIn("正在換直連的金鑰，幾分鐘內會有結果", h.call(lambda: g.direct_begin(self.st))[1])
                h.auto = True
            with patch.object(w, "due", lambda: False):     # 服務沒有在跑：看狀態的時候會啟動它
                h.call(lambda: g.direct_next(self.st))
            out, why = h.call(lambda: g.direct_begin(self.st), lambda prompt: "y" if "換成新的？" in prompt else "")
            self.assertIsNone(why, (n, out))
            new = self.keys(".new")
            self.assertEqual((self.dkey(out), self.files(), self.runs()), (new, before, runs), (n, out))
            self.a.keys = new
            w.kick(self.a)
            self.assertTrue(w.run(200), n)
            self.assertEqual((w.where(), self.keys()), ([self.a, self.a], new), n)
            self.clean()
        self.assertGreater(done_at, 20)
        self.assertEqual(seen, {None, "try", "wait"})

    def test_paste_while_the_new_keys_are_confirmed(self):
        """跳板機改收新的金鑰了，兩條都用它連上，只差維持 20 秒：這時不接受另一個直連碼。換不成的話會回到原來的金鑰，那一把已經沒有人收了。"""
        h, g, w = self.site(switch_off=True)
        w.jumps[(OTHER, 22)], h.patience = Jump(support.key()), 60
        out, why = h.call(lambda: g.direct_begin(self.st), "", "y")
        new = self.a.keys = self.dkey(out)
        w.kick(self.a)

        def look():
            rec = json.loads((self.d/"change.json").read_text())
            w.limit = w.now if rec["side"] == "new" and not rec["todo"] and w.up() == ["users", "admin"] else w.limit
            w.at(1, look)
        w.at(1, look)
        self.assertFalse(w.run(200))
        w.events, runs, h.auto = [], self.runs(), False
        self.assertEqual([w.units[n].used["pub"] for n in LINKS], list(new.values()))
        for fn in (g.direct_connect, g.direct_begin):
            self.assertIn("正在換直連的金鑰，幾分鐘內會有結果", h.call(lambda: fn(self.st))[1])
        self.assertTrue(w.run(60))
        h.auto = True
        self.assertEqual((self.result(), w.where(), self.keys(), self.runs()), ("new", [self.a, self.a], new, runs))
        out, why = self.paste(OTHER, 22, "y")
        self.assertEqual((why, self.result(), w.where(), self.runs()), (None, "same", [self.a, self.a], runs), out)

    def test_waiting_keys_are_not_a_conflict(self):
        """新的金鑰在等跳板機接受，兩組輪流試：設定檔現在指到哪一組的私鑰、主機金鑰都對。指到別的地方的照樣說得出來。"""
        h, g, w = self.site(switch_off=True)
        h.patience = 60
        h.call(lambda: g.direct_begin(self.st), "", "y")
        w.switch_off(self.a)
        seen = {}

        def look():
            side, text = json.loads((self.d/"change.json").read_text())["side"], (self.d/"admin.conf").read_text()
            seen.setdefault(side, []).append((self.checked(), "admin.key.new" in text, "/wait/known_hosts" in text))
            w.at(7, look)
        w.at(1, look)
        self.assertFalse(w.run(600))
        self.assertEqual({k: set(map(str, v)) for k, v in seen.items()},
                         {k: {str((("ready", {}, []), k == "new", k == "new"))} for k in ("old", "new")})
        path = self.d/"admin.conf"
        text = path.read_text()
        for right in ("admin.key", "tp-direct/known_hosts" if "/wait/" not in text else "wait/known_hosts"):
            self.assertIn(right, text)
            path.write_text(text.replace(right, right.replace("admin", "users").replace("known", "other")))
            self.assertEqual((self.checked()[0], list(self.checked()[1])), ("broken", ["admin"]))
        path.write_text(text)

    def test_paste_while_keys_take_turns(self):
        """新的金鑰在等的時候，原來的跳板機不見了：兩組金鑰輪流試，輪到哪一組的時候都貼得了另一台的直連碼，不會被擋住。"""
        for side in ("old", "new"):
            with self.subTest(side=side):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                h.patience = 60
                h.call(lambda: g.direct_begin(self.st), "", "y")
                new = self.keys(".new")
                w.switch_off(self.a)

                def look():
                    w.limit = w.now if json.loads((self.d/"change.json").read_text())["side"] == side else w.limit
                    w.at(1, look)
                w.at(1, look)
                self.assertFalse(w.run(900))
                w.events, h.patience = [], 900
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), new)
                out, why = self.paste(OTHER, 22, "y")
                self.assertEqual((why, self.result(), w.where(), self.keys()), (None, "new", [b, b], new), out)
                self.clean()

    def test_account_is_missing(self):
        """帳號 tp-direct 不見了：檔案都在，服務也啟動不了。說得出來，補回來的時候重建帳號、改回擁有者。"""
        h, g, w = self.site(switch_off=True)
        runs, before, have = self.runs(), self.files(), []
        with patch.object(g, "direct_ids", lambda: (TP, TP) if have else None):
            how, bad, lost = self.checked()
            self.assertEqual((how, sorted(bad), lost), ("broken", ["", "admin", "admin.key", "known_hosts", "users", "users.key"], []))
            put = g.direct_put
            with patch.object(g, "direct_put", lambda *a, **k: (have.append(1), put(*a, **k))), patch.object(g, "menu_loop"):
                out, why = h.call(lambda: g.gpu_direct(self.st), "")
        self.assertIn("帳號 tp-direct 要讀得到", out)
        self.assertEqual((why, self.checked()[0], self.files(), self.runs()), (None, "ready", before, runs), out)

    def test_first_setup_with_a_broken_key(self):
        """第一次設定，產生好的私鑰卻是空的或只剩一半（例如剛寫好就停電）：重新產生那一把，壞的留一份，另一把不動；不會卡住。"""
        for names in (["users"], ["admin"], ["users", "admin"]):
            for how in ("empty", "half", "gone"):
                with self.subTest(names=names, how=how):
                    shutil.rmtree(self.w/"gpu", ignore_errors=True)
                    h = self.h = Host(self)
                    g, w = h.m, h.world
                    for sub in ("srv/tp-vm", "etc/systemd/system"):
                        h.path(sub).mkdir(parents=True, exist_ok=True)
                    self.d, self.st, a = h.path("/etc/tp-direct"), {"done": [], "switch_off": 1}, Jump(support.key())
                    w.jumps[(JUMP, 22)] = a
                    disk, real = [], os.fsync

                    def fsync(fd):
                        disk.append((os.path.basename(os.readlink(f"/proc/self/fd/{fd}")), sorted(p.name for p in self.d.glob("*.key"))))
                        real(fd)
                    with patch.object(g, "keyscan", lambda host, port, kind: [h.hostkey if host == "127.0.0.1" else a.hostkey]):
                        with patch.object(g.os, "fsync", fsync):
                            self.assertIsNone(h.call(lambda: g.direct_begin(self.st), EGRESS)[1])
                        # 先寫進磁碟才改名，改名也寫進磁碟
                        self.assertEqual([x for x in disk if x[0] in ("users.key.tp-new", "admin.key.tp-new", "tp-direct")],
                                         [("users.key.tp-new", []), ("tp-direct", ["users.key"]),
                                          ("admin.key.tp-new", ["users.key"]), ("tp-direct", ["admin.key", "users.key"])])
                        old, left = self.keys(), {}
                        for k in names:
                            p = self.d/f"{k}.key"
                            data = p.read_bytes()[:0 if how == "empty" else 200]
                            if how == "gone":
                                p.unlink()
                            else:
                                p.write_bytes(data)
                                left[f"{k}.key.tp-bak"] = data
                        self.assertEqual((self.checked()[0], self.checked()[2]), ("first", names))
                        self.assertIn("先選「產生直連金鑰碼」", h.call(lambda: g.direct_connect(self.st))[1])
                        out, why = h.call(lambda: g.direct_begin(self.st), "")
                        self.assertIsNone(why, out)
                        a.keys = self.keys()
                        self.assertEqual(self.dkey(out), a.keys)
                        self.assertEqual([k for k in KINDS if a.keys[k] != old[k]], names)
                        self.assertEqual({p.name: p.read_bytes() for p in self.d.glob("*.tp-bak")}, left)
                        out, why = self.paste(JUMP, 22, "y")
                    self.assertEqual((why, w.where()), (None, [a, a]), out)

    def test_enabled_at_the_end(self):
        """換好以後設成開機時自動連線：systemd 沒有接受就再試；一直不接受的話說出來，不會不聲不響。"""
        for times, told in ((2, False), (99, True)):
            with self.subTest(times=times):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                w.jumps[(JUMP, 2200)], left = self.a, [times]
                for n in LINKS:
                    w.wants(n).unlink()

                def fault(args):
                    if args[0] != "enable" or not left[0]:
                        return None
                    left[0] -= 1
                    return "refused"
                w.fault = fault
                out, why = self.paste(JUMP, 2200, "y")
                self.assertEqual((why, self.result(), w.up()), (None, "new", ["users", "admin"]), out)
                self.assertEqual("sudo systemctl enable tp-direct@users tp-direct@admin" in out, told, out)
                self.assertEqual(all(w.wants(n).is_symlink() for n in LINKS), not told)

    def test_rotate_and_change(self):
        """金鑰還在等的時候又換設定：用新的金鑰。沒有換成的話回去等，跳板機之後改收新的金鑰也還連得上（silent：回去等的時候，
        剛好有幾分鐘讀不到服務的狀態）。"""
        for works, silent in ((False, False), (False, True), (True, False)):
            with self.subTest(works=works, silent=silent):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                h.call(lambda: g.direct_begin(self.st), "", "y")
                new, before = self.keys(".new"), self.files()
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), new if works else self.keys())
                if silent:
                    w.fault = lambda args: "refused" if args[0] == "show" and (self.d/"last.json").exists() else None
                    w.at(600, lambda: setattr(w, "fault", lambda args: None))
                out, why = self.paste(OTHER, 22, "y")
                self.assertIsNone(why, out)
                self.assertIn("用新的金鑰", out)
                self.assertEqual((self.result(), w.up()), ("new" if works else "same", ["users", "admin"]), out)
                if works:
                    self.assertEqual((self.keys(), w.units[LINKS[0]].jump), (new, b))
                    self.clean()
                    continue
                self.assertEqual((self.files(), self.keys(".new"), w.due()), (before, new, True))
                # 原來那台的管理員這時才貼上新的直連金鑰碼
                self.a.keys = new
                w.kick(self.a)
                self.assertTrue(w.run(300))
                self.assertEqual((w.up(), self.keys(), w.units[LINKS[0]].jump), (["users", "admin"], new, self.a))
                self.clean()
                h.call(lambda: g.direct_next(self.st))
                self.assertEqual(self.st["direct"]["jump"]["jump"], JUMP)

    # ---- 換新版的服務（選單 6）----

    def test_new_service(self):
        """選單 6：直連的服務改了也是先試、再換；新的服務連不上時換回原來的服務，其他檔案照樣換好。"""
        h, g, w = self.site()
        unit = h.path("/etc/systemd/system/tp-direct@.service")
        want = unit.read_text()
        self.assertEqual(g.gpu_kit_plan(self.st)[0], [])
        older = want.replace("RestartSec=10", "RestartSec=30")
        unit.write_text(older)
        w.reload()
        check = h.path("srv/tp-vm/tp-vm-check.py")
        check.write_text("old\n")
        with patch.object(g, "gpu_status"):
            out, why = h.call(lambda: g.gpu_kit(self.st), "y")
            self.assertIsNone(why, out)
            self.assertEqual((unit.read_text(), self.result(), w.up()), (want, "new", ["users", "admin"]))
            self.assertIn("連不上就自動換回原來的", out)
            self.assertIn("這台換成這一版的設定包了", out)
            self.clean()
            # 只差在說明文字：直接換，不重新連線
            unit.write_text("# another note\n" + want)
            enter = self.enter()
            self.assertIsNone(h.call(lambda: g.gpu_kit(self.st), "y")[1])
            self.assertEqual((unit.read_text(), self.enter()), (want, enter))
            # 這一版的服務在這台連不上（例如不支援某個限制）
            unit.write_text(older)
            w.reload()
            check.write_text("old\n")
            real = w.outcome
            with patch.object(w, "outcome", lambda name, s=None: (1, "bad option", {**real(name)[2]}) if name == LINKS[1]
                              and "RestartSec=10\n" in w.loaded["tp-direct@.service"] else real(name, s)):
                out, why = h.call(lambda: g.gpu_kit(self.st), "y")
            self.assertIn("只有直連的服務還是原來的", why)
            self.assertNotIn("這台換成這一版的設定包了", out)
            self.assertEqual((unit.read_text(), self.result(), w.up()), (older, "back", ["users", "admin"]))
            self.assertEqual(check.read_bytes(), (self.kits["gpu"]/"host/tp-vm-check.py").read_bytes())
            self.clean()
        # 換設定的程式自己也跟著換成這一版的；有變更還沒有結果時不比對服務
        h.path("/srv/tp-vm/tp-direct-change.py").write_text("old\n")
        self.assertEqual([x[1] for x in g.gpu_kit_plan(self.st)[0]], ["/srv/tp-vm/tp-direct-change.py", str(unit).removeprefix(str(h.root))])
        h.path("/srv/tp-vm/tp-direct-change.py").write_bytes((self.kits["gpu"]/"host/tp-direct-change.py").read_bytes())
        h.call(lambda: g.direct_begin(self.st), "", "y")
        self.assertEqual(g.gpu_kit_plan(self.st)[0], [])

    def test_remove(self):
        """移除直連：正在輪流試的時候也一樣，換設定的程式先停掉，不會再把連線啟動起來；什麼都不留。"""
        for pending in (False, True):
            with self.subTest(pending=pending):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site()
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), {} if pending else self.keys())
                if pending:
                    w.switch_off(self.a)
                self.paste(OTHER, 22, "y")
                self.assertEqual(w.due(), pending)
                h.accounts.add("tp-direct")
                h.path(UNIT + ".tp-bak").write_text("from putting back a damaged file\n")
                h.cmds.clear()
                self.assertIsNone(h.call(lambda: g.direct_drop(self.st), "y")[1])
                self.assertEqual([x for x in direct.tree(h.root) if "tp-direct" in x and not x.startswith("var/")], [])
                self.assertEqual((w.up(), b.ports, self.a.ports, w.due()), ([], {}, {}, False))
                self.assertIn("disable --now tp-direct-change.service", h.cmds[0])
                self.assertNotIn("tp-direct", h.accounts)
                self.assertEqual((g.direct_remove_items(), g.gpu_kit_plan(self.st)[0]), ([], []))

    def test_touches_nothing_else(self):
        """WireGuard、路由、防火牆、VM、容器和同事的資料：腳本和程式都不碰；程式也沒有那些權限。"""
        text = (KIT/"host/tp-direct-change.py").read_text()
        self.assertEqual(set(re.findall(r'command\("(\w+)"', text)), {"systemctl", "journalctl"})
        self.assertEqual(text.count("subprocess.run("), 1)
        self.assertEqual(re.findall(r"^(?:import|from) (\w+)", text, re.M), ["json", "os", "re", "shutil", "subprocess", "sys", "time"])
        self.assertEqual(set(re.findall(r'"(/(?:etc|srv|var|run|home|usr)[^"]*)"', text)),
                         {"/usr/bin", "/etc/tp-direct", "/etc/systemd/system/tp-direct@.service", "/etc/systemd/system/tp-direct-try@.service"})
        unit = (KIT/"host/systemd/tp-direct-change.service").read_text()
        for line in ("ProtectSystem=strict", "ReadWritePaths=/etc/tp-direct /etc/systemd/system", "RestrictAddressFamilies=AF_UNIX",
                     "CapabilityBoundingSet=CAP_CHOWN CAP_DAC_OVERRIDE CAP_FOWNER", "NoNewPrivileges=yes", "ProtectHome=yes"):
            self.assertIn(f"\n{line}\n", unit)
        for name, story, _ in self.stories():
            with self.subTest(name=name):
                h, g, w = self.site(switch_off=True)
                outside = self.outside()
                h.cmds.clear()
                story(h, g, w)
                if w.due():
                    self.assertTrue(w.run())
                self.assertEqual(self.outside(), outside)
                self.only_direct(w)
                ours = (r"systemctl (is-active --quiet|enable|restart|start|daemon-reload|show -p ActiveState,MainPID,InvocationID)"
                        r"( tp-direct(-change|@users|@admin)\.service)*|ss -Htnp state established"
                        rf"|ssh -G -F {re.escape(str(self.d))}/(users|admin)\.conf tp-jump")
                self.assertEqual([x for x in h.cmds if not re.fullmatch(ours + r"|ip -\S+( -\S+)* addr show.*|ip .*addr.*", x)], [])
                shutil.rmtree(self.w/"gpu")

    def only_direct(self, w):
        """程式執行過的指令：只有 tp-direct@、tp-direct-try@ 這幾個服務的 systemctl 和 journalctl。"""
        unit = r"tp-direct(-try)?@(users|admin)\.service"
        ok = (rf"systemctl (start|stop|restart|enable)( --no-block)?( {unit})+", "systemctl daemon-reload",
              rf"systemctl show -p \S+( {unit})+", rf"journalctl -u {unit} --since @[\d.]+ -n \d+ --no-pager -o cat")
        self.assertGreater(len(w.calls), 5)
        self.assertEqual([x for x in w.calls if not any(re.fullmatch(p, x) for p in ok)], [])

    # ---- 停掉、重新開機 ----

    def stories(self):
        """(名稱, 做什麼, 結束時可以是哪些結果)。新的設定連得上時，停在換到一半會換回原來的，也對。"""
        def other(ports=(), keys=True, old_dies=None, lasts=None):
            def story(h, g, w):
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys() if keys else None)
                b.ports, b.lasts = {p: "something else" for p in ports}, lasts
                if old_dies:
                    w.at(old_dies, lambda: w.switch_off(self.a))
                    w.at(400, lambda: setattr(self.a, "up", True))
                self.paste(OTHER, 22, "y")
            return story

        def port(h, g, w):
            w.jumps[(JUMP, 2200)] = self.a
            self.paste(JUMP, 2200, "y")

        def dead(h, g, w):
            w.switch_off(self.a)
            b = w.jumps[(OTHER, 22)] = Jump(support.key())
            w.at(200, lambda: b.keys.update(self.keys()))
            self.paste(OTHER, 22, "y")

        def replaced(h, g, w):
            w.switch_off(self.a)
            w.jumps[(OTHER, 22)] = Jump(support.key())
            w.jumps[("100.64.3.50", 22)] = Jump(support.key(), self.keys())
            self.paste(OTHER, 22, "y")
            self.assertFalse(w.run(75))
            self.assertIn(OTHER.encode(), self.files()["users.conf"])   # 輪流試，正在用連不上的那一組
            self.paste("100.64.3.50", 22, "y")

        def rotate(h, g, w):
            def accept():
                if (self.d/"change.json").exists():     # 沒有換成的話，沒有印出新的直連金鑰碼
                    self.a.keys = self.keys(".new")
                    w.kick(self.a)
            h.call(lambda: g.direct_begin(self.st), "", "y")
            w.at(120, accept)

        def rotate_then_change(h, g, w):
            w.jumps[(OTHER, 22)] = Jump(support.key(), self.keys())
            h.call(lambda: g.direct_begin(self.st), "", "y")
            w.run(60)
            self.paste(OTHER, 22, "y")

            def accept():
                self.a.keys = self.keys(".new")
                w.kick(self.a)
            w.at(300, accept)

        def left_behind(h, g, w):
            limit = 10**9
            self.taken("refused", lambda n: w.now < limit)
            self.assertFalse(w.run(200))
            self.assertEqual(w.where(), [self.b, self.a])       # 同事用那一條還留在上一次的新跳板機上
            w.jumps[("100.64.3.50", 22)] = Jump(support.key(), self.keys())
            self.paste("100.64.3.50", 22, "y")
            limit = w.now + 100
        return (("works", port, {"new", "back"}), ("another", other(), {"new", "back"}), ("refused", other(keys=False), {"same", "back"}),
                ("taken", other(ports=(26022,)), {"back"}), ("old dies", other(ports=(26230, 26022), old_dies=4), {"back"}),
                ("drops", other(lasts=12, old_dies=4), {"back"}), ("old dead", dead, {"new"}), ("replaced", replaced, {"new"}), ("rotate", rotate, {"new"}), ("rotate, change", rotate_then_change, {"new"}),
                ("left behind", left_behind, {"new", "back"}))

    def crash(self, names, often=None, hows=HOWS):
        """在每一步以前停掉一次：程式被停掉（5 秒後 systemd 再啟動）、停電，或正常關機（重新開機）。hows 也可以是 FAULTS：
        程式做到那一步時這台出了問題（它自己停掉的話，5 秒後再啟動）。often：改成隨機連續停掉好幾次，做這麼多回；
        hows 有 FAULTS 時，中間這台也會出問題。隨時檢查：

        - 每條連線的設定檔、主機金鑰、私鑰都在，而且是同一組（原來的，或新的）；服務也准它連那個位址
        - 原來的設定、金鑰在換好以前都還在
        - 連線不會只是停在那裡（沒有連著，也沒有在重試）
        最後兩條都連著、檔案是完整的一組、沒有留下東西，而且結果說的是真的。"""
        total = 0
        for name, story, results in [x for x in self.stories() if x[0] in names]:
            h, g, w = self.site(switch_off=True)
            h.auto = False
            with patch.object(g, "direct_follow", lambda ident: "wait"):
                story(h, g, w)
            keep, begin = self.w/"keep", (w.now, w.boots)
            shutil.rmtree(keep, ignore_errors=True)
            shutil.copytree(h.root, keep, symlinks=True)
            before = self.files()
            backup = direct.tree(self.d/"old") if (self.d/"old").exists() else None
            units = {n: dict(vars(u)) for n, u in w.units.items()}
            jumps = {j: dict(vars(j), keys=dict(j.keys), ports=dict(j.ports)) for j in set(w.jumps.values())}
            events, loaded, messages = list(w.events), dict(w.loaded), list(w.messages)
            original = {**before, **{k: v for k, v in (backup or {}).items()}}
            seen = {}

            def watch():
                handed.update({1: 1} if '"new": "wait"' in read(self.d/"change.json") and '"phase": "wait"' in read(self.d/"change.json") else {})
                kinds = [LINKS[i] for i in range(2)]
                text = h.path("/etc/systemd/system/tp-direct@.service").read_text()
                sets = set()
                for n in kinds:
                    raw = tuple((self.d/f).read_bytes() if (self.d/f).exists() else b"" for f in ("known_hosts", *(f"{k}.key" for k in KINDS)))
                    conf = (self.d/f"{n[10:-8]}.conf").read_bytes()
                    key = (n, text, conf, raw, *(bool((self.d/x).exists()) for x in ("next/known_hosts", "wait/known_hosts")))
                    if key not in seen:
                        seen[key] = w.settings(n, text)
                    s = seen[key]
                    jump = w.jumps[(s["host"], s["port"])]
                    self.assertEqual(s["hostkey"], jump.hostkey, name)
                    self.assertIn(s["host"], s["allowed"], name)
                    self.assertIn(s["pub"], pubs, name)
                    sets.add(s["host"])
                    self.assertTrue(w.units[n].state in ("active", "activating") or w.units[n].due, name)
                rec = self.d/"change.json"
                if rec.exists() and '"phase": "keep"' not in rec.read_text():
                    self.assertEqual({f: (self.d/f).read_bytes() for f in ("known_hosts", "users.key", "admin.key")},
                                     {f: before[f] for f in ("known_hosts", "users.key", "admin.key")}, name)
            pubs = {*self.keys().values(), *(self.keys(".new").values() if (self.d/"users.key.new").exists() else ())}
            handed = {}                         # 這時新的直連金鑰碼已經印出來了

            def read(p):
                return p.read_text() if p.exists() else ""

            def fresh():
                handed.clear()
                shutil.rmtree(h.root)
                shutil.copytree(keep, h.root, symlinks=True)
                w.now, w.boots = begin
                w.units = {n: Unit() for n in units}
                for n, u in units.items():
                    vars(w.units[n]).update(u, ports=list(u["ports"]))
                for j, v in jumps.items():
                    vars(j).update(v, keys=dict(v["keys"]), ports=dict(v["ports"]))
                w.events, w.loaded, w.messages, w.full, w.deaf = list(events), dict(loaded), list(messages), 0, 0
                w.needless = []
                w.load(h.path("/srv/tp-vm/tp-direct-change.py"))
            w.watch = watch
            fresh()
            w.trace = []
            self.assertTrue(w.run(), name)
            steps, plain, trace, w.trace = w.steps, self.result(), w.trace, None
            self.assertIn(plain, results, name)
            # 一直在等的時候每秒看一次狀態，每一次都一樣：同樣的樣子只取第一次和最後一次
            points = {x: n for n, x in reversed(list(enumerate(trace, 1)))}.values()
            points = {*points, *{x: n for n, x in enumerate(trace, 1)}.values()}
            plans = [[(None, "", {at: how}) if how in FAULTS else (at, how, {})]
                     for at in sorted(points) for how in hows
                     if how not in DEAF or trace[at - 1][0] and (how != "lost" or "'--no-block'" in trace[at - 1][1])]
            if often:
                dice = random.Random(name)
                bad = [x for x in hows if x in FAULTS and (x != "disk full" or name not in A_GONE)]
                plans = [[(dice.randint(1, dice.choice((5, 30, steps))), dice.choice([x for x in hows if x in HOWS]),
                           {dice.randint(1, dice.choice((10, 40, steps))): dice.choice(bad) for _ in range(dice.randint(0, 3))} if bad else {})
                          for _ in range(dice.randint(2, 6))] for _ in range(often)]
            for plan in plans:
                fresh()
                where = f"{name} ({steps} steps): " + ", ".join(
                    " and ".join([f"{how} before step {at}"] * bool(at) + [f"{x} at step {n}" for n, x in sorted(f.items())])
                    for at, how, f in plan)
                for at, how, faults in plan:
                    if not w.due():
                        break                       # 已經做完了
                    cut = False
                    try:
                        self.assertTrue(w.run(stop_at=at, how=how, faults=faults), where)
                        if not w.down:
                            break
                    except Killed:
                        cut = how != "killed"
                    except (OSError, RuntimeError):     # 程式自己停掉：這台出了問題
                        self.assertGreater(max(w.full, w.deaf) + 60, w.now, where)
                    if cut or w.down:
                        w.reboot()
                    else:
                        w.advance(w.now + 5)
                while w.now < max(w.full, w.deaf) and w.due():
                    with contextlib.suppress(OSError, RuntimeError):
                        self.assertTrue(w.run(), where)
                    w.advance(w.now + 5)
                self.assertTrue(w.run() if w.due() else True, where)
                w.advance(w.now + 60)
                if w.full and not ((self.d/"last.json").exists() and self.result() in results):
                    # 結果寫不下來（沒有，或還是更早那一次的），要做的還是做完了
                    def which(s):
                        return s["host"], s["port"], s["pub"], s["hostkey"]
                    now = [which(w.settings(n)) for n in LINKS]
                    self.assertEqual((w.up(), w.due(), len({x[:2] for x in now})), (["users", "admin"], False, 1), where)
                    self.assertEqual(now, [which(w.units[n].used) for n in LINKS], where)
                    total += 1
                    continue
                self.assertTrue((self.d/"last.json").exists(), where)
                last = json.loads((self.d/"last.json").read_text())
                result = last["result"]
                if result == "same" and any(f for _, _, f in plan) and "same" not in results:
                    # 還在試登入的時候 systemd 一直沒有反應：沒有換，也這樣說。已經交給對方的新金鑰不能就這樣放棄
                    self.assertIn("沒有換", last["log"][-1], where)
                    self.assertFalse(handed or (keep/"etc/tp-direct/wait").exists(), where)
                    self.assertEqual((self.files(), w.due()), (original, False), where)
                    if all(u["state"] == "active" for u in units.values()):
                        w.advance(w.now + 500)              # 原來的跳板機後來也不見了的話，等它回來
                        self.assertEqual(w.where(), [self.a, self.a], where)
                    total += 1
                    continue
                self.assertIn(result, results, where)
                self.assertEqual(w.up(), ["users", "admin"], where)
                used = {w.units[n].used["host"] + ":" + str(w.units[n].used["port"]) for n in LINKS}
                self.assertEqual(used, {last["to"] if result == "new" else last["from"]}, where)
                if result != "new":
                    self.assertEqual(self.files(), before, where)
                self.assertFalse(w.due(), where)
                left = sorted(p.name for p in self.d.iterdir() if not (w.full and p.name.endswith(".tp-new")))
                self.assertEqual([x for x in STANDARD if x not in left], [], where)
                self.assertLessEqual(set(left) - set(STANDARD), {"next", "wait", "old", "users.key.new", "admin.key.new"}, where)
                total += 1
            w.watch, w.full, w.deaf, w.fault = lambda: None, 0, 0, lambda args: None
            self.only_direct(w)
            # 刪到一半停掉時留下的東西，下一次變更不受影響
            for f in ("next", "wait", "old"):
                (self.d/f).mkdir(exist_ok=True)
            (self.d/"users.key.new").write_text("rest\n")
            h.auto = True
            c = w.jumps[("100.64.3.50", 22)] = Jump(support.key(), self.keys())
            out, why = self.paste("100.64.3.50", 22, "y")
            self.assertEqual((why, w.up(), w.units[LINKS[0]].jump), (None, ["users", "admin"], c), out)
            self.clean()
            shutil.rmtree(self.w/"gpu")
        return total

    def test_stopped_anywhere_same_jump(self):
        self.assertGreater(self.crash(["works"]), 100)

    def test_stopped_anywhere_another_jump(self):
        self.assertGreater(self.crash(["another", "refused"]), 150)

    def test_stopped_anywhere_put_back(self):
        self.assertGreater(self.crash(["taken"]), 100)

    def test_stopped_anywhere_old_dies(self):
        self.assertGreater(self.crash(["old dies"]), 100)

    def test_stopped_anywhere_old_dead(self):
        self.assertGreater(self.crash(["old dead"]), 100)

    def test_stopped_anywhere_replaced(self):
        self.assertGreater(self.crash(["replaced"]), 100)

    def test_stopped_anywhere_rotate(self):
        self.assertGreater(self.crash(["rotate"]), 100)

    def test_stopped_anywhere_rotate_and_change(self):
        self.assertGreater(self.crash(["rotate, change"]), 100)

    def test_stopped_anywhere_left_behind(self):
        """上一次的還沒有完全換回來（systemd 不接受要求），又交來一次。"""
        self.assertGreater(self.crash(["left behind"]), 100)

    def test_disk_full_anywhere(self):
        """從任何一步起磁碟滿了 90 秒：連線照樣連著或在重試；有空間以後做完，不會停在中間。
        （原來的跳板機同時不見了的那幾種（A_GONE）不試：這時停在「沒有換」，要等它回來才連得上。）"""
        names = [x[0] for x in self.stories() if x[0] not in A_GONE]
        self.assertGreater(self.crash(names, hows=("disk full",)), 300)

    def every_request(self, how, least=150):
        """每一種變更，向 systemd 提出的每一個要求都失敗一次。"""
        self.assertGreater(self.crash([x[0] for x in self.stories()], hows=(how,)), least)

    def test_requests_refused(self):
        """systemd 沒有接受（只有那一次）：最後兩條都連著同一台，檔案和結果都對。"""
        self.every_request("refused")

    def test_requests_done_but_not_answered(self):
        """照做了，可是 25 秒後才回答失敗。"""
        self.every_request("late")

    def test_requests_hang(self):
        """沒有做，也沒有回答，等到逾時。"""
        self.every_request("hung")

    def test_requests_accepted_but_not_done(self):
        """說接受了，卻沒有做（只有那一次）：提交了要求不算，要看到它真的重新啟動過。"""
        self.every_request("lost", 50)

    def test_requests_refused_for_a_while(self):
        """從任何一個要求起，90 秒內的要求都不接受。"""
        self.every_request("deaf")

    def test_everything_goes_wrong(self):
        """連續停掉、停電、關機，中間 systemd 不接受要求、不回答，或磁碟滿了：隨機組合，次序每次都一樣。"""
        names = [x[0] for x in self.stories()]
        self.assertEqual(self.crash(names, often=12, hows=HOWS + FAULTS), 12 * len(names))

    def test_result_is_lost(self):
        """服務停了，也沒有留下結果（例如磁碟滿了）：馬上說，不是等 15 分鐘。"""
        h, g, w = self.site()
        clock = types.SimpleNamespace(monotonic=lambda: w.now, sleep=w.sleep)
        with patch.object(g, "time", clock):
            start = w.now
            out, why = h.call(lambda: g.direct_follow("0123456789ab"))
        self.assertIn("沒有留下結果", why)
        self.assertLess(w.now - start, 5)

    def test_stopped_again_and_again(self):
        """連續停掉好幾次，有的在接著做的時候又停掉。"""
        names = [x[0] for x in self.stories()]
        self.assertEqual(self.crash(names, often=12), 12 * len(names))


if __name__ == "__main__":
    unittest.main()
