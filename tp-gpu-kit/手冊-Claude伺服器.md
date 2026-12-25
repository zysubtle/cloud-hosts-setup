# Claude 伺服器 · R2.2.6 管理手冊

## 安裝前

本機只接收 `tp-claude.zip`。完整審查包、其他管理手冊、後端日誌、其他角色金鑰與設定資料留在獨立管理環境。不要保留能登入跳板管理 Shell 的帳號、密鑰或代理，亦不能從雲控制台、共享系統和備份取得管理資料。

請網路管理員獨立確認本機到跳板的來源位址。若地址、主機身分或權限有疑問，先停止開通。在獨立管理端核對舊資料，包含帳戶、SSH 設定、歷史日誌、專案、同步資料與備份。不要刪除進度檔略過檢查。

## 從 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、R2.2.4 或 R2.2.5 更新

1. 已開通的環境只更新 Claude 角色。先保全既有設定與金鑰。核對新版 `tp-claude.zip` 摘要，展開到新的受控目錄。這台的更新不需要跳板、Switch、構建機或 GPU 端配合，也不必重建容器。R2.2.5 的「指定資料夾」和「放入資料」、R2.2.6 的一步放入和唯讀的放入記錄在 GPU 端（GPU 角色 R2.2.6），由 GPU 伺服器的管理員另外更新，哪一邊先更新都可以：這台先更新時 `tp` 照常使用，沒有放入記錄的資料照舊用摘要值核對；GPU 端先更新時，同事要等這台更新、各自再執行一次 `install-tp.py` 之後，才能用 `tp data` 列出管理員放進專案的資料、用 `tp data --verify <名稱>` 不用摘要值核對（在那之前用 GPU 管理員畫面上的摘要值核對）。
2. 進入新包的 `tp-gpu-kit`（使用 Mac 分發時為 `~/tp-r2.3.0/tp-gpu-kit`；用 R2.2.6、R2.2.7 分發的是 `~/tp-r2.2.6/tp-gpu-kit`、`~/tp-r2.2.7/tp-gpu-kit`，三版的 Claude 包相同），執行 `sudo python3 -I claude-side.py claude`，選 **2** 更新 `/opt/tp-gpu`。核對下方「初次部署」第 3 步列出的五個檔案。要讓同事用 `tp env` 自己裝套件，先照下方「套件環境（tp env）」準備這台。
3. 每位同事各自執行 `python3 -I /opt/tp-gpu/install-tp.py`。會測試已登記的連線、更新個人指令與規則，並把 tp 的 Hooks（`SessionStart` 一組，`PreToolUse` 的 Bash 和編輯工具各一組）合併到 `~/.claude/settings.json`，從舊版升級時只補上缺少的一組（R2.2.3 到 R2.2.6 沒有新增 Hooks，從 R2.2.2 到 R2.2.5 升級時不改動 `settings.json`）。R2.2.4 起預設模式是 `gpu`、取消 `auto`：沒有設定或原本設成 `auto` 的專案，Claude 不再在這台執行專案程式，請事先告知同事；要在這台執行的專案由同事本人執行 `tp mode local`。若設定格式有誤，請先檢查原檔，不要覆蓋其他個人設定。`settings.json` 是符號連結時不改寫，安裝程式會印出要手動合併的內容；`~/.claude/CLAUDE.md` 是符號連結時會停下，並說明怎麼換成一般檔案。
4. 先用一個無敏感資料的測試專案。`tp mode show` 應顯示「尚未設定，使用預設的 gpu」。在終端用 `tp mode local` 後確認 `tp ps` 被拒絕；`tp mode auto` 應被拒絕並說明已取消。改回 `tp mode gpu`，核對 `tp mode show` 並重新開啟 Claude Code，在 `/hooks` 確認 `SessionStart` 和 `PreToolUse`（Bash、編輯工具）。請 Claude 執行 `tp mode local`，應被拒絕（在 Claude Code 裡執行時即使有終端也會拒絕）；請 Claude 執行 `mkdir tmp-check`，tp 的 Hook 不應拒絕；執行 `python3 -c 'print(1)'` 應被拒絕，並提示改用 `tp run` 或 `tp bg`。按 `START.md` 完成首次同步與容器測試。每次切換後重開 Claude Code。
5. `local` 的遠端限制和「切換模式須在終端」由 `tp` 執行。`gpu` 對 Claude Code 的 Bash 指令依賴 Hooks，無法強制攔截手動終端、其他工具或外部服務。安裝、更新個人工具仍會測試連線。

## 上傳測試

先在測試專案的 `gpu` 模式核對 `tp data <名稱>`、`tp sync --check` 和 `tp push --check <路徑>`。比對會傳送清單，請使用測試檔案。只在已同步的專案測試 `tp push`。

