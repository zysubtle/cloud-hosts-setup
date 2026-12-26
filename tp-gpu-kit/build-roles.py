#!/usr/bin/env python3
"""Reproducible role releases. Run only on the trusted build machine, without sudo."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent
RELAY = ["relay/setup-relay.sh"]
HOST = ["host/" + s for s in (
    "tp-gpu-vm", "vm-firewall.sh", "tp-vm-check.py", "tp-vm-network.xml",
    "cloud-init/meta-data.yaml", "cloud-init/network-config.yaml", "cloud-init/user-data.yaml",
    "systemd/tp-vm-guard.service", "systemd/tp-vm-guard.timer", "systemd/tp-vm-proxy@.service",
    "systemd/tp-vm-proxy@.socket", "systemd/tp-direct@.service",
    "tp-direct-change.py", "systemd/tp-direct-change.service")]
BASE = ["container/" + s for s in ("Dockerfile.base", "entrypoint.sh", "sshd_config",
                                    "requirements.txt", "requirements-extra.txt")]
VM = BASE + ["container/" + s for s in (
    "Dockerfile", "compose.yaml", "check-containers.py", "firewall.sh", "tp-gpu-export.py",
    "systemd/tp-gpu-firewall.timer", "systemd/tp-gpu-firewall.service", "systemd/tp-gpu.service",
    "systemd/tp-gpu-export@.service")]
ROLES = {
    "claude": ["claude-side.py", "claude-side/install-tp.py", "claude-side/tp", "claude-side/tp-mode.py",
               "claude-side/tp-env.py"],
    "jump": ["claude-side.py", "claude-side/systemd/tp-tunnel@.service", "claude-side/systemd/tp-entry@.service",
             "claude-side/systemd/tp-entry@.socket"] + RELAY,
    "switch": ["gpu-side.py"] + RELAY,
    "gpu": ["gpu-side.py"] + HOST + VM,  # the host delivers the same release to its VM
    "build": ["gpu-side.py"] + BASE,
}
# R2.2.3 changes only the Claude role; R2.2.4 changes the Claude, jump and build roles; R2.2.5 and R2.2.6 change the
# GPU and Claude roles; R2.2.7 changes only the GPU role; R2.3.0 and R2.3.1 change the GPU and jump roles; R2.3.2 to
# R2.3.4 change only the GPU role; R2.3.5 and R2.3.6 change only the jump role. The Switch archive stays byte-for-byte
# identical to R2.2.2, the build archive to R2.2.4, the Claude archive to R2.2.6, the GPU archive to R2.3.4.
RELEASE = {role: {"gpu": "R2.3.4", "claude": "R2.2.6", "jump": "R2.3.6", "build": "R2.2.4"}.get(role, "R2.2.2")
           for role in ROLES}
# Build-only code in gpu-side.py (Docker setup and pre-build checks). render() removes it from the Switch and GPU
# archives.
BUILD_ONLY_BLOCK = ("# ==== 建置用的電腦：補齊 Docker", "def build_role(")
BUILD_ONLY_LINES = ("    if not build_ready():               # 只在 build 角色包：缺 Docker 時說明，用 sudo 執行時補齊\n"
                    "        return\n",
                    "    build_base_ready()                  # 只在 build 角色包：磁碟空間、網路\n")
# VM-only code in gpu-side.py (the designated folders and 放入資料). render() removes it from the Switch and build
# archives, so the Switch archive stays byte-for-byte identical to R2.2.2 and the build archive to R2.2.4.
EXPORT_ONLY_BLOCK = ("# ==== VM 的指定資料夾、放入資料", "def check_data_dir(")
EXPORT_ONLY_LINES = (
    '        ("13", "指定資料夾（GPU 管理員不用 sudo 讀寫同事的檔案）、放入資料", vm_export),\n',
    '    if m and m.group(1) == "export":    # 只在 GPU 角色包：指定資料夾\n'
    '        return "不能是 export：那裡是每位同事的工作資料夾（指定資料夾）"\n',
    "    export_close(reg, u)                # 只在 GPU 角色包：先關閉指定資料夾（還掛著就停在這裡，容器和檔案都不動）\n",
    "    items += export_remove_items()      # 只在 GPU 角色包：先卸載指定資料夾（還掛著就停下來，什麼都不刪）\n",
    "    export_data_conflict(reg)           # 只在 GPU 角色包：/data 還用著指定資料夾的位置時先停下來（什麼都還沒裝）\n",
    "    export_data_reset(reg)              # 只在 GPU 角色包：/data 登記在指定資料夾的位置時先改成不掛\n",
    '    entries = [n for n in entries if n != "export"]     # 只在 GPU 角色包：指定資料夾由第一項處理\n',
    # R2.2.6：GPU 伺服器上一步放入資料（put）和它在 VM 上呼叫的部分（put-vm）
    '  python3 -I gpu-side.py put [資料夾]        GPU 伺服器：把這台的資料夾放進某位同事專案的 data/（用你自己的帳號，\n'
    '                                              不要加 sudo；不寫資料夾時用選單選。見「手冊-GPU伺服器.md」的「放入資料」）\n',
    '    if args[:1] in (["put"], ["put-vm"]):     # 只在 GPU 角色包：放入資料（GPU 伺服器上的一步指令、它在 VM 上呼叫的部分）\n'
    '        return put_main(args)\n')
# The direct path (R2.3.0) in gpu-side.py: the GPU host dials out to the jump host. The block also holds the VM's admin
# key menu. render() removes both from the Switch and build archives. claude-side.py needs no list: everything it adds
# for the direct path lies in the regions that render() already removes from the Claude archive.
DIRECT_ONLY_BLOCK = ("# ==== 直連的代碼和帳號", "# " + "=" * 70 + "\n# VM（tp-gpu-vm）\n")
DIRECT_ONLY_LINES = (
    '        ("7", "直連（這台主動連到跳板機，不經 Switch）", lambda: gpu_direct(st)),\n',
    # R2.3.1: a first installation that never had a Switch
    "    if no_switch(st):                   # 只在 GPU 角色包：從頭就不使用 Switch 時，沒有 VPN 位址要填\n"
    "        return\n",
    "    direct_next(st)                     # 只在 GPU 角色包：從頭就不使用 Switch、還沒設定直連時提醒\n",
    "    if direct_switch_off(st, again):    # 只在 GPU 角色包：不使用 Switch 時，第一次設定跳過，之後停在這裡\n"
    "        return\n",
    "    if direct_guard(st):                # 只在 GPU 角色包：不使用 Switch 時不裝轉送埠\n"
    "        return\n",
    "    st = direct_firewall(st)            # 只在 GPU 角色包：Switch 的入口已經停用時 SWITCH_IP 是 none\n",
    "    direct_vm_hint(st)                  # 只在 GPU 角色包：設定了直連時的寫法\n",
    "    if direct_status():                 # 只在 GPU 角色包：直連的狀態；Switch 的入口已經停用時不用看轉送埠\n"
    "        return\n",
    "    files += direct_kit_files()         # 只在 GPU 角色包：直連的服務\n",
    # R2.3.2: a changed service goes through tp-direct-change, like any other change of the direct connection
    '    if any("tp-direct@" in x[1] for x in code):     # 只在 GPU 角色包：直連的服務改了\n'
    '        say("  - 直連的服務改了：先試，再重新連線（同事和管理員的直連會斷一次）；連不上就自動換回原來的")\n',
    "    stale = direct_kit_apart(stale, code)           # 只在 GPU 角色包：直連的服務改了的話最後才換\n",
    '    if any("tp-direct@" in x[1] for x in code):     # 只在 GPU 角色包：和換直連的設定一樣，連不上會換回來\n'
    "        direct_kit_unit(st)\n",
    # R2.3.3: damaged settings are put back first; a pending change goes on with the new program
    "    direct_kit_check(st)                # 只在 GPU 角色包：直連的設定檔不完整時先補回來\n",
    "    direct_kit_program(changed)         # 只在 GPU 角色包：還有變更在等的話，由換好的新程式接著做\n",
    "    direct_switch_off(st)       # 只在 GPU 角色包：Switch 的入口已經停用時停在這裡\n",
    '        ("14", "登入這台 VM 的管理員公開金鑰（加入、移除：換管理員時用）", vm_admin_keys),\n',
    '    say("（只走直連的同事沒有在 Switch 登記過，不用請 Switch 的管理員移除）")\n',
    "    items += direct_remove_items()      # 只在 GPU 角色包：直連的服務、金鑰和帳號\n")
# Wording in shared functions that names both paths since R2.3.1: (new, old). render() puts the old one back in the
# Switch and build archives.
DIRECT_ONLY_TEXT = (
    ('"跳板機的管理員；經 Switch 的同事，先給 Switch 的管理員登記")\n'
     '    say("接下來看這位同事走哪條路線（跳板機的管理員給申請碼時會說）：")\n'
     '    say("  - 直連：直接交給跳板機的管理員，在跳板機上選「開通同事」貼上，會產生連線碼給"\n'
     """        f" {u['name']}。你不用直接和 {u['name']} 交換代碼。")\n"""
     '    say("  - 經 Switch：先交給 Switch 的管理員，在 Switch 上執行 gpu-side.py，選「登記同事」貼上（登記跳板機的通道金鑰）；"\n'
     '        "登記好後再轉給跳板機的管理員。")\n',
     '"Switch 的管理員，再轉給跳板機的管理員")\n'
     '    say("接下來：")\n'
     '    say("  1. 交給 Switch 的管理員：在 Switch 上執行 gpu-side.py，選「登記同事」貼上（登記跳板機的通道金鑰）。")\n'
     '    say("  2. Switch 的管理員登記好後，把開通碼轉給跳板機的管理員：對方在跳板機上選「開通同事」貼上，會產生連線碼給"\n'
     """        f" {u['name']}。你不用直接和 {u['name']} 交換代碼。")\n"""),
    ("不用重建；{why}。下面是新的開通碼：", "不用重建；{why}。Switch 要用下面的開通碼登記："))
COMMANDS = {
    "claude": "sudo python3 -I claude-side.py claude",
    "jump": "sudo python3 -I claude-side.py jump",
    "switch": "sudo python3 -I gpu-side.py switch",
    "gpu": "sudo python3 -I gpu-side.py gpu",
    "build": "python3 -I gpu-side.py build",
}


CARDS = {
    "jump": """## 第一次交接

