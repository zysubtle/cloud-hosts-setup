#!/usr/bin/env python3
"""tp env end to end: the real tp, tp-env.py, rsync, the container-side scripts and activate.sh.

The "container" is this server. A fake ssh runs tp's remote commands here; TP_BASE is a temporary
directory, TP_ENV_PYTHON a venv standing in for the image's /opt/venv (pip from the system through
--system-site-packages, a tp-extra.pth like /opt/tp-extra) and TP_ENV_DPKG a dpkg status file made
for the test. The directories the container's Python reads are read-only, as in the container.

Offline (always): a hand-made wheel and hand-made .deb files (setuid bit, hard link, merged /bin,
absolute and relative links, an ld script, a .pc file, update-alternatives in postinst, a font, a
Python module, unsafe paths and a link out of root/) with a hand-made tp-env.lock that matches the
container, so nothing is downloaded. Covers the checks of the spec files, the lock states before
tp run, tp bg and tp sh, --check and the 500 MB guard, the build and its fix-ups, the environment
in tp run, tp bg, tp sh and the interactive tp sh, the wrappers for the container's Python commands, a
changed container, a missing environment, a concurrent build, damaged files here and in the container,
and the clean-up of old environments and cached files. The checks of a new environment: each way it
can fail (a library ldd cannot find, an import that fails, pip check, a gcc without the C library
headers, a package shadowed by PYTHONPATH, a wheel pip cannot install, the project's tp-env-check.sh,
SIGTERM in the middle) removes the new environment and keeps the one in use, which tp run still uses
once the spec files are back; a library in a directory of its own is found. tp env stopped here
(tp-env.py killed, the container side only loses its output, as over ssh): the container side stops
too, also while the project's check prints nothing, on a new environment and on one already built;
stopped just after a new environment passed, nothing is deleted and the next tp env uses it. The
CUDA check against the GPU driver (from TP_ENV_DRIVER_CUDA, and from a fake libcuda.so.1 through
ctypes). Three tests resolve requirements.txt with the real pip (already met by the container): one
of them runs the project's tp-env-check.sh when it changes, also on an environment that is already
built. They need the pip tp env resolves with (RESOLVER): TP_ENV_RESOLVER_WHEEL, this account's tp
env cache, or else one download from PyPI per run (1.7 MB, SHA-256 checked); without it they are
skipped. Its download, check and replacement are tested from a file: URL. Another test runs the
real pip check on stubs of the container's packages: the conflicts a new package would bring are
found, the container's own are not counted.

Network (TP_ENV_NETWORK=1): a real project's packages (numpy, matplotlib, gcc, a CJK font,
the ARM cross compiler with newlib, qemu) resolved against this server's dpkg status without them
(--check downloads the pip that resolves and no package file, and leaves nothing in pip's cache),
downloaded from PyPI and the Ubuntu mirror, built and used: C compiled, linked and run with the
toolchain from root/, ARM code compiled and linked against newlib, a semihosting program run in
qemu, the font found by matplotlib. And numpy 2.3.5 asked for while a package of the container's
wants numpy<2: tp env stops after resolving, before anything is downloaded.

TP_ENV_TEST_DIR: where the temporary directories go (the network test needs about 4 GB).
"""
import base64
import contextlib
import fcntl
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess as sp
import sys
import sysconfig
import tarfile
import tempfile
import time
import unittest
from unittest import mock
import urllib.request
import zipfile

KIT = Path(__file__).resolve().parents[1]
TP = KIT / "claude-side/tp"
HELPER = KIT / "claude-side/tp-env.py"
WORK = os.environ.get("TP_ENV_TEST_DIR") or None
NETWORK = os.environ.get("TP_ENV_NETWORK") == "1"
SHOW = os.environ.get("TP_ENV_SHOW") == "1"            # print what tp env says when a check fails
T = sysconfig.get_config_var("MULTIARCH") or "x86_64-linux-gnu"
PYVER = "python%d.%d" % sys.version_info[:2]

_spec = importlib.util.spec_from_file_location("tp_env", HELPER)
te = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(te)

# Runs whatever tp sends, here, as the container's shell would.
SSH = r'''#!/usr/bin/python3 -I
import json, os, subprocess, sys
args = sys.argv[1:]
while args and args[0].startswith("-"):
    args.pop(0)
assert args and args[0] == "tp-gpu", sys.argv
cmd = " ".join(args[1:])
with open(os.environ["SSH_TRACE"], "a") as log:
    print(json.dumps(cmd), file=log)
sys.exit(subprocess.call(["/bin/sh", "-c", cmd]))
'''

STATUS = """Package: base-files
Status: install ok installed
Priority: required
Architecture: amd64
Version: 13ubuntu10

"""

CHECK_ENV = """import importlib.metadata as m, os, sys
import tpaptmod, tpbase, tpdemo, tpextra
print("PYOK", tpdemo.VALUE, m.version("tpdemo"), tpbase.NAME, tpextra.NAME, tpaptmod.X)
print("PREFIX=" + sys.prefix)
for k in ("TP_ENV", "VIRTUAL_ENV", "XDG_DATA_HOME", "MPLCONFIGDIR", "LD_LIBRARY_PATH", "PKG_CONFIG_PATH"):
    print(k + "=" + os.environ.get(k, ""))
"""

PC = f"""prefix=/usr
exec_prefix=${{prefix}}
libdir=/usr/lib/{T}
includedir=/usr/include/tpdemo
missing=/opt/nowhere

Name: tpdemo
Description: tp env test
Version: 1.0
Libs: -L${{libdir}} -ltpdemo
Cflags: -I${{includedir}}
"""

POSTINST = """#!/bin/sh
set -e
if [ "$1" = configure ]; then
    update-alternatives --install /usr/bin/tpdemo-alt tpdemo-alt /usr/bin/tpdemo-real 50 \\
        --slave /usr/share/man/man1/tpdemo-alt.1.gz tpdemo-alt.1.gz /usr/share/man/man1/tpdemo-real.1.gz
    update-alternatives --install /usr/bin/tpdemo-alt tpdemo-alt /bin/tpdemo-legacy 10
    update-alternatives --install /usr/bin/tpdemo-var tpdemo-var "$DIR/x" 50
fi
"""


def d(name):
    return (name, "d", None, 0o755)


def f(name, body, mode=0o644):
    return (name, "f", body, mode)


def link(name, target):
    return (name, "l", target, 0o777)


def tool_entries(outside):
    return [
        d("./"), d("./bin/"), f("./bin/tpdemo-legacy", "#!/bin/sh\necho legacy\n", 0o755),
        d("./usr/"), d("./usr/bin/"),
        f("./usr/bin/tpdemo-real", '#!/bin/sh\necho "real $*"\n', 0o755),
        ("./usr/bin/tpdemo-hard", "h", "./usr/bin/tpdemo-real", 0o755),
        f("./usr/bin/tpdemo-suid", "#!/bin/sh\necho suid\n", 0o4755),
        link("./usr/bin/tpdemo-abs", "/usr/bin/tpdemo-real"),
        d("./lib/"), d("./lib/tpdemo/"), link("./lib/tpdemo/rel", "../../usr/share/tpdemo/data.txt"),
        d("./usr/share/"), d("./usr/share/tpdemo/"), f("./usr/share/tpdemo/data.txt", "data v1\n"),
        ("./usr/share/tpdemo/fifo", "p", None, 0o644),
        link("./usr/share/tpdemo-link", "tpdemo"),
        link("./usr/share/tpdemo-out", str(outside)),
        f("./usr/share/tpdemo-out/pwned.txt", "x\n"),
        f("../escape.txt", "x\n"), f("./usr/../../escape2.txt", "x\n"), f("/abs-file.txt", "abs\n"),
        d("./usr/lib/"), d(f"./usr/lib/{T}/"),
        f(f"./usr/lib/{T}/libtpdemo.so.1", "not really a library\n"),
        link(f"./usr/lib/{T}/libtpdemo.so", "libtpdemo.so.1"),
        link(f"./usr/lib/{T}/libz.so", "libz.so.1"),        # like zlib1g-dev, when the container has zlib1g
        f(f"./usr/lib/{T}/libtpld.so", f"/* GNU ld script */\nGROUP ( /usr/lib/{T}/libtpdemo.so.1 "
                                       f"/lib/{T}/libtpdemo.so.1 AS_NEEDED ( /lib/{T}/libz.so.1 ) )\n"),
        d(f"./usr/lib/{T}/pkgconfig/"), f(f"./usr/lib/{T}/pkgconfig/tpdemo.pc", PC),
        d("./usr/include/"), d("./usr/include/tpdemo/"), f("./usr/include/tpdemo/tpdemo.h", "#define TPDEMO 1\n"),
        d("./usr/lib/python3/"), d("./usr/lib/python3/dist-packages/"),
        f("./usr/lib/python3/dist-packages/tpaptmod.py", "X = 7\n"),
        d("./usr/share/fonts/"), d("./usr/share/fonts/truetype/"), d("./usr/share/fonts/truetype/tpdemo/"),
        f("./usr/share/fonts/truetype/tpdemo/TpDemo.ttf", "not a font\n"),
        d("./usr/share/man/"), d("./usr/share/man/man1/"),
        f("./usr/share/man/man1/tpdemo-real.1.gz", gzip.compress(b".TH TPDEMO 1\n", mtime=0)),
    ]


def data_entries():
    return [d("./"), d("./usr/"), d("./usr/share/"),
            f("./usr/share/tpdemo/data.txt", "data v2\n"),                # replaces the first package's file
            f("./usr/share/tpdemo-link/viaslink.txt", "via link\n"),     # through a link inside root/
            f("./usr/share/tpdemo-out/pwned2.txt", "x\n")]               # through a link out of root/