R2.2.3 起上傳沒有大小上限：請 Claude 對測試檔案執行一次 `tp push`，確認直接傳完、沒有詢問或選單，傳完後 `tp push --check` 顯示待傳 0 bytes。在自己的終端執行 `tp push` 時會顯示進度。`tp import-script` 只在目前目錄產生腳本，不連線。共用的 `/data` 有資料集時，請 GPU 管理員照 `手冊-GPU伺服器.md`「匯入共用資料」第 4 步產生檔案清單並告訴你摘要值，再請 Claude 執行 `tp data --verify <名稱> <摘要值>`，應印出「相符」；給錯一個字元的摘要值時應印出「不符」、結束碼 1。R2.2.5 起，GPU 管理員用「放入資料」放進測試專案 `data/<名稱>` 的資料也能核對（`/data` 裡有同名的資料集時查到的是 `/data` 的那一份）。R2.2.6 起放入的不用摘要值：請 Claude 執行 `tp data`，應列出這個名稱；再執行 `tp data --verify <名稱>`，應印出「相符」和「不用再向管理員要摘要值」。`tp pull` 也沒有大小上限，只在這台拉完會剩不到 1 GB，或讀不到剩餘空間時拒絕。同事上傳的資料放在 VM 的磁碟上，所有容器共用，剩餘空間由 GPU 伺服器的管理員定期查看。詳細用法見 `手冊-用戶.md`，管理員執行下載匯入腳本的方式見 `手冊-GPU伺服器.md`。

## 套件環境（tp env）

同事把專案要的 Python 套件和 Ubuntu 套件寫在專案根目錄的 `requirements.txt`、`apt.txt`，執行 `tp env`：由這台解析版本、下載、核對 SHA-256，傳到他自己的容器，裝成那個專案的環境，不用再請 GPU 伺服器的管理員改映像。GPU 伺服器、VM、映像、Switch 和跳板都不用改。用法見 `手冊-用戶.md` 的「專案要用的軟體」。

這台要準備：

- 和容器同一版的 Ubuntu（24.04，amd64）和 Python（3.12）。不同時 `tp env` 會停下來說明，不下載。
- `python3-pip`（pip 22.3 以上；Ubuntu 24.04 的是 24.0）：`sudo apt install python3-pip`。`tp env` 只用它檢查解析結果和容器原有的套件有沒有衝突（`pip check`），不在這台安裝任何套件，也不讀這台 pip 的鏡像設定。沒有時，用了 `requirements.txt` 的 `tp env` 會停下，請同事轉告你。
- 解析 `requirements.txt` 用固定版本的 pip 26.2.2，不用另外準備：第一次用時從 PyPI 下載 1.7 MB 的 wheel 到同事自己的 `~/.cache/tp/env/tools`，核對 `tp-env.py` 裡寫的 SHA-256，直接從 wheel 執行，不裝進這台的 Python（要 Python 3.10 以上）。它只讀套件庫在 wheel 旁邊另外提供的套件資訊，不下載整個 wheel，所以 `tp env --check` 不會把套件下載到 `~/.cache/pip`（Ubuntu 24.04 的 pip 24.0 會）。
- apt 的套件清單要新：系統的 apt-daily 會定期更新，剛裝好的伺服器先執行一次 `sudo apt update`。`tp env` 用這台的 apt 設定解析 `apt.txt`（只模擬，不安裝），只接受來自 Ubuntu 套件庫的套件；鏡像站已經沒有的舊版本改從 Launchpad 下載。
- 能用 HTTPS 連到 PyPI（`pypi.org`、`files.pythonhosted.org`）、Launchpad（`launchpad.net`、`launchpadlibrarian.net`），以及這台 apt 設定的套件庫。同事在 `requirements.txt` 用 `--index-url` 指定的 https 套件庫（只能一個，例如 PyTorch 的 `https://download.pytorch.org/whl/cu126`）也要連得到。下載時的 User-Agent 是 `tp-env`，不帶帳號資料。
- 磁碟：每位同事下載的檔案放在自己的 `~/.cache/tp/env`，60 天沒用到的自動刪除；下載後這台的磁碟會剩不到 1 GB 時，`tp env` 會拒絕。

測試（12-18 在實際的容器照下面的步驟跑過）：在已同步、沒有敏感資料的測試專案（`gpu` 模式）請 Claude 依序執行。要確認 `tp-env.lock` 有沒有變，前後各執行一次 `sha256sum tp-env.lock` 比對。

