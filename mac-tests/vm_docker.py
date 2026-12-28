#!/usr/bin/python3
"""A stand-in for docker in the test VM of vm_admin.py: only what the pack's VM role calls.
A container is the pack's own entrypoint.sh and sshd_config, run as the colleague's UID in a sandbox of systemd.
With a real Docker in the VM (--engine) it only makes the trouble that a test wants, and leaves everything else to the real one."""
import json
import os
import re
import signal
import subprocess as sp
import sys
import time

BUILD, REAL, args = "/srv/tp-gpu/build", "/usr/libexec/docker-real", sys.argv[1:]


def out(*cmd):
    return sp.run(cmd, capture_output=True, text=True).stdout


def running():
    return sorted(int(x) for x in re.findall(r"(?m)^container(\d+)\.service", out("systemctl", "list-units", "--plain", "--no-legend",
                                                                                "--state=running", "container*.service")))


def there():
    """Containers that exist: also those that were stopped, until they are removed."""
    return sorted(int(x[9:]) for x in os.listdir("/run") if re.fullmatch(r"container\d+", x) and os.path.exists(f"/run/{x}/id"))


def names(words):
    """The numbers of the services that are named, or of all in compose.yaml."""
    with open(BUILD + "/compose.yaml") as f:
        found = words or re.findall(r"(?m)^  (tp-gpu-user\d+):", f.read())
    return [int(x.removeprefix("tp-gpu-user")) for x in found]


def up(n):
    if n in running():
        return
    with open("/srv/tp-gpu/users.json") as f:
        uid = next(u["uid"] for u in json.load(f)["users"] if u["n"] == n)
    d, home = f"/run/container{n}", f"/srv/tp-gpu/user{n}"
    os.makedirs(d, exist_ok=True)
    if n not in there():
        with open(d + "/id", "w") as f:
            f.write(os.urandom(32).hex())
    with open(BUILD + "/sshd_config") as f, open(d + "/sshd_config", "w") as to:
        to.write(re.sub(r"(?m)^Port .*", f"Port {2221 + n}\nListenAddress 172.31.251.2", f.read()))
    with open("/etc/passwd") as f, open(d + "/passwd", "w") as to:
        to.write(f.read() + f"dev:x:{uid}:{uid}::/home/dev:/bin/bash\n")
    binds = [f"BindPaths={home}/workspace:/workspace", f"BindPaths={home}/state:/var/lib/tp-gpu",
             f"BindReadOnlyPaths={home}/keys:/etc/tp-gpu/keys", f"BindReadOnlyPaths={d}/sshd_config:/etc/tp-gpu/sshd_config",
             f"BindReadOnlyPaths={d}/passwd:/etc/passwd", f"TemporaryFileSystem=/home:uid={uid}", "NoNewPrivileges=yes", "PrivateTmp=yes"]
    sp.run(["systemd-run", "-q", "--collect", f"--unit=container{n}", "--setenv=HOME=/home/dev", *(f"--property={x}" for x in binds),
            "/usr/bin/setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups", "/bin/sh", BUILD + "/entrypoint.sh"], check=True)


def ps(a):
    if "-q" in a:                       # for check-containers.py: there is nothing of a real container to check
        return
    want = [x.split("=", 1)[1] for x in a if x.startswith("name=")]
    form = a[a.index("--format") + 1] if "--format" in a else "{{.Names}}"
    for n in reversed(there() if "-a" in a else running()):
        if all(re.search(w.replace("^/", "^"), f"tp-gpu-user{n}") for w in want):
            print(form.replace("{{.Names}}", f"tp-gpu-user{n}").replace("{{.Status}}", "Up 2 minutes").replace("\\t", "\t"))


def logs(n):
    """What the container has written to its stderr, as docker logs --timestamps shows it."""
    for x in out("journalctl", "-b", "-o", "json", "--no-pager", "-u", f"container{n}").splitlines():
        e = json.loads(x)
        if e.get("_TRANSPORT") == "stdout":             # not what systemd says about it
            at, line = int(e["__REALTIME_TIMESTAMP"]), e["MESSAGE"]
            print(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at // 10**6)) + f".{at % 10**6:06}000Z",
                  line if isinstance(line, str) else bytes(line).decode(errors="replace"), file=sys.stderr)


