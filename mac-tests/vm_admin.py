#!/usr/bin/env python3
"""tp-admin.py on five real Ubuntu machines (QEMU): jump host, Claude server, GPU server and, behind it, the VM; and another jump
host, which takes the place of the first one.

    python3 vm_admin.py <folder of the Mac package> --noble IMG --jammy IMG --old tp-gpu.zip [--swap] [--engine] [--qemu DIR]
                        [--work DIR] [--port 22700] [--memory 1024] [scenario ...]

--noble, --jammy  official Ubuntu 24.04 and 22.04 amd64 cloud images (check their signature and SHA-256 first); only read
--old             the GPU pack the GPU server and the VM were installed with long ago (R2.2.7, from the history of the repository)
--swap            jump on 22.04 and Claude server on 24.04 (otherwise the other way round); the GPU server is 22.04, the VM 24.04
--engine          a real Docker in the VM: Ubuntu's docker.io, with the pack's own Dockerfile, compose.yaml and checks. The image below
                  the containers is small (this Ubuntu, without the GPU libraries), and the NVIDIA hook does nothing
--qemu            folder with the unpacked packages qemu-system-x86, qemu-utils, genisoimage, when QEMU is not installed
--work            keep the machines in this folder and go on with them the next time
--memory          MB for each machine, 640 is enough; with --engine the VM has 1536. QEMU takes about a third more
TP_ADMIN_PYTHON and TP_ADMIN_FIRST: as in test_admin.py

Real: kernel, systemd, sudo with a password, OpenSSH, apt, nftables and WireGuard of the images; the tool on a terminal; the
released packs; the direct connection; tp as a colleague uses it; reboots; a network that goes away.
Stand-ins: virsh on the GPU server and docker in the VM (see vm_docker.py; not with --engine); the Switch is a network namespace on
the GPU server, at the other end of a real WireGuard tunnel. No GPU, no libvirt, no macOS.
The machines need the network once, for apt. Nothing else on this computer is changed. They take 7 GB of memory,
12 to 20 GB of disk with --work, and without KVM two to three hours."""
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
from terminal import Terminal, first_version, put                                   # noqa: E402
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
    memory = 1024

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
        cmd = ["nice", "-n", 5, tool("qemu-system-x86_64"), *firmware, "-machine", "q35", "-accel", "kvm",
               "-accel", f"tcg,thread=multi,tb-size={self.memory // 4}", "-cpu", "max", "-smp", 2, "-m", self.memory, "-display", "none",
               "-no-user-config", "-serial", f"file:{self.d}/console.log",
               "-monitor", f"unix:{self.d}/monitor,server,nowait", "-drive", f"file={self.d}/disk.qcow2,if=virtio,cache=unsafe,discard=unmap",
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
cd /home/tpadmin; rm -rf tp-gpu-kit; python3 -c 'import zipfile; zipfile.ZipFile("/opt/old.zip").extractall(".")'
chown -R tpadmin:tpadmin tp-gpu-kit; chmod -R go-w tp-gpu-kit
@DOCKER@
mkdir -p /var/lib/tp-gpu-setup; chmod 700 /var/lib/tp-gpu-setup
echo '{"profile":"TPGPU1","vpn_server":"@VPN@","done":["check","driver","docker","versions","image"]}' > /var/lib/tp-gpu-setup/vm.json
'''.replace("@VPN@", VPN)


STAND_IN = r'''chmod 755 /usr/bin/docker
printf '[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n[Install]\nWantedBy=multi-user.target\n' > /etc/systemd/system/docker.service
systemctl daemon-reload; systemctl enable -q --now docker
systemctl stop 'container*' || true; rm -rf /srv/tp-gpu
mkdir -p /workspace /var/lib/tp-gpu /etc/tp-gpu/keys; touch /etc/tp-gpu/sshd_config'''

# A real Docker. Its image tp-gpu-base is made of this Ubuntu itself, by those steps of the pack's Dockerfile.base that need no download
ENGINE = r'''export DEBIAN_FRONTEND=noninteractive
printf '#!/bin/sh\nexit 0\n' > /usr/local/bin/nvidia-container-runtime-hook; chmod 755 /usr/local/bin/nvidia-container-runtime-hook
rm -f /usr/bin/docker; { apt-get -q update; apt-get -qy install docker.io docker-compose-v2 docker-buildx; } > /root/apt.log 2>&1
mv /usr/bin/docker /usr/libexec/docker-real; mv /opt/docker /usr/bin/docker; chmod 755 /usr/bin/docker
mkdir /opt/image; cp tp-gpu-kit/container/sshd_config tp-gpu-kit/container/entrypoint.sh /opt/image/; mv /opt/Dockerfile /opt/image/
tar -C / -c $(printf -- '--exclude=usr/%s ' lib/modules lib/firmware lib/snapd src include share/doc share/man share/locale share/info 'bin/docker*' \
  'bin/containerd*' bin/runc 'sbin/runc' libexec/docker libexec/docker-real sbin/dockerd bin/dockerd) --exclude='etc/ssh/ssh_host_*' \
  usr bin sbin lib lib64 etc | docker import - tp-gpu-root > /dev/null
docker build -q -t tp-gpu-base:latest /opt/image > /dev/null'''


def small(text):
    """Dockerfile.base for ENGINE: without the steps that load something from the network."""
    steps = [x for x in re.split(r"(?m)^(?=[A-Z]+ )", text) if not re.search("apt-get|pip install|requirements", x)]
    assert steps[1].startswith("ARG BASE_IMAGE=") and steps[2] == "FROM ${BASE_IMAGE}\n\n", steps[:3]
    return "".join(["FROM tp-gpu-root\nRUN python3 -m venv --without-pip /opt/venv && install -d -m 1777 /tmp /var/tmp\n", *steps[3:]])


def kill(*pids):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


class Lab:
    """A GPU server in use with two colleagues, a new jump host, a new Claude server; the Mac is this computer."""

    def __init__(self, work, port, images, old, engine=False):
        self.work, self.old, self.mac, self.kit, self.engine = work, old, work / "mac", load("kit", KIT / "claude-side.py"), engine
        a, b, c, d, e = (f"127.0.0.1:{port + n}" for n in range(10, 15))
        self.jump = Machine(work, "jump", images["jump"], port, [("gpu", JUMP, GPU, f"listen={a}"), ("claude", JUMP, CLAUDE, f"listen={b}")])
        self.new = Machine(work, "new", images["jump"], port + 4, [("gpu", NEW, GPU, f"listen={d}"), ("claude", NEW, CLAUDE, f"listen={e}")])
        self.gpu = Machine(work, "gpu", images["gpu"], port + 2, [("wan", GPU, JUMP, f"connect={a}"), ("tpvm0", HOST, VM, f"listen={c}"),
                                                                  ("wan2", GPU, NEW, f"connect={d}")])
        self.claude = Machine(work, "claude", images["claude"], port + 1, [("wan", CLAUDE, JUMP, f"connect={b}"),
                                                                           ("wan2", CLAUDE, NEW, f"connect={e}")])
        self.vm = Machine(work, "vm", images["vm"], port + 3, [("wan", VM, HOST, f"connect={c}")])
        self.vm.memory = max(1536, self.vm.memory) if engine else self.vm.memory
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

    def clocks(self, *machines):
        """After a snapshot a clock goes on from the time when it was made. Set it at once: otherwise the machine does it itself, in the middle of things."""
        for v in machines:
            v.run(f"date -u -s @{time.time():.1f}; systemctl restart systemd-timesyncd")

    def begin(self, name):
        """All machines, and the Mac's folder, as they were at the end of the scenario that kept them."""
        kill(*self.masters())
        self.snapshot("load", name)
        shutil.rmtree(self.conf, ignore_errors=True)
        if (self.work / name).is_dir():
            shutil.copytree(self.work / name, self.conf)
        self.clocks(*self.all)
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
        return machine.run(f"{script} 2>&1", input="".join(a + "\n" for a in answers), timeout=1500)

    def code(self, text, kind):
        found = set(re.findall(rf"(?m)^TPGPU1-{kind}-\S+$", text))
        assert len(found) == 1, f"{kind}: {text[-1500:]}"
        return found.pop()

    def hostkey(self, machine):
        return " ".join(machine.run("cat /etc/ssh/ssh_host_ed25519_key.pub").split()[:2])

    def build(self):
        for v in (self.gpu, self.vm):
            v.put(self.old, "/opt/old.zip")
        self.vm.put(HERE / "vm_docker.py", "/opt/docker" if self.engine else "/usr/bin/docker")
        if self.engine:
            self.vm.run("cat > /opt/Dockerfile", input=small((KIT / "container/Dockerfile.base").read_text()))
        self.gpu.run(OLD_GPU, timeout=600)
        self.vm.run(OLD_VM.replace("@DOCKER@", ENGINE if self.engine else STAND_IN), timeout=3000)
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

    def admin(self, *args, answers=(), always=(), rc=0, passwords=PASSWORDS, silence=200):
        """Run tp-admin.py and return what it showed. Everything here is slow: give it time."""
        t, began = None, time.time()

        def started(x):
            nonlocal t
            t, self.pid = x, x.pid
        try:
            Terminal(Path(TOOL) / "tp-admin.py", args, self.mac, self.mac / "ssh_config", passwords, answers, [*always, SURE], timeout=1500,
                     silence=silence, started=started)
        finally:
            text = re.sub(r"(TPGPU1-[A-Z]+-)[A-Z2-7]+", r"\1…", t.text)
            with (self.work / "screen.log").open("a") as f:
                f.write(f"\n$ tp-admin.py {' '.join(args)}   ({time.time() - began:.0f} s)\n{text}\n")
        self.code_, self.took = t.code, time.time() - began
        if rc not in (t.code, None) or t.left:
            raise AssertionError(f"tp-admin.py {args[0]} returned {t.code} instead of {rc}, not asked for: {t.left}\n{text[-3000:]}")
        if t.code == 0 and re.search("没有执行成|上有程序没有成功", text):
            raise AssertionError(f"tp-admin.py {args[0]}: all is well, but something is said to have failed\n{text[-3000:]}")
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
                           f"docker top tp-gpu-user{n} -eo pid | sed -n 2p; "
                           f"find /srv/tp-gpu/user{n}/workspace -type f ! -name beat -exec sha256sum {{}} + | sort")

    def processes(self, n, what="pid"):
        """What runs in a container, with the numbers that it has outside."""
        return [x.split() for x in self.vm.run(f"docker top tp-gpu-user{n} -eo {what}").splitlines()[1:]]

    def job(self, name):
        """The program in the container still runs, and gets on."""
        d = f"/srv/tp-gpu/user{('one', 'two').index(name) + 1}/workspace"
        same = f"grep -qsE \"^NSpid:.*[[:space:]]$(cat {d}/job)$\" /proc/[0-9]*/status"          # the number it has in the container
        size = [int(x) for x in self.vm.run(f"wc -c < {d}/beat; sleep 4; {same} && wc -c < {d}/beat", rc=None).split()]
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
    for v in (lab.jump, lab.claude, lab.gpu):               # what the real sudo has put on record, of the account with a password
        told = [x for x in v.run("journalctl --no-pager -o cat -t sudo | grep -a 'ops : '", rc=None).splitlines() if "COMMAND=" in x or "continued" in x]
        verify(f"the {v.name}: sudo was given {len(told)} commands, all of them short, and none has a program of the tool in it", told
               and any("python3 -I -B -c" in x for x in told) and max(map(len, told)) < 1200
               and not any("def differs" in x for x in told) and all(x.endswith("-side.py") for x in told if "continued" in x))      # a line of sudo has 900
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
    sshd = {pid: up for pid, up, name in lab.processes(1, "pid,ppid,comm") if name == "sshd"}
    lab.vm.run("kill -9 " + " ".join(pid for pid, up in sshd.items() if up in sshd and sshd[up] not in sshd))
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
           and "没有确认 alice 完全撤销了，VM 上的容器没有动" in out and "tp-gpu-user3" in lab.vm.run("docker ps --format '{{.Names}}'").split()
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
    lab.clocks(lab.jump)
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


# When the machines, their services and the containers were started; the checks that run once a minute by themselves are left out
STARTED = ("cat /proc/sys/kernel/random/boot_id; systemctl list-units --plain --no-legend --state=active --type=service,socket,timer 'tp-*' 'ssh*' 'docker*' "
           "'container*' 'wg-*' | cut -d' ' -f1 | grep -v -e guard.service -e firewall.service | sort | xargs systemctl show -p Id,InvocationID,MainPID; "
           "! [ -e /usr/bin/docker ] || docker inspect --format '{{.Name}} {{.Id}} {{.State.StartedAt}}' tp-gpu-user1 tp-gpu-user2")
LOOKED = "不再比对。\\[y/N\\]："


def scenario_c5b95ab(lab):
    """The first version of the tool, c5b95ab, installs the servers: with it the next scenario begins."""
    global TOOL
    lab.begin("ready")
    lab.set()
    record, new, folder = lab.conf / "before.json", TOOL, Path(tempfile.mkdtemp(prefix="first-", dir=lab.work))

    def keep():                                         # what it has put on record before it changes anything
        shutil.copy(record, lab.work / "c5b95ab.json")
        return "y"
    TOOL = first_version(folder, KIT.resolve().parent)
    try:
        out = lab.admin("setup", rc=1, answers=[START, (CHANGES[0], keep)])
    finally:
        TOOL = new
        shutil.rmtree(folder)
    verify(f"c5b95ab has installed the four servers ({lab.took:.0f} s), and tp-r2.3.6 is on record", "装好了，但是有要处理的地方" in out
           and json.loads((lab.conf / "settings.json").read_text())["installed"] == "tp-r2.3.6" and not record.exists() and linked(lab))
    lab.keep("c5b95ab")


def scenario_upgraded(lab):
    """The first version of the tool has installed the servers. The new one finds what it left behind, and mends only that."""
    lab.begin("c5b95ab")
    record = lab.conf / "before.json"
    lab.gpu.run("rm /home/ops/tp-r2.3.6/tp-gpu.zip")            # and somebody has tidied up on one of them
    out = lab.distribute("jump", "gpu", "claude", check=True)
    print(out)
    verify("distribute.py takes none of the folders that it has left", "已有同版文件并已核验" not in out and "权限异常" in out, out)
    started = {v.name: v.run(STARTED) for v in lab.all}
    mark(lab)
    out = lab.admin("setup", "--check-only")
    print(out[out.index("3/11"):])
    changed = {v.name: x for v in lab.all if (x := touched(v))}
    verify("setup --check-only of the new version names it for all four, and changes nothing", out.count("补好角色包的权限，内容不变") == 3
           and re.search(r"(?m)^  GPU 服务器 +补好角色包的权限和旁边的 ZIP，内容不变$", out) and "预检通过，没有改任何东西" in out and not changed, changed)
    out = lab.admin("setup", rc=1, answers=[START])
    print(out[out.index("3/11"):])
    changed = {v.name: touched(v) for v in lab.all}
    verify(f"setup mends it ({lab.took:.0f} s), and touches nothing but the packs' folders", out.count("补好了") == 4 and "5/11" not in out and all(
        x.startswith("/home/tpadmin/tp-gpu-kit/" if name == "vm" else "/home/ops/tp-r2.3.6/") for name, d in changed.items() for x in d), changed)
    verify("   no machine, no service and no container was started anew; nobody was interrupted; tp-r2.3.6 is still on record",
           {v.name: v.run(STARTED) for v in lab.all} == started and lab.old_way("one", "two") and linked(lab)
           and json.loads((lab.conf / "settings.json").read_text())["installed"] == "tp-r2.3.6" and not record.exists())
    out = lab.distribute("jump", "gpu", "claude", check=True), lab.distribute("jump", "gpu", "claude")
    verify("distribute.py takes over on all three", out[0].count("已有同版文件并已核验") == 3 and out[1].count("已有相同版本，已校验并跳过") == 3, out)
    out = lab.admin("setup", rc=1)
    verify("setup once more, after the other tool: nothing is left to do, and nothing is asked", out.count("已经装好，只核对") == 4 and "开始？" not in out
           and lab.distribute("jump", "gpu", "claude", check=True).count("已有同版文件并已核验") == 3)
    shutil.copy(lab.work / "c5b95ab.json", record)
    out = lab.admin("check", rc=1, answers=[(LOOKED, "n")])
    verify("what c5b95ab has put on record before its installation does not say when anything was started: that is said, and nothing is claimed",
           "和安装前记下的相同" in out and "旧记录未保存启动信息，无法判断，状态未知" in out and "没有重新开机，" not in out and record.exists())
    out = lab.admin("check", rc=1, answers=[(LOOKED, "y")])
    verify("   until the administrator has looked", not record.exists() and out.count("没有警告") == 3)
    lab.keep("upgraded")


def scenario_evidence(lab):
    """The daily check when programs were changed or cannot do their work; and connections that were made just after a key was changed."""
    lab.begin("upgraded")
    # the kernel keeps 15 bytes of the name of a program, here the last one is half a character; ss prints it as it is
    for v in (lab.jump, lab.gpu):
        v.run("systemd-run -q --unit=cut-name python3 -c " + shlex.quote(
            "import ctypes, socket, time; ctypes.CDLL(None).prctl(15, '資料處理一二'.encode()[:14], 0, 0, 0)\n"
            "a = socket.create_server(('127.0.0.1', 0)); b = socket.create_connection(a.getsockname()); c = a.accept(); time.sleep(9000)"))
        time.sleep(1)
        verify(f"ss on the {v.name} names a program whose name ends in the middle of a character: nothing below is said to have failed because of it",
               v.run("ss -Htnp state established | iconv -f utf-8 -t utf-8 > /dev/null 2>&1; echo $?").strip() == "1")
    # each of the programs leaves a line when it runs, and says from where: a login, or the machine's own timer
    programs = {"vm-firewall.sh": (lab.gpu, "/srv/tp-vm", "GPU 服务器"), "tp-vm-check.py": (lab.gpu, "/srv/tp-vm", "GPU 服务器"),
                "firewall.sh": (lab.vm, "/srv/tp-gpu/build", "VM"), "check-containers.py": (lab.vm, "/srv/tp-gpu/build", "VM")}
    for pair in (("vm-firewall.sh", "firewall.sh"), ("tp-vm-check.py", "check-containers.py")):
        for name in pair:
            v, d, _ = programs[name]
            line = (f"echo \"{name} $(tr '\\n' ' ' < /proc/self/cgroup)\" 2>/dev/null >> /root/ran || :" if name.endswith(".sh") else
                    f"import os; os.access('/root', 2) and open('/root/ran', 'a').write('{name} ' + open('/proc/self/cgroup').read())")
            v.run(f"cp -p {d}/{name} /var/tmp/good; head -1 /var/tmp/good > {d}/{name}; cat >> {d}/{name}; tail -n +2 /var/tmp/good >> {d}/{name}",
                  input=line + "\n")
        out = lab.admin("check", rc=1)
        print(out)
        for name in pair:
            v, d, what = programs[name]
            by_tool = v.run("grep -c /session- /root/ran", rc=None).strip()
            verify(f"{name} on the {v.name} is another one: started 0 times by the check, and reported; the other servers are checked",
                   by_tool in ("0", "") and re.search(rf"！ *{what} +要处理的\n(?: +.*\n)*? +这些检查没有通过，或没有执行成：\n"
                                                      rf" +│ .*{d}/{name}.*（{name} 和这一版不同，没有执行它，状态未知）\n", out)
                   and re.search(r"✓ 跳板机 +没有警告", out) and re.search(r"✓ Claude 服务器 +没有警告", out), by_tool)
            v.run(f"cd {d} && {'sh' if name.endswith('.sh') else 'python3 -I'} {name} {dict(zip(programs, ('status', 'guard', 'status', '')))[name]}", rc=None)
            found = v.run("cat /root/ran; rm /root/ran")
            verify(f"   started by hand it does leave its line; so did the machine's own timer: {found.count('.service')} times", "/session-" in found, found)
            v.run(f"cp -p /var/tmp/good {d}/{name}")

    # a check that cannot do its work, with nothing on record from before the installation
    lab.gpu.run("mv /usr/bin/virsh /usr/local/lib/virsh; cat > /usr/bin/virsh; chmod 755 /usr/bin/virsh", input=(
        "#!/bin/sh\nif [ -e /run/virsh-kills ] && tr '\\0' ' ' < /proc/$PPID/cmdline | grep -q 'tp-vm-check.py guard' &&\n"
        "   grep -q /session- /proc/self/cgroup; then\n  rm /run/virsh-kills; kill -9 $PPID\nfi\nexec /usr/local/lib/virsh \"$@\"\n"))
    lab.gpu.run("touch /run/virsh-kills")
    lab.vm.run("touch /run/docker-kills")
    out = lab.admin("check", rc=1)
    print(out)
    verify("both checks are killed the first time, without a word, and would be well the second time: that is not passed over", all(re.search(
        rf"！ *{what} +要处理的\n(?: +.*\n)*? +这些检查没有通过，或没有执行成：\n +│ .*{name}.*（结束码 137，没有说明原因，状态未知）\n", out)
        for name, what in (("tp-vm-check.py", "GPU 服务器"), ("check-containers.py", "VM"))) and out.count("没有警告") == 2
        and lab.gpu.run("ls /run/virsh-kills", rc=None) + lab.vm.run("ls /run/docker-kills", rc=None) == "")
    lab.gpu.run("mv /usr/bin/wg /root/wg")
    lab.vm.run("echo '^ps --format' > /run/docker-fails")
    out = lab.admin("check", rc=1)
    lab.gpu.run("mv /root/wg /usr/bin/wg")
    verify("wg and docker ps do not answer: which command, on which machine, and that nothing is known", not (lab.conf / "before.json").exists() and re.search(
        r"！ *GPU 服务器 +要处理的\n(?: +.*\n)*? +没有读到 WireGuard 现在是怎样，状态未知。没有执行成功的是：\n +│ wg show all allowed-ips（没有这个命令）\n", out) and re.search(
        r"！ *VM +要处理的\n(?: +.*\n)*? +没有读到容器现在是怎样，状态未知。没有执行成功的是：\n +│ docker ps .*Cannot connect to the Docker daemon", out)
        and out.count("没有警告") == 2)

    # a colleague comes over; the VM has the new key, but Docker does not answer when the old connections should be ended
    for name in ("one", "two"):
        lab.hold(name)
        lab.gpu.run(lab.switch(name, "cp /usr/bin/sleep /workspace/sshd-monitor; (nohup setsid /workspace/sshd-monitor 7000 > /dev/null 2>&1 < /dev/null &)",
                               lab.OVER.format(f"/root/shared-{name}")))
    lab.vm.run("echo '^top .*pid,comm' > /run/docker-fails")
    one, two, code = lab.kept("one"), lab.kept("two"), lab.usercode("one")
    out = lab.admin("add", rc=1, answers=[("  > ", code), START, REPLACE])
    verify("the key is changed, but nobody can see which connections are open: they are, that is said, and no access code is given", not lab.old_way("one")
           and lab.open_ways("one") == lab.ALL_WAYS and "没有确认 one 换金钥以前登录的连接都断开了" in out and "TPGPU1-ACCESS" not in out)
    lab.vm.run("rm /run/docker-fails")

    def come(name):
        """With the new key, one and three seconds after the list of keys was written. When they were seen to begin is returned."""
        n = ("one", "two").index(name) + 1
        lab.gpu.run(f"umask 077; cat > /root/{name}-new", input=lab.claude.run(f"cat /home/{name}/.ssh/tp_gpu_ed25519"))
        ask = lab.switch(name, "exec sleep 7000", "-o ControlPath=none").replace(f"/root/{name}-old", f"/root/{name}-new")
        lab.vm.run(f"touch /srv/tp-gpu/user{n}/keys/authorized_keys")
        lab.gpu.run(f"systemctl stop {name}-1 {name}-3 2>/dev/null; systemctl reset-failed {name}-1 {name}-3 2>/dev/null; for s in 1 3; do "
                    f"systemd-run -q --unit={name}-$s /bin/sh -c {shlex.quote('sleep $0; exec ' + ask)} $s; done; sleep 12")
        return lab.vm.run("python3 -c " + shlex.quote(
            f"import os, time; t = os.stat('/srv/tp-gpu/user{n}/keys/authorized_keys').st_mtime; b = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)\n"
            f"for p in os.popen('docker top tp-gpu-user{n} -eo pid').read().split()[1:]:\n"
            "    s = open(f'/proc/{p}/stat').read(); at = b + int(s.rpartition(')')[2].split()[19]) / os.sysconf('SC_CLK_TCK') - t\n"
            "    if at > 0 and s.split('(')[1].startswith('sshd)'): print(f'{at:.1f}')")).split()

    def there(name):
        return lab.gpu.run(f"systemctl is-active {name}-1 {name}-3", rc=None).split() == ["active"] * 2
    began = come("one")
    verify(f"the colleague logs in with the new key, just after the change ({', '.join(began)} seconds)", there("one"))
    out = lab.admin("add", answers=[("  > ", code), START])
    lab.use("one", out)
    verify(f"the same code once more: what was open with the old key ends, also the shared connection; who came with the new one stays ({lab.took:.0f} s)",
           lab.open_ways("one") == [] and there("one") and not lab.old_way("one") and "换金钥以前登录的连接都断开了" in out)
    program = "pgrep -fx '/workspace/sshd-monitor 7000' | wc -l"
    verify("   the container, its files, the background job and a program called sshd-monitor are as they were; the other colleague was not interrupted",
           lab.kept("one") == one and lab.job("one") and lab.vm.run(program).strip() == "2" and lab.open_ways("two") == lab.ALL_WAYS and lab.kept("two") == two)
    lab.stay("one")
    for _ in range(2):
        out = lab.admin("add", answers=[("  > ", code), START])
        verify("the same code again: only the access code is given, nobody is cut off",
               "断开" not in out and there("one") and lab.stays("one") and lab.kept("one") == one)

    # the list of her keys is gone; the jump cannot read with which key she is logged in there
    path = "/srv/tp-gpu/user1/keys/authorized_keys"
    good = lab.vm.run(f"cat {path}; rm {path}")
    out = lab.admin("add", rc=1, answers=[("  > ", code), START, (r"看不出是哪一把金钥的 \d+ 条，也一起断开？(?s:.*)\[y/N\]：", "n")])
    verify("the list of keys in the VM is gone, and the same code comes again: the list is written again, whoever is logged in is asked about and stays",
           lab.vm.run(f"cat {path}") == good and "TPGPU1-ACCESS" in out and "authorized_keys 不见了或被改过" in out and "用别的金钥" not in out
           and there("one") and lab.stays("one") and lab.works("one") and lab.kept("one") == one)
    lab.jump.run("mv /usr/bin/journalctl /root/journalctl; ln -s /bin/false /usr/bin/journalctl")
    out, gone = lab.admin("check", rc=1), lab.admin("remove", "nobody", rc=1, answers=[(r"名称没有打错？选 y，.*\[y/N\]：", "y")])
    lab.jump.run("rm /usr/bin/journalctl; mv /root/journalctl /usr/bin/journalctl")
    said = r"\n +│ journalctl -b -o json .*（结束码 1，没有说明原因，状态未知）"
    verify("the jump cannot read its journal: check says so, and nobody is called removed", re.search(
        r"！ *跳板机 +要处理的\n(?: +.*\n)*? +脚本有命令没有执行成功，它们要看的状态未知.*：" + said, out)
        and re.search("跳板机没有确认 nobody 完全撤销了.*：" + said, gone) and "查过了" not in gone)
    verify("   it answers again: nobody of that name", "本来就没有 nobody" in lab.admin("remove", "nobody", answers=[(r"名称没有打错？选 y，.*\[y/N\]：", "y")]))

    # by hand, with the packs' own menus
    lab.claude.run("id two >/dev/null 2>&1 || useradd -m -s /bin/bash two")
    code = lab.usercode("two")
    lab.role(lab.vm, KITS["vm"], "1", lab.code(lab.role(lab.jump, KITS["jump"], "1", code, ""), "APPLY"), "y", "")
    began = come("two")
    verify(f"another key is changed by hand; the old connections stay open, new ones are made ({', '.join(began)} seconds after it)", not lab.old_way("two")
           and lab.open_ways("two") == lab.ALL_WAYS and there("two"))
    out = lab.admin("add", answers=[("  > ", code), START])
    lab.use("two", out)
    verify("the tool takes over: the old ones end, the new ones stay; container, files and job are as they were; the first colleague was not interrupted",
           "条开着的连接，是用别的金钥登录的" in out and lab.open_ways("two") == [] and there("two") and lab.kept("two") == two and lab.job("two")
           and lab.vm.run(program).strip() == "2" and there("one") and lab.stays("one") and lab.works("two"))
    out = lab.admin("check", rc=1)
    verify("check is content with all of it", out.count("没有警告") == 3 and "还没有开通" not in out)

    # the jump has put away its old journal: nothing tells any more with which key those came who logged in before the list of keys was last changed
    lab.claude.run("systemd-run -q --unit=idle-one --uid=one --setenv=HOME=/home/one /usr/bin/ssh -F /home/one/.ssh/tp-gpu.conf -o BatchMode=yes "
                   "-o ControlPath=none -N tp-hop1; sleep 4; systemctl is-active idle-one")
    lab.jump.run("f=/etc/ssh/tp-relay/authorized_keys; chmod --reference=$f $f; journalctl --rotate --vacuum-time=1s 2>&1")
    came, who = r"\n +│ 从 [\d.]+:\d+ 连来的登录（PID \d+）", (r"名称没有打错？选 y，.*\[y/N\]：", "y")
    out, gone = lab.admin("check", rc=1), lab.admin("remove", "nobody", rc=1, answers=[who])
    print(out, gone)
    verify("there is no record any more of the logins on the jump: check says that nobody can tell their keys, and whose entry each of them uses", re.search(
        r"！ *跳板机 +要处理的\n(?: +.*\n)*? +有开着的用户登录，不知道是用哪一把金钥登录的，状态未知.*：" + came, out)
        and len(re.findall(came + "，连着 one 的入口\n", out)) >= 1 and len(re.findall(came + "\n", out)) == 1)
    verify("   nobody is called removed: they may be from the time before the entries were given to those two", re.search(
        "跳板机没有确认 nobody 完全撤销了.*可能是他的.*：" + came, gone) and sorted(re.findall(came + ".*", gone)) == sorted(re.findall(came + ".*", out))
        and "查过了" not in gone and lab.stays("one"))
    lab.claude.run("systemctl stop stay-one idle-one; pkill -x -u one ssh; pkill -x -u two ssh; sleep 2", rc=None)
    lab.stay("one")
    time.sleep(5)
    out = lab.admin("check", rc=1)
    verify("   they have connected again, with the keys that are on the list now: nothing is unknown", lab.stays("one") and lab.works("two")
           and out.count("没有警告") == 3)
    nothing_leaked(lab)


def scenario_rotated(lab):
    """The key was changed by hand, and add takes over. Between its two looks at the connections the record of the logins is put away. Later it looks
    three times, and what it knows about somebody after the second look still counts at the third."""
    lab.begin("upgraded")
    for name in ("one", "two"):
        lab.hold(name)
    one, two, code, on_record = lab.kept("one"), lab.kept("two"), lab.usercode("one"), []
    lab.role(lab.vm, KITS["vm"], "1", lab.code(lab.role(lab.jump, KITS["jump"], "1", code, ""), "APPLY"), "y", "")
    verify("another key is changed by hand; the old one opens nothing any more, but the connections that were open go on", not lab.old_way("one")
           and lab.open_ways("one") == lab.ALL_WAYS)
    count = "docker logs --timestamps tp-gpu-user1 2>&1 | grep -c 'Accepted publickey'"

    def rotate(answer="y"):
        """Docker itself throws the oldest file of the record away when there are more than five of 20 MB: the container writes that much. The stand-in
        shows what the VM's journal has, and that is put away."""
        on_record.append(lab.vm.run(count, rc=None).strip())
        began = time.time()
        lab.vm.run("docker exec tp-gpu-user1 sh -c 'yes \"$(head -c 8000 /dev/zero | tr \"\\0\" x)\" | head -c 125000000 > /proc/1/fd/2'" if lab.engine else
                   "journalctl --rotate --vacuum-time=1s 2>&1", timeout=1200)
        on_record.append(lab.vm.run(count, rc=None).strip())
        print(f"   {on_record[-2]} logins were on record, {on_record[-1]} are now ({time.time() - began:.0f} s)")
        return answer
    out = lab.admin("add", answers=[("  > ", code), (START[0], rotate)], silence=1200)
    print(out)
    verify("the tool has seen which connections are old, and then there is no record of them any more: every one of them ends, and nothing is asked",
           int(on_record[0]) >= 2 and on_record[1] == "0" and "2 条开着的连接，是用别的金钥登录的" in out and lab.open_ways("one") == []
           and "换金钥以前登录的连接都断开了，旧的金钥进不来" in out and "状态未知" not in out and not lab.old_way("one"))
    lab.use("one", out)
    verify("   the container, its files and the background job are as they were; the other colleague was not interrupted; the new way works",
           lab.kept("one") == one and lab.job("one") and lab.open_ways("two") == lab.ALL_WAYS and lab.kept("two") == two and lab.works("one"))
    # a session that is known to be good, and one that nobody can attribute any more: it begins while the record cannot be read
    lab.stay("one")
    time.sleep(5)

    def meanwhile():
        lab.gpu.run(f"umask 077; cat > /root/one-old", input=lab.claude.run("cat /home/one/.ssh/tp_gpu_ed25519"))
        lab.gpu.run(f"systemd-run -q --unit=late-one {lab.switch('one', 'exec sleep 7000', '-o ControlPath=none')}; sleep 12")
        lab.vm.run("echo '^logs ' > /run/docker-fails")
        return "y"
    ask = r"看不出是哪一把金钥的 1 条，也一起断开？(?s:.*?)\[y/N\]："
    out = lab.admin("add", rc=1, answers=[("  > ", code), (START[0], meanwhile), (ask, "n")])
    print(out)
    late = lab.gpu.run("systemctl is-active late-one", rc=None).strip()
    verify("somebody comes between the two looks, and Docker does not hand out the record any more: that one is asked about before he gets a way in",
           out.index("也一起断开") < out.index("3/3") < out.index("TPGPU1-ACCESS") and "开始以前没有说过这几条，所以先不开通" in out and late == "active"
           and lab.stays("one") and "照你选的，留着 1 条" in out and "已经进不了" not in out)
    lab.vm.run("rm /run/docker-fails")
    out = lab.admin("add", answers=[("  > ", code), START])
    verify("   Docker answers again: they came with the present key. Nothing is asked, and nobody is cut off", "断开" not in out
           and "看不出" not in out and lab.gpu.run("systemctl is-active late-one", rc=None).strip() == "active" and lab.stays("one"))
    finger = re.search(r"指纹 +(SHA256:\S+)", out)[1]

    def sshd():
        return {x[0] for x in lab.processes(1, "pid,comm") if x[1] == "sshd"}

    def two_come():
        """Nobody but these two is connected: one from the Claude server, and a few seconds later one from the GPU server (it stands for a second place).
        Both have the present key. The list of keys gets a time one second before the later one: with the record of his login he can be told,
        without it not; the earlier one never. For now Docker neither shows the earlier one nor hands out the record."""
        lab.claude.run("systemctl stop stay-one", rc=None)
        lab.gpu.run("systemctl stop late-one; systemctl reset-failed late-one", rc=None)
        lab.vm.run("docker top tp-gpu-user1 -eo pid,comm | awk '$2 == \"sshd\" {print $1}' | sort -n | tail -n +2 | xargs -r kill; sleep 3")
        found = []
        for come in (lambda: lab.stay("one"), lambda: lab.gpu.run(
                f"systemd-run -q --unit=late-one {lab.switch('one', 'exec sleep 7000', '-o ControlPath=none')}")):
            before, logins, end = sshd(), lab.vm.run(count, rc=None), time.time() + 90
            come()
            while lab.vm.run(count, rc=None) == logins:
                assert time.time() < end, "nobody has logged in"
                time.sleep(1)
            time.sleep(4)
            found.append(sorted(sshd() - before))
        lab.vm.run("cat > /run/time.py; python3 -I /run/time.py " + " ".join(found[1]), input=(
            "import os, sys, time\n"
            "began = min(int(open(f'/proc/{x}/stat').read().rpartition(')')[2].split()[19]) for x in sys.argv[1:]) / os.sysconf('SC_CLK_TCK')\n"
            "written = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME) + began - 1\n"
            "os.utime('/srv/tp-gpu/user1/keys/authorized_keys', (written, written))\n"))
        lab.vm.run(f"echo '^logs ' > /run/docker-fails; echo {' '.join(found[0])} > /run/docker-hides")

    def second():
        lab.vm.run("rm /run/docker-fails /run/docker-hides")
        return "y"
    before = lab.kept("one")
    for what, ours, answers, rc in (("the administrator gives up everybody who cannot be told", False, [(ask, "y"), (ask, rotate)], 0),
                                    ("the tool itself had changed the key and broke off, so it asks about the other one only, and he may stay", True,
                                     [(ask, lambda: rotate("n"))], 1)):
        two_come()
        if ours:
            (lab.conf / "unfinished.json").write_text(json.dumps({"close": {"one": finger}}))
        out = lab.admin("add", rc=rc, answers=[("  > ", code), (START[0], second), *answers], silence=1200)
        print(out)
        late = lab.gpu.run("systemctl is-active late-one", rc=None).strip()
        verify("three looks: nobody can tell about one; then he is on record with the present key, and another one is there; then the record is put away. "
               f"This time {what}: he was seen with the present key, and is not cut off", late == "active" and int(on_record[-2]) >= 2 and on_record[-1] == "0"
               and "开始前看不出来的 1 条，现在看得出是用这一把金钥登录的，留着" in out, (late, on_record))
        verify("   the other one " + ("ends, and only that one" if rc == 0 else "stays, and is the only one that is unknown at the end"),
               lab.stays("one") == bool(rc) and ("看不出是用哪一把金钥登录的 1 条连接断开了" in out and "照你选的" not in out if rc == 0 else
                    "照你选的，留着 1 条看不出是用哪一把金钥登录的" in out and "条连接断开了" not in out))
    verify("   the container, its files and the background job are as they were, the other colleague was not interrupted, and the way in works",
           lab.kept("one") == before and lab.job("one") and lab.open_ways("two") == lab.ALL_WAYS and lab.works("one"))
    nothing_leaked(lab)


def scenario_records(lab):
    """The record of a machine is damaged or gone: from the start, or just when its script has checked everything and the tool reads the state at last."""
    lab.begin("upgraded")
    usual, running = lab.admin("check", rc=None).count("没有警告"), "run by the administrator with tp-admin.p[y]"
    path, log = "/var/lib/tp-gpu-setup/{}.json".format, "stat -c %s /var/log/tp-gpu-setup.log"
    verify("before anything is damaged the jump, the Claude server and the VM are well", usual >= 3)
    # the same record without one entry, ready to be put in its place in one step
    lab.jump.run("python3 -I -c \"import json; d = json.load(open('" + path("jump") + "')); d.pop('tunnel'); print(json.dumps(d))\" > /root/lacking")

    def afterwards(v, role, spoil):
        """Do this on the machine as soon as the script has ended that the check has started there."""
        script = (f"until pgrep -f '{running}' > /dev/null; do sleep .2; done; while pgrep -f '{running}' > /dev/null; do sleep .05; done; "
                  f"cp -a {path(role)} /root/good; {spoil}")
        v.run(f"rm -rf /root/good; systemctl reset-failed spoil 2>/dev/null; systemd-run -q --unit=spoil sh -c {shlex.quote(script)}")
    for v, role, name, spoil, why, lost in (
            (lab.jump, "jump", "跳板机", ": > {0}", "是空的", "装好的地址和设置是不是相同"),
            (lab.jump, "jump", "跳板机", "cp /root/lacking {0}.new; mv -T {0}.new {0}", "记着做完了，里面却没有 tunnel 这一项", "装好的地址和设置是不是相同"),
            (lab.vm, "vm", "VM", "ln -s /root {0}.new; mv -T {0}.new {0}", "读不到：Is a directory", "设定步骤有没有做完")):      # a folder, in one step
        afterwards(v, role, spoil.format(path(role)))
        out = lab.admin("check", rc=1)
        print(out)
        v.run(f"rm -rf {path(role)}; cp -a /root/good {path(role)}")
        verify(f"the script on the {v.name} finds nothing wrong, and then its record cannot be used ({why}): which file, and what was not compared; the "
               "others are checked", re.search(rf"！ *{name} +要处理的\n(?: +.*\n)*? +设定脚本的进度记录不能用，所以没有核对{lost}，状态未知。.*\n +│ {path(role)}（{why}）\n", out)
               and out.count("没有警告") == usual - 1 and ("登记没有核对，状态未知" in out) == (role == "jump"))
    lab.jump.run(f"mv {path('jump')} /root/good; cp /root/lacking {path('jump')}")
    look = f"sha256sum {path('jump')}; {log}"
    before = lab.jump.run(look)
    for args in (("setup", "--check-only"), ("setup",), ("check",)):
        out = lab.admin(*args, rc=1)
        print(out)
        verify(f"that of the jump has no tunnel from the start, {' '.join(args)}: the exit code is 1, with the file, the reason and what to do. The script is "
               "not started, and nothing is written", re.search(rf"把它改名成 jump\.json\.bad，执行 setup 从头设定这一台.*\n(?: +.*\n)*? +│ {path('jump')}"
                                                                 "（记着做完了，里面却没有 tunnel 这一项）\n", out)
               and ("预检没有通过，没有改任何东西" in out) == (args[0] == "setup") and "预检通过" not in out and "开始？" not in out and lab.jump.run(look) == before)
    lab.jump.run(f"cp -a /root/good {path('jump')}.new; mv -T {path('jump')}.new {path('jump')}")
    verify("   it is back: setup --check-only passes again", "预检通过，没有改任何东西" in lab.admin("setup", "--check-only"))
    before = [v.run(f"mv {path(role)} /root/good; {spoil.format(path(role))}; {log}") for v, role, spoil in (
        (lab.claude, "claude", ":"), (lab.gpu, "gpu", "head -c 40 /root/good > {0}"))]
    out = lab.admin("check", rc=1)
    print(out)
    now = [v.run(f"{log}; ls -l {path(role)} 2>/dev/null | wc -l; rm -f {path(role)}; mv /root/good {path(role)}").split() for v, role in (
        (lab.claude, "claude"), (lab.gpu, "gpu"))]
    verify("the record of the Claude server is gone, that of the GPU server is cut off: both are named. Their scripts do not start, no new record is written",
           re.search(rf"✗ Claude 服务器没有设定脚本的进度记录。.*已经在用、没有重装过的：先登录那台查明，有备份就放回去.*\n(?: +.*\n)*? +│ {path('claude')}（没有这个文件）", out)
           and re.search(rf"✗ GPU 服务器设定脚本的进度记录不能用。先登录那台查明，有备份就放回去.*\n(?: +.*\n)*? +│ {path('gpu')}（格式不对", out)
           and [x[0] for x in now] == [x.strip() for x in before] and [x[1] for x in now] == ["0", "1"])
    verify("all of them are back: as before", lab.admin("check", rc=None).count("没有警告") == usual)
    users, code = "/srv/tp-gpu/users.json", lab.usercode("one")
    look = f"sha256sum {users} /srv/tp-gpu/build/compose.yaml {path('vm')}; {log}"
    before = lab.vm.run(look)

    def meanwhile():
        lab.vm.run(f"mv {users} /root/good")
        return "y"
    out = lab.admin("add", rc=1, answers=[("  > ", code), (START[0], meanwhile)])
    print(out)
    now = lab.vm.run(f"ls {users} 2>/dev/null | wc -l; mv /root/good {users}; {look}").split("\n", 1)
    verify("the VM's register goes while the administrator compares the fingerprint: its script is not started any more, and nothing is written there",
           re.search(rf"不能当成没有用户.*\n +│ {users}（没有这个文件）\n", out) and "TPGPU1-ACCESS" not in out and now == ["0", before])
    lab.use("one", lab.admin("add", answers=[("  > ", code), START, REPLACE]))
    verify("   it is back: the same add goes through, and the colleague works", lab.works("one") and lab.admin("check", rc=None).count("没有警告") == usual)
    nothing_leaked(lab)


def main():
    global TOOL, LAB
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("tool", type=Path)
    p.add_argument("--noble", type=Path, required=True)
    p.add_argument("--jammy", type=Path, required=True)
    p.add_argument("--old", type=Path, required=True)
    p.add_argument("--swap", action="store_true")
    p.add_argument("--engine", action="store_true")
    p.add_argument("--qemu", type=Path)
    p.add_argument("--work", type=Path)
    p.add_argument("--port", type=int, default=22700)
    p.add_argument("--memory", type=int, default=1024)
    p.add_argument("scenario", nargs="*")
    args = p.parse_intermixed_args()
    TOOL, names, Machine.memory = args.tool.resolve(), args.scenario or list(SCENARIOS), args.memory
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
    LAB = Lab(work, args.port, images, args.old.resolve(), args.engine)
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
