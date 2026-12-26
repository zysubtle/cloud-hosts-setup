#!/usr/bin/env python3
"""Changing an existing direct connection, and undoing the change when it does not connect: rehearsal with real programs.
Real: systemd (the user's own manager), ssh, sshd (two jump hosts and the GPU host), the GPU role's script, its units and
tp-direct-change.py. Adapters: paths below a temporary directory, the unit options that need root are left out, and
the unit names get a prefix, so nothing of this computer is touched. The simulated part, including a crash before
every single step, is in direct_change.py.

  direct_undo.py [--real-time] [scenario ...]     scenarios run side by side; without --real-time all waits are 1/5

Run only as an unprivileged disposable Linux account with a user systemd (log in over SSH, not with su).
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
SCENARIOS = ("refused", "port", "back", "kill", "terminate", "power", "keys", "dead", "stuck", "once", "damaged", "undone", "lostkey", "unusable",
             "nokeyfile", "otherkey", "otherhost", "sshport", "wrongkey")
AT_ONCE = 9            # every scenario reloads the user's systemd many times: with more of them its answers take seconds
RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "")
ENABLED = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home()/".config")/"systemd/user"       # where "enable" puts its links
KINDS = ("users", "admin")
ME = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
sys.dont_write_bytecode = True

# unit files of the kit -> units of the user's manager: other paths, a prefix, and without what only root may set
MAP = r'''import re
from pathlib import Path
S, U, R, TAG, SCALE = Path("%(R)s/etc/systemd/system"), Path("%(U)s"), "%(R)s", "%(TAG)s", %(SCALE)s
U.mkdir(parents=True, exist_ok=True)
units = {p.name.replace("tp-direct", TAG): p.read_text() for p in S.glob("tp-direct*.service")}
for p in U.glob(TAG + "*.service"):
    if p.name not in units: p.unlink()
for name, t in units.items():
    t = re.sub(r"(?m)^(User|Group|IPAddress\w+|Private\w+|Protect\w+|NoNewPrivileges|CapabilityBoundingSet|Restrict\w+|"
               r"LockPersonality|SystemCall\w+|ReadWritePaths)=.*\n", "", t)
    t = re.sub(r"(?m)^RestartSec=(\d+)$", lambda m: f"RestartSec={int(m[1]) * SCALE:g}", t)
    t = t.replace("/etc/tp-direct", R + "/etc/tp-direct").replace("/srv/tp-vm", R + "/srv/tp-vm")
    t = re.sub(r"\btp-direct(?=(-try)?@)", TAG, t.replace("multi-user.target", "default.target"))
    (U/name).write_text(t.replace("[Service]\n", f"[Service]\nEnvironment=TP_SETUP_TEST={R} TP_DIRECT_SCALE={SCALE}\n"))
'''
# "deny" holds "<n> <arguments>": the n-th request like that from now on is not accepted; all others are
WRAP = r'''#!/usr/bin/python3 -I
import os, subprocess, sys
name, line, deny = sys.argv[0].rsplit("/", 1)[1], " ".join(sys.argv[1:]), "%(R)s/deny"
if name == "systemctl":
    with open("%(R)s/calls", "a") as f: f.write(line + "\n")
    n, what = open(deny).read().split(" ", 1) if os.path.exists(deny) else (0, "")
    if line == what:
        os.remove(deny)
        if n == "1": sys.exit("Failed to restart unit: Transport endpoint is not connected")
        with open(deny, "w") as f: f.write(f"{int(n) - 1} {what}")
if sys.argv[1] == "daemon-reload": subprocess.run(["/usr/bin/python3", "-I", "%(R)s/map.py"], check=True)
r = subprocess.run(["/usr/bin/" + name, "--user", *[a.replace("tp-direct", "%(TAG)s") for a in sys.argv[1:]]],
                   capture_output=True, text=True)
sys.stdout.write(r.stdout.replace("%(TAG)s", "tp-direct")); sys.stderr.write(r.stderr.replace("%(TAG)s", "tp-direct"))
sys.exit(r.returncode)
'''


def sh(*cmd, check=True):
    return subprocess.run([str(x) for x in cmd], capture_output=True, text=True, check=check, stdin=subprocess.DEVNULL)


def free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Gone(BaseException):
    """The administrator's SSH session, and the script with it, is gone."""


