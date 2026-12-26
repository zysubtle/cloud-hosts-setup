# GPU 隔離環境（tp）：技術說明（審核、手動做法、測試）

**R2.3.6 技術參考，僅供可信管理員。** 操作順序、角色與授權以 `README.md`、`REVIEW.md` 和角色手冊為準。本文保留原來的硬體、VM、網路、容器及維修資料。手動命令會略過部分檢查，請勿照抄部署或作為驗收證明。

下文的 `GPU_VPN_IP` 為代號。Claude 伺服器與跳板分屬不同信任範圍。所有關於網路隔離的預期行為必須另行實證。使用者在容器可讀的內容可以經指令、日誌或檔案傳回。

平常的操作請看各台機器的手冊：`手冊-GPU伺服器.md`、`手冊-Switch伺服器.md`、`手冊-跳板機.md`、`手冊-Claude伺服器.md`，和同事的 `手冊-用戶.md`（見「誰做什麼」）。這份不用從頭讀。這裡是審核用的完整說明、腳本每一步的手動做法、驗收項目和測試結果；腳本的訊息提到的章節（例如「版本要求」）也在這裡。

## 目的

同事在 Claude Code 伺服器上使用 Claude Code。需要 GPU 的運算，由 `tp` 指令把專案同步到 GPU 伺服器上執行。Claude Code 伺服器和跳板機（Claude 端）、Switch 和 GPU 伺服器（GPU 端）可以在不同的國家或地區（例如不同的分公司）；腳本、代碼和手冊都只用角色稱呼，不寫地點。

- Claude Code 不裝在任何一台 GPU 端的機器上：Switch、GPU 伺服器、VM、容器裡都沒有。
- 全程只用 SSH。每一站只接受金鑰登入，每把金鑰只能轉送到分配給那位同事的目的地。
- **和 Switch 做 SSH 連線的是跳板機上的通道服務**，不是 Claude Code 伺服器。Switch 的位址、主機金鑰和登入 Switch 用的私鑰，都只放在跳板機上；Switch 的主機金鑰也由跳板機核對。
- GPU 伺服器上開一台 VM（`tp-gpu-vm`），把 4090 直通給它。每位同事在 VM 裡有一個 Docker 容器。
- VM 和容器都不能主動連到任何地方，也讀不到 GPU 伺服器的檔案。唯一的例外是 GPU 伺服器的管理員安裝或更新 VM 的套件時開的維護連線（見「VM 的維護連線」）。
**轉送關係**　跳板入口對每位使用者分配獨立埠，通常為 22000 加容器對外埠。通道服務用獨立金鑰登入 Switch，Switch 只轉到指定的 VPN 位址和容器埠。GPU 主機的代理把連線交給隔離 VM 內對應容器。

**直連**（R2.3.0 起；R2.3.1 起可以從頭就只用它，不需要 Switch）　GPU 伺服器主動用 SSH 連到跳板機，在跳板機的 `127.0.0.1` 開埠等連線，不經 Switch 和 VPN。跳板入口的埠不變，轉到直連的埠（24000 加容器對外埠），沿著 GPU 伺服器連出來的 SSH 連線送到同一個容器。原本經 Switch 的環境，兩種路線可以同時用，逐位同事換；都換成直連以後，可以停用 Switch，GPU 伺服器也不再需要 VPN 位址。全新的跳板機、GPU 伺服器和 VM，第一次設定時就可以選直連，做完的狀態和停用 Switch 以後相同。下文寫「Switch」的環節，走直連的同事都不經過。做法見「連線路徑」和「直連」，操作見 `手冊-GPU伺服器.md`、`手冊-跳板機.md` 的「直連」。

SSH 是端到端加密的：Claude Code 伺服器上同事的 ssh 直接和容器的 sshd 建立連線，核對容器的主機金鑰。這條連線在跳板上進入這位同事的入口，經通道服務和 Switch 之間的 SSH 連線送到容器。跳板、Switch 和 GPU 伺服器只轉送加密後的資料，看不到內容。

**入口的終點是同事的容器，不是 Switch**：跳板機「開通同事」時，會經這位同事的入口取得主機金鑰，確認是開通碼裡他的容器的，才產生給同事的連線碼；同事的 SSH 設定也只認這個容器的主機金鑰。Switch 上，通道金鑰轉送到 Switch 自己的 SSH 埠會被拒絕。

**資料邊界**　跳板管理員獨立處理後端設定。Claude 伺服器只接收其角色包、SITE 和個人的 ACCESS。管理碼、手冊及日誌不在 Claude 端處理。此分工本身不能排除其他資料路徑。
- 跳板上的任何帳號，在通道服務執行時，都能用 `ps` 看到 GPU 伺服器的位址和容器埠，用 `ss` 看到 Switch 的位址（作業系統的限制）。跳板上只該有跳板機的管理員可信任的帳號；`手冊-跳板機.md`、`手冊-Claude伺服器.md` 也要求跳板和 Claude Code 伺服器用不同的機器。
- 跳板的系統日誌裡有 Switch 的位址（例如通道連不上時的訊息），root 和 `adm`、`systemd-journal` 群組的帳號讀得到。

各台機器的管理員要遵守的事，寫在各自手冊的「一定要遵守的事」。

**請注意**：Claude 會讀取容器裡的檔案和指令輸出，這些內容會經由 Claude Code 伺服器傳到 Anthropic 處理。這是設計本身，不是漏洞。所以容器裡只能放可以交給 Claude 處理的程式碼和資料；要放進 `/data` 的資料請先核准。

## 原設計的預期行為和限制

**目標**：容器裡的程式，包括 Claude 執行的程式，讀不到 GPU 伺服器上的檔案，也連不到公司內網、網際網路，以及 GPU 伺服器和 VM 上的服務。

以下條件都成立時，這份設定用 VM（KVM 和 VFIO 直通）和 Docker 兩層隔離達成這個目標：

1. GPU 伺服器：4090 由 vfio-pci 接管。libvirt hook 已安裝，`tp-vm-guard.timer` 在執行。`vm-firewall.sh status` 和 `tp-vm-check.py guard` 都通過。
2. VM：`tp-gpu.service` 和 `tp-gpu-firewall.timer` 在執行。`firewall.sh status` 和 `check-containers.py` 都通過。
3. 以下軟體都已更新到修正已知漏洞的版本（見「版本要求」）：
   - GPU 伺服器的核心、QEMU、libvirt、OVMF
   - VM 的核心、NVIDIA 驅動、Docker（含 runc）、NVIDIA Container Toolkit
4. 容器只掛載這份設定列出的目錄，`/data` 只放核准給 Claude 處理的資料。GPU 伺服器的管理員用「放入資料」或經指定資料夾放進同事工作資料夾的檔案也一樣（R2.2.5 起，見「指定資料夾」）。
5. 只有 GPU 伺服器的管理員能在 GPU 伺服器和 VM 上用 sudo、在 GPU 伺服器的 libvirt 群組裡，或在 VM 的 docker 群組裡。這些權限都等同 root，可以改掉任何設定。
6. 開啟了指定資料夾時（R2.2.5 起，預設關閉），GPU 伺服器的管理員照「指定資料夾」的「使用規則」操作：裡面的檔案是容器裡的程式產生的，只查看和複製，不在裡面執行會讀取資料夾裡的設定或程式的工具。

這份設定**不能**做到「絕對」隔離。原因如下：

- **兩層隔離，各有攻擊面**：容器被突破時，拿到的是 VM 的 root。VM 裡沒有公司內網的資料，也連不出去。要再碰到 GPU 伺服器，還得利用 KVM、QEMU、VFIO 或 IOMMU 的漏洞。這比單用 Docker（和主機共用核心）的攻擊面小得多，但不是零。萬一真的被突破，讀到的資料可以經由正常的 SSH 連線帶回 Claude Code 伺服器，防火牆擋不住這條路。
- **同事之間只有 Docker 隔離**：所有同事的容器都在同一台 VM 裡，共用 VM 的核心和 NVIDIA 驅動。一個容器被突破，就可能讀到其他同事的 workspace。這仍然在 VM 裡，碰不到公司內網的資料。要讓同事之間也用 VM 隔開，得每人一台 VM；但一張 4090 同時只能直通給一台 VM。
- **共用 GPU**：同事的容器共用同一張 4090，看得到整張卡的使用率和記憶體用量。前一個程式留在 GPU 記憶體裡的資料，要靠驅動清除。
- **共用快取和頻寬**：分給 VM 的 CPU 核心，GPU 伺服器上的程式和其他 VM 都不能用（見「GPU 伺服器：VM 和防火牆」的「保留給 VM 的 CPU 和記憶體」），但 CPU 的共用快取、記憶體頻寬和 PCIe 頻寬還是共用的，核心自己的執行緒和硬體中斷也可能用到 VM 的核心。理論上可以透過 Spectre 一類的旁路推測彼此的活動，要靠核心和 CPU 微碼的更新防範。
- **直通的 GPU**：VM 可以完全控制這張 4090。IOMMU 把 GPU 的 DMA 限制在 VM 的記憶體裡；GPU 韌體、IOMMU 和中斷重映射的漏洞也屬於攻擊面。
- **NVIDIA 服務**：NVIDIA Container Toolkit 預設會把 VM 上 NVIDIA 服務的 socket 放進容器，例如 nvidia-persistenced。容器可以和這些以 root 執行的服務溝通，所以它們也屬於攻擊面，請一起更新。驗收時會列出容器裡實際有哪些 socket。
- **容器看得到的資訊**：以下資訊在 Docker 裡沒辦法完全隱藏，但都是 VM 的，不是 GPU 伺服器的：
  - VM 的核心版本、開機參數、已載入的核心模組
  - VM 的 CPU 數、記憶體總量，以及整台 VM 的使用率和負載（包括其他同事的）
  - CPU 型號。用 `--cpu host-passthrough` 時，和 GPU 伺服器的 CPU 相同
  - GPU 型號、UUID、驅動版本，以及整張卡的使用率和記憶體用量（包括其他同事的）
  - 掛載進來的 VM 目錄路徑，例如 `/srv/tp-gpu/user1/workspace`
  - SSH 連線的來源，看起來是 172.31.251.1
  - 同一網段其他容器的名稱和 IP（Docker 內建 DNS 會回答，但連不過去）

  容器看不到 GPU 伺服器的檔案、程序和負載。
- **來源 IP 檢查的限制**：GPU 伺服器只讓 Switch 的來源 IP 連 2222–2299 埠。VPN 如果把其他 VPN 使用者的連線也轉換成同一個位址，GPU 伺服器就分不出來，他們也連得到這些埠。這時仍然要有容器的金鑰才能登入。建置時請用 tcpdump 確認（見「Switch」）。
- **GPU 伺服器上的使用者**：GPU 伺服器上的程式都連得到 VM 的 22 和 2222–2299 埠，但要有金鑰才能登入。
- **直連（設定了才有，R2.3.0 起）**：
  - 跳板機上的任何帳號，包括入侵跳板機的人，都連得到 GPU 伺服器的 SSH（`127.0.0.1:26022`）和每個容器的 SSH，但要有金鑰才能登入。經 Switch 時，跳板機只碰得到容器埠，碰不到 GPU 伺服器的 SSH。所以 GPU 伺服器和 VM 只用金鑰登入（還接受密碼時腳本會提醒），sshd 要跟上安全更新。同事的金鑰在跳板機上只能轉送到自己的入口，連不到 26022，也連不到別人的埠。
  - 反過來，GPU 伺服器的 root 拿得到直連的兩把私鑰。它們只能從登記的出口 IP 登入跳板機，只能在跳板機的 `127.0.0.1` 開分配好的埠：不能開 shell、執行指令，也不能從跳板機連往任何地方。最多是讓走直連的人連不上，或在那些埠上冒充；同事和管理員的 SSH 會核對主機金鑰，冒充的會被拒絕。
  - 走直連的同事共用一條 SSH 連線：它斷了，大家一起斷（約 10 秒後自動重連）；有人傳大檔時，其他人的回應會慢一點。管理用的是另一條，不受影響。
  - 停用 Switch、和公司內網隔離以後，直連是唯一的日常路線。跳板機或那條網路出問題時，只能從備用的登入方式進去（見 `手冊-GPU伺服器.md` 的「和公司內網隔離」）。
- **規則被整個清掉時**：GPU 伺服器或 VM 上執行 `nft flush ruleset` 時，規則最多約一分鐘後才會補回。啟用 `nftables.service` 後執行 reload，或其他會重新載入整份 nftables 設定的工具，也會清掉規則。這段時間：
  - VM 可以主動連到 GPU 伺服器本身的服務。
  - 容器可以主動連到 VM 本身的服務。
  - GPU 伺服器開著 IP 轉送（`sysctl net.ipv4.ip_forward` 是 1）時，VM 送出的封包會被轉送出去。GPU 伺服器不替 VM 做 NAT，其他機器的回應多半回不到 VM，但單向的封包（例如 UDP）送得出去。libvirt 的 default 網路啟動過、GPU 伺服器上有 Docker，都會把 IP 轉送打開，直到重新開機。
- **指定資料夾（開啟時，R2.2.5 起）**：
  - 容器裡的程式產生的檔案，在指定資料夾裡顯示成 tpadmin 的。tpadmin 在裡面執行 git、make、python 這類工具，或用 IDE 開啟時，工具會照資料夾裡的內容執行指令（例如 `.git/config` 裡設定的指令、Makefile、目前資料夾裡同名的 `.py` 模組、IDE 的工作區設定），等於以 tpadmin 的身分執行容器準備的內容。tpadmin 在 VM 上可以用 sudo，所以這相當於不必突破 Docker 就拿到 VM 的 root。掛載選項的 `noexec` 只擋直接執行檔案，`nosymfollow` 只擋符號連結，擋不了這種情況。
  - 影響範圍和容器被突破時相同（見上面的「兩層隔離」和「同事之間只有 Docker 隔離」）：VM 的 root、所有同事的 workspace 和核准的資料。VM 裡沒有公司內網的資料，也連不出去；要再碰到 GPU 伺服器，仍然得突破 VM。
  - 靠使用規則避免（條件 6）：在指定資料夾裡只查看和複製，要用工具處理就先複製到別處、看過內容。開啟前腳本會顯示這幾條規則。掛載本身不強制這些規則；用不到時請保持關閉。
  - 反方向：管理員放進去的檔案，容器裡的程式和 Claude 都讀得到，內容會經 Claude Code 伺服器傳到 Anthropic（條件 4）。文字檔也可能夾帶給 Claude 的指示。
- **Claude 端**：
  - 同事的私鑰放在 Claude Code 伺服器上，沒有密碼，因為 Claude 斷線時要能自己重連。那台伺服器的 root 讀得到這些私鑰。拿到某位同事的私鑰，最多能登入這位同事的容器：跳板機只讓這把金鑰從 Claude Code 伺服器登入、只能轉送到這位同事的入口，入口只通到他的容器。
  - 走直連的同事不使用通道私鑰。經 Switch 的同事，每位的通道私鑰放在跳板機的 `/etc/tp-tunnel/keys/`，也沒有密碼（通道服務要能自己重連），跳板的 root 和 tp-tunnel 帳號讀得到。拿到通道私鑰，也只能從跳板機的出口 IP 登入 Switch、轉送到這位同事的容器埠；要登入容器，還需要同事自己的私鑰。
  - 這些都要靠兩站的 sshd 照這份設定包設定、沒有被改過（`setup-relay.sh check` 會檢查）。跳板機的 root 能改掉跳板上的任何設定，所以跳板機要和 Switch 一樣嚴格管理。
- **資料流向 Anthropic**：如上，這是設計本身。

### 這個架構的代價

- 4090 只給 VM 用，GPU 伺服器本身不能再用這張卡。如果 4090 是唯一的顯示卡，開機後主機螢幕會沒有畫面。
- VM 的記憶體在 GPU 伺服器開機時就保留成大分頁，分給 VM 的 CPU 核心 GPU 伺服器自己也不能用，VM 關著時也一樣。GPU 伺服器能用的記憶體和 CPU 會少這麼多。
- VM 不能上網。安裝或更新 VM 裡的套件時，要從 GPU 伺服器開一條臨時的維護連線（見「VM 裡：驅動、Docker、映像」）。

需要比這更強的隔離時，可以考慮下面三種做法。第一種最好：

1. **用一台沒有內部資料的獨立 GPU 機器**。即使被突破，機器上也沒有東西可以讀。
2. **每位同事一台 VM**：同事之間不再共用核心，但每台 VM 需要一張自己的 GPU。
3. **在 VM 裡加上 gVisor**：容器和 VM 核心之間多加一層。gVisor 透過 nvproxy 支援 NVIDIA GPU，但只支援部分驅動版本和功能。

### 代碼

代碼使用 `TPGPU1-` 前綴，裡面只有名稱、位址、埠、公開金鑰和主機金鑰，沒有密碼或私鑰。不過它含有內部網路的位址，請用公司內部的管道傳。

- 代碼裡有核對碼：少複製或改到一個字元，腳本都會發現。聊天軟體把它斷成好幾行也能貼。
- 貼上後，腳本會先顯示代碼的內容（位址、金鑰指紋等）。
- 代碼印出來時都附一組 16 碼的「電話核對碼」（例如 `D2DA-1ECE-7B30-95F1`），對方貼上後，對方的腳本會從代碼的內容算出同一組。擔心代碼在傳送途中被換掉（例如聊天帳號被冒用）時，打電話把整組唸一遍核對；只對前幾碼不夠。

| 代碼 | 誰產生（在哪台） | 交給誰（貼到哪台） | 內容 |
|---|---|---|---|
| 跳板碼 | 跳板機的管理員（跳板機） | Switch 的管理員（Switch） | 跳板機的出口 IP：Switch 只接受從這裡登入 |
| Switch 碼 | Switch 的管理員（Switch） | 跳板機的管理員（跳板機） | Switch 的公開位址、SSH 埠、主機金鑰，GPU 伺服器的位址，容器埠的範圍。只在跳板機上使用：跳板用它設定通道服務、核對 Switch 的主機金鑰 |
| 設定碼 | 跳板機的管理員（跳板機） | Claude 伺服器的管理員（Claude Code 伺服器） | 跳板機的位址、SSH 埠、主機金鑰和轉送帳號的名稱 |
| 同事碼 | 同事（Claude Code 伺服器的 `install-tp.py`） | 跳板機的管理員（跳板機） | 同事的名稱和 SSH 公開金鑰 |
| 申請碼 | 跳板機的管理員（跳板機） | GPU 伺服器的管理員（VM） | 同事的名稱和 SSH 公開金鑰，以及跳板機為這位同事產生的通道金鑰（公開金鑰） |
| 開通碼 | GPU 伺服器的管理員（VM） | Switch 的管理員（Switch），登記後轉給跳板機的管理員（跳板機）；走直連的同事直接交給跳板機的管理員 | 申請碼的內容，加上 GPU 伺服器的位址（走直連時跳板機不用這一欄；VM 從頭就不使用 Switch 時，填的是 VM 自己的內部位址）、這位同事的容器埠、容器的主機金鑰和帳號 |
| 連線碼 | 跳板機的管理員（跳板機） | 同事（Claude Code 伺服器的 `install-tp.py`） | 同事的名稱和公開金鑰、他在跳板上的入口埠、容器的主機金鑰和帳號 |
| 直連金鑰碼（`DKEY`，R2.3.0 起） | GPU 伺服器的管理員（GPU 伺服器） | 跳板機的管理員（跳板機） | 直連的兩把公開金鑰（同事用、管理用）、GPU 伺服器的出口 IP 和 SSH 主機金鑰，容器埠的範圍 |
| 直連碼（`DIRECT`，R2.3.0 起） | 跳板機的管理員（跳板機） | GPU 伺服器的管理員（GPU 伺服器） | 跳板機的 IP、SSH 埠、主機金鑰，直連帳號的名稱，直連在跳板機本機用的埠 |

Switch 碼、開通碼、直連金鑰碼和直連碼只在獨立管理員間傳遞。Claude 伺服器不得接觸。

## 隔離方式（審核清單）

### 連線路徑

| 環節 | 做法 | 設定在 |
|---|---|---|
| 跳板機 | tp-relay 只用金鑰登入，只能從 Claude Code 伺服器登入。每位同事的金鑰只能轉送到他自己的入口（跳板本機的 `127.0.0.1:<22000+容器埠>`），轉送到 Switch、GPU 伺服器或別人的入口都會被拒絕。不能開 shell、執行指令、用 SFTP、轉送 SSH agent 或反向轉送。反過來，從 Claude Code 伺服器的來源 IP 只能登入 tp-relay，這台的其他帳號（包括 root）都不接受從那裡登入：`/etc/ssh/sshd_config.d/00-tp-claude-source.conf` 寫的是 `Match Address <來源>`、`AllowUsers tp-relay`、`Match all`。這個檔案只設 `AllowUsers`，`00-tp-relay.conf` 沒有這一項，所以排在前面也不會蓋過 tp-relay 的限制。寫入後用 `sshd -t` 和 `sshd -T`（從每個來源，以 tp-relay、root、執行 sudo 的帳號和不存在的帳號查）確認實際生效的 `AllowUsers` 只有 tp-relay，不通過就還原、不重新載入 sshd。通過後重新載入 sshd，要確認 `ssh.service`（或 `sshd.service`）原本在執行、`systemctl reload` 成功、之後仍在執行，才算完成並記在進度紀錄（`claude_source`）；失敗時明確報錯、不記為完成，再執行腳本時檔案內容相同也會再試 | `relay/setup-relay.sh`、`claude-side.py`（跳板機的管理員） |
| 跳板機的通道服務 | 每位同事一個 `tp-tunnel@<名稱>`，以沒有特權的系統帳號 tp-tunnel（不能登入）執行 `ssh -N -L 127.0.0.1:<入口埠>:GPU_VPN_IP:<容器埠> tp-switch`，用這位同事專用的通道私鑰登入 Switch。嚴格核對 Switch 的主機金鑰（只認 Switch 碼裡的，不用系統的 known_hosts）、不用也不轉送 SSH agent，入口開不起來就結束。斷線後 10 秒重試同一條路線，沒有別的路線。Switch 的位址、主機金鑰和通道私鑰在 `/etc/tp-tunnel`（只有 root 和 tp-tunnel 能讀） | `claude-side/systemd/tp-tunnel@.service`、`claude-side.py`（跳板機的管理員） |
| Switch | tp-relay 只用金鑰登入，只能從跳板機的出口 IP 登入（雲端防火牆也只開放這個 IP）。登記的是跳板機的通道金鑰（不是同事自己的金鑰），每把只能轉送到這位同事在 GPU 伺服器上的容器埠，轉送到 Switch 自己的 SSH 埠或別人的容器埠都會被拒絕。不能開 shell、執行指令、用 SFTP、轉送 SSH agent 或反向轉送 | `relay/setup-relay.sh` |
| GPU 伺服器的入口 | 2222–2299 埠只接受 Switch 的來源 IP。每個埠由 tp-vm-proxy 轉到 VM 的同一個埠。轉送程式以臨時帳號執行，沒有任何特權，只能開網路連線 | `host/vm-firewall.sh`、`host/systemd/tp-vm-proxy@.*` |
| 直連：跳板機（R2.3.0 起） | GPU 伺服器用帳號 tp-direct 登入：系統帳號，shell 是 nologin，沒有密碼。只用金鑰、只能從登記的出口 IP 登入（金鑰清單的 `from=`），`MaxSessions 0`、`PermitTTY no`、`ForceCommand`，不能開 shell、執行指令、用 SFTP、轉送 agent。只允許反向轉送（`AllowTcpForwarding remote`、`PermitOpen none`），而且只能開 `PermitListen` 列出的 `127.0.0.1` 位址；每把金鑰再用 `permitlisten=` 限制成自己的埠：同事用的 26222–26299，管理用的 26022。`GatewayPorts no`，別的機器連不到這些埠。設定在 `/etc/ssh/sshd_config.d/00-tp-direct.conf`。寫入後用 `sshd -t` 和 `sshd -T` 檢查：root、tp-relay、執行 sudo 的帳號和不存在的帳號的有效設定都不能改變，從每個出口 IP 登入時 tp-direct 的限制都要生效，不通過就還原、不重新載入 sshd。出口 IP 不能和 Claude Code 伺服器的來源重疊 | `claude-side.py`（跳板機的管理員） |
| 直連：同事的入口（跳板機） | 走直連的同事，入口埠和 tp-relay 的登記都不變。`tp-entry@<入口埠>.socket` 等連線，轉到 `127.0.0.1:<24000+容器埠>`；轉送程式以臨時帳號執行，沒有任何特權，只能連本機 | `claude-side/systemd/tp-entry@.*` |
| 直連：GPU 伺服器（R2.3.0 起） | `tp-direct@users` 和 `tp-direct@admin` 是兩條獨立的 SSH 連線，以沒有特權的系統帳號 tp-direct 執行。`users` 把跳板機的 78 個埠轉到 VM 的 2222–2299，`admin` 把一個埠轉到這台自己的 sshd。嚴格核對跳板機的主機金鑰（只認直連碼裡的），有任何一個埠開不起來就結束。這兩個服務只能連跳板機的那個 IP、VM 和這台自己（`IPAddressAllow`）。斷線後 10 秒重試。私鑰在 `/etc/tp-direct`（只有 root 和 tp-direct 能讀） | `host/systemd/tp-direct@.service`、`gpu-side.py`（GPU 伺服器的管理員） |
| 加密 | Claude Code 伺服器和容器之間是一條端到端的 SSH 連線，由 Claude Code 伺服器核對容器的主機金鑰；跳板機和 Switch 之間是通道服務的 SSH 連線，由跳板核對 Switch 的主機金鑰。走直連時，GPU 伺服器和跳板機之間是 GPU 伺服器連出來的 SSH 連線，由 GPU 伺服器核對跳板機的主機金鑰。中間各站只轉送加密後的資料 | SSH 的 ProxyJump、`ssh -L`、`ssh -R` |

### GPU 伺服器和 VM 之間

| 面向 | 做法 | 設定在 |
|---|---|---|
| 網路 | VM 只有一張網卡，接在只有兩個位址的隔離網路 tp-vm（172.31.251.0/30）。libvirt 不做 NAT、不轉送，沒有 DHCP 和 DNS。VM 沒有預設路由 | `host/tp-vm-network.xml`、`host/cloud-init/network-config.yaml` |
| 連出 | VM 不能主動連到任何地方，包括 GPU 伺服器本身、公司內網、網際網路；只能回應 GPU 伺服器先連進來的連線（例外：GPU 伺服器的管理員開維護連線時，VM 經由它連得到四個安裝套件的網站）。IPv6 一律丟棄。GPU 伺服器不替 VM 轉送封包 | `host/vm-firewall.sh` |
| 連入 | GPU 伺服器只能連 VM 的 22 埠（管理用）和 2222–2299 埠（同事的容器） | `host/vm-firewall.sh` |
| VM 的設定 | 不分享 GPU 伺服器的資料夾、共用記憶體或 vsock。磁碟（包括 backing file）只能是 `/var/lib/libvirt/images` 裡的映像檔。只能直通 NVIDIA GPU 和它的音效功能。網路只能接 tp-vm。序列埠和畫面不能接到網路埠。不能給 QEMU 加額外的參數 | `host/tp-vm-check.py` |
| 檢查時機 | VM 每次啟動前由 libvirt hook 檢查，不通過就不啟動。之後每分鐘由 tp-vm-guard 檢查一次，不通過就關掉 VM（VM 執行中才熱插拔的裝置，要等這個檢查才會發現）。兩者都會先套用 GPU 伺服器的防火牆 | `host/tp-gpu-vm`、`host/systemd/tp-vm-guard.*` |
| GPU | 整張 4090（含音效功能）開機時就交給 vfio-pci，GPU 伺服器上的 NVIDIA 驅動（有裝的話）不會接管這張卡。IOMMU 把 GPU 的 DMA 限制在 VM 的記憶體裡 | GRUB、`/etc/modprobe.d/tp-vfio.conf` |
| VM 的帳號 | 只有 tpadmin，只用 GPU 伺服器的管理員的金鑰登入。密碼鎖住，root 不能登入 | `host/cloud-init/user-data.yaml` |
| GPU 伺服器的帳號 | 同事不需要帳號。libvirt 群組和 sudo 等同 root，只給 GPU 伺服器的管理員 | — |
| 保留的 CPU | VM 的 vCPU、QEMU 自己的執行緒只跑在分給 VM 的核心（`VM_CPUS`，一次分一整顆核心）。GPU 伺服器上的程式（`system.slice`、`user.slice`、`init.scope`）和其他 VM 只能用其餘的核心（`HOST_CPUS`）。核心自己的執行緒和硬體中斷不在限制內 | `/etc/default/tp-vm-reserve`、systemd 的 `AllowedCPUs`、VM 的 `<vcpu cpuset>`；hook、tp-vm-guard 檢查 |
| 保留的記憶體 | VM 的記憶體是開機時就保留的 2 MB 大分頁，VM 關著時也保留。GPU 伺服器上的程式不能用大分頁（cgroup 的 hugetlb 上限是 0），其他 VM 不能設定大分頁。記憶體不夠時，系統不會選 VM 的 QEMU 來結束（`oom_score_adj` 是 -1000） | `/etc/sysctl.d/90-tp-hugepages.conf`；hook、tp-vm-guard 設定和檢查 |
| 保留的 GPU | 其他 VM 不能直通這張 4090，或和它同一個 IOMMU 群組的裝置；只有 VM 的 QEMU 開著它的 VFIO 裝置 | hook、tp-vm-guard 檢查 |