def targz(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        for name, kind, payload, mode in entries:
            ti = tarfile.TarInfo(name)
            ti.mode, ti.mtime, ti.uname, ti.gname = mode, 1700000000, "root", "root"
            if kind == "f":
                data = payload.encode() if isinstance(payload, str) else payload
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
                continue
            ti.type = {"d": tarfile.DIRTYPE, "l": tarfile.SYMTYPE, "h": tarfile.LNKTYPE, "p": tarfile.FIFOTYPE}[kind]
            if kind in "lh":
                ti.linkname = payload
            tf.addfile(ti)
    return buf.getvalue()


def ar_member(name, data):
    head = f"{name:<16}{0:<12}{0:<6}{0:<6}{0o100644:<8o}{len(data):<10}`\n".encode()
    return head + data + (b"\n" if len(data) % 2 else b"")


def make_deb(path, name, version, entries, postinst=None):
    control = (f"Package: {name}\nVersion: {version}\nArchitecture: amd64\n"
               "Maintainer: tp env test <test@example.invalid>\nDescription: tp env test package\n")
    ctl = [d("./"), f("./control", control)] + ([f("./postinst", postinst, 0o755)] if postinst else [])
    path.write_bytes(b"!<arch>\n" + ar_member("debian-binary", b"2.0\n") + ar_member("control.tar.gz", targz(ctl))
                     + ar_member("data.tar.gz", targz(entries)))


def make_wheel(path, name, version, files, requires=(), scripts=None):
    dist = f"{name}-{version}.dist-info"
    members = dict(files)
    for n, body in (scripts or {}).items():
        members[f"{name}-{version}.data/scripts/{n}"] = body
    members[f"{dist}/METADATA"] = (f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                                   + "".join(f"Requires-Dist: {r}\n" for r in requires))
    members[f"{dist}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: tp-env-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = []
    for n, body in members.items():
        data = body.encode()
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{n},sha256={digest},{len(data)}")
    members[f"{dist}/RECORD"] = "\n".join(record + [f"{dist}/RECORD,,"]) + "\n"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, body in members.items():
            zi = zipfile.ZipInfo(n, date_time=(2024, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (0o100755 if ".data/scripts/" in n else 0o100644) << 16    # pip keeps the x bit
            z.writestr(zi, body)


def sha256(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def damage(p):
    """Same size, different content: only the checksum can tell."""
    data = bytearray(p.read_bytes())
    data[-1] ^= 0xFF
    p.write_bytes(bytes(data))


def freeze(top):
    for dirpath, _, files in os.walk(top):
        for n in files:
            p = os.path.join(dirpath, n)
            if not os.path.islink(p):
                os.chmod(p, os.stat(p).st_mode & 0o555)
        os.chmod(dirpath, 0o555)


def thaw(top):
    for dirpath, _, _ in os.walk(top):
        os.chmod(dirpath, 0o755)


def wait_for(path, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if path.exists() and path.read_text().strip():
            return path.read_text()
        time.sleep(0.1)
    raise AssertionError(f"{path} did not appear")


def parent(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])


def running(pid):
    """Still running: neither gone nor a zombie waiting for its parent."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def ended(pid, seconds=10):
    end = time.monotonic() + seconds
    while running(pid) and time.monotonic() < end:
        time.sleep(0.1)
    return not running(pid)


def resolver_wheel(tmp):
    """The pip that tp env resolves requirements.txt with (tp-env.py's RESOLVER), for the offline tests that resolve:
    TP_ENV_RESOLVER_WHEEL, this account's tp env cache, or one download from PyPI per run. Checked against RESOLVER's
    SHA-256; None when there is none to use."""
    want = te.RESOLVER
    for p in (os.environ.get("TP_ENV_RESOLVER_WHEEL"), te.CACHE / "tools" / want["file"]):
        if p and Path(p).is_file() and sha256(p) == want["sha256"]:
            return Path(p)
    p = Path(tmp) / want["file"]
    try:
        with urllib.request.urlopen(want["url"], timeout=60) as r, open(p, "wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as e:
        print(f"\ntp env tests: pip {want['version']} not downloaded ({e})", file=sys.stderr)
        return None
    return p if sha256(p) == want["sha256"] else None


def under(path, top):
    p = os.path.normpath(path)
    return p == str(top) or p.startswith(str(top) + "/")


def simulated_status(words, source="/var/lib/dpkg/status", seeds=("python3",)):
    """This server's dpkg status without the packages in words, the packages they need that a minimal
    system (Essential, Priority required, python3) does not, and whatever depends on those: a container
    that does not have them. Versions are ignored: everything left comes from one consistent system."""
    text = Path(source).read_text(encoding="utf-8", errors="surrogateescape")
    paras = [p for p in text.split("\n\n") if p.strip()]
    fields = []
    for p in paras:
        fl = {}
        for line in p.splitlines():
            if line[:1] not in (" ", "\t"):
                k, _, v = line.partition(":")
                fl[k] = v.strip()
        fields.append(fl)
    installed = {}
    for i, fl in enumerate(fields):
        if fl.get("Status", "").split()[-1:] == ["installed"]:
            installed.setdefault(fl["Package"], []).append(i)

    def bare(a):
        return re.sub(r"\(.*?\)|\[.*?\]|<.*?>", "", a).strip().split(":")[0]

    def deps(n):
        out = []
        for i in installed.get(n, []):
            for key in ("Pre-Depends", "Depends"):
                for group in filter(None, (g.strip() for g in fields[i].get(key, "").split(","))):
                    out.append([bare(a) for a in group.split("|")])
        return out

    def closure(start):
        seen, stack = set(), list(start)
        while stack:
            n = stack.pop()
            if n in seen or n not in installed:
                continue
            seen.add(n)
            for group in deps(n):
                stack.extend(group)
        return seen

    minimal = [n for n, ix in installed.items()
               if any(fields[i].get("Essential") == "yes" or fields[i].get("Priority") == "required" for i in ix)]
    remove = closure(w.split("=")[0] for w in words) - closure(minimal + list(seeds))
    while True:
        kept = set(installed) - remove
        provided = {bare(p) for n in kept for i in installed[n] for p in fields[i].get("Provides", "").split(",")
                    if p.strip()}
        gone = {n for n in kept if any(not any(a in kept or a in provided for a in g) for g in deps(n))}
        if not gone:
            break
        remove |= gone
    keep = [p for p, fl in zip(paras, fields)
            if not (fl.get("Package") in remove and fl.get("Status", "").split()[-1:] == ["installed"])]
    return "\n\n".join(keep) + "\n\n"


class Env(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=WORK, prefix="tp-env-test.")
        cls.addClassCleanup(tmp.cleanup)
        shared = Path(tmp.name).resolve()
        # The container's Python: a venv like the image's /opt/venv, with one package of its own that the
        # project replaces (tpdemo 0.9), one it keeps (tpbase) and a directory added like /opt/tp-extra.
        opt = shared / "opt"
        venv = opt / "venv"
        sp.run(["/usr/bin/python3", "-I", "-m", "venv", "--without-pip", "--system-site-packages", str(venv)], check=True)
        site = venv / "lib" / PYVER / "site-packages"
        (site / "tpbase.py").write_text('NAME = "base"\n')
        (site / "tpdemo").mkdir()
        (site / "tpdemo" / "__init__.py").write_text("VALUE = 9\n")
        dist = site / "tpdemo-0.9.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: tpdemo\nVersion: 0.9\n")
        (dist / "RECORD").write_text("")
        extra = opt / "tp-extra" / "site"
        extra.mkdir(parents=True)
        (extra / "tpextra.py").write_text('NAME = "extra"\n')
        (site / "tp-extra.pth").write_text(f"{extra}\n")
        # Commands of the container's Python: pip's launchers name it on their first line.
        (extra / "bin").mkdir()
        for path, line, label in ((venv / "bin/tpbase-show", f"#!{venv}/bin/python3", "BASE-SHOW"),
                                  (venv / "bin/tpdemo-show", f"#!{venv}/bin/python3", "CONTAINER-SHOW"),
                                  (venv / "bin/tpenv-show", "#!/usr/bin/env python3", "ENV-SHOW"),
                                  (extra / "bin/tpextra-show", f"#!{venv}/bin/python3", "EXTRA-SHOW")):
            path.write_text(f"{line}\nimport tpdemo\nprint({label!r}, tpdemo.VALUE)\n")
            path.chmod(0o755)
        cls.addClassCleanup(thaw, opt)
        freeze(opt)
        cls.base_py = str(venv / "bin" / "python3")
        cls.outside = shared / "outside"
        cls.outside.mkdir()
        pk = shared / "packages"
        pk.mkdir()
        cls.resolver = resolver_wheel(pk)
        cls.wheel = pk / "tpdemo-1.0-py3-none-any.whl"
        make_wheel(cls.wheel, "tpdemo", "1.0", {"tpdemo/__init__.py": "VALUE = 42\n"},
                   scripts={"tpdemo-show": "#!python\nimport tpdemo\nprint('OWN-SHOW', tpdemo.VALUE)\n"})
        cls.debs = [pk / "tp-demo-tool_1.0-1_amd64.deb", pk / "tp-demo-data_1.0-1_amd64.deb"]
        make_deb(cls.debs[0], "tp-demo-tool", "1.0-1", tool_entries(cls.outside), POSTINST)
        make_deb(cls.debs[1], "tp-demo-data", "1.0-1", data_entries())
        # Packages that do not pass the checks of a new environment
        cls.broken = pk / "tpbroken-1.0-py3-none-any.whl"      # its import needs a library that is not there
        make_wheel(cls.broken, "tpbroken", "1.0", {"tpbroken/__init__.py": "import ctypes\nctypes.CDLL('libtpgone.so.3')\n"})
        cls.needy = pk / "tpneedy-1.0-py3-none-any.whl"        # pip check: needs a package nobody installs
        make_wheel(cls.needy, "tpneedy", "1.0", {"tpneedy.py": "X = 1\n"}, requires=["tpmissing>=1"])
        cls.bad = pk / "tpbad-1.0-py3-none-any.whl"            # not a zip file: pip cannot install it
        cls.bad.write_bytes(b"not a wheel\n" * 10)
        cls.fakegcc = pk / "tp-fake-gcc_1.0-1_amd64.deb"       # like gcc without libc6-dev
        make_deb(cls.fakegcc, "tp-fake-gcc", "1.0-1", [
            d("./"), d("./usr/"), d("./usr/bin/"),
            f("./usr/bin/gcc", "#!/bin/sh\necho 'tp_env_check.c:1:10: fatal error: stdio.h: No such file or directory' >&2\n"
                               "echo 'compilation terminated.' >&2\nexit 1\n", 0o755)])
        # Programs made with this server's gcc for the library checks: one needs libraries that are not there,
        # one finds its library through an absolute RUNPATH that points into the container instead of root/.
        cls.needs = cls.private = None
        if shutil.which("gcc"):
            src = shared / "src"
            src.mkdir()
            (src / "a.c").write_text("int tp_a(void) { return 1; }\n")
            (src / "needs.c").write_text("#include <stdio.h>\nint tp_a(void);\n"
                                         "int main(void) { printf(\"%d\\n\", tp_a()); return 0; }\n")
            (src / "private.c").write_text("#include <stdio.h>\nint tp_a(void);\n"
                                           "int main(void) { printf(\"PRIVATE %d\\n\", tp_a() + 41); return 0; }\n")
            def cc(*args):
                sp.run(["gcc", *args], cwd=src, check=True)
            for so in ("libtpnosuch.so.1", "libportaudio.so.2", "libtpprivate.so.1"):
                cc("-shared", "-fPIC", f"-Wl,-soname,{so}", "a.c", "-o", so)
            cc("needs.c", "-o", "tpneeds", "-L.", "-Wl,--no-as-needed", "-l:libtpnosuch.so.1", "-l:libportaudio.so.2")
            cc("private.c", "-o", "tpuseprivate", "-L.", "-l:libtpprivate.so.1",
               f"-Wl,-rpath,/usr/lib/{T}/tpprivate", "-Wl,--enable-new-dtags")
            cls.needs = pk / "tp-needs-lib_1.0-1_amd64.deb"
            make_deb(cls.needs, "tp-needs-lib", "1.0-1", [
                d("./"), d("./usr/"), d("./usr/bin/"), f("./usr/bin/tpneeds", (src / "tpneeds").read_bytes(), 0o755)])
            cls.private = pk / "tp-private_1.0-1_amd64.deb"
            make_deb(cls.private, "tp-private", "1.0-1", [
                d("./"), d("./usr/"), d("./usr/bin/"), f("./usr/bin/tpuseprivate", (src / "tpuseprivate").read_bytes(), 0o755),
                d("./usr/lib/"), d(f"./usr/lib/{T}/"), d(f"./usr/lib/{T}/tpprivate/"),
                f(f"./usr/lib/{T}/tpprivate/libtpprivate.so.1", (src / "libtpprivate.so.1").read_bytes())])
            # A GPU driver library that says it supports CUDA 12.6
            cls.cudadir = shared / "fake-driver"
            cls.cudadir.mkdir()
            (src / "cuda.c").write_text("int cuDriverGetVersion(int *v) { *v = 12060; return 0; }\n")
            cc("-shared", "-fPIC", "-Wl,-soname,libcuda.so.1", "cuda.c", "-o", str(cls.cudadir / "libcuda.so.1"))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=WORK, prefix="tp-env-case.")
        self.addCleanup(tmp.cleanup)
        w = Path(tmp.name).resolve()
        self.home = w / "home"
        self.project = self.home / "proj"
        self.project.mkdir(parents=True)
        self.base = w / "workspace"
        self.dest = self.base / "proj"
        (self.dest / ".tp").mkdir(parents=True)
        (self.dest / ".tp/origin").write_text(f"{self.project}\n")
        self.envs = self.dest / ".tp/env"
        self.ccache = self.base / ".tp-cache/env"       # the files in the container
        self.lcache = self.home / ".cache/tp/env"       # the files here
        self.status = w / "dpkg-status"
        self.status.write_text(STATUS)
        self.trace = w / "ssh-trace"
        ssh = w / "fake-ssh"
        ssh.write_text(SSH)
        ssh.chmod(0o700)
        drop = ("CLAUDECODE", "XDG_CACHE_HOME", "XDG_DATA_HOME", "MPLCONFIGDIR", "TP_ENV", "VIRTUAL_ENV",
                "LD_LIBRARY_PATH", "PKG_CONFIG_PATH", "PYTHONPATH", "PYTHONHOME", "TP_PROJECT")
        clean = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith(("PIP_", "TP_ENV_"))}
        self.env = dict(clean, HOME=str(self.home), TP_HOST="tp-gpu", TP_BASE=str(self.base), TP_SSH=str(ssh),
                        TP_PROJECT="proj", SSH_TRACE=str(self.trace), TP_ENV_PYTHON=self.base_py,
                        TP_ENV_DPKG=str(self.status))

    def tp(self, *args, code=0, stdin="", timeout=120, tp=TP):
        self.trace.unlink(missing_ok=True)
        r = sp.run(["/bin/sh", str(tp), *args], cwd=self.project, env=self.env, input=stdin, capture_output=True,
                   encoding="utf-8", errors="replace", timeout=timeout)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, code, f"tp {' '.join(args)}:\n{out}")
        return out

    def tp_started(self, *args, tp=TP):
        self.trace.unlink(missing_ok=True)
        return sp.Popen(["/bin/sh", str(tp), *args], cwd=self.project, env=self.env, stdin=sp.DEVNULL,
                        stdout=sp.PIPE, stderr=sp.STDOUT, encoding="utf-8", errors="replace")

    def stop_here(self, p, build):
        """Kill tp-env.py here while the container side (build: its pid) runs, as a stopped task or a dropped
        connection ends it. Only tp-env.py: the container side gets no signal from here, as over a real ssh, where
        sshd closes its output (here: the pipe tp-env.py reads). Returns what tp printed, the container side too."""
        local = parent(parent(build))                   # build <- the fake ssh <- tp-env.py
        self.assertIn(b"tp-env.py", Path(f"/proc/{local}/cmdline").read_bytes())
        os.kill(local, signal.SIGKILL)
        try:
            out = p.communicate(timeout=120)[0]
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        self.assertNotEqual(p.returncode, 0, out)
        if SHOW:
            print(f"\n--- stopped here\n{out}", file=sys.stderr)
        return out

    def with_resolver(self):
        """For tests where tp env resolves requirements.txt: the pip it resolves with, where tp env keeps it."""
        if not self.resolver:
            self.skipTest(f"no pip {te.RESOLVER['version']} to resolve with (TP_ENV_RESOLVER_WHEEL, or PyPI)")
        d = self.lcache / "tools"
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.resolver, d / te.RESOLVER["file"])

    def remote(self):
        """The commands the last tp sent through ssh."""
        if not self.trace.exists():
            return []
        return [json.loads(line) for line in self.trace.read_text().splitlines()]

    def count(self, text):
        return sum(text in c for c in self.remote())

    def python_runs(self):
        """tp-env.py's runs in the container: the probe, then the build when there is one."""
        return self.remote().count(f"exec {shlex.quote(self.base_py)} -I -")

    def specs(self, req="tpdemo==1.0\n", apt="tp-demo-tool\ntp-demo-data\n"):
        for name, text in (("requirements.txt", req), ("apt.txt", apt)):
            if text is not None:
                (self.project / name).write_text(text)

    def probe(self):
        args = {"dpkg": str(self.status), "rdir": str(self.dest), "base": str(self.base), "cache": str(self.ccache),
                "want_status": False}
        payload = "ARGS = %r\n" % json.dumps(args) + te.COMMON + te.PROBE
        r = sp.run([self.base_py, "-I", "-"], input=payload, capture_output=True, encoding="utf-8", check=True)
        line = [x for x in r.stdout.splitlines() if x.startswith("TP-ENV-JSON:")][-1]
        return json.loads(line.split(":", 1)[1])

    def lock(self, wheel_size=None, wheels=None, debs=None, pip=None):
        """The tp-env.lock that tp env would write for the hand-made packages, for this container."""
        info = self.probe()
        wheels = [self.wheel] if wheels is None else wheels
        debs = self.debs if debs is None else debs
        if pip is None:
            pip = [{"name": w.name.split("-")[0], "version": w.name.split("-")[1], "file": w.name, "sha256": sha256(w),
                    "size": (wheel_size if w == self.wheel and wheel_size else w.stat().st_size),
                    "url": f"https://files.example.invalid/{w.name}"} for w in wheels]
        apt = [{"name": p.name.split("_")[0], "version": "1.0-1", "arch": "amd64", "file": p.name, "sha256": sha256(p),
                "size": p.stat().st_size, "installed": 65536, "url": f"http://archive.example.invalid/pool/{p.name}"}
               for p in debs]
        lock = {"format": te.FORMAT, "id": "", "spec": te.spec_hash(self.project),
                "base": {"python": info["python"],
                         "os": " ".join(info["os"][k] for k in ("ID", "VERSION_ID", "VERSION_CODENAME")),
                         "arch": info["machine"], "fingerprint": info["fingerprint"]},
                "pip": pip, "apt": apt, "skipped": []}
        lock["id"] = te.lock_id(lock)
        (self.project / "tp-env.lock").write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return lock

    def expect_env(self, out, env):
        lines = out.splitlines()
        root = env / "root"
        self.assertIn("PYOK 42 1.0 base extra 7", lines, out)    # the project's tpdemo, the container's others
        for line in (f"PREFIX={env}/venv", f"TP_ENV={env}", f"VIRTUAL_ENV={env}/venv", f"XDG_DATA_HOME={env}/xdg",
                     f"MPLCONFIGDIR={env}/mpl"):
            self.assertIn(line, lines, out)
        self.assertIn(f"LD_LIBRARY_PATH={root}/usr/lib/{T}:{root}/usr/lib", out)
        self.assertIn(f"PKG_CONFIG_PATH={root}/usr/lib/{T}/pkgconfig", out)

    def seed(self, wheels=None, debs=None):
        """The files as tp env would have downloaded them here."""
        for kind, files in (("pip", [self.wheel] if wheels is None else wheels), ("apt", self.debs if debs is None else debs)):
            (self.lcache / kind).mkdir(parents=True, exist_ok=True)
            for p in files:
                shutil.copy2(p, self.lcache / kind / p.name)


class Offline(Env):
    def test_spec_files_and_lock_are_checked_first(self):
        out = self.tp("run", "echo plain")              # no spec files, no lock: as before
        self.assertIn("plain", out)
        self.assertFalse(any(".tp/env" in c for c in self.remote()))
        out = self.tp("env", "--force", code=2)
        self.assertIn("用法：tp env [--check] [--yes]", out)
        self.assertEqual(self.remote(), [])
        self.env["TP_PROJECT"] = ".tp-cache"           # the container's download directory
        self.assertIn("不能用", self.tp("run", "true", code=2))
        self.assertEqual(self.remote(), [])
        self.env["TP_PROJECT"] = "proj"

        # Mistakes in the spec files: nothing is resolved, downloaded or sent.
        self.specs(req="numpy==2.3.5\n-e git+https://example.invalid/x.git\nhttp://example.invalid/x.whl\n"
                       "--index-url http://example.invalid/simple\n--index-url https://user:pw@example.invalid/\n"
                       "--extra-index-url https://download.pytorch.org/whl/cu126\n"
                       "--index-url https://download.pytorch.org/whl/cu126\n-i https://pypi.org/simple\n",
                   apt="gcc Bad_Name\n")
        out = self.tp("env", code=2)
        for text in ("請先修正", "requirements.txt 第 2 行", "requirements.txt 第 3 行", "requirements.txt 第 4 行",
                     "requirements.txt 第 5 行", "requirements.txt 第 6 行：不接受 --extra-index-url",
                     "requirements.txt 第 8 行：只能有一個 --index-url",
                     "apt.txt 第 1 行：「Bad_Name」不是 Ubuntu 套件名稱", "未下載、未傳送、未安裝"):
            self.assertIn(text, out)
        self.assertNotIn("第 1 行：只接受", out)
        self.assertNotIn("第 7 行", out)
        self.assertEqual([c[:3] for c in self.remote()], ["o=$"])     # only the check of the folder

        # Spec files without a lock: tp run and tp bg stop before connecting, tp sh goes on without it.
        self.specs()
        for args in (("run", "true"), ("bg", "job", "true")):
            out = self.tp(*args, code=3)
            self.assertIn("requirements.txt、apt.txt 還沒用 tp env 裝進容器", out)
            self.assertIn("先執行 tp env，未執行", out)
            self.assertEqual(self.remote(), [])
        out = self.tp("sh", "echo hi")
        self.assertIn("這次不使用套件環境", out)
        self.assertIn("hi", out)

        # The spec files changed after tp env: tp sh keeps using the environment it had.
        self.lock()
        with open(self.project / "requirements.txt", "a") as fh:
            fh.write("# note\n")
        out = self.tp("run", "true", code=3)
        self.assertIn("在上次 tp env 之後改過", out)
        self.assertEqual(self.remote(), [])
        out = self.tp("sh", "echo hi")
        self.assertIn("這次先用上次 tp env 裝好的環境", out)
        self.assertIn("還沒裝進容器，這次不使用", out)          # it was never built
        self.assertIn("hi", out)

        # A lock edited by hand, a lock with a damaged list of skipped packages
        lock = self.lock()
        lock["pip"][0]["version"] = "1.1"
        (self.project / "tp-env.lock").write_text(json.dumps(lock))
        self.assertIn("格式不對或被手動改過", self.tp("bg", "job", "true", code=3))
        self.assertEqual(self.remote(), [])
        lock = self.lock()
        lock["skipped"] = [{"name": "libc6"}]
        (self.project / "tp-env.lock").write_text(json.dumps(lock))
        self.assertIn("格式不對或被手動改過", self.tp("run", "true", code=3))

        # A lock without spec files: tp run stops, tp env --check keeps it, tp env deletes it.
        self.lock()
        (self.project / "requirements.txt").unlink()
        (self.project / "apt.txt").unlink()
        self.assertIn("卻有 tp-env.lock", self.tp("run", "true", code=3))
        self.assertIn("沒有要裝的套件", self.tp("env", "--check"))
        self.assertTrue((self.project / "tp-env.lock").exists())
        self.assertIn("已刪除 tp-env.lock", self.tp("env"))
        self.assertFalse((self.project / "tp-env.lock").exists())
        self.assertIn("ok", self.tp("run", "echo ok"))

    def test_check_and_the_500_mb_guard(self):
        self.specs()
        self.lock(wheel_size=te.GUARD + 100 * te.MB)
        self.seed()
        out = self.tp("env", "--check")
        for text in ("tpdemo 1.0（容器原有 0.9，這個專案改用這個版本）", "系統套件（apt.txt）：裝 2 個",
                     "tp-demo-tool 1.0-1", "tp-demo-data 1.0-1", "沿用 tp-env.lock 記下的版本",
                     "下載到這台：600.0 MB（1 個檔案", "傳到容器：600.0 MB（3 個檔案", "--check：只列出要裝什麼"):
            self.assertIn(text, out)
        self.assertEqual((self.count("rsync"), self.python_runs()), (0, 1))
        out = self.tp("env", code=3)
        self.assertIn("超過 500.0 MB，未下載、未傳送", out)
        self.assertIn("同意後執行：tp env --yes", out)
        self.assertEqual((self.count("rsync"), self.python_runs()), (0, 1))
        self.assertFalse(self.envs.exists())

    def test_requirements_the_container_already_meets(self):
        # The real pip resolves requirements.txt against the container's packages; nothing to download.
        self.with_resolver()
        self.specs(req="tpdemo==0.9\n", apt=None)
        out = self.tp("env")
        self.assertIn("Python 套件（requirements.txt）：容器原有的已經符合，不用另外裝", out)
        self.assertIn("已更新 tp-env.lock（記下確切版本和校驗值），請和 requirements.txt 一起提交到 Git", out)
        lock = json.loads((self.project / "tp-env.lock").read_text())
        self.assertEqual((lock["pip"], lock["apt"], lock["skipped"]), ([], [], []))
        self.assertIn("VALUE 9", self.tp("run", "python -c 'import tpdemo; print(\"VALUE\", tpdemo.VALUE)'"))
        out = self.tp("env")
        self.assertIn("沿用 tp-env.lock 記下的版本", out)
        self.assertIn("容器裡已經裝好這個環境", out)
        self.assertNotIn("已更新", out)
        self.assertEqual(self.python_runs(), 1)

    def test_build_and_use(self):
        self.specs()
        lock = self.lock()
        self.seed()
        (self.project / "check_env.py").write_text(CHECK_ENV)
        # Left over from earlier: an environment no longer used, one a running program still uses, old files.
        old_env = self.envs / "aaaaaaaaaaaaaaaa"
        old_env.mkdir(parents=True)
        (old_env / "ready").write_text("aaaaaaaaaaaaaaaa\n")
        used_env = self.envs / "bbbbbbbbbbbbbbbb"
        used_env.mkdir()
        user = sp.Popen(["sleep", "300"], env=dict(os.environ, TP_ENV=str(used_env)))
        self.addCleanup(user.wait)
        self.addCleanup(user.kill)
        past, stale = time.time() - 61 * 86400, []
        for p in (self.ccache / "pip/old-0.1-py3-none-any.whl", self.lcache / "apt/old_0.1_amd64.deb"):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("old")
            os.utime(p, (past, past))
            stale.append(p)
        part = self.lcache / f"pip/{self.wheel.name}.999.part"
        part.write_text("partial")
        os.utime(part, (time.time() - 2 * 86400,) * 2)
        stale.append(part)
        fresh = self.ccache / "pip/fresh-0.1-py3-none-any.whl"
        fresh.write_text("fresh")

        out = self.tp("env", "--check")
        self.assertIn("下載到這台：0 B（0 個檔案", out)
        self.assertEqual((self.count("rsync"), self.python_runs()), (0, 1))
        self.assertFalse((self.envs / te.env_id(lock)).exists())

        out = self.tp("env")
        self.assertIn(f"套件環境已就緒（容器的 .tp/env/{te.env_id(lock)}）", out)
        self.assertNotIn("已更新", out)                    # the lock was already right
        self.assertEqual((self.count("rsync --server"), self.python_runs()), (1, 2))
        skipped = [line for line in out.splitlines() if line.startswith("tp: 略過 ")]
        for deb, name, why in ((self.debs[0], "../escape.txt", "不安全的路徑"), (self.debs[0], "escape2.txt", "不安全的路徑"),
                               (self.debs[0], "pwned.txt", "指到 root/ 外面的路徑"),
                               (self.debs[1], "pwned2.txt", "指到 root/ 外面的路徑")):
            self.assertTrue(any(deb.name in s and name in s and why in s for s in skipped), (name, skipped))
        self.assertEqual(len(skipped), 4, skipped)

        env = self.envs / te.env_id(lock)
        root = env / "root"
        self.assertEqual((env / "ready").read_text().strip(), te.env_id(lock))
        self.assertEqual((os.readlink(root / "bin"), os.readlink(root / "lib")), ("usr/bin", "usr/lib"))
        self.assertEqual((root / "usr/bin/tpdemo-legacy").read_text(), "#!/bin/sh\necho legacy\n")   # /bin -> /usr/bin
        mode = (root / "usr/bin/tpdemo-suid").stat().st_mode
        self.assertEqual((mode & 0o7000, mode & 0o100), (0, 0o100))
        self.assertEqual((root / "usr/bin/tpdemo-hard").stat().st_ino, (root / "usr/bin/tpdemo-real").stat().st_ino)
        self.assertEqual(os.readlink(root / "usr/bin/tpdemo-abs"), str(root / "usr/bin/tpdemo-real"))
        self.assertEqual(os.readlink(root / "usr/lib/tpdemo/rel"), str(root / "usr/share/tpdemo/data.txt"))
        self.assertEqual((root / "usr/share/tpdemo/data.txt").read_text(), "data v2\n")
        self.assertEqual((root / "usr/share/tpdemo/viaslink.txt").read_text(), "via link\n")
        self.assertFalse(os.path.lexists(root / "usr/share/tpdemo/fifo"))
        self.assertEqual(os.readlink(root / f"usr/lib/{T}/libtpdemo.so"), "libtpdemo.so.1")
        self.assertTrue(Path(f"/usr/lib/{T}/libz.so.1").exists())
        self.assertEqual(os.readlink(root / f"usr/lib/{T}/libz.so"), f"/usr/lib/{T}/libz.so.1")
        script = (root / f"usr/lib/{T}/libtpld.so").read_text()
        self.assertEqual(script.count(f"{root}/usr/lib/{T}/libtpdemo.so.1"), 2, script)
        self.assertIn(f"AS_NEEDED ( /lib/{T}/libz.so.1 )", script)
        pc = (root / f"usr/lib/{T}/pkgconfig/tpdemo.pc").read_text().splitlines()
        for line in (f"prefix={root}/usr", f"libdir={root}/usr/lib/{T}", f"includedir={root}/usr/include/tpdemo",
                     "missing=/opt/nowhere", "exec_prefix=${prefix}"):
            self.assertIn(line, pc)
        self.assertEqual(os.readlink(root / "usr/bin/tpdemo-alt"), str(root / "usr/bin/tpdemo-real"))
        self.assertEqual(os.readlink(root / "usr/share/man/man1/tpdemo-alt.1.gz"),
                         str(root / "usr/share/man/man1/tpdemo-real.1.gz"))
        self.assertFalse(os.path.lexists(root / "usr/bin/tpdemo-var"))
        self.assertEqual((root / "abs-file.txt").read_text(), "abs\n")
        self.assertEqual(os.listdir(self.outside), [])
        self.assertFalse((env / "escape.txt").exists() or (env / "escape2.txt").exists())
        self.assertEqual(os.path.realpath(env / "xdg/fonts"), str(root / "usr/share/fonts"))
        self.assertTrue((env / "mpl").is_dir())
        self.assertFalse(old_env.exists())
        self.assertTrue(used_env.exists())
        for p in stale:
            self.assertFalse(p.exists(), p)
        self.assertTrue(fresh.exists())

        out = self.tp("run", "python check_env.py && command -v python && tpdemo-alt hi && tpdemo-legacy && "
                             "tpdemo-hard x && tpdemo-abs y && tpbase-show && tpextra-show && tpdemo-show")
        self.expect_env(out, env)
        for text in (f"{env}/venv/bin/python", "real hi", "legacy", "real x", "real y",
                     "BASE-SHOW 42", "EXTRA-SHOW 42", "OWN-SHOW 42"):     # the container's commands see the project's tpdemo
            self.assertIn(text, out.splitlines())
        vbin = env / "venv/bin"
        for n in ("tpbase-show", "tpextra-show"):
            self.assertTrue((vbin / n).read_text().startswith("#!/bin/sh\n"), n)
        self.assertIn("OWN-SHOW", (vbin / "tpdemo-show").read_text())      # the project's own command stays
        self.assertFalse((vbin / "tpenv-show").exists())                    # #!/usr/bin/env finds the venv anyway
        self.assertFalse((env / ".check").exists())
        self.assertIn("已在背景開始 job1", self.tp("bg", "job1", "python check_env.py"))
        self.assertEqual(wait_for(self.dest / ".tp/jobs/job1.exit").strip(), "0")
        self.expect_env((self.dest / ".tp/logs/job1.log").read_text(), env)
        out = self.tp("sh", "python check_env.py")
        self.expect_env(out, env)
        self.assertNotIn("不使用", out)
        out = self.tp("sh", stdin="python check_env.py\n")         # the interactive shell, without a terminal
        self.assertIn("已載入這個專案的套件環境（tp env）", out)
        self.expect_env(out, env)

        out = self.tp("env")
        self.assertIn("容器裡已經裝好這個環境", out)
        self.assertEqual((self.count("rsync"), self.python_runs()), (0, 1))
        (self.dest / "leftover.txt").write_text("x")            # tp prune deletes it, not the environment
        self.assertIn("已刪除容器裡多出來的檔案", self.tp("prune", "--yes"))
        self.assertFalse((self.dest / "leftover.txt").exists())
        self.assertTrue((env / "ready").exists())

    def test_changes_in_the_container(self):
        self.specs()
        lock = self.lock()
        self.seed()
        self.tp("env")
        env = self.envs / te.env_id(lock)

        # The administrator changed the image: tp run and tp bg stop, tp sh goes on without the environment.
        later = time.time() + 100
        os.utime(self.status, (later, later))
        self.assertIn("容器的基礎環境變了", self.tp("run", "true", code=3))
        out = self.tp("bg", "job", "true", code=3)
        self.assertIn("容器的基礎環境變了", out)
        self.assertIn("未開始", out)
        out = self.tp("sh", "echo hi")
        for text in ("容器的基礎環境變了", "這次不使用套件環境", "hi"):
            self.assertIn(text, out)
        # The same packages: tp env only records the new state.
        out = self.tp("env")
        self.assertIn("容器的基礎環境變了，要重新檢查（不用重裝）", out)
        self.assertIn("容器裡已經有這個套件環境，容器的基礎環境變了，重新檢查都通過，更新了檢查記錄", out)
        self.assertEqual((self.count("rsync"), self.python_runs()), (0, 2))
        self.assertIn("ok", self.tp("run", "echo ok"))

        # The environment is gone (deleted, or a new container).
        shutil.rmtree(env)
        self.assertIn("還沒裝進容器：先執行 tp env，未執行", self.tp("run", "true", code=3))
        self.assertIn("還沒裝進容器：先執行 tp env，未開始", self.tp("bg", "job", "true", code=3))
        out = self.tp("sh", "echo hi")
        self.assertIn("這次不使用", out)
        self.assertIn("hi", out)

        # Another tp env is building in the container.
        with open(self.envs / ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("已經有另一個 tp env 在容器裡安裝", self.tp("env", code=3))
        # Built again from the files the container already has.
        self.tp("env")
        self.assertEqual(self.count("rsync"), 0)
        self.assertTrue((env / "ready").exists())

        # A damaged file in the container is deleted, then sent again.
        shutil.rmtree(env)
        damage(self.ccache / "pip" / self.wheel.name)
        out = self.tp("env", code=1)
        self.assertIn("校驗值不符（已刪除不符的）", out)
        # The lists did not change: nothing to change back, and no environment to fall back on.
        self.assertIn("套件環境沒有裝好，tp-env.lock 沒改。容器裡也沒有 tp-env.lock 記下的環境可以沿用", out)
        self.assertNotIn("git checkout", out)
        self.assertFalse((self.ccache / "pip" / self.wheel.name).exists())
        self.assertFalse((env / "ready").exists())
        self.tp("env")
        self.assertEqual(self.count("rsync --server"), 1)
        self.assertEqual(sha256(self.ccache / "pip" / self.wheel.name), sha256(self.wheel))

        # A damaged file here is deleted before anything is sent.
        shutil.rmtree(env)
        (self.ccache / "apt" / self.debs[1].name).unlink()
        damage(self.lcache / "apt" / self.debs[1].name)
        self.assertIn(f"這台快取的 {self.debs[1].name} 校驗值不符（已刪除）", self.tp("env", code=1))
        self.assertFalse((self.lcache / "apt" / self.debs[1].name).exists())
        self.assertEqual(self.count("rsync"), 0)
        self.seed()
        self.tp("env")
        self.assertTrue((env / "ready").exists())

        # A folder that was never synced
        (self.dest / ".tp/origin").unlink()
        self.assertIn("還沒有同步到容器過", self.tp("env", code=2))

HEX16 = re.compile(r"[0-9a-f]{16}\Z")

CHECK_V1 = """echo "CHECK-V1 $(pwd)"
python -c 'import tpdemo; print("CHECK-VALUE", tpdemo.VALUE)'
"""


class Checks(Env):
    """What tp env does when a new environment does not pass its checks, and the checks themselves."""

    def envs_now(self):
        return sorted(p.name for p in self.envs.iterdir() if HEX16.match(p.name)) if self.envs.exists() else []

    def test_failed_checks_keep_the_environment_in_use(self):
        self.specs()
        good_lock = self.lock()
        self.seed()
        self.tp("env")
        good = te.env_id(good_lock)
        saved = {n: (self.project / n).read_bytes() for n in ("requirements.txt", "apt.txt", "tp-env.lock")}
        (self.project / "check_env.py").write_text(CHECK_ENV)
        base_req, base_apt = "tpdemo==1.0\n", "tp-demo-tool\ntp-demo-data\n"

        files = {"tpdemo": self.wheel, "tpbroken": self.broken, "tpneedy": self.needy, "tpbad": self.bad,
                 "tp-demo-tool": self.debs[0], "tp-demo-data": self.debs[1], "tp-fake-gcc": self.fakegcc,
                 "tp-needs-lib": self.needs}

        def attempt(label, texts, req=base_req, apt=base_apt, check=None, profile=None, absent=()):
            with self.subTest(label):
                self.specs(req=req, apt=apt)
                if check is not None:
                    (self.project / "tp-env-check.sh").write_text(check)
                if profile is not None:
                    (self.home / ".bash_profile").write_text(profile)
                ws = [files[line.split("==")[0]] for line in req.split()]
                ds = [files[word] for word in apt.split()]
                lock = self.lock(wheels=ws, debs=ds)
                self.seed(wheels=ws, debs=ds)
                new = te.env_id(lock)
                self.assertNotEqual(new, good)
                out = self.tp("env", code=1, timeout=300)
                if SHOW:
                    print(f"\n--- {label}\n{out}", file=sys.stderr)
                for text in texts:
                    self.assertIn(text, out, label)
                for text in (*absent, "git checkout"):
                    self.assertNotIn(text, out, label)
                self.assertNotIn("Traceback", out)
                self.assertNotIn("套件環境已就緒", out)
                self.assertEqual(self.envs_now(), [good], out)          # the new one is gone, the old one is there
                self.assertTrue((self.envs / good / "ready").exists())
                self.assertEqual(json.loads((self.project / "tp-env.lock").read_text())["id"], lock["id"])
                # The lists name an environment that is not there: tp run and tp bg do not run without it.
                self.assertIn("還沒裝進容器：先執行 tp env，未執行", self.tp("run", "true", code=3))
                (self.project / "tp-env-check.sh").unlink(missing_ok=True)
                (self.home / ".bash_profile").unlink(missing_ok=True)
                return out

        kept = "新環境已刪除，容器裡原有的環境沒動"
        # Each new lock is written here first, as if the lists had come with it (from Git): changing the lists back
        # would not help, as the container has no environment for that lock to go back to.
        unchanged = "套件環境沒有裝好，tp-env.lock 沒改。容器裡也沒有 tp-env.lock 記下的環境可以沿用"
        attempt("an import fails", [
            "新環境沒通過檢查，已刪除（容器裡原有的環境沒動）", "import tpbroken 失敗", "libtpgone.so.3: cannot open shared object file",
            "沒猜到哪個 Ubuntu 套件提供這些函式庫（可以在 packages.ubuntu.com 用檔名搜尋）：libtpgone.so.3", unchanged],
            req=base_req + "tpbroken==1.0\n")
        attempt("pip check", ["pip check：tpneedy 1.0 requires tpmissing, which is not installed", unchanged],
                req=base_req + "tpneedy==1.0\n")
        attempt("pip cannot install a wheel", ["pip 安裝失敗", kept, unchanged], req=base_req + "tpbad==1.0\n")
        attempt("gcc without the C library headers", [
            "gcc 編譯一個小程式失敗", "stdio.h: No such file or directory", "apt.txt 要再加 libc6-dev", unchanged],
            apt=base_apt + "tp-fake-gcc\n")
        shadow = self.home / "shadow"
        (shadow / "tpdemo").mkdir(parents=True)
        (shadow / "tpdemo/__init__.py").write_text("VALUE = 5\n")
        (shadow / "tpdemo-0.5.dist-info").mkdir()
        (shadow / "tpdemo-0.5.dist-info/METADATA").write_text("Metadata-Version: 2.1\nName: tpdemo\nVersion: 0.5\n")
        attempt("PYTHONPATH shadows a package", [f"Python 讀到的 tpdemo 是 0.5 版（{shadow}），應該是 1.0", unchanged],
                apt="tp-demo-tool\n", profile=f"export PYTHONPATH={shadow}\n")
        attempt("the project's check fails", ["CHECK-FAILS", "tp-env-check.sh 失敗（結束碼 7，輸出在上面）", unchanged],
                apt="tp-demo-tool\n", check="echo CHECK-FAILS\nexit 7\n")
        # Every line counts, not only the last one: a version check that fails, then a command that works.
        attempt("a line before the last one fails", [
            "CHECK-VALUE 42", "tp-env-check.sh 失敗（結束碼 1，輸出在上面）", unchanged],
            apt="tp-demo-tool\n", absent=["CHECK-AFTER"],
            check="python -c 'import sys, tpdemo; sys.exit(tpdemo.VALUE != 9 and \"CHECK-VALUE %d\" % tpdemo.VALUE)'\n"
                  "echo CHECK-AFTER\n")
        # And every command of a pipeline, not only the last one.
        attempt("a command in a pipeline fails", [
            "CHECK-PIPE", "tp-env-check.sh 失敗（結束碼 1，輸出在上面）", unchanged],
            apt="tp-demo-tool\n", absent=["CHECK-AFTER-PIPE"],
            check="python -c 'import sys; sys.exit(\"CHECK-PIPE\")' | cat\necho CHECK-AFTER-PIPE\n")
        if self.needs:
            found, unknown = te.lib_packages(["libportaudio.so.2"])
            out = attempt("libraries ldd cannot find", [
                "缺少動態函式庫 libportaudio.so.2（root/usr/bin/tpneeds 要用）",
                "缺少動態函式庫 libtpnosuch.so.1（root/usr/bin/tpneeds 要用）", unchanged,
                "沒猜到哪個 Ubuntu 套件提供這些函式庫（可以在 packages.ubuntu.com 用檔名搜尋）：libtpnosuch.so.1"],
                apt=base_apt + "tp-needs-lib\n")
            if found:       # this server's package lists know it
                self.assertEqual(found, [("libportaudio.so.2", "libportaudio2")])
                self.assertIn("可以加進 apt.txt 再執行 tp env：libportaudio2（libportaudio.so.2）", out)

        # SIGTERM while the project's check runs: everything it started stops, the new environment is removed.
        self.specs(apt="tp-demo-tool\n")
        pidfile, sleepfile = self.home / "build.pid", self.home / "sleep.pid"
        (self.project / "tp-env-check.sh").write_text(f"sleep 300 &\necho $! > {sleepfile}\necho $PPID > {pidfile}\nwait\n")
        new = te.env_id(self.lock(debs=self.debs[:1]))
        self.seed(debs=self.debs[:1])
        p = self.tp_started("env")
        try:
            pid = int(wait_for(pidfile, 120))
            os.kill(pid, signal.SIGTERM)
            out = p.communicate(timeout=120)[0]
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        self.assertEqual(p.returncode, 1, out)
        if SHOW:
            print(f"\n--- SIGTERM\n{out}", file=sys.stderr)
        for text in ("tp env 在容器裡被停止了（signal 15），" + kept, "容器裡的安裝沒有完成（結束碼 143）", unchanged):
            self.assertIn(text, out)
        self.assertEqual(self.envs_now(), [good])
        self.assertFalse((self.envs / new).exists())
        self.assertTrue(ended(int(sleepfile.read_text())), "the check's sleep is still running")
        (self.project / "tp-env-check.sh").unlink()

        # The lists as they were: tp run uses the environment that was kept.
        for n, data in saved.items():
            (self.project / n).write_bytes(data)
        self.expect_env(self.tp("run", "python check_env.py"), self.envs / good)
        out = self.tp("env")
        self.assertIn("容器裡已經裝好這個環境", out)
        self.assertEqual(self.python_runs(), 1)

        # The lists change here and tp env resolves them (the container's tpdemo 0.9 meets them, so nothing to
        # download); the new environment fails its check. The one of the lock is still there: tp env says how to go
        # back to it, and tp run uses it again once the lists are changed back.
        self.with_resolver()
        (self.project / "apt.txt").unlink()
        self.specs(req="tpdemo==0.9\n", apt=None)
        (self.project / "tp-env-check.sh").write_text("echo CHECK-BACK\nexit 5\n")
        out = self.tp("env", code=1)
        for text in ("CHECK-BACK", "tp-env-check.sh 失敗（結束碼 5，輸出在上面）", "新環境沒通過檢查，已刪除",
                     "套件環境沒有更新，tp-env.lock 也沒改；這次沒有動到容器裡原有的環境",
                     "git checkout -- requirements.txt tp-env-check.sh", "tp run、tp bg 就照舊使用原有的環境"):
            self.assertIn(text, out)
        self.assertEqual(self.envs_now(), [good])
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), saved["tp-env.lock"])
        (self.project / "tp-env-check.sh").unlink()
        for n, data in saved.items():
            (self.project / n).write_bytes(data)
        self.expect_env(self.tp("run", "python check_env.py"), self.envs / good)

    def test_stopping_here_stops_the_container(self):
        # tp env stopped here (Ctrl-C, a stopped task, a dropped connection): the container side stops as well, also
        # while the project's check prints nothing, and leaves the environment tp run uses as it was.
        self.specs()
        good = te.env_id(self.lock())
        self.seed()
        self.tp("env")
        pidfile, sleepfile = self.home / "build.pid", self.home / "sleep.pid"
        (self.project / "tp-env-check.sh").write_text(f"sleep 300 &\necho $! > {sleepfile}\necho $PPID > {pidfile}\nwait\n")
        self.specs(apt="tp-demo-tool\n")
        new = te.env_id(self.lock(debs=self.debs[:1]))
        self.seed(debs=self.debs[:1])
        lock = (self.project / "tp-env.lock").read_bytes()
        p = self.tp_started("env")
        out = self.stop_here(p, int(wait_for(pidfile, 120)))
        self.assertIn("tp env 在容器裡被停止了（signal 1），新環境已刪除，容器裡原有的環境沒動。", out)
        self.assertTrue(ended(int(sleepfile.read_text())), "the check's sleep is still running")
        self.assertEqual(self.envs_now(), [good])
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), lock)

        # Stopped here just after the new environment passed every check (a tp-env.py that waits there): tp env here
        # did not record it in tp-env.lock, so the container side deletes nothing; the next tp env uses it as it is.
        (self.project / "tp-env-check.sh").unlink()
        self.lock(debs=self.debs[:1])
        late = self.home / "late"
        late.mkdir()
        for n in ("tp", "tp-mode.py"):
            shutil.copy(TP.parent / n, late / n)
        mark = self.home / "passed.pid"
        anchor = "        FINISHING = True        # a stop from here on keeps the new environment (see finish)\n"
        text = HELPER.read_text(encoding="utf-8")
        self.assertEqual(text.count(anchor), 1)
        (late / "tp-env.py").write_text(text.replace(anchor, anchor + f"        open({str(mark)!r}, 'w').write(str(os.getpid()))\n"
                                                                    "        GONE.wait(120)\n"), encoding="utf-8")
        p = self.tp_started("env", tp=late / "tp")
        out = self.stop_here(p, int(wait_for(mark, 120)))
        self.assertIn("tp env 已經停了：這個環境留在容器裡（再執行 tp env 會直接使用），其他環境都沒動。", out)
        self.assertEqual(self.envs_now(), sorted([good, new]))
        self.assertTrue((self.envs / new / "ready").exists())
        out = self.tp("env")
        self.assertIn("容器裡已經裝好這個環境", out)
        self.assertEqual(self.python_runs(), 1)
        self.assertIn(f"USING {self.envs / new}", self.tp("run", 'echo USING "$TP_ENV"'))

    @unittest.skipUnless(shutil.which("gcc"), "needs gcc to make the programs")
    def test_a_library_in_a_directory_of_its_own(self):
        self.specs(req=None, apt="tp-private\n")
        lock = self.lock(wheels=[], debs=[self.private])
        self.seed(wheels=[], debs=[self.private])
        out = self.tp("env")
        self.assertIn("套件環境已就緒", out)
        env = self.envs / te.env_id(lock)
        private = env / f"root/usr/lib/{T}/tpprivate"
        self.assertEqual((env / "libdirs").read_text(), f"{private}\n")
        self.assertIn(str(private), (env / "activate.sh").read_text())
        self.assertIn("PRIVATE 42", self.tp("run", "tpuseprivate"))

    def test_project_check(self):
        # requirements.txt the container already meets: the real pip resolves it here, nothing to download.
        self.with_resolver()
        self.specs(req="tpdemo==0.9\n", apt=None)
        (self.project / "tp-env-check.sh").write_text(CHECK_V1)
        out = self.tp("env")
        self.assertIn("tp-env-check.sh：新環境裝好、內建檢查通過後執行", out)
        self.assertIn("執行專案的 tp-env-check.sh", out)
        env = self.envs / self.envs_now()[0]
        self.assertIn(f"CHECK-V1 {env}/.check/work", out)        # in an empty folder of its own
        self.assertIn("CHECK-VALUE 9", out)
        self.assertIn("套件環境已就緒", out)
        self.assertFalse((env / ".check").exists())
        out = self.tp("env")
        self.assertIn("tp-env-check.sh：上次已經通過", out)
        self.assertNotIn("CHECK-V1", out)
        self.assertEqual(self.python_runs(), 1)

        # A new check: tp run waits for tp env, which runs it on the environment that is already built.
        (self.project / "tp-env-check.sh").write_text("echo CHECK-V2\n")
        self.assertIn("requirements.txt、tp-env-check.sh 在上次 tp env 之後改過", self.tp("run", "true", code=3))
        out = self.tp("env")
        for text in ("tp-env-check.sh：容器裡的環境會再執行一次", "CHECK-V2", "容器裡已經有這個套件環境，tp-env-check.sh 也通過了",
                     "已更新 tp-env.lock"):
            self.assertIn(text, out)
        self.assertEqual(self.envs_now(), [env.name])
        self.assertIn("ok", self.tp("run", "echo ok"))

        # A check that fails on it: the environment, its record and the lock stay as they were.
        lock_before = (self.project / "tp-env.lock").read_bytes()
        activate = (env / "activate.sh").read_bytes()
        (self.project / "tp-env-check.sh").write_text("echo CHECK-V3\nexit 7\n")
        out = self.tp("env", code=1)
        for text in ("CHECK-V3", "tp-env-check.sh 失敗（結束碼 7，輸出在上面）", "容器裡的這個環境沒通過檢查（環境和它的檢查記錄都沒改）",
                     "tp-env.lock 沒有更新，容器裡的環境也沒改；在 tp env 成功之前，tp run、tp bg 不會執行"):
            self.assertIn(text, out)
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), lock_before)
        self.assertEqual((env / "activate.sh").read_bytes(), activate)
        self.assertTrue((env / "ready").exists())
        self.assertIn("在上次 tp env 之後改過", self.tp("run", "true", code=3))

        # tp env stopped here while the check runs and prints nothing: the check stops in the container too, and the
        # environment, its record and the lock stay as they were.
        pidfile = self.home / "check.pid"
        (self.project / "tp-env-check.sh").write_text(f"echo $$ > {pidfile}\nexec sleep 300\n")
        p = self.tp_started("env")
        check = int(wait_for(pidfile, 120))
        out = self.stop_here(p, parent(check))
        self.assertIn("tp env 在容器裡被停止了（signal 1），這個環境和它的檢查記錄都沒改。", out)
        self.assertTrue(ended(check), "the check is still running")
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), lock_before)
        self.assertEqual((env / "activate.sh").read_bytes(), activate)
        self.assertEqual(self.envs_now(), [env.name])
        self.assertFalse((env / ".check").exists())
        (self.project / "tp-env-check.sh").write_text("echo CHECK-V3\nexit 7\n")

        # The container's base changes and the check still fails: the old record of the base stays, so the
        # environment is not used until tp env passes.
        later = time.time() + 100
        os.utime(self.status, (later, later))
        out = self.tp("env", code=1)
        self.assertIn("檢查環境：動態函式庫、Python 套件的版本和 import、pip check", out)
        self.assertIn("tp-env-check.sh 失敗（結束碼 7", out)
        self.assertEqual((env / "activate.sh").read_bytes(), activate)
        (self.project / "tp-env-check.sh").write_text("echo CHECK-V2\n")
        self.assertIn("容器的基礎環境變了", self.tp("sh", "echo hi"))
        out = self.tp("env")
        self.assertIn("容器裡已經有這個套件環境，容器的基礎環境變了，重新檢查都通過，更新了檢查記錄", out)
        self.assertIn("CHECK-V2", out)
        self.assertIn("ok", self.tp("run", "echo ok"))

        # Every line counts: a line that fails stops the check, also when the last line works.
        lock_before = (self.project / "tp-env.lock").read_bytes()
        activate = (env / "activate.sh").read_bytes()
        (self.project / "tp-env-check.sh").write_text("echo CHECK-V4\nfalse\necho CHECK-V4-END\n")
        out = self.tp("env", code=1)
        for text in ("tp-env-check.sh：容器裡的環境會再執行一次（任何一行失敗都算沒通過）", "CHECK-V4",
                     "tp-env-check.sh 失敗（結束碼 1，輸出在上面）", "容器裡的這個環境沒通過檢查（環境和它的檢查記錄都沒改）"):
            self.assertIn(text, out)
        self.assertNotIn("CHECK-V4-END", out)
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), lock_before)
        self.assertEqual((env / "activate.sh").read_bytes(), activate)
        self.assertIn("在上次 tp env 之後改過", self.tp("run", "true", code=3))
        (self.project / "tp-env-check.sh").write_text("echo CHECK-V2\n")
        self.assertIn("ok", self.tp("run", "echo ok"))

        # tp env is updated with new build steps (BUILDER): the environment the lock had is not used any more, and
        # tp env builds and checks it again from what the container has. A check that fails then does not say to
        # change the lists back: they did not change, and there is no environment to fall back on.
        marker = self.home / "check-fails"
        (self.project / "tp-env-check.sh").write_text(f'test ! -e "{marker}"\necho CHECK-V5\n')
        self.tp("env")
        lock_before = (self.project / "tp-env.lock").read_bytes()
        newer = self.home / "newer"
        newer.mkdir()
        for n in ("tp", "tp-mode.py"):
            shutil.copy(TP.parent / n, newer / n)
        bumped = f'BUILDER = "{int(te.BUILDER) + 1}"'
        (newer / "tp-env.py").write_text(HELPER.read_text(encoding="utf-8").replace(f'BUILDER = "{te.BUILDER}"', bumped, 1),
                                         encoding="utf-8")
        self.assertIn(bumped, (newer / "tp-env.py").read_text(encoding="utf-8"))
        newer_tp = newer / "tp"
        self.assertIn("還沒裝進容器：先執行 tp env，未執行", self.tp("run", "true", code=3, tp=newer_tp))
        marker.touch()
        out = self.tp("env", code=1, tp=newer_tp)
        for text in ("沿用 tp-env.lock 記下的版本", "tp-env-check.sh：新環境裝好、內建檢查通過後執行（任何一行失敗都算沒通過）",
                     "tp-env-check.sh 失敗（結束碼 1，輸出在上面）", "新環境沒通過檢查，已刪除（容器裡原有的環境沒動）",
                     "套件環境沒有裝好，tp-env.lock 沒改。容器裡也沒有 tp-env.lock 記下的環境可以沿用",
                     "在 tp env 成功之前，tp run、tp bg 不會執行"):
            self.assertIn(text, out)
        for text in ("CHECK-V5", "git checkout", "照舊使用原有的環境"):
            self.assertNotIn(text, out)
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), lock_before)
        self.assertEqual(self.envs_now(), [env.name])                # only the new one was removed
        self.assertIn("還沒裝進容器：先執行 tp env，未執行", self.tp("run", "true", code=3, tp=newer_tp))
        marker.unlink()
        out = self.tp("env", tp=newer_tp)
        for text in ("沿用 tp-env.lock 記下的版本", "CHECK-V5", "套件環境已就緒"):
            self.assertIn(text, out)
        self.assertNotIn("已更新 tp-env.lock", out)
        self.assertEqual((self.project / "tp-env.lock").read_bytes(), lock_before)
        lock_id = json.loads(lock_before)["id"]
        rebuilt = hashlib.sha256(f"{int(te.BUILDER) + 1}:{lock_id}".encode()).hexdigest()[:16]
        self.assertEqual(self.envs_now(), [rebuilt])                 # the old one is cleaned up once nothing uses it
        self.assertIn("ok", self.tp("run", "echo ok", tp=newer_tp))

        # Without spec files the check is not used.
        (self.project / "requirements.txt").unlink()
        self.assertIn("tp-env-check.sh 只在有 requirements.txt 或 apt.txt 時使用", self.tp("env"))

    def cuda_lock(self, name, version):
        self.specs(req=f"{name}\n", apt=None)
        file = f"{name.replace('-', '_')}-{version}-cp312-cp312-manylinux_2_28_x86_64.whl"
        return self.lock(debs=[], pip=[{"name": name, "version": version, "file": file, "sha256": "0" * 64,
                                         "size": 1000, "url": f"https://files.example.invalid/{file}"}])

    def test_cuda_and_the_gpu_driver(self):
        self.cuda_lock("torch", "2.7.1+cu130")
        self.env["TP_ENV_DRIVER_CUDA"] = "12.6"
        for args in (("env", "--check"), ("env",)):
            out = self.tp(*args, code=1)
            if SHOW:
                print(f"\n--- CUDA {args}\n{out}", file=sys.stderr)
            for text in ("torch 2.7.1+cu130 是給 CUDA 13.0 用的，容器的 GPU 驅動只支援到 CUDA 12.6：裝了也用不了 GPU，未下載、未安裝",
                         "在 requirements.txt 第一行寫 --index-url https://download.pytorch.org/whl/cu126",
                         "請使用者轉告管理員更新 GPU 驅動"):
                self.assertIn(text, out)
            self.assertEqual((self.count("rsync"), self.python_runs()), (0, 1))
            self.assertEqual(list((self.lcache / "pip").glob("*.whl")), [])     # no package downloaded
        self.env["TP_ENV_DRIVER_CUDA"] = "13.0"
        out = self.tp("env", "--check")
        self.assertNotIn("CUDA", out)
        self.env["TP_ENV_DRIVER_CUDA"] = ""
        self.assertIn("注意：讀不到容器的 GPU 驅動支援哪個 CUDA 版本", self.tp("env", "--check"))
        self.cuda_lock("nvidia-cuda-runtime-cu12", "12.8.90")
        self.env["TP_ENV_DRIVER_CUDA"] = "12.6"
        out = self.tp("env", "--check")
        self.assertIn("注意：nvidia-cuda-runtime-cu12 12.8.90 是給 CUDA 12.8 用的，容器的 GPU 驅動支援到 CUDA 12.6。主版本相同時通常可以用", out)
        self.assertIn("--check：只列出要裝什麼", out)
        if self.needs:      # the driver library itself, through ctypes as in the container
            del self.env["TP_ENV_DRIVER_CUDA"]
            self.env["LD_LIBRARY_PATH"] = str(self.cudadir)
            self.cuda_lock("torch", "2.7.1+cu130")
            self.assertIn("容器的 GPU 驅動只支援到 CUDA 12.6", self.tp("env", "--check", code=1))

    def test_conflicts_with_the_container(self):
        # What pip would install is checked against the container's packages before anything is downloaded
        # (the real pip, on stubs like those tp env writes for the container's packages).
        if sp.run([sys.executable, "-I", "-m", "pip", "--version"], capture_output=True).returncode:
            self.skipTest("no pip on this server")
        tmp = Path(tempfile.mkdtemp(dir=WORK, prefix="tp-env-shadow."))
        self.addCleanup(shutil.rmtree, tmp, True)
        shadow = tmp / "shadow"
        sp.run(["/usr/bin/python3", "-I", "-m", "venv", "--without-pip", str(shadow)], check=True)
        site = shadow / "lib" / PYVER / "site-packages"
        for name, version, requires in (("tpbase", "1.0", ["tpdemo<1"]), ("tpdemo", "0.9", []),
                                        ("tpold", "1.0", ["tpgone"])):      # tpold: the container's own problem
            te.write_stub(site, {"name": name, "version": version, "requires": requires, "requires_python": ""})
        env, py = te.pip_environment(), shadow / "bin" / "python"
        got = te.added_conflicts(py, site, [{"name": "tpdemo", "version": "1.0"}], {"tpdemo": ([], "")}, env)
        self.assertEqual(len(got), 1, got)
        self.assertIn("tpbase 1.0 has requirement tpdemo<1, but you have tpdemo 1.0", got[0])
        got = te.added_conflicts(py, site, [{"name": "tpnew", "version": "2.0"}], {"tpnew": (["tpmissing>=1"], "")}, env)
        self.assertEqual(len(got), 1, got)
        self.assertIn("tpnew 2.0 requires tpmissing", got[0])
        self.assertEqual(te.added_conflicts(py, site, [{"name": "tpok", "version": "1.0"}], {"tpok": (["tpbase"], "")},
                                            env), [])

    def test_helpers(self):
        lock = {"id": "0123456789abcdef"}
        first = te.env_id(lock)
        self.assertRegex(first, r"\A[0-9a-f]{16}\Z")
        self.assertNotEqual(first, lock["id"])
        builder = te.BUILDER
        try:
            te.BUILDER = str(int(builder) + 1)
            self.assertNotEqual(te.env_id(lock), first)         # new build steps: new directories, rebuilt and checked
        finally:
            te.BUILDER = builder
        # A failed build: changing the lists back is suggested only when the lock's environment is there to go back to.
        names = ["requirements.txt", "tp-env-check.sh"]
        back = te.build_failed(None, 1, lock, names, True)
        self.assertIn("git checkout -- requirements.txt tp-env-check.sh", back)
        self.assertIn("tp run、tp bg 就照舊使用原有的環境", back)
        stuck = te.build_failed(None, 1, lock, names, False)
        self.assertIn("容器裡也沒有 tp-env.lock 記下的環境可以沿用", stuck)
        self.assertIn("在 tp env 成功之前，tp run、tp bg 不會執行", stuck)
        self.assertNotIn("git checkout", stuck)
        self.assertIn("沒有建立 tp-env.lock", te.build_failed(None, 1, None, names, False))
        need = te.cuda_needed([{"name": n, "version": v} for n, v in (
            ("torch", "2.7.1+cu126"), ("nvidia-cuda-runtime-cu12", "12.8.90"), ("nvidia-cuda-runtime", "13.0.96"),
            ("cupy-cuda12x", "13.6.0"), ("jax-cuda12-plugin", "0.7.2"), ("nvidia-cublas-cu12", "12.8.4.1"),
            ("cupy-cuda102", "9.6.0"), ("numpy", "2.3.5"), ("torch", "2.7.1+cpu"))])
        self.assertEqual([x[0] for x in need], [(12, 6), (12, 8), (13, 0), (12, None), (12, None), (12, None), (10, 2)])
        found, unknown = te.lib_packages(["libGL.so.1", "libtpnosuch.so.1", "weird"])
        self.assertIn("libtpnosuch.so.1", unknown)
        self.assertIn("weird", unknown)
        if shutil.which("apt-cache"):
            self.assertIn(("libGL.so.1", "libgl1"), found)

    def test_the_pip_that_resolves(self):
        # requirements.txt is resolved with pip of a fixed version (RESOLVER): downloaded into the cache here the first
        # time, checked before every use, downloaded again when it was changed. A made-up wheel from a file: URL here.
        tmp = Path(tempfile.mkdtemp(dir=WORK, prefix="tp-env-resolver."))
        self.addCleanup(shutil.rmtree, tmp, True)
        src = tmp / "src" / "pip-0-py3-none-any.whl"
        src.parent.mkdir()
        src.write_bytes(b"PK\x03\x04 made-up pip\n")
        cache = tmp / "cache"
        fake = dict(te.RESOLVER, file=src.name, size=src.stat().st_size, sha256=sha256(src), url=src.as_uri())
        with mock.patch.object(te, "CACHE", cache), mock.patch.object(te, "RESOLVER", fake), \
                mock.patch.object(te.time, "sleep"):
            def resolver():
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    return te.resolver(), err.getvalue()
            got, said = resolver()
            self.assertEqual(got, cache / "tools" / src.name)
            self.assertEqual(got.read_bytes(), src.read_bytes())
            self.assertIn(f"pip {fake['version']}（{te.human(src.stat().st_size)}，只在第一次）到 {cache / 'tools'}", said)
            old = time.time() - 3 * 86400
            os.utime(got, (old, old))
            self.assertEqual(resolver(), (got, ""))                 # checked, used as it is
            self.assertGreater(got.stat().st_mtime, old + 86400)    # and kept by the clean-up
            got.write_bytes(b"cut short")
            self.assertIn("只在第一次", resolver()[1])                # changed: downloaded again
            self.assertEqual(got.read_bytes(), src.read_bytes())
            got.unlink()
            src.write_bytes(b"PK\x03\x04 not the one\n")
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(te.Stop) as stop:
                te.resolver()
            self.assertIn(f"下載 {src.name} 失敗（校驗值不符）", str(stop.exception))
            self.assertEqual(list((cache / "tools").iterdir()), [])
        # Package files pip downloaded while resolving (only when the index has no metadata files of their own)
        d = tmp / "pip-cache"
        (d / "http-v2/a/b").mkdir(parents=True)
        (d / "http-v2/a/b/1.body").write_bytes(b"PK\x03\x04" + b"0" * 96)
        (d / "http-v2/a/b/2.body").write_bytes(b"Metadata-Version: 2.1\nName: x\n")
        (d / "http-v2/a/b/3").write_bytes(b"\x00\x01")
        self.assertEqual(te.whole_files(d), 100)
        self.assertEqual(te.whole_files(tmp / "nowhere"), 0)