class Sshd:
    """One machine's sshd. With listen and admin: a jump host's, restricted like the account tp-direct there."""

    def __init__(self, lab, name, listen=None, admin=None, ports=1):
        self.lab, self.d, self.listen, self.admin = lab, lab.root/name, listen, admin
        self.d.mkdir()
        sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "x", "-f", self.d/"hostkey")
        self.hostkey = " ".join((self.d/"hostkey.pub").read_text().split()[:2])
        self.ports = [free() for _ in range(ports)]
        self.accept()
        limit = "" if listen is None else (
            "MaxAuthTries 1\nMaxSessions 0\nPermitOpen none\nAllowTcpForwarding remote\nGatewayPorts no\nPermitTTY no\n"
            "ClientAliveInterval 10\nClientAliveCountMax 3\nForceCommand /usr/sbin/nologin\nPermitListen "
            + " ".join(f"127.0.0.1:{p}" for p in [*range(listen, listen + 78), admin]) + "\n")
        (self.d/"conf").write_text("ListenAddress 127.0.0.1\n" + "".join(f"Port {p}\n" for p in self.ports)
                                   + f"HostKey {self.d}/hostkey\nPidFile {self.d}/pid\nUsePAM no\nUseDNS no\nStrictModes no\n"
                                   "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
                                   f"AuthorizedKeysFile {self.d}/keys\n{limit}")
        self.start()

    def accept(self, users=None, admin=None):
        """The public keys this machine accepts; without arguments: none."""
        def line(k, ports):
            return "restrict,port-forwarding," + ",".join(f'permitlisten="127.0.0.1:{p}"' for p in ports) + f" {k}\n"
        (self.d/"keys").write_text(line(users, range(self.listen, self.listen + 78)) + line(admin, [self.admin]) if users else "")

    def start(self):
        self.p = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", self.d/"conf"], stdin=subprocess.DEVNULL,
                                  stderr=(self.d/"log").open("a"), start_new_session=True)
        self.lab.procs.append(self.p)
        time.sleep(0.3)
        assert self.p.poll() is None, (self.d/"log").read_text()

    def move(self):
        """Listen on another port from now on; the sessions that are open stay."""
        self.p.terminate()
        self.p.wait()
        new = free()
        (self.d/"conf").write_text((self.d/"conf").read_text().replace(f"Port {self.ports[0]}\n", f"Port {new}\n"))
        self.ports = [new]
        self.start()

    def cut(self):
        """End all connections, the way the jump does when its administrator enters new keys."""
        def of(pid):
            return [int(x) for x in sh("pgrep", "-P", pid, check=False).stdout.split()]
        for pid in [c for p in of(self.p.pid) for c in (*of(p), p)]:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)

    def stop(self):
        self.cut()
        os.killpg(self.p.pid, signal.SIGTERM)
        self.p.wait()

    def code(self, port=0):
        return self.lab.g.code_encode("DIRECT", dict(jump="127.0.0.1", port=self.ports[port], hostkey=self.hostkey, user=ME,
                                                     listen=self.listen, admin=self.admin))


