#!/usr/bin/env python3
"""tp-gpu 指定資料夾：把同事的工作資料夾在 VM 上再掛一次，給 GPU 管理員（tpadmin）讀寫

  /srv/tp-gpu/userN/workspace（容器的 /workspace）→ /srv/tp-gpu/export/userN

用 Linux 的 ID 對應掛載（idmapped mount）：磁碟上屬於同事 UID 的檔案，從指定資料夾看屬於 tpadmin；
tpadmin 在這裡新建的檔案，存到磁碟上屬於同事的 UID。掛載選項 nosymfollow、noexec、nosuid、nodev：
不跟隨符號連結、不能直接執行。兩個入口是磁碟上的同一份檔案，沒有複製；容器的設定和掛載都不變。

以 root 執行：
  python3 -I tp-gpu-export.py mount N     掛上（tp-gpu-export@N.service 啟動時；VM 選單「開啟」）
  python3 -I tp-gpu-export.py umount N    卸載（tp-gpu-export@N.service 停止時；VM 選單「關閉」）
  sudo python3 -I tp-gpu-export.py check  在暫存資料夾試一次，確認這台 VM 支援；不碰同事的檔案
只有 /srv/tp-gpu/users.json 裡登記、而且開啟了指定資料夾（"export": true）的同事才會掛上。
只用 Python 標準函式庫，和 util-linux 的 mount、umount（2.39 起支援 X-mount.idmap）。
"""
import errno
import grp
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = "/srv/tp-gpu"
REGISTRY = ROOT + "/users.json"
EXPORT = ROOT + "/export"           # 只有 tpadmin 能進入（700）；底下每位同事一個掛載點 userN
OWNER = "tpadmin"                   # GPU 管理員：VM 上唯一能登入的帳號
OPTIONS = ("nosymfollow", "noexec", "nosuid", "nodev")
MOUNT = "/usr/bin/mount"
UMOUNT = "/usr/bin/umount"
MOUNTINFO = "/proc/self/mountinfo"
CHECK_PREFIX = ".tp-export-check-"  # check 的暫存資料夾（ROOT 底下，和工作資料夾在同一個檔案系統）
USAGE = "用法：python3 -I tp-gpu-export.py mount N | umount N | check（以 root 執行）"


class Fail(Exception):
    pass


def run(cmd):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


def said(r):
    return (r.stderr or r.stdout or "").strip() or f"結束碼 {r.returncode}"


def unescape(s):
    """mountinfo 把空白、tab、換行和反斜線寫成 \\040 這類八進位。"""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def mounts():
    """/proc/self/mountinfo 的每一行：{point, root, opts, fstype, source}。同一個掛載點，後面的蓋在前面的上面。"""
    out = []
    with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as f:
        for line in f:
            p = line.split()
            if len(p) < 7 or "-" not in p[6:]:
                continue
            sep = p.index("-", 6)
            out.append({"root": unescape(p[3]), "point": unescape(p[4]), "opts": p[5].split(","),
                        "fstype": p[sep + 1] if len(p) > sep + 1 else "?",
                        "source": unescape(p[sep + 2]) if len(p) > sep + 2 else "?"})
    return out


def mounted_at(point):
    """掛在 point 的最上面一層，沒有就是 None。"""
    found = [m for m in mounts() if m["point"] == point]
    return found[-1] if found else None


def under(path):
    """掛在 path 或它底下的。"""
    return [m for m in mounts() if m["point"] == path or m["point"].startswith(path.rstrip("/") + "/")]


def idmap_specs(disk, shown):
    """X-mount.idmap 的兩種寫法（UID、GID 各一項「u:ID:ID:數量」，以空白分開）。
    先試磁碟上的 ID 在前、從掛載看到的 ID 在後：mount 把「u:A:B:數量」原樣寫成 uid_map 的「A B 數量」，
    核心把磁碟上屬於 A 的檔案顯示成 B（mount(8) 的說明容易讀成相反）。為了不依賴這一點，掛上後核對擁有者，
    不對就卸載、換另一種再試。寫法不對時檔案顯示為 65534、寫入會失敗，不會改到任何檔案。"""
    (du, dg), (su, sg) = disk, shown
    return [f"u:{du}:{su}:1 g:{dg}:{sg}:1", f"u:{su}:{du}:1 g:{sg}:{dg}:1"]


