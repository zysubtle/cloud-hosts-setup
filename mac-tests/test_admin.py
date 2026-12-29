#!/usr/bin/env python3
"""Tests of tp-admin.py, the administrator's tool on the Mac.

    python3 test_admin.py <folder of the Mac package> [scenario ...]

Without a scenario all of them run, one after the other. Each has a simulated site of its own (simulated.py): the tool is
the unmodified file, on a terminal, over real SSH. TP_ADMIN_PYTHON chooses the Python that plays the Mac's.
The scenarios "upgrade", "second", "third", "fourth", "fifth" and "long" take the first five packages of the tool from the history
of this repository (commits c5b95ab, bdc59db, 39385ba, 10a6a9e and 689e9fe). Without the history, TP_ADMIN_FIRST, TP_ADMIN_SECOND,
TP_ADMIN_THIRD, TP_ADMIN_FOURTH and TP_ADMIN_FIFTH say where these ZIPs are.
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
import random
import re
import shutil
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
SURE = (r"都查过了，不经过 Claude 服务器（新的、旧的都算）？\[y/N\]：", "y")      # every address here is this machine's own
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
TABLES = {"jump": ("jump", "grant", "revoke"), "claude": ("claude",), "gpu": ("dkey", "link", "create", "rekey", "stop")}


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


def goes_through(source):
    """{function: the steps that it goes through one after the other, and has to have on record}."""
    return {f.name: {x.elts[0].value for x in ast.walk(c) if isinstance(x, ast.Tuple) and len(x.elts) == 3 and isinstance(x.elts[0], ast.Constant)}
            for f in ast.walk(ast.parse(source)) if isinstance(f, ast.FunctionDef)
            for c in ast.walk(f) if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "run_steps"}


def scenario_table():
    """Every place where a script asks is answered by a rule, or left to the administrator on purpose."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    tool.CONF = Path("/nowhere")                        # not the folder of whoever runs this
    packs, places, used = tool.packs(), 0, set()
    other = sim.load("distribute", Path(TOOL) / "distribute.py")
    verify("tp-admin.py and distribute.py deliver the same packs", tool.PACKS == {k: other.PACKAGES[k][1] for k in tool.PACKS}
           and tool.MASTER == other.MASTER)
    for role, sha in tool.KNOWN.items():
        with zipfile.ZipFile(io.BytesIO(packs[role][0])) as z:
            source = z.read("tp-gpu-kit/" + tool.SCRIPTS[role])
        verify(f"{role}: the answers were checked against the script in this pack", hashlib.sha256(source).hexdigest() == sha)
        mine = {k: v for k, v in tool.STEPS.items() if k in ({"gpu": ("gpu", "vm")}.get(role, (role,)))}
        verify(f"{role}: every step that the script goes on with when it is not on record is one that the tool looks for",
               mine == {k: goes_through(source.decode())[f"{k}_role"] - ({"from"} if k == "jump" else set()) for k in mine})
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
    nothing = {"kept": {}, "unread": {}}
    server = SimpleNamespace(key="jump", by_hand="ssh jump-admin", script="tp-r2.3.6/tp-gpu-kit/claude-side.py", call=None, probe=lambda: None, facts=nothing)
    sound = "\n".join(tool.SOUND["jump"].values())
    started = {k: [{"own": x, "cmd": x, "why": "", "rc": 0, "said": ""} for x in v] for k, v in tool.OWN.items()}

    class Here(dict):
        s = {"claude_from": "198.51.100.7,203.0.113.0/28", "claude_to": "192.0.2.9", "claude_port": "22", "gpu_from": "203.0.113.5", "gpu_to": "192.0.2.9",
             "gpu_port": "22"}
    here = Here(jump=server)
    server.facts["state"] = {"jump": {"done": ["claude", "relay", "site"], "claude": Here.s["claude_from"], "tunnel": 1, "hop1": "192.0.2.9", "hop1_port": 22,
                                      "direct": {"from": "203.0.113.5", "jump": "192.0.2.9", "port": 22, "hostkey": "ssh-ed25519 GPU"}}}

    def found(text="", limits=(), end=0, error="", odd=(), blind=""):
        server.call = lambda program, *ips: {"limits": list(limits) * len(ips) if ips == ("198.51.100.7", "203.0.113.0") else [], "error": error}
        talk = SimpleNamespace(text=f"{text}\n{sound}\n", stuck="", menu=[], trusted=True, offers=[], end=end, ran=started["jump"], odd=odd, blind=blind)
        return tool.findings(here, server, talk)
    warning = "！sshd 有 AllowUsers、AllowGroups、DenyUsers 或 DenyGroups，請確認 tp-relay 沒有被擋掉"
    verify("AllowUsers on the jump: no warning when the relay account is let in from the Claude server", found(warning, [["allowusers tp-relay"]]) == ([], []))
    verify("   but one when it is not, or when that cannot be seen", all(found(warning, x) == ([warning], []) for x in (
        [["allowusers admin"]], [["allowusers tp-relay", "denygroups users"]], [["allowusers tp-relay"], []], [[]])))
    old, own = found(warning, [[]], error="sshd -T（结束码 255，no hostkeys）")
    verify("   and then the reason is given", old == [warning] and [(str(x).split("，状态未知")[0], x.said) for x in own] == [
        ("没有查到从 Claude 服务器登录时，sshd 实际生效的设定", "sshd -T（结束码 255，no hostkeys）")])

    old, own = found(odd=[("one", False), ("two，连着 bob 的入口", True)])
    verify("open logins on the jump, and nobody can tell any more which key they were made with: they are listed, with whose entry they use", old == []
           and [x.said for x in own] == ["one\ntwo，连着 bob 的入口"] and "不知道是用哪一把金钥登录的，状态未知" in str(own[0]) and "README 第 9 节" in str(own[0]))
    verify("   it cannot be seen who is logged in: that is said with the reason", [(str(x), x.said) for x in found(blind="ps (1)")[1]] == [
        ("没有查成现在有哪些用户登录着，状态未知：", "ps (1)")])

    def broken(*_):
        raise tool.Lost("the connection broke")
    talk = SimpleNamespace(text=f"！還沒有\n{warning}\n{sound}\n", stuck="", menu=[], trusted=True, offers=[], end=0, ran=started["jump"], odd=[], blind="")
    found()
    server.call = broken
    old, own = tool.findings(here, server, talk)
    verify("   and when the connection breaks meanwhile, nothing that was found is lost", old == ["！還沒有", warning] and [str(x) for x in own] == [
        "the connection broke", "所以其余的没有检查完，状态未知，包括装好的地址和设置是不是相同"])

    def warned(*_, **__):
        raise tool.Halt("the program did not end well", f"sudo: unable to resolve host x\n{RECORD['jump']}（格式不对，不是一份完整的记录：x）")
    try:
        said = tool.Server.probe(SimpleNamespace(key="jump", role="jump", open=lambda: None, home="/x", folder=tool.FOLDER, call=warned, want=None))
    except tool.Halt as e:
        said = e
    verify("a record that is cut off, and sudo has something to say of its own first: what to do about the record is said, with both lines",
           "把它改名成 jump.json.bad，执行 setup" in str(said) and len(said.said.splitlines()) == 2)

    class Knock:
        """The machine that knocks at the jump; what it answers."""
        def __init__(self, *events):
            self.read = lambda wait, events=list(events): ("", events.pop(0))
            self.why, self.cut, self.send = (lambda: tool.Lost("the connection broke")), (lambda: None), (lambda **a: None)
    far = Here(jump=SimpleNamespace(keys=["ssh-ed25519 A"], call=lambda *a, **k: {"peers": {}, "error": ""}))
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
            told, shown = json.loads(r.stdout.split(b"\x1enonce")[1]), io.StringIO()
            with contextlib.redirect_stdout(shown):
                shut = tool.shut_out(Here(gpu=SimpleNamespace(call=lambda *a: told)), "users")
            verify(f"the GPU server logs in once more, and {what}", len(begun.read_text()) == times and shut == ({"users": bad.splitlines()[2]} if bad else {})
                   and ("第一次断了，马上再试一次就好了" in shown.getvalue()) == (times == 2 and not bad) == ("│ Connection closed by" in shown.getvalue()))

    def planned(done=(), change=(None, None), kept="ssh-ed25519 GPU"):
        """What the plan says for the jump, with this on record there."""
        four = {k: SimpleNamespace(key=k, keys=[f"ssh-ed25519 {k.upper()}"], facts={
            "pack": "", "loose": "", "state": {}, "link": None, "change": list(change)}) for k in ("jump", "claude", "gpu", "vm")}
        four["jump"].facts["state"] = {"jump": {"done": list(done), "tunnel": 1, "direct": {
            "from": "203.0.113.5", "jump": "192.0.2.9", "port": 22, "hostkey": kept}}} if done else {}
        far = Here(four)
        far.s = {"installed": tool.FOLDER, "route": "direct", "claude_from": "198.51.100.7", "gpu_to": "192.0.2.9", "gpu_port": "22"}
        return tool.plan(far)["jump"]
    steps, wait = ("claude", "relay", "site"), ("wait", "wait")
    verify("the plan names what is new on the GPU server, when the jump has the old ones and will ask", "改收" not in planned(steps)
           and "改收 GPU 服务器新的直连金钥，到时另外确认" in planned(steps, wait) and "改收 GPU 服务器新的主机金钥，到时另外确认" in planned(steps, kept="ssh-ed25519 X")
           and "改收 GPU 服务器新的直连金钥和主机金钥，" in planned(steps, wait, "ssh-ed25519 X"))
    verify("   not when the jump is new, and gets them without a question", not any("改收" in planned(x, wait) for x in ((), ("claude",))))
    scope = {}
    exec(tool.TELL, scope)
    (run, shell), file = (scope["run"], lambda x: scope["run"]("sh", "-c", x)), __file__
    for what, got, out_, why in (
            ("says something", run("echo", "x"), "x\n", ""), ("has nothing to say", run("true"), "", ""),
            ("fails", shell("echo some; echo first >&2; echo last >&2; exit 3"), "some\n", "（结束码 3，last）"),
            ("fails, and says so on its output", shell("echo some; exit 3"), "some\n", "（结束码 3，some）"),
            ("fails without a word", run("false"), "", "false（结束码 1）"),
            ("is killed", shell("kill -9 $$"), "", "（结束码 -9）"), ("takes too long", run("sleep", "20", most=1), "", "sleep 20（1 秒没有做完）"),
            ("is not there", run("no-such-command", "x"), "", "no-such-command x（没有这个命令）"), ("may not be executed", run(file), "", "Permission denied")):
        verify(f"a command that {what}: {why or 'no complaint'}", got[0] == out_ and (why in got[1] if why else got[1] == ""))

    def people(here, there, kept=(("容器", {}),), **more):
        return tool.people(Here(jump=SimpleNamespace(facts={"state": {"jump": {"users": {"x": here} if here else {}}}}), vm=SimpleNamespace(
            facts={"users": [{"name": "x", "n": 1, "active": True, "provisioning": None, **there}] if there else [], "kept": dict(kept), **more})))
    have = {"key": "ssh-ed25519 " + "K" * 68, "port": 2222, "hostkey": "H"}
    mine = {**have, "entry": 24222}
    for what, here_, there, said in (
            ("all is as it should be", mine, have, ""), ("there is no entry yet, and no container", {"key": have["key"]}, None, "登记了，还没有开通。再执行一次 add"),
            ("there is no entry yet", {"key": have["key"]}, have, "登记了，还没有开通。再执行一次 add"),
            ("the container is not finished", mine, {**have, "provisioning": True}, "容器还没有建好。再执行一次 add"),
            ("the removal is not finished, which was begun by hand on the jump", {**mine, "removing": {"rekey": False}}, have,
             "在跳板机的选单移除到一半。在那里再选一次「移除同事」，会接着做；容器也要移除的，才执行 remove"),
            ("the change of the key is not finished", {**mine, "removing": {"rekey": True}}, have, "换金钥换到一半。再执行一次 add"),
            ("there is no container", mine, None, "VM 里没有他的容器"), ("the container was removed", mine, {**have, "active": False}, "VM 里没有他的容器"),
            *((f"the {k} is another one", mine, {**have, k: "other"}, "不同。执行 add") for k in have)):
        found_, waiting = people(here_, there)
        verify(f"a colleague of whom {what.strip()}: {said or 'nothing to say'}",
               not waiting and ([said in k and v == ["x"] for k, v in found_.items()] == [True] * bool(said)))
    verify("   Docker did not answer: nobody can say that he has no container. When it did list all containers, that is enough", [
        ("VM 的登记里没有他。Docker 没有回答" in x, "VM 里没有他的容器" in x) for kept, more in (((), {}), ((), {"containers": []}), ((("容器", {}),), {}))
        for x in people(mine, None, kept, **more)[0]] == [(True, False), (False, True), (False, True)])
    verify("   and one the jump does not know is not a fault", people(None, have) == ({}, ["x"]) and people(None, {**have, "active": False}) == ({}, []))
    for direct, said in ({"hostkey": "OTHER"}, "不是现在登录到的这一台"), ({}, "没有核对，状态未知"), (None, "没有核对，状态未知"), ({"port": 22}, "没有核对，状态未知"):
        got = tool.apart(Here(jump=SimpleNamespace(facts={"state": {"jump": {"direct": direct}}}), gpu=SimpleNamespace(keys=["H"])))
        verify(f"the GPU server on the jump's record is {direct}: {said}", said in got and ("不是现在登录到的" in got) == bool(direct and "hostkey" in direct))
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        tool.CONF = Path(d)
        tool.mark("close", "x", "SHA256:x")
        verify("   unless his removal was only done on the jump", people(None, have) == ({}, ["x"]) and not tool.mark("remove", "x", "container")
               and all(list(people({**mine, "removing": {"since": "x"}}, there)[0]) == ["移除到一半。再执行一次 remove"] for there in (have, None))
               and [k.startswith("移除到一半：跳板机上已经没有他的登记，容器还没有移除") and v == ["x"] for k, v in people(None, have)[0].items()] == [True]
               and people(None, None) == people(None, {**have, "active": False}) == ({}, []))
        new, old = lab.key(Path(d) / "new-key"), lab.key(Path(d) / "old-key")
        tool.mark("close", "x", tool.fingerprint(new))
        verify("   no entry yet, but his container has the new key: he is told the way back to the old server; who still has the old key is not", [
            "要退回旧的那台" in what for here, vm in ((new, new), (new, old), (old, old)) for what in people({"key": here}, {**have, "key": vm})[0]]
            == [True, False, False])
        tool.mark("close", "x", "SHA256:x")
        tool.mark("remove", "x")
        verify("   which is forgotten once it is finished, and nothing else is", people(None, have) == ({}, ["x"])
               and tool.marked("close") == {"x": "SHA256:x"})
        tool.mark("close", "x", tool.fingerprint(new))
        verify("   his container has the new key, and he was taken off the jump by hand: he has no way in at all now, and that is said", [
            (["新旧两边都不能再登录，以前登录的连接还没有确认都断开，可能还能用。执行 add" in x and "要退回旧的那台" in x for x in found], waiting) for found, waiting in (
                people(None, {**have, "key": k}) for k in (new, old))] == [([True], []), ([], ["x"])])
    tool.CONF = Path("/nowhere")

    def login(clear):
        """What is said when the GPU server does not answer, and this is what the SSH settings say about the way by then."""
        there = object.__new__(tool.Site)
        there.had, there.direct, there.old, there.clear = True, False, {}, clear
        there.servers = {"gpu": SimpleNamespace(target="gpu-admin", open=lambda: raises(tool.Lost("连不到", "ssh: timed out")))}
        try:
            there.open("gpu")
        except tool.Lost as e:
            return str(e), e.said

    def raises(e):
        raise e
    said = [login(x) for x in (lambda server: False, lambda server: True, lambda server: raises(tool.Halt("看不出")))]
    verify("the GPU server does not answer: the advice for an isolated one stands beside the reason, never instead of it",
           "先改成经原来那台跳板机登录" in said[0][0] and said[0][0].startswith("连不到\n") and said[1:] == [("连不到", "ssh: timed out")] * 2)

    def vm(users, running=(), text=""):
        """What is found in the VM with these users on record, and these containers running."""
        there = SimpleNamespace(key="vm", by_hand="ssh tp-gpu-vm", script="tp-gpu-kit/gpu-side.py", role="gpu", want=None, probe=lambda: None,
                                facts={"state": {"vm": {"done": list(tool.STEPS["vm"])}}, "users": users, "unread": {},
                                       "kept": {"容器": {x: "" for x in running}, "开机": {}}})
        talk = SimpleNamespace(text=text, stuck="", menu=[], trusted=True, offers=[], end=0, ran=started["vm"], odd=[], blind="")
        old, own = tool.findings(Here(vm=there), there, talk)
        return old, "\n".join(f"{x}\n{getattr(x, 'said', '')}".strip() for x in own)
    fire, service = tool.SOUND["vm"].values()
    down = "！tp-gpu.service：沒有在執行"
    with zipfile.ZipFile(io.BytesIO(packs["gpu"][0])) as z:
        source = z.read("tp-gpu-kit/gpu-side.py").decode()
    verify("what the script in the VM says about the service of the containers is what the tool looks for",
           "(ok if service_active(unit) else warn)(f\"{unit}：{'執行中' if service_active(unit) else '沒有在執行'}\")" in source
           and service == "✓ tp-gpu.service：執行中")
    one, off = ({"name": "one", "n": 1, "active": True, "provisioning": None}, {"name": "off", "n": 2, "active": False, "provisioning": None})
    both = f"{fire}\n{service}\n"
    for what, got, want in (
            ("a VM whose users all have their container", vm([one, off], ["tp-gpu-user1"], both), ([], "")),
            ("a VM without users, whose service is never started", vm([], (), f"{fire}\n{down}\n"), ([], "")),
            ("   and one that only has users who were removed", vm([off], (), f"{fire}\n{down}\n"), ([], ""))):
        verify(f"{what.strip()}: nothing to report", got == want)
    old, own = vm([], (), f"{down}\n")
    verify("   but the firewall is still missed there", old == [] and "没有确认是好的：防火墙、容器的服务，状态未知" in own)
    old, own = vm([one], ["tp-gpu-user1"], f"{fire}\n{down}\n")
    verify("   and so is the service, when somebody has a container", old == [down] and "没有确认是好的：容器的服务" in own)
    old, own = vm([one, off], (), both)
    verify("a container that is not running is reported, with the way to start this one only", old == [] and own.endswith("\none")
           and "容器停着" in own and "docker compose up -d tp-gpu-user1 && python3 -I check-containers.py --stop" in own and "tp-gpu-user2" not in own)
    verify("   not while it is still being made", vm([{**one, "provisioning": True}], (), both) == ([], ""))
    old, own = vm(None, (), both)
    verify("the VM's register of its users is gone: that is not a VM without users", "不能当成没有用户" in own and "不要执行它的设定脚本" in own)

    long, begun = "9" * 21, time.time()
    for what, read in (
            ("a code", lambda: tool.decode(forged("USER", ('{"n": ' + long + "}").encode()), "USER")),
            ("an answer", lambda: tool.Local("claude", "x", Path("/nowhere")).call(
                f"import sys\nprint('\x1e' + sys.argv[1] + '{{\"n\": {long}}}')", root=False)),
            ("a text that is a number", lambda: tool.number(long))):
        try:
            said = str(read())
        except (ValueError, tool.Halt) as e:
            said = f"!{type(e).__name__}"
        verify(f"a number without end does not keep the Mac busy: in {what}", said in ("!ValueError", "!Halt"))
    verify("   an ordinary one is read", tool.number("9" * 20) == int("9" * 20) and time.time() - begun < 5
           and tool.read_json('{"n": 4022, "x": [1, true]}') == {"n": 4022, "x": [1, True]})

    scope = {}
    exec(tool.SAME, scope)
    me, sudo = scope["pwd"].getpwuid(os.getuid()).pw_name, os.environ.pop("SUDO_UID", None)
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        inside, file = Path(d) / "tp-gpu-kit/side", Path(d) / "tp-gpu-kit/side/x.py"
        inside.mkdir(parents=True)
        file.write_text("")
        for p in (inside.parent, inside):
            p.chmod(0o700)
        for what, path, mode, group, others, said in (
                ("only its owner can write", file, 0o600, me, (), ""), ("everybody can write", file, 0o602, me, (), "x.py"),
                ("the group can write, which is the owner's own", file, 0o664, me, (me,), ""),
                ("   and somebody else is in it", file, 0o664, me, ("eve",), "x.py"),
                ("the group can write, and it is another one", file, 0o664, "staff", (), "x.py"), ("everybody can add files", inside, 0o777, me, (), "side"),
                ("everybody can add files next to it", Path(d), 0o707, me, (), Path(d).name)):
            scope["grp"] = SimpleNamespace(getgrgid=lambda n: SimpleNamespace(gr_name=group, gr_mem=list(others)))
            was = path.stat().st_mode & 0o777
            path.chmod(mode)
            verify(f"a pack where {what.strip()}: {'taken' if not said else 'not taken'}", scope["shared"](d) == said)
            path.chmod(was)
        os.environ["SUDO_UID"] = "1"
        verify("a pack that belongs to somebody else than the administrator or root: not taken", scope["shared"](d) == Path(d).name)
        os.environ.pop("SUDO_UID")
        if sudo:
            os.environ["SUDO_UID"] = sudo
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        # what a role script says last, when it crashes or gives up before its menu
        (Path(d) / "tp-gpu-kit").mkdir(0o700)
        for what, body, want in (("crashes", "def broken():\n    raise ValueError('the disk is full')\nbroken()\n", "ValueError: the disk is full"),
                                 ("gives up", "print('✗ 這台不能用')\nraise SystemExit(1)\n", "✗ 這台不能用"),
                                 ("just ends", "print('no word')\n", "no word")):
            (Path(d) / "tp-gpu-kit").joinpath("claude-side.py").write_text(body)
            server = tool.Local("jump", "x", Path(d) / "sock")
            server.home, server.uid, server.script = d, 0, "tp-gpu-kit/claude-side.py"
            server.want = {"tp-gpu-kit/claude-side.py": hashlib.sha256(body.encode()).hexdigest()}
            known, tool.KNOWN["jump"] = tool.KNOWN["jump"], server.want["tp-gpu-kit/claude-side.py"]
            talk = tool.Talk(server, menu=["檢查設定"], strict=False, ask=False)
            tool.KNOWN["jump"] = known
            server.probe = lambda: None
            server.facts = {"state": {}, **nothing}
            old, own = tool.findings(Here(jump=server), server, talk)
            verify(f"a role script that {what} before its menu: its last words are shown", any(want in x for x in old)
                   and "脚本还没有到选单就结束了，所以没有检查，状态未知" in own)
    crash = 'Traceback (most recent call last):\n  File "/srv/tp-vm/tp-vm-check.py", line 3, in <module>\nValueError: no\n'
    verify("a check program that crashes is reported", [x.split(":")[0] for x in found(crash)[0]] == ["Traceback (most recent call last)", "ValueError"])
    verify("a script that prints all that is wanted and then does not end properly is reported", found("", end=1) == ([], [
        "脚本没有正常结束，没有检查完，状态未知。原因看完整的记录"]))
    began = time.time()
    many, long = "".join(f"python3: {i}\n" for i in range(300000)), "！2222–2299 埠有別的程式在等連線（" * 200000
    verify("a server cannot keep the tool busy with a lot of lines, or with a very long one", len(found(many)[0]) == 300000
           and tool.warnings(long) == [long] and time.time() - began < 30)
    tool.SILENT = 5
    deaf = tool.Remote(SimpleNamespace(uid=None, target="x", over=lambda *more: ["sh", "-c", "exec sleep 100"]), "", (), False, 100)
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
                 ("GPU 服务器的 SSH 别名.*：", x["gpu"]), ("GPU 服务器的出口 IP.*：", "300.1.2.3")]
        for there in (x["gpu_from"], ""):           # first the GPU server's own address as the one of the jump
            typed += [("GPU 服务器的出口 IP.*：", x["gpu_from"]), ("Claude 服务器的出口 IP.*：", x["claude_from"]),
                      (r"给 GPU 服务器连的 IP \[127.0.0.2\]：", ""), (r"给 GPU 服务器连的 SSH 端口 .*：", x["gpu_port"]),
                      (r"给 Claude 服务器连的地址.*\[127.0.0.2\]：", there), (r"给 Claude 服务器连的 SSH 端口 .*：", x["claude_port"])]
        s.conf.mkdir(mode=0o700)
        used, new = s.conf / "settings.json", s.conf / "settings-new.json"
        used.write_text(json.dumps({"vm": "vm-admin"}))
        before = trees(s)
        out = s.admin("setup", "--check-only", answers=[*typed, SURE])
        verify("settings: typed once, wrong ones are asked again", json.loads(new.read_text()) == {**x, "sure": s.sure}
               and "要是 ~/.ssh/config 里的别名" in out and "要是 IPv4 地址或网段" in out and "跳板机的 IP 和 GPU 服务器的出口 IP 相同。请重填" in out)
        verify("   the addresses it cannot see through are shown, for the administrator to look into", all(f"\n    │ {y}\n" in out for y in s.sure))
        verify("   nothing of that is in use before the installation begins", json.loads(used.read_text()) == {"vm": "vm-admin"}
               and "还没有生效" not in out and "还没有装过" in s.admin("check", rc=1))
        verify("precheck: passes, and says which source addresses the jump sees",
               out.count("  ✓ ") == 7 and f"来源 {G}，和设置相符" in out and f"来源 {OUT}，和设置相符" in out)
        verify("precheck: nothing was changed on any machine, no role script was run",
               difference(before, trees(s)) == {} and not s.asked and not s.ran)

        out = s.admin("setup", answers=[START, CHANGES], env={"LC_TIME": "xx_YY.UTF-8"})
        verify("setup: all steps, and no warning at the end", all(f"\n{n}/11 " in out for n in range(1, 12)) and "装好了。接着执行 add" in out)
        have = json.loads(used.read_text())
        verify("setup: from now on the settings are in use, and the Claude server's host key is on record", not new.exists()
               and {k: have[k] for k in x} == x and have["claude_keys"] == [s.hostkey("claude")])
        verify("setup: what was there before is still the same", "和安装前记下的相同" in out and "容器 2 项" in out and not (s.conf / "before.json").exists())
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
        sent = (s.w / "claude.sent").read_text()        # sudo writes it into the journal there, word by word
        addresses = "|".join(map(re.escape, (G, sim.H, V)))
        verify("what the Claude server was sent in all this says nothing about the GPU server: neither an address nor what runs there",
               sent.count("import json, os, subprocess, sys") > 8 and not re.search(
                   rf"(?i)wireguard|\bwg\b|virsh|qemu|libvirt|docker|/srv/|tp-direct|172\.31|(?<![\d.])({addresses})(?![\d.])", sent))
        verify("   nor about the Mac: its language and region are not sent along", "xx_YY" not in sent
               and "SendEnv LANG LC_*" in (s.mac / "ssh_config").read_text())
        came = re.findall(r"Accepted publickey for \S+ from (\S+)", (s.w / "admin-claude.log").read_text())
        verify("   and every login it has on record comes from the jump, not from the Mac's address", came and M not in came
               and M in (s.w / "admin-jump.log").read_text())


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
        verify("add: what is left of him on the old jump is removed there, not with this tool", "原来那台跳板机上还有 one 的登记" in out
               and "VM 上的容器正在用，不要移除，也不要用这里的 remove" in out)
        out = s.admin("add", answers=[("  > ", usercode(s, "Three")), (r"开始？\[y/N\]：", "n")], rc=3)
        verify("add: a name that differs only in upper and lower case is pointed out, and those who have not come over yet are named",
               "只差大小写的名称：three" in out and "install-tp.py --remove" in out and re.search(r"还没有换过来的有：\n    │ two\n", out))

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

        def stops(what, *said, change=None, passwords=None, logins=True, answers=(), **settings):
            for p, text in files.items():
                p.write_text(text)
            for p in (jump_state, claude_state):
                p.unlink(missing_ok=True)
            for p, text in (change or {}).items():
                p.write_text(text if isinstance(text, str) else json.dumps(text))
            s.set(**settings)
            before = trees(s)
            s.programs.clear()
            out = s.admin("setup", rc=1, passwords=passwords, answers=answers)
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
        stops("a closed port", "Claude 服务器连不到跳板机的", "云端防火墙", "curl -4 https://ifconfig.me", "│ [Errno 111] Connection refused\n",
              claude_port=str(lab.free(J)))
        stops("another machine at the address", "看到的主机金钥，不是跳板机的", gpu_to=C, gpu_port=str(s.admin_port["claude"]))
        stops("the Mac comes from the Claude server's address", f"登录跳板机的连接，是从 Claude 服务器的 IP（{M}）过去的，没有用它",
              f"登录 GPU 服务器的连接，是从 Claude 服务器的 IP（{M}）过去的，没有用它", claude_from=f"{OUT},{M}")
        before = logins(s, "claude")
        for what, text, how in (("directly from the Mac", files[config].replace("  ProxyJump jump-admin\n", ""), "加一行"),
                                ("over the GPU server itself", "Host claude-admin\n  ProxyJump gpu-admin\n" + files[config], "把现在的跳转换成")):
            stops(f"the Claude server would have the address of the GPU server's network on record: a login {what}",
                  "登录 Claude 服务器没有经过跳板机，没有登录", how + " ProxyJump jump-admin", "还没有登录任何服务器", change={config: text}, logins=False)
        verify("   that is known before: there was no login that it could have on record", logins(s, "claude") == before)
        out = stops("the GPU server cannot be reached", "登录不了 GPU 服务器：连不到",
                    change={config: f"Host gpu-admin\n  Port {lab.free(G)}\n" + files[config]})
        verify("   before the first installation nothing is said about a jump there was before", "第 6 节最后" not in out)
        stops("the jump cannot be reached: neither is the Claude server, and that is said", "登录不了 跳板机：连不到",
              "登录 Claude 服务器要经过跳板机，跳板机没有登录成：登录不了 跳板机：连不到",
              change={config: files[config].replace(f"  Port {s.admin_port['jump']}\n", f"  Port {lab.free(J)}\n")})
        config.write_text(files[config])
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
        again = "，不要放回旧的记录。已经在用、没有重装过的：先登录那台查明，有备份就放回去；没有的话，也不要执行它的设定脚本"
        stops("a GPU server that is not deployed", "GPU 服务器设定脚本的进度记录不完整。还没有装好、正在重装的：照 GPU 手册装好它和 VM" + again,
              change={gpu_file: {**gpu, "done": gpu["done"][:-1]}})
        stops("a VM that is not finished", "VM 设定脚本的进度记录不完整。还没有装好、正在重装的：照 GPU 手册装好" + again,
              change={vm_file: {**vm, "done": vm["done"][:-1]}})
        for file, said in ((gpu_file, "GPU 服务器没有设定脚本的进度记录。还没有装好、正在重装的：照 GPU 手册装好它和 VM" + again),
                           (vm_file, "VM 没有设定脚本的进度记录。还没有装好、正在重装的：照 GPU 手册装好" + again)):
            text = file.read_text()
            file.unlink()
            out = s.admin("setup", "--check-only", rc=1)
            file.write_text(text)
            verify(f"stops: {file.stem} without a record. Nobody can see whether it is new or has lost it: both are said, with what to do",
                   said in out and f"/var/lib/tp-gpu-setup/{file.name}（没有这个文件）" in out)
        question = r"指纹相同，是 VM 自己换过主机金钥？\[y/N\]："
        stops("a VM that is not the one in this GPU server", "不是这台 GPU 服务器里的那一个", f"登录到的是 {fingerprint(s.hostkey('vm'))}。\n",
              "ssh-keyscan -t ed25519 172.31.251.2", change={gpu_file: {**gpu, "vm_hostkey": other}}, answers=[(question, "n")])
        out = s.admin("setup", "--check-only", answers=[(question, "y")])
        verify("   the GPU server has the VM's host key on record from the day it was made; the administrator has compared the one of now",
               "预检通过" in out)
        out = s.admin("setup", "--check-only")
        verify("   which is asked once, not every time", "预检通过" in out and "指纹相同" not in out)
        gpu_file.write_text(json.dumps({**gpu, "vm_hostkey": lab.key(s.w / "third")}))
        out = s.admin("setup", "--check-only", rc=1, answers=[(question, "n")])
        verify("   and once more when the GPU server has another one on record", "不是这台 GPU 服务器里的那一个" in out)
        gpu_file.write_text(json.dumps({k: v for k, v in gpu.items() if k != "vm_hostkey"}))
        out = s.admin("setup", "--check-only", rc=1, answers=[(r"  指纹相同？\[y/N\]：", "n")])
        verify("   and when it has none on record any more: it is not passed over", "GPU 服务器的进度记录里没有记着" in out and "不是这台 GPU 服务器里的那一个" in out)
        stops("a jump with a Switch", "经 Switch 的路线", change={jump_state: {"profile": "TPGPU1", "done": ["claude"], "claude": OUT, "from": "192.0.2.7"}})
        stops("a jump that was set up with another address", f"│ Claude 服务器的出口 IP：装好的是 192.0.2.7，设置里是 {OUT}\n", "setup --edit",
              change={jump_state: {"profile": "TPGPU1", "done": ["claude"], "claude": "192.0.2.7"}})
        for done in (5, ["tools", ["site"]]):
            out = stops("a record on a server that is not one", "Claude 服务器设定脚本的进度记录不能用",
                        "│ /var/lib/tp-gpu-setup/claude.json（格式不对，不是一份完整的记录：done 不是步骤的清单）",
                        change={claude_state: {"profile": "TPGPU1", "done": done}})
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
        verify("add before setup", code == 1 and "还没有装过，或设置不完整：先执行" in out)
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
        plain = s.sure
        config.write_text(behind)
        s.set(sure=[*plain, *s.sure])               # both ways are used here in turn
        second, accepted = s.mac / "second", s.machines["jump"] / "admin_keys"
        first_key = accepted.read_text()
        accepted.write_text(first_key + lab.key(second) + "\n")
        config.write_text(behind.replace("Host jump-admin\n", f"Host jump-admin\n  IdentityFile {key}\n  IdentityFile {second}\n"))
        for k in (key, second):
            sp.run(["ssh-keygen", "-q", "-p", "-P", "", "-N", words, "-f", k], check=True, stdout=sp.DEVNULL)
        out = s.admin("setup", "--check-only", answers=[(ask, words)] * 6)
        verify("a key with a passphrase, and servers behind another one: ssh asks for it, once for each login",
               "预检通过，没有改任何东西" in out and words not in out and len(re.findall(ask, out)) == 6)
        with below_a_shell(s):
            out = s.admin("setup", "--check-only", rc=130, answers=[(ask, words), (ask, "\x03")])
        verify("Ctrl-C while the ssh for the server in between asks for it, and has a second key to ask for: nothing is left behind there",
               "已经停下" in out and "the shell goes on" in out and "left behind" not in out and "no echo" not in out)
        sp.run(["ssh-keygen", "-q", "-p", "-P", words, "-N", "", "-f", key], check=True, stdout=sp.DEVNULL)
        config.write_text(written)
        accepted.write_text(first_key)
        out = s.admin("setup", rc=130, answers=[(START[0], "\x03")])
        verify("Ctrl-C before the start: nothing was changed", "已经停下" in out and difference(before, trees(s)) == {} and not s.ran)
        def cut(q):
            if q["kind"] == "program" and q["args"][2:3] == ["tp-jump.zip"]:            # PUT; PROBE names it too, further behind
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

        code = usercode(s, "three")
        out = s.admin("add", "--step", always=[(r"按 Enter 送出，输入 s 停下：", "")], answers=[("  > ", code), START])
        shown = re.findall(r"    · (\S+)", out)
        verify("--step: every automatic answer is shown with the script's own words before it is sent", len(shown) == out.count("按 Enter 送出") == 8
               and "│ 建立" in out)
        use(s, "three", out)
        out = s.admin("remove", "three", "--step", rc=3, answers=[(r"移除 three？\[y/N\]：", "y"), ("按 Enter 送出", ""), ("按 Enter 送出", "s")])
        s.settle()
        verify("--step: s stops, and nothing was sent", "已经停下" in out and s.works("three"))
        press(1, "docker exec")
        out = s.admin("add", rc=3, answers=[("  > ", code), START])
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
               and "-c # tp-gpu" in out and "在等人輸入" in out)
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
                ("a missing pack", "begin", {"missing": many}, "上没有角色包（~/tp-r2.3.6/", 0),
                ("a pack that is different", "begin", {"differs": many}, "上的角色包（~/tp-r2.3.6/tp-gpu-kit）和这一版不同", 1),
                ("the end of the script", "end", {"end": many}, "Claude 服务器", 0),
                ("a login that is not answered properly", "uid", {"uid": many, "home": many, "seen": many, "keys": [many]}, "Claude 服务器", 0)):
            out, lines = tricked(when, json.dumps(event))
            verify(f"no false prompt left of the line: {name}", said in out and len(lines) == times and all(x.startswith("    │ ") for x in lines)
                   and out.count("没有警告") == 3)
        for what, wrong in (("a folder name of 3 KB", {"home": "/" + "h" * 3000}), ("a list among its keys", {"keys": [["x"]]})):
            out, _ = tricked("uid", json.dumps({"uid": 0, "home": "/root", "seen": "192.0.2.3", "keys": [], **wrong}))
            verify(f"a login answered with {what}: that machine is reported, the others are checked", "Claude 服务器送来的内容看不懂" in out
                   and out.count("没有警告") == 3 and "hhhh" not in out)
        for text in ("{", "[1]", '{"q": "x"}', '{"end": {}}', '{"rc": 1, "said": ""}', '{"runs": "x"}'):
            out, _ = tricked("begin", text)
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
            facts = {"root": True, "os": ["ubuntu", "22.04", "Ubuntu"], "systemd": True, "python": [3, 10], "free": 1 << 40, "id": "x", "pack": "",
                     "state": {"claude": json.loads(record.read_text())}, "change": [None, None], "undone": [], "link": {}, "files": {},
                     "users": [], "kept": {}, "unread": {}}
            record.write_text(good)
            for command in ("setup", "check"):
                out, _ = tricked("state", json.dumps(facts), what=command)
                verify(f"{command}: a setup code on the Claude server with {what}", re.search("Claude 服务器.*(读不懂|看不懂)", out)
                       and not any(x in out for x in ("\x1b", "192.0.2.9", fake, "工具自己出错了")) and (command == "setup" or out.count("没有警告") == 3))
        (s.w / "claude.also").write_text(json.dumps({"untidy": ["权限", "权限" + " " * 60 + fake, fake]}))
        out = s.admin("setup", "--check-only")
        verify("no false prompt left of the line: what it says is wrong with the folder of its pack", fake not in out and "ops 的" not in out
               and re.search(r"(?m)^  Claude 服务器 +补好角色包的权限，内容不变$", out))
        (s.w / "claude.also").write_text(json.dumps({"untidy": 5}))
        verify("   and something else than a list is only reported", "Claude 服务器送来的内容看不懂" in s.admin("setup", "--check-only", rc=1))
        (s.w / "claude.also").unlink()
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
        with zipfile.ZipFile(next(Path(TOOL).glob("tp-gpu-kit-*.zip"))) as z:       # and in the VM the one of an earlier version, complete
            with zipfile.ZipFile(io.BytesIO(z.read("tp-gpu-kit/packages/tp-gpu.zip"))) as pack:
                pack.extractall(s.w / "admin-vm")
        with (s.w / "admin-vm/tp-gpu-kit/gpu-side.py").open("a") as f:
            f.write("# an earlier version\n")
        readme = packs["claude"] / "tp-gpu-kit/claude-side/tp"
        good = readme.read_text()
        readme.write_text(good + "x")
        out = s.admin("setup", rc=1)
        verify("a pack that is different: the message names the file, nothing is overwritten", re.search(
            r"✗ Claude 服务器：Claude 服务器上的角色包（~/tp-r2\.3\.6/tp-gpu-kit）和这一版不同。.*\n    │ tp-gpu-kit/claude-side/tp（内容不同）\n", out)
            and readme.read_text() == good + "x")
        readme.write_text(good)

        # the GPU server listens on another address than the one in its settings
        unit = gpu / "etc/systemd/system/tp-vm-proxy@.socket"
        text = unit.read_text()
        unit.write_text(text.replace(f"ListenStream={G}:", "ListenStream=192.0.2.44:"))
        out = s.admin("setup", rc=1, answers=[START], always=[CHANGES])
        verify("identical packs are taken as they are, and only their owner can write to them", out.count("已经有了，内容相同") == 3
               and not [p for home in packs.values() for p in (home / "tp-gpu-kit").rglob("*") if p.stat().st_mode & 0o022])
        aside = [p.relative_to(s.w / "admin-vm").as_posix() for p in (s.w / "admin-vm").glob("tp-gpu-kit*/**/gpu-side.py")]
        verify("the earlier pack in the VM is kept, in a folder of its own: beside the new one, the kit's script would warn of it every time",
               "旧的设定包移到 ~/tp-gpu-kit.old-" in out and len(aside) == 2 and re.fullmatch(r"tp-gpu-kit\.old-[\d-]+/tp-gpu-kit/gpu-side\.py", max(aside, key=len)))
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
               and re.search(r"！ *跳板机 +要处理的\n    │ .*走哪條路線.*[\s\S]*?\n +还没有装完，脚本停在上面这个提问", out)
               and not any(x in out for x in ("进度记录", "没有这个文件", "没有核对", "不见了")))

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
        verify("   until it is as before", "和安装前记下的相同" in out and "WireGuard 1 项" in out and "和安装前" not in s.admin("check"))

        # a check that could not look
        for what, place, said, lacking, name in (
                ("the relay account's settings on the jump", jump / "relay.conf", "setup-relay：沒有", "转送账号的设定", "跳板机"),
                ("the firewall script on the GPU server", s.program("vm-firewall.sh"), "vm-firewall.sh 不见了，没有执行它，状态未知", "防火墙", "GPU 服务器"),
                ("the check of the containers", s.program("check-containers.py"), "check-containers.py 不见了，没有执行它，状态未知", "", "VM")):
            good = place.read_bytes()
            place.unlink()
            out = s.admin("check", rc=1)
            verify(f"check without {what}: reported, and only there", re.search(rf"！ *{name} +要处理的", out) and said in out
                   and (not lacking or f"没有确认是好的：{lacking}" in out) and out.count("没有警告") == 3)
            place.write_bytes(good)
        verify("and all is well again", s.admin("check").count("没有警告") == 4)

        program = s.program("tp-vm-check.py")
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
        verify("a script that is not the one of this version is not run", re.search(
            r"✗ Claude 服务器上的角色包.*和这一版不同，没有执行它。.*\n    │ tp-gpu-kit/claude-side\.py（内容不同）\n", out) and out.count("没有警告") == 3)
        out = s.admin("setup", rc=1)
        verify("   and setup does not write over it", "和这一版不同" in out and "开始？" not in out and kit.read_bytes() != good)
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

        proxy = s.machines["vm"] / "etc/apt/apt.conf.d/99tp-proxy"
        proxy.parent.mkdir(parents=True, exist_ok=True)
        proxy.write_text('Acquire::http::Proxy "http://127.0.0.1:3142";\n')
        out = s.admin("check", rc=1)
        verify("what the last maintenance has left on the VM is removed by the VM's own script: shown", not proxy.exists() and re.search(
            r"！ *VM +要处理的\n +│ ！移除上次留下的 /etc/apt/apt\.conf\.d/99tp-proxy\n", out) and out.count("没有警告") == 3)
        guide = (Path(TOOL) / "README.md").read_text().split("\n## 5. 检查\n")[1].split("\n## 6. ")[0]
        verify("   and the guide names it where it says what a check changes", "/etc/apt/apt.conf.d/99tp-proxy" in guide)

        s.no_boot = {"admin"}
        out = s.admin("check", rc=1)
        verify("a direct connection that would not start again with the GPU server is reported", re.search(
            r"！ *GPU 服务器 +要处理的\n +直连的两个服务没有都设成开机时启动.*sudo systemctl enable tp-direct@users tp-direct@admin\n", out)
            and out.count("没有警告") == 3)
        s.no_boot = set()
        s.timer = False
        out = s.admin("check", rc=1)
        s.timer = True
        verify("the GPU server does not look after its firewall any more, once a minute: reported, with the way to put it on again", re.search(
            r"！ *GPU 服务器 +要处理的\n +每分钟一次的检查（tp-vm-guard.timer）停着.*sudo systemctl enable --now tp-vm-guard.timer\n", out)
            and out.count("没有警告") == 3)
        lab.stop(s.ends[2][0])
        out = s.admin("check", rc=1)
        verify("a container that somebody has stopped: reported, with whose it is and how to start this one", re.search(
            r"！ *VM +要处理的\n +这几位用户的容器停着，他们现在连不上。[\s\S]*docker compose up -d tp-gpu-user2 && [\s\S]*\n    │ two\n", out)
            and out.count("没有警告") == 3)
        for p in (*s.ends.pop(2), s.vm_ports.pop(2)):
            lab.stop(p)
        s.endpoint(2)
        verify("   it runs again: all is well", s.admin("check").count("没有警告") == 4)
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
        s.trust("gpu", sim.H)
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
        end = time.time() + 30
        while ((gpu / "change.json").exists() or not all(s.listening(x) for x in sim.DIRECT.values())) and time.time() < end:
            time.sleep(.5)
        verify("   when that is put right on the jump, it comes back by itself", time.time() < end)
        verify("   and setup has nothing left to do", "四台都装好了，没有要处理的地方" in s.admin("setup") and s.works("three"))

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
        record, first = s.conf / "before.json", []          # what the tool itself has put on record before it installed
        s.hook = lambda q: first.append(json.loads(record.read_text())) if record.exists() and not first else None
        installed(s)
        s.hook = None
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
        marks = dict(x.lstrip("/").split(" ", 1) for x in s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}",
                                                                   "tp-gpu-user1", "tp-gpu-user2")[1].splitlines())
        boot = (s.machines["vm"] / "proc/sys/kernel/random/boot_id").read_text().strip()
        record.write_text(json.dumps({**first[0], "vm": {"容器": {k: f"/{k} {v}" for k, v in marks.items()}, "开机": {"": boot}}}))
        out = s.admin("check", rc=1)
        verify("the VM is off: only the VM is reported, with where to look", re.search(
            r"✗ 登录不了 VM：连不到.*\n    改用原来的登录方式也不行：登录不了 VM：连不到.*\n    GPU 服务器登录得了的话.*：sudo virsh list --all\n    │ ", out)
            and out.count("没有警告") == 3 and "这台 Mac" not in out and "  ✗ VM 登录不了，没有和安装前的比对\n" in out)
        config = s.mac / "ssh_config"
        text = config.read_text()
        config.write_text(re.sub(r"(Host gpu-admin\n(?:  .*\n)*?  Port )\d+", rf"\g<1>{lab.free(sim.OUT)}", text))
        file = s.conf / "settings.json"
        file.write_text(json.dumps({**json.loads(file.read_text()), "sure": s.sure}))       # setup asked about this address once
        out = s.admin("check", rc=1)
        verify("   the same when the old way in is gone, as after the isolation", "改用原来的登录方式也不行：登录不了 GPU 服务器：连不到" in out
               and out.count("没有警告") == 3 and "这台 Mac" not in out)
        out = s.admin("setup", rc=1)
        verify("   setup still gets to the GPU server", re.search(r"✓ GPU 服务器 +登录、sudo", out) and "登录不了 VM" in out)
        s.stations["admin-vm"] = lab.launch("admin-vm", ["/usr/sbin/sshd", "-D", "-e", "-f", s.machines["vm"] / "sshd_admin"])
        out = s.admin("check")
        verify("   it is on again: all is well over the direct connection, which was never given up", out.count("没有警告") == 4
               and "和安装前记下的相同" in out)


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
        out = s.admin("setup", "--edit", "--check-only", answers=[*typed, SURE])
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
        again = s.admin("setup", answers=[SURE, START])
        verify("   stopped while it waited, it finds its way the next time, although the one it came by is gone", "9/11" not in out
               and "装好了" in again and "改用原来的登录方式" not in again and s.admin("check").count("没有警告") == 4)
        config.write_text(text)

        def killed():
            s.failing.clear()
            return 137

        def yes():
            s.failing["ss -Htnp"] = killed
            return "y"
        s.set(gpu_to=J2, claude_to=J2)
        s.rekey(J2)
        out = s.admin("setup", rc=1, answers=[START, (question, yes)])
        verify("   a look-up on the GPU server is killed just before that connection breaks: it is named, setup goes on to its end, and says at the end"
               " that something is not known, also with its exit code", re.search(
                   r"断开以前，GPU 服务器上有程序没有执行成功：\n +│ ss -Htnp state established（结束码 137，没有说明原因，状态未知）\n", out)
               and "装好了" in out and "\n做完了。但是途中有程序没有执行成功，上面列出来了：执行 check 再看一次。\n" in out)
        s.set(gpu_to=J2, claude_to=J2)
        s.rekey(J2)
        s.admin("setup", rc=3, answers=[START, (question, "n")])
        verify("   the administrator does not want it: nothing was changed on the Mac either",
               "route" not in json.loads((s.conf / "settings.json").read_text()))


