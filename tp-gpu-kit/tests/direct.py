#!/usr/bin/env python3
"""直連（R2.3.0）：跳板機、GPU 伺服器和 VM 各自的設定、檢查、停用和移除。整條連線的演練在 handoff.py。

No root and no real service: systemd, the accounts and the logs are simulated. The sshd settings are checked with the
real sshd -t/-T, the ssh settings with the real ssh -G, and the firewall rules come from the real script."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import unittest
from unittest.mock import patch

if os.getuid() == 0 or not __debug__:
    raise RuntimeError("Use an isolated non-root Linux account without -O")
spec = importlib.util.spec_from_file_location("support", Path(__file__).with_name("regression.py"))
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
KIT, load, key = support.ROOT, support.load, support.key
SSHD = "/usr/sbin/sshd"
USER = pwd.getpwuid(os.getuid()).pw_name
# 100.64.0.0/10：不是公開位址，但 Python 的 is_private 不把它算成私有位址（文件用的 192.0.2.0/24 等會算）
CLAUDE, EGRESS, EGRESS2, JUMP = "100.64.1.7", "100.64.2.7", "100.64.2.99", "100.64.3.20"
VPN, SWITCH = "198.51.100.9", "10.1.2.3"


def done(cmd, rc=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, rc, out, err)


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


class Machine:
    """設定包裡一個角色的程式，用自己的根目錄；systemd 和帳號是一張表，ssh-keygen、sshd、ssh -G 是真的。"""

    def __init__(self, test, role, script):
        self.root = test.w/role
        for sub in ("etc/ssh/sshd_config.d", "var/log", "var/lib/tp-gpu-setup"):
            (self.root/sub).mkdir(parents=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.root/"etc/ssh/hostkey")], check=True)
        self.hostkey = " ".join((self.root/"etc/ssh/hostkey.pub").read_text().split()[:2])
        self.config = self.root/"etc/ssh/sshd_config"
        self.sshd()
        self.env = {"TP_SETUP_TEST": str(self.root), "TP_RELAY_TEST": "1", "TP_RELAY_USER": USER,
                    "TP_RELAY_SSHD_CONFIG": str(self.config), "TP_RELAY_CONF": str(self.root/"etc/ssh/sshd_config.d/00-tp-relay.conf"),
                    "TP_RELAY_KEYDIR": str(self.root/"etc/ssh/tp-relay")}
        with patch.dict(os.environ, self.env):
            self.m = load(test.kits[role]/script)
        self.m.ROLE = self.m.STATE_NAME = role
        self.active, self.accounts, self.journal, self.cmds = {"ssh.service"}, set(), {}, []
        self.reload_rc, self.addresses, self.real = 0, [VPN], self.m.run
        for p in (patch.object(self.m, "run", self.run),
                  patch.object(self.m, "direct_account", lambda: (self.accounts.add("tp-direct"), (os.getuid(), os.getgid()))[1])):
            p.start()
            test.addCleanup(p.stop)

    def sshd(self, first="", last="", include=True):
        self.config.write_text(f"{first}HostKey {self.root}/etc/ssh/hostkey\nPidFile {self.root}/pid\nUsePAM no\n"
                               + (f"Include {self.root}/etc/ssh/sshd_config.d/*.conf\n" if include else "") + last)

    def effective(self, user, addr=EGRESS):
        return subprocess.run([SSHD, "-T", "-f", str(self.config), "-C", f"user={user},host=x,addr={addr}"],
                              capture_output=True, text=True, check=True).stdout.splitlines()

    def path(self, p):
        return self.root/p.lstrip("/")

    def wants(self, unit):
        return self.path(f"/etc/systemd/system/{'sockets' if unit.endswith('.socket') else 'multi-user'}.target.wants/{unit}")

    def run(self, cmd, check=True, capture=False, show=True, **kw):
        cmd = [str(x) for x in cmd]
        name = os.path.basename(cmd[0])
        if name in ("ssh-keygen", "sshd") or (name == "sh" and cmd[1].endswith("setup-relay.sh")):
            return self.real(cmd, check=check, capture=True, show=show, **kw)
        self.cmds.append(" ".join(cmd))
        r = self.answer(name, cmd)
        if check and r.returncode:
            raise self.m.Fail(f"指令失敗（結束碼 {r.returncode}）：{' '.join(cmd)}")
        return r

    def answer(self, name, cmd):
        if name == "systemctl":
            verb, units = cmd[1], [x for x in cmd[2:] if not x.startswith("-")]
            if verb == "is-active":
                return done(cmd, 0 if units[-1] in self.active else 3)
            if verb == "reload":
                return done(cmd, self.reload_rc, "", "Job for ssh.service failed." if self.reload_rc else "")
            for u in units:
                link = self.wants(u)
                if verb == "enable":
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.unlink(missing_ok=True)
                    link.symlink_to("/etc/systemd/system/" + re.sub(r"@.*(?=\.)", "@", u))
                elif verb == "disable":
                    link.unlink(missing_ok=True)
                if verb in ("start", "restart") or (verb == "enable" and "--now" in cmd):
                    self.active.add(u)
                elif verb == "stop" or (verb == "disable" and "--now" in cmd):
                    self.active -= {x for x in self.active if re.fullmatch(re.escape(u).replace(r"\*", ".*"), x)}
        elif name == "journalctl":
            return done(cmd, 0, self.journal.get(cmd[cmd.index("-u") + 1], ""))
        elif name == "getent":
            return done(cmd, 0 if cmd[-1] in self.accounts else 2)
        elif name == "userdel":
            self.accounts.discard(cmd[-1])
        elif name == "ip":
            return done(cmd, 0, "".join(f"2: eth0    inet {a}/24 scope global eth0\n" for a in self.addresses))
        return done(cmd)

    def call(self, fn, *answers):
        """執行 fn，依序輸入 answers（要剛好用完）。回傳 (輸出, 錯誤訊息或 None)。"""
        out, left, why = io.StringIO(), list(answers), None

        def reply(prompt=""):
            out.write(prompt + "\n")
            if not left:
                raise EOFError
            return left.pop(0)
        with patch.dict(os.environ, self.env), patch("builtins.input", reply), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out):
            try:
                fn()
            except (self.m.Fail, self.m.Stop) as e:
                why = str(e)
        if left:
            raise AssertionError(f"沒有用到的輸入 {left}：\n{out.getvalue()}")
        return out.getvalue(), why


class Direct(unittest.TestCase):
    setUpClass = classmethod(support.Audit.setUpClass.__func__)

    def setUp(self):
        tmp = support.tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.w))
        env.start()
        self.addCleanup(env.stop)
        self.jump = Machine(self, "jump", "claude-side.py")
        self.d = dict(users=key(), admin=key(), hostkey=key(), first=2222, last=2299, jump=JUMP, port=22, **{"from": EGRESS})

    def gpu(self):
        h = Machine(self, "gpu", "gpu-side.py")
        h.m.SERVER = VPN
        h.sshd(first="PasswordAuthentication no\nKbdInteractiveAuthentication no\n")
        scan = patch.object(h.m, "keyscan", lambda host, port, kind: [h.hostkey if host == "127.0.0.1" else self.d["hostkey"]])
        scan.start()
        self.addCleanup(scan.stop)
        for sub in ("srv/tp-vm", "etc/default", "etc/systemd/system"):
            h.path(sub).mkdir(parents=True, exist_ok=True)
        h.path("srv/tp-vm/vm-firewall.sh").write_bytes((self.kits["gpu"]/"host/vm-firewall.sh").read_bytes())
        return h

    # ---- 兩個檔案共用的段落、代碼 ----

    def test_shared_blocks_are_identical(self):
        jump, gpu, client = ((KIT/f).read_text(encoding="utf-8") for f in ("claude-side.py", "gpu-side.py",
                                                                           "claude-side/install-tp.py"))

        def block(text, start, end):
            self.assertEqual((text.count(start), text.count(end)), (1, 1), start)
            return text[text.index(start):text.index(end)]
        for start, end in (("# ==== 代碼：", "# ==== 代碼（結束）===="), ("# ==== 介面、執行指令、狀態檔：", "# ==== 介面（結束）===="),
                           ("# ==== 舊版 GPU 偵錯工具（dbg-*）：", "# ==== 舊版 GPU 偵錯工具（結束）===="),
                           ("# ==== 直連的代碼和帳號：", "# ==== 直連的代碼和帳號（結束）====")):
            if "代碼：" in start:
                self.assertEqual(block(jump, start, end), block(client, start, end))
            text = block(jump, start, end)
            self.assertGreater(len(text.splitlines()), 20)
            self.assertEqual(text, block(gpu, start, end), start)

    def test_codes(self):
        """兩個代碼在兩台都能讀；裡面的位址、金鑰、埠不合規時不產生也不接受。"""
        c, g = self.jump.m, self.gpu().m
        dkey = {k: self.d[k] for k in ("from", "users", "admin", "hostkey", "first", "last")}
        direct = dict(jump=JUMP, port=22, hostkey=key(), user="tp-direct", listen=26222, admin=26022)
        for kind, data, bad in (
                ("DKEY", dkey, [("from", "gpu.example.com"), ("from", "0.0.0.0/0"), ("from", "2001:db8::1"),
                                ("from", f"{EGRESS}\n"), ("users", "ssh-rsa AAAAB3NzaC1yc2E="), ("admin", ""),
                                ("hostkey", "x"), ("first", 0), ("last", 65536), ("last", "2299")]),
                ("DIRECT", direct, [("jump", "jump.example.com"), ("jump", "2001:db8::1"), ("jump", f"{JUMP} -oProxyCommand=x"),
                                    ("port", 0), ("hostkey", key() + " x"), ("user", "a b"), ("user", "-l"),
                                    ("listen", 70000), ("admin", None)])):
            with self.subTest(kind=kind):
                code = c.code_encode(kind, data)
                self.assertEqual(g.code_encode(kind, data), code)
                self.assertEqual([m.code_decode(code, kind)[1] for m in (c, g)], [data, data])
                text = "\n".join(c.code_summary(kind, data))
                self.assertEqual(text, "\n".join(g.code_summary(kind, data)))
                for f in ("users", "admin", "hostkey"):
                    if "ssh-" in str(data.get(f)):
                        self.assertIn(c.fingerprint(data[f]), text)
                for f, v in bad:
                    with self.subTest(field=f, value=v), self.assertRaises(ValueError):
                        c.code_encode(kind, dict(data, **{f: v}))
                with self.assertRaises(ValueError):
                    c.code_encode(kind, dict(data, extra=1))
                with self.assertRaises(c.CodeError):
                    c.code_decode(code, "SITE")
        # 原有代碼的說明不變：和沒有這一段的 Claude 包印的相同
        site = c.site_data(self.state())
        with patch.dict(os.environ, self.jump.env):
            old = load(self.kits["claude"]/"claude-side.py")
        self.assertNotIn("DIRECT", old.CODE_NAMES)
        self.assertEqual(c.code_summary("SITE", site), old.code_summary("SITE", site))

    # ---- 跳板機：帳號 tp-direct 的 sshd 設定 ----

    @unittest.skipUnless(os.path.exists(SSHD), "needs the OpenSSH server binary (sshd -t/-T only)")
    def test_sshd_changes_only_this_account(self):
        """和轉送帳號、Claude 來源的限制放在同一個 sshd 裡：tp-direct 只能開直連的埠，其他帳號的有效設定都不變。"""
        j, c = self.jump, self.jump.m
        out, why = j.call(lambda: c.relay("setup", "--from", CLAUDE, "127.0.0.1:24222-24299"))
        self.assertIsNone(why, out)
        j.call(lambda: c.jp_claude_source({"claude": CLAUDE}, CLAUDE))
        others = [(u, a) for u in ("root", USER, "admin", "tp-direct2") for a in (EGRESS, CLAUDE, "192.0.2.1")]
        before = {x: j.effective(*x) for x in others}
        reloads = len([x for x in j.cmds if "reload ssh" in x])
        out, why = j.call(lambda: c.direct_sshd(self.d))
        self.assertIsNone(why, out)
        self.assertIn("實際生效的設定也檢查過", out)
        self.assertEqual({x: j.effective(*x) for x in others}, before)
        self.assertEqual(len([x for x in j.cmds if "reload ssh" in x]), reloads + 1)
        mine = j.effective("tp-direct")
        listen = ["127.0.0.1:26022"] + [f"127.0.0.1:{26222 + i}" for i in range(78)]
        for want in ("maxsessions 0", "allowtcpforwarding remote", "permitopen none", "permitlisten " + " ".join(listen),
                     "gatewayports no", "permittty no", "allowstreamlocalforwarding no", "allowagentforwarding no",
                     "x11forwarding no", "permittunnel no", "permituserrc no", "authenticationmethods publickey",
                     "forcecommand /usr/sbin/nologin", f"authorizedkeysfile {j.path('/etc/ssh/tp-direct/authorized_keys')}"):
            self.assertIn(want, mine)
        # 從 Claude Code 伺服器的來源還是只能登入 tp-relay；從 GPU 伺服器的出口 IP 可以登入 tp-direct
        self.assertEqual([x for x in j.effective("tp-direct", CLAUDE) if x.startswith("allowusers")], [f"allowusers {USER}"])
        self.assertEqual([x for x in mine if x.startswith("allowusers")], [])
        users, admin = j.path("/etc/ssh/tp-direct/authorized_keys").read_text().splitlines()[1:]
        self.assertEqual(re.findall(r'permitlisten="([^"]+)"', users), listen[1:])
        self.assertEqual(re.findall(r'permitlisten="([^"]+)"', admin), listen[:1])
        for line, k in ((users, "users"), (admin, "admin")):
            self.assertTrue(line.startswith(f'restrict,port-forwarding,from="{EGRESS}",permitlisten='), line[:60])
            self.assertIn(f" {self.d[k]} tp-direct:{k}", line)
        self.assertEqual([stat.S_IMODE(j.path(p).stat().st_mode) for p in (c.DIRECT_CONF, c.DIRECT_KEYS)], [0o644, 0o644])
        out, why = j.call(lambda: c.direct_sshd(None))
        self.assertIsNone(why, out)
        self.assertFalse(j.path(c.DIRECT_CONF).exists())
        self.assertEqual({x: j.effective(*x) for x in others}, before)

    @unittest.skipUnless(os.path.exists(SSHD), "needs the OpenSSH server binary (sshd -t/-T only)")
    def test_sshd_is_put_back(self):
        """設定沒有生效、sshd 不接受、會改到別的帳號，或中途中斷：檔案都回到原來的樣子，sshd 不重新載入。"""
        j, c = self.jump, self.jump.m
        conf_d = j.path("/etc/ssh/sshd_config.d")
        for old in (None, dict(self.d, **{"from": EGRESS2})):
            if old:
                self.assertIsNone(j.call(lambda: c.direct_sshd(old))[1])
            start = tree(j.root/"etc")
            j.cmds.clear()
            cases = [("Include", lambda: j.sshd(include=False), "沒有生效"),
                     ("earlier match", lambda: (conf_d/"00-a.conf").write_text("Match User tp-*\n\tAllowTcpForwarding yes\n"),
                      "這些限制沒有生效：AllowTcpForwarding remote"),
                     ("broken", lambda: (conf_d/"50-x.conf").write_text("NoSuchKeyword yes\n"), "sshd -T 失敗")]
            for what, spoil, text in cases:
                with self.subTest(what=what, old=bool(old)):
                    spoil()
                    dirty = tree(j.root/"etc")
                    self.assertIn(text, j.call(lambda: c.direct_sshd(self.d))[1])
                    self.assertEqual(tree(j.root/"etc"), dirty)
                    for f in ("00-a.conf", "50-x.conf"):
                        (conf_d/f).unlink(missing_ok=True)
                    j.sshd()
                    self.assertEqual(tree(j.root/"etc"), start)
            real, seen = c.sshd_effective, []

            def stop(user, addr):
                seen.append(user)
                if len(seen) > 4:
                    raise KeyboardInterrupt
                return real(user, addr)

            def changed(user, addr):
                return real(user, addr) + (["maxsessions 0"] if j.path(c.DIRECT_CONF).exists() and user == "root"
                                           and c.read_text(c.P(c.DIRECT_CONF)) == c.direct_conf_text(self.d) and not old else [])
            with patch.object(c, "sshd_effective", stop), self.assertRaises(KeyboardInterrupt):
                j.call(lambda: c.direct_sshd(self.d))
            self.assertEqual(tree(j.root/"etc"), start)
            if not old:
                with patch.object(c, "sshd_effective", changed):
                    self.assertIn("會改到帳號 root 的設定（已經還原", j.call(lambda: c.direct_sshd(self.d))[1])
                self.assertEqual(tree(j.root/"etc"), start)
            self.assertFalse([x for x in j.cmds if "reload" in x])

    @unittest.skipUnless(os.path.exists(SSHD), "needs the OpenSSH server binary (sshd -t/-T only)")
    def test_sshd_reload_must_succeed(self):
        """重新載入失敗：不記為完成，再設定一次會再試；移除時失敗就放回原來的檔案，和還在執行的 sshd 一致。"""
        j, c = self.jump, self.jump.m
        j.reload_rc = 1
        self.assertIn("沒有記為完成", j.call(lambda: c.direct_sshd(self.d))[1])
        self.assertEqual(c.read_text(c.P(c.DIRECT_CONF)), c.direct_conf_text(self.d))
        j.active.discard("ssh.service")
        self.assertIn("都沒有在執行", j.call(lambda: c.direct_sshd(self.d))[1])
        j.active.add("ssh.service")
        j.reload_rc = 0
        self.assertIsNone(j.call(lambda: c.direct_sshd(self.d))[1])
        files = tree(j.root/"etc")
        j.reload_rc = 1
        self.assertIn("已經放回", j.call(lambda: c.direct_sshd(None))[1])
        self.assertEqual(tree(j.root/"etc"), files)

    @unittest.skipUnless(os.path.exists(SSHD), "needs the OpenSSH server binary (sshd -t/-T only)")
    def test_sshd_allow_users(self):
        """sshd 只准某些帳號登入時提醒；已經列了 tp-direct 就不提醒。"""
        j, c = self.jump, self.jump.m
        for line, warned in (("AllowUsers admin", True), ("AllowGroups sudo", True), ("AllowUsers admin tp-direct", False),
                             ("", False)):
            with self.subTest(line=line):
                j.sshd(last=line + "\n")
                out, why = j.call(lambda: c.direct_sshd(self.d))
                self.assertIsNone(why)
                self.assertEqual("請確認 tp-direct 沒有被擋掉" in out, warned)

    # ---- 跳板機：選單 13 ----

    def state(self, *names, path=None, switch=True):
        """設定完成的跳板機：names 是已開通的同事。"""
        c = self.jump.m
        t = dict(switch="192.0.2.20", port=22, server="192.0.2.30", hostkey=key(), first=2222, last=2299)
        st = {"done": ["claude", "from", "relay", "site"], "claude": CLAUDE, "claude_source": CLAUDE, "from": JUMP, "tunnel": 1,
              "hop1": JUMP, "hop1_port": 22, "hop1_key": self.jump.hostkey, "direct": dict(self.d),
              "users": {n: dict({"key": key(), "tunnel": key(), "hostkey": key(), "port": 2222 + i, "entry": 24222 + i,
                                 "user": "dev"}, **({"path": path} if path else {})) for i, n in enumerate(names)}}
        if switch:
            st["switch"] = t
        for sub in ("users", "keys"):
            self.jump.path(f"/etc/tp-tunnel/{sub}").mkdir(parents=True, exist_ok=True)
        for f in ("ssh_config", "known_hosts"):
            self.jump.path(f"/etc/tp-tunnel/{f}").write_text("x\n")
        for n, u in st["users"].items():
            if path == "direct":
                self.jump.call(lambda n=n, u=u: (c.entry_setup(), c.entry_start(n, u["entry"], u["port"])))
            else:
                self.jump.path(f"/etc/tp-tunnel/users/{n}.env").write_text("x\n")
                self.jump.answer("systemctl", ["systemctl", "enable", "--now", f"tp-tunnel@{n}.service"])
        c.save_state(st)
        return st

    def test_setup_refuses(self):
        """直連金鑰碼的內容和這台或 Switch 的資料衝突：什麼都不改。"""
        j, c = self.jump, self.jump.m
        st = self.state()
        st.pop("direct")
        start = tree(j.root/"etc")
        for change, text in (({"from": f"{EGRESS},{CLAUDE}"}, "重疊"), ({"from": "100.64.1.0/28"}, "重疊"),
                             ({"from": JUMP}, "和這台跳板的位址相同"), ({"last": 2298}, "和 Switch 碼的 2222–2299 不同"),
                             ({"first": 2299, "last": 2222}, "不能用"), ({"admin": self.d["users"]}, "同一把金鑰"),
                             ({"hostkey": j.hostkey}, "主機金鑰和跳板或 Switch 的重複"),
                             ({"hostkey": st["switch"]["hostkey"]}, "主機金鑰和跳板或 Switch 的重複")):
            with self.subTest(change=change):
                data = {k: v for k, v in dict(self.d, **change).items() if k not in ("jump", "port")}
                self.assertIn(text, j.call(lambda: c.jp_direct_setup(st), c.code_encode("DKEY", data))[1])
        st.pop("switch")
        wide = {k: v for k, v in dict(self.d, last=2322).items() if k not in ("jump", "port")}
        self.assertIn("最多 100 個埠", j.call(lambda: c.jp_direct_setup(st), c.code_encode("DKEY", wide))[1])
        self.assertEqual(tree(j.root/"etc"), start)
        self.assertNotIn("direct", st)

    def test_setup_address_must_be_ip(self):
        """GPU 伺服器連過來的位址只能填 IP（那邊的服務只放行這個 IP，也不解析名稱）；私有位址不當預設值。"""
        j, c = self.jump, self.jump.m
        st = self.state()
        st.pop("direct")
        st["hop1"] = "10.0.0.5"
        code = c.code_encode("DKEY", {k: v for k, v in self.d.items() if k not in ("jump", "port")})
        with patch.object(c, "entry_free", return_value=True):
            out, why = j.call(lambda: c.jp_direct_setup(st), code, "", "jump.example.com", "2001:db8::1", JUMP, "70000", "2200",
                              "y")
        self.assertIsNone(why, out)
        self.assertEqual(out.count("要是 IPv4 位址"), 2)
        self.assertEqual((st["direct"]["jump"], st["direct"]["port"]), (JUMP, 2200))
        shown = c.code_decode(re.search(r"^TPGPU1-DIRECT-\S+$", out, re.M)[0], "DIRECT")[1]
        self.assertEqual(shown, dict(jump=JUMP, port=2200, hostkey=j.hostkey, user="tp-direct", listen=26222, admin=26022))
        self.assertNotIn("pkill", " ".join(j.cmds))
        # 重新設定：金鑰照舊、只改埠；換了金鑰時中斷舊的連線
        self.assertIsNone(j.call(lambda: c.jp_direct_setup(st), "", "y", "", "22", "y")[1])
        self.assertEqual(st["direct"]["port"], 22)
        self.assertNotIn("pkill", " ".join(j.cmds))
        new = dict({k: v for k, v in self.d.items() if k not in ("jump", "port")}, users=key())
        self.assertIsNone(j.call(lambda: c.jp_direct_setup(st), c.code_encode("DKEY", new), "", "", "y")[1])
        self.assertIn("pkill -u tp-direct", j.cmds)
        self.assertIn(new["users"], j.path(c.DIRECT_KEYS).read_text())
        self.assertNotIn(self.d["users"], j.path(c.DIRECT_KEYS).read_text())

    def test_setup_ports_in_use(self):
        j, c = self.jump, self.jump.m
        st = self.state()
        st.pop("direct")
        code = c.code_encode("DKEY", {k: v for k, v in self.d.items() if k not in ("jump", "port")})
        with patch.object(c, "entry_free", side_effect=lambda p: p not in (26022, 26230)):
            why = j.call(lambda: c.jp_direct_setup(st), code, "", "")[1]
        self.assertIn("127.0.0.1:26022、127.0.0.1:26230", why)
        self.assertFalse(j.path(c.DIRECT_CONF).exists())
        self.assertNotIn("direct", st)

    def test_move_is_undone(self):
        """換路線時中斷，或新的路線沒有通：回到原本的路線，記錄也不變。兩個方向都一樣。"""
        j, c = self.jump, self.jump.m
        for path in (None, "direct"):
            with self.subTest(path=path):
                st = self.state("one", "two", path=path)
                saved, active = json.dumps(c.load_state(), sort_keys=True), set(j.active)
                other = c.entry_start if path is None else c.tunnel_start
                name = other.__name__
                probe = patch.object(c, "tunnel_probe", return_value="ok")
                known = patch.object(c, "keyscan", lambda host, port, kind: [st["switch"]["hostkey"]])
                pub = patch.object(c, "tunnel_pub", return_value=key())
                with probe, known, pub, patch.object(c, name, side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    j.call(lambda: c.jp_move(st), "one", "y")
                self.assertEqual((json.dumps(c.load_state(), sort_keys=True), j.active), (saved, active))
                self.assertEqual(json.dumps(st, sort_keys=True), saved)
                # 已經通了，但寫入記錄時中斷：也換回去，和磁碟上的記錄一致
                with probe, known, pub, patch.object(c, "save_state", side_effect=KeyboardInterrupt), \
                        self.assertRaises(KeyboardInterrupt):
                    j.call(lambda: c.jp_move(st), "one", "y")
                self.assertEqual((json.dumps(c.load_state(), sort_keys=True), j.active), (saved, active))
                self.assertEqual(json.dumps(st, sort_keys=True), saved)
                # 等不到 SSH：同樣換回去，並說明原本的路線有沒有恢復
                answers = iter(["silent", "ok"])
                with probe, known, pub, patch.object(c, "tunnel_wait", side_effect=lambda *a: next(answers)):
                    self.assertIn("原本的路線已經恢復", j.call(lambda: c.jp_move(st), "one", "y")[1])
                self.assertEqual((json.dumps(c.load_state(), sort_keys=True), j.active), (saved, active))
                # 換之前就先檢查：新的路線不通就不停掉現在的
                j.cmds.clear()
                with patch.object(c, "tunnel_probe", return_value="wrong"), patch.object(c, "keyscan", return_value=[]):
                    self.assertIn("沒有變更", j.call(lambda: c.jp_move(st), "one")[1])
                self.assertFalse([x for x in j.cmds if re.search(r"disable|stop|restart|enable", x)])
                j.active = {"ssh.service"}

    def test_drop_direct(self):
        """移除直連：還有同事在用，或沒有 Switch 可以回去時不做；做完不留檔案、服務和帳號。"""
        j, c = self.jump, self.jump.m
        st = self.state("one", path="direct")
        self.assertIn("還有同事走直連：one", j.call(lambda: c.jp_drop_direct(st))[1])
        st.pop("switch")
        self.assertIn("只剩直連這條路線", j.call(lambda: c.jp_drop_direct(st))[1])
        st = self.state("one")
        self.assertIsNone(j.call(lambda: (c.direct_account(), c.direct_sshd(self.d), c.entry_setup()))[1])
        out, why = j.call(lambda: c.jp_drop_direct(st), "y")
        self.assertIsNone(why, out)
        self.assertNotIn("direct", c.load_state())
        left = [f for f in tree(j.root/"etc") if "tp-direct" in f or "tp-entry" in f]
        self.assertEqual((left, j.accounts & {"tp-direct"}), ([], set()))
        self.assertIn("tp-tunnel@one.service", j.active)
        self.assertIn("先選「設定或更新直連」", j.call(lambda: c.jp_direct_ip(st))[1])

    def test_drop_switch(self):
        """停用 Switch：還有同事經 Switch，或兩條連線沒有都連上時不做；做完不留 Switch 的位址。"""
        j, c = self.jump, self.jump.m
        st = self.state("one")
        self.assertIn("還有同事經 Switch：one", j.call(lambda: c.jp_drop_switch(st))[1])
        st = self.state("one", path="direct")
        for links in (("ok", "down"), ("down", "ok"), ("wrong", "ok"), ("silent", "ok")):
            with patch.object(c, "direct_links", return_value=links):
                self.assertIn("兩條都連上", j.call(lambda: c.jp_drop_switch(st))[1])
        with patch.object(c, "direct_links", return_value=("ok", "ok")):
            j.call(lambda: c.jp_drop_switch(st), "")
            self.assertIn("switch", c.load_state())
            out, why = j.call(lambda: c.jp_drop_switch(st), "y")
        self.assertIsNone(why, out)
        self.assertNotIn("switch", c.load_state())
        self.assertNotIn("192.0.2.", json.dumps(c.load_state()))
        self.assertEqual([p.name for p in j.path("/etc/tp-tunnel").iterdir() if p.is_file()], [])
        self.assertIn("tp-entry@24222.socket", j.active)

    def test_remove_jump(self):
        """remove jump：直連和 Switch 的設定都清掉。"""
        j, c = self.jump, self.jump.m
        self.state("one", path="direct")
        self.assertIsNone(j.call(lambda: (c.direct_account(), c.direct_sshd(self.d)))[1])
        with patch.object(c, "dbg_found", return_value=([], [])):
            out, why = j.call(c.jump_remove, "y")
        self.assertIsNone(why, out)
        self.assertEqual(sorted(f for f in tree(j.root/"etc") if "/tp-" in f or "-tp-" in f), [])
        self.assertEqual({x for x in j.active if x.startswith("tp-")}, set())
        self.assertFalse(j.path("/var/lib/tp-gpu-setup/jump.json").exists())

    def test_refused_address_comes_from_the_log(self):
        """GPU 伺服器的出口 IP 改了：從 sshd 的記錄找出新的 IP；別的帳號、已登記的 IP 和看不懂的行都不算。"""
        j, c = self.jump, self.jump.m
        line = "Authentication tried for {} with correct key but not from a permitted host (host={}, ip={}, required=x)."
        good = line.format("tp-direct", EGRESS2, EGRESS2)
        for log, want in (("", ""), (good, EGRESS2), (line.format("root", EGRESS2, EGRESS2), ""),
                          (line.format("tp-direct", EGRESS, EGRESS), ""), (good + "\n" + good.replace(EGRESS2, "192.0.2.5"), "192.0.2.5"),
                          (line.format("tp-direct", "x", "999.1.1.1"), ""), (good.replace("tp-direct", "tp-direct2"), "")):
            with self.subTest(log=log[:60]):
                j.journal["ssh.service"] = log + "\nServer listening on 0.0.0.0 port 22.\n"
                self.assertEqual(c.direct_refused(self.d), want)
        st = self.state()
        j.journal["ssh.service"] = good
        out, why = j.call(lambda: c.jp_direct_ip(st), f"{EGRESS},{EGRESS2}", "y")
        self.assertIsNone(why, out)
        self.assertIn(f"從沒有登記的 IP {EGRESS2} 連來的", out)
        self.assertEqual(c.load_state()["direct"]["from"], f"{EGRESS},{EGRESS2}")
        self.assertEqual(j.path(c.DIRECT_KEYS).read_text().count(f'from="{EGRESS},{EGRESS2}"'), 2)
        self.assertEqual(c.direct_refused(c.load_state()["direct"]), "")

    def test_check_repairs(self):
        """檢查設定：設定檔、單元檔或入口被改過時說出來，同意後改回來。"""
        j, c = self.jump, self.jump.m
        st = self.state("one", path="direct")
        self.assertIsNone(j.call(lambda: c.direct_sshd(self.d))[1])
        with patch.object(c, "tunnel_probe", return_value="ok"), patch.object(c, "entry_free", return_value=False), \
                patch.object(c, "relay_differs"):
            out, why = j.call(lambda: c.direct_check(st, {}))
            self.assertEqual((why, "！" in out), (None, False), out)
            for f, text in ((c.DIRECT_CONF, "和這台記錄的不同"), ("/etc/systemd/system/tp-entry@.service", "這份設定包裡的不同"),
                            ("/etc/tp-entry/24222.env", "沒有在執行，或設定不對")):
                with self.subTest(file=f):
                    want = j.path(f).read_bytes()
                    j.path(f).write_text("# edited\n")
                    self.assertIn(text, j.call(lambda: c.direct_check(st, {}), "y")[0])
                    self.assertEqual(j.path(f).read_bytes(), want)
        with patch.object(c, "entry_free", return_value=True), patch.object(c, "tunnel_probe", return_value="down"):
            self.assertIn("走直連的同事現在都連不上：one", j.call(lambda: c.direct_check(st, {}))[0])

    def test_admin_login_text(self):
        """印給管理員的 SSH 設定要能用：真的 ssh 讀得懂，經這台跳板，核對的是直連金鑰碼裡的主機金鑰。"""
        j, c = self.jump, self.jump.m
        for port, want in ((22, f"admin1@[{JUMP}]"), (2200, f"admin1@[{JUMP}]:2200")):
            st = {"direct": dict(self.d, port=port)}
            out, why = j.call(lambda: c.jp_admin_login(st))
            self.assertIsNone(why)
            text = "\n".join(x[4:] for x in out.splitlines() if x.startswith("    "))
            text = text.replace("<跳板機帳號>", "admin1").replace("<GPU 伺服器帳號>", "admin2")
            self.assertNotIn("<", text)
            (self.w/"config").write_text(text + "\n")
            got = {h: subprocess.run(["ssh", "-G", "-F", str(self.w/"config"), h], capture_output=True, text=True,
                                     check=True).stdout.splitlines() for h in ("tp-gpu-host", "tp-gpu-vm")}
            for x in ("hostname 127.0.0.1", "port 26022", "user admin2", f"proxyjump {want}", "hostkeyalias tp-gpu-host",
                      "stricthostkeychecking true"):
                self.assertIn(x, got["tp-gpu-host"])
            for x in ("hostname 172.31.251.2", "user tpadmin", "proxyjump tp-gpu-host"):
                self.assertIn(x, got["tp-gpu-vm"])
            self.assertIn(f"\ntp-gpu-host {self.d['hostkey']}\n", out)

    # ---- GPU 伺服器：選單 7 ----

    def direct_code(self, h, **change):
        return h.m.code_encode("DIRECT", dict(dict(jump=JUMP, port=22, hostkey=self.d["hostkey"], user="tp-direct",
                                                   listen=26222, admin=26022), **change))

    def connected(self, h):
        """GPU 伺服器已經設定好直連，也還有 Switch 的入口。"""
        st = {"done": [], "switch_ip": SWITCH, "vpn_server": VPN}
        self.assertIsNone(h.call(lambda: h.m.direct_begin(st), EGRESS)[1])
        out, why = h.call(lambda: h.m.direct_connect(st), self.direct_code(h), "y")
        self.assertIsNone(why, out)
        for u in ("tp-vm-proxy@.service", "tp-vm-proxy@.socket"):
            h.path(f"/etc/systemd/system/{u}").write_text(
                (self.kits["gpu"]/"host/systemd"/u).read_text().replace("@TP_VPN_ADDR@", VPN))
        return st

    def test_key_code(self):
        """直連金鑰碼：私鑰只在這台、權限 0600；再產生一次是同一個代碼，要換金鑰得另外答應。"""
        h = self.gpu()
        g, st = h.m, {"done": []}

        def code(out):
            return g.code_decode(re.search(r"^TPGPU1-DKEY-\S+$", out, re.M)[0], "DKEY")[1]
        self.assertIn("還沒有直連的金鑰", h.call(lambda: g.direct_connect(st))[1])
        out, why = h.call(lambda: g.direct_begin(st), "10.1.2.3", "n", "gpu.example.com", EGRESS)
        self.assertIsNone(why, out)
        first = code(out)
        self.assertEqual((first["from"], first["hostkey"], first["first"], first["last"]), (EGRESS, h.hostkey, 2222, 2299))
        self.assertNotEqual(first["users"], first["admin"])
        d = h.path("/etc/tp-direct")
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["admin.key", "users.key"])
        self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (d, d/"users.key", d/"admin.key")], [0o750, 0o600, 0o600])
        self.assertNotIn("PRIVATE", out)
        self.assertEqual(code(h.call(lambda: g.direct_begin(st), "", "")[0]), first)
        second = code(h.call(lambda: g.direct_begin(st), f"{EGRESS},{EGRESS2}", "y")[0])
        self.assertEqual(second["from"], f"{EGRESS},{EGRESS2}")
        self.assertEqual(len({first["users"], first["admin"], second["users"], second["admin"]}), 4)
        with patch.object(g, "keyscan", return_value=[]):
            self.assertIn("沒有在 127.0.0.1:22 等連線", h.call(lambda: g.direct_begin(st))[1])

    def test_connect(self):
        """貼上直連碼：先核對跳板機的主機金鑰；設定檔真的 ssh 讀得懂，選項都在；同事用的先連、管理用的最後。"""
        h = self.gpu()
        g, st = h.m, {"done": []}
        self.assertIsNone(h.call(lambda: g.direct_begin(st), EGRESS)[1])
        for change, text in (({"admin": 26250}, "埠不能用"), ({"listen": 65500}, "埠不能用"), ({"hostkey": h.hostkey}, "這台自己"),
                             ({"jump": VPN}, "這台自己"), ({"jump": "172.31.251.2"}, "這台自己"),
                             ({"hostkey": key()}, "和代碼裡的不同")):
            with self.subTest(change=change):
                self.assertIn(text, h.call(lambda: g.direct_connect(st), self.direct_code(h, **change))[1])
        self.assertNotIn("jump", st["direct"])
        self.assertEqual([x for x in h.cmds if x.startswith("systemctl")], [])
        with patch.object(g, "keyscan", return_value=[]):
            out, why = h.call(lambda: g.direct_connect(st), self.direct_code(h))
        self.assertIn("可能跳板機的雲端防火牆還沒開放", out)
        out, why = h.call(lambda: g.direct_connect(st), self.direct_code(h, port=2200), "y")
        self.assertIsNone(why, out)
        self.assertEqual(out.count("連上跳板機了"), 2)
        self.assertEqual([x for x in h.cmds if "restart" in x],
                         ["systemctl restart tp-direct@users.service", "systemctl restart tp-direct@admin.service"])
        self.assertTrue(all(os.path.islink(h.wants(f"tp-direct@{k}.service")) for k in ("users", "admin")))
        unit = h.path("/etc/systemd/system/tp-direct@.service").read_text()
        self.assertIn(f"\nIPAddressDeny=any\nIPAddressAllow={JUMP} 172.31.251.2 127.0.0.1\n", unit)
        self.assertNotRegex(unit, r"@TP_[A-Z_]+@")
        self.assertEqual(g.load_state()["direct"]["jump"]["port"], 2200)
        d = h.path("/etc/tp-direct")
        self.assertEqual((d/"known_hosts").read_text(), f"tp-jump {self.d['hostkey']}\n")
        self.assertEqual({p.name: oct(stat.S_IMODE(p.stat().st_mode)) for p in d.iterdir()},
                         {"known_hosts": "0o640", "users.conf": "0o640", "admin.conf": "0o640", "users.key": "0o600",
                          "admin.key": "0o600"})
        for kind, forwards in (("users", {f"remoteforward 127.0.0.1:{26222 + i} [172.31.251.2]:{2222 + i}" for i in range(78)}),
                               ("admin", {"remoteforward 127.0.0.1:26022 [127.0.0.1]:22"})):
            got = subprocess.run(["ssh", "-G", "-F", str(d/f"{kind}.conf"), "tp-jump"], capture_output=True, text=True,
                                 check=True).stdout.splitlines()
            # OpenSSH prints [127.0.0.1]:port for the listening side
            self.assertEqual({x.replace("[127.0.0.1]:26", "127.0.0.1:26") for x in got if x.startswith("remoteforward")}, forwards)
            for x in (f"hostname {JUMP}", "port 2200", "user tp-direct", "stricthostkeychecking true", "batchmode yes",
                      "identitiesonly yes", "exitonforwardfailure yes", "passwordauthentication no", "forwardagent no",
                      "updatehostkeys false", "serveraliveinterval 15", "serveralivecountmax 3", "hostkeyalias tp-jump",
                      f"identityfile {d}/{kind}.key", f"userknownhostsfile {d}/known_hosts", "globalknownhostsfile /dev/null"):
                self.assertIn(x, got, kind)
        self.assertNotIn("！", out)

    def test_reasons(self):
        """沒有連上時說明原因：ssh 在記錄裡的訊息對到要找誰、做什麼；systemd 自己的訊息不列。"""
        h = self.gpu()
        g = h.m
        noise = ("Starting tp-direct@users.service - tp GPU…\n{}\ntp-direct@users.service: Control process exited, code=exited, "
                 "status=255/EXCEPTION\ntp-direct@users.service: Failed with result 'exit-code'.\nFailed to start tp-direct@users.service.\n")
        for line, want in (
                ("fatal: tp-direct@100.64.3.20: Permission denied (publickey).", "登記的出口 IP 和實際的不同"),
                ("fatal: Host key verification failed.", "主機金鑰和直連碼裡的不同"),
                ("fatal: Error: remote port forwarding failed for listen port 26222", "埠還被佔用"),
                ("error: ssh: connect to host 100.64.3.20 port 22: Connection timed out", "雲端防火牆沒有開放"),
                ("error: ssh: connect to host 100.64.3.20 port 22: Connection refused", "SSH 埠不對"),
                ("error: kex_exchange_identification: Connection closed by remote host", "fail2ban"),
                ("fatal: something new", None)):
            with self.subTest(line=line):
                h.journal["tp-direct@users.service"] = noise.format(line)
                out, _ = h.call(lambda: g.direct_state({}))
                self.assertIn("    " + line, out)
                self.assertNotIn("Failed with result", out)
                self.assertEqual("  → " in out, bool(want))
                if want:
                    self.assertIn(want, out)

    def test_switch_off_and_back(self):
        """停用 Switch 的入口，之後 VPN 位址也沒有了：檢查、換新版設定包照樣能用；位址還在時可以恢復。"""
        h = self.gpu()
        g, st = h.m, self.connected(h)
        conf = h.path("/etc/default/tp-vm-firewall")
        h.active.discard("tp-direct@admin.service")
        self.assertIn("兩條都連上", h.call(lambda: g.direct_drop_switch(st))[1])
        h.active.add("tp-direct@admin.service")
        h.path("srv/tp-vm/vm-firewall.sh").write_text("old\n")
        self.assertIn("先選「套用新版的設定包」", h.call(lambda: g.direct_drop_switch(st))[1])
        h.path("srv/tp-vm/vm-firewall.sh").write_bytes((self.kits["gpu"]/"host/vm-firewall.sh").read_bytes())
        h.call(lambda: g.direct_drop_switch(st), "")
        self.assertFalse(conf.exists())
        with patch.object(g, "switch_sessions", return_value=3):
            out, why = h.call(lambda: g.direct_drop_switch(st), "y")
        self.assertIsNone(why, out)
        self.assertIn("還有 3 條經 Switch 進來的連線", out)
        self.assertEqual(conf.read_text(), "SWITCH_IP=none\nPORTS=2222-2299\n")
        self.assertEqual(list(h.path("/etc/systemd/system").glob("tp-vm-proxy@*")), [])
        self.assertEqual(g.load_state()["switch_off"], 1)
        self.assertEqual(st["switch_ip"], SWITCH)
        # 和內網隔離以後：VPN 位址沒有了
        h.addresses = ["192.168.50.4"]
        for fn in (lambda: g.gpu_switch_ip(st, again=True), lambda: g.gpu_server(st)):
            self.assertIn("Switch 的入口已經停用", h.call(fn)[1])
        self.assertIsNone(g.gpu_server_mismatch())
        self.assertIn("不用做什麼", h.call(lambda: g.gpu_kit(st))[0])
        h.path("srv/tp-vm/vm-firewall.sh").write_text("old\n")
        with patch.object(g, "gpu_status"):
            out, why = h.call(lambda: g.gpu_kit(st), "y")
        self.assertIsNone(why, out)
        self.assertEqual(conf.read_text(), "SWITCH_IP=none\nPORTS=2222-2299\n")
        self.assertEqual(list(h.path("/etc/systemd/system").glob("tp-vm-proxy@*")), [])
        self.assertIn(f"沒有 {VPN} 這個 VPN 位址", h.call(lambda: g.direct_restore_switch(st))[1])
        self.assertIn("直連是唯一的路線", h.call(lambda: g.direct_drop(st))[1])
        h.addresses = [VPN]
        out, why = h.call(lambda: g.direct_restore_switch(st), "y")
        self.assertIsNone(why, out)
        self.assertEqual(conf.read_text(), f"SWITCH_IP={SWITCH}\nPORTS=2222-2299\n")
        self.assertIn(f"ListenStream={VPN}:%i", h.path("/etc/systemd/system/tp-vm-proxy@.socket").read_text())
        self.assertNotIn("switch_off", g.load_state())
        self.assertIn("tp-vm-proxy@2299.socket", h.active)

    def test_kit_update(self):
        """換新版的設定包：直連的服務改了才換、才重新連線；跳板機的位址照這台現在的設定。"""
        h = self.gpu()
        g, st = h.m, self.connected(h)
        unit = h.path("/etc/systemd/system/tp-direct@.service")
        want = unit.read_text()
        self.assertEqual([x[1] for x in g.gpu_kit_plan(st)[0]], [])
        unit.write_text(want.replace("RestartSec=10", "RestartSec=30"))
        h.cmds.clear()
        with patch.object(g, "gpu_status"):
            self.assertIsNone(h.call(lambda: g.gpu_kit(st), "y")[1])
        self.assertEqual(unit.read_text(), want)
        self.assertEqual([x for x in h.cmds if "restart" in x],
                         ["systemctl restart tp-direct@users.service", "systemctl restart tp-direct@admin.service"])
        unit.write_text("# another note\n" + want)
        h.cmds.clear()
        with patch.object(g, "gpu_status"):
            h.call(lambda: g.gpu_kit(st), "y")
        self.assertEqual([x for x in h.cmds if "restart" in x], [])

    def test_remove_from_the_host(self):
        """移除直連、remove gpu：沒有設定過就沒有這一項；移除後不留金鑰、設定、服務和帳號。"""
        h = self.gpu()
        g = h.m
        self.assertEqual(g.direct_remove_items(), [])
        self.assertEqual(g.direct_kit_files(), [])
        for run in (lambda st: h.call(lambda: g.direct_drop(st), "y")[1], lambda st: h.call(g.direct_remove_items()[0][1])[1]):
            st = self.connected(h)
            h.accounts.add("tp-direct")
            self.assertIsNone(run(st))
            self.assertEqual([f for f in tree(h.root/"etc") if "tp-direct" in f], [])
            self.assertEqual({x for x in h.active if "tp-direct" in x}, set())
            self.assertFalse(h.wants("tp-direct@users.service").is_symlink())
            self.assertNotIn("tp-direct", h.accounts)
            self.assertEqual(g.direct_remove_items(), [])

    def test_password_login_warning(self):
        """直連讓登得進跳板機的人也連得到這台的 SSH：這台接受密碼時提醒。"""
        h = self.gpu()
        for first, warned in (("PasswordAuthentication yes\n", True), ("PasswordAuthentication no\nKbdInteractiveAuthentication yes\n", True),
                              ("PasswordAuthentication no\nKbdInteractiveAuthentication no\n", False)):
            h.sshd(first=first)
            self.assertEqual("這台的 SSH 接受密碼登入" in h.call(h.m.direct_password_warning)[0], warned, first)

    # ---- VM：選單 14 ----

    def test_vm_admin_keys(self):
        """加入、移除登入 VM 的公開金鑰：不能移除最後一把；看不懂的行和註解不動；沒登入過的先提醒。"""
        h = self.gpu()
        g = h.m
        first, second, third = key(), key(), key()
        f = h.path("/home/tpadmin/.ssh/authorized_keys")
        f.parent.mkdir(parents=True)
        start = f'# note {second}\nfrom="10.0.0.0/8" {first} old@pc\nssh-foo AAAA what\n'
        f.write_text(start)
        def menu(*answers):
            with patch.object(g.pwd, "getpwnam", side_effect=KeyError):
                return h.call(g.vm_admin_keys, *answers)
        out, why = menu("")
        self.assertEqual((why, f.read_text()), (None, start))
        self.assertIn(f"  1. {g.fingerprint(first)}  old@pc", out)
        self.assertNotIn(g.fingerprint(second), out)
        self.assertIn("只剩一把", menu("2")[1])
        self.assertIn("已經在清單裡", menu("1", first + " again")[0])
        menu("1", second + " new@pc", "")
        self.assertEqual(f.read_text(), start)
        menu("1", "not a key", second + " new admin;x@pc", "y")
        self.assertEqual(f.read_text(), start + f"{second} new-adminx@pc\n")
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        out = menu("2", "9", "1", "")[0]
        self.assertIn("沒有看到剩下的金鑰登入過", out)
        self.assertIn("要是 1–2 的數字", out)
        h.journal["ssh.service"] = f"Accepted publickey for tpadmin from 172.31.251.1 port 1 ssh2: ED25519 {g.fingerprint(second)}\n"
        out, why = menu("2", "1", "y")
        self.assertIsNone(why)
        self.assertNotIn("沒有看到剩下的金鑰登入過", out)
        self.assertEqual(f.read_text(), f"# note {second}\nssh-foo AAAA what\n{second} new-adminx@pc\n")
        f.write_text(f"{third}\n{third} twice\n")
        self.assertIn("只有這一把", menu("2", "1")[1])

    # ---- 防火牆：不使用 Switch ----

    def test_firewall_without_switch(self):
        """SWITCH_IP=none：轉送埠不接受任何連線，其他規則和有 Switch 時一字不差；別的寫法不接受。"""
        def show(ip):
            return subprocess.run(["sh", str(KIT/"host/vm-firewall.sh"), "print"], capture_output=True, text=True,
                                  env={**os.environ, "SWITCH_IP": ip, "PORTS": "2222-2299"})
        on, off = show(SWITCH), show("none")
        self.assertEqual((on.returncode, off.returncode), (0, 0), on.stderr + off.stderr)
        self.assertEqual(on.stdout.count(SWITCH), 1)
        self.assertEqual(off.stdout, on.stdout.replace(f"tcp dport 2222-2299 ip saddr != {SWITCH} drop", "tcp dport 2222-2299 drop"))
        self.assertNotEqual(on.stdout, off.stdout)
        for bad in ("", "NONE", "none,10.1.2.3", "none 10.1.2.3", "0.0.0.0/0", "10.0.0.0/8", "switch"):
            with self.subTest(bad=bad):
                self.assertNotEqual(show(bad).returncode, 0)


if __name__ == "__main__":
    unittest.main()