上方指令先問這台到 GPU 伺服器走哪條路線。路線設定好以前，再執行一次可以改選。

**1　直連（不需要 Switch）**

1. 請 GPU 伺服器的管理員先產生 `DKEY`（那台要先換上 R2.3.1 的包）。還沒拿到時按 Enter 離開，重跑同一指令會從這裡繼續。
2. 填這台跳板看到的 Claude 伺服器來源（向網管核對），貼上 `DKEY`，再填 GPU 伺服器連到這台用的公開 IP 和 SSH 埠。印出 `DIRECT`：先在雲端防火牆開放 GPU 伺服器的出口 IP，再交給 GPU 管理員。
3. 填 Claude 伺服器連到本跳板要用的位址和 SSH 埠。確認無誤後只把 `SITE` 交給 Claude 管理員。進入選單後，8 重印 `SITE`；13 看兩條連線有沒有連上，也可以重印 `DIRECT`。
4. 兩條都連上以後，選 1 登記本人的 `USER`，把 `APPLY` 交給 VM 管理員，對方把 `GRANT` 直接交回來。選 2 核實後只把 `ACCESS` 交給本人。GPU 伺服器上原本就有容器的同事，要用原來的名稱登記，才會接回自己的容器。

**2　經 Switch**

1. 先填這台跳板看到的 Claude 伺服器來源，再填 Switch 看到的跳板出口。兩項都要向網管核對。把 `JUMP` 單獨交給 Switch 管理員。等候期間可按 Enter 離開，重跑同一指令會再顯示原碼。
2. 收到 `SWITCH` 後，向對方核對主機指紋。接著填 Claude 伺服器連到本跳板要用的位址和 SSH 埠。確認無誤後只把 `SITE` 交給 Claude 管理員。進入選單後，7 重印 `JUMP`，8 重印 `SITE`。
3. 選 1 登記本人的 `USER`，把 `APPLY` 交給 VM 管理員。等 Switch 管理員登記好再收其轉交的 `GRANT`。選 2 核實後只把 `ACCESS` 交給本人。

選 6 輸入同事名稱，開通前重印 `APPLY`，開通後重驗並重印 `ACCESS`。開通中斷可再選 2 貼入原 `GRANT`。若設定、埠或主機金鑰不符，選 5 檢查並向對方核對。請勿自行清空進度或停止不明服務。

## R2.3.6 的變動

修正 R2.3.5 核對入口有沒有停掉時的一個漏洞：`systemctl show` 說成功、回答卻少了幾項（例如沒有 `TasksCurrent` 和 `ControlGroup`）時，以前把少的當成沒有，可能說「已完全移除」，程式其實還在。

- 現在少了一項就是不能確認：標成「移除未完成」，授權照樣先撤銷，記錄、入口的設定和入口埠都留著，再選一次 3 會接著做。
- 正常停掉的入口、沒有裝的單元（例如只走直連時的通道）照樣移除得完。移除的步驟和其他核對都沒有改。

已部署的跳板機，包括已經是 R2.3.5 的：獨立解壓這個包，執行上方指令一次，再選一次 5「檢查設定」：用 R2.3.5 移除同事時誤報、其實還留著的入口，它找得到，問過才關。現有的同事、通道、直連和代碼都不變，連線不會中斷。

## R2.3.5 的變動

移除同事時核對實際的結果，不再只看指令有沒有執行。以前停不下來也會說「已移除」，他的連線其實還在。

