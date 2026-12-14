#!/usr/bin/env python3
"""Run the import script that tp import-script writes, as the GPU server's administrator would.

A local HTTPS server stands in for the dataset's website, and a fake ssh/sudo for the VM: the VM's
/srv/tp-gpu is a temporary directory. curl, sha256sum, tar, the zipfile module and rsync are real.
"""
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess as sp
import tarfile
import tempfile
import threading
import unittest
import zipfile

KIT = Path(__file__).resolve().parents[1]
TP = KIT / "claude-side/tp"
TOOLS = ("openssl", "curl", "rsync", "sha256sum", "tar")

# The VM: commands run locally, with /srv/tp-gpu moved into the test directory.
SSH = r'''#!/usr/bin/python3 -I
import os, sys
args = sys.argv[1:]
user = None
while args and args[0].startswith("-"):
    opt = args.pop(0)
    if opt in ("-l", "-p", "-o", "-i", "-F", "-e", "-J", "-b", "-c", "-D", "-E", "-L", "-m", "-O", "-Q", "-R",
               "-S", "-W", "-w"):
        value = args.pop(0)
        if opt == "-l":
            user = value
host = args.pop(0)
if user:
    host = user + "@" + host
assert host == "tpadmin@172.31.251.2", host
cmd = " ".join(args).replace("/srv/tp-gpu", os.environ["FAKE_VM"] + "/srv/tp-gpu")
with open(os.environ["SSH_TRACE"], "a") as log:
    print(cmd, file=log)
os.execv("/bin/sh", ["/bin/sh", "-c", cmd])
'''
SUDO = '#!/bin/sh\nexec "$@"\n'