def trouble():
    """What a test wants: /run/docker-fails holds a regex, such a command fails; /run/docker-kills: the check that calls this is killed, once;
    /run/docker-hides holds the numbers of processes that top does not show."""
    if os.path.exists("/run/docker-fails"):
        with open("/run/docker-fails") as f:
            if re.search(f.read().strip(), " ".join(args)):
                sys.exit("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")
    with open(f"/proc/{os.getppid()}/cmdline") as f, open("/proc/self/cgroup") as g:
        if os.path.exists("/run/docker-kills") and "check-containers.py" in f.read() and "/session-" in g.read():
            os.unlink("/run/docker-kills")
            os.kill(os.getppid(), signal.SIGKILL)
    if args[:1] == ["top"] and os.path.exists("/run/docker-hides") and "SHOWN" not in os.environ:
        with open("/run/docker-hides") as f:
            hidden = f.read().split()
        r = sp.run([os.path.abspath(__file__), *args], env={**os.environ, "SHOWN": "1"}, stdout=sp.PIPE, text=True)
        print("\n".join(x for x in r.stdout.splitlines() if x.split()[0] not in hidden))           # the first column is the number
        sys.exit(r.returncode)


def main():
    trouble()
    if os.path.exists(REAL):
        os.execv(REAL, ["docker", *args])
    if args[:1] == ["compose"]:
        what, svcs = args[1], [x for x in args[2:] if x.startswith("tp-gpu-user")]
        if what == "up":
            for n in names(svcs):
                up(n)
        elif what in ("stop", "down"):
            for n in names(svcs) if svcs else running():
                sp.run(["systemctl", "stop", f"container{n}"])
        elif what == "rm":
            for n in names(svcs):
                sp.run(["rm", "-rf", f"/run/container{n}"])
        elif what != "build":
            sys.exit(f"compose {what}: not in this stand-in")
    elif args[:1] == ["ps"]:
        ps(args[1:])
    elif args[:1] == ["exec"] and args[2:4] == ["pkill", "-f"]:
        with open(f"/sys/fs/cgroup/system.slice/container{int(args[1].removeprefix('tp-gpu-user'))}.service/cgroup.procs") as f:
            mine = f.read().split()
        found = [x for x in out("pgrep", "-f", args[4]).split() if x in mine]
        sys.exit(sp.run(["kill", *found]).returncode if found else 1)
    elif args[:1] == ["exec"]:
        n = int(args[1].removeprefix("tp-gpu-user"))
        assert args[2:] == ["/usr/sbin/sshd", "-T", "-f", "/etc/tp-gpu/sshd_config"], args
        os.execv("/usr/sbin/sshd", ["/usr/sbin/sshd", "-T", "-f", f"/run/container{n}/sshd_config",
                                    "-o", f"HostKey=/srv/tp-gpu/user{n}/state/ssh_host_ed25519_key"])
    elif args[:1] == ["logs"]:
        assert args[1:2] == ["--timestamps"] and len(args) == 3, args
        logs(int(args[2].removeprefix("tp-gpu-user")))
    elif args[:1] == ["top"]:
        n = int(args[1].removeprefix("tp-gpu-user"))
        with open(f"/sys/fs/cgroup/system.slice/container{n}.service/cgroup.procs") as f:
            mine = f.read().split()
        head, *lines = out("ps", *args[2:]).splitlines()                # as Docker does it: only the lines of the container
        at = head.split().index("PID")
        print("\n".join([head, *(x for x in lines if x.split()[at] in mine)]))
    elif args[:3] == ["inspect", "--format", "{{.Name}} {{.Id}} {{.State.StartedAt}}"]:
        for x in args[3:]:
            n = int(x.removeprefix("tp-gpu-user"))
            with open(f"/run/container{n}/id") as f:
                print(f"/{x}", f.read(), out("systemctl", "show", "-p", "ExecMainStartTimestampMonotonic", "--value", f"container{n}").strip())
    elif args[:2] == ["container", "inspect"]:
        there = [x for x in args[2:] if int(x.removeprefix("tp-gpu-user")) in running()]
        print(json.dumps([{"Name": "/" + x, "State": {"Running": True, "StartedAt": "2099-01-01T00:00:00Z"}, "Image": "sha256:0", "Mounts": []}
                          for x in there]))
    elif args[:2] == ["network", "inspect"]:
        sys.exit("Error response from daemon: network tp-gpu-net not found")
    elif args[:1] != ["image"]:
        sys.exit(f"{args}: not in this stand-in")


main()
