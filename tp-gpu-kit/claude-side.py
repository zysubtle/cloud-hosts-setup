#!/usr/bin/env python3
"""Claude 端的設定腳本：跳板機、Claude 伺服器都用這一支，它會做這台機器的步驟。
跳板機的管理員照「手冊-跳板機.md」、Claude 伺服器的管理員照「手冊-Claude伺服器.md」，各自在自己的機器上執行。

用法（只把發佈好的對應角色包複製到這台機器上，在那個資料夾執行）：
  sudo python3 -I claude-side.py          依發佈包限定角色
  sudo python3 -I claude-side.py jump     跳板機
  sudo python3 -I claude-side.py claude   Claude Code 伺服器
  sudo python3 -I claude-side.py remove [jump|claude]
                                          移除這台的 tp 設定（也清掉舊版 GPU 偵錯工具 dbg-* 留下的）

每一步執行前，會先說明要改什麼並詢問；執行的指令和結果記在 /var/log/tp-gpu-setup.log。
需要別人的資料（Switch 碼、直連金鑰碼、設定碼）時，腳本會先停下來。進度存在 /var/lib/tp-gpu-setup/，
之後再執行一次，就從停下來的地方繼續。設定都完成後再執行，會出現選單（登記同事等）。

只用 Python 標準函式庫（Ubuntu 22.04 的 Python 3.10 以上）。
"""
import base64
import binascii
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import termios
import time
import unicodedata


# ==== 代碼：gpu-side.py、claude-side.py、claude-side/install-tp.py 共用這一段（三個檔案的這一段要完全相同）====
# 要交給別人的資料包成一行代碼：TPGPU1-<種類>-<內容>-<核對碼>。
# 內容是 JSON 經 base32 編碼，只有大寫英文、數字和 -，聊天軟體和 Email 不會改動它；
# 核對碼是 SHA-256 的前 8 碼，少複製或改動任何一個字元都會被發現（只防複製錯誤：有心人可以湊出同樣的 8 碼）。
# 電話核對碼是內容的 SHA-256 前 16 碼（64 位元），湊不出來：擔心代碼在傳送途中被換掉時，打電話唸這一組核對。
# 代碼裡只有 IP、埠、名稱和公開金鑰，沒有密碼或私鑰。
CODE_VER = "TPGPU1"
# 新增同事時代碼的順序：同事碼（同事 → 跳板機的管理員）→ 申請碼（→ GPU 伺服器的管理員）
# → 開通碼（在 VM 產生 → Switch 的管理員登記 → 跳板機的管理員）→ 連線碼（→ 同事）。
CODE_NAMES = {"JUMP": "跳板碼", "SWITCH": "Switch 碼", "SITE": "設定碼", "USER": "同事碼", "APPLY": "申請碼",
              "GRANT": "開通碼", "ACCESS": "連線碼"}
CODE_FROM = {
    "JUMP": "跳板機的管理員用 claude-side.py 產生",
    "SWITCH": "Switch 的管理員用 gpu-side.py 產生",
    "SITE": "跳板機的管理員用 claude-side.py 產生",
    "USER": "同事用 install-tp.py 產生",
    "APPLY": "跳板機的管理員用 claude-side.py 產生",
    "GRANT": "GPU 伺服器的管理員在 VM 裡用 gpu-side.py 產生",
    "ACCESS": "跳板機的管理員用 claude-side.py 產生",
}
HOSTKEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")


class CodeError(Exception):
    def __init__(self, msg, partial=False):
        super().__init__(msg)
        self.partial = partial          # 看起來是代碼的一部分：可能還有下一行


def cjk_gap(word):
    """接在中文後面的詞以英文開頭時，前面加一個空格（「這是 Switch 碼」「連到 Switch」）。"""
    return f" {word}" if word[:1].isascii() else word


def ssh_key(text, types=("ssh-ed25519",)):
    """「類型 金鑰 [註解]」→「類型 金鑰」。格式不對時丟出 ValueError。"""
    parts = str(text).split()
    if len(parts) < 2:
        raise ValueError("公開金鑰要寫成「類型 金鑰」，例如 ssh-ed25519 AAAA...")
    kind, blob = parts[0], parts[1]
    if kind not in types:
        raise ValueError(f"只接受 {'、'.join(types)} 的金鑰，這把是 {kind}")
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("公開金鑰的內容不是正確的 base64") from None
    n = int.from_bytes(raw[:4], "big")
    if len(raw) < 4 or raw[4:4 + n] != kind.encode():
        raise ValueError("公開金鑰的內容和類型不符")
    if kind == "ssh-ed25519" and (len(raw) != 51 or raw[15:19] != b"\0\0\0\x20"):
        raise ValueError("ssh-ed25519 公開金鑰的長度不對")
    return f"{kind} {blob}"


def fingerprint(key):
    blob = base64.b64decode(key.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def valid_ipv4(s):
    try:
        return str(ipaddress.IPv4Address(s)) == s
    except ValueError:
        return False


def valid_host(s):
    """IPv4 位址或主機名稱。ssh 和 sshd 的 PermitOpen 都用字串比對，所以每個地方要寫得一模一樣；
    主機名稱只收小寫，因為 ssh 會把主機名稱轉成小寫再連線，PermitOpen 卻照字面比對。"""
    if not isinstance(s, str) or not 0 < len(s) <= 253:
        return False
    if re.fullmatch(r"[0-9.]+", s):
        return valid_ipv4(s)
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    return re.fullmatch(rf"{label}(?:\.{label})*", s) is not None


def valid_port(p):
    return isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535


def valid_name(s):
    """同事的名稱：跳板機上也拿來當檔名和 systemd 服務名稱（tp-tunnel@<名稱>），所以不能以 . 或 - 開頭。"""
    return isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,31}", s) is not None


def valid_from(s):
    """IPv4 位址或網段（前綴 8–32，要寫網路位址），多個用逗號分開：和 setup-relay.sh 的 --from 規則相同。"""
    if not isinstance(s, str) or not s:
        return False
    for item in s.split(","):
        if not re.fullmatch(r"[0-9.]+(/[1-9][0-9]?)?", item):
            return False
        try:
            net = ipaddress.IPv4Network(item)
        except ValueError:
            return False
        if str(net.network_address) != item.split("/")[0] or not 8 <= net.prefixlen <= 32:
            return False
    return True


def _key_field(types):
    def check(v):
        try:
            return ssh_key(v, types) == v
        except ValueError:
            return False
    return check


_ED25519 = _key_field(("ssh-ed25519",))
# Switch 碼：Switch 的位址、主機金鑰，GPU 伺服器的 VPN 私網 IP 和容器埠的範圍。只交給跳板機。
# 設定碼、連線碼裡沒有 Switch 和 GPU 伺服器的位址：Claude Code 伺服器只知道跳板機和自己的入口埠。
CODE_FIELDS = {
    "JUMP": {"from": valid_from},
    "SWITCH": {"switch": valid_host, "port": valid_port, "hostkey": _key_field(HOSTKEY_TYPES),
               "server": valid_host, "first": valid_port, "last": valid_port},
    "SITE": {"hop1": valid_host, "hop1_port": valid_port, "hop1_key": _key_field(HOSTKEY_TYPES), "user": valid_name},
    "USER": {"name": valid_name, "key": _ED25519},
    "APPLY": {"name": valid_name, "key": _ED25519, "tunnel": _ED25519},
    "GRANT": {"name": valid_name, "key": _ED25519, "tunnel": _ED25519, "server": valid_host,
              "port": valid_port, "hostkey": _ED25519, "user": valid_name},
    "ACCESS": {"name": valid_name, "key": _ED25519, "port": valid_port, "hostkey": _ED25519, "user": valid_name},
}


def _code_check(kind, payload):
    return hashlib.sha256(f"{CODE_VER}-{kind}-".encode() + payload).hexdigest()[:8].upper()


def code_encode(kind, data):
    fields = CODE_FIELDS[kind]
    if set(data) != set(fields) or not all(fields[k](data[k]) for k in fields):
        raise ValueError(f"{CODE_NAMES[kind]}的欄位或內容不合規")
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    body = base64.b32encode(payload).decode().rstrip("=")
    return f"{CODE_VER}-{kind}-{body}-{_code_check(kind, payload)}"


def code_decode(text, want):
    """從貼上的文字找出代碼並驗證，回傳 (種類, 資料, 核對碼)。want 是要的種類（一個，或幾個組成的 tuple）。
    有問題時丟出 CodeError，訊息可以直接給人看。"""
    wants = (want,) if isinstance(want, str) else tuple(want)
    s = unicodedata.normalize("NFKC", text)
    s = "".join(c for c in s if unicodedata.category(c) != "Cf")    # 看不見的格式字元：零寬空白、方向標記、軟連字號等
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", s)
    s = re.sub(r"\s+", "", s).upper()    # 聊天軟體換行時可能插入空白或換行
    found = set(re.findall(r"TPGPU\d+-[A-Z]+-[A-Z2-7]+-[0-9A-F]{8}", s))
    if len(found) > 1:
        raise CodeError("貼上的內容裡有不只一個代碼，請一次貼一個")
    if not found:
        if "TPGPU" in s:
            raise CodeError("代碼不完整（可能少複製了一段），請重新複製整行", partial=True)
        raise CodeError(f"這不是代碼：代碼以 {CODE_VER}- 開頭")
    ver, kind, body, check = found.pop().split("-")
    if ver != CODE_VER:
        raise CodeError(f"代碼版本不符，這支腳本只認得 {CODE_VER}：請雙方使用同一版的設定包")
    if kind not in CODE_NAMES:
        raise CodeError(f"不支援的代碼種類：產生它的設定包和這一份可能不是同一版，請雙方使用同一版的設定包")
    if kind not in wants:
        need = "或".join(f"{cjk_gap(CODE_NAMES[w])}（{CODE_FROM[w]}）" for w in wants)
        raise CodeError(f"這是{cjk_gap(CODE_NAMES[kind])}（{CODE_FROM[kind]}），這裡要貼的是{need}")
    try:
        payload = base64.b32decode(body + "=" * (-len(body) % 8))
    except (binascii.Error, ValueError):
        raise CodeError("代碼不完整（中間可能少了一段），請重新複製整行") from None
    if _code_check(kind, payload) != check:
        raise CodeError("代碼有誤（核對碼不符）：複製時可能少了或改了字元，請重新複製整行")
    try:
        data = json.loads(payload.decode())
    except ValueError:
        data = None
    fields = CODE_FIELDS[kind]
    if not isinstance(data, dict) or set(data) != set(fields) or not all(fields[k](data[k]) for k in fields):
        raise CodeError(f"{CODE_NAMES[kind]}的內容不對：請對方用同一版的設定包重新產生")
    if code_encode(kind, data) != f"{ver}-{kind}-{body}-{check}":
        raise CodeError("代碼不是標準格式，請用同一版的設定包重發")
    return kind, data, check


def code_phone(kind, data):
    """電話核對碼：內容的 SHA-256 前 16 碼，兩邊各自從內容算出來。"""
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    h = hashlib.sha256(f"{CODE_VER}-{kind}-phone-".encode() + payload).hexdigest()[:16].upper()
    return "-".join(h[i:i + 4] for i in range(0, 16, 4))


def code_summary(kind, d):
    """代碼的內容，給人核對。"""
    if kind == "JUMP":
        return [f"跳板機的出口 IP（Switch 看到的來源）：{d['from']}"]
    if kind == "SWITCH":
        return [f"Switch：{d['switch']}，SSH 埠 {d['port']}",
                f"Switch 的主機金鑰：{d['hostkey'].split()[0]}，指紋 {fingerprint(d['hostkey'])}",
                f"GPU 伺服器：{d['server']}，容器埠 {d['first']}–{d['last']}"]
    if kind == "SITE":
        return [f"跳板機：{d['hop1']}，SSH 埠 {d['hop1_port']}，主機金鑰指紋 {fingerprint(d['hop1_key'])}",
                f"轉送帳號：{d['user']}"]
    if kind == "USER":
        return [f"名稱：{d['name']}", f"公開金鑰指紋：{fingerprint(d['key'])}"]
    lines = [f"名稱：{d['name']}（同事的公開金鑰指紋 {fingerprint(d['key'])}）"]
    if kind in ("APPLY", "GRANT"):
        lines.append(f"通道金鑰指紋：{fingerprint(d['tunnel'])}（跳板機上的通道服務用它登入 Switch）")
    if kind == "GRANT":
        lines.append(f"容器：{d['server']} 的 {d['port']} 埠，帳號 {d['user']}")
    if kind == "ACCESS":
        lines.append(f"入口：跳板機上的 127.0.0.1:{d['port']}（只通到這位同事的容器），容器帳號 {d['user']}")
    if kind != "APPLY":
        lines.append(f"容器的主機金鑰指紋：{fingerprint(d['hostkey'])}")
    return lines


def code_show(kind, data, to):
    """印出代碼。代碼自成一行，方便整行複製。"""
    code = code_encode(kind, data)
    print(f"\n===== {CODE_NAMES[kind]}（交給{cjk_gap(to)}）=====", flush=True)
    print(code)
    print("=" * 30)
    for line in code_summary(kind, data):
        print("  " + line)
    print(f"  電話核對碼 {code_phone(kind, data)}：對方貼上後會看到同一組。"
          "擔心代碼在傳送途中被換掉時，打電話唸這一組核對\n", flush=True)
    return code


def code_read(want, prompt):
    """讀使用者貼上的代碼（被拆成好幾行也可以）。want 同 code_decode。直接按 Enter 或沒有輸入時回傳 None。"""
    buf = ""
    while True:
        try:
            line = input(prompt if not buf else "（接著貼上剩下的部分；直接按 Enter 重來）：")
        except EOFError:
            print()
            return None
        if not line.strip():
            if not buf:
                return None
            print("✗ 代碼不完整，請重新複製整行")
            buf = ""
            continue
        buf += line
        try:
            kind, data, _ = code_decode(buf, want)
        except CodeError as e:
            if e.partial and len(buf) < 4000:
                continue
            print(f"✗ {e}")
            buf = ""
            continue
        if sys.stdin.isatty():
            termios.tcflush(sys.stdin, termios.TCIFLUSH)    # 丟掉一起貼上的多餘文字，免得被當成下一個回答
        print(f"{CODE_NAMES[kind]}的內容（電話核對碼 {code_phone(kind, data)}）：")
        for s in code_summary(kind, data):
            print("  " + s)
        return data
# ==== 代碼（結束）====


# ==== 介面、執行指令、狀態檔：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同）====
TEST = os.environ.get("TP_SETUP_TEST") if os.getuid() != 0 else None   # 測試用：系統路徑都改到這個目錄底下
KIT = os.path.dirname(os.path.realpath(__file__))
DEPLOY_ROLE = "source"  # 由 build-roles.py 產生各角色入口
LOG_FILE = "/var/log/tp-gpu-setup.log"
STATE_DIR = "/var/lib/tp-gpu-setup"
# 測試時，會改動系統的指令都要有假的（放在 $TP_SETUP_TEST/bin）；只有這些可以用真的
TEST_REAL = {"sh", "python3", "ssh-keyscan", "ssh-keygen", "sshd", "dpkg-query", "ip"}
ROLE = ""
STATE_NAME = ""
_LOCK = None
LOCK_FILE = "/run/tp-gpu-setup.lock"   # /run 只有 root 能寫（/run/lock 誰都能建檔，別人可以先佔住）
APT_LOCKS = ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock", "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock")


class Stop(Exception):
    """先停在這裡：等別人的代碼、要重新開機，或選擇先不做。進度已儲存，之後再執行一次就從這裡繼續。"""


class Fail(Exception):
    """這一步失敗：修正後再執行一次，會從這一步重新開始。"""


def P(path):
    """系統路徑（測試時改到 TP_SETUP_TEST 底下）。"""
    return os.path.join(TEST, path.lstrip("/")) if TEST else path


def say(msg=""):
    print(msg, flush=True)


def ok(msg):
    say("✓ " + msg)


def warn(msg):
    say("！" + msg)


def log(msg):
    try:
        fd = os.open(P(LOG_FILE), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"[{ROLE}] {msg}\n")
    except OSError:
        pass


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None


def ask(prompt, default=None, check=None, empty_ok=False):
    """問一個值。check(值) 回傳錯誤訊息或 None。沒有輸入（EOF）時停下來。"""
    while True:
        shown = f"{prompt} [{default}]：" if default not in (None, "") else f"{prompt}："
        try:
            v = input(shown).strip()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        if not v and default not in (None, ""):
            v = str(default)
        if not v:
            if empty_ok:
                return ""
            say("  不能是空的")
            continue
        err = check(v) if check else None
        if err:
            say("  " + err)
            continue
        return v


def yes(prompt, default=True):
    while True:
        try:
            v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]：").strip().lower()
        except EOFError:
            say()
            raise Stop("沒有輸入") from None
        if not v:
            return default
        if v in ("y", "yes"):
            return True
        if v in ("n", "no"):
            return False
        say("  請輸入 y 或 n")


def choose(title, options):
    """options 是 [(鍵, 說明)]，回傳選到的鍵。直接按 Enter 或沒有輸入時回傳 q。"""
    say()
    say(title)
    for k, text in options:
        say(f"  {k}. {text}")
    keys = [k for k, _ in options]
    while True:
        try:
            v = input("請選擇：").strip().lower()
        except EOFError:
            say()
            return "q"
        if not v:
            return "q"
        if v in keys:
            return v
        say("  請輸入 " + "、".join(keys))


def check_host(v):
    return None if valid_host(v) else "要是 IPv4 位址或主機名稱（主機名稱用小寫），例如 203.0.113.10"


def check_port(v):
    return None if v.isdigit() and valid_port(int(v)) else "要是 1–65535 的數字"


def check_from(v):
    return None if valid_from(v) else "要是 IPv4 位址或網段（例如 203.0.113.5 或 198.51.100.0/28），多個用逗號分開"


def is_private(v):
    try:
        return any(ipaddress.IPv4Network(x.strip(), strict=False).is_private for x in v.split(","))
    except ValueError:
        return False


def run(cmd, check=True, capture=False, input=None, cwd=None, env=None, show=True, timeout=None):
    """執行指令；show 時先印出指令。check 時失敗就丟出 Fail。"""
    cmd = [str(c) for c in cmd]
    if TEST:
        if cmd[0] in ("sh", "python3"):        # 測試時，被呼叫的腳本有假的就用假的
            script = next((a for a in cmd[1:] if a.startswith("/")), None)
            fake = script and os.path.join(TEST, "bin", os.path.basename(script))
            if fake and os.path.exists(fake):
                cmd = [fake] + cmd[cmd.index(script) + 1:]
        name = os.path.basename(cmd[0])
        if not (os.path.exists(os.path.join(TEST, "bin", name)) or name in TEST_REAL or cmd[0].startswith(TEST)):
            raise Fail(f"測試模式：沒有假的 {cmd[0]}，不執行")
    text = " ".join(shlex.quote(c) for c in cmd)
    if show:
        say("  $ " + text)
    try:
        r = subprocess.run(cmd, input=input, text=True, capture_output=capture, cwd=cwd, env=env, timeout=timeout)
    except FileNotFoundError:
        log(f"$ {text} → 找不到指令")
        raise Fail(f"找不到指令 {cmd[0]}") from None
    except subprocess.TimeoutExpired:
        log(f"$ {text} → 逾時")
        raise Fail(f"指令超過 {timeout} 秒沒有結束：{text}") from None
    log(f"$ {text} → {r.returncode}")
    if check and r.returncode != 0:
        tail = ""
        if capture:
            lines = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-8:]
            tail = "".join("\n    " + x for x in lines)
        raise Fail(f"指令失敗（結束碼 {r.returncode}）：{text}{tail}")
    return r


def state_file(name):
    return P(os.path.join(STATE_DIR, name + ".json"))


def old_state_files(name):
    """舊版設定包的進度紀錄，檔名前面多一段「名稱-」（例如 x-jump.json）：回傳找到的檔案。"""
    try:
        names = sorted(os.listdir(P(STATE_DIR)))
    except FileNotFoundError:
        return []
    return [f"{STATE_DIR}/{n}" for n in names if re.fullmatch(r"[a-z]+-" + re.escape(name) + r"\.json", n)]


def has_state(name):
    """這台有沒有這個角色的進度紀錄（舊版的檔名也算）。"""
    return os.path.exists(state_file(name)) or bool(old_state_files(name))


def adopt_old_state(name):
    """舊版的進度紀錄改用這一版的檔名，內容不變。在 begin() 取得鎖之後做。"""
    olds = old_state_files(name)
    if not olds:
        return
    new = f"{STATE_DIR}/{name}.json"
    if os.path.exists(P(new)):
        warn(f"這台還有舊版設定包留下的進度紀錄 {'、'.join(olds)}；這一版用的是 {new}，舊的不再使用。")
        if yes("刪掉舊的進度紀錄？"):
            for o in olds:
                rm_path(o)
        return
    if len(olds) > 1:
        raise Fail(f"找到好幾份舊版的進度紀錄（{'、'.join(olds)}），不知道這台用的是哪一份："
                   f"請只留下這台用的那一份（或把它改名為 {new}）再執行")
    os.replace(P(olds[0]), P(new))
    say("已轉換舊版進度紀錄檔名，未變更內容")
    log("已轉換舊版進度紀錄檔名")


def load_state():
    try:
        with open(state_file(STATE_NAME), encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        st = {}
    st.setdefault("done", [])
    return st


def save_state(st):
    path = state_file(STATE_NAME)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _put(dst, data, mode, uid=0, gid=0, backup=False):
    p = P(dst)
    try:
        with open(p, "rb") as f:
            old = f.read()
    except FileNotFoundError:
        old = None
    if old == data:
        os.chmod(p, mode)
        if not TEST:
            os.chown(p, uid, gid)
        return False
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if old is not None and backup and not os.path.exists(p + ".tp-bak"):
        shutil.copy2(p, p + ".tp-bak")
    tmp = p + ".tp-new"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    if not TEST:
        os.chown(tmp, uid, gid)
    os.replace(tmp, p)
    say(f"  寫入 {dst}")
    log(f"寫入 {dst}")
    return True


def write_file(dst, text, mode=0o644, backup=False):
    """寫入系統檔案（屬於 root）。內容沒變就不動。backup：第一次改別人的檔案時留一份 .tp-bak。"""
    return _put(dst, text.encode(), mode, backup=backup)


def install_file(src, dst, mode=0o644, replace=()):
    with open(src, "rb") as f:
        data = f.read()
    for a, b in replace:
        data = data.replace(a.encode(), b.encode())
    return _put(dst, data, mode)


def mkdir(path, mode=0o755, uid=0, gid=0):
    p = P(path)
    os.makedirs(p, exist_ok=True)
    os.chmod(p, mode)
    if not TEST:
        os.chown(p, uid, gid)


def rm_path(path):
    """刪掉 path（檔案、連結或整個資料夾）；本來就沒有時不動。回傳有沒有刪。"""
    p = P(path)
    if os.path.islink(p) or os.path.isfile(p):
        os.remove(p)
    elif os.path.isdir(p):
        shutil.rmtree(p)
    else:
        return False
    say(f"  刪除 {path}")
    log(f"刪除 {path}")
    return True


def rmdir_empty(path):
    """path 是空的資料夾時刪掉它。"""
    try:
        os.rmdir(P(path))
    except OSError:
        return False
    log(f"刪除空的資料夾 {path}")
    return True


def user_exists(name):
    return run(["getent", "passwd", name], check=False, capture=True, show=False).returncode == 0


def drop_user(name):
    """停掉帳號 name 的程式（包括它的 SSH 連線），再刪除帳號（沒有家目錄要刪）。"""
    if user_exists(name):
        run(["pkill", "-u", name], check=False)
        time.sleep(0 if TEST else 1)
        run(["userdel", name])


def unit_wants(prefixes):
    """/etc/systemd/system/*.wants/ 裡名稱以 prefixes 開頭的連結（啟用的痕跡）。"""
    base, out = P("/etc/systemd/system"), []
    try:
        dirs = sorted(d for d in os.listdir(base) if d.endswith((".wants", ".requires")))
    except OSError:
        return out
    for d in dirs:
        try:
            names = sorted(os.listdir(os.path.join(base, d)))
        except OSError:
            continue
        out += [f"/etc/systemd/system/{d}/{n}" for n in names if n.startswith(tuple(prefixes))]
    return out


def remove_all(what, items, notes=()):
    """移除這台的 tp 設定：列出找到的（items：[(說明, 動作, 另外問的問題或 None)]），確認後依序執行。
    notes：不會動、要自己處理的事。回傳有沒有執行。"""
    if items:
        say(f"這台找到的 tp 設定（{what}），會依序移除：")
        for i, (label, _, q) in enumerate(items, 1):
            say(f"  {i}. {label}" + ("（會另外問要不要刪）" if q else ""))
    else:
        ok(f"這台沒有找到 tp 的設定（{what}）")
    if notes:
        say("不會動、要自己處理的：")
        for n in notes:
            say(f"  - {n}")
    if not items:
        return False
    if not yes("移除上面這些？", False):
        say("沒有移除任何東西。")
        return False
    todo = [(label, fn) for label, fn, q in items if not q or yes(q, False)]
    log(f"移除（{what}）：開始")
    for label, fn in todo:
        say(f"- {label}")
        fn()
    log(f"移除（{what}）：完成")
    ok(f"移除完成。執行過的指令記在 {LOG_FILE}")
    return True


def removed_state(name):
    """進度紀錄：最後才刪（移除到一半停下來時，再執行一次還認得這台）。"""
    paths = [f"{STATE_DIR}/{name}.json"] + old_state_files(name)
    return [(f"進度紀錄 {p}（{LOG_FILE} 留著）", lambda p=p: rm_path(p), None) for p in paths if os.path.exists(P(p))]


def no_notes(text, extra=None):
    """設定檔去掉說明以後的內容：# 開頭的行、行尾的「空白 # 說明」，還有符合 extra 的行（例如 unit 的 Description=）。
    用來判斷新舊兩版是不是只差在說明文字。"""
    out = []
    for line in (text or "").splitlines():
        if extra and re.match(extra, line):
            continue
        line = re.sub(r"(^|\s)#.*$", "", line).rstrip()
        if line:
            out.append(line)
    return out


def refresh_notes(dst, new, mode=0o644, uid=0, gid=0, extra=None):
    """dst 和這一版的內容 new 只差在說明文字時，換成 new（設定沒變，不用重新載入或重新啟動）。回傳有沒有換。"""
    cur = read_text(P(dst))
    if cur is None or cur == new or no_notes(cur, extra) != no_notes(new, extra):
        return False
    return _put(dst, new.encode(), mode, uid, gid)


KIT_MARKS = ("host/tp-vm-check.py", "container/Dockerfile", "relay/setup-relay.sh")


def other_kits():
    """和這份設定包放在同一層、也是設定包的資料夾（例如換新版以前的那一份）。"""
    parent = os.path.dirname(KIT)
    try:
        names = sorted(os.listdir(parent))
    except OSError:
        return []
    return [d for d in (os.path.join(parent, n) for n in names)
            if d != KIT and os.path.isdir(d) and not os.path.islink(d)
            and all(os.path.isfile(os.path.join(d, m)) for m in KIT_MARKS)]


def offer_remove_other_kits():
    if other_kits():
        if ROLE == "claude":
            raise Fail("同層有完整舊版設定包。請由管理員先在獨立環境保全及隔離舊資料，再啟用。")
        warn("同層有舊版設定包，請核實發佈版本。安裝程式不會移除其他資料夾。")


def os_release():
    out = {}
    for line in (read_text(P("/etc/os-release")) or "").splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k] = v.strip().strip('"')
    return out


