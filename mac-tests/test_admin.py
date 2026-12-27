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
        four = {k: SimpleNamespace(key=k, keys=[f"ssh-ed25519 {k.upper()}"], facts={
            "pack": "", "loose": "", "state": {}, "link": None, "change": list(change)}) for k in ("jump", "claude", "gpu", "vm")}
        four["jump"].facts["state"] = {"jump": {"done": list(done), "direct": {"hostkey": kept}}} if done else {}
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

    def people(here, there):
        return tool.people(Here(jump=SimpleNamespace(facts={"state": {"jump": {"users": {"x": here} if here else {}}}}),
                                vm=SimpleNamespace(facts={"users": [{"name": "x", "n": 1, "active": True, "provisioning": None, **there}] if there else []})))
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
    verify("   and one the jump does not know is not a fault", people(None, have) == ({}, ["x"]) and people(None, {**have, "active": False}) == ({}, []))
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
            (["新旧两边都进不来。执行 add" in x and "要退回旧的那台" in x for x in found], waiting) for found, waiting in (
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
                                facts={"users": users, "kept": {"容器": {x: "" for x in running}}}, call=lambda *a: {"error": ""})
        talk = SimpleNamespace(text=text, stuck="", menu=[], trusted=True, offers=[], end=0)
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
    verify("   but the firewall is still missed there", old == [] and "没有确认是好的：防火墙、容器的服务" in own)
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
            server.facts = {"state": {}}
            old, own = tool.findings(Here(jump=server), server, talk)
            verify(f"a role script that {what} before its menu: its last words are shown", any(want in x for x in old)
                   and "脚本还没有到选单就结束了，所以没有检查" in own)
    crash = 'Traceback (most recent call last):\n  File "/srv/tp-vm/tp-vm-check.py", line 3, in <module>\nValueError: no\n'
    verify("a check program that crashes is reported", [x.split(":")[0] for x in found(crash)[0]] == ["Traceback (most recent call last)", "ValueError"])
    verify("a script that prints all that is wanted and then does not end properly is reported", found("", end=1) == ([], ["脚本没有正常结束，原因看完整的记录"]))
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
        stops("a GPU server that is not deployed", "GPU 服务器还没有部署完", change={gpu_file: {**gpu, "done": gpu["done"][:-1]}})
        stops("a VM that is not finished", "VM 还没有设定完", change={vm_file: {**vm, "done": vm["done"][:-1]}})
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
        for text in ("{", "[1]", '{"q": "x"}', '{"end": {}}'):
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
        verify("   until it is as before", "和安装前记下的相同" in out and "WireGuard 1 项" in out and "和安装前" not in s.admin("check"))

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
        s.inspected.clear()
        out = s.admin("check", rc=1)
        verify("a check of the GPU server's own that is not the one in the pack is not executed", {x for x, _ in s.inspected} == {"vm"}
               and "/srv/tp-vm/tp-vm-check.py（和这一版不同，没有执行）" in out)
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
        end = time.time() + 20
        while not all(s.listening(x) for x in sim.DIRECT.values()) and time.time() < end:
            time.sleep(.5)
        verify("   when that is put right on the jump, it comes back by itself", time.time() < end)
        out = s.admin("setup", answers=[START])
        verify("   and setup finishes", "装好了" in out and "由你决定" not in out and s.works("three"))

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
        marks = dict(x.lstrip("/").split(" ", 1) for x in s.docker("inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}",
                                                                   "tp-gpu-user1", "tp-gpu-user2")[1].splitlines())
        (s.conf / "before.json").write_text(json.dumps({"vm": {"容器": {k: f"/{k} {v}" for k, v in marks.items()}}}))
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
            r"\n +只是重新登记的（跳板机重装过、换过一台），或全新的用户，到这里就好了。现在才从旧的那台换过来的话：原来那台跳板机上还有 three 的登记，金钥也没有换过", out))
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
                ("*more, most=100, cwd=", "*more, most=3, cwd="),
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
        (s.w / "vm.trick").write_text(json.dumps({"when": "inspect", "wait": 6}))
        out = s.admin("check", rc=1)
        verify("the check a machine makes by itself once a minute does not come to an end: that is what is said, not that the machine is silent",
               re.search(r"！ *VM +要处理的\n +这台每分钟自己也做一次的检查没有通过，或没有执行成：\n +│ python3 .*check-containers.py（3 秒没有做完）\n", out)
               and out.count("没有警告") == 3)
        time.sleep(4)
        began = time.time()
        with (s.machines["claude"] / "run/tp-gpu-setup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = s.admin("check", rc=1)
        verify("so does one where another script of the kit is at work all the time", "另一个设定脚本还开着，这次没有检查" in out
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
        for name in ("three", "four"):
            use(s, name, s.admin("add", answers=[("  > ", usercode(s, name)), START]))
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
        out = s.admin("remove", "two", answers=[(r"移除 two？\[y/N\]：", "y"), (question, "y"), (put(r"也刪除.*\[y/N\]："), "n")])
        verify("   closed: the jump has looked again, nothing is left, and the container is removed", port not in s.entries and not running(2)
               and "查过了，跳板机上没有 two 的授权和入口，也没有以前留下的" in out and "two 已经移除" in out and s.workspace(2).is_dir())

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
        time.sleep(3)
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
            r"\n +two：登记了，还没有开通。再执行一次 add，贴同一个同事码。VM 里已经换成新的金钥，用原来的进不来了：.*照 README 第 3 节「要退回旧的那台」做\n",
            s.admin("check", rc=1)))
        for part, where, said in (("top", "名称  two", "看不到容器现在怎样"), ("-eo pid,comm", "2/3 VM", "没有确认 two 换金钥以前登录的连接都断开了")):
            s.docker_fails = part
            out = s.admin("add", rc=1, answers=[("  > ", code), *[START] * ("2/3" in where)])
            verify("   the same code again, but Docker does not answer: neither before the start nor when they should be ended is anything taken for granted",
                   said in out.split(where)[1] and "Cannot connect to the Docker daemon" in out and "3/3" not in out and s.answers(two.own))
        s.docker_fails = ""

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
        out = s.admin("setup", "--check-only")
        verify("a GPU server without WireGuard, as one that never had a Switch: that is nothing to complain about", "预检通过" in out)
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
            out = s.admin("check", rc=len(lost), answers=[(question, "n")] * len(lost))
            verify("what the first version of the tool has put on record is still compared" + (", and a difference is named" if lost else ""),
                   "VM 的容器和安装前不同，少了：\n    │ tp-gpu-user9\n" in out if lost else "和安装前记下的相同" in out)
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
        for role, name in (("vm", "VM"), ("gpu", "GPU 服务器")):
            for what, end, said in (("finds something", (1, "tp-gpu-user1: not what it should be"), "结束码 1，tp-gpu-user1: not what it should be"),
                                    ("is killed without a word", (137, ""), "结束码 137")):
                s.inspect_fails = {role: end}
                out = s.admin("check", rc=1)
                verify(f"{name}: the check it also makes once a minute {what}: reported, and only there", re.search(
                    rf"！ *{name} +要处理的\n +这台每分钟自己也做一次的检查没有通过，或没有执行成：\n +│ .*{said}", out) and out.count("没有警告") == 3)
        s.inspect_fails = {}
        for n in (1, 2):
            for p in (*s.ends.pop(n), s.vm_ports.pop(n)):
                lab.stop(p)
        users = vm / "srv/tp-gpu/users.json"
        s.manage("vm", [x for name in ("one", "two") for x in ("2", name, "y", "y")] + [""])           # both removed on the VM, with their files
        s.inspected.clear()
        out = s.admin("check")
        verify("without any user the check of the containers is still made, and passes. That their service was never started is not a fault",
               json.loads(users.read_text())["users"] == [] and out.count("没有警告") == 4
               and ("vm", [str(vm / "srv/tp-gpu/build/check-containers.py")]) in s.inspected)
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