class Lab:
    """The GPU host, with its direct connection already set up to jump host A; B is another jump host."""

    def __init__(self, name, scale):
        n = SCENARIOS.index(name)
        self.scale, self.tag, self.units = scale, f"tptest{n}-direct", Path(RUNTIME)/"systemd/user"
        self.port_a, self.port_b, self.procs = 28000 + 200*n, 28100 + 200*n, []
        self.root = Path(tempfile.mkdtemp(prefix="tp-undo-"))

    def open(self):
        self.drop_units()
        r = self.root
        for sub in ("bin", "etc/systemd/system", "srv/tp-vm", "var/log", "var/lib/tp-gpu-setup", "proc/sys/kernel/random"):
            (r/sub).mkdir(parents=True)
        self.boot(1)
        values = dict(R=r, U=self.units, TAG=self.tag, SCALE=self.scale)
        (r/"map.py").write_text(MAP % values)
        for f in ("systemctl", "journalctl"):
            (r/"bin"/f).write_text(WRAP % values)
            (r/"bin"/f).chmod(0o755)
        for f in ("ss", "ssh"):
            (r/"bin"/f).symlink_to("/usr/bin/" + f)
        self.gpu = Sshd(self, "gpu")
        os.environ.update(TP_SETUP_TEST=str(r), TP_DIRECT_USER=ME, TP_RELAY_SSHD_CONFIG=str(self.gpu.d/"conf"),
                          PATH=f"{r}/bin:{os.environ['PATH']}")
        spec = importlib.util.spec_from_file_location("gpu_side", KIT/"gpu-side.py")
        self.g = g = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(g)
        g.ROLE = g.STATE_NAME = "gpu"
        self.d, self.st = r/"etc/tp-direct", {"done": []}
        self.a, self.b = Sshd(self, "a", self.port_a, self.port_a + 79, ports=2), Sshd(self, "b", self.port_b, self.port_b + 79)
        self.call(lambda: g.direct_begin(self.st), "100.64.2.7")
        self.a.accept(**self.keys())
        out = self.paste(self.a, "y")
        self.check("first setup: both connections are up, with their ports open on the jump host",
                   self.up() == [*KINDS] and all(map(self.listening, (self.port_a, self.port_a + 77, self.port_a + 79))), out)
        self.check("first setup installs nothing for later changes", not (r/"srv/tp-vm/tp-direct-change.py").exists())
        self.unit = r/"etc/systemd/system/tp-direct@.service"
        self.before, self.since = self.files(), self.entered()

    def boot(self, n):
        (self.root/"proc/sys/kernel/random/boot_id").write_text(f"boot-{n}\n")

    def drop_units(self):
        """Also what an earlier run left behind when it was killed."""
        sh("systemctl", "--user", "disable", "--now", f"{self.tag}-change.service", *(f"{self.tag}@{k}.service" for k in KINDS), check=False)
        sh("systemctl", "--user", "stop", f"{self.tag}*", check=False)
        for p in (*self.units.rglob(f"{self.tag}*"), *ENABLED.rglob(f"{self.tag}*")):     # "disable" does nothing for a missing unit
            p.unlink()
        sh("systemctl", "--user", "daemon-reload", check=False)
        sh("systemctl", "--user", "reset-failed", f"{self.tag}*", check=False)

    def close(self):
        self.drop_units()
        for p in self.procs:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGTERM)
        for p in self.procs:
            p.wait(10)                          # sshd removes its own pid file
        shutil.rmtree(self.root)

    # -- the script --

    def call(self, fn, *answers):
        """answers: what is typed, one after the other; or a function from the question to the answer."""
        left, out = list(answers), io.StringIO()

        def reply(prompt=""):
            if left and callable(left[0]):
                print(prompt)
                return left[0](prompt)
            print(prompt + (left[0][:12] if left else ""))
            if not left:
                raise EOFError
            return left.pop(0)
        with patch("builtins.input", reply), contextlib.redirect_stdout(out):
            try:
                fn()
            except (self.g.Fail, self.g.Stop) as e:
                print(f"stopped: {e}")
        print(out.getvalue())
        return out.getvalue()

    def paste(self, jump, *answers, port=0):
        return self.call(lambda: self.g.direct_connect(self.st), jump.code(port), *answers)

    def agree(self, jump):
        """Paste, and say yes to every question, whatever this version of the script asks."""
        return self.call(lambda: self.g.direct_connect(self.st), lambda prompt: jump.code() if "貼上直連碼" in prompt else "y")

    def leave(self, jump, port=0):
        """Paste, and lose the session (and the script) as soon as the change has been handed over."""
        def gone(ident):
            raise Gone
        with patch.object(self.g, "direct_follow", gone), contextlib.suppress(Gone):
            self.paste(jump, "y", port=port)

    def news(self):
        return self.call(lambda: self.g.direct_next(self.st))

    # -- what is there --

    def keys(self, new=""):
        return {k: " ".join(sh("ssh-keygen", "-y", "-f", self.d/f"{k}.key{new}").stdout.split()[:2]) for k in KINDS}

    def files(self):
        return {**{p.name: p.read_bytes() for p in self.d.iterdir() if p.is_file() and p.name != "last.json"},
                "unit": self.unit.read_bytes() if self.unit.exists() else b""}

    def show(self, unit, *names):
        r = sh("systemctl", "--user", "show", "-p", ",".join(names), unit).stdout
        v = dict(x.split("=", 1) for x in r.splitlines())
        return [v[x] for x in names]

    def up(self):
        return [k for k in KINDS if self.show(f"{self.tag}@{k}.service", "ActiveState") == ["active"]]

    def entered(self):
        return [self.show(f"{self.tag}@{k}.service", "ActiveEnterTimestampMonotonic", "NRestarts") for k in KINDS]

    def program(self, *names):
        return self.show(f"{self.tag}-change.service", *names)

    def listening(self, port):
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 1):
            return True
        return False

    def login(self, port):
        """What an administrator on the jump host gets from this port: the GPU host's sshd answers through the tunnel."""
        with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 3) as s:
            s.settimeout(5)
            return s.recv(20).startswith(b"SSH-2.0-")
        return False

    def last(self):
        return json.loads((self.d/"last.json").read_text())

    def phase(self):
        try:
            return json.loads((self.d/"change.json").read_text())["phase"]
        except FileNotFoundError:
            return None

    def clean(self):
        self.wait(lambda: self.program("ActiveState") == ["inactive"], 10, "end of the service")
        return (sorted(p.name for p in self.d.iterdir()) == ["admin.conf", "admin.key", "known_hosts", "last.json", "users.conf", "users.key"]
                and not (self.root/"etc/systemd/system/tp-direct-try@.service").exists())

    def wait(self, cond, limit, what):
        end = time.monotonic() + limit
        while not cond():
            if time.monotonic() > end:
                self.check(f"{what} within {limit:.0f} s", False)
            time.sleep(0.2)

    def check(self, label, good, text=""):
        print(f"{'OK' if good else 'FAILED'}  {label}", flush=True)
        if not good:
            print(text, sh("journalctl", "--user", "-u", f"{self.tag}*", "-n", "60", "--no-pager", "-o", "short-monotonic", check=False).stdout)
            raise SystemExit(1)

    def taken(self, port):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen()
        return s

    def restored(self, label):
        self.check(f"{label}: the original settings are back and both connections are up again",
                   self.files() == self.before and self.up() == [*KINDS] and self.last()["result"] == "back"
                   and self.listening(self.port_a) and self.login(self.port_a + 79))
        self.check(f"{label}: no connection is left on the new jump host", not self.listening(self.port_b))
        self.check(f"{label}: nothing of the change is left", self.clean())


