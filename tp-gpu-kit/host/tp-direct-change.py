#!/usr/bin/python3
"""換直連的設定：新的連得上才換，連不上就自動換回原來的（GPU 伺服器，R2.3.2 起）。

gpu-side.py 只把要換的設定放進 /etc/tp-direct/request，再啟動 tp-direct-change.service 執行這個程式。從那時候起，
動到連線的每一步都由這個程式做，和那個腳本、管理員的 SSH 連線都沒有關係：那邊斷線或結束了，這裡照樣做完。
它自己被停掉，或這台重新開機，systemd 會再啟動它，從 /etc/tp-direct/change.json 記下的階段接著做。

階段（change.json 的 phase）：
  try   兩條連線都不動。用新的設定另外登入跳板機（同事用、管理用各一次，不開埠）。登入不了就到此為止，沒有變更。
        原來的設定缺了檔案，或指到別的地方時也是（incomplete）：換了以後會換不回來。
        只換金鑰時還登入不了：先確定這個程式換得了（ready），才到 wait；之後 gpu-side.py 才印出新的直連金鑰碼。
  new   換成新的設定：先換同事用的，連上以後才換管理用的。兩條都開好每個埠、維持 20 秒，才到 keep。
  old   新的沒有連上：換回原來的設定，重新連線。原來連著的都連回來了，才算換回來。
  wait  新的和原來的都連不上：輪流試，哪一組先連上就留下哪一組，重新開機以後也接著試。
        換金鑰時也在這個階段等：照用原來的金鑰，等跳板機改收新的金鑰、原來的連不上了，才換成新的。
  keep  新的連上了：改成正式的檔案。只有走到這裡，原來的設定、主機金鑰和私鑰才會被覆寫。

不管停在哪裡，這台都還會自己連線：
  - 連線只會重新啟動，不會只是停掉。正在用的設定檔指到的主機金鑰和私鑰，隨時都是完整的一組。
  - 檔案一次整個換掉，不會只寫一半。要動連線以前，先記在 change.json。

換了設定檔，不等於那條連線已經換過去：systemd 可能沒有接受重新啟動的要求，ssh 還照原來讀到的設定連著，服務一樣是 active。
所以每一條都要看到服務用現在的設定檔重新啟動過才算（R2.3.3 起，見 Change 的說明）；還沒有的一直再要求，另一條不動。

只動 /etc/tp-direct 和 tp-direct@.service、tp-direct-try@.service 這兩個單元檔，只執行 systemctl 和 journalctl。
WireGuard、路由、防火牆、VM、容器和同事的資料都不碰（tp-direct-change.service 也沒有給它動網路設定的權限）。

記錄：sudo journalctl -u tp-direct-change
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

TEST = os.environ.get("TP_SETUP_TEST") if os.getuid() != 0 else None    # 測試用：路徑都改到這個目錄底下
ROOT = TEST or ""
BIN = os.path.join(TEST, "bin") if TEST else "/usr/bin"
SCALE = float(os.environ.get("TP_DIRECT_SCALE", "1")) if TEST else 1    # 測試用：等的時間縮短
DIR = ROOT + "/etc/tp-direct"
RECORD, LAST, REQUEST, OLD = (f"{DIR}/{x}" for x in ("change.json", "last.json", "request", "old"))
UNIT = ROOT + "/etc/systemd/system/tp-direct@.service"
TRY_UNIT = ROOT + "/etc/systemd/system/tp-direct-try@.service"
KINDS = {"users": "同事用", "admin": "管理用"}      # 照這個順序換：沿著管理用的連線登入這台的人最後才會斷線
TAKE_TURNS = "這台會輪流試新的和原來的設定，哪一組先連上就留下哪一組。重新開機以後也接著試，不用操作。"

# 等多久（秒）。服務每 10 秒重試一次；上一條連線異常斷掉時，它在跳板機上開的埠最多約 30 秒後才會放掉。
SETTLE = 60 * SCALE                                 # 開始以前：原來的連線剛好在重新連線，或這台剛開機時，先等一下
NEW, OLD_BACK = 60 * SCALE, 90 * SCALE              # 新的設定、換回原來的設定：最多等這麼久
HOLD_NEW, HOLD_OLD = 20 * SCALE, 10 * SCALE         # 連上以後維持這麼久才算數：一連上又斷掉的不算
TURN, TURN_REFUSED = 60 * SCALE, 20 * SCALE         # 輪流試：一組試多久；跳板機已經拒絕的話就不用等那麼久
TURN_MOST = 300 * SCALE                             # 輪流試：一直連上又斷掉、沒有一條維持得住的，最多等這麼久
RETRY, POLL = 5 * SCALE, 1 * SCALE                  # 登入失敗、要求 systemd 沒有成功，多久以後再試；多久看一次狀態

stale = True            # 單元檔可能換過，systemd 還沒有重新讀取。剛開始執行時不知道上次停在哪裡，也先當成沒有


# ---- 檔案、systemd ----

def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def load(path):
    data = read(path)
    return None if data is None else json.loads(data)


def content(path):
    return (read(path) or b"").decode(errors="replace")


def options(path):
    """ssh 設定檔裡寫的選項：{小寫的名稱: [值]}。和 ssh 一樣不分大小寫，也可以寫成「選項=值」、加引號或方括號，yes 也可以寫成 true。"""
    found = {}
    for name, value in re.findall(r"^[ \t]*(\w+)(?:[ \t]*=[ \t]*|[ \t]+)(.*)$", content(path), re.M):
        value = " ".join(re.sub(r'["\[\]]', "", value).split())
        found.setdefault(name.lower(), []).append("yes" if value.lower() in ("yes", "true") else value)
    return found


def sync(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, data, mode, uid=0, gid=0):
    """整個檔案一次換掉，寫進磁碟才返回：在哪裡停電，留下的都是完整的舊檔案或新檔案。"""
    tmp = path + ".tp-new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fchmod(fd, mode)
        if not TEST:
            os.fchown(fd, uid, gid)
        os.fsync(fd)
    os.replace(tmp, path)
    sync(os.path.dirname(path))


def place(src, dst):
    """把 dst 換成 src（內容、擁有者、權限都照 src）。內容本來就相同時不動。回傳有沒有換。"""
    with open(src, "rb") as f:
        data = f.read()
        st = os.fstat(f.fileno())
    if data == read(dst):
        return False
    write(dst, data, st.st_mode & 0o777, st.st_uid, st.st_gid)
    return True


def remove(path):
    """刪掉檔案或資料夾；本來就沒有也可以。"""
    if os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)
    else:
        return False
    return True


def command(name, *args, limit=120):
    """執行 systemctl 或 journalctl。失敗、limit 秒沒有回應都不丟出錯誤：有沒有做到，由後面的檢查決定。"""
    try:
        return subprocess.run([f"{BIN}/{name}", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=limit)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 255, "", str(e))


def insist(*args, tries=3):
    """執行 systemctl，沒有成功就過幾秒再試。回傳成功了沒有。"""
    for n in range(tries):
        if n:
            time.sleep(RETRY)
        if command("systemctl", *args).returncode == 0:
            return True
    return False


def place_unit(src, dst=UNIT):
    """換單元檔（內容相同時不動）。換了以後 systemd 要重新讀取才有用：見 reload。"""
    global stale
    if place(src, dst):
        stale = True


def reload(tries=1):
    """讓 systemd 重新讀取換過的單元檔：沒有讀過就重新啟動的話，用的還是舊的。回傳讀過了沒有。
    直連的單元檔不見了的時候不做：systemd 重新讀取以後，連著的那兩條斷線時就不會再重新啟動了。"""
    global stale
    if stale and os.path.exists(UNIT):
        stale = not insist("daemon-reload", tries=tries)
    return not stale


def link(kind):
    return f"tp-direct@{kind}.service"


def states():
    """兩條連線的狀態：{kind: (狀態, 什麼時候連上的, 這是哪一次執行)}，時間是開機以後的秒數。
    ssh 登入跳板機、每個埠都開好以後，服務才是 active（見 tp-direct@.service），所以 active 就是真的連上了。
    服務每啟動一次，InvocationID 就換一個；沒有在執行時可能是空的。一時讀不到時狀態是空的，哪一次執行是 None。
    連著卻沒有 InvocationID 的話（不應該有），用連上的時間分辨：不能因為分不出來，就一直要求重新啟動。"""
    r = command("systemctl", "show", "-p", "Id,ActiveState,ActiveEnterTimestampMonotonic,InvocationID",
                *map(link, KINDS), limit=30)
    units = {}
    for part in r.stdout.split("\n\n"):
        v = dict(x.split("=", 1) for x in part.splitlines() if "=" in x)
        state, at = v.get("ActiveState", ""), v.get("ActiveEnterTimestampMonotonic") or "0"
        units[v.get("Id")] = state, int(at) / 1e6, v.get("InvocationID") or (at if state == "active" else "")
    return {k: units.get(link(k), ("", 0, None)) for k in KINDS}


def messages(unit, since):
    """unit 的 ssh 從 since（開機以後的秒數）到現在留在系統記錄裡的訊息（可能以「tp-direct@跳板機:」開頭），不含 systemd 自己的。"""
    start = time.time() - time.monotonic() + since
    r = command("journalctl", "-u", unit, "--since", f"@{start:.6f}", "-n", "40", "--no-pager", "-o", "cat")
    return [x for x in r.stdout.splitlines() if x.strip()
            and not re.match(r"(Starting|Started|Stopping|Stopped|Failed to start|tp-direct(-try)?@\w+\.service)", x)]


def boot_id():
    return (read(ROOT + "/proc/sys/kernel/random/boot_id") or b"").decode().strip()


def names(kinds):
    return "、".join(KINDS[k] for k in kinds)


def note(*lines):
    try:
        print("\n".join(lines), flush=True)
    except (OSError, ValueError):
        pass


# ---- 一次變更 ----

class Change:
    """rec 是 change.json 的內容：gpu-side.py 寫的部分（id、phase、new、keys、from、to、jump、check、hints、refused），
    和這裡加上的（was、off、side、why、at、todo、log）。

    把一條連線換成另一組設定有三步，每一步都確認過才往下，都記在 change.json，停在哪一步都接得下去：
      1. 設定檔換好了      at[kind] 是現在的設定檔屬於哪一組（new、old）
      2. systemd 接受了重新啟動的要求
      3. 服務用這個設定檔啟動過了：到這裡才從 todo 劃掉，它連上才算數（on）
    todo[kind] 是還沒有到第 3 步的：
      step  file：正在換設定檔；ready：換好了，還沒有要求重新啟動，或 systemd 沒有接受；asked：接受了
      run   設定檔換好的時候，服務正在執行的是哪一次。之後是另一次，才是用現在的設定檔啟動的
      uses  那一次執行用的是哪一組；不確定時是 None
      stop  要的是停掉它，不是重新啟動
    設定檔的內容對、服務是 active，都不表示已經換過去：可能還是上一次執行，用的是另一組設定。
    apart 是開始換的時候，連著的就不是設定檔裡那一台的，和那是哪一次執行（gpu-side.py 看它的 TCP 連線）：它用的不是
    這兩組設定。沒有動到它的話就讓它連著，也不說它連回原來的了；動過再換回來的話，一定要重新啟動。"""

    def __init__(self, rec):
        self.rec = rec
        self.dir = f"{DIR}/{rec['new']}"        # 新的設定：next（換設定），或 wait（只換金鑰）
        self.due = {}                           # 每一項要求，什麼時候才能再做一次
        rec.setdefault("log", [])
        rec.setdefault("apart", {})
        if "todo" not in rec:                   # gpu-side.py 剛交來的
            rec.update(at=dict.fromkeys(KINDS, "old"), todo={})
        elif isinstance(rec["todo"], list):
            self.older()

    def older(self):
        """R2.3.2 留下來的記錄：todo 是一份名單，要求過重新啟動（since）就劃掉，不管 systemd 有沒有接受。
        在那以後沒有再連上過的，可能根本沒有重新啟動，連著的還是另一組設定：都要再重新啟動一次。
        還沒有開始換的（try），沒有記下更早那一次的情形，不知道連著的是哪一台。"""
        rec = self.rec
        since, seen = rec.pop("since", {}) if rec.pop("boot", None) == boot_id() else {}, states()
        left = [k for k in KINDS if k in rec["todo"] or k in since and seen[k][1] < since[k]]
        rec.update(todo={k: {"step": "file", "run": None, "uses": None, "stop": False} for k in left},
                   at={k: "new" if read(f"{DIR}/{k}.conf") == read(f"{self.dir}/{k}.conf") else "old" for k in KINDS},
                   apart={k: seen[k][2] for k in KINDS} if rec["phase"] == "try" else {})

    def save(self, must=True):
        """must 是 False 時，寫不下來（例如磁碟滿了）也繼續。"""
        try:
            write(RECORD, json.dumps(self.rec, ensure_ascii=False, indent=1).encode(), 0o600)
        except OSError:
            if must:
                raise

    def go(self, phase, **more):
        self.rec.update(more, phase=phase)
        self.save()

    def say(self, *lines):
        """印到系統記錄，也留給 gpu-side.py 看。說明寫不下來不影響要做的事。"""
        self.rec["log"] = (self.rec["log"] + list(lines))[-60:]
        note(*lines)
        self.save(must=False)

    # -- 兩條連線 --

    def apart(self, kind, run):
        """這一次執行（run）連著的不是設定檔裡的那一台。之後自己斷線、重新連過的話，用的就是設定檔裡的了。"""
        apart = self.rec["apart"]
        return kind in apart and (run is None or not apart[kind] or run == apart[kind])

    def uses(self, kind, run):
        """這條連線的這一次執行（run）用的是哪一組設定；不確定，或兩組都不是時是 None。"""
        todo = self.rec["todo"].get(kind)
        if not todo:
            return None if self.apart(kind, run) else self.rec["at"][kind]
        if run is not None and run == todo["run"]:
            return todo["uses"]
        if not run or todo["step"] == "file":
            return None                         # 讀不到狀態、沒有在執行，或不知道它是換設定檔以前還是以後啟動的
        return self.rec["at"][kind]

    def move(self, side, kinds):
        """把 kinds 換成 side 的設定（new：新的，old：原來的）；本來就是這一組的不動，連著的就不會斷。
        換成新的：先換服務（新舊兩個位址都能連），再換設定檔；換回來時相反。停在中間重新開機的話，
        每一條的設定檔和服務還是配得起來，都連得出去。"""
        rec, src = self.rec, self.dir if side == "new" else OLD
        if side == "new":
            place_unit(f"{src}/unit")
            if not reload(3):                   # 不能接著換：重新啟動的話，用的是原來的服務，連不到新的位址
                raise RuntimeError("systemctl daemon-reload 沒有成功")
        seen = states()
        for k in kinds:
            if rec["at"][k] == side and k not in rec["todo"]:
                self.mend(k)                    # 連線用的本來就是這一組
                continue
            run = seen[k][2]
            rec["todo"][k] = {"step": "file", "run": run, "uses": self.uses(k, run),
                              # 本來就停用的那一條，換回來的時候也停掉
                              "stop": bool(side == "old" and k in rec.get("off", ()) and rec.get("was"))}
            rec["at"][k] = side
            self.due.pop(k, None)
            self.save()                         # 先記下來：還沒換完就停掉的話，接著做的時候會補上
            place(f"{src}/{k}.conf", f"{DIR}/{k}.conf")
            self.placed(k, states()[k][2])
        if side == "old" and os.path.exists(f"{src}/unit"):
            place_unit(f"{src}/unit")
            reload()                            # 沒有成功也照樣換回來：現在的服務新舊兩個位址都能連。push 會再試
        self.push()

    def mend(self, kind):
        """設定檔不見了的話補回來：兩組都留著一份。不用重新啟動：連著的不受影響，沒有連著的下一次重試就會讀到。"""
        src = f"{self.dir if self.rec['at'][kind] == 'new' else OLD}/{kind}.conf"
        if os.path.exists(src):
            place(src, f"{DIR}/{kind}.conf")

    def placed(self, kind, run):
        """設定檔換好了，服務現在執行的是 run 這一次：和換以前是同一次的話，用的還是原來那一組；不是的話就不確定。"""
        t = self.rec["todo"][kind]
        if t["step"] == "file" and run is not None:
            t.update(step="ready", uses=t["uses"] if run == t["run"] else None, run=run)

    def push(self):
        """還沒有用現在的設定檔重新啟動的（todo）：看到它重新啟動過了就劃掉；要求沒有成功，或一直沒有重新啟動，就再要求一次。
        不在 todo 裡的連線不動：已經換好、連著的那一條，不會因為另一條還沒有換好而斷線。"""
        rec, todo = self.rec, self.rec["todo"]
        if stale and time.monotonic() >= self.due.get("unit", 0):
            reload()
            self.due["unit"] = time.monotonic() + RETRY
        if not todo:
            return
        before = json.dumps(todo)
        for k, t in list(todo.items()):
            state, _, run = states()[k]         # 每一條都重新看一次：上一條的要求可能等了很久才有回答
            if run is None:                     # 讀不到狀態時，不知道它重新啟動了沒有：先不動
                continue
            self.placed(k, run)
            if run == t["run"]:                 # 還沒有重新啟動。沒有動過就又換回來的話，用的本來就是這一組
                done = t["uses"] == rec["at"][k]
            else:
                done = run != ""
            if state in ("inactive", "failed") if t["stop"] else done:
                del todo[k]
                rec["apart"].pop(k, None)
            elif state != "deactivating" and time.monotonic() >= self.due.get(k, 0):
                self.ask(k, t)
        if json.dumps(todo) != before:
            self.save(must=False)               # 寫不下來也沒關係：接著做的時候，再看一次它重新啟動過沒有

    def ask(self, kind, t):
        """要求 systemd 重新啟動（或停掉）這條連線，不等結果。沒有成功的話，原因說一次。"""
        r = command("systemctl", "stop" if t["stop"] else "restart", "--no-block", link(kind), limit=30)
        self.due[kind] = time.monotonic() + RETRY
        t["step"] = "ready" if r.returncode else "asked"
        error = (r.stderr.strip() or f"結束碼 {r.returncode}").splitlines()[-1] if r.returncode else ""
        if error and error != t.get("error"):
            self.say(f"！systemd 沒有接受{'停掉' if t['stop'] else '重新啟動'}{KINDS[kind]}連線的要求，會一直再試：",
                     "    " + error)
        t["error"] = error

    def on(self):
        """用現在這組設定連著的：{kind: 連上幾秒了}。還沒有重新啟動過的（todo），連著的是另一組設定，不算。"""
        now = time.monotonic()
        return {k: now - at for k, (s, at, _) in states().items() if s == "active" and k not in self.rec["todo"]}

    def held(self, kinds, hold):
        """kinds 都連著、維持 hold 秒了，而且每一條都換好了（不在 kinds 裡的也是）。"""
        on = self.on()
        return not self.rec["todo"] and all(on.get(k, -1) >= hold for k in kinds)

    def connected(self, kinds, hold, limit):
        """等 kinds 都連上，而且維持 hold 秒。limit 秒還沒連上就是沒有連上。"""
        end = time.monotonic() + limit
        while True:
            self.push()
            if self.held(kinds, hold):
                return True
            now = time.monotonic()
            if now >= end + hold or now >= end and not self.held(kinds, 0):
                return False
            time.sleep(POLL)

    def why(self, kinds, since, unit="tp-direct@", error=""):
        """這幾條沒有連上的原因：ssh 的訊息，和它對到的說明。error 是沒有 ssh 的訊息時，systemctl 說的。"""
        out = []
        for k in kinds:
            t = self.rec["todo"].get(k)
            if t:
                out.append(f"  → {KINDS[k]}：還沒有{'停掉' if t['stop'] else '重新啟動'}，用的還是換以前的那一組設定。會一直要求 systemd，不用操作")
                out += ["    " + t["error"]] if t.get("error") else []
                continue
            lines = list(dict.fromkeys(messages(f"{unit}{k}.service", since)))      # 每次重試都一樣的只留一次
            hint = next((h for x in reversed(lines) for pats, h in self.rec["hints"]
                         if any(p in x for p in pats)), None)
            out.append(f"  → {KINDS[k]}：" + (hint or ("看下面 ssh 的訊息" if lines else "系統記錄裡還沒有 ssh 的訊息")))
            out += ["    " + x for x in lines[-2:] or error.splitlines()[:1]]
        return out

    def refused(self, units, since):
        """跳板機明確拒絕了（金鑰、主機金鑰不對）：再試也一樣，還可能被它的 fail2ban 擋下來。"""
        return any(p in x for u in units for x in messages(u, since) for p in self.rec["refused"])

    # -- 各階段 --

    def login(self, kind):
        """用新的設定登入跳板機一次。和正式的連線用同一種服務（同樣的帳號、限制），只是不開埠、不重試。"""
        unit, begin = f"tp-direct-try@{kind}.service", time.monotonic()
        for last in (False, True):
            r = command("systemctl", "start", unit)
            if r.returncode == 0:
                command("systemctl", "stop", unit)
                self.say(f"✓ {KINDS[kind]}的連線：登入得了")
                return True
            if last or self.refused([unit], begin):
                break
            time.sleep(RETRY)
        self.say(f"！{KINDS[kind]}的連線：登入不了 {self.rec['to']}",
                 *self.why([kind], begin, "tp-direct-try@", r.stderr.strip()))
        return False

    def before(self):
        """記下換以前哪幾條連著（was）、哪幾條是停掉的（off）：新的連不上時要換回哪個樣子。上一次還沒換回來的那一條，看它最初的樣子。
        剛好在重新連線，或這台剛開機時先等一下，不然會把連得上的當成本來就連不上。
        停掉的要過幾秒還是停著才算：剛開機時可能還沒輪到它啟動；正在關機的話，這個程式馬上也會被停掉，不會記錯。"""
        end, told, last, since, todo = time.monotonic() + SETTLE, False, None, 0, self.rec["todo"]
        while True:
            self.push()                         # 上一次變更留下來、還沒有重新啟動的（adopt）
            now, at = {k: s for k, (s, _, _) in states().items()}, time.monotonic()
            if now != last:
                last, since = now, at
            still = all(s in ("active", "inactive") for s in now.values()) and at - since >= RETRY
            if not todo and (still or all(s == "active" for s in now.values())):
                break
            if at >= end and all(now.values()) or at >= end + SETTLE:       # 剛好讀不到狀態時，多等一下
                break
            if not told:
                self.say("原來的連線現在沒有都連著，先等它們一下…")
                told = True
            time.sleep(POLL)
        if not all(now.values()):
            raise RuntimeError("讀不到兩條連線的狀態")
        self.rec.update(was=[k for k in KINDS if (todo[k].get("was", True) if k in todo else now[k] == "active")],
                        off=[k for k in KINDS if (todo[k]["stop"] if k in todo else now[k] == "inactive")])
        self.save()

    def lost(self):
        """原來的設定缺了哪些檔案（不見了，或是空的）。換了以後要換得回來，這些都要在；沒有連著的那一條，私鑰不用在。"""
        files = [*((f"{OLD}/{k}.conf", f"{DIR}/{k}.conf") for k in KINDS), (f"{OLD}/unit", UNIT),
                 *((f, f) for f in (f"{DIR}/known_hosts", *(f"{DIR}/{k}.key" for k in self.rec.get("was", ()))))]
        return [name.removeprefix(ROOT) for f, name in files if not read(f)]

    def astray(self):
        """原來的設定有哪些不是 gpu-side.py 說的那樣（check：連到哪一台、用哪一把私鑰、怎樣核對主機金鑰、轉送到哪裡），例如交過來以後
        才被改過的：照它重新啟動的話連不回去。沒有連著的那一條不用看。R2.3.3 以前留下的記錄沒有 check。"""
        kinds, check, out = self.rec.get("was", KINDS), self.rec.get("check"), []
        if not check or not kinds:
            return out
        for k in kinds:
            found = options(f"{OLD}/{k}.conf")
            for name, right in check.get(k, {}).items():
                now, n = found.get(name.lower(), []), len(right)
                if name not in ("IdentityFile", "RemoteForward"):
                    now = now[:1]               # 其他的寫了幾次，ssh 都只看第一個
                if now != right:                # 只說第一個不同的地方
                    a, b = next((a, b) for a, b in zip(now + [""] * n, right + [""] * (len(now) + 1)) if a != b)
                    out.append(f"{DIR}/{k}.conf " + (f"的 {name} 是 {a or '空的'}，應該是 {b}" if b else f"多了 {name} {a}"))
        unit, keys = content(f"{OLD}/unit"), [x for x in content(f"{DIR}/known_hosts").splitlines() if x.strip() and x[0] != "#"]
        if not re.search(r"^ExecStart=/usr/bin/ssh -F /etc/tp-direct/%i\.conf .*tp-jump$", unit, re.M) or \
                check["unit"] not in " ".join(re.findall(r"^IPAddressAllow=(.*)$", unit, re.M)).split():
            out.append(f"{UNIT} 用的不是這兩個設定檔，或不准連到 {check['unit']}")
        if {" ".join(x.split()[:3]) for x in keys} != {f"tp-jump {x}" for x in check["known_hosts"]}:
            out.append(f"{DIR}/known_hosts 裡不是 {self.rec['from']} 的主機金鑰")
        return [x.replace(ROOT, "") for x in out]

    def incomplete(self):
        """原來的設定不完整，或指到別的地方時說明，到此為止：回傳 True。"""
        lost = self.lost()
        astray = [] if lost else self.astray()
        if lost or astray:
            self.finish("same", "✗ 沒有換。原來的設定和連線都沒有動過。" + (
                f"原來的設定不完整，換了以後會換不回來，缺了：{'、'.join(lost)}" if lost else
                f"原來的設定指到別的地方，換了以後會換不回來：{'；'.join(astray)}"))
        return bool(lost or astray)

    def ready(self):
        """只換金鑰：跳板機改收新的金鑰以後，原來的就連不上了，全靠這個程式換過去。所以對方貼上以前，先確定換得了：
        原來的設定檔都在（私鑰不見了，正是要換的原因）、systemd 會照做、看得到兩條連線的狀態。不行的話就不換。"""
        if self.incomplete():
            return
        if not reload(3):
            raise RuntimeError("systemctl daemon-reload 沒有成功")
        end = time.monotonic() + NEW
        while not all(s for s, _, _ in states().values()):
            if time.monotonic() >= end:
                raise RuntimeError("讀不到兩條連線的狀態")
            time.sleep(POLL)
        self.go("wait")

    def do_try(self):
        rec = self.rec
        if rec["new"] == "wait":
            return self.ready()
        if "was" not in rec:                    # 重新開機以後接著做時，照用開機以前記下的
            self.before()
        if rec["todo"]:                         # 上一次變更的，systemd 一直沒有接受：先換回來
            self.say(f"✗ 沒有換。{names(rec['todo'])}的連線還沒有從上一次的變更換回原來的設定。")
            return self.go("old")
        if self.incomplete():
            return
        self.say(f"先試試看：原來的連線不動，用新的設定登入 {rec['to']}…")
        place_unit(f"{self.dir}/unit.try", TRY_UNIT)
        if not reload(3):
            raise RuntimeError("systemctl daemon-reload 沒有成功")
        good = all(self.login(k) for k in KINDS)
        end_try()
        if good:
            return self.go("new")
        if self.on():
            return self.finish("same", f"✗ 沒有換。原來的設定和連線都沒有動過（{rec['from']}）。")
        self.undo()

    def do_new(self):
        done = []
        for k in KINDS:
            begin = time.monotonic()
            self.say(f"換成新的設定：{KINDS[k]}的連線…")
            self.move("new", [k])
            done.append(k)
            whole = len(done) == len(KINDS)
            if not self.connected(done, HOLD_NEW if whole else 2 * SCALE, NEW):
                on = self.on()
                bad = [x for x in done if x not in on] or done
                self.say(f"！新的設定沒有連上：{names(bad)}的連線", *self.why(bad, begin))
                return self.undo()
            self.say(f"✓ {KINDS[k]}的連線：連上了，跳板機上的埠都開好了" + ("；兩條都維持住了" if whole else ""))
        self.go("keep")

    def undo(self):
        """新的不行：換回原來的。原來的本來就沒有連上時，沒有可以馬上換回去的，兩組輪流試。"""
        if self.rec.get("was"):
            return self.go("old")
        self.say(f"原來的設定（{self.rec['from']}）本來就沒有連上，沒有連線可以換回去。", TAKE_TURNS)
        self.go("wait", side="new")

    def need(self):
        """換回原來的設定以後，要有哪幾條連著才算恢復：換以前連著的那幾條。"""
        return self.rec.get("was") or list(KINDS)

    def do_old(self):
        begin = time.monotonic()
        self.say("換回原來的設定，重新連線…")
        self.move("old", KINDS)
        if self.connected(self.need(), HOLD_OLD, OLD_BACK):
            return self.finish("back", self.restored())
        on = self.on()
        bad = [k for k in KINDS if k in self.rec["todo"] or k in self.need() and k not in on] or self.need()
        self.say(f"✗ 恢復失敗：已經換回原來的設定，但是{names(bad)}的連線沒有連回 {self.rec['from']}", *self.why(bad, begin),
                 TAKE_TURNS)
        self.go("wait", side="old")

    def restored(self):
        seen, need = states(), self.need()
        apart = [k for k in need if self.apart(k, seen[k][2])]
        back = [k for k in need if k not in apart]
        return ("✓ 已經恢復原來的設定"
                + (f"：{'兩條都' if len(back) == len(KINDS) else names(back) + '的連線'}連回 {self.rec['from']} 了" if back else "")
                + "。新的設定沒有留下。" + (f"{names(apart)}的連線沒有動過，連著的還是換以前的那一台。" if apart else ""))

    def do_wait(self):
        rec = self.rec
        rotate = rec["new"] == "wait"       # 只換金鑰：原來的連得上就一直用，不算有結果
        self.move(rec["side"], KINDS)
        good = told = time.monotonic()      # good：最後一次有連線維持住的時間（或這一組開始試的時間）
        while True:
            self.push()
            if rec["side"] == "new" and self.held(KINDS, HOLD_NEW):
                self.say(f"✓ 新的{'金鑰' if rotate else '設定'}連上了，兩條都維持住了")
                return self.go("keep")
            if rec["side"] == "old" and not rotate and self.held(self.need(), HOLD_OLD):
                return self.finish("back", self.restored())
            on, now = self.on(), time.monotonic()
            if any(age >= HOLD_NEW for age in on.values()):
                good = now                  # 還有一條連著就不動它，另一條由 systemd 每 10 秒重試
                if len(on) < len(KINDS) and now - told >= TURN:
                    for k in KINDS:
                        self.mend(k)
                    self.explain([k for k in KINDS if k not in on], told)
                    self.save()
                    told = now
            elif ((not on and (now - good >= TURN or now - good >= TURN_REFUSED and self.refused(map(link, KINDS), good))
                   or now - good >= TURN_MOST)
                  and all(s for s, _, _ in states().values())):     # 讀不到狀態時不知道有沒有連著：先不換
                self.explain(KINDS, good)
                side = "old" if rec["side"] == "new" else "new"
                self.move(side, KINDS)      # 換得了才算輪到它：換不了（丟出錯誤）的話，照用現在這一組
                self.go("wait", side=side)
                good = told = time.monotonic()
            time.sleep(RETRY)

    def explain(self, kinds, since):
        """輪流試的時候，現在這一組有哪幾條沒有連上、為什麼：gpu-side.py 會印出來。同樣的原因只寫進記錄一次。"""
        rec, why = self.rec, self.why(kinds, since)
        if why != rec.setdefault("why", {}).get(rec["side"]):
            note(f"{'新的' if rec['side'] == 'new' else '原來的'}設定沒有連上：", *why)
            rec["why"][rec["side"]] = why

    def do_keep(self):
        """換好了：新的設定改成正式的檔案名稱。連著的 ssh 已經讀完檔案，不受影響；重做幾次都一樣。
        設定檔最後才換：在那之前它指到的是 next（或 wait）裡的檔案，那一組也是完整的。"""
        for k in KINDS if self.rec.get("keys") else ():
            place(f"{DIR}/{k}.key.new", f"{DIR}/{k}.key")
        place(f"{self.dir}/known_hosts", f"{DIR}/known_hosts")
        for k in KINDS:
            place(f"{self.dir}/{k}.fin", f"{DIR}/{k}.conf")
        place_unit(f"{self.dir}/unit.fin")
        reload()
        if not insist("enable", *map(link, KINDS)):
            self.say("！沒有設成開機時自動連線，請執行：sudo systemctl enable tp-direct@users tp-direct@admin")
        self.finish("new", f"✓ 直連換好了：兩條都用新的{'金鑰' if self.rec['new'] == 'wait' else '設定'}連到 {self.rec['to']}")

    def finish(self, result, text):
        """有結果了：new（換好了）、same（沒有動過）、back（恢復原來的設定了）。"""
        rec = self.rec
        self.say(text)
        last = {k: rec.get(k) for k in ("id", "new", "from", "to", "jump", "log")}
        last.update(result=result, end=time.strftime("%Y-%m-%d %H:%M"))
        try:
            write(LAST, json.dumps(last, ensure_ascii=False, indent=1).encode(), 0o600)
        except OSError:
            pass
        rest = ["next", "wait", "old", *(f"{k}.key.new" for k in KINDS)]
        if result != "new" and rec["new"] == "next" and os.path.isdir(f"{DIR}/wait"):
            # 這次沒有換成，但是還有一組新的金鑰在等跳板機接受：回去等，不然對方貼上以後這台就連不上了。
            # 直接到 wait：新的直連金鑰碼已經交給對方了，不能再從 try（ready）開始，那裡會放棄這組金鑰
            Change({**load(f"{DIR}/wait/change.json"), "phase": "wait"}).save()
            rest = ["next"]
        else:
            os.remove(RECORD)
            sync(DIR)
        for f in rest:
            remove(f"{DIR}/{f}")
        rec["phase"] = "end"


def end_try():
    """收掉試著登入用的服務（上次停在一半時也可能留著）。"""
    global stale
    command("systemctl", "stop", *(f"tp-direct-try@{k}.service" for k in KINDS))
    if remove(TRY_UNIT):
        stale = True
        reload()


def adopt():
    """接手 gpu-side.py 準備好的變更：先把正在用的設定留一份，再記下來。停在中間時重做一次也一樣。"""
    rec = load(RECORD)
    try:
        req = load(f"{REQUEST}/change.json")
    except ValueError:
        req = None
    if not req:
        return remove(REQUEST)                  # 不是 gpu-side.py 放的，或不完整：不換，什麼都還沒有動
    if not rec or rec["id"] != req["id"]:
        if rec and rec["phase"] == "keep":
            Change(rec).do_keep()               # 上一次的已經連上，只差收尾。原來的設定就是剛連上的這一組，不用再核對
            rec, req["check"] = None, None
        if rec:
            Change(rec).move("old", KINDS)      # 上一次的還沒有結果：回到原來的設定（還在 old 裡）再開始
            # 還沒有重新啟動的接著要求。它們現在用的是上一次的新設定，不是這一次的；最初有沒有連著也記下來（before）。
            # 原來的設定還是上一次開始時的那一組，也照那時的核對
            req.update(at=rec["at"], apart=rec["apart"], check=rec.get("check"),
                       todo={k: {"was": k in rec.get("was", KINDS), **t, "uses": None} for k, t in rec["todo"].items()})
        else:
            for f in (OLD, OLD + ".tp-new", f"{DIR}/wait"):     # 上次做完、還沒刪乾淨就停電時留下的
                remove(f)
            os.mkdir(OLD + ".tp-new", 0o700)
            for src, name in (*((f"{DIR}/{k}.conf", f"{k}.conf") for k in KINDS), (UNIT, "unit")):
                if os.path.exists(src):         # 缺了，或指到別的地方的話不會換：見 incomplete
                    place(src, f"{OLD}.tp-new/{name}")
            os.rename(OLD + ".tp-new", OLD)
        Change(req).save()
    remove(f"{DIR}/{req['new']}")
    os.rename(REQUEST, f"{DIR}/{req['new']}")
    sync(DIR)


def main():
    global stale
    stale = True                                # 上次可能停在換了單元檔、還沒重新載入的時候
    for f in (UNIT, TRY_UNIT, RECORD, LAST, f"{DIR}/known_hosts", *(f"{DIR}/{k}.{x}" for k in KINDS for x in ("conf", "key"))):
        remove(f + ".tp-new")                   # 上次停在換檔案的時候：寫到一半的新檔案
    if os.path.isdir(REQUEST):
        adopt()
    end_try()
    reload()
    rec = load(RECORD)
    if rec and rec["phase"] == "new":
        change = Change(rec)
        change.say("！換到一半停了，不知道新的設定連不連得上。")
        change.undo()
    while rec:
        change = Change(rec)
        while rec["phase"] != "end":
            step(change, rec["phase"])
        rec = load(RECORD)                      # 沒有換成、又有新的金鑰在等時，接著等


def step(change, phase):
    try:
        getattr(change, "do_" + phase)()
    except Exception as e:
        print(f"{phase}：{e!r}", file=sys.stderr, flush=True)
        if phase == "try":
            end_try()
            if change.rec["todo"]:              # 上一次變更的連線還沒有換回來：接著換回來
                change.say(f"✗ 沒有換。這台出了問題：{e}")
                return change.go("old")
            change.finish("same", f"✗ 沒有換，原來的設定和連線都沒有動過。這台出了問題：{e}")
        elif phase == "new":
            change.say(f"！換到一半這台出了問題：{e}")
            change.undo()
        else:
            raise                               # systemd 5 秒後再啟動一次，從這個階段重做


if __name__ == "__main__":
    main()