def pkg_installed(name):
    r = run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}", name], check=False, capture=True, show=False)
    return r.returncode == 0 and r.stdout.startswith("ii")


def apt_busy():
    """正在安裝或更新套件的程式（拿著 apt、dpkg 的鎖）的 PID；沒有時是 None。"""
    for path in APT_LOCKS:
        for pid in lock_holders(P(path)):
            return pid
    return None


def wait_apt():
    """別的程式（例如 Ubuntu 每天的自動更新 unattended-upgrades）正在安裝套件時，等它做完，最多 10 分鐘。"""
    pid = apt_busy()
    if pid is None:
        return
    what = _show(_pcmd(pid))
    say(f"另一個程式正在安裝或更新套件（PID {pid}：{what}），等它做完（最多 10 分鐘）…")
    deadline = time.time() + (2 if TEST else 600)
    while apt_busy() is not None:
        if time.time() > deadline:
            raise Fail(f"等了 10 分鐘，PID {pid}（{what}）還在安裝套件。等它做完再執行一次"
                       f"（ps -fp {pid} 可以看它還在不在）")
        time.sleep(0.2 if TEST else 5)
    ok("它做完了，繼續")


def apt_get(*args):
    wait_apt()
    run(["apt-get", "-o", "DPkg::Lock::Timeout=600", *args], env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))


def apt_install(pkgs):
    apt_get("update")
    apt_get("install", "-y", *pkgs)


def local_ipv4s():
    r = run(["ip", "-4", "-o", "addr", "show", "scope", "global"], check=False, capture=True, show=False)
    return re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)/", r.stdout or "")


def boot_id():
    return (read_text(P("/proc/sys/kernel/random/boot_id")) or "").strip()


def service_active(unit):
    return run(["systemctl", "is-active", "--quiet", unit], check=False, show=False).returncode == 0


def reboot_now(again):
    say("重新開機前請確認兩件事：這台上沒有別人正在用的服務；開不起來時有辦法處理"
        "（實體機要有人能用 BMC 或機房螢幕，VM 可以在 GPU 伺服器上用 sudo virsh console tp-gpu-vm）。")
    if yes("現在重新開機？", False):
        log("重新開機")
        run(["systemctl", "reboot"])
        raise Stop(f"重新開機中。開機後再執行一次 {again}")
    raise Stop(f"請重新開機後再執行一次 {again}")


def keyscan(host, port, kind):
    """用 ssh-keyscan 取得對方的主機金鑰（只取 kind 這一種），回傳 [「類型 金鑰」...]。"""
    t = {"ssh-ed25519": "ed25519", "ssh-rsa": "rsa"}.get(kind, "ecdsa")
    r = run(["ssh-keyscan", "-T", "10", "-p", str(port), "-t", t, host], check=False, capture=True, show=False)
    keys = []
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and not line.startswith("#"):
            keys.append(f"{parts[1]} {parts[2]}")
    return keys


def verify_hostkey(host, port, key, what, hint):
    """連到對方，核對主機金鑰和代碼裡的相同。無法核對時暫停設定。"""
    say(f"從這台連到{cjk_gap(what)}（{host} 的 {port} 埠），核對主機金鑰…")
    got = keyscan(host, port, key.split()[0])
    if key in got:
        ok(f"{what}{' ' if what[-1:].isascii() else ''}的主機金鑰和代碼裡的相同（指紋 {fingerprint(key)}）")
        return True
    if got:
        raise Fail(f"{what}（{host}:{port}）回傳的主機金鑰和代碼裡的不同（收到的指紋 "
                   f"{'、'.join(fingerprint(k) for k in got)}）。可能位址或埠寫錯，或連到了別台機器。"
                   "請先和對方電話核對指紋，不要繼續")
    warn(f"連不到{cjk_gap(what)}（{host}:{port}）的 SSH。{hint}")
    raise Stop(f"等連得到{cjk_gap(what)}並完成主機金鑰核對後，再執行一次。")


# ---- 另一個設定腳本正在執行時：說明是誰、在做什麼，可以在這裡停止它 ----
# 看的是真的 /proc（鎖和程式都是真的，測試時也一樣）。

def _read_proc(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _pstat(pid):
    """(狀態, 父程式的 PID, 開機後第幾個 tick 開始)；程式已經不在時是 None。"""
    t = _read_proc(f"/proc/{pid}/stat")
    f = t[t.rfind(")") + 2:].split()
    return (f[0], int(f[1]), int(f[19])) if len(f) > 19 else None


def _pcmd(pid):
    return [a for a in _read_proc(f"/proc/{pid}/cmdline").split("\0") if a]


def _show(argv, n=120):
    """指令的簡短樣子：sh、python3 執行的腳本只顯示腳本；太長的截斷。"""
    if len(argv) > 1 and os.path.basename(argv[0]) in ("sh", "bash", "dash", "python3") and argv[1].startswith("/"):
        argv = argv[1:]
    t = " ".join(argv) or "?"
    return t if len(t) <= n else t[:n - 1] + "…"


def lock_holders(path):
    """拿著 path 這個檔案鎖（flock 或 fcntl）的程式的 PID（不知道是誰時是 -1），從 /proc/locks 找。"""
    try:
        s = os.stat(path)
    except OSError:
        return []
    ident = f"{os.major(s.st_dev):02x}:{os.minor(s.st_dev):02x}:{s.st_ino}"
    out = []
    for line in _read_proc("/proc/locks").splitlines():
        f = line.split()             # 「1: FLOCK  ADVISORY  WRITE 1234 00:1a:5678 0 EOF」；有「->」的是在等鎖的
        if len(f) > 5 and f[1] != "->" and f[5] == ident:
            out.append(int(f[4]) if re.fullmatch(r"\d+", f[4]) else -1)
    return out


def _descendants(pid):
    kids = {}
    for d in os.listdir("/proc"):
        s = _pstat(d) if d.isdigit() else None
        if s:
            kids.setdefault(s[1], []).append(int(d))
    out, todo = [], [pid]
    while todo:
        for c in kids.get(todo.pop(0), []):
            out.append(c)
            todo.append(c)
    return out


def _since(pid):
    """(「12-11 14:03」, 「2 小時 5 分鐘」)；查不到時是兩個空字串。"""
    s = _pstat(pid)
    m = re.search(r"^btime (\d+)$", _read_proc("/proc/stat"), re.M)
    if not s or not m:
        return "", ""
    t = int(m.group(1)) + s[2] / os.sysconf("SC_CLK_TCK")
    mins = max(0, int(time.time() - t) // 60)
    return (time.strftime("%m-%d %H:%M", time.localtime(t)),
            f"{mins // 60} 小時 {mins % 60} 分鐘" if mins >= 60 else f"{mins} 分鐘" if mins else "不到 1 分鐘")


def _tty(pid=None):
    """程式的終端機（例如 pts/3）；pid 是 None 時是這個程式自己的。"""
    try:
        t = os.readlink(f"/proc/{pid}/fd/0") if pid else os.ttyname(0)
    except OSError:
        return ""
    return t[5:] if re.fullmatch(r"/dev/(pts/\d+|tty\w*)", t) else ""


def _where(pid):
    """(程式是從哪裡執行的, 怎麼回到它)：tmux、screen、mosh、SSH。"""
    for _ in range(40):
        s = _pstat(pid)
        if not s or s[1] <= 1:
            break
        pid = s[1]
        name, cmd = _read_proc(f"/proc/{pid}/comm").strip(), " ".join(_pcmd(pid))
        if name.startswith("tmux"):
            return "在 tmux 裡", "用執行的人登入，執行 tmux attach"
        if name.lower() == "screen":
            return "在 screen 裡", "用執行的人登入，執行 screen -r"
        if name == "mosh-server":
            return "從 mosh 登入", ""
        if name in ("sshd", "sshd-session") and "@" in cmd:
            return f"從 SSH 登入（{cmd}）", ""
    return "", ""


WAIT_FOR = {"apt": "安裝套件", "apt-get": "安裝套件", "dpkg": "安裝套件", "ubuntu-drivers": "安裝套件",
            "update-initramfs": "更新開機設定", "mkinitramfs": "更新開機設定", "update-grub": "更新開機設定",
            "grub-mkconfig": "更新開機設定", "grub-install": "更新開機設定"}   # 正在做這些時，不要中途停止它


def _take_lock():
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def other_setup(lock):
    """另一個設定腳本拿著鎖：說明是誰、在做什麼、怎麼處理，問要不要在這裡停止它。停止成功時鎖已經拿到。"""
    pids = [p for p in lock_holders(lock) if p > 0]
    if not pids:
        time.sleep(1)
        if _take_lock():                # 剛好結束了
            return
        raise Stop("另一個 tp-gpu 設定腳本正在這台執行，但查不到是哪一個程式。可以用 "
                   "ps -eo pid,user,stat,lstart,args | grep -E '[g]pu-side[.]py|[c]laude-side[.]py' 找出來")
    pid = pids[0]
    s = _pstat(pid) or ("?", 0, 0)
    env = dict(x.split("=", 1) for x in _read_proc(f"/proc/{pid}/environ").split("\0") if "=" in x)
    try:
        who = env.get("SUDO_USER") or pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
    except (OSError, KeyError):
        who = "?"
    since, took = _since(pid)
    tty, mine = _tty(pid), _tty()
    where, back = _where(pid)
    kids = [c for c in _descendants(pid) if _pstat(c)]
    wait_for = next((WAIT_FOR[n] for c in kids
                     for n in [_read_proc(f"/proc/{c}/comm").strip()] + [os.path.basename(a) for a in _pcmd(c)[:2]]
                     if n in WAIT_FOR), "")
    stopped = s[0] == "T"
    say("另一個 tp-gpu 設定腳本正在這台執行（同一台一次只能執行一個，以免兩個同時改同一個設定）：")
    say(f"  程式      PID {pid}：{_show(_pcmd(pid))}")
    say(f"  執行的人  {who}" + ("（用 sudo）" if env.get("SUDO_USER") else ""))
    if since:
        say(f"  開始      {since}（{'' if took.startswith('不到') else '已經 '}{took}）")
    if tty or where:
        say("  終端機    " + "，".join(x for x in (tty, where) if x)
            + ("（就是你現在用的這個）" if tty and tty == mine else f"（你現在用的是 {mine}）" if mine else ""))
    if stopped:
        say("  狀態      被暫停了（在它的終端機按了 Ctrl-Z）")
    elif kids:
        took = _since(kids[0])[1]
        extra = "，".join(x for x in (wait_for, took and ("" if took.startswith("不到") else "已經 ") + took) if x)
        say(f"  狀態      正在執行 {_show(_pcmd(kids[0]))}" + (f"（{extra}）" if extra else ""))
    else:
        say("  狀態      在等人輸入（例如在問「執行？」）")
    say("處理方法：")
    if wait_for:
        say(f"  它正在{wait_for}：請等它做完再執行一次（通常幾分鐘）。中途停止的話，"
            + ("套件可能只裝了一半。" if wait_for == "安裝套件" else "下次開機可能會有問題。"))
        if stopped:
            say("  它被暫停了：" + ("就在這個終端機" if tty and tty == mine else "在它的終端機") + "輸入 fg，讓它做完。")
        say("  超過 30 分鐘還沒做完：照手冊「另一個設定腳本正在執行」那一節處理。")
        raise Stop(f"等另一個設定腳本（PID {pid}）{wait_for}做完")
    if stopped:
        say("  - " + ("就在這個終端機" if tty and tty == mine else "在它的終端機") + "輸入 fg 回到它，做完或按 Ctrl-C 結束它")
    else:
        say("  - 回到它的視窗" + (f"（{back}）" if back else "") + "，做完或按 Ctrl-C 結束它")
    say("  - 找不到它的視窗（例如 SSH 已經斷線）：在這裡停止它，等於在它的視窗按 Ctrl-C。"
        "已經完成的步驟不受影響，做到一半的那一步下次會從頭再做")
    if not yes(f"在這裡停止它（PID {pid}）？", False):
        raise Stop(f"另一個設定腳本（PID {pid}）還在執行")
    log(f"停止另一個設定腳本（PID {pid}）")
    os.kill(pid, signal.SIGINT)                        # 等於在它的視窗按 Ctrl-C
    for p in (pid, s[1]):
        if p > 1 and (_pstat(p) or "?")[0] == "T":
            os.kill(p, signal.SIGCONT)                 # 被 Ctrl-Z 暫停的要先繼續，才會處理 Ctrl-C
    say(f"已經送出 Ctrl-C（SIGINT）給 PID {pid}，等它結束…")
    for _ in range(30):
        time.sleep(0.5)
        if _take_lock():
            ok(f"PID {pid} 已經結束，繼續")
            return
    raise Fail(f"PID {pid} 15 秒內沒有結束。可以等一下再執行一次；還是不行，就強制結束它"
               f"（它正在執行的指令會直接中斷）：sudo kill -KILL {pid}")


def deployment_state(name):
    """Setup lock held. Preserve compatible progress and reject mixed roles or protocols."""
    if any(has_state(r) for r in ("switch", "gpu", "vm", "jump", "claude") if r != name):
        raise Fail("這台已有其他角色的紀錄，不允許同機混用。")
    if name == "claude" and old_state_files(name):
        raise Fail("偵測到舊版進度檔。先隔離歷史環境，再部署。舊檔未修改。")
    if old_state_files(name) and (len(old_state_files(name)) != 1 or os.path.exists(state_file(name))):
        raise Fail("需要由管理員核對多份進度紀錄。未刪除或顯示舊檔名。")
    adopt_old_state(name)
    st = load_state()
    version = st.get("profile")
    if version is not None and version != CODE_VER:
        raise Fail("既有部署使用其他通訊協定。未轉換原授權，請由管理員獨立核實。")
    if version is None:
        st["profile"] = CODE_VER
        save_state(st)


def verify_release():
    """Checks integrity against accidental mix-ups. Authenticate the archive separately."""
    try:
        def validate():
            with open(os.path.join(KIT, "release.json"), encoding="utf-8") as f:
                release = json.load(f)
            if (release["role"] != DEPLOY_ROLE or release["protocol"] != CODE_VER
                    or release["release"] != "R2.1.2"):
                return False
            listed = release["files"]
            actual = set()
            def walk_error(exc):
                raise exc
            for base, dirs, files in os.walk(KIT, onerror=walk_error):
                if any(os.path.islink(os.path.join(base, d)) for d in dirs):
                    return False
                for name in files:
                    path = os.path.join(base, name)
                    rel = os.path.relpath(path, KIT)
                    if os.path.islink(path) or not os.path.isfile(path):
                        return False
                    if rel == "release.json" or (DEPLOY_ROLE == "build" and rel in ("tp-gpu-base.tar.gz", "tp-gpu-extra.tar.gz")):
                        continue
                    if rel not in listed:
                        return False
                    with open(path, "rb") as f:
                        if hashlib.sha256(f.read()).hexdigest() != listed[rel]:
                            return False
                    actual.add(rel)
            return actual == set(listed) and os.path.basename(__file__) in actual
        return validate()
    except (OSError, KeyError, TypeError, ValueError):
        return False


def begin(name, title, removing=False):
    global ROLE, STATE_NAME, _LOCK
    ROLE = STATE_NAME = name
    lock = P(LOCK_FILE)
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    _LOCK = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    if not _take_lock():
        other_setup(lock)
    say(f"==== {title} ====")
    if not removing:
        deployment_state(name)
    log("開始")


def run_steps(st, steps):
    """依序做還沒完成的步驟；每完成一步就存檔。步驟可以丟出 Stop（先停下來）或 Fail（失敗）。"""
    say("進度：")
    for key, text, _ in steps:
        say(f"  {'✓' if key in st['done'] else '·'} {text}")
    for key, text, fn in steps:
        if key in st["done"]:
            continue
        say()
        say(f"── {text}")
        fn(st)
        st["done"].append(key)
        save_state(st)
        log(f"完成：{text}")
    say()
    ok("這台的設定步驟都完成了")


def menu_loop(title, items):
    """設定完成後的選單：items 是 [(鍵, 說明, 函式)]。"""
    while True:
        c = choose(f"{title}：要做什麼？（直接按 Enter 離開）", [(k, t) for k, t, _ in items] + [("q", "離開")])
        if c == "q":
            return
        try:
            next(f for k, _, f in items if k == c)()
        except Fail as e:
            say(f"✗ {e}")
            log(f"失敗：{e}")


def prepare_env():
    os.umask(0o022)
    os.environ["LC_ALL"] = "C.UTF-8"
    if TEST:
        os.environ["PATH"] = os.path.join(TEST, "bin") + os.pathsep + os.environ.get("PATH", "")
    elif os.geteuid() == 0:
        os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"


def wrap(fn):
    try:
        fn()
        return 0
    except Stop as e:
        say()
        say(f"先停在這裡{'：' + str(e) if str(e) else ''}。進度已儲存，之後再執行一次就從這裡繼續。")
        log(f"暫停：{e}")
        return 3
    except Fail as e:
        say()
        say(f"✗ {e}")
        say(f"修正後再執行一次，會從這一步重新開始。執行過的指令記在 {LOG_FILE}。")
        log(f"失敗：{e}")
        return 1
    except KeyboardInterrupt:
        say()
        say("已中斷。進度已儲存，之後再執行一次就從中斷的那一步繼續。")
        return 130
# ==== 介面（結束）====


# ==== 轉送帳號 tp-relay：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同）====
RELAY = os.path.join(KIT, "relay", "setup-relay.sh")


def relay_paths():
    """(sshd 設定檔, tp-relay 的 sshd 設定, 金鑰清單)。測試時用 setup-relay.sh 的 TP_RELAY_ 環境變數。"""
    env = os.environ if TEST else {}
    return (env.get("TP_RELAY_SSHD_CONFIG", "/etc/ssh/sshd_config"),
            env.get("TP_RELAY_CONF", "/etc/ssh/sshd_config.d/00-tp-relay.conf"),
            os.path.join(env.get("TP_RELAY_KEYDIR", "/etc/ssh/tp-relay"), "authorized_keys"))


def relay_user():
    return os.environ.get("TP_RELAY_USER", "tp-relay") if TEST else "tp-relay"


def relay(*args, check=True):
    if not os.path.exists(RELAY):
        raise Fail(f"找不到 {RELAY}：請重新取得對應角色的發佈包")
    return run(["sh", RELAY, *args], check=check)


def relay_current():
    """setup 寫好的設定：(來源, [目的地...])；還沒 setup 時是 (None, [])。"""
    text = read_text(relay_paths()[1])
    if text is None:
        return None, []
    frm = re.search(r"^# tp-relay-from: (\S+)$", text, re.M)
    dst = re.search(r"^\s*PermitOpen (.+)$", text, re.M)
    return (frm.group(1) if frm else None), (dst.group(1).split() if dst else [])


def relay_keys():
    """已登記的金鑰：[{name, key, dest, from}]（沒有來源限制時 from 是 any）。"""
    out = []
    for line in (read_text(relay_paths()[2]) or "").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[3].startswith("tp:"):
            m = re.search(r'permitopen="([^"]*)"', parts[0])
            f = re.search(r'from="([^"]*)"', parts[0])
            out.append({"name": parts[3][3:], "key": f"{parts[1]} {parts[2]}", "dest": m.group(1) if m else "",
                        "from": f.group(1) if f else "any"})
    return out


def expand_dest(dest):
    host, _, ports = dest.rpartition(":")
    lo, _, hi = ports.partition("-")
    return [f"{host}:{p}" for p in range(int(lo), int(hi or lo) + 1)]


def relay_setup(frm, dests, retarget=None):
    """建立或更新 tp-relay。已登記的金鑰的來源限制和 frm 不同（來源改了，或上次做到一半中斷）時要重新 add；
    retarget：下一站改了，已登記的金鑰都改成轉送到這個目的地。"""
    relay("setup", "--from", frm, *dests)
    allowed = [d for x in dests for d in expand_dest(x)]
    redo = [k for k in relay_keys() if (retarget and k["dest"] != retarget) or k["from"] != frm]
    if redo:
        say("已登記的同事要重新登記，才會套用新的設定（上面如果有「不一致」的注意事項，指的就是他們）：")
    for k in redo:
        dest = retarget or k["dest"]
        if dest in allowed:
            relay("add", k["name"], dest, k["key"])
        else:
            warn(f"{k['name']} 登記的目的地 {k['dest']} 不在新的設定裡，請重新登記")
    relay("check")


def relay_register(name, key, dest):
    """登記一把金鑰。同名的已經有別的金鑰或目的地時，先問再取代。回傳登記是否完成。"""
    keys = relay_keys()
    for k in keys:
        if k["key"] == key and k["name"] != name:
            raise Fail(f"這把公開金鑰已經登記在 {k['name']} 名下：同一把金鑰不能登記兩個名稱，請確認沒有貼錯")
    cur = next((k for k in keys if k["name"] == name), None)
    if cur and cur["key"] == key and cur["dest"] == dest:
        if cur["from"] == relay_current()[0]:
            ok(f"{name} 已經登記過了（只能轉送到 {dest}）")
            return True
        say(f"{name} 登記時的來源限制（{cur['from']}）和目前的設定不同，重新登記：")
    elif cur and cur["key"] != key:
        warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(cur['key'])}）。")
        if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
            say("沒有變更。")
            return False
    elif cur:
        warn(f"{name} 目前登記的目的地是 {cur['dest']}。")
        if not yes(f"改成 {dest}？"):
            say("沒有變更。")
            return False
    relay("add", name, dest, key)
    return True


def relay_remove():
    keys = relay_keys()
    if not keys:
        say("（還沒有登記任何人）")
        return
    names = [k["name"] for k in keys]
    say("已登記：" + "、".join(names))
    name = ask("要移除誰（直接按 Enter 取消）", "", empty_ok=True,
               check=lambda v: None if v in names else "沒有這個名稱")
    if not name or not yes(f"移除 {name}？之後這位同事就不能經過這一站"):
        return
    relay("remove", name)
    say("已經連上的連線不會因此中斷。跳板機的管理員已經在跳板機移除這位同事的話，他的連線已經斷了，不用再中斷。")
    if yes("立刻中斷已經連上的連線？這會中斷所有經過這一站的連線（跳板機的通道約 10 秒後自動重連，"
           "其他人下一次執行 tp 時也會自動重連）", False):
        if TEST:
            say(f"  （測試模式：不執行 pkill -u {relay_user()}）")
        else:
            run(["pkill", "-u", relay_user()], check=False)


def sshd_settings():
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    r = run([sshd, "-T", "-f", relay_paths()[0], "-C", "user=root,host=tp-check,addr=192.0.2.1"],
            check=False, capture=True, show=False)
    if r.returncode != 0:
        raise Fail("sshd -T 失敗：" + (r.stderr or "").strip())
    out = {}
    for line in r.stdout.splitlines():
        k, _, v = line.partition(" ")
        out.setdefault(k, []).append(v)
    return out


def local_ssh_port():
    return int(sshd_settings().get("port", ["22"])[0])


def local_hostkey():
    """這台 sshd 的主機公開金鑰（有 ed25519 就用 ed25519）。"""
    keys = []
    for f in sshd_settings().get("hostkey", []):
        parts = (read_text(f + ".pub") or "").split()
        if len(parts) >= 2:
            try:
                keys.append(ssh_key(" ".join(parts[:2]), HOSTKEY_TYPES))
            except ValueError:
                pass
    keys.sort(key=lambda k: not k.startswith("ssh-ed25519 "))
    if not keys:
        raise Fail("讀不到這台 sshd 的主機金鑰（sshd -T 列出的 hostkey 沒有對應的 .pub 檔）")
    return keys[0]
# ==== 轉送帳號（結束）====


# ==== 舊版 GPU 偵錯工具（dbg-*）：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同）====
# 更早的設定包 setup-gpu-server（01_gpu_server.py、02_jumper.py、03_model_server.py）在 GPU 伺服器上直接跑容器，
# 經跳板反向連到跑 Claude Code 的伺服器。它的機器名稱和現在不同（gpu_server、jumper、model_server），
# 哪一台裝過哪一部分不一定，所以每台移除時都檢查全部，只動找到的。
DBG_UNITS = ("dbg-gpu-uplink.service", "dbg-gpu-sshd.service")
DBG_FILES = ("/etc/systemd/system/dbg-gpu-uplink.service", "/etc/systemd/system/dbg-gpu-sshd.service",
             "/etc/sudoers.d/dbg-gpu", "/usr/local/sbin/dbg-container-exec", "/usr/local/libexec/dbg-ssh-command")
DBG_DIRS = ("/etc/dbg-gpu", "/etc/dbg-uplink", "/var/lib/dbg-uplink", "/var/lib/dbg-run")
DBG_USERS = ("dbg-uplink", "dbg-run", "dbg-hop", "dbg-relay")
DBG_KEYS = "/etc/ssh/dbg-keys"
DBG_ALLOW = "/etc/ssh/sshd_config.d/10-gpu-debug-allow.conf"     # 舊版的說明請管理員自己建立的
DBG_LABEL = "local.gpu-debug.setup"                             # 舊版建立的容器都有這個標籤
SSHD_MAIN = "/etc/ssh/sshd_config"


def dbg_blocks(text):
    """sshd_config 裡舊版加的區塊（# BEGIN gpu-debug dbg-hop … # END gpu-debug dbg-hop，dbg-relay 也一樣）。"""
    return re.findall(r"^# BEGIN gpu-debug (dbg-hop|dbg-relay)$", text or "", re.M)


def dbg_strip(text):
    for who in ("dbg-hop", "dbg-relay"):
        text = re.sub(rf"^# BEGIN gpu-debug {who}\n(?:.*\n)*?# END gpu-debug {who}(?:\n|\Z)", "", text, flags=re.M)
    return text


def dbg_sudoers_tmp():
    """舊版寫 /etc/sudoers.d/dbg-gpu 寫到一半中斷時留下的暫存檔（sudo 也會讀它們）。"""
    try:
        names = sorted(os.listdir(P("/etc/sudoers.d")))
    except OSError:
        return []
    return [f"/etc/sudoers.d/{n}" for n in names
            if re.fullmatch(r"tmp\w{6,}", n) and "dbg-container-exec" in (read_text(P(f"/etc/sudoers.d/{n}")) or "")]


def dbg_sshd():
    """拿掉 sshd_config 裡舊版的區塊和 10-gpu-debug-allow.conf；sshd -t 不通過就還原。"""
    path = P(SSHD_MAIN)
    old = read_text(path)
    allow = read_text(P(DBG_ALLOW))
    new = dbg_strip(old or "")
    if old is not None and new != old:
        write_file(SSHD_MAIN, new, os.stat(path).st_mode & 0o7777)
    if allow is not None:
        rm_path(DBG_ALLOW)
    r = run(["sshd", "-t", "-f", path], check=False, capture=True, show=False)
    if r.returncode != 0:
        if old is not None and new != old:
            write_file(SSHD_MAIN, old, os.stat(path).st_mode & 0o7777)
        if allow is not None:
            write_file(DBG_ALLOW, allow)
        raise Fail("拿掉舊版的 sshd 設定後，sshd -t 不通過（已經還原）：" + ((r.stderr or "") + (r.stdout or "")).strip())
    run(["systemctl", "try-reload-or-restart", "ssh.service"], check=False)
    if dbg_blocks(new):
        warn(f"{SSHD_MAIN} 裡還有舊版的區塊（少了 # END gpu-debug … 那一行）：請手動刪掉那個 Match User 區塊")


def dbg_found():
    """這台上舊版 GPU 偵錯工具留下的東西：([(說明, 動作, None)], [不會動的說明])。"""
    items, notes = [], []
    units = [u for u in DBG_UNITS if os.path.exists(P(f"/etc/systemd/system/{u}"))]
    if units:
        items.append(("舊版的服務 " + "、".join(units) + "（反向通道、容器入口的 sshd）",
                      lambda: run(["systemctl", "disable", "--now", *units], check=False), None))
    names = []
    if shutil.which("docker"):
        r = run(["docker", "ps", "-a", "--filter", f"label={DBG_LABEL}", "--format", "{{.Names}}"],
                check=False, capture=True, show=False)
        names = sorted((r.stdout or "").split()) if r.returncode == 0 else []
    if names:
        items.append((f"舊版建立的容器：{'、'.join(names)}（裡面在跑的程式會停掉；掛進去的專案資料夾不會動）",
                      lambda: run(["docker", "rm", "-f", *names]), None))
    blocks = dbg_blocks(read_text(P(SSHD_MAIN)))
    if blocks or os.path.exists(P(DBG_ALLOW)):
        what = [f"{SSHD_MAIN} 裡的 Match User {b} 區塊" for b in blocks]
        what += [DBG_ALLOW] if os.path.exists(P(DBG_ALLOW)) else []
        items.append(("舊版的 sshd 設定：" + "、".join(what) + "（改完先用 sshd -t 檢查，不通過就還原）", dbg_sshd, None))
    users = [u for u in DBG_USERS if user_exists(u)]
    keys = [f"{DBG_KEYS}/{u}" for u in ("dbg-hop", "dbg-relay") if os.path.exists(P(f"{DBG_KEYS}/{u}"))]
    if users or keys:
        def drop():
            for u in users:
                drop_user(u)
            for k in keys:
                rm_path(k)
            rmdir_empty(DBG_KEYS)
        items.append(("舊版的帳號和金鑰：" + "、".join(users + keys) + "（它們的連線會中斷）", drop, None))
    files = [f for f in DBG_FILES + DBG_DIRS if os.path.exists(P(f))] + dbg_sudoers_tmp()
    if files:
        try:
            work = json.loads(read_text(P("/etc/dbg-gpu/settings.json")) or "{}").get("work")
        except (ValueError, AttributeError):
            work = None
        if work:
            notes.append(f"舊版的專案資料夾 {work} 和裡面的 debug/ 不會動（舊帳號刪掉以後，那些檔案的擁有者會顯示成數字）")

        def rm_files():
            for f in files:
                rm_path(f)
            run(["systemctl", "daemon-reload"])
        items.append(("舊版的檔案：" + "、".join(files), rm_files, None))
    if os.path.exists(P(SSHD_MAIN + ".before-gpu-debug")):
        notes.append(f"{SSHD_MAIN}.before-gpu-debug 是舊版第一次修改 sshd_config 前的備份，確認不需要以後可以刪掉")
    return items, notes
# ==== 舊版 GPU 偵錯工具（結束）====


ROLES_NAME = {"jump": "跳板機", "claude": "Claude 伺服器"}
OPT = "/opt/tp-gpu"            # Claude Code 伺服器上放同事用的 install-tp.py、tp 和設定碼
INSTALL = f"python3 -I {OPT}/install-tp.py"
# 跳板機的通道：每位同事一個 tp-tunnel@<名稱>.service，以帳號 tp-tunnel 執行 ssh，主動連到 Switch
# （嚴格核對 Switch 的主機金鑰），在這台的 127.0.0.1:<入口埠> 等連線，經 Switch 轉到這位同事的容器。
# 入口埠 = ENTRY_OFFSET + 容器埠（例如容器埠 2222 → 入口 127.0.0.1:24222）。
# Switch 的位址、主機金鑰和每位同事的通道私鑰只在這台的 TUNNEL_DIR；設定碼、連線碼和同事的 SSH 設定裡
# 只有這台跳板和同事自己的入口埠。
ENTRY_HOST = "127.0.0.1"
ENTRY_OFFSET = 22000
TUNNEL_DIR = "/etc/tp-tunnel"
TUNNEL_UNIT = "tp-tunnel@.service"
TUNNEL_USER = os.environ.get("TP_TUNNEL_USER", "tp-tunnel") if TEST else "tp-tunnel"
TUNNEL_WAIT = int(os.environ.get("TP_TEST_TUNNEL_WAIT", "30")) if TEST else 30   # 啟動通道後最多等幾秒
NOLOGIN = ("/usr/sbin/nologin", "/sbin/nologin", "/bin/false", "/usr/bin/false")
# 上一版在這台開的本機轉送埠（直接轉到 Switch 的 SSH 埠）：這一版不用，有的話移除
OLD_PROXY_FILES = ("/etc/systemd/system/tp-switch-proxy@.socket", "/etc/systemd/system/tp-switch-proxy@.service",
                   "/etc/default/tp-switch-proxy")
# 從 Claude Code 伺服器的來源（st["claude"]）只能登入轉送帳號；00-tp-relay.conf 由 setup-relay.sh 管理，不動
CLAUDE_SOURCE_CONF = "/etc/ssh/sshd_config.d/00-tp-claude-source.conf"
# 直連：GPU 伺服器在這台的 127.0.0.1 開的埠（說明見「直連」那一段），和走直連的同事的入口 tp-entry@
DIRECT_OFFSET = 24000          # 直連的埠 = DIRECT_OFFSET + 容器埠（例如容器埠 2222 → 127.0.0.1:26222）
DIRECT_ADMIN = 26022           # 管理員登入 GPU 伺服器用的埠
DIRECT_CONF = "/etc/ssh/sshd_config.d/00-tp-direct.conf"
DIRECT_KEYS = "/etc/ssh/tp-direct/authorized_keys"
ENTRY_DIR = "/etc/tp-entry"
ENTRY_UNITS = ("tp-entry@.socket", "tp-entry@.service")


# ==== 直連的代碼和帳號：gpu-side.py、claude-side.py 共用這一段（兩個檔案的這一段要完全相同；只在 GPU、跳板角色包）====
# 直連（R2.3.0 起）：GPU 伺服器主動用 SSH 連到跳板機，同事和管理員的連線沿著它進來，不經 Switch 和 VPN。
# 兩台各給對方一個代碼，GPU 伺服器先產生：
#   直連金鑰碼  GPU 伺服器 → 跳板機：兩把公開金鑰（同事用、管理用）、出口 IP、GPU 伺服器自己的 SSH 主機金鑰、容器埠的範圍
#   直連碼      跳板機 → GPU 伺服器：跳板機的 IP、SSH 埠、主機金鑰、直連帳號、直連在跳板機本機等連線的埠
# 不放進上面三個檔案共用的那一段：Claude、Switch、build 角色包用不到，它們的內容也就不變。
DIRECT_USER = os.environ.get("TP_DIRECT_USER", "tp-direct") if TEST else "tp-direct"
DIRECT_SHELL = "/usr/sbin/nologin"
CODE_NAMES.update(DKEY="直連金鑰碼", DIRECT="直連碼")
CODE_FROM.update(DKEY="GPU 伺服器的管理員用 gpu-side.py 產生", DIRECT="跳板機的管理員用 claude-side.py 產生")
CODE_FIELDS.update(
    DKEY={"from": valid_from, "users": _ED25519, "admin": _ED25519, "hostkey": _key_field(HOSTKEY_TYPES),
          "first": valid_port, "last": valid_port},
    DIRECT={"jump": valid_ipv4, "port": valid_port, "hostkey": _key_field(HOSTKEY_TYPES), "user": valid_name,
            "listen": valid_port, "admin": valid_port})
_code_summary = code_summary


def code_summary(kind, d):
    if kind == "DKEY":
        return [f"GPU 伺服器的出口 IP（跳板機看到的來源）：{d['from']}",
                f"直連的公開金鑰指紋：同事用 {fingerprint(d['users'])}，管理用 {fingerprint(d['admin'])}",
                f"GPU 伺服器的主機金鑰指紋：{fingerprint(d['hostkey'])}",
                f"容器埠：{d['first']}–{d['last']}"]
    if kind == "DIRECT":
        return [f"跳板機：{d['jump']}，SSH 埠 {d['port']}，主機金鑰指紋 {fingerprint(d['hostkey'])}",
                f"直連帳號：{d['user']}",
                f"在跳板機本機等連線的埠：同事用從 {d['listen']} 起，管理用 {d['admin']}"]
    # 上面那一段三個檔案共用、不改它：走直連時通道金鑰用不到，只在這裡換說明
    return [x.replace("（跳板機上的通道服務用它登入 Switch）", "（經 Switch 時用它登入 Switch，走直連時用不到）")
            for x in _code_summary(kind, d)]


def direct_account():
    """直連用的帳號 tp-direct（兩台各有一個）：系統帳號，不能登入、沒有家目錄、沒有可用的密碼。回傳 (uid, gid)。"""
    try:
        pw = pwd.getpwnam(DIRECT_USER)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--home-dir", "/nonexistent", "--no-create-home",
             "--shell", DIRECT_SHELL, "--comment", "tp GPU direct connection (ssh forwarding only)", DIRECT_USER])
        run(["usermod", "-p", "*", DIRECT_USER])
        pw = pwd.getpwnam(DIRECT_USER)
        ok(f"建立帳號 {DIRECT_USER}（shell 是 {DIRECT_SHELL}，沒有可用的密碼）")
    else:
        if not TEST and pw.pw_shell != DIRECT_SHELL:
            raise Fail(f"已經有帳號 {DIRECT_USER}，它的 shell 是 {pw.pw_shell}，不是這個腳本建立的。請先確認這個帳號的用途")
    return pw.pw_uid, pw.pw_gid


