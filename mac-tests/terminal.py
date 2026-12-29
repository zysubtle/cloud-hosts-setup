"""Runs tp-admin.py on a terminal and answers it the way an administrator would. And: the version of it that came first."""
import hashlib
import io
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import subprocess as sp
import time
import zipfile

PYTHON = os.environ.get("TP_ADMIN_PYTHON") or shutil.which("python3")
WHO = {"跳板机": "jump", "Claude 服务器": "claude", "GPU 服务器": "gpu"}
ASKED = re.compile("(?m)^  (" + "|".join(WHO) + r")上 \S+ 的 sudo 密码（输入时不显示）：")       # the tool's own words start here


WITHDRAWN = {"c5b95ab": ("TP_ADMIN_FIRST", "e5a676ebbc06d89d7688b7ddb191a7b66e3b92fae8b03eef2b0c61f1bd45b64e"),
             "bdc59db": ("TP_ADMIN_SECOND", "142b423b6c3fb55adbef350d6ebee82242240f24600dc21856dce0eb2206fcaf"),
             "39385ba": ("TP_ADMIN_THIRD", "e51e0d798451d561c5acfab31590c06c7d916c90e8d243efdbb76424c06eb76d"),
             "10a6a9e": ("TP_ADMIN_FOURTH", "b2dd0b35586b413f87020e70b3e2097fd7fba928cab37c5e1cfab70ea69c13a4"),
             "689e9fe": ("TP_ADMIN_FIFTH", "71e2a1916b5e4579112a0f9d9d341f42cb50110e606680b91bb9743eb095cffc")}


def first_version(folder, repository, commit="c5b95ab"):
    """The first version of the tool, commit c5b95ab, as it was released: unpacked there. From the repository, or the file in TP_ADMIN_FIRST.
    Those that came after it, bdc59db, 39385ba, 10a6a9e and 689e9fe, likewise."""
    given, digest = WITHDRAWN[commit]
    blob = (Path(os.environ[given]).read_bytes() if os.environ.get(given) else sp.run(
        ["git", "-C", str(repository), "show", f"{commit}:releases/tp-gpu-r2.4.0-mac.zip"], capture_output=True, check=True).stdout)
    assert hashlib.sha256(blob).hexdigest() == digest
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        z.extractall(folder)
    return next(folder.glob("*/tp-admin.py")).parent


def put(question):
    """A question of a script that is put to the administrator, up to the line of the tool that waits for the answer."""
    return question + r"[\s\S]*?\n    你的回答，送到.*?："


class Terminal:
    """One run of the tool. The text it showed is in text, its exit code in code.

    answers    [(what to wait for (regex), what to type or do)], in this order, all of them
    always     the same, whenever it comes up
    passwords  typed when the tool asks for the sudo password of a machine; a function is called first and returns it
    others     {file object: function to call when it can be read}
    silence    seconds without any output after which the run has failed"""

    def __init__(self, tool, args, home, config, passwords, answers=(), always=(), others=None, env=None, timeout=600, silence=60, started=None):
        out, seen, asks, told = b"", 0, 0, [0] * len(always)
        self.left, end, quiet, others = list(answers), time.time() + timeout, time.time(), others or {}
        base = {k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK"}
        base.update({"HOME": str(home), "LANG": "C.UTF-8", "TERM": "dumb", "COLUMNS": "500", **(env or {})})      # wide: no line is folded
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execvpe(PYTHON, [PYTHON, "-B", str(tool), args[0], "-F", str(config), *args[1:]], base)
        if started:
            started(self)
        try:
            while True:
                if time.time() > end or time.time() - quiet > silence:
                    raise AssertionError(f"stuck, waiting for {self.left[:1]}")
                ready = select.select([self.fd, *others], [], [], .2)[0]
                quiet = time.time() if ready else quiet
                for f in ready:
                    if f in others:
                        others[f]()
                if self.fd in ready:
                    try:
                        data = os.read(self.fd, 65536)
                    except OSError:
                        data = b""
                    if not data:
                        break
                    out += data
                text = out.decode("utf-8", "replace").replace("\r\n", "\n")
                for m in list(ASKED.finditer(text))[asks:]:
                    asks += 1
                    word = passwords[WHO[m[1]]]
                    self.type(word() if callable(word) else word)
                for i, (what, reply) in enumerate(always):
                    for m in list(re.finditer(what, text))[told[i]:]:
                        told[i] += 1
                        self.type(reply)
                while self.left and (m := re.search(self.left[0][0], text[seen:])):
                    seen += m.end()
                    act = self.left.pop(0)[1]
                    act = act() if callable(act) else act
                    if act is not None:
                        self.type(act)
        except BaseException:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
            raise
        finally:
            os.close(self.fd)
            self.text = out.decode("utf-8", "replace").replace("\r\n", "\n")
        self.code = os.waitstatus_to_exitcode(os.waitpid(self.pid, 0)[1])

    def type(self, text):
        os.write(self.fd, (text if text in ("\x03", "\x04") else text + "\n").encode())