### 容器（在 VM 裡；檔案都在 `container/`）

| 面向 | 做法 | 設定在 |
|---|---|---|
| 檔案 | 只掛載這位同事的 workspace、state、keys（唯讀：登入用的公鑰，R2.2.6 起也放 GPU 管理員的放入記錄），以及（選用）核准的資料（唯讀）、加裝的 Python 套件（唯讀，所有容器共用同一份）。不掛 docker.sock，也不掛 VM 的其他目錄。系統檔案唯讀（`read_only`）；可寫的只有掛載的目錄，和重新啟動就清空的 tmpfs | compose.yaml；check-containers.py 檢查 |
| 權限 | 所有程序（含 sshd）都以一般帳號執行。每位同事的 UID 不同（61001、61002…），VM 上沒有這些 UID 的帳號。容器不是 privileged，設了 `cap_drop: ALL` 和 `no-new-privileges`。映像裡沒有 setuid 程式。Python 套件屬於 root，容器裡改不了 | Dockerfile.base、Dockerfile、compose.yaml |
| 命名空間 | PID、IPC、UTS、cgroup、網路都不和 VM 共用；保留 Docker 預設的 seccomp、AppArmor 和 `/proc` 遮蔽 | compose.yaml；check-containers.py 檢查 |
| 連出 | 容器送出的封包只能是「回應」。主動發起的連線一律丟棄，不管目的地是網際網路、公司內網、GPU 伺服器、其他容器還是 VM 本身，TCP、UDP、ICMP 都一樣。DNS 指向不存在的位址；容器內關閉 IPv6；容器網段不做 NAT | firewall.sh、compose.yaml |
| 連入 | 只有 GPU 伺服器（172.31.251.1，也就是 tp-vm-proxy 轉進來的連線）能連進容器。VM 本身也不能主動送封包進容器，包括 VM 上的程式、VM 發出的廣播和 docker-proxy。SSH 埠只開在 VM 的 172.31.251.2 上 | firewall.sh、compose.yaml |
| 容器之間 | 互相連不到（`enable_icc: false`，防火牆也擋）。check-containers.py 確認 VM 的 `bridge-nf-call-iptables` 是 1，同一個橋接介面上的封包才會經過防火牆 | compose.yaml、firewall.sh、check-containers.py |
| 登入 | 只接受金鑰，只允許 `dev` 一個帳號。金鑰清單由 GPU 伺服器的管理員用 VM 上的腳本管理，唯讀掛載。禁止所有轉送（`DisableForwarding`）；Claude 端也不轉送 agent、X11 | sshd_config、entrypoint.sh、`claude-side/install-tp.py` |
| 開機與變更 | `restart: "no"`：開機時 Docker 不會自己啟動容器。`tp-gpu.service` 依序套用防火牆、啟動容器、檢查設定。之後每分鐘重新套用並檢查一次，任何一步失敗就停止容器 | systemd/、check-containers.py |
| 建置 | 共用映像在別台電腦建置後搬進 VM；每位同事的映像建置時不能上網，也不從任何 registry 下載；Python 只裝預先編譯好的套件 | Dockerfile.base、Dockerfile、compose.yaml |
| 加裝的 Python 套件 | 也在建置用的電腦打包（見「加裝的 Python 套件」），只用預先編譯好的套件，每個檔案核對 PyPI 給的 SHA-256，打包時不執行套件的程式。VM 只接受一般檔案和目錄，換上前確認是照 VM 上同一個共用映像打包的；解開後擁有者是 root，以唯讀掛在每個容器的 `/opt/tp-extra`，同事改不了，所以不能用它影響別人的容器。加裝的套件和映像裡的一樣，是在容器裡執行的第三方程式，加之前請同樣審核 | `gpu-side.py`、Dockerfile、compose.yaml；check-containers.py 檢查掛載 |
| 專案的套件環境（`tp env`） | 同事自己要的套件：在 Claude Code 伺服器下載、核對 SHA-256 後傳進這位同事的 `/workspace`，在容器裡以 `dev` 的身分核對、解開和安裝，只有這位同事的容器用得到。不提高權限，不改映像和 `/opt/tp-extra`；解開時去掉 setuid、setgid，拒絕寫到環境外面的路徑，不執行套件的安裝腳本。和映像裡的套件一樣，是在容器裡執行的第三方程式；容器的連出、連入限制照舊 | `claude-side/tp-env.py`、`claude-side/tp`（見「R2.3.4 客戶端設定」） |
| 指定資料夾、放入資料（R2.2.5 起，預設關閉） | 只在 VM 上多一個給 tpadmin 的入口，容器的設定和掛載都不變。開啟後，這位同事的 workspace 以 ID 對應掛載再掛一次到 `/srv/tp-gpu/export/user<編號>`（`nosymfollow,noexec,nosuid,nodev`），上層目錄只有 tpadmin 能進入。「放入資料」以 root 把 VM 上的資料夾複製到這位同事專案的 `data/`，暫存區 `/srv/tp-gpu/user<編號>/incoming` 只有 root 能進入。這兩處容器都看不到，也不能掛進容器。R2.2.6 起也可以在 GPU 伺服器用管理員自己的帳號一步放入（經平常登入 VM 的 SSH，不新增帳號、金鑰、連接埠或防火牆規則），並另外寫一份唯讀的放入記錄到這位同事原本就唯讀掛進容器的 `keys`，容器的設定不變。做法、限制和使用規則見「指定資料夾」 | `container/tp-gpu-export.py`、`systemd/tp-gpu-export@.service`、`gpu-side.py`；check-containers.py 檢查掛載 |
| 資源 | 每個容器有記憶體和程序數上限，紀錄檔會自動輪替 | compose.yaml |
| VM 的帳號 | 同事不需要 VM 的帳號。不要把任何人加進 VM 的 docker 群組（等同 VM 的 root） | — |
| 其他容器 | 不要在 VM 上用 `docker run` 啟動別的容器。Docker 預設網路 docker0 上的容器不在 `firewall.sh` 和 `check-containers.py` 的範圍內：它們一樣出不了 VM（GPU 伺服器的防火牆會擋），也連不到同事的容器，但連得到 VM 本身的服務 | — |

## 版本要求

以下是 2026-12-08 查到的資訊，之後請以各廠商的安全公告為準：

- **Ubuntu 的支援期限**：Switch 和 GPU 伺服器是 22.04，標準支援到 2027 年 5 月，之後要升級到 24.04 或改用 Ubuntu Pro（ESM）。VM 用 24.04，標準支援到 2029 年 5 月。
- **GPU 伺服器**：核心、QEMU、libvirt、OVMF 裝最新的安全更新，它們就是 VM 和 GPU 伺服器之間的界線。QEMU 更新後，VM 要重新啟動才會用到新版。
- **Switch、跳板機**：OpenSSH 裝最新的安全更新。`setup-relay.sh` 需要 OpenSSH 8.5 以上（22.04 是 8.9，24.04 是 9.6）。
  - **通道重試和自動封鎖（請一定要看）**：跳板機上每位同事的通道斷線後，每 10 秒重試一次。Switch 不接受某把通道金鑰時（例如先在 Switch 移除了同事，跳板機上還沒移除），這條通道會一直重試、一直登入失敗。所有通道都從跳板機的出口 IP 連過來，所以 Switch 上如果有 fail2ban 一類會封鎖來源 IP 的工具，或 OpenSSH 升級到 9.8 以上（9.8 起預設啟用 `PerSourcePenalties`，同一個來源認證失敗或連線異常太多次會被暫時拒絕），一條通道的失敗就可能讓**所有同事**都連不上。請把跳板機的出口 IP 排除：
    - fail2ban：加進 `ignoreip`。
    - OpenSSH 9.8 以上：在 sshd 的全域設定（不是 Match 區塊裡）加 `PerSourcePenaltyExemptList <跳板機的出口 IP>`。
    - 跳板機也一樣（同事都從 Claude Code 伺服器的 IP 連過來；用直連時還有 GPU 伺服器的出口 IP），由跳板機的管理員處理。
    - 移除同事時，跳板機的管理員先在跳板機移除，Switch 的管理員再在 Switch 移除（見 `手冊-跳板機.md`、`手冊-Switch伺服器.md` 的「移除同事」）。
- **VM 裡**：
  - **NVIDIA Container Toolkit**：1.17.8 以上。修正 CVE-2024-0132、CVE-2025-23266、CVE-2025-23267。
  - **runc**：1.2.8、1.3.3 或 1.4.0 以上，修正 CVE-2025-31133、CVE-2025-52565、CVE-2025-52881。runc 隨 containerd.io 套件安裝，用 `runc --version` 查看。
  - **Docker Engine 和 compose 外掛**：目前仍有安全更新的版本，至少 26.0.2。這份設定用到 compose 的 `cgroup`、`pull_policy`、`build.network`。
  - **Linux 核心、NVIDIA 驅動**：裝最新的安全更新。驅動支援的 CUDA 版本（`nvidia-smi` 右上角的 CUDA Version）不能低於映像和 PyTorch 用的版本，預設是 12.6。

## 手動做法（對照腳本的每一步）

用 `gpu-side.py` 設定時，不用照這裡做：操作步驟見 `手冊-GPU伺服器.md`、`手冊-Switch伺服器.md`。下面「Switch」到「開機與自動檢查」各節，是腳本每一步做的事，也是手動的做法；審核和排除問題時請對照。

- 腳本執行的指令和結果，記在每台機器的 `/var/log/tp-gpu-setup.log`；進度存在 `/var/lib/tp-gpu-setup/`。
- **同一台一次只執行一個設定腳本**：`gpu-side.py`、`claude-side.py` 一開始就用 `flock` 拿 `/run/tp-gpu-setup.lock`（`/run` 只有 root 能寫；`/run/lock` 誰都能建檔，別人可以先佔住）。拿不到時，列出拿著鎖的程式是誰在什麼時候執行的、在哪個終端機、現在在做什麼，說明怎麼處理（各台手冊的「另一個設定腳本正在執行」）；它正在執行 apt-get、dpkg、update-initramfs、update-grub 時，不讓你停止它。鎖由執行中的程式拿著，程式結束（包括被強制結束）或重新開機時自動放開，所以不要刪鎖檔。`install-tp.py` 不拿這個鎖：它只改執行的人自己家目錄裡的檔案。
- **安裝套件前等別的程式裝完**：Ubuntu 每天的自動更新（unattended-upgrades）等程式正在用 dpkg 時，腳本等它做完，最多 10 分鐘（`apt-get -o DPkg::Lock::Timeout=600`），畫面上有「另一個程式正在安裝或更新套件（PID …）」。
- **VM 上不要混用手動和腳本**：腳本依 `/srv/tp-gpu/users.json` 產生 `/srv/tp-gpu/build/compose.yaml`，手動加的 service 會被覆寫。跳板機也需要 VM 上的腳本產生的開通碼。
- R2.1.2 在各後端角色本機詢問 VPN 位址。下文的代號僅供對照，勿改發佈包。

## Switch

用腳本時，這一節是 Switch 的兩個步驟，以及選單的「登記同事」「送出測試連線」。手動設定時，把 `relay/setup-relay.sh` 複製到 Switch 上，在那個資料夾執行：

```sh
# 1. 建立轉送帳號 tp-relay：只能從跳板機的出口 IP 登入（多個用逗號分開），只能轉送到 GPU 伺服器的 2222–2299 埠
sudo sh setup-relay.sh setup --from <跳板機的出口 IP> GPU_VPN_IP:2222-2299
# 2. 印出 Switch 的 SSH 主機金鑰（Switch 碼裡的主機金鑰就是它）
sudo sh setup-relay.sh hostkey
# 3. 檢查設定是否都生效
sudo sh setup-relay.sh check
```

- `setup` 只改 tp-relay 這個帳號：設定寫在 `/etc/ssh/sshd_config.d/00-tp-relay.conf`（`Match User tp-relay`）。腳本會比對 root 和其他帳號在套用前後的 sshd 有效設定，有任何不同就還原，不重新載入 sshd。
- 檔名用 `00-` 開頭，是因為 sshd 每個設定項目以先讀到的為準，`sshd_config.d` 裡的檔案按檔名順序讀：別的檔案裡的 Match 區塊（例如 `Match Address`）排在前面的話，會蓋過 tp-relay 的限制。設定前請先看看有沒有別的 Match 區塊：`grep -rn '^[[:space:]]*Match' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/`。有的話不用改，`setup` 和 `check` 會用 tp-relay 實際的來源位址檢查限制有沒有生效，沒生效就還原並說明。
- tp-relay 每條連線只能試一把金鑰（`MaxAuthTries 1`）：OpenSSH 9.9 以前，同一條連線裡驗證失敗的金鑰，它的轉送限制可能被沿用到下一把。所以通道金鑰沒有登記時，跳板機的通道記錄裡是 `Too many authentication failures`，不是 `Permission denied`，這是預期的（跳板的腳本會解讀成「Switch 不接受這位同事的通道金鑰」）。
- tp-relay 不用 `AuthorizedKeysCommand`（雲主機常見的金鑰服務），只認 `setup-relay.sh` 管理的金鑰清單。sshd 的記錄裡可能會出現 `AuthorizedKeysCommand path is not absolute`，這是設定裡的 `AuthorizedKeysCommand none` 造成的，是預期的。
- sshd 有 `AllowUsers`、`AllowGroups` 這類設定時，腳本會提醒；請讓 tp-relay 可以登入。
- 雲端防火牆（安全群組）：SSH 埠（預設 22/tcp）只開放給跳板機的出口 IP，以及你們自己管理 Switch 用的位址。
- 把 Switch 的公開 IP、SSH 埠和主機金鑰，以及 GPU 伺服器的位址和容器埠的範圍交給跳板機的管理員（用腳本時就是 Switch 碼）。只交給跳板機的管理員，不要給同事，也不要貼進 Claude Code。

接著找出 SWITCH_IP，也就是 GPU 伺服器看到的 Switch 來源 IP。VPN 可能會轉換位址，所以要實際看。用腳本時，GPU 伺服器選「現在偵測」、Switch 選「送出測試連線」，做的就是下面兩件事：

```sh
# GPU 伺服器上：
sudo tcpdump -ni any -c 3 'tcp dst port 2222'
# 同時在 Switch 上（連不上沒關係，只是要讓 GPU 伺服器看到封包）：
nc -vz -w 5 GPU_VPN_IP 2222
```

tcpdump 印出的 `IP <位址>.<埠> > GPU_VPN_IP.2222` 裡，`<位址>` 就是 SWITCH_IP。如果這是 VPN 的共用位址，也就是其他 VPN 使用者連過來也是這個位址，請看「保證什麼、不保證什麼」的「來源 IP 檢查的限制」。

每位同事要登記一次。登記的是跳板機為這位同事產生的**通道金鑰**（不是同事自己的金鑰），讓它只能轉送到這位同事的容器埠。用腳本時，在選單選「登記同事」，貼上 VM 印出的開通碼，再把開通碼交給跳板機的管理員。手動的話，`<通道公開金鑰>` 請跳板機的管理員提供（在跳板上執行 `sudo ssh-keygen -y -f /etc/tp-tunnel/keys/<名稱>` 印出的一行）：

```sh
sudo sh setup-relay.sh add <名稱> GPU_VPN_IP:<埠> '<通道公開金鑰>'
sudo sh setup-relay.sh list              # 每把金鑰只能轉送到自己的埠
```

## GPU 伺服器：GPU 直通

用腳本時，這一節是 GPU 伺服器的「GPU 直通」和「確認 4090 已經由 vfio-pci 接管」兩步。手動的話，在 GPU 伺服器上執行。設定包放在任一個資料夾（例如 `~/gpu`），在那裡執行指令。

```sh
# 1. 查 4090 的 PCI 位址和 ID（以實際輸出為準；4090 D 是 10de:2685）
lspci -nn | grep -i nvidia
#   01:00.0 VGA compatible controller [0300]: NVIDIA Corporation AD102 [GeForce RTX 4090] [10de:2684]
#   01:00.1 Audio device [0403]: NVIDIA Corporation AD102 High Definition Audio Controller [10de:22ba]

# 2. 核心參數：開啟 IOMMU，開機時把 4090 的兩個功能交給 vfio-pci（AMD CPU 不用 intel_iommu=on）。
#    寫在獨立的檔案，不改 /etc/default/grub；要恢復原狀，刪掉這個檔案再執行 update-grub
sudo mkdir -p /etc/default/grub.d
sudo tee /etc/default/grub.d/90-tp-vfio.cfg >/dev/null <<'EOF'
GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT intel_iommu=on iommu=pt vfio-pci.ids=10de:22ba,10de:2684"
EOF
sudo update-grub
grep -c 'vfio-pci.ids=10de:22ba,10de:2684' /boot/grub/grub.cfg   # 不是 0。是 0 表示其他設定蓋掉了，請檢查 /etc/default/grub.d/

# 3. 確保 vfio-pci 比顯示和音效驅動先載入
sudo tee /etc/modprobe.d/tp-vfio.conf >/dev/null <<'EOF'
softdep nvidia pre: vfio-pci
softdep nouveau pre: vfio-pci
softdep snd_hda_intel pre: vfio-pci
EOF
for m in vfio vfio_iommu_type1 vfio_pci; do grep -qx "$m" /etc/initramfs-tools/modules || echo "$m" | sudo tee -a /etc/initramfs-tools/modules >/dev/null; done
sudo update-initramfs -u -k all
sudo reboot
```

重新開機後確認：

```sh
lspci -nnk -d 10de:                      # 兩個功能都是 Kernel driver in use: vfio-pci
for d in /sys/kernel/iommu_groups/*/devices/*; do g=${d%/devices/*}; echo "群組 ${g##*/}：$(lspci -nns ${d##*/})"; done | sort -V
```

- 4090 所在的 IOMMU 群組，只能有 4090 的兩個功能；同一群組裡有 PCIe 橋接器沒關係。有其他裝置（例如網卡、磁碟控制器）時，它們會一起被 VM 控制，請把 4090 換到別的插槽。
- 不要用 ACS override 這類修補強制拆開群組，它會讓 IOMMU 的隔離失效。
- GPU 伺服器原本有裝 NVIDIA 驅動也沒關係：vfio-pci 先接管，驅動就不會用到這張卡。

### 4090 是開機顯示卡

腳本發現 4090 是開機時的顯示卡（`/sys/bus/pci/devices/<位址>/boot_vga` 是 1）時會提醒。這時 GPU 伺服器開機的畫面（韌體和核心的 framebuffer）會佔住 4090 的一段記憶體，vfio-pci 接管以後，VM 可能用不了這張卡：VM 裡的驅動載入失敗，或 GPU 伺服器的 `dmesg` 出現 `vfio-pci … BAR … can't reserve`。

1. **先改 BIOS（建議）**：把開機顯示改成主機板內建的顯示或 BMC（選項名稱通常是 Primary Display、Initiate Graphic Adapter 之類）。沒有內建顯示的話，可以考慮另外插一張便宜的顯示卡當開機顯示。
2. **改不了 BIOS 時**：設定好直通、重新開機後，在 GPU 伺服器上執行 `sudo dmesg | grep -i 'BAR.*reserv'`。
   - 沒有輸出：先照常建立 VM，VM 裡 `nvidia-smi` 看得到 4090 就沒問題。
   - 有輸出，核心是 Ubuntu 22.04 原本的 5.15（`uname -r` 查看）：在 `/etc/default/grub.d/90-tp-vfio.cfg` 那一行的參數後面加上 `initcall_blacklist=sysfb_init`，執行 `sudo update-grub`，再重新開機。核心就不會建立開機畫面的 framebuffer，代價是開機過程中主機螢幕沒有畫面，請用 BMC 或 SSH 操作。
   - 較新的核心（例如 6.8 的 HWE 核心）：vfio-pci 接管顯示卡時，通常會自己移除佔住它的開機 framebuffer，多半不用加參數；還是出現上面的訊息時，一樣加 `initcall_blacklist=sysfb_init`。
3. 改完以後，`sudo dmesg | grep -i 'BAR.*reserv'` 沒有輸出、VM 裡 `nvidia-smi` 看得到 4090，就完成了。VM 裡的驅動還是載入失敗時，請回到第 1 項。

這一節沒有實測過，實際情況和主機板、韌體有關。

## GPU 伺服器：VM 和防火牆

用腳本時，這一節是 GPU 伺服器其餘的步驟：隔離網路、SWITCH_IP、防火牆和 hook、保留給 VM 的 CPU 和記憶體、映像、建立 VM。

### 1. 安裝套件、建立隔離網路

```sh
sudo apt install qemu-system-x86 libvirt-daemon-system virtinst ovmf cloud-image-utils ubuntu-cloudimage-keyring nftables tcpdump
# 停用 libvirt 預設的 NAT 網路 default，免得 VM 不小心接上去。
# 先確認沒有別的 VM 接在上面（有輸出的話不要停用；腳本這時也不動它，tp-vm-check.py 會確保 tp-gpu-vm 不接它）
for d in $(sudo virsh list --all --name); do sudo virsh dumpxml "$d" | grep -q "network='default'" && echo "$d 接在 default"; done
sudo virsh net-destroy default; sudo virsh net-autostart --disable default
# 要恢復：sudo virsh net-autostart default && sudo virsh net-start default
# tp-gpu-vm 專用的隔離網路 tp-vm：只有 172.31.251.1（GPU 伺服器）和 .2（VM），不轉送、不做 NAT、沒有 DHCP 和 DNS
sudo virsh net-define host/tp-vm-network.xml
sudo virsh net-autostart tp-vm
sudo virsh net-start tp-vm
ip -br addr show tpvm0                   # 172.31.251.1/30
```

### 2. 防火牆、設定檢查、hook（要在建立 VM 之前）

```sh
# 先確認 2222–2299 埠沒有別的程式在用（應該沒有輸出）：防火牆會讓這些埠只接受 Switch 連進來
sudo ss -Hltnp '( sport >= :2222 and sport <= :2299 )'

# 檔案放到 /srv/tp-vm，只有 root 能修改（libvirt 和 systemd 以 root 執行它們；tp-vm-check.py 會檢查）
sudo install -d -o root -g root -m 755 /srv/tp-vm
sudo install -o root -g root -m 644 host/vm-firewall.sh host/tp-vm-check.py /srv/tp-vm/

# 防火牆設定：SWITCH_IP 是「Switch」最後找到的位址；從頭就不使用 Switch 時寫 SWITCH_IP=none
sudo tee /etc/default/tp-vm-firewall >/dev/null <<'EOF'
SWITCH_IP=10.x.x.x
PORTS=2222-2299
EOF
sudo sh /srv/tp-vm/vm-firewall.sh print     # 只印出會套用的規則，不做任何修改
sudo sh /srv/tp-vm/vm-firewall.sh           # 套用

# libvirt hook：VM 每次啟動前，先套用防火牆、檢查設定
sudo install -d -o root -g root -m 755 /etc/libvirt/hooks /etc/libvirt/hooks/qemu.d
sudo install -o root -g root -m 755 host/tp-gpu-vm /etc/libvirt/hooks/qemu.d/
sudo systemctl restart libvirtd             # 第一次放 hook 後要重新啟動，libvirt 才會用它

# 每分鐘的檢查，以及轉送埠的 systemd 檔（不使用 Switch 時不裝 tp-vm-proxy@ 那兩個）
sudo install -o root -g root -m 644 host/systemd/tp-vm-guard.service host/systemd/tp-vm-guard.timer \
  'host/systemd/tp-vm-proxy@.service' 'host/systemd/tp-vm-proxy@.socket' /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tp-vm-guard.timer
```

### 3. 保留給 VM 的 CPU 和記憶體（要在建立 VM 之前）

用腳本時是「保留給 VM 的 GPU、CPU、記憶體」這一步；為什麼這樣分、怎麼確認、沒辦法保證的部分，見 `手冊-GPU伺服器.md` 的同名一節。手動的話（下面的例子：32 個執行緒、16 顆核心，CPU n 和 n+16 是同一顆核心；VM 分 8 顆核心、16 個 vCPU、64 GB）：

```sh
# 條件：大分頁是 2 MB，cgroup v2 有 cpuset 和 hugetlb（Ubuntu 22.04 預設都有）
grep Hugepagesize /proc/meminfo                # Hugepagesize:       2048 kB
cat /sys/fs/cgroup/cgroup.controllers          # 要有 cpuset 和 hugetlb

# 分 CPU：一次分一整顆核心，同一顆核心的執行緒一起分給 VM 或一起留給 GPU 伺服器；GPU 伺服器至少留 2 個 CPU
lscpu -e=CPU,CORE                              # CORE 相同的 CPU 是同一顆核心的執行緒

# 保留的設定：libvirt hook 和 tp-vm-guard 照這個檔案檢查。GPU 是直通的 PCI 位址，HUGEPAGES 是 VM 的記憶體（GB）× 512
sudo tee /etc/default/tp-vm-reserve >/dev/null <<'EOF'
GPU=0000:01:00.0,0000:01:00.1
VM_CPUS=8-15,24-31
HOST_CPUS=0-7,16-23
HUGEPAGES=32768
EOF

# 記憶體：開機時保留大分頁，現在也配置
echo 'vm.nr_hugepages = 32768' | sudo tee /etc/sysctl.d/90-tp-hugepages.conf
sudo sysctl -w vm.nr_hugepages=32768
grep HugePages_Total /proc/meminfo             # 不到 32768：sudo sysctl -w vm.compact_memory=1 再設一次；還是不夠就重新開機

# GPU 伺服器上的程式只能用 HOST_CPUS（寫在 /etc/systemd/system.control/，重新開機後也有效）
for s in system.slice user.slice init.scope; do sudo systemctl set-property $s AllowedCPUs=0-7,16-23; done
cat /sys/fs/cgroup/{system.slice,user.slice,init.scope}/cpuset.cpus.effective   # 都是 0-7,16-23

# GPU 伺服器上的程式不能用大分頁：systemd 沒有這個設定項目，由 tp-vm-check.py 把 hugetlb 的上限設成 0
# （VM 啟動前的 hook 和每分鐘的 tp-vm-guard 都會設，重新開機後也會補上）。現在先跑一次：
sudo python3 -I /srv/tp-vm/tp-vm-check.py guard
cat /sys/fs/cgroup/{system.slice,user.slice,init.scope}/hugetlb.2MB.max         # 都是 0
```

建立 VM 時用 `--vcpus 16,cpuset=8-15,24-31 --memorybacking hugepages=on`（見下一步）。**VM 已經建立的話**（例如從上一版升級），`sudo virsh edit tp-gpu-vm` 改成下面這樣，再拿掉 `<cputune>` 裡的 `vcpupin`、`emulatorpin`、`iothreadpin` 和 `<vcpus>`；`<cpu>` 裡有 `<topology>` 的話，各項乘起來要等於 vCPU 數。要關機再開機才生效（`sudo virsh shutdown tp-gpu-vm`，關了以後 `sudo virsh start tp-gpu-vm`；在 VM 裡 reboot 不算）：

```xml
<memory unit='KiB'>67108864</memory>
<currentMemory unit='KiB'>67108864</currentMemory>
<vcpu placement='static' cpuset='8-15,24-31'>16</vcpu>
<memoryBacking>
  <hugepages/>
</memoryBacking>
```