def refused(lab):
    t = time.monotonic()
    out = lab.paste(lab.b, "y")
    lab.check("the new jump host refuses the key: not changed, and it says why",
              "✗ 沒有換。原來的設定和連線都沒有動過" in out and "跳板機不接受這台的金鑰" in out, out)
    lab.check("the original connections were never interrupted", (lab.files(), lab.entered()) == (lab.before, lab.since))
    lab.check("only one refused login on the new jump host (fail2ban)",
              (lab.b.d/"log").read_text().count("Connection closed by authenticating user") <= 1)
    lab.check("nothing of the change is left", lab.clean())
    lab.check("quick", time.monotonic() - t < 30)
    out = lab.paste(lab.a)
    lab.check("the same code again: no question, nothing restarted", "不用換" in out and lab.entered() == lab.since, out)


def port(lab):
    out = lab.paste(lab.a, "y", port=1)
    lab.check("another SSH port of the same jump host: both connections moved", "✓ 直連換好了" in out and lab.up() == [*KINDS]
              and lab.entered() != lab.since and all(f"  Port {lab.a.ports[1]}\n" in (lab.d/f"{k}.conf").read_text() for k in KINDS), out)
    lab.check("nothing of the change is left", lab.clean())
    lab.check("the script remembers the new one", lab.g.load_state()["direct"]["jump"]["port"] == lab.a.ports[1])


def back(lab):
    lab.b.accept(**lab.keys())
    with lab.taken(lab.port_b + 79):
        out = lab.paste(lab.b, "y")
    lab.check("login works, but the administrators' port is taken: it says so",
              "✓ 管理用的連線：登入得了" in out and "跳板機上的埠還被佔用" in out and "✓ 已經恢復原來的設定：兩條都連回" in out
              and "✓ 直連換好了" not in out, out)
    lab.restored("port taken")


