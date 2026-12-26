#!/usr/bin/env python3
"""跳板機「移除同事」的現場驗收：在真的跳板機和 Claude Code 伺服器上核對移除的結果。

只讀取狀態，不改任何設定；移除由跳板機的管理員照平常的方式做（claude-side.py 的選單 3）。
先準備兩位測試用的同事：GONE 是要移除的，STAY 是留下的（不要拿正在工作的同事來試）。

1. Claude Code 伺服器，GONE 和 STAY 各自的帳號，各開一個視窗（不要加 sudo），整個過程都留著：
     python3 -I removal_onsite.py hold
2. 跳板機，管理員開一個視窗，整個過程都留著：
     sudo python3 -I removal_onsite.py before GONE STAY
3. 跳板機，另一個視窗：sudo python3 -I claude-side.py jump，選 3 移除 GONE。
4. 跳板機，回到第 2 步的視窗：
     sudo python3 -I removal_onsite.py after GONE STAY
5. Claude Code 伺服器：GONE 的視窗要顯示連線已經中斷，STAY 的還在繼續。再各自開一條新的連線：
     GONE 的帳號  python3 -I removal_onsite.py try no
     STAY 的帳號  python3 -I removal_onsite.py try yes
6. 重新開機跳板機（會中斷所有人的連線，先約好時間），開好以後：
     sudo python3 -I removal_onsite.py rebooted GONE STAY
   再做一次第 5 步的 try no、try yes。

每一項印「通過」或「不符」；有任何一項不符，或核對不了，結束碼是 1。
"""
import base64
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time

STATE, SAVED = "/var/lib/tp-gpu-setup/jump.json", "/root/tp-removal-check.json"
KEYS, ENTRY_DIR = "/etc/ssh/tp-relay/authorized_keys", "/etc/tp-entry"
FAILED = []


def check(what, good, detail=""):
    print(("通過  " if good else "不符  ") + what + (f"（{detail}）" if detail and not good else ""), flush=True)
    if not good:
        FAILED.append(what)


def out(*cmd):
    """指令的輸出；指令失敗就停下來：沒有查到的事不能算通過。"""
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)      # 程式的名稱可能是切斷的中文
    if r.returncode:
        sys.exit(f"不符  核對不了：{' '.join(cmd)} 結束碼 {r.returncode} {r.stderr.strip()}")
    return r.stdout


def started(pid):
    """程式的開始時間（和 PID 一起認出是不是同一個程式）；已經結束的話是 None。"""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except OSError:
        return None


def alive(saved):
    return {pid for pid, t in saved.items() if started(pid) == t}


def unit(name):
    """systemd 記的狀態。少了哪一項就停下來，不能當成 0。程式的那三項只問 service：轉送的程式在那裡，socket 沒有自己的程式。"""
    want = ["ActiveState", "UnitFileState"] + ["MainPID", "TasksCurrent", "ControlGroup"] * name.endswith(".service")
    u = dict(x.split("=", 1) for x in out("systemctl", "show", "-p", ",".join(want), name).splitlines() if "=" in x)
    if lost := [x for x in want if x not in u]:
        sys.exit(f"不符  核對不了：systemctl show {name} 的回答少了 {'、'.join(lost)}")
    return u


def linked(port):
    """現在連著 127.0.0.1:<port> 的登入程式（以 tp-relay 執行的 sshd）。"""
    rows = [x.split() for x in out("ss", "-Htnp", "state", "established").splitlines()]
    return {p for x in rows if x[3] == f"127.0.0.1:{port}" for p in re.findall(r"pid=(\d+)", x[-1])}


def logged_in_with(blob):
    """這台現在有哪些 tp-relay 的登入，用的是這把金鑰：{上一層的 PID}。照 sshd 記在 journal 的指紋找，還沒有登入完的也算。"""
    print_ = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(blob)).digest()).decode().rstrip("=")
    said = {}
    for line in out("journalctl", "-b", "_UID=0", "-o", "json", "--output-fields=_PID,MESSAGE", "--no-pager").splitlines():
        d = json.loads(line)
        m = re.match(r"Accepted publickey for tp-relay from (\S+) port (\d+) ssh2: \S+ (SHA256:\S+)", str(d.get("MESSAGE")))
        if m and m[3] == print_:
            said[f"{m[1]}:{m[2]}"] = d["_PID"]
    rows = [x.split() for x in out("ss", "-Htnp", "state", "established").splitlines()]
    return {pid for x in rows if (pid := said.get(x[3].replace("[::ffff:", "").replace("]", ""))) and f"pid={pid}," in x[-1]}