HELLO_C = r"""#include <math.h>
#include <stdio.h>
#include <string.h>
int main(int argc, char **argv) {
    (void)argv;
    printf("hello %.3f %zu\n", sqrt((double)argc + 1.0), strlen("tp env"));
    return 0;
}
"""

FW_C = r"""#include <stdint.h>
#include <string.h>
static char buf[32];
int main(void) {
    memcpy(buf, "tp env", 7);
    return (int)strlen(buf) + (int)(uint8_t)buf[0];
}
"""

# Cortex-M3 vector table, then semihosting: print a line (SYS_WRITE0), exit (SYS_EXIT, application exit).
START_S = r"""    .syntax unified
    .cpu cortex-m3
    .thumb
    .text
    .word 0x20010000
    .word _start
    .thumb_func
    .global _start
_start:
    movs r0, #4
    ldr r1, =msg
    bkpt 0xab
    movs r0, #0x18
    ldr r1, =0x20026
    bkpt 0xab
1:  b 1b
    .ltorg
msg:
    .asciz "hello from qemu\n"
"""

CHECK_C = """set -e
echo "GCC=$(command -v gcc)"
echo "AS=$(command -v as)"
echo "CC1=$(gcc -print-prog-name=cc1)"
echo "GAS=$(gcc -print-prog-name=as)"
echo "CRT1=$(gcc -print-file-name=crt1.o)"
gcc -H -c hello.c -o hello.o 2> hello.h.txt
gcc hello.o -lm -o hello -Wl,-t > hello.t.txt
./hello
"""