1. 寫三個檔：`requirements.txt` 固定一個和映像不同的 numpy 版本（例如 `numpy==2.3.4`）；`apt.txt` 寫一個映像沒有的 Ubuntu 套件（例如 `qemu-system-arm`）；`tp-env-check.sh` 寫兩行，第一行 `python -c "import numpy, torch; assert numpy.__version__ == '2.3.4', numpy.__version__; assert torch.cuda.is_available()"`（實際用一次 GPU），第二行 `qemu-system-arm --version`。
2. `tp env --check`：應列出要裝的套件、要下載和傳送多少，最後說「未下載套件、未傳送、未安裝」。第一次會先說下載解析 requirements.txt 用的 pip 26.2.2（1.7 MB）；前後各執行一次 `du -sb ~/.cache/pip`，大小應不變。
3. `tp env`：應印出 qemu 的版本和「套件環境已就緒」，產生 `tp-env.lock`。`tp run "python -c 'import numpy; print(numpy.__version__)'"` 應印出 2.3.4；`tp sh "find .tp/env -perm /6000"` 應沒有輸出（環境裡沒有 setuid、setgid 的檔案）。
4. 把 `requirements.txt` 改成 `numpy==2.3.2`，`tp-env-check.sh` 不改：`tp run "true"` 應停下（結束碼 3），說「先執行 tp env，未執行」。`tp env` 應印出 `AssertionError: 2.3.2`、不印 qemu 的版本（第一行失敗就停下），說「新環境沒通過檢查，已刪除（容器裡原有的環境沒動）」，並提示把清單改回上次 `tp env` 成功時的內容，結束碼 1；`tp-env.lock` 不變。
5. 把 `requirements.txt` 改回 `numpy==2.3.4`：`tp env` 應說「tp-env-check.sh：上次已經通過」「容器裡已經裝好這個環境」，不重裝。
6. 在 `tp-env-check.sh` 的兩行中間加一行 `python -c "import sys; sys.exit(3)" | cat`（管線前面的指令失敗、最後一個成功）：`tp env` 應說「容器裡的這個環境沒通過檢查（環境和它的檢查記錄都沒改）」，結束碼 1，`tp-env.lock` 不變。刪掉這一行後 `tp env` 應說「上次已經通過」。

`tp env` 內建的 gcc 檢查（編譯並執行一個小程式，缺 `libc6-dev` 時提示加進 `apt.txt`）只在 `tp env` 把 gcc 裝進環境時才做，也就是 `apt.txt` 列了 `gcc`、映像沒有 gcc。映像已經有 gcc 時（12-18 測試的映像就是這樣），`tp env --check` 把 gcc 列在「容器原有，不用裝」，不做這項。這項目前只在這台的自動測試裡跑過。

## 初次部署

1. 從可信管道獨立核對 ZIP 的 SHA-256。解壓到新的受控目錄。核對 `START.md` 和 `release.json` 的角色、版本和檔案。資料夾內只應有這兩個檔案、`claude-side.py`、`claude-side/install-tp.py`、`claude-side/tp`、`claude-side/tp-mode.py` 和 `claude-side/tp-env.py`。
2. 進入解壓後的 `tp-gpu-kit`，確認程式由可信人員管理，執行 `sudo python3 -I claude-side.py claude`。管理員只貼獨立核實的 SITE 設定碼，核對入口和主機指紋。無法核對主機身分時先停止。
3. 檢查 `/opt/tp-gpu/` 應有 `site.code`、`install-tp.py`、`tp`、`tp-mode.py` 和 `tp-env.py`。一般帳戶只能讀取或執行。這個目錄的檔案清單不代表整台伺服器已完成歷史資料檢查。
4. 每位用戶以自己的帳戶執行 `python3 -I /opt/tp-gpu/install-tp.py`，不要加 sudo。登記中性名稱，將 USER 同事碼交給跳板管理員，只收自己的 ACCESS 連線碼。拿到後再執行同一指令。不要代轉其他代碼，也不要把完整代碼或錯誤截圖貼入對話。
5. 執行 `tp ps` 檢查狀態。選一個可公開的測試專案，依序執行 `tp info`、`tp sync`、`tp sh` 和 `tp run "python3 -c 'print(6 * 7)'"`，確認可以開啟終端、執行程式和返回結果。

## 檢查與維護

