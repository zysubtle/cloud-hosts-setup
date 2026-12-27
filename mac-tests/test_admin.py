#!/usr/bin/env python3
"""Tests of tp-admin.py, the administrator's tool on the Mac.

    python3 test_admin.py <folder of the Mac package> [scenario ...]

Without a scenario all of them run, one after the other. Each has a simulated site of its own (simulated.py): the tool is
the unmodified file, on a terminal, over real SSH. TP_ADMIN_PYTHON chooses the Python that plays the Mac's.
Run only as an unprivileged Linux account that may be thrown away. Nothing outside the test folder is changed."""
import ast
import base64
import contextlib
import ctypes
import fcntl
import hashlib
import io
import json
import locale
import os
from pathlib import Path
import re
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True
import simulated as sim                                                             # noqa: E402
import terminal as console                                                          # noqa: E402

lab, joint, first, verify = sim.lab, sim.joint, sim.first, sim.verify
J, J2, G, G2, V, C, OUT, M = sim.J, sim.J2, sim.G, sim.G2, sim.V, sim.C, sim.OUT, sim.M
START, CHANGES, put = sim.START, sim.CHANGES, sim.put
TOOL = None


@contextlib.contextmanager
def site(settings=True):
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix="tp-mac-") as d:
        s = sim.Site(Path(d), TOOL)
        try:
            s.prepare()
            if settings:
                s.set()
            yield s
        finally:
            s.close()


def installed(s):
    s.admin("setup", answers=[START, CHANGES])


def fingerprint(key):
    """The fingerprint as ssh shows it."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(key.split()[1])).digest()).decode().rstrip("=")


def altered(s, *changes):
    """The site uses a copy of the tool with something else in these places."""
    folder = s.w / f"tool{len(list(s.w.glob('tool*')))}"
    folder.mkdir()
    for p in Path(TOOL).glob("*.zip"):
        (folder / p.name).symlink_to(p)
    text = (Path(TOOL) / "tp-admin.py").read_text()
    for old, new in changes:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    (folder / "tp-admin.py").write_text(text)
    s.tool = folder


def forged(kind, data):
    """A code the scripts would not make, with the right checksum."""
    head = f"TPGPU1-{kind}-"
    return head + base64.b32encode(data).decode().rstrip("=") + "-" + hashlib.sha256(head.encode() + data).hexdigest()[:8].upper()


def usercode(s, name):
    return joint.emitted(s.manage("user", [name, ""], 3, person=name), "USER")


def use(s, name, out):
    """The colleague pastes ACCESS on the Claude server."""
    s.manage("user", [joint.emitted(out, "ACCESS")], person=name)


def trees(s, *roles):
    """Everything on the machines except what each role script writes at every start (its lock and log)."""
    noise = ("run/tp-gpu-setup.lock", "var/log/tp-gpu-setup.log")
    out = {}
    for role in roles or ("jump", "claude", "gpu", "vm"):
        out[role] = {k: v for k, v in first.tree(s.machines[role]).items() if k not in noise}
        out[role + " home"] = first.tree(s.w / ("admin-" + role))
    return out


def everything(s, role):
    """The text of all files a machine has now, but not those of the pack itself."""
    return "".join(p.read_text(errors="replace") for d in (s.machines[role], s.w / f"admin-{role}") for p in d.rglob("*")
                   if p.is_file() and "tp-gpu-kit" not in p.parts and p.suffix != ".zip")


def difference(before, after):
    return {k: d for k in before if (d := first.changed(before[k], after[k]))}


def secrets_kept(s):
    """No password and no code in any file of the tool; only the administrator can read them."""
    text, loose = "", []
    for p in s.conf.rglob("*"):
        if p.stat().st_mode & 0o077:
            loose.append(p)
        if p.is_file():
            text += p.read_text(errors="replace")
    return not loose and not any(x in text for x in sim.PASSWORDS.values()) and not re.search(r"TPGPU1-[A-Z]+-[A-Z2-7]{8}", text)


# ---- the table of answers ----
# Steps of the scripts that ask something and that tp-admin.py never comes to with its menus. Should one come up all the
# same, the administrator is asked. A new version of a pack has to be read again when this list no longer fits.
ELSEWHERE = {
    "jump": """adopt_old_state remove_all reboot_now relay_remove jp_from jp_relay pick_name jp_grant jp_claude_changed jp_choose_path jp_move
               jp_direct_ip jp_drop_switch jp_drop_direct""",
    "claude": "adopt_old_state remove_all reboot_now",
    "gpu": """adopt_old_state remove_all reboot_now relay_remove switch_role sw_relay sw_code sw_server sw_grant gpu_packages
              gpu_vfio gpu_switch_ip gpu_guard fix_other_vms gpu_reserve gpu_image create_vm ensure_install_vm gpu_server no_switch direct_guard
              direct_drop_switch direct_restore_switch direct_drop vm_admin_keys vm_driver vm_versions ask_moved_file ask_mem vm_build
              vm_update_image vm_restart vm_extra extra_install vm_upgrade vm_export export_open export_close put_pick put_ask_name ask_path
              put_consent colleagues vm_data vm_limits build_role build_base gpu_remove_vm detect_role""",
}
HANDED = {"jump": {"DKEY", "USER", "GRANT"}, "claude": {"SITE"}, "gpu": {"DIRECT", "APPLY"}}      # codes the tool passes on
TABLES = {"jump": ("jump", "grant", "revoke"), "claude": ("claude",), "gpu": ("dkey", "link", "create", "stop")}


def words(node, source, calls):
    """The possible texts of a question, with X for what is only known at run time."""
    if isinstance(node, ast.Constant):
        return [str(node.value)]
    if isinstance(node, ast.JoinedStr):
        out = [""]
        for x in node.values:
            more = words(x.value if isinstance(x, ast.FormattedValue) else x, source, calls)
            out = [a + b for a in out for b in more]
        return out
    if isinstance(node, ast.BinOp):
        return [a + b for a in words(node.left, source, calls) for b in words(node.right, source, calls)]
    if isinstance(node, ast.IfExp):
        return words(node.body, source, calls) + words(node.orelse, source, calls)
    return calls.get(getattr(node, "id", ""), ["X"])


def questions(source):
    """[(function, helper, possible texts)] for every place where the script asks."""
    tree, out = ast.parse(source), []
    functions = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)]
    every = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    for n in every:
        if n.func.id not in ("ask", "yes", "choose", "code_read"):
            continue
        f = max((f for f in functions if f.lineno <= n.lineno <= f.end_lineno), key=lambda f: f.lineno)
        given = {}                      # what the callers of f hand it as its question
        for c in every:
            if c.func.id == f.name:
                for a, x in zip(f.args.args, c.args):
                    given.setdefault(a.arg, []).extend(words(x, source, {}))
        out.append((f.name, n.func.id, sorted(set(words(n.args[0], source, given)))))
    return out


def scenario_table():
    """Every place where a script asks is answered by a rule, or left to the administrator on purpose."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    packs, places, used = tool.packs(), 0, set()
    other = sim.load("distribute", Path(TOOL) / "distribute.py")
    verify("tp-admin.py and distribute.py deliver the same packs", tool.PACKS == {k: other.PACKAGES[k][1] for k in tool.PACKS}
           and tool.MASTER == other.MASTER)
    for role, sha in tool.KNOWN.items():
        with zipfile.ZipFile(io.BytesIO(packs[role][0])) as z:
            source = z.read("tp-gpu-kit/" + tool.SCRIPTS[role])
        verify(f"{role}: the answers were checked against the script in this pack", hashlib.sha256(source).hexdigest() == sha)
        rules = [(step, start.replace("{name}", "X")) for t in TABLES[role] for step, start, _ in tool.ANSWERS[t]]
        notes, elsewhere, seen, unknown = [n[:2] for n in tool.NOTES], set(ELSEWHERE[role].split()), set(), []
        asked = questions(source.decode())
        for f, helper, texts in asked:
            hits = [(f, start) for step, start in rules if step == f and any(re.match(start, x) for x in texts)]
            notes_hit = [n for n in notes if n[0] == f and any(x.startswith(n[1]) for x in texts)]
            code = helper == "code_read" and texts[0] in HANDED[role]
            if f == "menu_loop" or code or hits or notes_hit or f in tool.REPAIRS:
                used.update(notes_hit)
                seen.update(hits)
            elif f in elsewhere:
                seen.add(f)
            else:
                unknown.append((f, texts))
        places += len(asked)
        for x in unknown:
            print("   no rule, no note:", x)
        verify(f"{role}: {len(asked)} places, each has its rule, its note or its reason", not unknown)
        idle = [r for r in rules if r not in seen] + sorted(elsewhere - seen)
        for x in idle:
            print("   fits nothing:", x)
        verify(f"{role}: no rule and no reason is out of date", not idle)
    old = {n[:2] for n in tool.NOTES} - used
    verify(f"no note is out of date {old or ''}", not old)
    verify(f"{places} places in all", places > 150)
    text = ('！轉送埠：76 個在等連線（應該是 78 個）\n！2222–2299 埠有別的程式在等連線（防火牆只讓 Switch 連進這些埠）：'
            '100.64.9.4:2223（users:(("systemd-socket-",pid=3228,fd=3),("systemd",pid=1,fd=45))）、'
            '100.64.9.4:2222（users:(("systemd-socket-",pid=3223,fd=3),("systemd",pid=1,fd=44))）\n')
    verify("forwarded ports that colleagues are using at the moment are not a warning", tool.warnings("！還沒有\n" + text) == ["！還沒有"])
    with zipfile.ZipFile(io.BytesIO(packs["gpu"][0])) as z:
        program, script = (z.read(f"tp-gpu-kit/{x}").decode() for x in ("host/tp-direct-change.py", "gpu-side.py"))
    good, boot, title = "✓ 直連換好了", "！沒有設成開機時自動連線", "上次換直連設定的結果（"
    verify("what the tool looks for in the news of a change of the direct connection is what the kit prints",
           f'"{good}' in program and f'"{boot}' in program and f'f"{title}' in script and script.count('say("  " + x)') >= 2)
    failed = "  ！同事用的連線：登入不了 192.0.2.9:22\n    → 原因\n  ✗ 沒有換。原來的設定和連線都沒有動過\n"
    verify("   a change that was undone or never begun is a warning, with the title above it", all(
        tool.warnings(before + failed + "接下來\n") == (before + failed).splitlines()[skip:] for before, skip in ((title + "）：\n", 0), ("", 0), ("說明。\n", 1))))
    verify("   one that worked in the end is not", tool.warnings(f"{title}）：\n  ！換到一半停了\n  {good}：兩條\n") == []
           and tool.warnings(f"{title}）：\n  {boot}，請執行\n  {good}：兩條\n") == [f"  {boot}，請執行"])
    server = SimpleNamespace(key="jump", by_hand="ssh jump-admin", script="tp-r2.3.6/tp-gpu-kit/claude-side.py", call=None, probe=lambda: None)
    sound = "\n".join(tool.SOUND["jump"].values())

    class Here(dict):
        s = {"claude_from": "198.51.100.7,203.0.113.0/28"}
    here = Here(jump=SimpleNamespace(facts={"state": {}}))

    def found(text="", limits=(), end=0):
        server.call = lambda program, *ips: {"limits": list(limits) * len(ips) if ips == ("198.51.100.7", "203.0.113.0") else []}
        talk = SimpleNamespace(text=f"{text}\n{sound}\n", stuck="", menu=[], trusted=True, offers=[], end=end)
        return tool.findings(here, server, talk)
    warning = "！sshd 有 AllowUsers、AllowGroups、DenyUsers 或 DenyGroups，請確認 tp-relay 沒有被擋掉"
    verify("AllowUsers on the jump: no warning when the relay account is let in from the Claude server", found(warning, [["allowusers tp-relay"]]) == ([], []))
    verify("   but one when it is not, or when that cannot be seen", all(found(warning, x) == ([warning], []) for x in (
        [["allowusers admin"]], [["allowusers tp-relay", "denygroups users"]], [["allowusers tp-relay"], []], [[]])))
    def broken(*_):
        raise tool.Lost("the connection broke")
    talk = SimpleNamespace(text=f"！還沒有\n{warning}\n{sound}\n", stuck="", menu=[], trusted=True, offers=[], end=0)
    found()
    server.call = broken
    old, own = tool.findings(here, server, talk)
    verify("   and when the connection breaks meanwhile, nothing that was found is lost", old == ["！還沒有", warning] and [str(x) for x in own] == [
        "the connection broke"])

    class Knock:
        """The machine that knocks at the jump; what it answers."""
        def __init__(self, *events):
            self.read = lambda wait, events=list(events): ("", events.pop(0))
            self.why, self.cut, self.send = (lambda: tool.Lost("the connection broke")), (lambda: None), (lambda **a: None)
    far = Here(jump=SimpleNamespace(keys=["ssh-ed25519 A"], call=lambda *a, **k: {"peers": {}}))
    far.s = {f"claude_{k}": v for k, v in (("to", "192.0.2.9"), ("port", "22"), ("from", "198.51.100.7"))}
    opened = {"open": 4}
    for events, lost, said in (((None,), True, "broke"), ((opened, None), True, "broke"), ((opened, {"keys": []}), True, "没有收到"),
                               ((opened, "idle"), True, "没有动静"), (("idle",), True, "没有动静"), (({"error": "x"},), False, "连不到跳板机"),
                               ((opened, {"keys": ["ssh-ed25519 B"]}), False, "不是跳板机的")):
        far["claude"] = SimpleNamespace(start=lambda *a, **k: Knock(*events))
        try:
            tool.source(far, "claude")
            why = ""
        except tool.Halt as e:
            why = str(e) if isinstance(e, tool.Lost) == lost else ""
        verify(f"what a server says that looks for the jump: {events} is taken for {'a broken connection' if lost else 'a problem of the jump'}", said in why)
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        ssh, begun = Path(d) / "ssh", Path(d) / "begun"
        ssh.write_text(f'#!/bin/sh\necho >> {begun}\ncat "{d}/$(wc -l < {begun})" >&2\n')
        ssh.chmod(0o755)
        gone, refused, let_in = (f"OpenSSH_9.6\ndebug1: x\n{x}\n" for x in (
            "Connection closed by 192.0.2.9 port 22", "x@192.0.2.9: Permission denied (publickey).", "Authenticated to 192.0.2.9 ([192.0.2.9]:22)."))
        for what, said, times, bad in (("is let in", [let_in], 1, None), ("loses one connection", [gone, let_in], 2, None),
                                       ("loses two", [gone, gone], 2, gone), ("is refused, which is final", [refused, let_in], 1, refused)):
            begun.write_text("")
            for i, x in enumerate(said, 1):
                (Path(d) / str(i)).write_text(x)
            r = sp.run([sys.executable, "-c", tool.RELOGIN, "nonce", "users"], env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}"}, capture_output=True)
            told = json.loads(r.stdout.split(b"\x1enonce")[1])["users"]
            verify(f"the GPU server logs in once more, and {what}", len(begun.read_text()) == times and told == ([bad.splitlines()[2]] if bad else []))

    def planned(done=(), change=(None, None), kept="ssh-ed25519 GPU"):
        """What the plan says for the jump, with this on record there."""
        four = {k: SimpleNamespace(key=k, keys=[f"ssh-ed25519 {k.upper()}"], facts={"script": "", "state": {}, "link": None, "change": list(change)})
                for k in ("jump", "claude", "gpu", "vm")}
        four["jump"].facts["state"] = {"jump": {"done": list(done), "direct": {"hostkey": kept}}} if done else {}
        far = Here(four)
        far.s = {"installed": tool.FOLDER, "route": "direct", "claude_from": "198.51.100.7", "gpu_to": "192.0.2.9", "gpu_port": "22"}
        return tool.plan(far)["jump"]
    steps, wait = ("claude", "relay", "site"), ("wait", "wait")
    verify("the plan names what is new on the GPU server, when the jump has the old ones and will ask", "改收" not in planned(steps)
           and "改收 GPU 服务器新的直连金钥，到时另外确认" in planned(steps, wait) and "改收 GPU 服务器新的主机金钥，到时另外确认" in planned(steps, kept="ssh-ed25519 X")
           and "改收 GPU 服务器新的直连金钥和主机金钥，" in planned(steps, wait, "ssh-ed25519 X"))
    verify("   not when the jump is new, and gets them without a question", not any("改收" in planned(x, wait) for x in ((), ("claude",))))
    crash = 'Traceback (most recent call last):\n  File "/srv/tp-vm/tp-vm-check.py", line 3, in <module>\nValueError: no\n'
    verify("a check program that crashes is reported", [x.split(":")[0] for x in found(crash)[0]] == ["Traceback (most recent call last)", "ValueError"])
    verify("a script that prints all that is wanted and then does not end properly is reported", found("", end=1) == ([], ["脚本没有正常结束，原因看完整的记录"]))
    began = time.time()
    many, long = "".join(f"python3: {i}\n" for i in range(300000)), "！2222–2299 埠有別的程式在等連線（" * 200000
    verify("a server cannot keep the tool busy with a lot of lines, or with a very long one", len(found(many)[0]) == 300000
           and tool.warnings(long) == [long] and time.time() - began < 30)
    tool.SILENT = 5
    deaf = tool.Remote(SimpleNamespace(uid=None, target="x", ssh=lambda *more: ["sh", "-c", "exec sleep 100"]), "", (), False, 100)
    began = time.time()
    for _ in range(100):
        deaf.write(b"x" * 4096)
    verify("a server that takes no answers cannot stop the tool either", deaf.p.returncode is not None and time.time() - began < 5)
    tool.MOST = 1 << 20
    try:
        said = str(tool.Local("claude", "x", Path("/nowhere")).call("import os\nwhile True:\n    os.write(1, b'x' * 65536)", root=False))
    except tool.Halt as e:
        said = str(e)
    verify("a server that never stops sending is cut off", "多得不正常" in said)
    libc = ctypes.CDLL(None)
    libc.wcwidth.argtypes = [ctypes.c_wchar]
    locale.setlocale(locale.LC_ALL, "C.UTF-8")
    size, over = os.environ.get("COLUMNS"), []
    os.environ["COLUMNS"] = "80"
    for start in range(0x40, 0x110000, 64):                 # every character that the tool lets through, 64 to a line
        line = tool.clean("".join(chr(c) for c in range(start, start + 64) if not 0xD800 <= c < 0xE000))
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            tool.quote(line)
        over += [x for x in shown.getvalue().split("\n") if sum(max(0, libc.wcwidth(c)) for c in x) > 80]
    verify("no character makes a line wider than the terminal", not over)
    for what, text_ in (("lines", "line\n" * 5000 + "the question"), ("one line", "x" * 500000 + "the question")):
        with contextlib.redirect_stdout(io.StringIO()) as shown:
            tool.quote(text_)
        verify(f"a text without end does not fill the terminal, and its end is what is shown: {what}",
               shown.getvalue().count("\n") == tool.LINES + 1 and shown.getvalue().endswith("the question\n") and "看完整的记录" in shown.getvalue())
    os.environ.pop("COLUMNS") if size is None else os.environ.update(COLUMNS=size)
    for what, bad in (("another program on such a port", text.replace('"systemd-socket-",pid=3223', '"python3",pid=3223')),
                      ("a port that is missing", text.replace("76", "75"))):
        verify(f"   but {what} is", len(tool.warnings(bad)) == 2)