CHECK_ARM = """set -e
echo "ARMGCC=$(command -v arm-none-eabi-gcc)"
echo "QEMU=$(command -v qemu-system-arm)"
arm-none-eabi-gcc -mcpu=cortex-m3 -mthumb -H -c fw.c -o fw.o 2> fw.h.txt
arm-none-eabi-gcc -mcpu=cortex-m3 -mthumb --specs=nosys.specs fw.c -o fw.elf -Wl,-t > fw.t.txt 2>&1
arm-none-eabi-gcc -mcpu=cortex-m3 -mthumb -nostdlib -Wl,-Ttext=0 start.S -o semi.elf
qemu-system-arm --version | head -n 1
timeout 60 qemu-system-arm -M mps2-an385 -nographic -semihosting -kernel semi.elf
ldd "$(command -v qemu-system-arm)" > qemu.ldd.txt
"""

CHECK_PY = """import os, numpy, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager as fm
print("VERSIONS", numpy.__version__, matplotlib.__version__)
print("FILES", numpy.__file__, matplotlib.__file__)
fonts = [f for f in fm.fontManager.ttflist if "CJK" in f.name and f.fname.startswith(os.environ["XDG_DATA_HOME"] + "/")]
print("CJK", len(fonts), fonts[0].name if fonts else "-")
fig, ax = plt.subplots()
ax.plot(numpy.arange(5))
if fonts:
    ax.set_title("\\u5fc3\\u7387", fontname=fonts[0].name)
fig.savefig("plot.png")
print("CACHE", sorted(n for n in os.listdir(os.environ["MPLCONFIGDIR"]) if n.startswith("fontlist")))
"""


