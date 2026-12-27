#!/usr/bin/env python3
"""tp-admin.py on five real Ubuntu machines (QEMU): jump host, Claude server, GPU server and, behind it, the VM; and another jump
host, which takes the place of the first one.

    python3 vm_admin.py <folder of the Mac package> --noble IMG --jammy IMG --old tp-gpu.zip [--swap] [--qemu DIR]
                        [--work DIR] [--port 22700] [scenario ...]

--noble, --jammy  official Ubuntu 24.04 and 22.04 amd64 cloud images (check their signature and SHA-256 first); only read
--old             the GPU pack the GPU server and the VM were installed with long ago (R2.2.7, from the history of the repository)
--swap            jump on 22.04 and Claude server on 24.04 (otherwise the other way round); the GPU server is 22.04, the VM 24.04
--qemu            folder with the unpacked packages qemu-system-x86, qemu-utils, genisoimage, when QEMU is not installed
--work            keep the machines in this folder and go on with them the next time

Real: kernel, systemd, sudo with a password, OpenSSH, apt, nftables and WireGuard of the images; the tool on a terminal; the
released packs; the direct connection; tp as a colleague uses it; reboots; a network that goes away.
Stand-ins: virsh on the GPU server and docker in the VM (see vm_docker.py); the Switch is a network namespace on the GPU server,
at the other end of a real WireGuard tunnel. No GPU, no libvirt, no macOS.
The machines need the network once, for apt. Nothing else on this computer is changed. They take 11 GB of memory, and
without KVM about an hour."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
from terminal import Terminal, put                                                  # noqa: E402
import importlib.util                                                               # noqa: E402

HERE = Path(__file__).resolve().parent
KIT = HERE.parent / "tp-gpu-kit"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


base = load("removal_vm", KIT / "tests/removal_vm.py")
verify, tool, QEMU = base.verify, base.tool, base.QEMU
CLAUDE, GPU, JUMP, NEW = "100.64.1.7", "100.64.2.7", "100.64.3.20", "100.64.4.20"
HOST, VM, VPN, SWITCH = "172.31.251.1", "172.31.251.2", "100.64.9.4", "100.64.9.1"
PASSWORDS = {"jump": "p\"a s's$ 密碼1", "new": "new-Jump%4", "claude": "Claude-Secret-2 \\", "gpu": "gpu#Secret`3"}
START = (r"开始？\[y/N\]：", "y")
SURE = (r"都查过了，不经过 Claude 服务器（新的、旧的都算）？\[y/N\]：", "y")      # all machines have the same address here: the tool asks
REPLACE = (put(r"換成這把新的.*\[y/N\]："), "y")
KITS = {k: f"cd /home/{d}/tp-gpu-kit && python3 -I {x}" for k, d, x in (("jump", "ops/tp-r2.3.6", "claude-side.py jump"), ("vm", "tpadmin", "gpu-side.py vm"))}
CHANGES = (put(r"執行？ \[Y/n\]："), "y")
TOOL = None


class Machine(base.VM):
    """links: [(interface, own address, address it can reach there, QEMU's socket)]. Besides, each has one for the administrator."""

    def __init__(self, work, name, image, port, links):
        self.name, self.d, self.image, self.port, self.links, self.key = name, work / name, image, port, links, work / "control"

    def mac(self, i):
        return f"52:54:00:{'jcgvn'.index(self.name[0]):02x}:00:{i:02x}"

    def create(self, mac_key):
        self.d.mkdir()
        sp.run([tool("qemu-img"), "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", self.image, self.d / "disk.qcow2", "12G"],
               check=True, env=QEMU["env"])
        nets = {"ctl": {"match": {"macaddress": self.mac(0)}, "dhcp4": True}}
        for i, (name, own, other, _) in enumerate(self.links, 1):
            nets[name] = {"match": {"macaddress": self.mac(i)}, "set-name": name, "addresses": [own + "/32"],
                          "routes": [{"to": other + "/32", "scope": "link"}]}
        control = Path(f"{self.key}.pub").read_text().strip()
        users = [{"name": "admin1", "shell": "/bin/bash", "sudo": "ALL=(ALL) NOPASSWD:ALL", "ssh_authorized_keys": [control]}]
        if self.name == "vm":           # as in host/cloud-init/user-data.yaml
            users.append({"name": "tpadmin", "groups": ["sudo"], "shell": "/bin/bash", "sudo": "ALL=(ALL) NOPASSWD:ALL",
                          "ssh_authorized_keys": [mac_key]})
        else:
            word = sp.run(["openssl", "passwd", "-6", "-stdin"], input=PASSWORDS[self.name] + "\n", capture_output=True, text=True, check=True)
            users.append({"name": "ops", "groups": ["sudo"], "shell": "/bin/bash", "lock_passwd": False, "passwd": word.stdout.strip(),
                          "ssh_authorized_keys": [mac_key]})
        quiet = "snapd.service snapd.socket snapd.seeded.service unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer " \
                "motd-news.timer fwupd-refresh.timer man-db.timer multipathd.service multipathd.socket ModemManager.service"
        for name, text in {"meta-data": f"instance-id: {self.name}\nlocal-hostname: {self.name}\n",
                           "network-config": json.dumps({"version": 2, "ethernets": nets}),
                           "user-data": "#cloud-config\n" + json.dumps({"users": users, "ssh_pwauth": False, "package_update": False,
                                                                        "bootcmd": [f"systemctl mask --now {quiet} || true"]})}.items():
            (self.d / name).write_text(text)
        sp.run([tool("genisoimage", "mkisofs"), "-quiet", "-output", self.d / "seed.iso", "-volid", "cidata", "-joliet", "-rock",
                *(self.d / x for x in ("user-data", "meta-data", "network-config"))], check=True, env=QEMU["env"])

    def start(self):
        firmware = [x for d in ("qemu", "seabios", "../lib/ipxe/qemu") if QEMU["root"] for x in ("-L", QEMU["root"] / "usr/share" / d)]
        cmd = ["nice", "-n", 5, tool("qemu-system-x86_64"), *firmware, "-machine", "q35", "-accel", "kvm", "-accel", "tcg,thread=multi",
               "-cpu", "max", "-smp", 2, "-m", 1024, "-display", "none", "-no-user-config", "-serial", f"file:{self.d}/console.log",
               "-monitor", f"unix:{self.d}/monitor,server,nowait", "-drive", f"file={self.d}/disk.qcow2,if=virtio,cache=unsafe",
               "-drive", f"file={self.d}/seed.iso,if=virtio,format=raw,readonly=on", "-device", "virtio-rng-pci", "-pidfile", self.d / "pid",
               "-netdev", f"user,id=ctl,hostfwd=tcp:127.0.0.1:{self.port}-:22",
               "-device", f"virtio-net-pci,id=ctl0,netdev=ctl,mac={self.mac(0)},romfile="]
        for i, (name, _, _, link) in enumerate(self.links, 1):
            cmd += ["-netdev", f"socket,id={name},{link}", "-device", f"virtio-net-pci,netdev={name},mac={self.mac(i)},romfile="]
        with (self.d / "qemu.log").open("a") as f:
            sp.Popen([str(x) for x in cmd], env=QEMU["env"], stdin=sp.DEVNULL, stdout=f, stderr=f, start_new_session=True)

    def alive(self):
        try:
            os.kill(int((self.d / "pid").read_text()), 0)
            return True
        except (OSError, ValueError):
            return False


# The GPU server as it was set up through the Switch long ago
OLD_GPU = r'''set -eu
export DEBIAN_FRONTEND=noninteractive
command -v wg >/dev/null || { apt-get -q update; apt-get -qy install wireguard-tools nftables; } >/dev/null 2>&1
command -v nft >/dev/null
systemctl stop switch 2>/dev/null || true
umask 077; wg genkey > /etc/wireguard/key; wg genkey > /etc/wireguard/switch; umask 022
printf '[Interface]\nPrivateKey = %s\nListenPort = 51820\nAddress = @VPN@/24\n[Peer]\nPublicKey = %s\nAllowedIPs = @SWITCH@/32\n' \
  "$(cat /etc/wireguard/key)" "$(wg pubkey < /etc/wireguard/switch)" > /etc/wireguard/wg0.conf
chmod 600 /etc/wireguard/wg0.conf; systemctl enable -q wg-quick@wg0; systemctl restart wg-quick@wg0
# the Switch, at the other end of the tunnel: a network namespace of its own on this machine
cat > /etc/systemd/system/switch.service <<'X'
[Unit]
Requires=wg-quick@wg0.service
After=wg-quick@wg0.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -ec 'ip netns add switch; ip link add wg1 type wireguard; \
 wg set wg1 private-key /etc/wireguard/switch peer "$$(wg show wg0 public-key)" allowed-ips @VPN@/32 endpoint 127.0.0.1:51820 persistent-keepalive 5; \
 ip link set wg1 netns switch; ip -n switch link set lo up; ip -n switch addr add @SWITCH@/24 dev wg1; ip -n switch link set wg1 up'
ExecStop=/bin/sh -c 'ip -n switch link del wg1; ip netns del switch'
[Install]
WantedBy=multi-user.target
X
systemctl daemon-reload; systemctl enable -q switch; systemctl start switch
printf '#!/bin/sh\ncase "$*" in *domstate*) echo "shut off";; *--name*) echo tp-gpu-vm;; *list*) echo " -    tp-gpu-vm    shut off";; esac\n' > /usr/bin/virsh
chmod 755 /usr/bin/virsh
rm -rf /opt/old; mkdir /opt/old; python3 -c 'import zipfile; zipfile.ZipFile("/opt/old.zip").extractall("/opt/old")'
cd /opt/old/tp-gpu-kit/host
mkdir -p /srv/tp-vm /etc/libvirt/hooks/qemu.d
install -m 644 vm-firewall.sh tp-vm-check.py /srv/tp-vm/
install -m 755 tp-gpu-vm /etc/libvirt/hooks/qemu.d/
for u in systemd/tp-vm-*; do sed 's/@TP_VPN_ADDR@/@VPN@/' "$u" > "/etc/systemd/system/${u#systemd/}"; done
printf 'SWITCH_IP=@SWITCH@\nPORTS=2222-2299\n' > /etc/default/tp-vm-firewall
sh /srv/tp-vm/vm-firewall.sh apply
systemctl daemon-reload
systemctl enable -q tp-vm-guard.timer $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299)
systemctl restart tp-vm-guard.timer $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299)
mkdir -p /var/lib/tp-gpu-setup; chmod 700 /var/lib/tp-gpu-setup
'''.replace("@VPN@", VPN).replace("@SWITCH@", SWITCH)

# The VM: only docker is a stand-in, the rest is done by the pack itself
OLD_VM = r'''set -eu
printf 'AllowUsers tpadmin admin1\nPasswordAuthentication no\nPermitRootLogin no\nAllowAgentForwarding no\n' > /etc/ssh/sshd_config.d/10-tp.conf
systemctl reload ssh
chmod 755 /usr/bin/docker
printf '[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n[Install]\nWantedBy=multi-user.target\n' > /etc/systemd/system/docker.service
systemctl daemon-reload; systemctl enable -q --now docker
systemctl stop 'container*' || true; rm -rf /srv/tp-gpu
mkdir -p /workspace /var/lib/tp-gpu /etc/tp-gpu/keys; touch /etc/tp-gpu/sshd_config
cd /home/tpadmin; rm -rf tp-gpu-kit; python3 -c 'import zipfile; zipfile.ZipFile("/opt/old.zip").extractall(".")'
chown -R tpadmin:tpadmin tp-gpu-kit; chmod -R go-w tp-gpu-kit
mkdir -p /var/lib/tp-gpu-setup; chmod 700 /var/lib/tp-gpu-setup
echo '{"profile":"TPGPU1","vpn_server":"@VPN@","done":["check","driver","docker","versions","image"]}' > /var/lib/tp-gpu-setup/vm.json
'''.replace("@VPN@", VPN)


def kill(*pids):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


class Lab:
    """A GPU server in use with two colleagues, a new jump host, a new Claude server; the Mac is this computer."""

    def __init__(self, work, port, images, old):
        self.work, self.old, self.mac, self.kit = work, old, work / "mac", load("kit", KIT / "claude-side.py")
        a, b, c, d, e = (f"127.0.0.1:{port + n}" for n in range(10, 15))
        self.jump = Machine(work, "jump", images["jump"], port, [("gpu", JUMP, GPU, f"listen={a}"), ("claude", JUMP, CLAUDE, f"listen={b}")])
        self.new = Machine(work, "new", images["jump"], port + 4, [("gpu", NEW, GPU, f"listen={d}"), ("claude", NEW, CLAUDE, f"listen={e}")])
        self.gpu = Machine(work, "gpu", images["gpu"], port + 2, [("wan", GPU, JUMP, f"connect={a}"), ("tpvm0", HOST, VM, f"listen={c}"),
                                                                  ("wan2", GPU, NEW, f"connect={d}")])
        self.claude = Machine(work, "claude", images["claude"], port + 1, [("wan", CLAUDE, JUMP, f"connect={b}"),
                                                                           ("wan2", CLAUDE, NEW, f"connect={e}")])
        self.vm = Machine(work, "vm", images["vm"], port + 3, [("wan", VM, HOST, f"connect={c}")])
        self.all = (self.jump, self.new, self.gpu, self.claude, self.vm)

    # ---- the machines ----
    def create(self):
        for name in ("control", "mac-key"):
            sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(self.work / name)], check=True)
        for v in self.all:
            v.create((self.work / "mac-key.pub").read_text().strip())
        self.boot()

    def boot(self):
        """Start those that do not run. Each of them has to be there before the one that connects to it."""
        for v in self.all:
            if not v.alive():
                v.start()
                time.sleep(1.5)
        for v in self.all:
            v.up()

    def snapshot(self, what, name):
        """All of them together, with their memory."""
        for v in self.all:
            v.disconnect()
        for step in ("stop", f"{what}vm {name}", "cont"):
            for v in self.all:
                v.monitor(step)

    def begin(self, name):
        """All machines, and the Mac's folder, as they were at the end of the scenario that kept them."""
        kill(*self.masters())
        self.snapshot("load", name)
        shutil.rmtree(self.conf, ignore_errors=True)
        if (self.work / name).is_dir():
            shutil.copytree(self.work / name, self.conf)
        self.vm.put(HERE / "vm_docker.py", "/usr/bin/docker")       # the stand-in may have been changed since then
        self.aliases()
        self.trust()

    def keep(self, name):
        shutil.rmtree(self.work / name, ignore_errors=True)
        shutil.copytree(self.conf, self.work / name)
        self.snapshot("save", name)

    def masters(self):
        """The tool's own SSH connections that are open."""
        spare = hashlib.sha256(str(self.conf).encode()).hexdigest()[:8]             # they are in /tmp when the path of the folder is long
        return [int(x) for x in sp.run(["pgrep", "-f", f"^/usr/bin/ssh .*ControlPath=({self.conf}/c|/tmp/tp-admin-{spare}-)"],
                                       capture_output=True, text=True).stdout.split()]

    def role(self, machine, script, *answers):
        """A menu of the old GPU pack, the way an administrator used it on the machine itself."""
        return machine.run(f"{script} 2>&1", input="".join(a + "\n" for a in answers))

    def code(self, text, kind):
        found = set(re.findall(rf"(?m)^TPGPU1-{kind}-\S+$", text))
        assert len(found) == 1, f"{kind}: {text[-1500:]}"
        return found.pop()

    def hostkey(self, machine):
        return " ".join(machine.run("cat /etc/ssh/ssh_host_ed25519_key.pub").split()[:2])

    def build(self):
        for v in (self.gpu, self.vm):
            v.put(self.old, "/opt/old.zip")
        self.vm.put(HERE / "vm_docker.py", "/usr/bin/docker")
        self.gpu.run(OLD_GPU, timeout=600)
        self.vm.run(OLD_VM)
        state = {"profile": "TPGPU1", "switch_ip": SWITCH, "vpn_server": VPN, "vm_hostkey": self.hostkey(self.vm),
                 "done": ["check", "packages", "vfio", "vfio_ok", "network", "switch_ip", "guard", "reserve", "image", "vm", "handoff"]}
        self.gpu.run("cat > /var/lib/tp-gpu-setup/gpu.json", input=json.dumps(state))
        script = "cd /home/tpadmin/tp-gpu-kit && python3 -I gpu-side.py vm"
        self.role(self.vm, script, "y", "1", "")
        for name in ("one", "two"):
            keys = [self.key(f"{name}-{what}") for what in ("old", "tunnel")]
            self.role(self.vm, script, "1", self.kit.code_encode("APPLY", {"name": name, "key": keys[0], "tunnel": keys[1]}), "y", "")
            self.gpu.put(self.work / f"{name}-old", f"/root/{name}-old")
        self.gpu.run("chmod 600 /root/*-old")
        # an administrator who only lets certain accounts in on the jump, as the guide asks for it then
        for v in (self.jump, self.new):
            v.run("echo 'AllowUsers admin1 ops tp-relay tp-direct' > /etc/ssh/sshd_config.d/10-admins.conf; systemctl reload ssh")
        self.claude.run("DEBIAN_FRONTEND=noninteractive apt-get -qy purge rsync; for u in alice one; do id $u || useradd -m -s /bin/bash $u; done")
        assert self.claude.run("command -v rsync", rc=None) == "", "rsync is still there"
        self.mac.mkdir(exist_ok=True)
        self.aliases()
        self.trust()

    def aliases(self):
        """The administrator's ~/.ssh/config: the Claude server is logged in to over the jump (section 1.3 of the guide)."""
        config = []
        for v in (self.jump, self.claude, self.gpu):
            config += [f"Host {v.name}-admin", *(["  HostName 127.0.0.1", f"  Port {v.port}"] if v is not self.claude else
                                                 [f"  HostName {CLAUDE}", "  Port 22", "  ProxyJump jump-admin"]), "  User ops", f"  HostKeyAlias {v.name}"]
        config += ["Host *", f"  IdentityFile {self.work}/mac-key", "  IdentitiesOnly yes", "  IdentityAgent none",
                   f"  UserKnownHostsFile {self.mac}/known_hosts", "  GlobalKnownHostsFile none"]
        (self.mac / "ssh_config").write_text("\n".join(config) + "\n")

    def trust(self):
        """The administrator has compared the fingerprints, and accepts the host keys that the machines have now."""
        (self.mac / "known_hosts").write_text(f"{VM} {self.hostkey(self.vm)}\n" + "".join(
            f"{v.name} {self.hostkey(v)}\n" for v in (self.jump, self.new, self.claude, self.gpu)))

    def key(self, name):
        path = self.work / name
        if not path.exists():
            sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)], check=True)
        return " ".join(Path(f"{path}.pub").read_text().split()[:2])

    # ---- the Mac ----
    @property
    def conf(self):
        return self.mac / ".tp-admin"

    def set(self, **changes):
        shutil.rmtree(self.conf, ignore_errors=True)
        self.conf.mkdir(mode=0o700)
        (self.conf / "settings.json").write_text(json.dumps({
            "jump": "jump-admin", "claude": "claude-admin", "gpu": "gpu-admin", "gpu_from": GPU, "claude_from": CLAUDE, "gpu_to": JUMP,
            "gpu_port": "22", "claude_to": JUMP, "claude_port": "22", **changes}))

    def admin(self, *args, answers=(), always=(), rc=0, passwords=PASSWORDS):
        """Run tp-admin.py and return what it showed. Everything here is slow: give it time."""
        t, began = None, time.time()

        def started(x):
            nonlocal t
            t, self.pid = x, x.pid
        try:
            Terminal(Path(TOOL) / "tp-admin.py", args, self.mac, self.mac / "ssh_config", passwords, answers, [*always, SURE], timeout=1500,
                     silence=200, started=started)
        finally:
            text = re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", t.text)
            with (self.work / "screen.log").open("a") as f:
                f.write(f"\n$ tp-admin.py {' '.join(args)}   ({time.time() - began:.0f} s)\n{text}\n")
        self.code_, self.took = t.code, time.time() - began
        if rc not in (t.code, None) or t.left:
            raise AssertionError(f"tp-admin.py {args[0]} returned {t.code} instead of {rc}, not asked for: {t.left}\n{text[-3000:]}")
        return t.text

    def distribute(self, *roles, check=False):
        """distribute.py, the other tool in the package, with the same SSH settings."""
        r = sp.run([os.environ.get("TP_ADMIN_PYTHON") or sys.executable, "-B", str(Path(TOOL) / "distribute.py"), "-F", str(self.mac / "ssh_config"),
                    *(["--check-only"] if check else []), *(x for role in roles for x in ("--target", f"{role}={role}-admin"))],
                   input="y\n", capture_output=True, text=True, env={**os.environ, "HOME": str(self.mac), "LANG": "C.UTF-8"})
        return r.stdout + r.stderr

    # ---- a colleague who still comes through the Switch ----
    def switch(self, name, cmd, more=""):
        n = ("one", "two").index(name)
        return (f"ip netns exec switch ssh -n -p {2222 + n} -i /root/{name}-old -o BatchMode=yes -o ConnectTimeout=30 -o StrictHostKeyChecking=no "
                f"-o UserKnownHostsFile=/dev/null -o LogLevel=ERROR {more} dev@{VPN} {shlex.quote(cmd)}")

    def hold(self, name):
        """What a colleague has open on the old side when the key is replaced: the shared connection their SSH settings keep for hours, a session
        over it, one of its own; and in the container a file, and a program that goes on without any connection."""
        path = f"/root/shared-{name}"
        self.gpu.run(f"systemctl stop own-{name} over-{name} shared-{name} 2>/dev/null; systemctl reset-failed own-{name} over-{name} shared-{name} "
                     f"2>/dev/null; rm -f {path}", rc=None)
        shared = self.switch(name, "", f"-o ControlMaster=yes -o ControlPath={path} -N").removesuffix(" ''")
        self.gpu.run(f"systemd-run -q --unit=shared-{name} {shared}; for i in $(seq 60); do [ -S {path} ] && break; sleep 1; done; "
                     f"systemd-run -q --unit=over-{name} {self.switch(name, 'exec sleep 7200', self.OVER.format(path))}; "
                     f"systemd-run -q --unit=own-{name} {self.switch(name, 'exec sleep 7200')}")
        job = "echo $$ > job; while echo x >> beat && sleep 1; do :; done"
        self.gpu.run(self.switch(name, f"cd /workspace && head -c 300000 /dev/urandom > result.bin && rm -f beat && "
                                       f"(nohup setsid sh -c {shlex.quote(job)} > /dev/null 2>&1 < /dev/null &)", self.OVER.format(path)))
        time.sleep(3)

    OVER = "-o ControlMaster=no -o ControlPath={} -o ProxyCommand=false"        # only over the shared connection, never with a new one

    def open_ways(self, name, ask=True):
        """Which of them still are there; "command": a new command can be run over the shared connection. (When sshd's own process beside it
        is gone, a new command ends the connection, while the sessions that are open go on: so do not ask then.)"""
        on = self.gpu.run(f"systemctl is-active shared-{name} over-{name} own-{name}", rc=None).split()
        said = self.gpu.run(self.switch(name, "echo STILL-IN", self.OVER.format(f"/root/shared-{name}")) + " 2>&1", rc=None) if ask else ""
        return [x for x, y in zip(("shared", "over", "own"), on) if y == "active"] + ["command"] * ("STILL-IN" in said)

    ALL_WAYS = ["shared", "over", "own", "command"]

    def kept(self, name):
        """The container: its number, when it was started, its first process; and every file but the one the job writes."""
        n = ("one", "two").index(name) + 1
        return self.vm.run(f"docker inspect --format '{{{{.Name}}}} {{{{.Id}}}} {{{{.State.StartedAt}}}}' tp-gpu-user{n}; "
                           f"systemctl show -p MainPID --value container{n}; "
                           f"find /srv/tp-gpu/user{n}/workspace -type f ! -name beat -exec sha256sum {{}} + | sort")

    def job(self, name):
        """The program in the container still runs, and gets on."""
        d = f"/srv/tp-gpu/user{('one', 'two').index(name) + 1}/workspace"
        size = [int(x) for x in self.vm.run(f"wc -c < {d}/beat; sleep 4; kill -0 $(cat {d}/job) && wc -c < {d}/beat", rc=None).split()]
        return len(size) == 2 and size[1] > size[0] > 0

    def old_way(self, *names):
        """The container is reached: WireGuard, the firewall, the forwarded port of the GPU server and the SSH are real."""
        return all("OK-old-way" in self.gpu.run(self.switch(x, "echo OK-old-way") + " 2>&1", rc=None) for x in names)

    # ---- a colleague on the Claude server ----
    def person(self, name, cmd, input=None, rc=0):
        return self.claude.run(f"runuser -u {name} -- env -i HOME=/home/{name} USER={name} LOGNAME={name} SHELL=/bin/bash TERM=dumb "
                               f"PATH=/home/{name}/.local/bin:/usr/bin:/bin LANG=C.UTF-8 bash -c {shlex.quote(cmd)}", input=input, rc=rc)

    INSTALL = "python3 -I /opt/tp-gpu/install-tp.py 2>&1"

    def usercode(self, name):
        return self.code(self.person(name, self.INSTALL, f"{name}\n\n", rc=3), "USER")

    def use(self, name, out):
        self.person(name, self.INSTALL, self.code(out, "ACCESS") + "\n")

    def tp(self, name, *args, rc=0):
        return self.person(name, f"cd ~/lab && tp {shlex.join(args)} 2>&1", rc=rc)

    def stay(self, name):
        """A connection of the colleague's that stays open, apart from those of tp."""
        self.claude.run(f"systemctl reset-failed stay-{name} 2>/dev/null; systemd-run -q --unit=stay-{name} --uid={name} "
                        f"--setenv=HOME=/home/{name} /usr/bin/ssh -F /home/{name}/.ssh/tp-gpu.conf -o BatchMode=yes -o ControlPath=none "
                        "tp-gpu 'exec sleep 7200'")

    def stays(self, name):
        return self.claude.run(f"systemctl is-active stay-{name}", rc=None).strip() == "active"

    def restart(self, *machines):
        """Restart them at the same time, and wait until they are back."""
        before = [v.run("cat /proc/sys/kernel/random/boot_id").strip() for v in machines]
        for v in machines:
            v.run("systemd-run -q --on-active=1 systemctl reboot")
            v.disconnect()
        for v, boot in zip(machines, before):
            v.up(boot)

    def works(self, name, more=""):
        return "OK-from-container" in self.person(name, f"ssh -F ~/.ssh/tp-gpu.conf -o BatchMode=yes -o ConnectTimeout=60 {more} tp-gpu "
                                                        "'echo OK-from-container; id -un' 2>&1", rc=None)

    def logs_in(self, name):
        """With a connection of its own: the colleague's shared one, which stays open for hours, says nothing about the key."""
        return self.works(name, "-o ControlPath=none -o ControlMaster=no")