- 撤銷授權、關掉入口、中斷已有的連線、清理設定分開做、分開說結果；四項都確認了才說「已完全移除」。只結束他自己的登入，其他同事、直連和管理員的連線不受影響。
- 有一項沒有做到或查不到時，標成「移除未完成」：記錄和入口埠留著，授權照樣先撤銷。處理後再選一次 3 選他，會接著做；中途關掉、重新開機以後也一樣，撤銷過的授權不會恢復。
- 換金鑰、換路線、修復入口和移除直連時也一樣核對：原來的沒有確認停掉，就不說已經停掉，也不繼續。
- 只改了這台的程式。GPU 伺服器上的容器、檔案和背景任務都不會動。

已部署的跳板機：獨立解壓這個包，執行上方指令一次，**再選一次 5「檢查設定」**：它會找出以前移除同事時留下、其實沒有關掉的入口和還連著的登入，問過才關。現有的同事、通道、直連和代碼都不變，連線不會中斷。

步驟見 `手冊-跳板機.md` 的「移除同事」。

## R2.3.1 的變動

全新的跳板機第一次設定時可以直接選直連，全程不需要 Switch、`JUMP` 和 `SWITCH`；做完的設定和停用 Switch 以後的跳板機相同，之後也可以再加上 Switch（選 9）。只有直連時，選單不列出只和 Switch 有關的項目。

已經設定好的跳板機：獨立解壓這個包，執行上方指令一次。不會問路線，現有的同事、通道和代碼都不變。

## R2.3.0 的變動

新增「直連」（選 13）：GPU 伺服器主動用 SSH 連到這台，同事和管理員的連線沿著它進來，不經 Switch 和 VPN。不設定就和以前一樣；同事一位一位換，隨時可以換回 Switch，兩種路線可以同時用。

已部署的跳板機：獨立解壓這個包，執行上方指令一次，選單多一項 13。現有的同事、通道和代碼都不變，不用重貼任何代碼。

- 和 GPU 管理員交換兩個代碼，順序是 GPU 伺服器先：對方產生 `DKEY`（直連金鑰碼）→ 這台選 13、再選 1 貼上，回傳 `DIRECT`（直連碼）。先在雲端防火牆開放 GPU 伺服器的出口 IP 連到這台的 SSH 埠。
- 這台新增帳號 `tp-direct`：只接受那兩把金鑰、只能從登記的 IP 登入、只能在這台的 127.0.0.1 開固定的埠；不能開 shell、執行指令，也不能從這台連往任何地方。設定寫在 `/etc/ssh/sshd_config.d/00-tp-direct.conf`，套用前比對其他帳號的有效設定，有不同就還原。
- 換某位同事的路線時，他正在執行的 `tp run` 會中斷，`tp bg` 不受影響；入口埠、連線碼和 Claude 伺服器上的設定都不變。
- 全部同事都換成直連以後，才選「停用 Switch」。停用前先做一份這台的雲端快照：這台壞了時用它還原，同事不用重新開通。

步驟見 `手冊-跳板機.md` 的「直連」。

## R2.2.4 的變動