def problem(src, dst, shown):
    """掛上以後核對：掛載選項、掛的是 src、從 dst 看擁有者是 shown。回傳問題，空字串表示正確。"""
    m = mounted_at(dst)
    if not m:
        return "/proc/self/mountinfo 裡找不到這個掛載"
    missing = [o for o in OPTIONS if o not in m["opts"]]
    if missing:
        return "缺少掛載選項 " + ",".join(missing)
    a, b = os.stat(src), os.stat(dst)
    if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
        return f"{dst} 掛的不是 {src}"
    if (b.st_uid, b.st_gid) != tuple(shown):
        return f"從 {dst} 看擁有者是 {b.st_uid}:{b.st_gid}，應該是 {shown[0]}:{shown[1]}"
    return ""


def detach(dst):
    """卸載 dst 上所有的掛載。回傳錯誤訊息，空字串表示已經沒有掛載。"""
    for _ in range(8):
        if not mounted_at(dst):
            return ""
        r = run([UMOUNT, dst])
        if r.returncode:
            return said(r)
    return "" if not mounted_at(dst) else "卸載了幾次都還在"


def attach(src, dst, disk, shown):
    """把 src 以 ID 對應掛到 dst（dst 上原本沒有掛載）並核對。回傳 (用的寫法, 試過不行的)；
    都不行就 Fail，不留下掛載。"""
    tried = []
    for spec in idmap_specs(disk, shown):
        r = run([MOUNT, "--bind", "-o", f"X-mount.idmap={spec}," + ",".join(OPTIONS), src, dst])
        p = said(r) if r.returncode else problem(src, dst, shown)
        if not p:
            return spec, tried
        tried.append(f"X-mount.idmap={spec}：{p}")
        err = detach(dst)           # mount 失敗也可能留下沒有套用選項的掛載
        if err:
            raise Fail(f"{dst} 掛上的不對，卸載也失敗：{err}")
    raise Fail("掛不上：\n  " + "\n  ".join(tried))


def owner():
    try:
        pw = pwd.getpwnam(OWNER)
    except KeyError:
        raise Fail(f"這台沒有 {OWNER} 帳號") from None
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        raise Fail(f"{OWNER} 不能是 root")
    return pw.pw_uid, pw.pw_gid