def scenario_both():
    """tp-admin.py and distribute.py can be used one after the other, on the same servers, in any order."""
    other = sim.load("distribute", Path(TOOL) / "distribute.py")
    with site() as s:
        def deliver(role, home=None):
            """distribute.py's own program for the server, as it sends it: (exit code, what it says). The real /opt/tp-gpu of this machine is not asked."""
            with zipfile.ZipFile(Path(TOOL) / other.MASTER) as z:
                blob = z.read(f"tp-gpu-kit/packages/tp-{role}.zip")
            program = other.RECEIVER
            for path in ("/opt/tp-gpu/site.code", "/etc/tp-tunnel", "/etc/ssh/tp-relay", "/srv/tp-gpu", "/srv/tp-vm"):
                assert program.count(f'"{path}"') == 1, path
                program = program.replace(f'"{path}"', f'"{s.w}/nowhere"')
            r = sp.run(["/usr/bin/python3", "-I", "-B", "-u", "-c", program, role, other.PACKAGES[role][1], str(len(blob)), "0" * 64],
                       input=b"SEND\n" + blob, capture_output=True, env={**os.environ, "HOME": str(home or s.w / f"admin-{role}")})
            return r.returncode, r.stdout.decode()
        roles = ("jump", "gpu", "claude")

        def same(answer):
            return answer[0] == 0 and " SAME\n" in answer[1] and "R2OK" in answer[1]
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
            wrong = [deliver(r)[0] for r in roles]
            settings = json.loads((s.conf / "settings.json").read_text())
            (s.conf / "settings.json").write_text(json.dumps({**settings, "installed": "tp-r2.3.5"}))     # so that setup delivers again
            out = s.admin("setup", answers=[START])
            verify(f"a folder that distribute.py would not take ({what}): setup puts it right, then both take it", all(wrong)
                   and out.count("已经有了，内容相同") == 4 and all(same(deliver(r)) for r in roles)
                   and all(v[0] in ("0o600", "0o700") for r in roles for v in first.tree(s.w / f"admin-{r}/tp-r2.3.6").values()))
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
