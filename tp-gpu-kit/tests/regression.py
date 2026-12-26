#!/usr/bin/env python3
"""Offline regression tests. No sudo, no Docker daemon or network needed."""
import base64
import builtins
import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess
import symtable
import sys
import tempfile
import threading
import types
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
            self.assertEqual(meta["release"], {"gpu": "R2.3.4", "claude": "R2.2.6", "jump": "R2.3.6",
                                               "build": "R2.2.4"}.get(role, "R2.2.2"))
            # R2.3.0：直連只放進跳板包和 GPU 包；Switch、build、Claude 包和以前的相同，不認得兩個新代碼
            script = "claude-side.py" if role in ("jump", "claude") else "gpu-side.py"
            direct = role in ("jump", "gpu")
            for name in ("DIRECT_USER", "direct_account", "journal_tail"):
                self.assertEqual(hasattr(mod, name), direct, (role, name))
            self.assertEqual({"DKEY", "DIRECT"} <= set(mod.CODE_NAMES), direct, role)
            for word in ("直連", "tp-direct", "tp-entry@", "DKEY"):
                self.assertEqual(word in (kit/script).read_text(encoding="utf-8"),
                                 direct and not (role == "gpu" and word == "tp-entry@"), (role, word))
            # R2.3.5：移除同事時核對實際的結果，只在跳板包
            for name in ("jp_direct", "direct_sshd", "entry_start", "jp_move", "jp_route", "user_off", "end_logins", "leftovers",
                         "unit_off", "entry_closed"):
                self.assertEqual(hasattr(mod, name), role == "jump", (role, name))
            # R2.3.2：換直連的設定、連不上就換回來，只在 GPU 包；R2.3.3：檔案不完整時先補回來、看實際連著哪一台，也是；
            # R2.3.4：檔案彼此、和記下的直連碼對不對得上，也是
            for name in ("gpu_direct", "direct_connect", "direct_drop_switch", "vm_admin_keys", "no_switch", "direct_guard",
                         "direct_replace", "direct_request", "direct_follow", "direct_kit_unit", "DIRECT_CHANGE",
                         "direct_mend", "direct_damage", "direct_apart", "direct_kit_check", "direct_kit_program",
                         "direct_right", "direct_wrong", "direct_other_key"):
                self.assertEqual(hasattr(mod, name), role == "gpu", (role, name))
            for f in ("host/tp-direct-change.py", "host/systemd/tp-direct-change.service"):
                self.assertEqual((kit/f).is_file(), role == "gpu", (role, f))
                if role == "gpu":
                    self.assertEqual((kit/f).read_bytes(), (ROOT/f).read_bytes())
            self.assertEqual({str(f.relative_to(kit)) for f in kit.rglob("tp-*@*") if "entry" in f.name or "direct" in f.name},
                             {"jump": {"claude-side/systemd/tp-entry@.socket", "claude-side/systemd/tp-entry@.service"},
                              "gpu": {"host/systemd/tp-direct@.service"}}.get(role, set()))
            if role in ("switch", "gpu", "build"):
                # 補齊 Docker、建置前檢查只放進 build 包；Switch 包和 R2.2.2 相同
                for name in ("build_ready", "build_base_ready", "build_site_ok", "BUILD_SITES"):
                    self.assertEqual(hasattr(mod, name), role == "build", (role, name))
                # 指定資料夾、放入資料只放進 GPU 包（Switch、build 包和 R2.2.4 相同）
                # R2.2.6：GPU 伺服器上一步放入（put、put-vm）和放入記錄也只在 GPU 包
                # R2.2.7：放入資料的選單（資料夾、同事、專案）也只在 GPU 包
                for name in ("vm_export", "export_open", "export_remove_items", "put_data", "put_run", "EXPORT",
                             "put_main", "put_host", "put_vm", "put_record", "PUT_RECORDS",
                             "put_targets", "put_menu", "put_browse", "PutKeys", "select"):
                    self.assertEqual(hasattr(mod, name), role == "gpu", (role, name))
                text = (kit/"gpu-side.py").read_text(encoding="utf-8")
                for word in ("/srv/tp-gpu/export", "tp-gpu-export", "incoming", "放入資料", "指定資料夾",
                             "gpu-side.py put [資料夾]", "put_main(args)", "put-vm", "\\x1b[?25l"):
                    self.assertEqual(word in text, role == "gpu", (role, word))
                self.assertEqual((kit/"container/tp-gpu-export.py").is_file(), role == "gpu", role)
            if role == "claude":
                self.assertEqual({str(f.relative_to(kit)) for f in kit.rglob("*") if f.is_file()},
                                 {"claude-side.py","claude-side/tp","claude-side/tp-mode.py","claude-side/install-tp.py",
                                  "claude-side/tp-env.py","release.json","START.md"})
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

    def test_preflight_names_the_file_and_the_fix(self):
        u = self.u
        def stop():
            with self.assertRaises(u.Fail) as e:
                u.check_old_ssh_files()
            text = str(e.exception)
            self.assertNotIn("192.0.2.", text)        # names and line numbers only, never the content
            self.assertNotIn("TEST_LABEL", text)
            self.assertIn("未開通新權限", text)
            self.assertIn("\n  處理方法：", text)
            return text
        Path(u.CONFIG+".bak-tp-gpu").write_text("TEST_LABEL\n")
        Path(u.CONF+".bak").write_text("TEST_LABEL\n")
        text = stop()
        self.assertIn("~/.ssh/tp-gpu.conf.bak、~/.ssh/config.bak-tp-gpu 是以前安裝 tp 時留下的備份或暫存檔", text)
        self.assertIn(u.FIX_LEFTOVER, text)
        for p in (u.CONFIG+".bak-tp-gpu", u.CONF+".bak"):
            self.assertEqual(Path(p).read_text(), "TEST_LABEL\n")
            Path(p).unlink()
        Path(u.CONFIG).write_text("Host lab\n  HostName 192.0.2.24\nHost tp-hop2\n  HostName 192.0.2.25\n")
        text = stop()
        self.assertIn("~/.ssh/config 第 3 行有舊版直接連 Switch 的設定", text)
        self.assertIn(u.FIX_OLD, text)
        Path(u.CONFIG).write_bytes(b"Host lab\n\xff\n")
        self.assertIn("~/.ssh/config 讀不到，或不是 UTF-8 文字", stop())
        Path(u.CONFIG).write_text("Host lab\n  Include $HOME/x\n")
        self.assertIn("~/.ssh/config 第 2 行的 Include 用了", stop())
        outside = self.w/"elsewhere.conf"
        outside.write_text("Host tp-hop2\n")
        Path(u.CONFIG).write_text(f"Include {outside}\n")
        text = stop()
        self.assertIn(f"{outside} 第 1 行有舊版直接連 Switch 的設定", text)
        self.assertIn(u.FIX_OUTSIDE, text)
        Path(u.CONFIG).write_text("Host lab\n")
        Path(u.CLAUDE_MD).parent.mkdir(exist_ok=True)
        Path(u.CLAUDE_MD).write_text("# notes\nTPGPU1-GRANT-TEST_LABEL\n")
        self.assertIn("~/.claude/CLAUDE.md 第 2 行有 Switch 碼或開通碼", stop())
        Path(u.CLAUDE_MD).unlink()
        (self.w/"real.conf").write_text("Host tp-hop1\nHost tp-gpu\n")
        os.symlink(self.w/"real.conf", u.CONF)
        text = stop()
        self.assertIn("~/.ssh/tp-gpu.conf 是符號連結", text)
        self.assertIn("cp ~/.ssh/tp-gpu.conf ~/.ssh/tp-gpu.conf.real && mv ~/.ssh/tp-gpu.conf.real ~/.ssh/tp-gpu.conf", text)
        os.unlink(u.CONF)
        u.save_state({"grant":{"server":"192.0.2.26"}})
        self.assertIn("~/.ssh/tp-gpu.json（tp 的進度紀錄）的內容不是這一版能驗證的格式", stop())
        Path(u.STATE).unlink()
        Path(u.KNOWN).write_text("tp-hop1 "+key()+"\nlab "+key()+"\n")
        self.assertIn("~/.ssh/tp-gpu.known_hosts（tp 的主機金鑰檔）第 2 行不是 tp-hop1、tp-gpu 的金鑰", stop())
        Path(u.KNOWN).unlink()
        Path(u.KEY).write_text("TEST_LABEL\n")
        os.chmod(u.KEY, 0o644)
        self.assertIn("~/.ssh/tp_gpu_ed25519（tp 的私鑰）權限太寬", stop())
        Path(u.KEY).unlink()
        Path(u.CONF).write_text("Host tp-hop1\nHost lab\n")
        self.assertIn("~/.ssh/tp-gpu.conf 的 Host 不是安裝程式寫的那兩個", stop())
        Path(u.CONF).unlink()
        tp = Path(u.BIN_DIR)/"tp"
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text("#!/bin/sh\necho TEST_LABEL\n")
        self.assertIn("~/.local/bin/tp 不是這個安裝程式裝的 tp", stop())
        tp.unlink()
        u.check_old_ssh_files()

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
        with patch.object(g,"ask",return_value=addr),patch.object(g,"local_ipv4s",return_value=[addr]),patch.object(g,"yes",return_value=True), \
             patch.object(g,"choose",return_value="2") as route:         # a new host is asked for its path first
            g.configure_server({})
        self.assertEqual(route.call_count,1)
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
                         set("mode up down info data sync run bg log wait ps kill pull push prune sh env".split()))
        self.assertIn("tp run",self.u.CLAUDE_BLOCK)
        self.assertIn("tp sync",self.u.CLAUDE_BLOCK)
        # Missing packages are installed with tp env, not by asking the administrator first.
        for text in ("requirements.txt", "apt.txt", "tp env --check", "tp env --yes", "tp-env.lock"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        # What the checks cover: tp-env-check.sh fails on any line or pipeline command; only a gcc tp env installed
        # is compiled with.
        for text in ("`bash -e -o pipefail`", "任何一行或管線裡任何一個指令失敗都算沒通過", "gcc 是 `tp env` 裝進環境的才編譯",
                     "`apt.txt` 列了 gcc 但映像已經有時不做這項"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        # gpu mode: read-only commands may be joined with |, which tp run, tp bg and tp sh may not use.
        for text in ("`|` 接起來", "`tp log`、`tp ps`", "`2>&1`、`2>/dev/null`", "`tp run`、`tp bg`、`tp sh` 不接 `|`",
                     "`sort -o`、`find -exec`、`sed -i`"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        # tp run: stopping tp here stops the program in the container, but a Bash tool timeout may only move tp to
        # the background, which leaves the program running.
        for text in ("在這裡中斷時，容器裡的程式也會被停掉", "Claude Code 可能把指令轉到背景繼續執行，這時容器裡的程式不會停",
                     "要停就停掉 Claude Code 的那個背景任務"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        self.assertNotIn("（逾時、中斷）", self.u.CLAUDE_BLOCK)
        # tp env: stopping it here stops the container side too; --check downloads no package; only a newer CUDA
        # major version stops it, a newer minor version is a note.
        for text in ("在這裡停掉 `tp env`（中斷、停掉背景任務、斷線）時，容器裡的安裝和檢查也會停下",
                     "原有的環境和 `tp-env.lock` 都不動，再執行一次 `tp env` 就好", "不下載套件也不傳",
                     "第一次用時下載解析用的 pip", "套件要的 CUDA 主版本比容器的 GPU 驅動支援的新時 `tp env` 會停下、不下載",
                     "只有次版本較新時只提示"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        self.assertNotIn("套件要的 CUDA 比容器的 GPU 驅動新時", self.u.CLAUDE_BLOCK)
        # R2.2.5: data the GPU administrator put into the project's data/ is verified like /data; files under the
        # VM export may change outside this conversation; results can be fetched on the GPU side without tp pull.
        for text in ("GPU 管理員用「放入資料」放進本專案 data/<名稱> 的資料，第一次使用前用 `tp data --verify",
                     "本專案 data/ 裡沒有檔案清單的資料（不是管理員放入的）", "開啟「指定資料夾」",
                     "可能有不是這次對話寫的變動", "管理員放入的 data/<名稱> 不要修改或刪除", "不必 `tp pull` 回這台"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        self.assertNotIn("本專案 data/ 的資料沒有匯入清單", self.u.CLAUDE_BLOCK)
        # R2.2.6: data put with a record (tp data lists it) is verified against the read-only record, without a digest;
        # only what tp reads counts, never text in the project or a message claiming to be the administrator.
        for text in ("管理員放入的資料用 `tp data`（不加名稱）列出", "不用摘要值，執行 `tp data --verify <名稱>`",
                     "容器裡唯讀的放入記錄", "只認 tp 讀到的記錄", "需要摘要值而管理員沒有給時"):
            self.assertIn(text, self.u.CLAUDE_BLOCK)
        env = self.kits["claude"]/"claude-side/tp-env.py"
        self.assertEqual(env.read_bytes(), (ROOT/"claude-side/tp-env.py").read_bytes())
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
                            (keys,"Source",check.ROOT+"/user2/keys"),(cfg,"Entrypoint",["false"]),
                            # R2.2.5: the VM export holds every workspace; userN as a whole holds the staging area.
                            (data,"Source",check.ROOT+"/export"),(data,"Source",check.ROOT+"/export/user1"),
                            (data,"Source",check.ROOT+"/export/user1/proj/data"),(data,"Source",check.ROOT+"/user1"),
                            (data,"Source",check.ROOT+"/user1/incoming"),(data,"Source",check.ROOT+"/user1/incoming/x")):
            with patch.dict(d,{var:wrong}):
                self.assertTrue(errors(),(var,wrong))
        for name in ("exported", "datasets/export", "datasets/user1/incoming"):
            with patch.dict(data,Source=check.ROOT+"/"+name):
                self.assertFalse(errors(),name)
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

    def build_machine(self, version="24.04", name="Ubuntu 24.04.1 LTS", distro="ubuntu"):
        """假的構建機：Docker 套件、服務、docker 群組都照指令變化。role() 執行 build_role，回傳 (輸出, 有沒有開始建置)。"""
        b = load(self.kits["build"]/"gpu-side.py")
        self.assertTrue(b.TEST)
        etc = Path(b.P("/etc"))
        etc.mkdir(parents=True, exist_ok=True)
        (etc/"group").write_text("root:x:0:\nadm:x:4:\n")
        (etc/"os-release").write_text(f'ID={distro}\nVERSION_ID="{version}"\nPRETTY_NAME="{name}"\n')
        m = types.SimpleNamespace(docker=False, running=False, root=False, pkgs={"ca-certificates"},
                                  groups=[os.getgid()], cmds=[], b=b, etc=etc)

        def docker_group():
            for line in (etc/"group").read_text().splitlines():
                f = line.split(":")
                if f[0] == "docker":
                    return line, int(f[2]), [x for x in f[3].split(",") if x]
            return None

        def run(cmd, **kw):
            if cmd[0] == "dpkg-query":
                have = cmd[-1] in m.pkgs
                return subprocess.CompletedProcess(cmd, 0 if have else 1, "ii " if have else "", "")
            if cmd[:2] == ["docker", "version"]:
                if not m.docker:
                    raise b.Fail("找不到指令 docker")
                if not m.running:
                    return subprocess.CompletedProcess(cmd, 1, "/\n", "Cannot connect to the Docker daemon at "
                                                       "unix:///var/run/docker.sock. Is the docker daemon running?")
                g = docker_group()
                if m.root or (g and g[1] in m.groups):
                    return subprocess.CompletedProcess(cmd, 0, "linux/amd64\n", "")
                return subprocess.CompletedProcess(cmd, 1, "", "permission denied while trying to connect to the "
                                                   "Docker daemon socket at unix:///var/run/docker.sock")
            m.cmds.append(cmd)
            if cmd[0] == "curl":
                return subprocess.CompletedProcess(cmd, 0, "-----BEGIN PGP PUBLIC KEY BLOCK-----\nfixture\n", "")
            if cmd[0] == "apt-get" and "install" in cmd:
                pkgs = cmd[cmd.index("-y") + 1:]
                m.pkgs.update(pkgs)
                if "docker-ce" in pkgs:           # 套件安裝時建立 docker 群組並啟動服務
                    m.docker = m.running = True
                    with open(etc/"group", "a") as f:
                        f.write("docker:x:988:\n")
            elif cmd[:3] == ["systemctl", "enable", "--now"]:
                m.running = True
            elif cmd[0] == "usermod":
                line, gid, members = docker_group()
                (etc/"group").write_text((etc/"group").read_text().replace(
                    line, f"docker:x:{gid}:{','.join(members + [cmd[-1]])}"))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def role(*answers, root=False, sudo_user="", machine="x86_64"):
            m.root = root
            out = io.StringIO()
            uname = types.SimpleNamespace(machine=machine)
            with patch.object(b, "run", run), patch.object(b, "build_base") as base, \
                    patch.object(b.os, "geteuid", return_value=0 if root else os.getuid()), \
                    patch.object(b.os, "getgroups", return_value=list(m.groups)), \
                    patch.object(b.os, "uname", return_value=uname), \
                    patch.dict(os.environ, SUDO_USER=sudo_user), \
                    patch("builtins.input", side_effect=list(answers)), contextlib.redirect_stdout(out):
                try:
                    b.build_role()
                finally:
                    m.out = out.getvalue()
            return m.out, base.called

        m.role = role
        m.docker_group = docker_group
        return m

    def test_build_machine_installs_docker_with_sudo(self):
        """全新的 Ubuntu 構建機：一般帳號只說明缺 Docker、不動系統；用 sudo 執行時列出要做的事，問過才安裝 Docker、
        啟動服務、把帳號加進 docker 群組，做完先不建置；重新登入以後一般帳號照原來的流程建置。"""
        m = self.build_machine()
        b, me = m.b, pwd.getpwuid(os.getuid()).pw_name
        with self.assertRaisesRegex(b.Fail, r"這台還沒有 Docker。請改用 sudo 執行一次：sudo python3 -I gpu-side.py build"):
            m.role()
        with self.assertRaisesRegex(b.Stop, "選擇先不補齊"):
            m.role("n", root=True, sudo_user=me)
        self.assertEqual(m.cmds, [])
        self.assertIn("1. 從 Docker 官方的套件庫（download.docker.com）安裝 docker-ce、docker-ce-cli、containerd.io、"
                      "docker-buildx-plugin", m.out)
        self.assertIn("2. 啟動 Docker 服務", m.out)
        self.assertIn(f"3. 把 {me} 加進 docker 群組", m.out)

        out, built = m.role("y", root=True, sudo_user=me)
        apt = ["apt-get", "-o", "DPkg::Lock::Timeout=600"]
        self.assertEqual(m.cmds, [apt + ["update"], apt + ["install", "-y", "curl"],
                                  ["curl", "-fsSL", "https://download.docker.com/linux/ubuntu/gpg"],
                                  apt + ["update"],
                                  apt + ["install", "-y", "docker-ce", "docker-ce-cli", "containerd.io",
                                         "docker-buildx-plugin"],
                                  ["systemctl", "enable", "--now", "docker"], ["usermod", "-aG", "docker", me]])
        self.assertEqual(Path(b.P("/etc/apt/keyrings/docker.asc")).read_text(),
                         "-----BEGIN PGP PUBLIC KEY BLOCK-----\nfixture\n")
        self.assertEqual(Path(b.P("/etc/apt/sources.list.d/docker.list")).read_text(),
                         "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] "
                         "https://download.docker.com/linux/ubuntu noble stable\n")
        self.assertEqual(m.docker_group()[2], [me])
        self.assertIn(f"✓ Docker 可以用了，{me} 也在 docker 群組裡", out)
        self.assertIn(f"接下來：{me} 先登出再登入（加進 docker 群組要重新登入才生效），再用 {me} 執行（不用 sudo）：\n"
                      "  python3 -I gpu-side.py build\n", out)
        self.assertFalse(built)                 # 補齊以後先不建置，也不用 root 建置

        installed = list(m.cmds)
        with self.assertRaisesRegex(b.Fail, f"{me} 已經加進 docker 群組，但這次登入還沒生效：請登出再登入"):
            m.role()
        m.groups.append(988)                    # 重新登入以後
        out, built = m.role("1")
        self.assertTrue(built)
        self.assertNotIn("補齊", out)
        out, built = m.role("1", root=True, sudo_user=me)
        self.assertTrue(built)                  # 什麼都不缺時，用 sudo 執行和以前一樣直接建置
        self.assertEqual(m.cmds, installed)

    def test_build_machine_partial_or_unsupported(self):
        """只缺一部分時只補那一部分；不支援的系統、不是 x86_64 時說明後停下，不動系統。"""
        m = self.build_machine("12", "Debian GNU/Linux 12 (bookworm)", "debian")
        b, me = m.b, pwd.getpwuid(os.getuid()).pw_name
        for kw in ({}, {"root": True, "sudo_user": me}):
            with self.assertRaisesRegex(b.Fail, r"腳本只會在 Ubuntu 22.04、24.04 自動安裝 Docker，這台是 Debian GNU/Linux 12 "
                                                r"\(bookworm\)：請照 Docker 官方文件安裝 Docker Engine 和 Buildx，"
                                                f"把 {me} 加進 docker 群組"):
                m.role(**kw)
        with self.assertRaisesRegex(b.Fail, "這台的 CPU 是 aarch64"):
            m.role(root=True, sudo_user=me, machine="aarch64")
        self.assertEqual(m.cmds, [])

        m = self.build_machine("22.04", "Ubuntu 22.04.5 LTS")
        b = m.b
        out, built = m.role("y", root=True)     # 直接用 root 登入：沒有要加進 docker 群組的帳號
        self.assertFalse(built)
        self.assertEqual([c[0] for c in m.cmds], ["apt-get", "apt-get", "curl", "apt-get", "apt-get", "systemctl"])
        self.assertIn(" jammy stable\n", Path(b.P("/etc/apt/sources.list.d/docker.list")).read_text())
        self.assertNotIn("docker 群組", out)
        self.assertIn("接下來再執行一次：\n  python3 -I gpu-side.py build\n", out)

        m.cmds.clear()
        out, built = m.role("y", root=True, sudo_user=me)        # 只差帳號不在 docker 群組
        self.assertIn(f"1. 把 {me} 加進 docker 群組", out)
        self.assertNotIn("從 Docker 官方的套件庫", out)
        self.assertNotIn("啟動 Docker 服務", out)
        self.assertEqual(m.cmds, [["usermod", "-aG", "docker", me]])
        self.assertIn(f"接下來：{me} 先登出再登入", out)
        m.groups.append(988)

        m.running = False                       # Docker 服務停了
        m.cmds.clear()
        with self.assertRaisesRegex(b.Fail, f"{me} 還不能使用 Docker（Cannot connect to the Docker daemon at "
                                            r"unix:///var/run/docker.sock. Is the docker daemon running\?）。請改用 sudo"):
            m.role()
        out, built = m.role("y", root=True, sudo_user=me)
        self.assertEqual(m.cmds, [["systemctl", "enable", "--now", "docker"]])
        self.assertIn("1. 啟動 Docker 服務", out)
        self.assertNotIn("從 Docker 官方的套件庫", out)
        self.assertNotIn("加進 docker 群組", out)
        self.assertIn(f"接下來用 {me} 執行（不用 sudo）：", out)
        self.assertTrue(m.role("1")[1])

    def test_build_base_checks_space_and_network(self):
        """完整建置前先確認磁碟空間和網路：空間不夠就停，連不到要下載的網站時問過才繼續；有回應（含 401、404）就算連得到。"""
        b = load(self.kits["build"]/"gpu-side.py")
        usage = lambda gib: types.SimpleNamespace(total=0, used=0, free=int(gib * 1024 ** 3))
        with patch.object(b.shutil, "disk_usage", return_value=usage(11.9)), patch.object(b, "run") as run, \
                patch.object(b, "build_site_ok") as site, self.assertRaisesRegex(b.Fail, "只剩 11.9 GiB 可用"):
            b.build_base()
        run.assert_not_called()
        site.assert_not_called()
        with patch.object(b.shutil, "disk_usage", return_value=usage(12)), \
                patch.object(b, "build_site_ok", side_effect=lambda url: "pypi.org" not in url):
            with patch("builtins.input", return_value=""), self.assertRaisesRegex(b.Stop, "先確認網路再建置"):
                b.build_base_ready()
            with patch("builtins.input", return_value="y"):
                b.build_base_ready()
        out = io.StringIO()
        with patch.object(b.shutil, "disk_usage", return_value=usage(12)), \
                patch.object(b, "build_site_ok", return_value=True), contextlib.redirect_stdout(out):
            b.build_base_ready()
        self.assertIn("✓ 連得到 registry-1.docker.io、pypi.org、files.pythonhosted.org、download.pytorch.org", out.getvalue())

        class Reply(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(401 if self.path == "/v2/" else 404)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Reply)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        no_proxy = {k: "" for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")}
        with patch.dict(os.environ, no_proxy):
            self.assertTrue(b.build_site_ok(f"http://127.0.0.1:{server.server_port}/v2/"))
            self.assertTrue(b.build_site_ok(f"http://127.0.0.1:{server.server_port}/simple/"))
            self.assertFalse(b.build_site_ok(f"http://127.0.0.1:{port}/"))


if __name__ == "__main__":
    if os.geteuid() == 0:
        sys.exit("Use an unprivileged disposable Linux test user.")
    unittest.main(verbosity=2)
