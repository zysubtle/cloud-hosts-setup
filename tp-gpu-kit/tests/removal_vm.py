#!/usr/bin/env python3
"""跳板機移除同事：在真的 Ubuntu 虛擬機器上演練（只用直連，沒有 Switch）。

兩台虛擬機器：jump 是跳板機；peer 扮演 GPU 伺服器（直連、每位同事的容器），和另一個網路命名空間裡的 Claude Code 伺服器（有自己的 IP）。
Real: the kernel, systemd, journald and OpenSSH of an official Ubuntu cloud image, the jump, GPU and Claude role packs from
packages/ (run as root through their menus), install-tp.py as each colleague, the direct connection, reboots and power cuts.
Not real: the containers are an sshd with the container's settings (no Docker, no GPU), the GRANT code is made with the
kit's own functions instead of by the VM role, and both machines run on this computer. The checks are those of the
on-site script removal_onsite.py.

  removal_vm.py --image noble-server-cloudimg-amd64.img [--qemu DIR] [--work DIR] [--port 22600] [--older ZIP] [scenario ...]

--image  官方 Ubuntu 22.04 或 24.04 的 amd64 cloud image（先核對它的簽章和 SHA-256）；只讀取，不會改它。
--qemu   沒有安裝 QEMU 時，解開 qemu-system-x86、qemu-utils、genisoimage 等套件的資料夾。
--older  以前發行的跳板包（tp-jump.zip，例如 R2.3.4 發行裡的）：多演練一個場景 older，看它留下的東西找不找得到。
--work   放虛擬機器的資料夾。給了就留著虛擬機器，下次用同一個資料夾會直接接著用；沒有給就用暫存的，做完就刪。
不需要 root，也不改這台電腦的設定；沒有 KVM 時用軟體模擬，建立約 5 分鐘，每個場景 1 到 3 分鐘。
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
KIT = Path(__file__).resolve().parents[1]
JUMP, GPU, CLAUDE = "100.64.3.20", "100.64.2.7", "100.64.1.7"
PEOPLE = {"alice": 1, "bob": 2}         # alice 是要移除的，bob 是留下的
A, B = 24222, 24223
ONSITE = "/opt/check/removal_onsite.py"
OPTIONS = ["-F", "none", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "StrictHostKeyChecking=no",
           "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
           "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=4"]
QEMU = {"root": None, "env": dict(os.environ)}


def verify(name, result, detail=""):
    if not result:
        raise AssertionError(f"{name}\n{detail}")
    print("OK", name, flush=True)


def tool(*names):
    """QEMU 的程式：--qemu 的資料夾裡的，或這台安裝好的。"""
    for n in names:
        path = QEMU["root"]/"usr/bin"/n if QEMU["root"] else shutil.which(n)
        if path and os.path.exists(path):
            return str(path)
    sys.exit(f"找不到 {'、'.join(names)}：安裝 qemu-system-x86、qemu-utils、genisoimage，或用 --qemu 指定解開的套件")


class VM:
    def __init__(self, work, name, addr, port, lan):
        self.name, self.d, self.addr, self.port, self.lan, self.key = name, work/name, addr, port, lan, work/"control"
        self.mac = f"52:54:00:64:00:{int(addr.split('.')[3]):02x}"

    def create(self, image):
        self.d.mkdir()
        subprocess.run([tool("qemu-img"), "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", image, self.d/"disk.qcow2", "12G"],
                       check=True, env=QEMU["env"])
        quiet = "snapd.service snapd.socket snapd.seeded.service unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer " \
                "motd-news.timer fwupd-refresh.timer man-db.timer multipathd.service multipathd.socket ModemManager.service"
        (self.d/"meta-data").write_text(f"instance-id: {self.name}\nlocal-hostname: {self.name}\n")
        (self.d/"network-config").write_text(json.dumps({"version": 2, "ethernets": {
            "ctl": {"match": {"macaddress": "52:54:00:00:00:01"}, "dhcp4": True},
            "lan": {"match": {"macaddress": self.mac}, "set-name": "lan0", "addresses": [self.addr + "/10"]}}}))
        (self.d/"user-data").write_text("#cloud-config\n" + json.dumps({
            "users": [{"name": "admin1", "shell": "/bin/bash", "sudo": "ALL=(ALL) NOPASSWD:ALL",
                       "ssh_authorized_keys": [Path(f"{self.key}.pub").read_text().strip()]}],
            "ssh_pwauth": False, "package_update": False, "package_upgrade": False,
            "bootcmd": [f"systemctl mask --now {quiet} || true"]}))
        subprocess.run([tool("genisoimage", "mkisofs"), "-quiet", "-output", self.d/"seed.iso", "-volid", "cidata", "-joliet", "-rock",
                        *(self.d/x for x in ("user-data", "meta-data", "network-config"))], check=True, env=QEMU["env"])

    def start(self):
        firmware = [x for d in ("qemu", "seabios", "../lib/ipxe/qemu") if QEMU["root"] for x in ("-L", QEMU["root"]/"usr/share"/d)]
        cmd = [tool("qemu-system-x86_64"), *firmware, "-machine", "q35", "-accel", "kvm", "-accel", "tcg,thread=multi", "-cpu", "max",
               "-smp", 3, "-m", 1536, "-display", "none", "-no-user-config", "-serial", f"file:{self.d}/console.log",
               "-monitor", f"unix:{self.d}/monitor,server,nowait", "-drive", f"file={self.d}/disk.qcow2,if=virtio,cache=unsafe",
               "-drive", f"file={self.d}/seed.iso,if=virtio,format=raw,readonly=on",
               "-netdev", f"user,id=ctl,hostfwd=tcp:127.0.0.1:{self.port}-:22", "-device", "virtio-net-pci,netdev=ctl,mac=52:54:00:00:00:01,romfile=",
               "-netdev", f"socket,id=lan,{self.lan}", "-device", f"virtio-net-pci,netdev=lan,mac={self.mac},romfile=",
               "-device", "virtio-rng-pci", "-pidfile", self.d/"pid"]
        with (self.d/"qemu.log").open("a") as f:
            subprocess.Popen([str(x) for x in cmd], env=QEMU["env"], stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True)

    def monitor(self, command):
        """QEMU 的控制臺：暫停、存檔、斷電（system_reset 不通知裡面的系統，沒有寫進磁碟的都會不見）。"""
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(str(self.d/"monitor"))
            s.settimeout(120)

            def answer():
                text = b""
                while not text.endswith(b"(qemu) "):
                    text += s.recv(65536)
                return text.decode(errors="replace")
            answer()
            s.sendall(command.encode() + b"\n")
            text = answer()
        if "Error" in text:
            raise RuntimeError(f"{self.name}: {command}: {text}")

    def ssh(self, *more):
        return ["ssh", *OPTIONS, "-p", str(self.port), "-i", str(self.key), *more, "admin1@127.0.0.1"]

    def run(self, cmd, input=None, rc=0, timeout=300):
        """以 root 執行，都經過同一條管理員的 SSH 連線。rc 是 None 時不管結束碼。"""
        shared = ["-o", "ControlMaster=auto", "-o", f"ControlPath={self.d}/ctl", "-o", "ControlPersist=900"]
        r = subprocess.run([*self.ssh(*shared), "sudo -n bash -c " + shlex.quote(cmd)], input=input or "", capture_output=True, text=True,
                           timeout=timeout)
        if rc is not None and r.returncode != rc:
            raise RuntimeError(f"{self.name}: {cmd[:160]} -> {r.returncode}\n{r.stdout[-2500:]}\n{r.stderr[-1500:]}")
        return r.stdout

    def put(self, src, dst):
        self.run(f"mkdir -p {os.path.dirname(dst)}")
        with open(src, "rb") as f:
            subprocess.run([*self.ssh(), f"sudo -n tee {dst} >/dev/null"], stdin=f, check=True, timeout=120)

    def disconnect(self):
        subprocess.run([*self.ssh("-o", f"ControlPath={self.d}/ctl"), "-O", "exit"], capture_output=True)

    def up(self, not_boot="", seconds=900):
        """等到系統開好（而且不是 not_boot 那一次開機），回傳這次開機的代號。"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                said = self.run("cat /proc/sys/kernel/random/boot_id; systemctl is-system-running", rc=None, timeout=60).split()
                if len(said) == 2 and said[0] != not_boot and said[1] in ("running", "degraded"):
                    return said[0]
            except subprocess.TimeoutExpired:
                pass
            time.sleep(3)
        raise RuntimeError(f"{self.name} 沒有開起來：{(self.d/'console.log').read_text(errors='replace')[-1500:]}")