def journal_tail(unit, n=8):
    """unit 在 journal 裡最後幾行（去掉空行）。"""
    r = run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "cat"], check=False, capture=True, show=False)
    return [x for x in (r.stdout or "").splitlines() if x.strip()]
# ==== 直連的代碼和帳號（結束）====


# ======================================================================
# 跳板機
# ======================================================================
JUMP_STEPS = ("claude", "from", "relay", "site")            # 進度紀錄裡步驟的名稱
ROUTES = {"direct": "直連", "switch": "經 Switch"}


def jump_role():
    begin("jump", "跳板機")
    st = load_state()
    jp_upgrade_names(st, JUMP_STEPS)
    offer_remove_other_kits()
    if "relay" in st["done"] and not st.get("tunnel"):
        # 舊版由 Claude Code 伺服器直接和 Switch 做 SSH 握手：改成這台的通道服務，重新做這兩步
        say("這一版改成：這台跳板上的通道服務主動連到 Switch（由這台核對 Switch 的主機金鑰），")
        say("每位同事一個本機入口埠，只通到他的容器；設定碼和同事的 SSH 設定裡不再有 Switch。")
        say("要再貼一次 Switch 碼（或改選直連）、產生新的設定碼；每位同事要重新開通（同事碼 → 申請碼 → 開通碼 → 連線碼）。")
        st["done"] = [k for k in st["done"] if k not in ("relay", "site")]
        st.pop("switch", None)          # 舊版的 Switch 碼內容不同，不能沿用
        save_state(st)
    route = jp_route(st)
    if route == "switch" and "from" in st["done"] and "relay" not in st["done"] and st.get("from"):
        say("等待 Switch 碼。以下是原來的跳板碼，需要時可再交給 Switch 的管理員。")
        jp_show_from(st)
    jp_refresh_notes(st)
    # 兩條路線的 relay 這一步都會建立轉送帳號 tp-relay；直連沒有 from 這一步
    run_steps(st, [("claude", "Claude Code 伺服器的 IP：轉送帳號只接受從那台登入", jp_claude)] + ([
        ("relay", "貼上直連金鑰碼：準備直連（由 GPU 伺服器連到這台）、建立轉送帳號 tp-relay（只能轉到同事的入口埠）",
         lambda st: jp_direct_setup(st, first=True)),
    ] if route == "direct" else [
        ("from", "跳板機的出口 IP：產生跳板碼，交給 Switch 的管理員", jp_from),
        ("relay", "貼上 Switch 碼：準備通道服務（由這台連到 Switch）、建立轉送帳號 tp-relay（只能轉到同事的入口埠）",
         jp_relay),
    ]) + [("site", "產生設定碼，交給 Claude Code 伺服器", jp_site)])
    if "route" in st:
        # 第一次設定剛做完。之後走哪條路線看 st["switch"]、st["direct"]；只用直連的，紀錄和停用 Switch 以後的跳板機相同
        st.pop("route")
        st["done"] = list(JUMP_STEPS)
        save_state(st)
    jp_claude_source_missing(st)
    for name, u in removing(st):
        warn(unfinished(name, u))
    if route == "direct" and entry_free(DIRECT_OFFSET + st["direct"]["first"]):
        say("直連現在沒有連上，連上以後才能開通同事：請 GPU 伺服器的管理員貼上直連碼。選 13 看狀態，也可以再印一次直連碼。")
    say("新增同事：選 1 貼上同事碼，把申請碼交給 GPU 伺服器的管理員；拿到開通碼"
        + ("（Switch 的管理員登記後轉來；走直連的由 GPU 伺服器的管理員直接交來）" if st.get("switch") and st.get("direct")
           else "（Switch 的管理員登記後轉來）" if st.get("switch") else "（GPU 伺服器的管理員直接交來）")
        + "後選 2 貼上，把連線碼交給同事。")
    menu = [
        ("1", "登記同事（貼上同事碼 → 申請碼交給 GPU 伺服器的管理員）", lambda: jp_register(st)),
        ("2", "開通同事（貼上開通碼 → 連線碼交給同事）", lambda: jp_grant(st)),
        ("3", "移除同事", lambda: jp_remove(st)),
        ("4", "列出同事和通道", lambda: jp_list(st)),
        ("5", "檢查設定（到 GPU 伺服器的路線、每位同事的入口）", lambda: jp_check(st)),
        ("6", "再印一次某位同事的申請碼或連線碼", lambda: jp_show_user(st)),
        ("7", "再印一次跳板碼", lambda: jp_show_from(st)),
        ("8", "再印一次設定碼", lambda: jp_show_site(st)),
        ("9", "Switch 碼換了（貼上新的 Switch 碼）" if st.get("switch") else "再加上 Switch（貼上 Switch 碼）",
         lambda: jp_switch(st)),
        ("10", "Claude Code 伺服器的 IP 改了", lambda: jp_claude_changed(st)),
        ("11", "跳板機的出口 IP 改了（產生新的跳板碼）", lambda: jp_from(st, again=True)),
        ("12", "這台跳板的位址或 SSH 埠改了（產生新的設定碼）", lambda: jp_site(st)),
        ("13", "直連（GPU 伺服器主動連到這台，不經 Switch）", lambda: jp_direct(st)),
    ]
    # 不使用 Switch 時（從頭就沒有，或停用以後下次執行時），不列出只和 Switch 有關的兩項（跳板碼）
    menu_loop("跳板機", [m for m in menu if st.get("switch") or m[0] not in ("7", "11")])


def jp_route(st):
    """這台到 GPU 伺服器的路線："direct"（直連）或 "switch"（經 Switch）。第一次設定時選；那條路線還沒設定好以前
    （例如還在等對方的代碼），每次執行都可以改選。設定好以後不再問：另一條路線從選單加上，也從選單停用。"""
    if "relay" in st["done"]:
        return "direct" if st.get("direct") and not st.get("switch") else "switch"
    now = st.get("route") or ("switch" if st.get("from") else None)
    c = choose("這台到 GPU 伺服器走哪條路線？"
               + (f"（上次選了{ROUTES[now]}，還沒設定好；直接按 Enter 照舊）" if now else ""),
               [("1", "直連：GPU 伺服器主動用 SSH 連到這台，不需要 Switch"),
                ("2", "經 Switch：這台連到 Switch，再由 Switch 經 VPN 連到 GPU 伺服器")])
    if c == "q" and not now:
        raise Stop("還沒選路線")
    route = {"1": "direct", "2": "switch"}.get(c, now)
    if route != st.get("route"):
        st["route"] = route
        save_state(st)
    return route


def jp_upgrade_names(st, keys):
    """舊版設定包的進度紀錄有兩項用的是別的名稱：從內容認出來，改用這一版的名稱。
    Switch 碼的內容：欄位和 Switch 碼完全相同的那一項。完成的步驟：不是這一版的步驟名稱的，就是舊版的名稱；
    其中「跳板機的出口 IP」這一步的值一直記在 st["from"]，所以有 st["from"] 時，這一步算已完成。"""
    changed = []
    fields = CODE_FIELDS["SWITCH"]
    for k, v in list(st.items()):
        if (k != "switch" and "switch" not in st and isinstance(v, dict) and set(v) == set(fields)
                and all(fields[f](v[f]) for f in fields)):
            st["switch"] = st.pop(k)
            changed.append("Switch 碼的內容")
    odd = [k for k in st["done"] if k not in keys]
    if odd:
        if "from" in st and "from" not in st["done"]:
            st["done"].append("from")
        st["done"] = [k for k in st["done"] if k in keys]
        changed.append("完成的步驟")
    if changed:
        save_state(st)
        say(f"進度紀錄裡舊版的名稱改成這一版的名稱：{'、'.join(changed)}")
        log(f"進度紀錄：{'、'.join(changed)}改用這一版的名稱")


def jp_refresh_notes(st):
    """換了新版設定包以後：通道的設定檔只差在說明文字時，直接換成這一版的（設定沒變，通道不用重新啟動）。
    設定本身不同時不動這裡，由「檢查設定」處理（要重新啟動通道）。"""
    for unit in ENTRY_UNITS if st.get("direct") else ():
        text = read_text(os.path.join(KIT, "claude-side", "systemd", unit))
        if text and refresh_notes(f"/etc/systemd/system/{unit}", text, extra=r"Description="):
            run(["systemctl", "daemon-reload"])
    if not (st.get("switch") and st.get("tunnel") and "relay" in st["done"]):
        return
    t = st["switch"]
    _, gid = tunnel_account()
    done = refresh_notes(f"{TUNNEL_DIR}/ssh_config", tunnel_conf_text(t), 0o640, gid=gid)
    unit = read_text(os.path.join(KIT, "claude-side", "systemd", TUNNEL_UNIT))
    if unit and refresh_notes(f"/etc/systemd/system/{TUNNEL_UNIT}", unit, extra=r"Description="):
        run(["systemctl", "daemon-reload"])
        done = True
    for name, u in granted(st):
        if not on_direct(u):
            done = refresh_notes(f"{TUNNEL_DIR}/users/{name}.env", tunnel_env_text(name, u["entry"], t, u["port"]),
                                 0o640) or done
    if done:
        ok("上面的檔案換成這一版的說明文字（設定沒變，通道不用重新啟動）")


def jp_claude(st):
    say("同事在 Claude Code 伺服器上執行 tp 時，連線先到這台跳板。轉送帳號 tp-relay 只接受從那台伺服器來的連線，")
    say("由跳板與網路管理員從受控記錄確認實際來源 IP。不要在 Claude 端建立可登入跳板 Shell 的帳號或金鑰。")
    st["claude"] = ask("Claude Code 伺服器的 IP（多個用逗號分開，也可以寫網段）", st.get("claude"), check=check_from)


def jp_from(st, again=False):
    say("Switch 只接受從這台跳板機來的連線。要填的是這台跳板連到網際網路時的出口 IP（Switch 看到的來源）：")
    say("不知道的話問網路管理員；也可以在這台執行 curl -4 https://ifconfig.me 查（會連到外部網站，請依公司規定）。")
    while True:
        v = ask("跳板機的出口 IP（多個用逗號分開，也可以寫網段）", st.get("from"), check=check_from)
        if not is_private(v):
            break
        warn(f"{v} 是私有位址。Switch 在雲端時，看到的是公開的出口 IP；除非這台跳板機和 Switch 之間有專線或 VPN，否則要填公開 IP。")
        if yes("仍用這個位址？", False):
            break
    st["from"] = v
    save_state(st)
    jp_show_from(st)
    if again:
        say("請 Switch 的管理員在 Switch 上執行 gpu-side.py，選「跳板機的出口 IP 改了」，貼上這個跳板碼。"
            "在那之前，這台的通道都連不上 Switch。")
    else:
        say("請 Switch 的管理員在 Switch 上執行 gpu-side.py，貼上這個跳板碼；對方會回傳一個 Switch 碼。")
        say("可以在下面等著貼上 Switch 碼，也可以先按 Enter 離開，拿到後再執行一次這個腳本。")


def jp_show_from(st):
    code_show("JUMP", {"from": st["from"]}, "Switch 的管理員")


# ---- 通道（tp-tunnel@<同事>.service）----

def unit_of(name):
    return f"tp-tunnel@{name}.service"


def entry_range(t):
    """轉送帳號 tp-relay 能轉送到的入口埠範圍（每位同事的金鑰再限制到自己的入口埠）。"""
    return f"{ENTRY_HOST}:{ENTRY_OFFSET + t['first']}-{ENTRY_OFFSET + t['last']}"


def check_switch_code(t):
    if not t["first"] <= t["last"] or t["last"] - t["first"] >= 100 or ENTRY_OFFSET + t["last"] > 65535:
        raise Fail(f"Switch 碼的容器埠範圍 {t['first']}–{t['last']} 不能用（這台的入口埠是 {ENTRY_OFFSET} + 容器埠，"
                   "範圍最多 100 個埠）：請 Switch 的管理員確認 gpu-side.py 開頭的 PORT_FIRST、PORT_LAST")


def tunnel_account():
    """通道服務用的帳號 tp-tunnel：系統帳號，不能登入、沒有家目錄、沒有可用的密碼。回傳 (uid, gid)。"""
    try:
        pw = pwd.getpwnam(TUNNEL_USER)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--home-dir", "/nonexistent", "--no-create-home",
             "--shell", "/usr/sbin/nologin", "--comment", "tp GPU tunnel (ssh client only)", TUNNEL_USER])
        run(["usermod", "-p", "*", TUNNEL_USER])
        pw = pwd.getpwnam(TUNNEL_USER)
        ok(f"建立帳號 {TUNNEL_USER}（shell 是 /usr/sbin/nologin，沒有可用的密碼）")
    else:
        if not TEST and pw.pw_shell not in NOLOGIN:
            raise Fail(f"已經有帳號 {TUNNEL_USER}，它的 shell 是 {pw.pw_shell}，不是這個腳本建立的。請先確認這個帳號的用途")
    return pw.pw_uid, pw.pw_gid