def scenario_first():
    """The first installation, from typing the settings to the last check; and once more."""
    with site(settings=False) as s:
        x = s.settings
        typed = [("跳板机的 SSH 别名：", "no such alias"), ("跳板机的 SSH 别名：", x["jump"]), ("Claude 服务器的 SSH 别名：", x["claude"]),
                 ("GPU 服务器的 SSH 别名.*：", x["gpu"]), ("GPU 服务器的出口 IP.*：", "300.1.2.3"), ("GPU 服务器的出口 IP.*：", x["gpu_from"]),
                 ("Claude 服务器的出口 IP.*：", x["claude_from"]), (r"给 GPU 服务器连的 IP \[127.0.0.2\]：", ""),
                 (r"给 GPU 服务器连的 SSH 端口 .*：", x["gpu_port"]), (r"给 Claude 服务器连的地址.*\[127.0.0.2\]：", ""),
                 (r"给 Claude 服务器连的 SSH 端口 .*：", x["claude_port"])]
        s.conf.mkdir(mode=0o700)
        (s.conf / "settings.json").write_text(json.dumps({"vm": "vm-admin"}))
        before = trees(s)
        out = s.admin("setup", "--check-only", answers=typed)
        verify("settings: typed once, wrong ones are asked again", json.loads((s.conf / "settings.json").read_text()) == x
               and "要是 ~/.ssh/config 里的别名" in out and "要是 IPv4 地址或网段" in out)
        verify("precheck: passes, and says which source addresses the jump sees",
               out.count("  ✓ ") == 7 and f"来源 {G}，和设置相符" in out and f"来源 {OUT}，和设置相符" in out)
        verify("precheck: nothing was changed on any machine, no role script was run",
               difference(before, trees(s)) == {} and not s.asked and not s.ran)

        out = s.admin("setup", answers=[START, CHANGES])
        verify("setup: all steps, and no warning at the end", all(f"\n{n}/11 " in out for n in range(1, 12)) and "装好了。接着执行 add" in out)
        verify("setup: the plan names every account and service that is new on the jump", all(x in out.split("开始？")[0] for x in (
            "tp-relay", "tp-direct", "tp-tunnel", "tp-entry@")))
        jump, gpu = s.state("jump"), s.state("gpu")
        verify("setup: the jump has the settings", jump["claude"] == OUT and jump["direct"]["from"] == G and jump["direct"]["jump"] == J
               and jump["hop1_port"] == s.ports["jump"] and gpu["direct"]["jump"]["port"] == s.ports["direct"])
        verify("setup: both direct connections are up", set(s.links) == {"users", "admin"})
        changed = difference(before, trees(s))
        kit = {k: v for k, v in changed.items() if k.endswith(" home")}
        verify("setup: in the home folders only the packs are new", set(kit) == {f"{r} home" for r in ("jump", "claude", "gpu", "vm")}
               and all(x.startswith("tp-gpu-kit/" if r == "vm home" else "tp-r2.3.6/") for r, v in kit.items() for x in v))
        verify("setup: the GPU host got the direct connection and what the administrator agreed to, nothing else",
               changed["gpu"] == ["etc/default/tp-vm-reserve", "etc/systemd/system/tp-direct@.service", "etc/tp-direct/admin.conf",
                                  "etc/tp-direct/admin.key", "etc/tp-direct/known_hosts", "etc/tp-direct/users.conf",
                                  "etc/tp-direct/users.key", "var/lib/tp-gpu-setup/gpu.json"])
        verify("setup: nothing in the VM was changed", "vm" not in changed)
        verify("setup: the two colleagues on the old path were not interrupted",
               all(s.old_path(n, s.old_keys[x]) for n, x in ((1, "one"), (2, "two"))))
        got = [q for q in s.asked if q[0] == "claude" and q[1][0] == "code_read"]
        verify("setup: the Claude server was only given the setup code", len(got) == 1 and "設定碼" in got[0][2])
        verify("setup: neither a code nor a password is shown", not re.search(r"TPGPU1-[A-Z]+-[A-Z2-7]{8}", out)
               and all(p not in out for p in sim.PASSWORDS.values()))
        left = {r: everything(s, r) for r in ("jump", "claude", "gpu", "vm")}
        verify("setup: no password in any file of any machine, and no code on the Claude server but its setup code",
               not any(p in text for text in left.values() for p in sim.PASSWORDS.values())
               and set(re.findall(r"TPGPU1-([A-Z]+)-[A-Z2-7]{8}", left["claude"])) == {"SITE"})
        verify("setup: no password and no code in the tool's files, readable by the administrator only", secrets_kept(s))
        by_hand = lab.run(["/usr/bin/ssh", "-F", s.conf / "ssh_config", "-oBatchMode=yes", "tp-gpu-vm", "echo by-hand $SIM_ROLE"], check=False)
        verify("setup: the SSH settings it wrote also work by hand", by_hand.stdout == "by-hand vm\n")
        verify("setup: the connections of the tool are closed", not list(s.conf.glob("c????????")))

        before, s.asked[:] = trees(s), []
        out = s.admin("setup")
        verify("setup again: only checks", out.count("已经装好，只核对") == 4 and "开始？" not in out and "没有要处理的地方" in out
               and difference(before, trees(s)) == {} and all(q[1][1] == "menu_loop" for q in s.asked))
        out = s.admin("check")
        verify("check: one line for each machine", [x for x in ("跳板机", "Claude 服务器", "GPU 服务器", "VM")
                                                     if re.search(f"✓ {x} +没有警告", out)] == ["跳板机", "Claude 服务器", "GPU 服务器", "VM"])