# peer：容器的位址 172.31.251.2、容器的 sshd（和 container/sshd_config 相同的限制）、Claude Code 伺服器的命名空間
PEER = f'''set -eu
cat > /usr/local/sbin/lab-net <<'X'
#!/bin/sh
set -e
ip link add vmnet0 type dummy; ip addr add 172.31.251.2/24 dev vmnet0; ip link set vmnet0 up
ip netns add claude; ip link add link lan0 name mv0 type macvlan mode bridge; ip link set mv0 netns claude
ip -n claude link set lo up; ip -n claude addr add {CLAUDE}/10 dev mv0; ip -n claude link set mv0 up
X
chmod 755 /usr/local/sbin/lab-net; /usr/local/sbin/lab-net
for n in 1 2; do
  useradd -m -s /bin/bash dev$n; usermod -p '*' dev$n
  d=/srv/c$n; mkdir -p $d; ssh-keygen -q -t ed25519 -N '' -f $d/hostkey; : > $d/keys; chmod 644 $d/keys
  printf '%s\\n' "ListenAddress 172.31.251.2:$((2221+n))" "HostKey $d/hostkey" "PidFile $d/pid" "AuthorizedKeysFile $d/keys" \\
    "PasswordAuthentication no" "KbdInteractiveAuthentication no" "PermitRootLogin no" "UsePAM no" "MaxAuthTries 3" "DisableForwarding yes" \\
    "PrintMotd no" "ClientAliveInterval 60" "ClientAliveCountMax 3" "AllowUsers dev$n" > $d/conf
  systemd-run -q --unit=container$n /usr/sbin/sshd -D -e -f $d/conf
done
for u in {' '.join(PEOPLE)}; do useradd -m -s /bin/bash $u; done
'''


