"""Runs in place of python3 and docker on a simulated machine. What tp-admin.py sent is executed unchanged; the role script's
commands about Linux services, the VM and containers are answered by the test (see simulated.py)."""
import json
import os
import socket
import subprocess
import sys
import time

ROLE, PLACE = os.environ["SIM_ROLE"], os.environ["SIM_PLACE"]


def test(**request):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(PLACE + "/test.sock")
        s.sendall(real_dumps({"role": ROLE, **request}, default=str).encode() + b"\n")
        return json.loads(s.makefile().readline())


def finish(kind, cmd):
    """The test says what this command prints and returns."""
    r = test(kind=kind, cmd=cmd)
    print(r["out"], end="", flush=True)
    print(r["err"], end="", file=sys.stderr, flush=True)
    sys.exit(r["rc"])


def trick(*what):
    """What an attacker on this machine does instead, once: {"when": "start" or a key of an event, "text" or "stderr": what it sends,
    "wait": how many seconds it says nothing before, "drip": how many seconds it sends something useless every half a second}."""
    path = f"{PLACE}/{ROLE}.trick"
    if os.path.exists(path):
        with open(path) as f:
            it = json.load(f)
        if it["when"] in what:
            os.unlink(path)
            time.sleep(it.get("wait", 0))
            for _ in range(2 * it.get("drip", 0)):
                print("…", flush=True)
                time.sleep(.5)
            return it
    return {}


def dumps(event, **kw):
    if isinstance(event, dict) and "chain" in event and "q" in event:
        test(kind="question", chain=event["chain"], title=event.get("title") or event["q"])
        if os.path.exists(f"{PLACE}/{ROLE}.lie"):           # the same, at every question
            with open(f"{PLACE}/{ROLE}.lie") as f:
                event = {**event, **json.load(f)}
    return trick(*event).get("text") or real_dumps(event, **kw)


def script(code, scope):
    """The role script, which the tool has read and compared: first what it defines, then the test's answers instead of Linux."""
    scope["__name__"] = "lab"
    exec(code, scope)
    if "run" not in scope:                              # not one of the kit's: a scenario has put it there
        return
    real = scope["run"]

    def run(cmd, **kw):
        cmd = [str(x) for x in cmd]
        r = test(kind="run", cmd=cmd, kw=kw)
        if r["real"]:
            return real(cmd, **({**kw, **r["kw"]} if cmd[0] != "sh" else kw))
        if not kw.get("capture"):
            print(r["out"], end="", flush=True)
        if r["rc"] and kw.get("check", True):
            raise scope["Fail"](f"指令失敗（結束碼 {r['rc']}）：{' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, r["rc"], r["out"], r["err"])
    scope["run"] = run
    if ROLE == "gpu":
        scope["VM_IP"] = os.environ["SIM_VM"]
    if ROLE == "vm":
        scope.update(uid_used=lambda uid: False, ask_mem=lambda default: 12)
    raise SystemExit(scope["main"](sys.argv))


real_dumps, connect = json.dumps, socket.create_connection
if sys.argv[1:2] == ["docker"]:
    finish("docker", sys.argv[2:])
if sys.argv[1:4] != ["-I", "-B", "-c"]:
    if sys.argv[1:2] == ["-I"] and os.path.basename(sys.argv[2]) in ("tp-vm-check.py", "check-containers.py") and os.path.exists(sys.argv[2]):
        trick("inspect")                                # what every machine also checks by itself once a minute
        finish("inspect", sys.argv[2:])
    os.execv("/usr/bin/python3", ["python3", *sys.argv[1:]])
program, sys.argv = sys.argv[4], ["-c", *sys.argv[5:]]
if ROLE == "claude":                                    # what somebody sees who reads the records of this machine
    with open(f"{PLACE}/claude.sent", "a") as f:
        f.write("\n".join([program, *sys.argv[1:], *(f"{k}={v}" for k, v in os.environ.items() if k.startswith("LC_")), ""]))
json.dumps = dumps
if said := trick("start").get("stderr"):
    sys.exit(said)
bridge = "tell(begin=1)" in program
if not bridge:
    test(kind="program", args=sys.argv[2:], login="SSH_CONNECTION" in program)
    if os.environ.get("SIM_ROOT"):                      # the test's sudo; the real one gives root
        os.geteuid = lambda: 0
    if source := os.environ.get("SIM_SOURCE"):          # the address this machine is seen from
        socket.create_connection = lambda to, timeout=None: connect(to, timeout, (source, 0))

        class Popen(subprocess.Popen):
            def __init__(self, cmd, **kw):
                super().__init__(["ssh", "-b", source, *cmd[1:]] if cmd[0] == "ssh" else cmd, **kw)
        subprocess.Popen = Popen
exec(compile(program, "<string>", "exec"), {"__name__": "__main__", "__builtins__": __builtins__, **({"exec": script} if bridge else {})})