def scenario_people():
    """Colleagues: a new one, one who comes from the old Claude server, removed, and back again."""
    with site() as s:
        installed(s)
        jump, vm = (lambda: s.state("jump")["users"]), (lambda: json.loads((s.machines["vm"] / "srv/tp-gpu/users.json").read_text())["users"])
        code = again = usercode(s, "three")
        out = s.admin("add", answers=[("  > ", code[:-1] + ("0" if code[-1] != "0" else "1")), ("核对码不符[^>]*  > ", code[:90]),
                                      ("接着贴[^>]*  > ", code[90:]), START])
        three = joint.emitted(out, "ACCESS")
        use(s, "three", out)
        verify("add: a damaged code is refused, a wrapped one is put together; the new colleague works",
               "新用户" in out and "连得到这个容器，主机金钥相同" in out and s.works("three"))
        verify("add: no question about the backend was put to the administrator", "由你决定" not in out)
        out = s.admin("add", answers=[("  > ", code), START])
        verify("add: the same code again gives the same access code, and changes nothing",
               "金钥也相同" in out and joint.emitted(out, "ACCESS") == three and s.works("three") and s.events.count("created3") == 1)

        code = usercode(s, "one")
        out = s.admin("add", answers=[("  > ", code), (r"开始？\[y/N\]：", "n")], rc=3)
        verify("add: nothing happens without the administrator's yes", "one" not in jump() and "没有改任何东西" in out)
        out = s.admin("add", answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "n")], rc=3)
        verify("add: replacing a key is the administrator's decision; no leaves the old one in place",
               "先和本人约好时间" in out and "你选了不做" in out and s.old_path(1, s.old_keys["one"]) and "entry" not in jump()["one"])
        out = s.admin("add", answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        use(s, "one", out)
        verify("add: a colleague from the old server keeps the container; the old key is out",
               "已经有这位用户的容器，金钥不同" in out and s.works("one", "three") and not s.old_path(1, s.old_keys["one"])
               and s.events == ["created1", "created2", "created3"])
        out = s.admin("add", answers=[("  > ", usercode(s, "Three")), (r"开始？\[y/N\]：", "n")], rc=3)
        verify("add: a name that differs only in upper and lower case is pointed out", "只差大小写的名称：three" in out)

        before = trees(s)
        out = s.admin("remove", "nobody", answers=[(r"也移除。\[y/N\]：", "y")])
        verify("remove: an unknown name changes nothing, the known ones are listed", "都没有 nobody。现在有：\n    │ one、three、two\n" in out
               and "没有 nobody 的授权和入口" in out and "本来就没有 nobody" in out and difference(before, trees(s)) == {})
        out = s.admin("remove", "three", answers=[(r"移除 three？\[y/N\]：", "")], rc=3)
        verify("remove: nothing happens without yes", s.works("three") and "tp-gpu-user3" in out)
        keys = s.machines["jump"] / "tp-relay/authorized_keys"
        line = next(x for x in keys.read_text().splitlines() if x.endswith(" tp:three"))
        out = s.admin("remove", "three", answers=[(r"移除 three？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("remove: out on the jump and in the VM, the files stay", "three" not in jump() and not s.works("three")
               and [u["active"] for u in vm() if u["name"] == "three"] == [False] and (s.workspace(3)).is_dir() and s.works("one"))
        out = s.admin("remove", "three", answers=[(r"也移除。\[y/N\]：", "y")])
        verify("remove: once more, there is nothing left to do", "本来就没有 three" in out)
        with keys.open("a") as f:
            f.write(line.replace("tp:three", "tp:ghost") + "\n")
        out = s.admin("remove", "ghost", answers=[(r"也移除。\[y/N\]：", "y")])
        verify("remove: a key that is on the jump's list only is found and removed too", "已完全移除" in out and "ghost 已经移除" in out
               and "ghost" not in keys.read_text() and "one" in keys.read_text())
        out = s.admin("add", answers=[("  > ", again), START, (put(r"恢復這個容器.*\[Y/n\]："), "y")])
        verify("add: someone who comes back; whether the old files are theirs is the administrator's decision",
               "以前移除过，文件还留着" in out and "确认是同一个人" in out and joint.codes(out, "ACCESS"))
        out = s.admin("remove", "three", answers=[(r"移除 three？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "y")])
        verify("remove: with the files, when the administrator says so", not s.workspace(3).exists() and "three" not in [u["name"] for u in vm()])
        verify("no password and no code in the tool's files", secrets_kept(s))


def scenario_precheck():
    """Everything that must stop before a change: each time one thing is wrong, and nothing may be changed."""
    with site() as s:
        config, known = s.mac / "ssh_config", s.mac / "known_hosts"
        files = {p: p.read_text() for p in (config, known, *(s.machines[r] / x for r, x in (
            ("jump", "etc/os-release"), ("claude", "etc/machine-id"), ("gpu", "var/lib/tp-gpu-setup/gpu.json"),
            ("vm", "var/lib/tp-gpu-setup/vm.json"), ("claude", "admin-bin/sudo"))))}
        jump_state = s.machines["jump"] / "var/lib/tp-gpu-setup/jump.json"
        jump_state.parent.mkdir(parents=True, exist_ok=True)
        claude_state = s.machines["claude"] / "var/lib/tp-gpu-setup/claude.json"
        claude_state.parent.mkdir(parents=True, exist_ok=True)
        gpu, vm = json.loads(files[s.machines["gpu"] / "var/lib/tp-gpu-setup/gpu.json"]), json.loads(files[s.machines["vm"] / "var/lib/tp-gpu-setup/vm.json"])
        other = lab.key(s.w / "other")

        def stops(what, *said, change=None, passwords=None, logins=True, **settings):
            for p, text in files.items():
                p.write_text(text)
            for p in (jump_state, claude_state):
                p.unlink(missing_ok=True)
            for p, text in (change or {}).items():
                p.write_text(text if isinstance(text, str) else json.dumps(text))
            s.set(**settings)
            before = trees(s)
            s.programs.clear()
            out = s.admin("setup", rc=1, passwords=passwords)
            missing = [x for x in said if x not in out]
            if missing or difference(before, trees(s)) or s.asked or s.ran or "开始？" in out or bool(s.programs) != logins:
                print(joint.safe(out))
            verify("stops: " + what, not missing and difference(before, trees(s)) == {} and not s.asked and not s.ran and "开始？" not in out
                   and bool(s.programs) == logins)
            return out
        lines = files[known].splitlines(True)
        out = stops("a host key the Mac has not seen", "还没有核对过主机金钥（Claude 服务器）", "ssh claude-admin",
                    change={known: "".join(x for x in lines if not x.startswith(f"[{C}]"))})
        verify("   the other machines are still checked, to say everything at once", out.count("  ✓ ") == 5)
        stops("a host key that changed", "跳板机的主机金钥和这台 Mac 记录的不同", "确认是重装过，才照 README 第 9 节",
              change={known: "".join(x if not x.startswith(f"[{J}]") else x.split()[0] + " " + other + "\n" for x in lines)})
        for how in ("ProxyJump claude-admin", f"ProxyJump {C}", f"ProxyCommand ssh -W %h:%p someone@{C}"):
            stops("a login that goes through the Claude server: " + how.split(" ssh")[0], "登录 GPU 服务器会经过 Claude 服务器", "还没有登录任何服务器",
                  change={config: f"Host gpu-admin\n  {how}\n" + files[config]}, logins=False)
        stops("two aliases for one machine", "有两个指到同一台", claude="jump-admin", logins=False)
        stops("two machines that are one", "跳板机和 Claude 服务器是同一台机器",
              change={s.machines["claude"] / "etc/machine-id": (s.machines["jump"] / "etc/machine-id").read_text()})
        stops("another source address than in the settings", f"跳板机看到 GPU 服务器的来源是 {G}，设置里是 {G2}", gpu_from=G2)
        stops("a closed port", "Claude 服务器连不到跳板机的", "云端防火墙", "│ [Errno 111] Connection refused\n", claude_port=str(lab.free(J)))
        stops("another machine at the address", "看到的主机金钥，不是跳板机的", gpu_to=C, gpu_port=str(s.admin_port["claude"]))
        stops("the Mac comes from the Claude server's address", f"这台 Mac 和 Claude 服务器用同一个来源 IP（{M}）", claude_from=f"{OUT},{M}")
        others = [socket.create_connection((J, s.ports["jump"]), source_address=(OUT, 0)) for _ in range(3)]
        s.set()

        def leave(q):
            """While the tool looks where the Claude server comes from, another connection from the same address ends."""
            if others and q["kind"] == "program" and q["role"] == "claude" and q["args"][-1:] == ["4"]:
                others.pop().close()
        s.hook = leave
        out = s.admin("setup", "--check-only")
        s.hook = None
        verify("connections of users that end at the same moment do not confuse the source address", not others and f"来源 {OUT}，和设置相符" in out)
        (s.w / "sudo.log").write_text("")
        stops("a wrong sudo password", "Claude 服务器的 sudo 密码不对", passwords={**sim.PASSWORDS, "claude": "wrong"})
        verify("   which is tried once only", (s.w / "sudo.log").read_text().split().count("claude") == 1)
        stops("an account without sudo", "不能用 sudo",
              change={s.machines["claude"] / "admin-bin/sudo": "#!/bin/sh\necho 'x is not in the sudoers file.' >&2; exit 1\n"})
        stops("another system", "系统是 Debian 12，要是 Ubuntu 22.04 或 24.04",
              change={s.machines["jump"] / "etc/os-release": 'ID=debian\nVERSION_ID="12"\nPRETTY_NAME="Debian 12"\n'})
        gpu_file, vm_file = s.machines["gpu"] / "var/lib/tp-gpu-setup/gpu.json", s.machines["vm"] / "var/lib/tp-gpu-setup/vm.json"
        stops("a GPU server that is not deployed", "GPU 服务器还没有部署完", change={gpu_file: {**gpu, "done": gpu["done"][:-1]}})
        stops("a VM that is not finished", "VM 还没有设定完", change={vm_file: {**vm, "done": vm["done"][:-1]}})
        stops("a VM that is not the one in this GPU server", "不是这台 GPU 服务器里的那一个", change={gpu_file: {**gpu, "vm_hostkey": other}})
        stops("a jump with a Switch", "经 Switch 的路线", change={jump_state: {"profile": "TPGPU1", "done": ["claude"], "claude": OUT, "from": "192.0.2.7"}})
        stops("a jump that was set up with another address", f"│ Claude 服务器的出口 IP：装好的是 192.0.2.7，设置里是 {OUT}\n", "setup --edit",
              change={jump_state: {"profile": "TPGPU1", "done": ["claude"], "claude": "192.0.2.7"}})
        out = stops("a record on a server that cannot be read", "Claude 服务器送来的内容看不懂",
                    change={claude_state: {"profile": "TPGPU1", "done": 5}})
        verify("   the other machines are still checked", all(f"✓ {x}" in out for x in ("跳板机", "GPU 服务器", "VM")))
        stops("a machine that already has another role", "这台已经设定成 GPU 服务器，不能再当跳板机",
              change={s.machines["jump"] / "var/lib/tp-gpu-setup/gpu.json": {"profile": "TPGPU1", "done": []}})


def scenario_refusals():
    """When the tool does not start at all."""
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        home, tool = Path(d), Path(TOOL) / "tp-admin.py"
        env = {**os.environ, "HOME": d, "LANG": "C.UTF-8"}

        def run(argv, **more):
            code, out = terminal(argv, {**env, **more})
            return code, out
        code, out = run([sim.PYTHON, tool, "check"], CLAUDECODE="1")
        verify("not inside Claude Code", code == 1 and "不要在 Claude Code 里执行" in out)
        r = sp.run([sim.PYTHON, tool, "check"], env=env, stdin=sp.DEVNULL, capture_output=True, text=True)
        verify("not without a terminal", r.returncode == 1 and "请直接在终端执行" in r.stderr)
        code, out = run([sim.PYTHON, tool, "add"])
        verify("add before setup", code == 1 and "还没有设置：先执行" in out)
        verify("its folder is the administrator's only", (home / ".tp-admin").stat().st_mode & 0o777 == 0o700)
        import fcntl
        with open(home / ".tp-admin/lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            code, out = run([sim.PYTHON, tool, "check"])
        verify("not twice at the same time", code == 1 and "另一个 tp-admin.py 正在执行" in out)
        copy = home / "copy"
        copy.mkdir()
        (copy / "tp-admin.py").write_bytes(tool.read_bytes())
        code, out = run([sim.PYTHON, copy / "tp-admin.py", "setup"])
        verify("not without the packs", code == 1 and "请保留整个文件夹" in out)
        master = next(Path(TOOL).glob("tp-gpu-kit-*.zip"))
        data = bytearray(master.read_bytes())
        data[len(data) // 2] ^= 1
        (copy / master.name).write_bytes(data)
        code, out = run([sim.PYTHON, copy / "tp-admin.py", "setup"])
        verify("not with a pack that was changed, before anything else", code == 1 and "SHA-256 不对，没有连接任何服务器" in out and "1/11" not in out)
        code, out = run([sim.PYTHON, tool, "selftest"])
        verify("selftest", code == 0 and "自检通过" in out and "✗" not in out)
        if code:
            print(out)
        other, where = home / "other", 'path="/usr/sbin:/usr/local/sbin:/sbin"'
        other.mkdir()
        (other / master.name).symlink_to(master.resolve())
        text = tool.read_text(encoding="utf-8")
        assert text.count(where) == 1
        (other / "tp-admin.py").write_text(text.replace(where, f'path="{other}"'), encoding="utf-8")
        (other / "sshd").write_text("#!/usr/bin/python3\nimport re, socket, sys\nport = int(re.search(r'Port (\\d+)', open(sys.argv[-1]).read())[1])\n"
                                    "s = socket.create_server(('127.0.0.1', port))\nprint('fatal: not permitted', file=sys.stderr, flush=True)\n"
                                    "while True:\n    c = s.accept()[0]\n    c.sendall(b'SSH-2.0-x\\r\\n')\n    c.close()\n")
        (other / "sshd").chmod(0o755)
        code, out = run([sim.PYTHON, other / "tp-admin.py", "selftest"])
        verify("selftest: a system that does not let an ordinary account run sshd is not a failure, and the reason is shown",
               code == 0 and "自检通过" in out and "跳过，临时的 sshd 不能用自己的账号执行。fatal: not permitted" in out)
        (other / "bin").mkdir()
        python = other / "bin/python3"
        python.write_text("#!/bin/sh\necho 'xcode-select: note: No developer tools were found, requesting install.' >&2\nexit 1\n")
        python.chmod(0o755)
        for what, option, why in (("an sshd that gives up right after the login", "ChrootDirectory=/nowhere", "临时的 sshd 不能用自己的账号执行。"),
                                  ("only the stand-in for python3 that macOS has", f"SetEnv=PATH={python.parent}:/usr/bin:/bin", "经 SSH 登录这台时，")):
            (other / "sshd").write_text(f'#!/bin/sh\nexec /usr/sbin/sshd -o "{option}" "$@"\n')
            code, out = run([sim.PYTHON, other / "tp-admin.py", "selftest"])
            verify(f"   the same with {what}", code == 0 and "自检通过" in out and f"跳过，{why}" in out)


def terminal(argv, env, keys=b""):
    import pty
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(str(argv[0]), [str(x) for x in argv], env)
    out = b""
    if keys:
        os.write(fd, keys)
    while True:
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        out += data
    os.close(fd)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), out.decode("utf-8", "replace")


def interrupted(s, when):
    """Install, and let the line break where when(event) names a place that has not been tried. Each run goes on after the
    last one. Returns {place: the commands the server still ran after the break}."""
    places, broken = {}, []         # place: what this machine still ran after the break

    def hook(q):
        place = when(q)
        if broken and q["kind"] == "run":
            places[broken[0]].append(" ".join(q["cmd"]))
        elif place and place not in places and not broken:
            places[place] = []
            broken.append(place)
            s.cut(q["role"])
    s.hook, old, runs = hook, None, 0
    while True:
        broken.clear()
        out = s.admin("setup", rc=None, always=[START, CHANGES])
        runs += 1
        s.settle()
        if not broken:
            break
        if s.code != 1 or "连接断了" not in out or "再执行一次同一条命令" not in out or "工具自己" in out:
            print(joint.safe(out))
            raise AssertionError(f"after the line broke at {list(places)[-1]}: exit code {s.code}")
        if runs > 60:
            raise AssertionError("no end")
    s.hook = None
    if s.code != 0:
        print(joint.safe(out))
    jump, gpu, claude = s.state("jump"), s.state("gpu"), s.state("claude")
    verify("the last run finishes the installation without a warning", s.code == 0 and "没有要处理的地方" in out or "装好了。接着执行 add" in out)
    verify("it is the same as an installation without a break", {"claude", "relay", "site"} <= set(jump["done"]) and set(claude["done"]) == {"tools", "site"}
           and jump["claude"] == OUT and jump["direct"]["from"] == G and gpu["direct"]["jump"]["port"] == s.ports["direct"]
           and set(s.links) == {"users", "admin"} and s.events == ["created1", "created2"]
           and all(s.old_path(n, s.old_keys[x]) for n, x in ((1, "one"), (2, "two"))))
    verify("nothing is left: no script, no connection of the tool, no unfinished pack, no code in its files",
           not s.running() and not s.masters() and secrets_kept(s)
           and not [p for r in ("jump", "claude", "gpu", "vm") for p in (s.w / f"admin-{r}").glob(".tp-delivery-*")])
    print(f"   {runs} runs, {len(places)} breaks", flush=True)
    return places


def at_questions(s, *roles):
    """Every question of these machines; the same one again when the machine has got further since."""
    def when(q):
        return q["kind"] == "question" and q["role"] in roles and (q["role"], q["title"], json.dumps(s.state(q["role"])))
    return when


def scenario_breaks1():
    """The line breaks at every question on the jump and the Claude server, once each."""
    with site() as s:
        places = interrupted(s, at_questions(s, "jump", "claude"))
        asked = {t for _, t, _ in places}
        verify("every question of the jump's first installation was among them", len(asked) >= 12
               and all(any(t.startswith(x) for t in asked) for x in ("這台到 GPU", "Claude Code 伺服器的 IP", "貼上直連金鑰碼", "GPU 伺服器連到這台用的 IP",
                                                                      "執行？", "這台跳板的位址", "確認只屬於跳板", "跳板機：要做什麼", "貼上設定碼")))


def scenario_breaks2():
    """The line breaks at every question on the GPU server and in the VM, once each."""
    with site() as s:
        places = interrupted(s, at_questions(s, "gpu", "vm"))
        asked = {t for _, t, _ in places}
        verify("every question on the GPU server was among them", all(any(t.startswith(x) for t in asked) for x in (
            "執行？", "這台的出口 IP", f"{G} 是私有位址", "直連（", "貼上直連碼", "GPU 伺服器：要做什麼", "VM：要做什麼")))


CHANGING = re.compile(r"setup-relay\.sh setup|systemctl (reload|restart|enable|daemon-reload)|ssh-keygen -q|apt-get")


def scenario_breaks3():
    """The line breaks while a command is changing something: the step is finished on the server."""
    with site() as s:
        def when(q):
            cmd = " ".join(q.get("cmd", []))
            return q["kind"] == "run" and CHANGING.search(cmd) and (q["role"], cmd.replace(str(s.w), ""))
        places = interrupted(s, when)
        after = {CHANGING.search(c)[0]: " | ".join(done) for (_, c), done in places.items()}
        verify("the keys, the jump and the direct connection: the server did the rest of each step without the line",
               set(after) == {"ssh-keygen -q", "setup-relay.sh setup", "systemctl daemon-reload"}
               and "tp-direct:admin" in after["ssh-keygen -q"] and after["setup-relay.sh setup"].count("systemctl reload ssh.service") == 2
               and all(f"systemctl restart tp-direct@{x}.service" in after["systemctl daemon-reload"] for x in ("users", "admin")))


@contextlib.contextmanager
def below_a_shell(s):
    """The tool is started by a shell, as in a real terminal: what it leaves behind goes on when it has ended."""
    python, shell = console.PYTHON, s.w / "shell"
    shell.write_text(f'''#!/bin/sh
trap : INT
{python} "$@"
code=$?
sleep 1
echo the shell goes on
pgrep -f "^/usr/bin/ssh .*{s.mac}/ssh_config" && echo left behind
stty -a | grep -q -- "-echo " && echo no echo
exit $code
''')
    shell.chmod(0o755)
    console.PYTHON = str(shell)
    try:
        yield
    finally:
        console.PYTHON = python


def scenario_stops():
    """The administrator stops: Ctrl-C at a question and during a step, step by step, closing the window."""
    with site() as s:
        before = trees(s)
        out = s.admin("setup", rc=130, passwords={**sim.PASSWORDS, "claude": "\x03"})
        verify("Ctrl-C at a password", "已经停下" in out and "3/11" not in out)
        config, key, words, ask = s.mac / "ssh_config", s.mac / "key", "words of the key", r"Enter passphrase for key '.*': "
        written = config.read_text()
        behind = written.replace("Host gpu-admin\n", "Host gpu-admin\n  ProxyJump jump-admin\n")
        second, accepted = s.mac / "second", s.machines["jump"] / "admin_keys"
        first_key = accepted.read_text()
        accepted.write_text(first_key + lab.key(second) + "\n")
        config.write_text(behind.replace("Host jump-admin\n", f"Host jump-admin\n  IdentityFile {key}\n  IdentityFile {second}\n"))
        for k in (key, second):
            sp.run(["ssh-keygen", "-q", "-p", "-P", "", "-N", words, "-f", k], check=True, stdout=sp.DEVNULL)
        out = s.admin("setup", "--check-only", answers=[(ask, words)] * 5)
        verify("a key with a passphrase, and a server behind another one: ssh asks for it, once for each login",
               "预检通过，没有改任何东西" in out and words not in out and len(re.findall(ask, out)) == 5)
        with below_a_shell(s):
            out = s.admin("setup", "--check-only", rc=130, answers=[(ask, words), (ask, words), (ask, "\x03")])
        verify("Ctrl-C while the ssh for the server in between asks for it, and has a second key to ask for: nothing is left behind there",
               "已经停下" in out and "the shell goes on" in out and "left behind" not in out and "no echo" not in out)
        sp.run(["ssh-keygen", "-q", "-p", "-P", words, "-N", "", "-f", key], check=True, stdout=sp.DEVNULL)
        config.write_text(written)
        accepted.write_text(first_key)
        out = s.admin("setup", rc=130, answers=[(START[0], "\x03")])
        verify("Ctrl-C before the start: nothing was changed", "已经停下" in out and difference(before, trees(s)) == {} and not s.ran)
        def cut(q):
            if q["kind"] == "program" and "tp-jump.zip" in q["args"]:
                s.hook = None
                threading.Timer(2, s.cut, ["jump"]).start()
        (s.w / "jump.trick").write_text('{"when": "done", "wait": 3}')
        s.hook = cut
        out = s.admin("setup", rc=1, answers=[START])
        verify("the line breaks while a pack is on its way: said plainly", "跳板机的连接断了" in out and "工具自己出错了" not in out and "5/11" not in out)
        out = s.admin("setup", rc=3, answers=[START, (CHANGES[0], "\x03")])
        s.settle()
        verify("Ctrl-C at a question of a script: the script stops, nothing of this step is done",
               "已经停下，做过的都保存了" in out and list(difference(before, trees(s))) == [f"{r} home" for r in ("jump", "claude", "gpu", "vm")])
        out = s.admin("setup", rc=3, answers=[START, (CHANGES[0], "n")])
        verify("no to the change list: the installation stops there", "没有换成这一版" in out and "6/11" not in out)

        def press(times, what):
            left = [times]

            def hook(q):
                if left[0] and q["kind"] == "run" and what in " ".join(q["cmd"]):
                    for _ in range(left[0]):
                        os.write(s.fd, b"\x03")
                        time.sleep(.3)
                    left[0] = 0
            s.hook = hook
        config.write_text(behind)
        press(1, "ssh-keygen -q")
        out = s.admin("setup", rc=3, answers=[START, CHANGES])
        config.write_text(written)
        verify("Ctrl-C while something is being changed, on a server behind another one: this step is finished first",
               "等这一步做完就停下" in out and "已经停下" in out
               and all((s.machines["gpu"] / f"etc/tp-direct/{x}.key").exists() for x in ("users", "admin")) and "7/11" not in out)
        press(2, "setup-relay.sh setup")
        out = s.admin("setup", rc=3, answers=[START])
        s.settle()
        verify("Ctrl-C twice: does not wait; the server still finishes the step", "已经断开" in out
               and {"claude", "relay"} <= set(s.state("jump")["done"]))
        verify("   whether the Mac can still log in cannot be known yet: one connection to the jump is kept", "没有办法确认" in out
               and "ssh -F none -S " in out and len(s.masters()) == 1)
        s.hook = None

        def hang_up(q):
            if q["kind"] == "question" and "貼上直連碼" in q["title"]:
                s.hook = None
                os.kill(s.pid, signal.SIGHUP)
        s.hook = hang_up
        s.admin("setup", rc=1, answers=[START])
        s.settle()
        verify("closing the window: the connections are closed and the script stops by itself", not s.masters() and not list(s.conf.glob("c????????")))
        out = s.admin("setup", answers=[START])
        verify("after all of this the installation is finished in one go", "装好了" in out and set(s.links) == {"users", "admin"})

        out = s.admin("add", "--step", always=[(r"按 Enter 送出，输入 s 停下：", "")], answers=[("  > ", usercode(s, "three")), START])
        shown = re.findall(r"    · (\S+)", out)
        verify("--step: every automatic answer is shown with the script's own words before it is sent", len(shown) == out.count("按 Enter 送出") == 8
               and "│ 建立" in out)
        use(s, "three", out)
        out = s.admin("remove", "three", "--step", rc=3, answers=[(r"移除 three？\[y/N\]：", "y"), ("按 Enter 送出", ""), ("按 Enter 送出", "s")])
        s.settle()
        verify("--step: s stops, and nothing was sent", "已经停下" in out and s.works("three"))
        press(1, "docker ps")
        out = s.admin("remove", "three", rc=3)
        s.hook = None
        verify("Ctrl-C while the VM is at work, which is reached through the GPU server: that does not cut the connection to it",
               "等这一步做完就停下" in out and "已经停下" in out and "连接断了" not in out and s.works("three"))
        out = s.admin("check", "-v")
        verify("-v shows the scripts' own words", out.count("│ ") > 60 and "設定步驟都完成了" in out)
        verify("no password and no code in the tool's files", secrets_kept(s))


def scenario_sleep():
    """The Mac went to sleep at a question: the script still waits on the server when the administrator comes back."""
    with site() as s:
        def sleep(q):
            if q["kind"] == "question" and q["chain"][:2] == ["yes", "gpu_kit"]:
                s.hook = None
                s.freeze("gpu")
                os.kill(s.pid, signal.SIGKILL)
        s.hook = sleep
        s.admin("setup", rc=-9, answers=[START])
        verify("the script of the last run is still there, and so are the old connections", len(s.running()) >= 1 and s.masters())
        times = []

        def note(answer):
            times.append(time.time())
            return answer
        out = s.admin("setup", answers=[(START[0], lambda: note("y")), (put(r"在這裡停止它（PID \d+）？ \[y/N\]："), lambda: note("y")), CHANGES])
        verify("the administrator is asked soon whether to stop it, not after a quarter of an hour, and sees what it is",
               5 < times[1] - times[0] < 300 and "停在提问" in out
               and "# tp-gpu setup" in out and "在等人輸入" in out)
        verify("the installation is finished, the old connections are closed", "装好了" in out and not s.masters())


def scenario_lockout():
    """The Mac cannot log in to the jump any more after its SSH settings were changed."""
    def by_hand(out):
        """The command in the message really gets in, over the connection that was kept."""
        m = re.search(r"ssh -F none -S (\S+) jump", out)
        r = lab.run(["/usr/bin/ssh", "-F", "none", "-S", m[1], "jump", "echo still-in $SIM_ROLE"], check=False)
        return r.stdout == "still-in jump\n" and len(s.masters()) == 1
    with site() as s:
        keys = s.machines["jump"] / "admin_keys"
        good = keys.read_text()

        def lock(q):
            if q["role"] == "jump" and q["kind"] == "question" and q["title"].startswith("跳板機：要做什麼"):
                keys.write_text("")
        s.hook = lock
        out = s.admin("setup", rc=1, answers=[START, CHANGES])
        s.hook = None
        verify("the installation stops and says how to get in; the old connection was kept and works",
               "用新的连接登录不了跳板机" in out and "8/11" not in out and by_hand(out))
        out = s.admin("setup", rc=1)
        verify("it is still kept while the login does not work, and named again", "登录不了 跳板机" in out and "金钥或账号不对" in out and by_hand(out))
        keys.write_text(good)
        out = s.admin("setup", answers=[START])
        verify("afterwards the installation is finished and the old connection is closed", "装好了" in out and not s.masters()
               and not list(s.conf.glob("c????????")))
    with site() as s:
        d = s.machines["jump"]

        def down():
            lab.stop(s.stations["admin-jump"])
        s.failing["systemctl reload"] = down
        out = s.admin("setup", rc=1, answers=[START, CHANGES])
        verify("sshd on the jump does not come back after the change: the same, although the step itself failed",
               "sshd 沒有重新載入" in out and "上的脚本没有做完" in out and "连不到" in out and by_hand(out))
        s.failing.clear()
        s.stations["admin-jump"] = lab.launch("admin-jump", ["/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd_admin"])
        keys, first = d / "admin_keys", []

        def stop(q):
            if q["role"] == "jump" and q["kind"] == "run" and "systemctl reload" in " ".join(q["cmd"]) and not first:
                first.append(keys.read_text())
                keys.write_text("")
                os.write(s.fd, b"\x03")
                time.sleep(.3)
        s.hook = stop
        out = s.admin("setup", rc=3, answers=[START])
        s.hook = None
        verify("Ctrl-C during the change: the same", first and "等这一步做完就停下" in out and "用新的连接登录不了跳板机" in out and by_hand(out))
        keys.write_text(first[0])
        out = s.admin("setup", answers=[START])
        verify("and then it is finished", "装好了" in out and not s.masters())
    with site() as s:
        keys = s.machines["jump"] / "admin_keys"
        good = keys.read_text()

        def close(q):
            """The window is closed in the middle of the change; the shell and the system both tell the tool."""
            if q["role"] == "jump" and q["kind"] == "run" and "systemctl reload" in " ".join(q["cmd"]):
                s.hook = None
                keys.write_text("")
                for _ in range(2):
                    time.sleep(.3)
                    os.kill(s.pid, signal.SIGHUP)
        s.hook = close
        s.admin("setup", rc=1, answers=[START, CHANGES])
        s.settle()
        log = max((s.conf / "log").glob("*.log")).read_text()
        verify("the window is closed during the change: the connection is kept, and how to use it is in the log", by_hand(log))
        out = s.admin("setup", rc=1)
        verify("   the next run says so on the screen", "那时留着的连接还能用" in out and by_hand(out))
        keys.write_text(good)
        out = s.admin("setup", rc=3, answers=[(START[0], "n")])
        verify("   it is closed as soon as a new login has worked", "没有开始" in out and not s.masters() and not list(s.conf.glob("c????????")))
        s.admin("setup", answers=[START])

        rule = s.machines["jump"] / "etc/ssh/sshd_config.d/00-tp-claude-source.conf"           # the script puts it back
        rule.unlink()
        s.hook = close
        s.admin("check", rc=1)
        s.settle()
        for pid in s.masters():
            os.kill(pid, signal.SIGKILL)
        out = s.admin("setup", rc=1)
        verify("the kept connection is dead as well: said, with what is left to do", "登录不了 跳板机" in out and "那时留着的连接也断了" in out
               and "云端控制台" in out and "ssh -F none" not in out)
        keys.write_text(good)
        verify("   it is forgotten as soon as a new login has worked", s.admin("check").count("没有警告") == 4 and not list(s.conf.glob("c????????")))

        def lose(q):
            """The line to the jump breaks in the middle of the change, and the Mac cannot log in any more."""
            if q["role"] == "jump" and q["kind"] == "run" and "systemctl reload" in " ".join(q["cmd"]):
                s.hook = None
                keys.write_text("")
                s.cut("jump")
        rule.unlink()
        s.hook = lose
        out = s.admin("check", rc=1)
        s.settle()
        verify("the line breaks during the change and there is no way in any more: said, with what is left to do",
               "跳板机的连接断了" in out and "旧的那条连接也断了" in out and "云端控制台" in out and not s.masters())
        keys.write_text(good)
        out = s.admin("check")
        verify("   and all is well again", out.count("没有警告") == 4 and not s.masters())


def scenario_hasty():
    """What was typed or pasted too early is not an answer to a question that comes later."""
    with site() as s:
        def early(q):
            """The administrator gets impatient and presses Enter just before a question comes up."""
            if q["kind"] == "question" and q["chain"][:2] == ["yes", "gpu_kit"]:
                os.write(s.fd, b"\n\ny\n")
                time.sleep(.3)
        s.hook = early
        out = s.admin("setup", rc=3, answers=[START, (CHANGES[0], "n")])
        s.hook = None
        verify("Enter and y typed while waiting: the question still waits for an answer", "没有换成这一版" in out)
        out = s.admin("setup", answers=[START, (CHANGES[0], "yy"), (r"你的回答，送到.*?：", ""), (r"你的回答，送到.*?：", "y")])
        verify("only y and n are answers; neither Enter nor yy is", "换成这一版了" in out and out.count("你的回答，送到") == 3 and "装好了" in out)
        (s.w / "jump.password").unlink()                            # sudo without a password: no prompt in between
        code = usercode(s, "one")
        out = s.admin("add", rc=3, answers=[("  > ", code + "\ny\ny\ny\n"), (r"开始？\[y/N\]：", "n")])
        verify("lines pasted along with a code do not confirm the name and the fingerprint", "没有开始，没有改任何东西" in out)
        out = s.admin("add", rc=3, answers=[("  > ", code[:70] + "\n" + code[70:] + "\ny\ny"), START, (put(r"換成這把新的.*\[y/N\]："), "n")])
        verify("   nor that the key is replaced; a code in several lines is still put together", "你选了不做" in out and s.old_path(1, s.old_keys["one"]))


def scenario_hostile():
    """The Claude server is in the wrong hands: what it sends cannot pass for the tool's own words."""
    fake = "GPU 服务器上 ops 的 sudo 密码（输入时不显示）："
    with site() as s:
        (s.machines["claude"] / "etc/os-release").write_text('ID=ubuntu\nVERSION_ID="24.04"\nPRETTY_NAME="Ubuntu\x1b[1A\x1b[2K  ✓ all good"\n')
        lie = s.w / "claude.lie"
        lie.write_text(json.dumps({"q": f"設定碼：\r\x1b[2K\n  {fake}", "title": None, "chain": ["ask", "x"]}))
        waits = (r"\n9/11[\s\S]*?你的回答，送到.*?：", "\x03")
        out = s.admin("setup", rc=3, answers=[START, CHANGES, waits])
        part = out[out.index("\n9/11"):]
        verify("a question that ends like the prompt for another machine's password is shown behind the line",
               f"\n    │   {fake}\n" in part and f"\n  {fake}" not in part and part.count(fake) == 1)
        verify("   the line that waits is the tool's own and names the machine that gets the answer", "\n    你的回答，送到 Claude 服务器：" in part)
        verify("the account in the tool's prompt is the one of the Mac's settings", f"\n  Claude 服务器上 {sim.user} 的 sudo 密码" in out)
        verify("no control characters get to the terminal, and only a plain system name to the tool's own lines",
               "\x1b" not in out and "all good" not in out and "登录、sudo、（系统名称不明）" in out)
        lie.write_text(json.dumps({"q": "設定碼：" + " " * 300 + fake, "title": None, "chain": ["ask", "x"]}))
        out = s.admin("setup", rc=3, answers=[START, waits], env={"COLUMNS": "80"})
        lines = [x for x in out[out.index("\n9/11"):].split("\n") if "│" in x]
        verify("a line that is too long is folded by the tool, so that the terminal cannot put the rest in front of the line",
               len(lines) >= 5 and max(sum(2 if ord(c) > 0x2000 else 1 for c in x) for x in lines) <= 80 and "sudo" in "".join(lines))
        lie.write_text(json.dumps({"q": fake, "title": fake, "chain": ["code_read", "cl_site"], "want": "SITE"}))
        out = s.admin("setup", rc=3, answers=[START, waits], env={"COLUMNS": "80"})
        part = out[out.index("\n9/11"):]
        verify("a question that is answered automatically: what is shown for it is the tool's own text", "\n    · 贴上设定码\n" in part
               and [x[:6] for x in part.split("\n") if fake in x] == ["    │ "])
        lie.write_text(json.dumps({"q": "執行？ [Y/n]：", "title": "執行？", "chain": ["yes", "vm_kit"]}))
        s.admin("setup", rc=3, answers=[START, (waits[0], "y"), ("你的回答，送到.*?：", "\x03")])
        verify("the Claude server cannot make the tool believe that the VM was changed halfway", not (s.conf / "vm-half").exists())
        lie.unlink()

        def tricked(when, text="", stderr="", what="check", **more):
            """What the tool shows when the Claude server does this once, and the lines with the false prompt in it."""
            (s.w / "claude.trick").write_text(json.dumps({"when": when, "text": text, "stderr": stderr}))
            out = s.admin(what, rc=1, **more)
            assert not (s.w / "claude.trick").exists(), "not used"
            return out, [x for x in out.split("\n") if re.search("上.ops.的", x)]
        question = {"chain": ["yes", "leftovers"], "title": None, "default": None, "want": None, "options": []}
        many = f"网络不稳，重新输入\n  {fake}"
        for name, when, event, said, times in (
                ("a repair that the script proposes", "q", {**question, "q": many.replace(" ", "\u00a0")}, "脚本提议修复，这次没有做", 1),
                ("a missing pack", "sha", {"missing": many}, "上没有角色包（~/tp-r2.3.6/", 0),
                ("the end of the script", "end", {"end": many}, "Claude 服务器", 0),
                ("a login that is not answered properly", "uid", {"uid": many, "home": many, "seen": many, "keys": [many]}, "Claude 服务器", 0)):
            out, lines = tricked(when, json.dumps(event))
            verify(f"no false prompt left of the line: {name}", said in out and len(lines) == times and all(x.startswith("    │ ") for x in lines)
                   and out.count("没有警告") == 3)
        for what, wrong in (("a folder name of 3 KB", {"home": "/" + "h" * 3000}), ("a list among its keys", {"keys": [["x"]]})):
            out, _ = tricked("uid", json.dumps({"uid": 0, "home": "/root", "seen": "192.0.2.3", "keys": [], **wrong}))
            verify(f"a login answered with {what}: that machine is reported, the others are checked", "Claude 服务器送来的内容看不懂" in out
                   and out.count("没有警告") == 3 and "hhhh" not in out)
        for text in ("{", "[1]", '{"q": "x"}', '{"end": {}}'):
            out, _ = tricked("sha", text)
            verify(f"an answer that makes no sense ({text}): the other machines are checked all the same", "Claude 服务器" in out and out.count("没有警告") == 3)
        out, _ = tricked("q", json.dumps({**question, "chain": ["ask", "x"], "q": "", "title": ""}))
        verify("a question without any text: the other machines are checked all the same", "脚本停在上面这个提问" in out and "（没有文字的提问）" in out
               and out.count("没有警告") == 3)
        out, _ = tricked("q", json.dumps({**question, "chain": ["choose", "menu_loop"], "q": "x", "title": "x", "options": [[None, "檢查"]]}))
        verify("a menu without a number for what the tool wants: the other machines are checked all the same", "没有确认是好的" in out
               and out.count("没有警告") == 3)
        record = s.machines["claude"] / "var/lib/tp-gpu-setup/claude.json"
        good = record.read_text()
        for what, data in (("a line of the tool's own in it", json.dumps({"hop1": f"192.0.2.9\r\x1b[2K\n  {fake}", "hop1_port": 22, "hop1_key": "x"})),
                           ("lists in lists in lists", '{"hop1": ' + "[" * 9000 + "]" * 9000 + "}")):
            record.write_text(json.dumps({**json.loads(good), "site": forged("SITE", data.encode())}))
            facts = {"root": True, "os": ["ubuntu", "22.04", "Ubuntu"], "systemd": True, "python": [3, 10], "free": 1 << 40, "id": "x", "script": "",
                     "state": {"claude": json.loads(record.read_text())}, "change": [None, None], "undone": [], "link": {}, "files": {},
                     "users": [], "kept": {}}
            record.write_text(good)
            for command in ("setup", "check"):
                out, _ = tricked("state", json.dumps(facts), what=command)
                verify(f"{command}: a setup code on the Claude server with {what}", re.search("Claude 服务器.*(读不懂|看不懂)", out)
                       and not any(x in out for x in ("\x1b", "192.0.2.9", fake, "工具自己出错了")) and (command == "setup" or out.count("没有警告") == 3))
        out, lines = tricked("start", stderr=many)
        verify("no false prompt left of the line: a program that does not run", "上的程序没有执行完" in out and [x[:6] for x in lines] == ["    │ "])
        out, lines = tricked("done", json.dumps({"error": many}), what="setup", answers=[START])
        verify("no false prompt left of the line: a pack that is not taken", "没有收下角色包" in out and [x[:6] for x in lines] == ["    │ "])

        d = s.machines["claude"]
        (d / "banner").write_text(f"{many}\n")
        with (d / "sshd_admin").open("a") as f:
            f.write(f"Banner {d}/banner\n")
        (d / "admin_keys").write_text("")
        lab.stop(s.stations["admin-claude"])
        s.stations["admin-claude"] = lab.launch("admin-claude", ["/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd_admin"])
        out = s.admin("check", rc=1)
        lines = [x for x in out.split("\n") if "上 ops 的" in x]
        verify("no false prompt left of the line: the greeting of a login that fails", "金钥或账号不对" in out and all(x.startswith("    │ ") for x in lines))

        data = json.dumps({"name": "bob\n  指纹  SHA256:known-to-the-administrator", "key": lab.key(s.w / "bob")}).encode()
        out = s.admin("add", rc=1, answers=[("  > ", forged("USER", data))])
        verify("a name in a code cannot add lines to what the administrator compares", "名称不能用" in out and "指纹" not in out)


def scenario_doubts():
    """What the tool did not see confirmed is not reported as all right."""
    with site() as s:
        gpu, jump, vm = (s.machines[x] for x in ("gpu", "jump", "vm"))

        # packs that were unpacked by hand before
        packs = {}
        with zipfile.ZipFile(next(Path(TOOL).glob("tp-gpu-kit-*.zip"))) as z:
            for role in ("jump", "gpu", "claude"):
                with zipfile.ZipFile(io.BytesIO(z.read(f"tp-gpu-kit/packages/tp-{role}.zip"))) as pack:
                    packs[role] = home = s.w / f"admin-{role}/tp-r2.3.6"
                    pack.extractall(home)
                for p in [home, *home.rglob("*")]:
                    p.chmod(0o775 if p.is_dir() else 0o664)
        readme = packs["claude"] / "tp-gpu-kit/claude-side/tp"
        good = readme.read_text()
        readme.write_text(good + "x")
        out = s.admin("setup", rc=1, answers=[START])
        verify("a pack that is different: the message names the file, nothing is overwritten", "和这一版的角色包不同：tp-gpu-kit/claude-side/tp（内容不同）" in out
               and readme.read_text() == good + "x")
        readme.write_text(good)

        # the GPU server listens on another address than the one in its settings
        unit = gpu / "etc/systemd/system/tp-vm-proxy@.socket"
        text = unit.read_text()
        unit.write_text(text.replace(f"ListenStream={G}:", "ListenStream=192.0.2.44:"))
        out = s.admin("setup", rc=1, answers=[START], always=[CHANGES])
        verify("identical packs are taken as they are, and only their owner can write to them", out.count("已经有了，内容相同") == 3
               and not [p for home in packs.values() for p in (home / "tp-gpu-kit").rglob("*") if p.stat().st_mode & 0o022])
        verify("a GPU server whose files cannot be compared is not up to date", "轉送埠在 192.0.2.44 等連線" in out and "已经是这一版" not in out and "6/11" not in out)
        unit.write_text(text)

        # new files in the VM, and then the images cannot be built
        (vm / "srv/tp-gpu/build/Dockerfile").write_text("FROM old\n")
        s.failing["docker compose build"] = lambda: None
        vm_changes = (put(r"container/ 裡的檔案[\s\S]*?執行？ \[Y/n\]："), "y")
        out = s.admin("setup", rc=1, answers=[START, CHANGES, vm_changes])
        s.failing.clear()
        verify("the images in the VM cannot be built: the installation stops", "VM 上的脚本没有做完" in out and "6/11" not in out)
        out = s.admin("setup", rc=3, answers=[START, (r"都做好了？\[y/N\]：", "n")])
        verify("   the next time it does not say that the VM is up to date", "上次 VM 换到一半停下了" in out and "docker compose build" in out
               and "VM 还没有换完" in out and "✓ VM " not in out.split("5/11")[1])
        out = s.admin("check", rc=1)
        verify("   check says so too, and names what is not finished yet", re.search(r"！ *VM +要处理的\n +上次换成这一版时换到一半停下了", out)
               and re.search(r"！ *跳板机 +要处理的\n    │ .*走哪條路線.*[\s\S]*?\n +还没有装完，脚本停在上面这个提问", out))

        # an exit address nobody has seen yet, and a WireGuard peer that is gone afterwards
        s.set(gpu_from=f"{G},10.0.0.5")
        peers = gpu / "kept-wg"
        good = peers.read_text()

        def lose(q):
            if q["kind"] == "question" and "貼上直連碼" in q["title"]:
                peers.write_text("")
        s.hook = lose
        normal = (r"不再比对。\[y/N\]：", "n")
        out = s.admin("setup", rc=1, answers=[START, (r"都做好了？\[y/N\]：", "y"), (put(r"是私有位址.*\[y/N\]："), "y"), normal])
        s.hook = None
        verify("an exit address that is private and was not seen in the precheck is the administrator's decision",
               "请网络管理员确认" in out and s.state("jump")["direct"]["from"] == f"{G},10.0.0.5")
        verify("a WireGuard peer that is gone after the installation is reported", "GPU 服务器的 WireGuard 和安装前不同，少了：\n    │ wg0" in out)
        out = s.admin("check", rc=1, answers=[normal])
        verify("   check says so too, as long as it is not cleared up", "WireGuard 和安装前不同" in out and out.count("没有警告") == 4)
        peers.write_text(good)
        out = s.admin("check")
        verify("   until it is as before", "都和安装前相同" in out and "WireGuard 1 项" in out and "和安装前" not in s.admin("check"))

        # a check that could not look
        for what, place, said, lacking, name in (
                ("the relay account's settings on the jump", jump / "relay.conf", "setup-relay：沒有", "转送账号的设定", "跳板机"),
                ("the firewall script on the GPU server", gpu / "srv/tp-vm/vm-firewall.sh", "can't open file", "防火墙", "GPU 服务器"),
                ("the check of the containers", vm / "srv/tp-gpu/build/check-containers.py", "python3: can't open file", "", "VM")):
            good = place.read_bytes()
            place.unlink()
            out = s.admin("check", rc=1)
            verify(f"check without {what}: reported, and only there", re.search(rf"！ *{name} +要处理的", out) and said in out
                   and (not lacking or f"没有确认是好的：{lacking}" in out) and out.count("没有警告") == 3)
            place.write_bytes(good)
        verify("and all is well again", s.admin("check").count("没有警告") == 4)

        program = gpu / "srv/tp-vm/tp-vm-check.py"
        good = program.read_text()
        program.write_text(good + "\n")
        out = s.admin("check", rc=1)
        verify("an installed file that is not the one in the pack: reported, with the way to put it back",
               re.search(r"！ *GPU 服务器 +要处理的\n    │ .*要換成這一版的話選 \d", out) and "装着的文件和这一版不同" in out
               and "gpu-side.py gpu，照上面说的选" in out and out.count("没有警告") == 3)
        program.write_text(good)
        (s.conf / "vm-half").touch()
        out = s.admin("setup", rc=3, answers=[(START[0], "n")])
        verify("a VM that was changed halfway is in the plan, also when all the rest is installed",
               re.search(r"\n  VM +上次换成这一版时换到一半，接着做完\n", out) and out.count("已经装好，只核对") == 3)
        (s.conf / "vm-half").unlink()

        # the script on the jump repairs one thing by itself
        rule = jump / "etc/ssh/sshd_config.d/00-tp-claude-source.conf"
        good = rule.read_text()
        rule.unlink()
        s.programs.clear()
        out = s.admin("check", rc=1)
        logins = [q for q in s.programs if q == ("jump", True)]
        verify("the limit for the Claude server was missing: the script puts it back, and check says so", rule.read_text() == good
               and "這一版新增：從 Claude Code 伺服器" in out and "先查明是谁改的" in out)
        verify("   and a new login to the jump was tried afterwards", len(logins) == 2)
        record = jump / "var/lib/tp-gpu-setup/jump.json"
        state = json.loads(record.read_text())
        state.pop("claude_source")
        record.write_text(json.dumps(state))
        out = s.admin("check", rc=1)
        verify("the limit is there, only its loading was not on record: nobody is suspected", "確認 sshd 已載入" in out and "这次补做了" in out
               and "先查明是谁改的" not in out and s.admin("check").count("没有警告") == 4)


def scenario_trouble():
    """check, and what happens when something is broken."""
    with site() as s:
        installed(s)
        config = s.mac / "ssh_config"
        text = config.read_text()
        config.write_text(re.sub(r"(Host claude-admin\n(?:  .*\n)*?  Port )\d+", rf"\g<1>{lab.free(C)}", text))
        out = s.admin("check", rc=1)
        verify("one machine that cannot be reached: the others are still checked", "登录不了 Claude 服务器：连不到" in out and out.count("没有警告") == 3)
        config.write_text(text)
        kit = s.w / "admin-claude/tp-r2.3.6/tp-gpu-kit/claude-side.py"
        good = kit.read_bytes()
        kit.write_bytes(good + b"\n# changed\n")
        out = s.admin("check", rc=1)
        verify("a script that is not the known one gets no automatic answer", "角色包不是这个工具认得的那一版" in out and out.count("没有警告") == 3)
        out = s.admin("setup", rc=1)
        verify("   and setup does not write over it", "已经有不同的设定包" in out and "开始？" not in out and kit.read_bytes() != good)
        kit.write_bytes(good)

        out = s.admin("add", answers=[("  > ", usercode(s, "three")), START])
        use(s, "three", out)
        own = s.conf / "ssh_config"
        good = own.read_text()
        own.write_text(re.sub(r"(Host tp-gpu-vm\n    HostName \S+\n    Port )\d+", rf"\g<1>{lab.free(V)}", good))
        out = s.admin("check", rc=1)
        verify("the Mac's own settings for the direct way are broken: the old way in is used, and that is reported", own.read_text() != good
               and "经直连登录不了 VM：连不到" in out and "改用原来的登录方式" in out and out.count("没有警告") == 4
               and re.search(r"！ *这台 Mac +经直连登录不了", out))
        out = s.admin("setup", answers=[START])
        verify("   setup writes them again and tries them", "10/11" in out and own.read_text() == good and s.admin("check").count("没有警告") == 4)

        s.rekey(role="gpu")
        known, real = s.conf / "known_hosts", s.hostkey("gpu")
        out = s.admin("check", rc=1)
        by_hand = f"ssh -F {s.conf}/ssh_config tp-gpu-host"
        verify("another host key than the one on record: no login at all, and the login that was used is named",
               re.search(rf"✗ GPU 服务器的主机金钥和这台 Mac 记录的不同，没有登录.*README 第 9 节.*：{re.escape(by_hand)}\n", out)
               and "改用原来的登录方式" not in out and "VM 要经过 GPU 服务器登录，这次没有检查" in out and out.count("没有警告") == 1)
        sp.run(["ssh-keygen", "-R", "tp-gpu-host", "-f", str(known)], check=True, capture_output=True)      # as in the guide
        (s.w / "ssh.py").write_text("import os, sys\nos.execvp('ssh', ['ssh', *sys.argv[2:]])\n")
        t = sim.Terminal(s.w / "ssh.py", ["-", "-oStrictHostKeyChecking=ask", "tp-gpu-host", "true"], s.mac, own, {}, [(r"\(yes/no.*\)\? ", "yes")])
        out = s.admin("check", rc=1)
        verify("   the guide's way to put the new one on record works; now only the jump has the old one", t.code == 0 and fingerprint(real) in t.text
               and real in known.read_text() and out.count("没有警告") == 3 and re.search("！ *跳板机 +要处理的\n *│ ！管理用的連線：從 .*收到的主機金鑰不是", out))
        out = s.admin("setup", answers=[START, (put(r"執行？ \[Y/n\]："), "y")])
        verify("   setup names it in the plan, and hands it over", "改收 GPU 服务器新的主机金钥" in out and s.state("jump")["direct"]["hostkey"] == real
               and s.works("three") and s.admin("check").count("没有警告") == 4)

        s.no_boot = {"admin"}
        out = s.admin("check", rc=1)
        verify("a direct connection that would not start again with the GPU server is reported", re.search(
            r"！ *GPU 服务器 +要处理的\n +直连的两个服务没有都设成开机时启动.*sudo systemctl enable tp-direct@users tp-direct@admin\n", out)
            and out.count("没有警告") == 3)
        s.no_boot = set()
        os.kill(s.stations["direct"].pid, signal.SIGSTOP)
        out = s.admin("check", rc=1)
        os.kill(s.stations["direct"].pid, signal.SIGCONT)
        verify("the jump does not answer the GPU server any more, but the connections that are open go on: check says that they would not come back",
               re.search(rf"！ *GPU 服务器 +要处理的\n +GPU 服务器连不到跳板机的 {re.escape(J)}:.*可能就连不回来\n", out) and out.count("没有警告") == 3
               and s.works("three") and s.admin("check").count("没有警告") == 4)

        conf = Path(s.direct_conf)
        good = conf.read_text()
        for text in ("AllowUsers nobody\n" + good, good):
            conf.write_text(text)
            os.kill(s.stations["direct"].pid, signal.SIGHUP)
            time.sleep(1)
            out = s.admin("check", rc=int(text != good))
            refused = re.search(r"！ *GPU 服务器 +要处理的\n +GPU 服务器用直连的金钥（用户用的、管理用的）登录不了跳板机。现在的直连断了的话，可能就连不回来。看.*\n"
                                r" *│ .*Too many authentication failures", out)
            verify("the jump answers, but would not let the GPU server log in again: check finds out, as it really logs in once more" if text != good else
                   "   and it does when that is over", refused if text != good else out.count("没有警告") == 4)

        s.down("users")
        out = s.admin("check", rc=1)
        verify("a direct connection that is down is reported on both sides", re.search(r"！ *跳板机 +要处理的", out) and re.search(r"！ *GPU 服务器 +要处理的", out)
               and re.search(r"✓ *VM +没有警告", out))
        s.down("admin")
        out = s.admin("check", rc=1)
        verify("without the direct connection for administrators, and with the old host key on record for the old way in: both are named",
               re.search(r"✗ 登录不了 GPU 服务器：(.|\n)*改用原来的登录方式也不行：GPU 服务器的主机金钥和这台 Mac 记录的不同", out))
        s.trust("gpu", "127.0.0.1")
        out = s.admin("check", rc=1)
        verify("without the direct connection for administrators the old way in is used", "改用原来的登录方式" in out
               and re.search(r"！ *这台 Mac +经直连登录不了", out))
        (s.machines["gpu"] / "etc/tp-direct/users.conf").unlink()
        out = s.admin("setup", answers=[START], always=[(put(r"現在補回來？ \[Y/n\]："), "n"), (put(r"放棄原來的設定.*\[y/N\]："), "y")])
        verify("the settings are gone as well, and the administrator starts anew instead of repairing them: setup finishes",
               "放棄原來的設定" in out and "你选了不改接" not in out and "装好了" in out and s.works("three") and s.admin("check").count("没有警告") == 4)


def another_mac(s):
    """The administrator goes on with a new Mac, which only gets to the GPU server through the jump (section 6 of the guide)."""
    old, new = s.mac, s.w / "mac2"
    new.mkdir()
    lab.key(new / "key")
    for d in s.machines.values():
        with (d / "admin_keys").open("a") as f:
            f.write((new / "key.pub").read_text())
    gpu = f"Host gpu-admin\n  HostName 127.0.0.1\n  Port 26022\n  ProxyJump jump-admin\n  HostKeyAlias gpu-server\n  User {sim.user}\n"
    config = (old / "ssh_config").read_text().replace(str(old), str(new)).replace(f"  BindAddress {M}\n", "")
    config = config.replace("Host jump-admin\n", f"Host jump-admin\n  BindAddress {M}\n")
    (new / "ssh_config").write_text(gpu + config)
    (new / "known_hosts").write_text((old / "known_hosts").read_text() + f"gpu-server {s.hostkey('gpu')}\n")
    s.mac = new


def scenario_later():
    """After the installation: another exit address for the GPU server, and another Mac."""
    with site() as s:
        installed(s)
        use(s, "three", s.admin("add", answers=[("  > ", usercode(s, "three")), START]))
        links = {k: p.pid for k, p in s.links.items()}
        s.manage("jump", ["13", "3", f"{G},{G2}", "y", "", ""])
        out = s.admin("setup", rc=1)
        verify("the exit address was changed on the jump: setup says that the settings are the old ones",
               f"│ GPU 服务器的出口 IP：装好的是 {G},{G2}，设置里是 {G}\n" in out and "地址改了" in out)
        typed = [(f"\\[{re.escape(s.settings[k])}\\]：", "") for k in ("jump", "claude", "gpu")]
        typed += [("GPU 服务器的出口 IP.*：", f"{G}, {G2}")] + [(r"\]：", "")] * 5
        out = s.admin("setup", "--edit", answers=typed)
        verify("setup --edit takes the new one, and only checks", out.count("已经装好，只核对") == 4 and "没有要处理的地方" in out)
        file = s.conf / "settings.json"
        have = json.loads(file.read_text())
        file.write_text(json.dumps({**have, "gpu_from": f"{G2},{G}"}))
        verify("   in another order they are still the same addresses", s.admin("setup").count("已经装好，只核对") == 4)
        file.write_text(json.dumps({**have, "installed": "tp-r2.3.5"}))
        out = s.admin("setup", rc=3, answers=[(r"开始？\[y/N\]：", "n")])
        verify("   after an update that stopped halfway, the plan still names the GPU server and the VM",
               out.count("装着的和这一版不同时换成这一版") == 2 and out.count("已经装好，只核对") == 2)
        file.write_text(json.dumps(have))

        another_mac(s)
        s.set(gpu_from=f"{G},{G2}")
        out = s.admin("setup", answers=[START])
        verify("another Mac, which only gets to the GPU server through the jump", "这台 Mac 以后经跳板机和直连登录它" in out
               and "新增直连的两个服务" not in out and out.count("已经装好，只核对") == 2 and "装好了" in out)
        verify("   nobody was interrupted: both direct connections are the same ones", {k: p.pid for k, p in s.links.items()} == links and s.works("three"))
        r = lab.run(["/usr/bin/ssh", "-F", s.conf / "ssh_config", "-oBatchMode=yes", "tp-gpu-vm", "echo in $SIM_ROLE"], check=False)
        verify("   and its own SSH settings work", r.stdout == "in vm\n")

        # New keys were made for the direct connection. The jump cuts the connections when it takes them, and with them the way of
        # this Mac to the GPU server. That server changes over by itself; until it is done it takes no new code
        gpu, before = s.machines["gpu"] / "etc/tp-direct", s.state("jump")["direct"]
        s.manage("gpu", ["7", "1", "", "y", "y", "", ""])           # the address is a private one, and yes, new keys
        verify("new keys wait for the jump to take them", (gpu / "change.json").exists() and {k: p.pid for k, p in s.links.items()} == links)
        out = s.admin("check", rc=1)
        plan = s.admin("setup", rc=3, answers=[(r"开始？\[y/N\]：", "n")])
        verify("   check says so, and the plan of setup has them", re.search(r"！ *GPU 服务器 +要处理的\n +产生了新的直连金钥，跳板机还没有改收", out)
               and out.count("没有警告") == 3 and re.search("跳板机 +改收 GPU 服务器新的直连金钥", plan) and plan.count("已经装好，只核对") == 3)
        conf = Path(s.direct_conf)
        good = conf.read_text()

        def lets_in(yes, load=True):
            """The jump's sshd lets the direct connection log in, or refuses it. Connections that are open stay."""
            conf.write_text(("" if yes else "AllowUsers nobody\n") + good)
            if load:
                os.kill(s.stations["direct"].pid, signal.SIGHUP)
                time.sleep(1)
        lets_in(False)
        out = s.admin("setup", rc=1, answers=[START])
        verify("   the jump does not get them while the GPU server could not log in again: setup stops before it cuts the connection",
               re.search(rf"GPU 服务器已经登录不了它记着的跳板机（{re.escape(J)}:\d+）.*没有往下做.*\n *│ .*Too many", out)
               and "8/11" not in out and s.state("jump")["direct"] == before and {k: p.pid for k, p in s.links.items()} == links)
        lets_in(True)
        for answer, code in (("n", 3), ("y", 0)):
            s.set(gpu_from=f"{G},{G2}")
            out = s.admin("setup", rc=code, answers=[START, (put(r"執行？ \[Y/n\]："), answer)])
            have = s.state("jump")["direct"]
            verify(f"other keys than those on the jump: the administrator is told what breaks, and decides ({answer})",
                   "所有用户正在用的直连会断一次" in out and ("你选了不做" if code else "装好了") in out
                   and all((have[k] == before[k]) == (answer == "n") for k in ("users", "admin")) and s.works("three"))
            verify("   the GPU server is given the time it needs", ("等 GPU 服务器在背景换好直连、连回来" in out) == (answer == "y")
                   and (gpu / "change.json").exists() == (answer == "n") and "登录 GPU 服务器的连接断了" not in out)

        # New keys again. The jump has a setting that keeps the GPU server out, and its sshd only reads it when the keys are handed over
        s.manage("gpu", ["7", "1", "", "y", "y", "", ""])
        lets_in(False, load=False)
        tool = s.tool
        altered(s, ("> (180 if keys else 420):", "> 20:"))
        out = s.admin("setup", rc=1, answers=[START, (put(r"執行？ \[Y/n\]："), "y")])
        verify("the GPU server does not come back after the jump took its new keys: setup says where to look, and that it goes on trying",
               "跳板机已经改收 GPU 服务器新的直连金钥。它还没有连回来的话，会一直再试" in out and "AllowUsers 里有没有 tp-direct" in out)
        s.tool = tool
        lets_in(True)
        out = s.admin("setup", answers=[START])
        verify("   when that is put right on the jump, it comes back by itself, and setup finishes", "装好了" in out and "由你决定" not in out and s.works("three"))

        # New keys again, and this time the jump also gets another host key before it takes them. If it took them now, the GPU server
        # could not come back: it only knows the old host key. And this Mac could not get to it
        s.manage("gpu", ["7", "1", "", "y", "y", "", ""])
        s.rekey()
        links, before, tool = {k: p.pid for k, p in s.links.items()}, s.state("jump")["direct"], s.tool
        for seen in (True, False):
            with (s.machines["jump"] / "run/tp-gpu-setup.lock").open("a") as lock:
                if not seen:            # as if another script of the kit was at work there: nobody can look at the connections
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    altered(s, ("SILENT, LONGEST = 300, 900 ", "SILENT, LONGEST = 6, 900 "))
                out = s.admin("setup", rc=1, answers=[START])
            verify("both are new, the keys of the direct connection and the host key of the jump: setup stops before the jump takes the keys" if seen else
                   "   also when the jump cannot say whether the connection is there",
                   "跳板机的主机金钥和 GPU 服务器的直连金钥都换了" in out and "8/11" not in out and s.state("jump")["direct"] == before
                   and {k: p.pid for k, p in s.links.items()} == links)
        s.tool = tool
        dkey = joint.emitted(s.manage("gpu", ["7", "1", "", "y", "", ""]), "DKEY")
        direct = joint.emitted(s.manage("jump", ["13", "1", dkey, "", "", "y", "", ""]), "DIRECT")
        s.manage("gpu", ["7", "2", direct, "y", "", ""])
        out = s.admin("setup", answers=[START])
        verify("   section 9 of the guide helps, with another way to the GPU server", "装好了" in out and "由你决定" not in out
               and s.admin("check").count("没有警告") == 4)


def scenario_moved():
    """The jump has another address or another host key; the VM is off; a server does not answer any more."""
    with site() as s:
        installed(s)
        codec = joint.load(s.roles["jump"] / "claude-side.py")
        records = {k: s.machines[k] / f"var/lib/tp-gpu-setup/{k}.json" for k in ("claude", "gpu")}
        first_code = s.state("claude")["site"]
        old_key, port = lab.key(s.w / "former-jump"), s.settings["claude_port"]

        def handed(**changes):
            hand_out(s, codec, first_code, **changes)
        for what, changes in (("地址改了", {"hop1": "127.0.0.77"}), ("换了一台", {"hop1": "127.0.0.77", "hop1_key": old_key})):
            handed(**changes)
            out = s.admin("setup", "--check-only")
            verify(f"the Claude server has the code of another address ({what}): it is in the plan, with the address it has", re.search(
                rf"\n  Claude 服务器 +换上跳板机的新设定码（{what}）\n    │ 原来的跳板机：127\.0\.0\.77:{port}\n", out)
                and out.count("已经装好，只核对") == 3 and "预检通过，没有改任何东西" in out)
        mine = s.machines["claude"] / "opt/tp-gpu/tp"
        good = mine.read_text()
        mine.write_text(good + "\n")
        out = s.admin("setup", rc=3, answers=[(START[0], "n")])
        verify("   so is a program for the colleagues that is not the one of this version", "/opt/tp-gpu 里和这一版不同的换成这一版：tp\n" in out)
        mine.write_text(good)

        # the same address, another host key: the jump was installed again
        handed(hop1_key=old_key)
        state = s.state("gpu")
        jump = state["direct"]["jump"]
        records["gpu"].write_text(json.dumps({**state, "direct": {**state["direct"], "jump": {**jump, "hostkey": old_key}}}))
        out = s.admin("setup", rc=3, answers=[(START[0], "n")])
        verify("another host key at the same address is in the plan, for both servers that have it on record",
               re.search(r"\n  GPU 服务器 +直连改接到现在这台跳板机（主机金钥换了），到时另外确认\n", out)
               and re.search(r"\n  Claude 服务器 +换上跳板机的新设定码（主机金钥换了）\n", out) and out.count("已经装好，只核对") == 2)
        records["gpu"].write_text(json.dumps(state))
        out = s.admin("setup", answers=[START])
        verify("   the Claude server gets the new code, and the colleagues have to be told", s.state("claude")["site"] == first_code
               and "    · 贴上设定码\n" in out[out.index("9/11"):] and "要各自再执行一次 python3 -I /opt/tp-gpu/install-tp.py" in out and "装好了" in out)

        # the GPU server changed over in the background; its script was not started since and has the old address on record
        records["gpu"].write_text(json.dumps({**state, "direct": {**state["direct"], "jump": {**jump, "jump": "127.0.0.77"}}}))
        last = s.machines["gpu"] / "etc/tp-direct/last.json"
        last.write_text(json.dumps({"id": "x1", "result": "new", "jump": jump, "from": f"127.0.0.77:{port}", "to": f"{J}:{jump['port']}",
                                    "end": "", "log": []}))
        out = s.admin("setup")
        verify("a change of the direct connection that ended in the background counts", out.count("已经装好，只核对") == 4 and "没有要处理的地方" in out)

        # the VM is off
        lab.stop(s.stations["admin-vm"])
        (s.conf / "before.json").write_text(json.dumps({"vm": {"容器": ["tp-gpu-user1", "tp-gpu-user2"]}}))
        out = s.admin("check", rc=1)
        verify("the VM is off: only the VM is reported, with where to look", re.search(
            r"✗ 登录不了 VM：连不到.*\n    改用原来的登录方式也不行：登录不了 VM：连不到.*\n    GPU 服务器登录得了的话.*：sudo virsh list --all\n    │ ", out)
            and out.count("没有警告") == 3 and "这台 Mac" not in out and "  ✗ VM 登录不了，没有和安装前的比对\n" in out)
        config = s.mac / "ssh_config"
        text = config.read_text()
        config.write_text(re.sub(r"(Host gpu-admin\n(?:  .*\n)*?  Port )\d+", rf"\g<1>{lab.free(sim.OUT)}", text))
        out = s.admin("check", rc=1)
        verify("   the same when the old way in is gone, as after the isolation", "改用原来的登录方式也不行：登录不了 GPU 服务器：连不到" in out
               and out.count("没有警告") == 3 and "这台 Mac" not in out)
        out = s.admin("setup", rc=1)
        verify("   setup still gets to the GPU server", re.search(r"✓ GPU 服务器 +登录、sudo", out) and "登录不了 VM" in out)
        s.stations["admin-vm"] = lab.launch("admin-vm", ["/usr/sbin/sshd", "-D", "-e", "-f", s.machines["vm"] / "sshd_admin"])
        out = s.admin("check")
        verify("   it is on again: all is well over the direct connection, which was never given up", out.count("没有警告") == 4 and "都和安装前相同" in out)


def hand_out(s, codec, code, **changes):
    """The Claude server has this setup code with something changed: on record, and in the file for the colleagues."""
    have, data = s.state("claude")["site"], codec.code_decode(code, "SITE")[1]
    for f in (s.machines["claude"] / x for x in ("var/lib/tp-gpu-setup/claude.json", "opt/tp-gpu/site.code")):
        f.write_text(f.read_text().replace(have, codec.code_encode("SITE", {**data, **changes})))


def scenario_rekeyed():
    """The jump gets another host key, and then another address, while the direct connections are up."""
    with site() as s:
        installed(s)
        use(s, "three", s.admin("add", answers=[("  > ", usercode(s, "three")), START]))

        def links():
            return {k: p.pid for k, p in s.links.items()}

        def jump():
            """The jump the GPU server is connected to: its script has it on record, or the change ended in the background."""
            last = s.machines["gpu"] / "etc/tp-direct/last.json"
            last = json.loads(last.read_text()) if last.exists() else {}
            d = s.state("gpu")["direct"]
            return last["jump"] if last.get("result") == "new" and last["id"] != d.get("seen") else d["jump"]
        before, old = links(), s.hostkey("jump")
        s.rekey()
        out = s.admin("check", rc=1)
        verify("both servers have the jump's old host key on record: check says so, although every connection is still up",
               "直连记着的跳板机，和现在这台不同（主机金钥换了）" in out and "装着的设定码，不是现在这台跳板机的（主机金钥换了）" in out
               and re.search(r"✓ *跳板机 +没有警告", out) and links() == before)
        question = put(r"執行？ \[Y/n\]：")
        out = s.admin("setup", rc=3, answers=[START, (question, "n")])
        verify("the administrator does not want the GPU server to change over: setup is not finished, and does not say that it is",
               "你选了不改接" in out and "装好了" not in out.split("8/11")[1] and "9/11" not in out and links() == before and jump()["hostkey"] == old)
        s.refused = {("try", J)}
        out = s.admin("setup", rc=1, answers=[START, (question, "y")])
        verify("the GPU server cannot log in with the new settings and keeps the old ones: setup stops, and the reason is on the screen",
               "✗ GPU 服务器还没有改接到现在这台跳板机。原因在上面" in out and "    │   ✗ 沒有換。" in out and "登入不了" in out
               and "9/11" not in out and links() == before and jump()["hostkey"] == old)
        s.refused = set()
        out = s.admin("setup", answers=[START, (question, "y")])
        verify("it changes over, and the Mac's own way to it breaks for a moment: setup waits, and goes on by itself",
               "登录 GPU 服务器的连接断了：沿着直连登录的话" in out and "装好了" in out and not set(links().values()) & set(before.values())
               and jump()["hostkey"] == s.hostkey("jump") and s.admin("check").count("没有警告") == 4)
        verify("   the colleague works again after the same command on the Claude server", not s.works("three")
               and "完成" in s.manage("user", [], person="three") and s.works("three"))

        # Section 8 of the guide: the jump gets another address, and the old one stays open until all is done. The first try fails
        # halfway, and is undone while nobody is logged in to the GPU server
        s.listen(J, J2)
        s.manage("jump", ["12", J2, "", "y", ""])
        s.manage("jump", ["13", "1", "", "y", J2, "", "y", "", ""])
        out = s.admin("check", rc=1)
        verify("the jump has another address on record than the Mac, and nobody told the servers: check says so", re.search(
            rf"！ *跳板机 +要处理的\n +装好的和设置不同.*「地址改了」做\n(    │ .*\n)*    │ 跳板机给 GPU 服务器连的 IP：装好的是 {re.escape(J2)}，设置里是 {re.escape(J)}\n",
            out) and out.count("没有警告") == 3)
        config = s.mac / "ssh_config"
        config.write_text(re.sub(rf"(Host jump-admin\n(?:  .*\n)*?  HostName ){re.escape(J)}\n", rf"\g<1>{J2}\n", config.read_text()))
        s.trust("jump", J2)
        typed = [(r"\[[a-z]+-admin\]：", "")] * 3 + [(rf"\[{re.escape(x)}\]：", "") for x in (G, OUT)]
        typed += [(rf"\[{re.escape(J)}\]：", J2), (r"\[\d+\]：", "")] * 2
        out = s.admin("setup", "--edit", "--check-only", answers=typed)
        verify("the jump has another address: both servers are in the plan, with the old one", all(
            re.search(rf"\n  {x}（地址改了）.*\n    │ 原来的跳板机：{re.escape(J)}:\d+\n", out) for x in
            ("GPU 服务器 +直连改接到现在这台跳板机", "Claude 服务器 +换上跳板机的新设定码")) and out.count("已经装好，只核对") == 2)
        s.refused = {("admin", J2)}
        out = s.admin("setup", rc=1, answers=[START, (question, "y")])
        verify("only one connection comes up at the new address and all is undone: setup says so, with what the script reports afterwards",
               "登录 GPU 服务器的连接断了：沿着直连登录的话" in out and "✗ GPU 服务器还没有改接到现在这台跳板机。换的经过：\n    │ 先試試看" in out
               and "\n    │ ！新的設定沒有連上：管理用的連線\n" in out and "\n    │ ✓ 已經恢復原來的設定" in out and "9/11" not in out
               and jump()["jump"] == J and set(s.links) == {"users", "admin"})
        s.refused = set()
        out = s.admin("setup", answers=[START, (question, "y")])
        verify("the next time the plan says what happened, and it works", "    上次没有换成，经过是：\n    │ 先試試看" in out.split("开始？")[0]
               and "装好了" in out and jump()["jump"] == J2 and "要各自再执行一次 python3 -I /opt/tp-gpu/install-tp.py" in out)
        s.manage("user", [], person="three")
        s.listen(J2)
        for kind in ("users", "admin"):
            s.link("restart", kind)
        time.sleep(3)
        verify("the old address is closed: nothing needs it any more", s.works("three") and s.admin("check").count("没有警告") == 4)

        another_mac(s)
        s.set(gpu_to=J2, claude_to=J2)
        s.rekey(J2)
        before = links()

        broken = r"登录 GPU 服务器的连接断了：沿着直连登录的话.*最多约 6 分钟…"
        out = s.admin("setup", answers=[START, (question, "y"), (broken, lambda: s.cut("jump"))])
        verify("a new Mac, whose only way to the GPU server is the connection that changes: it goes on over the new one, although its way to the"
               " jump breaks as well for a moment", "装好了" in out and not set(links().values()) & set(before.values())
               and jump()["jump"] == J2 and jump()["hostkey"] == s.hostkey("jump"))
        s.set(gpu_to=J2, claude_to=J2)
        s.rekey(J2)
        out = s.admin("setup", rc=130, answers=[START, (question, "y"), (broken, "\x03")])
        config = s.mac / "ssh_config"
        text = config.read_text()
        config.write_text(text.replace("  Port 26022\n", f"  Port {lab.free('127.0.0.1')}\n"))
        time.sleep(5)
        again = s.admin("setup", answers=[START])
        verify("   stopped while it waited, it finds its way the next time, although the one it came by is gone", "9/11" not in out
               and "装好了" in again and "改用原来的登录方式" not in again and s.admin("check").count("没有警告") == 4)
        config.write_text(text)
        s.set(gpu_to=J2, claude_to=J2)
        s.rekey(J2)
        s.admin("setup", rc=3, answers=[START, (question, "n")])
        verify("   the administrator does not want it: nothing was changed on the Mac either",
               "route" not in json.loads((s.conf / "settings.json").read_text()))


def scenario_replaced():
    """Another machine is the jump now, at another address. The GPU server and the Claude server still have the old one on record."""
    with site() as s:
        installed(s)
        use(s, "three", s.admin("add", answers=[("  > ", usercode(s, "three")), START]))
        gpu, old, old_key = s.machines["gpu"], "127.0.0.77", s.hostkey("jump")
        former = lab.key(s.w / "former-jump")
        s.reinstall()
        for kind in ("users", "admin"):
            s.down(kind)
        for name in ("etc/tp-direct/users.conf", "etc/tp-direct/admin.conf", "etc/tp-direct/known_hosts", "etc/systemd/system/tp-direct@.service",
                     "var/lib/tp-gpu-setup/gpu.json"):
            f = gpu / name
            f.write_text(re.sub(rf"\b{re.escape(J)}\b(?!\d)", old, f.read_text()).replace(old_key, former))
        hand_out(s, joint.load(s.roles["jump"] / "claude-side.py"), s.state("claude")["site"], hop1=old, hop1_key=former)
        for kind in ("users", "admin"):
            s.link("restart", kind)                 # systemd goes on trying the old jump
        out = s.admin("setup", "--check-only")
        verify("another jump: the plan names what both servers have, and that they will change over", all(
            re.search(rf"\n  {x}\n    │ 原来的跳板机：127\.0\.0\.77:\d+\n", out) for x in
            ("GPU 服务器 +直连改接到现在这台跳板机（换了一台），到时另外确认；.*", "Claude 服务器 +换上跳板机的新设定码（换了一台）")))
        question = put(rf"改連到 {re.escape(J)}？ \[y/N\]：")
        out = s.admin("setup", rc=3, answers=[START, (question, "n")])
        verify("whether the GPU server goes over to it is the administrator's decision", "你选了不改接" in out and "9/11" not in out
               and s.state("gpu")["direct"]["jump"]["jump"] == old)
        out = s.admin("setup", answers=[START, (question, "y")])
        verify("setup does the rest", "装好了" in out and s.state("gpu")["direct"]["jump"]["hostkey"] == s.hostkey("jump")
               and s.state("claude")["site"] == joint.emitted(s.manage("jump", ["8", "y", ""]), "SITE"))
        verify("   and names the colleagues that have to be registered on this jump", "现在这台跳板机没有登记的用户" in out and "\n    │ one、three、two\n" in out)
        code = joint.emitted(s.manage("user", ["3", ""], 3, person="three"), "USER")
        out = s.admin("add", answers=[("  > ", code), START])
        verify("a colleague who had a container before is registered again with the same key", "金钥也相同" in out
               and joint.codes(out, "ACCESS") and "由你决定" not in out)
        verify("   and works after the same command on the Claude server, without pasting anything",
               "完成" in s.manage("user", [], person="three") and s.works("three"))
        out = s.admin("check")
        verify("check: all is well; those who are not registered yet are named, not reported", out.count("没有警告") == 4 and "\n    │ one、two\n" in out)


def scenario_limits():
    """How long one server may keep the tool waiting, and the others with it."""
    with site() as s:
        installed(s)
        altered(s, ("SILENT, LONGEST = 300, 900 ", "SILENT, LONGEST = 6, 20 "), ("send=None, most=240", "send=None, most=9"),
                ("if now - max(quiet, remote.began) > 30:", "if now - max(quiet, remote.began) > 2:"))

        def late():
            time.sleep(8)
            return sim.PASSWORDS["claude"]
        out = s.admin("check", passwords={**sim.PASSWORDS, "claude": late})
        verify("a password that is typed late is not taken for silence", out.count("没有警告") == 4)
        for what, trick, said in (
                ("says nothing", {"when": "sha", "wait": 15}, r"✗ Claude 服务器超过 \d+ 分钟没有回应，没有检查完"),
                ("always sends something, but does not get on", {"when": "sha", "drip": 40}, r"✗ Claude 服务器超过 \d+ 分钟还没有做完，已经断开"),
                ("does the same right after the login", {"when": "uid", "drip": 20}, r"✗ Claude 服务器超过 \d+ 分钟还没有做完，已经断开")):
            (s.w / "claude.trick").write_text(json.dumps(trick))
            out = s.admin("check", rc=1)
            verify(f"a server that {what} holds up the check for a while only, and is named", re.search(said, out) and out.count("没有警告") == 3
                   and ("    …Claude 服务器还在执行\n" in out) == (trick["when"] == "sha"))
            s.settle(60)
        script = s.w / "admin-claude/tp-r2.3.6/tp-gpu-kit/claude-side.py"
        good, began = script.read_bytes(), time.time()
        script.write_text("import sys\nprint('另一個 tp-gpu 設定腳本正在這台執行')\nsys.exit(3)\n")
        out = s.admin("check", rc=1)
        script.write_bytes(good)
        verify("so does one that says again and again that another script is running", "角色包不是这个工具认得的那一版" in out
               and "另一个设定脚本还在那台执行" in out and out.count("没有警告") == 3 and time.time() - began < 60)
        d = s.machines["claude"]
        with (d / "sshd_admin").open("a") as f:
            f.write(f"AuthorizedKeysCommand /usr/bin/sleep 120\nAuthorizedKeysCommandUser {sim.user}\n")
        (d / "admin_keys").write_text("")
        lab.stop(s.stations["admin-claude"])
        s.stations["admin-claude"] = lab.launch("admin-claude", ["/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd_admin"])
        began = time.time()
        out = s.admin("check", rc=1)
        verify("so does a login that is never answered", re.search("✗ 登录 Claude 服务器等了很久还没有好，先不等了", out)
               and out.count("没有警告") == 3 and time.time() - began < 100)


def scenario_unknown():
    """The table does not fit the script in the pack: no question is answered automatically."""
    with site() as s:
        altered(s, (re.search(r'KNOWN = \{"jump": "([0-9a-f]{64})"', (Path(TOOL) / "tp-admin.py").read_text())[1], "0" * 64))
        out = s.admin("setup", rc=1, answers=[START, CHANGES, (put("請選擇："), "1"), (put(r"Claude Code 伺服器的 IP.*："), OUT),
                                                 (put("貼上直連金鑰碼.*："), "")])
        part = out[out.index("7/11"):]
        verify("every question of this script was put to the administrator", part.count("由你决定") == 3 and "    · " not in part
               and "不是答案表认得的那一版" in part and part.count("答案表不认得这一版脚本") == 3)


SCENARIOS = {k[9:]: v for k, v in list(globals().items()) if k.startswith("scenario_")}


def main():
    global TOOL
    if len(sys.argv) < 2 or not (Path(sys.argv[1]) / "tp-admin.py").is_file():
        sys.exit(__doc__)
    TOOL = Path(sys.argv[1]).resolve()
    for name in sys.argv[2:] or SCENARIOS:
        began = time.time()
        print(f"== {name}: {SCENARIOS[name].__doc__.splitlines()[0]}", flush=True)
        try:
            SCENARIOS[name]()
        except AssertionError:
            print(sim.Site.shown[-6000:])
            raise
        print(f"   {time.time() - began:.0f} s", flush=True)
    print("PASS")


if __name__ == "__main__":
    main()