def interrupted(lab, how):
    """The session is gone, and then the program itself is stopped in the middle of the change."""
    lab.b.accept(**lab.keys())
    with lab.taken(lab.port_b + 79):
        lab.leave(lab.b)
        lab.wait(lambda: lab.phase() == "new" and lab.listening(lab.port_b), 30, "the users' connection on the new jump host")
        pid = int(lab.program("MainPID")[0])
        how(pid)
        lab.wait(lambda: lab.phase() is None, 170*lab.scale + 20, "a result")
    lab.restored("interrupted")
    out = lab.news()
    lab.check("the next login shows the result, once", "✓ 已經恢復原來的設定" in out and lab.news() == "", out)


def kill(lab):
    interrupted(lab, lambda pid: os.kill(pid, signal.SIGKILL))


def terminate(lab):
    interrupted(lab, lambda pid: os.kill(pid, signal.SIGTERM))


def power(lab):
    names = [f"{lab.tag}-change.service", *(f"{lab.tag}@{k}.service" for k in KINDS)]

    def cut(pid):
        """Everything is killed at once; at the next start systemd starts what is enabled."""
        for n in names:
            sh("systemctl", "--user", "kill", "-s", "KILL", n, check=False)
        sh("systemctl", "--user", "stop", *names, check=False)
        lab.boot(2)
        lab.check("enabled for the next start", all(sh("systemctl", "--user", "is-enabled", n, check=False).stdout == "enabled\n" for n in names))
        sh("systemctl", "--user", "start", "--no-block", *names)
    interrupted(lab, cut)


def keys(lab):
    out = lab.call(lambda: lab.g.direct_begin(lab.st), "", "y")
    code = lab.g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1]
    new, old = {k: code[k] for k in KINDS}, lab.keys()
    lab.check("new keys are only put aside", new == lab.keys(".new") != old and lab.entered() == lab.since, out)
    time.sleep(15*lab.scale)
    lab.check("the connections still use the old keys", (lab.keys(), lab.entered(), lab.phase()) == (old, lab.since, "wait"))
    lab.a.accept(**new)
    lab.a.cut()
    t = time.monotonic()
    lab.wait(lambda: lab.phase() is None, 90*lab.scale + 10, "the new keys")
    lab.check("the jump host accepts the new keys: changed by itself", lab.up() == [*KINDS] and lab.keys() == new and lab.clean())
    print(f"      after {time.monotonic() - t:.1f} s")


def dead(lab):
    lab.a.stop()
    lab.wait(lambda: not lab.up(), 20, "the end of the original connections")
    out = lab.paste(lab.b, "y")
    lab.check("the original jump host is gone, the new one refuses: no claim that anything was restored",
              "本來就沒有連上" in out and "沒有一組設定是兩條都連上的" in out and "✓ 已經恢復" not in out, out)
    time.sleep(70*lab.scale)
    lab.check("still trying both", lab.phase() == "wait" and lab.up() == [])
    lab.b.accept(**lab.keys())
    lab.wait(lambda: lab.phase() is None, 200*lab.scale + 10, "the new jump host")
    lab.check("the new one accepts later: connected by itself", lab.last()["result"] == "new" and lab.up() == [*KINDS] and lab.clean())


def stuck(lab):
    """The original jump host does not answer at all. Every attempt takes 15 s and the two connections retry out of step, so
    one of them is always busy: the service must start all the same, and move to the new jump host."""
    lab.a.stop()
    quiet = [lab.taken(p) for p in lab.a.ports]             # accepts connections, never says anything
    lab.wait(lambda: not lab.up(), 20, "the end of the original connections")
    lab.b.accept(**lab.keys())
    for k, pause in zip(KINDS, (10*lab.scale + 2.5, 1)):    # longer than the pause between two attempts, shorter than an attempt
        sh("systemctl", "--user", "restart", "--no-block", f"{lab.tag}@{k}.service")
        time.sleep(pause)
    t = time.monotonic()
    lab.leave(lab.b)
    lab.check("both original connections hang, one is always trying: the service starts at once", time.monotonic() - t < 5)
    lab.wait(lambda: lab.phase() is None and (lab.d/"last.json").exists(), 90*lab.scale + 20, "a result")
    lab.check("changed to the new jump host", lab.last()["result"] == "new" and lab.up() == [*KINDS] and lab.clean())
    for s in quiet:
        s.close()


