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

    def station(self,role):
        d=self.machines[role]
        lab.run(["/usr/sbin/sshd","-t","-f",d/"sshd_config"])
        return lab.launch("server-"+role,["/usr/sbin/sshd","-D","-e","-f",d/"sshd_config"])

    def tunnel(self,action,name):
        current=self.tunnels.get(name)
        if action=="is-active":
            return 0 if current and current.poll() is None else 3
        if current:
            lab.stop(current)
        if action=="disable":
            return 0
        assert action=="restart"
        d=self.machines["jump"]/"etc/tp-tunnel"
        forward=(d/"users"/(name+".env")).read_text().split("TP_FORWARD=")[1].strip()
        assert re.fullmatch(r'127\.0\.0\.1:2422[23]:127\.0\.0\.4:222[23]',forward)
        self.tunnels[name]=lab.launch("tunnel-"+name,
           ["/usr/bin/ssh","-F",d/"ssh_config","-i",d/"keys"/name,"-N","-L",forward,"tp-switch"])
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
        self.events.append("created"+str(n))

    def manage(self,role,answers,rc=0,person="one"):
        my="claude" if role=="user" else role
        d=self.machines[my]
        home=self.w/("home-"+person)
        home.mkdir(exist_ok=True)
        env=dict(HOME=str(home),TP_SETUP_TEST=str(d),TP_RELAY_TEST="1",TP_TEST_SERVER=G,TP_TEST_USER=user,
                 TP_RELAY_USER=user,TP_TUNNEL_USER=user,TP_TEST_TUNNEL_WAIT="4",
                 TP_RELAY_SSHD_CONFIG=str(d/"sshd_config"),TP_RELAY_KEYDIR=str(d/"tp-relay"),
                 TP_RELAY_CONF=str(d/"relay.conf"),PATH=str(d/"bin")+":"+os.environ["PATH"])
        outs=io.StringIO()
        src=self.roles["gpu" if role=="vm" else my]
        p=src/("gpu-side.py" if role in ("vm","switch") else "claude-side.py")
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
                        if cmd[0]=="systemctl":
                            if cmd[-1].startswith("tp-tunnel@") and cmd[1] in ("restart","is-active","disable"):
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

    def perform(self):
        call=self.manage
        jump=emitted(call("jump",["127.0.0.1","127.0.0.1","y",""],3),"JUMP")
        verify("JUMP from menu and stop pending SWITCH",True)
        second=call("jump",[""],3)
        verify("same JUMP after restart before receiving SWITCH",codes(second,"JUMP")==[jump])
        call("switch",[""],3)
        sw=emitted(call("switch",[jump,"y",S,"",""]),"SWITCH")
        assert emitted(call("switch",["6",""]),"SWITCH")==sw
        verify("Switch menu 6 reproduces SWITCH",True)
        self.station("switch")
        call("jump",[sw,"y",J,"","n"],3)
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
        print("Boundaries: SSH and forwarding real on loopback. VM host, GPU, Docker and system service lifecycle simulated. No rsync transfer.")
if __name__=="__main__":
    assert all(hasattr(lab,k) for k in ("launch","sshstation","run"))
    with tempfile.TemporaryDirectory(dir=Path.home(),prefix="tp-joint-") as d:
        try:
            Rehearsal(Path(d)).perform()
        finally:
            for p in reversed(lab.procs):lab.stop(p)