- `tp` 使用 `~/.ssh/tp-gpu.conf` 連線，另在一般 SSH 設定中加入 Include。容器支援互動式開發、同步與取回結果。進入互動終端請用 `tp sh`。設備名稱、日誌和路徑若含敏感資訊，應於資料放入容器前處理。
- 個人設定主要在 `~/.ssh/tp-gpu.conf`、`~/.ssh/tp-gpu.known_hosts`、`~/.ssh/tp-gpu.json`、`~/.ssh/tp_gpu_ed25519` 及其公鑰、`~/.local/bin/tp` 和 `~/.claude/CLAUDE.md` 的受管區塊。必要時安裝程式會補上 PATH。
- 若發現舊檔、舊指紋或無法核實的設定，暫停安裝並保全資料。程式只檢查已知的歷史紀錄，不會清除所有歷史紀錄。可在管理員選單 3 檢查工具及跳板主機指紋。換 SITE 用選單 1，更新本機工具用選單 2。各帳戶仍須重新執行個人安裝程式。
- 離職或撤銷授權時，先由獨立管理員停用入口、撤銷相應金鑰和現有連線。個人用 `python3 -I /opt/tp-gpu/install-tp.py --remove` 預覽並按提示確認（見 `手冊-用戶.md` 的「移除」）。整台不再使用時，見下面的「移除這台的設定」。

## 移除這台的設定

不再使用，或要整個重來時用。整套不用了的話，先請跳板機的管理員移除跳板機（停掉每位同事的通道）；這台什麼時候移除都可以。先請同事用 `tp pull` 拉回要留的結果，用 `tp ps` 看還有沒有背景任務、不要的用 `tp kill <名稱>` 停掉：移除以後就拉不回、停不了了。

在角色包解開後的 `tp-gpu-kit` 目錄執行（使用 Mac 分發時是 `~/tp-r2.3.0/tp-gpu-kit`，用 R2.2.6、R2.2.7 分發的是 `~/tp-r2.2.6/tp-gpu-kit`、`~/tp-r2.2.7/tp-gpu-kit`；已經刪掉的話，重新核對並解開 `tp-claude.zip`）：

```sh
sudo python3 -I claude-side.py remove claude
```

腳本先列出這台找到的 tp 設定（包括以前的版本留下的），問「移除上面這些？」（預設「否」）才動手：

1. 同事帳號裡的 tp：列出裝過 tp 的帳號，另外問「也替這些帳號移除 tp？」（預設「否」）。回答 y 時，用每個帳號自己的身分執行 `install-tp.py --remove --yes`，只動 tp 和舊版工具加的檔案和設定（清單見 `手冊-用戶.md` 的「移除」），`~/.config/tp/modes.json` 會留著。回答 n，或有帳號沒有移除乾淨時，腳本最後會列出這些帳號，請同事照用戶手冊的「移除」自己處理。
2. `/opt/tp-gpu`：同事用的 `install-tp.py`、`tp`、`tp-mode.py`、`tp-env.py` 和設定碼 `site.code`。刪掉以後不能再用 `install-tp.py` 安裝、更新或移除，還沒移除的同事要照用戶手冊的清單手動刪。
3. 以前的版本留下的（見下面）。
4. 進度紀錄 `/var/lib/tp-gpu-setup/claude.json`（`/var/log/tp-gpu-setup.log` 留著）。

腳本不會動，請自己處理：

- 同事的專案資料夾和其他個人設定
- 已經開著的 Claude Code：要重新開啟，才不會再用到 tp 的規則
- 同事在跳板機的登記，以及 Switch、VM 上的通道金鑰和容器：由跳板機的管理員安排，照各自手冊的「移除同事」處理

腳本不能用時，手動的指令見 `README-IT.md` 的「移除：手動做法」。

**舊版留下的設定**（`remove claude` 會一起找出來移除）：最早的 GPU 偵錯工具（`setup-gpu-server` 資料夾）的機器分法和現在不同，哪一台裝過哪一部分不一定，所以每台移除時都檢查全部，只動找到的：

- 服務 `dbg-gpu-uplink.service`、`dbg-gpu-sshd.service`，和有 `local.gpu-debug.setup` 標籤的容器
- 帳號 `dbg-uplink`、`dbg-run`、`dbg-hop`、`dbg-relay`，和 `/etc/ssh/dbg-keys`
- `sshd_config` 裡 `# BEGIN gpu-debug …` 到 `# END gpu-debug …` 的區塊、`/etc/ssh/sshd_config.d/10-gpu-debug-allow.conf`（改完先用 `sshd -t` 檢查，不通過就還原）
- `/etc/dbg-gpu`、`/etc/dbg-uplink`、`/var/lib/dbg-uplink`、`/var/lib/dbg-run`、`/etc/sudoers.d/dbg-gpu`（和它寫到一半留下的 `/etc/sudoers.d/tmp…`）、`/usr/local/sbin/dbg-container-exec`、`/usr/local/libexec/dbg-ssh-command`
- 不會動：舊版的專案資料夾和裡面的 `debug/`、`/etc/ssh/sshd_config.before-gpu-debug`（舊版的備份，確認不需要以後自己刪）