def once(lab):
    """The new jump host's port for the administrators is taken. While the change is being undone, systemd does not accept the
    request to restart the users' connection, one single time. (R2.3.2 left users on the new and admin on the original jump host.)"""
    lab.b.accept(**lab.keys())
    (lab.root/"deny").write_text("2 restart --no-block tp-direct@users.service")     # the first moves it, the second is the undo
    (lab.root/"calls").unlink()
    with lab.taken(lab.port_b + 79):
        out = lab.paste(lab.b, "y")
    lab.check("one request to systemd failed while undoing", not (lab.root/"deny").exists(), out)
    lab.restored("one request failed")
    lab.check("it says so, and that both are back", "！systemd 沒有接受重新啟動同事用連線的要求" in out and "✓ 已經恢復原來的設定：兩條都連回" in out, out)
    asked = (lab.root/"calls").read_text().splitlines()
    users, admin = (asked.count(f"restart --no-block tp-direct@{k}.service") for k in KINDS)
    lab.check("asked again for the users' connection only, the administrators' one was not interrupted again",
              users == 3 and admin in (1, 2), "\n".join(asked))      # 1: its own next attempt came first, with the original settings
    since = lab.entered()
    out = lab.call(lambda: lab.g.direct_state(lab.st))
    lab.check("the status: both connected", out.count("連上跳板機了") == 2, out)
    time.sleep(12*lab.scale)
    lab.check("and they stay", lab.entered() == since)


def damaged(lab):
    """Both connections are up, but a file they were started with is gone. Another code is pasted, and that jump host refuses both
    keys: no first setup over the original settings. (R2.3.2 lost both connections.)"""
    for f in (lab.d/"users.conf", lab.d/"admin.conf", lab.d/"known_hosts", lab.unit):
        f.unlink()
        if f == lab.unit:                       # as any package does that is installed meanwhile
            sh(lab.root/"bin/systemctl", "daemon-reload")
        out = lab.agree(lab.b)
        lab.check(f"without {f.name}: not changed, and the original connections were never interrupted",
                  lab.entered() == lab.since and lab.up() == [*KINDS] and lab.login(lab.port_a + 79), out)
        lab.check(f"without {f.name}: it says what is missing, and puts it back",
                  f.name in out and "這台設定過直連，但是有檔案不能用了" in out and lab.files() == lab.before
                  and "✗ 沒有換。原來的設定和連線都沒有動過" in out, out)
    os.kill(int(lab.show(f"{lab.tag}@users.service", "MainPID")[0]), signal.SIGTERM)
    lab.wait(lambda: lab.up() == [*KINDS] and lab.entered()[0] != lab.since[0], 20*lab.scale + 5, "a new users' connection")
    lab.check("with the service file back, systemd reconnects a dropped connection again", lab.listening(lab.port_a))


def undone(lab):
    """A file is gone, and the new jump host accepts the logins but not the administrators' port: changed, and changed back."""
    lab.b.accept(**lab.keys())
    (lab.d/"known_hosts").unlink()
    with lab.taken(lab.port_b + 79):
        lab.agree(lab.b)
    lab.restored("without known_hosts")
    lab.unit.unlink()
    lab.agree(lab.b)
    lab.check("without the service file: changed when the new jump host works", lab.last()["result"] == "new" and lab.up() == [*KINDS]
              and lab.listening(lab.port_b) and lab.login(lab.port_b + 79) and lab.clean())