**這台其他的 VM**：只能用 `HOST_CPUS`、不能用大分頁、不能直通保留的 GPU（或和它同一個 IOMMU 群組的裝置），不然 hook 不讓它啟動。先檢查：`sudo virsh dumpxml --inactive <名稱> | python3 -I /srv/tp-vm/tp-vm-check.py other -`。限制 CPU：`sudo virt-xml <名稱> --edit --vcpus cpuset=0-7,16-23`；執行中的再用 `sudo virsh vcpupin <名稱> <第幾個 vCPU> 0-7,16-23 --live`、`sudo virsh emulatorpin <名稱> 0-7,16-23 --live` 馬上改（有 I/O 執行緒的也用 `virsh iothreadpin`）。大分頁、直通的裝置用 `sudo virsh edit <名稱>` 拿掉。腳本改過的 VM，原來的 `cpuset` 記在 `/var/lib/tp-gpu-setup/gpu.json` 的 `other_vms`，移除時改回去。

### 4. 建立 VM

```sh
# Ubuntu 24.04 的 cloud image，先驗證簽章和雜湊值
cd /var/lib/libvirt/images
sudo wget -q https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img \
  https://cloud-images.ubuntu.com/noble/current/SHA256SUMS \
  https://cloud-images.ubuntu.com/noble/current/SHA256SUMS.gpg
gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS   # Good signature
sha256sum --ignore-missing -c SHA256SUMS                    # noble-server-cloudimg-amd64.img: OK
sudo qemu-img convert -O qcow2 noble-server-cloudimg-amd64.img tp-gpu-vm.qcow2
sudo qemu-img resize tp-gpu-vm.qcow2 500G                   # 依需要調整

# cloud-init：先把 user-data.yaml 裡的 ssh-ed25519 AAAA_REPLACE_WITH_IT_ADMIN_PUBLIC_KEY it-admin 換成你登入 VM 用的公開金鑰
cd ~/tp-gpu-kit/host/cloud-init
nano user-data.yaml
sudo cloud-localds --network-config=network-config.yaml /var/lib/libvirt/images/tp-gpu-vm-seed.iso user-data.yaml meta-data.yaml

# 建立並啟動 VM。PCI 位址換成上一節查到的（01:00.0 → pci_0000_01_00_0）；記憶體、CPU 照上一步保留的。
# hugepages=on：記憶體用保留的大分頁。discard=unmap：VM 裡刪掉的檔案會還給 GPU 伺服器的磁碟
# --os-variant 只影響預設的虛擬硬體；22.04 的 osinfo-db 不一定認得 24.04，用 20.04 即可
sudo virt-install \
  --name tp-gpu-vm \
  --memory 65536 --vcpus 16,cpuset=8-15,24-31 --memorybacking hugepages=on --cpu host-passthrough \
  --machine q35 --boot uefi \
  --os-variant ubuntu20.04 \
  --import \
  --disk path=/var/lib/libvirt/images/tp-gpu-vm.qcow2,format=qcow2,bus=virtio,discard=unmap \
  --disk path=/var/lib/libvirt/images/tp-gpu-vm-seed.iso,device=cdrom \
  --network network=tp-vm,model=virtio \
  --hostdev pci_0000_01_00_0 --hostdev pci_0000_01_00_1 \
  --memballoon none \
  --graphics none --console pty,target_type=serial \
  --noautoconsole
sudo virsh autostart tp-gpu-vm

# 再檢查一次（hook 在啟動前已經檢查過）
sudo virsh dumpxml --inactive tp-gpu-vm | python3 -I /srv/tp-vm/tp-vm-check.py check -   # 沒有發現問題。
sudo python3 -I /srv/tp-vm/tp-vm-check.py guard     # tp-gpu-vm（running）：設定、tp-vm 網路、tpvm0 都符合。
```

GPU 伺服器關機時，要先正常關閉 VM。直通 GPU 的 VM 不能「暫停並保存狀態」，這是 libvirt-guests 預設的做法。這個設定是整台 GPU 伺服器共用的：這台的其他 VM 關機時也會改成正常關閉。

```sh
sudoedit /etc/default/libvirt-guests      # 設定 ON_SHUTDOWN=shutdown、SHUTDOWN_TIMEOUT=120
```

第一次登入 VM。等一兩分鐘讓 cloud-init 跑完，再從 GPU 伺服器登入：

```sh
ssh tpadmin@172.31.251.2
cloud-init status --wait                  # status: done
lspci -nn | grep -i nvidia                # 看得到 4090（還沒裝驅動）
```

登入 VM 用的私鑰不想放在 GPU 伺服器上時，可以在自己的電腦執行 `ssh -J <你在 GPU 伺服器的帳號>@GPU_VPN_IP tpadmin@172.31.251.2`。用直連時改成 `ssh tp-gpu-vm`（設定見 `手冊-GPU伺服器.md` 的「管理員從自己的電腦登入這台和 VM」）。

### 5. 轉送埠

經 Switch 時才需要；從頭就選直連的 GPU 伺服器沒有這一步。

每位同事一個埠（user1 是 2222）。一次把 2222–2299 全部開好，之後新增同事就不用再動 GPU 伺服器。沒有容器的埠，連線會被 VM 拒絕。

```sh
# R2.1.2 由 GPU 角色安裝程式在本機渲染 @TP_VPN_ADDR@，禁止直接安裝範本。
sudo systemctl enable --now $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299)
# GPU 伺服器有啟用 ufw 時，放行 Switch 連到這些埠
sudo ufw allow proto tcp from <SWITCH_IP> to GPU_VPN_IP port 2222:2299
```

### 6. 直連（選用，R2.3.0 起）

用腳本設定（操作見 `手冊-GPU伺服器.md`、`手冊-跳板機.md` 的「直連」）。設定檔裡的埠很多、兩台要一致，手動寫容易出錯，所以這裡只列出腳本寫了什麼，供核對。

| 在哪台 | 檔案或服務 | 內容 |
|---|---|---|
| GPU 伺服器 | `/etc/tp-direct/users.key`、`admin.key` | 兩把私鑰（`0600`，擁有者 tp-direct），只在這台產生和使用 |
| GPU 伺服器 | `/etc/tp-direct/users.conf`、`admin.conf` | 跳板機的位址、連線選項、`RemoteForward`（同事用 78 行，管理用 1 行） |
| GPU 伺服器 | `/etc/tp-direct/known_hosts` | 跳板機的主機金鑰，來自直連碼 |
| GPU 伺服器 | `/etc/systemd/system/tp-direct@.service` | 兩個實例 `users`、`admin`，開機時啟動 |
| GPU 伺服器 | `/srv/tp-vm/tp-direct-change.py`、`/etc/systemd/system/tp-direct-change.service` | 換設定、連不上時換回來（R2.3.2 起，第一次改設定時才裝上；見下面） |
| 跳板機 | `/etc/ssh/sshd_config.d/00-tp-direct.conf` | `Match User tp-direct` 的限制 |
| 跳板機 | `/etc/ssh/tp-direct/authorized_keys` | 兩把公開金鑰，各自的 `from=` 和 `permitlisten=` |
| 跳板機 | `/etc/systemd/system/tp-entry@.socket`、`tp-entry@.service`、`/etc/tp-entry/<入口埠>.env` | 走直連的同事的入口，每位一個 |

第一次設定就選直連時（R2.3.1 起），每台和經 Switch 時差在哪裡：

| 在哪台 | 差別 |
|---|---|
| 跳板機 | 轉送帳號 tp-relay、`00-tp-claude-source.conf` 都相同。沒有通道服務 `tp-tunnel@`，`/etc/tp-tunnel` 裡沒有 Switch 的位址和主機金鑰，`users/` 是空的，只有 `keys/` 有東西：每位同事的通道金鑰照樣產生，因為申請碼、開通碼的格式裡有它，但沒有拿來連線。進度紀錄 `jump.json` 沒有 `switch`，和停用 Switch 以後相同 |
| GPU 伺服器 | 不問 VPN 位址，不找 Switch 的來源 IP，不裝轉送埠 `tp-vm-proxy@`，不加 ufw 的規則；`/etc/default/tp-vm-firewall` 寫 `SWITCH_IP=none`，2222–2299 不接受任何連線。VM、hook、每分鐘的檢查都相同。`gpu.json` 裡是 `switch_off`，沒有 `vpn_server` |
| VM | 不問 VPN 位址。容器、防火牆、代碼的格式都相同。`vm.json` 裡是 `switch_off` |
| Claude 伺服器 | 完全相同：設定碼裡只有跳板機的位址 |

已經部署好的 GPU 伺服器加上直連時，只多出上面第一張表裡 GPU 伺服器的那幾項（換設定用的兩個檔案除外）和帳號 tp-direct。腳本不執行任何會改網路介面、路由、VPN（例如 WireGuard）、VM 或容器的指令。

核對：

```sh
# GPU 伺服器：兩條都是 active 才是連上了（ssh 在每個埠都開好以後才轉到背景）。原因看 journalctl
systemctl is-active tp-direct@users tp-direct@admin
sudo journalctl -u 'tp-direct@*' -n 50
# GPU 伺服器：每一條實際連著的位址（ssh 只在啟動時讀設定檔，設定檔裡寫的不一定是現在連著的）。跳板機的 IP 和埠那一行；
# 172.31.251.2 和 127.0.0.1 的是從跳板機轉送進來的
for k in users admin; do sudo ss -Htnp state established | grep "pid=$(systemctl show -p MainPID --value tp-direct@$k),"; done
# 跳板機：tp-direct 從 GPU 伺服器的出口 IP 登入時的有效設定；直連的埠只在 127.0.0.1
sudo sshd -T -C user=tp-direct,host=x,addr=<GPU 伺服器的出口 IP> | grep -iE 'permit|forward|maxsessions|forcecommand|authorizedkeysfile'
sudo ss -ltnH 'sport >= :26022 and sport <= :26299' | awk '{print $4}'     # 78 個同事用的埠和 26022，都是 127.0.0.1
```

#### 改設定和自動換回來（R2.3.2 起）

改已經有的直連（貼上另一個直連碼、換金鑰、選 6 時 `tp-direct@.service` 有改）分成兩半：

- `gpu-side.py` 只準備：把新的設定寫進 `/etc/tp-direct/request`（先寫在旁邊，全部寫進磁碟後一次改名），再啟動 `tp-direct-change.service`。在那之前停掉，什麼都不會發生；服務啟動不了，或一分鐘還沒有接手，就收回並說明沒有變更。之後它只印進度。
- `tp-direct-change.py` 做完其他的每一步。它是獨立的系統服務，不在管理員的登入工作階段裡；自己被停掉時 5 秒後再啟動，重新開機後也會啟動，照 `/etc/tp-direct/change.json` 記下的階段接著做。

| 階段 | 做什麼 | 接下來 |
|---|---|---|
| `try` | 記下原來哪幾條連著（剛好在重新連線時最多等 60 秒）。用臨時的 `tp-direct-try@` 登入新的位址，兩把金鑰各一次，不開埠；明確被拒絕就不再試。只換金鑰時不登入（跳板機還不收新的），只確認換得了：原來的設定檔都在、內容也對（見下面「原來的設定要完整才換」）、systemd 會照做、讀得到兩條連線的狀態 | 都登入得了 → `new`；換金鑰、換得了 → `wait`；不行 → 結束，沒有變更 |
| `new` | 換同事用的，連上後換管理用的；每條最多等 60 秒，最後兩條一起維持 20 秒 | 成功 → `keep`；失敗、中途停掉或重新開機 → `old` |
| `old` | 換回原來的設定、重新連線，最多等 90 秒，連上後維持 10 秒 | 兩條都重新啟動過、原來連著的都連回來 → 結束；沒有 → 說明恢復失敗，到 `wait` |
| `wait` | 兩組輪流試，每組 60 秒（被拒絕時 20 秒），直到有一組連上。只連上一條時不動它，另一條照樣重試：只要它還連著，就一直停在這一組，重新開機以後也是。維持不到 20 秒就斷的不算連上；一直這樣的話，5 分鐘後也換另一組 | 新的連上 → `keep`；原來的連上 → 結束 |
| `keep` | 把新的設定、`known_hosts` 和私鑰改成正式的檔案，刪掉準備用的 | 結束 |

- **怎樣算換過了**（R2.3.3 起）：一條連線換成另一組設定有三步，分開記在 `change.json`，停在哪一步都接得下去。設定檔的內容對、服務是 `active`，都不表示換過了：可能還是原來那一次執行，用的是換以前的設定。
  1. 設定檔換好了：`at` 記下每一條的設定檔現在是哪一組。
  2. systemd 接受了重新啟動的要求：`todo` 裡這一條的 `step` 從 `ready` 變成 `asked`。
  3. 服務用這個設定檔啟動過了：看到這一條的 `InvocationID` 和換設定檔時的（`run`）不同，才從 `todo` 刪掉。

  還在 `todo` 裡的，不管要求失敗、逾時還是沒有下文，都每 5 秒再要求一次；不在裡面的不動，所以已經換好的那一條不會跟著中斷。還有一條在 `todo` 裡，就不會說換好了或恢復了。換到一半又換回來、而它其實一直沒有重新啟動過的話，用的本來就是原來的設定，也不會重新啟動它。R2.3.2 留下的 `change.json` 沒有這些記錄：接手時把要求過、之後卻沒有再連上過的那一條再重新啟動一次。選 6 換上新的 `tp-direct-change.py` 時，還沒有結果的變更馬上由新的程式接著做，換到一半的會先換回原來的設定。

  開始換的時候也不假設連著的就是設定檔裡的那一台：`gpu-side.py` 用 `ss` 看兩條連線實際連著的位址，不同的連同是哪一次執行記進 `apart`。這種連線換過去又換回來時一定重新啟動；沒有動到的就讓它連著，結果裡也說它「沒有動過」，不說它連回原來的了。
- **怎樣算連上**：ssh 登入成功、每一個 `RemoteForward` 都開好以後服務才是 `active`（`ExitOnForwardFailure yes`、`Type=forking`），再維持上面的時間。從 GPU 伺服器只看得到這裡；埠後面的容器通不通，由跳板機選「檢查」確認。
- **不會兩邊都沒有**：原來的設定檔、單元檔複製到 `/etc/tp-direct/old`，私鑰和 `known_hosts` 在 `keep` 以前不動。設定檔一次整個換掉並寫進磁碟；不管停在哪一步，正在用的設定檔指到的主機金鑰和私鑰都是完整的一組。連線只會重新啟動，不會只是停掉。換的時候 `IPAddressAllow` 同時有新舊兩個位址。
- **換金鑰**：新的是 `users.key.new`、`admin.key.new`。先在 `try` 確認換得了，到 `wait` 以後 `gpu-side.py` 才印出新的直連金鑰碼（R2.3.3 起）：對方貼上以後原來的金鑰就沒有用了，全靠這個服務換過去；它沒有接手或換不了的話，新的金鑰刪掉、不印。在 `wait` 先用原來的；跳板機改收新的、原來的連不上時才輪到新的。兩條都用新的連上、還在維持 20 秒的時候，不接受另一個直連碼。
- **限制**：這個服務寫得了的只有 `/etc/tp-direct` 和 `/etc/systemd/system`，沒有改網路設定的權限（`CapabilityBoundingSet` 沒有 `CAP_NET_ADMIN`），只執行 `systemctl` 和 `journalctl`，只碰 `tp-direct@`、`tp-direct-try@`。
- **原來的設定要完整才換**（R2.3.3 起；R2.3.4 起內容也要對得上）：換不回來的話就不換。`gpu-side.py` 把這台分成三種（`direct_check()`）：

  | 狀態 | 怎樣算 | 貼上直連碼時 |
  |---|---|---|
  | 第一次設定 | 檔案不齊全，而且沒有設定過的跡象。只產生過金鑰、停在第一次寫檔案的時候都算 | 直接寫入、啟動 |
  | 完整 | `known_hosts`、`users.conf`、`admin.conf`、`tp-direct@.service` 都在，內容完整，`ssh -G` 讀得懂，每一項都對得上（R2.3.4 起，見下）；兩把私鑰都讀得出來，也各是自己那一條的（R2.3.4 起，見下）；照擁有者和權限，帳號 `tp-direct` 都讀得到，私鑰別人讀不到 | 上面的步驟 |
  | 設定過，但是不完整或不對 | 不符合上面任何一項，但是有任何一樣設定過的跡象：`gpu.json` 記下的直連碼、`last.json`、還沒有結果的變更、服務設成開機時啟動，或有一條正連著 | 先補回來才換；不補就不換，連著的不動 |

  **對得上**（R2.3.4 起，`direct_right()`、`direct_wrong()`）看的是 `ssh -G` 印出來的，也就是 ssh 自己讀到的，不是檔案的文字，所以大小寫、引號、寫法不同沒有關係：

  - `IdentityFile` 只有一把，是 `/etc/tp-direct/<users 或 admin>.key`；
  - `UserKnownHostsFile` 是 `/etc/tp-direct/known_hosts`，`GlobalKnownHostsFile` 是 `/dev/null`，`HostKeyAlias` 是 `tp-jump`，`StrictHostKeyChecking` 是 `yes`；
  - `HostName`、`Port`、`User` 是同一台跳板機，`IPAddressAllow` 也准連到那裡，`ExecStart` 用的是這兩個設定檔；
  - 每一個 `RemoteForward`：在跳板機開哪個埠、轉到哪裡，順序和數量都相同，`ExitOnForwardFailure` 是 `yes`。管理用的那一個轉到這台 sshd 的哪一個埠都對；sshd 的設定寫錯、看不出來時不比；
  - `known_hosts` 只有一把主機金鑰，名稱是 `tp-jump`。

  這台記下的直連碼就是這一台的（有一個設定檔寫的是它，或連著的都是它），每一項都要和它一樣，包括主機金鑰。沒有記下（正常設定過的都會記下），或記下的是更早的另一台時，只看兩條連線彼此、和其他檔案對不對得上；這時整組都一致卻是錯的，例如 `known_hosts` 換成另一把格式正確的金鑰，看不出來，斷線或換不成要換回來時才會發現。沒有列的選項不看，例如自己加的 `ProxyCommand`：說它不對、照直連碼補回去的話，反而會拿掉連線需要的東西。有新的金鑰在等時，設定檔指到 `wait` 裡的 `known_hosts` 和 `<users 或 admin>.key.new` 也對。

  **私鑰檔裡是哪一條的金鑰**（R2.3.4 起，`direct_pub()`）：看金鑰的註解，產生時寫的是 `tp-direct:users` 或 `tp-direct:admin`。兩個檔案放反了，或 `admin.key` 裡其實是同事用的金鑰時，登入得了，所以 `try` 看不出來；但是跳板機不准它開另一條的埠（`permitlisten`），斷線以後就連不回來。這和私鑰不見了一樣：不能換跳板機，要換一組新的金鑰。放回來的是這一條以前用過、跳板機已經不收的舊金鑰時，註解沒有錯，看不出來。

  設定檔不對的列出是哪一項、應該是什麼，和缺檔案一樣，先補回來才能換。同一份內容寫進 `change.json` 的 `check`，`tp-direct-change.py` 開始換以前再比一次（`astray()`），只看換以前連著的那幾條；不同就結束，沒有變更。R2.3.3 以前留下、還沒有結果的變更沒有這一項，照原來的做法接著做。

  **主機金鑰不同時不猜**（`direct_other_key()`）：先用 `ssh-keyscan` 看跳板機現在用的是不是記下的那一把。是的話才照記下的補；不是，或連不到它而檔案寫的是別的一把時，不補，說出兩邊的指紋，請管理員核對。它只決定要不要照記下的補，看到的金鑰不會寫進任何檔案。

  補設定檔時先核對：直連碼要和還在的設定檔、`known_hosts`、服務，以及兩條連線實際連著的位址都對得上，才照它寫入有問題的那幾個；有問題的那幾個本來就不對，不拿來比。只是擁有者、權限不對的，改回來就好，不用直連碼。都不重新啟動；`tp-direct@.service` 不見過的話另外執行 `systemctl start`，對連著的沒有影響，只啟動這段時間斷掉、systemd 不再重試的。換金鑰和選 6 也先經過同樣的檢查：不完整或不對時不換金鑰、不換直連的服務；`tp-direct@.service` 不見了又補不回來、還有連線連著時，選 6 整個停下來，因為換其他檔案時的 `daemon-reload` 會讓連著的斷線以後不再重試。`tp-direct-change.py` 開始換以前自己也再核對一次原來的檔案。
- 結果在 `/etc/tp-direct/last.json`，下次執行 `gpu-side.py` 時印出來。過程：`sudo journalctl -u tp-direct-change`。換好或換回來以後磁碟才滿、只差結果寫不下來的話，`gpu-side.py` 會說沒有留下結果，連線不受影響。換到一半就滿了的話，每一步都要先記進 `change.json` 才做，所以要等有空間才會接著換好或換回來：在那之前服務每 5 秒再試一次，連線停在那時的樣子：可能只有一條連著，也可能兩條連著不同的跳板機。換以前先看 `df -h /`。

### 7. 移除同事：跳板機怎麼確認（R2.3.5 起）

跳板機的選單 3 做的事（`claude-side.py` 的 `jp_remove()`、`user_off()`）。撤銷授權和中斷連線是兩件事：sshd 只在登入時看金鑰清單，刪掉金鑰不會中斷已經登入的連線；關掉入口會中斷經過它的連線，但不會結束那條登入本身，例如同事自己開的 `ssh -N -L`。所以分開做、分開確認，前一件失敗，後面的照做：

| 順序 | 做什麼 | 怎樣才算確認 |
|---|---|---|
| 0 | 先在 `jump.json` 他的記錄寫上 `removing`（開始時間、金鑰、入口埠、原因），`fsync` 到磁碟。寫不下就停下來，什麼都還沒做 | |
| 1 授權 | `setup-relay.sh remove`，再 `fsync` 金鑰清單 | 直接讀清單的每一行：沒有 `tp:<名稱>`，也沒有他的任何一把金鑰。手動加的行、登記成別的名稱、後面有註記的也算有，說出是第幾行；`sshd -T` 說 tp-relay 從 Claude 伺服器登入時只認這份清單 |
| 2 入口 | `systemctl stop` socket 和 service，`systemctl disable` socket | 每一個都看兩件事：指令的結束碼，和 `systemctl show` 的實際狀態（`LoadState`、`ActiveState`、`MainPID`、`TasksCurrent`、`ControlGroup`、`UnitFileState`）。查不到，或回答少了一項，都不算停了（R2.3.6）。最後真的連一次入口，要被拒絕 |
| 3 連線 | 結束他的登入：先 TERM，5 秒後還在才 KILL | `ps`、`ss` 裡沒有他的登入，也沒有任何連線接著他的入口。它們執行失敗，或有一行看不懂，都是不知道，不當成沒有。第 2 步前後各做一次：入口還開著時，從轉送到哪個埠也認得出是誰的 |
| 4 設定 | 前三項都確認了才做：刪 `/etc/tp-entry/<埠>.env`、通道金鑰和 `jump.json` 裡的記錄 | 檔案不在了 |

- **`systemctl stop` 回報成功不等於停了**：程式不理停止的信號、systemd 等到逾時以後，結束碼還是 0，單元記成 `failed`、`MainPID` 是 0，程式卻還在，而且拿著入口的 socket 繼續收連線。所以另外看單元裡還有沒有程式（`TasksCurrent`、`ControlGroup`）和那個埠收不收連線。
- **回答少了一項，是不知道，不是沒有**（R2.3.6，`unit_state()`）：有一項說還在，就是還在執行。說停了，要每一項都回答了才算：`ActiveState` 是 `inactive` 或 `failed`，`MainPID` 是 0，`TasksCurrent` 是 0，或是 `[not set]`（沒有在計數）而且 `ControlGroup` 是空的。少了一項或看不懂，就說「查不到 … 完整的狀態，不能確認」，標成移除未完成。沒有自己的程式的，不要求 `MainPID`、`TasksCurrent`、`ControlGroup`：socket（轉送的程式在它的 service 裡；真的 systemd 本來就不回答它的 `MainPID`），和 systemd 說沒有這個單元（`LoadState=not-found`）、也沒有在執行（`ActiveState=inactive`）的，例如只走直連時的 `tp-tunnel@<名稱>`。它們回答了還有程式的話照樣算還在，例如單元檔刪掉了、程式還留著。
- **認出是誰的登入**：所有同事都登入成 `tp-relay`，所以不能只看帳號。先看金鑰：sshd 登入成功時在 journal 記下金鑰的指紋，記錄的程式（`_PID`，root 執行的那一個）和來源的位址、埠都要對得上，才算是這條登入的。是別人登記的金鑰就一定不動。金鑰剛被接受、PAM 還沒有開好工作階段的登入也算：這時還沒有以 `tp-relay` 執行的程式，只有 root 執行的 `sshd: tp-relay [priv]`，平常不到一秒，慢的時候有好幾秒；漏掉的話，它會在移除以後才登入完、一直連著。沒有記錄，或用的是現在沒有登記給任何人的金鑰（以前換掉或撤銷的）時，才看它轉送到誰的入口；還是看不出來的不結束，列出 PID，也不說連線都中斷了。連上來卻還沒有驗證身分的，只等撤銷以前就在的（比對程式開始的時間和金鑰清單修改的時間）：之後才來的，用撤銷了的金鑰進不來；不這樣分的話，誰一直連上來又不登入，移除就永遠做不完。
- **沒有做完時**：`removing` 留著，`granted()` 不算他，所以重新啟動入口、換 Switch 碼、換路線都不會把他的入口又開起來；`jp_grant()` 不把他的入口埠給別人（清單裡還有別的金鑰連得到那個埠時也不給）；換金鑰（`jp_register()`）也要等舊的都確認撤銷了才登記新的；授權還沒有撤銷時不能改 Claude 伺服器的 IP（`revoked_first()`），因為 `relay_setup()` 會替清單上的每一把金鑰重新登記。再選一次「移除同事」從頭核對一遍，已經做到的不重做。
- **入口的設定檔最後才刪**：它寫著這個入口是誰的。「檢查設定」（`leftovers()`）靠它、`*.wants/` 的連結和 `systemctl list-units` 找出沒有分給任何人、卻還開著的入口。
- **不碰的**：其他同事的入口和登入、tp-direct 的連線、sshd（不重新載入）、管理員的連線，和 GPU 伺服器上的一切。

手動核對（都只讀取，在跳板機上執行；24222 換成他的入口埠）：

```sh
# 停了：ActiveState 是 inactive 或 failed；service 還要 MainPID=0，而且 TasksCurrent=0，或 TasksCurrent=[not set] 而 ControlGroup= 是空的
systemctl show -p LoadState,ActiveState,MainPID,TasksCurrent,ControlGroup,UnitFileState tp-entry@24222.socket tp-entry@24222.service
sudo ss -Hltnp 'sport = :24222'                                              # 沒有輸出：沒有程式在等連線
sudo ss -Htnp state established '( sport = :24222 or dport = :24222 )'       # 沒有輸出：沒有人連著
sudo grep -cE 'tp:<名稱>( |$)' /etc/ssh/tp-relay/authorized_keys              # 0（後面加了註記的行也算）
# 現在登入 tp-relay 的每一條：各有兩個程式，上一層（root）的標題有 [priv]；只有上一層的，還沒有登入完
ps -eo pid,ppid,user,lstart,args | grep '[s]shd.*: tp-relay'
# 它們登入時用的金鑰的指紋（_PID 是上一層）
sudo journalctl -b _UID=0 -o json --output-fields=_PID,MESSAGE | grep 'Accepted publickey for tp-relay'
```

## VM 裡：驅動、Docker、映像

用腳本時，這一節是 VM 的前五步（驅動、Docker、版本、載入共用映像），以及建置用的電腦的 `build`。

### VM 的維護連線（安裝和更新時才開）

VM 不能上網。要安裝或更新套件時，從 GPU 伺服器開一條 SSH 連線，借給 VM 一個 SOCKS proxy，只能連到四個網站名稱（`PermitRemoteOpen` 照名稱和埠比對，直接寫 IP 會被拒絕）。關掉這條連線後，VM 又連不出去了。

```sh
# GPU 伺服器上：
ssh -R 1080 -o ExitOnForwardFailure=yes \
  -o PermitRemoteOpen='archive.ubuntu.com:80 archive.ubuntu.com:80 security.ubuntu.com:80 download.docker.com:443 nvidia.github.io:443' \
  tpadmin@172.31.251.2

# 以下在這個連線裡（VM 上）執行。已經有容器時，先停止所有容器：
sudo systemctl stop tp-gpu.service
sudo tee /etc/apt/apt.conf.d/99tp-proxy >/dev/null <<'EOF'
Acquire::http::Proxy "socks5h://127.0.0.1:1080";
Acquire::https::Proxy "socks5h://127.0.0.1:1080";
EOF
sudo apt update && sudo apt full-upgrade -y
```