從 Claude 伺服器的來源 IP 只能登入轉送帳號 `tp-relay`，這台的其他帳號（包括 root）都不接受從那裡登入。設定寫在 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`，`00-tp-relay.conf` 不變。寫入後用 `sshd -t` 和實際生效的 `AllowUsers` 檢查，不通過就還原，不重新載入 sshd。換 Claude 伺服器的 IP（選 10）時一起更新，`remove jump` 時一起移除。

已經設定好的跳板機：獨立解壓這個包，執行上方指令一次就會補上，不用重貼代碼，同事不用重新開通。已經連上的連線不受影響。之後不能從 Claude 伺服器登入這台做管理。
""",
    "switch": """## 第一次交接

1. 和 GPU 管理員核對 GPU 宿主機的 VPN 私網 IPv4，宿主機、VM 和本機要填同一個值。收到跳板管理員的 `JUMP` 後依提示登記。填跳板能連到本機的位址和 SSH 埠，把 `SWITCH` 回交跳板管理員。選 6 可重印。
2. 和 GPU 宿主機管理員約定測試時間。對方啟動「現在偵測」並看到等待訊息後，請在 3 分鐘內選 5。此時目的埠可能還沒啟動，請對方確認收到的來源正確。逾時時，等對方重開偵測後再選 5。
3. 每位同事各做一次。收到 VM 管理員的 `GRANT` 後選 1 登記，成功後把同一份 `GRANT` 單獨轉交跳板管理員。若代碼有誤請退回核對，不要手改。

R2.2.2 只修正共用 gpu-side.py 裡 GPU 宿主機的維護連線指令，本角色的功能不變。已部署的不需要更新。
""",
    "build": """## 首次建置

1. 用一台可以上網、沒有內部資料的 x86_64 Linux。還沒有 Docker，或這個帳號還不能用 Docker 時，上方指令會說明缺什麼後停下。Ubuntu 22.04、24.04 改用 `sudo python3 -I gpu-side.py build` 執行一次：腳本列出要做的事，問過才安裝 Docker 並把帳號加進 docker 群組；做完登出再登入，再執行上方指令（不用 sudo）。其他系統請先自行安裝 Docker Engine 和 Buildx。
2. 第一次選 1 建置完整共用映像，選 2 只處理額外套件。選 1 會先確認目前目錄所在的磁碟至少有 12 GiB 可用，並連得到 Docker Hub、PyPI 和 download.pytorch.org。可在聯合部署前完成。
3. 等腳本成功結束。將此次的 `tp-gpu-base.tar.gz` 另交 GPU 管理員，經獨立可信管道傳送本次 SHA-256。建置失敗時，舊檔可能仍在，不能僅因檔名存在就交付。
4. 保留本機映像、輸出檔和摘要，直到 VM 完成驗收。無需交付本機憑證、整個安裝目錄或其他角色包。

## R2.2.4 的變動

缺 Docker 時，在 Ubuntu 22.04、24.04 用 sudo 執行一次就能補齊；完整建置前先檢查磁碟空間和網路。建置出來的映像和 R2.2.2 相同：已經建好的不用重建，已經能用的建置機也不用換這個包。
""",
    "gpu": """## 宿主機、VM 與首位同事

1. 開始前核對可用主控台、GPU 作業停機時段、磁碟、KVM、IOMMU 和 VM 管理公鑰。第一次執行先選路線，宿主機和 VM 選一樣的：選直連時不需要 Switch 和 VPN 位址；經 Switch 時，和 Switch 管理員確認同一個 GPU 宿主機 VPN 私網 IPv4，VM 也填此值。把構建機的 `tp-gpu-base.tar.gz` 放在管理帳號家目錄，和安裝目錄分開，核對 SHA-256。
2. 經 Switch 時，若選「現在偵測」，等出現等待訊息，通知 Switch 管理員在 3 分鐘內選 5。核對實際來源才確認。選直連時沒有這一步，做完後選 7 接上跳板機（見下面 R2.3.1 的變動）。宿主機重啟後回到本目錄重跑原指令。宿主機選單 2 可再看進入 VM 的指令。
3. 從能使用相應私鑰的管理端操作，先核實 VM 指紋。分開傳 GPU 角色目錄與映像到 VM。若從另一台電腦中轉登入，請核對本機來源路徑，勿複製私鑰到宿主機。
4. 在 VM 的 `tp-gpu-kit` 目錄執行 `sudo python3 -I gpu-side.py vm`。依提示使用維護連線安裝軟體。重啟後關閉所有維護連線，以一般管理連線重跑 VM 指令，核對映像摘要、GPU 和 CUDA。維護現有部署時，先以一般連線停妥作業再開維護連線。
5. 在 VM 選 1 貼上跳板給的 `APPLY`。`GRANT`：走直連的直接交給跳板管理員，經 Switch 的先交給 Switch 管理員登記。選 4 可按名稱重印。建立中斷時先查明原因，再用原 `APPLY` 重試。保留目錄、金鑰和進度。

## R2.3.4 的變動

補上 R2.3.3 缺的核對：直連的檔案都在、ssh 也讀得懂，但是**指到別的地方**的，也算不能用，要先補回來才能換。**用直連的請儘快換上，換好以前不要貼新的 `DIRECT`，也不要換金鑰。**

- 現在照 ssh 自己讀到的逐項核對兩條連線：用哪一把私鑰（檔案裡也要是這一條的金鑰）、哪一個 `known_hosts`、怎樣核對主機金鑰、跳板機的位址、埠和帳號、每一個埠轉到哪裡。這台記下了直連碼時，每一項和 `known_hosts` 裡的主機金鑰都要和它一樣。R2.3.3 只看檔案完不完整：例如 `admin.conf` 指到不存在的私鑰時，貼上新的 `DIRECT` 照樣換，新的沒有連上就換不回來。
- 不對的會說出是哪一個檔案、哪一項、應該是什麼。連著的連線不動；補回來以前不能換跳板機，也不能換金鑰。
- 不會自動接受別的主機金鑰：`known_hosts` 和記下的不同時，先看跳板機現在用的是哪一把，是記下的那一把才補；不是的話先不補，請和跳板機的管理員核對指紋。
- 第一次設定、原來的跳板機已經連不上時的做法和換金鑰，都和以前一樣。

已部署的，宿主機和 VM 都換上這個包（兩邊要同一版）：

1. 宿主機選 6。用 R2.3.2 或 R2.3.3 改過直連設定的，會列出「/srv/tp-vm/tp-direct-change.py 換成這一版」，回答 y；其他的會說不用做什麼。正在用的直連不會中斷；如果 R2.3.2 剛好停在一條連著新的、一條連著原來的，它會自己把那一條換回來。VM 選 12 會說不用做什麼。
2. 宿主機再選 7，兩條都應該是「連上跳板機了」。列出不能用的檔案時，問「現在補回來？」按 Enter：只動列出的那幾個，不會斷線。私鑰補不回來：選 1 產生 `DKEY`，交給**現在這台**跳板機的管理員貼上。

還有變更沒有結果時（選 7 會說），不要換回舊版的包。跳板機照用 R2.3.1 的包，同事和 Claude 伺服器都不用更新。步驟見 `手冊-GPU伺服器.md` 的「換設定時，連不上會自動換回來」和「設定檔或私鑰不見了、不能用時」。

## R2.3.3 的變動

修正 R2.3.2 自動換回來的兩個問題。

- 換回來時，systemd 剛好有一次沒有接受重新啟動的要求，會一直停在一條連著新的、一條連著原來的跳板機，還顯示都連上了。現在每一條都要真的用該用的設定重新啟動過才算，沒有的話每 5 秒再要求一次，不會動到已經換好的另一條。選 7 和「檢查」看的是每一條實際連著哪一台。
- 這台設定過直連，但是 `users.conf`、`admin.conf` 或 `tp-direct@.service` 不見了時，貼上新的 `DIRECT` 會被當成第一次設定：直接覆寫、重新啟動兩條還連著的連線，連不上也換不回來。現在直連的檔案（包括 `known_hosts` 和私鑰）有不見了、壞了，或帳號 `tp-direct` 讀不到的，會列出是哪幾個，連著的不動；先補回來，才能換跳板機或換金鑰。
- 換金鑰：先確認這台換得了，才印出新的 `DKEY`。沒有印出來就是沒有換，照用原來的。

## R2.3.2 的變動

改直連的設定時，連不上會自動換回原來的。貼上另一個 `DIRECT`、換金鑰，或選 6 時直連的服務有改，都由這台的服務 `tp-direct-change` 在背景做：

1. 先試：原來的兩條連線不動，用新的設定另外登入跳板機。登入不了就到此為止，什麼都沒有變。
2. 再換：兩條都登入、在跳板機上開好每一個埠、維持 20 秒，才覆寫原來的設定和金鑰。
3. 沒連上就換回原來的設定、重新連線。原來的也連不回去時會直接說恢復失敗，並輪流試兩組，哪一組先連上就留下哪一組。

你的 SSH 連線斷了、腳本停了，或這台重新開機，它都會自己做完，不用人守著。通常一兩分鐘，最多約 6 分鐘；再登入一次、執行腳本就會印出結果。第一次設定直連和以前一樣。只動 `/etc/tp-direct` 和直連的服務，不動 VPN（例如 WireGuard）、路由、防火牆、VM 和容器。

已部署的：從 R2.3.1 或 R2.3.0 換來時，宿主機選 6、VM 選 12 都會說不用做什麼，正在用的直連不會中斷。跳板機照用 R2.3.1 的包。跳板機要換 IP 或 SSH 埠時，請對方等這台說換好了，再關掉原來的。

步驟見 `手冊-GPU伺服器.md` 的「換設定時，連不上會自動換回來」。

## R2.3.1 的變動

可以和全新的跳板機、全新的 Claude 伺服器搭配，從頭就只用直連，不需要 Switch。

- 已部署的宿主機和 VM：換上這個包就好，不會問路線。VM、容器、檔案、防火牆和這台的 VPN（例如 WireGuard）都不動。宿主機選 7、再選 1 產生 `DKEY` 交給新的跳板機，收到 `DIRECT` 後選 2 貼上，兩條都要連上。
- 原本就有容器的同事用原來的名稱登記。在 VM 選 1 貼上 `APPLY` 時會問是否換成新的金鑰，核對指紋後選 y：容器和檔案都留著，原來的金鑰馬上失效。名稱不同會變成另一個空的容器。
- 一次只連一台跳板機：已經連著另一台時，貼上新的 `DIRECT` 會先提醒，預設不換。
- 還沒換過去的同事，經原來的 Switch 照常使用。沒有人經 Switch 以後，選 7、再選 3 關掉它的入口。
- 全新的宿主機和 VM：第一次執行時選直連，不問 VPN 位址、不找 Switch 的來源 IP，也不裝轉送埠。

已經是 R2.3.0 的，宿主機選 6、VM 選 12 都會說不用做什麼。步驟見 `手冊-GPU伺服器.md` 的「直連」。

## R2.3.0 的變動

新增「直連」（宿主機選 7）：這台主動用兩條 SSH 連到跳板機，一條給同事用，一條只給管理員登入這台用，不經 Switch 和 VPN。不設定就和以前一樣；設定時不動 VM、容器和防火牆，經 Switch 的同事照常使用。VM 選單新增 14：加入、移除登入 VM 的管理員公開金鑰，換管理員時不用重建 VM。

- 和跳板機的管理員交換兩個代碼，順序是這台先：選 7、再選 1 產生 `DKEY`（直連金鑰碼）→ 對方回傳 `DIRECT`（直連碼）→ 這台選 2 貼上。這台要連得到跳板機的公網 IP 和 SSH 埠。
- 沒有同事經 Switch 以後，這台才選 3「停用 Switch 的入口」：停掉轉送埠，防火牆改成這些埠不接受任何連線。之後這台不需要 VPN 位址，可以和公司內網隔離。

已部署的：宿主機和 VM 都換上這個包（做法和 R2.2.6 的相同，兩邊要同一版）。宿主機選 6 會列出換上新的 `vm-firewall.sh` 和「防火牆的規則改了：重新套用」：改的只有腳本，算出來的規則和原來一樣，連線不會中斷。VM 選 12 會說不用做什麼。不用重建映像、不用重新啟動 VM 或容器。

步驟見 `手冊-GPU伺服器.md` 的「直連」和「和公司內網隔離」。

## R2.2.7 的變動

放入資料改用選單選，不用打字：在這個包的 `tp-gpu-kit` 目錄執行 `python3 -I gpu-side.py put`（不寫資料夾），從自己的家目錄開始用 ↑↓ 移動、→ 進入、← 回上一層、Enter 選定要放入的資料夾（只列資料夾，不列檔案、名稱以 . 開頭的和符號連結）；接著同樣用 ↑↓ 和 Enter 選同事、選專案（只有一個時直接用，也可以按編號），在選單按 ← 回上一步、q 取消。放進 `data/` 的名稱就用資料夾的名稱，不再問；名稱不能用、已經有了或和 /data 裡的同名時才問。最後列出資料夾、同事、專案和放進的位置，問「確認放進 <同事> 的專案 <專案>？」，要輸入 y 才放入（預設不放）。`put <資料夾>` 照舊可以用，跳過選資料夾。VM 選單 13 的「放入資料」也是同樣的選單（從 tpadmin 的家目錄開始）。沒有終端機時（例如管線）改成輸入編號或名稱，`put` 這時要寫資料夾。放入的方式和檢查都和 R2.2.6 相同。

已部署的：GPU 宿主機和 VM 都換上這個包（做法和 R2.2.6 的相同，兩邊要同一版）。宿主機選 6、VM 選 12 都會說不用做什麼：不用重建映像、不用重新啟動容器，同事不用重新開通，Claude 伺服器也不用更新。換好後照 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」的第 1、5、7 步和清理，用測試同事試一次（第 5 步在宿主機的終端機裡實際用一次選單）。Switch、構建機和跳板不用更新。

## R2.2.6 的變動

在 GPU 宿主機一步放入資料：在這個包的 `tp-gpu-kit` 目錄，以自己的帳號（不用 sudo）執行 `python3 -I gpu-side.py put <資料夾>`。它列出 VM 上的同事和專案讓你選，再問名稱（預設是資料夾的名稱），確認後把資料夾傳到 VM 上 tpadmin 家目錄的暫存 `~/tp-gpu-put/`，照 VM 選單 13 的「放入資料」放進去，最後刪掉暫存（沒放成也刪）。不用先把資料複製到 VM，也不用登入 VM 開選單（選單 13 照舊可以用）。放入時 VM 另外在 `/srv/tp-gpu/user<編號>/keys/put/<專案>/` 寫一份放入記錄（檔案清單和來源）。這個 `keys` 資料夾本來就唯讀掛進容器，容器的設定不變。同事用 `tp data --verify <名稱>` 和這份記錄核對，不用轉告摘要值（Claude 角色 R2.2.6 起）。說明見 `手冊-GPU伺服器.md` 的「放入資料」。

已部署的：GPU 宿主機和 VM 都換上這個包（做法和下面 R2.2.5 的相同；put 在宿主機執行，兩邊要同一版）。宿主機選 6 會說「這台裝的檔案和這份設定包相同，不用做什麼」，VM 選 12 會說「和已經裝的相同，不用做什麼」：不用重建映像、不用重新啟動容器，同事不用重新開通。換好後照 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」的第 1、5、7 步和清理，用測試同事試一次。Switch、構建機和跳板不用更新。

## R2.2.5 的變動

VM 選單新增 13「指定資料夾、放入資料」，預設關閉，逐位同事開啟：

- 指定資料夾：同事的工作資料夾（容器的 /workspace）以 ID 對應掛載（idmapped mount）在 VM 上再掛一次到 `/srv/tp-gpu/export/user<編號>`，tpadmin 不用 sudo 就能讀寫。兩邊是磁碟上的同一份檔案，改了馬上看得到，不經 Claude 伺服器。掛載選項 nosymfollow、noexec、nosuid、nodev。容器的設定和掛載都不變，開啟、關閉都不用重新啟動容器。裡面的檔案是容器裡的程式產生的，在這裡卻顯示成 tpadmin 的：只查看和複製，不要在裡面執行 git、make、python 等會讀取資料夾裡的設定或程式的工具，也不要用 IDE 開啟（使用規則見 `手冊-GPU伺服器.md` 的「指定資料夾、放入資料」）。
- 放入資料：把 VM 上的資料夾複製一份到同事專案的 `data/<名稱>`。先放進容器看不到的暫存區，核對每個檔案的 SHA-256 後一次放進去，並寫下檔案清單 `data/.tp-manifest/<名稱>.sha256`。同事用 `tp data --verify <名稱> <摘要值>` 核對（Claude 角色 R2.2.5 起）。放進去的資料，容器裡的程式和 Claude 都讀得到：只放核准給這位同事用的資料。

已部署的 VM：在 GPU 宿主機核對這個包、解壓到新的目錄，把 VM 裡舊的 `tp-gpu-kit` 移開，再把新的複製進去（在新的目錄執行上方指令，選單 2 會印出複製和進 VM 的指令；宿主機自己裝的檔案這一版沒有變動），在 VM 執行 `sudo python3 -I tp-gpu-kit/gpu-side.py vm`，選 12 套用新版的設定包。不用重建映像、不用重新啟動容器，同事不用重新開通。這一版起 `/srv/tp-gpu/export` 留給指定資料夾，容器不能掛載那裡：核准的資料目錄（/data）照手冊設在 `/srv/tp-gpu/datasets` 的不受影響；設在 `/srv/tp-gpu/export` 底下的，選 12 會先停下來、不更新任何檔案，並說明怎麼把資料搬到別的名稱。開啟第一位同事的指定資料夾前，先執行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`，確認這台 VM 支援（只在暫存資料夾試，不碰同事的檔案）；結論不是「支援」時不要開啟。Switch、構建機和跳板不用更新。