def newkeys(lab, name, damage):
    """The key of one connection (its file, name) cannot be used, the connection is still up: nothing to put back, so a new pair, beside
    what is there."""
    lab.b.accept(**lab.keys())
    damage(lab.d/name)
    left = lab.files()
    with lab.taken(lab.port_b + 79):
        out = lab.agree(lab.b)
    lab.check("another jump host: refused, nothing touched", "stopped:" in out and (lab.files(), lab.entered()) == (left, lab.since), out)
    out = lab.call(lambda: lab.g.direct_begin(lab.st), lambda prompt: "")
    code = lab.g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1]
    new = {k: code[k] for k in KINDS}
    lab.check("it says which key, and new ones are only put aside", f"/etc/tp-direct/{name}：" in out and new == lab.keys(".new")
              and lab.entered() == lab.since and {**lab.files(), **left} == lab.files() and (name in left) == (lab.d/name).exists(), out)
    if name in left:
        lab.a.cut()
        lab.wait(lambda: lab.up() == ["users"] and lab.listening(lab.port_a), 20*lab.scale + 10, "the users' connection")
        time.sleep(15*lab.scale)
        out = lab.call(lambda: lab.g.direct_state(lab.st))
        lab.check("a login with this key works, but the jump host does not let it open the port: this connection stays away",
                  lab.up() == ["users"] and "remote port forwarding failed" in out, out)
    lab.a.accept(**new)
    lab.a.cut()
    lab.wait(lambda: lab.phase() is None, 90*lab.scale + 10, "the new keys")
    lab.check("the jump host accepts them: both connections use the new keys", lab.up() == [*KINDS] and lab.keys() == new
              and lab.login(lab.port_a + 79) and lab.clean())
    lab.b.accept(**new)
    out = lab.agree(lab.b)
    lab.check("now the other jump host works", "✓ 直連換好了" in out and lab.up() == [*KINDS] and lab.login(lab.port_b + 79), out)


def lostkey(lab):
    newkeys(lab, "users.key", lambda path: path.unlink())


def wrongkey(lab):
    newkeys(lab, "admin.key", lambda path: path.write_bytes(lab.before["users.key"]))


def unusable(lab):
    """Both connections are up and every file is there, but ssh would not take them any more when it starts again: a line it does not
    know, and a key that others may read. The new jump host lets one connection in, not the other: changed back, so they are needed."""
    def takes(kind):
        return "Authenticated to" in sh("ssh", "-v", "-F", str(lab.d/f"{kind}.conf"), "-o", "ClearAllForwardings=yes", "-T", "tp-jump", "true",
                                        check=False).stderr
    lab.b.accept(**lab.keys())
    lab.check("ssh takes the files of both connections", takes("users") and takes("admin"))
    with open(lab.d/"admin.conf", "a", encoding="utf-8") as f:
        f.write("  Compresion yes\n")
    (lab.d/"users.key").chmod(0o644)
    lab.check("now it takes neither, and the connections that are up do not notice",
              not takes("users") and not takes("admin") and lab.entered() == lab.since and lab.up() == [*KINDS])
    with lab.taken(lab.port_b + 79):
        out = lab.agree(lab.b)
    lab.check("it says which files, and what is wrong with them", "admin.conf：ssh 讀不懂（line" in out and "compresion" in out
              and "users.key：擁有者或權限不對" in out, out)
    (lab.d/"admin.conf.tp-bak").unlink(missing_ok=True)
    lab.restored("with files that ssh would not take")
    lab.check("ssh takes the files of both connections again", takes("users") and takes("admin"))


def astray(lab, name, change, said):
    """Both connections are up, every file is there and ssh can read it, but one points somewhere else: no way back once a connection
    is started again. The new jump host lets one connection in, not the other: changed back. (Found by the independent review of R2.3.3,
    which could not bring back the administrators' connection.)"""
    path = lab.d/name
    lab.b.accept(**lab.keys())
    path.write_text(change(path.read_text()))
    lab.check("the connections that are up do not notice", lab.entered() == lab.since and lab.up() == [*KINDS])
    with lab.taken(lab.port_b + 79):
        out = lab.agree(lab.b)
    path.with_name(name + ".tp-bak").unlink(missing_ok=True)
    lab.restored("a file that points somewhere else")
    lab.check("it says which file, and what is wrong with it", f"/etc/tp-direct/{name}：" in out and said in out, out)
    path.write_text(change(path.read_text()))
    since, wrong = lab.entered(), lab.files()
    out = lab.call(lambda: lab.g.direct_connect(lab.st), lambda prompt: lab.b.code() if "貼上直連碼" in prompt else
                   "n" if "現在補回來" in prompt else "y")
    lab.check("not put back: not changed, and the connections were not interrupted",
              "沒有換。原來的設定檔不完整，或指到別的地方" in out and (lab.files(), lab.entered()) == (wrong, since), out)


def nokeyfile(lab):
    astray(lab, "admin.conf", lambda text: text.replace("/admin.key", "/gone.key"), "/etc/tp-direct/gone.key，應該是 ")


def otherkey(lab):
    astray(lab, "admin.conf", lambda text: text.replace("/admin.key", "/users.key"), "/etc/tp-direct/users.key，應該是 ")