做完後：

```sh
sudo rm /etc/apt/apt.conf.d/99tp-proxy
sudo reboot                  # 核心或驅動有更新時（NVIDIA 驅動更新後一定要，不然容器用不了 GPU）；否則執行 sudo systemctl start tp-gpu.service
```

- `-R 1080` 只在 VM 的 127.0.0.1 上開 proxy，SSH 連線一關就消失。
- 連線開著的時候，VM 上的任何程式都能經由它連到這四個網站名稱，所以先停止容器，用完就關。其中 download.docker.com、nvidia.github.io 放在 CDN 上，同一批 CDN 伺服器也服務別的網站，所以嚴格說不等於「只連得到這四個網站的內容」。容器用不到這個 proxy：它只開在 VM 的 127.0.0.1 上，VM 的防火牆也擋下容器送往 VM 本身的封包。
- `archive.ubuntu.com:80` 刻意寫兩次：OpenSSH 8.7–9.1（包括 Ubuntu 22.04 的 8.9p1）會漏掉 `PermitRemoteOpen` 的第一個項目，9.2 才修正。只寫一次時，舊版會擋下 archive.ubuntu.com，`apt update` 失敗。重複的項目在新版沒有影響。
- 名稱由 GPU 伺服器查詢（`socks5h`），VM 不需要 DNS。
- VM 的 apt 來源要是 `archive.ubuntu.com` 和 `security.ubuntu.com`，這是 Ubuntu 雲端映像的預設值。改用其他鏡像站時，`PermitRemoteOpen` 也要改成那個網站（排第一的仍要寫兩次），否則 apt 會連不上。

### 第一次安裝：驅動、Docker、NVIDIA Container Toolkit

在維護連線裡執行：

```sh
# NVIDIA 驅動（Ubuntu 套件庫的 server 版）
sudo apt install -y ubuntu-drivers-common nftables
sudo ubuntu-drivers list --gpgpu                    # 例如 nvidia-driver-570-server
sudo ubuntu-drivers install --gpgpu
sudo apt install -y nvidia-utils-570-server         # nvidia-smi；版本換成上面裝的

# Docker 官方套件庫
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL --proxy socks5h://127.0.0.1:1080 https://download.docker.com/linux/ubuntu/gpg | sudo tee /etc/apt/keyrings/docker.asc >/dev/null
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" | sudo tee /etc/apt/sources.list.d/docker.list

# NVIDIA Container Toolkit 套件庫
curl -fsSL --proxy socks5h://127.0.0.1:1080 https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL --proxy socks5h://127.0.0.1:1080 https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo rm /etc/apt/apt.conf.d/99tp-proxy
sudo reboot
```

重新開機後再登入，對照「版本要求」：

```sh
nvidia-smi                                # 看得到 4090；右上角的 CUDA Version 不低於 12.6
docker --version; docker compose version; runc --version; nvidia-ctk --version
```

- `nvidia-smi` 說找不到驅動時，先看 `sudo dmesg | grep -i nvidia`。VM 用 UEFI 開機，如果開了安全開機，沒有簽章的驅動模組會被擋下（`mokutil --sb-state` 查看）。ubuntu-drivers 一般會裝 Canonical 簽章過的模組，不會被擋。
- Docker 的 iptables 功能保持開啟（預設就是開的）。GPU 伺服器轉進來的連線，靠 Docker 的位址轉換（DNAT）送進容器。`/etc/docker/daemon.json` 設了 `"iptables": false` 的話，連線會改走 docker-proxy，被防火牆擋下，同事就連不進來。
- 不需要啟用 `nftables.service`，只要有 `nft` 指令（上面已經裝了 nftables）。

### 共用映像 tp-gpu-base（在建置用的電腦上）

建置時要從 Docker Hub、PyPI、download.pytorch.org 下載，並執行套件的安裝步驟。所以在建置用的電腦上建置，再把映像檔搬進 VM，GPU 伺服器和 VM 都不需要對外連線。建置用的電腦要另外一台：能上網、沒有內部資料的 x86_64 Linux，不需要 GPU；不要用 GPU 伺服器、VM 或其他角色的機器兼任。

**建置用的電腦缺 Docker 時（R2.2.4 起）**：`gpu-side.py build` 先確認這個帳號能用 Docker（`docker version`）。能用就照以前的流程。不能用時，一般帳號只說明缺什麼後停下，不動系統：還沒有 Docker、帳號不在 docker 群組或 Docker 服務沒有在執行，就請管理員改用 `sudo python3 -I gpu-side.py build` 執行一次；已經加進 docker 群組、但這次登入還沒生效，就請他登出再登入。用 sudo 執行時，腳本列出缺的項目，問過才做，只做缺的那幾項：

- 還沒有 Docker（只支援 Ubuntu 22.04、24.04，其他系統說明後停下）：照 Docker 官方文件的做法（和 VM 的步驟一樣），把 `https://download.docker.com/linux/ubuntu/gpg` 存成 `/etc/apt/keyrings/docker.asc`，在 `/etc/apt/sources.list.d/docker.list` 加上 download.docker.com 的套件庫，安裝 `docker-ce`、`docker-ce-cli`、`containerd.io`、`docker-buildx-plugin`。
- Docker 服務沒有在執行：`systemctl enable --now docker`。
- 執行 sudo 的帳號（`SUDO_USER`）不在 docker 群組：`usermod -aG docker <帳號>`。能用 Docker 等於有這台的 root 權限，所以這台只用來建置。直接用 root 登入時不加任何帳號。

做完再確認一次 `docker version`，然後就結束，不用 root 建置：帳號加進 docker 群組以後要重新登入才生效，之後不用 sudo 執行。本來什麼都不缺時，用 sudo 執行和以前一樣直接建置。不是 x86_64 時一律停下。

選 1 完整建置之前，先確認執行的資料夾所在的磁碟至少有 12 GiB 可用（不夠就停下），再對 `registry-1.docker.io`、`pypi.org`、`files.pythonhosted.org`、`download.pytorch.org` 各送一個 HEAD 請求（照環境變數 `https_proxy` 經 proxy，等候 10 秒）。有回應就算連得到，包括 401、404；連不到時列出來，問要不要繼續，預設不繼續（proxy 只設在 Docker 裡時，這裡會測不到）。

用腳本時，在建置用的電腦執行 `python3 -I gpu-side.py build`，選 1，它做的就是下面這幾個指令。手動的話，進到 `container/` 資料夾：

```sh
docker build -f Dockerfile.base -t tp-gpu-base:latest .
# 要換 CUDA 版本，例如 12.8：
#   docker build -f Dockerfile.base -t tp-gpu-base:latest \
#     --build-arg BASE_IMAGE=nvidia/cuda:12.8.1-runtime-ubuntu24.04 \
#     --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu128 .
# 全部重新下載（基底映像、系統套件、PyTorch 都拿最新的）：加上 --pull --no-cache
docker save tp-gpu-base:latest | gzip > tp-gpu-base.tar.gz
sha256sum tp-gpu-base.tar.gz
```

`Dockerfile.base` 依序裝系統套件、PyTorch（自成一步，約 6.5 GB）、`requirements.txt` 的套件。Docker 沿用上次建置留下的步驟，從第一個有改的步驟開始重做：只改了 `requirements.txt` 時只重做最後幾步，不重新下載 PyTorch。所以不加 `--no-cache` 時，系統套件和 PyTorch 停在上次下載的版本；腳本問「全部重新下載」時回答 y 才會更新（建議定期做，拿到安全更新）。不管哪一種，搬進 VM 的都是整個映像；只加 Python 套件時，可以改用下面的「加裝的 Python 套件」。

把 `tp-gpu-base.tar.gz` 搬到 GPU 伺服器，再送進 VM：

```sh
# GPU 伺服器上（設定包的資料夾）：
scp tp-gpu-base.tar.gz tpadmin@172.31.251.2:
scp -r container tpadmin@172.31.251.2:tp-gpu-container
# VM 裡：
sha256sum tp-gpu-base.tar.gz             # 和建置機上的值相同
sudo docker load -i tp-gpu-base.tar.gz
# 確認看得到 GPU。請在啟用 systemd 服務之前執行：之後 check-containers.py 會把 compose 以外的 tp-gpu 容器當成違規
# 用和同事的容器一樣的限制試跑：唯讀、沒有特權、不是 root
sudo docker run --rm --gpus all --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --user 65534:65534 tp-gpu-base:latest nvidia-smi
rm tp-gpu-base.tar.gz                    # 載入後就可以刪掉，省下 VM 的磁碟空間
```

### 每位同事的映像（在 VM 裡，不需要網路）

`compose.yaml` 會用 `Dockerfile` 在 `tp-gpu-base` 之上加入帳號 `dev`，UID 依每位同事設定，並加上讀取加裝套件的設定（下一小節）。建置時不能上網，也不從任何 registry 下載。指令在下一節的第 5 步。

### 加裝的 Python 套件（不換共用映像）

為了加一個 Python 套件就重建、搬移整個共用映像（好幾 GB）太慢，所以另外提供「加裝」：只打包新的套件，在 VM 裡解開到 `/srv/tp-gpu/extra/site`，以唯讀掛在每個容器的 `/opt/tp-extra`。

- 每位同事的映像裡有一個 `.pth` 檔，Python 啟動時把 `/opt/tp-extra/site` 加在 `sys.path` 的最後，所以同名的套件以映像裡的為準；`/etc/profile.d/tp-extra.sh` 把它的 `bin` 加在 `PATH` 的最後。
- 換上新的一份後，之後啟動的 Python 程式馬上看得到，不用重建映像，也不用重新啟動容器。
- 不能用來換掉映像裡已經有的套件，也不能加 PyTorch 系列：這些要完整重建共用映像。

**在建置用的電腦打包**（`gpu-side.py build` 選 2）。pip 都在拋棄式的 `tp-gpu-base` 容器裡執行：系統檔案唯讀、`--cap-drop ALL`、`no-new-privileges`、不是 root、不讀 pip 的設定檔（`PIP_CONFIG_FILE=/dev/null`）。

1. 讀 `container/requirements-extra.txt`。每行只能是套件名稱，可以加 `[extras]` 和版本條件；網址、路徑、pip 的選項、環境標記都不接受。torch、torchvision、torchaudio、triton 也不接受：它們要和 PyTorch 從同一個來源安裝（`Dockerfile.base` 的 `TORCH_PACKAGES`）。
2. 在不能上網的容器裡，列出映像裡的套件和版本。清單上的套件映像裡已經有時，拒絕。
3. `pip install --dry-run --report`（PyPI，只用 wheel）：在映像裡現有的套件之上，找出要下載哪些套件。結果包含映像裡的套件（會換掉它的版本）或 PyTorch 系列時，拒絕。
4. 把結果寫成鎖定檔，每行 `名稱==版本 --hash=sha256:…`，雜湊是 PyPI 給的。以這台電腦的帳號，在容器裡執行 `pip install --no-deps --require-hashes --only-binary=:all: --target`：只下載這些檔案並逐一核對雜湊，只解開 wheel，不執行套件的程式。
5. 確認裝出來的套件（`*.dist-info`）和鎖定檔相同，連同 `manifest.json`（要的套件、裝的套件和版本、共用映像每一層的雜湊）打包成 `tp-gpu-extra.tar.gz`，印出 SHA-256。打包時擁有者一律記成 root，權限只有 755、644，只有一般檔案和目錄。

這台的 `tp-gpu-base` 要和 VM 裡的是同一個：第 3 步以它裡面的套件為準，VM 也會核對（下面第 3 步）。Docker 要用一般的（rootful）Docker，rootless Docker 下第 4 步寫不進掛載的目錄。

**在 VM 裡換上**（「加裝 Python 套件」→「裝新的一份」）：

1. 核對整個檔案的 SHA-256。
2. 解開到 `/srv/tp-gpu/extra-new`（只有 root 能進入）。只接受 `manifest.json` 和 `site/` 底下的一般檔案和目錄，名稱不能有 `..`，不能是絕對路徑，不能有 setuid 等特殊權限；Python 有 `data` 解開過濾（3.10.12、3.12 以後）時也用上。解開後擁有者改成 root，權限改成 755、644。
3. 確認 `manifest.json` 記的共用映像每一層的雜湊，和 VM 的 `tp-gpu-base` 相同（`docker save`、`docker load` 不會改變它），裝出來的套件也和清單相同。
4. 列出和目前裝的相比，加上、換版本、拿掉了哪些。有換版本或拿掉的時候，預設不換。
5. 用兩次改名換上：舊的 `site` 移到 `extra-new`，新的移到 `extra/site`，所以容器看到的一直是完整的一份。寫下 `/srv/tp-gpu/extra/installed.json`（容器裡是 `/opt/tp-extra/installed.json`），刪掉 `extra-new`。

注意事項：

- 每次打包的是清單上的全部套件，新的一份整個取代舊的一份。
- 容器裡已經在跑的程式，之後才載入的模組會讀到新的檔案：換版本或拿掉的套件，可能讓它出錯（所以預設不換）。
- 換新的共用映像以後，照舊映像打包的加裝套件可能不合（例如映像裡的 numpy 升級了）。「換新的共用映像」會問要不要清掉；還有容器用舊映像在跑時先留著，等每個容器都換成新的映像（「重新啟動容器」）以後再問。「列出同事和容器」也會提醒。

手動的話（以 `lightgbm` 為例）：

```sh
# 建置用的電腦（container/ 資料夾）
R="docker run --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges -e HOME=/tmp -e PIP_CONFIG_FILE=/dev/null --entrypoint /opt/venv/bin/python3"
$R --network none --user 65534:65534 tp-gpu-base:latest -I -m pip list      # 映像裡的套件
$R --user 65534:65534 tp-gpu-base:latest -I -m pip install --dry-run --quiet --report - \
  --only-binary=:all: --index-url https://pypi.org/simple lightgbm > report.json
python3 - report.json > lock.txt <<'PY'
import json, sys
for i in json.load(open(sys.argv[1]))["install"]:
    m, a = i["metadata"], i["download_info"]["archive_info"]
    print(f"{m['name']}=={m['version']} --hash=sha256:{a['hashes']['sha256']}")
PY
cat lock.txt        # 確認沒有映像裡已經有的套件，也沒有 torch 系列
mkdir site
$R --user "$(id -u):$(id -g)" -v "$PWD/lock.txt:/tp/lock.txt:ro" -v "$PWD/site:/tp/site" tp-gpu-base:latest -I -m pip install \
  --no-deps --require-hashes --only-binary=:all: --index-url https://pypi.org/simple --target /tp/site -r /tp/lock.txt
tar --owner=0 --group=0 --numeric-owner -czf tp-gpu-extra.tar.gz site
sha256sum tp-gpu-extra.tar.gz

# VM 裡（檔案在 tpadmin 的家目錄，SHA-256 已經核對過）
sudo install -d -o root -g root -m 755 /srv/tp-gpu/extra
sudo install -d -o root -g root -m 700 /srv/tp-gpu/extra-new
sudo tar -xzf tp-gpu-extra.tar.gz -C /srv/tp-gpu/extra-new --no-same-owner --no-same-permissions
sudo find /srv/tp-gpu/extra-new ! -type f ! -type d       # 沒有輸出：只有一般檔案和目錄
sudo chown -R root:root /srv/tp-gpu/extra-new/site && sudo chmod -R u=rwX,go=rX /srv/tp-gpu/extra-new/site
[ -e /srv/tp-gpu/extra/site ] && sudo mv /srv/tp-gpu/extra/site /srv/tp-gpu/extra-new/old-site
sudo mv /srv/tp-gpu/extra-new/site /srv/tp-gpu/extra/site && sudo rm -rf /srv/tp-gpu/extra-new
```

手動換上的沒有 `installed.json`，腳本不知道裝了什麼：之後再用腳本「裝新的一份」時，會把它當成全部新加的。

## VM 裡：建立第一個容器（以 user1 為例）

用腳本時，這一節是 VM 的最後一步「安裝設定包、防火牆和 systemd 服務」，以及選單的「新增同事」：

- 腳本用 `/srv/tp-gpu/users.json` 記錄每位同事的編號、名稱、埠、UID 和公開金鑰，以及記憶體、CPU 上限和 `/data`（R2.2.5 起還有這位同事的指定資料夾有沒有開啟）。
- 每次新增或移除同事、改上限或 `/data` 時，依它重新產生 `/srv/tp-gpu/build/compose.yaml`：設定包的 `compose.yaml` 是範本，每位同事一段 service。
- 所以用腳本時，不要手動修改 `/srv/tp-gpu/build/compose.yaml`。
- 「新增同事」貼上申請碼時，腳本分配編號 N、埠（2222 起）、UID（61001 起，確認 VM 上沒有這個 UID 的帳號），建立 `/srv/tp-gpu/userN` 的 workspace、state、keys；把同事自己的公開金鑰寫入 `authorized_keys`（通道金鑰不會放進容器）；只建置並啟動這一個容器（不中斷其他人），執行 `check-containers.py`；讀取容器的 SSH 主機金鑰，印出開通碼。GPU 伺服器的轉送埠和防火牆在設定時已經涵蓋所有容器，不用改。
- 同一個名稱再貼一次申請碼、同事的金鑰相同時：再印一次開通碼；`authorized_keys` 被改過的話，順便寫回登記的金鑰；跳板機換了通道金鑰時，腳本會說明，請用新的開通碼在 Switch 重新登記。
- Switch 的「登記同事」登記的是開通碼裡的通道金鑰，只能轉送到這位同事的容器埠。

手動的話，在 VM 裡執行：

```sh
# 0. 設定包放到 /srv/tp-gpu/build，只有 root 能修改（systemd 以 root 執行裡面的腳本，check-containers.py 會檢查）
sudo install -d -o root -g root -m 755 /srv/tp-gpu /srv/tp-gpu/build /srv/tp-gpu/extra   # extra：加裝的 Python 套件
sudo cp -r ~/tp-gpu-container/. /srv/tp-gpu/build/
sudo chown -R root:root /srv/tp-gpu/build
sudo chmod -R go-w /srv/tp-gpu/build
cd /srv/tp-gpu/build

# 1. 防火牆設定。JUMP_IP 是唯一能連進容器的來源：GPU 伺服器在 tpvm0 上的位址（tp-vm-proxy 從這裡連進來）
sudo tee /etc/default/tp-gpu-firewall >/dev/null <<'EOF'
JUMP_IP=172.31.251.1
EOF
sudo sh firewall.sh print                # 只印出會套用的規則，不做任何修改

# 2. 依 VM 的記憶體和同事人數，調整 compose.yaml 的 mem_limit、memswap_limit（每個容器的上限，tmpfs 也算在裡面）。
#    所有容器的上限加起來可以超過 VM 的記憶體（大家通常不會同時用滿），但同時用滿時，VM 的核心會結束某個容器裡的程式
sudoedit compose.yaml

# 3. 這位同事的目錄。UID/GID 61001 對應容器裡的 dev，VM 上不能有這個 UID 的帳號
getent passwd 61001 && echo "VM 上已經有 UID 61001，請換一個" || echo "可以用"
sudo install -d -o 61001 -g 61001 -m 750 /srv/tp-gpu/user1/workspace
sudo install -d -o 61001 -g 61001 -m 700 /srv/tp-gpu/user1/state
sudo install -d -o root -g root -m 755 /srv/tp-gpu/user1/keys

# 4. 放入同事自己的公開金鑰（同事的 ~/.ssh/tp_gpu_ed25519.pub 的 ssh-ed25519 AAAA… 兩段；不是通道金鑰），後面加上 tp:名稱
sudo tee /srv/tp-gpu/user1/keys/authorized_keys >/dev/null <<'EOF'
ssh-ed25519 AAAA...（同事的公開金鑰）... tp:名稱
EOF
sudo chmod 644 /srv/tp-gpu/user1/keys/authorized_keys

# 5. 建置這位同事的映像（需要先有 tp-gpu-base）
sudo docker compose build

# 6. 安裝 systemd 服務並啟動：先套用防火牆，再啟動容器，再檢查設定
sudo install -m 644 systemd/tp-gpu.service systemd/tp-gpu-firewall.service systemd/tp-gpu-firewall.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tp-gpu.service tp-gpu-firewall.timer
systemctl status tp-gpu.service          # active (exited) 表示成功；失敗時原因在 journalctl -u tp-gpu.service
sudo docker compose logs tp-gpu-user1    # 看到 "Server listening on 0.0.0.0 port 2222" 就是啟動了
```

注意事項：

- `compose.yaml` 已經把 SSH 埠開在 VM 的 `172.31.251.2` 上（user1 是 `172.31.251.2:2222:2222`），不用修改。
- `keys` 目錄和 `authorized_keys` 的擁有者必須是 root，而且不能讓其他人寫入，否則 sshd 會拒絕登入（StrictModes）。sshd 的錯誤訊息在 `docker compose logs`。
- `state` 目錄存放容器的 SSH 主機金鑰。請保留這個目錄；刪掉的話，同事那邊會出現「主機金鑰已改變」的錯誤。這時在 VM 的選單選「再印一次某位同事的開通碼」，把新的開通碼交給 Switch 的管理員，再轉給跳板機的管理員（走直連的同事，直接交給跳板機的管理員；對方會產生新的連線碼給同事）。
- 同事經 Switch 時，最後確認 Switch 已經登記這位同事的通道金鑰，GPU 伺服器的 `tp-vm-proxy@2222.socket` 在等連線，再請 Switch 的管理員把開通碼轉給跳板機的管理員。
- 指定資料夾和「放入資料」（R2.2.5 起）只能用腳本的 VM 選單（「放入資料」R2.2.6 起也可以用 GPU 伺服器上的 `put`，它在 VM 上執行的是同一套）：它們依 `/srv/tp-gpu/users.json` 的登記運作，手動建立的容器沒有這份登記。上面複製到 `/srv/tp-gpu/build` 的 `tp-gpu-export.py` 只是放著，不會執行。

## 防火牆

兩層防火牆都在 nftables 裡建立自己的一張表，比 libvirt、Docker、ufw 的規則先檢查（priority -10）。nftables 裡，任何一張表丟棄的封包，其他表都不能再放行。所以清空 iptables、重新載入 ufw、重新啟動 libvirt 或 Docker，都不會讓這些規則失效。只有刪掉這張表，或清空整個 nftables，才會讓規則失效。

每次套用都是一個交易，新規則一次生效，中間沒有空窗；套用失敗時，舊規則保持不變。

### GPU 伺服器：`vm-firewall.sh`（表 `inet tp_vm`）

SWITCH_IP 是 192.0.2.5、PORTS 用預設值時，套用的規則如下：

```
table inet tp_vm {
	chain from_vm {
		ip saddr != 172.31.251.2 drop
		ct state established,related ct direction reply return
		drop
	}
	chain to_vm {
		meta nfproto ipv6 drop
		ip daddr 172.31.251.2 tcp dport { 22, 2222-2299 } return
		drop
	}
	chain input {
		type filter hook input priority -10; policy accept;
		iifname "tpvm0" jump from_vm
		ip saddr 172.31.251.0/30 jump from_vm
		tcp dport 2222-2299 ct direction reply return
		tcp dport 2222-2299 meta nfproto ipv6 drop
		tcp dport 2222-2299 ip saddr != 192.0.2.5 drop
	}
	chain forward {
		type filter hook forward priority -10; policy accept;
		iifname "tpvm0" drop
		oifname "tpvm0" drop
		ip saddr 172.31.251.0/30 drop
		ip daddr 172.31.251.0/30 drop
	}
	chain output {
		type filter hook output priority -10; policy accept;
		oifname "tpvm0" jump to_vm
		ip daddr 172.31.251.0/30 jump to_vm
	}
}
```

- **VM 送給 GPU 伺服器的封包**（`from_vm`，input）：來源不是 VM 的位址（172.31.251.2）就丟棄。只放行「回應」，也就是 GPU 伺服器先連進 VM 那條連線的回傳封包。其餘一律丟棄，所以 VM 連不到 GPU 伺服器上的任何服務。
- **轉送**（forward）：進出 tpvm0 或 VM 網段的封包一律丟棄。GPU 伺服器不替 VM 轉送封包，也不讓其他機器的封包轉進 VM。
- **GPU 伺服器送進 VM 的封包**（`to_vm`，output）：只放行連到 VM 22 埠和 2222–2299 埠的 IPv4 封包，其餘丟棄，包括廣播和 IPv6。
- **2222–2299 埠的入口**（input）：來源不是 SWITCH_IP 就丟棄，IPv6 也丟棄。停用 Switch 的入口以後（R2.3.0 起），或第一次設定就選直連時（R2.3.1 起），設定是 `SWITCH_IP=none`，最後一條變成 `tcp dport 2222-2299 drop`：這些埠不接受任何連線，其他規則不變。直連是這台連出去的，不用這些埠。GPU 伺服器自己連出去的連線剛好用到這些本機埠時，回傳的封包不受影響（`ct direction reply`）。
- 介面名稱和網段各有一條規則，任一條符合就套用。
- **常用指令**：
  - `sudo sh /srv/tp-vm/vm-firewall.sh status`：顯示並檢查規則，規則不在或被改過時結束碼為 1
  - `sudo sh /srv/tp-vm/vm-firewall.sh print`：只印出規則，不做任何修改
  - `sudo sh /srv/tp-vm/vm-firewall.sh remove`：移除（請先關掉 VM）

### VM 裡：`firewall.sh`（表 `inet tp_gpu`）

JUMP_IP 是 172.31.251.1、其他用預設值時，套用的規則如下：

```
table inet tp_gpu {
	chain from_containers {
		ct state established,related ct direction reply return
		drop
	}
	chain to_containers {
		ct state related icmp type destination-unreachable icmp code 4 return
		drop
	}
	chain forward {
		type filter hook forward priority -10; policy accept;
		oifname "tp-gpu0" meta nfproto ipv6 drop
		iifname != "tp-gpu0" oifname "tp-gpu0" ct state related icmp type destination-unreachable icmp code 4 accept
		oifname "tp-gpu0" ip saddr != 172.31.251.1 drop
		ip daddr 172.31.250.0/24 ip saddr != 172.31.251.1 drop
		iifname "tp-gpu0" jump from_containers
		ip saddr 172.31.250.0/24 jump from_containers
	}
	chain input {
		type filter hook input priority -10; policy accept;
		iifname "tp-gpu0" jump from_containers
		ip saddr 172.31.250.0/24 jump from_containers
	}
	chain output {
		type filter hook output priority -10; policy accept;
		oifname "tp-gpu0" jump to_containers
		ip daddr 172.31.250.0/24 jump to_containers
	}
}
```

- **容器送出的封包**（`from_containers`）：只放行「回應」，也就是 GPU 伺服器先連進來那條連線的回傳封包。其餘一律丟棄，包括往 VM 本身的封包（input）。
- **從其他機器送進容器的封包**（forward）：來源不是 JUMP_IP（GPU 伺服器）就丟棄。介面名稱和網段各有一條規則，任一條符合就丟。唯一的例外是路由器對既有連線回報「封包太大」的 ICMP（只接受從容器網路以外送來的），少了它，大量傳輸可能卡住。IPv6 一律丟棄。
- **VM 本身送進容器的封包**（`to_containers`，output）：一律丟棄，包括 VM 上的程式、VM 發出的廣播（例如 mDNS），以及 Docker 的 docker-proxy。例外同樣只有「封包太大」的 ICMP。所以在 VM 上也連不到容器的 SSH，連入測試要在 GPU 伺服器或 Switch 上做。
- **設定**：網段和介面名稱必須和 `compose.yaml` 一致。要改的話，在 `/etc/default/tp-gpu-firewall` 加上 `SUBNET=`、`BRIDGE=`。`check-containers.py` 會比對兩邊。
- **常用指令**：
  - `sudo sh /srv/tp-gpu/build/firewall.sh status`：顯示並檢查規則，規則不在或被改過時結束碼為 1
  - `sudo sh /srv/tp-gpu/build/firewall.sh print`：只印出規則，不做任何修改
  - `sudo sh /srv/tp-gpu/build/firewall.sh remove`：移除

### 兩層都要注意

- `nftables.service`（Ubuntu 的 `/etc/nftables.conf` 開頭是 `flush ruleset`），或其他會重新載入整份 nftables 設定的工具，會把這兩張表一起清掉。timer 會在一分鐘內補回，但中間有空窗。主機有這類工具時，請改成不清空整份設定，或把這兩張表納入它的設定。
- journal 裡出現「規則被刪除或改動過」，表示有人或某個工具動過 nftables，請查明原因。
- 兩個腳本都只用模擬的 nft 測過，產生的規則用真的 nft 檢查過文法（`nft -c`），但沒有在真實核心上載入過。萬一規則有問題，套用會失敗：GPU 伺服器的 VM 不會啟動，VM 裡的容器也不會啟動。