def tunnel_conf_text(t):
    d = P(TUNNEL_DIR)       # 測試時在 TP_SETUP_TEST 底下
    return "\n".join([
        "# 由 claude-side.py 產生，不要手動修改（貼上新的 Switch 碼時會覆寫）。",
        "# 這台跳板的通道服務 tp-tunnel@<同事>.service 用這個設定連到 Switch：",
        f"#   ssh -F {d}/ssh_config -i {d}/keys/<同事> -N -L 127.0.0.1:<入口埠>:<GPU 伺服器>:<容器埠> tp-switch",
        "# Switch 的主機金鑰來自 Switch 碼，寫在 known_hosts：不符合就不連線，也不會自動接受新的金鑰。",
        "# 用 -F 指定這個檔案時，ssh 不讀 /etc/ssh/ssh_config 和 ~/.ssh/config。",
        "Host tp-switch",
        f"  HostName {t['switch']}",
        f"  Port {t['port']}",
        f"  User {relay_user()}",
        "  HostKeyAlias tp-switch",
        f"  UserKnownHostsFile {d}/known_hosts",
        "  GlobalKnownHostsFile /dev/null",
        "  StrictHostKeyChecking yes",
        "  UpdateHostKeys no",
        "  CheckHostIP no",
        "  IdentitiesOnly yes",
        "  IdentityAgent none",
        "  AddKeysToAgent no",
        "  PubkeyAuthentication yes",
        "  PasswordAuthentication no",
        "  KbdInteractiveAuthentication no",
        "  HostbasedAuthentication no",
        "  PreferredAuthentications publickey",
        "  BatchMode yes",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  PermitLocalCommand no",
        "  RequestTTY no",
        "  ControlMaster no",
        "  ControlPath none",
        "  GatewayPorts no",
        "  ExitOnForwardFailure yes",
        "  ServerAliveInterval 15",
        "  ServerAliveCountMax 3",
        "  ConnectTimeout 15",
        "  LogLevel INFO",
        "",
    ])


def tunnel_dirs():
    """帳號 tp-tunnel 和 /etc/tp-tunnel。每位同事的通道金鑰放在這裡；只用直連時也要有：申請碼、開通碼的格式裡有它。回傳 gid。"""
    _, gid = tunnel_account()
    for d in (TUNNEL_DIR, f"{TUNNEL_DIR}/keys", f"{TUNNEL_DIR}/users"):
        mkdir(d, 0o750, 0, gid)
    return gid


def tunnel_setup(t):
    """帳號 tp-tunnel、/etc/tp-tunnel（Switch 的位址和主機金鑰）、通道服務的 unit 檔。回傳設定是否改了。"""
    src = os.path.join(KIT, "claude-side", "systemd", TUNNEL_UNIT)
    if not os.path.isfile(src):
        raise Fail(f"找不到 {src}：請重新取得完整的跳板專用包")
    if not shutil.which("ssh"):
        raise Fail("這台沒有 ssh 指令：請先安裝 openssh-client（sudo apt-get install openssh-client）")
    gid = tunnel_dirs()
    changed = _put(f"{TUNNEL_DIR}/ssh_config", tunnel_conf_text(t).encode(), 0o640, 0, gid)
    changed = _put(f"{TUNNEL_DIR}/known_hosts", f"tp-switch {t['hostkey']}\n".encode(), 0o640, 0, gid) or changed
    changed = install_file(src, f"/etc/systemd/system/{TUNNEL_UNIT}") or changed
    run(["systemctl", "daemon-reload"])
    return changed


def tunnel_pub(name):
    """這位同事的通道金鑰的公開金鑰（從私鑰算出來）；還沒產生時回傳 None。"""
    path = P(f"{TUNNEL_DIR}/keys/{name}")
    if not os.path.exists(path):
        return None
    r = run(["ssh-keygen", "-y", "-f", path], check=False, capture=True, show=False)
    try:
        return ssh_key((r.stdout or "").strip())
    except ValueError:
        raise Fail(f"讀不出 {TUNNEL_DIR}/keys/{name} 的公開金鑰：{(r.stderr or '').strip()}。"
                   f"可以選「移除同事」移除 {name} 後重新登記") from None


def tunnel_key(name):
    """這位同事的通道金鑰（回傳公開金鑰）；沒有就在這台產生。私鑰只在這台，不會印出或交給任何人。"""
    pub = tunnel_pub(name)
    if pub:
        return pub
    uid, gid = tunnel_account()
    path = P(f"{TUNNEL_DIR}/keys/{name}")
    tmp = path + ".tp-new"
    for f in (tmp, tmp + ".pub"):
        if os.path.exists(f):
            os.remove(f)
    run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"tp-tunnel:{name}", "-f", tmp], capture=True, show=False)
    os.remove(tmp + ".pub")
    os.chmod(tmp, 0o600)
    if not TEST:
        os.chown(tmp, uid, gid)
    os.replace(tmp, path)
    say(f"  產生 {name} 的通道金鑰 {TUNNEL_DIR}/keys/{name}（私鑰只在這台）")
    log(f"產生通道金鑰 {TUNNEL_DIR}/keys/{name}")
    return tunnel_pub(name)