LAB = None


# What a login, sudo, the journal and Ubuntu's own daily jobs write by themselves
NOISE = re.compile(r"/(var/log|var/lib/(systemd|sudo|private|chrony|logrotate|NetworkManager|landscape)|var/tmp|var/cache|tmp|run|proc|sys|dev)/|"
                   r"/var/backups/(alternatives\.tar|apt\.extended_states|dpkg\.\w+)\.\d+(\.gz)?$|/var/lib/(update-notifier|ubuntu-release-upgrader)/|"
                   r"/etc/\.pwd\.lock|/etc/(motd|mtab)|/home/admin1/|/root/|/home/\w+/(\.cache/motd\.legal-displayed|\.sudo_as_admin_successful)$")


def mark(lab):
    for v in lab.all:
        v.run("sleep 1.1; touch /var/tmp/mark; sleep 1.1")


def touched(v):
    """Files that were written or changed since mark()."""
    found = v.run("find / -xdev -type f -cnewer /var/tmp/mark 2>/dev/null").splitlines()
    return sorted(x for x in found if not NOISE.match(x))


def nothing_leaked(lab):
    """No password in any file or in the journal of any machine; on the Claude server no code but the one it was set up with, and nothing about
    where the GPU server is."""
    left = {}
    for v in lab.all:
        for whose, word in PASSWORDS.items():
            found = v.run('read -r w; grep -rlF -- "$w" /var/log /etc /home /root /tmp /var/tmp /opt /srv /var/lib/tp-gpu-setup 2>/dev/null; '
                          'journalctl --no-pager -o cat | grep -F -c -- "$w"', input=word + "\n", rc=None).split()
            if found != ["0"]:
                left[v.name, whose] = found
    verify("no sudo password is left in a file or in the journal of any machine", not left, left)
    kinds = set(lab.claude.run("grep -rhoE 'TPGPU1-[A-Z]+-[A-Z2-7]{8}' /var/log /etc /opt /root /home/ops /tmp /var/lib/tp-gpu-setup; "
                               "journalctl --no-pager -o cat | grep -oE 'TPGPU1-[A-Z]+-[A-Z2-7]{8}'", rc=None).split())
    verify("the Claude server has no code but its own setup code", {x.split("-")[1] for x in kinds} <= {"SITE"}, kinds)
    where = " ".join(f"-e {re.escape(x)}" for x in (GPU, VPN, SWITCH))
    found = lab.claude.run(f"grep -rlwE {where} /var/log /etc /home /root /opt /srv /tmp /var/tmp /var/lib/tp-gpu-setup 2>/dev/null; "
                           f"journalctl --no-pager -o cat | grep -cwE {where}", rc=None).split()
    verify("the Claude server has none of the GPU server's addresses in a file or in its journal (sudo writes every command there)", found == ["0"], found)
    text = "".join(p.read_text(errors="replace") for p in lab.conf.rglob("*") if p.is_file())
    verify("the Mac has neither passwords nor codes in the tool's files", not any(x in text for x in PASSWORDS.values())
           and not re.search(r"TPGPU1-[A-Z]+-[A-Z2-7]{8}", text))