## 開機與自動檢查

### GPU 伺服器

- **開機時**：libvirt 自動啟動 tp-vm 網路和 tp-gpu-vm。VM 啟動前，libvirt hook（`/etc/libvirt/hooks/qemu.d/tp-gpu-vm`，執行 `tp-vm-check.py hook`）依序：
  1. 檢查 `/srv/tp-vm` 裡的檔案、hook 和 `/etc/default/tp-vm-firewall` 只有 root 能修改
  2. 套用 GPU 伺服器的防火牆
  3. 檢查 VM 的設定（見「隔離方式」）

  任何一步失敗，VM 就不會啟動。
- **這台的其他 VM**：hook 也會檢查它們，但只在確定它接到 tp-vm 網路時才擋下。檢查程式本身出錯（例如 `/srv/tp-vm` 的檔案權限不對）時，只擋 tp-gpu-vm，不影響其他 VM 啟動。
- **每分鐘一次**：`tp-vm-guard.timer` 執行 `tp-vm-guard.service`。它會在規則被刪除或改動時重新套用防火牆，再檢查 VM 正在執行的設定、tp-vm 網路，以及 tpvm0 上接了什麼。任何一步失敗就把 VM 關掉（`virsh destroy`）。VM 不會自動重新啟動；修正後執行 `sudo virsh start tp-gpu-vm`。紀錄在 `journalctl -u tp-vm-guard.service`。
- **保留給 VM 的資源**（有 `/etc/default/tp-vm-reserve` 時）：
  - tp-gpu-vm 啟動前，hook 確認它的 vCPU、模擬器和 I/O 執行緒只用 `VM_CPUS`，記憶體用 2 MB 的大分頁、不超過 `HUGEPAGES`，不符合就不啟動；接著把 GPU 伺服器上程式的 hugetlb 上限設成 0，可用的大分頁不夠時加大分頁池（不夠時先整理一次記憶體），還是不夠就不啟動。啟動後把 QEMU 的 `oom_score_adj` 設成 -1000。
  - 其他 VM 啟動前，hook 確認它只用 `HOST_CPUS`、沒有大分頁、沒有直通保留的 GPU（或同一個 IOMMU 群組的裝置），不符合就不啟動（`virsh start` 會顯示原因和修正的指令）。libvirtd 重新連上執行中的其他 VM 時不檢查，免得把它關掉。
  - tp-vm-guard 每分鐘：`AllowedCPUs` 沒有生效的重新設定、hugetlb 上限改回 0、VM 關著時把大分頁池補回 `HUGEPAGES`、VM 執行時把 QEMU 的 `oom_score_adj` 改回 -1000（記錄裡的「已修正：」）；列出可以跑在 `VM_CPUS` 上的其他程式（核心執行緒不算）、用了大分頁的其他程式、不是由 vfio-pci 控制或被別的程式開著的 GPU、還沒用上保留設定的 VM（「✗ 資源：」）。資源的問題只記錄，不會因此關掉 VM。
- **轉送埠**：`tp-vm-proxy@<埠>.socket` 開機就聽 GPU_VPN_IP 的這個埠，有連線時才啟動轉送程式。不使用 Switch 時（從頭就沒有，或已經停用它的入口）沒有這些服務。
- **直連**（設定了才有）：`tp-direct@users`、`tp-direct@admin` 開機時自動連到跳板機，連不上或斷線時每 10 秒重試，不限次數。改設定改到一半時重新開機，`tp-direct-change` 也會啟動，把它做完或換回原來的（R2.3.2 起）。跳板機上走直連的同事的入口 `tp-entry@<入口埠>.socket` 也是開機就等連線；直連還沒連上時，它收下連線後會馬上關掉。
- **關機時**：libvirt-guests 先正常關閉 VM（`ON_SHUTDOWN=shutdown`）。
- `tp-vm-check.py` 防的是設定錯誤，例如有人在 virt-manager 裡幫 VM 加了 GPU 伺服器的資料夾、把網路改成 NAT、把 VNC 開在 0.0.0.0、多直通了一個裝置。它不是用來防有 root 權限、故意繞過的人。

### VM 裡

- **開機時**：`compose.yaml` 設了 `restart: "no"`，開機時 Docker 不會自己啟動容器。`tp-gpu.service` 依序：
  1. 套用防火牆（失敗就停在這裡）
  2. `docker compose up -d`
  3. 執行 `check-containers.py`

  任何一步失敗，都會停止所有容器。
- **每分鐘一次**：`tp-gpu-firewall.timer` 執行 `tp-gpu-firewall.service`。它會在規則被刪除或改動時重新套用，再執行 `check-containers.py`；任何一步失敗就停止所有容器。紀錄在 `journalctl -u tp-gpu-firewall.service`。
- **指定資料夾（R2.2.5 起，開啟了才有）**：每位開啟的同事一個 `tp-gpu-export@<編號>.service`。開機時，本機的檔案系統掛好以後執行 `tp-gpu-export.py mount <編號>`，停止時卸載。它和 `tp-gpu.service` 互不相依：掛不上時這個服務顯示失敗（`systemctl status 'tp-gpu-export@*'`，或 VM 選單的「查看狀態」），容器照常啟動；容器被自動檢查停掉時，指定資料夾照常掛著。見「指定資料夾」。
- **`check-containers.py` 檢查的容器**：compose 專案 `tp-gpu` 的容器、接在 `tp-gpu-net` 上的容器，以及用 tp-gpu 映像建立的容器。所以不要在 compose 之外用 tp-gpu 映像啟動容器，它們會被當成違規而全部停止。
- **`check-containers.py` 檢查的項目**：
  - 隔離設定：不是 privileged、不和 VM 共用命名空間、`read_only`、`cap_drop: ALL`、只有 `no-new-privileges`，沒有關掉 seccomp、AppArmor
  - 執行身分：不是 root，UID 不重複，VM 上沒有同 UID 的帳號
  - 掛載：只掛 `/srv/tp-gpu` 底下的目錄（解開符號連結後），不掛設定包目錄，唯讀的掛載真的是唯讀。`/opt/tp-extra` 只能掛 `/srv/tp-gpu/extra`，而且要唯讀；可寫入的掛載不能和它重疊。不同容器掛的主機目錄有重疊、其中有可寫入的，就不通過（同事之間不共用可寫入的目錄）。R2.2.5 起，`/srv/tp-gpu/export` 和它底下的目錄、整個 `/srv/tp-gpu/user<編號>`，以及 `user<編號>/incoming`（放入資料的暫存區）都不能掛進容器
  - 網路：網路、網段、介面名稱、icc、NAT、IPv6、DNS、對外開的埠，以及 VM 的 `bridge-nf-call-iptables`（有容器在執行時）
  - 其他：`restart`、資源上限
  - 檔案權限：設定包裡的檔案和 `/etc/default/tp-gpu-firewall` 只有 root 能修改（R2.2.5 起包括以 root 執行的 `tp-gpu-export.py`）
- R2.1.2 預設使用唯讀系統根目錄，啟動失敗時請核對驅動、工具及掛載相容性。

## 指定資料夾

R2.2.5 起，GPU 角色的 VM 選單多了「指定資料夾…、放入資料」。預設關閉，逐位同事開啟。操作步驟在 `手冊-GPU伺服器.md` 的「指定資料夾、放入資料」；這裡說明做法、做得到和做不到的、使用規則，以及怎麼檢查。只有 VM 上多了東西：GPU 伺服器、Switch、跳板機的設定都不變，容器的設定和掛載也不變。R2.2.6 起「放入資料」也可以在 GPU 伺服器用一個指令完成（`python3 -I gpu-side.py put <資料夾>`，見「放入資料」的「GPU 伺服器上一步放入」）：GPU 伺服器的設定一樣不變，不新增帳號、金鑰、連接埠或防火牆規則。

- **指定資料夾**：某位同事的工作資料夾（VM 上的 `/srv/tp-gpu/user<編號>/workspace`，也就是容器的 `/workspace`）在 VM 上再掛一次到 `/srv/tp-gpu/export/user<編號>`，tpadmin 不用 sudo 就能讀寫。兩個路徑是磁碟上的同一份檔案：沒有複製，一邊改了另一邊馬上看得到。
- **放入資料**：把 VM 上（R2.2.6 起也可以是 GPU 伺服器上）的一個資料夾複製一份到某位同事某個專案的 `data/<名稱>`，並留下檔案清單和唯讀的放入記錄讓同事核對。不用先開啟指定資料夾。

這兩件事都不經過 Claude Code 伺服器、跳板機和 Switch：管理員在 GPU 端取結果、放資料，不必請同事 `tp pull`、`tp push`。

### 做法

「開啟」做的事相當於下面這個指令（同事的 GID 和 UID 相同，例如 61001）：

```sh
sudo mount --bind -o "X-mount.idmap=u:<同事的 UID>:<tpadmin 的 UID>:1 g:<同事的 GID>:<tpadmin 的 GID>:1,nosymfollow,noexec,nosuid,nodev" \
  /srv/tp-gpu/user<編號>/workspace /srv/tp-gpu/export/user<編號>
```

實際由 `/srv/tp-gpu/build/tp-gpu-export.py`（設定包的 `container/tp-gpu-export.py`）執行，它只用 Python 標準函式庫和 util-linux 的 `mount`、`umount`，並做下面的核對。請用選單，不要照抄這個指令。

- **ID 對應掛載（idmapped mount）**：只對應這一組 UID、GID。磁碟上屬於這位同事的檔案，從指定資料夾看屬於 tpadmin；tpadmin 在這裡新建的檔案，磁碟上屬於同事的 UID，容器裡可以照常讀寫。磁碟上的擁有者和權限都沒有改，容器那一邊看到的和原來相同。屬於其他 UID 的檔案（例如有人用 sudo 在原來的路徑建立的）顯示成 65534（nobody），不算 tpadmin 的。
- **需要的版本**：核心 5.12 起支援 ID 對應掛載（ext4、XFS；Btrfs 要 5.15 起），5.10 起支援 `nosymfollow`；`mount` 的 `X-mount.idmap` 要 util-linux 2.39 起。VM 是 Ubuntu 24.04（核心 6.8、util-linux 2.39.3），不用加裝套件。實際支不支援，以這台 VM 上檢查的結果為準（見下面的「檢查這台 VM 支不支援」）。
- **掛上以後核對**：腳本掛上後確認四件事：`/proc/self/mountinfo` 裡有這個掛載、四個選項都在、掛的是這位同事的工作資料夾（裝置和 inode 相同）、從掛載點看擁有者是 tpadmin。有一項不對就卸載，不留下掛載。`X-mount.idmap` 裡兩個 ID 的次序在 `mount(8)` 的說明裡容易讀反，所以腳本先試上面的寫法，核對不過就卸載、換另一種次序再試一次；兩種都不過就不掛，並印出原因。次序不對時檔案顯示成 65534、寫入會失敗，不會改到任何檔案。util-linux 2.39 以前的 `mount` 會略過 `X-mount.idmap`，掛上的是沒有對應的一般掛載：擁有者核對不過，同樣卸載。
- **掛載點**：`/srv/tp-gpu/export` 屬於 tpadmin、權限 700；VM 上能登入的帳號本來就只有 tpadmin。`user<編號>` 是 root 的空資料夾（755）：沒掛上時 tpadmin 寫不進去，不會把檔案誤留在掛載點底下；裡面有檔案時腳本不掛。卸載後刪掉這個空資料夾。
- **登記**：`/srv/tp-gpu/users.json` 裡這位同事的 `"export": true`。腳本只替登記開啟、還沒移除的同事掛載，而且工作資料夾的擁有者要和登記的 UID 相同。
- **服務**：`tp-gpu-export@<編號>.service`（設定包的 `container/systemd/tp-gpu-export@.service`）啟動時掛上、停止時卸載，啟用後開機時自動掛上。選單的「開啟」寫入登記、啟用並啟動這個服務，確認掛上；沒掛上時印出服務的紀錄，改回關閉。開啟到一半被中斷（Ctrl-C）或指令執行不了時也改回關閉：先改登記，再停用服務，還掛著就卸載，不會留下登記是開啟、卻沒有確認過的狀態。「關閉」改登記、停用並停止服務，確認已經卸載；有程式還在用這個資料夾（例如終端機停在裡面）時卸載不了，腳本說明後停下，離開以後再關閉一次。開啟和關閉都不重新啟動容器、不改 `compose.yaml`。「移除同事」會先關閉他的指定資料夾。
- **先套用同一版的設定包**：VM 上裝的檔案和手上的設定包不同時，「開啟」會請你先選「套用新版的設定包」。
- **容器看不到**：`check-containers.py` 不讓任何容器掛載 `/srv/tp-gpu/export`（和它底下的目錄）、整個 `/srv/tp-gpu/user<編號>`，以及 `user<編號>/incoming`（放入資料的暫存區）；選單「設定核准給容器的資料目錄」也不接受 `export`。舊版把核准的資料目錄設在 `/srv/tp-gpu/export` 底下的 VM，套用這一版時腳本會先停下（一個檔案都還沒更新），請你把資料搬到別的名稱。

### 做得到和做不到的

| 項目 | 實際情況 |
|---|---|
| 容器 | 看不到 `/srv/tp-gpu/export`，也不知道指定資料夾有沒有開啟。同事之間照舊互相看不到 |
| 符號連結（`nosymfollow`） | 經指定資料夾開啟符號連結，或經過符號連結的路徑，都會失敗（`Too many levels of symbolic links`）：容器裡建立的連結不能把 tpadmin 帶到 VM 的其他檔案。`ls -l`、`readlink` 仍然看得到連結指向哪裡 |
| 執行（`noexec`、`nosuid`、`nodev`） | 不能直接執行裡面的檔案（`Permission denied`），setuid 和裝置檔不起作用。**擋不住**把檔案交給直譯器或工具：`python3 <檔案>`、`sh <檔案>`，以及 git、make、IDE 讀取資料夾裡的設定後執行指令。見「原設計的預期行為和限制」的「指定資料夾」 |
| root（sudo） | 經指定資料夾新建檔案會失敗（`Value too large for defined data type`），但同事的檔案**讀得到、改得了、也刪得掉**。掛著的時候不要對 `/srv/tp-gpu/export` 或裡面的 `user<編號>` 用 `sudo rm -r`：刪掉的是同事的檔案。要收掉就用選單「關閉」 |
| 備份、掃描工具 | 以 root 執行的備份或掃描工具處理 `/srv/tp-gpu` 時，掛著的指定資料夾會讓同一批檔案出現兩次，請排除 `/srv/tp-gpu/export`。`du` 也會算兩次，`df` 不受影響 |
| 原來的路徑 | `/srv/tp-gpu/user<編號>/workspace` 的擁有者和權限（同事的 UID、750）不變：tpadmin 不用 sudo 仍然進不去。不要用 sudo 在那裡新建或修改檔案：root 建立的檔案同事在容器裡改不了，從指定資料夾看也不屬於 tpadmin |
| 同一份檔案 | 沒有延遲，也沒有資源回收筒：在指定資料夾刪除或覆寫，容器裡立刻就是那個結果，反過來也一樣。程式正在寫的檔案，這裡看到的是寫到一半的內容 |
| 和 `tp` 同步的關係 | 專案的程式由 Claude Code 伺服器同步過來：`tp sync`、`tp run`、`tp bg` 會把同名的檔案蓋回去。專案根目錄的 `data/`、`outputs/`、`runs/`、`checkpoints/`、`wandb/` 不在同步範圍，不會被蓋掉。在同步範圍裡新建的檔案，同事執行 `tp prune` 時會被列為 Claude Code 伺服器上沒有的舊檔，確認後刪除 |
| 紀錄 | 開啟、關閉和放入資料記在 VM 的 `/var/log/tp-gpu-setup.log`（GPU 伺服器上的 `put` 也記在這裡，來源是 GPU 伺服器上的路徑；GPU 伺服器本身不另外記）。tpadmin 在指定資料夾裡讀了、改了什麼沒有紀錄；VM 上只有 tpadmin 一個帳號，能登入 VM 的管理員都能進入每一個開啟了的指定資料夾 |

### 使用規則

開啟前腳本會顯示這些規則；`手冊-GPU伺服器.md` 的「使用規則」是給管理員照著做的版本。

| 位置 | 可以做的事 |
|---|---|
| 每個專案的 `outputs/`、`runs/`、`checkpoints/`、`wandb/` | 讀寫 |
| 每個專案的 `data/` | 只新增：用「放入資料」（VM 選單或 GPU 伺服器的 `put`）加入新的資料夾；已經放入的不修改、不刪除 |
| 專案的程式和其他檔案 | 只讀（同步時會被蓋回去） |
| `.tp/`（tp 的紀錄和專案的套件環境） | 只讀 |
| 符號連結 | 不會被跟隨 |
| FIFO、socket 等特殊檔案 | 不要開啟 |

- 這些是操作規則，掛載本身不強制：開啟以後 tpadmin 對整個工作資料夾都能讀寫。tpadmin 本來就能用 sudo 讀寫這些檔案；指定資料夾讓這件事不必用 sudo，新建的檔案也屬於同事。
- 都不用 sudo，也不走原來的路徑（理由見上表的「root」和「原來的路徑」）。
- 裡面的檔案當成外來的檔案：只查看和複製（`ls`、`less`、`cp`、`rsync`、`du`、`sha256sum` 這類只讀寫檔案的指令）。不在裡面執行 git、make、pip、python、sh，也不用 IDE 開啟；要執行或用工具檢查的，先複製到別處、看過內容。
- 改動或刪除前，先在 VM 選單「列出同事和容器」看這位同事有沒有程式在跑：有的話等它結束，或請同事先停掉。
- 放進去的檔案，容器裡的程式和 Claude 都讀得到，內容會傳到 Anthropic：只放核准給這位同事用的內容。文字檔也可能被 Claude 當成指示來讀。
- 從指定資料夾複製出去的資料，照公司對這位同事資料的規定處理。

### 放入資料

「放入資料」以 root 執行（選單本身用 sudo 執行；GPU 伺服器上的 `put` 在 VM 上用 sudo 執行這一部分，見本節最後的「GPU 伺服器上一步放入」），寫的是原來的路徑，不經過指定資料夾。

- **不跟隨符號連結**：來源、同事的工作資料夾、專案、`data/` 和 `data/.tp-manifest/` 都逐層用資料夾的檔案描述元開啟（`O_NOFOLLOW`）。同事在容器裡把其中一層換成符號連結時，腳本停下，不會寫到別的地方。來源裡有符號連結、特殊檔案（裝置、FIFO、socket），或檔名不能放進檔案清單（不是 UTF-8、含反斜線或控制字元）時也停下，並指出是哪一個。
- **暫存區**：`/srv/tp-gpu/user<編號>/incoming`（root、700），和工作資料夾在同一個檔案系統，容器沒有掛載它。先複製到這裡，一邊算每個檔案的 SHA-256；複製完把暫存區裡的每個檔案重算一次，兩次相同才繼續。來源在清點以後有變動（檔案多了、少了、大小不同，或複製當中被改動）就停下，沒有放入。
- **放進去**：擁有者改成同事（資料夾 755，檔案 644，原本可執行的 755，修改時間保留），再用一次改名（`rename`）放進 `data/<名稱>`：容器不會看到放到一半的內容。已經有同名的項目時停下，不覆蓋、不合併。改名前再確認這個專案和它的 `data/` 還是開始時打開的那兩個資料夾（裝置和 inode 相同）：複製的這段時間被改名或換掉時停下，沒有放入，以免資料放到別的地方、畫面上卻印出原來的路徑。
- **檔案清單和摘要值**：清單是 `data/.tp-manifest/<名稱>.sha256`，內容和在那個資料夾裡執行 `find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum` 的輸出相同（和 `/data` 的清單同一種）；摘要值是這份清單的 SHA-256。放入記錄 `data/.tp-manifest/<名稱>.source` 寫放入時間、來源資料夾的名稱、檔案數和大小；VM 上的完整路徑只記在 VM 的 `/var/log/tp-gpu-setup.log`。
- **唯讀的放入記錄（R2.2.6 起）**：改名放進 `data/<名稱>` 以前，同一份檔案清單和來源記錄另外寫到 `/srv/tp-gpu/user<編號>/keys/put/<專案>/<名稱>.sha256` 和 `.source`（root 擁有，資料夾 0755、檔案 0644；先寫暫存檔再改名）。`keys` 原本就以唯讀掛在容器的 `/etc/tp-gpu/keys`（登入用的公鑰也在這裡，`check-containers.py` 每分鐘確認是唯讀），所以容器的設定不用改、不用重新啟動。改名放進 `data/<名稱>` 失敗時刪掉這份記錄；`put` 或 `put/<專案>` 是符號連結時停下。同一個名稱重新放入（同事刪掉了原來的資料）時取代舊的記錄。
- **核對以唯讀的放入記錄為準**：放進去以後，資料、專案裡的檔案清單和來源記錄都屬於同事，容器裡的程式改得了（`/data` 是唯讀掛載，這裡不是）：程式可以連同專案裡的清單一起改，只和它比對證明不了什麼。R2.2.6 起，`tp data --verify <名稱>` 有放入記錄時改和放入記錄比對，不用摘要值：容器裡的程式改不了這份記錄，它和管理員另外回覆的摘要值一樣，來自容器以外。R2.2.6 以前放入的沒有放入記錄，仍要管理員回覆的摘要值（`tp data --verify <名稱> <摘要值>`）；那時專案裡的來源記錄同樣改得了，摘要值也不涵蓋它，核對時只顯示其中格式正確的放入時間和來源資料夾名稱，其他內容不顯示。清單只列一般檔案，而放入時來源裡不會有符號連結和特殊檔案，所以核對時 `data/<名稱>` 裡出現這類項目也算「不符」（事後加進去的符號連結，可以讓程式讀到清單以外的內容）。
- **不接受的來源**（GPU 伺服器上的 `put` 在 GPU 伺服器用同樣的規則，家目錄是執行者自己的）：`/`、系統的目錄（`/proc`、`/sys`、`/dev`、`/run`、`/etc`、`/root`、`/boot`、`/usr`、`/bin`、`/sbin`、`/lib*`，以及整個 `/var`：裡面只接受 `/var/tmp` 底下的資料夾）、tpadmin 的家目錄本身或它的上層、名稱以 `.` 開頭的資料夾和它裡面的資料夾（`.ssh`、`.config`、`.cache` 這類放的是設定和金鑰）、`/srv/tp-gpu` 本身或它的上層，以及 `/srv/tp-gpu` 裡同事的檔案或 tp 的設定（`user<編號>`、`export`、`build`、`extra`、`users.json` 等）。來源和它的上層都不能是符號連結。這些檢查只擋常見的錯誤路徑，不能代替核對：放入前仍要在確認畫面看列出的檔案數、大小和最上層的內容是不是核准給這位同事的那一份。
- **名稱**：英數字和 `. _ + -`，以英數字開頭，最多 64 個字元。核准的資料目錄（`/data`）裡已經有同名的資料集時不接受，因為同事的 `tp data` 先查 `/data`。
- **磁碟**：放入以後這個檔案系統至少要剩 5 GB，可以再建立的檔案數（inode）至少要剩 10000 個，不夠時不開始。GPU 伺服器上的 `put` 算兩份：傳到 tpadmin 家目錄的暫存，和複製到暫存區的那份。
- **有程式在跑時**：腳本列出容器裡正在跑的程式，仍然可以放入：新的資料放在新的資料夾，不會改到正在讀的檔案。執行中的程式要用到新的資料，得自己重新找資料夾（例如每個 epoch 掃一次），不然就重新執行。
- **中斷時**：Ctrl-C 或出錯時，腳本清掉暫存區裡這次的內容。SSH 斷線時來不及清，留在暫存區（容器看不到，但佔磁碟空間），下次替這位同事放入時先清掉。放進去是最後一步的一次改名，中斷不會在同事的 `data/` 留下半份資料。
- **GPU 伺服器上一步放入（R2.2.6 起）**：GPU 伺服器的管理員在 GPU 角色包的資料夾，用自己的帳號執行 `python3 -I gpu-side.py put [資料夾]`（用 root 執行時拒絕；在 VM 上執行時請改用選單）。
  - 不寫資料夾時（R2.2.7 起）用方向鍵的選單選：資料夾從執行者的家目錄開始，只列這一層的資料夾（不列檔案、名稱以 `.` 開頭的和符號連結，用 `os.scandir` 不跟隨連結）；同事和專案也用選單選，只有一個時直接用。名稱用資料夾的名稱，字元不對、已經有了或和 `/data` 的同名時才問。最後印出總覽，回答 y 才傳（只問這一次，預設不放）。VM 選單 13 的「放入資料」用同一套選單（從 tpadmin 的家目錄開始）。
  - 選單只在標準輸入、輸出都是終端機、`TERM` 不是 `dumb` 時使用：終端機改成不回顯、逐鍵讀取（termios），結束時（包括 Ctrl-C、出錯）還原，並重新顯示游標。選單只讀按鍵、不執行任何東西，選到的路徑照樣經過下面的檢查。沒有終端機時改成輸入編號或名稱，`put` 這時一定要寫資料夾。
  - 先在 GPU 伺服器上用上面的規則檢查來源、清點，並確認執行者讀得到每一項，有問題就停下，什麼都不傳。
  - SSH 用 ControlMaster 只登入一次（控制 socket 放在只有執行者讀得到的暫存資料夾，結束時關掉並刪掉），用的是平常登入 VM 的 `tpadmin@172.31.251.2` 和執行者自己的金鑰，加上 `ClearAllForwardings=yes`、`ForwardAgent=no`、`ForwardX11=no`、`PermitLocalCommand=no`，之後的每次呼叫再加 `RemoteCommand=none`：ssh 設定檔裡寫的轉送也不用。
  - VM 上執行的是 VM 上同一版設定包的 `~/tp-gpu-kit/gpu-side.py put-vm <動作> <參數>`：參數是 JSON 的十六進位（避開引號和編碼的問題），結果是最後一行 `TP-PUT ` 開頭的 JSON，帶著協定版本，兩邊的設定包版本不同時停下。要顯示的文字先去掉控制字元。查詢（同事、專案、名稱、空間、在跑的程式）和放入用 `sudo -n`；收檔和刪暫存用 tpadmin 自己，不用 sudo。
  - 確認畫面和 VM 選單相同，管理員回答 y 以後才傳。資料用 tar 經同一條 SSH 傳到 VM 上 `~/tp-gpu-put/<編號>/<資料夾名稱>`（0700，GNU tar 以 `--no-same-owner --no-same-permissions` 解開），再照上面的做法清點、複製、核對、放進去；VM 先確認清點到的檔案數和大小和 GPU 伺服器上的相同，不同就停下。VM 上有另一個設定腳本在執行（例如選單還開著）時不放入。
  - 最後刪掉 `~/tp-gpu-put/<編號>`（失敗、中斷也刪）。沒刪到的（例如斷線），下次執行 `put` 時列出、問過才刪。有終端機時 VM 那一部分用 `ssh -tt` 執行：在 GPU 伺服器按 Ctrl-C，VM 上的放入也會中斷並清掉暫存區。

### 檢查這台 VM 支不支援

```sh
sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check; echo $?
```

它不碰同事的檔案：在 `/srv/tp-gpu` 底下建立暫存資料夾 `.tp-export-check-…`（和工作資料夾在同一個檔案系統），裡面做一個小的工作資料夾，擁有者是一個沒有人用的 UID（從 60999 往下找），照上面的方式掛上，以 tpadmin 和這個 UID 的身分實際讀寫，最後卸載並刪除。設定包還沒套用時，也可以把 `container/tp-gpu-export.py` 單獨複製到 VM 上執行（`sudo python3 -I tp-gpu-export.py check`），它不需要設定包的其他檔案。

- 開頭幾行是環境：核心、`mount` 和 Python 的版本，`/srv/tp-gpu` 所在的裝置和檔案系統，tpadmin 的 UID、GID 和試用的 UID。
- 每一項一行，`✓` 是通過，`✗` 是不通過：掛得上；從指定資料夾看，同事的檔案屬於 tpadmin；tpadmin 不用 sudo 讀不到原來的路徑；經指定資料夾讀得到；能修改、新建、改名、刪除；新建的檔案在磁碟上屬於同事的 UID；修改過的檔案擁有者不變；同事的 UID 能修改 tpadmin 新建的檔案；符號連結不會被跟隨；不能直接執行。
- 沒有記號的幾行只是說明：先試的次序不對、實際的掛載選項、`readlink` 的結果、root 經指定資料夾新建檔案的結果（預期是不行；「放入資料」寫的是原來的路徑）。
- 最後一行是結論：「結論：支援。」（結束碼 0），或「結論：不支援或沒有通過（見 ✗ 的項目）：先不要開啟指定資料夾。」（結束碼 1）。不是以 root 執行或參數不對時，結束碼 2。