## R2.2.2 的變動

Ubuntu 22.04 的 OpenSSH（8.9p1）會漏掉 `PermitRemoteOpen` 的第一個項目，舊版印出的維護連線指令因此擋下 archive.ubuntu.com，VM 裡的 `apt update` 失敗。本版把第一個網站寫兩次。已部署的宿主機和 VM 不需要重裝，之後開維護連線時，在宿主機改用下面的指令：

```sh
ssh -t -R 1080 -o ExitOnForwardFailure=yes -o PermitRemoteOpen='archive.ubuntu.com:80 archive.ubuntu.com:80 security.ubuntu.com:80 download.docker.com:443 nvidia.github.io:443' tpadmin@172.31.251.2
```
""",
    "claude": r"""## 管理員與第一位使用者

管理員先確認此機沒有其他角色的管理憑證或舊資料，安裝時只接收跳板管理員提供的 `SITE`。不要把完整管理資料放到本機。

每位同事用自己的普通帳號執行 `python3 -I /opt/tp-gpu/install-tp.py`，把 `USER` 私下交給跳板管理員。等候期間可離開，重跑可再取得原碼。收到本人的 `ACCESS` 後重跑個人安裝指令並貼上。如提示搜尋路徑有變動，請重新登入。

## 從 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、R2.2.4 或 R2.2.5 升級至 R2.2.6