class Lab:
    """全新的一套：跳板機、GPU 伺服器、Claude Code 伺服器，兩位同事都開通了。"""

    def __init__(self, work, port, older=None):
        self.work, self.old = work, older
        self.jump = VM(work, "jump", JUMP, port, f"listen=127.0.0.1:{port + 10}")
        self.peer = VM(work, "peer", GPU, port + 1, f"connect=127.0.0.1:{port + 10}")
        self.both, self.children = (self.jump, self.peer), []
        spec = importlib.util.spec_from_file_location("kit", KIT/"claude-side.py")
        self.kit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.kit)

    def create(self, image):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.work/"control")], check=True)
        for v in self.both:
            v.create(image)
            v.start()
            time.sleep(1)
        for v in self.both:
            v.up()
        print(self.jump.run(". /etc/os-release; echo \"$PRETTY_NAME, $(systemctl --version | head -1), $(ssh -V 2>&1), Linux $(uname -r)\"").strip(), flush=True)

    def unpack(self, vm, role, pack=None):
        vm.put(pack or KIT/f"packages/tp-{role}.zip", f"/opt/{role}.zip")
        vm.run(f"rm -rf /opt/{role} && mkdir /opt/{role} && python3 -c 'import zipfile; zipfile.ZipFile(\"/opt/{role}.zip\").extractall(\"/opt/{role}\")'"
               f" && chown -R root:root /opt/{role} && chmod -R go-w /opt/{role}")

    def menu(self, *answers, kit="jump"):
        """跳板機的選單，照平常的方式執行：每個答案按一次 Enter。"""
        return self.jump.run(f"cd /opt/{kit}/tp-gpu-kit && python3 -I claude-side.py jump 2>&1", input="".join(a + "\n" for a in answers))

    def gpu_role(self, call, *answers):
        """GPU 角色的一個選單項目（整個選單要先裝好 VM，這裡沒有）。"""
        code = ("import importlib.util\nspec = importlib.util.spec_from_file_location('g', '/opt/gpu/tp-gpu-kit/gpu-side.py')\n"
                "g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)\n"
                f"g.prepare_env(); g.ROLE = g.STATE_NAME = 'gpu'; g.{call}(g.load_state())\n")
        return self.peer.run(f"python3 -I -c {shlex.quote(code)} 2>&1", input="".join(a + "\n" for a in answers))

    def person(self, name, cmd, input=None, rc=0):
        """在 Claude Code 伺服器上，用這位同事的帳號執行。"""
        return self.peer.run(f"ip netns exec claude runuser -u {name} -- env -i HOME=/home/{name} USER={name} LOGNAME={name} SHELL=/bin/bash "
                             f"PATH=/usr/bin:/bin LANG=C.UTF-8 bash -c {shlex.quote(cmd)}", input=input, rc=rc)

    def code(self, text, kind):
        found = set(re.findall(rf"(?m)^TPGPU1-{kind}-\S+$", text))
        assert len(found) == 1, f"{kind}: {text[-1500:]}"
        return found.pop()

    def grant(self, name, user, n):
        """在跳板機登記 name（同事碼 user），回傳第 n 個容器給他用的開通碼。"""
        apply = self.kit.code_decode(self.code(self.menu("1", user, ""), "APPLY"), "APPLY")[1]
        hostkey = " ".join(self.peer.run(f"cat /srv/c{n}/hostkey.pub").split()[:2])
        return self.kit.code_encode("GRANT", dict(name=name, key=apply["key"], tunnel=apply["tunnel"], server="172.31.251.2", port=2221 + n,
                                                  hostkey=hostkey, user=f"dev{n}")), apply["key"]

    def enrol(self, name):
        n, install = PEOPLE[name], "python3 -I /opt/tp-gpu/install-tp.py 2>&1"
        grant, key = self.grant(name, self.code(self.person(name, install, f"{name}\n\n", rc=3), "USER"), n)
        self.peer.run(f"echo {shlex.quote(key)} > /srv/c{n}/keys")
        self.person(name, install, self.code(self.menu("2", grant, "y", ""), "ACCESS") + "\n")

    def build(self):
        self.peer.run(PEER)
        for vm, role in ((self.jump, "jump"), (self.peer, "gpu"), (self.peer, "claude")):
            self.unpack(vm, role)
        out = self.menu("1", CLAUDE, self.code(self.gpu_role("direct_begin", GPU), "DKEY"), JUMP, "", "y", JUMP, "", "y", "")
        self.gpu_role("direct_connect", self.code(out, "DIRECT"), "y")
        # 這一套的 GPU 和 Claude 角色在同一台：各用自己的狀態資料夾（正式環境不能同機）
        self.peer.run("mkdir -p /srv/claude-state && unshare -m sh -c 'mount --bind /srv/claude-state /var/lib/tp-gpu-setup && "
                      "cd /opt/claude/tp-gpu-kit && ip netns exec claude python3 -I claude-side.py claude 2>&1'", input=self.code(out, "SITE") + "\n\n")
        for name in PEOPLE:
            self.enrol(name)
        self.snapshot("save")

    def snapshot(self, what):
        """兩台一起存檔，或一起回到存檔的那一刻（連記憶體）。"""
        for v in self.both:
            v.disconnect()
        for step in ("stop", f"{what}vm ready", "cont"):
            for v in self.both:
                v.monitor(step)

    def begin(self):
        """場景的開頭：剛裝好的樣子，用現在這一版的跳板包；兩位同事和管理員都連著。"""
        self.end()
        self.snapshot("load")
        self.unpack(self.jump, "jump")
        for v in self.both:
            v.put(KIT/"tests/removal_onsite.py", ONSITE)
        hold = f"cd; nohup python3 -I {ONSITE} hold > hold.log 2>&1 < /dev/null &"
        for name in PEOPLE:
            self.person(name, hold)
        # alice 另外自己開一條不經過入口的登入：入口關了它也不會自己結束
        self.person("alice", "cd; nohup ssh -F .ssh/tp-gpu.conf -o ClearAllForwardings=no -N -L 5000:127.0.0.1:24222 tp-hop1 > idle.log 2>&1 < /dev/null &")
        # 管理員經直連登入 GPU 伺服器，一直開著
        proxy = shlex.join(self.jump.ssh("-W", "127.0.0.1:26022"))
        self.admin = subprocess.Popen(["ssh", *OPTIONS, "-i", str(self.jump.key), "-o", f"ProxyCommand={proxy}", "admin1@gpu-host",
                                       "while read -r m; do echo got-$m; done"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.children.append(self.admin)
        end = time.monotonic() + 120
        while not all("連著" in self.held(n) for n in PEOPLE) or "5000" not in self.peer.run("ip netns exec claude ss -Hltn"):
            assert time.monotonic() < end, [self.held(n) for n in PEOPLE]
            for name in PEOPLE:
                if "沒有連上" in self.held(name):      # 這台電腦太忙，虛擬機器剛恢復時會逾時：再連一次
                    self.person(name, hold)
            time.sleep(1)
        verify("alice、bob 和管理員都連著", self.admin_answers() and "都通過" in self.onsite("before"))

    def end(self):
        for p in self.children:
            p.kill()
            p.wait()
        self.children.clear()

    def held(self, name):
        return self.peer.run(f"cat /home/{name}/hold.log", rc=None)

    def admin_answers(self):
        self.said = getattr(self, "said", 0) + 1
        self.admin.stdin.write(f"{self.said}\n")
        return self.admin.stdout.readline() == f"got-{self.said}\n"

    def onsite(self, step, rc=0):
        return self.jump.run(f"python3 -I {ONSITE} {step} alice bob 2>&1", rc=rc)

    def alice_is_out(self):
        verify("alice 建立不了新的連線（跳板機拒絕她的金鑰）", "都通過" in self.person("alice", f"python3 -I {ONSITE} try no 2>&1"))

    def bob_connects(self):
        verify("bob 可以建立新的連線", "都通過" in self.person("bob", f"python3 -I {ONSITE} try yes 2>&1"))

    def alice_was_cut(self):
        end = time.monotonic() + 20
        while "連線已經中斷" not in self.held("alice") and time.monotonic() < end:
            time.sleep(1)
        verify("alice 原來的連線中斷了，閒著的那條登入也結束了", "連線已經中斷" in self.held("alice")
               and not self.peer.run("pgrep -u alice -x ssh", rc=None).strip(), self.held("alice"))

    def bob_never_noticed(self):
        self.peer.run("pkill -TERM -u bob -f 'removal_onsite.py hold'; sleep 2")
        text = self.held("bob")
        verify("bob 原來的連線從頭到尾沒有斷過", "通過  連線沒有中斷" in text and "已經中斷" not in text, text)

    def direct_is_back(self):
        end = time.monotonic() + 120
        while time.monotonic() < end:
            if self.jump.run("ss -Hltn 'sport = :26222'").strip():
                return
            time.sleep(2)
        raise AssertionError("直連沒有自己連回來")

    def reboot(self, power=False):
        """真的重新開機；power 是突然斷電：系統沒有機會把還沒寫的寫進磁碟。"""
        old = self.jump.run("cat /proc/sys/kernel/random/boot_id").strip()
        self.jump.disconnect()
        self.jump.monitor("system_reset") if power else self.jump.run("systemd-run -q --on-active=1 systemctl reboot")
        self.jump.disconnect()
        verify("跳板機斷電後重新開好了" if power else "跳板機重新開機好了", self.jump.up(old) != old)
        self.direct_is_back()

    def entry_state(self):
        return self.jump.run(f"systemctl is-active tp-entry@{A}.socket tp-entry@{A}.service", rc=None).split()

    def record(self):
        return json.loads(self.jump.run("cat /var/lib/tp-gpu-setup/jump.json"))["users"].get("alice")

    # ---- 場景 ----

    def steps(self):
        """正常移除，然後重新開機（要求的七個步驟）。"""
        self.begin()
        out = self.menu("3", "alice", "y", "")
        verify("移除 alice：四項結果都確認了", out.count("\n✓ ") >= 5 and "✓ 已完全移除 alice" in out and "\n！" not in out, out)
        verify("跳板機上逐項核對（授權、入口、連線、設定、bob、直連、管理員）", "都通過" in self.onsite("after"))
        self.alice_was_cut()
        self.alice_is_out()
        self.bob_connects()
        verify("管理員經直連登入 GPU 伺服器的連線沒有斷", self.admin_answers())
        self.bob_never_noticed()
        out = self.menu("3", "alice", "")
        verify("再移除一次：沒有要移除的，也沒有錯誤", "沒有要移除的" in out and "✗" not in out)
        verify("alice 的容器和檔案都沒有動", self.peer.run("systemctl is-active container1; ls -d /home/dev1").split() == ["active", "/home/dev1"])
        self.reboot()
        verify("重新開機以後逐項核對：權限沒有恢復", "都通過" in self.onsite("rebooted"))
        self.alice_is_out()
        self.bob_connects()

    def pending(self, what, out, auth=True):
        """沒有完全移除：說明了，記錄留著；bob 和管理員都沒有斷，alice 的連線照樣中斷。"""
        u = self.record()
        verify(f"{what}：照實說沒有完全移除，記錄和入口設定留著", "✗ alice 還沒有完全移除" in out and "已完全移除" not in out and u["removing"]["ports"] == [A]
               and self.jump.run(f"cat /etc/tp-entry/{A}.env"), out)
        keys = self.jump.run("cat /etc/ssh/tp-relay/authorized_keys")
        verify(f"{what}：{'授權照樣撤銷了' if auth else '明確說授權沒有撤銷'}", ("tp:alice" in keys) != auth
               and ("✓ 新連線的授權：已經撤銷" if auth else "！新連線的授權：沒有確認撤銷") in out, out)
        self.alice_was_cut()
        verify(f"{what}：bob 和管理員都沒有斷", "已經中斷" not in self.held("bob") and self.admin_answers())

    def finish(self):
        out = self.menu("3", "alice", "y", "")
        verify("排除以後再移除一次：接著做完", "接著移除 alice" in out and "✓ 已完全移除 alice" in out and self.record() is None, out)

    def no_stop(self):
        """systemd 從現在起拒絕停止 alice 的 socket 和 service（真的 systemd 設定，不是替身）。"""
        self.jump.run(f"for k in socket service; do mkdir -p /etc/systemd/system/tp-entry@{A}.$k.d; "
                      f"printf '[Unit]\\nRefuseManualStop=yes\\n' > /etc/systemd/system/tp-entry@{A}.$k.d/lab.conf; done; systemctl daemon-reload")

    def can_stop(self):
        self.jump.run(f"rm -r /etc/systemd/system/tp-entry@{A}.*.d; systemctl daemon-reload")

    def refuse(self):
        """systemd 拒絕停止 socket 和 service；還沒排除就重新開機，之後再做完。"""
        self.begin()
        self.no_stop()
        out = self.menu("3", "alice", "y", "")
        self.pending("socket 和 service 都停不下來", out)
        verify("說明是 socket 和 service 還在執行，而它們真的還在", f"tp-entry@{A}.socket 還在執行" in out and f"tp-entry@{A}.service 還在執行" in out
               and self.entry_state() == ["active", "active"], out)
        self.alice_is_out()
        self.bob_connects()
        self.bob_never_noticed()
        self.reboot()
        verify("重新開機以後：授權沒有恢復，開始時提醒移除還沒有完成", "alice 的移除還沒有完成" in self.menu("")
               and "tp:alice" not in self.jump.run("cat /etc/ssh/tp-relay/authorized_keys"))
        self.alice_is_out()
        self.can_stop()
        self.finish()
        verify("重新開機以後逐項核對", "都通過" in self.onsite("rebooted"))
        self.bob_connects()

    def stuck(self):
        """轉送的程式停不下來：systemctl stop 回報成功，MainPID 是 0，程式其實還在，而且還在收連線。"""
        self.begin()
        self.jump.run(f"mkdir -p /etc/systemd/system/tp-entry@{A}.service.d; printf '[Service]\\nKillSignal=SIGCONT\\nSendSIGKILL=no\\nTimeoutStopSec=2\\n'"
                      f" > /etc/systemd/system/tp-entry@{A}.service.d/lab.conf; systemctl daemon-reload")
        out = self.menu("3", "alice", "y", "")
        self.pending("程式停不下來", out)
        verify("systemd 說停了，仍然認得出程式還在", self.entry_state() == ["inactive", "failed"] and f"tp-entry@{A}.service 還在執行" in out
               and f"127.0.0.1:{A} 還有程式在等連線" in out, out)
        said = re.search(r"(?m)只結束這一個.*：sudo (systemctl kill .*)$", out)[1]       # 照貼到行尾
        self.jump.run(said, rc=None)
        # 撤銷以後，有人連上 tp-relay 又一直不登入：真的 ssh，停在問私鑰的密語那裡。不能因為它就一直做不完
        self.person("bob", "cd; mkdir w; cp $(ssh -G -F .ssh/tp-gpu.conf tp-hop1 | sed -n 's/^identityfile //p' | sed 's#^~#.#') w/k; ssh-keygen -q -p -P '' -N lab1 -f w/k; "
                    "ssh-keygen -y -P lab1 -f w/k > w/k.pub; printf '#!/bin/sh\nsleep 100\n' > w/ask; chmod 700 w/ask; SSH_ASKPASS=~/w/ask SSH_ASKPASS_REQUIRE=force "
                    "nohup ssh -F .ssh/tp-gpu.conf -o BatchMode=no -i w/k -N tp-hop1 > w/log 2>&1 < /dev/null &")
        waits = "for p in $(pgrep -f '^sshd: tp-relay .priv.$'); do pgrep -u tp-relay -P $p > /dev/null || echo $p; done"
        end = time.monotonic() + 30
        while not (held := self.jump.run(waits).split()) and time.monotonic() < end:
            time.sleep(1)
        self.finish()
        verify("有人連上來、還沒有登入，也做得完；那條連線沒有被動到", len(held) == 1 and self.jump.run(waits).split() == held,
               f"{held}\n{self.person('bob', 'cat w/log', rc=None)}")
        verify("照提示的指令結束它、再移除一次以後，逐項核對", "都通過" in self.onsite("after"))
        self.alice_is_out()
        self.bob_connects()
        self.bob_never_noticed()

    def unsure(self):
        """入口關了，主程式也停了，卻還留下一個程式，systemctl show 的回答又少了兩項：不能確認就不說移除完成；回答完整、程式也結束以後接著做完。"""
        self.begin()
        unit = f"tp-entry@{A}.service"
        # 真的程式，放進這個單元的 cgroup；停止時 systemd 只結束主程式，單元記成 failed、MainPID 是 0
        self.jump.run(f"mkdir -p /etc/systemd/system/{unit}.d; printf '[Service]\nKillMode=process\nKillSignal=SIGKILL\n' > /etc/systemd/system/{unit}.d/lab.conf; "
                      f"systemctl daemon-reload; nohup setsid sleep 99999 > /dev/null 2>&1 < /dev/null & "
                      f"echo $! > \"/sys/fs/cgroup$(systemctl show -p ControlGroup --value {unit})/cgroup.procs\"")
        # 執行的還是真的 systemctl，只拿掉回答裡的兩項（程式用的 PATH 先找 /usr/sbin）
        self.jump.run("cat > /usr/sbin/systemctl; chmod 755 /usr/sbin/systemctl", input=f"""#!/bin/sh
case "$*" in show*{unit}) /usr/bin/systemctl "$@" | grep -v -e ^TasksCurrent= -e ^ControlGroup= ;; *) exec /usr/bin/systemctl "$@" ;; esac
""")
        out = self.menu("3", "alice", "y", "")
        real = self.jump.run(f"/usr/bin/systemctl show -p LoadState,ActiveState,MainPID,TasksCurrent,UnitFileState {unit}").split()
        self.pending("回答不完整", out)
        verify("說不能確認；程式真的還在，入口已經不收連線", f"查不到 {unit} 完整的狀態，不能確認" in out and "還有程式在等連線" not in out
               and set(real) == {"LoadState=loaded", "ActiveState=failed", "MainPID=0", "TasksCurrent=1", "UnitFileState=static"}, f"{real}\n{out}")
        verify("現場的核對也說核對不了，不說通過", f"不符  核對不了：systemctl show {unit} 的回答少了 TasksCurrent、ControlGroup" in (text := self.onsite("after", rc=1)), text)
        self.jump.run("rm /usr/sbin/systemctl")
        out = self.menu("3", "alice", "y", "")
        verify("回答完整以後：看得出程式還在，還是沒有完成", f"{unit} 還在執行" in out and "✗ alice 還沒有完全移除" in out and self.record(), out)
        self.jump.run(re.search(r"(?m)只結束這一個.*：sudo (systemctl kill .*)$", out)[1])
        self.finish()
        verify("照提示的指令結束它、再移除一次以後，逐項核對", "都通過" in self.onsite("after"))
        self.alice_is_out()
        self.bob_connects()
        self.bob_never_noticed()

    def nokey(self):
        """授權的金鑰刪不掉（檔案設成不能改）。"""
        self.begin()
        self.jump.run("chattr +i /etc/ssh/tp-relay/authorized_keys")
        self.pending("金鑰刪不掉", self.menu("3", "alice", "y", ""), auth=False)
        verify("入口照樣關了", self.entry_state() == ["inactive", "inactive"])
        self.jump.run("chattr -i /etc/ssh/tp-relay/authorized_keys")
        self.finish()
        verify("逐項核對", "都通過" in self.onsite("after"))
        self.alice_is_out()
        self.bob_connects()
        self.bob_never_noticed()

    def arriving(self):
        """移除的那一刻，alice 剛好正在登入：金鑰已經被接受，PAM 還沒有開好工作階段。bob 也有一條這樣的，不能動到。"""
        self.begin()
        # 真的 sshd 和 PAM，只是讓 tp-relay 的工作階段多花 15 秒（小主機上要先啟動它的 systemd --user，本來就可能要好幾秒）
        self.jump.run("printf '#!/bin/sh\\n[ $PAM_USER = tp-relay ] && [ $PAM_TYPE = open_session ] && sleep 15\\n' > /root/slow.sh; chmod 755 /root/slow.sh\n"
                      "cp /etc/pam.d/sshd /root/pam.before; echo 'session optional pam_exec.so quiet /root/slow.sh' >> /etc/pam.d/sshd")
        for name, port, entry in (("alice", 5001, A), ("bob", 5002, A + 1)):
            self.person(name, f"cd; nohup ssh -F .ssh/tp-gpu.conf -o ClearAllForwardings=no -N -L {port}:127.0.0.1:{entry} tp-hop1 > late.log 2>&1 < /dev/null &")
        self.jump.run("for i in $(seq 50); do set -- $(pgrep -fc '^sshd: tp-relay .priv.$') $(pgrep -xc -u tp-relay sshd) "
                      "$(journalctl -b -o cat _COMM=sshd | grep -c '^Accepted publickey for tp-relay'); "
                      "[ $1 = $(($2 + 2)) ] && exit; sleep 0.2; done; echo $*; exit 1")
        out = self.menu("3", "alice", "y", "")
        verify("移除 alice：三條登入都結束了，四項結果都確認了", out.count("  結束從 ") == 3 and "✓ 已完全移除 alice" in out and "\n！" not in out, out)
        self.jump.run("cp /root/pam.before /etc/pam.d/sshd")
        self.alice_was_cut()
        end = time.monotonic() + 40
        while "5002" not in (ports := self.peer.run("ip netns exec claude ss -Hltn")) and time.monotonic() < end:
            time.sleep(1)
        verify("時間過了以後：bob 那一條登入完成了，alice 那一條沒有", "5002" in ports and "5001" not in ports, ports)
        verify("逐項核對", "都通過" in self.onsite("after"))
        self.alice_is_out()
        self.bob_connects()
        self.bob_never_noticed()

    def killed(self):
        """移除到一半，程式被強制結束，跳板機跟著斷電：授權沒有恢復，再執行一次就做完。"""
        self.begin()
        # 驗收腳本的筆記是移除以前寫的，先落盤：要試的是移除的記錄經不經得起斷電，不是這份筆記（正式驗收是正常重新開機，筆記會在）
        self.jump.run("sync /root/tp-removal-check.json")
        self.jump.run(f"mkdir -p /etc/systemd/system/tp-entry@{A}.service.d; printf '[Service]\\nKillSignal=SIGCONT\\nSendSIGKILL=no\\nTimeoutStopSec=60\\n'"
                      f" > /etc/systemd/system/tp-entry@{A}.service.d/lab.conf; systemctl daemon-reload")
        # 停在 systemctl stop 那裡等（停 socket 時，systemd 要先等 service 停好）：這時強制結束，馬上斷電
        self.jump.run("cd /opt/jump/tp-gpu-kit && { printf '3\\nalice\\ny\\n\\n' | nohup python3 -I claude-side.py jump > /root/half.log 2>&1 & }\n"
                      f"for i in $(seq 100); do grep -q 'systemctl stop tp-entry@{A}' /root/half.log && exit; sleep 0.3; done; exit 1")
        # 分開執行：上面那個 shell 的命令列也有這串字；寫成 [c] 才不會找到執行 pkill 的自己
        self.jump.run("pkill -KILL -f '[c]laude-side.py jump' && sleep 1 && ! pgrep -f '[c]laude-side.py jump'")
        old = self.record()
        verify("做到一半被強制結束：記錄標成移除未完成", old["removing"]["ports"] == [A] and "做到一半就停了" in old["removing"]["why"][0])
        self.reboot(power=True)
        verify("斷電以後：授權沒有恢復，記錄還是移除未完成", "tp:alice" not in self.jump.run("cat /etc/ssh/tp-relay/authorized_keys")
               and self.record() == old)
        self.alice_is_out()
        # 第三位同事 carol 的容器剛好用 alice 的那個埠
        key = " ".join(self.jump.run("ssh-keygen -q -t ed25519 -N '' -f /root/carol && cat /root/carol.pub").split()[:2])
        grant, _ = self.grant("carol", self.kit.code_encode("USER", dict(name="carol", key=key)), 1)
        out = self.menu("2", grant, "")
        verify("入口埠還沒有清理完：不給別人用", f"入口埠 {A}" in out and "還沒有清理完（alice 的移除未完成），不能給別人用" in out and self.record() == old, out)
        self.finish()
        verify("重新開機以後逐項核對", "都通過" in self.onsite("rebooted"))
        out = self.menu("2", grant, "y", "")
        verify("清理完以後：這個埠可以給別人用了", self.code(out, "ACCESS") and self.entry_state()[0] == "active", out)
        self.alice_is_out()
        self.bob_connects()

    def older(self):
        """以前的版本遇到同樣的故障：說移除了，alice 的連線其實還在。換上這一版，「檢查設定」找得到，問過才關。"""
        self.begin()
        self.unpack(self.jump, "older", self.old)
        self.no_stop()
        out = self.menu("3", "alice", "y", "", kit="older")
        time.sleep(12)
        verify("舊版：說已經移除、連線跟著中斷了；入口其實還在執行，alice 的連線沒有斷", "已移除 alice" in out and self.record() is None
               and self.entry_state() == ["active", "active"] and "已經中斷" not in self.held("alice") and self.held("alice").count("連著") > 1
               and self.peer.run("pgrep -u alice -x ssh"), out)
        self.can_stop()
        out = self.menu("3", "alice", "n", "n", "")
        verify("這一版再移除一次 alice：沒有登記，但是找到沒有人用的入口和金鑰已經撤銷的登入；回答 n 就不動", "這台沒有 alice 的登記" in out
               and f"入口 127.0.0.1:{A} 沒有分給任何同事" in out and "用的金鑰已經撤銷了" in out
               and self.entry_state() == ["active", "active"] and "已經中斷" not in self.held("alice"), out)
        out = self.menu("5", "y", "y", "")
        verify("「檢查設定」也找得到；回答 y：入口關了", f"✓ 入口 127.0.0.1:{A} 已經關閉" in out and self.entry_state() == ["inactive", "inactive"], out)
        self.alice_was_cut()
        verify("逐項核對", "都通過" in self.onsite("after"))
        verify("再檢查一次：沒有留下的了", "沒有分給任何同事" not in (out := self.menu("5", "")) and "已經撤銷了" not in out, out)
        self.bob_connects()
        self.bob_never_noticed()


SCENARIOS = ("steps", "refuse", "stuck", "unsure", "nokey", "arriving", "killed", "older")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--image", type=Path, required=True)
    p.add_argument("--qemu", type=Path)
    p.add_argument("--work", type=Path)
    p.add_argument("--port", type=int, default=22600)
    p.add_argument("--older", type=Path)
    p.add_argument("scenario", nargs="*", help=f"預設是全部：{' '.join(SCENARIOS)}")
    args = p.parse_args()
    if set(args.scenario) - set(SCENARIOS):
        p.error(f"場景只有 {' '.join(SCENARIOS)}")
    names = args.scenario or [x for x in SCENARIOS if x != "older" or args.older]
    if "older" in names and not args.older:
        p.error("older 要用 --older 指定以前發行的 tp-jump.zip")
    if args.qemu:
        lib = args.qemu.resolve()/"usr/lib/x86_64-linux-gnu"
        QEMU["root"] = args.qemu.resolve()
        QEMU["env"].update(LD_LIBRARY_PATH=str(lib), QEMU_MODULE_DIR=str(lib/"qemu"))
    work = (args.work or Path(tempfile.mkdtemp(prefix="tp-removal-vm-"))).resolve()
    lab = Lab(work, args.port, args.older)
    try:
        if not (work/"ready").exists():
            work.mkdir(exist_ok=True)
            lab.create(args.image.resolve())
            lab.build()
            (work/"ready").touch()
            print("OK 兩台虛擬機器裝好了：正式的跳板、GPU、Claude 角色包，直連，兩位同事", flush=True)
        for name in names:
            print(f"== {name}：{getattr(lab, name).__doc__.strip()}", flush=True)
            getattr(lab, name)()
        print("沒有演練到的：真正的雲端跳板機、公司的防火牆、GPU 伺服器和容器映像。", flush=True)
    finally:
        lab.end()
        for v in lab.both:
            v.disconnect()
        if not args.work:
            for v in lab.both:
                if (v.d/"pid").exists():
                    os.kill(int((v.d/"pid").read_text()), signal.SIGTERM)
            time.sleep(2)
            shutil.rmtree(work)


if __name__ == "__main__":
    main()