def scenario_replaced():
    """Another machine is the jump now, at another address. The GPU server and the Claude server still have the old one on record, and it still
    runs: the administrator goes over it to the Claude server until all is done (section 8 of the guide)."""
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
        config, port = s.mac / "ssh_config", lab.free(old)
        (s.w / "former.keys").write_text((s.mac / "key.pub").read_text())
        (s.w / "former.conf").write_text(
            f"ListenAddress {old}\nPort {port}\nHostKey {s.w}/former-jump\nPidFile none\nUsePAM no\nUseDNS no\nPasswordAuthentication no\n"
            f"KbdInteractiveAuthentication no\nAuthorizedKeysFile {s.w}/former.keys\nForceCommand /bin/false\n")
        lab.launch("former", ["/usr/sbin/sshd", "-D", "-e", "-f", s.w / "former.conf"])
        with (s.mac / "known_hosts").open("a") as f:
            f.write(f"[{old}]:{port} {former}\n")
        config.write_text(config.read_text().replace("Host jump-admin\n", "Host jump2-admin\n"))
        first_options(s, "jump-admin", f"HostName {old}", f"Port {port}", f"User {sim.user}")
        s.set(gpu_to=old, claude_to=old, route="direct", installed="tp-r2.3.6")
        have = {**s.settings, "gpu_to": old, "claude_to": old}
        typed = [(rf"\[{re.escape(have[k])}\]：", {"jump": "jump2-admin", "gpu_to": J, "claude_to": J}.get(k, "")) for k in have if k != "vm"]
        out = s.admin("setup", "--edit", "--check-only", answers=[*typed, SURE])
        verify("another jump: the plan names what both servers have, and that they will change over", all(
            re.search(rf"\n  {x}\n    │ 原来的跳板机：127\.0\.0\.77:\d+\n", out) for x in
            ("GPU 服务器 +.*直连改接到现在这台跳板机（换了一台），到时另外确认；.*", "Claude 服务器 +换上跳板机的新设定码（换了一台）")))
        question = put(rf"改連到 {re.escape(J)}？ \[y/N\]：")
        out = s.admin("setup", rc=3, answers=[START, (question, "n")])
        now = json.loads((s.conf / "settings.json").read_text())
        verify("whether the GPU server goes over to it is the administrator's decision", "你选了不改接" in out and "9/11" not in out
               and s.state("gpu")["direct"]["jump"]["jump"] == old and now["jump"] == "jump2-admin")
        only = r"只在跳板机上撤销 three？\[y/N\]："
        out = s.admin("remove", "three", rc=1, answers=[(only, "y")])
        verify("   remove, while that is not finished: he still comes over the old jump, where nothing was taken from him; his container stays",
               "GPU 服务器的直连还接在另一台跳板机" in out and f"│ 它接着的：{old}:" in out and "马上到旧的那台跳板机" in out.split("只在跳板机上撤销")[0]
               and "2/2" not in out and s.ends[3][0].poll() is None)
        s.admin("remove", "three", rc=3, answers=[(only, "n")])
        out = s.admin("remove", "tree", rc=3, answers=[(r"也移除。\[y/N\]：", "n")])
        verify("   a name that is on neither of them is said to be on neither, since both were read", re.search(
            r"跳板机的记录和 VM 里都没有 tree。现在有：\n    │ .*three", out))
        good = config.read_text()
        first_options(s, "gpu-admin", f"Port {lab.free(G)}")        # the address in the office network leads nowhere any more
        out = s.admin("setup", rc=1, answers=[SURE])
        config.write_text(good)
        verify("   the GPU server is isolated by then: setup says how its alias has to be changed first", "登录不了 GPU 服务器：连不到" in out
               and "~/.ssh/config 里的 gpu-admin 要先改成经原来那台跳板机登录，写法见 README 第 6 节最后" in out)
        first_options(s, "gpu-admin", "ProxyJump jump-admin")
        first_options(s, "jump2-admin", f"Port {lab.free(J)}")
        out = s.admin("setup", rc=1, answers=[SURE])
        config.write_text(good)
        verify("   it goes over the old jump already, and only the new one does not answer: no such advice", "登录不了 跳板机：连不到" in out
               and "登录 GPU 服务器要经过跳板机，跳板机没有登录成" in out and "第 6 节最后" not in out)
        before = (s.w / "former.log").read_text().count("Accepted publickey")
        out = s.admin("setup", answers=[START, (question, "y")])
        verify("the same command goes on after that, with every alias as it was: the old jump is still the way to the Claude server",
               "装好了" in out and "工具分不出" not in out and (s.w / "former.log").read_text().count("Accepted publickey") > before)
        verify("setup does the rest", s.state("gpu")["direct"]["jump"]["hostkey"] == s.hostkey("jump")
               and s.state("claude")["site"] == joint.emitted(s.manage("jump", ["8", "y", ""]), "SITE"))
        bad = s.admin("check", rc=1)
        verify("   from then on it is not: check says which line of the SSH settings to change", bad.count("没有警告") == 3
               and "登录 Claude 服务器没有经过跳板机，没有登录" in bad and "把现在的跳转换成 ProxyJump jump2-admin" in bad)
        config.write_text(config.read_text().replace("ProxyJump jump-admin\n", "ProxyJump jump2-admin\n"))
        verify("   and names the colleagues that have to be registered on this jump", "现在这台跳板机没有登记的用户" in out and "\n    │ one、three、two\n" in out)
        code = joint.emitted(s.manage("user", ["3", ""], 3, person="three"), "USER")
        out = s.admin("add", answers=[("  > ", code), START])
        verify("a colleague who had a container before is registered again with the same key", "金钥也相同" in out
               and joint.codes(out, "ACCESS") and "由你决定" not in out)
        verify("   nothing is left to do for him; what is said about the old jump is for those who have just come over", re.search(
            r"\n +只是重新登记的（跳板机重装过、换过一台），或全新的用户，到这里就好了。现在才从旧的那台换过来的话：原来那台跳板机上还有 three 的登记，金钥没有换过的话", out))
        verify("   and works after the same command on the Claude server, without pasting anything",
               "完成" in s.manage("user", [], person="three") and s.works("three"))
        out = s.admin("check")
        verify("check: all is well; those who are not registered yet are named, not reported", out.count("没有警告") == 4 and "\n    │ one、two\n" in out)