def otherhost(lab):
    astray(lab, "known_hosts", lambda text: f"tp-jump {lab.b.hostkey}\n", "主機金鑰和這台記下的直連碼不同")


def sshport(lab):
    """The GPU host's own sshd moves to another port while an administrator is logged in through the direct connection, whose settings
    still name the old one. Putting the file right interrupts nothing; the same code once more moves the connection."""
    port, jump = lab.port_a + 79, f"127.0.0.1:{lab.a.ports[0]}"
    with socket.create_connection(("127.0.0.1", port), 3) as session:
        lab.check("an administrator is logged in through the direct connection", session.recv(20).startswith(b"SSH-2.0-"))
        lab.gpu.move()
        lab.check("a new login gets nowhere", not lab.login(port))
        lab.check("the script still sees which jump host the connections are on",
                  {k: x[1] for k, x in lab.g.direct_links().items()} == dict.fromkeys(KINDS, jump), lab.g.direct_links())
        out = lab.call(lambda: lab.g.direct_connect(lab.st), "y", "")
        lab.check("the file is put right, nothing is interrupted", "再貼一次現在這台跳板機的直連碼" in out and lab.entered() == lab.since
                  and f" 127.0.0.1:{lab.gpu.ports[0]}\n" in (lab.d/"admin.conf").read_text(), out)
        out = lab.paste(lab.a, "y")
    lab.check("the same code: the administrators get to the new port", "✓ 直連換好了" in out and lab.up() == [*KINDS] and lab.login(port), out)
    (lab.d/"admin.conf.tp-bak").unlink()
    lab.check("nothing of the change is left", lab.clean())
    since = lab.entered()
    out = lab.paste(lab.a)
    lab.check("once more: no question, nothing restarted", "不用換" in out and lab.entered() == since, out)


def stop(number, _):
    for s in (signal.SIGALRM, signal.SIGTERM):
        signal.signal(s, signal.SIG_IGN)    # 收拾的時候不要再被打斷
    raise SystemExit("took too long" if number == signal.SIGALRM else "stopped")


def main():
    args = sys.argv[1:]
    scale = 1 if "--real-time" in args else 0.2
    names = [x for x in args if not x.startswith("--")] or list(SCENARIOS)
    if os.getuid() == 0:
        raise SystemExit("Use an unprivileged disposable Linux account")
    if not RUNTIME or sh("systemctl", "--user", "show-environment", check=False).returncode:
        print("SKIP  no user systemd here (log in over SSH, not with su)")
        return
    if "--one" in args:
        signal.signal(signal.SIGALRM, stop)
        signal.signal(signal.SIGTERM, stop)
        signal.alarm(int(300*scale) + 30)
        lab = Lab(names[0], scale)
        try:
            lab.open()
            globals()[names[0]](lab)
        finally:
            lab.close()
        return
    made = [d for d in (ENABLED/"default.target.wants", ENABLED, ENABLED.parent) if not d.exists()]
    logs, runs, left = {n: tempfile.TemporaryFile("w+") for n in names}, {}, list(names)
    signal.signal(signal.SIGTERM, stop)
    try:
        while left:
            if sum(p.poll() is None for p in runs.values()) == AT_ONCE:
                time.sleep(0.2)
                continue
            n = left.pop(0)
            runs[n] = subprocess.Popen([sys.executable, "-IB", __file__, "--one", n, *(["--real-time"] if scale == 1 else [])],
                                       stdin=subprocess.DEVNULL, stdout=logs[n], stderr=subprocess.STDOUT)
        bad = [n for n, p in runs.items() if p.wait()]
    finally:                            # stopped in the middle: every scenario removes its own services and folder
        for p in runs.values():
            p.terminate()
        for p in runs.values():
            p.wait()
        for d in made:
            with contextlib.suppress(OSError):
                d.rmdir()
    for n in names:
        logs[n].seek(0)
        text = logs[n].read()
        print("".join(f"OK  {n}: {x[4:]}\n" for x in text.splitlines() if x.startswith("OK  ")), end="")
        if n in bad:
            print(f"FAILED  {n}\n{text}")
    if bad:
        raise SystemExit(1)
    print("direct_undo: all scenarios passed")


if __name__ == "__main__":
    main()