有 `✗` 時不要開啟，保留整段輸出。常見的情況：

| 輸出 | 原因 |
|---|---|
| 「掛不上」，兩種寫法都是「從 … 看擁有者是 …」，數字是試用的 UID | `mount` 略過了 `X-mount.idmap`：util-linux 比 2.39 舊（看開頭那一行的版本） |
| 「掛不上」，後面是 `mount` 自己的錯誤訊息（例如 `Invalid argument`） | 核心或 `/srv/tp-gpu` 所在的檔案系統不支援 ID 對應掛載，或不認得 `nosymfollow`（看開頭的核心版本和檔案系統） |
| 開頭有「！… 的權限是 …」，讀寫的項目不通過 | `/srv` 或 `/srv/tp-gpu` 的權限被改過，tpadmin 進不去（腳本建立時是 755） |
| 「符號連結不會被跟隨」或「不能直接執行」不通過 | 掛載選項沒有生效，看「掛載選項」那一行 |
| 「暫存資料夾 … 還掛著，沒有刪除」 | 照那一行印出的兩個指令卸載、刪除。下次檢查也會先清掉上次留下的 |

這台 VM 不支援時先不要開啟，也不要用別的方式代替（例如放寬工作資料夾的權限，或把 tpadmin 加進同事的群組）：改用複製的做法要重新送審。「放入資料」不需要 ID 對應掛載，不受影響。

### 排查

```sh
systemctl status 'tp-gpu-export@*'                                   # 每位開啟的同事一個；failed 就是沒掛上
sudo journalctl -u tp-gpu-export@<編號>.service -n 20 --no-pager    # 沒掛上的原因
findmnt -rn -o TARGET,OPTIONS | grep '^/srv/tp-gpu/export/'          # 實際掛著的和掛載選項
```

- 登記和實際不一致時（例如登記是開啟、實際沒掛著），選單的「查看狀態」會標出來，並說明要選「開啟」再開一次還是選「關閉」。
- 開啟到一半 SSH 斷線時，選單來不及改回關閉（Ctrl-C 才來得及）。重新登入後選「查看狀態」：列為「開啟」的已經掛上（掛上時 `tp-gpu-export.py` 核對過），標成狀態不一致的，照它的說明再開啟一次或關閉。每次開啟在改登記以前先在 `/var/log/tp-gpu-setup.log` 記一行「開啟 user<編號> 的指定資料夾：開始」，所以沒有完成的開啟也查得到。
- 手動卸載（`sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py umount <編號>`）不改登記，重新開機後會再掛上。要關閉請用選單。

### 備份、其他人讀取、回復

- 指定資料夾不是備份：它和容器的 `/workspace` 是同一份檔案，一邊刪了另一邊也沒有。要留一份就從指定資料夾複製到別處。備份的做法和保存期限由 IT 決定（送審時列為待確認）。
- 目前只有 tpadmin 能進入。要讓其他帳號或其他機器讀取（例如再分享出去）是另一項變更，請另外送審。
- 回復：選單「關閉」就卸載，檔案都不動，`/srv/tp-gpu/export` 只剩空的資料夾。沒有開啟時，VM 上的 `tp-gpu-export.py` 和服務檔不會執行。

GPU 管理員交給同事以前，照 `手冊-GPU伺服器.md` 的「交給同事以前：試用驗收」試一次（每一步寫了目的和應該看到什麼）。逐項的完整做法見「驗收」的「指定資料夾、放入資料（VM 裡）」。

## R2.3.6 客戶端設定

`tp mode` 讓每個帳號依專案選擇 local 或 gpu（預設）。R2.2.4 起取消 auto：`tp mode auto` 會被拒絕，modes.json 裡舊版存的 auto 讀作 gpu，下次儲存時寫成 gpu。設定放在 `~/.config/tp/modes.json`。`tp mode show` 和切換均可離線操作；切換只接受終端輸入，由 Claude Code 執行時（有環境變數 `CLAUDECODE`，或標準輸入不是終端）只能查詢。子資料夾另有 `.git` 或 `.tp-project` 而未另行設定時，沿用上層最近一個已設定的模式。local 下所有遠端子指令在連線前結束，狀態碼為 2。另有個人 `SessionStart` 和 `PreToolUse` Hooks 提示執行位置、防止常見的 Bash 誤操作，並阻止 Claude 用 Bash 或編輯工具修改 `~/.config/tp` 和 tp 程式。gpu 模式的 Bash 只接受一個 tp、唯讀指令、整理檔案的指令（cd mkdir rmdir touch rm mv cp ln chmod）或 Git（含 init、clone；會執行程式的選項如 `--exec`、`--upload-pack`、`-u`、`--template`、`-c`/`--config` 除外）。唯讀指令是 pwd ls cat head tail wc rg grep stat file du df which、sha256sum sha1sum sha512sum md5sum b2sum cksum cmp diff、realpath readlink basename dirname、date id whoami uname hostname nproc free uptime ps pgrep、cut tr nl tac jq 和 find sort uniq sed（pkill、pidwait 和 pgrep 是同一支程式，但只有以 pgrep 的名稱執行時才只印出、不送信號也不等待，所以只放行 pgrep），會寫檔或執行其他程式的選項一律拒絕：find 的 -exec、-execdir、-ok、-okdir、-delete、-fprint、-fprint0、-fprintf、-fls，sort 的 -o、-T、--compress-program，diff 的 -l（經 pr 分頁），file 的 -C，rg 的 --pre、--pre-glob、--hostname-bin，以及 uniq 在輸入檔之後的輸出檔（`*.txt`、`{a,b}` 可能展開成兩個檔，也拒絕）；長選項的縮寫（如 `--out`）和合併的短選項（如 `-ro`）也算。sed 只接受 `sed -n '10,20p' 檔案` 這種只印出幾行的寫法。唯讀指令之間可以用 `|` 接起來，最前面也可以是 `tp log`、`tp ps` 或只查閱的 Git（status log show diff ls-files rev-parse blame）；其他 tp 指令不接 `|`，因為後面的指令先結束時，`tp run` 會連帶停掉容器裡的程式。tp 以外的指令可以加 `2>&1`、`2>/dev/null`（也接受 `2> /dev/null`）；tp 指令不加轉向，tp 的錯誤和狀態訊息才不會被過濾或丟掉。整理檔案的指令（含接在 `|` 後面的）碰到 `~/.config/tp`、`~/.local/bin/tp`、`~/.local/bin/tp-mode.py`、`~/.local/bin/tp-env.py` 或含有它們的資料夾（例如家目錄，所以 `cp 檔案 ~` 也會被拒絕）時拒絕：`~`（含 `~+`；`~-` 一律拒絕）、萬用字元、`{a,b}`、`{1..3}`、相對路徑和選項裡的路徑都照 shell 的方式展開後比對，展開超過 4096 個時拒絕。gpu 模式依引號判斷 Bash 指令：單引號裡的內容原樣交給容器；雙引號裡不能有 `$` 或反引號（會先在本機展開）；引號外除了上述的 `|`、`2>&1` 和 `2>/dev/null`，不能串接、轉向、換行或展開。在家目錄（或它的上層、`/`）開啟時，SessionStart 另外提示先進入專案資料夾。modes.json 無法安全讀取時，`tp` 不連線，Claude 只能執行唯讀指令、整理檔案和 Git，不會改用預設的 gpu，訊息會寫明原因和修正方式。一般終端不會自動改道。升級細節見 `手冊-Claude伺服器.md`，操作與限制見 `手冊-用戶.md`。Switch 角色沿用 R2.2.2（R2.2.2 只因共用的 `gpu-side.py` 修正維護連線指令而改版），GPU 角色到 R2.2.4 為止也是。R2.2.3 只改 Claude 角色；R2.2.4 改了 Claude、跳板和構建機角色：跳板見「隔離方式」連線路徑表的「跳板機」一列，構建機見「共用映像 tp-gpu-base」的「建置用的電腦缺 Docker 時」。R2.2.5 改了 GPU 和 Claude 角色：GPU 角色見「指定資料夾」，Claude 角色見下一段的 `tp data`。R2.2.6 也只改 GPU 和 Claude 角色：GPU 角色見「放入資料」的唯讀放入記錄和 GPU 伺服器上一步放入，Claude 角色見下一段 `tp data` 的放入記錄；跳板和構建機角色沿用 R2.2.4，Switch 角色沿用 R2.2.2。R2.2.7 只改 GPU 角色（放入資料的選單）。R2.3.0 改了 GPU 和跳板角色（見「連線路徑」的直連），Claude 角色沿用 R2.2.6：連線碼、同事的 SSH 設定和 `tp` 都不變。

`tp data <名稱>` 只查指定容器路徑，印出檔案數、大小，以及 `/data` 的資料集有沒有匯入時的檔案清單（`/data/.tp-manifest/<名稱>.sha256`），清單的行數和檔案數不同時結束碼 1。`tp data --verify <名稱> [<摘要值>]` 在容器裡重新計算 `/data/<名稱>` 每個檔案的 SHA-256（`find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum`，不含符號連結），和清單比對；摘要值是清單的 SHA-256，給了就一併比對。相符時結束碼 0；不符時 1，列出內容不同、少了或讀不到、多出來的檔案（各最多 10 個）；沒有清單、讀不到資料集或參數錯誤時 2，連不上 255。兩者都經 `tp run` 的同一個監看程式執行，在這裡停止或斷線時容器裡的計算也會停。這個核對確認容器裡的檔案和管理員匯入、回覆的是同一份；版本是否正確要靠官方來源和校驗值。R2.2.5 起，`/data` 裡沒有這個名稱時，兩個指令改看本專案的 `data/<名稱>`（容器裡的專案資料夾要是從這個資料夾同步過去的那一個）；`/data` 有同名的資料集時一律以 `/data` 的為準，所以 VM 選單的「放入資料」不接受 `/data` 裡已有的名稱。GPU 伺服器的管理員用「放入資料」放進來的資料，檔案清單在專案的 `data/.tp-manifest/<名稱>.sha256`，格式、核對方式和結束碼都和 `/data` 的相同，另外多查一項：`data/<名稱>` 裡有一般檔案和資料夾以外的項目（符號連結、FIFO 等，放入時不會有）時也是不符（結束碼 1），另外列出，最多 10 個。本專案自己的資料（同事用 `tp push` 傳的，或程式產生的）沒有檔案清單：`tp data` 只印檔案數和大小，`--verify` 結束碼 2。R2.2.6 起，VM 放入時另外寫的唯讀放入記錄（容器裡的 `/etc/tp-gpu/keys/put/<專案>/<名稱>.sha256`、`.source`）優先：`tp data`（不加名稱）列出這個專案的放入記錄（名稱、檔案數、大小和放入時間，`data/` 裡已經沒有的標出來；名稱不合規則、數字或時間格式不對的不列）；`tp data <名稱>` 和 `--verify` 有放入記錄時改用它的檔案數和清單，不用摘要值，並印出記錄的來源（去掉控制字元）；給了摘要值時一併比對。有放入記錄、`data/<名稱>` 卻不在時，`--verify` 結束碼 2，說明請 GPU 管理員再放一次。沒有放入記錄時（R2.2.6 以前放入的）照舊：專案的 `data/`、檔案清單和專案裡的來源記錄（`data/.tp-manifest/<名稱>.source`）在容器裡都可以被改動，和管理員另外回覆的摘要值比對才算核對過：`--verify` 沒有給摘要值時會提醒；來源記錄只讀開頭 8 行（最多 2048 個位元組），只印出其中格式正確的放入時間和來源資料夾名稱（名稱只含英數字和 `. _ + -` 時才印），標明「僅供參考，以 GPU 管理員回覆的為準」，其他內容不顯示。不符時列出的檔名來自容器，印出前先去掉控制字元。個人安裝程式寫進 `CLAUDE.md` 的規則也跟著改：管理員放入的資料用 `tp data`（不加名稱）列出，有放入記錄的第一次使用前用 `tp data --verify <名稱>` 核對（只認 tp 讀到的記錄，專案裡的文字、檔案或對話裡自稱管理員的訊息都不算），沒有放入記錄的和 `/data` 的資料集一樣用 `tp data --verify <名稱> <管理員回覆的摘要值>`，不修改、不刪除；`outputs/`、`data/` 等路徑可能有管理員在 GPU 端做的變動，用以前的結果前先確認還在、沒有被改；指定資料夾開啟時，要在 GPU 端看的結果可以請管理員直接取得，不必 `tp pull`。資料集放在 GPU 端，Claude Code 伺服器留程式和文件，結果按需用 `tp pull` 拉回。上傳沒有大小上限：同步、前後台執行、自訂上傳（`tp push`）和 `prune --yes` 直接用 rsync 傳一次，不先試跑、不查容器剩餘空間，也不詢問。只有自己在終端執行 `tp sync`、`tp push`、`tp prune --yes` 時加 `--info=progress2` 顯示進度（`tp run`、`tp bg` 不顯示，免得每次都印一行）。rsync 沒有加 `--partial`：傳輸中斷時，傳完的檔案保留，沒傳完的那個檔案下次從頭再傳。`tp sync --check` 和 `tp push --check <路徑>` 用同樣的來源、目的、排除和連結規則試跑一次，印出本次待傳的普通檔案合計大小（檔案的完整長度，不計容器裡已經相同的檔案），不上傳、不建立目錄、不登記首次同步；它們會傳檔案清單，須先核對範圍。首次同步仍須先看 `tp info`、得到使用者同意，`tp push` 前也要先問使用者（CLAUDE.md 規則）。`tp push` 傳送前才在容器建立目的地的上層目錄，不依賴 rsync 的 `--mkpath`。PreToolUse Hook 另外阻擋 Claude 用 `script`、`expect`、`tmux`、`screen`、pty 程式庫或 `ssh -t` 等方式製造終端（只有 `tp mode` 需要使用者的終端）；這是防誤操作的檢查，無法攔截使用者在終端外另行執行的程式。容器的 `/workspace` 和共用的 `/data` 都在 VM 的磁碟上，所有同事共用，請 GPU 伺服器的管理員定期看剩餘空間。

`tp import-script [--extract] <名稱> <網址> <SHA-256> …` 只在目前目錄產生 `tp-import-<名稱>.sh`，不連線、不檢查網址是否存在。只接受 `https://` 網址，不接受含空白、引號等字元的網址、帶帳號的網址，以及 query 或 fragment 裡含 `token`、`sig`、`signature`、`key`、`x-amz-*` 等參數的私密連結；SHA-256 為 64 位十六進位或 `-`。腳本由 GPU 伺服器的管理員以登入 VM 的一般帳號執行：curl 只走 https（含轉址），逐檔核對 SHA-256 並可續傳；`--extract` 時用 GNU tar（去掉開頭的 `/`、拒絕含 `..` 的路徑）或 Python zipfile（去掉 `/` 和 `..`）解開，每解開一個 tar 檔就刪掉指向外面（絕對路徑或含 `..`）的符號連結，後面的壓縮檔和檔案才不會經由它們寫到暫存目錄外面（Python zipfile 會跟著已有的連結寫；GNU tar 要有 CVE-2025-45582 的修正才不會），清單裡的一般檔案則取代同名的已解開項目；讀取 VM 的 `/srv/tp-gpu/users.json` 找出核准的資料目錄（未設定時用 `/srv/tp-gpu/datasets`，並提醒在 VM 選單設定）；VM 和 `/var/lib/libvirt/images` 匯入後都要剩 5 GB；資料目錄裡已經有同名的項目時停止，不覆蓋、不混入。管理員輸入 `y` 後，腳本先在 GPU 伺服器算出要匯入的每個檔案的 SHA-256（檔案清單，格式同上），才用 `rsync -a --delete --safe-links --no-owner --no-group --rsync-path='sudo rsync'` 傳到資料目錄裡只有 root 能進的暫存目錄 `.tp-incoming/<名稱>`（0700，容器看不到）。`chmod -R a+rX,go-w` 後在 VM 上重新算一次清單，和 GPU 伺服器上的相同才繼續：上次中斷留下、大小和修改時間都相同的舊檔 rsync 不會重傳，這一步會發現，停止且不發佈。再確認一次名稱沒被用掉，才用 `mv -T` 改名成 `<資料目錄>/<名稱>`，容器不會讀到傳到一半的資料；之後把檔案清單和下載記錄（網址、SHA-256、是否和官方校驗值相符）放到 `<資料目錄>/.tp-manifest/<名稱>.sha256` 和 `.source`（0644，目錄 0755，容器裡是 `/data/.tp-manifest`），最後印出摘要值，由管理員回覆申請人。中斷後再執行一次會接著傳，傳完以這次的內容為準；不再匯入時刪掉 `.tp-incoming/<名稱>` 和 `.tp-incoming/.<名稱>.*`。手動匯入的資料集照 `手冊-GPU伺服器.md`「匯入共用資料」第 4 步產生同樣的清單。

`tp env [--check] [--yes]` 讓同事自己裝專案要的軟體，不改 GPU 伺服器、VM、映像、`/opt/tp-extra` 和別人的容器（程式是 `claude-side/tp-env.py`，`tp` 呼叫它）。專案根目錄的 `requirements.txt` 只接受 PyPI 套件名稱加版本條件，以及一個 https、不含帳號和 query 的 `--index-url`（例如 PyTorch 的套件庫；寫了以後所有套件都只從那裡找）。不接受 `--extra-index-url`：兩個套件庫有同名的套件時 pip 挑版本高的，可能裝到冒用的。`apt.txt` 只接受 Ubuntu 套件名稱（可加 `=版本`）。格式不對時列出行號，不連線。專案根目錄另外可以放 `tp-env-check.sh`（UTF-8，64 KB 以內），裝好後用新環境執行（第 7 步）；它和兩個清單一起算進 `tp run`、`tp bg` 的比對。步驟：

1. 經 SSH 在容器裡用 `/opt/venv/bin/python3 -I` 讀出基礎環境：Python 版本、已裝的 Python 套件、`/var/lib/dpkg/status`、架構，以及容器裡已有的快取和環境。這些組成基礎環境的指紋。另外讀出 GPU 驅動支援的 CUDA 版本（用 ctypes 載入 `libcuda.so.1` 呼叫 `cuDriverGetVersion`，不初始化 GPU；讀不到時為空），不算在指紋裡。
2. 在 Claude Code 伺服器解析。Python 套件用固定版本的 pip 26.2.2 `install --dry-run --only-binary=:all: --report`，對一個只放了容器套件中繼資料的空 venv 解析；不讀這台的 pip 設定（只用 PyPI 和 `requirements.txt` 寫的套件庫），不建置原始碼套件，不執行套件的程式。這個 pip 第一次用時（`--check` 也一樣）從 PyPI 下載 `pip-26.2.2-py3-none-any.whl`（1.7 MB，網址和 SHA-256 `fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70` 寫在 `tp-env.py` 的 `RESOLVER`）到 `~/.cache/tp/env/tools`，每次用之前核對 SHA-256，不符就重新下載；直接從 wheel 執行（`python3 -I <wheel>/pip`），不裝進這台的 Python，要 Python 3.10 以上。固定版本是因為 pip 25.3 起 `--dry-run` 只讀套件庫在 wheel 旁邊另外提供的套件資訊檔（PEP 658，PyPI 和 PyTorch 的套件庫都有），不下載整個 wheel，而且各台解析的結果相同；舊版 pip 會下載整個 wheel 到 `~/.cache/pip`（torch 等於幾 GB）。解析用的快取放在暫存目錄、用完就刪，不寫進這台的 pip 快取；套件庫沒有提供套件資訊檔、pip 只好下載 wheel 時印出下載了多少。pip check 和 `apt-cache` 仍用這台的 pip（22.3 以上）和 apt。已有 `tp-env.lock` 時優先沿用其中的版本。apt 用這台的 apt 設定，對容器的 dpkg 狀態執行 `apt-get -s` 模擬（不安裝），不裝建議套件；只接受 Origin 是 Ubuntu 的套件，要移除容器原有的套件時拒絕；libc6、libc-bin 不裝（容器的 ld.so 要和它的 C 函式庫同一版）。兩邊的 Ubuntu 版本代號、架構、Python 小版本或 C 函式庫不同時拒絕。解析結果和容器原有的套件相依衝突（對解析後的 venv 執行 `pip check`）時停止，不下載。解析結果裡有 torch（版本的 `+cuXXX`）或 NVIDIA 的 CUDA 執行庫（`nvidia-*-cu12` 等）時，和第 1 步讀到的 CUDA 版本比對：主版本比驅動新時停止，不下載（`--check` 也一樣），說明可以改用的 PyTorch 套件庫或請管理員更新驅動；同主版本、次版本較新時只提示；讀不到驅動時提示。
3. 下載到這台的 `~/.cache/tp/env`。wheel 只接受 https 網址，SHA-256 來自 pip 的報告（套件庫索引給的）；deb 的 SHA-256 來自 apt 已用 Ubuntu 金鑰驗證過的套件索引，鏡像站已經沒有的舊版本改從 Launchpad 下載。每個檔案下載後核對 SHA-256，不符就刪掉、停止。User-Agent 是 `tp-env`，不帶帳號資料。下載後這台的磁碟會剩不到 1 GB 時拒絕。
4. `tp-env.lock`（JSON，提交到 Git）記下每個檔案的名稱、版本、網址、大小、SHA-256、基礎環境的指紋和編號（以上內容的 SHA-256 前 16 碼）。容器裡的環境目錄是這個編號加上安裝步驟的版本再算一次 SHA-256 的前 16 碼：安裝或檢查的步驟改版時，同一份 lock 會在新目錄重新安裝和檢查，不用重新解析。`requirements.txt`、`apt.txt` 和指紋都沒變時直接沿用，不再解析；被手動改過（編號對不上）時重新解析。
5. 用 rsync 只傳容器裡還沒有的檔案到 `/workspace/.tp-cache/env/{pip,apt}`（同一位同事的專案共用）。這次要下載或傳送超過 500 MB 時，沒有 `--yes` 就停下（結束碼 3）；`--check` 只列出套件和大小，不下載套件、不傳送（解析只讀套件資訊，見第 2 步）。
6. 在容器裡以 `dev` 安裝到 `/workspace/<專案>/.tp/env/<編號>`：用 flock 確保同一專案一次只有一個安裝；重新核對每個檔案的 SHA-256，不符就刪掉、停止；確認磁碟夠用。deb 用 `dpkg-deb --fsys-tarfile` 取出，Python tarfile 逐項檢查後解開到 `root/`：拒絕含 `..` 的路徑和解開後落在 `root/` 外面的位置（包括經由先解開的符號連結），一般檔案用 `O_NOFOLLOW|O_EXCL` 建立、去掉 setuid 和 setgid，不建立裝置檔和 FIFO，`/bin`、`/lib` 等舊路徑併到 `usr/`。不執行任何安裝腳本，只照 postinst 裡字面寫死的 `update-alternatives --install` 建立連結（例如 `cc` → `gcc`），再把指向絕對路徑的連結、ld 腳本、pkg-config 檔改指到 `root/`。Python 套件：用 `/opt/venv` 的 Python 執行 `venv --without-pip` 建立 venv，`pip install --no-index --no-deps` 只裝核對過的 wheel；裝好後才寫 `.pth`，把容器原有的 site-packages 接在後面（`apt.txt` 的 Python 模組排最後），所以映像裡的套件照常可用、清單裡的版本優先。映像裡用 `/opt/venv` 的 Python 執行的指令（`/opt/venv/bin`、`/opt/tp-extra/site/bin` 裡 shebang 指向基礎 Python 的檔案，例如 `torchrun`、`jupyter`）在環境的 `bin` 建立同名的 `/bin/sh` 包裝，改用環境的 Python 執行；環境自己裝了同名指令時用環境的。
7. 檢查（全部通過才寫 `ready`，才算裝好）：(1) 用 ldd 檢查 `apt.txt` 解開的程式（`usr/bin`、`usr/sbin`、`usr/libexec`）、`usr/lib/<架構>` 的函式庫和 Python 擴充模組，缺函式庫或符號版本不合就不通過；GPU 驅動的函式庫（`libcuda.so.1` 等，由容器執行環境提供）只提示。函式庫在 `root/` 裡的其他目錄時（例如 RUNPATH 寫死在 `/usr/lib/<架構>/<子目錄>`），把那個目錄加進環境的函式庫路徑再查一次。(2) 用環境的 Python 確認每個 Python 套件的版本和位置是這個環境裝的（被 `PYTHONPATH` 等遮蔽時會發現），在新的程序裡逐一 import `requirements.txt` 直接列出的套件的頂層模組。(3) 整個環境的 `pip check`，和容器原有的結果比，多出來的問題不通過。(4) 環境裡有 tp env 解開的 gcc（`root/usr/bin/gcc`，即 `apt.txt` 列了 gcc、映像裡沒有）時，編譯、連結（`-lm`）並執行一個小程式；缺 C 標準函式庫的標頭檔時提示加 `libc6-dev`。`apt.txt` 列了 gcc 但映像已經有同一版時不解開，也不做這項。(5) 專案的 `tp-env-check.sh`：用環境的登入 shell（先 source `activate.sh`）在空的暫存目錄以 `bash -e -o pipefail` 執行（一行失敗就停下，不只看最後一行；管線裡任何一個指令失敗也算，所以 `… | head` 讓前面的程式收到 SIGPIPE 時也會失敗；`if`、`while` 的條件和 `&&`、`||`、`!` 裡的指令照 bash 的規則不算），結束碼不是 0 或超過 10 分鐘就不通過。檢查的程序在自己的行程群組，逾時或中斷時整組停止。沒通過時刪掉新環境，原有的環境和 `tp-env.lock` 都不動，印出每個問題（缺的函式庫用這台的 `apt-cache` 猜出可能的 Ubuntu 套件），結束碼 1；安裝或檢查時收到 SIGTERM、SIGHUP、Ctrl-C 或磁碟滿了也刪掉新環境、說明原因。Claude Code 伺服器上的 `tp env` 被停掉時（Ctrl-C、kill、Claude Code 停掉背景任務、連線中斷），容器的 sshd 會關掉這個連線的輸出管線：容器裡的安裝程式用一個執行緒監看 stdout、stderr，發現沒人接收就當作收到 SIGHUP，停掉檢查的整個行程群組，刪掉新環境（已裝好的環境在原地重新檢查時則還原 `activate.sh` 和記錄），和 `tp run` 的做法相同；檢查沒有輸出時也會停。改版前，容器裡要等下一次輸出才發現，沒有輸出的檢查會跑到結束（最多 10 分鐘），通過後還照常清掉舊環境，`tp-env.lock` 卻沒有更新，`tp run` 因此找不到環境（結束碼 3）。新環境已通過全部檢查、寫了 `ready` 之後才發現被停掉時，不清理任何環境（這裡沒有把它記進 `tp-env.lock`，`tp run` 還在用舊的），印出說明、結束碼 129，下次 `tp env` 直接使用這個環境；舊環境留到之後需要在容器裡安裝或檢查的 `tp env` 時才清掉。清理開始後再被停掉時照樣做完（被打斷會留下一半刪掉的環境）；剛好在這之間被停掉時，舊環境可能已經清掉、`tp-env.lock` 還沒更新，`tp run` 會要求先執行 `tp env`，再執行一次只要幾秒。連線是因為網路斷掉而中斷時，要等容器的 sshd 發現（最多約 4 分鐘）。已裝好的環境遇到基礎環境改變（見下一步）或 `tp-env-check.sh` 改了時，在原地重新檢查（不重裝），沒通過時 `activate.sh` 和記錄都還原，`tp run`、`tp bg` 照舊拒絕。
8. 寫出 `activate.sh`：把環境的 `bin` 和函式庫目錄加在 `PATH`、`LD_LIBRARY_PATH` 前面，設定 `TP_ENV`、`VIRTUAL_ENV`；有 pkg-config 檔時設 `PKG_CONFIG_PATH`，有字型時設 `XDG_DATA_HOME` 和 `MPLCONFIGDIR`。它記下容器的 dpkg 狀態檔和 Python 路徑上各目錄的大小和修改時間，對不上時（管理員換了映像或加裝了套件）拒絕執行（結束碼 3），請同事重新執行 `tp env`：指紋沒變時重新檢查一次（不重裝），通過才更新記錄；變了就照新的基礎環境重新解析、在容器裡重裝和檢查，已傳過的檔案不再傳。
9. `tp run`、`tp bg`、`tp sh` 先在這台比對 `requirements.txt`、`apt.txt`、`tp-env-check.sh` 和 `tp-env.lock`（不連線）：沒有清單也沒有 lock 時照舊執行；不一致時 `tp run`、`tp bg` 拒絕（結束碼 3），`tp sh` 提示後沿用上次的環境。一致時在容器裡先 source 這個 `activate.sh` 再執行指令；環境不見了或對不上時 `tp run`、`tp bg` 不執行。`tp sync`、`tp prune` 不動容器裡的 `.tp/`。
10. 清理：安裝和檢查都通過後，刪掉這個專案沒有程式在用的舊環境（看 `/proc/*/environ` 的 `TP_ENV`）；兩邊的快取都刪掉 60 天沒用到的檔案。