def real_dir(path):
    """path 要是資料夾，它和路徑上的每一層都不能是符號連結。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Fail(f"找不到 {path}") from None
    if not stat.S_ISDIR(st.st_mode) or os.path.realpath(path) != path:
        raise Fail(f"{path} 要是資料夾（它和上層都不能是符號連結）")
    return st


def colleague(n):
    """users.json 裡的 userN：要在用、開啟了指定資料夾。"""
    try:
        with open(REGISTRY, encoding="utf-8") as f:
            reg = json.load(f)
    except (OSError, ValueError) as e:
        raise Fail(f"讀不到 {REGISTRY}：{e}") from None
    u = next((x for x in reg.get("users", []) if x.get("n") == n), None)
    if not u or not u.get("active"):
        raise Fail(f"{REGISTRY} 裡沒有 user{n}，或已經移除")
    if not u.get("export"):
        raise Fail(f"user{n}（{u.get('name')}）沒有開啟指定資料夾：要開啟請用 VM 選單")
    uid = u.get("uid")
    if not isinstance(uid, int) or isinstance(uid, bool) or uid < 1000 or uid == 65534:
        raise Fail(f"user{n} 登記的 UID 不對：{uid!r}")
    return u


def export_root(own):
    """EXPORT 屬於 tpadmin、權限 700（只有 tpadmin 能進入）；沒有就建立，擁有者或權限不對就改回來。"""
    if not os.path.lexists(EXPORT):
        os.mkdir(EXPORT, 0o700)
    st = real_dir(EXPORT)
    if (st.st_uid, st.st_gid) != own:
        os.chown(EXPORT, *own)
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(EXPORT, 0o700)


def cmd_mount(n):
    u = colleague(n)
    own = owner()
    src, dst = f"{ROOT}/user{n}/workspace", f"{EXPORT}/user{n}"
    real_dir(ROOT)
    st = real_dir(src)
    if (st.st_uid, st.st_gid) != (u["uid"], u["uid"]):
        raise Fail(f"{src} 的擁有者是 {st.st_uid}:{st.st_gid}，登記的是 {u['uid']}:{u['uid']}")
    export_root(own)
    if not os.path.lexists(dst):
        os.mkdir(dst)               # root 的空資料夾：沒掛上時 tpadmin 寫不進去，一看就知道
        os.chmod(dst, 0o755)
    real_dir(dst)
    if mounted_at(dst):
        if not problem(src, dst, own):
            print(f"已經掛著：{dst}")
            return
        err = detach(dst)
        if err:
            raise Fail(f"{dst} 掛著的不對，卸載失敗：{err}")
    if os.listdir(dst):
        raise Fail(f"{dst} 裡有檔案（沒掛上時應該是空的）：請先移走，再開啟一次")
    spec, _ = attach(src, dst, (u["uid"], u["uid"]), own)
    print(f"已掛上 {dst}（{u.get('name')} 的 /workspace；X-mount.idmap={spec}）")


def cmd_umount(n):
    dst = f"{EXPORT}/user{n}"
    err = detach(dst)
    if err:
        raise Fail(f"卸載 {dst} 失敗：{err}\n還有程式在用這個資料夾時會這樣（例如終端機停在裡面）：離開以後再關閉一次")
    try:
        os.rmdir(dst)               # 只刪空的掛載點；開啟時再建立
    except OSError:
        pass
    print(f"已卸載 {dst}")


# ---- check：在暫存資料夾試一次 ----

def as_user(ids, fn, *args):
    """在子行程以 ids（UID, GID，沒有其他群組）的身分執行 fn(*args)，回傳它的結果（要能轉成 JSON）。"""
    sys.stdout.flush()
    sys.stderr.flush()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(r)
            try:
                os.setgroups([])
                os.setgid(ids[1])
                os.setuid(ids[0])
                data = {"result": fn(*args)}
            except BaseException as e:
                data = {"error": repr(e)}
            with os.fdopen(w, "w", encoding="utf-8") as f:
                json.dump(data, f)
        finally:
            os._exit(0)
    os.close(w)
    with os.fdopen(r, encoding="utf-8") as f:
        text = f.read()
    os.waitpid(pid, 0)
    try:
        data = json.loads(text) if text else {"error": "子行程沒有回應"}
    except ValueError:
        data = {"error": "子行程的回應不完整"}
    if "error" in data:
        raise Fail(f"以 UID {ids[0]} 試的時候出錯：{data['error']}")
    return data["result"]


def attempt(fn):
    try:
        return ["ok", fn()]
    except OSError as e:
        return [errno.errorcode.get(e.errno, str(e.errno)), str(e)]


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write(path, text, mode="x"):
    with open(path, mode, encoding="utf-8") as f:
        f.write(text)
    return True


def probe_owner(t):
    """以 tpadmin 的身分：原來的路徑讀不到；經指定資料夾讀寫、新建、改名、刪除；連結不跟隨；不能直接執行。"""
    src, e = f"{t}/src", f"{t}/exp/user"

    def change():
        write(f"{e}/proj/outputs/b.txt", "from vm\n")
        os.mkdir(f"{e}/proj/outputs/sub")
        os.rename(f"{e}/proj/outputs/b.txt", f"{e}/proj/outputs/sub/b.txt")
        write(f"{e}/proj/outputs/tmp.txt", "")
        os.unlink(f"{e}/proj/outputs/tmp.txt")
        return True
    return {
        "direct": attempt(lambda: read(f"{src}/proj/outputs/a.txt")),
        "read": attempt(lambda: read(f"{e}/proj/outputs/a.txt")),
        "append": attempt(lambda: write(f"{e}/proj/outputs/a.txt", "vm\n", "a")),
        "change": attempt(change),
        "link": attempt(lambda: read(f"{e}/link")),
        "dirlink": attempt(lambda: read(f"{e}/dirlink/secret")),
        "readlink": attempt(lambda: os.readlink(f"{e}/link")),
        "exec": attempt(lambda: subprocess.run([f"{e}/proj/run.sh"], capture_output=True, timeout=10).returncode),
    }


def probe_container(t):
    """以同事（容器）的 UID：能修改 tpadmin 經指定資料夾新建的檔案。"""
    return {"modify": attempt(lambda: write(f"{t}/src/proj/outputs/sub/b.txt", "from container\n", "a"))}


def unused_id():
    """試用的 UID/GID：同事的範圍（61001 起）以外、這台沒有帳號和群組在用的。"""
    for i in range(60999, 60900, -1):
        try:
            pwd.getpwuid(i)
            continue
        except KeyError:
            pass
        try:
            grp.getgrgid(i)
            continue
        except KeyError:
            return i
    raise Fail("找不到沒有人用的 UID")


def cleanup_old():
    """上次檢查中斷時留下的暫存資料夾：先卸載，確定沒有掛載了才刪除。"""
    for name in sorted(os.listdir(ROOT)):
        d = f"{ROOT}/{name}"
        if not name.startswith(CHECK_PREFIX) or os.path.islink(d) or not os.path.isdir(d):
            continue
        for m in sorted(under(d), key=lambda m: -len(m["point"])):
            detach(m["point"])
        if under(d):
            print(f"！上次檢查留下的 {d} 還掛著，沒有刪除")
            continue
        shutil.rmtree(d)
        print(f"  刪掉上次檢查留下的 {d}")


def fs_of(path):
    best = None
    for m in mounts():
        p = m["point"]
        if (path == p or path.startswith(p.rstrip("/") + "/")) and (best is None or len(p) >= len(best["point"])):
            best = m
    return best or {"source": "?", "fstype": "?"}


def cmd_check():
    print("tp-gpu 指定資料夾：檢查這台 VM 支不支援 ID 對應掛載和 " + "、".join(OPTIONS))
    results = []

    def report(good, text):
        results.append(good)
        print(("✓ " if good else "✗ ") + text)
    try:
        check_steps(report)
    except (Fail, OSError) as e:    # 沒有預料到的錯誤也列成一項：最後一行一定是結論
        report(False, f"檢查沒有做完：{e}")
    if results and all(results):
        print("結論：支援。")
        return 0
    print("結論：不支援或沒有通過（見 ✗ 的項目）：先不要開啟指定資料夾。")
    return 1


def check_steps(report):
    """在 ROOT 底下的暫存資料夾建一個小的工作資料夾，掛上、實際讀寫，再卸載並刪除；每一項結果交給 report。"""
    version = run([MOUNT, "--version"])
    print(f"  核心 {os.uname().release}；{said(version).splitlines()[0]}；Python {sys.version.split()[0]}")
    real_dir(ROOT)
    fs = fs_of(ROOT)
    print(f"  {ROOT} 在 {fs['source']}（{fs['fstype']}）")
    for d in (os.path.dirname(ROOT), ROOT):     # 指定資料夾在 ROOT 底下：tpadmin 要能經過這兩層
        mode = stat.S_IMODE(os.stat(d).st_mode)
        if not mode & 0o001:
            print(f"  ！{d} 的權限是 {mode:o}（腳本建立時是 755）：{OWNER} 可能進不去，下面讀寫的項目會因此不通過")
    own = owner()
    test = unused_id()
    tid = (test, test)
    print(f"  {OWNER} 是 {own[0]}:{own[1]}；試用的同事 UID {test}（暫存資料夾在 {ROOT} 底下，結束時刪除）")
    cleanup_old()
    t = tempfile.mkdtemp(prefix=CHECK_PREFIX, dir=ROOT)
    src, dst = f"{t}/src", f"{t}/exp/user"
    try:
        os.chmod(t, 0o711)          # tpadmin 能經過，不能列出

        def folder(path, mode, ids):
            os.mkdir(path)
            os.chmod(path, mode)
            os.chown(path, *ids)

        def put(path, text, mode, ids):
            write(path, text)
            os.chmod(path, mode)
            os.chown(path, *ids)
        folder(src, 0o750, tid)     # 和工作資料夾相同：同事的 UID、750
        for d in ("proj", "proj/outputs", "proj/data"):
            folder(f"{src}/{d}", 0o755, tid)
        put(f"{src}/proj/outputs/a.txt", "hello\n", 0o644, tid)
        put(f"{src}/proj/run.sh", "#!/bin/sh\necho ran\n", 0o755, tid)
        put(f"{t}/secret", "secret\n", 0o644, (0, 0))
        for name, target in (("link", f"{t}/secret"), ("dirlink", t)):
            os.symlink(target, f"{src}/{name}")
            os.lchown(f"{src}/{name}", *tid)
        folder(f"{t}/exp", 0o700, own)
        folder(dst, 0o755, (0, 0))
        try:
            spec, tried = attach(src, dst, tid, own)
        except Fail as e:
            report(False, str(e))
        else:
            for x in tried:
                print(f"  （先試的不對：{x}）")
            report(True, f"掛得上：mount --bind -o \"X-mount.idmap={spec},{','.join(OPTIONS)}\"")
            opts = (mounted_at(dst) or {"opts": []})["opts"]
            print(f"  掛載選項：{','.join(opts)}" + ("" if "idmapped" in opts else "（沒有標示 idmapped）"))
            a = os.stat(f"{dst}/proj/outputs/a.txt")
            report((a.st_uid, a.st_gid) == own, f"從指定資料夾看，同事的檔案屬於 {OWNER}（{a.st_uid}:{a.st_gid}）")
            try:
                probe(t, tid, own, report)
            except Fail as e:
                report(False, str(e))
    finally:
        err = detach(dst)
        if err or under(t):
            report(False, f"暫存資料夾 {t} 還掛著，沒有刪除（{err or '底下還有掛載'}）。"
                          f"離開這個資料夾後執行 sudo umount {dst}，再 sudo rm -r {t}")
        else:
            shutil.rmtree(t)
            print(f"  已卸載並刪除暫存資料夾 {t}")


def probe(t, tid, own, report):
    """check 掛上以後：以 tpadmin 和同事的身分實際讀寫，核對結果。"""
    src, dst = f"{t}/src", f"{t}/exp/user"
    p = as_user(own, probe_owner, t)
    report(p["direct"][0] == "EACCES", f"{OWNER} 不用 sudo 讀不到原來的路徑，和現在相同（{p['direct'][0]}）")
    report(p["read"] == ["ok", "hello\n"], f"{OWNER} 不用 sudo 經指定資料夾讀得到（{p['read'][0]}）")
    report(p["append"][0] == "ok" and p["change"][0] == "ok",
           f"{OWNER} 能修改、新建、改名、刪除（修改 {p['append'][0]}，其他 {p['change'][0]}）")
    b = os.lstat(f"{src}/proj/outputs/sub/b.txt") if p["change"][0] == "ok" else None
    report(b is not None and (b.st_uid, b.st_gid) == tid,
           f"{OWNER} 新建的檔案，磁碟上屬於同事的 UID（{b.st_uid}:{b.st_gid}）" if b else
           f"{OWNER} 新建的檔案，磁碟上屬於同事的 UID（沒有建立）")
    a = os.lstat(f"{src}/proj/outputs/a.txt")
    report((a.st_uid, a.st_gid) == tid, f"{OWNER} 修改過的檔案，擁有者不變（{a.st_uid}:{a.st_gid}）")
    if b:
        c = as_user(tid, probe_container, t)
        report(c["modify"][0] == "ok", f"容器（同事的 UID）能修改 {OWNER} 新建的檔案（{c['modify'][0]}）")
    report(p["link"][0] == "ELOOP" and p["dirlink"][0] == "ELOOP",
           f"符號連結不會被跟隨（nosymfollow：{p['link'][0]}、{p['dirlink'][0]}）")
    report(p["exec"][0] == "EACCES", f"不能直接執行（noexec：{p['exec'][0]}）")
    print(f"  讀得到連結本身指向哪裡（readlink：{p['readlink'][0]}）")
    r = attempt(lambda: write(f"{dst}/proj/outputs/root.txt", "root\n"))
    if r[0] == "ok":
        os.unlink(f"{src}/proj/outputs/root.txt")
    print(f"  root 經指定資料夾新建檔案：{'可以' if r[0] == 'ok' else '不行（' + r[0] + '）'}"
          "（「放入資料」用原來的路徑寫入，不經過指定資料夾）")


def main(argv):
    args = argv[1:]
    n = int(args[1]) if len(args) == 2 and re.fullmatch(r"[1-9][0-9]{0,3}", args[1]) else None
    if not (args == ["check"] or (n and args[0] in ("mount", "umount"))):
        print(USAGE, file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        print("tp-gpu-export：請以 root 執行（sudo）", file=sys.stderr)
        return 2
    try:
        if args == ["check"]:
            return cmd_check()
        (cmd_mount if args[0] == "mount" else cmd_umount)(n)
        return 0
    except (Fail, OSError) as e:
        print(f"tp-gpu-export：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("tp-gpu-export：已中斷", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv))