def refused(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    except ConnectionRefusedError:
        return True
    except OSError:
        pass
    return False


def of(account):
    """帳號的 sshd 程式：{PID: 開始時間}。"""
    r = subprocess.run(["ps", "-o", "pid=,comm=", "-u", account], capture_output=True, text=True)
    return {x.split()[0]: started(x.split()[0]) for x in r.stdout.splitlines() if x.split()[1].startswith("sshd")}


def my_login():
    """這個視窗自己的 SSH 連線（管理員登入這台的那一條）；在主控臺執行時是空的。"""
    pid = str(os.getppid())
    while pid not in ("0", "1"):
        with open(f"/proc/{pid}/stat") as f:
            text = f.read()
        if text[text.index("(") + 1:text.rindex(")")].startswith("sshd"):
            return {pid: started(pid)}
        pid = text.rsplit(")", 1)[1].split()[1]
    return {}


def boot():
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def key_lines():
    with open(KEYS) as f:
        return [x.split() for x in f if x.strip() and not x.startswith("#")]


def before(gone, stay):
    with open(STATE) as f:
        users = json.load(f)["users"]
    now = {"boot": boot(), "direct": of("tp-direct"), "admin": my_login()}
    for who, name in (("gone", gone), ("stay", stay)):
        u = users.get(name, {})
        if not u.get("entry"):
            sys.exit(f"不符  這台沒有開通 {name}")
        port, blob = u["entry"], u["key"].split()[1]
        now[who] = {"name": name, "port": port, "key": blob, "logins": {p: started(p) for p in linked(port)}}
        check(f"{name} 登記在 tp-relay，入口 127.0.0.1:{port} 開著", any(blob in x for x in key_lines())
              and unit(f"tp-entry@{port}.socket")["ActiveState"] == "active")
        check(f"{name} 現在連著（那個帳號的 hold 正在執行）", now[who]["logins"] and logged_in_with(blob))
    now["stay"]["service"] = unit(f"tp-entry@{now['stay']['port']}.service")["MainPID"]
    check("直連連著", now["direct"])
    if not now["admin"]:
        print("提醒  這個視窗不是 SSH 登入的：之後不會核對管理員的連線有沒有受影響")
    fd = os.open(SAVED, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(now, f)
    if not FAILED:
        print(f"記下來了。現在用 claude-side.py 移除 {gone}，再執行 after")


def after(gone, stay, rebooted):
    try:
        with open(SAVED) as f:
            old = json.load(f)
    except FileNotFoundError:
        sys.exit("不符  要先在移除以前執行 before")
    a, b, port = old["gone"], old["stay"], old["gone"]["port"]
    if (a["name"], b["name"]) != (gone, stay):
        sys.exit(f"不符  before 記的是 {a['name']} 和 {b['name']}")
    with open(STATE) as f:
        users = json.load(f)["users"]
    check("這台重新開機過" if rebooted else "這台沒有重新開機", (boot() != old["boot"]) == rebooted)
    check(f"新連線的授權：tp-relay 的清單裡沒有 {gone} 的金鑰", not any(a["key"] in x or f"tp:{gone}" in x for x in key_lines()))
    for name in (f"tp-entry@{port}.socket", f"tp-entry@{port}.service"):
        u = unit(name)
        none_left = name.endswith(".socket") or u["MainPID"] == "0" and (
            u["TasksCurrent"] == "0" or u["TasksCurrent"] == "[not set]" and not u["ControlGroup"])     # 沒有在計數時，看它的 cgroup 還在不在
        check(f"個人入口：{name} 停了，開機時不會啟動", u["ActiveState"] in ("inactive", "failed") and none_left
              and not u["UnitFileState"].startswith("enabled"), str(u))
    check(f"個人入口：127.0.0.1:{port} 拒絕連線", refused(port))
    check(f"已有的連線：{gone} 原來的登入都結束了，沒有人連著他的入口", not alive(a["logins"]) and not linked(port))
    check(f"已有的連線：沒有任何登入用的是 {gone} 的金鑰", not (left := logged_in_with(a["key"])), f"還有 PID {'、'.join(sorted(left))}")
    check("使用者設定：記錄、入口設定和通道金鑰都清理了", gone not in users
          and not any(os.path.lexists(p) for p in (f"{ENTRY_DIR}/{port}.env", f"/etc/tp-tunnel/keys/{gone}")))
    check(f"{stay} 的授權、記錄和入口都在", any(b["key"] in x for x in key_lines()) and stay in users
          and unit(f"tp-entry@{b['port']}.socket")["ActiveState"] == "active")
    if rebooted:
        check("直連自己連回來了", of("tp-direct"), "GPU 伺服器會自己重試；等一分鐘再執行一次")
        return
    check(f"{stay} 原來的連線沒有斷，入口也沒有重新啟動", alive(b["logins"]) == set(b["logins"]) == linked(b["port"]) & set(b["logins"])
          and unit(f"tp-entry@{b['port']}.service")["MainPID"] == b["service"])
    check("直連沒有斷過", alive(old["direct"]) == set(old["direct"]))
    if old["admin"]:
        check("管理員的連線沒有斷過", alive(old["admin"]) == set(old["admin"]))


def hold():
    """一直開著一條連線，容器每秒回一次時間。"""
    def stop(*_):
        raise KeyboardInterrupt
    for s in (signal.SIGTERM, signal.SIGINT):       # 放在背景執行時，Ctrl-C 的訊號預設會被忽略
        signal.signal(s, stop)
    p = subprocess.Popen(["ssh", "-o", "BatchMode=yes", "tp-gpu", "while :; do date +%s; sleep 1; done"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, text=True)
    n, last, worst = 0, None, 0
    try:
        for _ in p.stdout:
            now = time.monotonic()          # 不用牆上的時鐘：校時往前跳的時候，會看成斷了很久
            n, worst, last = n + 1, max(worst, now - (last or now)), now
            if n % 10 == 1:
                print(f"{time.strftime('%H:%M:%S')} 連著，已經收到 {n} 次，最久隔 {worst:.0f} 秒", flush=True)
        print(f"{time.strftime('%H:%M:%S')} 連線已經中斷（收到 {n} 次）" if n else "沒有連上", flush=True)
        return 3
    except KeyboardInterrupt:
        p.terminate()
        print(f"\n{time.strftime('%H:%M:%S')} 結束：一直連著，收到 {n} 次，最久隔 {worst:.0f} 秒", flush=True)
        check("連線沒有中斷", n and worst < 10)


def try_new(want):
    """另外開一條全新的連線（不用已經開著的），看是連得上，還是被跳板機拒絕。"""
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none", "tp-gpu", "echo tp-ok"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    said = r.stderr.strip().splitlines()
    if want == "yes":
        check("新的連線連得上", r.returncode == 0 and "tp-ok" in r.stdout, " / ".join(said[-3:]))
    else:           # 只有跳板機明確拒絕這把金鑰才算（tp-relay 只給試一次，所以說的是試太多次）；逾時、網路不通和容器的訊息都不算
        check("新的連線被跳板機拒絕", r.returncode and any(re.search(
            r"tp-relay@\S+: Permission denied|disconnect from [0-9.]+ port [0-9]+:2: Too many authentication failures", x) for x in said),
              "連上了" if r.returncode == 0 else " / ".join(said[-3:]))


def main(args):
    if args == ["hold"]:
        return hold() or bool(FAILED)
    if args in (["try", "yes"], ["try", "no"]):
        try_new(args[1])
    elif len(args) == 3 and args[0] in ("before", "after", "rebooted") and args[1] != args[2]:
        if os.getuid():
            sys.exit("這一步要在跳板機上用 sudo 執行")
        before(*args[1:]) if args[0] == "before" else after(*args[1:], args[0] == "rebooted")
    else:
        print(__doc__)
        return 2
    print("有不符的項目" if FAILED else "都通過")
    return int(bool(FAILED))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
