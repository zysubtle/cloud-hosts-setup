#!/usr/bin/python3
"""換直連的設定：新的連得上才換，連不上就自動換回原來的（GPU 伺服器，R2.3.2 起）。

gpu-side.py 只把要換的設定放進 /etc/tp-direct/request，再啟動 tp-direct-change.service 執行這個程式。從那時候起，
動到連線的每一步都由這個程式做，和那個腳本、管理員的 SSH 連線都沒有關係：那邊斷線或結束了，這裡照樣做完。
它自己被停掉，或這台重新開機，systemd 會再啟動它，從 /etc/tp-direct/change.json 記下的階段接著做。

階段（change.json 的 phase）：
  try   兩條連線都不動。用新的設定另外登入跳板機（同事用、管理用各一次，不開埠）。登入不了就到此為止，沒有變更。
  new   換成新的設定：先換同事用的，連上以後才換管理用的。兩條都開好每個埠、維持 20 秒，才到 keep。
  old   新的沒有連上：換回原來的設定，重新連線。原來連著的都連回來了，才算換回來。
  wait  新的和原來的都連不上：輪流試，哪一組先連上就留下哪一組，重新開機以後也接著試。
        換金鑰時也在這個階段等：照用原來的金鑰，等跳板機改收新的金鑰、原來的連不上了，才換成新的。
  keep  新的連上了：改成正式的檔案。只有走到這裡，原來的設定、主機金鑰和私鑰才會被覆寫。

不管停在哪裡，這台都還會自己連線：
  - 連線只會重新啟動，不會只是停掉。正在用的設定檔指到的主機金鑰和私鑰，隨時都是完整的一組。
  - 檔案一次整個換掉，不會只寫一半。要動連線以前，先記在 change.json。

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
RETRY, POLL = 5 * SCALE, 1 * SCALE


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


def command(name, *args):
    """執行 systemctl 或 journalctl。失敗不丟出錯誤：有沒有連上，都由後面的檢查決定。"""
    try:
        return subprocess.run([f"{BIN}/{name}", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 255, "", str(e))


def link(kind):
    return f"tp-direct@{kind}.service"


def states():
    """兩條連線的狀態：{kind: (狀態, 什麼時候連上的)}，時間是開機以後的秒數。
    ssh 登入跳板機、每個埠都開好以後，服務才是 active（見 tp-direct@.service），所以 active 就是真的連上了。
    一時讀不到時狀態是空的。"""
    r = command("systemctl", "show", "-p", "Id,ActiveState,ActiveEnterTimestampMonotonic", *map(link, KINDS))
    units = {}
    for part in r.stdout.split("\n\n"):
        v = dict(x.split("=", 1) for x in part.splitlines() if "=" in x)
        units[v.get("Id")] = v.get("ActiveState", ""), int(v.get("ActiveEnterTimestampMonotonic") or 0) / 1e6
    return {k: units.get(link(k), ("", 0)) for k in KINDS}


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
    """rec 是 change.json 的內容：gpu-side.py 寫的部分（id、phase、new、keys、from、to、jump、hints、refused），
    和這裡加上的（was、off、side、why、todo、since、boot、log）。"""

    def __init__(self, rec):
        self.rec = rec
        self.dir = f"{DIR}/{rec['new']}"        # 新的設定：next（換設定），或 wait（只換金鑰）
        rec.setdefault("log", [])
        rec.setdefault("todo", [])

    def save(self):
        write(RECORD, json.dumps(self.rec, ensure_ascii=False, indent=1).encode(), 0o600)

    def go(self, phase, **more):
        self.rec.update(more, phase=phase)
        self.save()

    def say(self, *lines):
        """印到系統記錄，也留給 gpu-side.py 看。說明寫不下來不影響要做的事。"""
        self.rec["log"] = (self.rec["log"] + list(lines))[-60:]
        note(*lines)
        try:
            self.save()
        except OSError:
            pass

    # -- 兩條連線 --

    def move(self, side, kinds):
        """把 kinds 換成 side 的設定（new：新的，old：原來的）並重新連線；已經是的不動，連著的就不會斷。
        換成新的：先換服務（新舊兩個位址都能連），再換設定檔；換回來時相反。停在中間重新開機的話，
        每一條的設定檔和服務還是配得起來，都連得出去。"""
        rec, src = self.rec, self.dir if side == "new" else OLD

        def service():
            if place(f"{src}/unit", UNIT):
                command("systemctl", "daemon-reload")
        if side == "new":
            service()
        for k in kinds:
            if k not in rec["todo"]:
                if read(f"{src}/{k}.conf") == read(f"{DIR}/{k}.conf"):
                    continue
                rec["todo"].append(k)           # 先記下來：還沒重新連線就停掉的話，接著做的時候會補上
                self.save()
            place(f"{src}/{k}.conf", f"{DIR}/{k}.conf")
        if side == "old":
            service()
        for k in [k for k in kinds if k in rec["todo"]]:
            if rec.get("boot") != boot_id():
                rec.update(boot=boot_id(), since={})
            rec["since"][k] = time.monotonic()
            # 本來就停用的那一條，換回來的時候也停掉
            stop = side == "old" and k in rec.get("off", ()) and rec.get("was")
            command("systemctl", *(["stop"] if stop else ["restart", "--no-block"]), link(k))
            rec["todo"].remove(k)
            self.save()

    def on(self):
        """用現在這組設定連著的：{kind: 連上幾秒了}。重新啟動以前就連著的還是另一組設定，不算。"""
        since = self.rec.get("since", {}) if self.rec.get("boot") == boot_id() else {}
        now = time.monotonic()
        return {k: now - at for k, (s, at) in states().items() if s == "active" and at >= since.get(k, 0)}

    def held(self, kinds, hold):
        on = self.on()
        return all(on.get(k, -1) >= hold for k in kinds)

    def connected(self, kinds, hold, limit):
        """等 kinds 都連上，而且維持 hold 秒。limit 秒還沒連上就是沒有連上。"""
        end = time.monotonic() + limit
        while not self.held(kinds, hold):
            now = time.monotonic()
            if now >= end + hold or now >= end and not self.held(kinds, 0):
                return False
            time.sleep(POLL)
        return True

    def why(self, kinds, since, unit="tp-direct@"):
        """這幾條沒有連上的原因：ssh 的訊息，和它對到的說明。"""
        out = []
        for k in kinds:
            lines = list(dict.fromkeys(messages(f"{unit}{k}.service", since)))      # 每次重試都一樣的只留一次
            hint = next((h for x in reversed(lines) for pats, h in self.rec["hints"] if any(p in x for p in pats)), None)
            out.append(f"  → {KINDS[k]}：" + (hint or ("看下面 ssh 的訊息" if lines else "系統記錄裡還沒有 ssh 的訊息")))
            out += ["    " + x for x in lines[-2:]]
        return out

    def refused(self, units, since):
        """跳板機明確拒絕了（金鑰、主機金鑰不對）：再試也一樣，還可能被它的 fail2ban 擋下來。"""
        return any(p in x for u in units for x in messages(u, since) for p in self.rec["refused"])

    # -- 各階段 --

    def login(self, kind):
        """用新的設定登入跳板機一次。和正式的連線用同一種服務（同樣的帳號、限制），只是不開埠、不重試。"""
        unit, begin = f"tp-direct-try@{kind}.service", time.monotonic()
        for last in (False, True):
            if command("systemctl", "start", unit).returncode == 0:
                command("systemctl", "stop", unit)
                self.say(f"✓ {KINDS[kind]}的連線：登入得了")
                return True
            if last or self.refused([unit], begin):
                break
            time.sleep(RETRY)
        self.say(f"！{KINDS[kind]}的連線：登入不了 {self.rec['to']}", *self.why([kind], begin, "tp-direct-try@"))
        return False

    def before(self):
        """記下換以前哪幾條連著（was）、哪幾條是停掉的（off）：新的連不上時要換回哪個樣子。
        剛好在重新連線，或這台剛開機時先等一下，不然會把連得上的當成本來就連不上。
        停掉的要過幾秒還是停著才算：剛開機時可能還沒輪到它啟動；正在關機的話，這個程式馬上也會被停掉，不會記錯。"""
        end, told, last, since = time.monotonic() + SETTLE, False, None, 0
        while True:
            now, at = {k: s for k, (s, _) in states().items()}, time.monotonic()
            if now != last:
                last, since = now, at
            up = all(s == "active" for s in now.values())
            if up or all(s in ("active", "inactive") for s in now.values()) and at - since >= RETRY or at >= end:
                break
            if not told:
                self.say("原來的連線現在沒有都連著，先等它們一下…")
                told = True
            time.sleep(POLL)
        if not all(now.values()):
            raise RuntimeError("讀不到兩條連線的狀態")
        self.rec.update(was=[k for k in KINDS if now[k] == "active"], off=[k for k in KINDS if now[k] == "inactive"])
        self.save()

    def do_try(self):
        rec = self.rec
        if "was" not in rec:                    # 重新開機以後接著做時，照用開機以前記下的
            self.before()
        self.say(f"先試試看：原來的連線不動，用新的設定登入 {rec['to']}…")
        place(f"{self.dir}/unit.try", TRY_UNIT)
        command("systemctl", "daemon-reload")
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
        bad = [k for k in self.need() if k not in self.on()] or self.need()
        self.say(f"✗ 恢復失敗：已經換回原來的設定，但是{names(bad)}的連線沒有連回 {self.rec['from']}", *self.why(bad, begin),
                 TAKE_TURNS)
        self.go("wait", side="old")

    def restored(self):
        need = self.need()
        return (f"✓ 已經恢復原來的設定：{'兩條都' if len(need) == len(KINDS) else names(need) + '的連線'}連回 "
                f"{self.rec['from']} 了。新的設定沒有留下。")

    def do_wait(self):
        rec = self.rec
        rotate = rec["new"] == "wait"       # 只換金鑰：原來的連得上就一直用，不算有結果
        self.move(rec["side"], KINDS)
        good = told = time.monotonic()      # good：最後一次有連線維持住的時間（或這一組開始試的時間）
        while True:
            if rec["side"] == "new" and self.held(KINDS, HOLD_NEW):
                self.say(f"✓ 新的{'金鑰' if rotate else '設定'}連上了，兩條都維持住了")
                return self.go("keep")
            if rec["side"] == "old" and not rotate and self.held(self.need(), HOLD_OLD):
                return self.finish("back", self.restored())
            on, now = self.on(), time.monotonic()
            if any(age >= HOLD_NEW for age in on.values()):
                good = now                  # 還有一條連著就不動它，另一條由 systemd 每 10 秒重試
                if len(on) < len(KINDS) and now - told >= TURN:
                    self.explain([k for k in KINDS if k not in on], told)
                    self.save()
                    told = now
            elif ((not on and (now - good >= TURN or now - good >= TURN_REFUSED and self.refused(map(link, KINDS), good))
                   or now - good >= TURN_MOST)
                  and all(s for s, _ in states().values())):    # 讀不到狀態時不知道有沒有連著：先不換
                self.explain(KINDS, good)
                self.go("wait", side="old" if rec["side"] == "new" else "new")
                self.move(rec["side"], KINDS)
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
        if place(f"{self.dir}/unit.fin", UNIT):
            command("systemctl", "daemon-reload")
        command("systemctl", "enable", *map(link, KINDS))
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
            # 這次沒有換成，但是還有一組新的金鑰在等跳板機接受：回去等，不然對方貼上以後這台就連不上了
            Change(load(f"{DIR}/wait/change.json")).save()
            rest = ["next"]
        else:
            os.remove(RECORD)
            sync(DIR)
        for f in rest:
            remove(f"{DIR}/{f}")
        rec["phase"] = "end"


def end_try():
    """收掉試著登入用的服務（上次停在一半時也可能留著）。"""
    command("systemctl", "stop", *(f"tp-direct-try@{k}.service" for k in KINDS))
    if remove(TRY_UNIT):
        command("systemctl", "daemon-reload")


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
            Change(rec).do_keep()               # 上一次的已經連上，只差收尾
            rec = None
        if rec:
            Change(rec).move("old", KINDS)      # 上一次的還沒有結果：回到原來的設定（還在 old 裡）再開始
        else:
            for f in (OLD, OLD + ".tp-new", f"{DIR}/wait"):     # 上次做完、還沒刪乾淨就停電時留下的
                remove(f)
            os.mkdir(OLD + ".tp-new", 0o700)
            for k in KINDS:
                place(f"{DIR}/{k}.conf", f"{OLD}.tp-new/{k}.conf")
            place(UNIT, f"{OLD}.tp-new/unit")
            os.rename(OLD + ".tp-new", OLD)
        Change(req).save()
    remove(f"{DIR}/{req['new']}")
    os.rename(REQUEST, f"{DIR}/{req['new']}")
    sync(DIR)


def main():
    for f in (UNIT, TRY_UNIT, RECORD, LAST, f"{DIR}/known_hosts", *(f"{DIR}/{k}.{x}" for k in KINDS for x in ("conf", "key"))):
        remove(f + ".tp-new")                   # 上次停在換檔案的時候：寫到一半的新檔案
    if os.path.isdir(REQUEST):
        adopt()
    end_try()
    command("systemctl", "daemon-reload")       # 上次可能停在換了單元檔、還沒重新載入的時候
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
            change.finish("same", f"✗ 沒有換，原來的設定和連線都沒有動過。這台出了問題：{e}")
        elif phase == "new":
            change.say(f"！換到一半這台出了問題：{e}")
            change.undo()
        else:
            raise                               # systemd 5 秒後再啟動一次，從這個階段重做


if __name__ == "__main__":
    main()