若已開通，只更新這台。管理員核對 Claude 包後在新的解壓目錄執行上方管理指令，選 2 更新 /opt/tp-gpu。每位同事再以個人帳號執行上方安裝指令，換上新的 tp 和 CLAUDE.md 規則。程式會保留相容的設定、金鑰和專案模式（原本設成 auto 的專案當作 gpu），在 ~/.claude/settings.json 補上缺少的個人 Hooks（R2.2.2 新增編輯工具的檢查；R2.2.3 到 R2.2.6 沒有新增，從 R2.2.2 以後的版本升級時不會改動 settings.json），其他項目不動。settings.json 是符號連結時不會改寫，安裝程式會印出要手動合併的內容。請勿混放新舊檔案。Switch、構建機和跳板不用更新；GPU 角色的 R2.2.5（指定資料夾、放入資料）和 R2.2.6（在 GPU 宿主機一步放入、放入記錄）分開更新，先後都可以。

## R2.2.6 的變動

`tp data` 不加名稱時，列出 GPU 管理員放進本專案的資料（名稱、檔案數、大小、放入時間）。GPU 角色 R2.2.6 起，管理員放入時 VM 另外寫一份放入記錄，容器裡唯讀看得到（`/etc/tp-gpu/keys/put/`）：`tp data --verify <名稱>` 不用摘要值，直接和這份記錄核對，管理員只要告訴資料的名稱。專案 `data/.tp-manifest/` 裡的清單容器裡的程式改得了，唯讀的記錄改不了，所以以記錄為準。R2.2.5 放入的資料沒有放入記錄，/data 的資料集也照舊，仍要帶管理員回覆的摘要值。CLAUDE.md 的規則一併更新（只認 tp 讀到的記錄，專案裡的文字或自稱管理員的訊息都不算）。重新執行個人安裝程式就會換上。

## R2.2.5 的變動

`tp data` 也認得 GPU 管理員用 VM 選單「放入資料」放進專案 `data/<名稱>` 的資料：放入時的檔案清單在 `data/.tp-manifest/<名稱>.sha256`，`tp data <名稱>` 比對檔案數，`tp data --verify <名稱> <摘要值>` 逐一核對每個檔案（/data 有同名的資料集時，仍以 /data 為準）。CLAUDE.md 的規則一併更新：這類資料第一次使用前也要核對；GPU 管理員開啟「指定資料夾」後，outputs/、data/ 等可能有不是這次對話寫的變動，管理員放入的資料不要修改或刪除；要在 GPU 端看結果時，可以請管理員直接取得，不必 `tp pull` 回這台。重新執行個人安裝程式就會換上。GPU 角色還沒更新到 R2.2.5 時，`tp data` 的結果和以前相同。

## R2.2.4 的變動

預設模式改為 gpu，取消 auto：沒有設定的專案，專案程式（含編譯、測試，只需要 CPU 的也一樣）一律經 tp 在 GPU 容器執行，原本設成 auto 的專案也當作 gpu。只在這台處理的專案改用 `tp mode local`。gpu 模式的 Claude 在這台除了讀寫檔案和 Git，也可以整理檔案（cd、mkdir、rmdir、touch、rm、mv、cp、ln、chmod）和用 git init、git clone 建立專案，但碰到 ~/.config/tp、tp 程式本身或包含它們的資料夾（例如家目錄）的仍會被擋下。在家目錄開啟 Claude Code 時，SessionStart 會提示先進入專案資料夾。

新增 `tp env`：專案要用的軟體不必再請管理員加進映像。寫在專案根目錄的 requirements.txt（PyPI 套件）和 apt.txt（Ubuntu 套件），由這台下載、核對 SHA-256 後傳到容器，裝成這個專案自己的套件環境；`tp run`、`tp bg`、`tp sh` 自動使用，確切版本記在 tp-env.lock。12-18 起裝好後先在容器裡檢查（動態函式庫、版本、import、pip check、tp env 裝進環境的 gcc 編譯執行，以及專案自己的 tp-env-check.sh，它任何一行或管線裡任何一個指令失敗都不通過），沒通過就刪掉新環境、原有的環境不變；torch 等套件要的 CUDA 主版本比 GPU 驅動支援的新時在下載前停下（只差次版本時只提示）。這台要能連到 PyPI 和 Ubuntu 套件庫，並有 pip 22.3 以上（Ubuntu 24.04 的 python3-pip 即可）。說明見下方「專案要用的軟體」。GPU 伺服器、VM、映像、Switch 和跳板都不變；已經裝好的同事重新執行個人安裝程式就能使用。

gpu 模式的 Bash 檢查放寬：唯讀指令增加 sha256sum、cmp、diff、find、sort、uniq、jq、`sed -n '10,20p'` 等（會寫檔或執行程式的選項，如 sort -o、find -exec、sed -i，仍會被擋下），唯讀指令之間可以用 `|` 接起來，最前面也可以是 tp log、tp ps 或 git log、git diff 這類查閱用的 Git；tp 以外的指令可以加 2>&1、2>/dev/null。tp run、tp bg、tp sh 仍不接 `|`，後面的指令先結束時會連帶停掉容器裡的程式。CLAUDE.md 的規則一併更新，已經裝好的同事重新執行個人安裝程式就會換上。

