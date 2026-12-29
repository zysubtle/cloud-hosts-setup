"""The four machines tp-admin.py manages, on this one: every login, both direct connections, the kit's program that changes
them and the containers' SSH are real (loopback addresses); systemd, the VM, the GPU and Docker are adapters, most of them
those of tp-gpu-kit/tests/handoff.py.
Run only as an unprivileged Linux account that may be thrown away. Nothing outside the test folder is changed."""
import builtins
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess as sp
import sys
import threading
import time

from terminal import PYTHON, Terminal, put                                         # noqa: F401  (PYTHON is used by the tests)

HERE = Path(__file__).resolve().parent
KIT = HERE.parent / "tp-gpu-kit"
os.environ.pop("CLAUDECODE", None)
sys.dont_write_bytecode = True


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


first = load("first", KIT / "tests/direct_first.py")
joint, lab, verify = first.joint, first.lab, first.verify
J, G, E, V, G2, user = joint.J, joint.G, joint.E, joint.V, joint.G2, joint.user
C, OUT, M, J2 = "127.0.0.8", "127.0.0.1", "127.0.0.9", "127.0.0.10"       # the Claude server, the address it is seen from, the Mac,
H = "127.0.0.11"                    # another address the jump gets later; and where the administrator finds the GPU server
PASSWORDS = {"jump": "jump-Secret-1", "claude": "claude-Secret-2", "gpu": "gpu-Secret-3"}
STUB = '''
import builtins, os
TEST = os.environ["TP_SETUP_TEST"]
TASK = builtins.SIM_TASK
RELAY = next((x for x in TASK["cmd"][1:2]), "")
def verify_release():
    return True
def run(cmd, **kw):
    return cmd, kw
def main(argv):
    TASK["answer"] = run(TASK["cmd"], **TASK["kw"])
    TASK["env"] = dict(os.environ)
    return 0
'''
SUDO = '''#!/bin/sh
# only the way tp-admin.py calls it: sudo -k -S -p PROMPT command...
[ "$1 $2 $3" = "-k -S -p" ] || exit 9
prompt=$4; shift 4
if [ -s "$SIM_PLACE/$SIM_ROLE.password" ]; then
  n=0
  while :; do
    printf %s "$prompt" >&2
    IFS= read -r word || exit 1
    echo "$SIM_ROLE" >> "$SIM_PLACE/sudo.log"
    [ "$word" = "$(cat "$SIM_PLACE/$SIM_ROLE.password")" ] && break
    n=$((n + 1)); [ $n -lt 3 ] || exit 1
    echo "Sorry, try again." >&2
  done
fi
SIM_ROOT=1; export SIM_ROOT
exec "$@"
'''
SYSTEMD = '''#!/usr/bin/python3 -I
# systemctl and journalctl for tp-direct-change.py: see Site.service
import json, os, socket, sys
with socket.socket(socket.AF_UNIX) as s:
    s.connect("%s")
    s.sendall(json.dumps([os.path.basename(sys.argv[0]), *sys.argv[1:]]).encode() + b"\\n")
    r = json.loads(s.makefile().readline())
print(r["out"], end="")
sys.exit(r["rc"])
'''
DIRECT = {"users": 26222, "admin": 26022}       # the first port each direct connection opens on the jump


GOOD = "規則都在，和設定一致。\n"        # what both firewall scripts say when nothing is wrong
# The programs of the kit that are installed on the GPU server and in the VM, and run there once a minute: where, and what they are in the pack
PROGRAMS = {"vm-firewall.sh": ("gpu", "srv/tp-vm", "host"), "tp-vm-check.py": ("gpu", "srv/tp-vm", "host"),
            "firewall.sh": ("vm", "srv/tp-gpu/build", "container"), "check-containers.py": ("vm", "srv/tp-gpu/build", "container")}