class Site(http.server.BaseHTTPRequestHandler):
    """Static files with byte ranges; /moved/<f> redirects to /<f>, /to-http/<f> to plain http."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Range")))
        for prefix, target in (("/moved/", "/"), ("/to-http/", f"http://127.0.0.1:{self.server.server_port}/")):
            if self.path.startswith(prefix):
                self.send_response(302)
                self.send_header("Location", target + self.path[len(prefix):])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        body = self.server.files.get(self.path.lstrip("/").split("?")[0])
        if body is None:
            self.send_error(404)
            return
        start = 0
        wanted = self.headers.get("Range")
        if wanted:
            start = int(re.fullmatch(r"bytes=(\d+)-", wanted).group(1))
            if start >= len(body):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(body)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
        else:
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body) - start))
        self.end_headers()
        self.wfile.write(body[start:])


def tar_bytes(members):
    """members: (name, data | ('link', target))"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if isinstance(data, tuple):
                info.type = tarfile.SYMTYPE
                info.linkname = data[1]
                tar.addfile(info)
            else:
                info.size = len(data)
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def zip_bytes(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members:
            z.writestr(zipfile.ZipInfo(name), data)
    return buf.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tree_list(root):
    """What `cd root && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum` prints, for plain names."""
    names = []
    for top, dirs, files in os.walk(root):
        for f in files:
            path = os.path.join(top, f)
            if not os.path.islink(path):
                names.append("./" + os.path.relpath(path, root))
    names.sort(key=lambda s: s.encode())
    return "".join(f"{sha(Path(root, n).read_bytes())}  {n}\n" for n in names)


# The command in the user and GPU manuals: the same list, and the digest is its SHA-256.
MANUAL = 'cd "$1" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum'


@unittest.skipUnless(all(shutil.which(t) for t in TOOLS), "requires " + ", ".join(TOOLS))
class ImportScript(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cert, key = Path(cls.tmp.name, "cert.pem"), Path(cls.tmp.name, "key.pem")
        sp.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-nodes", "-keyout", key, "-out", cert, "-days", "2", "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)
        cls.cert = cert
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.server.files = {}
        cls.server.seen = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"https://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.bin = self.base/"bin"
        self.bin.mkdir()
        for name, body in (("ssh", SSH), ("sudo", SUDO)):
            (self.bin/name).write_text(body)
            (self.bin/name).chmod(0o755)
        self.vm = self.base/"vm"
        self.registry({"data": "", "users": []})
        self.images = self.base/"images"
        self.images.mkdir()
        self.stage = self.base/"stage"
        self.project = self.base/"home"/"proj"
        self.project.mkdir(parents=True)
        self.trace = self.base/"ssh-trace"
        drop = {"CLAUDECODE", "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"}
        self.env = {k: v for k, v in os.environ.items() if k not in drop}
        self.env.update(HOME=str(self.project.parent), PATH=f"{self.bin}:{os.environ['PATH']}", FAKE_VM=str(self.vm),
                        SSH_TRACE=str(self.trace), CURL_CA_BUNDLE=str(self.cert), SSL_CERT_FILE=str(self.cert),
                        NO_PROXY="*", no_proxy="*")
        self.server.files.clear()
        self.server.seen.clear()

    def registry(self, reg):
        path = self.vm/"srv/tp-gpu/users.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(reg))

    def generate(self, *args, reserve_kb=1):
        r = sp.run(["/bin/sh", str(TP), "import-script", *args], cwd=self.project, env=self.env,
                   capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        name = args[1] if args[0] == "--extract" else args[0]
        script = self.project/f"tp-import-{name}.sh"
        text = script.read_text()
        # Only the two machine-specific settings change: where the VM disk lives, and the reserve.
        for old, new in (("IMAGES=/var/lib/libvirt/images ", f"IMAGES={self.images} "),
                         ("RESERVE_KB=5242880 ", f"RESERVE_KB={reserve_kb} ")):
            self.assertEqual(text.count(old), 1)
            text = text.replace(old, new)
        script.write_text(text)
        return script

    def admin(self, script, answer="y", code=0, stage=None):
        r = sp.run(["/bin/sh", str(script), str(stage or self.stage)], input=answer + "\n", env=self.env,
                   capture_output=True, text=True, timeout=60)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, code, out)
        return out

    def imported(self, dest="datasets", name="demo"):
        return self.vm/"srv/tp-gpu"/dest/name

    def listed(self, dest="datasets", name="demo", suffix=".sha256"):
        return self.vm/"srv/tp-gpu"/dest/".tp-manifest"/(name + suffix)

    def test_extract_check_and_import(self):
        f = self.server.files
        f["set.tar.gz"] = tar_bytes([("set/a.txt", b"alpha"), ("/abs.txt", b"y"),
                                     ("set/inner", ("link", "a.txt")), ("set/out", ("link", "/etc/passwd"))])
        f["set.zip"] = zip_bytes([("z/b.txt", b"beta"), ("../zevil.txt", b"x"), ("/zabs.txt", b"y")])
        f["README.txt"] = b"readme"
        script = self.generate("--extract", "demo", self.url + "set.tar.gz", sha(f["set.tar.gz"]),
                               self.url + "moved/set.zip", sha(f["set.zip"]).upper(), self.url + "README.txt", "-")
        out = self.admin(script)
        self.assertIn("完成。容器裡的路徑：/data/demo", out)
        # No approved directory yet: the default one, and the one-time step in the VM menu.
        self.assertIn("設定核准給容器的資料目錄", out)
        self.assertIn("/srv/tp-gpu/datasets", out)
        self.assertIn(sha(b"readme") + "  README.txt", out)     # no official checksum: shown to the administrator
        dest = self.imported()
        self.assertEqual((dest/"set/a.txt").read_text(), "alpha")
        self.assertEqual((dest/"z/b.txt").read_text(), "beta")
        self.assertEqual((dest/"README.txt").read_text(), "readme")
        # Archive members cannot leave the extracted content; links out of it are not imported.
        for name in ("abs.txt", "zevil.txt", "zabs.txt"):
            self.assertTrue((dest/name).is_file(), name)
        stage = self.stage/"demo"
        self.assertEqual(sorted(p.name for p in self.stage.iterdir()), ["demo"])
        self.assertEqual(sorted(p.name for p in stage.iterdir()),
                         ["content", "content.done", "content.sha256", "download", "partial", "source.txt"])
        # The file list is published with the data: what the manuals' command prints, and its SHA-256 is the digest.
        listing = self.listed().read_text()
        self.assertEqual(listing, tree_list(dest))
        self.assertEqual(listing, sp.run(["sh", "-c", MANUAL, "sh", dest], capture_output=True, text=True,
                                         check=True).stdout)
        self.assertIn("./set/a.txt", listing)
        self.assertNotIn("inner", listing)                     # only regular files
        self.assertIn(f"摘要值：{sha(listing.encode())}", out)
        self.assertIn(f"tp data --verify demo", out)
        self.assertIn(f"/data/.tp-manifest/demo.sha256（{listing.count(chr(10))} 個檔案）", out)
        source = self.listed(suffix=".source").read_text()
        self.assertIn(f"{sha(f['set.tar.gz'])}  set.tar.gz  {self.url}set.tar.gz  （和官方校驗值相符）", source)
        self.assertIn(f"{sha(f['set.zip'])}  set.zip  {self.url}moved/set.zip  （和官方校驗值相符）", source)
        self.assertIn(f"{sha(b'readme')}  README.txt  {self.url}README.txt  （沒有官方校驗值", source)
        self.assertIn("壓縮檔：已解開", source)
        manifests = self.listed().parent
        self.assertEqual(stat.S_IMODE(manifests.stat().st_mode), 0o755)
        self.assertEqual(sorted(p.name for p in manifests.iterdir()), ["demo.sha256", "demo.source"])
        for path in manifests.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644, path)
        self.assertEqual(os.readlink(dest/"set/inner"), "a.txt")
        self.assertFalse(os.path.lexists(dest/"set/out"))
        self.assertFalse((dest/"set.tar.gz").exists())
        # Readable by every container, writable by no one else.
        for path in [dest, *dest.rglob("*")]:
            if path.is_symlink():
                continue
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode & 0o444, 0o444, path)
            self.assertFalse(mode & 0o022, path)
            if path.is_dir():
                self.assertEqual(mode & 0o111, 0o111, path)
        # Staged in a directory only root can read, then renamed: nothing is left there.
        incoming = self.vm/"srv/tp-gpu/datasets/.tp-incoming"
        self.assertEqual(stat.S_IMODE(incoming.stat().st_mode), 0o700)
        self.assertEqual(list(incoming.iterdir()), [])
        # Again: nothing is downloaded twice, and an existing import is never overwritten or merged.
        self.server.seen.clear()
        out = self.admin(script, code=1)
        self.assertEqual(self.server.seen, [])
        self.assertIn("VM 上已經有", out)
        self.assertIn("demo-2", out)
        self.assertNotIn("要匯入嗎", out)
        self.assertEqual((dest/"set/a.txt").read_text(), "alpha")
        self.assertEqual(self.listed().read_text(), listing)
        self.assertEqual(self.listed(suffix=".source").read_text(), source)

    def test_archive_cannot_write_outside(self):
        # GNU tar refuses members with .. and does not write through a link it just extracted.
        for n, members in enumerate(([("ok.txt", b"ok"), ("../evil.txt", b"x")],
                                     [("esc", ("link", "../../..")), ("esc/pwned.txt", b"x")],
                                     [("abs", ("link", str(self.base))), ("abs/pwned.txt", b"x")])):
            with self.subTest(members=members):
                name = f"m{n}"
                self.server.files[name + ".tar.gz"] = tar_bytes(members)
                script = self.generate("--extract", name, self.url + name + ".tar.gz", "-")
                self.assertIn("解不開", self.admin(script, code=1))
                self.assertFalse(self.imported(name=name).exists())
                found = [p for p in self.base.rglob("*") if p.name in ("evil.txt", "pwned.txt")]
                self.assertEqual(found, [])

    def test_links_out_are_removed_before_the_next_file(self):
        # Python's zipfile (and GNU tar without the CVE-2025-45582 fix) writes through a link an earlier archive left.
        outside = self.base/"outside"
        outside.mkdir()
        f = self.server.files
        f["one.tar.gz"] = tar_bytes([("x", ("link", str(outside))), ("up", ("link", "sub/../..")),
                                     ("data.csv", ("link", "sub/data.csv")), ("sub/data.csv", b"archive"),
                                     ("sub/keep", ("link", "data.csv"))])
        f["two.zip"] = zip_bytes([("x/pwned.txt", b"x"), ("up/pwned.txt", b"x")])
        f["data.csv"] = b"list"
        script = self.generate("--extract", "links", self.url + "one.tar.gz", "-", self.url + "two.zip", "-",
                               self.url + "data.csv", "-")
        out = self.admin(script)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIn("已刪除 one.tar.gz 裡 2 個指到外面", out)
        content, dest = self.stage/"links/content", self.imported(name="links")
        self.assertEqual(sorted(self.base.rglob("pwned.txt")),
                         sorted(d/s/"pwned.txt" for d in (content, dest) for s in ("x", "up")))
        self.assertFalse((dest/"x").is_symlink())
        # A plain file from the list replaces an extracted link of the same name, not what it points to.
        self.assertFalse((dest/"data.csv").is_symlink())
        self.assertEqual((dest/"data.csv").read_bytes(), b"list")
        self.assertEqual((dest/"sub/data.csv").read_bytes(), b"archive")
        self.assertEqual(os.readlink(dest/"sub/keep"), "data.csv")

    def test_configured_directory_answer_no_and_space(self):
        self.registry({"data": "/srv/tp-gpu/approved/", "users": []})
        self.server.files["v.bin"] = b"v" * 1000
        script = self.generate("vset", self.url + "v.bin", sha(self.server.files["v.bin"]))
        out = self.admin(script, answer="", code=1)
        self.assertIn("沒有匯入", out)
        self.assertIn("/srv/tp-gpu/approved/vset", out)
        self.assertFalse(self.imported("approved", "vset").exists())
        out = self.admin(script)
        self.assertEqual(self.imported("approved", "vset").joinpath("v.bin").read_bytes(), b"v" * 1000)
        self.assertNotIn("設定核准給容器的資料目錄", out)
        self.assertEqual(self.listed("approved", "vset").read_text(), f"{sha(b'v' * 1000)}  ./v.bin\n")
        self.assertIn("照原樣匯入", self.listed("approved", "vset", ".source").read_text())
        # Not enough room on the VM (checked before asking), so nothing more is copied.
        script.unlink()
        self.server.files["w.bin"] = b"w"
        script = self.generate("wset", self.url + "w.bin", "-", reserve_kb=2**50)
        self.assertIn("VM 的磁碟不夠", self.admin(script, code=1))
        self.assertFalse(self.imported("approved", "wset").exists())

    def test_checksum_mismatch_and_resume(self):
        data = os.urandom(200000)
        self.server.files["big.bin"] = data
        script = self.generate("bad", self.url + "big.bin", sha(b"other"))
        out = self.admin(script, code=1)
        self.assertIn("SHA-256 不符", out)
        stage = self.stage/"bad"
        self.assertTrue((stage/"partial/big.bin.bad").exists())
        self.assertFalse((stage/"download/big.bin").exists())
        self.assertFalse(self.imported(name="bad").exists())
        self.assertFalse(self.trace.exists())             # the VM was never contacted
        # An interrupted download continues from where it stopped.
        script = self.generate("good", self.url + "big.bin", sha(data))
        part = self.stage/"good/partial"
        part.mkdir(parents=True)
        (part/"big.bin").write_bytes(data[:50000])
        self.server.seen.clear()
        self.admin(script)
        self.assertEqual(self.server.seen, [("/big.bin", "bytes=50000-")])
        self.assertEqual(self.imported(name="good").joinpath("big.bin").read_bytes(), data)

    def test_interrupted_import_resumes_and_is_never_visible(self):
        self.server.files["r.bin"] = b"r" * 5000
        script = self.generate("res", self.url + "r.bin", sha(self.server.files["r.bin"]))
        incoming = self.vm/"srv/tp-gpu/datasets/.tp-incoming"
        # A transfer that fails leaves nothing under /data/res.
        incoming.mkdir(parents=True)
        (incoming/"res").write_text("not a directory")
        out = self.admin(script, code=1)
        self.assertIn("上次沒有完成", out)
        self.assertIn("匯入中斷", out)
        self.assertFalse(os.path.lexists(self.imported(name="res")))
        # An interrupted earlier import: continued, and only this import's files are published.
        (incoming/"res").unlink()
        (incoming/"res").mkdir()
        (incoming/"res/r.bin").write_bytes(b"r" * 100)
        (incoming/"res/old-version.bin").write_bytes(b"old")
        out = self.admin(script, answer="n", code=1)
        self.assertIn("沒有匯入", out)
        self.assertIn(".tp-incoming/res", out)
        self.assertFalse(os.path.lexists(self.imported(name="res")))
        out = self.admin(script)
        self.assertIn("上次沒有完成", out)
        dest = self.imported(name="res")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["r.bin"])
        self.assertEqual((dest/"r.bin").read_bytes(), b"r" * 5000)
        self.assertFalse(os.path.lexists(incoming/"res"))
        # The list is computed again from what was published, not from the earlier attempt.
        self.assertEqual(self.listed(name="res").read_text(), f"{sha(b'r' * 5000)}  ./r.bin\n")
        self.assertEqual(list(incoming.iterdir()), [])

    def test_stale_file_in_an_interrupted_import_is_not_published(self):
        # rsync skips a file with the same size and time. The lists computed here and on the VM then differ.
        data = b"new-content-0123"
        self.server.files["s.bin"] = data
        script = self.generate("stale", self.url + "s.bin", sha(data))
        self.admin(script, answer="n", code=1)              # downloaded and prepared, not imported
        content = self.stage/"stale/content/s.bin"
        staged = self.vm/"srv/tp-gpu/datasets/.tp-incoming/stale"
        staged.mkdir()
        old = staged/"s.bin"
        old.write_bytes(b"old-content-9876")
        self.assertEqual(old.stat().st_size, content.stat().st_size)
        os.utime(old, ns=(content.stat().st_atime_ns, content.stat().st_mtime_ns))
        out = self.admin(script, code=1)
        self.assertIn("不一致，沒有發佈", out)
        self.assertIn("sudo rm -rf '/srv/tp-gpu/datasets/.tp-incoming/stale'", out)
        self.assertFalse(os.path.lexists(self.imported(name="stale")))
        self.assertFalse(self.listed(name="stale").exists())
        self.assertFalse((self.stage/"stale/content.sha256").exists())     # computed again next time
        shutil.rmtree(staged)
        out = self.admin(script)
        self.assertEqual((self.imported(name="stale")/"s.bin").read_bytes(), data)
        self.assertIn(f"摘要值：{sha(f'{sha(data)}  ./s.bin{chr(10)}'.encode())}", out)

    def test_nothing_to_import(self):
        # An archive with only a link out of it: refused before the VM is contacted.
        self.server.files["empty.tar.gz"] = tar_bytes([("out", ("link", "/etc"))])
        script = self.generate("--extract", "empty", self.url + "empty.tar.gz", "-")
        self.assertIn("裡沒有檔案，沒有匯入", self.admin(script, code=1))
        self.assertFalse(self.trace.exists())

    def test_name_taken_while_importing(self):
        # Someone else publishes the same name during the transfer: nothing is overwritten or merged.
        sudo = self.bin/"sudo"
        sudo.write_text('#!/bin/sh\nif [ "$1 $2" = "$RACE_AT" ]; then mkdir -p "$RACE_DIR" && echo other > "$RACE_DIR/x"; fi\n'
                        'exec "$@"\n')
        self.server.files["t.bin"] = b"t"
        for at, line in (("chmod -R", "VM 上已經有"), ("mv -T", "或無法把")):
            with self.subTest(at=at):
                name = "race" + at[-1]
                script = self.generate(name, self.url + "t.bin", sha(b"t"))
                dest = self.imported(name=name)
                self.env.update(RACE_AT=at, RACE_DIR=str(dest))
                out = self.admin(script, code=1)
                self.assertIn(line, out)
                self.assertEqual(sorted(p.name for p in dest.iterdir()), ["x"])
                self.assertEqual((dest/"x").read_text(), "other\n")
                staged = self.vm/"srv/tp-gpu/datasets/.tp-incoming"/name
                self.assertEqual((staged/"t.bin").read_bytes(), b"t")
                # The other import's name: no list of this import's files is published for it.
                self.assertFalse(self.listed(name=name).exists())
                self.assertFalse(self.listed(name=name, suffix=".source").exists())

    def test_refusals(self):
        self.server.files["r.txt"] = b"r"
        # A redirect to plain http is not followed.
        script = self.generate("plain", self.url + "to-http/r.txt", "-")
        self.assertIn("下載 r.txt 失敗", self.admin(script, code=1))
        self.assertFalse(self.imported(name="plain").exists())
        # Wrong or missing arguments, a VM data setting outside /srv/tp-gpu, not on the GPU server.
        script = self.generate("ok", self.url + "r.txt", sha(b"r"))
        r = sp.run(["/bin/sh", str(script)], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        self.assertIn("用法", r.stderr)
        self.registry({"data": "/etc", "users": []})
        self.assertIn("資料目錄設定不正確", self.admin(script, code=1))
        self.registry({"data": "", "users": []})
        self.images.rmdir()
        self.assertIn("請在 GPU 伺服器上執行", self.admin(script, code=1))
        self.assertFalse(self.imported(name="ok").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