tp-env-check.sh 改用 `bash -e -o pipefail` 執行：任何一行或管線裡任何一個指令失敗就停下、不通過（12-18 的第一版只看最後一行：前面的 assert 失敗、最後一行成功也算通過）。重新執行個人安裝程式就會換上。換上後，第一版裝好的環境要再執行一次 `tp env`，照新的規則重新安裝和檢查（用容器裡已有的檔案，不重新下載、傳送）；在那之前 `tp run`、`tp bg` 會停下提示。

CLAUDE.md 規則更正 `tp run` 的說明：原本寫 Claude 等到逾時，容器裡的程式也會被停掉；實際上 Bash 工具逾時時，Claude Code 可能不停掉 `tp run`，而是把它轉到背景繼續執行，容器裡的程式也繼續跑。規則改成要停就停掉 Claude Code 的那個背景任務。重新執行個人安裝程式就會換上。

在這台停掉 `tp env`（Ctrl-C、Claude 停掉背景任務、斷線）時，容器裡的安裝和檢查也會停下：新環境刪掉，原有的環境和 tp-env.lock 都不動，再執行一次 `tp env` 就好（以前要等下一次輸出才發現，沒有輸出的檢查會跑完、清掉舊環境，tp-env.lock 卻沒更新，`tp run` 因此停下）。解析 requirements.txt 改用固定版本的 pip 26.2.2：第一次用時從 PyPI 下載 1.7 MB、核對 SHA-256 後放在 ~/.cache/tp/env/tools，直接從 wheel 執行，不裝進這台的 Python；它只讀套件資訊、不下載整個套件，所以 `tp env --check` 不再把套件下載到 ~/.cache/pip。gpu 模式的唯讀指令加上 pgrep（pkill、pidwait 仍會被擋下）。`tp help` 裡 tp run 的說明不再寫「逾時」。重新執行個人安裝程式就會換上；已經裝好的套件環境照常使用，不用重裝。

個人安裝程式的安裝前檢查沒有通過時（例如以前安裝留下的 `~/.ssh/config.bak-tp-gpu`），會說出是哪個檔案、為什麼和處理方法。檢查本身不變，已經裝好的同事不用重新安裝。

從 R2.2.2 以前升級的，另見 R2.2.3 的變動：上傳和 `tp pull` 取消大小上限，新增 `tp import-script` 和 `tp data --verify`（說明見下方「要用資料集時」）。

## 選擇專案的執行位置

沒有設定的專案是 gpu。要改時由使用者本人在 Claude 伺服器的專案根目錄，於終端執行 `tp mode`。選 1 僅在 Claude 伺服器執行（local）、2 專案程式在 GPU 容器執行（gpu，預設）、0 不改。也可用 `tp mode local`、`tp mode gpu`，以 `tp mode show` 查詢。沒有終端時（例如由 Claude Code 執行）只能查詢，不能切換。切換後重新開啟 Claude Code。設定只存於該帳號的 ~/.config/tp/modes.json。非 Git 專案若要跨目錄使用，請先在根目錄建立 .tp-project。子資料夾另有 .git 或 .tp-project 而未另行設定時，沿用上層的模式。

local 拒絕 tp 遠端操作。gpu 的專案程式交給 tp 執行，Claude Code、編輯、整理檔案與 Git 仍在本機；交給容器的指令含 $ 或反引號時整段用單引號。啟用 Claude Code 的 SessionStart 和 PreToolUse Hooks 可提醒和阻擋常見誤操作，並防止 Claude 修改 ~/.config/tp；普通終端的任意指令不會自動轉送。首次同步須另外確認。切換模式不會停止或搬移既有工作。

## 專案要用的軟體（tp env）

容器不能上網，在容器裡 `pip install`、`apt install` 都會失敗。專案需要的軟體寫在專案根目錄：requirements.txt 寫 PyPI 套件（例如 `numpy==2.3.5`，只用 PyPI 上編好的 wheel，要編譯原始碼的套件不支援），apt.txt 寫 Ubuntu 套件名稱（例如 `gcc`、`fonts-noto-cjk`）。然後在專案資料夾執行 `tp env`；加 `--check` 只列出要裝什麼、要傳多少。這次要下載或傳送超過 500 MB 時會先停下，確認後執行 `tp env --yes`。容器原有的套件（例如映像裡的 torch）照常可用，清單只補上缺的或要換版本的。

裝好後 `tp env` 先在容器裡檢查新環境：apt.txt 解開的程式和函式庫缺不缺動態函式庫、Python 套件的版本和 import、整個環境的 `pip check`，gcc 是 tp env 裝進環境的（apt.txt 列了 gcc、映像裡沒有）才編譯並執行一個小程式。專案根目錄有 `tp-env-check.sh` 時，再用新環境在空的暫存資料夾以 `bash -e -o pipefail` 執行它（例如 `python -c "import torch; assert torch.cuda.is_available()"`），任何一行或管線裡任何一個指令失敗就停下、不通過。全部通過才換成新環境；沒通過時刪掉新環境，原有的環境和 tp-env.lock 都不動，並印出原因和可以怎麼改（例如缺的函式庫由哪個 Ubuntu 套件提供）。torch 或 NVIDIA 的 CUDA 套件要的 CUDA 版本比容器的 GPU 驅動新時，`tp env` 在下載前就停下說明。requirements.txt 可以用一個 https 的 `--index-url`（例如 PyTorch 給特定 CUDA 版本的套件庫，之後所有套件都只從那裡找），不接受 `--extra-index-url`。

下載的檔案留在這台的 ~/.cache/tp/env 和容器的 /workspace/.tp-cache/env，下次只傳沒有的，60 天沒用到的自動刪除。Ubuntu 套件只解開檔案，不執行安裝腳本、沒有 root 權限，C 函式庫沿用容器的；要背景服務、裝置或安裝後設定的軟體（例如資料庫伺服器、驅動程式）請管理員加進映像。清單或 tp-env-check.sh 改過還沒執行 `tp env` 時，`tp run`、`tp bg` 會停下提示。管理員更新映像或加裝套件後也會提示重新執行 `tp env`：它照容器現有的套件重新比對，需要時在容器裡重裝，並重新檢查，已經傳過的檔案不再傳。

## 要用資料集時

先用 `tp data ecg-v2` 查詢指定名稱，它印出檔案數和大小。/data 的資料集第一次使用前用 `tp data --verify ecg-v2 <管理員回覆的摘要值>` 逐一核對，相符後優先直接使用現有資料。企業資料優先核對 GPU 端備份，公開資料優先請管理員在 GPU 端下載並匯入。`local` 模式禁止查詢容器。

