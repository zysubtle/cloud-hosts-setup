#!/usr/bin/env python3
"""Which lengths of an SSH command fail over a shared connection on this computer? It connects to no server: a temporary sshd of its own, on
127.0.0.1, under your account. Nothing but a folder in /tmp is written, and it is deleted afterwards.

    python3 -I mux_lengths.py

macOS gives a local socket a buffer of 8192 bytes (PIPSIZ in XNU's uipc_usrreq.c). ssh hands the command to the shared connection through such a
socket, and three file descriptors right after it. If a request that only just fits is what fails, a small range below 8192 is listed here, and
longer commands work again. On Linux, where the buffer is larger, nothing fails."""
import os
from pathlib import Path
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time

SSH = "/usr/bin/ssh"


def main():
    d = Path(tempfile.mkdtemp(prefix="tp-mux-", dir="/tmp"))
    sshd = shutil.which("sshd", path="/usr/sbin:/usr/local/sbin:/sbin")
    base = [SSH, "-F", "none", "-T", "-i", f"{d}/user", f"-oUserKnownHostsFile={d}/known", "-oIdentitiesOnly=yes", "-oIdentityAgent=none", f"-oControlPath={d}/s"]
    daemon = None
    try:
        for name in ("host", "user"):
            sp.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(d / name)], check=True, stdin=sp.DEVNULL)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        (d / "conf").write_text(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {d}/host\nAuthorizedKeysFile {d}/user.pub\nStrictModes no\nUsePAM no\n"
                                "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPidFile none\n")
        (d / "known").write_text(f"[127.0.0.1]:{port} " + (d / "host.pub").read_text())
        with (d / "log").open("w") as f:
            daemon = sp.Popen([sshd, "-D", "-e", "-f", str(d / "conf")], stdout=f, stderr=f)
        time.sleep(1)
        to = [f"-p{port}", "127.0.0.1"]
        sp.run([*base, "-oControlMaster=yes", "-oControlPersist=no", "-N", "-f", *to], check=True, stdin=sp.DEVNULL, timeout=30)
        bad = []
        for n in (*range(7900, 8400), 9000, 12000, 16384, 32768):
            command = "echo ok #" + "x" * (n - 9)
            try:
                r = sp.run([*base, "-oControlMaster=no", "-oProxyCommand=false", *to, command], stdin=sp.DEVNULL, capture_output=True, text=True, timeout=20)
                rc, out, said = r.returncode, r.stdout, r.stderr
            except sp.TimeoutExpired:
                rc, out, said = None, "", "no answer for 20 s"
            if rc or out != "ok\n":
                bad.append(n)
                print(f"{n} bytes: exit code {rc}, {' / '.join(said.split(chr(10)))[:200]}")
        print(f"{sys.platform}, TERM={os.environ.get('TERM', '')}: " + (f"{len(bad)} lengths failed, from {bad[0]} to {bad[-1]}" if bad else "no length failed"))
    finally:
        if daemon:
            sp.run([*base, "-O", "exit", "127.0.0.1"], stdin=sp.DEVNULL, capture_output=True)
            daemon.terminate()
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
