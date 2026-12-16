#!/usr/bin/env python3
"""Offline regression tests. No sudo, no Docker daemon or network needed."""
import base64
import builtins
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import symtable
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


def load(path):
    spec = importlib.util.spec_from_file_location("subject", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def key():
    data = bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020") + os.urandom(32)
    return "ssh-ed25519 " + base64.b64encode(data).decode()


def nested(table):
    yield table
    for t in table.get_children():
        yield from nested(t)


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.base = Path(cls.tmp.name)
        cls.builder = load(ROOT/"build-roles.py")
        cls.kits = {}
        out = cls.base/"archives"
        cls.builder.build(out)
        for role in cls.builder.ROLES:
            sub = cls.base/role
            with zipfile.ZipFile(out/f"tp-{role}.zip") as f:
                if f.testzip():
                    raise ValueError("ZIP CRC")
                f.extractall(sub)
            cls.kits[role] = sub/"tp-gpu-kit"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.w = Path(temp.name)
        self.home = self.w/"user"
        (self.home/".ssh").mkdir(parents=True)
        env = patch.dict(os.environ, HOME=str(self.home), TP_SETUP_TEST=str(self.w/"system"))
        env.start()
        self.addCleanup(env.stop)
        self.quiet = contextlib.redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)
        self.c = load(self.kits["jump"]/"claude-side.py")
        self.g = load(self.kits["gpu"]/"gpu-side.py")
        self.u = self.client()
        self.st = dict(hop1="192.0.2.10", hop1_port=22, hop1_key=key(),
                       switch=dict(switch="192.0.2.20", hostkey=key(), server="192.0.2.30"))

    def client(self):
        return load(self.kits["claude"]/"claude-side/install-tp.py")

    def test_release_byte_stability(self):
        folder = self.w/"archives"
        self.builder.build(folder)
        self.assertEqual(len(list(folder.glob("*.zip"))), 5)
        for f in folder.iterdir():
            self.assertEqual(f.read_bytes(), (self.base/"archives"/f.name).read_bytes())
        with self.assertRaises(FileExistsError):
            self.builder.build(folder)

    def test_roles_and_manifest(self):
        for role, kit in self.kits.items():
            mod = load(kit/("claude-side.py" if role in ("jump","claude") else "gpu-side.py"))
            self.assertTrue(mod.verify_release())
            self.assertEqual(mod.DEPLOY_ROLE, role)
            self.assertEqual(mod.CODE_VER, "TPGPU1")
            meta = json.loads((kit/"release.json").read_text())
            self.assertEqual(set(meta), {"role", "protocol", "release", "files"})
            self.assertEqual(meta["release"], {"jump": "R2.2.4", "claude": "R2.2.4"}.get(role, "R2.2.2"))
            if role == "claude":
                self.assertEqual({str(f.relative_to(kit)) for f in kit.rglob("*") if f.is_file()},
                                 {"claude-side.py","claude-side/tp","claude-side/tp-mode.py","claude-side/install-tp.py",
                                  "release.json","START.md"})
                self.assertFalse(hasattr(mod,"jp_relay"))
                self.assertFalse(hasattr(mod,"jump_role"))
                self.assertFalse(hasattr(mod,"tunnel_start"))
            if role == "gpu":
                for f in mod.CONTAINER_FILES:
                    self.assertTrue((kit/"container"/f).is_file(), f)
                for f in mod.HOST_FILES:
                    self.assertTrue((kit/"host"/f).is_file(), f)
                config = (kit/"container/sshd_config").read_text()
                self.assertNotIn("ForceCommand ", config)
                self.assertNotIn("PermitTTY no", config)
                self.assertIn("Subsystem sftp internal-sftp", config)
                self.assertIn("DisableForwarding yes", config)
                self.assertEqual(config, (self.kits["build"]/"container/sshd_config").read_text())
                # The upgrade note for existing hosts repeats the maintenance command verbatim.
                self.assertIn(mod.vm_ssh_cmd(), (kit/"START.md").read_text())
            if role == "jump":
                self.assertFalse(hasattr(mod,"claude_role"))
            if role == "build":
                dockerfile = (kit/"container/Dockerfile.base").read_text()
                for f in re.findall(r"(?m)^COPY (\S+) ", dockerfile):
                    self.assertTrue((kit/"container"/f).is_file(), f)

    def test_missing_or_mixed_files_rejected(self):
        kit = self.kits["claude"]
        cl = load(kit/"claude-side.py")
        with patch.object(cl,"KIT",str(self.w)):
            for f in kit.rglob("*"):
                if not f.is_file():
                    continue
                dest = self.w/f.relative_to(kit)
                dest.parent.mkdir(exist_ok=True)
                dest.write_bytes(f.read_bytes())
            self.assertTrue(cl.verify_release())
            (self.w/"unlisted").touch()
            self.assertFalse(cl.verify_release())
            (self.w/"unlisted").unlink()
            (self.w/"claude-side/tp").write_bytes(b"altered")
            self.assertFalse(cl.verify_release())

    def test_build_syntax_and_references(self):
        for kit in self.kits.values():
            for path in kit.rglob("*"):
                if not path.is_file():
                    continue
                text = path.read_text()
                if path.suffix == ".py" or text.startswith("#!/usr/bin/python3"):
                    compile(text, str(path), "exec")
                    t = symtable.symtable(text, str(path), "exec")
                    known = set(t.get_identifiers()) | set(dir(builtins)) | {"__file__"}
                    missing = {s.get_name() for scope in nested(t) for s in scope.get_symbols()
                               if s.is_global() and s.is_referenced() and s.get_name() not in known}
                    self.assertFalse(missing, (path.name, missing))
                if text.startswith("#!/bin/sh"):
                    subprocess.run(["sh","-n",path],check=True)
                if path.suffix == ".xml":
                    ET.parse(path)

    def test_no_site_when_roles_overlap(self):
        for field in ("switch", "server"):
            with self.assertRaises(self.c.Fail):
                self.c.site_data(dict(self.st, hop1=self.st["switch"][field]))
        with self.assertRaises(self.c.Fail):
            self.c.site_data(dict(self.st,hop1_key=self.st["switch"]["hostkey"]))
        with self.assertRaises(self.c.Fail):
            self.c.check_access_identity(self.st,dict(hostkey=self.st["switch"]["hostkey"],key=key()))

    def test_dns_alias_collision(self):
        dev = load(self.kits["jump"]/"claude-side.py")
        answers = [(socket.AF_INET,1,6,"",("192.0.2.10",0)),(socket.AF_INET,1,6,"",("192.0.2.20",0))]
        with patch.object(socket,"getaddrinfo",return_value=answers), self.assertRaises(dev.Fail):
            dev.site_data(dict(self.st,hop1="unit.invalid"))
        with patch.object(socket,"getaddrinfo",return_value=[]), self.assertRaises(dev.Fail):
            dev.site_data(dict(self.st,hop1="unit.invalid"))

    def test_one_protocol_and_no_extra_fields(self):
        data = self.c.site_data(self.st)
        code = self.c.code_encode("SITE",data)
        self.assertTrue(code.startswith("TPGPU1-SITE-"))
        self.assertEqual(self.u.code_decode(code,"SITE")[1],data)
        with self.assertRaises(self.u.CodeError):
            self.u.code_decode(code.replace("TPGPU1-", "TPGPU99-"), "SITE")
        with self.assertRaises(ValueError):
            self.c.code_encode("SITE",dict(data,server=self.st["switch"]["server"]))
        with self.assertRaises(self.c.CodeError):
            self.c.code_decode("TPGPU1-SITE-BBBBB-00000000","SITE")

    def test_reject_unverified_host_identity(self):
        c = self.c
        trusted = key()
        with patch.object(c, "keyscan",return_value=[]), self.assertRaises(c.Stop):
            c.verify_hostkey("192.0.2.10",22,trusted,"jump","test")
        with patch.object(c, "keyscan",return_value=[key()]), self.assertRaises(c.Fail):
            c.verify_hostkey("192.0.2.10",22,trusted,"jump","test")
        with patch.object(c, "keyscan",return_value=[trusted]):
            self.assertTrue(c.verify_hostkey("192.0.2.10",22,trusted,"jump","test"))

    def test_switch_hostkey_never_in_access(self):
        data = dict(name="user",entry=24222,user="dev",hostkey=key(),key=key(),tunnel=key())
        with patch.object(self.c,"code_show") as show:
            self.c.show_access("user",data)
            payload = show.call_args[0][1]
            self.assertEqual(set(payload),{"key","name","port","user","hostkey"})
            self.assertNotIn(data["tunnel"],json.dumps(payload))

    def test_access_reissue_requires_current_identity(self):
        c = self.c
        user = dict(name="user", entry=24222, hostkey=key(), key=key(), user="dev")
        st = dict(self.st, users={"user":user})
        with patch.object(c, "pick_name", return_value="user"), patch.object(c, "show_access") as emit, \
             patch.object(c, "local_hostkey", return_value=st["hop1_key"]) as jump_key, \
             patch.object(c, "tunnel_probe") as tunnel:
            for result in ("wrong", "down", "silent"):
                tunnel.return_value = result
                with self.assertRaises(c.Fail):
                    c.jp_show_user(st)
            tunnel.return_value = "ok"
            jump_key.return_value = key()
            with self.assertRaises(c.Fail):
                c.jp_show_user(st)
            jump_key.return_value = st["hop1_key"]
            with patch.dict(user, hostkey=st["switch"]["hostkey"]), self.assertRaises(c.Fail):
                c.jp_show_user(st)
            emit.assert_not_called()
            c.jp_show_user(st)
            emit.assert_called_once_with("user", user)

    def test_protocol_upgrade_and_collision(self):
        c = self.c
        c.STATE_NAME = "jump"
        c.save_state({"done":["site"]})
        c.deployment_state("jump")
        self.assertEqual(c.load_state()["done"], ["site"])
        self.assertEqual(c.load_state()["profile"], "TPGPU1")
        with self.assertRaises(c.Fail):
            c.deployment_state("claude")
        c.save_state({"profile":"TPGPU99"})
        with self.assertRaises(c.Fail):
            c.deployment_state("jump")
        self.assertEqual(c.load_state()["profile"], "TPGPU99")

    def test_client_old_route_early_stop_preserves_evidence(self):
        u = self.u
        Path(u.CONF).write_text("Host tp-hop2\n    HostName 192.0.2.25\n")
        Path(u.KNOWN).write_text("tp-hop2 "+key()+"\n")
        u.save_state({"grant":{"server":"192.0.2.26"}})
        before = {p:p.read_bytes() for p in (self.home/".ssh").iterdir()}
        buf = io.StringIO()
        with patch("builtins.input",side_effect=AssertionError("read code too early")),contextlib.redirect_stdout(buf):
            self.assertEqual(u.main(["install-tp.py"]),1)
        self.assertNotIn("192.0.2.",buf.getvalue())
        self.assertEqual(before,{p:p.read_bytes() for p in (self.home/".ssh").iterdir()})

    def test_include_recursion_and_cycle(self):
        u = self.client()
        d = self.home/".ssh"/"test"
        d.mkdir()
        Path(u.CONFIG).write_text('Host *\n  Include="test/*"\n')
        (d/"other").write_text("Match all\n  Include ~/more\n")
        (self.home/"more").write_text("Host tp-hop2\n")
        with self.assertRaises(u.Fail):
            u.check_old_ssh_files()
        (self.home/"more").write_text("Include config\n")
        with self.assertRaises(u.Fail):
            u.check_old_ssh_files()
        (self.home/"more").write_text("Host lab\n  HostName local.invalid\n")
        u.check_old_ssh_files()

    def test_stop_on_history_and_invalid_state(self):
        u = self.u
        for name in (u.CONF+".bak",u.CONFIG+".bak-tp-gpu",u.CLAUDE_MD+".bak-tp-gpu-test",u.STATE):
            p = Path(name)
            p.parent.mkdir(exist_ok=True)
            p.write_text("TEST_LABEL")
            with self.assertRaises(u.Fail):
                u.check_old_ssh_files()
            self.assertEqual(p.read_text(),"TEST_LABEL")
            p.unlink()
        for bad in ({"grant":{}},{"access":{"server":"TEST"}},{"site":"wrong"}):
            u.save_state(bad)
            with self.assertRaises(u.Fail):
                u.check_old_ssh_files()
        Path(u.STATE).unlink()

    def test_first_install_waiting_for_access(self):
        u = self.u
        with patch.object(u,"check_tools"),patch.object(u,"load_site",return_value=self.c.site_data(self.st)), \
             patch.object(u,"ensure_key",return_value=key()),patch("builtins.input",side_effect=["user",""]):
            self.assertEqual(u.main(["install-tp.py"]),3)
            self.assertFalse(Path(u.CONF).exists())
            self.assertFalse(Path(u.KNOWN).exists())
            self.assertEqual(u.load_state()["profile"],"TPGPU1")

    def test_no_new_artifact_with_old_comment(self):
        u = self.client()
        u.save_state({"profile":"TPGPU1"})
        site = self.c.site_data(self.st)
        acc = dict(port=24222,key=key(),hostkey=key(),user="dev",name="test")
        Path(u.CONF).write_text("# TEST_LOCATION\n"+u.ssh_conf_text(site,acc))
        Path(u.CLAUDE_MD).parent.mkdir()
        Path(u.CLAUDE_MD).write_text("preserve this\n"+u.BEGIN_MARK+"\nTEST_LOCATION\n"+u.END_MARK+"\n")
        u.setup_ssh(site,acc)
        u.ensure_claude_md()
        self.assertFalse(list(self.home.rglob("*.bak*")))
        self.assertTrue(Path(u.CLAUDE_MD).read_text().startswith("preserve this\n"))
        self.assertTrue(all("TEST_LOCATION" not in p.read_text() for p in self.home.rglob("*") if p.is_file()))

    def test_no_device_inventory_in_setup(self):
        dev = self.client()
        buf = io.StringIO()
        with patch.object(dev,"ssh_run",return_value=(0,b"GPU 0 TEST_UUID\n","TEST_LOCATION")) as cmd,\
             contextlib.redirect_stdout(buf):
            self.assertTrue(dev.connection_test({},{}))
        self.assertIn(">/dev/null 2>&1",cmd.call_args[0][0][-1])
        self.assertNotIn("TEST_",buf.getvalue())

    def test_private_key_permissions_and_port(self):
        u = self.u
        Path(u.KEY).write_text("EXAMPLE")
        Path(u.KEY).chmod(0o644)
        with self.assertRaises(u.Fail):
            u.check_old_ssh_files()
        Path(u.KEY).chmod(0o600)
        u.check_old_ssh_files()
        for port in (22, 24221, 24300):
            acc = dict(port=port,key=key(),hostkey=key(),user="dev",name="test")
            with self.assertRaises(u.Fail):
                u.setup_ssh(self.c.site_data(self.st),acc)
            self.assertFalse(Path(u.CONF).exists())

    def test_vpn_template_and_private_state(self):
        g = self.g
        self.assertFalse(g.SERVER)
        for bad in ("","0.0.0.0","127.0.0.1","invalid","192.0.2.1",g.VM_IP,g.HOST_VM_IP):
            self.assertIsNotNone(g.server_error(bad))
        addr = "172.22.0.6"
        g.ROLE = g.STATE_NAME = "gpu"
        with patch.object(g,"ask",return_value=addr),patch.object(g,"local_ipv4s",return_value=[addr]),patch.object(g,"yes",return_value=True):
            g.configure_server({})
        self.assertEqual(g.load_state()["vpn_server"],addr)
        self.assertEqual(os.stat(g.state_file("gpu")).st_mode & 0o777,0o600)
        text = g.kit_text("host/systemd/tp-vm-proxy@.socket",[("@TP_VPN_ADDR@",g.SERVER)])
        self.assertIn("ListenStream="+addr+":%i",text)
        self.assertNotIn("@TP_VPN_ADDR@",text)

    def test_dns_and_nat(self):
        repo = self.kits["gpu"]
        check = load(repo/"host/tp-vm-check.py")
        for case in ("base","enable","missing","domain","forward"):
            xml = ET.parse(repo/"host/tp-vm-network.xml").getroot()
            if case == "enable":
                xml.find("dns").set("enable","yes")
            if case == "missing":
                xml.remove(xml.find("dns"))
            if case in ("domain","forward"):
                ET.SubElement(xml,case)
            errors = []
            check.check_network(xml, errors)
            self.assertEqual(bool(errors),case != "base")

    def test_maintenance_refuses_indeterminate_state_and_direct_start(self):
        g = self.g
        with patch.object(g.socket, "create_connection", side_effect=TimeoutError), self.assertRaises(g.Fail):
            g.tunnel_open()
        with patch.object(g.socket, "create_connection", side_effect=ConnectionRefusedError):
            self.assertFalse(g.tunnel_open())
        with patch.object(g, "run", side_effect=g.Fail("maintenance")) as cmd, self.assertRaises(g.Fail):
            g.compose("up", "-d", "tp-gpu-user1")
        self.assertEqual(cmd.call_count, 1)
        self.assertEqual(cmd.call_args[0][0][-1], "--before-start")
        with patch.object(g, "run") as cmd:
            g.compose("up", "-d", "tp-gpu-user1")
        self.assertEqual(cmd.call_count, 2)
        self.assertEqual(cmd.call_args[0][0][:3], ["docker", "compose", "up"])

    def test_firewall_text(self):
        repo = self.kits["gpu"]
        for name,var,needle in (("host/vm-firewall.sh","SWITCH_IP","tpvm0"),("container/firewall.sh","JUMP_IP","tp-gpu0")):
            r = subprocess.run(["sh",repo/name,"print"],capture_output=True,text=True,check=True,
                               env={**os.environ,var:"192.0.2.18"})
            self.assertIn(needle,r.stdout)
            self.assertIn("ct direction reply return",r.stdout)
            self.assertIn("192.0.2.18",r.stdout)

    def test_authorized_keys_and_grant_check(self):
        g = self.g
        user = dict(n=1,key=key(),active=True,name="audit")
        self.assertEqual(g.key_line(user),user["key"]+" tp:audit\n")
        self.assertFalse(g.key_line(dict(user,active=False)))
        with self.assertRaises(g.Fail):
            g.verify_container_access(user)
        g.write_keys(user)
        with patch.object(g,"vm_kit_pending",return_value=False),patch.object(g,"tunnel_open",return_value=True),self.assertRaises(g.Fail):
            g.verify_container_access(user)
        lines = ["forcecommand none", "permittty yes", "disableforwarding yes",
                 "authorizedkeysfile /etc/tp-gpu/keys/authorized_keys"]
        with patch.object(g, "vm_kit_pending",return_value=False),patch.object(g, "tunnel_open",return_value=False), \
             patch.object(g, "run") as call:
            for omitted in lines:
                call.return_value = subprocess.CompletedProcess([],0,"\n".join(x for x in lines if x != omitted))
                with self.assertRaises(g.Fail):
                    g.verify_container_access(user)
            call.return_value = subprocess.CompletedProcess([],0,"\n".join(lines))
            g.verify_container_access(user)

    def test_own_access_only(self):
        pub = key()
        code = dict(name="audit", key=pub, hostkey=key(), port=24222, user="dev")
        with patch.object(self.u, "code_read", return_value=code):
            self.assertEqual(self.u.read_access("audit",pub),code)
            with self.assertRaises(self.u.Fail):
                self.u.read_access("other",pub)
            with self.assertRaises(self.u.Fail):
                self.u.read_access("audit",key())

    def test_tp_command_set_and_installation(self):
        tp = self.kits["claude"]/"claude-side/tp"
        self.assertEqual(tp.read_bytes(), (ROOT/"claude-side/tp").read_bytes())
        self.assertEqual(set(re.findall(r"(?m)^  ([a-z]+)\)\s+cmd_",tp.read_text())),
                         set("mode up down info data sync run bg log wait ps kill pull push prune sh".split()))
        self.assertIn("tp run",self.u.CLAUDE_BLOCK)
        self.assertIn("tp sync",self.u.CLAUDE_BLOCK)
        with patch.object(self.u.shutil,"which", side_effect=lambda n: None if n=="rsync" else n):
            with self.assertRaises(self.u.Fail):
                self.u.check_tools()

    def test_container_inspection_and_drift(self):
        root = self.kits["gpu"]
        check = load(root/"container/check-containers.py")
        cfg = dict(User="dev",Hostname="tp-gpu-user1",Labels={},
                   Entrypoint=["/usr/local/bin/tp-entrypoint"], Env=["LANG=C.UTF-8"])
        hc = dict(NetworkMode="tp-gpu-net",ReadonlyRootfs=True,CgroupnsMode="private",CapDrop=["ALL"],
                  SecurityOpt=["no-new-privileges:true"],MaskedPaths=["/proc/kcore"],ReadonlyPaths=["/proc/sys"],
                  Sysctls={"net.ipv6.conf.all.disable_ipv6":"1"},Dns=["192.0.2.1"],DnsSearch=["."],
                  Memory=2**30,PidsLimit=128,PortBindings={"2222/tcp":[dict(HostIp="172.31.251.2",HostPort="2222")]})
        data = dict(Type="bind",Source=check.ROOT+"/datasets/reviewed",Destination="/data",RW=False)
        keys = dict(Type="bind",Source=check.ROOT+"/user1/keys",Destination="/etc/tp-gpu/keys",RW=False)
        ins = dict(Config=cfg,HostConfig=hc,Mounts=[keys,data],NetworkSettings={"Networks":{"tp-gpu-net":{}}},
                   Image="sha256:"+"0"*64)
        def errors():
            return check.check_container(ins,"id",False,True)
        self.assertFalse(errors(),errors())
        for d,var,wrong in ((cfg,"Hostname","LAB_ONLY"),(cfg,"Domainname","unit.invalid"),(cfg,"Env",["SITE=LAB_ONLY"]),
                            (hc,"ExtraHosts",["unit.invalid:192.0.2.3"]),(hc,"DnsSearch",["unit.invalid"]),
                            (hc,"Dns",["192.0.2.4"]),(data,"RW",True),(keys,"RW",True),(cfg,"User","other"),
                            (keys,"Source",check.ROOT+"/user2/keys"),(cfg,"Entrypoint",["false"])):
            with patch.dict(d,{var:wrong}):
                self.assertTrue(errors(),var)
        result = json.dumps([dict(Id=ins["Image"],Config=dict(Env=cfg["Env"]))])
        with patch.object(check,"docker",return_value=subprocess.CompletedProcess([],0,result)):
            self.assertFalse(check.check_environments([ins]))
            with patch.dict(cfg,Env=["UNEXPECTED=tag"]):
                self.assertTrue(check.check_environments([ins]))
        with patch.object(check,"maintenance_active",return_value=True),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(check.main(["check","--before-start"]),1)
        with patch.object(check,"maintenance_active",return_value=False):
            self.assertEqual(check.main(["check","--before-start"]),0)

    @unittest.skipUnless(os.path.exists("/usr/sbin/sshd"), "needs the OpenSSH server binary (sshd -t/-T only)")
    def test_jump_claude_source_only_relay(self):
        """跳板機：從 Claude 伺服器的來源只能登入 tp-relay。用真的 sshd -t/-T 檢查，不通過就還原、不重新載入；
        已設定好的跳板機執行這一版時補上；remove jump 時移除。"""
        c = self.c
        d = Path(c.P("/etc/ssh/sshd_config.d"))
        d.mkdir(parents=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.w/"hk")], check=True)
        base = f"HostKey {self.w}/hk\nPidFile {self.w}/pid\nUsePAM no\n"
        cfg, bare = self.w/"sshd_config", self.w/"sshd_config.no-include"
        cfg.write_text(base + f"Include {d}/*.conf\nAllowUsers admin\n")
        bare.write_text(base + "AllowUsers admin\n")
        conf = Path(c.P(c.CLAUDE_SOURCE_CONF))
        c.ROLE = c.STATE_NAME = "jump"
        reloads, real = [], c.run

        def run(cmd, **kw):
            if cmd[0] == "systemctl":
                if cmd[1] != "is-active":
                    reloads.append(cmd[1:])
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real(cmd, **kw)

        def allowed(addr, user="root"):
            r = subprocess.run(["/usr/sbin/sshd", "-T", "-f", str(cfg), "-C", f"user={user},host=x,addr={addr}"],
                               capture_output=True, text=True, check=True)
            return [x.split(" ", 1)[1] for x in r.stdout.splitlines() if x.startswith("allowusers ")]

        st = {"claude": "198.51.100.7,203.0.113.0/28"}
        with patch.dict(os.environ, TP_RELAY_SSHD_CONFIG=str(cfg), TP_RELAY_USER="tp-relay"), \
                patch.object(c, "run", run):
            c.jp_claude_source_missing(st)
            self.assertEqual(conf.read_text(),
                             "Match Address 198.51.100.7,203.0.113.0/28\n    AllowUsers tp-relay\nMatch all\n")
            self.assertEqual([allowed(a, u) for a in ("198.51.100.7", "203.0.113.15") for u in ("root", "tp-relay")],
                             [["tp-relay"]] * 4)
            self.assertEqual(allowed("203.0.113.16"), ["admin"])
            self.assertEqual(reloads, [["reload", "ssh.service"]])
            c.jp_claude_source_missing(st)
            self.assertEqual(len(reloads), 1)
            for other, why in (("Match Address 198.51.100.0/24\n    AllowUsers alice\n", "tp-relay alice"),
                               ("Match User root\n    AllowUsers root\n", "以 root 登入")):
                (d/"50-site.conf").write_text(other)
                with self.assertRaisesRegex(c.Fail, why):
                    c.claude_source("198.51.100.8")
                self.assertTrue(conf.read_text().startswith("Match Address 198.51.100.7,"))
            (d/"50-site.conf").unlink()
            conf.unlink()
            with patch.dict(os.environ, TP_RELAY_SSHD_CONFIG=str(bare)):
                c.jp_claude_source_missing(st)
            self.assertFalse(conf.exists())
            self.assertEqual(len(reloads), 1)
            c.claude_source("198.51.100.8")
            c.claude_source(None)
            self.assertFalse(conf.exists())
            self.assertEqual(allowed("198.51.100.8"), ["admin"])
            self.assertEqual(len(reloads), 3)

    @unittest.skipUnless(os.path.exists("/usr/sbin/sshd"), "needs the OpenSSH server binary (sshd -t/-T only)")
    def test_jump_claude_source_reload_must_succeed(self):
        """sshd 沒有確認重新載入（reload 失敗、沒有在執行、重新載入後停了）時明確報錯、不印成功、不記為完成；
        再執行一次腳本時，檔案內容相同也會再試，成功後才記為完成。換 IP 和移除時失敗，也能再試成功。"""
        c = self.c
        c.ROLE = c.STATE_NAME = "jump"
        d = Path(c.P("/etc/ssh/sshd_config.d"))
        d.mkdir(parents=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.w/"hk")], check=True)
        cfg = self.w/"sshd_config"
        cfg.write_text(f"HostKey {self.w}/hk\nPidFile {self.w}/pid\nUsePAM no\nInclude {d}/*.conf\n")
        conf = Path(c.P(c.CLAUDE_SOURCE_CONF))
        sshd = {"active": True, "rc": 1, "dies": False}
        reloads, real = [], c.run

        def run(cmd, **kw):
            if cmd[0] != "systemctl":
                return real(cmd, **kw)
            if cmd[1] == "is-active":
                return subprocess.CompletedProcess(cmd, 0 if sshd["active"] and cmd[-1] == "ssh.service" else 3, "", "")
            self.assertEqual(cmd[1:], ["reload", "ssh.service"])
            reloads.append(sshd["rc"])
            sshd["active"] = not sshd["dies"]
            return subprocess.CompletedProcess(cmd, sshd["rc"], "", "Job for ssh.service failed." if sshd["rc"] else "")

        def output(fn, *args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                fn(*args)
            return out.getvalue()

        text = lambda frm: f"Match Address {frm}\n    AllowUsers tp-relay\nMatch all\n"
        st = {"claude": "198.51.100.7", "done": ["claude", "from", "relay", "site"],
              "switch": dict(switch="192.0.2.20", port=22, server="192.0.2.30", hostkey=key(), first=2222, last=2229)}
        with patch.dict(os.environ, TP_RELAY_SSHD_CONFIG=str(cfg), TP_RELAY_USER="tp-relay"), \
                patch.object(c, "run", run):
            out = output(c.jp_claude_source_missing, st)
            self.assertIn("✗ sshd 沒有重新載入（systemctl reload ssh.service 失敗，結束碼 1：Job for ssh.service failed.）", out)
            self.assertIn("沒有記為完成", out)
            self.assertNotIn("✓", out)
            self.assertEqual(conf.read_text(), text("198.51.100.7"))
            self.assertNotIn("claude_source", c.load_state())
            sshd["rc"] = 0
            out = output(c.jp_claude_source_missing, st)
            self.assertIn("確認 sshd 已載入", out)
            self.assertIn("✓ 從 198.51.100.7 只能登入 tp-relay：sshd 已重新載入", out)
            self.assertEqual(c.load_state()["claude_source"], "198.51.100.7")
            self.assertEqual(reloads, [1, 0])
            self.assertEqual(output(c.jp_claude_source_missing, st), "")
            self.assertEqual(reloads, [1, 0])
            sshd["active"] = False
            with self.assertRaisesRegex(c.Fail, "ssh.service、sshd.service 都沒有在執行"):
                c.jp_claude_source(st, "198.51.100.7")
            self.assertNotIn("claude_source", c.load_state())
            self.assertEqual(reloads, [1, 0])
            sshd.update(active=True, dies=True)
            with self.assertRaisesRegex(c.Fail, "重新載入後 ssh.service 沒有在執行"):
                c.jp_claude_source(st, "198.51.100.7")
            self.assertNotIn("claude_source", c.load_state())
            sshd.update(active=True, dies=False)
            self.assertIn("✓ 從 198.51.100.7", output(c.jp_claude_source_missing, st))
            self.assertEqual(c.load_state()["claude_source"], "198.51.100.7")
            sshd["rc"] = 1
            with patch.object(c, "relay_setup"), patch("builtins.input", side_effect=["198.51.100.8", "y"]), \
                    self.assertRaisesRegex(c.Fail, "沒有記為完成"):
                c.jp_claude_changed(st)
            saved = c.load_state()
            self.assertEqual((saved["claude"], "claude_source" in saved), ("198.51.100.8", False))
            self.assertEqual(conf.read_text(), text("198.51.100.8"))
            sshd["rc"] = 0
            self.assertIn("✓ 從 198.51.100.8", output(c.jp_claude_source_missing, st))
            self.assertEqual(c.load_state()["claude_source"], "198.51.100.8")
            sshd["rc"] = 1
            with self.assertRaisesRegex(c.Fail, "已經放回"):
                c.claude_source(None)
            self.assertEqual(conf.read_text(), text("198.51.100.8"))
            sshd["rc"] = 0
            c.claude_source(None)
            self.assertFalse(conf.exists())
            self.assertEqual(reloads, [1, 0, 0, 0, 1, 0, 1, 0])


if __name__ == "__main__":
    if os.geteuid() == 0:
        sys.exit("Use an unprivileged disposable Linux test user.")
    unittest.main(verbosity=2)