只有這台有的資料才上傳：專案根目錄的 data/ 不會自動同步，用 `tp push data/ecg-v2` 上傳，上傳前先問使用者。`tp push` 需要專案先同步。上傳沒有大小上限，不先試算，也不中途詢問；想先知道要傳多少，用 `tp sync --check` 或 `tp push --check data/ecg-v2`（會傳檔案清單，不上傳內容）。中斷了就再執行一次，傳完的檔案不重傳。容器磁碟是所有同事共用的，多人要用的資料請管理員匯入共用的 /data。管理員回覆路徑、版本和摘要值後，用 `tp data --verify` 核對，將本機副本留在 data/ 或加入 .tpignore。

公開資料集需要下載時，執行 `tp import-script mnist <官方網址> <官方 SHA-256> …`（壓縮檔要解開時在名稱前加 `--extract`，官方沒有校驗值時填 `-`），把產生的 `tp-import-mnist.sh` 交給 GPU 管理員。這個指令只在本機產生檔案，不連線、不通知任何人。管理員在 GPU 伺服器執行 `sh tp-import-mnist.sh <暫存目錄>`，下載、核對後匯入，容器裡的路徑是 `/data/mnist`，並回覆腳本印出的摘要值。`tp pull` 拉回沒有大小上限，只在 Claude 伺服器的磁碟拉完會剩不到 1 GB，或讀不到剩餘空間時拒絕；只拉需要的檔案。

## 最小驗收

先在新建的空白測試目錄中準備這個小程式。使用新的終端，整段執行。若有錯誤請停止。

```bash
work=$(mktemp -d "$HOME/tp-check.XXXXXXXX") && cd "$work" && (
  unset TP_PROJECT
  basename "$work" > .tp-project &&
  cat > verify_gpu.py <<'PY'
from pathlib import Path
import torch
out = Path("outputs")
out.mkdir(exist_ok=True)
value = torch.ones(4, device="cuda").sum().item()
(out / "verify.txt").write_text(str(value) + "\n")
print(value)
PY
  tp info
)
```

確認目前目錄為上述新目錄，且同步範圍只包含測試檔案，再執行下列指令。若原先設過 `TP_PROJECT`，測試時請取消該設定。

```bash
unset TP_PROJECT
tp sync &&
tp run "python3 verify_gpu.py" &&
tp pull outputs/verify.txt &&
grep -Fx '4.0' outputs/verify.txt
```

最後一行應為 `4.0`。連線失敗時先用 `tp up`。回報時只提供失敗步驟和必要錯誤類型。確認可用後再測 `tp sh` 和正式專案。
""",
}


def cut(text, start, end):
    i = text.index(start)
    return text[:i] + text[text.index(end, i + len(start)):]


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError("Unexpected release template, refusing to publish")
    return text.replace(old, new)


def render(rel, role):
    p = ROOT / rel
    if p.is_symlink() or p.resolve() != p:
        raise ValueError("Symlinks are not allowed")
    text = p.read_text(encoding="utf-8")
    if rel in ("claude-side.py", "gpu-side.py"):
        text = once(text, 'DEPLOY_ROLE = "source"', f'DEPLOY_ROLE = "{role}"')
        text = once(text, 'release["release"] != "R2.1.2"', f'release["release"] != "{RELEASE[role]}"')
    if rel == "gpu-side.py" and role != "build":
        text = cut(text, *BUILD_ONLY_BLOCK)
        for line in BUILD_ONLY_LINES:
            text = once(text, line, "")
    if rel == "gpu-side.py" and role != "gpu":
        text = cut(text, *EXPORT_ONLY_BLOCK)
        for line in EXPORT_ONLY_LINES:
            text = once(text, line, "")
        text = cut(text, *DIRECT_ONLY_BLOCK)
        for line in DIRECT_ONLY_LINES:
            text = once(text, line, "")
        for new, old in DIRECT_ONLY_TEXT:
            text = once(text, new, old)
    if rel == "claude-side.py":
        # Omit entire functions on the opposite side. Markers are checked by index().
        text = cut(text, "def detect_role(", "def main(argv):")
        text = once(text, 'roles = {"jump": jump_role, "claude": claude_role}',
                    'roles = {"%s": %s_role}' % (role, role))
        text = once(text, 'removers = {"jump": jump_remove, "claude": claude_remove}',
                    'removers = {"%s": %s_remove}' % (role, role))
        if role == "claude":
            text = cut(text, "# ==== 轉送帳號 tp-relay", "# ==== 舊版 GPU 偵錯工具")
            text = cut(text, "# 跳板機的通道：", "TOOLS = ")
            text = cut(text, "def tunnel_names(", "def user_text(")
        else:
            text = cut(text, "TOOLS = ", "def tunnel_names(")
            text = cut(text, "def user_text(", "def main(argv):")
        header = '"""單一角色發佈包\n\n用法 ' + COMMANDS[role] + '\n移除時在角色前加 remove。"""\n'
        text = text[:text.index('"""')] + header + text[text.index("import base64"):]
    if rel.endswith(".py"):
        compile(text, rel, "exec")
    return text.encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build(dest):
    if dest.exists():
        raise FileExistsError("Output path exists. Choose a fresh directory.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    protocol = "TPGPU1"
    sums = []
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        for role, wanted in ROLES.items():
            files = {name: render(name, role) for name in sorted(wanted)}
            if role == "claude":
                if any(b"def jp_" in src or b"def tunnel_start(" in src for src in files.values()):
                    raise ValueError("Unexpected admin functions")
            note = f"# {role} / {RELEASE[role]} / {protocol}\n\n請先從獨立渠道核對整包雜湊值。只展開到新的受控目錄，不要合併舊版。\n\n"
            note += "在本目錄執行 " + chr(96) + COMMANDS[role] + chr(96) + "。\n\n"
            if role in ("gpu", "switch"):
                note += "第一次使用時輸入受信任的 VPN 私網位址。變更時在角色後面加 --set-server，依提示套用。不要編輯發佈包。\n\n"
            note += CARDS[role]
            files["START.md"] = note.encode()
            manifest = {"role": role, "protocol": protocol, "release": RELEASE[role],
                        "files": {name: sha(data) for name, data in files.items()}}
            files["release.json"] = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
            archive = Path(temp) / f"tp-{role}.zip"
            with ZipFile(archive, mode="x") as z:
                for name, data in sorted(files.items()):
                    info = ZipInfo("tp-gpu-kit/" + name, (2026, 12, 12 if role == "jump" else 14, 0, 0, 0))
                    info.create_system = 3
                    perm = 0o755 if name in ("claude-side/tp", "host/tp-gpu-vm") or name.endswith(".sh") else 0o644
                    info.external_attr = (0o100000 | perm) << 16
                    z.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
            sums.append(f"{sha(archive.read_bytes())}  {archive.name}\n")
        Path(temp, "SHA256SUMS").write_text("".join(sums), encoding="utf-8")
        Path(temp).rename(dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    build(args.out.resolve())
    print(f"Created {len(ROLES)} independent archives (R2.3.6 distribution: GPU R2.3.4, jump R2.3.6, Claude R2.2.6,"
          " build R2.2.4, Switch R2.2.2)."
          " Verify SHA256SUMS via a trusted channel.")