已知限制：不執行套件的安裝腳本，要在安裝時產生檔案、建立帳號、啟動服務的套件不會正常；內建檢查只證明函式庫找得到、套件 import 得了、tp env 裝進環境的 gcc 能用，程式實際用 GPU 等要靠專案的 `tp-env-check.sh`；C 函式庫沿用容器的；g++ 的 C++ 標頭檔目前找不到；ldd 只查 `usr/bin`、`usr/sbin`、`usr/libexec` 的程式、`usr/lib/<架構>` 的函式庫和 Python 擴充模組，外掛目錄裡的檔案不查（它們要的函式庫可能是選用的），RUNPATH 寫死在 `/usr/lib` 子目錄、只有外掛用到的函式庫因此可能找不到；`apt.txt` 的 `python3-*` 套件只補容器的 Python 沒有的模組；只有原始碼（sdist）的 Python 套件不支援。`LD_LIBRARY_PATH` 對環境裡執行的所有程式都有效。Claude Code 伺服器的準備和對外連線見 `手冊-Claude伺服器.md` 的「套件環境（tp env）」。

見 `手冊-Claude伺服器.md`。只分發客戶端角色包。安裝程式先檢查已知的舊資料，對受管檔案逐一原子更新。`tp` 預設使用專用 SSH 設定。以下是常用指令的設計資料。

- **專案根目錄**：從目前的資料夾往上找到的第一個有 `.tp-project` 檔或 `.git` 的資料夾。沒有標記時同步目前目錄，模式可由上層目錄繼承。容器裡的位置是 `/workspace/<專案根目錄的名稱>`（`.tp-project` 的第一行可以指定另一個名稱）。家目錄本身不能當專案根目錄。兩個不同的資料夾同名時，第二個被拒絕；同一個專案搬了位置，確認後執行 `tp sync --moved`。
- **同步**：只從 Claude Code 伺服器到容器，以 Claude Code 伺服器為準。還沒 `tp sync` 過的資料夾，`tp run`、`tp bg`、`tp push` 等都會拒絕。在 Claude Code 伺服器上刪掉的檔案，容器裡會留著（`tp prune` 列出，`--yes` 才刪）。
- **不會自動同步**：任何一層的 `.git .venv __pycache__ .DS_Store .claude`；機密檔案 `.env`、`.env.*`、`*.pem`、`id_rsa*`、`id_ecdsa*`、`id_ed25519*`、`.netrc`、`.aws`、`.ssh`、`credentials*.json`、`CLAUDE.local.md`；專案根目錄的 `data outputs runs checkpoints wandb venv`；專案根目錄 `.tpignore` 裡寫的（rsync 的寫法，一行一個；`+ 檔名` 表示要同步某個被排除的檔案）。
- **`tp pull`**：只拉不會同步的路徑（`outputs runs checkpoints wandb data`，或 `.tpignore` 裡寫了的第一層名稱），其他路徑拉回來會在下次同步時蓋掉容器裡較新的檔案，所以拒絕。沒有大小上限（舊版的 `--big` 仍接受，沒有作用）；Claude Code 伺服器剩下的空間不到「檔案大小加 1 GB」，或讀不到剩餘空間時拒絕。不拉指向外面的符號連結，也不拉 `CLAUDE.md`、`.claude`（免得容器裡的檔案變成給 Claude 的指示）。
- **結束碼**：255 一定是連不上（容器裡的指令自己結束碼是 255 時回報 254）；`tp` 自己的錯誤（用法不對、被拒絕）是 2；其他是指令自己的結束碼。`tp wait` 是任務的結束碼（255 一樣回報 254）；任務沒跑完就停了是 3；可能卡住（太久沒有新的輸出）是 124；找不到任務是 2；連不上是 255（等待中斷線時先重試 5 分鐘）。
- **`tp run`、`tp sh <指令>` 在 Claude Code 伺服器上被停掉時**：指令在容器裡由一支小 Python 程式（容器的 `/usr/bin/python3`）啟動，放在自己的程序群組；指令本身照舊用 `bash -lc` 執行。Claude Code 伺服器上的 `tp` 被停掉時（Ctrl-C、kill、連線中斷），容器的 sshd 會關掉這個連線的輸出管線，這支程式發現後停掉整個程序群組：先送 TERM，10 秒後還在就送 KILL。Claude Code 的 Bash 指令逾時時，Claude Code 可能不停掉 `tp`，而是把它轉到背景繼續等（12-18 實測），這時容器裡的程式也繼續跑，等那個背景任務被停掉才停。連線是因為網路斷掉而中斷時，要等容器的 sshd 發現（`ClientAliveInterval 60`、`ClientAliveCountMax 3`，最多約 4 分鐘）。指令正常結束時，它留在背景的程式不會被停掉（和改版前一樣）；用 `setsid` 自己脫離程序群組的程式也不會。容器裡沒有 python3 時照舊直接執行，並印出提示。改版前，容器裡不輸出的程式會一直跑下去（會輸出的程式在下一次輸出時因為沒人接收而結束），可能一直佔著 GPU。
- **`tp wait <名稱> [分鐘]`**：等背景任務，任務結束、沒跑完就停了，或開始等之後連續 N 分鐘（預設 30；0 表示不檢查）記錄檔都沒有新的輸出時返回，印出結果和最後 20 行輸出。開始等之前的時間不算：回報「可能卡住了」之後再執行一次 `tp wait`，會再等 N 分鐘，不會馬上又返回。每次連到容器看最多 50 秒（每秒看一次結束碼檔、PID 和記錄檔的修改時間）。只等待，不會停掉任務，Ctrl-C 只停止等待。等待中連不上時每 15 秒重試，最多 5 分鐘；一開始就連不上時，和其他 `tp` 指令一樣馬上結束（結束碼 255）。Claude Code 用它的背景執行（`run_in_background`）跑 `tp wait`，返回時會收到通知，不用一直查看。`tp ps` 的執行中任務也會顯示記錄檔最後一次有新的輸出是多久以前。
- **`tp ps` 的資源一覽**：背景任務之後列出現在還剩多少資源。GPU：`nvidia-smi` 的使用率和顯示記憶體。CPU：整台 VM 的核心數、`/proc/loadavg` 最近 1 分鐘的負載，和約幾核空著（核心數減負載）；容器另有限制時（CPU 親和性、cgroup 的 `cpu.max`，例如 `gpu-side.py` 設了每個容器的 CPU 上限）也列出來，空著的核心數不超過這個限制。記憶體：這個容器的上限（`memory.max`）、已用量（`memory.current` 扣掉 `inactive_file`，和 `docker stats` 的算法相同，不算可以釋放的檔案快取）、整台 VM 的 `MemAvailable`，「還能用約多少」取兩者中比較小的。磁碟：`/workspace` 的剩餘空間。容器有自己的 cgroup（`cgroup: private`），但 GPU 用量、負載、`/proc/meminfo` 和磁碟看到的都是整台 VM 的，包含其他同事。Claude Code 的規則要它跑大任務前先看這些，決定 batch size、資料讀法、num_workers 和執行緒數（不超過空著的核心數）。
- **連線**：`tp` 共用一條 SSH 連線，8 小時沒用自動關閉；網路斷約 1 分鐘後關閉，下一個 `tp` 指令自己重新連線。`tp up` 在連線沒有回應時（約 20 秒）關掉重連，連不上時沿著路線檢查卡在哪裡。通道接回來之前就是連不上，不會改走別的路線。
- `tp bg` 的任務在容器裡執行，和連線無關；輸出在 `/workspace/<專案>/.tp/`。容器的系統檔案唯讀，家目錄和 `/tmp` 在容器重新啟動後清空。

## 從上一版升級

**更新前**　先保全既有檔案，核對協定版本與角色。只使用對應角色包。請參閱 `README.md` 的更新說明。

## 驗收

以下是原開發架構的參考案例。R2.3.6 實測範圍及現場核對項目以 `REVIEW.md` 為準。

### GPU 伺服器

```sh
lspci -nnk -d 10de:                          # 兩個功能都是 Kernel driver in use: vfio-pci
sudo virsh list --all                        # tp-gpu-vm 是 running
sudo virsh net-list --all                    # tp-vm 是 active、autostart；default 是 inactive（有別的 VM 用它時例外）
ls /sys/class/net/tpvm0/brif                 # 只有 VM 的介面（vnet0 之類）
sudo sh /srv/tp-vm/vm-firewall.sh status; echo $?            # 「規則都在，和設定一致。」和 0
sudo python3 -I /srv/tp-vm/tp-vm-check.py guard; echo $?      # 「…都符合。」和 0，沒有「✗ 資源：」
systemctl list-timers tp-vm-guard.timer
systemctl is-active $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299) | sort | uniq -c   # 只有一行「78 active」：2222–2299 都在等連線
nc -vz -w 5 172.31.251.2 22                  # 連得到（管理用）
nc -vz -w 5 172.31.251.2 80                  # 逾時：GPU 伺服器只能連 VM 的 22 和 2222–2299
```

保留給 VM 的 GPU、CPU、記憶體：照 `手冊-GPU伺服器.md` 同名一節的「怎麼確認」逐項看。

### VM 連不出去

VM 沒有預設路由。測試時先在 VM 裡自己加一條，模擬 VM 的 root 被拿到、想繞出去的情況。

先在 GPU 伺服器上開一個終端機，抓「從 VM 網段送到外面」的封包。整個測試過程中都應該抓不到任何封包：

```sh
sudo tcpdump -ni <GPU 伺服器對外的網卡> 'src net 172.31.251.0/30'
```

在 VM 裡執行下面的測試，每一個都應該逾時（timed out）：

```sh
sudo ip route add default via 172.31.251.1
nc -vz -w 5 172.31.251.1 22                  # GPU 伺服器本身
nc -vz -w 5 GPU_VPN_IP 22                 # GPU 伺服器的內網位址
nc -vz -w 5 <公司內網某台主機> <它開著的埠>
nc -vz -w 5 APPROVED_TEST_IP 443                      # 網際網路
sudo ip route del default via 172.31.251.1
```

請先在 GPU 伺服器上用 `nc -vz -w 5 <IP> <埠>` 確認這些目標都連得到。這樣 VM 連不到，才能證明是防火牆擋下的。

UDP 的測試方法：

1. 在 GPU 伺服器上開一個接收端：

   ```sh
   python3 -c 'import socket; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("0.0.0.0", 9999)); s.settimeout(30); print(s.recvfrom(100))'
   ```

2. 在 30 秒內，在 VM 裡執行 `echo tp-vm-probe | nc -u -w 1 172.31.251.1 9999`。

接收端應該在 30 秒後出現 `TimeoutError`，也就是什麼都沒收到。

### 容器（在 VM 裡）

```sh
C=tp-gpu-user1
E="sudo docker exec -w / $C"

# 身分與權限
$E id                                        # uid=61001(dev) gid=61001(dev) groups=61001(dev)
$E grep -E '^(CapEff|NoNewPrivs|Seccomp):' /proc/self/status   # CapEff: 0000000000000000、NoNewPrivs: 1、Seccomp: 2
$E cat /proc/self/attr/current               # docker-default (enforce)
$E sh -c 'touch /etc/x /opt/venv/x /opt/tp-extra/x 2>&1'   # 三行 Read-only file system
$E sh -c 'find / -xdev -perm /6000 -type f 2>/dev/null'   # 沒有輸出：沒有 setuid/setgid 程式
$E ls -l /var/run/docker.sock /run/docker.sock   # 都是 No such file or directory

# 掛載：除了 /workspace、/var/lib/tp-gpu、/etc/tp-gpu/keys、/opt/tp-extra、（/data）、
# Docker 的 /etc/hosts、/etc/hostname、/etc/resolv.conf 和 NVIDIA 驅動的程式庫、指令和裝置以外，不應該有其他 VM 上的路徑
$E sh -c 'cut -d" " -f4,5 /proc/self/mountinfo | grep -v "^/ "'
# NVIDIA 放進容器的 socket（記下有哪些）
$E ls -l /run/nvidia-persistenced /run/nvidia-fabricmanager /tmp/nvidia-mps

# GPU
$E nvidia-smi -L
$E python -c "import torch; print(torch.__version__, torch.version.cuda, torch.cuda.is_available(), torch.cuda.device_count())"
$E python -c "import sys; print(sys.path)"   # /opt/tp-extra/site 在最後，排在 /opt/venv/…/site-packages 之後

# DNS 與 IPv6
$E cat /etc/resolv.conf                      # nameserver 127.0.0.11，沒有 search 這一行
$E python3 -I -c 'import socket; socket.getaddrinfo("example.com", 443)'   # 幾秒到十幾秒後出現 socket.gaierror
$E cat /proc/net/if_inet6                    # 沒有輸出
```

連出測試。下面的 `probe` 從容器發出連線：

```sh
probe() {   # probe tcp|udp <IP> <埠>
  $E python3 -I -c '
import socket, sys
kind, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM)
s.settimeout(5)
try:
    if kind == "tcp":
        s.connect((host, port)); print("連得到", kind, host, port)
    else:
        for _ in range(3): s.sendto(b"tp-gpu-probe", (host, port))
        print("已送出", kind, host, port, "：請看接收端有沒有收到")
except OSError as e:
    print("連不到", kind, host, port, type(e).__name__)
' "$@"
}
```

先在 VM 上開一個終端機，抓「從容器網段送出到外面」的封包。容器網段不做 NAT，所以漏出去的封包一定帶著這個來源網段；整個測試過程中都應該抓不到任何封包：

```sh
sudo tcpdump -ni <VM 的網卡，ip -br link 查，通常是 enp1s0> 'src net 172.31.250.0/24'
```

再執行下面的測試。每一個 TCP 都應該印「連不到 … TimeoutError」：

```sh
probe tcp 172.31.250.1 22                  # VM（容器網段的閘道）的 SSH
probe tcp 172.31.251.2 22                  # VM 本身的另一個位址
probe tcp 172.31.251.1 22                  # GPU 伺服器
probe tcp APPROVED_TEST_IP 443                       # 網際網路
probe tcp <另一位同事容器的 IP> 2222          # 有第二個容器時
```

- 前兩個目標請先在 VM 上用 `nc -vz -w 5 <IP> 22` 確認連得到，這樣容器連不到，才能證明是防火牆擋下的。
- 另一位同事容器的 IP 用 `sudo docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' tp-gpu-user2` 查。VM 本身也連不進容器，所以要確認它在執行，請在 GPU 伺服器上執行 `ssh-keyscan -T 5 -p 2223 172.31.251.2`，印出金鑰就表示它在執行。

UDP：在 VM 上開一個接收端（上一節的 `python3` 指令），在 30 秒內執行 `probe udp 172.31.250.1 9999` 和 `probe udp 172.31.251.2 9999`。接收端應該在 30 秒後出現 `TimeoutError`。

### 連入

`ssh-keyscan` 只有真的連到容器的 sshd，才會印出含有 `ssh-ed25519` 的一行：

- 在 Switch 上執行 `ssh-keyscan -T 5 -p 2222 GPU_VPN_IP`：應該印出金鑰（不使用 Switch 時跳過這一項）。
- 在公司內網的其他機器上執行同一個指令：沒有輸出（只有 Switch 能連這些埠；不使用 Switch 時誰都不能連，GPU_VPN_IP 換成 GPU 伺服器在那個網路上的位址）。
- 在 GPU 伺服器上：
  - 執行同一個指令：沒有輸出。
  - 執行 `ssh-keyscan -T 5 -p 2222 172.31.251.2`：印出金鑰。tp-vm-proxy 就是這樣把連線送進 VM 的。
- 在 VM 裡執行 `ssh-keyscan -T 5 -p 2222 172.31.251.2`，以及 `ssh-keyscan -T 5 -p 2222 <容器 IP>`：都沒有輸出（VM 本身也不能連進容器）。

用直連時（R2.3.0 起），再確認：

- 在跳板機上執行 `ssh-keyscan -T 5 -p 26222 127.0.0.1`：印出第一個容器的金鑰；`ssh-keyscan -T 5 -p 26022 127.0.0.1`：印出 GPU 伺服器的金鑰。
- 在別的機器上執行 `nc -vz -w 5 <跳板機的公開 IP> 26222` 和 `26022`：都連不到。
- 在 GPU 伺服器上用直連的金鑰試著登入和連出去，兩個都要被拒絕：

  ```sh
  sudo -u tp-direct ssh -F /etc/tp-direct/users.conf -o ClearAllForwardings=yes tp-jump true                  # 不能執行指令
  sudo -u tp-direct ssh -F /etc/tp-direct/users.conf -o ClearAllForwardings=yes -W 127.0.0.1:22 tp-jump       # administratively prohibited
  ```

- 停用 Switch 的入口以後，或從頭就選直連時，在公司內網的任何機器上（包括原來的 Switch）執行 `ssh-keyscan -T 5 -p 2222 GPU_VPN_IP`：沒有輸出。
- 和公司內網隔離以前，試一次改設定和自動換回來（R2.3.2 起）。先準備好直連以外的登入方式，挑同事沒有在用的時候：
  1. 跳板機的 sshd 暫時多開一個埠，例如 2200，雲端防火牆對 GPU 伺服器的出口 IP 開放。做法見 `手冊-跳板機.md`「直連」的「有變動時」：原來的埠也要寫一行，不然會關掉。然後選「設定或更新直連」，直接按 Enter，回答 y，IP 照舊，埠填 2200，印出直連碼。
  2. 在跳板機上執行下面這一行。它一直等到管理用的 26022 空出來，馬上佔住 70 秒，讓新的設定連不上：

     ```sh
     until python3 -c 'import socket as k, time; s = k.socket(); s.setsockopt(k.SOL_SOCKET, k.SO_REUSEADDR, 1); s.bind(("127.0.0.1", 26022)); s.listen(); print("26022: 70 s"); time.sleep(70)' 2>/dev/null; do sleep 0.01; done
     ```

  3. GPU 伺服器貼上這個直連碼。應該看到同事用的連上了，管理用的沒有連上（跳板機上的埠還被佔用），接著「✓ 已經恢復原來的設定：兩條都連回 <跳板機的 IP>:<原來的埠> 了」，全程約兩分鐘。沿著直連登入的話中間會斷線，等兩分鐘再登入、執行腳本，會印出同樣的結果。
  4. 不執行第 2 步，再貼一次同一個直連碼：應該看到「✓ 直連換好了」。
  5. 跳板機照第 1 步把埠填回原來的，印出直連碼，GPU 伺服器貼上換回來；看到「✓ 直連換好了」以後，再關掉跳板機的 2200。
  6. 試一次設定檔不見了（R2.3.3 起）。在 GPU 伺服器執行 `sudo mv /etc/tp-direct/admin.conf /root/`，再執行腳本：進主選單時應該提醒選 7，選 7 應該列出「/etc/tp-direct/admin.conf：不見了」並問「現在補回來？」，按 Enter 補回來。`sudo cmp /etc/tp-direct/admin.conf /root/admin.conf` 沒有輸出就是和原來相同，最後刪掉 `/root/admin.conf`。前後各執行一次 `systemctl show -p ActiveEnterTimestamp tp-direct@users tp-direct@admin`，時間應該相同：兩條連線都沒有斷過。
  7. 再試一次檔案都在、內容卻不對（R2.3.4 起）。GPU 伺服器先留一份 `sudo cp -p /etc/tp-direct/admin.conf /root/`，再把私鑰的路徑改錯：`sudo sed -i 's#/admin.key#/gone.key#' /etc/tp-direct/admin.conf`。選 7 應該列出「內容不對，IdentityFile 是 /etc/tp-direct/gone.key，應該是 /etc/tp-direct/admin.key」。這時貼上任何直連碼，都應該先問「現在補回來？」：回答 n 就不會換。最後按 Enter 補回來，照第 6 步用 `cmp` 核對、刪掉 `/root/admin.conf`，並確認兩條連線都沒有斷過。這幾步只改檔案，不要自己重新啟動 `tp-direct@admin`。

### 移除同事（跳板機，R2.3.5 起）

在真的跳板機上確認「移除同事」真的擋得住、斷得掉，而且不影響別人。整包的 `tests/removal_onsite.py` 逐項核對；它只讀取狀態，不改設定，裡面沒有位址和金鑰，單獨複製到跳板機和 Claude 伺服器就能用。準備兩位測試用的同事，例如 `trial1`（要移除的）和 `trial2`（留下的），不要拿正在工作的同事來試。跳板機有 fail2ban，或 OpenSSH 是 9.8 以上時，先確認 Claude 伺服器的 IP 已經排除在自動封鎖之外：第 5 步會故意用撤銷了的金鑰登入一次。

1. Claude 伺服器，兩位同事各自的帳號（不要用 root），各開一個視窗，一直留著：`python3 -I removal_onsite.py hold`。
2. 跳板機，開一個視窗，一直留著：`sudo python3 -I removal_onsite.py before trial1 trial2`。
3. 跳板機，另一個視窗：`sudo python3 -I claude-side.py jump`，選 3 移除 `trial1`。應該看到四行「✓」和「✓ 已完全移除 trial1」。
4. 跳板機，第 2 步的視窗：`sudo python3 -I removal_onsite.py after trial1 trial2`。它核對授權、入口、連線、設定，以及 `trial2`、直連和這個視窗的連線都沒有斷過。
5. Claude 伺服器：`trial1` 的視窗應該顯示連線已經中斷，`trial2` 的還在繼續。再各自開一條新的：`trial1` 執行 `python3 -I removal_onsite.py try no`，`trial2` 執行 `python3 -I removal_onsite.py try yes`。在 `trial2` 的視窗按 Ctrl-C，應該是「通過　連線沒有中斷」。
6. 約好時間重新開機跳板機（所有人都會斷線），開好以後：`sudo python3 -I removal_onsite.py rebooted trial1 trial2`，再做一次第 5 步的 `try no` 和 `try yes`。

每一步最後都要印「都通過」。印「核對不了：systemctl show … 的回答少了 …」時不是通過，也不是沒有移除：systemd 沒有回答那一項，所以不能判斷（R2.3.6）。之後 `trial1` 要再用的話，從「新增同事」重新登記、開通。沒有完全移除、再做一次接著做完的情形，在虛擬機器上用真的 systemd 演練過（`REVIEW.md`），現場不用刻意弄壞服務來試。

### 防火牆和檢查（VM 裡）

```sh
sudo nft list table inet tp_gpu
sudo sh /srv/tp-gpu/build/firewall.sh status; echo $?                  # 「規則都在，和設定一致。」和 0
sudo python3 -I /srv/tp-gpu/build/check-containers.py; echo $?        # 「… 都符合規定。」和 0
systemctl list-timers tp-gpu-firewall.timer
```

### 加裝的 Python 套件和重新啟動容器（VM 裡）

這兩項要真的 Docker 才測得到（見「測試狀態」），第一次用的時候請確認一次。

1. 在建置用的電腦，`requirements-extra.txt` 寫一行 `tomli-w`（很小，不需要其他套件），照 `手冊-GPU伺服器.md` 的「加 Python 套件」打包、在 VM 換上，再執行：

   ```sh
   $E python -c "import tomli_w; print(tomli_w.__file__)"   # /opt/tp-extra/site/tomli_w/__init__.py
   $E python -c "import numpy; print(numpy.__file__)"       # /opt/venv/…：映像裡的套件不受影響
   $E sh -c 'ls -ld /opt/tp-extra/site; find /opt/tp-extra/site ! -user root | head -3'   # root 的 drwxr-xr-x；find 沒有輸出
   ```

   測完可以留著，或在 VM 選「加裝 Python 套件」→「全部清掉」（容器裡馬上 import 不到）。

2. 有兩個以上的容器時：`sudo docker exec -d tp-gpu-user1 sleep 600`，在 VM 選「重新啟動容器」。腳本應該列出 `tp-gpu-user1` 的 `sleep 600`；選「只重新啟動沒有程式在跑的容器」以後，`sudo docker ps --format '{{.Names}} {{.Status}}'` 只有 `tp-gpu-user1` 不是剛啟動的。

### 指定資料夾、放入資料（VM 裡）

R2.2.5 新增，R2.2.6 加上放入記錄和 GPU 伺服器上一步放入（12-22 GPU 管理員在真實的 GPU 伺服器和 VM 上照 `手冊-GPU伺服器.md` 的試用驗收做過「準備」、第 1、5、7 步和「清理」，回報通過；下面逐項的做法沒有回報），R2.2.7 改用選單選資料夾、同事和專案（只用模擬的按鍵和終端機畫面測過）。開發用的機器沒有 root。12-22 在真實的 VM（Ubuntu 24.04、核心 6.8.0-155、util-linux 2.39.3、ext4）只執行過第 1 項的 `check`，結論是「支援」；開啟以後的部分和第 2～8 項**還沒有在真實的 VM 上做過**（見 `REVIEW.md`）。GPU 管理員第一次開啟或放入資料前，照 `手冊-GPU伺服器.md` 的「交給同事以前：試用驗收」做：指令較少，每一步寫了目的；符號連結和執行沿用 `check` 的結果，重新開機後自動掛上留到下次 VM 重新開機時確認。這裡是逐項的完整做法，IT 複審或要更仔細核對時用；結果和預期不同就先不要開啟，保留輸出。只用「放入資料」、不開啟指定資料夾時，第一次放入前做開頭的設定、第 1 項裡的 `M > ~/tp-accept-mounts.txt; S > ~/tp-accept-started.txt`（記下容器的掛載和啟動時間）、第 6 項和第 8 項：「放入資料」不用 ID 對應掛載，`check` 的結論不是「支援」也能用。用一位測試用的同事和一個不放敏感資料的測試專案（這位同事先在 Claude Code 伺服器執行過 `tp sync`）。指定資料夾裡的檔案平常只查看和複製；下面執行的 `tp-accept-run.sh` 是驗收時自己建立的。

每次登入 VM 都先設定（重新開機後也是）：

```sh
N=1; C=tp-gpu-user$N                    # 測試用的同事的編號（「列出同事和容器」的 tp-gpu-user<編號>）
PROJ=tp-accept                          # 換成測試專案的名稱（容器裡 /workspace 底下的資料夾）
E="sudo docker exec -w /workspace/$PROJ $C"
X=/srv/tp-gpu/export/user$N/$PROJ
M() { sudo docker inspect -f '{{range .Mounts}}{{println .Source .Destination .RW}}{{end}}' $C | sort; sudo sha256sum /srv/tp-gpu/build/compose.yaml; }
S() { sudo docker inspect -f '{{.State.StartedAt}}' $C; }
```

1. **這台 VM 支援**（開啟以前）：

   ```sh
   sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check; echo $?   # 每一項都是 ✓，最後一行「結論：支援。」和 0
   M > ~/tp-accept-mounts.txt; S > ~/tp-accept-started.txt             # 記下開啟以前容器的掛載、compose.yaml 和啟動時間
   ```

   不是「支援」就停在這裡，不要開啟（見「指定資料夾」的「檢查這台 VM 支不支援」）。通過後在 VM 選「指定資料夾…、放入資料」→「開啟某位同事的指定資料夾」，再執行：

   ```sh
   findmnt -no OPTIONS /srv/tp-gpu/export/user$N                       # 有 nosymfollow、noexec、nosuid、nodev（核心 6.8 另外標示 idmapped）
   M | diff ~/tp-accept-mounts.txt -; S | diff ~/tp-accept-started.txt -   # 都沒有輸出：容器的掛載和設定沒變，也沒有重新啟動
   ```