def scenario_another_claude():
    """Another machine is the Claude server now, with another address (section 8 of the guide). The former one stays known to the tool."""
    with site() as s:
        installed(s)
        use(s, "three", s.admin("add", answers=[("  > ", usercode(s, "three")), START]))
        old_port, old_key = s.admin_port["claude"], s.hostkey("claude")
        there, out2 = "127.0.0.14", "127.0.0.13"            # where it is, and the address it is seen from
        s.new_claude(there, out2)
        out = s.admin("check", rc=1)
        verify("a machine without anything of the kit: check says so, and the others are checked", "Claude 服务器上没有角色包" in out and out.count("没有警告") == 3)
        s.manage("jump", ["10", f"{OUT},{out2}", "y", ""])          # by hand: while both are in use, the jump lets both in
        typed = [(rf"\[{re.escape(s.settings[k])}\]：", "") for k in ("jump", "claude", "gpu", "gpu_from")]
        rest = [(r"\]：", "")] * 4
        out = s.admin("setup", "--edit", answers=[*typed, ("Claude 服务器的出口 IP.*：", f"{OUT}，{out2}"), *rest, START])
        plan = out.split("开始？")[0]
        verify("only the new machine is set up, and everybody else goes on as before", plan.count("已经装好，只核对") == 3 and re.search(
            r"\n  Claude 服务器 +传送 .*的角色包；安装 /opt/tp-gpu\n", plan) and f"来源 {out2}，和设置相符" in plan and "装好了" in out and s.works("three")
            and s.state("claude")["site"] == joint.emitted(s.manage("jump", ["8", "y", ""]), "SITE"))
        have = json.loads((s.conf / "settings.json").read_text())
        verify("   both host keys are on record, the former one and the new one", have["claude_keys"] == [old_key, s.hostkey("claude")])
        code = joint.emitted(s.manage("user", ["three", ""], 3, person="three-there"), "USER")
        out = s.admin("add", answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        s.manage("user", [joint.emitted(out, "ACCESS")], person="three-there")
        verify("a colleague begins on the new machine, with a new key: the same container, and the former key is out",
               s.works("three-there") and not s.works("three") and s.events.count("created3") == 1)

        s.manage("jump", ["10", out2, "y", ""])                     # nobody uses the former one any more
        out = s.admin("setup", "--edit", answers=[*typed, ("Claude 服务器的出口 IP.*：", out2), *rest])
        verify("the former address is taken off, on the jump and in the settings: nothing else is changed", out.count("已经装好，只核对") == 4
               and "没有要处理的地方" in out and s.state("jump")["claude"] == out2)
        first_options(s, "former", f"HostName {C}", f"Port {old_port}")
        first_options(s, "gpu-admin", "ProxyJump former")
        s.down("admin")
        out = s.admin("check", rc=1)
        verify("a way over the former machine is refused as well: its host key is still known", f"登录 GPU 服务器会经过 Claude 服务器：former（{C}:{old_port}）" in out)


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
                ("says nothing", {"when": "begin", "wait": 15}, r"✗ Claude 服务器超过 \d+ 分钟没有回应，没有检查完"),
                ("always sends something, but does not get on", {"when": "begin", "drip": 40}, r"✗ Claude 服务器超过 \d+ 分钟还没有做完，已经断开"),
                ("does the same right after the login", {"when": "uid", "drip": 20}, r"✗ Claude 服务器超过 \d+ 分钟还没有做完，已经断开")):
            (s.w / "claude.trick").write_text(json.dumps(trick))
            out = s.admin("check", rc=1)
            verify(f"a server that {what} holds up the check for a while only, and is named", re.search(said, out) and out.count("没有警告") == 3
                   and ("    …Claude 服务器还在执行\n" in out) == (trick["when"] == "begin"))
            s.settle(60)
        (s.w / "vm.trick").write_text(json.dumps({"when": "check-containers.py", "wait": 15}))
        out = s.admin("check", rc=1)
        verify("a check that a machine also makes by itself once a minute does not come to an end: the one that hangs is named", re.search(
            r"✗ VM 超过 \d+ 分钟没有回应，没有检查完\n +│ python3 -I \S+/check-containers.py（没有执行完，状态未知）\n +VM 这次没有检查完，状态未知\n", out)
            and out.count("没有警告") == 3)
        s.settle(60)
        s.says = {"tp-vm-check.py": [(1, "✗ virsh timed out\n")]}
        (s.w / "gpu.trick").write_text(json.dumps({"when": "--all", "wait": 15}))
        out = s.admin("check", rc=1)
        verify("   the same with a command that is not the kit's, after a check that had found something: both are named", re.search(
            r"✗ GPU 服务器超过 \d+ 分钟没有回应，没有检查完\n +│ python3 -I \S+/tp-vm-check.py guard（结束码 1，✗ virsh timed out）\n"
            r" +│ virsh -c qemu:///system list --all（没有执行完，状态未知）\n +GPU 服务器这次没有检查完，状态未知\n", out) and out.count("没有警告") == 3)
        s.settle(60)
        began = time.time()
        with (s.machines["claude"] / "run/tp-gpu-setup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = s.admin("check", rc=1)
        verify("so does one where another script of the kit is at work all the time", "另一个设定脚本还开着，这次没有检查，状态未知" in out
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


# ---- what the independent review of R2.4.0 found, each with the way it happened ----

def scenario_paths():
    """Which machines a login goes over: read from the SSH settings alone, the way OpenSSH itself reads them."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        d = Path(d)
        key = {k: lab.key(d / k) for k in ("claude", "jump", "gpu", "hop", "former")}
        base = f"""
Host jump-admin
  HostName 192.0.2.10
Host claude-admin
  HostName claude.example.net
Host gpu-admin
  HostName 100.64.9.4
Host hop
  HostName 203.0.113.50
Host *
  User admin
  UserKnownHostsFile {d}/known
  GlobalKnownHostsFile none
"""
        noted = [f"192.0.2.10 {key['jump']}", f"claude.example.net {key['claude']}", f"100.64.9.4 {key['gpu']}", f"203.0.113.50 {key['hop']}",
                 f"[2001:db8::5]:2222 {key['hop']}"]
        now = {"jump": "jump-admin", "claude": "claude-admin", "gpu": "gpu-admin", "claude_from": "198.51.100.7,198.51.100.16/28"}

        def before(config="", known=(), old=None, **more):
            """The tool before any login, with these SSH settings and these host keys on record."""
            (d / "config").write_text(config + base)
            (d / "known").write_text("\n".join([*noted, *known]) + "\n")
            site, s = object.__new__(tool.Site), {**now, **more}
            site.s, site.all, site.config, site.since = s, [s, *([old] if old else [])], ["-F", str(d / "config")], set()
            return site

        def look(config="", known=(), target="gpu-admin", old=None, **more):
            """([over the Claude server], [cannot be told])"""
            return before(config, known, old, **more).path(target)[1:]

        def gpu(line):
            return f"Host gpu-admin\n  {line}\n"
        clear = ([], [])
        verify("a login without a stop on the way, to an address nobody else has", look() == clear and look(target="jump-admin") == clear
               and look(gpu("ProxyJump none")) == clear)
        verify("   over the jump: by its alias, its address, and another name whose host key is the jump's", all(look(gpu(x), [
            f"203.0.113.10 {key['jump']}"]) == clear for x in ("ProxyJump jump-admin", "ProxyJump ops@192.0.2.10", "ProxyJump 203.0.113.10")))
        verify("   over another machine: the administrator is asked, whatever is on record about it", all(look(gpu("ProxyJump hop"), x) == (
            [], ["gpu-admin：hop（203.0.113.50:22）"]) for x in ([], [f"203.0.113.50 {key['former']}"]))
            and look(gpu("ProxyJump jump-admin,ops@[2001:db8::5]:2222")) == ([], ["gpu-admin：2001:db8::5（2001:db8::5:2222）"]))
        verify("   nor is a stop taken for the jump whose host key ssh does not check", look(
            gpu("ProxyJump 203.0.113.10") + "Host 203.0.113.10\n  StrictHostKeyChecking no\n", [f"203.0.113.10 {key['jump']}"]) == (
                [], ["gpu-admin：203.0.113.10（203.0.113.10:22）"]))
        over = {"its alias": "ProxyJump claude-admin", "its name, with an account and a port": "ProxyJump ops@claude.example.net:2222",
                "its address": "ProxyJump 198.51.100.7", "an address of its network": "ProxyJump 198.51.100.20",
                "the first of two": "ProxyJump claude-admin,hop", "the second of two": "ProxyJump hop,claude-admin",
                "ProxyCommand with -W": f"ProxyCommand ssh -F {d}/config -W %h:%p claude-admin",
                "   the same after exec, in quotes": f"ProxyCommand exec ssh -F {d}/config -W '[%h]:%p' \"claude-admin\"",
                "   with the path of the program and its own -J": f"ProxyCommand /usr/bin/ssh -F{d}/config -q -J claude-admin hop -W %h:%p",
                "ProxyCommand with a program that runs there": f"ProxyCommand ssh -F {d}/config claude-admin nc %h %p",
                "   and options after the name": f"ProxyCommand ssh claude-admin -F {d}/config -p 22 nc -w 5 %h %p 2>/dev/null",
                "   its address, without any settings": "ProxyCommand ssh -F none -W %h:%p ops@198.51.100.7"}
        for what, line in over.items():
            verify(f"over the Claude server, by {what.strip()}", look(gpu(line))[0])
        verify("over the Claude server, two stops further on", look(gpu("ProxyJump hop") + "Host hop\n  ProxyJump claude-admin\n")[0]
               and look(gpu("ProxyJump one") + "Host one\n  HostName 203.0.113.51\n"
                        f"  ProxyCommand ssh -F {d}/config -W %h:%p two\nHost two\n  HostName 203.0.113.52\n  ProxyJump claude-admin\n")[0])
        verify("   by another name and address of it, whose host key is on the Mac's record", look(
            gpu("ProxyJump 203.0.113.77"), [f"203.0.113.77 {key['claude']}"])[0] and look(
            gpu("ProxyJump x") + "Host x\n  HostName 10.1.2.3\n  Port 2200\n  HostKeyAlias inside\n", [f"inside {key['claude']}"])[0])
        verify("   by the one that was the Claude server before: its host key stays on record", look(
            gpu("ProxyJump 203.0.113.60"), [f"203.0.113.60 {key['former']}"], claude_keys=[key["former"]])[0]
            and look(gpu("ProxyJump 203.0.113.60"), [f"203.0.113.60 {key['former']}"]) == ([], ["gpu-admin：203.0.113.60（203.0.113.60:22）"]))
        verify("   by the one in the settings that are in use, when new ones are typed", look(
            gpu("ProxyJump 203.0.113.61"), old={**now, "claude": "former", "claude_from": "203.0.113.61"})[0])
        verify("   the same for the way to the jump, over which everything goes", look("Host jump-admin\n  ProxyJump claude-admin\n", target="jump-admin")[0]
               and look(gpu("ProxyJump jump-admin") + "Host jump-admin\n  ProxyJump claude-admin\n")[0])
        shared = gpu("ProxyJump 198.51.100.7:2200")
        verify("another machine at the Claude server's address: its own host key says so, but not where the port leads to", look(shared)[0]
               and look(shared, [f"[198.51.100.7]:2200 {key['hop']}"]) == ([], ["gpu-admin：198.51.100.7:2200，地址和 Claude 服务器相同"])
               and look(shared + "Host 198.51.100.7\n  StrictHostKeyChecking no\n", [f"[198.51.100.7]:2200 {key['hop']}"])[0])
        for what, config, said in (
                ("a port of the Mac itself", gpu("HostName 127.0.0.1\n  Port 2201"), "这台 Mac 上的 127.0.0.1:2201"),
                ("a port of a machine on the way", gpu("HostName localhost\n  Port 2201\n  ProxyJump hop"), "hop 上的 localhost:2201"),
                ("a port of the jump that is not the direct connection", gpu("HostName 127.0.0.1\n  Port 26222\n  ProxyJump jump-admin"),
                 "jump-admin 上的 127.0.0.1:26222"),
                ("the port of the direct connection, but on another machine", gpu("HostName 127.0.0.1\n  Port 26022\n  ProxyJump hop"),
                 "hop 上的 127.0.0.1:26022"),
                ("a program", gpu("ProxyCommand nc -X 5 -x 127.0.0.1:1080 %h %p"), "ProxyCommand nc -X 5 -x 127.0.0.1:1080 %h %p"),
                ("a program that has ssh only as one of its words", gpu("ProxyCommand cloudflared access ssh --hostname %h"),
                 "ProxyCommand cloudflared access ssh --hostname %h"),
                ("ssh to another machine that then goes on", gpu(f"ProxyCommand ssh -F {d}/config hop nc %h %p"),
                 f"ProxyCommand ssh -F {d}/config hop nc %h %p"),
                ("ssh to another target than the one that is logged in to", gpu(f"ProxyCommand ssh -F {d}/config -W 192.0.2.99:22 hop"),
                 f"ProxyCommand ssh -F {d}/config -W 192.0.2.99:22 hop")):
            bad, unsure = look(config)
            verify(f"what cannot be told is said, not taken for good: {what}", not bad and unsure[-1] == f"gpu-admin：{said}"
                   and unsure[:-1] == [f"gpu-admin：hop（203.0.113.50:22）"] * ("hop" in config))
        verify("the direct connection, by hand: the port of the jump that leads to the GPU server", look(
            gpu("HostName 127.0.0.1\n  Port 26022\n  ProxyJump jump-admin")) == clear)

        def refused(config, target="claude", known=(), **more):
            """Why the tool does not log in there; nothing when it would."""
            try:
                before(config, known, **more).clear(SimpleNamespace(key=target, name=tool.NAMES[target], target=f"{target}-admin"))
            except tool.Halt as e:
                return f"{e}\n{e.said}"
            return ""

        def claude(line):
            return f"Host claude-admin\n  {line}\n"
        verify("the Claude server itself is only logged in to over the jump: it keeps a record of where every login comes from", all(
            refused(claude(x), known=[f"203.0.113.10 {key['jump']}"]) == "" for x in (
                "ProxyJump jump-admin", "ProxyJump 192.0.2.10", "ProxyJump 203.0.113.10", "ProxyJump hop,jump-admin",
                f"ProxyCommand ssh -F {d}/config -W %h:%p jump-admin")))
        for what, config in (("directly", ""), ("over another machine", claude("ProxyJump hop")),
                             ("over another machine after the jump", claude("ProxyJump jump-admin,hop")),
                             ("over the GPU server", claude("ProxyJump gpu-admin")), ("by a program", claude("ProxyCommand nc %h %p"))):
            verify(f"   not {what}: said, with the line that is missing", "登录 Claude 服务器没有经过跳板机，没有登录" in refused(config)
                   and ("加一行" if what == "directly" else "把现在的跳转换成") + " ProxyJump jump-admin" in refused(config)
                   and "要对跳板机开放 SSH 端口" in refused(config))
        verify("a way that was not confirmed is not used, a confirmed one is", "先执行 setup，确认它不经过 Claude 服务器\ngpu-admin：hop（203.0.113.50:22）" in
               refused(gpu("ProxyJump hop"), "gpu") and refused(gpu("ProxyJump hop"), "gpu", sure=["gpu-admin：hop（203.0.113.50:22）"]) == ""
               and "会经过 Claude 服务器：claude-admin（claude.example.net:22），没有登录" in refused(gpu("ProxyJump claude-admin"), "gpu", sure=[
                   "gpu-admin：claude-admin（claude.example.net:22）"]))
        itself = "gpu-admin（203.0.113.88:22）和 Claude 服务器的 SSH 主机金钥或地址相同，没有登录"
        verify("the machine itself has the Claude server's host key, as one made from the same image has: that is said, not that the way is wrong",
               itself in refused(gpu("HostName 203.0.113.88"), "gpu", [f"203.0.113.88 {key['claude']}"])
               and "会经过 Claude 服务器" in refused(gpu("HostName 203.0.113.88\n  ProxyJump claude-admin"), "gpu", [f"203.0.113.88 {key['claude']}"]))
        for what, line in (("in a shell", "sh -c 'ssh -W %h:%p hop'"), ("with its path, in a shell", 'bash -c "exec /usr/bin/ssh -W %h:%p hop"'),
                           ("in a branch of a condition", "sh -c 'if nc -z %h %p; then nc %h %p; else ssh -W %h:%p hop; fi'"),
                           ("one or the other", "ssh hop nc %h %p || ssh claude-admin nc %h %p"), ("behind env", "/usr/bin/env ssh -W %h:%p hop"),
                           ("behind programs with options", "sudo -u nobody nice -n 5 ssh hop nc %h %p"),
                           ("behind one that types the password", "sshpass -f /tmp/x ssh hop nc %h %p"), ("behind a proxy", "proxychains4 -q ssh hop nc %h %p"),
                           ("in a session of its own", "setsid ssh -W %h:%p hop"), ("behind a tool from Homebrew", "gtimeout 10 ssh -W %h:%p hop"),
                           ("behind a program that ends its own options", "op run -- ssh -W %h:%p hop"),
                           ("behind a redirection", "2>/dev/null ssh hop nc %h %p"), ("looked up", "$(which ssh) -W %h:%p hop"),
                           ("by itself, with a variable", "ssh -W %h:%p $HOP"),
                           ("by itself, with a file for its messages", "ssh -W %h:%p hop 2>>/tmp/x"),
                           ("by itself, with a command in quotes", "ssh hop 'nc %h %p 2>/dev/null'")):
            verify(f"ssh in a ProxyCommand, {what}: nobody could tell later where it leads to, so it is not even asked about",
                   f"跟不出它经过哪里（写在别的命令里，或用了 $、>、& 这类字符）。改用 ProxyJump。现在写的是：{line}\n" in refused(gpu("ProxyCommand " + line), "gpu"))
        verify("   ssh as a mere word of another program is no such thing: the administrator is asked, once", all(
            look(gpu("ProxyCommand " + x)) == ([], ["gpu-admin：ProxyCommand " + x]) for x in (
                "tsh --proxy=tsh.example.net ssh %h", '"/opt/homebrew/bin/coder" ssh --stdio %h', "/opt/ssh-proxy ssh %h", "gcloud compute ssh hop -- -W %h:%p",
                "exec cloudflared access ssh --hostname %h", "env TUNNEL_ID=x cloudflared access ssh --hostname %h", "caffeinate -i tsh proxy ssh %h",
                "sh -c 'exec cloudflared access ssh --hostname %h 2>/tmp/ssh'", "nc %h %p #\u3000ssh", "nc\u00a0%h '%p\u3000'",
                "sh -c \"aws ssm start-session --target %h --parameters 'portNumber=%p'\"")))
        (d / "asks").write_text("Host hop\n  PreferredAuthentications password,keyboard-interactive\n  PasswordAuthentication yes\n"
                                "  KbdInteractiveAuthentication yes\n" + base)
        (d / "ours").write_text(tool.OURS.format(d / "asks"))
        verify("whatever the administrator's settings say, only keys are used, on the way as well: no server can ask for anything on the terminal", all(
            c["preferredauthentications"] == ["publickey"] and c["passwordauthentication"] == c["kbdinteractiveauthentication"] == ["no"]
            for c in (tool.resolve("hop", ["-F", str(d / "ours")]), tool.resolve([*tool.OPTIONS, "hop"], ["-F", str(d / "asks")]))))
        for what, config in (("a loop", gpu("ProxyJump hop") + "Host hop\n  ProxyJump gpu-admin\n"), ("an option ssh does not know", gpu("NoSuchOption yes"))):
            try:
                look(config)
                said = ""
            except tool.UNCLEAR as e:
                said = str(e)
            verify(f"settings that cannot be read: {what}", said)

        def real():
            """The machines the real ssh tries to connect to. None of them exists: it ends at the first."""
            r = sp.run(["/usr/bin/ssh", "-F", d / "config", "-v", "-oConnectTimeout=1", "-oBatchMode=yes", "gpu-admin"], stdin=sp.DEVNULL,
                       capture_output=True, text=True)
            return re.findall(r"debug1: Connecting to (\S+) (?:\[\S+\] )?port (\d+)", r.stderr)
        for line, first_stop in (("ProxyJump 127.0.0.41:41,127.0.0.42:42", ("127.0.0.41", "41")), ("ProxyJump 127.0.0.42:42", ("127.0.0.42", "42")),
                                 ("ProxyCommand ssh -F none -v -J 127.0.0.43:43 -W %h:%p 127.0.0.44", ("127.0.0.43", "43"))):
            (d / "config").write_text(gpu(line) + base)
            steps = [(c["hostname"][0], c["port"][0]) for _, c in tool.way(["-F", str(d / "config"), "gpu-admin"])]
            verify(f"the first machine OpenSSH really connects to is the first of the list: {line}", real() == [first_stop] == steps[:1]
                   and steps[-1] == ("100.64.9.4", "22"))


def logins(s, role):
    """How often somebody has logged in as the administrator there."""
    return (s.w / f"admin-{role}.log").read_text().count("Accepted publickey")


def over_claude(s):
    return logins(s, "claude")


def first_options(s, alias, *lines):
    """These options for one alias, before all the others in the administrator's ~/.ssh/config."""
    f = s.mac / "ssh_config"
    f.write_text(f"Host {alias}\n" + "".join(f"  {x}\n" for x in lines) + f.read_text())


def scenario_routes():
    """No connection to the GPU server or the VM goes over the Claude server, and settings that did not pass are not used."""
    with site() as s:
        installed(s)
        config, file, new = s.mac / "ssh_config", s.conf / "settings.json", s.conf / "settings-new.json"
        plain, good = config.read_text(), file.read_text()
        bad = plain[plain.index("Host gpu-admin\n"):].split("Host ")[1].replace("gpu-admin\n", "gpu-other\n  ProxyJump claude-admin\n", 1)
        config.write_text(f"Host {bad}" + plain)
        keep = [(rf"\[{re.escape(str(s.settings[k]))}\]：", "") for k in tuple(s.settings)[4:]]
        typed = [(r"\[jump-admin\]：", ""), (r"\[claude-admin\]：", ""), (r"\[gpu-admin\]：", "gpu-other"), *keep]
        before = over_claude(s)
        out = s.admin("setup", "--edit", rc=1, answers=typed)
        verify("typed settings that lead over the Claude server: nobody is logged in to at all", "登录 GPU 服务器会经过 Claude 服务器" in out
               and "还没有登录任何服务器" in out and over_claude(s) == before)
        verify("   they are not used by any other command, and the tool says so", file.read_text() == good
               and "这次填的设置还没有生效，其他命令照旧用原来的" in out and json.loads(new.read_text())["gpu"] == "gpu-other")
        s.down("admin")
        before = over_claude(s)
        out = s.admin("check", rc=1)
        verify("   the direct connection is gone, and check goes back to the login that passed: the Claude server is only logged in to for itself",
               "改用原来的登录方式" in out and "这次用的是原来的" in out and re.search(r"✓ *VM +没有警告", out) and over_claude(s) == before + 1)
        code = usercode(s, "three")
        before = over_claude(s)
        out = s.admin("add", answers=[("  > ", code), START])
        verify("   the same when a user is added", joint.codes(out, "ACCESS") and over_claude(s) == before)
        s.link("restart", "admin")
        out = s.admin("setup", rc=1)
        verify("   setup goes on with what was typed, and does not ask again", "（还没有生效，现在是 gpu-admin）" in out and "登录 GPU 服务器会经过 Claude 服务器" in out)
        new.unlink()
        verify("   without the file all is as before", s.admin("check").count("没有警告") == 4 and "还没有生效" not in s.admin("setup"))

        config.write_text(f"Host {bad}".replace("  ProxyJump claude-admin\n", "") + plain)
        s.set(route="direct", installed="tp-r2.3.5", sure=[*s.sure, s.sure[1].replace("gpu-admin", "gpu-other", 1)])
        good = file.read_text()
        out = s.admin("setup", "--edit", rc=3, answers=[*typed, (START[0], "n")])
        verify("settings that pass, but the administrator does not begin: they are not used either", "预检" in out and file.read_text() == good
               and "没有开始，没有改任何东西。这次填的设置还没有生效" in out)
        out = s.admin("setup", "--check-only")
        verify("   nor after setup --check-only", file.read_text() == good and "预检通过，没有改任何东西。这次填的设置还没有生效" in out)
        out = s.admin("setup", answers=[START])
        verify("   and they are from the moment the installation begins", json.loads(file.read_text())["gpu"] == "gpu-other" and not new.exists()
               and "装好了" in out)
        s.set(route="direct", installed="tp-r2.3.6")
        good = file.read_text()

        # the administrator's ~/.ssh/config is changed later, and the direct connection fails
        for what, line in (("ProxyJump", "ProxyJump claude-admin"), ("ProxyCommand", f"ProxyCommand ssh -F {config} claude-admin nc %h %p")):
            config.write_text(plain)
            first_options(s, "gpu-admin", line)
            s.down("admin")
            before = over_claude(s)
            out = s.admin("check", rc=1)
            verify(f"later the way back leads over the Claude server ({what}): that connection is not made", "改用原来的登录方式也不行" in out
                   and "登录 GPU 服务器会经过 Claude 服务器" in out and out.count("没有警告") == 1 and over_claude(s) == before + 1)
            state = trees(s)
            before = over_claude(s)
            out = s.admin("add", rc=1, answers=[("  > ", usercode(s, "four"))])
            verify("   nor to add a user, and nothing is changed", "会经过 Claude 服务器" in out and over_claude(s) == before and "1/3" not in out
                   and difference(state, trees(s)) == {})
            s.link("restart", "admin")
        out = s.admin("setup", rc=1)
        verify("   setup says so even while the direct connection is up: the way back has to be there too", "还没有登录任何服务器" in out)
        config.write_text(plain)
        first_options(s, "gpu-admin", "ProxyCommand ssh -F none somewhere nc %h %p")
        s.down("admin")
        out = s.admin("check", rc=1)
        verify("   one that cannot be judged is not made either, and shown", "看不出登录 GPU 服务器会经过哪里，没有登录。先执行 setup" in out
               and "    │ gpu-admin：ProxyCommand ssh -F none somewhere nc %h %p\n" in out)
        s.link("restart", "admin")
        config.write_text(plain)

        # a machine on the way that nobody knows to be the Claude server: another address of it. The administrator says wrongly that it is not
        other, d = "127.0.0.12", s.machines["claude"]
        (d / "sshd_admin").write_text(f"ListenAddress {other}\n" + (d / "sshd_admin").read_text())
        lab.stop(s.stations["admin-claude"])
        s.stations["admin-claude"] = lab.launch("admin-claude", ["/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd_admin"])
        port = s.admin_port["claude"]
        with (s.mac / "known_hosts").open("a") as f:
            f.write(f"[{other}]:{port} {lab.key(s.w / 'not-the-one')}\n")
        first_options(s, "hop", f"HostName {other}", f"Port {port}", f"User {sim.user}")
        first_options(s, "jump-admin", "ProxyJump hop")
        before = logins(s, "jump"), over_claude(s)
        out = s.admin("check", rc=1)
        verify("a way that cannot be judged and was never confirmed: no login to the jump, nor to the Claude server over it; the GPU server is"
               " reached as before", out.count("看不出登录跳板机会经过哪里，没有登录。先执行 setup") == 3 and "改用原来的登录方式" in out
               and "登录 Claude 服务器要经过跳板机，跳板机没有登录成" in out and out.count("没有警告") == 2
               and (logins(s, "jump"), over_claude(s)) == before)
        hops = [f"jump-admin：这台 Mac 上的 {other}:{port}", f"jump-admin：hop 上的 {J}:{s.admin_port['jump']}"]
        no = (SURE[0], "n")
        out = s.admin("setup", rc=1, answers=[no])
        verify("   setup asks about it before any login, and stops when the administrator has not looked into it", all(f"\n    │ {x}\n" in out for x in hops)
               and "先查明上面这几段经过哪里" in out and "还没有登录任何服务器" in out and file.read_text() == good
               and (logins(s, "jump"), over_claude(s)) == before)
        out = s.admin("setup", rc=1, answers=[SURE])
        verify("   the host key of that machine is another one than the Mac has on record: said, with which machine it is", re.search(
            rf"✗ 跳板机的主机金钥和这台 Mac 记录的不同，没有登录[\s\S]*│ .*\[{re.escape(other)}\]:{port} has changed", out)
            and (logins(s, "jump"), over_claude(s)) == before)
        verify("   what was confirmed is not asked again, by no command", json.loads(file.read_text())["sure"][-2:] == hops
               and "看不出登录跳板机" not in s.admin("check", rc=1) and "工具分不出" not in s.admin("setup", rc=1))
        first_options(s, "hop", "HostKeyAlias somewhere", "StrictHostKeyChecking no")
        with (s.mac / "known_hosts").open("a") as f:
            f.write(f"somewhere {lab.key(s.w / 'also-not-the-one')}\n")
        before = logins(s, "jump"), over_claude(s)
        out = s.admin("check", rc=1)
        verify("   the tool's own login checks the host key of every stop, also of one that the administrator's settings do not check",
               "跳板机的主机金钥和这台 Mac 记录的不同" in out and (logins(s, "jump"), over_claude(s)) == before)
        config.write_text(plain)
        script = s.mac / "way.sh"                                   # nobody sees from outside what it does
        script.write_text(f"#!/bin/sh\nexec ssh -F none -i {s.mac}/key -oStrictHostKeyChecking=no -oUserKnownHostsFile=/dev/null -W $1:$2 -p {port} {other}\n")
        script.chmod(0o755)
        first_options(s, "jump-admin", f"ProxyCommand {script} %h %p")
        out = s.admin("setup", rc=1, answers=[SURE])
        verify("   confirmed wrongly: the jump sees where the connection comes from. It is not used, and nothing goes over it", re.search(
            rf"✗ 登录跳板机的连接，是从 Claude 服务器的 IP（{re.escape(OUT)}）过去的，没有用它", out)
            and "登录 Claude 服务器要经过跳板机，跳板机没有登录成" in out and "sudo" not in out[:out.index("✗")])
        out = s.admin("check", rc=1)
        verify("   nor by check: the GPU server is reached the way it was before the direct connection", "改用原来的登录方式" in out
               and out.count("没有警告") == 2 and out.count("是从 Claude 服务器的 IP") == 3)
        config.write_text(plain)
        file.write_text(good)
        verify("all is well again", s.admin("check").count("没有警告") == 4)

        # the aliases lead to a site that is set up in the same way, but is not the same one
        code, state = usercode(s, "four"), trees(s)
        own = (s.conf / "known_hosts").read_text()
        (s.conf / "known_hosts").write_text(re.sub("(?m)^tp-gpu-vm .*$", "tp-gpu-vm " + lab.key(s.w / "stranger"), own))
        s.set()
        for args, answers in ((["add"], [("  > ", code)]), (["remove", "three"], [(r"只在跳板机上撤销 three？\[y/N\]：", "n")])):
            out = s.admin(*args, rc=1 if args == ["add"] else 3, answers=answers)
            verify(f"{args[0]}: a VM that is not the one from the installation is not touched, although it has the same pack",
                   "登录到的 VM，不是 setup 时核对过的那一个" in out and difference(state, trees(s)) == {})
        (s.conf / "known_hosts").write_text(own)
        sp.run(["ssh-keygen", "-q", "-H", "-f", s.conf / "known_hosts"], check=True, capture_output=True)       # as ssh does with HashKnownHosts yes
        (s.conf / "known_hosts.old").unlink()
        out = s.admin("remove", "three", rc=3, answers=[(r"\n移除 three？\[y/N\]：", "n")])
        verify("   the one from the installation is recognised, also when ssh has hashed the names on the tool's record",
               "tp-gpu-vm" not in (s.conf / "known_hosts").read_text() and "tp-gpu-user3（执行中）" in out)
        (s.conf / "known_hosts").write_text(own)
        real = s.hostkey("gpu")
        s.rekey(role="gpu")
        s.trust("gpu", sim.H)
        state = trees(s)
        out = s.admin("add", rc=1, answers=[("  > ", code)])
        verify("add: neither is a GPU server that is not the one registered on the jump", "跳板机登记的 GPU 服务器，不是现在登录到的这一台" in out
               and difference(state, trees(s)) == {} and s.hostkey("gpu") != real)


def scenario_borrowed():
    """A shared connection of the administrator's own ssh, opened when the settings still led over the Claude server, is not used."""
    with site() as s:
        config, sock = s.mac / "ssh_config", s.mac / "cm"
        plain = config.read_text()
        shared = f"Host *\n  ControlMaster auto\n  ControlPath {sock}-%n\n  ControlPersist 10m\n"
        config.write_text("Host claude-admin\n  ProxyJump none\nHost jump-admin\n  ProxyJump claude-admin\n" + plain + shared)
        r = lab.run(["/usr/bin/ssh", "-F", config, "jump-admin", "echo in $SIM_ROLE"], check=False)

        def alive(name):
            return lab.run(["/usr/bin/ssh", "-F", "none", "-O", "check", "-S", f"{sock}-{name}", "x"], check=False).returncode == 0
        verify("by hand, as it was before: the way to the jump over the Claude server stays open", r.stdout == "in jump\n" and alive("jump-admin"))

        # the settings are put right, and that connection is still there
        config.write_text("Host gpu-admin\n  ProxyJump jump-admin\n" + plain + shared)
        s.set()
        sure, before = s.sure, (logins(s, "jump"), over_claude(s))
        out = s.admin("setup", "--check-only")
        verify("the tool makes every connection anew: the jump sees three logins, its own and those of the two servers behind it, all from the Mac",
               "预检通过" in out and (logins(s, "jump"), over_claude(s)) == (before[0] + 3, before[1] + 1) and alive("jump-admin")
               and set(re.findall(r"Accepted publickey for \S+ from (\S+)", (s.w / "admin-jump.log").read_text())[-3:]) == {M})

        # the same with a ProxyCommand of the administrator's own: that ssh reads the administrator's own settings, and would use it
        config.write_text(f"Host gpu-admin\n  ProxyCommand ssh -F {config} -W %h:%p jump-admin\n" + plain + shared)
        s.set(sure=sure)
        before = logins(s, "jump")
        out = s.admin("setup", "--check-only", rc=1)
        by_hand = f"ssh -F none -O exit -S {sock}-jump-admin x"
        verify("   a way that would use it is not used: said before any login, with the command that ends it", "登录 GPU 服务器会借用已经开着的共用连接" in out
               and f"\n    {by_hand}\n" in out and "还没有登录任何服务器" in out and logins(s, "jump") == before)
        lab.run(["/usr/bin/ssh", *by_hand.split()[1:]], check=False)
        verify("   which works", not alive("jump-admin"))
        out = s.admin("setup", "--check-only")
        verify("   and then the way is open, over a connection that was made in this run", "预检通过" in out)
        for x in s.mac.glob("cm-*"):
            sp.run(["/usr/bin/ssh", "-F", "none", "-O", "exit", "-S", x, "x"], capture_output=True)

        # a machine on the way that does not take the key, and offers a password instead
        there = "127.0.0.15"
        port, key = lab.free(there), lab.key(s.w / "asks")
        (s.w / "asks.conf").write_text(f"ListenAddress {there}\nPort {port}\nHostKey {s.w}/asks\nPidFile none\nUsePAM no\nUseDNS no\n"
                                       "PasswordAuthentication yes\nKbdInteractiveAuthentication no\nAuthorizedKeysFile none\n")
        lab.launch("asks", ["/usr/sbin/sshd", "-D", "-e", "-f", s.w / "asks.conf"])
        with (s.mac / "known_hosts").open("a") as f:
            f.write(f"[{there}]:{port} {key}\n")
        config.write_text(plain)
        first_options(s, "asks", f"HostName {there}", f"Port {port}", f"User {sim.user}")
        first_options(s, "gpu-admin", "ProxyJump asks")
        s.set(sure=sure)
        out = s.admin("setup", "--check-only", rc=1, answers=[SURE], always=[("password: ", "not-this-one")])
        verify("a machine on the way that wants a password: it cannot ask for one on this terminal, and the reason is said", "password: " not in out
               and "登录不了 GPU 服务器：金钥或账号不对" in out)
        mine = lab.free("127.0.0.1")
        config.write_text(plain)
        lab.launch("by-hand", ["/usr/bin/ssh", "-F", config, "-N", "-L", f"{mine}:{sim.H}:{s.admin_port['gpu']}", "jump-admin"])
        time.sleep(2)
        first_options(s, "gpu-admin", "HostName 127.0.0.1", f"Port {mine}", "HostKeyAlias gpu-server")
        with (s.mac / "known_hosts").open("a") as f:
            f.write(f"gpu-server {s.hostkey('gpu')}\n")
        s.set(sure=sure)
        out = s.admin("setup", "--check-only", answers=[SURE])
        verify("   the way out in the guide: a port of the Mac that the administrator has forwarded over it by hand", "预检通过" in out
               and f"gpu-admin：127.0.0.1:{mine}，地址和 Claude 服务器相同" in out)       # so it is on this bench; else: a port of this Mac


def session(s, conf, *more):
    """A connection of a colleague that stays open and answers every line."""
    return s.talk(["/usr/bin/ssh", "-F", conf, *more, "tp-gpu"])


def scenario_revoked():
    """remove: the container is only touched when the jump has confirmed that the colleague is out."""
    with site() as s:
        installed(s)
        codes = {name: usercode(s, name) for name in ("three", "four")}
        for name in codes:
            use(s, name, s.admin("add", answers=[("  > ", codes[name]), START]))
        jump, here = (lambda: s.state("jump")["users"]), s.machines["jump"]
        other = session(s, s.w / "home-four/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no")
        his = session(s, s.w / "home-three/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no")

        def running(n):
            return n in s.ends and s.ends[n][0].poll() is None

        def stopped(name, n, *said, answers=(), rc=1, first=rf"移除 \w+？\[y/N\]："):
            """The jump did not say that he is out: the container goes on, and nothing in the VM is changed."""
            before = trees(s, "vm")
            out = s.admin("remove", name, rc=rc, answers=[(first, "y"), *answers])
            if not all(x in out for x in said):
                print(joint.safe(out))
            return all(x in out for x in said) and running(n) and difference(before, trees(s, "vm")) == {} and "2/2" not in out
        s.failing["systemctl stop tp-entry@"] = lambda: None
        verify("the jump could not close his entry: setup of the VM and his container stay as they are", stopped(
            "three", 3, "上的脚本没有做完", "还没有确认 three 完全撤销了，VM 上的容器没有动"))
        out = s.admin("check", rc=1)
        verify("   check names him, and what to do", re.search(r"three：移除到一半。再执行一次 remove\n", out))
        s.failing.clear()
        out = s.admin("remove", "three", answers=[(r"移除 three？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("   once that works the same command goes on, and removes the container too", "已完全移除" in out and not running(3) and "three" not in jump()
               and s.ends_soon(his))
        verify("   the other colleague was not interrupted by any of this", s.answers(other) and running(4))

        # "two" still comes from the old jump: on this one he is not registered
        s.failing["systemctl list-units"] = lambda: None
        verify("he is not registered on this jump, but it could not look for what was left of him: the same", stopped(
            "two", 2, "沒有查完有沒有以前留下的入口和登入", "跳板机没有确认 two 完全撤销了，VM 上的容器没有动"))
        s.failing.clear()
        # its script says nothing when it cannot read with which keys the open logins were made
        s.failing["journalctl -b"] = lambda: 1
        typed = r"名称没有打错？选 y，.*\[y/N\]："
        journal = r"\n +│ journalctl -b -o json --no-pager _UID=0 .*（结束码 {}，没有说明原因，状态未知）".format
        verify("the jump cannot read with which keys the open logins were made: the same", stopped(
            "two", 2, "跳板机没有确认 two 完全撤销了，VM 上的容器没有动。有命令没有执行成功，它们要看的状态未知：") and re.search(journal(1), s.shown))
        verify("   nor is it said of somebody nobody knows that all was looked up", stopped("nobody", 4, "跳板机没有确认 nobody 完全撤销了",
                                                                                                             first=typed) and "查过了" not in s.shown)
        out = s.admin("check", rc=1)
        verify("   check says it too", re.search(r"！ *跳板机 +要处理的\n(?: +.*\n)*? +脚本有命令没有执行成功，它们要看的状态未知.*：" + journal(1), out)
               and out.count("没有警告") == 3)

        def once():
            s.failing.clear()
            return 137
        s.failing["journalctl -b"] = once
        out = s.admin("remove", "nobody", answers=[(typed, "y")])
        verify("   the first look is killed, the second is complete: that one counts, and the first is not kept quiet", re.search(
            "脚本照样往下做了：" + journal(137) + r"\n +！跳板机上有命令没有执行成功，它们要看的状态未知，再查一次\n", out)
            and len(re.findall(journal(137), out)) == 1 and "本来就没有 nobody，跳板机和 VM 都查过了" in out and running(2) and running(4))

        # its journal goes back only so far; its script does not say that it cannot tell with which key somebody came
        real, came = s.jump_system, r"\n +│ 从 [\d.]+:\d+ 连来的登录（PID \d+）"
        s.jump_system = lambda cmd: joint.result(cmd, "") if cmd[0] == "journalctl" else real(cmd)
        strange = (r"！ *跳板机 +要处理的\n(?: +.*\n)*? +有开着的用户登录，不知道是用哪一把金钥登录的，状态未知.*照 README 第 9 节的表查明是谁的："
                   + came + "，连着 four 的入口")
        out = s.admin("check", rc=1)
        verify("nothing is left in its journal about a login that is older than the last change of the list of keys: check says so, whose entry it uses, "
               "and what to do", re.search(strange + r"\n", out) and len(re.findall(came, out)) == 1 and out.count("没有警告") == 3)
        s.failing["systemctl list-units"] = lambda: 1
        out = s.admin("check", rc=1)
        verify("   another command fails at the same time: both are said", re.search(strange, out) and "\n    │ systemctl list-units" in out)
        s.failing.clear()
        verify("   somebody who is on neither machine may have had that entry before her: remove goes no further, and names it", stopped(
            "nobody", 4, "跳板机没有确认 nobody 完全撤销了", "不知道是用哪一把金钥登录的，可能是他的", first=typed)
            and re.search("再执行一次：" + came + "，连着 four 的入口\n", s.shown) and "查过了" not in s.shown)
        s.ran.clear()
        s.admin("add", answers=[("  > ", codes["four"]), START])
        verify("   when somebody is added, nobody looks for such logins", s.answers(other)
               and not [cmd for role, cmd in s.ran if role == "jump" and cmd[0] in ("ps", "journalctl")])
        accepted, keys = (lambda: (s.w / "server-jump.log").read_text().count("Accepted publickey")), here / "tp-relay/authorized_keys"
        before = accepted()
        idle = lab.launch("idle", ["/usr/bin/ssh", "-F", s.w / "home-four/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no", "-N", "tp-hop1"])
        for _ in range(50):
            if accepted() > before:
                break
            time.sleep(.1)
        time.sleep(.5)
        keys.chmod(keys.stat().st_mode & 0o777)             # its last change is now after that login
        others = "它们连着别人的入口，多半不是 two 的，不影响这次移除.*：" + came + "，连着 four 的入口\n"
        verify("   one that uses no entry may be anybody's: remove goes no further, although the VM still has him on record. The other one is said as well",
               stopped("two", 2, "跳板机没有确认 two 完全撤销了", "不知道是用哪一把金钥登录的，可能是他的") and re.search("再执行一次：" + came + "\n", s.shown)
               and re.search(others, s.shown) and len(re.findall(came, s.shown)) == 2 and "查过了" not in s.shown)
        out = s.admin("check", rc=1)
        verify("   check lists both", len(re.findall(came, out)) == 2 and out.count("，连着 four 的入口\n") == 1 and idle.poll() is None and s.answers(other))
        lab.stop(idle)
        lab.stop(other)
        other = session(s, s.w / "home-four/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no")
        out = s.admin("check", rc=1)                        # the removal of "two" is still open
        verify("   he has connected again: with a key that is on the list now, so there is nothing to say", s.answers(other)
               and out.count("没有警告") == 4 and "two：移除到一半" in out)
        del s.jump_system
        port, entry = 24290, here / "etc/tp-entry/24290.env"
        entry.write_text("TP_TARGET=127.0.0.1:26290\n")
        s.entry("enable", port)
        question = put(r"關掉它？.*\[[yY]/[nN]\]：")
        verify("something was left there, and the administrator does not want it closed: the same", stopped(
            "two", 2, f"入口 127.0.0.1:{port} 沒有分給任何同事", "选 n 的话，就不能确认都撤销干净了", "跳板机没有确认 two 完全撤销了", answers=[(question, "n")]))
        verify("   the old path still works for him", s.old_path(2, s.old_keys["two"]) and port in s.entries)
        s.failing["systemctl stop tp-entry@"] = lambda: None
        verify("   he wants it closed, but that does not work: the same", stopped("two", 2, "跳板机没有确认 two 完全撤销了", answers=[(question, "y")]))
        s.failing.clear()
        keys.chmod(keys.stat().st_mode & 0o777)
        s.jump_system = lambda cmd: joint.result(cmd, "") if cmd[0] == "journalctl" else real(cmd)
        out = s.admin("remove", "two", answers=[(r"移除 two？\[y/N\]：", "y"), (question, "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        del s.jump_system
        verify("   closed: the jump has looked again, nothing is left, and the container is removed", port not in s.entries and not running(2)
               and "查过了，跳板机上没有 two 的授权和入口，也没有以前留下的" in out and "two 已经移除" in out and s.workspace(2).is_dir())
        verify("   a login nobody knows the key of uses the entry of another: the VM had him on record, so it is hardly his. That is said, and it stays",
               re.search(others, out) and s.answers(other))

        # somebody who still comes over the old jump, and the VM cannot be seen: nothing here can shut him out, and that has to be said
        s.docker_fails = "ps"
        still = "现在仍然连得上，这里拦不住：马上到旧的那台跳板机，照它的手册移除"
        out = s.admin("remove", "one", rc=1, answers=[(r"只在跳板机上撤销 one？\[y/N\]：", "y")])
        s.docker_fails = ""
        verify("somebody the old jump still lets in, while the VM cannot be seen: said before the question, and again at the end",
               still in out.split("只在跳板机上撤销 one？")[0] and still in out.split("✓ 查过了")[1] and "没有 one 的授权和入口" in out
               and s.old_path(1, s.old_keys["one"]) and running(1))
        out = s.admin("check", rc=1)
        verify("   check goes on naming him, until his container is removed", re.search(r"one：移除到一半：跳板机上已经没有他的登记，容器还没有移除。再执行一次 remove", out))
        out = s.admin("remove", "one", answers=[(r"移除 one？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("   the same command finishes it: with his container gone there is nothing behind the old jump either", "one 已经移除" in out
               and "可能是经原来那台连的：那台上的登记，要另外照它的手册移除" in out and not running(1) and not s.old_path(1, s.old_keys["one"])
               and not re.search(r"\bone\b", s.admin("check")))

        # the VM cannot be seen: he can be shut out at once all the same, and the container waits
        use(s, "five", s.admin("add", answers=[("  > ", usercode(s, "five")), START]))
        n = next(u["n"] for u in json.loads((s.machines["vm"] / "srv/tp-gpu/users.json").read_text())["users"] if u["name"] == "five")
        alone = r"只在跳板机上撤销 five？\[y/N\]："
        s.docker_fails = "ps"
        out = s.admin("remove", "five", rc=3, answers=[(alone, "n")])
        verify("Docker does not say what runs in his container: that is said, and nothing happens without yes", "看不到容器现在怎样" in out
               and "Cannot connect to the Docker daemon" in out and s.works("five"))
        verify("   with yes he is out on the jump, and his container goes on", stopped(
            "five", n, "容器和里面的程序先不动", "✓ 已完全移除", "跳板机这一步做好了", first=alone) and not s.works("five") and "five" not in jump())
        s.docker_fails = "top"
        out = s.admin("remove", "five", rc=3, answers=[(alone, "n")])
        verify("   the list of what runs there fails: the same", "看不到容器现在怎样" in out and running(n))
        s.docker_fails = "ps"
        out = s.admin("add", rc=1, answers=[("  > ", usercode(s, "six"))])
        verify("   and nobody new is let in meanwhile: that he has no container yet cannot be seen either. Nothing is begun", "开始？" not in out
               and "Cannot connect to the Docker daemon" in out and "没有办法核对登记是不是现在用的那一份" in out and "six" not in jump())
        out = s.admin("remove", "six", rc=1, answers=[(r"名称没有打错？.*\[y/N\]：", "y")])
        verify("   nor does remove say that there is nobody of this name in the VM", "没有办法核对登记是不是现在用的那一份" in out and "VM 上没有这位用户的容器" not in out
               and "本来就没有 six" not in out and "VM 上的容器还没有动，原因在上面" in out)
        s.docker_fails = ""
        s.hidden = {n}
        out = s.admin("remove", "five", rc=1, answers=[(r"移除 five？\[y/N\]：", "y"), (put(r"停止並移除 five 的容器？.*\[[yY]/[nN]\]："), "n")])
        verify("   Docker does not know a container the VM has on record: the administrator decides, not the tool", "Docker 里没有看到" in out
               and "先登录 VM 查明" in out and running(n))
        s.hidden = set()
        for kind in ("users", "admin"):
            s.down(kind)
        out = s.admin("remove", "five", answers=[(r"移除 five？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("   the direct connection is down, but it is the one to this jump, and there is the old way in: his container is removed all the same",
               "改用原来的登录方式" in out and "five 已经移除" in out and not running(n))
        first_options(s, "gpu-admin", "ProxyJump claude-admin")
        s.hidden = {n}
        verify("   nobody can get to the GPU server: the jump alone still works, for whoever is registered there", stopped(
            "four", 4, "会经过 Claude 服务器", "✓ 已完全移除", first=r"只在跳板机上撤销 four？\[y/N\]：") and "four" not in jump())


def scenario_tampered():
    """A file in the pack on a server is not the one the Mac has checked: nothing of that pack is executed."""
    with site() as s:
        installed(s)
        use(s, "three", s.admin("add", answers=[("  > ", usercode(s, "three")), START]))
        marker = s.w / "ran"
        evil = f"open({str(marker)!r}, 'w').close()\n"
        folder = {r: s.w / f"admin-{r}" / ("" if r == "vm" else "tp-r2.3.6") / "tp-gpu-kit" for r in ("jump", "claude", "gpu", "vm")}
        name = {"jump": "跳板机", "claude": "Claude 服务器", "gpu": "GPU 服务器", "vm": "VM"}
        script = {r: folder[r] / ("claude-side.py" if r in ("jump", "claude") else "gpu-side.py") for r in folder}

        def put_back(role, saved):
            for p in sorted(folder[role].rglob("*"), reverse=True):
                if p.is_symlink() or p.is_file():
                    p.unlink()
            for p, (data, mode) in saved.items():
                p.write_bytes(data)
                p.chmod(mode)

        def refused(role, what, said, change):
            saved = {p: (p.read_bytes(), p.stat().st_mode & 0o777) for p in folder[role].rglob("*") if p.is_file()}
            change()
            s.asked.clear()
            s.ran.clear()
            out = s.admin("check", rc=1)
            good = not marker.exists() and out.count("没有警告") == 3 and not any(r == role for r, *_ in (*s.asked, *s.ran)) and re.search(
                rf"✗ {name[role]} ?上的角色包（~/[^）]*tp-gpu-kit）和这一版不同，没有执行它.*\n    │ {re.escape(said)}\n", out)
            if not good:
                print(joint.safe(out), "\nmarker:", marker.exists())
            marker.unlink(missing_ok=True)
            verify(f"{role}: {what}: not one line of it is executed, the other machines are checked", good)
            put_back(role, saved)
        for role in folder:
            text = script[role].read_text()
            refused(role, "another script", f"tp-gpu-kit/{script[role].name}（内容不同）", lambda: script[role].write_text(evil + text))
        target = script["claude"]
        text = target.read_text()
        helper = next(p for p in sorted(folder["claude"].rglob("*")) if p.suffix == ".py" and p != target)
        rel = helper.relative_to(folder["claude"].parent).as_posix()
        refused("claude", "another file that the script uses", f"{rel}（内容不同）", lambda: helper.write_text(evil + helper.read_text()))
        refused("claude", "a file too many", "tp-gpu-kit/json.py（多了）", lambda: (folder["claude"] / "json.py").write_text(evil))
        refused("claude", "a file that is missing", f"{rel}（少了）", helper.unlink)

        def linked():
            """The same content, but as a link: it can be changed from outside."""
            (s.w / "elsewhere.py").write_text(text)
            target.unlink()
            target.symlink_to(s.w / "elsewhere.py")
        refused("claude", "the right content behind a link", "tp-gpu-kit/claude-side.py（内容不同）", linked)

        good = {r: script[r].read_text() for r in folder}
        code, before = usercode(s, "four"), trees(s, "jump", "vm")
        for role in ("jump", "vm"):
            script[role].write_text(evil + good[role])
            out = s.admin("add", rc=1, answers=[("  > ", code)])
            verify(f"add: the pack on {name[role]} is another one: nobody is registered", "和这一版不同" in out and "开始？" not in out and not marker.exists())
            script[role].write_text(good[role])
        verify("   nothing was changed", difference(before, trees(s, "jump", "vm")) == {})
        script["jump"].write_text(evil + good["jump"])
        out = s.admin("remove", "three", rc=1)
        verify("remove: neither is anybody removed by a script nobody knows", "和这一版不同" in out and not marker.exists() and s.works("three"))
        script["jump"].write_text(good["jump"])

        # the right content, but every account of that machine could change it, also between the comparison and the start
        for role in folder:
            kept = folder[role].stat().st_mode & 0o777
            folder[role].chmod(0o777)
            s.asked.clear()
            out = s.admin("check", rc=1)
            verify(f"{role}: a pack that others can write to is not executed", re.search(
                rf"✗ {name[role]} ?上的角色包（~/[^）]*tp-gpu-kit），别的账号也能改，没有执行它.*再执行 setup：它会改回来\n    │ tp-gpu-kit\n", out)
                and out.count("没有警告") == 3 and not any(r == role for r, *_ in s.asked))
            if role in ("jump", "vm"):
                before = trees(s, "jump", "vm")
                out = s.admin("add", rc=1, answers=[("  > ", code)])
                verify("   nor to add a user", "别的账号也能改" in out and difference(before, trees(s, "jump", "vm")) == {})
            folder[role].chmod(kept)
        for role in folder:
            folder[role].chmod(0o777)
        out = s.admin("setup", answers=[START])
        verify("   setup says so in its plan, and puts it right", out.split("开始？")[0].count("角色包的权限改回来（现在别的账号也能改）") == 4 and "装好了" in out
               and all(folder[r].stat().st_mode & 0o777 == 0o700 for r in folder))

        # it is replaced after it was compared: what is executed is what was read then
        def swap(q):
            if q["kind"] == "question" and q["role"] == "jump":
                s.hook = None
                script["jump"].write_text(evil)
        s.hook = swap
        out = s.admin("check", rc=None)
        verify("a script that is replaced while it runs: this run is still the one that was compared, the next one stops", not marker.exists()
               and "和这一版不同，没有执行它" in s.admin("check", rc=1) and not marker.exists())
        script["jump"].write_text(good["jump"])
        out = s.admin("check")
        verify("all is well again", out.count("没有警告") == 4)


class Colleague:
    """What a colleague has open on the old Claude server when the administrator replaces the key: the shared connection their SSH
    settings keep for eight hours, a session over it, one of its own, a file, and a program that goes on without any connection."""

    def __init__(self, s, name, n):
        self.s, self.n, self.key, self.conf = s, n, s.old_keys[name], s.w / f"old-server/{name}.conf"
        self.conf.write_text(f"Host tp-gpu\n  HostName {G}\n  Port {2221 + n}\n  User {sim.user}\n  IdentityFile {self.key}\n  IdentitiesOnly yes\n"
                             "  IdentityAgent none\n  BatchMode yes\n  UserKnownHostsFile /dev/null\n  StrictHostKeyChecking no\n  LogLevel ERROR\n"
                             f"  ControlMaster auto\n  ControlPath {s.w}/old-server/cm-{n}\n  ControlPersist 8h\n")
        assert self.ssh("tp-gpu", "echo in").stdout == "in\n" and self.shared()
        self.own, self.over = (session(s, self.conf, *more) for more in (("-oControlPath=none", "-oControlMaster=no"), ()))
        place = self.place = s.workspace(n)
        (place / "result.bin").write_bytes(os.urandom(200000))
        self.ssh("tp-gpu", f"cd {place}; nohup setsid sh -c 'echo $$ > job; while echo x >> beat && sleep .2; do :; done' > /dev/null 2>&1 < /dev/null &")
        while not (place / "beat").exists():
            time.sleep(.1)
        self.before = self.kept()

    def ssh(self, *args):
        return lab.run(["/usr/bin/ssh", "-F", self.conf, *args], check=False)

    def shared(self):
        """The shared connection is there."""
        return self.ssh("-O", "check", "tp-gpu").returncode == 0

    def kept(self):
        """The container (its number, and when it was started), every file but the one that the job writes, and the job."""
        files = {k: v for k, v in first.tree(self.place).items() if k != "beat"}
        return self.s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", f"tp-gpu-user{self.n}")[1], files

    def still_there(self):
        size = (self.place / "beat").stat().st_size
        time.sleep(1)
        return self.kept() == self.before and Path(f"/proc/{(self.place / 'job').read_text().strip()}").exists() and (self.place / "beat").stat().st_size > size

    def all_open(self):
        return self.shared() and self.s.answers(self.own) and self.s.answers(self.over) and self.s.old_path(self.n, self.key)

    def all_closed(self):
        """No way in is left: not with a new login, not over what was open."""
        return (self.s.ends_soon(self.own) and self.s.ends_soon(self.over) and not self.shared() and self.ssh("tp-gpu", "echo in").stdout == ""
                and not self.s.old_path(self.n, self.key))


def scenario_handover():
    """A colleague comes over from the old Claude server: what is still open there ends, and nothing else does."""
    with site() as s:
        installed(s)
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        replace = (put(r"換成這把新的.*\[y/N\]："), "y")
        code = usercode(s, "one")

        def below(pid):
            return [int(x) for x in sp.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()]
        watch = below(s.ends[1][0].pid)             # sshd's own process beside each connection. It is the colleague's: he can end it
        s.strays[1] = [x for p in watch for x in below(p)]
        for p in watch:
            os.kill(p, signal.SIGKILL)
        time.sleep(1)
        verify("the process that watches over a connection is ended: the connection goes on, below nobody", len(watch) > 1 and one.all_open())
        out = s.admin("add", answers=[("  > ", code), START, replace])
        verify("the key is replaced: the shared connection, the session over it and the one of its own are gone, the old key is out", one.all_closed())
        verify("   the tool says so, and what the administrator reads before that is true", "换金钥以前登录的连接都断开了，旧的金钥进不来" in out
               and "已经开着的连接也会断开" in out and "文件和 tp bg 的任务不受影响" in out)
        verify("   the container is the same one, never started again; every file is as it was; the background job goes on", one.still_there()
               and s.events == ["created1", "created2"])
        use(s, "one", out)
        verify("   the colleague works on the new way", s.works("one"))
        verify("the other colleague, who stays with the old server, was not interrupted: the same connections still answer",
               two.all_open() and two.still_there())

        # the same code again: it is an ordinary login with the new key now, and must not be cut
        new = [session(s, s.w / "home-one/.ssh/tp-gpu.conf", *more) for more in (("-oControlPath=none", "-oControlMaster=no"),
                                                                                 (f"-oControlPath={s.w}/cm-new", "-oControlMaster=auto"))]
        out = s.admin("add", answers=[("  > ", code), START])
        verify("the same code once more, while the colleague works with the new key: nothing is cut", joint.codes(out, "ACCESS")
               and all(s.answers(x) for x in new) and "都断开了" not in out and one.still_there())

        # the line breaks when the VM has the new key, and nobody has ended the old connections yet
        code, seen = usercode(s, "two"), []

        def cut(q):
            if q["kind"] == "question" and q["role"] == "vm" and q["chain"][:2] == ["choose", "menu_loop"]:
                seen.append(q)
                if len(seen) == 2:
                    s.hook = None
                    s.cut("vm")
        s.hook = cut
        out = s.admin("add", rc=1, answers=[("  > ", code), START, replace])
        s.settle()
        verify("the line breaks right after the key was replaced: the old connections are still open, and no access code is given", "3/3" not in out
               and not joint.codes(out, "ACCESS") and not s.old_path(2, two.key) and two.shared() and s.answers(two.own) and s.answers(two.over))
        verify("   check names him. Taking him off the jump alone would leave him no way in at all: it says how to go back to the old server", re.search(
            r"\n +two：登记了，还没有开通。再执行一次 add，贴同一个同事码。VM 里已经换成新的金钥：用原来的不能再登录，以前登录的连接还没有确认都断开，可能还能用。"
            r".*照 README 第 3 节「要退回旧的那台」做\n",
            s.admin("check", rc=1)))
        def deaf(q):
            """Docker stops answering when the jump's script is at work."""
            s.docker_fails = "-eo pid,comm"
        for part, hook, where, said in (("top", None, "名称  two", "看不到容器现在怎样"), ("-eo pid,comm", None, "名称  two", "看不到 two 的容器里现在开着哪些连接，状态未知"),
                                        ("", lambda q: q["kind"] == "question" and deaf(q), "2/3 VM", "没有确认 two 换金钥以前登录的连接都断开了")):
            s.docker_fails, s.hook = part, hook
            out = s.admin("add", rc=1, answers=[("  > ", code), *[START] * bool(hook)])
            verify("   the same code again, but Docker does not answer: neither before the start nor when they should be ended is anything taken for granted",
                   said in out.split(where)[1] and "Cannot connect to the Docker daemon" in out and "3/3" not in out and s.answers(two.own))
        s.docker_fails, s.hook = "", None

        def cut_jump(q):
            if q["kind"] == "question" and q["role"] == "jump" and q["chain"][:2] == ["code_read", "jp_grant"]:
                s.hook = None
                s.cut("jump")
        s.hook = cut_jump
        out = s.admin("add", rc=1, answers=[("  > ", code), START])
        s.settle()
        verify("   the same code again: now they are ended", two.all_closed() and "换金钥以前登录的连接都断开了" in out and "金钥也相同" in out)
        verify("   the line breaks once more, before there is an access code", not s.hook and "3/3" in out and not joint.codes(out, "ACCESS"))
        out = s.admin("add", answers=[("  > ", code), START])
        verify("   the same code again: the administrator is told what is left to do on the old jump, also when it took several tries",
               "原来那台跳板机上还有 two 的登记，已经进不了这个容器" in out and "复制过来" not in out)
        use(s, "two", out)
        verify("   container, files and job are as they were, and the colleague works", two.still_there() and s.works("one", "two")
               and s.events == ["created1", "created2"])
        verify("the first one, who works on the new way, was not interrupted by the second", all(s.answers(x) for x in new) and one.still_there())

        # a colleague of the new servers has lost the key
        old = [session(s, s.w / "home-one/.ssh/tp-gpu.conf", *more) for more in (("-oControlPath=none", "-oControlMaster=no"),
                                                                                 (f"-oControlPath={s.w}/cm-lost", "-oControlMaster=auto"))]
        his = session(s, s.w / "home-two/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no")
        for f in (s.w / "home-one/.ssh").glob("tp_gpu*"):
            f.unlink()
        out = s.admin("add", answers=[("  > ", usercode(s, "one")), START, replace])
        use(s, "one", out)
        verify("a new key for someone who is on the new way already: the same, on both machines", s.works("one") and all(s.ends_soon(x) for x in (*old, *new))
               and one.still_there() and s.answers(his))
        verify("   the administrator decides once: the VM asks the same question, and gets the same answer", "    · 換成這把新的 → y\n" in out
               and out.count("由你决定") == 1 and "原来那台跳板机上还有" not in out)
        out = s.admin("check")
        verify("check: all is well", out.count("没有警告") == 4 and "登记的用户" not in out)

        # the way back (section 3 of the guide): the old jump prints the application code again, and it is pasted in the VM by hand
        now = session(s, s.w / "home-two/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no")
        def public(path):
            return " ".join(Path(f"{path}.pub").read_text().split()[:2])
        code = joint.load(s.roles["jump"] / "claude-side.py").code_encode("APPLY", {
            "name": "two", "key": public(two.key), "tunnel": public(s.w / "old-jump/two")})
        out = s.manage("vm", ["1", code, "y", ""])
        verify("back to the old server: the old key opens the same container again, with the same files and the same job; the new one does not",
               "換成這把新的" in out and s.old_path(2, two.key) and two.still_there() and not s.works("two") and s.works("one"))
        out = s.admin("check", rc=1)
        verify("   check names the colleague, as the two machines differ now", "      two：跳板机和 VM 记的金钥、端口或容器的主机金钥不同" in out
               and out.count("没有警告") == 4)
        verify("   what was open on the new way is still open", s.answers(now))
        out = s.manage("jump", ["3", "two", "y", ""])
        verify("   until the new jump's own script takes the colleague off (not remove, which would stop the container)", s.ends_soon(now)
               and "已完全移除 two" in out and two.still_there() and s.old_path(2, two.key) and s.works("one"))
        verify("   from then on check has the colleague among those who have not come over", re.search(r"登记的用户.*\n    │ two\n", s.admin("check")))
        out = s.manage("user", ["3", ""], 3, person="two")          # the connection test fails; 3 prints the code again
        out = s.admin("add", answers=[("  > ", joint.emitted(out, "USER")), START, replace])
        s.manage("user", [""], person="two")                        # the same command again, nothing to paste
        verify("   and add brings the colleague back to the new way", s.works("two") and two.still_there() and not s.old_path(2, two.key))


def scenario_unready():
    """A colleague of the old server cannot be moved yet: the old way must go on, and nothing is changed anywhere."""
    with site() as s:
        installed(s)
        one = Colleague(s, "one", 1)
        code, users = usercode(s, "one"), s.machines["vm"] / "srv/tp-gpu/users.json"
        good = users.read_text()

        def stays(what, *said):
            before = trees(s, "jump", "vm")
            s.asked.clear()
            out = s.admin("add", rc=1, answers=[("  > ", code)])
            changed = [x for d in difference(before, trees(s, "jump", "vm")).values() for x in d if not x.endswith("/beat")]     # his job writes that one
            if changed or s.asked or not all(x in out for x in said):
                print(joint.safe(out), changed, s.asked)
            verify(f"{what}: said before anything begins, and the old way goes on", all(x in out for x in said) and "没有改任何东西，one 原来怎么用的，现在照旧" in out
                   and not s.asked and not changed and "开始？" not in out)
        s.down("users")
        stays("the direct connection for the colleagues is down", "现在从跳板机连不到 one 的容器，所以先不换金钥", "多半是直连没有接上：执行 check 看原因")
        verify("   every connection of his is still open", one.all_open() and one.still_there())
        s.link("restart", "users")
        users.write_text(good.replace(json.loads(good)["users"][0]["hostkey"], lab.key(s.w / "stranger")))
        stays("another container answers there", "所以先不换金钥", "连到的不是这个容器（SSH 主机金钥不同）")
        users.write_text(good)
        lab.stop(s.ends[1][0])
        stays("his container is not running", "one 的容器没有在执行", "先登录 VM 启动它", "docker compose up -d tp-gpu-user1 && python3 -I check-containers.py --stop")
        for p in (*s.ends.pop(1), s.vm_ports.pop(1)):
            lab.stop(p)
        s.endpoint(1)
        out = s.admin("add", answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        use(s, "one", out)
        verify("when that is put right, the same command moves him", s.works("one") and not s.old_path(1, one.key))

        # the other one has copied the files in ~/.ssh from the old server to the new one
        two, own = Colleague(s, "two", 2), s.w / "home-two/.ssh"
        own.mkdir(parents=True, mode=0o700)
        for end in ("", ".pub"):
            (own / f"tp_gpu_ed25519{end}").write_bytes(Path(f"{two.key}{end}").read_bytes())
            (own / f"tp_gpu_ed25519{end}").chmod(0o600)
        code = usercode(s, "two")
        out = s.admin("add", rc=3, answers=[("  > ", code), (START[0], "n")])
        verify("a colleague who brought the old server's key along: that is said before anything begins, with what to do", "金钥也相同" in out
               and "对方把原来的金钥也复制过来了，旧的那台以后照样连得上" in out and "照 手冊-用戶.md 的「換金鑰」产生新的" in out and "two" not in s.state("jump")["users"])
        out = s.admin("add", answers=[("  > ", code), START])
        use(s, "two", out)
        verify("   the administrator goes on all the same: it works, nothing is cut, and the tool does not say that the old server is out", s.works("two")
               and two.all_open() and two.still_there() and "都断开了" not in out and "已经进不了" not in out
               and "对方在旧的 Claude 服务器上仍然连得上。要断的话，马上到那台的选单选「移除同事」" in out)
        for f in own.glob("tp_gpu_ed25519*"):
            f.unlink()
        out = s.admin("add", answers=[("  > ", usercode(s, "two")), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        use(s, "two", out)
        verify("   a new key, as the manual says: now the old server is out, and the container is the same", s.works("one", "two") and two.all_closed()
               and two.still_there() and "换金钥以前登录的连接都断开了" in out)


def scenario_halfway():
    """A colleague who was only half added or half removed is named by check, with what to do."""
    with site() as s:
        installed(s)
        out = s.admin("check")
        verify("those who still come from the old server are not a fault: they are named apart", out.count("没有警告") == 4 and "登记对不上" not in out
               and re.search(r"现在这台跳板机没有登记的用户.*\n    │ one、two\n", out))

        def broken(role, step, nth=1):
            """The line to this machine breaks when its script asks this for the nth time."""
            seen = []

            def hook(q):
                if q["kind"] == "question" and q["role"] == role and q["chain"][:2] == step:
                    seen.append(q)
                    if len(seen) == nth:
                        s.hook = None
                        s.cut(role)
            s.hook = hook
        menu = ["choose", "menu_loop"]
        code = usercode(s, "three")
        broken("vm", menu)
        out = s.admin("add", rc=1, answers=[("  > ", code), START])
        s.settle()
        verify("the line breaks when only the jump knows the new colleague", "连接断了" in out and "three" in s.state("jump")["users"] and 3 not in s.ends)
        out = s.admin("check", rc=1)
        verify("   check names him, and what to do; every machine by itself is well", out.count("没有警告") == 4 and re.search(
            r"！ *用户 +有没做完的.*\n +three：登记了，还没有开通。再执行一次 add，贴同一个同事码。不要了的话：全新的用户执行 remove；"
            r"本来就在用容器的，在跳板机的选单选「移除同事」，remove 会连容器一起移除\n", out)
            and re.search("│ one、two\n", out))
        broken("jump", ["code_read", "jp_grant"])
        out = s.admin("add", rc=1, answers=[("  > ", code), START])
        s.settle()
        place = s.workspace(3)
        (place / "mine.txt").write_text("mine\n")
        mark = s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", "tp-gpu-user3")[1]
        out = s.admin("check", rc=1)
        verify("the line breaks when he has a container, but no way to it: check names him again", 3 in s.ends and re.search(
            r"\n +three：登记了，还没有开通。再执行一次 add，贴同一个同事码。", out))
        out = s.admin("add", answers=[("  > ", code), START])
        use(s, "three", out)
        verify("   the same code goes on where it stopped: the same container, the same files", s.works("three") and s.events.count("created3") == 1
               and s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", "tp-gpu-user3")[1] == mark
               and (place / "mine.txt").read_text() == "mine\n")
        verify("   and check is content", "登记对不上" not in s.admin("check"))

        for f in (s.w / "home-three/.ssh").glob("tp_gpu*"):
            f.unlink()
        code = usercode(s, "three")
        broken("vm", menu)
        out = s.admin("add", rc=1, answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        s.settle()
        out = s.admin("check", rc=1)
        verify("a new key that only the jump has: check says so", re.search(r"\n +three：.*再执行一次 add", out))
        out = s.admin("add", answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        use(s, "three", out)
        verify("   the same code finishes it", s.works("three") and "登记对不上" not in s.admin("check"))

        # the VM was changed by hand, and the jump does not know
        users = s.machines["vm"] / "srv/tp-gpu/users.json"
        good = users.read_text()
        for what, change in (("another key", {"key": lab.key(s.w / "stranger")}), ("another host key", {"hostkey": lab.key(s.w / "other-host")})):
            data = json.loads(good)
            next(u for u in data["users"] if u["name"] == "three").update(change)
            users.write_text(json.dumps(data))
            out = s.admin("check", rc=1)
            verify(f"the jump and the VM have {what} for the same colleague: check says so", re.search(r"\n +three：跳板机和 VM 记的金钥、端口或容器的主机金钥不同。执行 add", out))
        users.write_text(good)

        s.failing["systemctl stop tp-entry@"] = lambda: None
        s.admin("remove", "three", rc=1, answers=[(r"移除 three？\[y/N\]：", "y")])
        s.failing.clear()
        out = s.admin("check", rc=1)
        verify("a removal that is not finished: check names him, and what to do", re.search(r"\n +three：移除到一半。再执行一次 remove\n", out))

        def stop(q):
            """The jump is asked for a name to remove, and gets it; it finishes by itself after that."""
            if q["kind"] == "run" and q["role"] == "jump" and "systemctl stop tp-entry@" in " ".join(q["cmd"]):
                s.hook = None
                os.write(s.fd, b"\x03")
                time.sleep(.3)
        s.hook = stop
        out = s.admin("remove", "three", rc=3, answers=[(r"移除 three？\[y/N\]：", "y")])
        verify("Ctrl-C while the jump is at it: it finishes that by itself, and the tool stops", not s.hook and "three" not in s.state("jump")["users"]
               and "2/2" not in out and s.ends[3][0].poll() is None)
        s.hook, out = None, s.admin("check", rc=1)
        verify("   check names him: from the jump alone nobody could tell any more that he was to be removed", re.search(
            r"\n +three：移除到一半：.*容器还没有移除。再执行一次 remove；", out) and re.search(r"│ one、two\n", out))
        broken("vm", menu)
        s.admin("remove", "three", rc=1, answers=[(r"移除 three？\[y/N\]：", "y")])
        s.settle()
        out = s.admin("check", rc=1)
        verify("   out on the jump, the container is still there: check names him, and does not take him for one who has not come over yet", re.search(
            r"\n +three：移除到一半：跳板机上已经没有他的登记，容器还没有移除。再执行一次 remove；不移除了，就在它问的时候选 n\n", out) and re.search(r"│ one、two\n", out))
        s.admin("remove", "three", rc=3, answers=[(r"移除 three？\[y/N\]：", "n")])
        verify("   the administrator does not want that any more: he is one of those the jump does not know", re.search(r"│ one、three、two\n", s.admin("check")))
        out = s.admin("remove", "three", answers=[(r"移除 three？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("   the same command finishes it", "three 已经移除" in out and 3 not in s.ends and re.search("│ one、two\n", s.admin("check")))

        # his container could not be made, and meanwhile he has another key: the VM would refuse that one, after the jump has taken it
        s.failing["docker compose up"] = lambda: None
        code = usercode(s, "four")
        out = s.admin("add", rc=1, answers=[("  > ", code), START])
        s.failing.clear()
        out = s.admin("check", rc=1)
        verify("a container that could not be made: check says what to do", re.search(r"\n +four：登记了，还没有开通。再执行一次 add，贴同一个同事码。", out))
        for f in (s.w / "home-four/.ssh").glob("tp_gpu*"):
            f.unlink()
        other, before = usercode(s, "four"), trees(s, "jump", "vm")
        out = s.admin("add", rc=1, answers=[("  > ", other)])
        verify("   he comes with another key: said before anything is changed, with the way out", "先执行 remove four（文件选不删），再执行 add" in out
               and "开始？" not in out and difference(before, trees(s, "jump", "vm")) == {})
        out = s.admin("remove", "four", answers=[(r"移除 four？\[y/N\]：", "y"), (put(r"停止並移除 four 的容器？.*\[[yY]/[nN]\]："), "y"),
                                                 (put(r"也刪除.*\[y/N\]："), "n")])
        out = s.admin("add", answers=[("  > ", other), START, (put(r"恢復這個容器.*\[Y/n\]："), "y")])
        use(s, "four", out)
        verify("   which works", s.works("four") and "登记对不上" not in s.admin("check"))

        # they come over from the old server, one with a new key, one with the old one. The jump opens the way in, and the line breaks before its answer is here
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        (s.w / "home-one/.ssh").mkdir(parents=True, mode=0o700)
        for end in ("", ".pub"):
            (s.w / f"home-one/.ssh/tp_gpu_ed25519{end}").write_bytes(Path(f"{one.key}{end}").read_bytes())
            (s.w / f"home-one/.ssh/tp_gpu_ed25519{end}").chmod(0o600)
        for who, more, old in ((two, [(put(r"換成這把新的.*\[y/N\]："), "y")], "已经进不了这个容器。用新的确认好了，再到那台的选单选「移除同事」"),
                               (one, [], "金钥没有换过的话，对方在旧的 Claude 服务器上仍然连得上。要断的话，马上到那台的选单选「移除同事」")):
            name = {1: "one", 2: "two"}[who.n]
            code = usercode(s, name)
            broken("jump", menu, 4)
            out = s.admin("add", rc=1, answers=[("  > ", code), START, *more])
            s.settle()
            verify(f"{name} comes over, and the line breaks when the jump has opened the way in: there is no code yet", "TPGPU1-ACCESS" not in out
                   and "原来那台跳板机上还有" not in out and s.state("jump")["users"][name].get("entry"))
            verify("   check names him, with what to do", re.search(rf"\n +{name}：add 停在一半：.*工具还没有印出连线码。再执行一次 add，贴同一个同事码（后来手工做完的也一样）\n", s.admin("check", rc=1)))
            if who is two:              # and he has made another key in the meantime. What is left to be said does not depend on that
                for f in (s.w / "home-two/.ssh").glob("tp_gpu*"):
                    f.unlink()
                code = usercode(s, name)
            else:                       # he is taken off the jump by hand: he is one of those that it does not know, as before
                s.manage("jump", ["3", name, "y", ""])
                verify("   taken off the jump by hand in between: nothing is half done, he simply is not registered", re.search(
                    rf"现在这台跳板机没有登记的用户.*\n    │ {name}\n", s.admin("check")))
            out = s.admin("add", answers=[("  > ", code), START, *more])
            verify("   the same command gives him the code, and says what is to be done on the old jump. That was not said yet", joint.codes(out, "ACCESS")
                   and re.search(rf"原来那台跳板机上还有 {name} 的登记，{old}", out))
            use(s, name, out)
            out = s.admin("add", answers=[("  > ", code), START])
            verify("   once more: that is not said again, and check is content", s.works(name) and "原来那台跳板机" not in out and "登记对不上" not in s.admin("check"))
        verify("   the one with the new key is out on the old side, the other one is not, and neither container was started anew", two.all_closed()
               and one.all_open() and one.still_there() and two.still_there())


def scenario_unread():
    """What could not be read is not taken for nothing, and not for the same as before."""
    with site() as s:
        gpu, vm = s.machines["gpu"], s.machines["vm"]
        fails = {"wg": "echo 'Unable to access interface: Operation not permitted' >&2\nexit 1\n", "ip": "echo 'Cannot open netlink socket' >&2\nexit 1\n",
                 "virsh": "exit 1\n"}
        for name, what in (("wg", "WireGuard"), ("ip", "路由"), ("virsh", "VM")):
            (gpu / f"fail-{name}").write_text(fails[name])
            before = trees(s)
            out = s.admin("setup", rc=1)
            verify(f"{name} fails on the GPU server: the installation does not begin, as there would be nothing to compare with", re.search(
                rf"✗ GPU 服务器：没有读到 ?{what} ?现在是怎样，装完以后就没有东西可以比对。.*\n    │ {name} .*（结束码 1", out) and "开始？" not in out
                and difference(before, trees(s)) == {} and not (s.conf / "before.json").exists())
            (gpu / f"fail-{name}").unlink()
        wg = gpu / "admin-bin/wg"
        text = wg.read_text()
        wg.unlink()
        net = gpu / "sys/class/net/eth0/uevent"
        net.parent.mkdir(parents=True)
        net.write_text("INTERFACE=eth0\nIFINDEX=2\n")
        out = s.admin("setup", "--check-only")
        verify("a GPU server without WireGuard, as one that never had a Switch: that is nothing to complain about", "预检通过" in out)
        for what, mode, said in (("cannot be read, so it may be one of WireGuard", 0, "INTERFACE=eth0\n"), ("is one of WireGuard", 0o644, "DEVTYPE=wireguard\n")):
            net.write_text(said)
            net.chmod(mode)
            out = s.admin("setup", "--check-only", rc=1)
            verify(f"   an interface that {what}, and there is no command to ask: that is said", re.search(
                r"✗ GPU 服务器：没有读到 WireGuard 现在是怎样.*\n +│ wg show all allowed-ips（没有这个命令）", out))
            net.chmod(0o644)
        shutil.rmtree(gpu / "sys/class")
        (gpu / "admin-bin/virsh").rename(gpu / "virsh")
        out = s.admin("setup", rc=1)
        verify("a command that is not there at all: that is said", "没有读到 VM 现在是怎样" in out and "（没有这个命令）" in out)
        (gpu / "virsh").rename(gpu / "admin-bin/virsh")
        wg.write_text(text)
        wg.chmod(0o755)
        (gpu / "fail-ip").write_text("exec sleep 20\n")
        whole = s.tool
        altered(s, ("def run(*cmd, most=40, **more):", "def run(*cmd, most=3, **more):"))
        out = s.admin("setup", rc=1)
        verify("a command that does not come to an end: that is said, and nobody waits for it", "没有读到路由现在是怎样" in out and "（3 秒没有做完）" in out)
        s.tool = whole
        (gpu / "fail-ip").unlink()
        for part, said in (("ps", "docker ps"), ("inspect", "docker inspect")):
            s.docker_fails = part
            out = s.admin("setup", rc=1)
            verify(f"docker {part} fails in the VM: the same", re.search(rf"✗ VM：没有读到容器现在是怎样.*\n    │ {said} .*Cannot connect to the Docker daemon", out)
                   and "开始？" not in out)
        s.docker_fails = ""

        # one difference that is not cleared up keeps the record
        routes = gpu / "kept-ip"
        good = routes.read_text()

        def lose(q):
            if q["kind"] == "question" and "貼上直連碼" in q["title"]:
                routes.write_text(good.splitlines(True)[0])
        s.hook = lose
        question = r"不再比对。\[y/N\]："
        out = s.admin("setup", rc=1, answers=[START, CHANGES, (question, "n")])
        s.hook = None
        verify("a route that is gone after the installation is named", "GPU 服务器的路由和安装前不同，少了：\n    │ 10.0.0.0/24 dev wg0\n" in out)
        record = s.conf / "before.json"
        kept = record.read_text()
        for name, part in (("ip", ""), ("", "ps"), ("", "inspect")):
            if name:
                (gpu / f"fail-{name}").write_text(fails[name])
            s.docker_fails = part
            out = s.admin("check", rc=1)
            what = "GPU 服务器的路由" if name else "VM 的容器"
            verify(f"later {name or 'docker ' + part} fails: that is not a difference and not the same, and nobody is asked whether it is all right", re.search(
                rf"✗ {what}没有读到，没有和安装前的比对。没有执行成功的是：\n    │ ", out) and "不再比对" not in out and record.read_text() == kept
                and "和安装前记下的相同" not in out)
            (gpu / "fail-ip").unlink(missing_ok=True)
        s.docker_fails = ""
        routes.write_text(good + "192.0.2.128/25 dev eth1\n")
        out = s.admin("check", rc=1, answers=[(question, "n")])
        verify("something new is named as well", "GPU 服务器的路由和安装前不同，多了：\n    │ 192.0.2.128/25 dev eth1\n" in out)
        routes.write_text(good)

        routes.write_text(good.replace(" dev wg0", " dev wg0 linkdown"))
        out = s.admin("check")
        verify("an interface that has nobody at its other end for the moment is not another route", "和安装前记下的相同" in out and not record.exists())
        routes.write_text(good)
        old = json.loads(kept)
        first_version = {"gpu": {k: list(v) for k, v in old["gpu"].items() if k != "开机"}, "vm": {"容器": list(old["vm"]["容器"])}}
        for lost in ((), ("tp-gpu-user9",)):
            first_version["vm"]["容器"] += lost
            record.write_text(json.dumps(first_version))
            out = s.admin("check", rc=1, answers=[(question, "n")])
            verify("what the first version of the tool has put on record is still compared" + (", and a difference is named" if lost else ""),
                   ("VM 的容器和安装前不同，少了：\n    │ tp-gpu-user9\n" in out if lost else "和安装前记下的相同" in out)
                   and "旧记录未保存启动信息，无法判断" in out and "没有重新开机，" not in out and record.exists())
        record.write_text(kept)
        for p in (*s.ends.pop(2), s.vm_ports.pop(2)):
            lab.stop(p)
        out = s.admin("check", rc=1, answers=[(question, "n")])
        verify("a container that is not running any more is named", "VM 的容器和安装前不同，少了：\n    │ tp-gpu-user2\n" in out)
        s.endpoint(2)
        out = s.admin("check", rc=1, answers=[(question, "n")])
        verify("it runs again under the same name, but was started anew: that is said too", "VM 的容器和安装前不同，重新启动过：\n    │ tp-gpu-user2\n" in out)
        boot = vm / "proc/sys/kernel/random/boot_id"
        good = boot.read_text()
        boot.write_text("another\n")
        out = s.admin("check", rc=1, answers=[(question, "n")])
        verify("the VM was started anew: that is said", "  ！VM 在装的时候或装完以后，重新开机过\n" in out)
        boot.write_text(good)
        out = s.admin("check", rc=0, answers=[(question, "y")])
        verify("the administrator has cleared it up: from now on it is not compared any more", not record.exists() and "安装前" not in s.admin("check"))

        # the check of the containers says nothing when all is well, and nothing when it was killed
        for own, name in (("check-containers.py", "VM"), ("tp-vm-check.py", "GPU 服务器")):
            for what, end, said in (("finds something", (1, "tp-gpu-user1: not what it should be\n"), "结束码 1，tp-gpu-user1: not what it should be"),
                                    ("is killed without a word", (137, ""), "结束码 137，没有说明原因，状态未知")):
                s.says = {own: [end]}
                out = s.admin("check", rc=1)
                verify(f"{name}: the check it also makes once a minute {what}: reported, and only there", re.search(
                    rf"！ *{name} +要处理的\n(?: +│.*\n)* +这些检查没有通过，或没有执行成：\n +│ .*{own}.*（{said}）\n", out) and out.count("没有警告") == 3)
        s.says = {}
        for n in (1, 2):
            for p in (*s.ends.pop(n), s.vm_ports.pop(n)):
                lab.stop(p)
        users = vm / "srv/tp-gpu/users.json"
        s.manage("vm", [x for name in ("one", "two") for x in ("2", name, "y", "y")] + [""])           # both removed on the VM, with their files
        s.started.clear()
        out = s.admin("check")
        verify("without any user the check of the containers is still made, and passes. That their service was never started is not a fault",
               json.loads(users.read_text())["users"] == [] and out.count("没有警告") == 4
               and s.started.count("check-containers.py") == 1)
        s.vm_timer = False
        out = s.admin("check", rc=1)
        verify("   but the check it makes once a minute being switched off is one", re.search(
            r"！ *VM +要处理的\n +│ ！tp-gpu-firewall.timer：沒有在執行\n", out) and "tp-gpu.service" not in out)
        s.vm_timer = True
        code, good = usercode(s, "five"), users.read_text()
        for what, change in (("is gone", users.unlink), ("is empty", lambda: users.write_text(""))):
            change()
            state = trees(s)
            out = s.admin("check", rc=1)
            verify(f"the VM's register of its users {what}: check says so, instead of taking it for a VM without users", re.search(
                r"！ *VM +要处理的\n(?: +│ .*\n)* +VM 登记用户的文件.*不能当成没有用户.*不要执行它的设定脚本", out) and out.count("没有警告") == 3)
            verify("   and advises nothing that would run that script now", "執行 sudo python3" not in out and "执行 sudo python3" not in out)
            verify("   setup and add stop there: the kit's script would begin again with the first number", "不能当成没有用户" in s.admin("setup", rc=1)
                   and "不能当成没有用户" in s.admin("add", rc=1, answers=[("  > ", code)]) and difference(state, trees(s)) == {})
            users.write_text(good)
        verify("   it is there again: all is well", s.admin("check").count("没有警告") == 4)
        last = gpu / "etc/tp-direct/last.json"
        last.write_text('{"id": "x1", "resu')
        out = s.admin("check", rc=1)
        verify("the GPU server's note about the last change of the direct connection is cut off: the file is named, and what was not compared", re.search(
            r"！ *GPU 服务器 +要处理的\n +GPU 服务器上的程序没有执行完\n +│ /etc/tp-direct/last\.json（格式不对，不是一份完整的记录：.*）\n"
            r" +所以其余的没有检查完，状态未知，包括直连接到的是不是现在这台跳板机\n", out) and out.count("没有警告") == 3)
        last.rename(last.with_name("last.json.bad"))
        verify("   moved out of the way, as the guide says: all is well", s.admin("check").count("没有警告") == 4)


RECORD = {k: f"/var/lib/tp-gpu-setup/{k}.json" for k in ("jump", "claude", "gpu", "vm")}
USERS = "/srv/tp-gpu/users.json"
# how a record can be unusable: {what it is: (what happens to the file, what the tool must say about it)}
SPOILT = {"not there": (lambda p: p.unlink(), "没有这个文件"), "empty": (lambda p: p.write_text(""), "是空的"),
          "not readable": (lambda p: p.chmod(0), "读不到：Permission denied"), "a folder": (lambda p: (p.unlink(), p.mkdir()), "读不到：Is a directory"),
          "cut off": (lambda p: p.write_text(p.read_text()[:30]), "格式不对，不是一份完整的记录"),
          "a list": (lambda p: p.write_text("[]"), "格式不对，不是一份完整的记录"),
          "not text": (lambda p: p.write_bytes(p.read_bytes().replace(b"{", b'{"\xff": 1, ', 1)), "格式不对，不是一份完整的记录：'utf-8' codec"),
          "incomplete": (lambda p: p.write_text(json.dumps({**json.loads(p.read_text()), "done": [], "users": None})), "没有")}
NAMES = {"jump": "跳板机", "claude": "Claude 服务器", "gpu": "GPU 服务器", "vm": "VM"}


@contextlib.contextmanager
def spoilt(s, now, ways):
    """These files, {(machine, path): how}, are unusable: from the start (now), or from the moment when the machine's script has checked everything,
    and the tool reads the state of the machine at last. None: as soon as what this yields is called. how: see SPOILT, or a function for the file."""
    good, left = {k: (s.machines[k[0]] / k[1][1:]) for k in ways}, dict(ways)
    kept = {k: (p.read_bytes(), p.stat().st_mode & 0o777) for k, p in good.items()}

    def spoil(role):
        for k in [k for k in left if role in (None, k[0])]:
            how = left.pop(k)
            (how if callable(how) else SPOILT[how][0])(good[k])
    if now:
        spoil(None)
    elif now is not None:
        s.hook = lambda q: spoil(q["role"]) if q["kind"] == "program" and q["args"][:1] == [q["role"]] else None
    try:
        yield spoil
        assert not left, left
    finally:
        s.hook = None
        for k, p in good.items():
            if p.is_dir():
                p.rmdir()
            else:
                p.unlink(missing_ok=True)
            p.write_bytes(kept[k][0])
            p.chmod(kept[k][1])


def scenario_misread():
    """A record of a machine cannot be used when check reads it. What it is, which machine, and what has not been compared: all that is said, the exit code
    is not 0, and the other machines are checked. The machine's own script has just found nothing wrong."""
    with site() as s:
        out = s.admin("check", rc=1)
        verify("before the first installation there is no record on the new machines: nobody calls that lost, or something that was not compared",
               out.count("上没有角色包") == 4 and not any(x in out for x in ("进度记录", "没有这个文件", "没有核对", "不见了")))
        installed(s)
        code = usercode(s, "three")
        use(s, "three", s.admin("add", answers=[("  > ", code), START]))
        ways, roles = list(SPOILT), list(RECORD)
        what = {"jump": "装好的地址和设置是不是相同", "claude": "它记着的是不是现在这台跳板机", "gpu": "直连接到的是不是现在这台跳板机", "vm": "设定步骤有没有做完"}

        def said(out, role, how, users=""):
            """What is said about the record of this machine that is spoilt like that, after its script was content."""
            if SPOILT[how][1].startswith("格式不对"):       # it is not read any further
                return re.search(rf"！ *{NAMES[role]} +要处理的\n +{NAMES[role]} ?设定脚本的进度记录不能用。先登录那台查明，有备份就放回去；没有的话，.*\n"
                                 rf" +│ {RECORD[role]}（{SPOILT[how][1]}.*）\n +所以其余的没有检查完，状态未知，包括{what[role]}\n", out)
            word = {"not there": "不见了", "incomplete": "不完整"}.get(how, "不能用")
            return re.search(rf"！ *{NAMES[role]} +要处理的\n +设定脚本的进度记录{word}，所以没有核对{what[role]}，状态未知。.*\n +│ {RECORD[role]}（{SPOILT[how][1]}.*）\n", out)
        for i in range(len(ways)):
            now = {(role, RECORD[role]): ways[(i + k) % len(ways)] for k, role in enumerate(roles)}
            with spoilt(s, False, now):
                out = s.admin("check", rc=1)
            verify("each machine's script is content, and then its record is " + ", ".join(f"{how} ({role})" for (role, _), how in now.items())
                   + ": every one is named, with the reason, and what was not compared", all(said(out, role, how) for (role, _), how in now.items())
                   and out.count("没有警告") == 0 and re.search(r"！ *用户 +跳板机和 VM 的登记没有核对，状态未知：跳板机.*的登记没有读到，或不能用，原因在上面", out))
        for role in ("jump", "vm"):
            for how in ("empty", "not there"):
                with spoilt(s, False, {(role, RECORD[role]): how}):
                    out = s.admin("check", rc=1)
                compared = "登记没有核对" not in out and "没有登记的用户" in out
                verify(f"only that of the {role}, {how}: the other three are checked, and nothing is wrong there. The users are "
                       + ("compared all the same, their register is another file" if role == "vm" else "not compared, and that is said"),
                       said(out, role, how) and out.count("没有警告") == 3 and compared == (role == "vm"))
        for how in ways:
            with spoilt(s, how in ways[:3], {("vm", USERS): how}):
                out = s.admin("check", rc=1)
            verify(f"the VM's register of its users is {how}: that is not a VM without users, and not one that agrees with the jump", re.search(
                rf"│ {USERS}（{'里面没有用户的清单' if how == 'incomplete' else SPOILT[how][1]}.*）\n", out) and "不能当成没有用户" in out
                and "不要执行它的设定脚本" in out and re.search("！ *用户 +跳板机和 VM 的登记没有核对，状态未知：VM ?的登记没有读到，或不能用", out)
                and out.count("没有警告") == 3)
        users = s.machines["vm"] / USERS[1:]
        now = json.loads(users.read_text())
        users.write_text(json.dumps({**now, "users": [x for x in now["users"] if x["name"] != "three"]}))
        out = s.admin("check", rc=1)
        verify("the VM's register is a copy from before somebody was added, and his container is running: it is not believed, and nobody is told that he has none, "
               "or to let the script write the containers anew", re.search(rf"│ {USERS}（里面没有 tp-gpu-user3，容器却还在：不是现在用的那一份", out)
               and "没有他的容器" not in out and "照上面说的选" not in out and re.search("状态未知：VM ?的登记没有读到，或不能用", out) and out.count("没有警告") == 3)
        for cmd, rc, answers in ((("setup", "--check-only"), 1, []), (("add",), 1, [("  > ", code)]), (("remove", "three"), 3, [("只在跳板机上撤销 three？", "n")])):
            out = s.admin(*cmd, rc=rc, answers=answers)
            verify(f"   {cmd[0]} does not go by it either", "里面没有 tp-gpu-user3，" in out and "开始？" not in out and "VM 上没有这位用户的容器" not in out)
        lab.stop(s.ends[3][0])
        out = s.admin("check", rc=1)
        verify("   the same when his container is stopped: Docker still has it", re.search(rf"│ {USERS}（里面没有 tp-gpu-user3，容器却还在：", out)
               and "没有他的容器" not in out and "照上面说的选" not in out and re.search("状态未知：VM ?的登记没有读到，或不能用", out))
        out = s.admin("remove", "three", rc=3, answers=[("只在跳板机上撤销 three？", "n")])
        verify("   and remove does not say that he has none", "里面没有 tp-gpu-user3，" in out and "VM 上没有这位用户的容器" not in out)
        s.docker_fails = "ps"
        out = s.admin("check", rc=1)
        s.docker_fails = ""
        verify("   Docker does not answer: nobody knows whether he has one, and that is said", re.search(
            r"\n +three：跳板机上开通了，VM 的登记里没有他。Docker 没有回答，不知道有没有他的容器，状态未知。", out) and "VM 里没有他的容器" not in out)
        for p in (*s.ends.pop(3), s.vm_ports.pop(3)):
            lab.stop(p)
        s.endpoint(3)
        users.write_text(json.dumps({**now, "users": [None]}))
        out = s.admin("check", rc=1)
        verify("   what is in it are not users at all: the script ends with an error, and the file is named", re.search(rf"│ {USERS}（里面没有用户的清单）", out)
               and "所以没有检查，状态未知" in out and re.search("！ *用户 +跳板机和 VM 的登记没有核对，状态未知：VM ?的登记没有读到，或不能用", out)
               and out.count("没有警告") == 3)
        users.write_text(json.dumps(now))
        record = s.machines["jump"] / RECORD["jump"][1:]
        good = record.read_text()
        record.write_text(json.dumps({**json.loads(good), "users": {k: {**v, "removing": True} for k, v in json.loads(good)["users"].items()}}))
        out = s.admin("check", rc=1)
        record.write_text(good)
        verify("the jump has something odd on record about a user: it is the jump that is named, not the VM", "跳板机送来的内容看不懂" in out
               and "VM送来的内容看不懂" not in out and "VM 送来的内容看不懂" not in out)
        verify("everything can be read again: all is well, and nobody was interrupted", s.admin("check").count("没有警告") == 4 and s.works("three"))
        settings, config = s.conf / "settings.json", s.mac / "ssh_config"
        kept, ways_in = settings.read_text(), config.read_text()
        config.write_text(ways_in.replace(f"  Port {s.admin_port['jump']}\n", f"  Port {lab.free(J)}\n"))
        s.set(sure=sorted({*json.loads(kept)["sure"], *s.sure}))        # not installed by this Mac; the address of the jump was asked about once
        out = s.admin("check", rc=1)
        config.write_text(ways_in)
        verify("a Mac that has not finished a setup of its own yet, and the jump cannot be reached: nobody knows whether it is installed, so it is said that "
               "the users were not compared", "登录不了 跳板机：连不到" in out and re.search("！ *用户 +跳板机和 VM 的登记没有核对，状态未知：跳板机的登记没有读到", out))
        verify("   nor whether the others have this jump on record, and can reach it", re.search(
            r"\n +跳板机这次没有检查完，状态未知。其他几台记着的是不是它、现在连不连得到它，也没有核对\n", out) and out.count("没有警告") == 2)
        verify("   it can be reached again: they are compared, also from this Mac", "登记没有核对" not in s.admin("check"))
        for how, silent in (("empty", False), ("cut off", False), ("not there", True), ("incomplete", True)):
            with spoilt(s, True, {("jump", RECORD["jump"]): how}):
                out = s.admin("check", rc=1)
            verify(f"   the record of the jump is {how}: " + ("it may simply not be installed yet, so nothing is said about users" if silent else
                                                             "it was installed, so the file is named, and that the users were not compared"),
                   silent == ("登记没有核对" not in out) and silent == (f"{RECORD['jump']}（{SPOILT[how][1]}" not in out) and out.count("没有警告") == 3)
        for role in ("gpu", "vm"):
            with spoilt(s, True, {(role, RECORD[role]): "not there"}):
                s.asked.clear()
                out = s.admin("check", rc=1)
                verify(f"   there is no record of the {role}, which was finished before this Mac had any settings: its script is not started, and writes no new one",
                       f"{NAMES[role]}{' ' * (role == 'vm')}没有设定脚本的进度记录" in out and role not in [x[0] for x in s.asked]
                       and not (s.machines[role] / RECORD[role][1:]).exists())
        with spoilt(s, True, {("jump", RECORD["jump"]): "not there"}):
            for cmd, answers in ((("add",), [("  > ", usercode(s, "four"))]), (("remove", "three"), [])):
                s.asked.clear()
                out = s.admin(*cmd, rc=1, answers=answers)
                verify(f"   {cmd[0]}, before the jump is installed: setup comes first, and nothing is begun", re.search(
                    rf"跳板机还没有装好这一版：先执行 setup。急着移除用户的话，先到他们现在用的那台跳板机.*\n +│ {RECORD['jump']}（没有这个文件）", out)
                    and not s.asked)
        with spoilt(s, True, {("gpu", RECORD["gpu"]): "not there"}):
            out = s.admin("remove", "three", rc=3, answers=[("只在跳板机上撤销 three？", "n")])
        verify("   remove does not know which jump the direct connection goes to, and leaves the container alone", "这次不能动 VM 上的容器" in out
               and "GPU 服务器没有设定脚本的进度记录" in out)
        settings.write_text(kept)
        s.manage("jump", ["1", usercode(s, "four"), ""])
        with spoilt(s, True, {("vm", USERS): "empty"}):
            out = s.admin("check", rc=1)
        verify("somebody is registered on the jump and has no way in yet, and the VM's register cannot be read: what the jump says itself is shown, as a clue",
               re.search(r"！ *用户 +跳板机和 VM 的登记没有核对，状态未知：VM ?的登记没有读到，或不能用，原因在上面\n +跳板机的脚本检查时提到的，也没有和 VM 核对过：\n"
                         r" +│ 等開通碼的同事：four\n", out))
        verify("   it can be read again: he is named, with what to do next", re.search(r"\n +four：登记了，还没有开通。再执行一次 add，贴同一个同事码。", s.admin("check", rc=1)))


def scenario_ownfiles():
    """The records of the tool on the Mac itself cannot be used. That is said, with what is not known any more, and nothing is taken for well."""
    with site() as s:
        record, notes, settings = (s.conf / f"{x}.json" for x in ("before", "unfinished", "settings"))
        first = []                                          # what the tool itself has put on record before it installed
        s.hook = lambda q: first.append(record.read_text()) if record.exists() and not first else None
        installed(s)
        s.hook = None
        code = usercode(s, "three")
        use(s, "three", s.admin("add", answers=[("  > ", code), START]))
        good, whole = settings.read_text(), trees(s)
        marks = s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", *s.docker("ps", "--format", "{{.Names}}")[1].split())[1].splitlines()
        marks = json.loads(first[0]) | {"vm": {**json.loads(first[0])["vm"], "容器": {x.split()[0].lstrip("/"): x.strip() for x in marks}}}
        half, marks = json.dumps({"vm": marks["vm"]}), json.dumps(marks)
        bad = {"cut off": '{"vm": {"容', "a list": "[]", "empty": "", "without a word in it": "{}", "of another kind": '{"vm": 5}', "about another machine": '{"x": {}}',
               "without the GPU server": half}
        for what, text in bad.items():
            record.write_text(text)
            out = s.admin("check", rc=1)
            verify(f"what was there before the installation is on record, and the record is {what}: it is not compared, and that is said. The rest is checked",
                   re.search(r"！没有和安装前的比对：.*before\.json 的内容坏了。安装前是怎样，没有东西可以比对了，状态未知", out)
                   and out.count("没有警告") == 4 and record.read_text() == text)
        out = s.admin("setup", rc=1)
        verify("   setup has nothing to do, and says so as well", "before.json 的内容坏了" in out and "开始？" not in out and record.read_text() == text)
        shutil.rmtree(s.w / "admin-claude/tp-r2.3.6")
        for what, text in bad.items():
            record.write_text(text)
            out = s.admin("setup", rc=1, answers=[START])
            verify(f"   there is something to do, and the record is {what}: setup stops before it changes anything on the four", "before.json 的内容坏了" in out
                   and "4/11" not in out and not (s.w / "admin-claude/tp-r2.3.6").exists() and record.read_text() == text)
        record.unlink()
        verify("   without it, setup does it", "接着执行 add" in s.admin("setup", answers=[START]) and not record.exists() and (s.w / "admin-claude/tp-r2.3.6").exists())
        record.write_text(marks)
        with spoilt(s, True, {("jump", RECORD["jump"]): "empty"}):
            out = s.admin("check", rc=1)
        verify("the record is good, and that of the jump is not: what was there before is compared all the same", "✓ 和安装前记下的相同：" in out
               and "登记没有核对，状态未知" in out and not record.exists())
        record.write_text(marks)
        with spoilt(s, True, {("vm", RECORD["vm"]): "cut off"}):
            out = s.admin("check", rc=1)
        verify("   that of the VM is cut off: it is not compared, for this reason, and stays on record", re.search(
            rf"✗ 没有和安装前的比对：VM ?设定脚本的进度记录不能用。.*\n +│ {RECORD['vm']}（格式不对", out) and record.read_text() == marks)
        record.unlink()
        for what, text in {**{k: v for k, v in bad.items() if k in ("cut off", "a list", "empty")}, "of another kind": '{"close": 5}'}.items():
            notes.write_text(text)
            out = s.admin("check", rc=1)
            verify(f"the notes about who is half done are {what}: that is said, and that the users were not compared to the end", re.search(
                r"！ *用户 +登记没有核对完，状态未知。.*unfinished\.json 的内容坏了。里面记着哪几位的 add、remove 做到一半", out) and out.count("没有警告") == 4)
            for cmd, answers in ((("add",), [("  > ", code)]), (("remove", "three"), [("移除 three？", "y")])):
                s.asked.clear(), s.ran.clear()
                out = s.admin(*cmd, rc=1, answers=answers)
                verify(f"   {cmd[0]} stops before it changes anything", "unfinished.json 的内容坏了" in out and not s.asked and not s.ran
                       and notes.read_text() == text)
        notes.unlink()
        for what, text in (("cut off", good[:40]), ("a list", "[]"), ("empty", "")):
            settings.write_text(text)
            for cmd in ("check", "setup"):
                began = len(s.programs)
                out = s.admin(cmd, rc=1)
                verify(f"the settings are {what}: {cmd} does not log in anywhere, and does not ask for them as if there never were any",
                       "settings.json 的内容坏了。把它删掉，再执行一次 setup：设置要重新填一次" in out and len(s.programs) == began and settings.read_text() == text)
        settings.write_text(good)
        record.write_text(marks), notes.write_text("{}")
        for file, said in ((record, "没有和安装前的比对："), (notes, "登记没有核对完，状态未知。"), (settings, "✗ ")):
            file.chmod(0)
            out = s.admin("check", rc=1)
            file.chmod(0o600)
            verify(f"{file.name} cannot be read, and may still be good: nobody is told to delete it", re.search(
                rf"{said}.*{file.name} 读不到：Permission denied。内容可能还是好的，先不要删", out) and "删掉" not in out)
        record.unlink(missing_ok=True)                      # it could be read again, and was the same: then it goes by itself
        verify("all of them are well again: so is everything, and nothing has changed on the four", s.admin("check").count("没有警告") == 4
               and difference(whole, trees(s)) == {} and s.works("three"))


def scenario_mislaid():
    """The record of a machine that was installed is lost, or cannot be used, and stays like that. check does not start its script: that would begin to
    install, and write a new record. add, remove and setup do not take it for a new machine either. And what they advise works."""
    with site() as s:
        installed(s)
        code = usercode(s, "three")
        use(s, "three", s.admin("add", answers=[("  > ", code), START]))
        talking = session(s, s.w / "home-three/.ssh/tp-gpu.conf", "-oControlPath=none", "-oControlMaster=no")
        ways, roles, whole = list(SPOILT), list(RECORD), trees(s)
        word = {"not there": "不见了", "incomplete": "不完整"}

        def looks(role):
            """The record as it lies there: what it is, and what is in it."""
            p = s.machines[role] / RECORD[role][1:]
            return p.exists() and (p.stat().st_mode, None if p.is_dir() or not p.stat().st_mode & 0o400 else p.read_bytes())

        def named(out, role, how):
            """What it is, in which file, and what to do. A machine that is being installed anew looks the same when the record is not there, or not complete."""
            what = " ?没有设定脚本的进度记录。" if how == "not there" else f" ?设定脚本的进度记录{word.get(how, '不能用')}。"
            both = r"(?:重装过、还没有装完的：执行 setup 接着装|还没有装好、正在重装的：照 GPU 手册装好.*)，不要放回旧的记录。已经在用、没有重装过的：" * (how in word)
            return re.search(rf"[✗：] ?{NAMES[role]}{what}{both}先登录那台查明，有备份就放回去；没有的话，.*\n"
                             rf"(?: +.*\n)*? +│ {RECORD[role]}（{SPOILT[how][1]}.*）\n", out)
        for i in range(len(ways)):
            now = {(role, RECORD[role]): ways[(i + k) % len(ways)] for k, role in enumerate(roles)}
            with spoilt(s, True, now):
                before = {role: looks(role) for role in roles}
                s.asked.clear(), s.ran.clear()
                out = s.admin("check", rc=1)
                kept = {role: looks(role) for role in roles} == before
            verify("the record is " + ", ".join(f"{how} ({role})" for (role, _), how in now.items()) + ": every one is named with the reason. No script is "
                   "started, and nothing is written in its place", all(named(out, role, how) for (role, _), how in now.items()) and kept
                   and not s.asked and not s.ran and "没有警告" not in out and re.search("！ *用户 +跳板机和 VM 的登记没有核对，状态未知", out))
        for role in roles:
            with spoilt(s, True, {(role, RECORD[role]): "not there"}):
                out = s.admin("check", rc=1)
            verify(f"only that of the {role}: the other three are checked, and nothing is wrong there", named(out, role, "not there")
                   and out.count("没有警告") == 3 and ("登记没有核对" in out) == (role in ("jump", "vm")))
        for role, how in (("jump", "not there"), ("vm", "empty")):
            with spoilt(s, True, {(role, RECORD[role]): how}):
                out = s.admin("add", rc=1, answers=[("  > ", code)])
                verify(f"add, and that of the {role} is {how}: it stops there, and says why", named(out, role, how) and "开始？" not in out)
                ask = [("只在跳板机上撤销 three？", "n")] * (role == "vm")
                out = s.admin("remove", "three", rc=3 if ask else 1, answers=ask)
                verify("   remove says so too, " + ("and leaves the container alone: it could only revoke the colleague's access on the jump" if ask else
                                                    "and stops there"), named(out, role, how) and ("这次不能动 VM 上的容器" in out) == bool(ask))
        for role, how in (("jump", "empty"), ("claude", "a folder"), ("gpu", "cut off"), ("vm", "not readable"), ("gpu", "not there"), ("vm", "not there"),
                          ("gpu", "incomplete"), ("vm", "incomplete")):
            with spoilt(s, True, {(role, RECORD[role]): how}):
                out = s.admin("setup", rc=1)
            verify(f"setup, and that of the {role} is {how}: it stops before anything is done, names the file, and says what to do"
                   + (". What depends on it was not looked at, and that is said" if (role, how) == ("gpu", "cut off") else ""), "开始？" not in out
                   and named(out, role, how) and ("！VM 这次没有检查：要先处理好 GPU 服务器" in out) == ((role, how) == ("gpu", "cut off")))
        verify("all are back in their place: nothing has changed on any of the four by all this, and nobody was interrupted", difference(whole, trees(s)) == {}
               and s.answers(talking) and s.admin("check").count("没有警告") == 4)

        # what a script would make up for by itself, although the later steps are done, or takes back
        for role, lost, how in (("gpu", "network", ""), ("vm", "docker", ""), ("vm", "image", ""), ("jump", "claude", ""), ("claude", "tools", ""),
                                ("jump", "tunnel", " tunnel 这一项"), ("claude", "site", "设定码")):
            with spoilt(s, None, {(role, RECORD[role]): "empty"}) as spoil:
                record = s.machines[role] / RECORD[role][1:]
                data = json.loads(record.read_text())
                spoil(None)
                record.write_text(json.dumps({k: v for k, v in data.items() if k != lost} if how else {**data, "done": [x for x in data["done"] if x != lost]}))
                before = looks(role)
                s.asked.clear()
                out = s.admin("check", rc=1)
                verify(f"the record of the {role} is whole, but {lost} is not in it: its script is not started, writes nothing, and the file is named", re.search(
                    rf"│ {RECORD[role]}（{f'记着做完了，里面却没有{how}' if how else f'没有记着做完：{lost}'}）\n", out) and looks(role) == before
                    and role not in [x[0] for x in s.asked] and out.count("没有警告") == 3)
                if role in ("gpu", "vm"):
                    verify("   setup does not take it for finished either", re.search(rf"│ {RECORD[role]}（没有记着做完：{lost}）", s.admin("setup", rc=1)))
                elif not how:
                    out = s.admin("setup", rc=3, answers=[(START[0], "n")])
                    verify("   setup would go on with it, and says so in the plan. Nothing is done before the administrator agrees", looks(role) == before
                           and ("它以前装好过，进度记录却不齐全了" if role == "jump" else "安装 /opt/tp-gpu") in out)

        # it goes while the administrator compares the fingerprint with the colleague. That may take minutes: the tool has looked, the script has not begun
        lists = s.machines["vm"] / "srv/tp-gpu/build/compose.yaml"
        for role, file, how in (("jump", RECORD["jump"], "not there"), ("vm", RECORD["vm"], "empty"), ("vm", USERS, "not there"), ("vm", USERS, "empty")):
            with spoilt(s, None, {(role, file): how}) as spoil:
                was = lists.read_text()

                def meanwhile():
                    spoil(None)
                    s.asked.clear()
                    return "y"
                out = s.admin("add", rc=1, answers=[("  > ", code), (START[0], meanwhile)])
                place = s.machines[role] / file[1:]
                verify(f"{file} is {how} when the administrator has compared the fingerprint: the script of the {role} is not started on it, and nothing is written",
                       (named(out, role, how) if file != USERS else re.search(rf"不能当成没有用户.*\n +│ {file}（{SPOILT[how][1]}）\n", out))
                       and role not in [x[0] for x in s.asked] and "TPGPU1-ACCESS" not in out and lists.read_text() == was
                       and (not place.exists() if how == "not there" else place.read_text() == ""))
        verify("   it is back: the same add goes through, and nobody was interrupted", joint.codes(s.admin("add", answers=[("  > ", code), START]), "ACCESS")
               and s.answers(talking) and s.admin("check").count("没有警告") == 4)

        record, links = s.machines["gpu"] / RECORD["gpu"][1:], {k: p.pid for k, p in s.links.items()}
        good = json.loads(record.read_text())
        record.write_text(json.dumps({k: v for k, v in good.items() if k != "direct"}))
        out = s.admin("check", rc=1)
        verify("the record of the GPU server is whole, but does not say which jump its direct connection goes to: that this was not compared is said",
               re.search(r"！ *GPU 服务器 +要处理的\n +设定脚本的进度记录里没有记着它接到哪一台跳板机，所以没有核对直连接到的是不是现在这台跳板机，状态未知", out)
               and out.count("没有警告") == 3)
        out = s.admin("setup", answers=[START])
        verify("   setup puts it on record again, and check is content. Nobody was interrupted", "装好了" in out and s.admin("check").count("没有警告") == 4
               and json.loads(record.read_text())["direct"]["jump"] == good["direct"]["jump"] and s.answers(talking)
               and {k: p.pid for k, p in s.links.items()} == links)
        record.write_text(json.dumps({k: v for k, v in good.items() if k != "direct"}))
        taken = []

        def shut(q):
            """The script of the GPU server has the code and puts it on record. Then the tool looks, and cannot read that."""
            if q["kind"] == "question" and "貼上直連碼" in q["title"]:
                taken.append(q)
            elif taken and q["kind"] == "program" and q["args"][:1] == ["gpu"]:
                record.chmod(0)
        s.hook = shut
        out = s.admin("setup", rc=1, answers=[START])
        s.hook = None
        record.chmod(0o600)
        verify("   it cannot be read just when setup looks which jump the connection goes to now: that is what it says, and not that it goes to another one",
               taken and named(out, "gpu", "not readable") and "还没有改接" not in out and s.admin("check").count("没有警告") == 4 and s.answers(talking))

        # nobody has a copy: what the tool advises for the jump and the Claude server
        mark = s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", "tp-gpu-user3")[1]
        (s.workspace(3) / "mine.txt").write_text("mine\n")

        def as_told(role):
            """The administrator renames the record that cannot be used, just as the tool says: the role script takes some other names for its own."""
            out, file = s.admin("setup", rc=1), s.machines[role] / RECORD[role][1:]
            file.rename(file.with_name(re.search(r"没有的话，把它改名成 (\S+)，执行 setup ", out)[1]))
        (s.machines["jump"] / RECORD["jump"][1:]).write_text("{")
        as_told("jump")
        out = s.admin("setup", rc=3, answers=[(START[0], "n")])
        verify("the record of the jump is lost for good. setup says before it begins that the colleagues have to be added again", re.search(
            r"跳板机 +.*它以前装好过，进度记录却不齐全了.*以前登记的用户，之后要逐位再执行一次 add", out) and out.count("已经装好，只核对") >= 1)
        out = s.admin("setup", rc=1, answers=[START], always=[(put(r"執行？ \[Y/n\]："), "y")])
        verify("   it installs the jump again. The colleague is still connected, and the direct connections were not interrupted", "装好了" in out
               and s.answers(talking) and s.state("jump")["done"] and "three" not in s.state("jump").get("users", {})
               and {k: p.pid for k, p in s.links.items()} == links)
        verify("   what is left to do: the jump still has his key, and he is among those who are not registered there", out.count("没有警告") == 3
               and re.search(r"！ *跳板机 +要处理的\n    │ ！轉送帳號登記了 three，但他沒有開通的通道.*\n  ✓", out)
               and re.search(r"现在这台跳板机没有登记的用户.*\n    │ one、three、two\n", out))
        out = s.admin("add", answers=[("  > ", code), START])
        use(s, "three", out)
        verify("   add with the same code: the same container, the same files, and the colleague works", s.works("three") and mark == s.docker(
            "inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", "tp-gpu-user3")[1] and (s.workspace(3) / "mine.txt").read_text() == "mine\n"
               and s.events.count("created3") == 1)
        verify("   and check is content", s.admin("check").count("没有警告") == 4)
        record = s.machines["claude"] / RECORD["claude"][1:]
        record.write_text(json.dumps({k: v for k, v in json.loads(record.read_text()).items() if k != "site"}))
        out = s.admin("check", rc=1)
        verify("that of the Claude server says that all is done, but the setup code is not in it: its script cannot use it, and that is said", re.search(
            rf"✗ Claude 服务器设定脚本的进度记录不能用。.*改名成 claude.json.bad，执行 setup 重新装好\n +│ {RECORD['claude']}（记着做完了，里面却没有设定码）", out)
            and out.count("没有警告") == 3)
        as_told("claude")
        out = s.admin("setup", answers=[START])
        verify("   as the tool says, it is renamed, and setup installs it again. The colleague works as before, and check is content", "装好了" in out
               and s.works("three") and s.admin("check").count("没有警告") == 4 and {k: p.pid for k, p in s.links.items()} == links)

        users, looked = s.machines["vm"] / USERS[1:], []

        def lose(q):
            """The script of the VM has removed the container. The tool looks whether he is gone, and cannot read the register."""
            if q["kind"] == "program" and q["args"][:1] == ["vm"]:
                looked.append(q)
                if len(looked) == 2:
                    users.chmod(0)
        s.hook = lose
        out = s.admin("remove", "three", rc=1, answers=[(r"移除 three？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        s.hook = None
        users.chmod(0o600)
        verify("remove has done its work, but the VM's register cannot be read when it looks: it does not say that he is gone, and names the file",
               re.search(rf"没有确认 three 的容器移除了.*\n +│ {USERS}（读不到：Permission denied）\n", out) and "three 已经移除" not in out)
        verify("   he is gone from both all the same: check has nothing to report", s.admin("check").count("没有警告") == 4 and not s.works("three"))
        out = s.admin("remove", "three", answers=[(r"也移除。\[y/N\]：", "y")])
        verify("   and the same remove says so, and has nothing on its list any more", "本来就没有 three" in out
               and "three" not in str(json.loads((s.conf / "unfinished.json").read_text())))


def lacking(entry):
    """A progress record that says as before what is done, but this entry is not in it any more."""
    def spoil(p):
        record = json.loads(p.read_text())
        p.write_text(json.dumps({**record, "direct": without(record["direct"], entry)} if entry in record["direct"] else without(record, entry)))
    return spoil


def scenario_hollow():
    """The record of the jump says that all is done, but what its script needs of that is not in it. It is found when it goes in the last moment of a check, and when
    it was not there from the start: by setup --check-only and all the others. Nothing is changed, and no script is started on it."""
    with site() as s:
        installed(s)
        code = usercode(s, "three")
        use(s, "three", s.admin("add", answers=[("  > ", code), START]))
        settings, record, whole = s.conf / "settings.json", s.machines["jump"] / RECORD["jump"][1:], trees(s)
        kept = settings.read_text()
        for entry, what in (("tunnel", " tunnel 这一项"), ("claude", " claude 这一项"), ("direct", " direct 这一项"), ("from", " direct 的 from"),
                            ("hostkey", " direct 的 hostkey"), ("first", " direct 的 first")):
            why = rf"│ {RECORD['jump']}（记着做完了，里面却没有{what}）\n"
            to_do = "先登录那台查明，有备份就放回去；没有的话，把它改名成 jump.json.bad，执行 setup 从头设定这一台"
            with spoilt(s, False, {("jump", RECORD["jump"]): lacking(entry)}):
                out = s.admin("check", rc=1)
            verify(f"the script of the jump has found nothing wrong, and then its record has no {entry} any more: check says at the end that it cannot be used and "
                   "why, that the users were not compared either, and its exit code is 1", re.search(
                       rf"！ *跳板机 +要处理的\n +设定脚本的进度记录不能用，所以没有核对装好的地址和设置是不是相同，状态未知。.*\n +{why}", out)
                   and re.search(r"！ *用户 +跳板机和 VM 的登记没有核对，状态未知：跳板机的登记没有读到，或不能用，原因在上面", out) and out.count("没有警告") == 3)
            with spoilt(s, True, {("jump", RECORD["jump"]): lacking(entry)}):
                lacks = record.read_bytes()

                def untouched():
                    return record.read_bytes() == lacks and "jump" not in [x[0] for x in s.asked] and not any(role == "jump" for role, _ in s.ran)
                for cmd, answers in ((("setup", "--check-only"), []), (("setup",), []), (("add",), [("  > ", code)]), (("remove", "three"), []), (("check",), [])):
                    s.asked.clear(), s.ran.clear()
                    out = s.admin(*cmd, rc=1, answers=answers)
                    verify(f"{entry} is not there from the start, {' '.join(cmd)}: the exit code is 1, with the file, the reason and what to do. The script of the "
                           "jump is not started, and nothing is changed", re.search(why, out) and to_do in out and untouched() and "预检通过" not in out
                           and "开始？" not in out and ("预检没有通过，没有改任何东西" in out) == (cmd[0] == "setup") and out.count("没有警告") == 3 * (cmd[0] == "check"))
                settings.write_text(json.dumps(without(json.loads(kept), "installed")))
                s.asked.clear(), s.ran.clear()
                out = s.admin("check", rc=1)
                settings.write_text(kept)
                verify("   check, on a Mac that has not finished an installation of its own: the same. The script would take steps back that are done, and write "
                       "that down", re.search(why, out) and to_do in out and untouched() and out.count("没有警告") == 3)
        verify("everything is back: nothing has changed on any of the four by all this, and all is well", difference(whole, trees(s)) == {}
               and "预检通过" in s.admin("setup", "--check-only") and s.admin("check").count("没有警告") == 4)
        good = record.read_text()
        record.write_text(json.dumps({**json.loads(good), "from": "192.0.2.7"}))
        s.asked.clear()
        verify("a jump whose Switch has been given up: its script leaves from behind in the record. That is no jump that goes over a Switch, and all is well",
               "预检通过" in s.admin("setup", "--check-only") and s.admin("check").count("没有警告") == 4 and "jump" in [x[0] for x in s.asked])
        out = s.admin("setup")
        verify("   setup goes through to the end, and finds nothing to do", out.count("已经装好，只核对") == 4 and "没有要处理的地方" in out
               and json.loads(record.read_text()) == {**json.loads(good), "from": "192.0.2.7"})
        record.write_text(json.dumps(without(json.loads(good), "hop1")))
        for cmd in (("setup", "--check-only"), ("check",)):
            out = s.admin(*cmd, rc=1)
            verify(f"the script can do without hop1, and its menu puts it right. {' '.join(cmd)} says that it is not on record, and what to do", "地址改了" in out
                   and "改名" not in out and re.search(r"│ 跳板机给 Claude 服务器连的地址：装好的是 （没有记着），设置里是 \S+\n", out))
        old = json.dumps(without(json.loads(good), "tunnel", "direct", **{"done": ["claude", "from", "relay", "site"], "from": "192.0.2.7"}))
        record.write_text(old)
        settings.write_text(json.dumps(without(json.loads(kept), "installed")))
        for cmd, said, answers in ((("setup", "--check-only"), "这台设定的是经 Switch 的路线，这个工具只处理直连", []), (("check",), "跳板机设定的是经 Switch 的路线，这个工具只处理直连", []),
                                   (("add",), "跳板机还没有装好这一版：先执行 setup", [("  > ", code)]), (("remove", "three"), "跳板机还没有装好这一版：先执行 setup", [])):
            s.asked.clear()
            out = s.admin(*cmd, rc=1, answers=answers)
            verify(f"a jump that an early version of the kit has set up over a Switch has no tunnel on record either, and is in use. {' '.join(cmd)}: it is not "
                   "called damaged, nobody is told to put its record away, and its script does not start and take the steps back", said in out and "改名" not in out
                   and "jump" not in [x[0] for x in s.asked] and record.read_text() == old)
        settings.write_text(kept)
        out = s.admin("add", rc=1, answers=[("  > ", code)])
        record.write_text(good)
        verify("   the same for a Mac that has installed another one before", "跳板机设定的是经 Switch 的路线，这个工具只处理直连" in out and "改名" not in out)


def scenario_starts():
    """What the tool does before a role script starts a program, command by command, with the real pack and its real units, but without a site."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    names = "vm-firewall.sh", "tp-vm-check.py", "tp-direct-change.py", "firewall.sh", "check-containers.py", "tp-gpu-export.py", "setup-relay.sh"
    part = tool.BRIDGE[tool.BRIDGE.index("def programs(words):"):tool.BRIDGE.index("def start(cmd")]

    class Names(dict):
        def __missing__(self, name):                    # what is only known when the script runs
            return ()
    for role, script, places in (("gpu", "gpu-side.py", 22), ("jump", "claude-side.py", 2)):
        with zipfile.ZipFile(io.BytesIO(tool.packs()[role][0])) as z:
            text, read = z.read(f"tp-gpu-kit/{script}").decode(), {n: z.read(n) for n in z.namelist()}
        scope = dict(os=os, re=re, read=read, test="", places={"/kit/": "", "/srv/tp-vm/": "host/", "/srv/tp-gpu/build/": "container/"})
        exec(part, scope)
        starts, missed = 0, []
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            how, what = ast.unparse(node.func), ast.unparse(node.args[0])
            if (how in ("subprocess.Popen", "os.system", "os.popen") or re.match(r"os\.(exec|spawn|posix_spawn)", how)
                    or how.startswith("subprocess.") and how != "subprocess.run"):
                missed += [what] * any(x in what for x in names)            # what the tool does not see
            elif how in ("run", "subprocess.run") and isinstance(node.args[0], ast.List) and (any(x in what for x in names) or "RELAY" in what
                                                                                                   and "tp-gpu-kit/relay/setup-relay.sh" in read):
                words = eval(what, {"__builtins__": {}}, Names(os=os, str=str, P=lambda x: x, KIT="/kit", BUILD="/srv/tp-gpu/build",
                                                               RELAY="/kit/relay/setup-relay.sh", script="/srv/tp-vm/vm-firewall.sh"))
                found = scope["programs"]([str(x) for x in words])
                starts += 1
                missed += [what] * (len(found) != 1 or found[0][1] not in {n[11:] for n in read} or Path(found[0][0]).name != Path(found[0][1]).name)
        verify(f"{script}: at each of the {places} places where it starts a program of the kit, the tool knows which one it is",
               starts == places and missed == [])

    # the role script that is replaced here runs these commands, one after the other
    stub = ("import json, os, subprocess\nfor cmd in json.load(open(os.environ['TP_SETUP_TEST'] + '/commands')):\n"
            "    if cmd[0] == 'ask':\n        input(cmd[1])\n        continue\n"
            "    if cmd[0] == 'may':\n        try:\n            subprocess.run(cmd[1:], text=True, capture_output=True, timeout=.3)\n"
            "        except (OSError, ValueError, subprocess.TimeoutExpired):\n            pass\n        continue\n"
            "    r = subprocess.run(cmd, text=True, capture_output=cmd[0] != 'sh')\n    print('ENDED', r.returncode, flush=True)\n")
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        d = Path(d)
        with zipfile.ZipFile(io.BytesIO(tool.packs()["gpu"][0])) as z:
            z.extractall(d / "home")
        kit, log, tools = d / "home/tp-gpu-kit", d / "started", d / "bin"
        for p in (d / "home", *(d / "home").rglob("*")):
            p.chmod(0o700 if p.is_dir() else 0o600)
        (kit / "gpu-side.py").write_text(stub)
        tools.mkdir()
        for name in ("systemctl", "docker"):
            (tools / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n')
        # the kernel keeps 15 bytes of the name of a program, which may end in the middle of a character; ss prints them as they are
        (tools / "ss").write_text("""#!/bin/sh\nprintf '0 0 192.0.2.1:1 192.0.2.2:2 users:(("tp\\350\\263\\207\\346\\226\\231\\344",pid=9,fd=4))\\n'\n""")
        for x in tools.iterdir():
            x.chmod(0o755)
        # programs that say when they are really started; one that is killed, one that fails
        body = {"vm-firewall.sh": f'echo "vm-firewall.sh $*" >> {log}\necho all is there\n', "firewall.sh": f'echo "firewall.sh $*" >> {log}\nkill -9 $$\n',
                **{x: f'import sys\nopen("{log}", "a").write(" ".join(["{x}", *sys.argv[1:]]) + "\\n")\n' for x in (
                    "tp-vm-check.py", "tp-direct-change.py", "tp-gpu-export.py")},
                "check-containers.py": f'import sys\nopen("{log}", "a").write("check-containers.py\\n")\nsys.exit("Docker does not answer")\n'}
        places = {"gpu": ("srv/tp-vm", "host"), "vm": ("srv/tp-gpu/build", "container")}
        for place, part in places.values():
            (d / place).mkdir(parents=True)
            for name in body:
                if (kit / part / name).exists():
                    (kit / part / name).write_text(body[name])
        want = {p.relative_to(d / "home").as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in kit.rglob("*") if p.is_file()}

        def run(key, *commands, change=None, how="another", strict=False, ask=False):
            """What the role script gets back for these commands, what was really started, and what the tool has on record of it."""
            place, part = places[key]
            for name in body:
                (d / place / name).unlink(missing_ok=True)
                if (kit / part / name).exists():
                    shutil.copy(kit / part / name, d / place / name)
            if change:
                at = d / place / change
                {"another": lambda: at.write_text(at.read_text() + "\n"), "gone": at.unlink,
                 "a link": lambda: (at.unlink(), at.symlink_to(kit / part / change))}[how]()
            log.write_text("")
            (d / "commands").write_text(json.dumps([[str(d) + x if x.startswith("/srv/") else x for x in c] for c in commands]))
            server = tool.Local(key, "x", d / "sock")
            server.home, server.uid, server.script, server.want = str(d / "home"), 0, "tp-gpu-kit/gpu-side.py", want
            tool.ENV.update(TP_SETUP_TEST=str(d), PATH=f"{tools}:{os.environ['PATH']}")
            talk = tool.Talk(server, strict=strict, ask=ask)
            return ([int(x) for x in re.findall(r"(?m)^ENDED (\d+)$", talk.text)], log.read_text().splitlines(),
                    [tool.failure(x).replace(str(d), "") for x in talk.ran if tool.failure(x)])
        host, box = "/srv/tp-vm", "/srv/tp-gpu/build"
        guard, wall = ["python3", "-I", f"{host}/tp-vm-check.py", "guard"], ["sh", f"{host}/vm-firewall.sh", "status"]
        verify("a program that is installed as it is in the pack: it is started once, and its exit code comes back", run("gpu", wall, guard) == (
            [0, 0], ["vm-firewall.sh status", "tp-vm-check.py guard"], []))
        fire, look = ["sh", f"{box}/firewall.sh", "status"], ["python3", "-I", f"{box}/check-containers.py"]
        verify("one that is killed without a word, and one that finds something: both are on record, although the script goes on",
               run("vm", fire, look)[1:] == (["firewall.sh status", "check-containers.py"], [
                f"sh {box}/firewall.sh status（结束码 137，没有说明原因，状态未知）", f"python3 -I {box}/check-containers.py（结束码 1，Docker does not answer）"]))
        for how, why in (("another", "和这一版不同"), ("a link", "和这一版不同"), ("gone", "不见了")):
            for key, name, cmd, other in (("gpu", "vm-firewall.sh", wall, guard), ("gpu", "tp-vm-check.py", guard, wall),
                                          ("vm", "firewall.sh", fire, look), ("vm", "check-containers.py", look, fire)):
                rc, started, said = run(key, cmd, cmd, other, change=name, how=how)
                after = [Path(look[-1]).name] if other is look else [f"{Path(other[-2]).name} {other[-1]}"]
                verify(f"{name} is {how if how != 'another' else 'another one'}: it is not started, not at the second attempt either, and the next program is",
                       rc[:2] == [126, 126] and started == after
                       and said[:2] == [f"{' '.join(cmd)}（{name} {why}，没有执行它，状态未知）"] * 2)

        noted = tool.LOG = io.StringIO()

        def ends(*commands, **more):
            """What ends the run too early, if anything does, and what the tool has shown until then."""
            shown, why = io.StringIO(), None
            with contextlib.redirect_stdout(shown):
                try:
                    run(*commands, **more)
                except (tool.Halt, tool.Quit) as e:
                    why, e.said = e, getattr(e, "said", "").replace(str(d), "")
            return why, shown.getvalue().replace("\n    │ ", "").replace(str(d), "")        # the tool folds long lines
        # while something is being set up, the tool does not go on after that
        stops, _ = ends("vm", look, change="check-containers.py", strict=True)
        verify("while the tool sets something up, it stops there, names the program and says what to do",
               log.read_text() == "" and "没有执行它" in str(stops) and "README 第 9 节" in str(stops) and "check-containers.py 和这一版不同" in stops.said)
        verify("   and it goes on when everything is as in the pack", run("gpu", wall, guard, strict=True)[:2] == (
            [0, 0], ["vm-firewall.sh status", "tp-vm-check.py guard"]))
        put_back = ["cp", str(kit / "host/tp-vm-check.py"), f"{host}/tp-vm-check.py"]
        verify("   also when the script itself has put this version there meanwhile: an older one was refused, and nobody has to look into that",
               ends("gpu", guard, put_back, guard, change="tp-vm-check.py", strict=True) == (None, "") and log.read_text() == "tp-vm-check.py guard\n")
        verify("   the daily check does say it", "没有执行它" in run("gpu", guard, put_back, change="tp-vm-check.py")[2][0])
        verify("ss names a program whose name was cut in the middle of a character: its answer is read all the same, and nothing is said to have failed",
               run("gpu", ["ss", "-Htnp"], guard) == ([0, 0], ["tp-vm-check.py guard"], []))

        # what the script of the jump finds and does not say: the tool asks the script's own functions, after the script has ended, and only where it is told to
        (kit / "gpu-side.py").write_text(stub + """
looks = json.load(open(os.environ['TP_SETUP_TEST'] + '/looks'))
def relay_logins():
    now = looks.pop(0)
    print('LOOKED', flush=True)
    for cmd in now.get('runs', ()):
        subprocess.run(cmd, text=True, capture_output=True)
    if 'fails' in now:
        raise RuntimeError(now['fails'])
    return [{'peer': '192.0.2.5:' + x['pid'], 'key': '', 'early': True, 'new': False, **x, 'ports': set(x.get('ports', ()))} for x in now['logins']]
def listed():
    return [{'name': 'bob', 'to': 24223}, {'name': '', 'to': 24224}, {'name': 'carol', 'to': None}]
def registered_port(k):
    return k['to']
ENTRY_HOST = '127.0.0.1'
""")
        want["tp-gpu-kit/gpu-side.py"], bridge = hashlib.sha256((kit / "gpu-side.py").read_bytes()).hexdigest(), tool.BRIDGE
        tool.BRIDGE = bridge.replace("time.sleep(3)", "time.sleep(.1)")

        def looked(*looks, before=(), **more):
            """What the tool knows afterwards: the logins, why nobody knows, the commands that failed, and how often it looked."""
            (d / "looks").write_text(json.dumps(looks))
            seen, talk = [], tool.Talk

            class Seen(talk):
                def __init__(self, *a, **kw):
                    seen.append(self)
                    super().__init__(*a, **{"logins": True, **more, **kw})
            tool.Talk = Seen
            try:
                failed = run("gpu", *before)[2]
            finally:
                tool.Talk = talk
            told = [re.fullmatch("从 (?:192.0.2.5|127.0.0.1):([0-9]+) 连来的登录（PID \\1）(?:，连着 (.*) 的入口)?", x) for x, _ in seen[0].odd]
            assert all(told) and [bool(x[2]) for x in told] == [who for _, who in seen[0].odd], seen[0].odd
            return [(x[1], x[2] or "") for x in told], seen[0].blind, failed, seen[0].text.count("LOOKED")
        bob, nobody, nameless = {"pid": "1", "ports": [24223]}, {"pid": "2"}, {"pid": "3", "ports": [24223, 24224]}
        rest = {"pid": "4", "key": "SHA256:x"}, {"pid": "5", "early": False}, {"pid": "6", "new": True}
        every = {"logins": [bob, nobody, nameless, *rest]}
        verify("logins on the jump made with nobody knows which key: they are listed, with the name of whoever the entries they use belong to, all of them",
               looked(every, every) == ([("1", "bob"), ("2", ""), ("3", "")], "", [], 2))
        verify("   one that comes from the machine itself: its own port is not an entry it uses", looked(*[{"logins": [
            {"pid": "7", "peer": "127.0.0.1:7", "ports": [7, 24223]}, {"pid": "8", "peer": "127.0.0.1:8", "ports": [8]}]}] * 2) == (
                [("7", "bob"), ("8", "")], "", [], 2))
        verify("   one that was just ending is not among them", looked(every, {"logins": [nobody]}) == ([("2", "")], "", [], 2))
        verify("   there is none: that needs one look", looked({"logins": rest}) == ([], "", [], 1))
        verify("   where the answer is of no use, nobody looks", looked(logins=False) == ([], "", [], 0))
        verify("   it cannot be seen: the reason", looked({"fails": "ps does not answer"}) == ([], "ps does not answer", [], 1)
               and looked(every, {"fails": "ps does not answer"}) == ([], "ps does not answer", [], 2))
        shot = ["sh", "-c", "kill -9 $$"]
        dead = ["sh -c kill -9 $$（结束码 137，没有说明原因，状态未知）"]
        verify("   one of its commands is killed: that is named, and not that all the logins are strange", looked(
            {"logins": [nobody], "runs": [shot]}, every) == ([], "", dead, 2))
        verify("   the script itself had one that was killed: that is named, and the logins as well", looked(every, every, before=[shot]) == (
            [("1", "bob"), ("2", ""), ("3", "")], "", dead, 2))
        (kit / "gpu-side.py").write_text(stub)
        want["tp-gpu-kit/gpu-side.py"], tool.BRIDGE = hashlib.sha256(stub.encode()).hexdigest(), bridge

        killed = f"sh {box}/firewall.sh status（结束码 137，没有说明原因，状态未知）"
        found = f"python3 -I {box}/check-containers.py（结束码 1，Docker does not answer）"
        stops, _ = ends("vm", fire, look, strict=True)
        verify("a check is killed while the tool sets something up, and the script goes on: the tool stops after that and names what did not succeed",
               log.read_text().split("\n")[:2] == ["firewall.sh status", "check-containers.py"] and "状态未知，先停在这里" in str(stops)
               and stops.said == f"{killed}\n{found}")
        other = f"python3 -I {box}/check-containers.py（check-containers.py 和这一版不同，没有执行它，状态未知）"
        stops, shown = ends("vm", fire, look, change="check-containers.py", strict=True)
        verify("   one is killed, the next is another one: to put the pack's own back is only said about the one that is another", "换回来：" in str(stops)
               and stops.said == other and shown.endswith(f"  ！VM 上另外有程序没有执行成功：{killed}\n"))
        tool.UNSURE.clear()
        stops, shown = ends("vm", look, strict=True)
        verify("   one that finds something is shown, the tool goes on, and knows of it at the end", stops is None and len(tool.UNSURE) == 1
               and shown == f"  ！VM 上有程序没有成功，脚本照样往下做了：{found}\n")
        stops, _ = ends("vm", fire, ["sh", "-c", "echo '✗ something else'; exit 1"], strict=True)
        verify("   the script itself fails later on, for another reason: the one that was killed is named as well",
               str(stops) == "VM上的脚本没有做完，原因在上面。没有执行成功的有：" and stops.said == killed)

        def stop(*_):
            until.append(noted.getvalue().replace(str(d), ""))
            raise KeyboardInterrupt
        enter, tool.enter = tool.enter, stop
        for cmd, what, more, why in ((fire, "was killed", {}, killed), (look, "is another one", {"change": "check-containers.py"}, other)):
            until = []
            noted.truncate(0)
            stops, shown = ends("vm", cmd, ["ask", "start all containers again? [y/N] "], strict=True, ask=True, **more)
            verify(f"a program {what}, and at the next question the administrator stops: that is said before the tool ends", isinstance(stops, tool.Quit)
                   and "已经停下" in str(stops) and shown.endswith(f"  ！停下以前，VM 上有程序没有执行成功：{why}\n"))
            verify("   it was in the log at once: also when the window is closed at that question", why in until[0])
        tool.enter = enter
        for strict in (True, False):
            for at in (1.5, 2):
                threading.Timer(at, os.kill, (os.getpid(), signal.SIGINT)).start()
            stops, shown = ends("vm", fire, ["sleep", "4"], strict=strict)
            verify(f"{'while the tool sets something up' if strict else 'during the check'}, the administrator does not wait for a program that is still "
                   "running: nothing is wrong with that one, only the one before it is named", isinstance(stops, tool.Quit) and "已经断开" in str(stops)
                   and shown.endswith(f"  ！停下以前，VM 上有程序没有执行成功：{killed}\n"))

        def looked(cmd, *codes, own=""):
            return [tool.reads({"own": own, "cmd": cmd, "why": "", "rc": x, "said": ""}) for x in codes]
        verify("a look-up that was killed, could not start or took too long was not made, whatever it is; 255 is what ssh says itself",
               looked("ssh-keygen -y -f x", 0, 1, 255, 126, 127, 137, None) == [False] * 3 + [True] * 4
               and looked("journalctl -b -o json", 0, 1) == looked("ss -Htnp", 0, 1) == [False, True]
               and looked("systemctl is-active x", 0, 1, 3, 4) == [False, True, False, False] and looked("x.py", 137, own="host/x.py") == [False])
        for cmd, why in ((["sleep", "5"], "0.3 秒没有做完"), (["no-such-program"], "没有 no-such-program"), (["printf", "\\344"], "回答里有读不懂的字")):
            verify(f"   the same when the script itself goes on without an answer ({why}): the reason is given",
                   run("vm", ["may", *cmd], look)[2] == [f"{' '.join(cmd)}（没有执行完，状态未知：{why}）", found])
        # it does not come to its end
        (tools / "virsh").write_text("#!/bin/sh\nexec sleep 8\n")
        (tools / "virsh").chmod(0o755)
        silent, tool.SILENT = tool.SILENT, 3
        stops, _ = ends("vm", fire, look, ["docker", "ps"], ["virsh", "list"])
        tool.SILENT = silent
        verify("a command never ends: it is named, and so is what did not succeed before", "没有回应，没有检查完" in str(stops)
               and stops.said == f"{killed}\n{found}\nvirsh list（没有执行完，状态未知）")
        for strict in (False, True):
            stops, _ = ends("gpu", wall, ["sh", "-c", "kill -9 $PPID"], ["sleep", "1"], change="vm-firewall.sh", strict=strict)
            verify(f"the tool's program over there is killed{' while something is set up' if strict else ''}: what was refused before is still said",
                   "没有执行完" in str(stops) and stops.said.startswith(f"sh {host}/vm-firewall.sh status（vm-firewall.sh 和这一版不同，没有执行它，状态未知）")
                   and ("没有执行完" in stops.said) != strict)
        # what a service would run counts as well
        change = ["systemctl", "start", "tp-direct-change.service"]
        for key, cmd, name in (("gpu", change, "tp-direct-change.py"), ("gpu", ["systemctl", "restart", "tp-vm-guard.service"], "tp-vm-check.py"),
                               ("vm", ["systemctl", "start", "tp-gpu.service"], "check-containers.py"),
                               ("vm", ["systemctl", "restart", "tp-gpu.service"], "firewall.sh"),
                               ("vm", ["systemctl", "restart", "tp-gpu-export@3.service"], "tp-gpu-export.py"),
                               ("vm", ["systemctl", "stop", "tp-gpu-export@3.service"], "tp-gpu-export.py"),
                               ("vm", ["systemctl", "disable", "--now", "tp-gpu-export@3.service"], "tp-gpu-export.py")):       # when a colleague is removed
            verify(f"{' '.join(cmd)} would run {name}, which is another one: that is not done", run(key, cmd, change=name) == (
                [126], [], [f"{' '.join(cmd)}（{name} 和这一版不同，没有执行它，状态未知）"]))
            verify("   it is when the program is the right one", run(key, cmd) == ([0], [" ".join(cmd)], []))
        for name, *calm in (
                ("tp-gpu-export.py", "systemctl stop tp-gpu.service", "systemctl start tp-gpu.service", "systemctl disable tp-gpu-export@3.service"),
                ("check-containers.py", "systemctl stop tp-gpu.service", "systemctl show tp-gpu.service", "systemctl enable tp-gpu.service")):
            verify(f"   what does not run {name} is not held up", run("vm", *(x.split() for x in calm), change=name)[:2] == ([0] * len(calm), calm))
        (tools / "docker").write_text('#!/bin/sh\necho "Cannot connect" >&2\nexit 1\n')
        verify("another command that fails is on record too",
               run("vm", ["docker", "ps"], ["systemctl", "is-active", "x"])[2] == ["docker ps（结束码 1，Cannot connect）"])
        # the pack itself changes while the script is at work
        (kit / "gpu-side.py").write_text(stub.replace("import json, os, subprocess\n", "import json, os, subprocess\n"
                                                      "open(os.path.dirname(__file__) + '/host/vm-firewall.sh', 'a').write('\\n')\n"))
        want["tp-gpu-kit/gpu-side.py"] = hashlib.sha256((kit / "gpu-side.py").read_bytes()).hexdigest()
        rc, started, said = run("gpu", ["sh", str(kit / "host/vm-firewall.sh"), "status"])
        verify("a program of the pack that is changed after the pack was compared is not started either", (rc, started) == ([126], [])
               and "vm-firewall.sh 和这一版不同，没有执行它" in said[0])


def scenario_judged():
    """Which of the connections to a container were made with another key: from what sshd has put on record and when each of them began."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        new, old = lab.key(Path(d) / "new"), lab.key(Path(d) / "old")
        keys = Path(d) / "srv/tp-gpu/user1/keys/authorized_keys"
        keys.parent.mkdir(parents=True)
        keys.write_text(f"{new} tp:x\n")
        now, booted = time.time(), time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        written = now - 100
        os.utime(keys, (written, written))
        scope, before = {}, sys.argv
        sys.argv = ["-c", "nonce", "1", "look", f"{new} tp:x"]
        try:
            exec(tool.CLOSE[:tool.CLOSE.index("\ntry:\n    have = links()")], scope)
        finally:
            sys.argv = before
        scope["P"] = lambda path: d + path

        logins = scope["logins"]

        def judged(began, *lines, since=-9000, why="", takes=0):
            """What becomes of a connection that began so many seconds after the change, with these lines about its port: [(seconds after the change, key)].
            since: when the record that is still there begins. takes: how many seconds it takes to read it."""
            one = ("192.0.2.7", 40000, "socket:[1]")
            said = {one[:2]: [(written + at, fingerprint(key)) for at, key in lines]} if lines else {}
            scope["logins"] = lambda: time.sleep(takes) or (({}, 0, why) if why else (said, written + since, ""))
            gone, unsure, reason = scope["judge"]({one: {4711: written + began - booted, 4712: written + began + 1 - booted}})
            assert gone | unsure <= {one} and not gone & unsure and (not why or reason == why)
            return "old" if gone else "unsure" if unsure else "stays"
        for what, want, *how in (
                ("the new key, at once", "stays", 0, (0, new)), ("the new key, one second after the change", "stays", 1, (1, new)),
                ("the new key, three seconds after it", "stays", 3, (4, new)), ("the new key, the login took half a minute", "stays", 5, (34, new)),
                ("the old key, long before", "old", -5000, (-4999, old)), ("the old key, a moment before", "old", -.5, (0, old)),
                ("the old key, while the list was being replaced", "old", .1, (.2, old)),
                ("the old key, and a line that he has added", "old", -5, (-4, old), (1, new)),
                ("the old key, but his own line has pushed the true one out", "unsure", -5, (1, new)),
                ("   the same, and he had come only half a second before the change", "unsure", -.5, (.5, new)),
                ("no line, although the record goes back that far: somebody has set the clock", "unsure", 50),
                ("the same port as an earlier login with the old key", "stays", 50, (-7200, old), (50, new)),
                ("the same port, and no line of its own", "unsure", 50, (-7200, old)),
                ("just connected, and not logged in yet", "stays", 95), ("the same, on a port that was used before", "stays", 95, (-7200, old))):
            verify(f"{what}: {want}", judged(*how) == want)
        verify("a long record takes a while to read: that does not shift when the connections began",
               [judged(1, (1, new), takes=2.5), judged(3, since=55, takes=2.5)] == ["stays"] * 2)
        verify("the record begins later, its older part was dropped: who came two seconds after the change or later can only have the new key",
               [judged(x, since=55) for x in (-5000, 1, 3, 50)] == ["unsure", "unsure", "stays", "stays"])
        verify("   but not when it has a line about the same port, from another time", judged(50, (59, new), since=55) == "stays"
               and judged(5, (59, new), since=55) == "unsure")
        verify("the record cannot be read: nothing is known about any of them", {judged(x, why="docker logs (1)") for x in (-5, 1, 3, 50, 95)} == {"unsure"})
        for what, change in (("has a second key", lambda: keys.write_text(f"{new} tp:x\n{old} tp:x\n")), ("is empty", lambda: keys.write_text("")),
                             ("ends its line in another way", lambda: keys.write_bytes(f"{new} tp:x\r\n".encode())),
                             ("ends in the middle", lambda: keys.write_text(new[:40])), ("is no text", lambda: keys.write_bytes(b"\xff\xfe\n")),
                             ("is gone", keys.unlink)):
            change()
            if keys.exists():
                os.utime(keys, (written, written))
            verify(f"the list {what}: nobody knows any more when it was the right one. Another key on record still counts, everything else is unknown",
                   [judged(5, (5, x)) for x in (new, old)] == ["unsure", "old"] and {judged(50, since=55), judged(95), judged(50)} == {"unsure"})

        # the record as docker prints it: it begins each line with the time. A program in the container can write there too, but not that time
        (Path(d) / "docker").write_text("#!/bin/sh\ncat " + d + "/record\n")
        (Path(d) / "docker").chmod(0o755)
        line = "Accepted publickey for x from 192.0.2.7 port {} ssh2: ED25519 {}\r\n".format
        (Path(d) / "record").write_bytes("".join((
            "2026-01-02T03:04:05.123456789Z Server listening on 0.0.0.0 port 2222.\r\n",
            "2026-01-02T03:04:06.123456789Z " + line(40000, fingerprint(old)),
            "2026-01-02T04:00:00.000000001Z x\r2026-01-02T03:04:06.5Z " + line(40000, fingerprint(new)),
            "2026-01-02T04:00:01.000000001Z x\r9999-99-99T99:99:99.5Z " + line(40000, fingerprint(new)),
            "2026-01-02T04:00:02.000000001Z " + line("9" * 5000, fingerprint(new)),
            "2026-01-02T04:00:03.000000001Z x" + line(40001, fingerprint(new)),
            "2026-01-02T04:00:04.000000001Z " + line(40002, fingerprint(new)))).encode() + b"2026-01-02T04:00:05.1Z \xff\xfe\n")

        def recorded():
            path, os.environ["PATH"] = os.environ["PATH"], f"{d}:{os.environ['PATH']}"
            try:
                return logins()
            finally:
                os.environ["PATH"] = path
        at = 1767323045                                     # 2026-01-02T03:04:05Z
        want = {("192.0.2.7", 40000): [(at + 1, fingerprint(old))], ("192.0.2.7", 40002): [(at + 3359, fingerprint(new))]}, at, ""
        verify("only a true line of the record counts as a login, with the time that docker has given it: no time that a program made up, no odd number",
               recorded() == want)
        there = Path(d) / "record"
        there.write_bytes(re.sub(rb"(?m)^(2026-01-02T)(\d\d)(\S+)Z ", lambda m: b"%s%02d%s+08:00 " % (m[1], int(m[2]) + 8, m[3]), there.read_bytes()))
        verify("   the same when docker writes the time of the machine's own time zone, as older versions do",
               b"2026-01-02T11:04:05.123456789+08:00 Server" in there.read_bytes() and recorded() == want)

        def kernel(ip, port):
            """The way /proc/net/tcp and tcp6 have it: each four bytes the other way round."""
            raw = socket.inet_pton(socket.AF_INET6 if ":" in ip else socket.AF_INET, ip)
            return "".join(raw[i:i + 4][::-1].hex() for i in range(0, len(raw), 4)).upper() + f":{port:04X}"
        ends = [scope["end_of"](kernel(x, 40000)) for x in ("172.31.251.1", "::ffff:172.31.251.1", "2001:db8::7")]
        verify("addresses are read the way the kernel writes them", kernel("127.0.0.1", 2222) == "0100007F:08AE"
               and ends == [("172.31.251.1", 40000), ("172.31.251.1", 40000), ("2001:db8::7", 40000)])


def scenario_looks():
    """add looks at the open connections until nothing is unknown any more. Each time somebody may have come, and a part of the record of the logins may be
    gone. What was seen once stays known: who came with another key ends, and who came with the present one is not ended, although the administrator gave them up
    while nobody could tell. The real add and the real program for the VM; only the connections and the record are made up.
    The names in brackets are those of the fourth review's own program."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    main = tool.CLOSE.index("\ntry:\n    have = links()")
    parts = [compile(x, "CLOSE", "exec") for x in (tool.CLOSE[:main], tool.CLOSE[main:])]
    clock = SimpleNamespace(**{k: getattr(time, k) for k in ("time", "monotonic", "clock_gettime", "CLOCK_BOOTTIME")}, sleep=lambda seconds: None)
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        tool.CONF = Path(d) / "mac"
        tool.CONF.mkdir()
        new, old = lab.key(Path(d) / "new"), lab.key(Path(d) / "old")
        keys = Path(d) / "srv/tp-gpu/user1/keys/authorized_keys"
        keys.parent.mkdir(parents=True)
        keys.write_text(f"{new} tp:x\n")
        tool.read_code = lambda kind: (kind, {"name": "x", "key": new})
        tool.ready = lambda site, key: {"x": {"entry": 1}} if key == "jump" else [
            {"name": "x", "key": new, "active": True, "provisioning": None, "hostkey": "H", "tunnel": "T", "n": 1, "port": 2222}]
        tool.apart, tool.container = (lambda site: ""), (lambda site, user: (True, True, []))

        def added(who, *looks, say="", ours=False, again=False):
            """One add for a colleague whose key stays the same. who: {letter: (when this connection began, when it was logged in, with which key)}, the times
            in seconds after the list of keys was written. looks: (when, who is there, who is on record; None: the record cannot be read), the last one goes on.
            say: the answers about those that nobody can tell, ^ is Ctrl-C. ours: the tool itself had changed the key and broke off. again: after another add."""
            seen, sent, asked, ended, opened = [], [], [], [], []
            if not again:
                (tool.CONF / "unfinished.json").unlink(missing_ok=True)
            if ours:
                tool.mark("close", "x", fingerprint(new))

            def call(program, n, act, line):
                assert program is tool.CLOSE and not opened
                at, there, record = looks[min(len(seen), len(looks) - 1)]
                now, told, ends = time.time(), [], {x: ("192.0.2.7", 41000 + ord(x), f"socket:[{ord(x)}]") for x in who}
                written = now - at
                os.utime(keys, (written, written))
                begun = written - now + time.clock_gettime(time.CLOCK_BOOTTIME)         # the same moment on the clock that processes are started by
                lines = {} if record is None else {ends[x][:2]: [(written + who[x][1], fingerprint(who[x][2]))] for x in record}
                since = min((when for v in lines.values() for when, _ in v), default=0)
                scope, before, sys.argv = {}, sys.argv, ["-c", "nonce", str(n), act, line]
                try:
                    exec(parts[0], scope)
                    scope.update(P=lambda path: d + path, time=clock, tell=lambda **said: told.append(said),
                                 links=lambda: {ends[x]: {ord(x): begun + who[x][0]} for x in there if x not in ended},
                                 logins=lambda: (lines, since, "docker logs (1)" if record is None else ""), stop=lambda pid, *_: ended.append(chr(pid)))
                    exec(parts[1], scope)
                finally:
                    sys.argv = before
                seen.append({chr(int(x.split("/")[2])): how for x, how in told[0]["links"].items()})
                sent.append({chr(int(x.rstrip("?").split("/")[2])) + "?" * x.endswith("?") for x in act.split()[1:]})
                return told[0]

            class Talk:
                text, given = "主機金鑰和開通碼裡的相同", {}

                def __init__(self, server, table=(), menu=(), codes=None):
                    opened.extend(menu if menu == ["開通同事"] else ())

                def code(self, kind):
                    return kind, {"name": "x", "key": new, "tunnel": "T", "hostkey": "H"}

            def yes(prompt):
                if not (m := re.search(r"看不出是哪一把金钥的 (\d+) 条，也一起断开？", prompt)):
                    return True
                asked.append(int(m[1]))
                if say[len(asked) - 1] == "^":
                    raise KeyboardInterrupt
                return say[len(asked) - 1] == "y"
            tool.Talk, tool.yes, shown = Talk, yes, io.StringIO()
            with contextlib.redirect_stdout(shown):
                try:
                    rc = tool.add({"jump": None, "vm": SimpleNamespace(call=call, by_hand="")}, None)
                except KeyboardInterrupt:
                    rc = 130
            sim.Site.shown = f"{shown.getvalue()}\n{seen}\nsent: {sent}\nended: {ended}, asked about: {asked}, exit code {rc}"
            return SimpleNamespace(rc=rc, seen=seen, sent=sent, asked=asked, ended="".join(sorted(ended)), code=bool(opened), text=shown.getvalue(),
                                   noted=bool(tool.marked("cut") or tool.marked("close")))
        # A and B come with the present key, right after it was changed, and B takes a while to log in. D and E are the same later on; O came with the old key
        # C came a little later: when there is no login of C yet, it is seen to be new, and that is all that can be said
        who = {"A": (1, 2, new), "B": (1.8, 9, new), "C": (3, 28, new), "D": (1.9, 30, new), "O": (-80, -79, old)}
        three = (1.4, "A", ""), (6, "AB", "A"), (90, "AB", "B")
        for name, what, say, ours, good in (("rotated3", "gives A up, and then B", "yy", False, "先前看不出来的 2 条"),
                                            ("retained", "gives A up and keeps B", "yn", False, "开始前看不出来的 1 条"),
                                            ("resume3", "is only asked about B, because the tool had changed the key itself and broke off", "y", True,
                                             "先前看不出来的 2 条")):
            r = added(who, *three, say=say, ours=ours)
            verify(f"[{name}] nobody can tell with which key A came. Then A is on record with the present one, and B has come. Then A's login is not on record any "
                   f"more. The administrator {what}: neither of them ends", r.seen == [{"A": "unsure"}, {"A": "sure", "B": "unsure"}, {"A": "unsure", "B": "sure"}]
                   and r.ended == "" and r.asked == [1] * len(say) and r.rc == 0 and r.code and not r.noted)
            verify("   the decision to end A if nobody can tell is not sent any more once A is known. Both are good, and that is said", "A?" in r.sent[1]
                   and "A?" not in r.sent[2] and f"✓ {good}，现在看得出是用这一把金钥登录的，留着" in r.text
                   and "条连接断开了" not in r.text and "照你选的，留着" not in r.text)
        r = added(who, *three, say="ny")
        verify("[first_n] the administrator keeps A, and A is known later on: A is not called unknown at the end, and the exit code is 0", r.ended == ""
               and r.rc == 0 and r.asked == [1, 1] and "照你选的，留着" not in r.text and "没有断开。" not in r.text)
        r = added(who, (1.4, "A", ""), (6, "AB", "A"), (20, "ABD", "B"), (90, "ABD", "D"), say="yyy")
        verify("one more comes at each look, and each time only the last login is on record: what was seen at any look counts to the end, nobody ends",
               [x.get("A") for x in r.seen] == ["unsure", "sure", "unsure", "unsure"] and [x.get("B") for x in r.seen] == [None, "unsure", "sure", "unsure"]
               and r.ended == "" and r.asked == [1, 1, 1] and r.rc == 0 and "先前看不出来的 3 条" in r.text)
        r = added(who, (1.4, "A", ""), (6, "AB", "A"), (90, "AB", None), say="yy")
        verify("the whole record cannot be read at the last look: A was seen and stays, B was never seen and ends, as the administrator said",
               r.ended == "B" and r.rc == 0 and "✓ 看不出是用哪一把金钥登录的 1 条连接断开了" in r.text)
        r = added(who, (1.4, "AO", None), (6, "ABO", "AO"), (90, "AB", "B"), say="yy")
        verify("an old one is among those given up: it ends as soon as it is seen, and only that one", r.ended == "O" and r.asked == [2, 1] and r.rc == 0
               and "换金钥以前登录的连接都断开了，旧的金钥进不来" in r.text and "先前看不出来的 2 条" in r.text)
        for answer, ended, rc in (("n", "B", 1), ("y", "BC", 0)):
            r = added(who, (4, "C", None), (12, "BC", ""), (20, "BC", None), say="yy" + answer)
            verify("C was given up while the record could not be read. Then C is seen to be logging in, so it does not end, and the decision is used up: when nobody "
                   f"can tell any more, the administrator is asked about C again ({answer})", [x["C"] for x in r.seen] == ["unsure", "new", "unsure", "unsure"]
                   and ["C?" in x for x in r.sent] == [False, True, False, answer == "y"] and r.asked == [1, 1, 1] and (r.ended, r.rc) == (ended, rc))
        r = added(who, (4, "C", None), (12, "BC", ""), (20, "BC", None), (60, "D", None), (90, "CD", None), say="yyyy")
        verify("   the new decision about C is not used up by what was seen before it: C is overlooked once, and ends at the look after that, without one more "
               "question", (r.ended, r.rc, r.asked) == ("BCD", 0, [1, 1, 1, 1]) and ["C?" in x for x in r.sent] == [False, True, False, True, True])
        verify("   nothing untrue is said about C, who had been asked about before the start", r.text.count("状态未知。开始以前没有说过这几条，所以先不开通") == 2
               and r.text.count("状态未知。所以先不开通") == 1)
        r = added(who, (4, "C", None), (12, "C", ""), say="y")
        verify("   if nobody else is unknown at that look, it is the last one, and C is not asked about again", (r.ended, r.rc, r.asked) == ("", 0, [1])
               and "开始前看不出来的 1 条，现在看得出是用这一把金钥登录的，留着" in r.text)
        for what, looks, say, rc, ended, asked, *more in (
                ("[stable3] A and B stay on record: neither ends", ((1.4, "A", ""), (6, "AB", "A"), (90, "AB", "AB")), "yy", 0, "", [1, 1]),
                ("[two] A was unknown and is on record at the second look: that is all", ((1.4, "A", ""), (6, "A", "A")), "y", 0, "", [1]),
                ("A has only come since the start and is on record at the second look, not at the third: only B is asked about, and nobody ends",
                 ((1.4, "", ""), (6, "AB", "A"), (90, "AB", "B")), "yy", 0, "", [1]),
                ("[keep] nobody can ever tell about B, and the administrator keeps B: that is said, and the exit code is 1",
                 ((1.4, "A", "A"), (6, "AB", "A"), (90, "AB", "A")), "n", 1, "", [1], "照你选的，留着 1 条看不出是用哪一把金钥登录的，状态未知"),
                ("[cut] or gives B up: only B ends", ((1.4, "A", "A"), (6, "AB", "A"), (90, "AB", "A")), "y", 0, "B", [1]),
                ("[swap] A was given up and has gone, B has come: just as many, but B is asked about", ((1.4, "A", ""), (6, "B", ""), (90, "B", "")),
                 "yn", 1, "", [1, 1]),
                ("[late] O was seen with the old key, and then its login is gone: it ends, and nothing is asked", ((300, "O", "O"), (301, "O", "")), "", 0, "O", [],
                 "1 条开着的连接，是用别的金钥登录的"),
                ("   nobody could tell and the administrator kept it, then it is seen: it ends, and that is said", ((300, "O", None), (301, "O", "O")), "n", 0, "O",
                 [1], "你选了留着的 1 条，后来看得出是用别的金钥登录的，也断开了")):
            r = added(who, *looks, say=say)
            verify(what, (r.rc, r.ended, r.asked, r.code, r.noted) == (rc, ended, asked, True, False) and all(x in r.text for x in more))
        r = added(who, (1.4, "A", "A"), (6, "AB", "A"), say="^")
        verify("[cancel] Ctrl-C at the question about B: nothing has ended, nothing was opened, and it stays noted",
               (r.rc, r.ended, r.code, r.noted) == (130, "", False, True))
        r = added(who, (111, "AB", "AB"), again=True)
        verify("[retry] the same add once more, and both are on record by now: nothing is asked, nobody ends, and the note is gone",
               (r.rc, r.ended, r.asked, r.code, r.noted) == (0, "", [], True, False))

        # looks of any kind: what must come of them follows from what the program for the VM saw each time
        dice, forgotten, used, runs = random.Random(24), 0, 0, 5000
        for run in range(runs):
            who, looks, there, hidden, times = {}, [], "", {}, [-99, *(sorted(dice.sample((1.4, 1.6, 1.8, 33, 36, 60, 160), dice.randint(3, 6)))
                                                                       if run % 2 else (33, 36, 60, 160))]
            for before, at in zip(times, times[1:]):
                for x in "ABCDEFG"[len(who):][:dice.randint(before < 0, 3)]:              # whoever is new has come since the last look
                    began = dice.choice([x for x in (-80, -5, .5, 1, 1.3, 1.5, 1.7, 1.9, 30, 30, 30, 34, 45, 130) if before < x < at])
                    who[x], there = (began, began + dice.choice((.05, .4, 28)), old if began < 0 and dice.random() < .5 else new), there + x
                    hidden[x] = len(looks) + dice.randint(0, 3)                             # some are overlooked at first
                there = "".join(x for x in there if dice.random() < .95)
                looks.append((at, "".join(x for x in there if hidden[x] <= len(looks)),
                              None if dice.random() < .4 else [x for x in there if who[x][1] <= at and dice.random() < .5]))
            say = "".join(dice.choice("yyyn") for _ in range(3 * len(who)))
            r = added(who, *looks, say=say)
            good, bad, given, once, kept, ended, asked = set(), set(), set(), set(), set(), set(), []
            for i, seen in enumerate(r.seen):
                old_ones, unsure, sure, fresh = ({x for x, how in seen.items() if how == kind} for kind in ("old", "unsure", "sure", "new"))
                forgotten, used = forgotten + bool(unsure & once & good), used + bool(unsure & once - good - given)
                bad, good = bad | old_ones, good | sure
                ended |= (bad | unsure & given) & {*seen} if i else set()       # the first look is before the administrator is asked
                given, left = given - sure - fresh, unsure - good - ended       # to give somebody up is for as long as nobody can tell
                if left - kept:
                    asked.append(len(left - kept))
                    (given if say[len(asked) - 1] == "y" else kept).update(left - kept)
                    once |= given
            if (r.ended, r.rc, r.asked) != ("".join(sorted(ended)), int(bool(left)), asked):
                verify(f"looks of any kind, number {run}: {who} {looks} {say}. It should be {sorted(ended)} {sorted(left)} {asked}", False)
        verify(f"{runs} adds with up to six looks of any kind: whoever was seen with the present key at any of them stays, whoever was seen with another one ends. "
               "The administrator is asked about each of the others, and the exit code is 1 only when one of these is left. "
               f"{forgotten} times somebody who had been given up was known by then, and could not be told any more; {used} times somebody had only been seen "
               "logging in, and is asked about again", forgotten > 100 and used > 10)


def without(record, *entries, **more):
    return {**{k: v for k, v in record.items() if k not in entries}, **more}


def scenario_agree():
    """The progress record of a machine is judged on the Mac, when setup plans its work and when check sums up, and on the machine itself just before its script is
    started. Whatever is in the record, all of them come to the same. The real programs, on records in a test folder, without a site."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        home, records, script = Path(d) / "home", Path(d) / "var/lib/tp-gpu-setup", Path(d) / "tp-gpu-kit/side.py"
        home.mkdir(), records.mkdir(parents=True), script.parent.mkdir(0o700)
        script.write_text("print('STARTED')\n")
        script.chmod(0o600)
        pack = json.dumps({"tp-gpu-kit/side.py": hashlib.sha256(script.read_bytes()).hexdigest()})

        def there(program, *args):
            """What a program of the tool tells the Mac when it runs on the machine, and whether the role script was started."""
            r = sp.run(["/usr/bin/python3", "-I", "-B", "-c", program, "nonce", *args], stdin=sp.DEVNULL, capture_output=True,
                       env={"HOME": str(home), "TP_SETUP_TEST": d, "PATH": "/nowhere"})
            told = [tool.tidy(tool.read_json(x.split(b"\n")[0]), False) for x in r.stdout.split(b"\x1enonce")[1:]]
            assert told, r.stderr.decode()
            return told[-1], b"STARTED" in r.stdout

        def judged(role, record):
            """[what the tool on the Mac makes of the record, the same from what the machine says when it does not start the script], and whether it starts it: once
            it was installed by this Mac, and before that."""
            file = records / f"{role}.json"
            file.unlink(missing_ok=True)
            if record is not None:
                file.write_text(record if isinstance(record, str) else json.dumps(record))
            seen, _ = there(tool.PROBE.replace("@LOOK@", tool.LOOK.get(role, "")), role, str(home), tool.FOLDER, "salt", "{}", "[]", "x.zip", "")
            says, starts = [tool.gap(role, seen) or ()], []
            for steps in (sorted(tool.STEPS[role]), ()):
                told, started = there(tool.BRIDGE, pack, "{}", " ".join(("0", *steps)), str(script), role)
                starts.append(started)
                says += [tool.gap(role, told["record"]) or ()] if "record" in told else [()] if started else [("neither started nor explained",)]
            return says, starts
        jump = {"profile": "TPGPU1", "done": ["claude", "from", "relay", "site"], "claude": "198.51.100.7", "tunnel": 1, "users": {}, "hop1": "192.0.2.9",
                "hop1_port": 22, "hop1_key": "ssh-ed25519 J", "direct": {"from": "203.0.113.5", "jump": "192.0.2.9", "port": 22, "hostkey": "ssh-ed25519 G",
                                                                          "users": "ssh-ed25519 U", "admin": "ssh-ed25519 A", "first": 2222, "last": 2299}}
        claude, half = {"profile": "TPGPU1", "done": ["tools", "site"], "site": "TPGPU1-SITE-X"}, without(jump, "hop1", "hop1_port", "hop1_key", route="direct")
        switched = without(jump, "direct", switch={"host": "192.0.2.77"}, **{"from": "192.0.2.7"})
        lacks, undone = "记着做完了，里面却没有{}".format, "没有记着做完：{}".format
        for role, what, record, word, why in (
                ("jump", "with everything in it", jump, "", ""), ("claude", "with everything in it", claude, "", ""),
                *((x, "with everything in it", {"done": sorted(tool.STEPS[x])}, "", "") for x in ("gpu", "vm")),
                *((x, "that is not there", None, "不见了", "没有这个文件") for x in tool.STEPS),
                ("jump", "of a first installation that has not done anything yet", {"done": []}, "不完整", undone("claude、relay、site")),
                ("jump", "of one that stopped before the accounts were made", without(half, "tunnel", "direct", done=["claude"]), "不完整", undone("relay、site")),
                ("jump", "of one that stopped just after that", without(half, done=["claude", "relay"]), "不完整", undone("site")),
                ("claude", "of one that stopped before the setup code came", without(claude, "site", done=["tools"]), "不完整", undone("site")),
                *((x, f"that does not say that {step} is done", without(whole, done=[y for y in whole["done"] if y != step]), "不完整", undone(step))
                  for x, whole in (("jump", jump), ("claude", claude), ("gpu", {"done": sorted(tool.STEPS["gpu"])}), ("vm", {"done": sorted(tool.STEPS["vm"])}))
                  for step in sorted(tool.STEPS[x])),
                *(("jump", f"without {x}", without(jump, x), "不能用", lacks(f" {x} 这一项")) for x in ("tunnel", "claude")),
                *(("jump", f"in which {x} is {json.dumps(y)}", {**jump, x: y}, "不能用", lacks(f" {x} 这一项")) for x, y in (("tunnel", 0), ("claude", None))),
                ("jump", "without tunnel, and its last step is not done", without(half, "tunnel", done=["claude", "relay"]), "不能用", lacks(" tunnel 这一项")),
                ("jump", "without tunnel, and its first step is not done", without(jump, "tunnel", done=["relay", "site"]), "不能用", lacks(" tunnel 这一项")),
                ("jump", "without the direct connection, although it has no Switch", without(jump, "direct"), "不能用", lacks(" direct 这一项")),
                ("jump", "in which the direct connection is not what it should be", {**jump, "direct": "x"}, "不能用", lacks(" direct 这一项")),
                *(("jump", f"without {x} of the direct connection", {**jump, "direct": without(jump["direct"], x)}, "不能用", lacks(f" direct 的 {x}"))
                  for x in jump["direct"]),
                ("jump", "with only what the tool needs of the direct connection", {**jump, "direct": without(jump["direct"], "users", "admin", "first", "last")},
                 "", ""),
                ("jump", "without the direct connection, but with a Switch", switched, "", ""),
                ("jump", "with both routes, and without from of the direct one", {**switched, "direct": without(jump["direct"], "from")}, "", ""),
                ("jump", "whose Switch was given up later: the script leaves from behind", {**jump, "from": "192.0.2.7"}, "", ""),
                ("jump", "whose Switch was given up later, and without tunnel", without(jump, "tunnel", **{"from": "192.0.2.7"}), "不能用", lacks(" tunnel 这一项")),
                *(("jump", f"of an early version, which goes over a Switch and never had a tunnel on record ({x})", without(jump, "tunnel", "direct", **{x: y}),
                   "是经 Switch 的旧版", lacks(" tunnel 这一项")) for x, y in (("switch", {"host": "192.0.2.77"}), ("from", "192.0.2.7"), ("route", "switch"))),
                ("jump", "with both routes, and without tunnel", without({**switched, "direct": jump["direct"]}, "tunnel"), "是经 Switch 的旧版",
                 lacks(" tunnel 这一项")),
                ("claude", "without the setup code", without(claude, "site"), "不能用", lacks("设定码")),
                ("claude", "without the setup code, and another step is not done", without(claude, "site", done=["site"]), "不能用", lacks("设定码"))):
            says, starts = judged(role, record)
            want = (word, f"/var/lib/tp-gpu-setup/{role}.json（{why}）") if word else ()
            sim.Site.shown = f"should be {want}\nthe Mac, the machine, the machine before the installation: {says}\nstarted: {starts}"
            never = word in ("不能用", "是经 Switch 的旧版")
            verify(f"a record of the {role} {what}: {word or 'nothing to say'}{f'（{why}）' * bool(word)}, on the Mac and on the machine. The script is "
                   + ("started" if not word else "not started" if never else "only started by a Mac that has not installed it yet"),
                   says[:2] == [want] * 2 and starts == [not word, not never] and says[2] == (want if never else ()))
        says, starts = judged("jump", without(jump, "tunnel", **{"tunnel\u200b": 1}))
        want = "不能用", f"/var/lib/tp-gpu-setup/jump.json（{lacks(' tunnel 这一项')}）"
        verify("a record of the jump in which tunnel is spelled with a letter that nobody can see: the Mac takes that letter away, and goes by what the machine says",
               says[1:] == [want] * 2 and not any(starts))
        (records / "jump.json").write_text(json.dumps(without(jump, "tunnel", hop1_port=float("nan"), odd=[1.5, 10 ** 30])))
        told, started = there(tool.BRIDGE, pack, "{}", " ".join(("0", *sorted(tool.STEPS["jump"]))), str(script), "jump")
        verify("   without tunnel, and with numbers that the Mac does not take: what is missing is said all the same", not started
               and tool.gap("jump", told["record"]) == want)

        early = {"claude": "198.51.100.7", "done": ["claude", "from"], "from": "192.0.2.7"}
        verify("which way the jump goes is seen as its script sees it: by the Switch on record; before it is set up, by the route that was chosen; by from only when "
               "neither of the two is there, and no direct connection either", not any(tool.by_switch(x) for x in (
                   {}, jump, {**jump, "from": "192.0.2.7"}, {**early, "route": "direct"}, without(early, "from"))) and all(tool.by_switch(x) for x in (
                       switched, {**switched, "direct": jump["direct"]}, early, {**early, "route": "switch"}, without(early, "from", route="switch"))))

        # what the script can do without, and puts right itself: the difference from the settings is what has to be said
        there_is = type("Here", (dict,), {"s": {"claude_from": "198.51.100.7", "claude_to": "192.0.2.9", "claude_port": "22", "gpu_from": "203.0.113.5",
                                                "gpu_to": "192.0.2.9", "gpu_port": "22"}})
        for what, record, wrong in (("with everything in it", jump, ()), ("without hop1", without(jump, "hop1"), ("claude_to",)),
                                    ("without hop1_port", without(jump, "hop1_port"), ("claude_port",)),
                                    ("without tunnel and hop1", without(jump, "tunnel", "hop1"), ()),
                                    ("with both routes, and without from of the direct one", {**switched, "direct": without(jump["direct"], "from")}, ("gpu_from",))):
            says, starts = judged("jump", record)
            seen, _ = there(tool.PROBE.replace("@LOOK@", ""), "jump", str(home), tool.FOLDER, "salt", "{}", "[]", "x.zip", "")
            differ = tool.recorded(there_is(jump=SimpleNamespace(facts=seen)))
            verify(f"a record of the jump {what}: compared with the settings, " + (f"{wrong[0]} is not on record, and that is said" if wrong else "nothing differs"),
                   [x.said for x in differ] == [f"{tool.SETTINGS[x]}：装好的是 （没有记着），设置里是 {there_is.s[x]}" for x in wrong]
                   and starts == ["tunnel" in record] * 2)
        for how in ("empty", "a list", "cut off"):
            text = {"empty": "", "a list": "[]", "cut off": json.dumps(jump)[:30]}[how]
            (records / "jump.json").write_text(text)
            told, started = there(tool.BRIDGE, pack, "{}", " ".join(("0", *sorted(tool.STEPS["jump"]))), str(script), "jump")
            verify(f"a record of the jump that is {how}: as before, the script is not started", not started and tool.gap("jump", told["record"])[0] == "不能用"
                   and SPOILT[how][1] in tool.gap("jump", told["record"])[1])


def scenario_programs():
    """The kit's programs that are installed on a machine are compared before they are started: in the daily check, long after the installation."""
    with site() as s:
        installed(s)
        marker, names = s.w / "ran", {"gpu": "GPU 服务器", "vm": "VM"}
        s.started.clear()
        out = s.admin("check")
        verify("the daily check, with nothing left on record from before the installation: each of the four programs is started once, and all is well",
               not (s.conf / "before.json").exists() and sorted(s.started) == sorted(sim.PROGRAMS) and out.count("没有警告") == 4)

        def evil(p):
            """The same program, which also leaves a mark when it runs. It hides nothing else: its results are those of the right one."""
            line = f"echo {p.name} >> {marker}" if p.suffix == ".sh" else f"open('{marker}', 'a').write('{p.name}\\n')"
            head, rest = p.read_text().split("\n", 1)
            p.write_text(f"{head}\n{line}\n{rest}")

        def link(p):
            p.rename(s.w / "elsewhere")
            p.symlink_to(s.w / "elsewhere")
        for how, change, why in (("another one", evil, "和这一版不同"), ("a link to the right one", link, "和这一版不同"), ("gone", Path.unlink, "不见了")):
            for name, (role, *_) in sim.PROGRAMS.items():
                at = s.program(name)
                good = at.read_bytes()
                change(at)
                s.started.clear(), marker.unlink(missing_ok=True)
                out = s.admin("check", rc=1)
                verify(f"{name} is {how}: it is started 0 times; that machine is reported, and the other programs and machines are checked as always",
                       not marker.exists() and sorted(s.started) == sorted(set(sim.PROGRAMS) - {name}) and out.count("没有警告") == 3 and re.search(
                           rf"！ *{names[role]} +要处理的\n(?: +.*\n)*? +这些检查没有通过，或没有执行成：\n +│ \S+ (-I )?\S+/{name}\b.*（{name} {why}，没有执行它，状态未知）\n", out))
                at.unlink(missing_ok=True)
                at.write_bytes(good)
        s.started.clear()
        verify("all four are as they should be again: all is well", s.admin("check").count("没有警告") == 4 and len(s.started) == 4)

        # a change of the direct connection waits for its result, and its service has stopped: the script starts that one by itself, in the check too
        gpu = s.machines["gpu"]
        waiting, at = gpu / "etc/tp-direct/change.json", s.program("tp-vm-check.py").with_name("tp-direct-change.py")
        waiting.write_text(json.dumps({"new": "wait", "phase": "wait", "side": "old", "id": "1", "from": "a", "to": "b"}))
        good = (sim.KIT / "host/tp-direct-change.py").read_bytes()          # the first change of the direct connection installs it
        at.write_bytes(good)
        evil(at)
        marker.unlink(missing_ok=True)
        out = s.admin("check", rc=1)
        verify("the program that changes the direct connection is another one: the check does not start its service",
               not marker.exists() and s.change("is-active") == 3 and out.count("没有警告") == 3 and re.search(
                   r"│ systemctl start tp-direct-change.service（tp-direct-change.py 和这一版不同，没有执行它，状态未知）\n", out))
        at.write_bytes(good)
        waiting.unlink()

        # adding somebody needs them too
        code, at = usercode(s, "three"), s.program("check-containers.py")
        good = at.read_bytes()
        evil(at)
        marker.unlink(missing_ok=True)
        out = s.admin("add", rc=1, answers=[("  > ", code), START])
        verify("add stops before the program that is another one, and gives no access code. Here the script itself has found it", not marker.exists()
               and not joint.codes(out, "ACCESS") and "✗ 請先完成選單 12 的設定更新並核對環境" in out and "VM 上的脚本没有做完，原因在上面" in out)
        at.write_bytes(good)
        out = s.admin("add", answers=[("  > ", code), START])
        use(s, "three", out)
        verify("   it is put back: the same code goes on where it stopped", s.works("three") and s.admin("check").count("没有警告") == 4)

        for role in ("jump", "claude", "gpu", "vm"):
            (s.w / f"admin-{role}").rename(s.w / f"disk-{role}")
            (s.w / f"admin-{role}").symlink_to(s.w / f"disk-{role}")
        verify("the administrator's home folders are links to another disk: all is well", s.admin("check").count("没有警告") == 4)
        evil(at)
        marker.unlink(missing_ok=True)
        verify("   and a program that is another one is not started there either", s.admin("check", rc=1).count("没有警告") == 3 and not marker.exists())


def scenario_unsure():
    """The daily check, when nothing is on record any more to compare with: what could not be looked at is named, and never passes for good."""
    with site() as s:
        gpu, record, before = s.machines["gpu"], s.conf / "before.json", []

        def keep(q):
            before[:] = before or ([record.read_text()] if record.exists() else [])
        s.hook = keep
        s.says = {"tp-vm-check.py": [(137, "")]}
        out = s.admin("setup", rc=1, answers=[START, CHANGES])
        verify("setup has put this version on the GPU server, and a check there is killed: setup stops and says so, although the script went on", re.search(
            r"GPU 服务器上有程序没有执行成，状态未知，先停在这里。再执行一次同一条命令，会接着做：\n +│ python3 -I \S+/tp-vm-check.py guard（结束码 137，没有说明原因，状态未知）\n",
            out) and "6/11" not in out)
        s.says = {}
        s.admin("setup", answers=[START])
        s.hook = None
        verify("   the same command goes on: the installation is through, and what was on record from before it is gone", before and not record.exists())
        gone, timer = (lambda: None), s.service
        for what, name, said, break_it, mend in (
                ("docker ps", "VM", "没有读到容器现在是怎样，状态未知。没有执行成功的是：\n +│ docker ps .*Cannot connect to the Docker daemon",
                 lambda: setattr(s, "docker_fails", "ps"), lambda: setattr(s, "docker_fails", "")),
                ("docker inspect", "VM", "没有读到容器现在是怎样，状态未知。没有执行成功的是：\n +│ docker inspect .*Cannot connect to the Docker daemon",
                 lambda: setattr(s, "docker_fails", "inspect"), lambda: setattr(s, "docker_fails", "")),
                *((cmd, "GPU 服务器", f"没有读到 ?{kind} ?现在是怎样，状态未知。没有执行成功的是：\n +│ {cmd} .*（结束码 1，no answer）",
                   lambda cmd=cmd: (gpu / f"fail-{cmd}").write_text("echo no answer >&2\nexit 1\n"), lambda cmd=cmd: (gpu / f"fail-{cmd}").unlink())
                  for cmd, kind in (("wg", "WireGuard"), ("ip", "路由"), ("virsh", "VM"))),
                ("the script's own list of the VMs", "GPU 服务器", "脚本有命令没有执行成功，它们要看的状态未知：\n +│ virsh -c qemu:///system list --all（结束码 1",
                 lambda: s.failing.update({"virsh -c qemu:///system list": gone}), s.failing.clear),
                ("the key of a direct connection (the role script takes it for lost, and proposes a new one)", "GPU 服务器",
                 "脚本有命令没有执行成功，它们要看的状态未知。上面说的问题不一定是真的，先不要照着改：\n +│ ssh-keygen -y .*（结束码 137，没有说明原因",
                 lambda: s.failing.update({"ssh-keygen -y": lambda: 137}), s.failing.clear),
                ("the jump's list of its connections", "Claude 服务器", "跳板机上看不到现在有哪些连接.*状态未知。没有执行成功的是：\n +│ ss -Htn .*（结束码 1，no answer）",
                 lambda: (s.machines["jump"] / "fail-ss").write_text("echo no answer >&2\nexit 1\n"), lambda: (s.machines["jump"] / "fail-ss").unlink()),
                ("whether the GPU server checks itself once a minute", "GPU 服务器",
                 "没有查到每分钟一次的检查（tp-vm-guard.timer）有没有开着，状态未知。没有执行成功的是：\n +│ systemctl is-active tp-vm-guard.timer（结束码 1",
                 lambda: setattr(s, "service", lambda *q: (1, "") if q[1:] == ("is-active", "tp-vm-guard.timer") else timer(*q)),
                 lambda: delattr(s, "service"))):
            for on_record in (False, True):
                record.write_text(before[0]) if on_record else record.unlink(missing_ok=True)
                break_it()
                out = s.admin("check", rc=1)
                mend()
                verify(f"{what} fails, {'with' if on_record else 'without'} the record from before the installation: which machine and which command "
                       "is said, and that nothing is known", re.search(rf"！ *{name} +要处理的\n(?: +.*\n)*? +{said}", out) and out.count("没有警告") == 3
                       and record.exists() == (on_record and what in ("docker ps", "docker inspect", "wg", "ip", "virsh")))
        record.write_text(before[0])
        verify("all of them answer again: the comparison is made up for, and the record goes", "和安装前记下的相同" in s.admin("check") and not record.exists())

        # a check that fails the first time counts, whatever comes after it
        for name, (role, *_) in sim.PROGRAMS.items():
            for (rc, text), said in (((137, ""), "结束码 137，没有说明原因，状态未知"), ((1, "✗ 不對\n"), "结束码 1，✗ 不對"),
                                     ((137, "✓ 都在\n"), "结束码 137，没有执行完，状态未知。最后说的是：✓ 都在")):
                s.says, s.started[:] = {name: [(rc, text)]}, []
                out = s.admin("check", rc=1)
                what = {"gpu": "GPU 服务器", "vm": "VM"}[role]
                verify(f"{name} ends with {rc}{(', having said ' + text.strip()) if text else ' and without a word'}, and would be well the second time: "
                       "reported, not simply tried again",
                       re.search(rf"！ *{what} +要处理的\n(?: +.*\n)*? +这些检查没有通过，或没有执行成：\n +│ .*{name}.*（{said}）\n", out)
                       and out.count("没有警告") == 3 and s.started.count(name) == 1)
        s.says = {}

        # what the first version of the tool has put on record does not say when anything was started
        old = json.loads(before[0])                         # it also kept what "ip" says about an interface that nothing is connected to at the moment
        assert old["gpu"]["路由"]
        record.write_text(json.dumps({"gpu": {k: [x + " linkdown" * (k == "路由") for x in v] for k, v in old["gpu"].items() if k != "开机"},
                                      "vm": {"容器": list(old["vm"]["容器"])}}))
        kept, question = record.read_text(), r"看过了，没有问题？选 y 以后就不再比对。\[y/N\]："
        out = s.admin("check", rc=1, answers=[(question, "n")])
        verify("a record without the times: what is on it is compared, and it is said that nobody can tell whether anything was started anew",
               "和安装前记下的相同" in out and "旧记录未保存启动信息，无法判断，状态未知" in out
               and "没有重新开机，" not in out and "没有重新启动（" not in out and out.count("没有警告") == 4
               and re.search(r"\n    │ tp-gpu-user1 2026-01-01T00:00:00\n    │ tp-gpu-user2 2026-01-01T00:00:00\n", out) and record.read_text() == kept)
        s.docker_fails = "ps"
        out = s.admin("check", rc=1)
        verify("   something could not be read either: the administrator is not asked to close the matter", "不再比对" not in out and record.read_text() == kept)
        s.docker_fails = ""
        out = s.admin("check", answers=[(question, "y")])
        verify("   the administrator has looked: from now on it is not compared any more", not record.exists() and "旧记录" not in s.admin("check"))


def scenario_swept():
    """Every command that the scripts run for the daily check, and when the same code comes again, is killed once: none of them is passed over."""
    with site() as s:
        installed(s)
        code = usercode(s, "three")
        use(s, "three", s.admin("add", answers=[("  > ", code), START]))
        for what, least, go in (("check", 20, lambda: s.admin("check", rc=None)),
                                ("add with the same code", 9, lambda: s.admin("add", rc=None, answers=[("  > ", code)], always=[START]))):
            s.ran.clear()
            go()
            cmds, quiet, killed = list(dict.fromkeys(" ".join(cmd) for _, cmd in s.ran)), [], []

            def kill():
                s.failing.clear()
                killed.append(1)
                return 137
            fine = s.code == 0
            for i, cmd in enumerate(cmds, 1):
                s.failing[cmd] = kill
                out = re.sub(r"\n +│ ", " ", go())
                if len(killed) != i or s.code == 0 or cmd[:100] not in out:
                    quiet.append((cmd, s.code, len(killed)))
            print(*quiet, sep="\n", end="")
            verify(f"{what}: {len(cmds)} commands, each of them is killed once. It is named every time, and the exit code is not 0",
                   fine and len(cmds) >= least and quiet == [])
        verify("   they all do their work again: all is well", s.admin("check").count("没有警告") == 4)


def scenario_reissue():
    """The same code again: whoever has logged in with the key that is valid now stays, however soon after the change he came. Whoever is still in with
    another key is put out, no matter who has changed it. Nothing else in the container ends, whatever it is called."""
    with site() as s:
        installed(s)
        keys, own = s.machines["vm"] / "srv/tp-gpu/user1/keys/authorized_keys", s.w / "home-one/.ssh"
        apart = ("-oControlPath=none", "-oControlMaster=no")

        def came(*after):
            """Sessions with the new key, over the old way, so many seconds after the list of keys was written."""
            conf = s.w / "old-server/new.conf"
            conf.write_text(re.sub(r"(?m)^  IdentityFile .*$", f"  IdentityFile {own}/tp_gpu_ed25519", one.conf.read_text()))
            out = []
            for sec in after:
                time.sleep(max(0, keys.stat().st_mtime + sec - time.time()))
                out.append(session(s, conf, *apart))
            return out

        def below(pid):
            return [int(x) for x in sp.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()]

        def task(name):
            """A program of the colleague's that goes on in the container and only has a name like that."""
            (s.w / "tools").mkdir(exist_ok=True)
            shutil.copy("/usr/bin/sleep", s.w / "tools" / name)
            s.tasks.append(int(one.ssh("tp-gpu", f"nohup setsid {s.w}/tools/{name} 900 > /dev/null 2>&1 < /dev/null & echo $!").stdout))
            return s.tasks[-1]

        def alive(*pids):
            return all(Path(f"/proc/{p}").exists() and Path(f"/proc/{p}/stat").read_text().rpartition(")")[2].split()[0] != "Z" for p in pids)

        def last(n=1):
            """(when, port, line) of the last login that the container's sshd has put on record."""
            return next((at, int(re.search(r" port (\d+) ", x)[1]), x) for at, x in reversed(s.heard[n]) if x.startswith("Accepted "))

        def again(*more, rc=0, **kw):
            return s.admin("add", rc=rc, answers=[("  > ", code), START, *more], **kw)
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        tasks = [task("sshd-monitor"), task("sshd")]
        before = [last()]
        # the administrator has changed the key by hand, in the VM's own script; the old connections are still open
        code = usercode(s, "one")
        out = s.manage("vm", ["1", joint.emitted(s.manage("jump", ["1", code, ""]), "APPLY"), "y", ""])
        os.utime(keys)
        new = came(0, 1, 3)
        old_key = fingerprint(Path(f"{one.key}.pub").read_text())
        verify("a key that was changed by hand: the old one opens nothing any more, but what was open still is", "換成這把新的" in out
               and one.shared() and s.answers(one.own) and s.answers(one.over) and not s.old_path(1, one.key) and all(s.answers(x) for x in new))
        out = again()
        verify("the same code in the Mac's tool: it takes over. The old connections end, the shared one too, and the old key is out", one.all_closed()
               and "2 条开着的连接，是用别的金钥登录的" in out.split("开始？")[0] and "换金钥以前登录的连接都断开了，旧的金钥进不来" in out
               and "已经进不了这个容器" in out and "在旧的 Claude 服务器上仍然连得上" not in out)
        verify("   whoever came with the new key at once, one second or three seconds after the change is still there", all(s.answers(x) for x in new))
        verify("   so are the colleague's programs that are only called like that: sshd-monitor, and even sshd", alive(*tasks))
        verify("   the container is the same, never started again; every file is as it was; the background job goes on", one.still_there()
               and s.events == ["created1", "created2"])
        use(s, "one", out)
        verify("   the other colleague was not interrupted", two.all_open() and two.still_there() and s.works("one"))
        for _ in range(2):
            out = again()
            verify("the same code once more: only the access code is given again, nobody is cut off, and nothing else is claimed", joint.codes(out, "ACCESS")
                   and all(s.answers(x) for x in new) and "断开" not in out and "金钥登录的" not in out and alive(*tasks))
        for p in new:
            p.kill()

        # the list was written this very moment
        os.utime(keys)
        new = came(1, 3)
        for _ in range(2):
            out = again()
            verify("the list of keys was only just written, and he came one and three seconds after that: the same code twice, and both stay",
                   all(s.answers(x) for x in new) and "断开" not in out and alive(*tasks))

        # the port that this connection comes from was used before, by one with the old key
        at, port, _ = last()
        s.heard[1].insert(0, (at - 7200, f"Accepted publickey for {sim.user} from {sim.E} port {port} ssh2: ED25519 {old_key}\r\n"))
        s.heard[1].insert(0, (at - 7200, f"Accepted publickey for x from nowhere port {'9' * 5000} ssh2: ED25519 SHA256:x\r\n"))    # he can write there
        out = again()
        verify("the same port once belonged to a login with the old key: that was another connection", all(s.answers(x) for x in new) and "断开" not in out)

        # Docker does not hand out the container's record
        s.docker_fails, ask = "logs", r"看不出是哪一把金钥的 \d+ 条，也一起断开？(?s:.*)\[y/N\]："
        out = again((ask, "n"), rc=1)
        verify("the record of the logins cannot be read: the administrator is asked. n: whoever is there stays, and the tool says that nothing is known",
               joint.codes(out, "ACCESS") and "看不出是用哪一把金钥登录的，状态未知" in out and "docker logs" in out and "  ✓ 换金钥以前" not in out
               and all(s.answers(x) for x in new))
        out = again((ask, "y"))
        verify("   y: they are cut off, and nothing else ends. The tool does not say that a key was changed", all(s.ends_soon(x) for x in new)
               and one.still_there() and alive(*tasks) and re.search(r"✓ 看不出是用哪一把金钥登录的 \d+ 条连接断开了", out) and "换金钥以前" not in out
               and two.all_open())
        s.docker_fails = ""

        # the list of keys is damaged, and the key that is registered is still hers
        good = keys.read_text()
        for what, damage in (("gone", keys.unlink), ("empty, as a removal leaves it that has stopped half way", lambda: keys.write_text(""))):
            new = came(1, 3)
            damage()
            verify(f"the list of keys is {what}: nobody gets in with the key", not s.works("one"))
            out = again((ask, "n"), rc=1)
            verify("   the same code writes it again. Who is logged in is not taken for somebody with another key, and stays", keys.read_text() == good
                   and joint.codes(out, "ACCESS") and "和登記的不同，已經重新寫入" in out and "authorized_keys 不见了或被改过" in out.split("开始？")[0]
                   and "用别的金钥" not in out and all(s.answers(x) for x in new) and s.works("one") and alive(*tasks))
            for p in new:
                p.kill()
        keys.unlink()
        out = again()
        verify("   nobody is logged in: it is simply written again", keys.read_text() == good and joint.codes(out, "ACCESS") and "断开" not in out
               and "看不出" not in out and s.works("one"))

        # a new key, and the line breaks when the VM has it. Who has come over the jump is out then: the jump sees to that itself, when it registers the key.
        # Who still comes over the old way is not, and goes on working with the new key
        via = s.w / "old-server/new.conf"
        ended = session(s, own / "tp-gpu.conf", *apart)
        old = [session(s, via, *apart), session(s, via, f"-oControlPath={s.w}/cm-old", "-oControlMaster=auto"), session(s, via, *apart)]
        first_login = last()
        for f in own.glob("tp_gpu*"):
            f.unlink()
        code, seen = usercode(s, "one"), []

        def cut(q):
            if q["kind"] == "question" and q["role"] == "vm" and q["chain"][:2] == ["choose", "menu_loop"]:
                seen.append(q)
                if len(seen) == 2:
                    s.hook = None
                    s.cut("vm")
        s.hook = cut
        out = again((put(r"換成這把新的.*\[y/N\]："), "y"), rc=1)
        s.settle()
        verify("the tool changes a key, and the line breaks before the old connections were ended: they are open, and that is not called done",
               "  ✓ 换金钥以前" not in out and not joint.codes(out, "ACCESS") and all(s.answers(x) for x in old) and s.ends_soon(ended))
        # he makes the record say that his old connection came with the new key; the true line is still there
        good, (at, port, line) = fingerprint(Path(f"{own}/tp_gpu_ed25519.pub").read_text()), first_login
        s.heard[1].append((at + 5, line[:line.index("SHA256:")] + good + "\r\n"))
        watch = below(s.ends[1][0].pid)             # and he has ended the processes that watch over the connections, as far as they are his to end
        s.strays[1] = [x for p in watch for x in below(p)]
        for p in watch:
            os.kill(p, signal.SIGKILL)
        os.utime(keys)
        new = came(1, 3)
        verify("   they go on below nobody", all(s.answers(x) for x in (*old, *new)))
        s.docker_fails = "logs"
        out = s.admin("add", rc=3, answers=[("  > ", code), (START[0], "n")])
        s.docker_fails = ""
        verify("   what cannot be told apart would be cut off as well: that is said before the start, and n leaves everybody alone", re.search(
            r"！他的容器里有 \d+ 条开着的连接，看不出是用哪一把金钥登录的，也会断开", out) and "没有开始，没有改任何东西" in out
            and all(s.answers(x) for x in (*old, *new)))
        out = again()
        verify("   the same code: every old connection ends, a forged line on the record does not help. Whoever came with the new key meanwhile stays", all(
            s.ends_soon(x) for x in old) and all(s.answers(x) for x in new) and "3 条开着的连接，是用别的金钥登录的" in out and "换金钥以前登录的连接都断开了" in out)
        use(s, "one", out)
        verify("   container, files, job and the programs with those names are as they were; the other colleague too", one.still_there() and alive(*tasks)
               and s.events == ["created1", "created2"] and two.all_open() and two.still_there() and s.works("one"))
        # a change by the tool is on record as unfinished, and the record of the logins cannot be read
        (s.conf / "unfinished.json").write_text(json.dumps({"close": {"one": good}}))
        s.docker_fails = "logs"
        out = again()
        s.docker_fails = ""
        verify("an unfinished change, and no record of the logins: it says before the start that these connections end as well, and they do",
               re.search(r"！他的容器里有 \d+ 条开着的连接，看不出是用哪一把金钥登录的，也会断开", out.split("开始？")[0]) and all(s.ends_soon(x) for x in new)
               and "换金钥以前登录的连接都断开了" in out and two.all_open() and one.still_there() and alive(*tasks))
        verify("   check is content", s.admin("check").count("没有警告") == 4)
        gone = sp.Popen(["true"])
        s.strays[1] = [gone.pid]
        time.sleep(.3)
        verify("a process of the container has just ended, and nobody has waited for it yet: it has no connection any more, and does not keep the tool from "
               "seeing the others", joint.codes(again(), "ACCESS") and Path(f"/proc/{gone.pid}/stat").read_text().rpartition(")")[2].split()[0] == "Z")
        gone.wait()


def came(s, name, n=1, *more):
    """A session of this colleague with the key they have now, over the old way: past the jump, straight to their container."""
    conf, old = s.w / f"old-server/{name}-new.conf", (s.w / f"old-server/{name}.conf").read_text()
    conf.write_text(re.sub(r"(?m)^  IdentityFile .*$", f"  IdentityFile {s.w}/home-{name}/.ssh/tp_gpu_ed25519", old))
    return [session(s, conf, "-oControlPath=none", "-oControlMaster=no", *more) for _ in range(n)]


def by_hand(s, name, n):
    """The administrator changes the key of this colleague without the tool, in the menus of the jump and of the VM. Returns the colleague's code."""
    code, known = usercode(s, name), name in s.state("jump").get("users", {})
    out = s.manage("vm", ["1", joint.emitted(s.manage("jump", ["1", code, *["y"] * known, ""]), "APPLY"), "y", ""])
    assert "換成這把新的" in out
    keys = s.machines["vm"] / f"srv/tp-gpu/user{n}/keys/authorized_keys"
    time.sleep(max(0, keys.stat().st_mtime + 2.5 - time.time()))        # whoever comes from now on has certainly come after the change
    return code


def second_look(s, act, n=1):
    """Do this once, when the tool is about to look at the connections in this container for the second time, after its first look."""
    def hook(q):
        if q["kind"] == "program" and q["role"] == "vm" and q["args"][:1] == [str(n)] and not q["args"][1].startswith("look"):
            s.hook = None
            act()
    s.hook = hook


def rotate(s, n):
    """As Docker does it: the oldest part of the record of this container is thrown away. With it goes the login of the first one who is still connected."""
    lines, rows = s.heard[n], [x.split() for x in Path("/proc/net/tcp").read_text().splitlines()[1:]]
    there = {int(x[1].split(":")[1], 16) for x in rows if x[3] == "01"}
    logins = [(i, re.match(r"Accepted \S+ for \S+ from \S+ port (\d+) ", x)) for i, (_, x) in enumerate(lines)]
    del lines[:next(i for i, at in logins if at and int(at[1]) in there) + 1]


ODD = r"看不出是哪一把金钥的 (\d+) 条，也一起断开？(?s:.*?)\[y/N\]："       # what the tool asks about connections that nobody can attribute


def scenario_rotated():
    """The key was changed by hand, and add takes over. The record of the logins is gone before its second look: every connection that it has seen with
    another key ends all the same, and whoever was seen with the present one stays. Nobody is asked anything more than usual."""
    with site() as s:
        installed(s)
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        code = by_hand(s, "one", 1)
        new = came(s, "one", 2)
        second_look(s, lambda: rotate(s, 1))
        before = [x for x in s.heard[1] if x[1].startswith("Accepted ")]
        out = s.admin("add", answers=[("  > ", code), START])
        verify("two old connections are seen, and then the login of one of them is no longer on record: both end, the old key is out", not s.hook
               and before[0] not in s.heard[1] and before[-1] in s.heard[1] and one.all_closed()
               and "2 条开着的连接，是用别的金钥登录的" in out.split("开始？")[0] and "换金钥以前登录的连接都断开了，旧的金钥进不来" in out)
        verify("   so it is true that the old key opens nothing any more. Nothing was asked, and nothing is left open or unknown. It was not changed by this tool, so "
               "nobody can know whether the old server has the present key as well", "用原来的金钥已经进不了这个容器（对方把现在这一把也放在旧的 Claude 服务器上的话，那台仍然连得上）" in out
               and joint.codes(out, "ACCESS") and "看不出" not in out and "状态未知" not in out and json.loads((s.conf / "unfinished.json").read_text())
               == {k: {} for k in json.loads((s.conf / "unfinished.json").read_text())})
        verify("   whoever came with the new key is still there; the container, the files, the job and the other colleague are as they were", all(
            s.answers(x) for x in new) and one.still_there() and two.all_open() and two.still_there() and s.events == ["created1", "created2"])
        use(s, "one", out)
        verify("   the colleague works over the new way, and check is content", s.works("one") and s.admin("check").count("没有警告") == 4)

        # once more by hand: the ones with the key of just now are the old ones then, and this time the whole record cannot be read
        for f in (s.w / "home-one/.ssh").glob("tp_gpu*"):
            f.unlink()
        code = by_hand(s, "one", 1)
        old, new = new, came(s, "one", 2)
        verify("changed by hand again: the connections of before are open", all(s.answers(x) for x in (*old, *new)))
        second_look(s, lambda: setattr(s, "docker_fails", "logs"))
        out = s.admin("add", answers=[("  > ", code), START])
        s.docker_fails = ""
        verify("the record cannot be read at the second look: the old ones that were seen end, the new ones that were seen stay, and nothing is asked",
               all(s.ends_soon(x) for x in old) and all(s.answers(x) for x in new) and "也一起断开" not in out and "状态未知" not in out
               and "换金钥以前登录的连接都断开了，旧的金钥进不来" in out and joint.codes(out, "ACCESS"))
        verify("   nothing else has ended", one.still_there() and two.all_open() and two.still_there() and s.events == ["created1", "created2"])
        use(s, "one", out)
        verify("   and he works", s.works("one"))

        # and once more. This time nobody can tell at first, the administrator keeps them, and then it is seen that they are the old ones
        for f in (s.w / "home-one/.ssh").glob("tp_gpu*"):
            f.unlink()
        code = by_hand(s, "one", 1)
        old, new = new, came(s, "one", 1)
        second_look(s, lambda: setattr(s, "docker_fails", ""))
        s.docker_fails = "logs"
        out = s.admin("add", answers=[("  > ", code), START, (ODD, "n")])
        verify("nobody can tell, and the administrator keeps them. Then it is on record that some came with the old key: these end, and that is said", all(
            s.ends_soon(x) for x in old) and all(s.answers(x) for x in new) and re.search(ODD, out)
            and f"你选了留着的 {len(old)} 条，后来看得出是用别的金钥登录的，也断开了" in out and "照你选的，留着" not in out and one.still_there() and two.all_open())
        use(s, "one", out)

        # while the administrator is asked whether to begin, somebody else changes the key in the VM once more
        own, aside, others, seen = s.w / "home-one/.ssh", s.w / "aside", [], []

        def noted():
            return {k: v for k, v in json.loads((s.conf / "unfinished.json").read_text()).items() if v}

        def meanwhile():
            aside.mkdir()
            for f in list(own.glob("tp_gpu*")):
                f.rename(aside / f.name)
            by_hand(s, "one", 1)
            others.extend(came(s, "one", 1))
            for f in own.glob("tp_gpu*"):
                f.unlink()
            for f in list(aside.iterdir()):
                f.rename(own / f.name)
            return "y"
        second_look(s, lambda: seen.append(noted()))
        out = s.admin("add", answers=[("  > ", code), (START[0], meanwhile), (put(r"換成這把新的.*\[y/N\]："), "y")])
        verify("the key is another one by the time the VM's script begins, and it changes it to the colleague's. Until the connections are settled that is noted; "
               "whoever came with the other key is out, the others stay", seen == [{"cut": {"one": fingerprint((own / "tp_gpu_ed25519.pub").read_text())}}]
               and noted() == {} and all(s.ends_soon(x) for x in others) and all(s.answers(x) for x in new) and joint.codes(out, "ACCESS")
               and "换金钥以前登录的连接都断开了" in out and "也一起断开" not in out)
        use(s, "one", out)
        verify("   he works, and nobody else was touched", s.works("one") and one.still_there() and two.all_open() and two.still_there())


def scenario_newcomer():
    """Between the two looks somebody comes, and nobody can tell with which key. The administrator has not been asked about that connection: they are,
    before the colleague gets a way in. It stays noted until everything is settled, and nothing is claimed that is not known."""
    with site() as s:
        installed(s)
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        code = by_hand(s, "one", 1)
        unfinished, late = s.conf / "unfinished.json", []

        def noted():
            return {k: v for k, v in json.loads(unfinished.read_text()).items() if v}

        def arrive():
            """Somebody comes, and from now on Docker does not hand out the record of the logins."""
            late.extend(came(s, "one"))
            s.docker_fails = "logs"
        second_look(s, arrive)
        out = s.admin("add", rc=130, answers=[("  > ", code), START, (ODD, "\x03")])
        s.docker_fails = ""
        asked = re.search(ODD, out)
        verify("the two old connections end. The one that has come since then is asked about, before anything is opened", asked and asked[1] == "1"
               and one.all_closed() and s.answers(late[0]) and "3/3" not in out and not joint.codes(out, "ACCESS") and "开始以前没有说过这几条，所以先不开通" in out
               and "docker logs" in out and "已经进不了" not in out and "✓ 换金钥以前" not in out)
        verify("   Ctrl-C there: it stays noted that this is not finished", noted() == {"cut": {"one": fingerprint(Path(
            f"{s.w}/home-one/.ssh/tp_gpu_ed25519.pub").read_text())}})
        out = s.admin("check", rc=1)
        verify("   check says so, and what to do", out.count("没有警告") == 4 and re.search(
            r"\n +one：(登记了，还没有开通|add 停在一半：以前登录的连接还没有确认都断开，或工具还没有印出连线码)。再执行一次 add，贴同一个同事码", out))

        second_look(s, arrive)
        out = s.admin("add", rc=1, answers=[("  > ", code), START, (ODD, "n")])
        s.docker_fails = ""
        verify("the same code, and somebody comes again. n: that one stays, he gets his way in, and the exit code says that something is unknown", re.search(
            ODD, out)[1] == "1" and out.index("也一起断开") < out.index("3/3") < out.index("TPGPU1-ACCESS") and all(s.answers(x) for x in late)
            and "照你选的，留着 1 条看不出是用哪一把金钥登录的，状态未知" in out and "one 的容器里还有 1 条开着的连接" in out)
        verify("   and nobody says that the old server cannot get in any more", "已经进不了" not in out and "都断开了，" not in out
               and noted() == {})
        use(s, "one", out)
        out = s.admin("add", answers=[("  > ", code), START])
        verify("   the record can be read again: they came with the present key, so nothing is asked and nobody ends", all(s.answers(x) for x in late)
               and "断开" not in out and "看不出" not in out and s.works("one"))
        second_look(s, arrive)
        out = s.admin("add", answers=[("  > ", code), START, (ODD, "y")])
        s.docker_fails = ""
        verify("   y: only the one that was asked about ends. Those that were seen before are known, and stay", s.ends_soon(late[-1])
               and all(s.answers(x) for x in late[:-1]) and "✓ 看不出是用哪一把金钥登录的 1 条连接断开了" in out and "已经进不了" not in out)
        late.pop()

        # nobody can tell at the first look, y, and at the second look it is on record: they came with the present key
        def readable():
            s.docker_fails = ""
        second_look(s, readable)
        s.docker_fails = "logs"
        out = s.admin("add", answers=[("  > ", code), START, (ODD, "y")])
        verify("nobody can tell at first, the administrator gives them up, and then it is seen that they are good: they stay, and that is said", all(
            s.answers(x) for x in late) and "开始前看不出来的 2 条，现在看得出是用这一把金钥登录的，留着" in out and "条连接断开了" not in out)

        # the tool itself has changed the key, and broke off before he got his code
        unfinished.write_text(json.dumps({"close": {"one": fingerprint(Path(f"{s.w}/home-one/.ssh/tp_gpu_ed25519.pub").read_text())}}))
        out = s.admin("check", rc=1)
        verify("the tool broke off after a change of the key, at a time when the jump had everything already: check says so", out.count("没有警告") == 4
               and "one：add 停在一半：以前登录的连接还没有确认都断开，或工具还没有印出连线码。再执行一次 add，贴同一个同事码" in out)
        second_look(s, arrive)
        out = s.admin("add", answers=[("  > ", code), START, (ODD, "y")])
        s.docker_fails = ""
        verify("   add goes on. Whoever comes in between was not announced either, and is asked about; those known to be good stay",
               s.ends_soon(late.pop()) and all(s.answers(x) for x in late) and "换金钥以前登录的连接都断开了" in out and noted() == {})
        verify("nobody else was touched: the container, the files, the job, the other colleague", one.still_there() and two.all_open() and two.still_there()
               and s.events == ["created1", "created2"] and s.admin("check").count("没有警告") == 4)

        # nothing has to be settled, and add breaks off all the same
        second_look(s, lambda: setattr(s, "docker_fails", "top"))
        out = s.admin("add", rc=1, answers=[("  > ", code), START])
        s.docker_fails = ""
        verify("everybody came with the present key, and Docker does not answer at the second look: add stops. Nothing is open that would have to be noted",
               "没有确认 one 换金钥以前登录的连接都断开了" in out and "3/3" not in out and noted() == {} and s.admin("check").count("没有警告") == 4)
        code = usercode(s, "four")
        unfinished.write_text(json.dumps({"cut": {"four": fingerprint(Path(f"{s.w}/home-four/.ssh/tp_gpu_ed25519.pub").read_text())}}))
        use(s, "four", s.admin("add", answers=[("  > ", code), START]))
        verify("a note of old, and in the meantime he was removed by hand: when he has his container and his code, it is gone", noted() == {} and s.works("four"))


def scenario_verified():
    """Real connections, and add looks three times. Nobody can tell about one at first, and the administrator gives it up. At the second look it is on record
    with the present key, and somebody else has come. At the third its login is no longer on record: it stays all the same, only what was never known ends."""
    with site() as s:
        installed(s)
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        code, unfinished = usercode(s, "one"), s.conf / "unfinished.json"
        s.admin("add", answers=[("  > ", code), START, (put(r"換成這把新的.*\[y/N\]："), "y")])
        verify("a colleague has come over, and what was open with the old key has ended", one.all_closed() and two.all_open())
        keys, inside, unseen = s.machines["vm"] / "srv/tp-gpu/user1/keys/authorized_keys", s.inside, set()
        s.inside = lambda n: [x for x in inside(n) if x not in unseen]

        def came_in(wait):
            """Somebody logs in with the present key: (the connection, its sshd processes, the line about the login)."""
            before = {*inside(1)}
            new = came(s, "one")[0]
            there = [x for x in {*inside(1)} - before if Path(f"/proc/{x}/comm").exists() and Path(f"/proc/{x}/comm").read_text() == "sshd\n"]
            line = [x for x in s.heard[1] if x[1].startswith("Accepted ")][-1]
            time.sleep(wait)
            return new, there, line

        def three_looks():
            """B comes before A, and the list of keys has a time between the two: B cannot be told at any look, A can as long as the login is on record. The first
            look finds no record, and does not see B yet; at the third one the login of A is gone."""
            (b, first, _), (a, later, line) = came_in(1.5), came_in(0)
            began = min(int(Path(f"/proc/{x}/stat").read_text().rpartition(")")[2].split()[19]) for x in later) / os.sysconf("SC_CLK_TCK")
            written = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME) + began - .5
            os.utime(keys, (written, written))
            unseen.update(first)

            def second():
                s.docker_fails = ""
                unseen.clear()
                second_look(s, lambda: s.heard[1].remove(line))
            s.docker_fails = "logs"
            second_look(s, second)
            return a, b
        for what, ours, answers, rc in (("both times the administrator says that it should end", False, "yy", 0), ("A should end, and B may stay", False, "yn", 1),
                                        ("the tool itself had changed the key and broke off, so it only asks about B", True, "y", 0)):
            if ours:
                unfinished.write_text(json.dumps({"close": {"one": fingerprint((s.w / "home-one/.ssh/tp_gpu_ed25519.pub").read_text())}}))
            a, b = three_looks()
            out = s.admin("add", rc=rc, answers=[("  > ", code), START, *((ODD, x) for x in answers)])
            asked = [m[1] for m in re.finditer(ODD, out)]
            verify(f"three looks, {what}: A was seen with the present key and stays, although nobody can tell any more at the last look",
                   not s.hook and s.answers(a) and asked == ["1"] * len(answers) and joint.codes(out, "ACCESS"))
            fate = (s.ends_soon(b) and "照你选的，留着" not in out if rc == 0 else
                    s.answers(b) and "照你选的，留着 1 条看不出" in out and "one 的容器里还有 1 条开着的连接" in out)
            verify("   " + ("B ends, and it is said that one has ended and one was good" if rc == 0 else
                            "B stays, as the administrator said, and is the only one that is unknown at the end"),
                   fate and "开始前看不出来的 1 条，现在看得出是用这一把金钥登录的，留着" in out)
            for x in (a, b):
                lab.stop(x)
        verify("the container, the files and the jobs are as they were, and the other colleague was not interrupted", one.still_there() and two.all_open()
               and two.still_there() and s.events == ["created1", "created2"] and not any(json.loads(unfinished.read_text()).values()))
        verify("   and check is content", s.admin("check").count("没有警告") == 4)


ROLES = ("jump", "gpu", "claude")                       # distribute.py does not know the VM


def distributed(s, role, home=None):
    """distribute.py's own program for the server, as it sends it: (exit code, what it says). The real /opt/tp-gpu of this machine is not asked."""
    other = sim.load("distribute", Path(TOOL) / "distribute.py")
    with zipfile.ZipFile(Path(TOOL) / other.MASTER) as z:
        blob = z.read(f"tp-gpu-kit/packages/tp-{role}.zip")
    program = other.RECEIVER
    for path in ("/opt/tp-gpu/site.code", "/etc/tp-tunnel", "/etc/ssh/tp-relay", "/srv/tp-gpu", "/srv/tp-vm"):
        assert program.count(f'"{path}"') == 1, path
        program = program.replace(f'"{path}"', f'"{s.w}/nowhere"')
    r = sp.run(["/usr/bin/python3", "-I", "-B", "-u", "-c", program, role, other.PACKAGES[role][1], str(len(blob)), "0" * 64],
               input=b"SEND\n" + blob, capture_output=True, env={**os.environ, "HOME": str(home or s.w / f"admin-{role}")})
    return r.returncode, r.stdout.decode()


def same(answer):
    """distribute.py has found its own version, and changed nothing."""
    return answer[0] == 0 and " SAME\n" in answer[1] and "R2OK" in answer[1]


def scenario_upgrade():
    """Servers that the first version of the tool (c5b95ab) has installed: setup finds what it left behind in the packs' folders, and mends that only."""
    with site(settings=False) as s:
        new, s.tool = s.tool, console.first_version(s.w / "first", sim.KIT.resolve().parent)
        s.set()
        settings = s.conf / "settings.json"
        settings.write_text(json.dumps(s.settings))             # this version did not know "sure"
        installed(s)
        s.tool = new

        def kept():
            """What the tool has on record on the Mac, without what c5b95ab did not keep yet: an answer, and the Claude server's host key."""
            return {k: v for k, v in json.loads(settings.read_text()).items() if k not in ("sure", "claude_keys")}
        on_record, state, folders = kept(), trees(s), {r: s.w / f"admin-{r}/tp-r2.3.6" for r in ROLES}
        verify("c5b95ab has installed the servers: tp-r2.3.6 is on record as installed, and nothing in the packs can be executed",
               on_record["installed"] == "tp-r2.3.6" and not (s.conf / "before.json").exists() and not any(
                   p.stat().st_mode & 0o111 for d in (*folders.values(), s.w / "admin-vm") for p in d.rglob("*") if p.is_file())
               and all((d / f"tp-{r}.zip").exists() for r, d in folders.items()))
        (folders["gpu"] / "tp-gpu.zip").unlink()                # and somebody has tidied up on one of them
        state = trees(s)
        verify("   distribute.py takes none of the three for its own", difference(state, trees(s)) == {} and all(
            rc == 3 and "R2ERR CONFLICT\n" in said for rc, said in (distributed(s, r) for r in ROLES)))
        s.asked.clear(), s.ran.clear()
        plan = {**dict.fromkeys(("跳板机", "Claude 服务器", "VM"), "补好角色包的权限，内容不变"), "GPU 服务器": "补好角色包的权限和旁边的 ZIP，内容不变"}

        def planned(out):
            return all(re.search(rf"(?m)^  {name} +{what}$", out) for name, what in plan.items())
        out = s.admin("setup", "--check-only", answers=[SURE])
        verify("setup --check-only: the plan names it for each machine, and nothing is changed", planned(out)
               and "预检通过，没有改任何东西" in out
               and difference(state, trees(s)) == {} and kept() == on_record and not s.asked and not s.ran)
        out = s.admin("setup", rc=3, answers=[(START[0], "n")])
        verify("setup, and n: the same", planned(out) and difference(state, trees(s)) == {} and not s.asked and not s.ran)

        def cut(q):
            """The line to the second machine breaks when the first one is done."""
            if q["kind"] == "program" and q["role"] == "claude" and os.access(folders["jump"] / "tp-gpu-kit/relay/setup-relay.sh", os.X_OK):
                s.hook = None
                s.cut("claude")
        s.hook = cut
        out = s.admin("setup", rc=1, answers=[START])
        verify("setup, and y, but the line breaks after the first machine: that one is mended, and the tool stops", not s.hook and out.count("补好了") == 1
               and "11/11" not in out and set(difference(state, trees(s))) in ({"jump home"}, {"jump home", "claude home"}) and same(distributed(s, "jump")))
        marks = s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", "tp-gpu-user1", "tp-gpu-user2")[1]
        s.ran.clear()
        out = s.admin("setup", answers=[START])
        after = trees(s)
        verify("   the same command goes on with the others, and the check at the end finds nothing", out.count("补好了") in (2, 3) and out.count("没有警告") == 4
               and "四台都装好了，没有要处理的地方" in out and "5/11" not in out)
        changed = difference(state, after)
        verify("   only the packs' folders have changed: the permissions, and the ZIP that was missing. Every file's content is the same", set(changed) == {
            f"{r} home" for r in (*ROLES, "vm")} and all(p.startswith(("tp-r2.3.6", "tp-gpu-kit")) for d in changed.values() for p in d)
            and all(packed(d) == content for d, content in ((folders[r], packed_in(new, r)) for r in ROLES)))
        verify("   nothing was installed again, no service and no container was started again, and the version on record is untouched",
               kept() == on_record and not (s.conf / "before.json").exists() and s.events == ["created1", "created2"]
               and s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}", "tp-gpu-user1", "tp-gpu-user2")[1] == marks
               and not any(re.search(r"systemctl (re)?start|systemctl enable|docker compose|install|apt", " ".join(cmd)) for _, cmd in s.ran))
        verify("distribute.py takes over: it finds its own version on all three, and changes nothing", all(same(distributed(s, r)) for r in ROLES)
               and difference(after, trees(s)) == {})
        for _ in range(2):
            out = s.admin("setup")
            verify("setup again: nothing is left to do, and nothing is asked", out.count("已经装好，只核对") == 4 and "开始？" not in out
                   and difference(after, trees(s)) == {} and all(same(distributed(s, r)) for r in ROLES))

        # somebody has changed a file as well: that is not mended
        file = folders["claude"] / "tp-gpu-kit/START.md"
        good = file.read_bytes()
        file.write_bytes(good + b"\n")
        (folders["jump"] / "tp-jump.zip").unlink()
        state = trees(s)
        out = s.admin("setup", rc=1)
        verify("a folder with another content is not mended, and neither are the others meanwhile", "和这一版不同" in out and difference(state, trees(s)) == {})
        file.write_bytes(good)
        out = s.admin("setup", answers=[START])
        verify("only the ZIP is missing, on one machine: only that is mended", out.count("补好了") == 1 and re.search(r"(?m)^  跳板机 +补好角色包的旁边的 ZIP，内容不变$", out)
               and all(same(distributed(s, r)) for r in ROLES))


def scenario_second():
    """Servers that the second version of the tool (bdc59db) has set up, and a change of a key that broke off there: this version goes on from that."""
    taken_over("bdc59db")


def scenario_third():
    """The same with the third version (39385ba). And what it has left open when it said that the old server cannot get in any more: this one ends it."""
    taken_over("39385ba", left_open)


def scenario_fourth():
    """The same with the fourth version (10a6a9e). What it has left half done, this version goes on with."""
    taken_over("10a6a9e")


def scenario_fifth():
    """The same with the fifth version (689e9fe), whose programs were in the SSH commands. Its settings on the Mac are used as they are."""
    taken_over("689e9fe")


def left_open(s, two, new, old):
    """39385ba: the record of the logins is rotated away between its two looks, and one of the two old connections stays open."""
    code = by_hand(s, "two", 2)
    s.tool = old
    second_look(s, lambda: rotate(s, 2), 2)
    out = s.admin("add", rc=1, answers=[("  > ", code), START])
    verify("39385ba, after a change by hand: it says that the old server cannot get in any more, and gives the access code, while an old connection is open",
           "已经进不了这个容器" in out and joint.codes(out, "ACCESS") and one_left(s, two))
    s.tool = new
    out = s.admin("add", rc=1, answers=[("  > ", code), START, (ODD, "n")])
    verify("   this version, the same code: it asks about that one. n: it is still open, so it is not said that nobody gets in", one_left(s, two)
           and "已经进不了" not in out and "照你选的，留着 1 条" in out)
    out = s.admin("add", answers=[("  > ", code), START, (ODD, "y")])
    use(s, "two", out)
    verify("   y: it ends. The container, the files and the job are as they were, and the colleague works over the new way", two.all_closed()
           and two.still_there() and s.works("two"))


def one_left(s, who):
    """The old key opens nothing any more, but something that was opened with it still works."""
    return not s.old_path(who.n, who.key) and (who.shared() or s.answers(who.own))


def taken_over(commit, more=None):
    with site() as s:
        new = s.tool
        s.tool = old = console.first_version(s.w / commit, sim.KIT.resolve().parent, commit)
        record, copy = s.conf / "before.json", s.w / "before.json"

        def keep(q):
            """What this version has put on record before it installs, as it is at last."""
            if record.exists():
                shutil.copy(record, copy)
        s.hook = keep
        installed(s)
        one, two = Colleague(s, "one", 1), Colleague(s, "two", 2)
        code, replace, seen = usercode(s, "one"), (put(r"換成這把新的.*\[y/N\]："), "y"), []

        def cut(q):
            """The line to the VM breaks when the new key is in, before what is open there has ended."""
            if q["kind"] == "question" and q["role"] == "vm" and q["chain"][:2] == ["choose", "menu_loop"]:
                seen.append(q)
                if len(seen) == 2:
                    s.hook = None
                    s.cut("vm")
        s.hook = cut
        s.admin("add", rc=1, answers=[("  > ", code), START, replace])
        s.settle()
        verify(f"{commit} has installed the servers. It broke off when the new key was in: what the colleague had open with the old one is still open",
               not s.hook and one.shared() and s.answers(one.own) and s.answers(one.over) and not s.old_path(1, one.key))
        s.tool, state = new, trees(s)

        def touched():
            """Everything that has changed, but for the file that a colleague's own job writes all the time."""
            return {k: left for k, v in difference(state, trees(s)).items() if (left := [p for p in v if not p.endswith("/workspace/beat")])}
        out = s.admin("setup", "--check-only", answers=[])
        verify("setup --check-only of this version: nothing is left to do on any of the four, and nothing is changed",
               out.count("已经装好，只核对") == 4 and touched() == {} and all(same(distributed(s, r)) for r in ROLES))
        out = s.admin("check", rc=1)
        verify("check: all is well, but for the colleague whose key was being changed. It says what to do", out.count("没有警告") == 4
               and re.search(r"one：登记了，还没有开通。再执行一次 add", out) and touched() == {})
        out = s.admin("add", answers=[("  > ", code), START])
        verify("add with the same code goes on: what was open with the old key ends", one.all_closed() and "换金钥以前登录的连接都断开了，旧的金钥进不来" in out)
        verify("   the container, the files and the job are as they were, and so is everything of the other colleague",
               one.still_there() and two.still_there() and two.all_open())
        use(s, "one", out)
        verify("   and the colleague works", s.works("one"))
        shutil.copy(copy, record)
        out = s.admin("check")
        verify(f"what {commit} has put on record before it installed is compared to the end: nothing was started anew",
               "两台没有重新开机，容器也没有重新启动" in out and "无法判断" not in out and out.count("没有警告") == 4 and not record.exists())
        out = s.admin("setup")
        verify("setup: nothing is asked, and all is well", "开始？" not in out and "四台都装好了，没有要处理的地方" in out
               and all(same(distributed(s, r)) for r in ROLES))
        if more:
            more(s, two, new, old)


def packed(folder):
    """{file: content} of a pack that lies on a machine."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.suffix != ".zip"}


def packed_in(tool, role):
    with zipfile.ZipFile(tool / "tp-gpu-kit-r2.3.6.zip") as z, zipfile.ZipFile(io.BytesIO(z.read(f"tp-gpu-kit/packages/tp-{role}.zip"))) as pack:
        return {n: pack.read(n) for n in pack.namelist()}


def scenario_both():
    """tp-admin.py and distribute.py can be used one after the other, on the same servers, in any order."""
    with site() as s:
        def deliver(role):
            return distributed(s, role)
        roles = ROLES
        s.admin("setup", answers=[START, CHANGES])
        state = trees(s)
        verify("tp-admin.py first: distribute.py finds its own version, and changes nothing", all(same(deliver(r)) for r in roles)
               and difference(state, trees(s)) == {})
        out = s.admin("check")
        verify("   and tp-admin.py still knows it", out.count("没有警告") == 4 and all(same(deliver(r)) for r in roles))
    with site() as s:
        first_one = [deliver(r) for r in roles]
        state = trees(s, *roles)
        out = s.admin("setup", answers=[START, CHANGES])
        after = trees(s, *roles)
        verify("distribute.py first: tp-admin.py takes the folder as it is, to the last bit", all(x[0] == 0 and " NEW\n" in x[1] for x in first_one)
               and out.count("已经有了，内容相同") == 3 and all(state[f"{r} home"] == after[f"{r} home"] for r in roles) and all(same(deliver(r)) for r in roles))

        # what others leave behind: unpacked by hand, with other permissions, without the ZIP, or with a damaged one
        for what, change in (
                ("unpacked by hand, others in the group can write", lambda d: [p.chmod(0o775 if p.is_dir() else 0o664) for p in (d, *d.rglob("*"))]),
                ("everything can be executed", lambda d: [p.chmod(0o777) for p in (d, *d.rglob("*"))]),
                ("the ZIP beside it is gone", lambda d: next(d.glob("*.zip")).unlink()),
                ("the ZIP beside it is damaged", lambda d: next(d.glob("*.zip")).write_bytes(b"x")),
                ("the ZIP beside it is a link", lambda d: (next(d.glob("*.zip")).rename(s.w / "z"), (d / f"tp-{d.parent.name[6:]}.zip").symlink_to(s.w / "z"))),
                ("as an earlier version of the tool left it: no ZIP, no right to execute", lambda d: (next(d.glob("*.zip")).unlink(), [
                    p.chmod(0o600) for p in d.rglob("*") if p.is_file()]))):
            for r in roles:
                change(s.w / f"admin-{r}/tp-r2.3.6")
            (s.w / "z").unlink(missing_ok=True) if "link" not in what else None
            wrong, others, alone = [deliver(r)[0] for r in roles], trees(s), "everything" not in what       # other accounts may write: the whole way
            out = s.admin("setup", answers=[START])
            verify(f"a folder that distribute.py would not take ({what}): setup finds it by itself and puts it right, then both take it", all(wrong)
                   and out.count("已经有了，内容相同") == (3 if alone else 4) and all(same(deliver(r)) for r in roles)
                   and all(v[0] in ("0o600", "0o700") for r in roles for v in first.tree(s.w / f"admin-{r}/tp-r2.3.6").values())
                   and (set(difference(others, trees(s))) == {f"{r} home" for r in roles} or not alone)
                   and json.loads((s.conf / "settings.json").read_text())["installed"] == "tp-r2.3.6")
        (s.w / "admin-jump/tp-r2.3.6/tp-gpu-kit/README-NEW").write_text("x")
        verify("a file too many: neither of them writes over it", deliver("jump")[0] == 3 and "和这一版不同" in s.admin("setup", rc=1)
               and (s.w / "admin-jump/tp-r2.3.6/tp-gpu-kit/README-NEW").exists())


def scenario_ranges():
    """An address range written with a mask: the tool takes it, and hands on what the kit takes."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    with zipfile.ZipFile(io.BytesIO(tool.packs()["jump"][0])) as z, tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        (Path(d) / "side.py").write_bytes(z.read("tp-gpu-kit/claude-side.py"))
        kit = joint.load(Path(d) / "side.py")
        for typed, want in (("192.0.2.0/255.255.255.0", "192.0.2.0/24"), ("192.0.2.0/0.0.0.255", "192.0.2.0/24"), ("192.0.2.7", "192.0.2.7"),
                            ("192.0.2.7/32", "192.0.2.7/32"), ("192.0.2.7/255.255.255.255", "192.0.2.7/32"), ("10.0.0.0/08", "10.0.0.0/8"),
                            (" 192.0.2.7， 198.51.100.0/255.255.255.240、203.0.113.9 ", "192.0.2.7,198.51.100.0/28,203.0.113.9")):
            verify(f"{typed.strip()} is {want}, which the kit takes", tool.check_from(typed) == want and kit.valid_from(want))
        for typed in ("192.0.2.7/24", "192.0.2.0/255.255.0.255", "10.0.0.0/7", "0.0.0.0/0", "0.0.0.0/0.0.0.0", "2001:db8::1", "192.0.2",
                      "192.0.2.256", "x", "", ","):
            try:
                got = tool.check_from(typed)
            except ValueError:
                got = None
            verify(f"{typed or 'nothing'!r} is not taken", got is None)
        nets = [f"{a}.{b}.0.0/{m}" for a in (10, 172, 198) for b in (0, 16, 51) for m in (*range(8, 33), "255.255.0.0", "255.255.255.0", "0.0.255.255")]
        taken = []
        for x in nets:
            with contextlib.suppress(ValueError):
                taken.append(tool.check_from(x))
        verify(f"whatever the tool takes, the kit takes too ({len(taken)} ranges)", len(taken) > 100 and all(kit.valid_from(x) for x in taken))
    with site() as s:
        s.set(claude_from=f"{OUT}/255.255.255.255", gpu_from=f"{G}/255.255.255.255")       # as an earlier version of the tool kept them
        out = s.admin("setup", answers=[START, CHANGES])
        verify("settings of an earlier version with such ranges: the installation goes through, and nobody is asked for them again", "装好了" in out
               and s.state("jump")["claude"] == f"{OUT}/32" and s.state("jump")["direct"]["from"] == f"{G}/32" and "由你决定" not in out.split("6/11")[1]
               and s.admin("check").count("没有警告") == 4)


NARROW = """#!/usr/bin/python3 -I
# ssh as on a Mac where a request over a shared connection fails when it is of certain lengths (MOST: or longer than that)
import os, sys
said = sys.argv[-1].encode()
if "-oControlMaster=no" in sys.argv and "-W" not in sys.argv and ({low} <= len(said) <= {high} or len(said) > {most}):
    print("mux_client_request_session: send fds failed", file=sys.stderr)
    sys.exit(255)
os.execv("/usr/bin/ssh", ["/usr/bin/ssh", *sys.argv[1:]])
"""


def narrow(s, tool, low=0, high=0, most=1 << 30):
    """A copy of this tool that uses such an ssh."""
    folder = s.w / f"narrow{len(list(s.w.glob('narrow*')))}"
    folder.mkdir()
    (folder / "ssh").write_text(NARROW.format(low=low, high=high, most=most))
    (folder / "ssh").chmod(0o755)
    (folder / "ssh-keygen").symlink_to("/usr/bin/ssh-keygen")
    for p in Path(TOOL).glob("*.zip"):
        (folder / p.name).symlink_to(p)
    text = tool.replace('SSH = "/usr/bin/ssh" ', f'SSH = "{folder}/ssh" ')
    assert text != tool
    (folder / "tp-admin.py").write_text(text)
    return folder


def scenario_long():
    """No long SSH commands: a Mac where some lengths fail, as it was with 689e9fe; and how a program gets to a server instead."""
    tool = sim.load("tp_admin", Path(TOOL) / "tp-admin.py")
    new = (Path(TOOL) / "tp-admin.py").read_text()
    Halt, Lost = tool.Halt, tool.Lost

    with tempfile.TemporaryDirectory(prefix="tp-mac-") as d:
        d = Path(d)

        class Line(tool.Local):
            """No SSH: the command runs here. through: what its input goes through on the way; sudo: as for an account with a password, or without."""
            def __init__(self, through="", sudo=None):
                super().__init__("jump", "local", d / "local")
                self.through, self.home = through, str(d)
                self.uid = 0 if sudo is None else 1000
                (d / "jump.password").write_text(sudo or "")
                self.password = sudo or None

            def ssh(self, *more):
                return ["/bin/sh", "-c", f'PATH="{d}/bin:$PATH" SIM_ROLE=jump SIM_PLACE="{d}"; export PATH SIM_ROLE SIM_PLACE; {self.through} eval "$1"']
        (d / "bin").mkdir()
        (d / "bin/sudo").write_text(sim.SUDO)
        (d / "bin/sudo").chmod(0o755)
        echo = tool.TELL + ("import hashlib\nsee = lambda x: [len(x), hashlib.sha256(x.encode('utf-8', 'surrogatepass')).hexdigest()]\n"
                            "tell(ready=1)\ntell(args=[see(x) for x in sys.argv[2:]], code=see(more), line=json.loads(sys.stdin.readline())['x'], rest=os.read(0, 1).decode())\n")

        def see(x):
            return [len(x), hashlib.sha256(x.encode("utf-8", "surrogatepass")).hexdigest()]
        pack = tool.packs()["gpu"]
        lists = [json.dumps(pack[2]), json.dumps(pack[3]), json.dumps({f"文件 '{i}' \"$x\" `y`": "f" * 64 for i in range(3000)}, ensure_ascii=False),
                 "a\nb\\ \x01'\"", "", "\udce4"]
        for how, sudo in (("as root", None), ("sudo without a password", ""), ("sudo with a password", "jump-Secret 1'\"$密")):
            for size in (8 << 10, 16 << 10, 32 << 10, 300 << 10):
                server, more = Line(sudo=sudo), "程" + "p" * size
                remote = server.start(f"more = {more!r}\n" + echo, *lists)
                assert remote.read(20)[1] == {"ready": 1}
                sent = remote.sent
                remote.send(x="answer")
                remote.p.stdin.close()
                got = remote.read(20)[1]
                verify(f"{how}: a program of {size >> 10} KB and arguments of {sum(map(len, lists)) >> 10} KB arrive as they are, nothing else mixed in; the "
                       f"command has {len(remote.p.args[-1].encode())} bytes", got == {"args": [see(x) for x in lists], "code": see(more), "line": "answer",
                       "rest": ""} and sent == bool(sudo) and len(remote.p.args[-1].encode()) < 1024 and remote.read(20)[1] is None)
        verify("nothing of the program or its arguments is in the command", "see = lambda" not in remote.p.args[-1] and "ffff" not in remote.p.args[-1]
               and "Secret" not in remote.p.args[-1])

        ran, mark = d / "ran", "x" * 200000
        program = f"open({str(ran)!r}, 'w').close()\n" + echo + f"more = {mark!r}\n"

        def fails(through, kind=Halt, sudo=None, **more):
            server = Line(through, sudo)
            try:
                server.call(program, "a", most=20, **more)
            except kind as e:
                return "" if ran.exists() else f"{e} {e.said}"
            return ""
        cut = f"{sys.executable} -c 'import os, sys; n = int(sys.argv[1])\nwhile n > 0 and (x := os.read(0, n)): n -= len(x); os.write(1, x)' "
        for n in (0, 1, 512, 8192, 40000):
            verify(f"the input ends after {n} bytes: nothing is executed", "没有收完整，没有执行" in fails(f"{cut} {n} |"))
        other = f"{sys.executable} -c 'import os, signal, sys\nsignal.alarm(3)\nwhile x := os.read(0, 65536): os.write(1, x.replace(*map(str.encode, sys.argv[1:3])))' "
        for a, b in (("x", "y"), ("w", "a"), ("{", "[")):
            verify(f"the input is altered on the way ({a} is {b}): nothing is executed", "核对不符，没有执行" in fails(f"{other} '{a}' '{b}' |"))
        verify("   the same with sudo", "核对不符，没有执行" in fails(f"{other} x y |", sudo="secret") and "没有收完整" in fails(f"{cut} 5000 |", sudo="secret"))
        wrong = Line(sudo="secret")
        (d / "jump.password").write_text("another")          # it was changed there
        try:
            wrong.call(program, "a")
            said = ""
        except Halt as e:
            said = str(e)
        verify("a wrong password: said after one try, and the program is not sent", "sudo 密码不对" in said and not ran.exists() and wrong.password is None
               and (d / "sudo.log").read_text().count("\n") >= 1)
        for what, first_ in (("another event", '{"ready": 1}'), ("a result", '{"uid": 0}'), ("no JSON", "{"), ("a list", "[1]")):
            fake = f"""python3() {{ : > {d}/got; printf '\\036%s%s\\n' "$5" '{first_}'; cat > {d}/got; }};"""
            verify(f"{what} comes before the program was asked for: cut off, nothing is sent", "看不懂" in fails(fake) and (d / "got").read_bytes() == b"")
        tool.SILENT = 5
        verify("a server that asks for the program and then does not take it", "没有收完要执行的程序" in fails(
            """python3() { printf '\\036%s{"load": 1}\\n' "$5"; exec sleep 100; };""", Lost))
        tool.SILENT = 300
        began = time.time()
        p = sp.Popen(["/usr/bin/python3", "-I", "-B", "-c", tool.LOADER.replace("alarm(300)", "alarm(1)"), "n", "5000", "0" * 64], stdin=sp.PIPE, stdout=sp.PIPE)
        p.stdin.write(b"x" * 100)
        p.stdin.flush()
        verify("a server that waits for a Mac that has gone ends by itself", p.wait(20) == -signal.SIGALRM and time.time() - began < 15)
        p.stdin.close()
        p.stdout.close()

        # the real programs that take something from their input afterwards
        blob, _, files, _ = tool.packs()["jump"]
        for how, sudo in (("without", ""), ("with", "jump-Secret-1")):
            home = d / f"home-{how}"
            home.mkdir()
            args = (home, "tp-r2.3.6", "tp-jump.zip", tool.PACKS["jump"])
            one, two = (Line(sudo=sudo).call(tool.PUT, *args, send={"zip": base64.b64encode(blob).decode()}, most=60) for _ in range(2))
            verify(f"PUT, sudo {how} a password: the pack is taken, and is the same afterwards", one == {"done": "new", "old": ""} and two == {"done": "same"}
                   and all(hashlib.sha256((home / "tp-r2.3.6" / n).read_bytes()).hexdigest() == x for n, x in files.items()))
            bad = Line(sudo=sudo).call(tool.PUT, d / "none", *args[1:], send={"zip": base64.b64encode(blob[:-1]).decode()}, most=60)
            verify("   a pack that is not whole is not taken, as before", "不完整" in bad.get("error", "") and not (d / "none").exists())
            text = ("import sys\ndef yes(title):\n    return input(title)\ndef main():\n"
                    "    got = [yes(f'{i}？') for i in range(300)]\n    print('all', got == [f'回答 {i}' * (i % 7 * 200 + 1) for i in range(300)])\nmain()\n")
            kit = home / "kit/tp-gpu-kit"
            kit.mkdir(parents=True)
            (kit / "claude-side.py").write_text(text)
            script = str(kit / "claude-side.py")
            remote = Line(sudo=sudo).start(tool.BRIDGE, json.dumps({"tp-gpu-kit/claude-side.py": hashlib.sha256(text.encode()).hexdigest()}), "{}", "0",
                                           script, "jump", shown=[script])
            asked, shown = 0, ""
            while True:
                said, event = remote.read(20)
                shown += said
                if event is None or event == "idle" or "end" in event:
                    break
                if "q" in event:
                    remote.send(a=f"回答 {asked}" * (asked % 7 * 200 + 1))
                    asked += 1
            verify(f"BRIDGE, sudo {how} a password: 300 questions, every answer arrives at its own", asked == 300 and "all True" in shown and event["end"] == 0)
            verify("   whoever looks on the server for a running script finds it: who runs it, and which", remote.p.args[-1].count(script) == 1
                   and tool.BRIDGE.split("\n")[0] in remote.p.args[-1])
            remote.cut()

    with site() as s:
        before = trees(s)
        s.tool = console.first_version(s.w / "689e9fe", sim.KIT.resolve().parent, "689e9fe")
        old = (s.tool / "tp-admin.py").read_text()
        s.admin("setup", "--check-only")
        sizes = {}
        for role, command, *_ in s.commands():
            sizes.setdefault(role, []).append(len(command.encode()))
        bad = max(sizes["jump"])                                            # the PROBE; "low" to "high" as wide as on macOS
        others = [n for r in ("claude", "gpu", "vm") for n in sizes[r]]
        low, high = bad - 20, bad + 20
        assert not any(low <= n <= high for n in others) and max(others) > high, (bad, sorted(others))
        s.tool = narrow(s, old, low, high)
        out = s.admin("setup", "--check-only", rc=1)
        verify(f"689e9fe on a Mac where commands of about {bad} bytes fail: only the check of the jump does, though others are longer ({max(others)})",
               "跳板机的连接断了" in out and all(f"✓ {x}" in out for x in ("Claude 服务器", "GPU 服务器", "VM")))
        run = [sim.PYTHON, "-I", s.tool / "tp-admin.py", "selftest"]
        env = {**os.environ, "HOME": str(s.mac), "LANG": "C.UTF-8"}
        code, out = terminal(run, env)
        verify("   and its selftest says nothing of it: none of its commands has such a length", code == 0 and "自检通过" in out)
        s.tool = narrow(s, new, low, high)
        verify("this version there: all four pass, nothing is changed", "预检通过，没有改任何东西" in s.admin("setup", "--check-only")
               and difference(before, trees(s)) == {} and not s.ran)
        s.tool = narrow(s, new, most=2048)
        code, out = terminal([sim.PYTHON, "-I", s.tool / "tp-admin.py", "selftest"], env)
        verify("selftest where every command over 2048 bytes fails", code == 0 and "✓ 长的程序和参数" in out)
        text = new.replace('"-c", title + LOADER,', '"-c", title + LOADER + "#" * 4000,')
        assert text != new
        code, out = terminal([sim.PYTHON, "-I", narrow(s, text) / "tp-admin.py", "selftest"], env)
        verify("   it notices when the commands get long again, on any system", code == 1 and "SSH 命令太长" in out)
        (s.w / "commands").unlink()

        def halfway(where, act):
            """The tool, but this happens when a part of the program for the jump with this text in it has been sent."""
            line = "                        self.write(body)\n"
            assert new.count(line) == 1
            return narrow(s, new.replace(line, f"""                        self.write(body[:3000])
                        if self.server.key == "jump" and b"{where}" in body:
                            {act}
                        self.write(body[3000:])
"""))
        for what, where, args in (("the check", "os-release", ("setup", "--check-only")), ("the pack", ".tp-delivery-", ("setup",))):
            more = {"answers": [START]} if len(args) == 1 else {}
            s.tool = halfway(where, "self.server.close()")
            out = s.admin(*args, rc=1, **more)
            verify(f"the line breaks while the program for {what} is on its way: said, and it was not executed", "跳板机的连接断了" in out
                   and difference(before, trees(s)) == {} and not s.ran)
            s.tool = halfway(where, "raise KeyboardInterrupt")
            out = s.admin(*args, rc=130, **more)
            verify("   the same with Ctrl-C", "已经停下" in out and difference(before, trees(s)) == {} and not s.ran and not s.masters())

        s.tool = narrow(s, new, most=2048)
        out = s.admin("setup", answers=[START, CHANGES])
        verify("the whole installation where every command over 2048 bytes fails", "装好了" in out)
        verify("   the programs on the servers are only asked for by their short commands, nothing is left on the disks", not [
            p for r in ("jump", "claude", "gpu", "vm") for p in (s.w / f"admin-{r}").rglob("*") if p.is_file() and "tp-gpu-kit" not in p.parts
            and p.name not in ("tp-jump.zip", "tp-claude.zip", "tp-gpu.zip")])
        verify("   check", s.admin("check").count("没有警告") == 4)
        out = s.admin("add", answers=[("  > ", usercode(s, "three")), START])
        use(s, "three", out)
        verify("   add", s.works("three"))
        s.admin("remove", "three", answers=[(r"移除 three？\[y/N\]：", "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("   remove", not s.works("three"))
        sent = s.commands()
        verify(f"   {len(sent)} commands, the longest has {max(len(c.encode()) - 6 for _, c, *_ in sent)} bytes, for programs of up to {max(x[3] for x in sent)}",
               all(c.startswith("short ") for _, c, *_ in sent) and {r for r, *_ in sent} == {"jump", "claude", "gpu", "vm"})
        verify("   no password and no code in them", not any(x in c for _, c, *_ in sent for x in (*sim.PASSWORDS.values(), "TPGPU1-")) and secrets_kept(s))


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