class Site(first.First):
    shown = ""                          # what the tool showed last

    def __init__(self, root, tool):
        super().__init__(root)
        self.tool, self.mac = Path(tool), root / "mac"
        self.asked, self.ran, self.programs, self.hook = [], [], [], None
        self.failing = {}               # {part of a command: what happens when it runs}; it then fails, with the exit code that this gives back, or 1
        self.hidden = set()             # containers that Docker does not know
        self.docker_fails = ""          # part of a command that then fails
        self.started, self.says = [], {}        # the PROGRAMS that were started; {name: [(exit code, what it prints), ...]}, one each time
        self.heard = {}                 # {n: [(when, a line that the container's sshd has written)]}
        self.mac.mkdir()
        lab.key(self.mac / "key")
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(root / "test.sock"))
        self.listener.listen(20)
        self.up, self.wanted, self.changing, self.lock = {}, {}, None, threading.RLock()
        self.refused = set()            # {(connection or "try", address)}: the jump at this address does not take this one
        self.no_boot = set()            # {connection}: not enabled, it would not start again after a restart of the GPU server
        self.timer = True               # the GPU server's own check, once a minute, is on
        self.vm_timer = True            # the VM's too; it is on from the first setup, with or without users
        self.strays = {}                # {n: sshd processes of a container whose parent is gone}
        self.tasks = []                 # programs of the colleagues' that would go on after the test
        self.systemd = socket.socket(socket.AF_UNIX)
        self.systemd.bind(str(root / "systemd.sock"))
        self.systemd.listen(20)
        threading.Thread(target=self.services, daemon=True).start()
        for name in ("systemctl", "journalctl"):
            f = self.machines["gpu"] / "bin" / name
            f.parent.mkdir(exist_ok=True)
            f.write_text(SYSTEMD % (root / "systemd.sock"))
            f.chmod(0o755)
        (root / "stub").mkdir()
        for name in ("claude-side.py", "gpu-side.py"):
            (root / "stub" / name).write_text(STUB)
        self.admin_port, self.kept = {}, {}

    # ---- the machines ----
    def answer(self, role, cmd, kw):
        """What handoff.py's adapters say to one command of a role script: (real, cmd, kw) or a finished result."""
        for what, happens in self.failing.items():
            if what in " ".join(cmd):
                return {"answer": joint.result(cmd, "", happens() or 1)}
        if cmd[0] == "ssh-keyscan" and cmd[-1] == J2:               # an address the adapters do not know
            return {"answer": (cmd, dict(kw))}
        script = cmd[1] if cmd[0] == "sh" else cmd[2] if cmd[:2] == ["python3", "-I"] else ""
        if role in ("gpu", "vm") and script and not Path(script).exists():
            return {"answer": joint.result(cmd, f"{cmd[0]}: can't open file '{script}': [Errno 2] No such file or directory\n", 2)}
        name = Path(script).name
        if name in PROGRAMS and Path(script) == self.program(name):
            self.started.append(name)
            if Path(script).read_bytes() != (self.roles["gpu"] / PROGRAMS[name][2] / name).read_bytes():
                return {"answer": (cmd, dict(kw))}                  # not the kit's: it is really executed
            if self.says.get(name):
                rc, said = self.says[name].pop(0)
                return {"answer": joint.result(cmd, said, rc)}
        if role == "vm" and cmd[0] == "sh" and cmd[-1] == "status":
            return {"answer": joint.result(cmd, GOOD)}
        if role == "vm" and cmd[:2] == ["systemctl", "is-active"] and cmd[-1] == "tp-gpu-firewall.timer":
            return {"answer": joint.result(cmd, rc=0 if self.vm_timer else 3)}
        if cmd[:3] == ["docker", "compose", "stop"]:                # the adapters only start containers
            n = int(cmd[3].removeprefix("tp-gpu-user"))
            for p in (*self.ends.pop(n, ()), self.vm_ports.pop(n, None)):
                if p:
                    lab.stop(p)
        task = builtins.SIM_TASK = {"cmd": cmd, "kw": dict(kw)}
        roles = self.roles
        self.roles = {k: self.w / "stub" for k in roles}
        try:
            self.manage(role, [])
        finally:
            self.roles = roles
        return task

    def answers(self, p):
        """One that was cut off does not answer. handoff.py only asks connections that are open."""
        try:
            return super().answers(p)
        except BrokenPipeError:
            return False

    def program(self, name):
        """Where this one of PROGRAMS is installed."""
        role, folder, _ = PROGRAMS[name]
        return self.machines[role] / folder / name

    def entry(self, action, port):
        """As systemd does it, "enable --now" leaves an entry that is running alone; in handoff.py it is started anew, and connections break."""
        if action == "enable" and super().entry("is-active", port) == 0:
            self.enabled.add(f"tp-entry@{port}.socket")
            return 0
        return super().entry(action, port)

    def docker(self, *cmd):
        """What docker says in the VM: (exit code, output, errors). A container is the sshd that handoff.py started for it."""
        if self.docker_fails and self.docker_fails in " ".join(cmd):
            return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n"
        on = {f"tp-gpu-user{n}": p[0] for n, p in self.ends.items() if n not in self.hidden}
        if cmd[0] == "ps":
            assert cmd[-2:] == ("--format", "{{.Names}}"), cmd
            one = [x.removeprefix("name=") for x in cmd if x.startswith("name=")]
            return 0, "".join(f"{x}\n" for x, p in on.items() if (p.poll() is None or "-a" in cmd) and all(re.search(y, "/" + x) for y in one)), ""
        if cmd[0] == "inspect":
            assert cmd[1:3] == ("--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}"), cmd
            return 0, "".join(f"/{x} {x[-1] * 64} 2026-01-01T00:00:00.{on[x].pid:09}Z\n" for x in cmd[3:]), ""
        if cmd[0] == "logs":                    # like Docker: with the time in UTC; what the container writes to its stderr comes from docker's
            assert cmd[1] == "--timestamps" and len(cmd) == 3, cmd
            return 0, "", "".join(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(at))}.{int(at % 1 * 1e9):09}Z {line}"
                                  for at, line in self.heard.get(int(cmd[2][11:]), ()))
        assert cmd[0] == "top" and cmd[2] == "-eo", cmd
        r = sp.run(["/usr/bin/ps", "-ww", "-o", cmd[3], "-p", ",".join(map(str, self.inside(int(cmd[1][11:]))))], capture_output=True, text=True)
        return r.returncode, r.stdout, r.stderr

    def inside(self, n):
        """The processes of a container: its sshd, all that this one started, and what goes on there without a connection."""
        pids = [self.ends[n][0].pid, *(x for x in self.strays.get(n, ()) if Path(f"/proc/{x}").exists())]
        for pid in pids:
            pids += map(int, sp.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split())
        port = re.search(r"(?m)^Port (\d+)", (self.w / f"dev{n}/sshd_config").read_text())[1]
        for p in Path("/proc").glob("[0-9]*/environ"):
            with contextlib.suppress(OSError):
                if re.search(rf"\0SSH_CONNECTION=[^\0]* {re.escape(E)} {port}\0".encode(), b"\0" + p.read_bytes()) and int(p.parent.name) not in pids:
                    pids.append(int(p.parent.name))
        return pids

    def endpoint(self, n):
        """A container that comes back keeps its host key."""
        new = lab.key
        lab.key = lambda p: " ".join(Path(f"{p}.pub").read_text().split()[:2]) if p.exists() else new(p)
        shutil.rmtree(self.w / f"dev{n}", ignore_errors=True)
        said = self.w / f"dev{n}.log"           # sshd's stderr goes here
        said.unlink(missing_ok=True)
        os.mkfifo(said)

        def listen():
            with said.open(errors="replace", newline="\n") as f:
                for line in f:
                    self.heard.setdefault(n, []).append((time.time(), line))
        threading.Thread(target=listen, daemon=True).start()
        try:
            super().endpoint(n)
        finally:
            lab.key = new

    # ---- the direct connections and the service that changes them ----
    def link(self, action, kind):
        """tp-direct@users and tp-direct@admin: the unit's ssh command. Up once its ports are open on the jump, as in handoff.py."""
        with self.lock:
            if action == "stop":
                self.wanted.pop(kind, None)
            if action not in ("restart", "start") or action == "start" and super().link("is-active", kind) == 0:
                return super().link(action, kind)
            super().link("stop", kind)
            d, log = self.machines["gpu"], self.w / f"link-{kind}.log"
            conf = d / f"etc/tp-direct/{kind}.conf"
            unit = (d / "etc/systemd/system/tp-direct@.service").read_text()
            to = re.search(r"(?m)^\s*HostName (\S+)", conf.read_text())[1]
            assert "ExecStart=/usr/bin/ssh -F /etc/tp-direct/%i.conf -f -N -y tp-jump\n" in unit
            assert to in re.search("(?m)^IPAddressAllow=(.*)$", unit)[1].split(), f"the service may not connect to {to}"
            self.wanted[kind] = time.monotonic()
            if (kind, to) in self.refused:
                log.write_text("tp-direct@tp-jump: Permission denied (publickey).\n")
                return 1
            with log.open("w") as f:
                p = sp.Popen(["/usr/bin/ssh", "-F", conf, "-N", "-b", self.egress, "tp-jump"], stdin=sp.DEVNULL, stdout=f, stderr=f,
                             start_new_session=True)
            lab.procs.append(p)
            while p.poll() is None and time.monotonic() < self.wanted[kind] + 6:
                if self.listening(DIRECT[kind]):
                    self.links[kind], self.up[kind] = p, time.monotonic()
                    return 0
                time.sleep(.1)
            lab.stop(p)
            return 1

    def change(self, action):
        """tp-direct-change.service: the kit's own program. All its waits are ten times shorter than on a real server."""
        on, d = bool(self.changing and self.changing.poll() is None), self.machines["gpu"]
        if action == "is-active":
            return 0 if on else 3
        if on and action in ("stop", "restart"):
            lab.stop(self.changing)
            on = False
        if not on and action in ("start", "restart") and any((d / "etc/tp-direct" / x).exists() for x in ("request", "change.json")):
            with (self.w / "change.log").open("a") as f:
                self.changing = sp.Popen(["/usr/bin/python3", "-I", d / "srv/tp-vm/tp-direct-change.py"], stdin=sp.DEVNULL, stdout=f, stderr=f,
                                         start_new_session=True, env={**os.environ, "TP_SETUP_TEST": str(d), "TP_DIRECT_SCALE": "0.1"})
            lab.procs.append(self.changing)
        return 0

    def service(self, name, *args):
        """(exit code, output) of one command of tp-direct-change.py, or of the tool."""
        if args == ("is-active", "tp-vm-guard.timer"):
            return (0, "active\n") if self.timer else (3, "inactive\n")
        units = [x.split(".")[0].split("@") for x in args if x.startswith("tp-direct")]
        if name == "journalctl":
            log = self.w / f"{'try' if units[0][0].endswith('try') else 'link'}-{units[0][1]}.log"
            return 0, log.read_text() if log.exists() else ""
        rc, out = 0, []
        for what, kind in units:
            if what == "tp-direct-try":             # one login with the new settings, without any ports
                conf, log = self.machines["gpu"] / f"etc/tp-direct/next/{kind}.try", self.w / f"try-{kind}.log"
                if args[0] == "start" and ("try", re.search(r"(?m)^\s*HostName (\S+)", conf.read_text())[1]) in self.refused:
                    log.write_text("tp-direct@tp-jump: Permission denied (publickey).\n")
                    rc = 255
                elif args[0] == "start":
                    log.unlink(missing_ok=True)
                    rc = sp.run(["/usr/bin/ssh", "-F", conf, "-f", "-N", "-b", self.egress, "-E", log, "tp-jump"], stdin=sp.DEVNULL,
                                stdout=sp.DEVNULL, stderr=sp.DEVNULL).returncode
                else:
                    sp.run(["pkill", "-f", f"^/usr/bin/ssh -F {conf} "])
            elif args[0] in ("restart", "stop"):
                self.link(args[0], kind)
            elif args[0] == "is-enabled":
                out.append("disabled" if kind in self.no_boot else "enabled")
            elif args[0] == "show":
                on = self.link("is-active", kind) == 0
                if not on and time.monotonic() > self.wanted.get(kind, float("inf")) + 1:
                    on = self.link("restart", kind) == 0                # Restart=always
                out.append(f"Id=tp-direct@{kind}.service\nActiveState={'active' if on else 'activating' if kind in self.wanted else 'inactive'}\n"
                           f"ActiveEnterTimestampMonotonic={int(self.up.get(kind, 0) * 1e6)}\nInvocationID={self.links[kind].pid if on else ''}\n")
        return rc, "\n".join(out)

    def services(self):
        while True:
            try:
                conn = self.systemd.accept()[0]
            except OSError:
                return
            with conn, contextlib.suppress(OSError):
                q = json.loads(conn.makefile().readline())
                try:
                    with self.lock:
                        rc, out = self.service(*q)
                except Exception as e:
                    self.broken = f"{q}: {type(e).__name__}: {e}"
                    print(self.broken, flush=True)
                    rc, out = 1, ""
                conn.sendall(json.dumps({"rc": rc, "out": out}).encode() + b"\n")

    def gpu_host(self, m, cmd, kw, real):
        if cmd[0] == "systemctl" and any(x.startswith("tp-direct-change") for x in cmd):
            return joint.result(cmd, rc=self.change(cmd[1]))
        if cmd[:2] == ["systemctl", "list-units"] and "tp-vm-proxy@*" in cmd:
            return joint.result(cmd, "".join(f"tp-vm-proxy@{x}.socket loaded active listening\n" for x in range(2222, 2300)))
        r = super().gpu_host(m, cmd, kw, real)
        return joint.result(cmd, GOOD) if cmd[0] == "sh" and cmd[-1] == "status" else r

    def gpu_station(self):
        super().gpu_station()
        lab.stop(self.stations["gpu"])
        d = self.machines["gpu"]
        with (d / "admin_keys").open("a") as f:
            f.write((self.mac / "key.pub").read_text())
        with (d / "sshd_config").open("a") as f:
            f.write(f"ListenAddress {H}\nForceCommand {d}/enter\n")
        self.admin_port["gpu"] = int(re.search(r"(?m)^Port (\d+)", (d / "sshd_config").read_text())[1])
        self.station("gpu")

    def admin_station(self, role, addr):
        """The sshd an administrator logs in to. (The jump has two more, see handoff.py.)"""
        d = self.machines[role]
        port = self.admin_port[role] = lab.free(addr)
        if not (d / "hostkey").exists():
            lab.key(d / "hostkey")
        (d / "admin_keys").write_text((self.mac / "key.pub").read_text())
        (d / "sshd_admin").write_text(
            f"ListenAddress {addr}\nPort {port}\nHostKey {d}/hostkey\nPidFile none\nUsePAM no\nUseDNS no\nPasswordAuthentication no\n"
            f"KbdInteractiveAuthentication no\nAuthorizedKeysFile {d}/admin_keys\nPrintMotd no\nPrintLastLog no\nForceCommand {d}/enter\n"
            "AcceptEnv LANG LC_*\n")                               # as on every Ubuntu
        self.stations["admin-" + role] = lab.launch("admin-" + role, ["/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd_admin"])

    def machine(self, role, source=""):
        """What a login finds on this machine: its own environment, sudo and system files."""
        d = self.machines[role]
        home = self.w / ("admin-" + role)
        home.mkdir()
        env = {k: v for k, v in self.answer(role, ["systemctl", "is-active", "x"], {})["env"].items() if k.startswith("TP_")}
        env.update(HOME=str(home), SIM_ROLE=role, SIM_PLACE=str(self.w), SIM_SOURCE=source, SIM_VM=V, LANG="C.UTF-8",
                   PATH=f"{d}/admin-bin:{d}/bin:{os.environ['PATH']}")
        (d / "enter").write_text("#!/bin/sh\n" + "".join(f"export {k}='{v}'\n" for k, v in env.items())
                                 + 'exec /bin/sh -c "$SSH_ORIGINAL_COMMAND"\n')
        (d / "admin-bin").mkdir()
        tools = {"python3": f'#!/bin/sh\nexec /usr/bin/python3 -B {HERE}/station.py "$@"\n', "sudo": SUDO}
        tools["docker"] = tools["python3"].replace("station.py", "station.py docker")
        for name in ("wg", "virsh") + (("ip",) if role == "gpu" else ()):       # fail-…: what it does instead
            tools[name] = f"#!/bin/sh\n[ ! -e {d}/fail-{name} ] || . {d}/fail-{name}\ncat {d}/kept-{name} 2>/dev/null\n"
        if role == "jump":                          # both ends of a connection are on this computer: show the server's only, and no other program's
            tools["ss"] = f"#!/bin/sh\n[ ! -e {d}/fail-ss ] || . {d}/fail-ss\n"
            tools["ss"] += f'/usr/bin/ss "$@" | grep -v -e " {J}:[0-9]* *$" -e " {J2}:[0-9]* *$" -e " {OUT}:[0-9]* *{OUT}:[0-9]* *$"\n'
        for name, text in tools.items():
            (d / "admin-bin" / name).write_text(text)
            (d / "admin-bin" / name).chmod(0o755)
        (d / "enter").chmod(0o755)
        (d / "etc").mkdir(exist_ok=True)
        (d / "etc/machine-id").write_text(os.urandom(16).hex() + "\n")
        (d / "proc/sys/kernel/random").mkdir(parents=True)
        (d / "proc/sys/kernel/random/boot_id").write_text(os.urandom(16).hex() + "\n")
        version = "22.04" if role == "gpu" else "24.04"
        (d / "etc/os-release").write_text(f'ID=ubuntu\nVERSION_ID="{version}"\nPRETTY_NAME="Ubuntu {version} LTS"\n')
        if role in PASSWORDS:
            (self.w / (role + ".password")).write_text(PASSWORDS[role])

    def prepare(self):
        """A GPU server in use, with two colleagues; a new jump and a new Claude server; the Mac knows the host keys."""
        self.existing_site()
        self.direct_station()
        self.station("jump")
        for role, source in (("jump", ""), ("claude", OUT), ("gpu", G), ("vm", "")):
            self.machine(role, source)
        for role, addr in (("jump", J), ("claude", C), ("vm", V)):
            self.admin_station(role, addr)
        gpu, vm = self.machines["gpu"], self.machines["vm"]
        for name, text in {"wg": "wg0\tPEER=\t10.0.0.0/24\n", "ip": "default via 192.0.2.1 dev eth0\n10.0.0.0/24 dev wg0\n",
                           "virsh": "tp-gpu-vm\n\n"}.items():
            (gpu / f"kept-{name}").write_text(text)
        state = gpu / "var/lib/tp-gpu-setup/gpu.json"
        state.write_text(json.dumps({**json.loads(state.read_text()), "vm_hostkey": self.hostkey("vm")}))
        where = {"jump": J, "claude": C, "gpu": H, "vm": V}
        known, config = [], []
        for role, addr in where.items():
            port = self.admin_port[role]
            known.append(f"[{addr}]:{port} {self.hostkey(role)}")
            config += [f"Host {role}-admin", f"  HostName {addr}", f"  Port {port}", f"  User {user}"]
            config += ["  ProxyJump jump-admin"] * (role == "claude")           # it keeps a record of where every login comes from
        config += ["Host *", "  SendEnv LANG LC_*", f"  BindAddress {M}", f"  IdentityFile {self.mac}/key", "  IdentitiesOnly yes", "  IdentityAgent none",
                   f"  UserKnownHostsFile {self.mac}/known_hosts", "  GlobalKnownHostsFile none"]
        (self.mac / "ssh_config").write_text("\n".join(config) + "\n")
        (self.mac / "known_hosts").write_text("\n".join(known) + "\n")
        self.settings = {"jump": "jump-admin", "claude": "claude-admin", "gpu": "gpu-admin", "vm": "vm-admin", "gpu_from": G,
                         "claude_from": OUT, "gpu_to": J, "gpu_port": str(self.ports["direct"]), "claude_to": J,
                         "claude_port": str(self.ports["jump"])}

    def hostkey(self, role):
        return " ".join((self.machines[role] / "hostkey.pub").read_text().split()[:2])

    def state(self, role):
        try:
            return json.loads((self.machines[role] / f"var/lib/tp-gpu-setup/{role}.json").read_text())
        except FileNotFoundError:
            return {}

    # ---- the Mac ----
    @property
    def conf(self):
        return self.mac / ".tp-admin"

    @property
    def sure(self):
        """The ways of the SSH settings as they are now, as the tool shows them. Every address here is this machine's own: the tool cannot see
        whether another machine is behind it, and asks the administrator once."""
        def at(alias):
            part = "".join(re.findall(rf"(?ms)^Host {alias}\n(.*?)(?=^Host |\Z)", (self.mac / "ssh_config").read_text()))
            host, port, jump = ((re.search(rf"(?m)^  {k} (\S+)$", part) or ["", ""])[1] for k in ("HostName", "Port", "ProxyJump"))
            return f"{host}:{port}", jump == "jump-admin"
        (jump, _), (gpu, behind) = at("jump-admin"), at("gpu-admin")
        if not behind:
            return [f"jump-admin：这台 Mac 上的 {jump}", f"gpu-admin：这台 Mac 上的 {gpu}"]
        direct = gpu == "127.0.0.1:26022"           # on the jump this port is the direct connection: that is clear
        return [f"jump-admin：这台 Mac 上的 {jump}", f"gpu-admin：这台 Mac 上的 {jump}", *([] if direct else [f"gpu-admin：jump-admin 上的 {gpu}"])]

    def set(self, **changes):
        """Settings that are in use, as if the installation had begun with them."""
        self.conf.mkdir(mode=0o700, exist_ok=True)
        (self.conf / "settings.json").write_text(json.dumps({**self.settings, "sure": self.sure, **changes}))
        (self.conf / "settings-new.json").unlink(missing_ok=True)

    def cut(self, role):
        """The administrator's connections to this machine break. What runs there goes on."""
        for pid in connections(self.stations["gpu" if role == "gpu" else "admin-" + role].pid):
            os.kill(pid, signal.SIGKILL)

    def freeze(self, role):
        """What the server sees of a Mac that went to sleep: the connections stay open, nothing comes any more."""
        for pid in connections(self.stations["gpu" if role == "gpu" else "admin-" + role].pid):
            os.kill(pid, signal.SIGSTOP)

    def trust(self, role, addr):
        """The administrator has compared the machine's new host key, and put it on the Mac's record (section 9 of the guide)."""
        known, name = self.mac / "known_hosts", f"[{addr}]:{self.admin_port[role]} "
        known.write_text("".join(x for x in known.read_text().splitlines(True) if not x.startswith(name)) + name + self.hostkey(role) + "\n")

    def listen(self, *addrs):
        """The jump is at these addresses from now on. Connections that are open stay."""
        for name, file in (("jump", "sshd_config"), ("direct", "sshd_direct"), ("admin-jump", "sshd_admin")):
            f = self.machines["jump"] / file
            f.write_text("".join(f"ListenAddress {a}\n" for a in addrs) + re.sub(r"(?m)^ListenAddress .*\n", "", f.read_text()))
            os.kill(self.stations[name].pid, signal.SIGHUP)
        time.sleep(1)

    def rekey(self, addr=J, role="jump"):
        """The jump, or another machine, gets another SSH host key, and its sshd reads it. Connections that are open stay."""
        d = self.machines[role]
        for name in ("hostkey", "hostkey.pub"):
            (d / name).unlink()
        lab.key(d / "hostkey")
        for name in ("jump", "direct", "admin-jump") if role == "jump" else (role,):
            os.kill(self.stations[name].pid, signal.SIGHUP)
        time.sleep(1)
        if role == "jump":
            self.trust("jump", addr)

    def new_claude(self, addr, out):
        """Another machine is the Claude server now, at this address, and seen from the other one. Nothing of the kit is on it."""
        d, home, old = self.machines["claude"], self.w / "admin-claude", self.admin_port["claude"]
        lab.stop(self.stations["admin-claude"])
        for p in ("var", "opt", "run", "hostkey", "hostkey.pub"):
            shutil.rmtree(d / p, ignore_errors=True) if (d / p).is_dir() else (d / p).unlink(missing_ok=True)
        (d / "var/log").mkdir(parents=True)
        (d / "etc/machine-id").write_text(os.urandom(16).hex() + "\n")
        (d / "enter").write_text(re.sub("(?m)^export SIM_SOURCE=.*$", f"export SIM_SOURCE='{out}'", (d / "enter").read_text()))
        shutil.rmtree(home)
        home.mkdir()
        self.admin_station("claude", addr)
        config = self.mac / "ssh_config"
        text = config.read_text()
        assert text.count(f"  HostName {C}\n  Port {old}\n") == 1
        config.write_text(text.replace(f"  HostName {C}\n  Port {old}\n", f"  HostName {addr}\n  Port {self.admin_port['claude']}\n"))
        self.trust("claude", addr)

    def reinstall(self):
        """Another machine is the jump now, or it was installed again: nothing of the kit is on it, and its host key is new."""
        d, home = self.machines["jump"], self.w / "admin-jump"
        for name in ("jump", "direct", "admin-jump"):
            for pid in connections(self.stations[name].pid):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            lab.stop(self.stations[name])
        for port in list(self.entries):
            lab.stop(self.entries.pop(port))
        self.enabled = {x for x in self.enabled if not x.startswith("tp-entry@")}
        release = (d / "etc/os-release").read_text()
        for p in list(d.iterdir()):
            if p.name not in ("sshd_config", "sshd_direct", "sshd_admin", "admin_keys", "enter", "admin-bin", "bin"):
                shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
        for folder in ("etc", "var/log"):
            (d / folder).mkdir(parents=True)
        (d / "etc/os-release").write_text(release)
        (d / "etc/machine-id").write_text(os.urandom(16).hex() + "\n")
        shutil.rmtree(home)
        home.mkdir()
        lab.key(d / "hostkey")
        self.station("jump")
        self.stations["direct"] = self.direct_sshd = lab.launch("server-direct", ["/usr/sbin/sshd", "-D", "-e", "-f", self.direct_conf])
        self.stations["admin-jump"] = lab.launch("admin-jump", ["/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd_admin"])
        self.trust("jump", J)

    def down(self, kind):
        """A direct connection (users or admin) is gone and does not come back by itself."""
        self.link("stop", kind)

    def serve(self):
        """One request of a simulated machine."""
        conn = self.listener.accept()[0]
        with conn:
            q = json.loads(conn.makefile().readline())
            r = {}
            if self.hook:
                self.hook(q)
            if q["kind"] == "run":
                self.ran.append((q["role"], q["cmd"]))
                try:
                    a = self.answer(q["role"], q["cmd"], q["kw"])["answer"]
                except BaseException as e:
                    self.broken = f"{q['role']} {q['cmd']}: {type(e).__name__}: {e}"
                    raise
                r = ({"real": True, "kw": {k: v for k, v in a[1].items() if v != q["kw"].get(k)}} if isinstance(a, tuple) else
                     {"real": False, "rc": a.returncode, "out": a.stdout or "", "err": a.stderr or ""})
            elif q["kind"] == "question":
                self.asked.append((q["role"], q["chain"], q["title"]))
            elif q["kind"] == "docker":
                r = dict(zip(("rc", "out", "err"), self.docker(*q["cmd"]) if q["role"] == "vm" else (127, "", "docker: not here\n")))
            elif q["kind"] == "inspect":
                name = Path(q["cmd"][0]).name
                self.started.append(name)
                rc, said = self.says[name].pop(0) if self.says.get(name) else (0, "")
                r = {"rc": rc, "out": "", "err": said}
            else:
                self.programs.append((q["role"], q["login"]))
            conn.sendall(json.dumps(r).encode() + b"\n")

    def admin(self, *args, answers=(), always=(), rc=0, env=None, passwords=None):
        """Run tp-admin.py on the Mac and return what it showed. rc None: any exit code, it is in self.code."""
        def started(t):
            self.pid, self.fd, self.now = t.pid, t.fd, t
        calm = not (self.failing or self.says or self.docker_fails)
        try:
            t = Terminal(self.tool / "tp-admin.py", args, self.mac, self.mac / "ssh_config", passwords or PASSWORDS, answers, always,
                         {self.listener: self.serve}, env, started=started)
        finally:
            Site.shown = joint.safe(self.now.text)
        self.code = t.code
        if rc not in (t.code, None) or t.left:
            raise AssertionError(f"tp-admin.py {args[0]} returned {t.code} instead of {rc}, not asked for: {t.left}")
        long = [len(c) - 6 for _, c, *_ in self.commands() if c.startswith("short ") and len(c.encode()) - 6 > 2048]
        if long:
            raise AssertionError(f"tp-admin.py {args[0]}: SSH commands of {long} bytes")
        if t.code == 0 and calm and re.search("没有执行成|上有程序没有成功", t.text):
            raise AssertionError(f"tp-admin.py {args[0]}: all is well, but something is said to have failed")
        return t.text

    def commands(self):
        """Every SSH command the machines were told to run: [machine, "short " and the command, first line of the program, its length].
        Versions of the tool that put the whole program into the command: without "short "."""
        p = self.w / "commands"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def settle(self, seconds=20):
        """Let a role script that lost its connection go on until it ends by itself."""
        end = time.time() + seconds
        while time.time() < end:
            if select.select([self.listener], [], [], .1)[0]:
                self.serve()
            elif not self.running():
                return
        raise AssertionError("a role script is still running")

    def running(self):
        r = sp.run(["pgrep", "-f", f"{self.w}/admin-.*-side.py"], capture_output=True, text=True)
        return r.stdout.split()

    def masters(self):
        """The tool's own SSH connections that are open."""
        r = sp.run(["pgrep", "-f", f"^/usr/bin/ssh .*ControlPath={self.conf}/c"], capture_output=True, text=True)
        return [int(x) for x in r.stdout.split()]

    def close(self):
        self.change("stop")
        with contextlib.suppress(OSError):
            self.systemd.shutdown(socket.SHUT_RDWR)
        self.systemd.close()
        for pid in (*self.masters(), *self.tasks):
            with contextlib.suppress(ProcessLookupError):       # it has just ended by itself
                os.kill(pid, signal.SIGKILL)
        for p in reversed(lab.procs):
            for pid in connections(p.pid) if p.poll() is None else ():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError):
                lab.stop(p)
        self.listener.close()


def connections(pid):
    """The processes an sshd has for its connections; not the commands they run."""
    out = []
    for child in sp.run(["pgrep", "-P", str(pid), "-x", "sshd"], capture_output=True, text=True).stdout.split():
        out += [int(child), *connections(int(child))]
    return out


START = (r"开始？\[y/N\]：", "y")
CHANGES = (put(r"執行？ \[Y/n\]："), "y")       # the change list of the GPU host's pack
