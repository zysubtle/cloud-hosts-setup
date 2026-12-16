#!/usr/bin/env python3
"""First-run/retry checks on the role ZIPs. No privileged actions. System commands simulated."""
import ast
import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

if os.getuid() == 0 or not __debug__:
    raise RuntimeError("Use an isolated non-root Linux account without -O")
spec = importlib.util.spec_from_file_location("support",Path(__file__).with_name("regression.py"))
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
key = support.key
SSH_LINES = "forcecommand none\npermittty yes\ndisableforwarding yes\nauthorizedkeysfile /etc/tp-gpu/keys/authorized_keys\n"


def result(cmd, stdout="", rc=0):
    return subprocess.CompletedProcess(cmd, rc, stdout, "")


class FirstRun(unittest.TestCase):
    setUpClass = classmethod(support.Audit.setUpClass.__func__)
    client = support.Audit.client

    def setUp(self):
        support.Audit.setUp(self)
        g = self.g
        self.assertTrue(g.TEST and Path(g.TEST).is_relative_to(self.w))
        g.ROLE = g.STATE_NAME = "vm"
        g.SERVER = "172.22.0.6"
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(g,"yes", return_value=True))
        self.stack.enter_context(patch.object(g,"tunnel_open",return_value=False))
        self.stack.enter_context(patch.object(g,"uid_used",return_value=False))
        self.stack.enter_context(patch.object(g,"ask_mem",return_value=16))
        self.stack.enter_context(patch.object(g,"service_active",return_value=False))
        self.run = self.stack.enter_context(patch.object(g,"run",side_effect=self.cmd))
        self.app = dict(name="audit",key=key(),tunnel=key())
        self.pub = key()
        self.running = False
        self.fail_build = False
        self.fail_smoke = False
        self.loaded = False

    def cmd(self, args, **kw):
        if args[:3] == ["docker","image","inspect"]:
            return result(args, rc=0 if self.loaded else 1)
        if args[:2] == ["docker","load"]:
            self.loaded = True
        if args[:2] == ["docker","run"] and self.fail_smoke:
            raise self.g.Fail("test CUDA failure")
        if args[:3] == ["docker","compose","build"] and self.fail_build:
            raise self.g.Fail("test build failure")
        if args[:2] == ["docker","ps"]:
            return result(args, "tp-gpu-user1\n" if self.running else "")
        if args[:3] == ["systemctl","start","tp-gpu.service"]:
            self.running = True
            Path(self.g.P("/srv/tp-gpu/user1/state/ssh_host_ed25519_key.pub")).write_text(self.pub+"\n")
        if args[:2] == ["docker","exec"]:
            if not self.running:
                raise self.g.Fail("no running container")
            return result(args, SSH_LINES)
        return result(args)

    def add(self):
        with patch("builtins.input", side_effect=[self.g.code_encode("APPLY",self.app)]):
            self.g.vm_add()

    def test_fresh_vm_01(self):
        g = self.g
        g.vm_build({})
        self.assertFalse(g.vm_kit_pending())
        self.assertFalse(g.reg_load()["users"])
        self.add()
        u, = g.reg_load()["users"]
        self.assertEqual((u["uid"],u["port"],u["hostkey"]),(61001,2222,self.pub))
        self.assertFalse(u.get("provisioning"))
        self.assertFalse(g.vm_kit_pending())
        self.assertIn("TPGPU1-GRANT-",self.quiet._new_target.getvalue())
        self.run.reset_mock()
        self.add()
        self.assertFalse(any(x.args[0][:3]==["docker","compose","build"] for x in self.run.call_args_list))

    def test_image_failure_retry(self):
        g = self.g
        self.fail_smoke = True
        with patch.object(g,"ask_moved_file",return_value="fixture.tar.gz"):
            with self.assertRaisesRegex(g.Fail,"test CUDA failure"):
                g.vm_image({})
            self.assertTrue(self.loaded)
            self.run.reset_mock()
            with self.assertRaisesRegex(g.Fail,"test CUDA failure"):
                g.vm_image({})
            self.fail_smoke = False
            g.vm_image({})
            self.assertTrue(any("torch" in str(c.args[0]) for c in self.run.call_args_list))
            self.assertFalse(any(c.args[0][:2]==["docker","load"] for c in self.run.call_args_list))

    def test_first_user_build_retry(self):
        g = self.g
        g.vm_build({})
        self.fail_build = True
        with self.assertRaisesRegex(g.Fail,"test build failure"):
            self.add()
        file = Path(g.P("/srv/tp-gpu/user1/workspace/saved.txt"))
        file.write_text("sample")
        self.assertNotIn("TPGPU1-GRANT-",self.quiet._new_target.getvalue())
        self.fail_build = False
        self.add()
        u, = g.reg_load()["users"]
        self.assertEqual((u["port"],u["hostkey"]),(2222,self.pub))
        self.assertFalse(u.get("provisioning"))
        self.assertEqual(file.read_text(),"sample")
        self.assertIn("TPGPU1-GRANT-",self.quiet._new_target.getvalue())


    def test_maint_rejected_before_image(self):
        g=self.g
        g.tunnel_open.return_value=True
        with self.assertRaises(g.Stop):
            g.vm_image({})
        self.run.assert_not_called()

    def test_active_workload_on_resume_not_rebuilt(self):
        g=self.g
        g.vm_build({})
        self.fail_build=True
        with self.assertRaises(g.Fail):
            self.add()
        self.fail_build=False
        self.cmd(["systemctl","start","tp-gpu.service"])
        self.run.reset_mock()
        self.add()
        self.assertFalse(any(c.args[0][:3]==["docker","compose","build"] for c in self.run.call_args_list))
        self.assertEqual(g.reg_load()["users"][0]["hostkey"],self.pub)

    def test_pending_user_cannot_switch_keys(self):
        g=self.g
        g.vm_build({})
        self.fail_build=True
        with self.assertRaisesRegex(g.Fail,"test build failure"):
            self.add()
        original=g.reg_load()
        self.app["tunnel"]=key()
        with self.assertRaises(g.Fail):
            self.add()
        self.assertEqual(original,g.reg_load())

    def test_new_build_machine(self):
        b=support.load(self.kits["build"]/"gpu-side.py")
        self.assertTrue(b.verify_release())
        with patch.object(b,'run',return_value=result([],"linux/amd64\n")), \
             patch.object(b,'build_base') as make, patch("builtins.input",return_value="1"):
            b.build_role()
            make.assert_called_once()
        with patch.object(b,'run',return_value=result([],"linux/arm64\n")), \
             self.assertRaises(b.Fail):
            b.build_role()

    def test_docker_provision_and_cleanup(self):
        g=self.g
        g.tunnel_open.return_value=True
        def fetch(url):
            return 'deb https://example.invalid/stable/amd64 /\n' if url.endswith(".list") else "fixture"
        with patch.object(g,'pkg_installed',return_value=False),patch.object(g,"fetch",side_effect=fetch), \
             patch.object(g,"apt_get") as apt,patch.object(g,"boot_id",return_value='BOOT-A'):
            st={}
            g.vm_docker(st)
            calls=[x.args for x in apt.call_args_list if x.args[0]=="install"]
            self.assertTrue({"curl","gpg","ca-certificates","nftables"} <= set(calls[0]))
            self.assertIn("docker-buildx-plugin",calls[-1])
            self.assertEqual(st["reboot_after"],"BOOT-A")
            self.assertFalse(Path(g.P(g.APT_PROXY)).exists())
        with patch.object(g,'pkg_installed',return_value=False),patch.object(g,"fetch",side_effect=g.Fail("net")), \
             patch.object(g,"apt_get"), self.assertRaises(g.Fail):
            g.vm_docker({})
        self.assertFalse(Path(g.P(g.APT_PROXY)).exists())

    def test_docker_resume_after_apt(self):
        g=self.g
        with patch.object(g,"pkg_installed",return_value=True),patch.object(g.shutil,'which',return_value='/bin/tool'), \
             patch.object(g,"boot_id",return_value="boot-1"):
            st={}
            g.vm_docker(st)
            self.assertIn(["nvidia-ctk","runtime","configure","--runtime=docker"],[x.args[0] for x in self.run.call_args_list])
            self.assertEqual(st["reboot_after"],"boot-1")

    def test_key_pair_mismatch_preserved(self):
        u=self.u
        u.ensure_key()
        private=Path(u.KEY).read_bytes()
        pub=Path(u.KEY+".pub")
        bogus=key()
        pub.write_text(bogus)
        with self.assertRaises(u.Fail):
            u.ensure_key()
        self.assertEqual(pub.read_text(),bogus)
        self.assertEqual(Path(u.KEY).read_bytes(),private)
        Path(u.KEY).unlink()
        with self.assertRaises(u.Fail):
            u.ensure_key()
        self.assertFalse(Path(u.KEY).exists())

    def test_bad_entry_never_persisted(self):
        u=self.u
        pub=u.ensure_key()
        d=dict(port=22,key=pub,hostkey=key(),user="dev",name="audit")
        u.save_state({"name":"audit"})
        with patch.object(u,"check_tools"),patch.object(u,"load_site",return_value=self.c.site_data(self.st)), \
             patch("builtins.input",return_value=u.code_encode("ACCESS",d)),self.assertRaises(u.Fail):
            u.install()
        self.assertNotIn("access",u.load_state())
        self.assertFalse(Path(u.CONF).exists())

    def test_kit_to_host_and_vm(self):
        g=self.g
        g.STATE_NAME=g.ROLE="gpu"
        g.mkdir("/var/log")
        g.write_file("/proc/cpuinfo","flags : vmx sse2\n")
        g.write_file("/etc/os-release",'VERSION_ID="22.04"\n')
        with patch.object(g,"local_ipv4s",return_value=[g.SERVER]):
            g.gpu_check({})
        for name in ["ports_in_use","domains"]:
            self.stack.enter_context(patch.object(g,name,return_value=[]))
        for name in ["ufw_allow","gpu_firewall"]:
            self.stack.enter_context(patch.object(g,name))
        g.gpu_guard(dict(switch_ip="192.0.2.2"))
        socketfile=Path(g.P("/etc/systemd/system/tp-vm-proxy@.socket")).read_text()
        self.assertIn("ListenStream="+g.SERVER+":%i",socketfile)
        self.assertNotIn("@TP_VPN_ADDR@",socketfile)
        g.write_file("/etc/os-release",'VERSION_ID="24.04"\n')
        with patch.object(g,"local_ipv4s",return_value=[g.VM_IP]):
            g.vm_check({})
        g.vm_build({})
        self.assertFalse(g.vm_kit_pending())

    def test_seven_handoffs_first_account(self):
        # Real generated role scripts, keys, codes, saved state, SSH config, Compose and installer.
        # Only boundaries that would change a host or require connectivity are replaced.
        s=support.load(self.kits["switch"]/"gpu-side.py")
        c=support.load(self.kits["claude"]/"claude-side.py")
        j,g,u=self.c,self.g,self.u
        def mock(m,k,*a,**kw):
            return self.stack.enter_context(patch.object(m,k,*a,**kw))
        def answer(fn, inputs, kind, *args):
            stream=io.StringIO()
            with contextlib.redirect_stdout(stream), patch("builtins.input",side_effect=inputs):
                fn(*args)
            text=stream.getvalue()
            code=re.search("TPGPU1-"+kind+"-[A-Z2-7]+-[0-9A-F]{8}",text)
            self.assertIsNotNone(code,kind)
            return code.group()
        for mod,role in [(j,"jump"),(s,"switch"),(c,"claude")]:
            mod.TEST=str(self.w/role)
            self.assertTrue(mod.verify_release())
            mod.mkdir("/var/log")
            mod.ROLE=mod.STATE_NAME=role
            mod.deployment_state(role)
            mock(mod,"yes",return_value=True)
            mock(mod,"local_ipv4s",return_value=[])
            mock(mod,"verify_hostkey")
            if role!="claude":
                mock(mod,"local_hostkey",return_value=key())
                mock(mod,"local_ssh_port",return_value=22)
                mock(mod,"relay_setup")
                mock(mod,"relay_register",return_value=True)
        js=j.load_state()
        with patch("builtins.input",return_value="192.0.2.5"):
            j.jp_claude(js)
        a=answer(j.jp_from,["192.0.2.10"],"JUMP",js)
        s.SERVER=g.SERVER
        ss=s.load_state()
        mock(s,"relay_current",return_value=("192.0.2.10",[g.SERVER+":2222"]))
        with patch("builtins.input",side_effect=[a]):
            s.sw_relay(ss)
        b=answer(s.sw_code,["192.0.2.20","22"],"SWITCH",ss)
        mock(j,"tunnel_account",return_value=(os.getuid(),os.getgid()))
        mock(j,"relay_prune")
        mock(j,"claude_source")
        mock(j,"remove_old_proxy")
        oldrun=j.run
        def allowed(args,**kw):
            if args[0]=="ssh-keygen":
                return oldrun(args,**kw)
            self.assertEqual(args[0],"systemctl")
            return result(args)
        mock(j,"run",side_effect=allowed)
        with patch("builtins.input",side_effect=[b]):
            j.jp_relay(js)
        site=answer(j.jp_site,["192.0.2.10","22"],"SITE",js)
        with patch("builtins.input",side_effect=[site]):
            c.cl_site(c.load_state())
        u.HERE=c.P("/opt/tp-gpu")
        mock(u,"check_tools")
        Path(u.SSH_DIR).rmdir()
        user=answer(u.main,["audit",""],"USER",["install-tp.py"])
        apply=answer(j.jp_register,[user],"APPLY",js)
        g.vm_build({})
        grant=answer(g.vm_add,[apply],"GRANT")
        self.assertEqual(grant,answer(s.sw_grant,[grant],"GRANT"))
        mock(j,"tunnel_wait",return_value="ok")
        mock(j,"entry_free",return_value=True)
        access=answer(j.jp_grant,[grant],"ACCESS",js)
        mock(u,"connection_test",return_value=True)
        with patch("builtins.input",side_effect=[access]):
            self.assertEqual(u.main(["install-tp.py"]),0)
        self.assertTrue(u.load_state()["done"])
        self.assertEqual(u.load_state()["access"]["port"],24222)
        self.assertEqual(u.load_state()["access"]["hostkey"],self.pub)
        self.assertTrue(Path(u.BIN_DIR,"tp").is_file())
        for root in (self.home,self.w/"claude"):
            for p in root.rglob("*"):
                if p.is_file():
                    for private in (g.SERVER,"192.0.2.20",b,grant):
                        self.assertNotIn(private.encode(),p.read_bytes(),p.name)



    def test_failed_image_export_leaves_kit_usable(self):
        import gzip, shutil
        copy = self.w / "build-copy"
        shutil.copytree(self.kits["build"],copy)
        b=support.load(copy/"gpu-side.py")
        previous = Path.cwd()
        self.addCleanup(os.chdir,previous)
        os.chdir(copy)
        out = copy / "tp-gpu-base.tar.gz"
        out.write_bytes(b"prior-good")
        with patch.object(b,"choose",return_value="1"),patch.object(b,"yes",return_value=False), \
             patch.object(b,"build_base_ready"), \
             patch.object(b,"run",return_value=result([])),patch.object(b.subprocess,"Popen") as popen:
            p=popen.return_value
            p.stdout=io.BytesIO(b"incomplete")
            p.wait.return_value=1
            with self.assertRaises(b.Fail):
                b.build_base()
            self.assertEqual(out.read_bytes(),b"prior-good")
            self.assertTrue(b.verify_release())
            p.stdout=io.BytesIO(b"fresh")
            p.wait.return_value=0
            b.build_base()
            self.assertTrue(b.verify_release())
            self.assertEqual(gzip.decompress(out.read_bytes()),b"fresh")

    def test_vm_handoff_shell_syntax(self):
        g=self.g
        stream=io.StringIO()
        with contextlib.redirect_stdout(stream):
            g.gpu_vm_hint({})
        lines=[s.strip() for s in stream.getvalue().splitlines() if s.strip().startswith(("ssh ","scp "))]
        self.assertGreaterEqual(len(lines),3)
        for line in lines:
            self.assertNotIn("<",line)
            subprocess.run(["sh","-n"],input=line,text=True,check=True)
        self.assertIn("PermitRemoteOpen=",lines[-1])
        # OpenSSH 8.7–9.1 drop the first entry. After that loss all four sites must remain.
        allowed=shlex.split(lines[-1].split("PermitRemoteOpen=",1)[1])[0].split()
        self.assertEqual(allowed[0],allowed[1])
        self.assertEqual(set(allowed[1:]),set(g.APT_SITES.split()))
        self.assertEqual(len(allowed[1:]),4)

    def test_bad_runtime_data_preserved(self):
        g=self.g
        g.write_file("/etc/docker/daemon.json", "{invalid")
        with patch.object(g,"pkg_installed",return_value=True),patch.object(g.shutil,'which',return_value='/bin/tool'), \
             self.assertRaises(g.Fail):
            g.vm_docker({})
        self.assertEqual(Path(g.P("/etc/docker/daemon.json")).read_text(),"{invalid")

    def test_cuda_probe_uses_local_image(self):
        g=self.g
        g.check_base_gpu()
        first,second=[c.args[0] for c in self.run.call_args_list]
        for argv in (first,second):
            self.assertIn("tp-gpu-base:latest",argv)
            self.assertIn("--pull=never",argv)
            self.assertEqual(argv[argv.index("--network")+1],"none")
            self.assertEqual(argv[argv.index("--user")+1],"65534:65534")
            self.assertNotIn("-v",argv)
        code=second[second.index("-c")+1]
        ast.parse(code)
        self.assertIn("device='cuda'",code)




    def _vm_lab(self, state="running", wrong_disk=False, bad_check=False):
        g = self.g
        g.STATE_NAME = g.ROLE = "gpu"
        g.mkdir("/var/log")
        st = dict(done=["image"], admin_key=key(), vm_cpus="2-3", vcpus=2, mem_gb=8,
                  gpu={"addrs":["0000:01:00.0"]})
        g.save_state(st)
        disk = g.P(g.DISK) + (".other" if wrong_disk else "")
        xml = (f"<domain><name>{g.VM_NAME}</name><devices>"
               f"<disk type='file' device='disk'><source file='{disk}'/></disk>"
               "<interface type='network'><source network='tp-vm'/></interface>"
               "<hostdev type='pci'><source><address domain='0x0000' bus='0x01' "
               "slot='0x00' function='0x0'/></source></hostdev></devices></domain>")
        events = []
        def dispatch(args, **kw):
            nonlocal state
            if args[:len(g.VIRSH)] == g.VIRSH:
                op = args[len(g.VIRSH)]
                events.append(op)
                if op == "domstate":
                    return result(args, state+"\n", rc=int(state=="absent"))
                if op == "dumpxml":
                    return result(args,xml)
                if op == "start":
                    state="running"
                return result(args)
            if args[0]=="python3" and args[2].endswith("tp-vm-check.py"):
                events.append(args[3])
                if args[3]=="check":
                    self.assertEqual(kw["input"],xml)
                    if bad_check:
                        raise g.Fail("VM validation failed")
                return result(args)
            if args[0] == "virt-install":
                state = "running"
            events.append(args[0])
            return result(args)
        self.run.side_effect=dispatch
        return st,events

    def test_vm_recheck_failure_not_marked_done(self):
        g = self.g
        st,events=self._vm_lab(bad_check=True)
        with self.assertRaisesRegex(g.Fail,"VM validation failed"):
            g.run_steps(st,[("vm","test",g.gpu_vm)])
        self.assertNotIn("vm",g.load_state()["done"])
        self.assertNotIn("autostart",events)
        self.assertNotIn("virt-install",events)

    def test_vm_stopped_requires_confirmation(self):
        g = self.g
        st,events=self._vm_lab("shut off")
        g.yes.return_value=False
        with self.assertRaises(g.Stop):
            g.run_steps(st,[("vm","test",g.gpu_vm)])
        self.assertNotIn("start",events)
        self.assertNotIn("autostart",events)
        self.assertNotIn("vm",g.load_state()["done"])
        self.assertFalse(g.yes.call_args.args[1])

    def test_vm_resume_checks_before_start(self):
        g = self.g
        st,events=self._vm_lab("shut off")
        g.run_steps(st,[("vm","test",g.gpu_vm)])
        self.assertIn("start",events)
        self.assertLess(events.index("check"),events.index("start"))
        self.assertLess(events.index("start"),events.index("guard"))
        self.assertLess(events.index("guard"),events.index("autostart"))
        self.assertNotIn("virt-install",events)
        self.assertIn("vm",g.load_state()["done"])

    def test_vm_running_no_restart(self):
        g = self.g
        st,events=self._vm_lab()
        g.gpu_vm(st)
        self.assertIn("check",events)
        self.assertIn("guard",events)
        self.assertNotIn("start",events)
        self.assertNotIn("virt-install",events)

    def test_vm_fresh_creation(self):
        g = self.g
        st,events=self._vm_lab("absent")
        with patch("builtins.input",return_value=st["admin_key"]):
            g.gpu_vm(st)
        self.assertEqual(events.count("virt-install"),1)
        self.assertEqual(events.count("cloud-localds"),1)
        self.assertNotIn("start",events)
        self.assertLess(events.index("check"),events.index("autostart"))

    def test_vm_other_disk_untouched(self):
        g = self.g
        st,events=self._vm_lab("shut off",wrong_disk=True)
        with self.assertRaises(g.Fail):
            g.gpu_vm(st)
        self.assertFalse(set(events)&{"autostart","start","virt-install"})

    def test_handoff_stopped_no_ssh_wait(self):
        g = self.g
        st,events=self._vm_lab("shut off")
        st["done"].append("vm")
        g.yes.return_value=False
        with patch.object(g,"keyscan",return_value=[key()]) as scan,self.assertRaises(g.Stop):
            g.gpu_handoff(st)
        scan.assert_not_called()
        self.assertNotIn("start",events)

    def _break_compose(self):
        g = self.g
        g.vm_build({})
        dest = g.BUILD+"/compose.yaml"
        old = g.write_file
        def fault(path,*args,**kw):
            if path==dest:
                raise OSError("simulated interruption")
            return old(path,*args,**kw)
        with patch.object(g,"write_file",side_effect=fault),self.assertRaises(OSError):
            self.add()
        self.assertTrue(g.reg_load()["users"][0]["provisioning"])
        self.assertNotIn("TPGPU1-GRANT-",self.quiet._new_target.getvalue())
        return Path(g.P(dest))

    def test_resume_between_registry_and_compose(self):
        g=self.g
        compose=self._break_compose()
        saved=Path(g.P("/srv/tp-gpu/user1/workspace/kept.txt"))
        saved.write_text("keep")
        self.add()
        u,=g.reg_load()["users"]
        self.assertEqual((u["uid"],u["port"],u["hostkey"]),(61001,2222,self.pub))
        self.assertEqual(saved.read_text(),"keep")
        self.assertIn("tp-gpu-user1:",compose.read_text())
        self.assertIn("TPGPU1-GRANT-",self.quiet._new_target.getvalue())
        self.assertFalse(g.vm_kit_pending())

    def test_resume_wont_replace_edited_compose_or_other_script(self):
        g=self.g
        compose=self._break_compose()
        draft=compose.read_text()
        for file in [compose,compose.parent/"Dockerfile"]:
            orig=file.read_text()
            changed=orig+"# manual\n"
            file.write_text(changed)
            with self.assertRaises(g.Fail):
                self.add()
            self.assertEqual(file.read_text(),changed)
            file.write_text(orig)
            self.assertEqual(compose.read_text(),draft)
        self.assertNotIn("TPGPU1-GRANT-",self.quiet._new_target.getvalue())

    def test_resume_wont_replace_identity(self):
        g=self.g
        compose=self._break_compose()
        old=compose.read_bytes()
        before=g.reg_load()
        self.app["key"]=key()
        with self.assertRaises(g.Fail):
            self.add()
        self.assertEqual(before,g.reg_load())
        self.assertEqual(old,compose.read_bytes())
        self.assertFalse(self.running)




    def test_vm_checks_real_xml_parser(self):
        # Exercise the actual released libvirt checker against a disposable sysfs fixture.
        g=self.g
        g.STATE_NAME=g.ROLE="gpu"
        sysfs=self.w/"pci"
        ids=["0000:01:00.0","0000:01:00.1"]
        for a,cl in zip(ids,("0x030000","0x040300")):
            leaf=sysfs/a
            leaf.mkdir(parents=True)
            (leaf/"vendor").write_text("0x10de\n")
            (leaf/"class").write_text(cl+"\n")
        res=self.w/"reserve"
        res.write_text("VM_CPUS=2-3\nHOST_CPUS=0-1\nHUGEPAGES=4096\nGPU="+",".join(ids)+"\n")
        env=dict(os.environ,TP_VM_TEST="1",TP_VM_SYS_PCI=str(sysfs),TP_VM_IMAGES=g.P(g.IMAGES),
                 TP_VM_RESERVE=str(res))
        xml=f"""<domain type="kvm"><name>{g.VM_NAME}</name>
        <memory unit="KiB">8388608</memory><memoryBacking><hugepages/></memoryBacking>
        <vcpu placement="static" cpuset="2-3">2</vcpu><devices>
        <emulator>/usr/bin/qemu-system-x86_64</emulator>
        <disk type="file" device="disk"><source file="{g.P(g.DISK)}"/></disk>
        <disk type="file" device="cdrom"><source file="{g.P(g.SEED)}"/></disk>
        <interface type="network"><source network="tp-vm" bridge="tpvm0"/></interface>
        <hostdev mode="subsystem" type="pci"><source><address domain="0x0000" bus="0x01"
          slot="0x00" function="0x0"/></source></hostdev>
        <hostdev mode="subsystem" type="pci"><source><address domain="0x0000" bus="0x01"
          slot="0x00" function="0x1"/></source></hostdev></devices></domain>"""
        st=dict(admin_key=key(),gpu={"addrs":ids})
        def dispatch(args,**kw):
            self.assertEqual(args[-2:],["check","-"])
            proc=subprocess.run([sys.executable,"-IB",self.kits["gpu"]/"host/tp-vm-check.py","check","-"],
                                input=kw["input"],env=env,text=True,capture_output=True)
            if proc.returncode:
                raise g.Fail(proc.stderr or proc.stdout)
            return proc
        self.run.side_effect=dispatch
        with patch.object(g,"vm_xml",return_value=xml):
            g.check_install_vm(st,False)
            with self.assertRaises(g.Fail):
                g.check_install_vm(dict(st,gpu={"addrs":[ids[0]]}),True)
        for bad in (xml.replace('network="tp-vm"','network="other"'),
                    xml.replace('cpuset="2-3"','cpuset="0-1"'),xml.replace("<hugepages/>",""),""):
            with patch.object(g,"vm_xml",return_value=bad),self.assertRaises(g.Fail):
                g.check_install_vm(st,False)

    def test_vm_paused_is_not_restarted(self):
        g=self.g
        st,events=self._vm_lab("paused")
        with self.assertRaises(g.Fail):
            g.gpu_vm(st)
        self.assertFalse(set(events)&{"autostart","start","virt-install"})

    def test_vm_guard_rechecked_after_interruption(self):
        g=self.g
        st,events=self._vm_lab()
        dispatch=self.run.side_effect
        def fault(args,**kw):
            r=dispatch(args,**kw)
            if args[-1]=="guard":
                raise g.Fail("simulated guard failure")
            return r
        self.run.side_effect=fault
        with self.assertRaisesRegex(g.Fail,"simulated guard failure"):
            g.run_steps(st,[("vm","test",g.gpu_vm)])
        self.assertNotIn("vm",g.load_state()["done"])
        self.assertNotIn("autostart",events)
        self.run.side_effect=dispatch
        g.run_steps(g.load_state(),[("vm","test",g.gpu_vm)])
        self.assertEqual(events.count("guard"),2)
        self.assertIn("vm",g.load_state()["done"])
        self.assertFalse(set(events)&{"start","virt-install"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