@unittest.skipUnless(NETWORK, "TP_ENV_NETWORK=1 downloads about 275 MB from PyPI and the Ubuntu mirror")
class Network(Env):
    APT = ("gcc", "libc6-dev", "fonts-noto-cjk", "gcc-arm-none-eabi", "binutils-arm-none-eabi",
           "libnewlib-arm-none-eabi", "qemu-system-arm")
    REQ = ("numpy==2.3.5", "matplotlib==3.11.2")

    def values(self, out):
        return dict(line.split("=", 1) for line in out.splitlines() if re.match(r"[A-Z0-9]+=", line))

    def test_real_project_packages(self):
        self.status.write_text(simulated_status(self.APT), encoding="utf-8", errors="surrogateescape")
        self.specs(req="".join(r + "\n" for r in self.REQ), apt="".join(a + "\n" for a in self.APT))
        for name, body in (("hello.c", HELLO_C), ("fw.c", FW_C), ("start.S", START_S), ("check_c.sh", CHECK_C),
                           ("check_arm.sh", CHECK_ARM), ("check_py.py", CHECK_PY)):
            (self.project / name).write_text(body)
        out = self.tp("env", "--check", timeout=900)
        print("\n--- tp env --check\n" + out, file=sys.stderr)
        self.assertEqual(self.count("rsync"), 0)
        self.assertFalse(self.lcache.exists() and any(self.lcache.rglob("*.deb")))
        # The pip that resolves, downloaded the first time and checked. It read only the metadata files PyPI publishes
        # next to each wheel: no package file was downloaded, and this account's pip cache got nothing.
        self.assertIn(f"下載解析 requirements.txt 用的 pip {te.RESOLVER['version']}", out)
        self.assertEqual(te.sha256_file(self.lcache / "tools" / te.RESOLVER["file"]), te.RESOLVER["sha256"])
        self.assertEqual(list((self.lcache / "pip").glob("*.whl")), [])
        self.assertNotIn("解析時 pip 下載了", out)
        self.assertEqual(te.whole_files(self.home / ".cache/pip"), 0)
        started = time.monotonic()
        out = self.tp("env", "--yes", timeout=3600)
        print(f"--- tp env --yes ({round(time.monotonic() - started)} s)\n" + out, file=sys.stderr)
        lock = json.loads((self.project / "tp-env.lock").read_text())
        env = self.envs / te.env_id(lock)
        root = env / "root"
        pip = {e["name"].lower(): e["version"] for e in lock["pip"]}
        self.assertEqual((pip.get("numpy"), pip.get("matplotlib")), ("2.3.5", "3.11.2"))
        self.assertLessEqual(set(self.APT), {e["name"] for e in lock["apt"]})
        self.assertFalse({"libc6", "libc-bin"} & {e["name"] for e in lock["apt"]})
        du = sp.run(["du", "-sh", str(env)], capture_output=True, text=True).stdout.split()[0]
        print(f"--- environment: {len(lock['pip'])} Python and {len(lock['apt'])} Ubuntu packages, {du} in the container",
              file=sys.stderr)

        out = self.tp("run", "sh check_c.sh", timeout=600)
        v = self.values(out)
        for key in ("GCC", "AS", "CC1", "CRT1"):
            self.assertTrue(under(v[key], root), (key, v[key]))
        self.assertTrue(v["GAS"] == "as" or under(v["GAS"], root), v["GAS"])
        self.assertIn("hello 1.414 6", out)
        headers = re.findall(r"^\.+ (\S+)$", (self.dest / "hello.h.txt").read_text(), re.M)
        self.assertTrue(headers)
        self.assertEqual([h for h in headers if not under(h, root)], [])
        linked = re.findall(r"(/[^\s()]+)", (self.dest / "hello.t.txt").read_text())
        ours = [p for p in linked if re.search(r"/(S?crt1|crti|crtn|crtbeginS?|crtendS?)\.o$|/libc_nonshared\.a$|"
                                               r"/libgcc\.a$", p)]
        self.assertGreaterEqual(len(ours), 5, linked)
        self.assertEqual([p for p in ours if not under(p, root)], [])
        libc = [p for p in linked if p.endswith("/libc.so.6")]           # the container's C library
        self.assertTrue(libc and not any(under(p, root) for p in libc), linked)

        out = self.tp("run", "sh check_arm.sh", timeout=600)
        v = self.values(out)
        for key in ("ARMGCC", "QEMU"):
            self.assertTrue(under(v[key], root), (key, v[key]))
        self.assertIn("QEMU emulator version", out)
        self.assertIn("hello from qemu", out)
        headers = re.findall(r"^\.+ (\S+)$", (self.dest / "fw.h.txt").read_text(), re.M)
        self.assertTrue(headers)
        self.assertEqual([h for h in headers if not under(h, root)], [])
        linked = re.findall(r"(/[^\s()]+)", (self.dest / "fw.t.txt").read_text())
        newlib = [p for p in linked if re.search(r"/(libc|libg|libnosys|libgcc)\.a$|/crt0\.o$", p)]
        self.assertGreaterEqual(len(newlib), 3, linked)
        self.assertEqual([p for p in newlib if not under(p, root)], [])
        resolved = re.findall(r"^\s*(\S+) => (/\S+)", (self.dest / "qemu.ldd.txt").read_text(), re.M)
        self.assertTrue(any(under(p, root) for _, p in resolved), resolved)
        self.assertEqual([(n, p) for n, p in resolved if (root / f"usr/lib/{T}" / n).exists() and not under(p, root)], [])

        out = self.tp("run", "python check_py.py", timeout=900)
        self.assertIn("VERSIONS 2.3.5 3.11.2", out)
        files = [line.split()[1:] for line in out.splitlines() if line.startswith("FILES ")][0]
        self.assertTrue(all(under(p, env / "venv") for p in files), files)
        cjk = [line.split() for line in out.splitlines() if line.startswith("CJK ")][0]
        self.assertGreater(int(cjk[1]), 0, out)
        self.assertTrue((self.dest / "plot.png").stat().st_size > 0)
        self.assertNotIn("CACHE []", out)

        out = self.tp("env", timeout=900)
        self.assertIn("沿用 tp-env.lock 記下的版本", out)
        self.assertIn("容器裡已經裝好這個環境", out)
        self.assertEqual((self.count("rsync"), self.python_runs()), (0, 1))

    def test_a_conflict_with_the_container_stops_before_download(self):
        # A package of the container's wants numpy<2: numpy 2.3.5 from PyPI would break it.
        opt = Path(self.base_py).parents[2]
        stub = Path(self.base_py).parents[1] / "lib" / PYVER / "site-packages" / "tpholdsnumpy-1.0.dist-info"
        thaw(opt)
        try:
            stub.mkdir()
            (stub / "METADATA").write_text("Metadata-Version: 2.1\nName: tpholdsnumpy\nVersion: 1.0\n"
                                           "Requires-Dist: numpy<2\n")
            (stub / "RECORD").write_text("")
        finally:
            freeze(opt)

        def undo():
            thaw(opt)
            try:
                shutil.rmtree(stub)
            finally:
                freeze(opt)
        self.addCleanup(undo)
        self.specs(req="numpy==2.3.5\n", apt=None)
        out = self.tp("env", code=1, timeout=600)
        print("\n--- tp env with a conflict\n" + out, file=sys.stderr)
        self.assertIn("裝了以後會和容器原有的套件衝突（pip check）", out)
        self.assertIn("tpholdsnumpy 1.0 has requirement numpy<2, but you have numpy 2.3.5", out)
        self.assertFalse((self.project / "tp-env.lock").exists())
        self.assertEqual(self.count("rsync"), 0)
        self.assertEqual(list((self.lcache / "pip").glob("*.whl")), [])     # no package downloaded


if __name__ == "__main__":
    unittest.main()