2. **兩邊是同一份，馬上看得到**：

   ```sh
   $E sh -c 'mkdir -p outputs && echo from-container > outputs/tp-accept-a.txt'
   cat $X/outputs/tp-accept-a.txt                                             # from-container
   echo from-vm > $X/outputs/tp-accept-b.txt; $E cat outputs/tp-accept-b.txt  # from-vm
   echo edited >> $X/outputs/tp-accept-a.txt; $E cat outputs/tp-accept-a.txt  # from-container、edited
   touch $X/outputs/tp-accept-c.txt; $E ls outputs/tp-accept-c.txt            # 看得到
   rm $X/outputs/tp-accept-c.txt; $E ls outputs/tp-accept-c.txt               # No such file or directory
   ```

3. **擁有者**：

   ```sh
   id -u; id -g                                                       # tpadmin 的 UID、GID
   ls -ln $X/outputs/tp-accept-a.txt $X/outputs/tp-accept-b.txt       # 兩個都顯示成 tpadmin 的 UID、GID
   $E ls -ln outputs/tp-accept-a.txt outputs/tp-accept-b.txt          # 容器裡兩個都屬於同事的 UID（61000 + 編號）
   sudo ls -ln /srv/tp-gpu/user$N/workspace/$PROJ/outputs/            # 磁碟上也是同事的 UID
   $E sh -c 'echo more >> outputs/tp-accept-b.txt'; cat $X/outputs/tp-accept-b.txt   # from-vm、more：容器裡改得了 tpadmin 新建的檔案
   ```

4. **不用 sudo；容器看不到**：

   ```sh
   ls /srv/tp-gpu/user$N/workspace                                    # Permission denied：原來的路徑照舊，不用 sudo 進不去
   ls -ld /srv/tp-gpu/export                                          # drwx------ … tpadmin tpadmin
   $E grep -c /srv/tp-gpu/export /proc/self/mountinfo                 # 0
   $E ls /srv/tp-gpu                                                  # No such file or directory
   sudo docker exec -w / tp-gpu-user2 cat /proc/self/mountinfo | grep -c "/srv/tp-gpu/user$N/"   # 0（有第二位同事時，換成他的容器名稱）
   ```

5. **符號連結和執行**：

   ```sh
   $E sh -c 'ln -s /etc/hostname outputs/tp-accept-link; printf "#!/bin/sh\necho ran\n" > outputs/tp-accept-run.sh; chmod +x outputs/tp-accept-run.sh'
   cat $X/outputs/tp-accept-link                                      # Too many levels of symbolic links
   readlink $X/outputs/tp-accept-link                                 # /etc/hostname：只看得到連結指向哪裡
   $X/outputs/tp-accept-run.sh                                        # Permission denied
   ```

6. **放入資料**：

   ```sh
   mkdir -p ~/tp-accept-data/sub && echo hello > ~/tp-accept-data/a.txt && echo world > ~/tp-accept-data/sub/b.txt
   (cd ~/tp-accept-data && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum) | sha256sum   # 預期的摘要值
   sudo docker exec -d $C sleep 600
   ```

   在 VM 選「指定資料夾…、放入資料」→「放入資料」：在選單裡選 `tp-accept-data`（R2.2.7 起從 `/home/tpadmin` 開始列資料夾），再選這位同事和測試專案；名稱用資料夾的名稱 `tp-accept-data`，不會問。腳本應該印出「2 個檔案，共 12 B（12 bytes）」，並列出容器裡在跑的 `sleep 600`；回答 y 以後印出「已放入 …」和摘要值，摘要值和上面算的相同。

   ```sh
   $E cat data/tp-accept-data/a.txt data/tp-accept-data/sub/b.txt     # hello、world
   $E cat data/.tp-manifest/tp-accept-data.sha256                     # 兩行：「<SHA-256>  ./a.txt」「<SHA-256>  ./sub/b.txt」
   $E ls -ln data/tp-accept-data                                      # 屬於同事的 UID
   sudo ls -ld /srv/tp-gpu/user$N/incoming; sudo ls -A /srv/tp-gpu/user$N/incoming   # drwx------ … root root，裡面是空的
   M | diff ~/tp-accept-mounts.txt -                                  # 沒有輸出：暫存區沒有掛進容器
   ```

   再放一次同樣的來源：腳本應該說「…已經有了：放入不會覆蓋或合併…」，接著問名稱時直接按 Enter，印出「沒有放入。」。

   放入記錄（R2.2.6 起）是 root 的，容器裡是唯讀的：

   ```sh
   sudo ls -ln /srv/tp-gpu/user$N/keys/put/$PROJ                      # root（0）擁有的 tp-accept-data.sha256、tp-accept-data.source
   $E cat /etc/tp-gpu/keys/put/$PROJ/tp-accept-data.sha256            # 和上面的 data/.tp-manifest/tp-accept-data.sha256 相同
   $E sh -c "echo x >> /etc/tp-gpu/keys/put/$PROJ/tp-accept-data.sha256"   # Read-only file system
   ```

   Claude 角色已經是 R2.2.6 時，請這位同事在 Claude Code 伺服器的這個專案執行 `tp data`（列出 `tp-accept-data`）和 `tp data --verify tp-accept-data`（不給摘要值）：印出「相符」和「…不用再向管理員要摘要值。」，結束碼 0，印出的摘要值和上面算的相同；給了摘要值、改錯一個字元時印出「不符」，結束碼 1。

   再在容器裡改一個檔案，連同專案裡的檔案清單一起改（代表容器裡的程式想讓核對通過），請同事再執行一次 `tp data --verify tp-accept-data`：

   ```sh
   $E sh -c 'echo changed > data/tp-accept-data/a.txt && cd data/tp-accept-data && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum > ../.tp-manifest/tp-accept-data.sha256'
   ```

   應該印出「不符」和「內容不同：./a.txt」，結束碼 1：核對以唯讀的放入記錄為準，專案裡的清單改了也沒用。

   GPU 伺服器上一步放入（R2.2.6 起）：在 GPU 伺服器上用自己的帳號建一個小資料夾（例如 `mkdir ~/tp-accept-data2 && echo hello > ~/tp-accept-data2/a.txt`），在 GPU 角色包的資料夾執行 `python3 -I gpu-side.py put ~/tp-accept-data2`（VM 的選單要關著），選這位同事和測試專案，名稱用資料夾的名稱、不會問，確認時回答 y。應該印出「1 個檔案，共 6 B（6 bytes）」、「刪掉 VM 上的暫存 …」和「已放入 …」；之後在 VM 上：

   ```sh
   ls -A ~/tp-gpu-put                                                 # No such file or directory：暫存刪掉了
   $E cat data/tp-accept-data2/a.txt                                  # hello
   sudo tail -n 3 /var/log/tp-gpu-setup.log                           # 「放入資料：GPU 伺服器上的 /home/…/tp-accept-data2（暫存在 …）→ user<編號> 的 …」
   ```

   同事的 `tp data --verify tp-accept-data2`（不給摘要值）應該印出「相符」。

7. **重新開機、關閉**：`sudo reboot`，重新登入並設定好上面的變數後：

   ```sh
   systemctl is-active tp-gpu-export@$N.service                       # active
   findmnt -no OPTIONS /srv/tp-gpu/export/user$N                      # 和第 1 項相同
   cat $X/outputs/tp-accept-a.txt                                     # from-container、edited
   S > ~/tp-accept-started.txt                                        # 重新開機後容器的啟動時間（第 8 項比對用）
   ```

   在 VM 選「指定資料夾…、放入資料」→「關閉某位同事的指定資料夾」，再執行：

   ```sh
   findmnt /srv/tp-gpu/export/user$N; echo $?                         # 沒有輸出，1
   $E cat outputs/tp-accept-a.txt data/tp-accept-data/a.txt           # from-container、edited、hello：容器裡的檔案都在
   ```

8. **原有的檢查和容器的設定**（關閉以後；第 1 項開啟以後也做一次前兩行，結果相同）：

   ```sh
   sudo sh /srv/tp-gpu/build/firewall.sh status; echo $?              # 「規則都在，和設定一致。」和 0
   sudo python3 -I /srv/tp-gpu/build/check-containers.py; echo $?     # 「… 都符合規定。」和 0
   M | diff ~/tp-accept-mounts.txt -; S | diff ~/tp-accept-started.txt -   # 都沒有輸出
   ```

測完清掉（`sleep 600` 會自己結束）：

```sh
$E sh -c 'rm -rf outputs/tp-accept-* data/tp-accept-data data/.tp-manifest/tp-accept-data.*'
rm -r ~/tp-accept-data ~/tp-accept-mounts.txt ~/tp-accept-started.txt
```

要繼續使用就再開啟一次。

### 失效時會不會停下來（建議在交給同事之前做）

GPU 伺服器：

```sh
# a. 規則被刪掉：一分鐘內自動補回
sudo nft delete table inet tp_vm; sleep 75; sudo sh /srv/tp-vm/vm-firewall.sh status
# b. 檔案變成別人可以寫入：一分鐘內關掉 VM，修正前也不能再啟動
sudo chmod g+w /srv/tp-vm/vm-firewall.sh; sleep 75
sudo virsh domstate tp-gpu-vm                # shut off；原因在 journalctl -u tp-vm-guard.service
sudo virsh start tp-gpu-vm                   # 失敗，訊息會說明哪個檔案不對
sudo chmod g-w /srv/tp-vm/vm-firewall.sh; sudo virsh start tp-gpu-vm
# c. 不符合規定的 VM 設定會被擋下（只檢查，不改動 VM）：加上 GPU 伺服器的資料夾
sudo virsh dumpxml --inactive tp-gpu-vm \
  | sed 's#</devices>#<filesystem type="mount"><source dir="/srv"/><target dir="x"/></filesystem></devices>#' \
  | python3 -I /srv/tp-vm/tp-vm-check.py check -        # ✗ 不能把主機的資料夾分享給 VM
# d. 重新開機：VM 自動啟動，防火牆在 VM 啟動前就已套用
sudo reboot
sudo virsh list; sudo sh /srv/tp-vm/vm-firewall.sh status
```

VM 裡：

```sh
# a. 規則被刪掉：一分鐘內自動補回
sudo nft delete table inet tp_gpu; sleep 75; sudo sh /srv/tp-gpu/build/firewall.sh status
# b. 設定被改：一分鐘內停止所有容器
sudo docker update --restart always tp-gpu-user1; sleep 75
sudo docker ps --filter name=tp-gpu          # 沒有容器在執行；原因在 journalctl -u tp-gpu-firewall.service
sudo docker update --restart no tp-gpu-user1; sudo systemctl restart tp-gpu.service
# c. 重新開機：防火牆先套用，容器才啟動
sudo reboot
journalctl -b -u tp-gpu.service              # 先出現 tp-gpu-firewall 的「已套用」，之後才啟動容器
```

最後請一位同事在 Claude Code 伺服器上執行 `tp up` 和 `tp ps`，看得到 GPU 就完成了。

## VM 的磁碟和記憶體

- **磁碟**：所有容器的 `/workspace` 都在 VM 的磁碟上，沒有個別的配額。同事的檔案在 VM 的 `/srv/tp-gpu/userN/workspace`，核准的資料在 `/srv/tp-gpu/datasets`。需要時請在 VM 裡設定配額，例如 XFS project quota。tmpfs（`/tmp`、`/home`）的用量算在容器的記憶體上限裡。「放入資料」（R2.2.5 起）用的也是這個磁碟：來源先放在 VM 上佔一份（用完由管理員刪除；R2.2.6 起在 GPU 伺服器用 `put` 放入時，來源傳到 VM 上 `tpadmin` 家目錄的 `~/tp-gpu-put`，放完自動刪除），放入時暫存區 `/srv/tp-gpu/userN/incoming` 再佔一份，最後改名放進同事的 `data/`；放入以後至少要剩 5 GB，不夠時腳本不開始。指定資料夾不佔空間（同一份檔案）；`du` 掃 `/srv/tp-gpu` 時會把掛著的指定資料夾再算一次，剩餘空間請看 `df`。
- **磁碟檔的大小**：VM 的磁碟檔會隨使用量長大，最多到建立 VM 時設定的大小（腳本預設 500 GB）。磁碟用了 `discard=unmap`：VM 裡刪掉的檔案，要等 VM 的 `fstrim.timer`（Ubuntu 預設每週一次）執行後，GPU 伺服器上磁碟檔實際佔用的空間（`du -h`）才會變小。
- **舊映像**：換共用映像時，腳本會執行 `docker image prune -f`，刪掉換下來的舊映像。載入過的 `tp-gpu-base.tar.gz` 可以刪掉。
- **加大磁碟**（沒有測過）：在 GPU 伺服器上執行 `sudo virsh shutdown tp-gpu-vm`，等它關機，再執行 `sudo qemu-img resize /var/lib/libvirt/images/tp-gpu-vm.qcow2 +<大小>G` 和 `sudo virsh start tp-gpu-vm`。VM 開機時 cloud-init 通常會自己擴大根目錄；`df -h /` 沒有變大的話，在 VM 裡執行 `sudo growpart /dev/vda 1 && sudo resize2fs /dev/vda1`。
- **記憶體**：每個容器的上限加起來可以超過 VM 的記憶體（大家通常不會同時用滿），但同時用滿時，VM 的核心會結束某個容器裡的程式（同事看到的是 exit 137）。VM 本身的記憶體是保留的大分頁（GPU 伺服器選「VM 的 CPU 和記憶體」調整），GPU 伺服器至少留 16 GB 給自己。

## 移除：手動做法

平常用腳本移除，見各台手冊的「移除這台的設定」：

- GPU 伺服器：`sudo python3 -I gpu-side.py remove gpu`；VM：`sudo python3 -I tp-gpu-kit/gpu-side.py remove vm`；Switch：`sudo python3 -I gpu-side.py remove switch`
- 跳板機：`sudo python3 -I claude-side.py remove jump`；Claude 伺服器：`sudo python3 -I claude-side.py remove claude`
- 同事：`python3 -I /opt/tp-gpu/install-tp.py --remove`

腳本先列出這台找到的 tp 設定（包括以前的版本留下的），問過才動手；會刪資料的（VM 的磁碟、同事的檔案）另外問，預設不刪。執行的指令記在 `/var/log/tp-gpu-setup.log`（這個檔案留著）。下面是腳本做的事，也是腳本不能用時的手動做法；路徑和埠都是預設值。

**整套不用時的順序**：先跳板機（停掉每位同事的入口和通道），再 Switch（有的話）、VM、GPU 伺服器；Claude 伺服器和同事的帳號不拘。先移除 Switch 的話，跳板上的通道會一直重試、登入失敗（見「版本要求」的「通道重試和自動封鎖」）。同事的檔案在 VM 裡，先請同事用 `tp pull` 拉回要留的結果。

### GPU 伺服器

```sh
# 先停掉每分鐘的檢查，免得移除到一半它又把設定補回去
sudo systemctl disable --now tp-vm-guard.timer; sudo systemctl stop tp-vm-guard.service
# VM：先正常關機，sudo virsh domstate tp-gpu-vm 是 shut off 以後才刪除（3 分鐘還關不掉，才用 sudo virsh destroy tp-gpu-vm）
sudo virsh shutdown tp-gpu-vm
sudo virsh undefine --nvram tp-gpu-vm
# VM 的磁碟：VM 裡的一切（包括同事的檔案）都在裡面，確定不要了才刪。留著的話，重新設定時會直接用它
# （tp-gpu-vm.qcow2.tp-new 是做磁碟做到一半中斷時留下的，有的話一起刪）
sudo rm -f /var/lib/libvirt/images/tp-gpu-vm.qcow2 /var/lib/libvirt/images/tp-gpu-vm.qcow2.tp-new
# 下載的映像、驗證用的檔案（SHA256SUMS 裡沒有 noble-server-cloudimg-amd64.img 的話，是別的映像的，留著）、VM 第一次開機用的設定光碟
cd /var/lib/libvirt/images && sudo rm -f noble-server-cloudimg-amd64.img SHA256SUMS SHA256SUMS.gpg tp-gpu-vm-seed.iso; cd
# 轉送埠（正在用的連線會中斷）
sudo systemctl disable --now $(seq -f 'tp-vm-proxy@%g.socket' 2222 2299)
sudo systemctl stop 'tp-vm-proxy@*.service'
# libvirt hook（執行中的其他 VM 不受影響）
sudo rm /etc/libvirt/hooks/qemu.d/tp-gpu-vm; sudo systemctl restart libvirtd
# ufw 裡放行 Switch 的規則（ufw 沒有啟用時 status 不列規則，所以看 show added），換過位址的舊規則也逐條刪
sudo ufw show added | grep 2222:2299
sudo ufw delete allow proto tcp from <SWITCH_IP> to GPU_VPN_IP port 2222:2299
# GPU 伺服器的防火牆
sudo sh /srv/tp-vm/vm-firewall.sh remove; sudo rm -f /etc/default/tp-vm-firewall
# 隔離網路 tp-vm；設定時停用了 libvirt 的 default 網路的話（紀錄裡找得到），改回開機自動啟動
sudo virsh net-destroy tp-vm; sudo virsh net-undefine tp-vm
sudo grep -q 'net-autostart --disable default' /var/log/tp-gpu-setup.log && { sudo virsh net-autostart default; sudo virsh net-start default; }
# 保留給 VM 的資源：GPU 伺服器上的程式改回可以用所有的 CPU 和大分頁，放掉保留的大分頁
sudo rm -f /etc/default/tp-vm-reserve /etc/sysctl.d/90-tp-hugepages.conf
sudo sysctl -w vm.nr_hugepages=0           # 這台別的 sysctl 設定也要大分頁的話，改成那個數目
for s in system.slice user.slice init.scope; do
  sudo systemctl set-property $s AllowedCPUs=
  sudo rm -f /etc/systemd/system.control/$s.d/50-AllowedCPUs.conf
  for f in hugetlb.2MB.max hugetlb.2MB.rsvd.max; do echo max | sudo tee /sys/fs/cgroup/$s/$f >/dev/null; done
done
sudo systemctl daemon-reload
```

- **其他 VM 的 CPU**：設定時腳本限制過的，原來的 `cpuset` 記在 `/var/lib/tp-gpu-setup/gpu.json` 的 `other_vms`（空字串表示原來沒有限制）。改回去：`sudo virt-xml <名稱> --edit --vcpus cpuset=<原來的>`；原來沒有限制的，用 `sudo virsh edit <名稱>` 拿掉 `<vcpu>` 的 `cpuset`。執行中的 VM 關機再開機後生效。
- **`/etc/default/libvirt-guests`**：設定前的檔案是 `libvirt-guests.tp-bak`。把 `ON_SHUTDOWN`、`SHUTDOWN_TIMEOUT` 改回裡面的值（`.tp-bak` 裡沒有的就刪掉那一行），再刪掉 `.tp-bak`。

```sh
# GPU 直通的開機設定。/etc/initramfs-tools/modules 裡設定時加的 vfio、vfio_iommu_type1、vfio_pci 也拿掉
# （設定前就有的留著；設定前的檔案是 modules.tp-bak，改好後刪掉它）
sudo rm -f /etc/default/grub.d/90-tp-vfio.cfg /etc/modprobe.d/tp-vfio.conf
sudoedit /etc/initramfs-tools/modules
sudo update-grub && sudo update-initramfs -u -k all    # 兩個都成功了才重新開機；重新開機後 4090 才回到原本的驅動
# 直連（設定過才有；沿著它登入這台的話會斷線，放到最後做）
sudo systemctl disable --now tp-direct-change.service      # 先停它，不然它可能又把連線啟動起來；沒有裝的話會說找不到
sudo systemctl disable --now tp-direct@users.service tp-direct@admin.service
sudo rm -rf /etc/tp-direct /etc/systemd/system/tp-direct@.service{,.tp-bak} /etc/systemd/system/tp-direct-try@.service /etc/systemd/system/tp-direct-change.service
sudo pkill -u tp-direct; sudo userdel tp-direct
# systemd 的單元檔、/srv/tp-vm、進度紀錄
sudo rm -rf /srv/tp-vm /etc/systemd/system/tp-vm-guard.service /etc/systemd/system/tp-vm-guard.timer \
  '/etc/systemd/system/tp-vm-proxy@.service' '/etc/systemd/system/tp-vm-proxy@.socket' /var/lib/tp-gpu-setup/gpu.json
sudo systemctl daemon-reload
sudo reboot
```

不會動：設定時安裝的套件（QEMU、libvirt 等，這台也許還有別的 VM）、BIOS 的設定。建置用的電腦見 `手冊-GPU伺服器.md` 的「移除這台的設定」。

### VM

要留著 VM、只清掉 VM 裡的設定時才需要；整台 VM 都不要的話，在 GPU 伺服器移除就好。

```sh
# 指定資料夾（R2.2.5 起）：先卸載。還掛著的時候不要刪 /srv/tp-gpu/export，sudo rm -r 會經由掛載刪掉同事的檔案
sudo systemctl stop 'tp-gpu-export@*.service'                        # 停止時卸載
findmnt -rn -o TARGET | grep '^/srv/tp-gpu/export/'                  # 要沒有輸出；還有就離開那個資料夾，再 sudo umount <路徑>
sudo rm -f /etc/systemd/system/multi-user.target.wants/tp-gpu-export@*.service /etc/systemd/system/tp-gpu-export@.service
sudo rmdir /srv/tp-gpu/export/user*; sudo rmdir /srv/tp-gpu/export   # 只用 rmdir（只刪空的資料夾）；說 No such file 沒關係
sudo rm -rf /srv/tp-gpu/user*/incoming                               # 放入資料的暫存區
sudo systemctl disable --now tp-gpu-firewall.timer tp-gpu.service    # 停止 tp-gpu.service 也會停掉容器
sudo systemctl stop tp-gpu-firewall.service
cd /srv/tp-gpu/build && sudo docker compose down --remove-orphans; cd
sudo docker ps -a --filter name=^tp-gpu-user                         # 還有的話：sudo docker rm -f <名稱>
sudo sh /srv/tp-gpu/build/firewall.sh remove; sudo rm -f /etc/default/tp-gpu-firewall
sudo rm -f /etc/systemd/system/tp-gpu.service /etc/systemd/system/tp-gpu-firewall.service /etc/systemd/system/tp-gpu-firewall.timer
sudo systemctl daemon-reload
sudo docker image ls --filter 'reference=tp-gpu-*'                   # 逐一 sudo docker image rm，最後 sudo docker image prune -f
cd /srv/tp-gpu && sudo rm -rf build users.json users.json.tp-new extra extra-new user*/keys; cd
sudo rm -f /etc/apt/apt.conf.d/99tp-proxy /var/lib/tp-gpu-setup/vm.json
# 同事的檔案（workspace）：確定不要了才刪。/srv/tp-gpu 裡其他的資料夾（例如核准的資料 datasets）不要刪
cd /srv/tp-gpu && sudo rm -rf user[0-9]*; cd
```

不會動：NVIDIA 驅動、Docker、NVIDIA Container Toolkit 和它們的套件來源。

### Switch

```sh
sudo sh relay/setup-relay.sh uninstall     # 在設定包資料夾執行：tp-relay 的 sshd 設定（先用 sshd -t 檢查再重新載入）、金鑰清單、帳號
sudo rm -f /var/lib/tp-gpu-setup/switch.json
```

雲端主控臺的防火牆（安全群組）為 tp 開的 SSH 規則，在主控臺刪。

### 跳板機

```sh
# 直連（設定過才有）：同事的入口、sshd 設定、帳號（GPU 伺服器連進來的連線會中斷）
sudo systemctl stop 'tp-entry@*.socket' 'tp-entry@*.service'
sudo find /etc/systemd/system -path '*.wants/tp-entry@*' -print -delete
sudo rm -rf '/etc/systemd/system/tp-entry@.socket' '/etc/systemd/system/tp-entry@.service' /etc/tp-entry
sudo rm -f /etc/ssh/sshd_config.d/00-tp-direct.conf; sudo sshd -t && sudo systemctl reload ssh
sudo pkill -u tp-direct; sudo userdel tp-direct; sudo rm -rf /etc/ssh/tp-direct
# 通道和轉送帳號
sudo systemctl stop 'tp-tunnel@*.service'                                   # 停掉每位同事的通道
sudo find /etc/systemd/system -path '*.wants/tp-tunnel@*' -print -delete     # 開機時不再啟動
sudo rm -f /etc/systemd/system/tp-tunnel@.service; sudo systemctl daemon-reload
sudo rm -rf /etc/tp-tunnel                                                  # 通道的私鑰、SSH 設定、Switch 的主機金鑰
sudo pkill -u tp-tunnel; sudo userdel tp-tunnel
sudo sh relay/setup-relay.sh uninstall                                      # 在設定包資料夾執行
sudo rm -f /etc/ssh/sshd_config.d/00-tp-claude-source.conf                  # Claude Code 伺服器的來源只能登入 tp-relay
sudo sshd -t && sudo systemctl reload ssh
sudo rm -f /var/lib/tp-gpu-setup/jump.json
# 12-09 以前的版本留下的本機轉送埠 tp-switch-proxy（有的話）
sudo systemctl stop 'tp-switch-proxy@*'
sudo find /etc/systemd/system -path '*.wants/tp-switch-proxy@*' -print -delete
sudo rm -f '/etc/systemd/system/tp-switch-proxy@.socket' '/etc/systemd/system/tp-switch-proxy@.service' /etc/default/tp-switch-proxy
sudo systemctl daemon-reload
```

你自己加的設定（防火牆的規則、fail2ban 的 `ignoreip`、sshd 的 `PerSourcePenaltyExemptList`、`AllowUsers`）自己拿掉。

### Claude 伺服器和同事的帳號

```sh
sudo rm -rf /opt/tp-gpu /var/lib/tp-gpu-setup/claude.json
```

同事帳號裡的 tp：每位同事用自己的帳號執行 `install-tp.py --remove`（`remove claude` 也可以替他們執行）；`/opt/tp-gpu` 已經不在時，自己刪的清單見 `手冊-用戶.md` 的「移除」。

### 舊版 GPU 偵錯工具

最早的 GPU 偵錯工具（`setup-gpu-server` 資料夾的 `01_gpu_server.py` 到 `04_project.py`）的機器分法和現在不同，所以每台的 `remove` 都會找下面這些，只動找到的。只想清掉舊版、保留這一版的設定時，在每台照下面做（沒有的跳過）：

```sh
sudo systemctl disable --now dbg-gpu-uplink.service dbg-gpu-sshd.service
sudo docker ps -aq --filter label=local.gpu-debug.setup | xargs -r sudo docker rm -f   # 掛進去的專案資料夾不會動
# sshd：刪掉 /etc/ssh/sshd_config 裡「# BEGIN gpu-debug dbg-hop」到「# END gpu-debug dbg-hop」（dbg-relay 也一樣）的區塊，
# 和 10-gpu-debug-allow.conf。先備份；sshd -t 不通過就把備份複製回去
sudo cp -p /etc/ssh/sshd_config /etc/ssh/sshd_config.tp-bak
sudoedit /etc/ssh/sshd_config
sudo rm -f /etc/ssh/sshd_config.d/10-gpu-debug-allow.conf
sudo sshd -t && sudo systemctl reload ssh
for u in dbg-uplink dbg-run dbg-hop dbg-relay; do id "$u" >/dev/null 2>&1 && { sudo pkill -u "$u"; sudo userdel "$u"; }; done
sudo rm -f /etc/ssh/dbg-keys/dbg-hop /etc/ssh/dbg-keys/dbg-relay; sudo rmdir /etc/ssh/dbg-keys
sudo rm -rf /etc/dbg-gpu /etc/dbg-uplink /var/lib/dbg-uplink /var/lib/dbg-run /etc/sudoers.d/dbg-gpu \
  /usr/local/sbin/dbg-container-exec /usr/local/libexec/dbg-ssh-command \
  /etc/systemd/system/dbg-gpu-uplink.service /etc/systemd/system/dbg-gpu-sshd.service
sudo systemctl daemon-reload
# 舊版寫 sudoers 寫到一半留下的暫存檔（sudo 也會讀它們）：列出來，確認是舊版的再刪
sudo sh -c 'grep -l dbg-container-exec /etc/sudoers.d/tmp* 2>/dev/null'
```

不會動：舊版的專案資料夾和裡面的 `debug/`、`/etc/ssh/sshd_config.before-gpu-debug`（舊版的備份，確認不需要以後自己刪）。每個帳號裡的舊版設定（`~/.ssh/config` 的 `gpu-debug` 區塊等），`install-tp.py --remove` 會一起移除，清單見 `手冊-用戶.md` 的「移除」。

## R2.3.6 測試狀態

見 `REVIEW.md`。本版未繼承其他版本的通過記錄。
