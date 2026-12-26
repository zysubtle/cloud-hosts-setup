#!/usr/bin/env python3
"""Offline commissioning rehearsal with role ZIPs, isolated homes, loopback SSH and test keys.
Run only as an unprivileged disposable Linux account. No host configuration is changed.
Adapters: Linux services and VM workload lifecycle, two sample users, no rsync transfer here.
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import select
import socket
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch
import zipfile

if os.getuid()==0 or not __debug__:
    raise RuntimeError("Disposable unprivileged account required, do not use -O")
sys.dont_write_bytecode=True
K=Path(__file__).resolve().parents[1]
def load(p):
    spec=importlib.util.spec_from_file_location("lab",p)
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m

lab=load(K/"tests/loopback.py")
user=lab.user
J,S,G,E="127.0.0.2","127.0.0.3","127.0.0.4","127.0.0.5"
V="127.0.0.6"        # where the GPU host reaches the containers in the VM (172.31.251.2 on a real host)
G2="127.0.0.7"       # the GPU host's egress address after it leaves the company network
def verify(name, result):
    if not result:
        raise AssertionError(name)
    print("OK",name,flush=True)

def result(args,s="",rc=0):
    return sp.CompletedProcess(args,rc,s,"")

def codes(out, kind):
    return re.findall(r"(?m)^TPGPU1-"+kind+r"-[A-Z2-7]+-[A-F0-9]{8}$",out)

def emitted(out,kind):
    values=codes(out,kind)
    if not values:
        raise AssertionError("missing "+kind+" "+safe(out[-340:]))
    assert len(set(values))==1
    return values[0]

def safe(text):
    return re.sub(r"TPGPU1-\S+","[test code]",text)

class Rehearsal:
    def __init__(self, root):
        self.w=lab.W=root
        self.tunnels={}
        self.ends={}
        self.roles=lab.roles={}
        self.ports={"jump":lab.free(J),"switch":lab.free(S)}
        self.events=[]
        self.machines={}
        for role in ["jump","switch","claude","gpu","build"]:
            with zipfile.ZipFile(K/"packages"/("tp-"+role+".zip")) as z:
                assert not z.testzip()
                z.extractall(root/"released"/role)
            self.roles[role]=root/"released"/role/"tp-gpu-kit"
        for role in ["jump","switch","claude","vm"]:
            d=self.machines[role]=root/role
            (d/"var/log").mkdir(parents=True)
            (d/"bin").mkdir()
            if role=="claude" and not shutil.which("rsync"):
                # Satisfies the installer tool presence check only. Never fake a transfer.
                stub=d/"bin/rsync"
                stub.write_text("#!/bin/sh\nexit 99\n")
                stub.chmod(0o700)
        d=self.machines["gpu"]=root/"gpu-host"
        for sub in ("var/log","bin","srv/tp-vm","var/lib/tp-gpu-setup"):
            (d/sub).mkdir(parents=True)
        for role,addr in (("jump",J),("switch",S)):
            d=self.machines[role]
            lab.key(d/"hostkey")
            # The jump sshd has no global AllowUsers: its limit for the Claude source comes from the file
            # claude-side.py writes (00-tp-claude-source.conf), which the running jump sshd loads.
            allow="" if role=="jump" else f"AllowUsers {user}\n"
            extra=f"Include {d}/etc/ssh/sshd_config.d/*.conf\n" if role=="jump" else ""
            (d/"sshd_config").write_text(
                f"ListenAddress {addr}\nPort {self.ports[role]}\nHostKey {d}/hostkey\n"
                f"PidFile {d}/pid\nPasswordAuthentication no\nPubkeyAuthentication yes\n"
                f"PermitRootLogin no\nStrictModes yes\n{allow}UsePAM no\nUseDNS no\n"
                f"KbdInteractiveAuthentication no\nAuthorizedKeysFile none\nInclude {d}/relay.conf\n{extra}")
        # The preceding loopback suite may leave TIME_WAIT entries on the first port.
        # Never take over a live listener. Check with the same reuse option as the tunnel.
        for n in (1,2):
            for addr in [(G,2221+n),("127.0.0.1",24221+n)]:
                with socket.socket() as probe:
                    probe.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                    try:
                        probe.bind(addr)
                        probe.listen()
                    except OSError as err:
                        raise RuntimeError(f"Need free local test endpoint {addr}") from err
        d=self.machines["vm"]/"var/lib/tp-gpu-setup"
        d.mkdir(parents=True)
        (d/"vm.json").write_text(json.dumps({"profile":"TPGPU1",
                       "done":["check","driver","docker","versions","image"]}))
        self.interrupt=False
        self.feedback=[]
        self.enabled=set()       # units that start at boot
        self.entries={}          # tp-entry@<port>.socket on the jump: the real systemd-socket-proxyd
        self.links={}            # tp-direct@<kind> on the GPU host: the real ssh
        self.stations={}         # the sshd of each machine
        self.egress=G
        self.vm_ports={}

    def station(self,role):
        d=self.machines[role]
        lab.run(["/usr/sbin/sshd","-t","-f",d/"sshd_config"])
        self.stations[role]=lab.launch("server-"+role,["/usr/sbin/sshd","-D","-e","-f",d/"sshd_config"])

    def tunnel(self,action,name):
        current=self.tunnels.get(name)
        if action=="is-active":
            return 0 if current and current.poll() is None else 3
        if action in ("enable","disable"):
            (self.enabled.add if action=="enable" else self.enabled.discard)(f"tp-tunnel@{name}.service")
            return 0
        if current:
            lab.stop(current)
        if action=="stop":
            return 0
        assert action=="restart"
        d=self.machines["jump"]/"etc/tp-tunnel"
        forward=(d/"users"/(name+".env")).read_text().split("TP_FORWARD=")[1].strip()
        assert re.fullmatch(r'127\.0\.0\.1:2422[23]:127\.0\.0\.4:222[23]',forward)
        self.tunnels[name]=lab.launch("tunnel-"+name,
           ["/usr/bin/ssh","-F",d/"ssh_config","-i",d/"keys"/name,"-N","-L",forward,"tp-switch"])
        return 0

    def direct_station(self):
        """The jump's sshd as the GPU host sees it: another port, because this rehearsal has one account for all.
        It starts without the direct connection and loads it on "systemctl reload", like the real one."""
        d=self.machines["jump"]
        self.ports["direct"]=lab.free(J)
        self.direct_conf=d/"sshd_direct"
        self.direct_conf.write_text(
            f"ListenAddress {J}\nPort {self.ports['direct']}\nHostKey {d}/hostkey\nPidFile {d}/pid-direct\n"
            "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\nStrictModes yes\n"
            f"UsePAM no\nUseDNS no\nAuthorizedKeysFile none\nInclude {d}/etc/ssh/sshd_config.d/00-tp-direct.conf\n")
        self.stations["direct"]=self.direct_sshd=lab.launch("server-direct",["/usr/sbin/sshd","-D","-e","-f",self.direct_conf])

    def direct_sessions(self):
        """sshd processes of connections to the direct station (never those of any other sshd here)."""
        def kids(pid):
            r=sp.run(["pgrep","-P",str(pid)],capture_output=True,text=True)
            return [int(x) for x in r.stdout.split()]
        top=kids(self.direct_sshd.pid)
        return [c for p in top for c in kids(p)]+top

    def cut_direct(self):
        for pid in self.direct_sessions():
            try:
                os.kill(pid,15)
            except ProcessLookupError:
                pass

    def listening(self,port,addr="127.0.0.1"):
        try:
            socket.create_connection((addr,port),timeout=1).close()
            return True
        except OSError:
            return False

    def logins(self):
        """The connections at the jump's sshd: {the process that watches one of them: its child processes}."""
        def kids(pid):
            return sp.run(["pgrep","-P",str(pid)],capture_output=True,text=True).stdout.split()
        return {top:kids(top) for top in kids(self.stations["jump"].pid)} if "jump" in self.stations else {}

    def jump_system(self,cmd):
        """What the jump asks its system about colleagues. The processes and connections are the real ones; the journal
        is the sshd's own log, which has no process numbers: they come from the connection the line is about."""
        logins=self.logins()
        every=[*logins,*(c for kids in logins.values() for c in kids)]
        if cmd[0]=="ps":
            assert cmd[1:]==["-eww","-o","pid=,ppid=,uid=,etimes=,args="],cmd
            real=sp.run(["/usr/bin/ps","-ww","-o",cmd[-1],"-p",",".join(every)],capture_output=True,text=True).stdout if every else ""
            rows=[x.split(None,4) for x in real.splitlines()]
            # the sshd here has no root rights: on a real jump host the watching process is root's
            return result(cmd,"1 0 0 999 /sbin/init\n"+"".join(f"{pid} {parent} {0 if pid in logins else uid} {age} {title}\n" for pid,parent,uid,age,title in rows))
        table=sp.run(["/usr/bin/ss","-Htnp","state","established"],capture_output=True,text=True,check=True).stdout
        if cmd[0]=="ss":
            assert cmd[1:]==["-Htnp","state","established"],cmd
            return result(cmd,table)
        if cmd[0]=="kill":
            assert cmd[1] in ("-TERM","-KILL") and cmd[2] in every,"only a login at this jump: "+str(cmd)
            os.kill(int(cmd[2]),15 if cmd[1]=="-TERM" else 9)
            return result(cmd)
        owner={(x.split()[3],pid) for x in table.splitlines() for pid in re.findall(r"pid=(\d+)",x)}
        asked=[x[5:] for x in cmd if x.startswith("_PID=")]
        lines=[(m,pid) for m in re.finditer(r"(?m)^Accepted publickey for \S+ from (\S+) port (\d+) .*$",(self.w/"server-jump.log").read_text())
               for pid in asked if (m[1]+":"+m[2],pid) in owner]
        return result(cmd,"".join(json.dumps({"_PID":pid,"MESSAGE":m[0]})+"\n" for m,pid in lines))

    def unit(self,unit):
        """"systemctl show" for an entry or a tunnel: the state of the real process."""
        name=unit.split("@")[1].rsplit(".",1)[0]
        on=(self.entry("is-active",int(name)) if unit.startswith("tp-entry@") else self.tunnel("is-active",name))==0
        # every field the real one answers; a socket has no MainPID
        return ("LoadState=loaded\nActiveState="+("active" if on else "inactive")
                +("" if unit.endswith(".socket") else "\nMainPID="+("812" if on else "0"))
                +"\nTasksCurrent="+("1" if on else "[not set]")+"\nControlGroup="+("/system.slice/"+unit if on else "")
                +"\nUnitFileState="+("enabled" if unit in self.enabled else "disabled")+"\n")

    def entry(self,action,port):
        """tp-entry@<port>.socket, as systemd would run it from the unit and /etc/tp-entry/<port>.env"""
        current=self.entries.get(port)
        if action=="is-active":
            return 0 if current and current.poll() is None else 3
        if action in ("enable","disable"):
            (self.enabled.add if action=="enable" else self.enabled.discard)(f"tp-entry@{port}.socket")
        if action=="disable":
            return 0
        assert action in ("enable","stop"),action
        if current:
            lab.stop(self.entries.pop(port))
        if action=="enable":
            text=(self.machines["jump"]/f"etc/tp-entry/{port}.env").read_text()
            target=re.search(r"(?m)^TP_TARGET=(127\.0\.0\.1:262\d\d)$",text)[1]
            self.entries[port]=lab.launch(f"entry-{port}",["/usr/bin/systemd-socket-activate","-l",f"127.0.0.1:{port}",
                "/usr/lib/systemd/systemd-socket-proxyd",target])
        return 0

    def link(self,action,kind):
        """tp-direct@<kind>: the unit's ssh command without -f -y. It counts as active once every port listens."""
        current=self.links.get(kind)
        port={"users":26222,"admin":26022}[kind]
        up=bool(current and current.poll() is None and self.listening(port))
        if action=="is-active":
            return 0 if up else 3
        assert action in ("restart","start","enable","stop","disable"),action
        if action=="enable" or action=="start" and up:
            return 0                               # systemd leaves a running service alone
        if current:
            lab.stop(self.links.pop(kind))
            time.sleep(.3)                     # the jump notices and frees the ports
        if action in ("restart","start"):
            d=self.machines["gpu"]
            unit=(d/"etc/systemd/system/tp-direct@.service").read_text()
            assert f"IPAddressAllow={J} {V} 127.0.0.1" in unit.replace("172.31.251.2",V)
            assert "ExecStart=/usr/bin/ssh -F /etc/tp-direct/%i.conf -f -N -y tp-jump\n" in unit
            log=self.w/f"link-{kind}.log"
            log.unlink(missing_ok=True)
            with log.open("w") as f:
                p=sp.Popen(["/usr/bin/ssh","-F",str(d/f"etc/tp-direct/{kind}.conf"),"-N","-b",self.egress,"tp-jump"],
                           stdin=sp.DEVNULL,stdout=f,stderr=f,start_new_session=True)
            lab.procs.append(p)
            for _ in range(60):
                if p.poll() is not None:
                    return 1
                if self.listening(port):
                    self.links[kind]=p
                    return 0
                time.sleep(.1)
            lab.stop(p)
            return 1
        return 0

    def endpoint(self,n):
        assert n not in self.ends
        d=self.machines["vm"]/f"srv/tp-gpu/user{n}"
        hk=d/"state/ssh_host_ed25519_key"
        lab.key(hk)
        port=lab.free(E)
        keys=(d/"keys/authorized_keys").read_text()
        endpoint=lab.sshstation(f"dev{n}",E,port,hk,keys)
        proxy=lab.launch(f"proxy{n}",["/usr/bin/systemd-socket-activate","-l",f"{G}:{2221+n}",
            "/usr/lib/systemd/systemd-socket-proxyd",f"{E}:{port}"])
        self.ends[n]=(endpoint,proxy)
        self.vm_ports[n]=lab.launch(f"vm-port{n}",["/usr/bin/systemd-socket-activate","-l",f"{V}:{2221+n}",
            "/usr/lib/systemd/systemd-socket-proxyd",f"{E}:{port}"])
        self.events.append("created"+str(n))

    def manage(self,role,answers,rc=0,person="one"):
        my="claude" if role=="user" else role
        d=self.machines[my]
        home=self.w/("home-"+person)
        home.mkdir(exist_ok=True)
        env=dict(HOME=str(home),TP_SETUP_TEST=str(d),TP_RELAY_TEST="1",TP_TEST_SERVER=G,TP_TEST_USER=user,
                 TP_RELAY_USER=user,TP_TUNNEL_USER=user,TP_TEST_TUNNEL_WAIT="4",
                 TP_RELAY_SSHD_CONFIG=str(d/"sshd_config"),TP_RELAY_KEYDIR=str(d/"tp-relay"),
                 TP_RELAY_CONF=str(d/"relay.conf"),PATH=str(d/"bin")+":"+os.environ["PATH"],
                 TP_DIRECT_USER=user,TP_DIRECT_SSHD_CONFIG=str(getattr(self,"direct_conf",d/"sshd_config")))
        outs=io.StringIO()
        src=self.roles["gpu" if role=="vm" else my]
        p=src/("gpu-side.py" if role in ("vm","switch","gpu") else "claude-side.py")
        if role=="user":
            p=d/"opt/tp-gpu/install-tp.py"
        argv=[str(p)] if role=="user" else [str(p),role]
        current_mask=os.umask(0o077)
        try:
            with patch.dict(os.environ,env),patch("sys.stdin",io.StringIO("\n".join(answers)+"\n")), \
                 contextlib.redirect_stdout(outs):
                m=load(p)
                if role!="user":
                    assert m.TEST==str(d) and m.verify_release()
                    old=m.run
                    def commands(cmd,**kw):
                        if role=="gpu":
                            return self.gpu_host(m,cmd,kw,old)
                        if role=="jump" and (cmd[0] in ("ps","ss","kill") or cmd[0]=="journalctl" and "_UID=0" in cmd):
                            return self.jump_system(cmd)
                        if role=="jump" and cmd[:2]==["systemctl","show"]:
                            return result(cmd,self.unit(cmd[-1]))
                        if role=="jump" and cmd[:2]==["systemctl","list-units"]:
                            return result(cmd,"".join(f"tp-entry@{x}.socket loaded active running\n" for x in self.entries))
                        if role=="jump" and cmd[0]=="journalctl":
                            since=(self.w/"server-direct.log").read_text() if "ssh.service" in cmd else ""
                            return result(cmd,since)
                        if role=="jump" and cmd[0] in ("pkill","getent","userdel"):
                            if cmd[0]=="pkill":
                                self.cut_direct()
                            return result(cmd)
                        if role=="jump" and cmd[0]=="systemctl" and any("tp-entry@" in x for x in cmd):
                            ports=[int(x[9:14]) for x in cmd if re.fullmatch(r"tp-entry@\d{5}\.(socket|service)",x)]
                            return result(cmd,rc=max([self.entry(cmd[1],x) for x in ports] or [0]))
                        if cmd[0]=="systemctl":
                            running=[self.stations[x] for x in ("jump","direct") if x in self.stations]
                            if role=="jump" and cmd[1]=="reload" and running:
                                for x in running:
                                    os.kill(x.pid,1)                     # the real sshd reads its files again
                                time.sleep(.4)
                            if cmd[1:]==["stop","tp-tunnel@*.service"]:
                                for x in self.tunnels:
                                    self.tunnel("stop",x)
                                return result(cmd)
                            if cmd[-1].startswith("tp-tunnel@") and cmd[1] in ("restart","is-active","enable","stop","disable"):
                                name=cmd[-1].split("@")[1].split(".service")[0]
                                return result(cmd,rc=self.tunnel(cmd[1],name))
                            if cmd[-1] in ("ssh.service","sshd.service"):
                                return result(cmd)        # the jump's sshd runs; is-active and reload succeed
                            if cmd[1]=="is-active":
                                return result(cmd,rc=0 if self.ends else 3)
                            if cmd[1]=="start" and role=="vm":
                                self.endpoint(1)
                            return result(cmd)
                        if role=="vm":
                            if cmd[:4]==["docker","compose","up","-d"]:
                                self.endpoint(int(cmd[4].removeprefix("tp-gpu-user")))
                            if cmd[:2]==["docker","exec"]:
                                assert int(cmd[2].removeprefix("tp-gpu-user")) in self.ends
                                return result(cmd,"forcecommand none\npermittty yes\ndisableforwarding yes\n"
                                             "authorizedkeysfile /etc/tp-gpu/keys/authorized_keys\n")
                            assert cmd[0] in ("sh","python3","docker"),cmd[0]
                            return result(cmd)
                        if cmd[0]=="ip":
                            return result(cmd)
                        if cmd[0]=="sh":
                            assert cmd[1]==m.RELAY and role in ("jump","switch")
                            kw['capture']=True
                        if cmd[0]=="ssh-keyscan":
                            assert cmd[-1] in ("127.0.0.1",S,J)
                        assert os.path.basename(cmd[0]) in ("sshd","ssh-keygen","ssh-keyscan","sh"),cmd[0]
                        return old(cmd,**kw)
                    m.run=commands
                    if role=="gpu":
                        m.VM_IP=V
                    if role=="vm":
                        m.uid_used=lambda uid:False
                        m.ask_mem=lambda default: 12
                    if role=="jump" and self.interrupt:
                        register=m.relay_register
                        def interrupt_registration(*a,**kw):
                            if self.interrupt=="after":
                                assert register(*a,**kw)
                            raise KeyboardInterrupt()
                        m.relay_register=interrupt_registration
                try:
                    code=m.main(argv)
                finally:
                    if getattr(m,"_LOCK",None) is not None:
                        os.close(m._LOCK)
        finally:
            os.umask(current_mask)
        text=outs.getvalue()
        if code!=rc:
            raise AssertionError(f"{role} returned {code} instead of {rc}. "+safe(text[-550:]))
        if role in ("claude","user"):
            self.feedback.append(text)
        return text

    def gpu_host(self,m,cmd,kw,real):
        """The GPU host's side: services, firewall and VM tools are adapters, ssh and sshd are real."""
        d=self.machines["gpu"]
        if cmd[0]=="systemctl":
            units=[x for x in cmd[2:] if x.startswith("tp-direct@")]
            if units:
                kinds=[x[10:].split(".")[0] for x in units]
                if cmd[1]=="show":                 # the status: which ssh runs; ss below says where it is connected to
                    assert cmd[2:4]==["-p","ActiveState,MainPID,InvocationID"] and len(kinds)==1,cmd
                    pid=self.links[kinds[0]].pid if self.link("is-active",kinds[0])==0 else 0
                    return result(cmd,f"ActiveState={'active' if pid else 'activating'}\nMainPID={pid}\nInvocationID={pid or ''}\n")
                return result(cmd,rc=max(self.link(cmd[1],k) for k in kinds))
            if cmd[1]=="disable" and "tp-vm-proxy@2222.socket" in cmd:
                for n in self.ends:
                    lab.stop(self.ends[n][1])
            return result(cmd,rc=3 if cmd[1]=="is-active" else 0)
        if cmd[0]=="journalctl":
            log=self.w/("link-"+cmd[2][10:].split(".")[0]+".log")
            return result(cmd,log.read_text() if log.exists() else "")
        if cmd[0]=="sh":
            assert cmd[1]==str(d/"srv/tp-vm/vm-firewall.sh") and cmd[2] in ("apply","status")
            conf=dict(x.split("=") for x in (d/"etc/default/tp-vm-firewall").read_text().split())
            r=sp.run(["sh",cmd[1],"print"],env={**os.environ,**conf},capture_output=True,text=True)
            assert r.returncode==0,r.stderr
            self.firewall=r.stdout
            return result(cmd)
        if cmd[0]=="ip":
            return result(cmd,f"2: eth0    inet {G}/24 scope global eth0\n")
        if cmd[0]=="ufw":
            if cmd[1]=="delete":
                self.ufw_deleted=cmd[2:]
            return result(cmd,f"ufw allow from {S} to {G} port 2222:2299 proto tcp\n" if cmd[1:]==["show","added"] else "")
        if cmd[:2]==["ss","-Htnp"]:
            return result(cmd,sp.run(["/usr/bin/ss",*cmd[1:]],capture_output=True,text=True,check=True).stdout)    # the real connections
        if cmd[:3]==["ssh","-G","-F"]:                                  # does ssh understand the settings; connects to nothing
            return sp.run(["/usr/bin/ssh",*cmd[1:]],capture_output=True,text=True)
        if cmd[0] in ("virsh","python3","getent","ss","useradd","usermod","pkill","userdel"):
            return result(cmd)
        assert os.path.basename(cmd[0]) in ("sshd","ssh-keygen","ssh-keyscan"),cmd
        return real(cmd,**kw)

    def perform(self):
        call=self.manage
        out=call("jump",[""],3)
        verify("jump: the first question is the route, and Enter changes nothing",
               "走哪條路線" in out and "還沒選路線" in out
               and json.loads((self.machines["jump"]/"var/lib/tp-gpu-setup/jump.json").read_text())=={"done":[],"profile":"TPGPU1"}
               and not (self.machines["jump"]/"etc").exists())
        jump=emitted(call("jump",["2","127.0.0.1","127.0.0.1","y",""],3),"JUMP")
        verify("JUMP from menu and stop pending SWITCH",True)
        second=call("jump",["",""],3)
        verify("same JUMP after restart before receiving SWITCH",codes(second,"JUMP")==[jump])
        call("switch",[""],3)
        sw=emitted(call("switch",[jump,"y",S,"",""]),"SWITCH")
        assert emitted(call("switch",["6",""]),"SWITCH")==sw
        verify("Switch menu 6 reproduces SWITCH",True)
        self.station("switch")
        call("jump",["",sw,"y",J,"","n"],3)
        site=emitted(call("jump",[J,"","y",""]),"SITE")
        verify("jump resumes after SITE confirmation was deferred",
               emitted(call("jump",["8","y",""]),"SITE")==site)
        r=sp.run(["/usr/sbin/sshd","-T","-f",str(self.machines["jump"]/"sshd_config"),
                  "-C","user=root,host=x,addr=127.0.0.1"],capture_output=True,text=True)
        verify("jump: Claude source may log in only as the relay account",
               (self.machines["jump"]/"etc/ssh/sshd_config.d/00-tp-claude-source.conf").read_text()
               ==f"Match Address 127.0.0.1\n    AllowUsers {user}\nMatch all\n"
               and [x for x in r.stdout.splitlines() if x.startswith("allowusers ")]==["allowusers "+user])
        self.station("jump")
        for role in ("switch","jump"):
            conf=(self.machines[role]/"relay.conf").read_text()
            allowed=re.search(r"(?m)^\s*PermitOpen (.*)$",conf)[1].split()
            verify(role+" relay validates all 78 destination entries",len(allowed)==78)
        call("claude",[""],3)
        call("claude",[site,""])
        call("vm",["y",""])
        verify("Claude and VM admin menus installed from separate ZIPs",True)
        identities={}
        for i,name in enumerate(["one","two"],1):
            def personal(lines,rc=0):
                return call("user",lines,rc,person=name)
            usercode=emitted(personal([name,""],3),"USER")
            verify(name+" recovers the same USER",emitted(personal([""],3),"USER")==usercode)
            corrupted=usercode[:-1]+("F" if usercode[-1]!="F" else "A")
            apply=emitted(call("jump",["1",corrupted,usercode[:80],usercode[80:],""]),"APPLY")
            verify(name+" rejected damaged USER, continued wrapped code and reprinted APPLY",
                    emitted(call("jump",["6",name,""]),"APPLY")==apply)
            grant=emitted(call("vm",["1",apply,"y",""]),"GRANT")
            assert emitted(call("vm",["4",name,""]),"GRANT")==grant
            verify(name+" VM menu 4, original GRANT and a single endpoint",
                    len(self.ends)==i and self.events.count("created"+str(i))==1)
            relayed=emitted(call("switch",["1",grant,""]),"GRANT")
            verify(name+" Switch registers once, repeating same GRANT is safe",
                    relayed==grant==emitted(call("switch",["1",grant,""]),"GRANT"))
            if i==1:
                with socket.socket() as busy:
                    busy.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                    busy.bind(("127.0.0.1",24222))
                    busy.listen()
                    fail=call("jump",["2",relayed,"y",""])
                    verify("unrelated listener refused without starting service",
                           "已經有別的程式" in fail and not codes(fail,"ACCESS") and name not in self.tunnels)
                self.interrupt=True
                interrupted=call("jump",["2",relayed,"y"],130)
                self.interrupt=False
                assert not codes(interrupted,"ACCESS") and self.tunnels[name].poll() is None
                verify("no access code on interrupted grant, tunnel still running",True)
                original=self.tunnels[name]
                envfile=self.machines["jump"]/"etc/tp-tunnel/users/one.env"
                good=envfile.read_bytes()
                envfile.write_bytes(good+b"# mismatch\n")
                fail=call("jump",["2",relayed,"y",""])
                verify("mismatched tunnel configuration refused and preserved",
                       not codes(fail,"ACCESS") and original.poll() is None and envfile.read_bytes()==good+b"# mismatch\n")
                envfile.write_bytes(good)
            else:
                self.interrupt="after"
                interrupted=call("jump",["2",relayed,"y"],130)
                self.interrupt=False
                original=self.tunnels[name]
                verify("interruption after relay writing but before saving issues no ACCESS",
                       not codes(interrupted,"ACCESS") and original.poll() is None)
            out=call("jump",["2",relayed,"y",""])
            access=emitted(out,"ACCESS")
            verify(name+" interrupted GRANT completed using same live SSH process",
                   self.tunnels[name] is original and original.poll() is None)
            verify(name+" original ACCESS reverified at jump menu 6",
                    emitted(call("jump",["6",name,""]),"ACCESS")==access)
            before=self.tunnels[name].pid
            assert emitted(call("jump",["2",relayed,"y",""]),"ACCESS")==access
            verify(name+" repeated GRANT keeps existing SSH tunnel",before==self.tunnels[name].pid)
            codec=load(self.roles["jump"]/"claude-side.py")
            wrong=codec.code_decode(relayed,"GRANT")[1]
            wrong["hostkey"]=lab.key(self.w/("unrelated-"+name))
            bad=codec.code_encode("GRANT",wrong)
            fail=call("jump",["2",bad,"y",""])
            verify(name+" different host key refused, running tunnel and valid ACCESS preserved",
                   not codes(fail,"ACCESS") and "無法核實" in fail and before==self.tunnels[name].pid
                   and emitted(call("jump",["6",name,""]),"ACCESS")==access)
            if i==2:
                verify("cross-user ACCESS refused",not codes(personal([identities["one"]],1),"ACCESS"))
            personal([access])
            identities[name]=access
            home=self.w/("home-"+name)
            ssh=["/usr/bin/ssh","-F",home/".ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no"]
            r=lab.run(ssh+["tp-gpu","printf 'REHEARSAL-OK'"])
            verify(name+" live SSH via both relays and proxy",r.stdout=="REHEARSAL-OK")
            # Open a real client and keep it connected through a duplicate admin submission.
            session=sp.Popen(ssh+["-T","tp-gpu","echo READY && read -r msg && echo received-$msg"],
                             stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.PIPE,text=True,start_new_session=True)
            try:
                assert select.select([session.stdout],[],[],10)[0]
                assert session.stdout.readline()=="READY\n"
                assert emitted(call("jump",["2",relayed,"y",""]),"ACCESS")==access
                tail,err=session.communicate(input="still-here\n",timeout=10)
                verify(name+" active SSH session survives identical GRANT",
                       session.returncode==0 and tail=="received-still-here\n")
            finally:
                lab.stop(session)
                for f in (session.stdin, session.stdout, session.stderr):
                    f.close()
            r=lab.run(ssh+["tp-hop1","true"],check=False)
            verify(name+" relay has no shell",r.returncode!=0)
            for role in ("jump","switch"):
                ak=(self.machines[role]/"tp-relay/authorized_keys").read_text()
                assert ak.count("tp:"+name+"\n")==1 and len(ak.strip().splitlines())==i
            verify(name+" no duplicate authorizations in either relay", True)
            if i==1: self.firstpid=self.tunnels[name].pid
        verify("provisioning user two left first tunnel running",self.tunnels["one"].pid==self.firstpid and self.tunnels["one"].poll() is None)
        text="\n".join(self.feedback)
        for folder in [self.machines["claude"],self.w/"home-one",self.w/"home-two"]:
            for p in folder.rglob("*"):
                if p.is_file():
                    text+="\n"+p.read_text(errors="replace")
        verify("no backend test addresses, actual SWITCH or GRANT in Claude files/console",
               all(s not in text for s in [S,G,sw,"TPGPU1-GRANT-","TPGPU1-SWITCH-"]))
        self.direct(identities)
        print("Boundaries: SSH and forwarding real on loopback. VM host, GPU, Docker and system service lifecycle simulated. No rsync transfer.")
    # ---- the direct path (R2.3.0): the GPU host dials out to the jump, no Switch ----

    def colleague(self,name,command="printf 'REHEARSAL-OK'",check=False):
        ssh=["/usr/bin/ssh","-F",self.w/("home-"+name)/".ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no",
             "-oConnectTimeout=8"]
        return lab.run(ssh+["tp-gpu",command],check=check)

    def works(self,*names):
        return all(self.colleague(n).stdout=="REHEARSAL-OK" for n in names)

    def gpu_station(self):
        """The GPU host as it was left by its own setup through the Switch, with its sshd and one administrator's key."""
        gpu=self.machines["gpu"]
        shutil.copy(self.roles["gpu"]/"host/vm-firewall.sh",gpu/"srv/tp-vm/vm-firewall.sh")
        ufw=gpu/"bin/ufw"                      # only its presence matters here: gpu_host() answers for it
        ufw.write_text("#!/bin/sh\nexit 99\n")
        ufw.chmod(0o700)
        lab.key(gpu/"hostkey")
        admin_key=lab.key(gpu/"admin")
        (gpu/"admin_keys").write_text(admin_key+"\n")
        port=lab.free("127.0.0.1")
        (gpu/"sshd_config").write_text(
            f"ListenAddress 127.0.0.1\nPort {port}\nHostKey {gpu}/hostkey\nPidFile {gpu}/pid\nUsePAM no\nUseDNS no\n"
            f"PasswordAuthentication no\nKbdInteractiveAuthentication no\nAllowUsers {user}\n"
            f"AuthorizedKeysFile {gpu}/admin_keys\nPrintMotd no\nPrintLastLog no\n")
        self.station("gpu")
        (gpu/"var/lib/tp-gpu-setup/gpu.json").write_text(json.dumps({"profile":"TPGPU1","switch_ip":S,"vpn_server":G,
            "done":["check","packages","vfio","vfio_ok","network","switch_ip","guard","reserve","image","vm","handoff"]}))

    def talk(self,ssh):
        """A connection that stays open and answers every line until it is cut (see answers)."""
        p=sp.Popen([str(x) for x in ssh+["echo READY; while read -r m; do echo got-$m; done"]],stdin=sp.PIPE,stdout=sp.PIPE,
                   stderr=sp.DEVNULL,text=True,bufsize=1,start_new_session=True)
        lab.procs.append(p)
        assert select.select([p.stdout],[],[],10)[0] and p.stdout.readline()=="READY\n"
        return p

    def answers(self,p):
        """The connection is still the same one, and still works in both directions."""
        self.said=getattr(self,"said",0)+1
        p.stdin.write(f"{self.said}\n")
        return bool(select.select([p.stdout],[],[],10)[0]) and p.stdout.readline()==f"got-{self.said}\n"

    def ends_soon(self,p):
        try:
            return p.wait(5) is not None
        except sp.TimeoutExpired:
            return False

    def admin(self,keyfile,target=26022):
        """An administrator logs in to the GPU host through the jump's admin port."""
        return lab.run(self.admin_ssh(keyfile,target)+["printf ADMIN-OK"],check=False)

    def admin_ssh(self,keyfile,target=26022):
        known=self.w/"known-admin"
        known.write_text("tp-gpu-host "+" ".join((self.machines["gpu"]/"hostkey.pub").read_text().split()[:2])+"\n")
        return ["/usr/bin/ssh","-F","none","-p",target,"-i",keyfile,"-oIdentitiesOnly=yes","-oIdentityAgent=none",
                "-oHostKeyAlias=tp-gpu-host",f"-oUserKnownHostsFile={known}","-oGlobalKnownHostsFile=/dev/null",
                "-oStrictHostKeyChecking=yes","-oBatchMode=yes","-oConnectTimeout=8","127.0.0.1"]

    def direct(self,identities):
        call=self.manage
        gpu,jump=self.machines["gpu"],self.machines["jump"]
        jump_state=lambda:json.loads((jump/"var/lib/tp-gpu-setup/jump.json").read_text())
        self.gpu_station()
        self.direct_station()

        # Two codes, the GPU host first
        early=call("gpu",["7","2","",""])
        verify("direct: no key yet, nothing to connect with","直連的金鑰還沒有產生" in early and not self.links)
        dkey=emitted(call("gpu",["7","1",G,"y","",""]),"DKEY")
        verify("direct: DKEY repeats with the same keys",
               emitted(call("gpu",["7","1",G,"y","n","",""]),"DKEY")==dkey)
        before=jump_state()
        port=str(self.ports["direct"])
        code=emitted(call("jump",["13","1",dkey,J,port,"y","",""]),"DIRECT")
        verify("direct: DIRECT repeats",emitted(call("jump",["13","4","",""]),"DIRECT")==code)
        conf=(jump/"etc/ssh/sshd_config.d/00-tp-direct.conf").read_text()
        keys=(jump/"etc/ssh/tp-direct/authorized_keys").read_text().splitlines()[1:]
        verify("direct: each key may only open its own ports, from the registered address",
               len(re.search(r"PermitListen (.*)",conf)[1].split())==79 and len(keys)==2
               and keys[0].count("permitlisten=")==78 and "26022" not in keys[0]
               and re.findall(r'permitlisten="([^"]+)"',keys[1])==["127.0.0.1:26022"]
               and all(f'from="{G}"' in k and k.startswith("restrict,port-forwarding,") for k in keys))
        verify("direct: colleagues and their registrations are untouched",
               {n:(u["entry"],u["port"]) for n,u in jump_state()["users"].items()}
               =={n:(u["entry"],u["port"]) for n,u in before["users"].items()} and self.works("one","two"))

        # An address that is not registered: both sides say what to do
        self.egress=G2
        out=call("gpu",["7","2",code,"y","",""])
        verify("direct: refused from another address, reason shown on the GPU host",
               "跳板機不接受這台的金鑰" in out and not self.links and self.works("one","two"))
        out=call("jump",["13","",""])
        verify("direct: the jump names the address it saw",f"從沒有登記的 IP {G2} 連來的" in out)
        out=call("jump",["13","2","one","",""])
        verify("direct: moving a colleague is refused while the connection is down",
               "維持經 Switch，沒有變更" in out and "path" not in jump_state()["users"]["one"] and self.works("one"))
        self.egress=G
        out=call("gpu",["7","2",code,"",""])        # the same code again: nothing to change, only connect again
        verify("direct: both connections up",out.count("連上跳板機了")==2 and set(self.links)=={"users","admin"}
               and "和這台現在的設定相同，不用換" in out)
        verify("direct: the jump sees both, and the GPU host's own key",
               all(x in call("jump",["13","",""]) for x in ("主機金鑰是 GPU 伺服器的","同事用的連線：連上了")))
        verify("direct: all 78 colleague ports and the admin port listen on the jump's loopback only",
               all(self.listening(26222+i) for i in range(78)) and self.listening(26022)
               and not self.listening(26222,J) and not self.listening(26022,J))
        admin=self.admin
        verify("direct: admin login to the GPU host through the jump",admin(gpu/"admin").stdout=="ADMIN-OK")
        verify("direct: a colleague's key does not open the GPU host",
               admin(self.w/"home-one/.ssh/tp_gpu_ed25519").returncode!=0)

        # What the two accounts on the jump may not do
        def dial(kind,*extra):
            base=["/usr/bin/ssh","-F",gpu/f"etc/tp-direct/{kind}.conf","-oClearAllForwardings=yes","-b",G]
            return lab.run(base+[*extra,"tp-jump"],check=False)
        verify("direct: no shell for the GPU host's keys",dial("users","-T").returncode!=0 and dial("admin","-T").returncode!=0)
        swap=[]
        for kind,where in (("users",26022),("admin",26250)):
            text=(gpu/f"etc/tp-direct/{kind}.conf").read_text()
            text=re.sub(r"(?m)^  RemoteForward .*\n","",text)+f"  RemoteForward 127.0.0.1:{where} 127.0.0.1:9\n"
            (self.w/"swap.conf").write_text(text)
            r=lab.run(["/usr/bin/ssh","-F",self.w/"swap.conf","-N","-b",G,"tp-jump"],check=False)
            swap.append("remote port forwarding failed" in r.stderr)
        verify("direct: neither key can take the other's port",swap==[True,True])
        with socket.socket() as probe:
            probe.bind(("127.0.0.1",0)); probe.listen(); closed=probe.getsockname()[1]
            r=dial("users","-W",f"127.0.0.1:{closed}")
        verify("direct: the GPU host cannot connect out through the jump","administratively prohibited" in r.stderr)
        relayed=[lab.run(["/usr/bin/ssh","-F",self.w/"home-one/.ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no",
                          "-oLogLevel=INFO","-W",f"127.0.0.1:{p}","tp-hop1"],check=False).stderr for p in (26022,26222,24223)]
        verify("direct: through the relay a colleague reaches neither the admin port, nor the direct ports, nor another entry",
               all("administratively prohibited" in x for x in relayed))

        # Moving one colleague; the other keeps working in an open session
        ssh=["/usr/bin/ssh","-F",self.w/"home-two/.ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no"]
        session=sp.Popen([str(x) for x in ssh+["-T","tp-gpu","echo READY && read -r msg && echo received-$msg"]],
                         stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.PIPE,text=True,start_new_session=True)
        try:
            assert select.select([session.stdout],[],[],10)[0] and session.stdout.readline()=="READY\n"
            mine=(self.w/"home-one/.ssh/tp-gpu.conf").read_bytes()
            out=call("jump",["13","2","one","y","",""])
            verify("direct: one moved, and only one",
                   "one 換成直連了" in out and jump_state()["users"]["one"]["path"]=="direct"
                   and "path" not in jump_state()["users"]["two"] and self.tunnels["one"].poll() is not None
                   and self.tunnels["two"].poll() is None and set(self.entries)=={24222})
            verify("direct: one works with the unchanged SSH settings",
                   self.works("one") and (self.w/"home-one/.ssh/tp-gpu.conf").read_bytes()==mine)
            tail,_=session.communicate(input="still-here\n",timeout=10)
            verify("direct: two's open session survives one's move",tail=="received-still-here\n")
        finally:
            lab.stop(session)
            for f in (session.stdin,session.stdout,session.stderr):
                f.close()
        verify("direct: the original ACCESS is reissued unchanged",
               emitted(call("jump",["6","one",""]),"ACCESS")==identities["one"])
        out=call("jump",["4","5","","" ])
        verify("direct: list and check know both paths",
               "走直連，入口執行中" in out and "通道執行中" in out
               and "one：入口 127.0.0.1:24222 經直連通到他的容器" in out and "two：入口 127.0.0.1:24223 通到他的容器" in out
               and "！" not in out)
        out=call("jump",["13","2","one","y","",""])
        verify("direct: one can go back to the Switch","one 換成經 Switch了" in out.replace(" 了","了")
               and "path" not in jump_state()["users"]["one"] and not self.entries and self.works("one"))
        self.fail_entry=True
        real_entry=self.entry
        self.entry=lambda action,port:(real_entry("disable",port),0)[1] if action=="enable" else real_entry(action,port)
        out=call("jump",["13","2","one","y","",""])
        self.entry=real_entry
        verify("direct: a move that does not come up is undone",
               "原本的路線已經恢復" in out and "path" not in jump_state()["users"]["one"] and self.works("one","two"))
        call("jump",["13","2","one","y","",""])
        verify("direct: one is on the direct path again",self.works("one"))

        # A colleague who never touches the Switch
        def enrol(name,n,question):
            usercode=emitted(call("user",[name,""],3,person=name),"USER")
            out=call("jump",["1",usercode]+(["y"] if question else [])+[""])
            assert "不用先經 Switch 的管理員登記" in out
            grant=emitted(call("vm",["1",emitted(out,"APPLY"),"y",""]),"GRANT")
            out=call("jump",["2",grant,"y",""])
            call("user",[emitted(out,"ACCESS")],person=name)
            assert (self.machines["switch"]/"tp-relay/authorized_keys").read_text().count("tp:"+name)==0
            return self.works(name) and jump_state()["users"][name]=={**jump_state()["users"][name],"path":"direct",
                                                                     "entry":24221+n,"port":2221+n}
        verify("direct: a new colleague joins without the Switch",enrol("three",3,True))

        # The connection breaks: both sides recover without anyone typing
        self.cut_direct()
        time.sleep(.5)
        verify("direct: with the connection down, only the colleagues on it are cut off",
               not self.works("one") and self.works("two") and self.link("is-active","users")!=0)
        r=lab.run(["/usr/bin/ssh","-F",self.w/"home-one/.ssh/tp-gpu.conf","-oControlPath=none","-oControlMaster=no",
                   "-oLogLevel=INFO","-W","127.0.0.1:24222","tp-hop1"],check=False)
        said=[x for x in r.stderr.splitlines() if x and not x.startswith("Warning: Permanently added")]
        verify("direct: tp then sees a silent entry, the case that sends the colleague to the jump's admin",
               (r.stdout,said)==("",[]) and "tp-hop1:) echo" in (self.roles["claude"]/"claude-side/tp").read_text())
        for kind in ("users","admin"):
            self.link("restart",kind)          # what systemd does after RestartSec
        verify("direct: back after the automatic reconnect",self.works("one","two","three"))

        # Leaving the company network: the new egress address is added first, then the Switch goes
        call("jump",["13","3",G+","+G2,"y","",""])
        self.egress=G2
        for kind in ("users","admin"):
            self.link("restart",kind)
        verify("direct: works from the added egress address",self.works("one","three") and admin(gpu/"admin").stdout=="ADMIN-OK")
        out=call("jump",["13","6","",""])
        verify("direct: the Switch stays while a colleague still uses it",
               "還有同事經 Switch：two" in out and "switch" in jump_state())
        out=call("gpu",["7","3","",""])
        verify("direct: closing the Switch entry needs a yes",not (gpu/"etc/default/tp-vm-firewall").exists()
               and "switch_off" not in (gpu/"var/lib/tp-gpu-setup/gpu.json").read_text())
        call("jump",["13","2","two","y","",""])
        out=call("jump",["13","6","y","",""])
        st=jump_state()
        verify("direct: the jump no longer knows the Switch",
               "這台不再使用 Switch" in out and "switch" not in st and not (jump/"etc/tp-tunnel/ssh_config").exists()
               and not (jump/"etc/systemd/system/tp-tunnel@.service").exists()
               and sorted(p.name for p in (jump/"etc/tp-tunnel/keys").iterdir())==["one","three","two"]
               and S not in json.dumps(st) and self.works("one","two","three"))
        out=call("gpu",["7","3","y","",""])
        verify("direct: the GPU host closes its Switch entry",
               "SWITCH_IP=none\n" in (gpu/"etc/default/tp-vm-firewall").read_text()
               and "tcp dport 2222-2299 drop" in self.firewall and "saddr != "+S not in self.firewall
               and self.ufw_deleted[-6:]==["from",S,"to",G,"port","2222:2299"]
               and not self.listening(2222,G) and self.works("one","two","three"))
        out=call("gpu",["3","4","1","" ])
        verify("direct: the Switch items explain themselves, the check still passes",
               out.count("這台不使用 Switch")>=3 and out.count("連上跳板機了")==2)
        out=call("jump",["5","",""])
        verify("direct: check without a Switch",out.count("經直連通到他的容器")==3 and "！" not in out)
        out=call("jump",[""])
        verify("direct: the menu no longer lists the jump code","7. 再印一次跳板碼" not in out and "9. 再加上 Switch" in out)
        verify("direct: a new colleague joins after the Switch is gone",enrol("four",4,False))
        out=call("jump",["10","127.0.0.1,127.0.0.9","y",""])
        verify("direct: the Claude server's address can still change",
               'from="127.0.0.1,127.0.0.9"' in (jump/"tp-relay/authorized_keys").read_text() and self.works("one","four"))
        out=call("jump",["10",G2,""])
        verify("direct: the Claude server and the GPU host may not share an address","重疊" in out)
        out=call("jump",["3","four","y",""])
        verify("direct: removing a colleague closes his entry",
               24225 not in self.entries and "four" not in jump_state()["users"] and not self.works("four") and self.works("one"))

if __name__=="__main__":
    assert all(hasattr(lab,k) for k in ("launch","sshstation","run"))
    with tempfile.TemporaryDirectory(dir=Path.home(),prefix="tp-joint-") as d:
        try:
            Rehearsal(Path(d)).perform()
        finally:
            for p in reversed(lab.procs):lab.stop(p)