def linked(lab, jump=None, seconds=90):
    """Both direct connections are up, as the jump sees it."""
    end = time.time() + seconds
    while time.time() < end:
        if (jump or lab.jump).run("ss -Hltn | grep -cE '127.0.0.1:(26022|262[2-9][0-9])'", rc=None).strip() == "79":
            return True
        time.sleep(2)


def scenario_first(lab):
    """The whole installation: look first, then install; the GPU server and the VM get the new pack."""
    lab.begin("ready")
    typed = [("跳板机的 SSH 别名：", "jump-admin"), ("Claude 服务器的 SSH 别名：", "claude-admin"), ("GPU 服务器的 SSH 别名.*：", "gpu-admin"),
             ("GPU 服务器的出口 IP.*：", GPU), ("Claude 服务器的出口 IP.*：", f"{CLAUDE}/255.255.255.255"), ("给 GPU 服务器连的 IP.*：", JUMP),
             ("给 GPU 服务器连的 SSH 端口.*：", "22"), ("给 Claude 服务器连的地址.*：", ""), ("给 Claude 服务器连的 SSH 端口.*：", "")]
    for name in ("one", "two"):
        lab.gpu.run(f"systemctl reset-failed old-{name} 2>/dev/null; systemd-run -q --unit=old-{name} " + lab.switch(name, "exec sleep 7200"))
    verify("two colleagues use their containers through the Switch, WireGuard and the firewall", lab.old_way("one", "two"))
    allowed = [f"sshd -T -C user=ops,host=x,addr={x} | grep -i '^allowusers'" for x in (CLAUDE, "192.0.2.1")]
    before = lab.jump.run(allowed[1])
    lab.gpu.run("mv /usr/bin/wg /root/wg")
    out = lab.admin("setup", "--check-only", answers=typed, rc=1)
    lab.gpu.run("mv /root/wg /usr/bin/wg")
    verify("precheck: what cannot be read now could not be compared afterwards", re.search(
        r"✗ GPU 服务器：没有读到 WireGuard 现在是怎样.*\n    │ wg show all allowed-ips（没有这个命令）\n", out) and out.count("都查过了") == 1)
    mark(lab)
    out = lab.admin("setup", "--check-only")
    verify(f"precheck: passes, with the real source addresses ({lab.took:.0f} s)", "预检通过" in out and f"来源 {GPU}，和设置相符" in out
           and f"来源 {CLAUDE}，和设置相符" in out)
    changed = {v.name: x for v in lab.all if (x := touched(v))}
    verify("precheck: no file was changed on any machine", not changed, changed)
    verify("precheck: what was typed is not in use yet, and is not asked again", "都查过了" not in out and "GPU 服务器的出口 IP" in out
           and not (lab.conf / "settings.json").exists() and "还没有装过" in lab.admin("check", rc=1))
    out = lab.admin("setup", answers=[START], always=[CHANGES], rc=1)
    print(re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", out[out.index("4/11"):]))
    verify(f"setup: all steps in one go ({lab.took:.0f} s)", "两条连接都连上了" in out and "装好了，但是有要处理的地方" in out)
    verify("setup: the only warning is what this GPU server was lacking before", out.count("没有警告") == 3 and "還沒有保留給 tp-gpu-vm 的 CPU 和記憶體" in out
           and "$ virsh" not in out and "轉送埠" not in out)
    verify("setup: only the change list was put to the administrator", out.count("由你决定") == 1)
    verify("setup: rsync was installed on the Claude server with apt", "安裝" in out and "ii " in lab.claude.run("dpkg -l rsync | tail -1"))
    verify("setup: WireGuard, the routes, the VM and the containers are as before; no machine was started anew", re.search(
        r"✓ 和安装前记下的相同：.*WireGuard 1 项、路由 \d+ 项、VM 1 项、容器 2 项", out) and (lab.conf / "settings.json").exists())
    verify("setup: the connections of the two colleagues through the Switch were never cut", lab.old_way("one", "two")
           and lab.gpu.run("systemctl is-active old-one old-two").split() == ["active", "active"])
    allowed = [lab.jump.run(x) for x in allowed]
    verify("setup: from the Claude server's address the jump only accepts tp-relay, from others the same accounts as before",
           allowed == ["allowusers tp-relay\n", before] and before.count("\n") == 4, allowed)
    verify("setup: both direct connections are up on the jump", linked(lab))
    out = sp.run(["ssh", "-F", str(lab.conf / "ssh_config"), "-o", "BatchMode=yes", "tp-gpu-vm", "hostname"], capture_output=True, text=True)
    verify("setup: the SSH settings it wrote work by hand", out.stdout == "vm\n", out.stderr)
    out = lab.distribute("jump", "gpu", "claude", check=True), lab.distribute("jump", "gpu", "claude")
    verify("distribute.py, the other tool, finds its own version on all three", out[0].count("已有同版文件并已核验") == 3
           and out[1].count("已有相同版本，已校验并跳过") == 3, out)
    came = set(re.findall(r"Accepted publickey for ops from (\S+)", lab.claude.run("journalctl --no-pager -o cat -t sshd")))
    verify("the Claude server has seen the administrator come from the jump only", came == {JUMP}, came)
    nothing_leaked(lab)
    lab.keep("installed")


def scenario_people(lab):
    """A new colleague uses tp, another comes from the old server; both servers in between restart; one is removed."""
    lab.begin("installed")
    out = lab.admin("add", answers=[("  > ", lab.usercode("alice")), START])
    lab.use("alice", out)
    verify(f"add: a new colleague reaches the container ({lab.took:.0f} s)", "连得到这个容器，主机金钥相同" in out and lab.works("alice"))
    lab.person("alice", "mkdir -p ~/lab/data && cd ~/lab && touch .tp-project && echo 'print(6 * 7)' > main.py && echo 1,2,3 > data/rows.csv")
    lab.tp("alice", "sync")
    verify("tp sync and tp run", "42" in lab.tp("alice", "run", "python3 main.py").splitlines())
    lab.tp("alice", "push", "data/rows.csv")
    lab.tp("alice", "bg", "train", "sleep 5; mkdir -p outputs; cat data/rows.csv > outputs/result.csv; echo FINISHED")
    out = lab.tp("alice", "wait", "train", "3")
    lab.tp("alice", "pull", "outputs/result.csv")
    verify("tp push, tp bg, tp wait and tp pull", "FINISHED" in out and lab.person("alice", "cat ~/lab/outputs/result.csv") == "1,2,3\n")

    for name in ("one", "two"):
        lab.hold(name)
    verify("two colleagues work on the old side: a shared connection, a session over it, one of its own, a file and a background job",
           all(lab.open_ways(x) == lab.ALL_WAYS and lab.job(x) for x in ("one", "two")))
    lab.vm.run("kill -9 $(ps -o pid= --ppid $(systemctl show -p MainPID --value container1))")
    time.sleep(3)
    verify("   one of them has ended the processes that watch over his connections (they are his own): the connections stay open",
           lab.open_ways("one", ask=False) == ["shared", "over", "own"] and lab.job("one"))
    one, two, code = lab.kept("one"), lab.kept("two"), lab.usercode("one")
    out = lab.admin("add", answers=[("  > ", code), START, REPLACE])
    verify(f"add: one of them comes over: whatever was open on the old side has ended, also the shared connection ({lab.took:.0f} s)",
           lab.open_ways("one") == [] and not lab.old_way("one") and "换金钥以前登录的连接都断开了" in out)
    lab.use("one", out)
    verify("add: the same container, not started again; the same files; the background job goes on; the colleague works", lab.kept("one") == one
           and lab.job("one") and lab.works("one") and "已经有这位用户的容器，金钥不同" in out)
    verify("add: the other one was not interrupted", lab.open_ways("two") == lab.ALL_WAYS and lab.old_way("two") and lab.kept("two") == two and lab.job("two"))
    lab.stay("one")
    time.sleep(8)
    out = lab.admin("add", answers=[("  > ", code), START])
    verify("add: the same code again, while the colleague works on the new way: nothing is cut", lab.stays("one") and "都断开了" not in out
           and lab.kept("one") == one)
    lab.claude.run("systemctl stop stay-one")

    began = time.time()
    lab.restart(lab.jump, lab.gpu)
    verify(f"the jump and the GPU server restart: everything comes back by itself ({time.time() - began:.0f} s)",
           linked(lab) and lab.works("alice") and lab.works("one") and lab.old_way("two"))
    out = lab.admin("check", rc=1)
    verify("check: nothing but what this GPU server was lacking before", out.count("没有警告") == 3 and "還沒有保留給 tp-gpu-vm" in out
           and "没有确认" not in out and out.count("│") == 2 and "│ two\n" in out)
    shut = f"INPUT -s {GPU} -p tcp --dport 22 --syn -j DROP"        # as a cloud firewall does it: connections that are open go on
    lab.jump.run(f"iptables -I {shut}")
    lab.gpu.run("systemctl disable tp-direct@users 2>&1")
    out = lab.admin("check", rc=1)
    lab.jump.run(f"iptables -D {shut}")
    verify("the jump lets no new connection of the GPU server in, and one service would not start at boot: both are named, nobody was cut off",
           re.search(r"GPU 服务器连不到跳板机的 .*可能就连不回来\n", out) and linked(lab) and lab.works("alice"))
    lab.gpu.run(re.search(r"没有都设成开机时启动：.*登录那台执行 sudo (systemctl enable .*)\n", out)[1] + " 2>&1")
    lab.jump.run("chmod g+w /etc/ssh/tp-direct")            # sshd does not read a list that others can change
    lab.gpu.run("systemctl stop tp-vm-guard.timer")
    out = lab.admin("check", rc=1)
    lab.jump.run("chmod g-w /etc/ssh/tp-direct")
    lab.gpu.run(re.search(r"tp-vm-guard.timer）停着.*登录那台执行 sudo (systemctl enable --now tp-vm-guard.timer)\n", out)[1] + " 2>&1")
    verify("the jump would refuse the keys of the direct connection from now on: found by logging in once more", re.search(
        r"GPU 服务器用直连的金钥（用户用的、管理用的）登录不了跳板机。.*可能就连不回来。看.*\n *│ .*Too many authentication failures", out)
        and out.count("没有警告") == 3 and linked(lab))
    out = lab.admin("check", rc=1)
    verify("   and all is well again, also the check of the firewall once a minute, which was off", out.count("没有警告") == 3
           and "跳板机的" not in out and "开机时启动" not in out and "tp-vm-guard" not in out)

    # the packs alone, by hand, as without this tool: the new key is there, and what was open stays open. The tool goes on from here
    lab.claude.run("id two >/dev/null 2>&1 || useradd -m -s /bin/bash two")
    lab.hold("two")
    two, code = lab.kept("two"), lab.usercode("two")
    apply = lab.code(lab.role(lab.jump, KITS["jump"], "1", code, ""), "APPLY")
    lab.role(lab.vm, KITS["vm"], "1", apply, "y", "")
    verify("by hand: the old key is out, but the shared connection still takes new commands", not lab.old_way("two")
           and lab.open_ways("two") == lab.ALL_WAYS)
    out = lab.admin("check", rc=1)
    verify("   check says who was only half added, and what to do", re.search(r"\n +two：登记了，还没有开通。再执行一次 add，贴同一个同事码。", out))
    out = lab.admin("add", answers=[("  > ", code), START])
    lab.use("two", out)
    verify("   add with the same code ends them; the container, the files and the job are as they were, and the colleague works",
           lab.open_ways("two") == [] and lab.kept("two") == two and lab.job("two") and lab.works("two") and "金钥也相同" in out)

    # back to the old servers (section 3 of the guide): the old jump still has the registration, and prints its code again
    lab.stay("two")
    time.sleep(8)
    keys = {"name": "two", "key": lab.key("two-old"), "tunnel": lab.key("two-tunnel")}
    lab.role(lab.vm, KITS["vm"], "1", lab.kit.code_encode("APPLY", keys), "y", "")
    verify("going back: the old key is in again, with the same container, files and job; the new one cannot log in any more", lab.old_way("two")
           and lab.kept("two") == two and lab.job("two") and not lab.logs_in("two"))
    verify("   what was open with the new key stays open, also the shared connection", lab.stays("two") and lab.works("two"))
    out = lab.role(lab.jump, KITS["jump"], "3", "two", "y", "")
    time.sleep(3)
    verify("   until the new jump takes the colleague off (its menu 3, not remove); the container and the job go on, nobody else is touched",
           "已完全移除 two" in out and not lab.stays("two") and not lab.works("two") and lab.old_way("two") and lab.kept("two") == two
           and lab.job("two") and lab.logs_in("one"))
    out = lab.admin("check", rc=1)
    verify("   check has the colleague among those who have not come over yet", re.search(r"走直连要先登记.*\n    │ two\n", out)
           and out.count("没有警告") == 3 and "登记对不上" not in out)
    out = lab.admin("add", answers=[("  > ", code), START, REPLACE])
    lab.person("two", lab.INSTALL, "")
    verify("   and add brings the colleague over once more", lab.logs_in("two") and not lab.old_way("two") and lab.kept("two") == two and lab.job("two"))

    lab.tp("alice", "bg", "long", "exec sleep 5000")
    for name in ("alice", "one"):
        lab.stay(name)
    time.sleep(8)
    verify("both have a connection open", lab.stays("alice") and lab.stays("one"))
    entry = json.loads(lab.jump.run("cat /var/lib/tp-gpu-setup/jump.json"))["users"]["alice"]["entry"]
    own = f"/etc/systemd/system/tp-entry@{entry}.socket.d"
    lab.jump.run(f"mkdir -p {own}; printf '[Unit]\\nRefuseManualStop=yes\\n' > {own}/x.conf; systemctl daemon-reload")
    program = "pgrep -fx 'sleep 5000'"
    out = lab.admin("remove", "alice", rc=1, answers=[(r"移除 alice？\[y/N\]：", "y")])
    print(re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", out))
    verify("remove: systemd on the jump refuses to close the entry: the container and the program in it are left alone", "2/2" not in out
           and "没有确认 alice 完全撤销了，VM 上的容器没有动" in out and lab.vm.run("systemctl is-active container3").strip() == "active"
           and lab.vm.run(program, rc=None) and lab.stays("one"))
    lab.jump.run(f"rm -r {own}; systemctl daemon-reload")
    verify("   check names the removal that is not finished", "alice：移除到一半。再执行一次 remove" in lab.admin("check", rc=1))
    out = lab.admin("remove", "alice", answers=[(r"移除 alice？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
    verify(f"remove: once that works, the same command goes on: the running program is shown, the open connection is cut, nobody else is touched "
           f"({lab.took:.0f} s)", "sleep 5000（已经执行" in out and not lab.stays("alice") and not lab.works("alice") and not lab.vm.run(program, rc=None)
           and lab.stays("one") and lab.works("one"))
    verify("remove: the files stay", lab.vm.run("cat /srv/tp-gpu/user3/workspace/lab/outputs/result.csv") == "1,2,3\n")
    for name in ("one", "two"):
        lab.admin("remove", name, answers=[(rf"移除 {name}？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
    lab.restart(lab.vm)
    out = lab.admin("check", rc=1)
    verify("everybody is removed, and the VM restarts: check does not take the service that has nothing to start for a fault",
           out.count("没有警告") == 3 and "容器" not in out[out.index("跳板机"):], out)
    nothing_leaked(lab)


# On a server: nothing that the administrator's open connections send gets here any more
SILENCE = r"""for p in $(pgrep -u ops sshd); do ss -Htnp state established | grep "pid=$p,"; done | awk '{print $4}' | sed 's/.*://' | sort -u |
while read port; do iptables -I INPUT -p tcp --sport "$port" -j DROP; done"""


def scenario_trouble(lab):
    """A wrong password; no network in the middle of a step; the Mac without power at another. Then the installation goes on."""
    stop = (put(r"在這裡停止它（PID \d+）？ \[y/N\]："), "y")
    lab.begin("ready")
    lab.set()
    lab.claude.run("printf 'Match User ops\\n    KbdInteractiveAuthentication yes\\n    AuthenticationMethods publickey,keyboard-interactive:pam\\n' "
                   "> /etc/ssh/sshd_config.d/00-code.conf; systemctl reload ssh")
    out = lab.admin("setup", rc=1)
    verify("a server that wants a code as well: no login, and it cannot ask for anything on the terminal",
           "登录不了 Claude 服务器：金钥或账号不对（工具只用金钥登录" in out and "assword" not in out and "没有改任何东西" in out)
    lab.claude.run("rm /etc/ssh/sshd_config.d/00-code.conf; systemctl reload ssh")

    config = lab.mac / "ssh_config"
    text = config.read_text()

    def logins():
        return lab.claude.run("journalctl --no-pager -o cat | grep -c 'Accepted publicke[y] for ops'", rc=None).strip()     # not this command itself
    before = logins()
    for line in ("ProxyJump claude-admin", f"ProxyCommand ssh -F {config} claude-admin nc %h %p"):
        config.write_text(f"Host gpu-admin\n  {line}\n{text}")
        out = lab.admin("setup", rc=1)
        verify(f"a way to the GPU server that leads over the Claude server ({line.split()[0]}): nobody is logged in to", logins() == before
               and "登录 GPU 服务器会经过 Claude 服务器" in out and "还没有登录任何服务器" in out)
    config.write_text(text)
    out = lab.distribute("jump", "gpu")
    verify("distribute.py has been here before, on the jump and the GPU server", out.count("已校验并展开") == 2, out)

    lab.claude.put(KIT / "packages/tp-claude.zip", "/home/ops/tp-r2.3.6/tp-claude.zip")
    lab.claude.run("cd /home/ops/tp-r2.3.6 && python3 -c 'import zipfile; zipfile.ZipFile(\"tp-claude.zip\").extractall()'")
    out = lab.admin("setup", rc=1, passwords={**PASSWORDS, "claude": "wrong"})
    tried = lab.claude.run("journalctl --no-pager -o cat | grep -c '[1-9] incorrect password attempt'", rc=None).strip()
    verify("a wrong sudo password: tried once, nothing was changed", "Claude 服务器的 sudo 密码不对" in out and "没有改任何东西" in out
           and tried == "1", tried)

    lab.jump.disconnect()
    out = lab.admin("setup", rc=1, answers=[START, (r"\n7/11[^▶]*· 執行 → y", lambda: lab.jump.monitor("set_link ctl0 off"))], always=[CHANGES])
    lab.jump.monitor("set_link ctl0 on")
    verify(f"no network in the middle of the step on the jump: the tool notices and stops ({lab.took:.0f} s)",
           "跳板机的连接断了。做到一半的那一步，会在那台自己做完" in out)
    verify("a pack that root has unpacked there before is used as it is, and so are those of distribute.py", re.search(
        r"Claude 服务器 +已经有了，内容相同", out) and out.count("已经有了，内容相同") >= 3)
    print(out[out.index("7/11"):])

    def power():
        lab.claude.run(SILENCE)
        kill(lab.pid, *lab.masters())
    lab.admin("setup", rc=-9, answers=[START, (r"\n9/11[^▶]*· 安裝", power)], always=[CHANGES, stop])
    out = lab.admin("setup", rc=1, answers=[START, (r"\n9/11[\s\S]*" + stop[0], "y")])
    print(out[out.index("3/11"):])
    verify("the Mac without power: the script that still waits on the Claude server is pointed out; the installation is finished",
           "停在提问" in out and "装好了，但是有要处理的地方" in out and out.count("没有警告") == 3 and "和安装前记下的相同" in out)
    verify("the jump, the direct connections and rsync are there; the old way was not touched", linked(lab) and lab.old_way("one", "two")
           and "ii " in lab.claude.run("dpkg -l rsync | tail -1"))
    script = "/home/ops/tp-r2.3.6/tp-gpu-kit/claude-side.py"
    lab.claude.run(f"cp -p {script} /root/good; sed -i '1a open(\"/root/ran\", \"w\").close()' {script}")
    out = lab.admin("check", rc=1)
    verify("somebody has put a line into the script on the Claude server: it is not executed, the others are checked", re.search(
        r"✗ Claude 服务器上的角色包.*和这一版不同，没有执行它.*\n    │ tp-gpu-kit/claude-side\.py（内容不同）\n", out) and out.count("没有警告") == 2
        and lab.claude.run("ls /root/ran", rc=None).strip() == "")
    lab.claude.run(f"cp -p /root/good {script}")
    verify("   and all is as before", lab.admin("check", rc=1).count("没有警告") == 3)
    nothing_leaked(lab)


def scenario_later(lab):
    """Another Mac, which only gets to the GPU server through the jump, while new keys for the direct connection wait there."""
    lab.begin("installed")
    keys = "sha256sum /etc/tp-direct/users.key /etc/tp-direct/admin.key"
    before = lab.gpu.run(keys)
    lab.role(lab.gpu, "cd /home/ops/tp-r2.3.6/tp-gpu-kit && python3 -I gpu-side.py gpu", "7", "1", "", "y", "", "")
    verify("new keys were made; the old ones are still in use", lab.gpu.run(keys) == before and linked(lab))
    config = lab.mac / "ssh_config"
    text = config.read_text()
    config.write_text(f"Host gpu-admin\n  HostName 127.0.0.1\n  Port 26022\n  ProxyJump jump-admin\n  HostKeyAlias gpu\n  User ops\n{text}")
    try:
        lab.set()
        out = lab.admin("setup", answers=[START, CHANGES], rc=None)
    finally:
        config.write_text(text)
    print(re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", out))
    verify("the administrator is told beforehand that the direct connections break for a moment; then the installation goes on by itself",
           "所有用户正在用的直连会断一次" in out and "跳板机看到两条连接都连上了" in out and "装好了" in out)
    verify("the new keys are in use", lab.gpu.run(keys) != before and linked(lab) and lab.old_way("one", "two"))


def scenario_reinstalled(lab):
    """The jump host was installed again: the same address, another host key, nothing of the installation is left."""
    lab.begin("installed")
    lab.use("alice", lab.admin("add", answers=[("  > ", lab.usercode("alice")), START]))
    verify("before: a colleague works", lab.works("alice"))
    lab.person("alice", "mkdir -p ~/lab && cd ~/lab && touch .tp-project && echo 'print(6 * 7)' > main.py && tp sync 2>&1")
    code, rules = lab.claude.run("cat /opt/tp-gpu/site.code"), lab.gpu.run("cat /etc/tp-direct/known_hosts")
    lab.jump.disconnect()
    for step in ("stop", "loadvm ready", "cont"):
        lab.jump.monitor(step)
    lab.jump.run("rm /etc/ssh/ssh_host_*; ssh-keygen -q -A; systemctl restart ssh")
    out = lab.admin("setup", rc=1)
    verify("another host key on the jump: no login, neither to it nor through it", "跳板机的主机金钥和这台 Mac 记录的不同" in out
           and "3/11" not in out and not re.search("✓ (GPU 服务器|VM)", out))
    lab.trust()             # section 9 of the guide
    out = lab.admin("setup", rc=1, answers=[START], always=[CHANGES])
    print(re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", out))
    verify(f"setup goes on over the old way to the GPU server, and names what changes on each server ({lab.took:.0f} s)",
           "改用原来的登录方式" in out and re.search(r"\n  跳板机 +传送 R2.3.6 的角色包；新增账号", out)
           and re.search(r"\n  Claude 服务器 +换上跳板机的新设定码（主机金钥换了）\n", out)
           and re.search(r"\n  GPU 服务器 +直连改接到现在这台跳板机（主机金钥换了），到时另外确认；", out))
    verify("   the administrator decides about the direct connection only", out.count("由你决定") == 1
           and "这台已经接上过一台跳板机" in out)
    verify("   it is finished: both direct connections go to the new jump host", "跳板机看到两条连接都连上了" in out and linked(lab)
           and "装好了，但是有要处理的地方" in out and out.count("没有警告") == 3 and "和安装前记下的相同" in out)
    verify("   the new key is on record on both servers, and the colleagues have to be told", lab.claude.run("cat /opt/tp-gpu/site.code") != code
           and lab.gpu.run("cat /etc/tp-direct/known_hosts") != rules and "要各自再执行一次 python3 -I /opt/tp-gpu/install-tp.py" in out)
    verify("   who still comes through the Switch was not disturbed", lab.old_way("one", "two"))
    verify("the colleague cannot use the new jump host yet", not lab.works("alice"))
    again(lab, "alice")
    verify("   the colleague works again, with the same files", lab.works("alice") and "42" in lab.tp("alice", "sh", "python3 main.py"))
    nothing_leaked(lab)


def again(lab, name, **more):
    """A colleague has to be registered again, on a jump host that does not know anybody yet (section 3 of the guide)."""
    out = lab.person(name, lab.INSTALL, "3\n\n", rc=3)            # the connection test fails; 3 prints the code again
    out = lab.admin("add", answers=[("  > ", lab.code(out, "USER")), START], **more)
    verify("add: the same container, nothing to decide", "金钥也相同" in out and "由你决定" not in out)
    lab.person(name, lab.INSTALL, "")                             # the same command again, nothing to paste


def scenario_replaced(lab):
    """The jump gets another host key, later another machine takes its place. The GPU server is only reached over the direct connection."""
    lab.begin("installed")
    lab.use("alice", lab.admin("add", answers=[("  > ", lab.usercode("alice")), START]))
    config, port = lab.mac / "ssh_config", lab.jump.port
    text = config.read_text()
    host = "Host {}\n  HostName 127.0.0.1\n  Port {}\n  HostKeyAlias {}\n  User ops\n"
    isolated = "Host gpu-admin\n  HostName 127.0.0.1\n  Port 26022\n  ProxyJump {}\n  HostKeyAlias gpu\n  User ops\n"

    def records():
        return lab.claude.run("cat /opt/tp-gpu/site.code"), lab.gpu.run("cat /etc/tp-direct/known_hosts")
    try:
        config.write_text(host.format("jump-admin", port, "jump") + isolated.format("jump-admin") + text)
        lab.jump.run("rm /etc/ssh/ssh_host_*; ssh-keygen -q -A; systemctl restart ssh")
        lab.trust()
        verify("another host key on the jump: the connections that are open stay", linked(lab))
        out = lab.admin("check", rc=1)
        verify("check names both servers that still have the old one", "直连记着的跳板机，和现在这台不同（主机金钥换了）" in out
               and "装着的设定码，不是现在这台跳板机的（主机金钥换了）" in out)
        out = lab.admin("setup", rc=1, answers=[START], always=[CHANGES])
        print(re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", out))
        verify(f"setup: the way of the Mac to the GPU server breaks while it changes over; then it goes on by itself ({lab.took:.0f} s)",
               "登录 GPU 服务器的连接断了：沿着直连登录的话" in out and "装好了，但是有要处理的地方" in out and out.count("没有警告") == 3 and linked(lab))
        lab.person("alice", lab.INSTALL, "")
        verify("   the colleague works again after the same command, without being registered again", lab.works("alice"))

        # another machine: it gets an alias of its own, and all others stay as they are until it is done (section 8 of the guide)
        before = records()
        config.write_text(host.format("jump2-admin", lab.new.port, "new") + isolated.format("jump-admin") + text)
        own = {**PASSWORDS, "jump": PASSWORDS["new"]}
        typed = [(r"\[jump-admin\]：", "jump2-admin")] + [(r"\[[a-z]+-admin\]：", "")] * 2 + [(rf"\[{re.escape(x)}(/32)?\]：", "") for x in (GPU, CLAUDE)]
        typed += [(rf"\[{re.escape(JUMP)}\]：", NEW), (r"\[22\]：", ""), (rf"\[{re.escape(JUMP)}\]：", NEW), (r"\[22\]：", "")]
        question = put(rf"改連到 {re.escape(NEW)}？ \[y/N\]：")
        out = lab.admin("setup", "--edit", rc=3, answers=[*typed, START, (question, "n")], passwords=own)
        verify("another machine is the jump. The administrator stops after the new one is set up: both servers still have the old one, over which they"
               " are reached", "你选了不改接" in out and records() == before and linked(lab) and lab.works("alice"))
        out = lab.admin("setup", rc=1, answers=[START, (question, "y")], passwords=own)
        print(re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", out))
        verify("   the same command goes on, with every alias as it was, and has nothing to ask about the way over the old one", "工具分不出" not in out)
        verify(f"   the plan says from where to where ({lab.took:.0f} s)", all(
            re.search(rf"\n  {x}[^\n]*\n    │ 原来的跳板机：{re.escape(JUMP)}:22\n", out) for x in
            (r"GPU 服务器 +[^\n]*；直连改接到现在这台跳板机（换了一台），到时另外确认；", "Claude 服务器 +换上跳板机的新设定码（换了一台）")))
        verify("   the GPU server was reached through the old one, and that way ends when it changes over: setup goes on over the new one",
               "登录 GPU 服务器的连接断了" in out and "装好了，但是有要处理的地方" in out and out.count("没有警告") == 3 and linked(lab, lab.new))
        verify("   both servers have it on record; who is not registered there yet is named", all(a != b for a, b in zip(records(), before))
               and "\n    │ alice、one、two\n" in out)
        out = lab.admin("check", rc=1, passwords=own)
        verify("   the Claude server is only logged in to over the jump of now: check says what to change in the SSH settings", out.count("没有警告") == 2
               and "登录 Claude 服务器没有经过跳板机，没有登录" in out and "把现在的跳转换成 ProxyJump jump2-admin" in out)
        config.write_text("Host claude-admin\n  ProxyJump jump2-admin\n" + config.read_text().replace("ProxyJump jump-admin\n  HostKeyAlias gpu",
                                                                                                  "ProxyJump jump2-admin\n  HostKeyAlias gpu"))
        lab.jump.disconnect()
        lab.jump.monitor("stop")
        again(lab, "alice", passwords=own)
        verify("the old one is off: the colleague works, and all is well", lab.works("alice")
               and lab.admin("check", rc=1, passwords=own).count("没有警告") == 3)
    finally:
        lab.jump.monitor("cont")
        config.write_text(text)
    nothing_leaked(lab)


def main():
    global TOOL, LAB
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("tool", type=Path)
    p.add_argument("--noble", type=Path, required=True)
    p.add_argument("--jammy", type=Path, required=True)
    p.add_argument("--old", type=Path, required=True)
    p.add_argument("--swap", action="store_true")
    p.add_argument("--qemu", type=Path)
    p.add_argument("--work", type=Path)
    p.add_argument("--port", type=int, default=22700)
    p.add_argument("scenario", nargs="*")
    args = p.parse_intermixed_args()
    TOOL, names = args.tool.resolve(), args.scenario or list(SCENARIOS)
    if set(names) - set(SCENARIOS):
        p.error(f"scenarios: {' '.join(SCENARIOS)}")
    os.environ.pop("CLAUDECODE", None)
    if args.qemu:
        root = args.qemu.resolve()
        QEMU["root"], lib = root, root / "usr/lib/x86_64-linux-gnu"
        QEMU["env"].update(LD_LIBRARY_PATH=str(lib), QEMU_MODULE_DIR=str(lib / "qemu"))
    new, old = args.noble.resolve(), args.jammy.resolve()
    images = {"jump": old if args.swap else new, "claude": new if args.swap else old, "gpu": old, "vm": new}
    work = (args.work or Path(tempfile.mkdtemp(prefix="tp-mac-vm-"))).resolve()
    work.mkdir(exist_ok=True)
    LAB = Lab(work, args.port, images, args.old.resolve())
    try:
        began = time.time()
        if not (work / "ready").exists():
            LAB.boot() if (work / "vm").exists() else LAB.create()
            print(f"the machines are up after {time.time() - began:.0f} s", flush=True)
            LAB.build()
            LAB.snapshot("save", "ready")
            (work / "ready").touch()
        LAB.boot()
        for v in LAB.all:
            print(f"   {v.name:7}" + v.run(". /etc/os-release; echo \"$PRETTY_NAME, $(sudo -V | head -1), $(ssh -V 2>&1), "
                                           "$(python3 --version), Linux $(uname -r)\"").strip(), flush=True)
        print(f"OK a GPU server in use since long ago, a new jump host, a new Claude server ({time.time() - began:.0f} s)", flush=True)
        for name in names:
            began = time.time()
            print(f"== {name}: {SCENARIOS[name].__doc__.splitlines()[0]}", flush=True)
            SCENARIOS[name](LAB)
            print(f"   {time.time() - began:.0f} s", flush=True)
        print("PASS")
    finally:
        for v in LAB.all:
            v.disconnect()
        if not args.work:
            for v in LAB.all:
                if v.alive():
                    os.kill(int((v.d / "pid").read_text()), signal.SIGTERM)
            time.sleep(2)
            shutil.rmtree(work)


SCENARIOS = {k.removeprefix("scenario_"): f for k, f in list(globals().items()) if k.startswith("scenario_")}
if __name__ == "__main__":
    main()
