#!/usr/bin/env python3
"""First installation without a Switch, end to end: a new jump host and a new Claude server join a GPU server whose
VPN, VM and containers are already in use. There is no Switch machine in this rehearsal at all.
Real: role ZIPs, sshd, ssh, both direct connections, systemd-socket-proxyd, and the installed tp with rsync.
Adapters as in handoff.py: Linux services, the VM, the GPU and the container lifecycle.
Run only as an unprivileged disposable Linux account. No host configuration is changed.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time

K=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("joint",K/"tests/handoff.py")
joint=importlib.util.module_from_spec(spec)
spec.loader.exec_module(joint)
lab,emitted,verify,safe=joint.lab,joint.emitted,joint.verify,joint.safe
J,S,G,E,V,G2=joint.J,joint.S,joint.G,joint.E,joint.V,joint.G2
HOST_UNITS=("tp-vm-guard.service","tp-vm-guard.timer","tp-vm-proxy@.service","tp-vm-proxy@.socket")


def tree(root):
    """Every file below root: path -> (mode, SHA-256)."""
    out={}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(root))]=(oct(p.stat().st_mode&0o777),hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def changed(before,after):
    return sorted(k for k in before.keys()|after.keys() if before.get(k)!=after.get(k))


class First(joint.Rehearsal):
    def __init__(self,root):
        super().__init__(root)
        shutil.rmtree(self.machines.pop("switch"))
        shutil.rmtree(self.roles.pop("switch").parent)
        self.host_ran=[]

    def gpu_host(self,m,cmd,kw,real):
        self.host_ran.append([str(x) for x in cmd])
        return super().gpu_host(m,cmd,kw,real)

    def tunnel(self,action,name):
        assert action!="restart","a tunnel to a Switch was started"
        return super().tunnel(action,name)

    def endpoint(self,n):
        super().endpoint(n)
        copy=self.w/f"dev{n}/authorized_keys"        # the container mounts the VM's file: a new key counts at once
        copy.unlink()
        copy.symlink_to(self.machines["vm"]/f"srv/tp-gpu/user{n}/keys/authorized_keys")

    def workspace(self,n):
        return self.machines["vm"]/f"srv/tp-gpu/user{n}/workspace"

    def old_path(self,n,keyfile):
        """What a session through the old Switch still ends in: the GPU host's port on the VPN address."""
        return lab.run(["/usr/bin/ssh","-F","none","-p",2221+n,"-i",keyfile,"-oIdentitiesOnly=yes","-oIdentityAgent=none",
                        "-oStrictHostKeyChecking=no","-oUserKnownHostsFile=/dev/null","-oBatchMode=yes",G,"printf OLD-OK"],
                       check=False).stdout=="OLD-OK"

    def tp(self,name,n,*args,cwd,rc=0,timeout=40):
        home=self.w/("home-"+name)
        ssh=["ssh","-F",str(home/".ssh/tp-gpu.conf"),"-o","ControlMaster=no","-o","ControlPath=none","-o","ConnectTimeout=6"]
        env={**os.environ,"HOME":str(home),"TP_SSH":" ".join(ssh),"TP_BASE":str(self.workspace(n))}
        r=lab.run([home/".local/bin/tp",*args],env=env,cwd=cwd,check=False,timeout=timeout)
        if r.returncode!=rc:
            raise AssertionError(f"tp {args[0]} returned {r.returncode}: "+safe((r.stdout+r.stderr)[-700:]))
        return r.stdout+r.stderr

    def existing_site(self):
        """The GPU server long before this: installed through a Switch, two colleagues with containers and files."""
        gpu,vm=self.machines["gpu"],self.machines["vm"]
        self.gpu_station()
        kit=self.roles["gpu"]
        for path,text in {
                "etc/wireguard/wg0.conf":"[Interface]\nPrivateKey = test\nAddress = 127.0.0.4/32\n",
                "etc/default/tp-vm-firewall":f"SWITCH_IP={S}\nPORTS=2222-2299\n",
                "etc/default/libvirt-guests":"ON_SHUTDOWN=shutdown\nSHUTDOWN_TIMEOUT=120\n",
                "etc/default/tp-vm-reserve":"GPU=0000:01:00.0\n",
                "var/lib/libvirt/images/tp-gpu-vm.qcow2":"the VM's disk\n",
                "srv/tp-vm/tp-vm-check.py":(kit/"host/tp-vm-check.py").read_text(),
                "etc/libvirt/hooks/qemu.d/tp-gpu-vm":(kit/"host/tp-gpu-vm").read_text(),
                **{f"etc/systemd/system/{u}":(kit/"host/systemd"/u).read_text().replace("@TP_VPN_ADDR@",G) for u in HOST_UNITS},
                }.items():
            (gpu/path).parent.mkdir(parents=True,exist_ok=True)
            (gpu/path).write_text(text)
        self.manage("vm",["y",""])
        codec=joint.load(self.roles["jump"]/"claude-side.py")
        self.old_keys={}
        for n,name in enumerate(("one","two"),1):
            self.old_keys[name]=self.w/f"old-server/{name}"
            code=codec.code_encode("APPLY",{"name":name,"key":lab.key(self.old_keys[name]),
                                            "tunnel":lab.key(self.w/f"old-jump/{name}")})
            self.manage("vm",["1",code,"y",""])
            for path,text in {"lab/.tp/origin":f"/home/{name}/lab\n","lab/main.py":"print('old')\n",
                              "lab/outputs/metrics.json":'{"loss": 0.1}\n',"lab/checkpoints/best.pt":"weights\n",
                              "notes/todo.txt":"keep\n"}.items():
                p=self.workspace(n)/path
                p.parent.mkdir(parents=True,exist_ok=True)
                p.write_text(text)

    def join(self,name,n,replace=False):
        """USER -> APPLY -> GRANT -> ACCESS. The codes go straight from one administrator to the next."""
        usercode=emitted(self.manage("user",[name,""],3,person=name),"USER")
        out=self.manage("jump",["1",usercode,""])
        assert "走直連？" not in out and "不用先經 Switch 的管理員登記" in out
        out=self.manage("vm",["1",emitted(out,"APPLY"),"y",""])
        assert ("換成這把新的" in out)==replace and (f"容器 tp-gpu-user{n} 已經啟動" in out)==(not replace),safe(out[-400:])
        grant=emitted(out,"GRANT")
        out=self.manage("jump",["2",grant,"y",""])
        access=emitted(out,"ACCESS")
        self.manage("user",[access],person=name)
        return access

    def perform(self):
        call=self.manage
        gpu,jump,vm,claude=(self.machines[x] for x in ("gpu","jump","vm","claude"))
        state=lambda:json.loads((jump/"var/lib/tp-gpu-setup/jump.json").read_text())
        self.existing_site()
        verify("before: both colleagues work through the old path",
               all(self.old_path(n,self.old_keys[x]) for n,x in ((1,"one"),(2,"two"))))
        host_before,vm_before=tree(gpu),tree(vm)

        # 1. The GPU host makes its keys. Nothing else on it changes.
        out=call("gpu",["7","1",G,"y","",""])
        dkey=emitted(out,"DKEY")
        verify("GPU host: no question about the route or the VPN address on an installed host",
               "走哪條路線" not in out and "VPN 上的私網" not in out)

        # 2. The new jump, from nothing. The first run stops where it waits for the code, the second goes on there.
        self.direct_station()
        self.station("jump")
        out=call("jump",["1","127.0.0.1",""],3)
        verify("jump: waits for DKEY and says who makes it",
               "等 GPU 伺服器的管理員給的直連金鑰碼" in out and "gpu-side.py gpu" in out and state()["done"]==["claude"])
        port=str(self.ports["direct"])
        out=call("jump",["",dkey,J,port,"y",J,"","y",""])
        code,site=emitted(out,"DIRECT"),emitted(out,"SITE")
        verify("jump: one more run finishes the setup, with DIRECT and SITE but no JUMP code",
               not joint.codes(out,"JUMP") and "這台的設定步驟都完成了" in out and "Switch 碼（還沒拿到" not in out)
        verify("jump: says the link is still down and what is next",
               "直連現在沒有連上" in out and "請 GPU 伺服器的管理員貼上直連碼" in out)
        verify("jump: the menu has no Switch-only items",
               "7. 再印一次跳板碼" not in out and "11. 跳板機的出口 IP" not in out and "9. 再加上 Switch" in out)
        st=state()
        verify("jump: the record equals that of a jump that dropped its Switch",
               st["done"]==["claude","from","relay","site"] and st["tunnel"]==1 and "route" not in st
               and not {"switch","from"}&set(st) and st["claude_source"]=="127.0.0.1")
        relay=(jump/"relay.conf").read_text()
        verify("jump: the relay account may reach all 78 entry ports and nothing else",
               re.search(r"(?m)^\s*PermitOpen (.*)$",relay)[1].split()==[f"127.0.0.1:{24222+i}" for i in range(78)])
        verify("jump: Claude's address may only log in as the relay account",
               f"Match Address 127.0.0.1\n    AllowUsers {joint.user}\n" in
               (jump/"etc/ssh/sshd_config.d/00-tp-claude-source.conf").read_text())
        verify("jump: no tunnel service and no Switch settings",
               not (jump/"etc/systemd/system/tp-tunnel@.service").exists() and not (jump/"etc/tp-tunnel/ssh_config").exists()
               and (jump/"etc/systemd/system/tp-entry@.socket").exists())
        out=call("jump",["8","y","13","4","",""])
        verify("jump: SITE and DIRECT can be printed again",emitted(out,"SITE")==site and emitted(out,"DIRECT")==code)
        verify("jump: the direct menu has no items that need two routes",
               not re.search(r"(?m)^  [267]\. (換某位|停用 Switch|移除直連)",out) and "3. GPU 伺服器的出口 IP 改了" in out)

        # 3. The GPU host connects. 4. The new Claude server.
        out=call("gpu",["7","2",code,"y","",""])
        verify("GPU host: both connections up",out.count("連上跳板機了")==2 and "連的是另一台跳板機" not in out)
        out=call("jump",["13","",""])
        verify("jump: sees both, with the GPU host's own key",
               "主機金鑰是 GPU 伺服器的" in out and "同事用的連線：連上了" in out and "直連現在沒有連上" not in out)
        call("claude",[site,""])
        verify("Claude server installed from SITE",(claude/"opt/tp-gpu/site.code").exists())
        touched=["etc/systemd/system/tp-direct@.service","etc/tp-direct/admin.conf","etc/tp-direct/admin.key",
                 "etc/tp-direct/known_hosts","etc/tp-direct/users.conf","etc/tp-direct/users.key","run/tp-gpu-setup.lock",
                 "var/lib/tp-gpu-setup/gpu.json","var/log/tp-gpu-setup.log"]
        verify("GPU host: only the direct connection's own files are new; WireGuard, firewall, units and VM are as before",
               changed(host_before,tree(gpu))==touched)
        ran={" ".join(x[:3]) if x[0]=="systemctl" else os.path.basename(x[0]) for x in self.host_ran}
        verify("GPU host: no command that touches the network, the firewall, the VM or its services",
               not ran&{"wg","wg-quick","nft","ufw","iptables","sh","virsh"} and
               all("tp-direct@" in " ".join(x) or x[1] in ("daemon-reload","is-active","list-units")
                   for x in self.host_ran if x[0]=="systemctl"))
        verify("the VM has not been touched, both old sessions still work",
               changed(vm_before,tree(vm))==[] and self.old_path(1,self.old_keys["one"]) and self.old_path(2,self.old_keys["two"]))

        # 5. An existing colleague comes over with a new key: same container, same files
        hostkey=(vm/"srv/tp-gpu/user1/state/ssh_host_ed25519_key.pub").read_text()
        access=self.join("one",1,replace=True)
        verify("existing colleague: works through the new servers",self.works("one"))
        verify("existing colleague: the container was not created again and keeps its files and host key",
               self.events==["created1","created2"]
               and (vm/"srv/tp-gpu/user1/state/ssh_host_ed25519_key.pub").read_text()==hostkey
               and [x for x in changed(vm_before,tree(vm)) if not x.startswith("var/")]
               ==["srv/tp-gpu/user1/keys/authorized_keys","srv/tp-gpu/users.json"])
        verify("existing colleague: the key on the old server no longer opens the container",
               not self.old_path(1,self.old_keys["one"]))
        verify("the colleague who stays is not affected",self.old_path(2,self.old_keys["two"]))
        verify("ACCESS can be printed again",emitted(call("jump",["6","one",""]),"ACCESS")==access)

        # 6. A new colleague, and the separation between the two
        self.join("three",3)
        verify("new colleague: works, with a container of their own",
               self.works("one","three") and self.events==["created1","created2","created3"])
        refused=[lab.run(["/usr/bin/ssh","-F",self.w/"home-one/.ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no",
                          "-oLogLevel=INFO","-W",f"127.0.0.1:{p}","tp-hop1"],check=False).stderr for p in (26022,26222,24224)]
        verify("a colleague reaches neither the admin port, nor the direct ports, nor another entry",
               all("administratively prohibited" in x for x in refused))
        verify("an administrator reaches the GPU host through the new jump, a colleague's key does not",
               self.admin(gpu/"admin").stdout=="ADMIN-OK"
               and self.admin(self.w/"home-one/.ssh/tp_gpu_ed25519").returncode!=0)

        # 7. Everyday use with the installed tp
        lab_dir=self.w/"home-one/lab"
        lab_dir.mkdir()
        (lab_dir/"main.py").write_text("print('new')\n")
        (lab_dir/".env").write_text("LOCAL-ONLY\n")
        out=self.tp("one",1,"sync",cwd=lab_dir,rc=2)
        verify("tp: a project of the same name from the old server is not overwritten unasked",
               "tp sync --moved" in out and (self.workspace(1)/"lab/main.py").read_text()=="print('old')\n")
        self.tp("one",1,"sync","--moved",cwd=lab_dir)
        verify("tp sync: the project continues, earlier results are still there",
               (self.workspace(1)/"lab/main.py").read_text()=="print('new')\n"
               and not (self.workspace(1)/"lab/.env").exists()
               and (self.workspace(1)/"lab/outputs/metrics.json").read_text()=='{"loss": 0.1}\n'
               and (self.workspace(1)/"lab/checkpoints/best.pt").read_text()=="weights\n")
        verify("tp run","new" in self.tp("one",1,"run","python3 main.py",cwd=lab_dir).splitlines())
        self.tp("one",1,"pull","outputs/metrics.json",cwd=lab_dir)
        (lab_dir/"data").mkdir()
        (lab_dir/"data/rows.csv").write_text("1,2,3\n")
        self.tp("one",1,"push","data/rows.csv",cwd=lab_dir)
        verify("tp pull and tp push",(lab_dir/"outputs/metrics.json").read_text()=='{"loss": 0.1}\n'
               and (self.workspace(1)/"lab/data/rows.csv").read_text()=="1,2,3\n")

        # 8. The line breaks during a background job
        self.tp("one",1,"bg","train","sleep 3; echo FINISHED; echo done > outputs/new.txt",cwd=lab_dir)
        self.cut_direct()
        time.sleep(.5)
        self.tp("one",1,"sh","true",cwd=lab_dir,rc=255)
        out=call("jump",["5","",""])
        verify("line down: tp says so, and the jump's check says where to look",
               "走直連的同事現在都連不上：one、three" in out and "確認雲端防火牆開放" in out)
        for kind in ("users","admin"):
            self.link("restart",kind)          # what systemd does after RestartSec
        out=self.tp("one",1,"wait","train","1",cwd=lab_dir,timeout=70)
        verify("tp bg and tp wait: the job ran on, and its result is there after the reconnect",
               "FINISHED" in out and "結束碼 0" in out and "done" in self.tp("one",1,"sh","cat outputs/new.txt",cwd=lab_dir).splitlines())

        # 9. Checks, and changes that happen later
        out=call("jump",["5","4",""])
        verify("jump: check and list are clean",out.count("經直連通到他的容器")==2 and out.count("走直連，入口執行中")==2 and "！" not in out)
        call("jump",["13","3",G+","+G2,"y","",""])
        self.egress=G2
        for kind in ("users","admin"):
            self.link("restart",kind)
        verify("the GPU host's egress address may change after it has been added",self.works("one","three"))
        out=call("jump",["10","127.0.0.1,127.0.0.9","y",""])
        verify("the Claude server's address may change",self.works("one") and
               'from="127.0.0.1,127.0.0.9"' in (jump/"tp-relay/authorized_keys").read_text())

        # 10. Removing a colleague while three, one and an administrator are all connected. First the entry does not stop
        def ssh(name,*more):
            return ["/usr/bin/ssh","-F",self.w/("home-"+name)/".ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no",*more]
        three,one=self.talk(ssh("three","-T","tp-gpu")),self.talk(ssh("one","-T","tp-gpu"))
        admin=self.talk(self.admin_ssh(gpu/"admin")+["-T"])
        spare=lab.free("127.0.0.1")
        idle=lab.launch("idle-three",ssh("three","-oClearAllForwardings=no","-N","-L",f"{spare}:127.0.0.1:24224","tp-hop1"))
        for _ in range(50):
            if self.listening(spare):break
            time.sleep(.1)
        links=[self.links[k].pid for k in ("users","admin")]
        verify("removal: long connections of three, one and an administrator are open",
               all(self.answers(x) for x in (three,one,admin)) and idle.poll() is None and len(self.logins())==3)
        real_entry=self.entry
        self.entry=lambda action,port:0 if action=="stop" and port==24224 else real_entry(action,port)
        out=call("jump",["3","three","y",""])
        self.entry=real_entry
        mark=state()["users"]["three"].get("removing",{})
        verify("removal: the entry is still open, so it says so and keeps the record",
               "✗ three 還沒有完全移除" in out and "tp-entry@24224.socket 還在執行" in out and "已完全移除" not in out
               and mark.get("ports")==[24224] and 24224 in self.entries and (jump/"etc/tp-entry/24224.env").exists())
        refused=lambda: "Too many authentication failures" in self.colleague("three").stderr      # the relay account allows one try
        verify("removal: three cannot log in any more, and the open connections of three are gone",
               "✓ 新連線的授權：已經撤銷" in out and refused()
               and "tp:three" not in (jump/"tp-relay/authorized_keys").read_text()
               and "✓ 已有的連線：已經確認中斷" in out and self.ends_soon(three) and self.ends_soon(idle))
        verify("removal: the connections of one and of the administrator go on",self.answers(one) and self.answers(admin))
        out=call("jump",["3","three","y",""])
        verify("removal: once more, and it is complete",
               "✓ 已完全移除 three" in out and "three" not in state()["users"] and 24224 not in self.entries
               and not (jump/"etc/tp-entry/24224.env").exists() and refused())
        verify("removal: one and the administrator were never interrupted, the direct connection is the same, one can connect again",
               self.answers(one) and self.answers(admin) and [self.links[k].pid for k in ("users","admin")]==links
               and self.works("one") and self.admin(gpu/"admin").stdout=="ADMIN-OK")
        out=call("jump",["3","three",""])
        verify("removal: once it is complete there is nothing left to remove",
               "沒有要移除的" in out and "✗" not in out and self.answers(one))
        for x in (one,admin):
            lab.stop(x)

        # 11. What the Claude server and its console may never see, and that no Switch was ever involved
        text="\n".join(self.feedback)
        for folder in (claude,self.w/"home-one/.ssh",self.w/"home-one/.config",self.w/"home-one/.local",self.w/"home-one/.claude"):
            text+="\n".join(p.read_text(errors="replace") for p in folder.rglob("*") if p.is_file() and not p.is_socket())
        verify("Claude server: no backend address and no administrator's code",
               all(s not in text for s in (f"{G}\n",f'"{G}"',G2,V,E,"172.31.251.2:",dkey,code,"TPGPU1-GRANT-","TPGPU1-APPLY-")))
        seen=json.dumps(state())+"".join(p.read_text(errors="replace") for p in jump.rglob("*") if p.is_file())
        verify("the jump has never heard of a Switch address",S not in seen and "TPGPU1-SWITCH-" not in seen)
        verify("the colleague on the old path was never interrupted, WireGuard and the VM disk are as before",
               self.old_path(2,self.old_keys["two"]) and changed(host_before,tree(gpu))==touched
               and not [x for x in changed(vm_before,tree(vm)) if "/user2/" in x])
        print("Boundaries: SSH, forwarding, rsync and tp are real on loopback. VM, GPU, Docker and systemd are simulated.")


if __name__=="__main__":
    with tempfile.TemporaryDirectory(dir=Path.home(),prefix="tp-first-") as d:
        try:
            First(Path(d)).perform()
        finally:
            for p in reversed(lab.procs):lab.stop(p)
