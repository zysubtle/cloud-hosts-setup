#!/usr/bin/env python3
"""直連：換設定、換金鑰、換新版的服務，連不上時自動換回原來的（R2.3.2，host/tp-direct-change.py）。
真的 ssh 和 sshd 的演練在 direct_undo.py。

The real script and the real program run against a simulated systemd, simulated jump hosts and a simulated clock, so
every moment can be tried, including a crash or a power cut before each single step. No root, no real service."""
import contextlib
import errno
import importlib.util
import io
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
STANDARD = ["admin.conf", "admin.key", "known_hosts", "last.json", "users.conf", "users.key"]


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


class World:
    """systemd、時間和跳板機。服務真的照單元檔和設定檔連線：位址、IPAddressAllow、主機金鑰、私鑰、埠都看。"""

    def __init__(self, root):
        self.root, self.now, self.boots = Path(root), 100.0, 1
        self.jumps, self.units, self.loaded, self.messages, self.calls, self.events = {}, {}, {}, [], [], []
        self.pubs, self.steps, self.stop_at, self.limit, self.watch = {}, 0, None, None, lambda: None
        self.silent = False     # systemctl 沒有回應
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

        def get(key):
            return re.findall(rf"^  {key} (.*)$", conf, re.M)
        key, hosts = Path(get("IdentityFile")[0]), Path(get("UserKnownHostsFile")[0])
        assert stat.S_IMODE(key.stat().st_mode) == 0o600 and self.owner(key) == (TP, TP), key
        for p in {path, path.parent, hosts, hosts.parent, key}:
            assert self.readable(p), (p, oct(p.stat().st_mode), self.owner(p))
        return dict(host=get("HostName")[0], port=int(get("Port")[0]), pub=self.pub(key), kind=kind,
                    hostkey=hosts.read_text().removeprefix("tp-jump ").strip(),
                    listen=[int(x.split()[0].rsplit(":", 1)[1]) for x in get("RemoteForward")],
                    allowed=re.search(r"^IPAddressAllow=(.*)$", text, re.M)[1].split(),
                    again="\nRestart=always\n" in text)

    def outcome(self, name, s=None):
        """這次連線的結果：(幾秒後, 訊息或 None 表示連上, 設定)。"""
        s = s or self.settings(name)
        jump = self.jumps.get((s["host"], s["port"]))
        if s["host"] not in s["allowed"] or jump is None or not jump.up:
            return 15, f"error: ssh: connect to host {s['host']} port {s['port']}: Connection timed out", s
        if jump.hostkey != s["hostkey"]:
            return 1, "fatal: Host key verification failed.", s
        if jump.keys.get(s["kind"]) != s["pub"]:
            jump.refusals += 1                          # MaxAuthTries 1 的 sshd 是第一種；兩種 ssh 都會寫
            return 1, (f"error: Received disconnect from {s['host']} port {s['port']}:2: Too many authentication failures\n"
                       f"Disconnected from {s['host']} port {s['port']}" if jump.refusals % 2 == 0 else
                       f"fatal: tp-direct@{s['host']}: Permission denied (publickey)."), s
        taken = [p for p in s["listen"] if jump.ports.get(p) not in (None, name)]
        if taken:
            return 1, f"fatal: Error: remote port forwarding failed for listen port {taken[0]}", s
        return 1, None, s

    def start(self, name):
        u = self.units.setdefault(name, Unit())
        self.halt(name)
        delay, message, s = self.outcome(name)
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
        return self.drop(name, s["again"])

    def drop(self, name, again=True):
        self.halt(name)
        u = self.units[name]
        u.state, u.due, u.step = ("activating", self.now + 10, "again") if again else ("failed", None, None)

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
            if ports and jump.up:
                jump.ports.update({p: "stale" for p in ports})
                self.at(30, lambda jump=jump, ports=ports: [jump.ports.pop(p) for p in ports if jump.ports.get(p) == "stale"])
        self.boots, self.now, self.events = self.boots + 1, 30.0, [(max(30.0, t - self.now + 30), a) for t, a in self.events]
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
                out.append(f"Id={n}\nActiveState={u.state}\nActiveEnterTimestampMonotonic={int(u.enter * 1e6)}\n")
            return done(cmd, 0, "\n".join(out))
        if verb == "is-active":
            return done(cmd, 0 if units[-1] in self.units and self.units[units[-1]].state == "active" else 3)
        if verb == "daemon-reload":
            self.reload()
        if self.down and verb in ("start", "restart"):
            return done(cmd, 1, "", "Transaction for this unit is destructive (shutdown.target has 'start' job queued).")
        for n in units:
            if n.startswith("tp-direct-try@") and n[:14] + ".service" not in self.loaded and verb != "stop":
                return done(cmd, 5, "", f"Unit {n} not found.")
            if verb == "enable":
                self.wants(n).parent.mkdir(parents=True, exist_ok=True)
                self.wants(n).unlink(missing_ok=True)
                self.wants(n).symlink_to("/etc/systemd/system/" + re.sub(r"@.*(?=\.)", "@", n))
            elif verb == "disable":
                self.wants(n).unlink(missing_ok=True)
            if verb in ("start", "restart") and "--no-block" in args:
                u = self.units.setdefault(n, Unit())    # systemd 晚一點才做：在那之前看到的還是原來連著的樣子
                u.due, u.step = self.now + 0.05, "again"
            elif verb in ("start", "restart"):
                self.start(n)
                self.advance(self.units[n].due)         # 等第一次的結果
                if self.units[n].state != "active":
                    return done(cmd, 1, "", f"Job for {n} failed.")
            elif verb == "stop" or verb == "disable" and "--now" in args:
                for x in [x for x in self.units if re.fullmatch(re.escape(n).replace(r"\*", ".*"), x)]:
                    self.halt(x)
        return done(cmd)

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
            self.trace.append(repr((what, sorted(self.up()), sorted(disk.items()))))
        if self.how == "disk full" and self.steps == self.stop_at:
            self.full = self.now + 90
        elif self.how != "disk full" and self.stop_at and self.steps >= self.stop_at:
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
            return world.command(cmd)
        m.TEST = None                       # 和 root 執行時一樣設定擁有者（路徑在載入時已經定了）
        m.os, m.shutil = Files(), types.SimpleNamespace(rmtree=rmtree)
        m.subprocess = types.SimpleNamespace(run=run, DEVNULL=None, SubprocessError=subprocess.SubprocessError,
                                             CompletedProcess=subprocess.CompletedProcess)
        m.time = types.SimpleNamespace(monotonic=lambda: world.now, time=world.epoch, sleep=world.sleep,
                                       strftime=lambda f: "2026-12-25 12:00")
        self.program = m
        return m

    def run(self, seconds=3600, stop_at=None, how="killed"):
        """執行程式，最多給它 seconds 秒（模擬的時間）。做完是 True，還在等是 False；stop_at：做到第幾步時停掉。
        how 是 shutdown：從那一步開始正常關機，兩條連線也停掉，比這個程式早一點；disk full：不停掉，從那一步起磁碟滿了 90 秒。"""
        self.limit, self.stop_at, self.steps, self.how = self.now + seconds, stop_at, 0, how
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

    def answer(self, name, cmd):
        units = [x for x in cmd[2:] if x.startswith("tp-direct")]
        if name == "journalctl" and cmd[cmd.index("-u") + 1].startswith("tp-direct"):
            return self.world.command(cmd)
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
        owners = {p.name: (self.h.world.owner(p), oct(stat.S_IMODE(p.stat().st_mode)))
                  for p in (*self.d.iterdir(), self.h.path("/etc/systemd/system/tp-direct@.service"))}
        owners.pop("last.json", None)
        self.assertEqual(owners, {"tp-direct@.service": ((0, 0), "0o644"), **{f"{k}.key": ((TP, TP), "0o600") for k in KINDS},
                                  **{x: ((0, TP), "0o640") for x in ("known_hosts", "users.conf", "admin.conf")}})

    def result(self):
        return json.loads((self.d/"last.json").read_text())["result"]

    def enter(self):
        return [self.h.world.units[n].enter for n in LINKS]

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
                self.assertIn("現在兩組設定都連不上", out)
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
                self.assertIn("（現在試的是這一組）", here)
                self.assertIn("跳板機上的埠還被佔用", here)
                self.assertEqual(out.count("連上跳板機了"), 1)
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
            self.assertIsNone(h.call(lambda: g.direct_request(g.direct_texts(j), j))[1])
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
        self.assertIn("現在兩組設定都連不上", out)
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
        h, g, w = self.site(switch_off=True)
        before = self.files()
        w.switch_off(self.a)
        w.jumps[(OTHER, 22)] = Jump(support.key())
        c = w.jumps[("100.64.3.50", 22)] = Jump(support.key())
        h.patience = 130                                # 停在輪到新的設定時
        out, why = self.paste(OTHER, 22, "y")
        self.assertIn("現在兩組設定都連不上", out)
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

    def test_rotate_and_change(self):
        """金鑰還在等的時候又換設定：用新的金鑰。沒有換成的話回去等，跳板機之後改收新的金鑰也還連得上。"""
        for works in (False, True):
            with self.subTest(works=works):
                shutil.rmtree(self.w/"gpu", ignore_errors=True)
                h, g, w = self.site(switch_off=True)
                h.call(lambda: g.direct_begin(self.st), "", "y")
                new, before = self.keys(".new"), self.files()
                b = w.jumps[(OTHER, 22)] = Jump(support.key(), new if works else self.keys())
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
                ours = r"systemctl (is-active --quiet|enable|restart|start|daemon-reload)( tp-direct(-change|@users|@admin)\.service)*"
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
        return (("works", port, {"new", "back"}), ("another", other(), {"new", "back"}), ("refused", other(keys=False), {"same", "back"}),
                ("taken", other(ports=(26022,)), {"back"}), ("old dies", other(ports=(26230, 26022), old_dies=4), {"back"}),
                ("drops", other(lasts=12, old_dies=4), {"back"}), ("old dead", dead, {"new"}), ("replaced", replaced, {"new"}), ("rotate", rotate, {"new"}), ("rotate, change", rotate_then_change, {"new"}))

    def crash(self, names, often=None, hows=("killed", "power cut", "shutdown")):
        """在每一步以前停掉一次：程式被停掉（5 秒後 systemd 再啟動）、停電，或正常關機（重新開機）。often：改成隨機連續停掉好幾次，
        做這麼多回。hows 也可以是 disk full：從那一步起 90 秒寫不了檔案，程式自己停掉時 5 秒後再啟動。隨時檢查：

        - 每條連線的設定檔、主機金鑰、私鑰都在，而且是同一組（原來的，或新的）；服務也准它連那個位址
        - 原來的設定、金鑰在換好以前都還在
        - 連線不會只是停在那裡（沒有連著，也沒有在重試）
        最後兩條都連著、檔案是完整的一組、沒有留下東西，而且結果說的是真的。"""
        total = 0
        for name, story, results in [x for x in self.stories() if x[0] in names]:
            h, g, w = self.site(switch_off=True)
            h.auto = False
            with patch.object(g, "direct_follow", lambda ident: "same"):
                story(h, g, w)
            keep, begin = self.w/"keep", (w.now, w.boots)
            shutil.rmtree(keep, ignore_errors=True)
            shutil.copytree(h.root, keep, symlinks=True)
            before = self.files()
            backup = direct.tree(self.d/"old") if (self.d/"old").exists() else None
            units = {n: dict(vars(u)) for n, u in w.units.items()}
            jumps = {j: dict(vars(j), keys=dict(j.keys), ports=dict(j.ports)) for j in set(w.jumps.values())}
            events, loaded, messages = list(w.events), dict(w.loaded), list(w.messages)
            seen = {}

            def watch():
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

            def fresh():
                shutil.rmtree(h.root)
                shutil.copytree(keep, h.root, symlinks=True)
                w.now, w.boots = begin
                w.units = {n: Unit() for n in units}
                for n, u in units.items():
                    vars(w.units[n]).update(u, ports=list(u["ports"]))
                for j, v in jumps.items():
                    vars(j).update(v, keys=dict(v["keys"]), ports=dict(v["ports"]))
                w.events, w.loaded, w.messages, w.full = list(events), dict(loaded), list(messages), 0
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
            plans = [[(at, how)] for at in sorted(points) for how in hows]
            if often:
                dice = random.Random(name)
                plans = [[(dice.randint(1, dice.choice((5, 30, steps))), dice.choice(("killed", "power cut", "shutdown")))
                          for _ in range(dice.randint(2, 6))] for _ in range(often)]
            for plan in plans:
                fresh()
                where = f"{name} ({steps} steps): " + ", ".join(f"{how} before step {at}" for at, how in plan)
                for at, how in plan:
                    if not w.due():
                        break                       # 已經做完了
                    try:
                        self.assertTrue(w.run(stop_at=at, how=how), where)
                        if not w.down:
                            break
                    except (Killed, OSError):
                        pass
                    if how in ("killed", "disk full"):
                        w.advance(w.now + 5)
                    else:
                        w.reboot()
                while w.now < w.full and w.due():
                    with contextlib.suppress(OSError):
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
                result = self.result()
                self.assertIn(result, results, where)
                self.assertEqual(w.up(), ["users", "admin"], where)
                used = {w.units[n].used["host"] + ":" + str(w.units[n].used["port"]) for n in LINKS}
                last = json.loads((self.d/"last.json").read_text())
                self.assertEqual(used, {last["to"] if result == "new" else last["from"]}, where)
                if result != "new":
                    self.assertEqual(self.files(), before, where)
                self.assertFalse(w.due(), where)
                left = sorted(p.name for p in self.d.iterdir())
                self.assertEqual([x for x in STANDARD if x not in left], [], where)
                self.assertLessEqual(set(left) - set(STANDARD), {"next", "wait", "old", "users.key.new", "admin.key.new"}, where)
                total += 1
            w.watch, w.full = lambda: None, 0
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

    def test_disk_full_anywhere(self):
        """從任何一步起磁碟滿了 90 秒：連線照樣連著或在重試；有空間以後做完，不會停在中間。
        （原來的跳板機同時不見了的那幾種不試：這時停在「沒有換」，要等它回來才連得上。）"""
        names = ["works", "another", "refused", "taken", "rotate", "rotate, change"]
        self.assertGreater(self.crash(names, hows=("disk full",)), 300)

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