def entry_free(port):
    """127.0.0.1 的這個埠現在沒有程式在等連線。"""
    s = socket.socket()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((ENTRY_HOST, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def entry_closed(port):
    """確定 127.0.0.1 的這個埠不收連線了。先看有沒有程式在等連線，沒有才真的連一次：入口還開著時連上去，
    systemd 會把轉送的程式又啟動起來。"""
    if not entry_free(port):
        return False
    try:
        socket.create_connection((ENTRY_HOST, port), timeout=5).close()
    except ConnectionRefusedError:
        return True
    except OSError:
        pass
    return False


def tunnel_env_text(name, entry, t, port):
    return (f"# claude-side.py 寫入，不要手動修改：{name} 的通道。入口 {ENTRY_HOST}:{entry} → Switch → "
            f"{t['server']}:{port}（{name} 的容器）\nTP_FORWARD={ENTRY_HOST}:{entry}:{t['server']}:{port}\n")


def tunnel_start(name, entry, t, port):
    """寫入這位同事的通道設定（入口埠和目的地），啟用並重新啟動他的通道服務。"""
    write_file(f"{TUNNEL_DIR}/users/{name}.env", tunnel_env_text(name, entry, t, port), 0o640)
    run(["systemctl", "enable", unit_of(name)])
    run(["systemctl", "restart", unit_of(name)])


# 停掉一個單元要看兩件事：指令有沒有成功，和 systemd 記的實際狀態。指令說成功但沒有停、查不到狀態，都不算停了。
# 下面幾個函式回傳的是「沒有做到的事」（給人看的句子），空的才是確認停了：呼叫的人要看，不能當成一定成功。

def systemctl(*args):
    """執行 systemctl，回傳失敗的原因；成功時是空字串。"""
    try:
        r = run(["systemctl", *args], check=False, capture=True, timeout=200)     # 停不下來的程式，systemd 自己最多等 180 秒
    except Fail as e:
        return str(e)
    said = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
    return f"systemctl {args[0]} 結束碼 {r.returncode}{'：' + said[0] if said else ''}" if r.returncode else ""


def unit_state(unit):
    """systemd 記的實際狀態：systemctl show 的幾項，加上 running（還在執行，或還有留下的程式）。查不到，或看不出來時是 None。
    程式停不下來、systemd 等到逾時的時候，systemctl stop 照樣回報成功，單元記成 failed、MainPID 是 0，程式卻還在：所以也看單元裡還有沒有程式。
    有一項說有就是有；說沒有的，要每一項都回答了才算：少了一項是不知道，不能當成 0。
    沒有自己的程式的，不用回答程式的那三項：socket（轉送的程式在它的 service 裡），和 systemd 說沒有、也沒有在執行的單元。"""
    try:
        r = run(["systemctl", "show", "-p", "LoadState,ActiveState,MainPID,TasksCurrent,ControlGroup,UnitFileState", unit],
                check=False, capture=True, show=False, timeout=30)
    except Fail:
        return None
    v = dict(x.split("=", 1) for x in (r.stdout or "").splitlines() if "=" in x)
    if r.returncode or not v.get("LoadState") or not v.get("ActiveState") or "UnitFileState" not in v:
        return None
    if unit.endswith(".socket") or (v["LoadState"], v["ActiveState"]) == ("not-found", "inactive"):
        v = {"MainPID": "0", "TasksCurrent": "[not set]", "ControlGroup": "", **v}      # 有回答的還是照回答的
    pid, n, group = v.get("MainPID", ""), v.get("TasksCurrent", ""), v.get("ControlGroup")
    left = n != "0" if n.isdigit() and int(n) < 1 << 63 else bool(group)    # 沒有在計數（[not set]，舊版是最大的數）時，看它的 cgroup 還在不在
    v["running"] = v["ActiveState"] not in ("inactive", "failed") or pid.isdigit() and pid != "0" or left
    whole = pid.isdigit() and (n.isdigit() or n == "[not set]") and group is not None
    return v if v["running"] or whole else None


def unit_running(unit):
    """unit 還在執行，或還有留下的程式嗎；查不到時是 None。"""
    s = unit_state(unit)
    return s and s["running"]


def unit_at_boot(unit):
    """重新開機後 unit 會自己啟動嗎（systemd 記的，和 *.wants/ 裡的連結）；查不到時是 None。"""
    s = unit_state(unit)
    return s and (s["UnitFileState"].startswith("enabled") or bool(unit_wants([unit])))


def unit_off(verb, unit):
    """verb 是 stop（停掉 unit）或 disable（取消開機時啟動），做完再核對實際狀態。回傳沒有做到的事，做到了是空字串。
    已經是那樣的不再下指令：做到一半再做一次時，不會因為重複而失敗。"""
    still, text = (unit_running, "還在執行") if verb == "stop" else (unit_at_boot, "重新開機後還會自己啟動")
    if still(unit) is False:
        return ""
    said, now = systemctl(verb, unit), still(unit)
    if now is False and not said:
        return ""
    return (f"查不到 {unit} 完整的狀態，不能確認" if now is None else f"{unit} {text}" if now else
            f"{unit} 的狀態已經對了，但是指令說失敗：再做一次確認") + (f"（{said}）" if said else "")


def tunnel_stop(name):
    """停掉這位同事的通道，並取消開機時啟動。回傳沒有做到的事。"""
    return [x for x in (unit_off("stop", unit_of(name)), unit_off("disable", unit_of(name))) if x]


def tunnel_probe(entry, hostkey):
    """經入口埠連到容器，核對主機金鑰。回傳 ok、down（入口沒有在等連線：通道沒有連上 Switch）、
    silent（入口收下了連線，但沒有收到 SSH：Switch 不肯轉送，或連不到容器）、wrong（收到的主機金鑰不是這個容器的）。"""
    try:
        socket.create_connection((ENTRY_HOST, entry), timeout=5).close()
    except OSError:
        return "down"
    got = keyscan(ENTRY_HOST, entry, hostkey.split()[0])
    if hostkey in got:
        return "ok"
    return "wrong" if got else "silent"


def tunnel_wait(entry, hostkey):
    """通道剛啟動：等它連上 Switch，最多 TUNNEL_WAIT 秒。"""
    deadline = time.monotonic() + TUNNEL_WAIT
    while True:
        r = tunnel_probe(entry, hostkey)
        if r in ("ok", "wrong") or time.monotonic() > deadline:
            return r
        time.sleep(2)


# 通道的 ssh 在 journal 裡的訊息 → 原因（由新到舊找第一個對得上的）
TUNNEL_HINTS = [
    (("Permission denied", "Too many authentication failures"),
     "Switch 不接受這位同事的通道金鑰：Switch 的管理員還沒在 Switch 上登記他的開通碼（Switch 的 gpu-side.py 選「登記同事」），"
     "或 Switch 設定的跳板機的出口 IP 不對"),
    (("Host key verification failed", "REMOTE HOST IDENTIFICATION", "HOST KEY"),
     "Switch 的主機金鑰和 Switch 碼裡的不同，通道拒絕連線：請和 Switch 的管理員核對。Switch 換過主機金鑰的話，請對方給新的 Switch 碼，"
     "選「Switch 碼換了」貼上。不要自己改 known_hosts"),
    (("administratively prohibited",),
     "Switch 不肯轉送到這位同事的容器：Switch 登記的目的地和開通碼不同。請 Switch 的管理員在 Switch 上重新貼上他的開通碼"),
    (("connect failed",),
     "Switch 連不到這位同事的容器：VPN、GPU 伺服器的防火牆或轉送服務、VM 或容器沒有開。"
     "請 Switch 的管理員確認 Switch 連得到 GPU 伺服器，GPU 伺服器的管理員檢查 GPU 伺服器和 VM（gpu-side.py 選「檢查」）"),
    (("Address already in use", "cannot listen to port", "Could not request local forwarding"),
     "入口埠被別的程式佔用了"),
    (("timed out", "No route to host", "Network is unreachable", "Could not resolve"),
     "連不到 Switch：Switch 的雲端防火牆沒有開放跳板機的出口 IP、Switch 的位址不對，或這台不能連到外面"),
    (("Connection refused",), "Switch 拒絕連線：SSH 埠不對，或 Switch 的 SSH 沒開"),
    (("Connection closed", "Connection reset"), "Switch 中斷了連線：可能是 Switch 設定的跳板機的出口 IP 不對，或 Switch 的 SSH 有問題"),
]


def tunnel_report(name, result, entry):
    """說明通道哪裡不通，附上 journal 最後幾行。"""
    unit = unit_of(name)
    lines = journal_tail(unit)
    hint = next((h for line in reversed(lines) for pats, h in TUNNEL_HINTS if any(p in line for p in pats)), None)
    if result == "wrong":
        warn(f"{name}：經入口 {ENTRY_HOST}:{entry} 收到的主機金鑰不是他的容器的（開通碼裡的）。可能容器重建過"
             "（請 GPU 伺服器的管理員再產生一次開通碼，經 Switch 的管理員轉來後，選「開通同事」貼上），或入口埠被別的程式佔用。"
             "同事連線時會因為主機金鑰不符被拒絕，不會連到別的地方。")
        return
    if result == "down":
        warn(f"{name}：通道沒有連上 Switch（入口 {ENTRY_HOST}:{entry} 沒有在等連線）。")
    else:
        warn(f"{name}：通道連上了 Switch，但沒有轉到他的容器（入口 {ENTRY_HOST}:{entry} 收下連線後沒有收到 SSH）。")
    if hint:
        say(f"  → {hint}")
    elif result == "silent":
        say("  → Switch 不肯轉送（登記的目的地不對），或連不到容器（VPN、GPU 伺服器、VM、容器）：請 Switch 的管理員和 GPU 伺服器的管理員檢查")
    if lines:
        say(f"  {unit} 最後的訊息：")
        for x in lines[-5:]:
            say("    " + x)
    say(f"  看更多：sudo journalctl -u {unit} -n 50")


def remove_old_proxy(st):
    """上一版在這台開的本機轉送埠 tp-switch-proxy（直接轉到 Switch 的 SSH 埠）：停掉並移除，不留舊的路線。"""
    port = st.get("proxy_port")
    files = [f for f in OLD_PROXY_FILES if os.path.exists(P(f))]
    if port is None and not files:
        return
    say("移除上一版的本機轉送埠 tp-switch-proxy（直接轉到 Switch 的 SSH 埠，這一版不使用）：")
    if port is not None:
        run(["systemctl", "disable", "--now", f"tp-switch-proxy@{port}.socket", f"tp-switch-proxy@{port}.service"],
            check=False)
    for f in files:
        os.remove(P(f))
        say(f"  刪除 {f}")
        log(f"刪除 {f}")
    run(["systemctl", "daemon-reload"])
    st.pop("proxy_port", None)
    save_state(st)


def relay_prune(allowed):
    """轉送帳號裡目的地不在 allowed 的登記（上一版留下的）：移除。"""
    for k in relay_keys():
        if k["dest"] not in allowed:
            say(f"移除 {k['name']} 在轉送帳號的舊登記（目的地 {k['dest']}，這一版不使用）")
            relay("remove", k["name"])


def granted(st):
    """已開通的同事：[(名稱, 資料)]。移除還沒有做完的不算：不能再替他啟動入口。"""
    return sorted((n, u) for n, u in st.get("users", {}).items() if u.get("entry") and not u.get("removing"))


def tunnels_restart(st):
    """Switch 碼換了：每位已開通同事的通道用新的設定重新啟動，並確認通到他的容器。"""
    t = st["switch"]
    users = [(n, u) for n, u in granted(st) if not on_direct(u)]
    if not users:
        return
    say("重新啟動每位同事的通道（正在用的 tp 連線會中斷一次，同事下一次執行 tp 時會自動重連）：")
    started = []
    for name, u in users:
        if not t["first"] <= u["port"] <= t["last"]:
            bad = tunnel_stop(name)
            warn(f"{name} 的容器埠 {u['port']} 不在 Switch 碼的範圍 {t['first']}–{t['last']}："
                 + (f"他的通道沒有確認停掉（{'；'.join(bad)}）。" if bad else "已停掉他的通道。") +
                 "請 GPU 伺服器的管理員重新開通他（新的開通碼經 Switch 的管理員轉來後，在這裡選「開通同事」貼上）")
            continue
        tunnel_start(name, u["entry"], t, u["port"])
        started.append((name, u))
    for name, u in started:
        r = tunnel_wait(u["entry"], u["hostkey"])
        if r == "ok":
            ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器")
        else:
            tunnel_report(name, r, u["entry"])


def relay_plan(n, st, rng):
    """轉送帳號那兩項要做什麼，從第 n 項開始列。"""
    say(f"  {n}. 用 setup-relay.sh 建立轉送帳號 tp-relay：只能從 {st['claude']} 登入，只能轉送到這台的入口埠 {rng}"
        "（每位同事的金鑰只能到自己的入口埠），不能轉送到 Switch 或其他地方。")
    say("     它只改 tp-relay 這個帳號的 sshd 設定；套用前會比對 root 和其他帳號的有效設定，有任何不同就還原。")
    say(f"  {n + 1}. 寫入 {CLAUDE_SOURCE_CONF}：從 {st['claude']} 只能登入 tp-relay，不能登入這台的其他帳號（包括 root）；"
        "寫入後檢查實際生效的設定，不通過就還原。")


def revoked_first(st, frm):
    """登記的來源要換成 frm 時，relay_setup() 會替清單裡的每一把金鑰重新登記。有人移除到一半、授權還沒有撤銷時不能做：會變成又給他一次。"""
    left = [n for n, _ in removing(st) if any(k["name"] == n and k["from"] != frm for k in relay_keys())]
    if left:
        raise Fail(f"{'、'.join(left)} 的授權要撤銷，但是還沒有撤銷：現在改的話，會替他重新登記。"
                   + "；".join(unfinished(n, u) for n, u in removing(st) if n in left))


def relay_account(st, rng):
    """建立或更新轉送帳號 tp-relay；從 Claude Code 伺服器只能登入它。"""
    revoked_first(st, st["claude"])
    relay_prune(expand_dest(rng))
    relay_setup(st["claude"], [rng])
    jp_claude_source(st, st["claude"])


def jp_switch(st):
    """選單 9：Switch 碼換了；這台不使用 Switch 時是再加上它，要先給 Switch 的管理員跳板碼，對方才能產生 Switch 碼。"""
    if not st.get("switch"):
        if st.get("from"):
            say("先把下面的跳板碼交給 Switch 的管理員，對方才能產生 Switch 碼（這台的出口 IP 改了的話，加上 Switch 以後再從選單改）。")
            jp_show_from(st)
        else:
            jp_from(st)
    jp_relay(st, again=True)


def jp_relay(st, again=False):
    data = code_read("SWITCH", "貼上 Switch 碼（還沒拿到就直接按 Enter，先離開）：")
    if not data:
        if again:
            return
        raise Stop("等 Switch 的管理員給的 Switch 碼")
    check_switch_code(data)
    if st.get("direct"):
        check_direct(dict(st, switch=data), st["direct"])
    if data["hostkey"] == local_hostkey():
        raise Fail("跳板與 Switch 主機金鑰重複。")
    if st.get("hop1"):
        check_separation(dict(st, hop1_key=local_hostkey()), data)
    if again and data == st.get("switch"):
        say("這個 Switch 碼和目前用的相同，不用更新。（要檢查通道，選「檢查設定」）")
        return
    verify_hostkey(data["switch"], data["port"], data["hostkey"], "Switch",
                   "可能 Switch 的管理員還沒在雲端防火牆開放跳板機的出口 IP，或這台不能連到外面。"
                   "（之後通道連線時一樣會嚴格核對主機金鑰，不符合就不連線）")
    rng = entry_range(data)
    say("接下來在這台設定：")
    say(f"  1. 帳號 {TUNNEL_USER}（系統帳號，不能登入）和 {TUNNEL_DIR}：Switch 的位址、主機金鑰（Switch 碼裡的），")
    say(f"     以及之後每位同事的通道私鑰，都只放在這台，只有 root 和 {TUNNEL_USER} 能讀。")
    say(f"  2. 通道服務 {TUNNEL_UNIT}：開通同事時才為那位同事啟動，由這台主動連到 Switch，嚴格核對它的主機金鑰。")
    relay_plan(3, st, rng)
    if not yes("執行？"):
        if again:
            return
        raise Stop("選擇先不執行")
    remove_old_proxy(st)
    tunnel_setup(data)
    relay_account(st, rng)
    st["switch"] = data
    st["tunnel"] = 1
    save_state(st)
    if again:
        tunnels_restart(st)
        say("同事那邊不用做什麼：設定碼和連線碼裡沒有 Switch 的位址和主機金鑰。")


def endpoints(host):
    """Resolve only on the jump server. Compare all answers, never send the deny list."""
    try:
        addr = ipaddress.ip_address(host)
        return {addr}
    except ValueError:
        pass
    try:
        found = set()
        for row in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
            addr = ipaddress.ip_address(row[4][0])
            found.add(getattr(addr, "ipv4_mapped", None) or addr)
        if found:
            return found
    except (OSError, ValueError):
        pass
    raise Fail("無法核實主機的解析結果，暫停發碼。")


def check_separation(st, t):
    """跳板機、Switch、GPU 伺服器和容器要是不同的機器。t 是 Switch 碼的內容（不使用 Switch 時是 None）。"""
    d = st.get("direct")
    if not (t or d) or not st.get("hop1") or not st.get("hop1_key"):
        raise Fail("缺少完整的角色資料，暫停發碼。")
    if t and st["hop1_key"] == t["hostkey"]:
        raise Fail("跳板與 Switch 的主機金鑰重複，暫停發碼。")
    if d and d["hostkey"] in (st["hop1_key"], t and t["hostkey"]):
        raise Fail("GPU 伺服器的主機金鑰和跳板或 Switch 的重複，暫停發碼。")
    known = (st["hop1_key"], t and t["hostkey"], d and d["hostkey"])
    if any(u["hostkey"] in known for u in st.get("users", {}).values() if u.get("hostkey")):
        raise Fail("跳板或 Switch 金鑰與既有容器重複，暫停發碼。")
    jump = endpoints(st["hop1"])
    if t:
        switch, gpu = endpoints(t["switch"]), endpoints(t["server"])
        if jump & (switch | gpu) or switch & gpu:
            raise Fail("不同角色地址重疊，暫停發碼。")
    if d and any(a.version == 4 and from_overlap(str(a), d["from"]) for a in jump):
        raise Fail("GPU 伺服器的出口 IP 和這台跳板的位址相同，暫停發碼。")


def check_access_identity(st, user):
    check_separation(st, st.get("switch"))
    others = [x["hostkey"] for x in (st.get("switch"), st.get("direct")) if x]
    if user["hostkey"] in (*others, st["hop1_key"], user["key"], user.get("tunnel")):
        raise Fail("容器主機金鑰與其他角色重複，拒絕開通。")


def site_data(st):
    """設定碼的內容：只有這台跳板（位址、埠、主機金鑰）和轉送帳號。"""
    check_separation(st, st.get("switch"))
    return {"hop1": st["hop1"], "hop1_port": st["hop1_port"], "hop1_key": st["hop1_key"], "user": relay_user()}


def jp_site(st):
    ips = local_ipv4s()
    guess = ips[0] if len(ips) == 1 else None
    if st.get("direct") and not is_private(st["claude"]):
        guess = st["direct"]["jump"]        # Claude Code 伺服器從公開 IP 連來：和 GPU 伺服器一樣，連的是這台的公開 IP
    say("同事的 SSH 設定會寫這台跳板的位址：要填 Claude Code 伺服器連到這台用的 IP 或主機名稱。")
    host = ask("這台跳板的位址", st.get("hop1") or guess, check=check_host)
    port = int(ask("這台跳板的 SSH 埠", st.get("hop1_port") or local_ssh_port(), check=check_port))
    candidate = dict(st, hop1=host, hop1_port=port)
    jp_show_site(candidate)
    st.update(candidate)
    if st.get("direct"):
        say("GPU 伺服器連到這台用的 IP 或 SSH 埠也改了的話，到「直連」選「設定或更新直連」（金鑰照舊），把新的直連碼交給 GPU 伺服器的管理員。")


def jp_show_site(st):
    candidate = dict(st, hop1_key=local_hostkey())
    fields = site_data(candidate)
    say(f"請用受信任的資產記錄核對獨立跳板入口 {fields['hop1']} 和主機指紋 {fingerprint(fields['hop1_key'])}。")
    if not yes("確認只屬於跳板且與後端分離，發出設定碼？", False):
        raise Stop("尚未確認跳板入口，未發碼")
    st.update(candidate)
    save_state(st)
    code_show("SITE", fields, "Claude Code 伺服器")
    say("只把設定碼交給 Claude 伺服器管理員，用 Claude 專用包安裝。")


# ---- 同事 ----

def show_apply(name, u):
    code_show("APPLY", {"name": name, "key": u["key"], "tunnel": tunnel_key(name)}, "GPU 伺服器的管理員")
    if on_direct(u):
        say("請 GPU 伺服器的管理員在 VM 裡執行 gpu-side.py 選「新增同事」貼上這個申請碼。"
            f"{name} 走直連：VM 產生的開通碼直接交給你，不用先經 Switch 的管理員登記。")
    else:
        say("請 GPU 伺服器的管理員在 VM 裡執行 gpu-side.py 選「新增同事」貼上這個申請碼。VM 產生的開通碼交給 Switch 的管理員，"
            "在 Switch 上選「登記同事」貼上，再轉交給你。")
    say(f"拿到開通碼後，在這裡選「開通同事」貼上，會產生連線碼給 {name}。")
    say(f"申請碼裡的通道金鑰是這台為 {name} 產生的：私鑰只在這台的 {TUNNEL_DIR}/keys/{name}，不會離開這台。")


def show_access(name, u):
    code_show("ACCESS", {"name": name, "key": u["key"], "port": u["entry"], "hostkey": u["hostkey"],
                         "user": u["user"]}, name)
    say(f"把上面的連線碼交給 {name}：請對方在 Claude Code 伺服器上執行 {INSTALL}，貼上連線碼。")


def pick_name(names, prompt):
    if not names:
        say("（還沒有登記任何人）")
        return None
    say("已登記：" + "、".join(names))
    return ask(prompt + "（直接按 Enter 取消）", "", empty_ok=True,
               check=lambda v: None if v in names else "沒有這個名稱") or None


def jp_register(st):
    data = code_read("USER", "貼上同事碼（直接按 Enter 回到選單）：")
    if not data:
        return
    name, key = data["name"], data["key"]
    users = st.setdefault("users", {})
    for n, u in users.items():
        if u["key"] == key and n != name:
            raise Fail(f"這把公開金鑰已經登記在 {n} 名下：" + (f"{unfinished(n, u)}。做完以後才能登記成別的名稱" if u.get("removing") else
                                                       "同一把金鑰不能登記兩個名稱，請確認沒有貼錯"))
    u = users.get(name)
    if u and (u.get("removing") or u["key"] != key):
        if u.get("removing"):
            say(f"{name} 先前的登記還沒有移除完，先接著做：")
        else:
            warn(f"{name} 已經登記了另一把金鑰（指紋 {fingerprint(u['key'])}）。")
            if not yes(f"換成這把新的（指紋 {fingerprint(key)}）？同一個人換金鑰時才選 y；不同的人請用另一個名稱", False):
                say("沒有變更。")
                return
        if not user_off_report(name, *user_off(st, name, keep_key=True)):
            raise Fail(f"{name} 先前的登記還沒有完全移除，所以沒有登記新的金鑰。照上面的說明處理後，再貼一次同事碼")
        say(f"舊的金鑰不能再經過這台，{name} 的入口也關了：把下面新的申請碼交給 GPU 伺服器的管理員，等新的開通碼，再給 {name} 新的連線碼。")
        u = None
    if u is None:
        u = users[name] = {"key": key}
        save_state(st)
    elif u.get("entry"):
        ok(f"{name} 已經開通了（入口 {ENTRY_HOST}:{u['entry']}）。下面是同一個申請碼，GPU 伺服器和 Switch 那邊不用再做什麼；"
           "要再給連線碼，選「再印一次某位同事的申請碼或連線碼」。")
    if not u.get("entry"):
        jp_choose_path(st, name, u)
        save_state(st)
    show_apply(name, u)


def jp_grant(st):
    data = code_read("GRANT", "貼上開通碼（直接按 Enter 回到選單）：")
    if not data:
        return
    check_access_identity(st, data)
    if local_hostkey() != st["hop1_key"]:
        raise Fail("跳板主機金鑰已變更。請先核實變更並更新設定碼。")
    name = data["name"]
    users = st.setdefault("users", {})
    u = users.get(name)
    if not u:
        raise Fail(f"這台還沒登記 {name}：先選「登記同事」貼上 {name} 的同事碼，把申請碼交給 GPU 伺服器的管理員")
    if u.get("removing"):
        raise Fail(f"不能開通。{unfinished(name, u)}" + ("" if u["removing"].get("rekey") else "。做完以後再從「登記同事」重新開始"))
    direct = on_direct(u) or not st.get("switch")
    t = st["direct"] if direct else st["switch"]
    mine = tunnel_pub(name)
    if data["tunnel"] != mine:
        raise Fail(f"開通碼裡的通道金鑰（指紋 {fingerprint(data['tunnel'])}）不是這台為 {name} 產生的"
                   f"（{'指紋 ' + fingerprint(mine) if mine else '這台沒有他的通道金鑰'}）：請把這台的申請碼"
                   "（選「再印一次」）交給 GPU 伺服器的管理員，重新產生開通碼")
    if data["key"] != u["key"]:
        raise Fail(f"開通碼裡 {name} 的金鑰（指紋 {fingerprint(data['key'])}）和這台登記的（指紋 {fingerprint(u['key'])}）"
                   "不同：請把這台的申請碼（選「再印一次」）交給 GPU 伺服器的管理員，重新產生開通碼")
    if not direct and data["server"] != t["server"]:
        raise Fail(f"開通碼的 GPU 伺服器（{data['server']}）和 Switch 碼的（{t['server']}）不同：請 Switch 的管理員和 GPU 伺服器的管理員確認 Switch 和 VM 上的 "
                   "本機設定的 VPN 位址 相同")
    if not t["first"] <= data["port"] <= t["last"]:
        if direct:
            raise Fail(f"開通碼的容器埠 {data['port']} 不在直連的範圍 {t['first']}–{t['last']}：請 GPU 伺服器的管理員確認 "
                       "GPU 伺服器和 VM 上的 gpu-side.py 是同一版")
        raise Fail(f"開通碼的容器埠 {data['port']} 不在 Switch 碼的範圍 {t['first']}–{t['last']}：請 Switch 的管理員和 GPU 伺服器的管理員確認 Switch 和 VM 上的 "
                   "gpu-side.py 是同一版")
    entry = ENTRY_OFFSET + data["port"]
    other = next((n for n in users if n != name and entry in user_ports(st, n)), None)
    if other:
        raise Fail(f"入口埠 {entry}（容器埠 {data['port']}）" + (
            f"還沒有清理完（{other} 的移除未完成），不能給別人用：先選「移除同事」選 {other}，把它做完" if users[other].get("removing")
            else f"已經分給 {other}：{other} 已經不用了的話，先選「移除同事」移除 {other}"))
    other = next((x for x in listed() if x["name"] != name and registered_port(x) == entry), None)
    if other and u.get("entry") != entry:       # 本來就是他的入口：重貼開通碼不擋
        raise Fail(f"{relay_paths()[2]} 第 {other['line']} 行的金鑰（{other['name'] or '沒有名稱'}）也連得到入口埠 {entry}，不能給別人用："
                   + (f"先選「移除同事」移除 {other['name']}" if other["name"] else "先核對是誰的，再刪掉那一行"))
    if direct:
        grant_direct(st, name, u, data, entry)
        return
    # 可能在啟動通道之後、儲存開通結果之前被中斷。不可只看埠號就認定屬於這位同事。
    reuse = not entry_free(entry)
    if reuse:
        env_path = P(f"{TUNNEL_DIR}/users/{name}.env")
        if (u.get("entry") not in (None, entry) or not service_active(unit_of(name))
                or os.path.islink(env_path) or not os.path.isfile(env_path)
                or read_text(env_path) != tunnel_env_text(name, entry, t, data["port"])
                or read_text(P(f"{TUNNEL_DIR}/ssh_config")) != tunnel_conf_text(t)
                or read_text(P(f"{TUNNEL_DIR}/known_hosts")) != f"tp-switch {t['hostkey']}\n"):
            raise Fail(f"這台的 {entry} 埠已經有別的程式在用，或無法確認原通道的設定。未變更現有服務。"
                       f"請核對 {unit_of(name)} 和 sudo ss -ltnp 'sport = :{entry}' 的結果")
    say(f"開通 {name}：")
    say(f"  1. 通道 tp-tunnel@{name}：以帳號 {TUNNEL_USER} 用 {name} 的通道金鑰連到 Switch，")
    say(f"     在這台的 {ENTRY_HOST}:{entry} 等連線，經 Switch 轉到 {data['server']}:{data['port']}（{name} 的容器）。")
    say(f"  2. 確認經 {ENTRY_HOST}:{entry} 收到的主機金鑰就是 {name} 的容器的（開通碼裡的），不是 Switch 或別的機器。")
    say(f"  3. 轉送帳號 tp-relay 登記 {name} 的金鑰：只能從 Claude Code 伺服器登入，只能轉送到 {ENTRY_HOST}:{entry}。")
    if not yes("執行？"):
        return
    if reuse:
        say("保留現有通道，重新核對容器主機金鑰。")
    else:
        tunnel_start(name, entry, t, data["port"])
    say(f"等通道連上（最多 {TUNNEL_WAIT} 秒）…")
    r = tunnel_wait(entry, data["hostkey"])
    if reuse and (r != "ok" or not service_active(unit_of(name))):
        raise Fail(f"無法核實 {name} 的現有通道或容器主機金鑰。保留原通道，沒有產生連線碼。請核對開通碼和服務狀態。")
    if r == "ok":
        ok(f"經 {ENTRY_HOST}:{entry} 連到 {name} 的容器，主機金鑰和開通碼裡的相同")
        if relay_register(name, u["key"], f"{ENTRY_HOST}:{entry}"):
            u.update(port=data["port"], entry=entry, hostkey=data["hostkey"], user=data["user"])
            save_state(st)
            show_access(name, u)
            return
    else:
        tunnel_report(name, r, entry)
    if reuse:
        return  # 取消登記時，原先的通道不需要回復或重新啟動
    # 沒有開通成功：通道回到原本的狀態（以前開通過就照舊，沒有的話停掉），和這台記錄的一致
    if u.get("entry"):
        tunnel_start(name, u["entry"], t, u["port"])
        say(f"{name} 的通道照原本的設定繼續執行（入口 {ENTRY_HOST}:{u['entry']}）。")
    else:
        for x in tunnel_stop(name):
            warn(f"剛才啟動的通道沒有確認停掉：{x}")
    if r != "ok":
        raise Fail(f"{name} 的入口沒有通到他的容器（上面有原因），所以沒有登記他的金鑰，也沒有產生連線碼。"
                   "處理好之後，再選「開通同事」貼上同一個開通碼")


def jp_show_user(st):
    users = st.get("users", {})
    name = pick_name(sorted(users), "誰的代碼")
    if not name:
        return
    u = users[name]
    if u.get("removing"):
        raise Fail(f"不能再給他代碼。{unfinished(name, u)}")
    if u.get("entry"):
        check_access_identity(st, u)
        if (local_hostkey() != st["hop1_key"]
                or tunnel_probe(u["entry"], u["hostkey"]) != "ok"):
            raise Fail("無法重驗原有跳板和容器的身分，暫停重發連線碼。")
        show_access(name, u)
    else:
        say(f"{name} 還沒開通，下面是他的申請碼（交給 GPU 伺服器的管理員）：")
        show_apply(name, u)


# ---- 移除同事 ----
# 撤銷授權、關掉入口、中斷已有的連線、清理設定是四件事，分開做、分開確認：一件沒有做到，後面的照做（設定要等前三件都確認了才清理）。
# 動手以前先在他的記錄寫上 removing，全部確認了才連同記錄刪掉：失敗、中斷或重新開機以後，再選一次「移除同事」會接著做；
# 在那之前不能再開通他，他的入口埠也不給別人。這裡只動他經過這台的權限，不動 GPU 伺服器上他的容器和檔案。

def removing(st):
    """移除還沒有做完的同事：[(名稱, 資料)]。"""
    return sorted((n, u) for n, u in st.get("users", {}).items() if u.get("removing"))


def unfinished(name, u):
    """移除還沒有做完的同事要怎麼接著做。換金鑰換到一半的不是要移除他，從「登記同事」接著做。"""
    return (f"{name} 換金鑰還沒有做完：選「登記同事」再貼一次他的同事碼，會接著做" if u["removing"].get("rekey") else
            f"{name} 的移除還沒有完成：選「移除同事」選 {name}，會接著做")


def removing_first(st):
    if removing(st):
        raise Fail("還有移除未完成的同事：" + "；".join(unfinished(n, u) for n, u in removing(st)))


def user_ports(st, name):
    """留給這位同事的入口埠：他的記錄裡的，移除還沒有做完時加上要關的那些。"""
    u = st.get("users", {}).get(name, {})
    return {u.get("entry"), *u.get("removing", {}).get("ports", ())} - {None}


def listed(unread=None):
    """tp-relay 的金鑰清單裡的每一把金鑰：[{line, words, name, key, dest}]。和 relay_keys() 不同，手動加的、改過的、後面加了註記的也算：
    sshd 一樣會認它們。line 是第幾行，words 是用空白分開的每一段；沒有寫 tp:<名稱> 時 name 是空字串，看不出金鑰時 key 是空字串。
    讀不到清單時丟出 Fail；給了 unread 就回傳它。"""
    path, out = relay_paths()[2], []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
    except FileNotFoundError:
        return []
    except OSError as e:
        if unread is not None:
            return unread
        raise Fail(f"讀不到 {path}（{e}）") from None
    for n, line in enumerate(lines, 1):
        x = line.split()
        if x and not x[0].startswith("#"):
            kind = next((i for i, w in enumerate(x) if re.match(r"(ssh|ecdsa|sk)-", w)), len(x))
            dest = re.search(r'permitopen="([^"]*)"', line)
            out.append({"line": n, "words": x, "name": next((w[3:] for w in x if w.startswith("tp:")), ""),
                        "key": " ".join(x[kind:kind + 2]) if x[kind + 1:] else "", "dest": dest.group(1) if dest else ""})
    return out


def key_prints(keys):
    """這些金鑰的指紋。內容壞掉、解不開的略過：sshd 也不認得，不會有人用它登入。"""
    out = set()
    for k in keys:
        try:
            out.add(fingerprint(k))
        except (ValueError, IndexError):
            pass
    return out


def registered_port(k):
    """金鑰清單裡的這把金鑰（listed() 的一項）能轉送到這台的哪個入口埠；不是這台的入口時是 None。"""
    host, _, port = k["dest"].rpartition(":")
    return int(port) if host == ENTRY_HOST and port.isdigit() else None


def synced(path):
    """把 path 和它所在的資料夾確實寫進磁碟：突然斷電以後，撤銷的授權和記下的進度不會變回舊的。"""
    for p in (path, os.path.dirname(path)):
        fd = os.open(p, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def relay_revoke(st, name, keys):
    """撤銷這位同事在 tp-relay 的授權，再看金鑰清單裡是不是真的沒有他的金鑰了，和 sshd 是不是只認這份清單（每次登入都重新讀它）。
    回傳沒有做到的事。"""
    path, me, said = relay_paths()[2], f"tp:{name}", ""
    his = {me, *(k.split()[1] for k in keys)}
    if any(x["words"][3:4] == [me] for x in listed()):
        # 不顯示它的輸出：裡面建議的 pkill 會中斷所有人的連線
        r = run(["sh", RELAY, "remove", name], check=False, capture=True, timeout=120)
        out = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
        said = f"（setup-relay.sh 結束碼 {r.returncode}{'：' + out[-1] if out else ''}）" if r.returncode else ""
    left = [x for x in listed() if his.intersection(x["words"])]
    if left:
        return [f"{path} 裡還有他的金鑰：" + "、".join(f"第 {x['line']} 行" + (
            f"（登記成 {x['name']}：也選「移除同事」移除 {x['name']}）" if x["name"] not in ("", name) else
            said if x["words"][3:4] == [me] else "（不是這個腳本寫的格式，要用 sudoedit 刪掉那一行）") for x in left)]
    if os.path.exists(path):
        synced(path)
    for addr in (st.get("claude") or "192.0.2.1").split(","):
        got = [x.split(None, 1)[1] for x in sshd_effective(relay_user(), addr.split("/")[0], relay_paths()[0])
               if x.startswith(("authorizedkeysfile ", "authorizedkeyscommand "))]
        if sorted(got) != sorted([path, "none"]):
            return [f"{path} 裡已經沒有他的金鑰，但是 {relay_user()} 從 {addr} 登入時，sshd 認的不只是這份清單（{'、'.join(got)}）：選「檢查設定」看哪裡不對"]
    return [f"{path} 裡已經沒有他的金鑰，但是指令說失敗：再做一次確認{said}"] if said else []


def established():
    """這台現在的 TCP 連線：[(這一端, 另一端, {PID})]。查不到時丟出 Fail。"""
    cmd = ["ss", "-Htnp", "state", "established"]
    try:
        r = run(cmd, check=False, capture=True, show=False, timeout=30)
    except UnicodeDecodeError:          # 有程式的名稱不是完整的文字（核心只記 15 個位元組，中文會從中間切斷）：名稱用不到，換掉就好
        r = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    rows = [re.fullmatch(r"\s*\d+\s+\d+\s+(\S+:\d+)\s+(\S+:\d+)(\s.*)?", x) for x in (r.stdout or "").split("\n") if x.strip()]
    if r.returncode or not all(rows):       # 有一行看不懂就是不知道，不能當成沒有
        raise Fail(f"查不到這台現在有哪些連線（{'看不懂 ss 的輸出' if not r.returncode else f'ss 結束碼 {r.returncode}'}）")
    return [(*(re.sub(r"\[(?:::ffff:)?(.*)\]", r"\1", a) for a in m.group(1, 2)), set(re.findall(r"pid=([0-9]+)", m[3] or "")))
            for m in rows]


def relay_logins():
    """現在登入 tp-relay 的連線：[{pid, peer, key, ports, new, early}]。查不到時丟出 Fail。
    key 是登入時用的金鑰的指紋：sshd 記在 journal 的，程式和來源都要對得上，不然是空字串。ports 是它正在轉送到這台的哪些埠。
    new：還沒有登入完（或正在登出）的。金鑰被接受以後，PAM 要先開好工作階段才算登入完，慢的時候要好幾秒：這些也要算，不然會漏掉。
    early：金鑰清單最後一次改以前就連上來了；之後才連上來的，只能用清單上現在還有的金鑰登入。"""
    user = relay_user()
    try:
        uid = str(pwd.getpwnam(user).pw_uid)
    except KeyError:
        raise Fail(f"查不到有誰登入 {user}：沒有這個帳號。選「檢查設定」看這台還缺什麼") from None
    try:
        changed = os.stat(relay_paths()[2]).st_ctime        # 換上新清單的那一刻：改名時更新，st_mtime 是更早寫好內容的時候
    except OSError:
        changed = float("inf")
    # -ww：不管視窗多寬都不截斷；etimes：程式執行了幾秒
    now = time.time()
    r = run(["ps", "-eww", "-o", "pid=,ppid=,uid=,etimes=,args="], check=False, capture=True, show=False, timeout=30)
    rows = [re.fullmatch(r"\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)(?:\s+(.*))?", x) for x in (r.stdout or "").split("\n") if x.strip()]
    if r.returncode or not rows or not all(rows):       # 有一行看不懂就是不知道，不能當成沒有
        raise Fail(f"查不到有誰登入 {user}（{'看不懂 ps 的輸出' if not r.returncode else f'ps 結束碼 {r.returncode}'}）")
    rows = [m.groups("") for m in rows]
    # 每條登入有兩個程式：以 tp-relay 執行的，和它的上一層（root，標題是「sshd: tp-relay [priv]」）；寫記錄的是上一層。還沒登入完時只有上一層
    procs = [(pid, parent) for pid, parent, who, _, title in rows if who == uid and title.startswith("sshd")]
    done = {parent for _, parent in procs}
    procs += [(pid, pid) for pid, _, who, _, title in rows
              if who == "0" and pid not in done and re.fullmatch(rf"sshd\S*: {re.escape(user)} \[priv\]\s*", title)]
    if not procs:
        return []
    links, said, age = established(), {}, {x[0]: int(x[3]) for x in rows}
    r = run(["journalctl", "-b", "-o", "json", "--no-pager", "_UID=0", *(f"_PID={p}" for _, p in procs)], check=False,
            capture=True, show=False, timeout=60)
    for line in (r.stdout or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        m = re.match(rf"Accepted publickey for {re.escape(user)} from (\S+) port ([0-9]+) ssh2: \S+ (SHA256:\S+)",
                     str(d.get("MESSAGE")))
        if m:
            said[str(d.get("_PID")), f"{m[1]}:{m[2]}"] = m[3]
    out = []
    for pid, parent in procs:
        peer = next((b for _, b, who in links if {pid, parent} <= who), "")
        out.append({"pid": pid, "peer": peer or "不明的位址", "key": said.get((parent, peer), ""), "new": pid == parent,
                    "early": now - age[pid] <= changed + 2,     # 執行時間只到整秒，放寬 2 秒
                    "ports": {int(b.rsplit(":", 1)[1]) for _, b, who in links if pid in who and b.startswith(f"{ENTRY_HOST}:")}})
    return out


def end_logins(pick):
    """結束 tp-relay 的登入裡 pick 說是（True）的，等到都不在了；說不知道（None）的不動。回傳沒有做到的事。
    只結束這幾條登入自己的程式：其他同事、直連和管理員的連線都不受影響。"""
    begun, told, first = time.monotonic(), set(), None
    while True:
        logins = relay_logins()
        if first is None:
            first = {x["pid"] for x in logins}
        # 金鑰還沒有被接受的，只等撤銷以前就在的（可能已經讀過舊的清單了）；之後才來的，用撤銷了的金鑰進不來，不用等
        now = [(x, pick(x)) for x in logins if x["key"] or not x["new"] or x["early"] and x["pid"] in first]
        mine, odd, waited = [x for x, his in now if his], [x for x, his in now if his is None], time.monotonic() - begun
        if not mine and (not odd or waited > 3):        # 剛登入或正在結束的，一時會看不出是誰的：等一下再看
            return [f"從 {x['peer']} 連來的登入（PID {x['pid']}）" + (
                "用的金鑰沒有登記給任何人（以前換掉或撤銷的），不能確定是誰的。在「檢查設定」可以結束它" if x["key"] else
                "還沒有登入完，看不出是誰的。過兩分鐘再做一次" if x["new"] else
                "查不到用的是哪把金鑰，不能確定是誰的") + f"。確認是他的，也可以執行 sudo kill {x['pid']}" for x in odd]
        if waited > 15:
            return [f"從 {x['peer']} 連來的登入（PID {x['pid']}）結束不了" for x in mine]
        for x in mine:
            if x["pid"] not in told:
                told.add(x["pid"])
                say(f"  結束從 {x['peer']} 連來的登入（PID {x['pid']}）")
            run(["kill", "-KILL" if waited > 5 else "-TERM", x["pid"]], check=False, capture=True, show=False)
        time.sleep(0.5)


def tried(fn, *a, **kw):
    """執行 fn，回傳沒有做到的事。中途出了任何錯都算沒有做到，說出原因：呼叫的人接著做後面的事。"""
    try:
        return fn(*a, **kw) or []
    except Exception as e:
        return [str(e) if isinstance(e, (Fail, OSError)) else f"{type(e).__name__}：{e}"]


def user_off(st, name, keep_key=False):
    """移除這位同事。回傳 (他的入口埠, {"auth", "ports", "links", "config"：各自沒有做到的事})；config 是 None 時，是前三件還沒有都確認，
    所以沒有清理。keep_key：通道金鑰留著（同一個人換金鑰時）。"""
    users, lines = st.setdefault("users", {}), listed([])       # 讀不到的話，撤銷那一步會說；入口和連線照樣處理
    reg = [x for x in lines if f"tp:{name}" in x["words"]]
    old = users.get(name)
    u = users[name] = dict(old or {"key": next((x["key"] for x in reg if x["key"]), "")})
    rest = {n: x for n, x in users.items() if n != name}
    before, t = u.get("removing", {}), st.get("direct") or st.get("switch") or {"first": 1, "last": 0}
    keys = {u["key"], *(x["key"] for x in reg), *before.get("keys", ())} - {""}
    # 手動把別人的金鑰又登記成這個名稱時：那是別人的，只移除這個名稱
    shared = {x["key"]: n for n, x in rest.items() if x["key"] in keys and not x.get("removing")}
    if shared:
        say(f"{name} 登記的金鑰就是 {'、'.join(shared.values())} 的：只移除 {name} 這個名稱，{'、'.join(shared.values())} 的授權和連線都不動。")
    keys = sorted(keys - set(shared))
    # 他的入口：記錄裡的、tp-relay 登記的、設定檔寫著他的（開通到一半中斷時會留下）。別人的不算
    ports = user_ports(st, name) | {p for p, n in entry_owners().items() if n == name} | {
        p for p in map(registered_port, reg) if p and t["first"] <= p - ENTRY_OFFSET <= t["last"]}
    others = {p for n in rest for p in user_ports(st, n)}
    ports = sorted(ports - others)
    not_his = key_prints([k for x in rest.values() for k in (x["key"], *x.get("removing", {}).get("keys", ()))]
                         + [x["key"] for x in lines if x not in reg])
    mark = u["removing"] = {"since": before.get("since") or time.strftime("%Y-%m-%d %H:%M"), "keys": keys, "ports": ports,
                            "why": ["做到一半就停了（程式中斷，或這台重新開機）"], "rekey": keep_key}
    try:
        save_state(st)
        synced(state_file(STATE_NAME))
    except OSError as e:
        users.pop(name)                 # 選單還開著：之後做別的事再存檔時，不能把沒有開始的移除記成做到一半
        if old:
            users[name] = old
        raise Fail(f"記不下移除的進度（{e}），所以什麼都還沒有做。處理後再執行一次") from None
    prints = key_prints(keys)

    def his(x):
        """這條登入是他的嗎：先看金鑰，別人登記的金鑰一定不是。不是登記著的金鑰（可能是他以前的）或查不到金鑰時，看它轉送到誰的入口；
        還是看不出來就是不知道（None）。"""
        if x["key"] in prints | not_his:
            return x["key"] in prints
        mine, theirs = bool(x["ports"] & set(ports)), bool(x["ports"] & others)
        return mine if mine != theirs else None

    def links():
        at = {f"{ENTRY_HOST}:{p}" for p in ports}
        return [f"{a} 和 {b} 之間還連著" for a, b in sorted({tuple(sorted(x[:2])) for x in established() if at & set(x[:2])})]

    def forget():
        files = [f"{ENTRY_DIR}/{p}.env" for p in ports] + [f"{TUNNEL_DIR}/users/{name}.env"]
        for f in files + ([] if keep_key else [f"{TUNNEL_DIR}/keys/{name}"]):
            rm_path(f)
    left = {"auth": tried(relay_revoke, st, name, keys)}
    tried(end_logins, his)              # 先做一次：入口還開著時，從它轉送到哪個埠也認得出是他的
    left["ports"] = tried(tunnel_stop, name) + [x for p in ports for x in tried(entry_stop, p, forget=False)]
    time.sleep(0 if TEST else 1)        # 撤銷的那一刻剛好登入成功的，這時才看得到
    left["links"] = tried(end_logins, his) + tried(links)
    left["config"] = None if any(left.values()) else tried(forget)
    mark["why"] = [x for v in left.values() for x in v or ()]
    if not mark["why"]:
        if not TEST:
            os.sync()                   # 入口的變更都寫進磁碟以後才刪掉記錄：剛好在這時斷電，也不會記錄沒了、入口又回來
        users.pop(name)
    try:
        save_state(st)
        synced(state_file(STATE_NAME))
    except OSError as e:                # 磁碟上的記錄還是「移除未完成」：照實說，再做一次就好
        users[name] = u
        left["config"] = mark["why"] = [*mark["why"], f"這次的結果記不下來（{e}）"]
    log(f"移除 {name}：" + ("；".join(mark["why"]) or "完成"))
    return ports, left


def user_off_report(name, ports, left):
    """分開說明四件事的結果。都確認了才回傳 True。"""
    say(f"{name} 的移除結果：")
    for k, what, good, bad in (
            ("auth", "新連線的授權", "已經撤銷", "沒有確認撤銷"),
            ("ports", "個人入口" + "".join(f" {ENTRY_HOST}:{p}" for p in ports), "已經關閉，不再接受連線", "沒有確認關閉"),
            ("links", "已有的連線", "已經確認中斷", "沒有確認中斷"), ("config", "使用者設定", "已經清理", "沒有清理完")):
        if left[k] is None:
            say(f"· {what}：還沒有清理，等上面的都確認了才做")
        elif left[k]:
            warn(f"{what}：{bad}")
            for x in left[k]:
                say(f"    {x}")
        elif k == "links" and left["auth"]:
            warn(f"{what}：剛才的都中斷了，但是授權還在，他可能再連上來")
        else:
            ok(f"{what}：{'沒有開通過' if k == 'ports' and not ports else good}")
    if not any(left.values()):
        return True
    say(f"{name} 標成「移除未完成」：他的記錄留著，入口埠不會分給別人，已經撤銷的授權不會恢復。")
    why = " ".join(left["ports"])
    for units in [(entry_unit(p), entry_unit(p, "service")) for p in ports if f"tp-entry@{p}." in why] + [
            (unit_of(name),)] * (unit_of(name) in why):
        say(f"  看入口的狀態：sudo systemctl status {' '.join(units)}")
        say(f"  轉送的程式停不下來時，只結束這一個（不管它回報什麼，再移除一次就會重新核對）：sudo systemctl kill -s KILL {units[-1]}")
    say(f"  不要用 pkill -u {relay_user()}：會中斷所有同事的連線。")
    return False


def jp_remove(st):
    users, waiting = st.setdefault("users", {}), [n for n, _ in removing(st)]
    names = sorted({*users, *(x["name"] for x in listed([])), *entry_owners().values()} - {""})
    if not names:
        listed()                    # 清單讀不到時停在這裡說明，不能說沒有登記
        say("（還沒有登記任何人）")
        leftovers(st)
        return
    say("已登記：" + "、".join(n + ("（移除未完成）" if n in waiting else "") for n in names))
    name = ask("要移除誰（直接按 Enter 取消）", "", empty_ok=True)
    if not name:
        return
    if name not in names:
        listed()
        say(f"這台沒有 {name} 的登記：沒有要移除的（已經移除過的話，不用再做）。看看有沒有以前移除時留下的入口和登入：沒有列出就是沒有。")
        leftovers(st)
        return
    if not yes(f"{'接著' if name in waiting else ''}移除 {name}？會撤銷他在 {relay_user()} 的授權、關掉他的入口、中斷他現在的連線"
               "（其他同事不受影響）"):
        return
    ports, left = user_off(st, name)
    if not user_off_report(name, ports, left):
        raise Fail(f"{name} 還沒有完全移除。照上面的原因處理後，再選一次「移除同事」選 {name}，會接著做")
    ok(f"已完全移除 {name} 經過這台的權限")
    for x in listed():
        if registered_port(x) in ports:
            warn(f"{relay_paths()[2]} 第 {x['line']} 行的另一把金鑰（{x['name'] or '沒有名稱'}）也登記到他的入口：也是他的話，"
                 + (f"選「移除同事」移除 {x['name']}" if x["name"] else "刪掉那一行"))
    say(f"他在 GPU 伺服器上的容器、檔案和正在執行的背景任務都沒有動。要停掉容器的話，請"
        + (" Switch 的管理員在 Switch 上選「移除同事」（刪掉通道金鑰），" if st.get("switch") else "")
        + " GPU 伺服器的管理員在 VM 裡執行 gpu-side.py 選「移除同事」（檔案會留著，要不要刪另外問）。")


def leftovers(st):
    """以前的版本移除同事時沒有核對結果：找出沒有分給任何人、卻還開著的入口，和金鑰已經撤銷、卻還連著的登入。問過才處理。"""
    users, lines = st.get("users", {}), listed()
    # 有人的入口：這台記錄裡的，和 tp-relay 登記著的金鑰能轉送到的（這台的記錄萬一不見了，他可能正在用，不能問要不要關）
    used = {p for n in users for p in user_ports(st, n)} | {registered_port(x) for x in lines}
    # 登記著的、這台記錄裡的（金鑰清單萬一不見了，也不能把大家的連線都算進來），和正在移除的，都不算以前留下的
    keys = key_prints([x["key"] for x in (*lines, *users.values())] + [k for _, u in removing(st) for k in u["removing"]["keys"]])

    def old(x):
        return bool(x["key"]) and x["key"] not in keys
    try:
        for p in sorted(set(entry_ports()) - used):
            if p in entry_owners() or entry_alive(p):
                warn(f"入口 {ENTRY_HOST}:{p} 沒有分給任何同事，但是還沒有確認關閉（以前移除同事或開通到一半時留下的）")
                if yes("關掉它？（其他同事不受影響）"):
                    bad = entry_stop(p)
                    for x in bad:
                        warn(x)
                    if not bad:
                        ok(f"入口 {ENTRY_HOST}:{p} 已經關閉，不再接受連線")
        found = [x for x in relay_logins() if old(x)]
        if found:
            warn(f"有 {len(found)} 條 {relay_user()} 的登入，用的金鑰已經撤銷了（以前移除同事或換金鑰時沒有中斷）："
                 + "、".join(f"從 {x['peer']} 連來的 PID {x['pid']}" for x in found))
            if yes("結束它們？（其他同事不受影響）"):
                for x in end_logins(old):
                    warn(x)
    except Fail as e:
        warn(f"沒有查完有沒有以前留下的入口和登入：{e}")


def jp_list(st):
    users = st.get("users", {})
    if not users:
        say("（還沒有登記任何人）")
        return
    reg = {k["name"]: k for k in relay_keys()}
    for name in sorted(users):
        u = users[name]
        if u.get("removing"):
            state = f"移除未完成（{u['removing']['since']} 開始）：{unfinished(name, u)}"
        elif not u.get("entry"):
            state = "等開通碼" + ("（走直連）" if on_direct(u) else "")
        else:
            run_state = "執行中" if service_active(entry_unit(u["entry"]) if on_direct(u) else unit_of(name)) else "沒有在執行"
            state = f"入口 {ENTRY_HOST}:{u['entry']} → 容器埠 {u['port']}，{'走直連，入口' if on_direct(u) else '通道'}{run_state}"
            if name not in reg:
                state += "，轉送帳號沒有登記"
        say(f"  {name:<16} {state}")


def jp_check(st):
    relay("check", check=False)
    reg = {k["name"]: k for k in relay_keys()}
    waiting = dict(removing(st))
    for name, u in waiting.items():
        warn(f"{unfinished(name, u)}。{u['removing']['since']} 開始，還沒有做到的：{'；'.join(u['removing']['why'])}")
    leftovers(st)
    if st.get("direct"):
        direct_check(st, reg)
    if st.get("switch") and switch_check(st, reg):
        return
    for name in sorted(set(reg) - {n for n, _ in granted(st)} - set(waiting)):
        warn(f"轉送帳號登記了 {name}，但他沒有開通的通道：不用的話選「移除同事」移除")
    pending = sorted(n for n, u in st.get("users", {}).items() if not u.get("entry") and n not in waiting)
    if pending:
        say("等開通碼的同事：" + "、".join(pending))


def switch_check(st, reg):
    """「檢查設定」的 Switch 部分：連不連得到 Switch、通道的設定檔、每位經 Switch 的同事。剛重新啟動過全部通道時回傳 True。"""
    t = st["switch"]
    switch = f"{t['switch']}:{t['port']}"
    got = keyscan(t["switch"], t["port"], t["hostkey"].split()[0])
    if t["hostkey"] in got:
        ok(f"從這台連得到 Switch（{switch}），主機金鑰和 Switch 碼裡的相同")
    elif got:
        warn(f"Switch（{switch}）回傳的主機金鑰和 Switch 碼裡的不同：通道會拒絕連線。請和 Switch 的管理員核對指紋")
    else:
        warn(f"從這台連不到 Switch（{switch}）的 SSH：請 Switch 的管理員確認雲端防火牆開放了 {st['from']}")
    problems = []
    if read_text(P(f"{TUNNEL_DIR}/ssh_config")) != tunnel_conf_text(t):
        problems.append(f"{TUNNEL_DIR}/ssh_config 和 Switch 碼不一致")
    if read_text(P(f"{TUNNEL_DIR}/known_hosts")) != f"tp-switch {t['hostkey']}\n":
        problems.append(f"{TUNNEL_DIR}/known_hosts 裡的 Switch 主機金鑰和 Switch 碼裡的不同")
    if read_text(P(f"/etc/systemd/system/{TUNNEL_UNIT}")) != read_text(os.path.join(KIT, "claude-side", "systemd", TUNNEL_UNIT)):
        problems.append(f"/etc/systemd/system/{TUNNEL_UNIT} 和這份設定包裡的不同")
    if any(os.path.exists(P(f)) for f in OLD_PROXY_FILES):
        problems.append("上一版的本機轉送埠 tp-switch-proxy 還在（直接轉到 Switch 的 SSH 埠）")
    for p in problems:
        warn(p)
    if problems and yes("重新寫入通道的設定（並移除上一版的轉送埠），再重新啟動每位同事的通道？"):
        remove_old_proxy(st)
        tunnel_setup(t)
        tunnels_restart(st)
        return True
    users = [(n, u) for n, u in granted(st) if not on_direct(u)]
    retry = []
    for name, u in users:
        started = False
        env = f"TP_FORWARD={ENTRY_HOST}:{u['entry']}:{t['server']}:{u['port']}"
        if env not in (read_text(P(f"{TUNNEL_DIR}/users/{name}.env")) or "").splitlines() or not tunnel_pub(name):
            warn(f"{name}：通道的設定檔或通道金鑰不見了或不對")
            if yes(f"重新寫入 {name} 的通道設定並重新啟動？（通道金鑰不見了的話，要重新登記他）"):
                tunnel_key(name)
                tunnel_start(name, u["entry"], t, u["port"])
                started = True
        elif not service_active(unit_of(name)):
            warn(f"{name}：通道 {unit_of(name)} 沒有在執行")
            if yes(f"啟動 {name} 的通道？"):
                tunnel_start(name, u["entry"], t, u["port"])
                started = True
        r = tunnel_wait(u["entry"], u["hostkey"]) if started else tunnel_probe(u["entry"], u["hostkey"])
        if r == "ok":
            ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器（主機金鑰和開通碼裡的相同）")
        else:
            tunnel_report(name, r, u["entry"])
            if r != "wrong" and not started:
                retry.append((name, u))
        relay_differs(name, u, reg)
    # 通道會自己重試；但 Switch 的登記改過時，要重新連線才會生效
    if retry and yes(f"重新啟動沒有通的通道（{'、'.join(n for n, _ in retry)}）再試一次？"
                     "（GPU 端處理好了的話；Switch 的登記改過後，通道要重新連線才會生效）"):
        for name, u in retry:
            tunnel_start(name, u["entry"], t, u["port"])
        for name, u in retry:
            r = tunnel_wait(u["entry"], u["hostkey"])
            if r == "ok":
                ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器（主機金鑰和開通碼裡的相同）")
            else:
                tunnel_report(name, r, u["entry"])
    return False


def jp_claude_changed(st):
    v = ask("Claude Code 伺服器的新 IP（多個用逗號分開，也可以寫網段）", st["claude"], check=check_from)
    if v == st["claude"]:
        say("沒有變更。")
        return
    if st.get("direct") and from_overlap(v, st["direct"]["from"]):
        raise Fail(f"{v} 和 GPU 伺服器的出口 IP（{st['direct']['from']}）重疊：從 Claude Code 伺服器只能登入 {relay_user()}，"
                   "直連會連不上。請和網路管理員核對這兩個 IP")
    revoked_first(st, v)
    say(f"轉送帳號 tp-relay 改成只能從 {v} 登入；已登記的同事會一起更新。")
    say(f"{CLAUDE_SOURCE_CONF} 也改成 {v}：從那裡只能登入 tp-relay。")
    if not yes("執行？"):
        return
    relay_setup(v, [entry_range(st.get("switch") or st["direct"])])
    st["claude"] = v        # tp-relay 已經只接受從 v 登入；下面失敗時，下次執行腳本照 v 再試
    jp_claude_source(st, v)


# ---- 直連（GPU 伺服器主動連到這台；R2.3.0 起）----
#
# GPU 伺服器用兩條 SSH 連線連到這台的帳號 tp-direct（不能登入、不能執行指令，也不能從這台連往任何地方），
# 在這台的 127.0.0.1 開埠等連線（ssh 的 RemoteForward）：
#   同事用  DIRECT_OFFSET + 容器埠（例如容器埠 2222 → 127.0.0.1:26222）→ 這位同事的容器
#   管理用  DIRECT_ADMIN（127.0.0.1:26022）→ GPU 伺服器自己的 SSH，只給管理員登入用
# 走直連的同事（u["path"] == "direct"）入口埠不變，由 tp-entry@<入口埠>.socket 等連線，轉到 DIRECT_OFFSET + 容器埠；
# 經 Switch 的同事照舊由 tp-tunnel@<名稱> 開入口。連線碼、同事的 SSH 設定和 tp-relay 的登記，兩種路線都一樣。

def on_direct(u):
    return u.get("path") == "direct"


def direct_need(st):
    if not st.get("direct"):
        raise Fail("這台還沒設定直連：先選「設定或更新直連」")
    return st["direct"]


def direct_sshd_config():
    """sshd 的設定檔。測試時同一個帳號兼作 tp-relay 和 tp-direct，要用另一份設定檔分開檢查。"""
    return (os.environ.get("TP_DIRECT_SSHD_CONFIG") if TEST else None) or relay_paths()[0]


def direct_listen(d):
    """直連可以在這台等連線的位址：([管理用], [同事用，每個容器埠一個])。"""
    return ([f"{ENTRY_HOST}:{DIRECT_ADMIN}"],
            [f"{ENTRY_HOST}:{DIRECT_OFFSET + p}" for p in range(d["first"], d["last"] + 1)])


def direct_settings(d):
    """帳號 tp-direct 在 sshd 的設定：[(項目, 值)]。sshd -T 列出的有效設定也要是這些值。"""
    admin, users = direct_listen(d)
    return [("AuthorizedKeysFile", P(DIRECT_KEYS)), ("AuthorizedKeysCommand", "none"),
            ("AuthenticationMethods", "publickey"), ("PubkeyAuthentication", "yes"),
            ("PubkeyAcceptedAlgorithms", "ssh-ed25519"), ("MaxAuthTries", "1"),
            ("DisableForwarding", "no"), ("AllowTcpForwarding", "remote"),
            ("PermitListen", " ".join(admin + users)), ("PermitOpen", "none"), ("GatewayPorts", "no"),
            ("AllowStreamLocalForwarding", "no"), ("AllowAgentForwarding", "no"), ("X11Forwarding", "no"),
            ("PermitTunnel", "no"), ("PermitTTY", "no"), ("PermitUserRC", "no"), ("MaxSessions", "0"),
            ("ForceCommand", DIRECT_SHELL), ("ClientAliveInterval", "10"), ("ClientAliveCountMax", "3")]


def direct_conf_text(d):
    """交給 sshd 的設定只用 ASCII。"""
    return "\n".join([
        "# Generated by claude-side.py. Do not edit: it is rewritten when the direct connection is set up again.",
        f"# Account {DIRECT_USER}: the GPU host logs in with one of two keys and may only listen on the PermitListen",
        "# addresses of this machine (ssh -R). No shell, commands, outgoing connections or other forwarding.",
        f"# Which key may use which address, and from where, is in {P(DIRECT_KEYS)}.",
        "# ClientAlive: a dead connection is dropped after 30 seconds, so the next one can listen again.",
        f"Match User {DIRECT_USER}",
        *(f"\t{k} {v}" for k, v in direct_settings(d)), ""])


def direct_keys_text(d):
    """金鑰清單：同事用的那把只能開每個容器埠的位址，管理用的只能開 DIRECT_ADMIN；都只接受 GPU 伺服器的出口 IP。"""
    admin, users = direct_listen(d)
    out = ["# Generated by claude-side.py. Do not edit.\n"]
    for kind, listen in (("users", users), ("admin", admin)):
        opts = [f'from="{d["from"]}"'] + [f'permitlisten="{a}"' for a in listen]
        out.append(f"restrict,port-forwarding,{','.join(opts)} {d[kind]} tp-direct:{kind}\n")
    return "".join(out)


def sshd_effective(user, addr, conf=None):
    """帳號 user 從 addr 連進來時的有效設定（sshd -T，一行一項）。conf：只有測試時，轉送帳號的 sshd 設定檔和直連的不同。"""
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    r = run([sshd, "-T", "-f", conf or direct_sshd_config(), "-C", f"user={user},host=tp-check,addr={addr}"],
            check=False, capture=True, show=False)
    if r.returncode != 0:
        raise Fail("sshd -T 失敗：" + (r.stderr or "").strip())
    return r.stdout.splitlines()


def direct_not_effective(d):
    """從 GPU 伺服器的每個出口 IP 登入時，tp-direct 沒有生效的限制：[說明]。順便提醒會擋掉它的 AllowUsers 等設定。"""
    out, limits = [], set()
    for addr in d["from"].split(","):
        got = sshd_effective(DIRECT_USER, addr.split("/")[0])
        bad = [f"{k} {v}"[:80] for k, v in direct_settings(d) if f"{k.lower()} {v}" not in got]
        if bad:
            out.append(f"從 {addr} 登入時，{DIRECT_USER} 的這些限制沒有生效：{'；'.join(bad)}")
        limits |= {x for x in got if re.match(r"(allow|deny)(users|groups) ", x)}
    if limits and f"allowusers {DIRECT_USER}" not in limits:
        warn(f"sshd 有 AllowUsers、AllowGroups、DenyUsers 或 DenyGroups 設定，請確認 {DIRECT_USER} 沒有被擋掉："
             + "；".join(sorted(limits)))
    return out


def direct_sshd(d):
    """寫入帳號 tp-direct 的 sshd 設定和金鑰清單（d 是 None 時移除設定），檢查後重新載入 sshd。
    其他帳號的有效設定不能改變；從 GPU 伺服器的每個出口 IP 登入時，tp-direct 的限制都要生效。
    任何一項不符合或中途中斷就還原，sshd 不重新載入。重新載入失敗時丟出 Fail：寫入時檔案留著（再設定一次會再試），
    移除時放回原來的檔案（和還在執行的 sshd 一致）。"""
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    others = [u for u in dict.fromkeys(("root", os.environ.get("SUDO_USER"), relay_user(), "tp-relay-check-nobody"))
              if u and u != DIRECT_USER]
    before = {u: sshd_effective(u, "192.0.2.1") for u in others}
    old = {f: read_text(P(f)) for f in (DIRECT_KEYS, DIRECT_CONF)}
    passed = False
    try:
        if d:
            mkdir(os.path.dirname(DIRECT_KEYS))
            write_file(DIRECT_KEYS, direct_keys_text(d))
            write_file(DIRECT_CONF, direct_conf_text(d))
        else:
            rm_path(DIRECT_CONF)
        r = run([sshd, "-t", "-f", direct_sshd_config()], check=False, capture=True, show=False)
        if r.returncode != 0:
            raise Fail("sshd -t 不通過（已經還原，sshd 沒有重新載入）：" + ((r.stderr or "") + (r.stdout or "")).strip())
        for u in others:
            if sshd_effective(u, "192.0.2.1") != before[u]:
                raise Fail(f"加上 {DIRECT_CONF} 會改到帳號 {u} 的設定（已經還原，sshd 沒有重新載入）")
        bad = direct_not_effective(d) if d else []
        if bad:
            raise Fail(f"{'；'.join(bad)}（已經還原，sshd 沒有重新載入）。請確認 {direct_sshd_config()} 有 Include "
                       f"{os.path.dirname(DIRECT_CONF)}/*.conf，而且沒有放在 Match 區塊裡")
        passed = True
    finally:
        if not passed:
            direct_put_back(old)
    why = sshd_reload()
    if why and not d:
        direct_put_back(old)
        raise Fail(f"sshd 沒有重新載入（{why}）：已經放回 {DIRECT_CONF}")
    if why:
        raise Fail(f"sshd 沒有重新載入（{why}）：直連的設定還沒生效，沒有記為完成（設定檔已經寫好，再設定一次會再試）")
    if d:
        ok(f"{DIRECT_USER} 只能從 {d['from']} 登入，只能在這台的 {ENTRY_HOST} 開直連的埠："
           "sshd 已重新載入，實際生效的設定也檢查過")


def direct_put_back(old):
    for f, text in old.items():
        if text is None:
            rm_path(f)
        else:
            write_file(f, text)


def from_overlap(a, b):
    """兩組來源（IP 或網段，多個用逗號分開）有沒有重疊。"""
    x, y = ([ipaddress.IPv4Network(i) for i in v.split(",")] for v in (a, b))
    return any(i.overlaps(j) for i in x for j in y)


def check_direct(st, d):
    """直連的資料（直連金鑰碼的內容）可不可以用在這台。"""
    if not d["first"] <= d["last"] or d["last"] - d["first"] >= 100 or DIRECT_OFFSET + d["last"] > 65535:
        raise Fail(f"直連金鑰碼的容器埠範圍 {d['first']}–{d['last']} 不能用（最多 100 個埠）")
    t = st.get("switch")
    if t and (t["first"], t["last"]) != (d["first"], d["last"]):
        raise Fail(f"直連金鑰碼的容器埠範圍 {d['first']}–{d['last']} 和 Switch 碼的 {t['first']}–{t['last']} 不同："
                   "請 GPU 伺服器的管理員確認用的是發佈的設定包")
    if d["users"] == d["admin"]:
        raise Fail("直連金鑰碼裡同事用和管理用的是同一把金鑰：請 GPU 伺服器的管理員重新產生")
    if from_overlap(d["from"], st["claude"]):
        raise Fail(f"GPU 伺服器的出口 IP（{d['from']}）和 Claude Code 伺服器的來源（{st['claude']}）重疊："
                   f"從那裡只能登入 {relay_user()}，直連會連不上。請和網路管理員核對這兩個 IP")
    # 這台的位址：設定碼裡的（第一次設定時還沒有），和 GPU 伺服器連過來用的（還沒問時沒有）
    for host in dict.fromkeys(x for x in (st.get("hop1"), d.get("jump")) if x):
        check_separation(dict(st, direct=d, hop1=host, hop1_key=local_hostkey()), t)


def direct_links(d):
    """兩條連線的狀態：(管理用, 同事用)，值同 tunnel_probe。管理用的核對 GPU 伺服器的主機金鑰；
    同事用的只看第一個埠有沒有在等連線（每個容器埠是一起開、一起關的）。"""
    return (tunnel_probe(DIRECT_ADMIN, d["hostkey"]),
            "down" if entry_free(DIRECT_OFFSET + d["first"]) else "ok")


def direct_refused(d):
    """sshd 最近 15 分鐘的記錄裡，用直連的金鑰、但從沒有登記的 IP 連來的：回傳那個 IP，沒有就是空字串。
    （GPU 伺服器的出口 IP 改了時就會這樣。）"""
    r = run(["journalctl", "-u", "ssh.service", "-u", "sshd.service", "--since", "-15min", "--no-pager", "-o", "cat"],
            check=False, capture=True, show=False)
    found = re.findall(rf"Authentication tried for {re.escape(DIRECT_USER)} with correct key but not from a permitted "
                       r"host \(host=[^,]*, ip=([0-9.]+),", r.stdout or "")
    return found[-1] if found and valid_ipv4(found[-1]) and not from_overlap(found[-1], d["from"]) else ""


def direct_hint(st):
    """直連沒有連上時，接下來看哪裡。"""
    d = st["direct"]
    ip = direct_refused(d)
    if ip:
        say(f"  → 最近有用直連的金鑰、從沒有登記的 IP {ip} 連來的（登記的是 {d['from']}）。先向網路管理員確認 {ip} "
            "是 GPU 伺服器的出口 IP，再到「直連」選「GPU 伺服器的出口 IP 改了」")
        return
    say(f"  → 確認雲端防火牆開放 {d['from']} 連到這台的 SSH 埠 {d['port']}；請 GPU 伺服器的管理員執行 gpu-side.py "
        "選「直連」，會說明連不上的原因")


def direct_state(st):
    """印出兩條連線有沒有連上。都連上時回傳 True。"""
    admin, users = direct_links(st["direct"])
    if admin == "ok":
        ok("管理用的連線：連上了，主機金鑰是 GPU 伺服器的")
    elif admin == "wrong":
        warn(f"管理用的連線：從 {ENTRY_HOST}:{DIRECT_ADMIN} 收到的主機金鑰不是直連金鑰碼裡的。"
             "GPU 伺服器換過主機金鑰的話，請它的管理員重新產生直連金鑰碼；沒有換過就先不要用，請對方查明")
    elif admin == "silent":
        warn("管理用的連線：連上了，但沒有收到 GPU 伺服器的 SSH 回應。請 GPU 伺服器的管理員確認那台的 sshd 在執行")
    else:
        warn("管理用的連線：沒有連上")
    if users == "ok":
        ok("同事用的連線：連上了")
    else:
        warn("同事用的連線：沒有連上")
    if "down" in (admin, users):
        direct_hint(st)
    return admin == users == "ok"


# 走直連的同事的入口：tp-entry@<入口埠>.socket

def entry_unit(entry, kind="socket"):
    return f"tp-entry@{entry}.{kind}"


def entry_env_text(name, entry, port):
    return (f"# claude-side.py 寫入，不要手動修改：{name} 走直連。入口 {ENTRY_HOST}:{entry} → 直連 → {name} 的容器\n"
            f"TP_TARGET={ENTRY_HOST}:{DIRECT_OFFSET + port}\n")


def entry_setup():
    """/etc/tp-entry 和入口的 unit 檔。"""
    for unit in ENTRY_UNITS:
        src = os.path.join(KIT, "claude-side", "systemd", unit)
        if not os.path.isfile(src):
            raise Fail(f"找不到 {src}：請重新取得完整的跳板專用包")
        install_file(src, f"/etc/systemd/system/{unit}")
    mkdir(ENTRY_DIR)
    run(["systemctl", "daemon-reload"])


def entry_start(name, entry, port):
    write_file(f"{ENTRY_DIR}/{entry}.env", entry_env_text(name, entry, port))
    run(["systemctl", "enable", "--now", entry_unit(entry)])


def entry_stop(entry, forget=True):
    """關掉入口：停 socket（不再收新的連線）、停轉送的程式（正在用的連線中斷）、取消開機時啟動，再看這個埠還收不收連線。
    每一步都做，前一步失敗也一樣。確認都關了才刪它的設定檔（forget=False 時不刪）。回傳沒有做到的事。"""
    sock = entry_unit(entry)
    bad = [unit_off("stop", sock), unit_off("stop", entry_unit(entry, "service")), unit_off("disable", sock),
           "" if entry_closed(entry) else f"{ENTRY_HOST}:{entry} 還有程式在等連線，或確認不了（sudo ss -ltnp 'sport = :{entry}'）"]
    bad = [x for x in bad if x]
    if forget and not bad:
        rm_path(f"{ENTRY_DIR}/{entry}.env")
    return bad


def entry_alive(entry):
    """入口的單元還有沒有在執行，或重新開機後會不會自己啟動；查不到也算有。"""
    return (any(unit_running(entry_unit(entry, x)) is not False for x in ("socket", "service"))
            or unit_at_boot(entry_unit(entry)) is not False)


def entry_owners():
    """入口的設定檔：{入口埠: 寫的是哪位同事（看不出來時是空字串）}。確認入口關了才會刪掉它的設定檔（見 entry_stop）。"""
    files = os.listdir(P(ENTRY_DIR)) if os.path.isdir(P(ENTRY_DIR)) else []
    who = {int(f[:-4]): re.search(r"不要手動修改：(\S+) 走直連", read_text(P(f"{ENTRY_DIR}/{f}")) or "")
           for f in files if re.fullmatch(r"[0-9]+\.env", f)}
    return {p: m[1] if m else "" for p, m in who.items()}


def entry_ports():
    """這台有痕跡的入口埠：設定檔、開機時啟動的連結、systemd 記得的單元。查不到時丟出 Fail。"""
    r = run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--no-pager", "tp-entry@*"], check=False,
            capture=True, show=False, timeout=30)
    if r.returncode:
        raise Fail(f"查不到 systemd 有哪些入口（systemctl list-units 結束碼 {r.returncode}）")
    units = " ".join([*unit_wants(["tp-entry@"]), r.stdout or ""])
    return sorted(set(entry_owners()) | {int(p) for p in re.findall(r"tp-entry@([0-9]+)\.", units)})


def entry_ours(name, entry, port):
    """這個入口埠已經由這位同事的 tp-entry@ 開著，設定也對。"""
    return (service_active(entry_unit(entry))
            and read_text(P(f"{ENTRY_DIR}/{entry}.env")) == entry_env_text(name, entry, port))


# 同事走的路線：直連，或經 Switch 的通道

def path_start(st, name, u):
    if on_direct(u):
        entry_start(name, u["entry"], u["port"])
    else:
        tunnel_start(name, u["entry"], st["switch"], u["port"])


def path_stop(name, u):
    """停掉這位同事的入口：他正在用的連線會中斷。回傳沒有做到的事；不是空的時，入口可能還開著。"""
    if on_direct(u):
        return entry_stop(u["entry"])
    return tunnel_stop(name) or ([] if entry_closed(u["entry"]) else [f"{ENTRY_HOST}:{u['entry']} 還有程式在等連線，或確認不了"])


def direct_report(st, name, result, port):
    """說明直連為什麼沒有通到這位同事的容器。result 同 tunnel_probe。"""
    at = f"{ENTRY_HOST}:{DIRECT_OFFSET + port}"
    if result == "wrong":
        warn(f"{name}：經直連（{at}）收到的主機金鑰不是他的容器的（開通碼裡的）。可能容器重建過：請 GPU 伺服器的管理員"
             "再產生一次開通碼，在這裡選「開通同事」貼上。同事連線時會因為主機金鑰不符被拒絕，不會連到別的地方。")
    elif result == "down":
        warn(f"{name}：直連沒有連上（{at} 沒有在等連線）。")
        direct_hint(st)
    else:
        warn(f"{name}：直連連上了，但沒有轉到他的容器（{at} 收下連線後沒有收到 SSH）。")
        say("  → VM 或他的容器沒有開：請 GPU 伺服器的管理員在 GPU 伺服器和 VM 上執行 gpu-side.py 選「檢查」")


def jp_choose_path(st, name, u):
    """還沒開通的同事要走哪條路線；只有一條時不問。"""
    if not st.get("direct"):
        u.pop("path", None)
    elif not st.get("switch") or yes(f"{name} 走直連？（選 n 是經 Switch）"):
        u["path"] = "direct"
    else:
        u.pop("path", None)


def grant_direct(st, name, u, data, entry):
    """開通走直連的同事：先確認直連通到他的容器，再開他的入口、登記金鑰、產生連線碼。"""
    port = data["port"]
    # 入口停了、轉送的程式卻還在的話，以前那位同事的連線可能還通：也不能給別人用
    if not entry_ours(name, entry, port) and (not entry_free(entry) or unit_running(entry_unit(entry, "service")) is not False):
        raise Fail(f"這台的 {entry} 埠已經有別的程式在用，或無法確認原入口的設定。未變更現有服務。"
                   f"先選「檢查設定」（沒有人用的入口可以在那裡關掉），再核對 {entry_unit(entry)}、{entry_unit(entry, 'service')} "
                   f"和 sudo ss -ltnp 'sport = :{entry}' 的結果")
    say(f"開通 {name}（走直連，不經 Switch）：")
    say(f"  1. 確認經直連（這台的 {ENTRY_HOST}:{DIRECT_OFFSET + port}）收到的主機金鑰就是 {name} 的容器的（開通碼裡的）。")
    say(f"  2. 入口 {entry_unit(entry)}：在這台的 {ENTRY_HOST}:{entry} 等連線，轉到直連的那個埠。")
    say(f"  3. 轉送帳號 tp-relay 登記 {name} 的金鑰：只能從 Claude Code 伺服器登入，只能轉送到 {ENTRY_HOST}:{entry}。")
    if not yes("執行？"):
        return
    r = tunnel_probe(DIRECT_OFFSET + port, data["hostkey"])
    if r == "ok":
        entry_setup()
        entry_start(name, entry, port)
        r = tunnel_wait(entry, data["hostkey"])
        if r == "ok":
            ok(f"經 {ENTRY_HOST}:{entry} 連到 {name} 的容器，主機金鑰和開通碼裡的相同")
            if relay_register(name, u["key"], f"{ENTRY_HOST}:{entry}"):
                if u.get("entry") not in (None, entry):       # 容器埠換了：舊的入口不留，現有的登入也結束（它們仍開得了舊的埠）
                    for x in entry_stop(u["entry"]):
                        warn(f"他原來的入口沒有確認關閉：{x}。選「檢查設定」再關一次")
                    for x in tried(end_logins, lambda x: x["key"] in key_prints([u["key"]])):
                        warn(f"他原來的登入沒有確認中斷：{x}")
                u.update(port=port, entry=entry, hostkey=data["hostkey"], user=data["user"], path="direct")
                save_state(st)
                show_access(name, u)
                return
    if r != "ok":
        direct_report(st, name, r, port)
    # 沒有開通成功：入口回到原本的狀態，和這台記錄的一致
    if u.get("entry") != entry and not entry_free(entry):
        for x in entry_stop(entry):
            warn(f"剛才開的入口沒有確認關閉：{x}。選「檢查設定」再關一次")
    if r != "ok":
        raise Fail(f"沒有通到 {name} 的容器（上面有原因），所以沒有登記他的金鑰，也沒有產生連線碼。"
                   "處理好之後，再選「開通同事」貼上同一個開通碼")


def jp_move(st):
    """一位同事換路線：先確認新的路線可以用才換；換了不通，或中途中斷，就回到原本的路線。"""
    direct_need(st)
    if not st.get("switch"):
        say("這台不使用 Switch：每位同事都走直連。")
        return
    users = dict(granted(st))
    for name, u in users.items():
        say(f"  {name:<16} {'直連' if on_direct(u) else '經 Switch'}")
    name = pick_name(sorted(users), "換誰的路線")
    if not name:
        return
    u, t = users[name], st["switch"]
    new = dict(u, path="direct")
    if on_direct(u):
        new.pop("path")
        say(f"先確認從這台連得到 Switch（{t['switch']}:{t['port']}）…")
        if t["hostkey"] not in keyscan(t["switch"], t["port"], t["hostkey"].split()[0]) or not tunnel_pub(name):
            raise Fail(f"從這台連不到 Switch，或沒有 {name} 的通道金鑰：{name} 維持走直連，沒有變更")
    else:
        say(f"先確認直連通到 {name} 的容器…")
        r = tunnel_probe(DIRECT_OFFSET + u["port"], u["hostkey"])
        if r != "ok":
            direct_report(st, name, r, u["port"])
            raise Fail(f"直連現在不能用：{name} 維持經 Switch，沒有變更")
        entry_setup()
    where = "直連" if on_direct(new) else "經 Switch"
    ok(f"可以換成{cjk_gap(where)}")
    say(f"換的時候，{name} 正在執行的 tp run、tp sh 和傳檔會中斷，他再執行一次就好；tp bg 的背景任務不受影響。")
    say("入口埠、連線碼和他的設定都不變。")
    if not yes(f"現在把 {name} 換成{cjk_gap(where)}？"):
        return
    moved, bad = False, []
    try:
        bad = path_stop(name, u)        # 沒有確認停掉就不換：原本的路線還通的話，下面會誤以為是新的路線通了
        if not bad:
            path_start(st, name, new)
            r = tunnel_wait(u["entry"], u["hostkey"])
            if r == "ok":
                st["users"][name] = new
                save_state(st)
                moved = True
    finally:
        if not moved:
            say(f"沒有換成：{name} 回到原本的路線。")
            st["users"][name] = u
            for x in bad or path_stop(name, new):
                warn(x)
            path_start(st, name, u)
    if moved:
        ok(f"{name} 換成{cjk_gap(where)}了：入口 {ENTRY_HOST}:{u['entry']} 通到他的容器，主機金鑰和開通碼裡的相同")
        return
    if bad:
        say("原本的路線沒有確認停掉（上面有原因），所以沒有換。")
    elif on_direct(new):
        direct_report(st, name, r, u["port"])
    else:
        tunnel_report(name, r, u["entry"])
    back = tunnel_wait(u["entry"], u["hostkey"])
    raise Fail(f"{name} 沒有換路線" + ("，原本的路線已經恢復" if back == "ok" else "；原本的路線也還沒通，請選「檢查設定」"))


def jp_direct_setup(st, first=False):
    """設定或更新直連。first：這台第一次設定、選了直連。這時沒有「貼上 Switch 碼」那一步，它建立的轉送帳號等也在這裡做；
    沒做完要丟出 Stop，不能直接返回（不然這一步會記成完成）。"""
    old = st.get("direct") or {}
    if first:
        say("請 GPU 伺服器的管理員在那台執行 gpu-side.py gpu，選「直連」的「產生直連金鑰碼」，把直連金鑰碼給你。")
    data = code_read("DKEY", "貼上直連金鑰碼（GPU 伺服器的管理員產生的；" + ("沒有新的就" if old else "還沒拿到就") + "直接按 Enter"
                     + ("，先離開）：" if first and not old else "）："))
    if not data:
        if first and not old:
            raise Stop("等 GPU 伺服器的管理員給的直連金鑰碼")
        if not old or not first and not yes("金鑰照舊，只改這台的 IP 或 SSH 埠？", False):
            return
        data = {k: old[k] for k in CODE_FIELDS["DKEY"]}
    check_direct(st, data)
    say("GPU 伺服器會主動連到這台。要填它連過來用的 IP（在雲端的話是這台的公開 IP；只能填 IP，不能填主機名稱）：")
    known = old.get("jump") or next((x for x in (st.get("hop1"), *local_ipv4s()) if valid_ipv4(x) and not is_private(x)), None)
    ip = ask("GPU 伺服器連到這台用的 IP", known, check=lambda v: None if valid_ipv4(v) else "要是 IPv4 位址，例如 203.0.113.10")
    port = int(ask("GPU 伺服器連到這台用的 SSH 埠", old.get("port") or local_ssh_port(), check=check_port))
    d = dict(data, jump=ip, port=port)
    check_direct(st, d)
    if not old and not os.path.exists(P(DIRECT_CONF)):      # 檔案在的話，是上次沒做完：開著那些埠的可能就是直連
        admin, users = direct_listen(d)
        busy = [a for a in admin + users if not entry_free(int(a.rsplit(":", 1)[1]))]
        if busy:
            raise Fail(f"直連要用的埠已經有別的程式在用：{'、'.join(busy[:5])}{' 等' if len(busy) > 5 else ''}。"
                       "請先查明是什麼程式（sudo ss -ltnp），沒有變更任何設定")
    say("接下來在這台設定：")
    say(f"  1. 帳號 {DIRECT_USER}（系統帳號，不能登入），只接受直連金鑰碼裡的兩把金鑰，只能從 {d['from']} 登入。")
    say(f"     只能在這台的 {ENTRY_HOST} 開直連的埠等連線：不能開 shell、執行指令，也不能從這台連往任何地方。")
    say(f"     管理用的金鑰只能開 {DIRECT_ADMIN}，同事用的只能開 {DIRECT_OFFSET + d['first']}–{DIRECT_OFFSET + d['last']}。")
    say(f"  2. sshd 設定 {DIRECT_CONF}：套用前比對 root、{relay_user()} 和其他帳號的有效設定，有任何不同就還原。")
    say("  3. 入口的單元檔 tp-entry@：" + ("開通同事時才會為他啟用。" if first else "同事換成直連時才會啟用。"))
    if first:
        relay_plan(4, st, entry_range(d))
        say(f"  6. 帳號 {TUNNEL_USER}（系統帳號，不能登入）和 {TUNNEL_DIR}：放每位同事的通道金鑰。申請碼、開通碼的格式裡有它，走直連時不用來連線。")
    if st.get("switch"):
        say("同事現在的連線不受影響。之後再逐一選誰換成直連。")
    if not yes("執行？"):
        if first:
            raise Stop("選擇先不執行")
        return
    if first:
        remove_old_proxy(st)
        tunnel_dirs()
        relay_account(st, entry_range(d))
    direct_account()
    direct_sshd(d)
    entry_setup()
    if any(old.get(k) not in (None, d[k]) for k in ("users", "admin")):
        say("金鑰換了：中斷用舊金鑰連上的直連，GPU 伺服器會用新的金鑰重新連上。")
        run(["pkill", "-u", DIRECT_USER], check=False)
    st["direct"] = d
    if first:
        st["tunnel"] = 1
        for u in st.get("users", {}).values():
            u["path"] = "direct"
    save_state(st)
    jp_show_direct(st)
    say(f"請先在雲端防火牆（安全群組）開放 {d['from']} 連到這台的 {port}/tcp，再把直連碼交給 GPU 伺服器的管理員。")
    say("對方貼上以後，這裡再選一次「直連」就看得到有沒有連上。")


def jp_show_direct(st):
    d = direct_need(st)
    code_show("DIRECT", {"jump": d["jump"], "port": d["port"], "hostkey": local_hostkey(), "user": DIRECT_USER,
                         "listen": DIRECT_OFFSET + d["first"], "admin": DIRECT_ADMIN}, "GPU 伺服器的管理員")


def jp_direct_ip(st):
    d = direct_need(st)
    ip = direct_refused(d)
    if ip:
        say(f"最近有用直連的金鑰、從沒有登記的 IP {ip} 連來的。先向網路管理員確認它是不是 GPU 伺服器的出口 IP。")
    say("可以同時寫新舊兩個（用逗號分開），等確定只用新的以後再改一次。")
    v = ask("GPU 伺服器的出口 IP（多個用逗號分開，也可以寫網段）", d["from"], check=check_from)
    if v == d["from"]:
        say("沒有變更。")
        return
    new = dict(d, **{"from": v})
    check_direct(st, new)
    if not yes(f"改成只接受從 {v} 連來的直連？"):
        return
    direct_sshd(new)
    st["direct"] = new
    save_state(st)
    say(f"雲端防火牆（安全群組）也要開放 {v} 連到這台的 {d['port']}/tcp。GPU 伺服器那邊不用做什麼，約 10 秒會重試一次。")


def jp_admin_login(st):
    d = direct_need(st)
    here = f"<跳板機帳號>@{d['jump']}" + ("" if d["port"] == 22 else f":{d['port']}")
    say("管理員從自己的電腦登入 GPU 伺服器和 VM：先登入這台跳板機，再沿著管理用的連線過去。")
    say("把下面這一段放進自己電腦的 ~/.ssh/config，< > 的部分換成自己的帳號。私鑰只留在自己的電腦；不要放在 Claude 伺服器上。")
    for line in ("Host tp-gpu-host", "  HostName 127.0.0.1", f"  Port {DIRECT_ADMIN}", "  User <GPU 伺服器帳號>",
                 f"  ProxyJump {here}", "  HostKeyAlias tp-gpu-host", "  StrictHostKeyChecking yes",
                 "Host tp-gpu-vm", "  HostName 172.31.251.2", "  User tpadmin", "  ProxyJump tp-gpu-host",
                 "  HostKeyAlias tp-gpu-vm"):
        say("    " + line)
    say("GPU 伺服器的主機金鑰（來自直連金鑰碼）加到同一台電腦的 ~/.ssh/known_hosts，自成一行：")
    say(f"tp-gpu-host {d['hostkey']}")
    say("之後執行 ssh tp-gpu-host 登入 GPU 伺服器，ssh tp-gpu-vm 登入 VM。第一次登入 VM 時，"
        "把顯示的指紋和 GPU 伺服器的選單 2 印出的核對。")
    say("兩台都要先加上這位管理員的公開金鑰：GPU 伺服器在他自己的帳號，VM 在那台執行 gpu-side.py 選「登入這台 VM 的管理員公開金鑰」。")


def jp_drop_switch(st):
    d = direct_need(st)
    if not st.get("switch"):
        say("這台不使用 Switch。")
        return
    removing_first(st)
    left = [n for n, u in granted(st) if not on_direct(u)]
    if left:
        raise Fail(f"還有同事經 Switch：{'、'.join(left)}。先選「換某位同事的路線」把他們換成直連")
    if not direct_state(st):
        raise Fail("直連要兩條都連上，才能停用 Switch")
    say(f"會停掉並刪除通道服務 {TUNNEL_UNIT} 和 {TUNNEL_DIR} 裡 Switch 的位址、主機金鑰，之後這台不再連到 Switch。")
    say(f"帳號 {TUNNEL_USER} 和每位同事的通道金鑰留著：申請碼、開通碼的格式裡還有它，但不再用來連線。")
    say("之後新增同事時，VM 產生的開通碼直接交給這台的管理員。")
    if not yes("停用 Switch？之後要再用它，得選「再加上 Switch」貼上 Switch 碼", False):
        return
    names = tunnel_names(st)
    remove_tunnels(names)
    for f in [f"{TUNNEL_DIR}/ssh_config", f"{TUNNEL_DIR}/known_hosts"] + [f"{TUNNEL_DIR}/users/{n}.env" for n in names]:
        rm_path(f)
    for u in st.get("users", {}).values():
        u["path"] = "direct"
    st.pop("switch")
    save_state(st)
    ok("這台不再使用 Switch：每位同事都走直連")
    say(f"還要做的：請 Switch 的管理員執行 gpu-side.py 的 remove 移除那台的 tp 設定，GPU 伺服器的管理員到「直連」選"
        f"「停用 Switch 的入口」。GPU 伺服器的出口 IP 之後會變的話，先在這裡加上新的（現在登記的是 {d['from']}）。")


def direct_remove():
    """移除直連：入口的單元、sshd 設定、帳號（GPU 伺服器的連線會中斷）。"""
    remove_entries()
    if os.path.exists(P(DIRECT_CONF)):
        direct_sshd(None)
    if user_exists(DIRECT_USER) and (TEST or pwd.getpwnam(DIRECT_USER).pw_shell in NOLOGIN):
        drop_user(DIRECT_USER)
    rm_path(os.path.dirname(DIRECT_KEYS))


def remove_entries():
    """停掉並刪除走直連的同事的入口。有沒停掉的就停在這裡：單元檔刪了以後更難停。"""
    # 已經停了、開機時也不會啟動的不用再停：那個埠現在可能是他經 Switch 的通道在用
    bad = [x for e in entry_ports() if entry_alive(e) for x in entry_stop(e)]
    if bad:
        raise Fail("入口沒有都確認關閉，所以沒有刪除單元檔：" + "；".join(bad) + "。處理後再執行一次")
    for f in [f"/etc/systemd/system/{u}" for u in ENTRY_UNITS] + unit_wants(["tp-entry@"]) + [ENTRY_DIR]:
        rm_path(f)
    run(["systemctl", "daemon-reload"])


def jp_drop_direct(st):
    direct_need(st)
    if not st.get("switch"):
        raise Fail("這台只有直連這條路線，移除以後同事都連不上。要移除這台全部的 tp 設定，執行 claude-side.py remove jump")
    removing_first(st)
    left = [n for n, u in granted(st) if on_direct(u)]
    if left:
        raise Fail(f"還有同事走直連：{'、'.join(left)}。先選「換某位同事的路線」把他們換回 Switch")
    if not yes("移除直連？管理員沿著它登入 GPU 伺服器的連線也會中斷；經 Switch 的同事不受影響", False):
        return
    direct_remove()
    for u in st.get("users", {}).values():
        u.pop("path", None)
    st.pop("direct")
    save_state(st)
    ok("已移除直連。也請 GPU 伺服器的管理員執行 gpu-side.py，到「直連」選「移除直連」；雲端防火牆開放的規則要自己刪")


def relay_differs(name, u, reg):
    k = reg.get(name)
    if not k or k["key"] != u["key"] or k["dest"] != f"{ENTRY_HOST}:{u['entry']}":
        warn(f"{name} 在轉送帳號 tp-relay 的登記和這台記錄的不同：選「開通同事」再貼一次他的開通碼")


def direct_check(st, reg):
    """「檢查設定」的直連部分：這台的設定檔、兩條連線、每位走直連的同事。"""
    d = st["direct"]
    problems = []
    if read_text(P(DIRECT_CONF)) != direct_conf_text(d) or read_text(P(DIRECT_KEYS)) != direct_keys_text(d):
        problems.append(f"{DIRECT_CONF} 或 {DIRECT_KEYS} 和這台記錄的不同")
    problems += direct_not_effective(d)
    for unit in ENTRY_UNITS:
        if read_text(P(f"/etc/systemd/system/{unit}")) != read_text(os.path.join(KIT, "claude-side", "systemd", unit)):
            problems.append(f"/etc/systemd/system/{unit} 和這份設定包裡的不同")
    for p in problems:
        warn(p)
    if problems and yes("重新寫入直連的設定？（已經連上的連線不受影響）"):
        direct_sshd(d)
        entry_setup()
    direct_state(st)
    users = [(n, u) for n, u in granted(st) if on_direct(u)]
    if users and entry_free(DIRECT_OFFSET + d["first"]):
        warn("走直連的同事現在都連不上：" + "、".join(n for n, _ in users))
        return
    for name, u in users:
        if not entry_ours(name, u["entry"], u["port"]):
            warn(f"{name}：入口 {entry_unit(u['entry'])} 沒有在執行，或設定不對")
            if not yes(f"重新寫入並啟動 {name} 的入口？"):
                continue
            bad = entry_stop(u["entry"])
            if bad:
                warn(f"{name}：原來的入口停不下來，沒有重新啟動：{'；'.join(bad)}")
                continue
            entry_start(name, u["entry"], u["port"])
        r = tunnel_probe(DIRECT_OFFSET + u["port"], u["hostkey"])
        if r == "ok" and tunnel_probe(u["entry"], u["hostkey"]) == "ok":
            ok(f"{name}：入口 {ENTRY_HOST}:{u['entry']} 經直連通到他的容器（主機金鑰和開通碼裡的相同）")
        elif r == "ok":
            warn(f"{name}：直連通到他的容器，但入口 {ENTRY_HOST}:{u['entry']} 沒有轉過去。"
                 f"看 sudo journalctl -u {entry_unit(u['entry'], 'service')} -n 50")
        else:
            direct_report(st, name, r, u["port"])
        relay_differs(name, u, reg)


def jp_direct(st):
    """選單 13。"""
    if st.get("direct"):
        direct_state(st)
    menu = [
        ("1", "設定或更新直連（貼上直連金鑰碼 → 直連碼交給 GPU 伺服器的管理員）", lambda: jp_direct_setup(st)),
        ("2", "換某位同事的路線（經 Switch ↔ 直連）", lambda: jp_move(st)),
        ("3", "GPU 伺服器的出口 IP 改了", lambda: jp_direct_ip(st)),
        ("4", "再印一次直連碼", lambda: jp_show_direct(st)),
        ("5", "管理員從自己的電腦登入 GPU 伺服器和 VM 的設定", lambda: jp_admin_login(st)),
        ("6", "停用 Switch（同事都換成直連以後）", lambda: jp_drop_switch(st)),
        ("7", "移除直連（回到只經 Switch）", lambda: jp_drop_direct(st)),
    ]
    # 不使用 Switch 時不列出要有兩條路線才用得到的三項
    menu_loop("直連（GPU 伺服器主動連到這台，不經 Switch）",
              [m for m in menu if st.get("switch") or not st.get("direct") or m[0] not in ("2", "6", "7")])


def claude_source_text(frm):
    return f"Match Address {frm}\n    AllowUsers {relay_user()}\nMatch all\n"


def jp_claude_source(st, frm):
    """claude_source(frm)，確認 sshd 重新載入以後，才在進度紀錄記下已生效（st["claude_source"]）；
    失敗時這個記號已經清掉，下次執行腳本時 jp_claude_source_missing 會再試。"""
    st.pop("claude_source", None)
    save_state(st)
    claude_source(frm)
    st["claude_source"] = frm
    save_state(st)


def jp_claude_source_missing(st):
    """設定步驟都做完後：CLAUDE_SOURCE_CONF 不存在、和 st["claude"] 不符，或還沒確認 sshd 重新載入
    （R2.2.4 以前設定好的跳板機、上次重新載入失敗）時套用；檔案內容相同也會再試重新載入。已經生效就不動。
    失敗時說明原因、不記為完成，照常進選單，下次執行再試。"""
    same = read_text(P(CLAUDE_SOURCE_CONF)) == claude_source_text(st["claude"])
    if same and st.get("claude_source") == st["claude"]:
        return
    if same:
        say(f"確認 sshd 已載入 {CLAUDE_SOURCE_CONF}（從 {st['claude']} 只能登入 tp-relay）：")
    else:
        say(f"這一版新增：從 Claude Code 伺服器（{st['claude']}）只能登入 tp-relay，不能登入這台的其他帳號（包括 root）。")
    try:
        jp_claude_source(st, st["claude"])
    except Fail as e:
        say(f"✗ {e}。修正後再執行一次這個腳本，會再試一次")
        log(f"失敗：{e}")


def sshd_reload():
    """重新載入正在執行的 sshd 並確認：單元在執行、systemctl reload 成功、之後仍在執行。成功回傳 None，否則回傳原因。"""
    def running(unit):
        return run(["systemctl", "is-active", "--quiet", unit], check=False, show=False).returncode == 0
    for unit in ("ssh.service", "sshd.service"):
        if running(unit):
            r = run(["systemctl", "reload", unit], check=False, capture=True)
            if r.returncode != 0:
                detail = ((r.stderr or "") + (r.stdout or "")).strip()
                return f"systemctl reload {unit} 失敗，結束碼 {r.returncode}" + (f"：{detail}" if detail else "")
            time.sleep(0 if TEST else 1)
            return None if running(unit) else f"重新載入後 {unit} 沒有在執行"
    return "ssh.service、sshd.service 都沒有在執行"


def claude_source(frm):
    """寫入 CLAUDE_SOURCE_CONF：從 Claude Code 伺服器的來源 frm 只能登入轉送帳號；frm 是 None 時移除這個檔案。
    改完先用 sshd -t 檢查設定；寫入時再用 sshd -T 確認從 frm 的每個來源登入時，實際生效的 AllowUsers 只有轉送帳號
    （別的設定檔可能替同一個來源另外允許帳號）。不通過或中途中斷就還原，sshd 不重新載入。
    通過後重新載入 sshd，確認成功才印出成功；失敗時丟出 Fail：寫入時檔案留著（下次執行再試），
    移除時放回原來的檔案（和還在執行的 sshd 一致，再執行一次 remove jump 會再試）。"""
    user = relay_user()
    sshd = "/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else "sshd"
    conf = relay_paths()[0]
    old = read_text(P(CLAUDE_SOURCE_CONF))
    passed = False
    try:
        if frm:
            write_file(CLAUDE_SOURCE_CONF, claude_source_text(frm))
        else:
            rm_path(CLAUDE_SOURCE_CONF)
        r = run([sshd, "-t", "-f", conf], check=False, capture=True, show=False)
        if r.returncode != 0:
            raise Fail("sshd -t 不通過（已經還原，sshd 沒有重新載入）：" + ((r.stderr or "") + (r.stdout or "")).strip())
        for addr in (frm.split(",") if frm else []):
            addr = addr.split("/")[0]
            for u in dict.fromkeys(x for x in (user, "root", os.environ.get("SUDO_USER"), "tp-relay-check-nobody") if x):
                r = run([sshd, "-T", "-f", conf, "-C", f"user={u},host=tp-check,addr={addr}"],
                        check=False, capture=True, show=False)
                if r.returncode != 0:
                    raise Fail("sshd -T 失敗（已經還原，sshd 沒有重新載入）：" + (r.stderr or "").strip())
                got = [x.split(" ", 1)[1] for x in r.stdout.splitlines() if x.startswith("allowusers ")]
                if got != [user]:
                    raise Fail(f"從 {addr} 以 {u} 登入時，實際生效的 AllowUsers 是「{' '.join(got) or '沒有限制'}」，"
                               f"應該只有 {user}（已經還原，sshd 沒有重新載入）。請確認 {conf} 有 Include "
                               f"{os.path.dirname(CLAUDE_SOURCE_CONF)}/*.conf，而且別的設定沒有替這個來源另外允許帳號")
        passed = True
    finally:
        if not passed:
            if old is None:
                rm_path(CLAUDE_SOURCE_CONF)
            else:
                write_file(CLAUDE_SOURCE_CONF, old)
    why = sshd_reload()
    if why and not frm:
        if old is not None:
            write_file(CLAUDE_SOURCE_CONF, old)
        raise Fail(f"sshd 沒有重新載入（{why}）：已經放回 {CLAUDE_SOURCE_CONF}，限制仍然有效")
    if why:
        raise Fail(f"sshd 沒有重新載入（{why}）：從 {frm} 只能登入 {user} 的限制還沒生效，沒有記為完成（設定檔已經寫好）")
    if frm:
        ok(f"從 {frm} 只能登入 {user}：sshd 已重新載入，實際生效的 AllowUsers 也檢查過")


# ======================================================================
# Claude Code 伺服器
# ======================================================================
TOOLS = {"ssh": "openssh-client", "ssh-keygen": "openssh-client", "ssh-keyscan": "openssh-client", "rsync": "rsync"}
CLIENT_FILES = ("tp-mode.py", "tp-env.py", "tp", "install-tp.py")
SITE_HEADER = "# Claude 伺服器的管理員用 claude-side.py 寫入的設定碼；同事的 install-tp.py 會讀這個檔案。不要手動修改。\n"


def site_body(text):
    """site.code 裡的設定碼：去掉 # 開頭的說明（和 install-tp.py 的讀法相同），換了說明的文字不算換了設定碼。"""
    return "".join(line.strip() for line in (text or "").splitlines() if not line.lstrip().startswith("#"))


def claude_role():
    begin("claude", "Claude 伺服器")
    st = load_state()
    offer_remove_other_kits()
    if st.get("site"):
        try:
            code_decode(st["site"], "SITE")
        except CodeError:
            # 舊版的設定碼裡有 Switch（或跳板本機的轉送埠）：這一版只有跳板機
            say("這一版的設定碼格式不同（裡面只有跳板機）。請在跳板機上用這一版的 claude-side.py 產生新的設定碼，再貼上；")
            say(f"之後每位同事要拿跳板機的管理員給的連線碼，再執行一次 {INSTALL}。")
            st.pop("site")
            st["done"] = [k for k in st["done"] if k != "site"]
            save_state(st)
    run_steps(st, [
        ("tools", "確認 SSH 和 rsync", cl_tools),
        ("site", f"貼上設定碼，把同事用的 install-tp.py、tp、tp-mode.py、tp-env.py 放到 {OPT}", cl_site),
    ])
    if refresh_notes(f"{OPT}/site.code", SITE_HEADER + st["site"] + "\n"):
        ok("site.code 換成這一版的說明文字（設定碼沒變）")
    stale = [f for f in CLIENT_FILES
             if read_text(P(f"{OPT}/{f}")) != read_text(os.path.join(KIT, "claude-side", f))]
    if stale:
        say(f"這份設定包的 {'、'.join(stale)} 和 {OPT} 裡的不同：要換成這一版的話選 2。")
    say(f"新增同事：請這位同事在這台用自己的帳號執行 {INSTALL}（不要加 sudo）。")
    menu_loop("Claude Code 伺服器", [
        ("1", "貼上新的設定碼", lambda: cl_site(st, again=True)),
        ("2", f"更新 {OPT} 的檔案（換了新版設定包後）", lambda: cl_install(st)),
        ("3", "檢查（也從這台連到跳板機試試）", lambda: cl_check(st)),
    ])


def cl_tools(st):
    missing = sorted({pkg for cmd, pkg in TOOLS.items() if not shutil.which(cmd)})
    if not missing:
        ok("必要的連線工具齊全")
        return
    say(f"缺少套件：{'、'.join(missing)}")
    if not yes(f"安裝（apt-get install {' '.join(missing)}）？"):
        raise Stop("選擇先不安裝")
    apt_install(missing)


def cl_site(st, again=False):
    data = code_read("SITE", "貼上設定碼（還沒拿到就直接按 Enter，先離開）：")
    if not data:
        if again:
            return
        raise Stop("等設定碼：在跳板機上執行 sudo python3 -I claude-side.py jump 會產生")
    verify_hostkey(data["hop1"], data["hop1_port"], data["hop1_key"], "跳板機",
                   "可能位址或埠寫錯，或跳板機的防火牆不讓這台連過去。")
    st["site"] = code_encode("SITE", data)
    cl_install(st)
    save_state(st)


def user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def others_can_modify(path):
    """除了 root 和執行這個腳本的管理員，還有別的帳號能修改 path 嗎？回傳原因，沒有就回傳空字串。
    群組可寫入只在群組是擁有者自己的（Ubuntu 預設每個帳號一個同名群組、umask 002）時才不算。"""
    st = os.lstat(path)
    admins = {0, os.getuid()}
    if os.environ.get("SUDO_UID", "").isdigit():
        admins.add(int(os.environ["SUDO_UID"]))
    if stat.S_ISLNK(st.st_mode):
        return "是符號連結"
    if st.st_uid not in admins:
        return f"擁有者是 {user_name(st.st_uid)}"
    if st.st_mode & 0o002:
        return "所有帳號都能修改"
    if st.st_mode & 0o020:
        owner = user_name(st.st_uid)
        try:
            g = grp.getgrgid(st.st_gid)
        except KeyError:
            return f"群組 {st.st_gid} 能修改"
        others = (set(g.gr_mem) | {p.pw_name for p in pwd.getpwall() if p.pw_gid == st.st_gid}) - {owner}
        if others or g.gr_name != owner:
            return f"群組 {g.gr_name}" + (f"（{'、'.join(sorted(others))}）" if others else "") + " 能修改"
    return ""


def cl_install(st):
    src = os.path.join(KIT, "claude-side")
    for f in CLIENT_FILES:
        if not os.path.isfile(os.path.join(src, f)):
            raise Fail(f"找不到 {os.path.join(src, f)}：請重新取得完整的 Claude 專用包")
    # 每位同事都會執行 /opt 裡的 tp、install-tp.py：設定包要是別人也能改，就可能被換掉
    bad = [f"{p}：{why}" for p in (KIT, src, *(os.path.join(src, name) for name in CLIENT_FILES))
           if (why := others_can_modify(p))]
    if bad:
        raise Fail("設定包別的帳號也能修改，不能放給同事用：\n    " + "\n    ".join(bad)
                   + f"\n  請執行 sudo chown -R root:root {shlex.quote(KIT)} && sudo chmod -R go-w {shlex.quote(KIT)}"
                   "（或把設定包複製到只有管理員能修改的地方），再執行一次")
    existed = os.path.exists(P(f"{OPT}/site.code"))
    mkdir(OPT)
    new_files = [f for f in CLIENT_FILES if install_file(os.path.join(src, f), f"{OPT}/{f}", 0o755)]
    old = read_text(P(f"{OPT}/site.code"))
    write_file(f"{OPT}/site.code", SITE_HEADER + st["site"] + "\n")
    changed = site_body(old) != st["site"]
    ok(f"{OPT} 準備好了")
    say(f"請同事在這台用自己的帳號執行（不要加 sudo）：{INSTALL}")
    what = "、".join((["設定碼"] if changed else []) + new_files)
    if existed and what:
        say(f"{what} 換了新版：已經安裝過的同事也要再執行一次上面的指令，才會用新的設定、"
            "新的 tp 指令和新的 Claude Code 規則（他們用的 tp 是安裝時複製過去的）。")


def cl_check(st):
    d = code_decode(st["site"], "SITE")[1]
    for f in CLIENT_FILES:
        cur, kit = P(f"{OPT}/{f}"), os.path.join(KIT, "claude-side", f)
        if not os.path.isfile(cur):
            warn(f"{OPT}/{f} 不見了：選 2 重新放")
        elif read_text(cur) != read_text(kit):
            warn(f"{OPT}/{f} 和這份設定包裡的不同：要換成這一版的話選 2")
        else:
            ok(f"{OPT}/{f}")
    if site_body(read_text(P(f"{OPT}/site.code"))) != st["site"]:
        warn(f"{OPT}/site.code 和最後貼上的設定碼不同：選 2 重新寫入")
    else:
        ok(f"{OPT}/site.code")
    got = keyscan(d["hop1"], d["hop1_port"], d["hop1_key"].split()[0])
    if d["hop1_key"] in got:
        ok(f"從這台連得到跳板機（{d['hop1']}:{d['hop1_port']}），主機金鑰和設定碼裡的相同")
    elif got:
        warn(f"跳板機（{d['hop1']}:{d['hop1_port']}）回傳的主機金鑰和設定碼裡的不同：請在跳板機上再印一次設定碼核對")
    else:
        warn(f"從這台連不到跳板機（{d['hop1']}:{d['hop1_port']}）的 SSH")


# ======================================================================
# 移除這台的 tp 設定（sudo python3 -I claude-side.py remove）
# ======================================================================

def tunnel_names(st):
    names = set(st.get("users", {}))
    try:
        names |= {f[:-4] for f in os.listdir(P(f"{TUNNEL_DIR}/users")) if f.endswith(".env")}
    except OSError:
        pass
    return sorted(names)


def remove_tunnels(names):
    said = systemctl("stop", "tp-tunnel@*.service")         # 也停掉這台沒有記錄的
    bad = [x for n in names for x in tunnel_stop(n)] or [said] * bool(said)
    if bad:
        raise Fail("通道沒有都確認停掉，所以沒有刪除單元檔：" + "；".join(bad) + "。處理後再執行一次")
    for f in [f"/etc/systemd/system/{TUNNEL_UNIT}"] + unit_wants(["tp-tunnel@"]):
        rm_path(f)
    run(["systemctl", "daemon-reload"])


def jump_remove():
    begin("jump", "跳板機：移除這台的 tp 設定", removing=True)
    st = load_state()
    items = []
    if (os.path.exists(P(DIRECT_CONF)) or os.path.isdir(P(os.path.dirname(DIRECT_KEYS))) or os.path.isdir(P(ENTRY_DIR))
            or unit_wants(["tp-entry@"]) or any(os.path.exists(P(f"/etc/systemd/system/{u}")) for u in ENTRY_UNITS)):
        items.append((f"直連：帳號 {DIRECT_USER}、sshd 設定 {DIRECT_CONF}、走直連的同事的入口 tp-entry@"
                      "（GPU 伺服器連到這台的連線，和走直連的同事的連線都會中斷）", direct_remove, None))
    names = tunnel_names(st)
    if names or os.path.exists(P(f"/etc/systemd/system/{TUNNEL_UNIT}")) or unit_wants(["tp-tunnel@"]):
        items.append((f"通道服務 tp-tunnel@（{len(names)} 位同事{('：' + '、'.join(names)) if names else ''}）："
                      "停掉並刪除單元檔；同事經過這台的連線會中斷", lambda: remove_tunnels(names), None))
    if os.path.isdir(P(TUNNEL_DIR)):
        items.append((f"{TUNNEL_DIR}（通道的金鑰、SSH 設定、Switch 的主機金鑰）", lambda: rm_path(TUNNEL_DIR), None))
    if user_exists(TUNNEL_USER) and (TEST or pwd.getpwnam(TUNNEL_USER).pw_shell in NOLOGIN):
        items.append((f"帳號 {TUNNEL_USER}（通道服務用的，不能登入）", lambda: drop_user(TUNNEL_USER), None))
    _, conf, keys = relay_paths()
    if os.path.exists(conf) or os.path.isdir(os.path.dirname(keys)) or user_exists(relay_user()):
        items.append((f"轉送帳號 {relay_user()}：sshd 設定 {conf}、金鑰清單（{len(relay_keys())} 把）、帳號本身",
                      lambda: relay("uninstall"), None))
    if os.path.exists(P(CLAUDE_SOURCE_CONF)):
        items.append((f"sshd 設定 {CLAUDE_SOURCE_CONF}（從 Claude Code 伺服器只能登入 {relay_user()}）",
                      lambda: claude_source(None), None))
    if st.get("proxy_port") is not None or any(os.path.exists(P(f)) for f in OLD_PROXY_FILES):
        items.append(("上一版的本機轉送埠 tp-switch-proxy（直接轉到 Switch 的 SSH 埠）", lambda: remove_old_proxy(st),
                      None))
    old, notes = dbg_found()
    items += old + removed_state("jump")
    notes.append("雲端主控臺的防火牆為 tp 開放的規則（如果有），要在雲端主控臺自己刪")
    remove_all("跳板機", items, notes)


def user_text(path, limit=1 << 20):
    """以 root 讀別人家目錄裡的檔案：只讀一般檔案（不跟著最後一層的連結，也不讀裝置和管線），最多 limit 位元組。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return os.read(fd, limit).decode("utf-8", "replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def tp_accounts():
    """裝了 tp（或舊版 GPU 偵錯工具的個人設定）的帳號：[(帳號, 家目錄)]。"""
    if TEST:
        pairs = [tuple(x.split(":", 1)) for x in os.environ.get("TP_TEST_HOMES", "").split(",") if ":" in x]
    else:
        pairs = [(p.pw_name, p.pw_dir) for p in pwd.getpwall() if p.pw_uid >= 1000 and p.pw_uid != 65534]
    marks = (".local/bin/tp-mode.py", ".local/bin/tp-env.py", ".ssh/tp-gpu.conf", ".ssh/tp-gpu.json",
             ".ssh/tp_gpu_ed25519", ".ssh/id_ed25519_dbg_gpu", ".ssh/known_hosts_dbg_gpu")
    out = []
    for user, home in pairs:
        if not home.startswith("/") or not os.path.isdir(home):
            continue
        if (any(os.path.lexists(os.path.join(home, m)) for m in marks)
                or "TP_HOST=${TP_HOST:-tp-gpu}" in user_text(os.path.join(home, ".local/bin/tp"))
                or "<!-- >>> tp-gpu >>> -->" in user_text(os.path.join(home, ".claude/CLAUDE.md"))
                or "# BEGIN gpu-debug client" in user_text(os.path.join(home, ".ssh/config"))):
            out.append((user, home))
    return out


def remove_for_users(accounts, done):
    """用各帳號自己的身分執行設定包裡的 install-tp.py --remove --yes（先複製到大家讀得到、只有 root 能改的地方）。"""
    d = tempfile.mkdtemp(prefix="tp-remove-")
    try:
        os.chmod(d, 0o755)
        script = os.path.join(d, "install-tp.py")
        shutil.copyfile(os.path.join(KIT, "claude-side", "install-tp.py"), script)
        os.chmod(script, 0o644)
        for user, home in accounts:
            try:
                shell = pwd.getpwnam(user).pw_shell or "/bin/sh"
            except KeyError:
                shell = "/bin/sh"
            say(f"  {user}：")
            r = run(["runuser", "-u", user, "--", "env", "-i", f"HOME={home}", f"USER={user}", f"LOGNAME={user}",
                     f"SHELL={shell}", "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8",
                     "python3", "-I", script, "--remove", "--yes"], check=False)
            if r.returncode == 0:
                done.append(user)
            else:
                warn(f"{user} 的 tp 沒有全部移除（結束碼 {r.returncode}，原因在上面）：請他照用戶手冊的「移除」自己處理")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def claude_remove():
    begin("claude", "Claude 伺服器：移除這台的 tp 設定", removing=True)
    items = []
    accounts, done = tp_accounts(), []
    if accounts:
        items.append((f"同事帳號裡的 tp：{'、'.join(u for u, _ in accounts)}（用各帳號自己的身分執行 install-tp.py --remove）",
                      lambda: remove_for_users(accounts, done),
                      "也替這些帳號移除 tp？（只動 tp 和舊版工具加的檔案和設定。不替他們移除的話，請他們照用戶手冊自己移除）"))
    if os.path.isdir(P(OPT)):
        items.append((f"{OPT}（同事用的 install-tp.py、tp、tp-mode.py、tp-env.py 和設定碼）", lambda: rm_path(OPT), None))
    old, notes = dbg_found()
    items += old + removed_state("claude")
    if remove_all("Claude 伺服器", items, notes):
        left = [u for u, _ in accounts if u not in done]
        if left:
            say(f"這些帳號裡的 tp 還在：{'、'.join(left)}。請他們照用戶手冊的「移除」自己刪（不需要 {OPT}）。")


# ======================================================================

def detect_role():
    for r in ("jump", "claude"):
        if has_state(r):
            return r
    c = choose("這台是哪一台？", [("1", ROLES_NAME["jump"]), ("2", ROLES_NAME["claude"])])
    return {"1": "jump", "2": "claude"}.get(c)


def main(argv):
    roles = {"jump": jump_role, "claude": claude_role}
    removers = {"jump": jump_remove, "claude": claude_remove}
    args = argv[1:]
    remove = args[:1] == ["remove"]
    if remove:
        args = args[1:]
    if len(args) > 1 or (args and args[0] not in roles):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    prepare_env()
    if not TEST and os.geteuid() != 0:
        print("請用 sudo 執行：sudo python3 -I claude-side.py" + (" remove" if remove else "")
              + (f" {args[0]}" if args else ""), file=sys.stderr)
        return 2
    role = args[0] if args else DEPLOY_ROLE
    if DEPLOY_ROLE not in ("jump", "claude") or role != DEPLOY_ROLE or not verify_release():
        print("請使用完好的對應角色包。不可在這台機器上執行完整原始碼或其他角色的設定。", file=sys.stderr)
        return 2
    if not remove and role == "claude" and any(os.path.lexists(P(p)) for p in
            ("/etc/tp-tunnel", "/etc/ssh/tp-relay", "/etc/systemd/system/tp-tunnel@.service",
             "/etc/systemd/system/tp-switch-proxy@.socket", "/srv/tp-gpu", "/srv/tp-vm")):
        print("偵測到其他角色的服務，不能同機部署。", file=sys.stderr)
        return 1
    return wrap(removers[role] if remove else roles[role])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
