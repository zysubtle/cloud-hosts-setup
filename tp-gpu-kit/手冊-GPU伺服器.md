# GPU 容器（tp）設定手冊：GPU 伺服器（含 VM、建置用的電腦）

**R2.2.5 發行的管理端專用（GPU 角色包是 R2.2.5，build 角色包是 R2.2.4）。** 本文的 `GPU_VPN_IP` 是代號。先看 `README.md`、`REVIEW.md`，再依同一發行的 GPU 和 build 角色包操作。不可在 Claude 伺服器操作後端或中轉檔案。

每位使用者都可以在自己的容器執行任意開發指令、處理資料及取回結果。授權前核實 SSH、金鑰、映像、掛載與防火牆。維護通道存在時守護程式可能停止工作負載，請在開通道前完成停機。

這份給**GPU 伺服器的管理員**。整條路徑上的五台機器各有一份手冊，各自設定自己那台：

各角色在不同的環境處理自己的部署材料。
你管三樣東西，全部用設定包裡的 `gpu-side.py`：

- **GPU 伺服器**：把 4090 和一部分 CPU、記憶體保留給 VM，建立 VM 並守住它和 GPU 伺服器之間的界線。
- **VM（tp-gpu-vm）**：在 GPU 伺服器上。每位同事在 VM 裡有一個容器。VM 和容器都不能主動連到任何地方，也讀不到 GPU 伺服器的檔案。
- **建置用的電腦**：一台可以上網的 Linux，用來建置容器的映像。VM 不能上網，映像要在這台做好再搬進去。

腳本的用法：

- 每一步先說明、問過才做，執行的指令記在那台機器的 `/var/log/tp-gpu-setup.log`。
- 停下來（等代碼、要重新開機）以後，再執行同一個指令，會從停下來的地方繼續。
- 全部做完後再執行（不用加 `gpu`、`vm`），會出現這台機器的選單。
- 同一台一次只能執行一個設定腳本：上一次的還沒結束時，見「另一個設定腳本正在執行」。

這份只寫操作。保證什麼、不保證什麼、隔離方式、每一步的手動做法和驗收，在 `README-IT.md`。其他機器的手冊：`手冊-Switch伺服器.md`、`手冊-跳板機.md`、`手冊-Claude伺服器.md`、`手冊-用戶.md`。

**首次安裝前請核對**

- 使用 Linux amd64 Docker 引擎建置。宿主機先確認 VPN 位址、KVM、IOMMU、磁碟空間及重開機安排。GPU 直通後宿主機上的原有 GPU 工作會受影響。
- 建置完成，先將 `tp-gpu-base.tar.gz` 複製到 GPU 宿主機管理員的家目錄，保留 SHA-256。VM 建立後按提示複製到 VM，不要放入角色安裝目錄。
- VM 安裝套件時使用維護連線。重新開機後改用一般管理連線。檢查既有映像時也會執行 GPU 枚舉和 PyTorch CUDA 計算。
- 宿主機是 Ubuntu 22.04（OpenSSH 8.9p1）時，`PermitRemoteOpen` 的第一個項目會被漏掉。R2.2.2 印出的維護連線指令把第一個網站寫兩次；R2.2.1 以前的指令會讓 VM 的 `apt update` 連不上 archive.ubuntu.com。已部署的不必重裝，之後照新的指令開維護連線（見 `README-IT.md` 的「VM 的維護連線」）。
- 第一位同事開通失敗時，先查明實際錯誤。若是容器尚未建好，在修正後重新選 1 並貼回原申請碼，程式會復用原目錄及埠號。不要先刪除帳戶。

## 一定要遵守的事

1. **保留給 VM 的 GPU、CPU、記憶體，不要再分給別的用途**：腳本會擋（見「保留給 VM 的 GPU、CPU、記憶體」），但這台的 root 可以繞過。要調整時用 GPU 伺服器選單的「VM 的 CPU 和記憶體」。不要手動改 `/etc/default/tp-vm-reserve`，不要用 `virsh edit` 改 tp-gpu-vm 的 CPU 和記憶體，也不要用 `systemctl set-property … AllowedCPUs=` 改 CPU 的限制。
2. **開通碼只交給 Switch 的管理員**：裡面有 GPU 伺服器的位址。不要給同事，也不要貼進 Claude Code。
3. **移除同事時，等跳板機的管理員說已經在跳板移除了，再在 VM 移除**：三台都照這個順序，先停掉跳板機上的通道（原因見 `手冊-Switch伺服器.md` 的「一定要遵守的事」）。
4. `/data` 只放經授權和審查的資料，檢查檔名、路徑、內容及中繼資料。初次測試保持未掛載。容器輸出可能被傳至外部服務。
5. **VM 上只用腳本管理容器**：`compose.yaml` 由腳本產生，手動改的會被蓋掉。不要在 VM 上用 `docker run` 開別的容器，也不要把任何人加進 VM 的 docker 群組（等同 root）。
6. **同事的檔案只經「指定資料夾」和「放入資料」處理**（GPU 角色 R2.2.5 起，VM 選單 13）：照「指定資料夾、放入資料」的使用規則。不要用 sudo 直接改 `/srv/tp-gpu/userN/workspace`，root 建立的檔案同事在容器裡改不了。

## 你會經手的代碼

代碼使用 `TPGPU1-` 前綴。每一組都有核對碼，少複製一個字元腳本都會發現；聊天軟體把它斷成好幾行也能貼。每個代碼印出來時附一組「電話核對碼」：擔心代碼在傳送途中被換掉時，打電話把整組唸一遍核對。

- **申請碼**：跳板機的管理員給你，每位同事一個 → 貼到 VM 的「新增同事」
- **開通碼**：VM 產生 → 交給 Switch 的管理員。對方在 Switch 登記以後，再轉給跳板機的管理員。

其他的代碼（跳板碼、Switch 碼、同事碼、設定碼、連線碼）你不會拿到。

## 開始前

- **BIOS**：開啟 VT-x、VT-d（AMD 是 SVM、IOMMU）和 Above 4G Decoding，先關掉 Resizable BAR。
- **顯示**：盡量讓 GPU 伺服器用主機板內建的顯示或 BMC。4090 是開機顯示卡時，見 `README-IT.md` 的「4090 是開機顯示卡」。
- **BMC 或主控台，以及維護時段**：GPU 直通要重新開機，開機參數出問題時，GPU 伺服器可能開不了機或連不上網路。
- **先決定分多少 CPU 和記憶體給 VM**：分給 VM 的部分，GPU 伺服器上其他的程式和其他 VM 都不能再用，VM 關著時也一樣（見「保留給 VM 的 GPU、CPU、記憶體」）。例如分 64 GB 和 16 個 CPU 給 VM；GPU 伺服器自己至少要留 2 個 CPU（腳本的下限），記憶體建議至少留 16 GB，這台上還有別的服務或 VM 時要留更多。
- **這台上原本就有的 VM 和服務**：`sudo virsh list --all` 列出 VM。設定以後，它們只能用留給 GPU 伺服器的 CPU，不能用大分頁，也不能直通那張 4090。腳本會列出哪些 VM 不符合，問你要不要改。
- **磁碟**：`/var/lib/libvirt/images` 要放得下 VM 的磁碟（例子用 500 GB）。
- **網路**：Switch 經 VPN 連得到這台（GPU_VPN_IP）的 2222–2299/tcp，請和 Switch 的管理員一起確認。這台連得到 archive.ubuntu.com、security.ubuntu.com、download.docker.com、nvidia.github.io、cloud-images.ubuntu.com。
- **建置用的電腦**：一台可以上網、沒有內部資料的 x86_64 Linux（有 Python 3，不需要 GPU），執行建置的資料夾所在的磁碟至少 12 GiB 可用。Docker 可以先裝好；Ubuntu 22.04、24.04 也可以讓腳本裝（見下面第 1 步）。
- **你登入 VM 用的 ed25519 公開金鑰**。沒有的話，在要登入 VM 的那台（GPU 伺服器上你自己的帳號，或你自己的電腦）執行 `ssh-keygen -t ed25519`，設一個密碼片語；公開金鑰是 `~/.ssh/id_ed25519.pub` 的那一行。這是登入 VM 的唯一方式，私鑰請備份好。
- 第一次執行時，GPU 主機、VM 和 Switch 分別輸入同一個經獨立核實的 GPU VPN 私網 IPv4。主機在該介面就緒後操作，切勿改寫發佈包。
- **更新前**　先保全既有檔案，核對協定版本與角色。只使用對應角色包。請參閱 `README.md` 的更新說明。
- 軟體要更新到的版本見 `README-IT.md` 的「版本要求」（VM 裡的，腳本會檢查）。

## 第一次設定

把 `tp-gpu.zip` 解壓到 GPU 主機，把 `tp-build.zip` 解壓到建置機。各自核對獨立管道取得的雜湊。每個步驟只用該機器的角色包。映像搬至 GPU 主機時存放在角色目錄外。

**1. 建置用的電腦**：`python3 -I gpu-side.py build`（不用 sudo）

還沒有 Docker，或這個帳號還不能用 Docker 時，腳本說明缺什麼後停下：

- **Ubuntu 22.04、24.04**：改用 `sudo python3 -I gpu-side.py build` 執行一次。腳本列出要做的事，問過才做：從 Docker 官方的套件庫（download.docker.com）安裝 Docker 和 Buildx、啟動 Docker 服務、把你的帳號加進 docker 群組。能用 Docker 等於有這台的 root 權限，所以這台只用來建置。做完先不建置：登出再登入，再執行上面的指令（不用 sudo）。
- **其他系統**：照 Docker 官方文件安裝 Docker Engine 和 Buildx，把帳號加進 docker 群組，重新登入後再執行。

選 1「建置完整的共用映像」：腳本先確認執行的資料夾所在的磁碟至少有 12 GiB 可用、連得到 Docker Hub、PyPI 和 download.pytorch.org（連不到時說明後問要不要繼續，預設不繼續），再問 CUDA 版本；問要不要全部重新下載時直接按 Enter（第一次本來就沒有快取）。腳本建置出 `tp-gpu-base.tar.gz` 並印出 SHA-256。把檔案搬到 GPU 伺服器。什麼時候做都可以，在第 3 步載入映像之前完成就好。

這台電腦上的映像 `tp-gpu-base` 請留著（不要用 `docker image prune -a`、`docker system prune -a` 清掉）：之後打包加裝的 Python 套件，要用和 VM 裡同一個映像（見「日常維護」的「加 Python 套件」）。

**2. GPU 伺服器**：`sudo python3 -I gpu-side.py gpu`

1. 腳本確認位址和虛擬化，安裝套件。
2. 把 4090 交給 vfio-pci（先問你，預設「否」），再問要不要重新開機。重新開機後，再執行同一個指令。
3. 建立 VM 專用的隔離網路。
4. 找出 Switch 的來源 IP：選「現在偵測」，同時請 Switch 的管理員在 Switch 的選單選「送出測試連線給 GPU 伺服器」（Switch 還沒設定完時，請對方在 Switch 執行 `nc -vz -w 5 GPU_VPN_IP 2222`）。
5. 安裝防火牆、libvirt hook 和每分鐘的自動檢查。
6. **保留給 VM 的 GPU、CPU、記憶體**：輸入 VM 的記憶體（GB）和 CPU 數。腳本列出分給 VM 和留給 GPU 伺服器的 CPU，問過才做。這台有別的 VM 會用到保留的資源時，腳本會列出來，問要不要限制它們的 CPU。保留的記憶體一次配置不出來時（記憶體正被其他程式使用，或已經很零碎），腳本會請你重新開機，開機時就會保留好。
7. 下載 Ubuntu 映像，建立並啟動 VM（會問磁碟大小和你的公開金鑰）。
8. 最後印出把設定包和映像複製進 VM、登入 VM 的指令。

若首次建立 VM 時中斷，回到宿主機同一個角色目錄，重新執行 `sudo python3 -I gpu-side.py gpu`。程式會核對 VM 磁碟、網路和 GPU。VM 已執行時不會重建。VM 已關機時，僅在確認這是本次安裝的 VM 後才同意啟動。若處於暫停或異常狀態，請先核查原因。

若第一位使用者開通中斷，在 VM 選 1，貼回原來的 APPLY。只有身分相符且上次寫入前的 Compose 內容和其他已安裝的設定都符合時，才會補上缺少的更新。若檔案有手動修改，請先備份並核對差異，勿直接刪掉使用者或進度。

**3. VM**：在 GPU 伺服器上，用上一步印出的指令登入 VM，執行 `sudo python3 -I tp-gpu-kit/gpu-side.py vm`

1. 經維護連線安裝 NVIDIA 驅動、Docker、NVIDIA Container Toolkit，然後重新開機。
2. 重新開機後，確認驅動和 Docker 安裝階段完成。退出帶有維護代理的 SSH 連線，使用一般管理連線繼續。只載入同版本、經獨立核對 SHA-256 的共用映像。若偵測到來源不明的既有映像，停止部署。
3. 設定每個容器的記憶體上限，安裝防火牆和 systemd 服務。退出維護連線後再新增同事。

**4. 先開通一位同事，驗收後再開通其他人**

先用一個測試帳號，依 `REVIEW.md` 驗收。使用 `tp ps` 看資源，`tp sh` 檢查互動式終端。以無敏感內容的測試專案驗證同步、CUDA 運算、日誌與結果取回。之後做本手冊的保留資源檢查。

## 保留給 VM 的 GPU、CPU、記憶體

4090、分給 VM 的 CPU 核心和記憶體，只有 VM（tp-gpu-vm）用得到：GPU 伺服器上其他的人和程式、這台其他的 VM 都用不到，VM 關著時也一樣。

**怎麼做到的**

- **GPU**：開機時就由 vfio-pci 接管，GPU 伺服器的 NVIDIA 驅動碰不到它（GPU 伺服器上的 `nvidia-smi` 看不到這張卡）。VM 啟動時由 QEMU 開啟這張卡的 VFIO 裝置，同一時間只有一個程式能開。其他 VM 的設定要直通這張卡（或和它同一個 IOMMU 群組的裝置）時，libvirt hook 不讓那台 VM 啟動。
- **CPU**：一次分一整顆核心給 VM（同一顆核心的兩個執行緒一起分，VM 不會和別的程式共用一顆核心）；有效能核心和節能核心之分時先分效能核心，從編號大的開始分，CPU 0 盡量留給 GPU 伺服器。
  - VM 的 vCPU 和 QEMU 自己的執行緒，只能跑在分給 VM 的 CPU 上。
  - GPU 伺服器上其他的程式（系統服務，和每個人登入後執行的程式）只能用留下的 CPU：腳本用 `systemctl set-property` 限制 `system.slice`、`user.slice`、`init.scope`，重新開機後也有效。
  - 其他 VM 也只能用留下的 CPU，不符合的 libvirt hook 不讓它啟動。
- **記憶體**：開機時就切出來，保留成 2 MB 的大分頁（hugepages），VM 的記憶體全部用這些大分頁。一般程式用的記憶體不會用到大分頁，GPU 伺服器上的程式和其他 VM 也被禁止使用（cgroup 的 hugetlb 上限設成 0）。VM 關著時大分頁照樣保留，所以 VM 重新啟動時，不會因為記憶體被別人用掉而開不起來。GPU 伺服器記憶體不夠時，系統也不會選 VM 來強制結束。
- **每分鐘的檢查（tp-vm-guard）**：重新套用上面 CPU 和大分頁的限制，被人改掉的會自動改回來（記錄裡寫「已修正：」）；確認這張卡還是由 vfio-pci 接管、只有 VM 的 QEMU 開著它；列出跑在 VM 的 CPU 上的其他程式、用了大分頁的其他程式（記錄裡寫「✗ 資源：」）。這些資源的問題只會記錄，不會因此把 VM 關掉。

**沒辦法保證的**

- 這台的 root 可以改掉任何設定，例如把某個程式移到 VM 的 CPU 上。每分鐘的檢查會改回 CPU 和大分頁的限制、在記錄裡提醒，但擋不住故意繞過的 root。只讓 GPU 伺服器的管理員能用 sudo。
- 核心自己的執行緒和硬體中斷還是可能用到 VM 的 CPU。CPU 的快取、記憶體頻寬、PCIe 頻寬是大家共用的：VM 的 CPU 不會被別的程式佔走，但 GPU 伺服器很忙時，VM 的效能還是可能受一點影響。
- 這裡保留的是「VM 以外用不到」。VM 裡的容器之間是共用的，每個容器另有記憶體和 CPU 的上限（VM 選單的「改每個容器的資源上限」）。

**要調整時**：GPU 伺服器選「VM 的 CPU 和記憶體」。問的問題和第一次設定相同，腳本先列出新的分法，問過才改。

- VM 正在執行時，新的分法要等 VM 重新啟動才生效。腳本會問要不要現在重新啟動（預設「否」）：重新啟動 VM 會中斷所有容器裡的程式，先在 VM 選「列出同事和容器」看誰有程式在跑，通知同事。還沒重新啟動之前，每分鐘的檢查會在記錄裡提醒。
- 記憶體加多時，大分頁可能一次配置不出來，腳本會說明；重新開機 GPU 伺服器以後就會保留好。

**怎麼確認**（在 GPU 伺服器上執行；`HOST_CPUS`、`VM_CPUS`、`HUGEPAGES` 是 `/etc/default/tp-vm-reserve` 裡的值）

GPU 伺服器選「檢查」會印出保留的內容，例如「保留給 tp-gpu-vm：GPU …；CPU …（GPU 伺服器自己用 …）；記憶體 64 GB（2 MB 大分頁：要 32768 個，目前配置了 32768 個）」。要逐項確認時：

```sh
cat /etc/default/tp-vm-reserve                          # 保留的設定
lspci -nnk -d 10de:                                     # 4090 的 Kernel driver in use 要是 vfio-pci
sudo fuser -v /dev/vfio/*                               # 開著它的只有 qemu-system-x86_64（VM 執行時）
systemctl show -p AllowedCPUs system.slice user.slice init.scope           # 三個都是 HOST_CPUS
cat /sys/fs/cgroup/{system.slice,user.slice,init.scope}/cpuset.cpus.effective   # 實際能用的，也都是 HOST_CPUS
sudo virsh vcpupin tp-gpu-vm                            # 每個 vCPU 都是 VM_CPUS
sudo virsh emulatorpin tp-gpu-vm                        # QEMU 自己的執行緒也是 VM_CPUS
grep -i huge /proc/meminfo                              # HugePages_Total 是 HUGEPAGES
cat /sys/fs/cgroup/{system.slice,user.slice,init.scope}/hugetlb.2MB.max    # 都是 0：其他程式不能用大分頁
sudo virsh dumpxml tp-gpu-vm | grep -A1 '<memoryBacking>'                  # VM 用大分頁（<hugepages/>）
sudo python3 -I /srv/tp-vm/tp-vm-check.py guard        # 馬上跑一次每分鐘的檢查，看有沒有「✗」
```

**這台其他的 VM**

- 設定時，腳本會列出會用到保留資源的 VM，問要不要把它們的 CPU 限制在留給 GPU 伺服器的 CPU（`sudo virt-xml <名稱> --edit --vcpus cpuset=<HOST_CPUS>`，執行中的也馬上改）。用了大分頁或直通了那張 4090 的，要用 `sudo virsh edit <名稱>` 自己拿掉。
- 之後新增或修改的 VM：CPU 要限制在 `HOST_CPUS`，不能用大分頁，不能直通那張 4090，不然 libvirt hook 不讓它啟動（`virsh start` 會顯示原因）。先檢查一台 VM 會不會被擋：

  ```sh
  sudo virsh dumpxml --inactive <名稱> | python3 -I /srv/tp-vm/tp-vm-check.py other -
  ```

## 新增同事

跳板機的管理員送來**申請碼**後：

1. **VM**：在 GPU 伺服器上執行 `ssh -t tpadmin@172.31.251.2 sudo python3 -I tp-gpu-kit/gpu-side.py vm`，選「新增同事（貼上申請碼）」，貼上。腳本建立並啟動這位同事的容器（不影響其他人），印出**開通碼**。
2. 把開通碼交給 Switch 的管理員。對方在 Switch 登記以後，轉給跳板機的管理員；跳板機的管理員確認通到容器後，給同事連線碼。

- GPU 伺服器本身不用動。
- 同一個名稱再貼一次申請碼：金鑰相同時只是再印一次開通碼；金鑰不同時，腳本問是否換成新的金鑰。只有同一個人換金鑰才選 y；不同的人，請跳板機的管理員用另一個名稱。
- 移除過、但檔案還留著的同事，用同一個名稱再新增時，腳本會問是否恢復原本的容器和檔案。

## 移除同事

跳板機的管理員說已經在跳板移除了以後，在 VM 選「移除同事」。腳本停止並移除這位同事的容器。問要不要一併刪除檔案時，預設是不刪。Switch 那邊由 Switch 的管理員移除。

這位同事開啟了指定資料夾時，腳本先關閉它（卸載）。有程式還在用那個資料夾而卸載不了時，腳本會停在這裡，容器和檔案都不動：離開那個資料夾後再移除一次。

## 同事連不上時

同事會先找跳板機的管理員。對方在跳板選「檢查設定」找出是哪一段，GPU 伺服器或 VM 要處理的，會把訊息轉給你：

- 「**Switch 連不到這位同事的容器**」：Switch 的管理員先用「送出測試連線給 GPU 伺服器」確認 Switch 連得到這台（逾時多半是 VPN 斷了，或 Switch 的來源 IP 換了，見「日常維護」）。連得到的話，依序看 GPU 伺服器的「檢查」、VM 的「列出同事和容器」（容器有沒有在執行）、VM 的「檢查」。
- 「**收到的主機金鑰不是他的容器的**」或「**容器不讓你登入**」：容器重建過，或容器的 `authorized_keys` 被改過。在 VM 選「新增同事」，再貼一次這位同事的申請碼（會寫回登記的金鑰），把印出的開通碼交給 Switch 的管理員，照「新增同事」第 2 步走。
- **VM 停了**：每分鐘的檢查發現 VM 的設定、網路或防火牆有問題時，會把 VM 關掉。`journalctl -u tp-vm-guard.service` 看原因，修正後執行 `sudo virsh start tp-gpu-vm`。
- **VM 啟動不了**：`sudo virsh start tp-gpu-vm` 會顯示 libvirt hook 的原因；也看 `/var/log/libvirt/qemu/tp-gpu-vm.log`。大分頁不夠時，重新開機 GPU 伺服器（開機時就會保留好，VM 也會自動啟動）。

## 放核准的資料（/data）

同事要讓 Claude 處理的資料集，經核准後複製進 VM，以唯讀掛在每個容器的 `/data`。GPU 伺服器上原本的資料夾不能直接掛進容器，要複製一份。

### 收到同事的匯入需求

先核對資料集名稱、版本、核准用途及可見範圍。**`/data` 會掛給每個容器。** 僅限特定帳號的資料不得放到這個共用目錄：只給某位同事某個專案用的資料，用 VM 選單 13 的「放入資料」放進那個專案的 `data/`（GPU 角色 R2.2.5 起，見「指定資料夾、放入資料」）。不能確認權限時先暫停。

- 企業資料先核對 GPU 端已有的備份、版本及完整性。若已有獲准且可讀的同版資料，只需回覆容器路徑。
- 公開資料集優先在有正常下載權限的 GPU 端主機依官方來源取得，核對授權條款、版本和校驗值。運算容器維持離線，不要在容器開網路。在原始檔案與解壓內容確認完畢後再進行下列匯入。同事附上 `tp-import-<名稱>.sh` 時，照下面「用同事給的下載匯入腳本」處理。
- 資料集放在 GPU 端，運算也在這裡。共用的資料集由這裡匯入；只有 Claude 端才有的資料，同事會用 `tp push` 傳到自己容器的專案 `data/`（Claude 角色 R2.2.3 起沒有大小上限）。匯入完成後回覆容器內路徑、版本、摘要值及可用範圍，同事用 `tp data --verify` 核對後使用，不必再從 Claude 端上傳。
- 每個容器的 `/workspace`（含同事上傳的資料）都在 VM 的 `/srv/tp-gpu` 底下，所有容器共用 VM 的磁碟。請定期看剩餘空間：VM 上 `df -h /srv/tp-gpu`，GPU 伺服器上 `df -h /var/lib/libvirt/images`（VM 的磁碟檔會跟著變大）。不夠時加大的做法見 `README-IT.md` 的「VM 的磁碟和記憶體」。

### 匯入共用資料

1. 看空間夠不夠（VM 的磁碟檔在 GPU 伺服器上，兩邊都要放得下），並建立暫存用的 `.tp-incoming`（只有 root 讀得到，容器看不到），在 GPU 伺服器上執行：

   ```sh
   df -h /var/lib/libvirt/images
   ssh tpadmin@172.31.251.2 'sudo mkdir -p /srv/tp-gpu/datasets/.tp-incoming && sudo chmod 700 /srv/tp-gpu/datasets/.tp-incoming && df -h /srv/tp-gpu'
   ```

2. 從 GPU 伺服器複製到 VM 的暫存位置。`<資料夾>` 是 GPU 伺服器上那份資料的路徑，`<名稱>` 是容器裡要用的名稱（英數字和 `. _ -`，例如 `ecg-v2`）。中斷了就再執行一次，已經傳完的不會重傳；傳完以這次的內容為準（`--delete` 只刪暫存位置裡這次沒有的檔案）。傳到一半時容器看不到。

   ```sh
   rsync -a --delete --no-owner --no-group --info=progress2 --rsync-path="sudo rsync" \
     <資料夾>/ tpadmin@172.31.251.2:/srv/tp-gpu/datasets/.tp-incoming/<名稱>/
   ```

3. 設好權限，再一次改名到 `/srv/tp-gpu/datasets/<名稱>`（同一個檔案系統，改名是一次完成的，容器不會看到傳到一半的內容）。已經有同名的資料時會停止，不會覆蓋或混入：

   ```sh
   ssh tpadmin@172.31.251.2 'D=/srv/tp-gpu/datasets N=<名稱> && sudo chmod -R a+rX,go-w "$D/.tp-incoming/$N" && sudo chmod a+rx,go-w "$D" && if sudo test -e "$D/$N" || sudo test -L "$D/$N"; then echo "已經有 $D/$N，請改用新的名稱"; exit 1; fi && sudo mv -T "$D/.tp-incoming/$N" "$D/$N"'
   ```

4. 產生檔案清單：逐一計算每個檔案的 SHA-256，存成 `/srv/tp-gpu/datasets/.tp-manifest/<名稱>.sha256`（容器裡是 `/data/.tp-manifest/<名稱>.sha256`），最後印出檔案數和摘要值（這份清單的 SHA-256）。同事用 `tp data --verify <名稱> <摘要值>` 核對容器裡的每個檔案和這份清單是否相同。資料多時要一段時間：

   ```sh
   ssh tpadmin@172.31.251.2 'set -o pipefail && D=/srv/tp-gpu/datasets N=<名稱> && cd "$D/$N" &&
     sudo mkdir -p "$D/.tp-manifest" && sudo chmod 755 "$D/.tp-manifest" &&
     find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sudo tee "$D/.tp-manifest/.$N.tmp" >/dev/null &&
     sudo chmod 644 "$D/.tp-manifest/.$N.tmp" && sudo mv -f "$D/.tp-manifest/.$N.tmp" "$D/.tp-manifest/$N.sha256" &&
     echo "$(wc -l < "$D/.tp-manifest/$N.sha256") 個檔案，摘要值 $(sha256sum < "$D/.tp-manifest/$N.sha256" | cut -c1-64)"'
   ```

   要確認傳到 VM 的和 GPU 伺服器上原來的一樣：在 GPU 伺服器執行 `cd <資料夾> && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum`，印出的值要和上面的摘要值相同（符號連結不算在內）。
5. **只有第一次**：在 VM 的選單選「設定核准給容器的資料目錄」，輸入 `/srv/tp-gpu/datasets`。容器重新啟動後才會掛上：腳本先列出哪些容器有程式在跑，再讓你選（見「日常維護」的「重新啟動容器」）。資料目錄不能設在 `/srv/tp-gpu/export`（R2.2.5 起留給指定資料夾）。
6. 回覆同事容器裡的路徑 `/data/<名稱>`、版本、摘要值和可用範圍。

- 之後再加資料：照第 2～4 步放進去，容器馬上看得到，不用重新啟動。
- 已經放好、還沒有檔案清單的資料（例如 R2.2.3 以前匯入的）：先確認內容是正確的版本，再照第 4 步補上，把摘要值告訴在用的同事。
- 已發佈的資料不要直接修改，改了就和檔案清單不符，同事核對時會停下來。非改不可時，改完照第 4 步重新產生清單，並把新的摘要值告訴同事。
- 不再匯入、傳到一半的資料：刪除 VM 上的 `/srv/tp-gpu/datasets/.tp-incoming/<名稱>`（和 `.tp-incoming/.<名稱>.*`，如果有）。
- 資料改版：用新的資料夾名稱放新版（例如 `ecg-v2`），確定沒人在用了再刪舊版，連同 `.tp-manifest/<舊名稱>.*`。
- 不再提供 `/data`：在同一個選單輸入 `-`，一樣是容器重新啟動後生效。
- VM 的磁碟不夠時，加大的做法見 `README-IT.md` 的「VM 的磁碟和記憶體」。

### 用同事給的下載匯入腳本（公開資料集）

同事用 `tp import-script`（Claude 角色 R2.2.3 起，GPU 角色包不用更新）產生的 `tp-import-<名稱>.sh` 會在 GPU 伺服器下載官方檔案、核對 SHA-256，再照上面第 2～4 步的做法匯入 VM：先傳到 `.tp-incoming`（另加 `--safe-links`，不傳指向外面的符號連結），在 VM 上重新計算每個檔案的 SHA-256，和 GPU 伺服器上的一致才設好權限、改名發佈；檔案清單和下載記錄（網址和校驗值）放在 `.tp-manifest`。腳本是純文字的 sh，執行前先打開看：

1. 核對開頭的 `NAME`、`EXTRACT`、`LIST`。`LIST` 每行是「SHA-256 檔名 網址」：確認網址是官方來源、版本正確、授權允許放進所有容器共用的 `/data`。SHA-256 是 `-` 的沒有官方校驗值，下載後腳本會印出實際的值，要另行核對；不能核對就不要匯入。其餘內容應與 tp 產生的範本相同，有疑問就請同事重新產生。
2. 在 GPU 伺服器上，用平常登入 VM 的帳號（不要用 root 或 sudo）執行。暫存目錄要放得下下載檔和解開後的內容，最好不要和 `/var/lib/libvirt/images` 在同一顆磁碟：

   ```sh
   mkdir -p ~/tp-import
   sh tp-import-<名稱>.sh ~/tp-import
   ```

   只接受 https 網址，轉址到 http 也會拒絕。SHA-256 不符時，下載檔會改名為 `.bad` 並停止，不會匯入。中斷了就再執行一次：核對過的檔案不會重新下載，下載到一半的會接著下載。`EXTRACT=1` 時會解開壓縮檔，只匯入解開的內容。檔內路徑開頭的 `/` 會去掉；tar 檔裡有含 `..` 的路徑，或要經由檔內的符號連結寫到外面時，會停在「解不開」；zip 檔裡的 `..` 會被去掉。每解開一個 tar 檔，就刪掉其中指向外面（絕對路徑或含 `..`）的符號連結並列出個數，這些連結不會匯入，後面的檔案也不會經由它們寫到暫存目錄外面。
3. 腳本列出要匯入的檔案數和大小、目的地，以及 VM 和 GPU 伺服器（`/var/lib/libvirt/images`）的剩餘空間；任一邊匯入後會剩不到 5 GB 就停止。確認後輸入 `y` 才會匯入，其他回答都不會匯入。VM 上已經有同名的資料時會停止，不會覆蓋或混入：不同的版本請改用新的名稱（修改 `NAME`）。上次中斷、還沒發佈的匯入留在資料目錄的 `.tp-incoming/<名稱>`（容器看不到），再執行一次會接著傳，傳完以這次的內容為準。傳完在 VM 上逐一核對，和這次的內容不同時（例如上次留下大小、時間都相同的舊檔）不會發佈：照訊息刪除 `.tp-incoming/<名稱>` 後再執行一次。
4. 腳本匯入到 VM 選單設定的資料目錄，還沒設定時是 `/srv/tp-gpu/datasets`，完成後會提醒你做上面的第 5 步。把腳本最後印出的容器裡的路徑 `/data/<名稱>`、摘要值，連同版本和可用範圍回覆同事。
5. 確認不再需要後，刪除暫存目錄 `~/tp-import/<名稱>`。決定不匯入時，也刪除 VM 上資料目錄裡的 `.tp-incoming/<名稱>`（如果有）。

## 指定資料夾、放入資料

VM 選單 13（GPU 角色 R2.2.5 起）。兩件事都在 VM 上做，不經 Claude 伺服器，也不經 Switch：

- **指定資料夾**：同事的工作資料夾（容器的 `/workspace`）在 VM 上再掛一次到 `/srv/tp-gpu/export/user<編號>`，你用 `tpadmin`、不用 sudo 就能讀寫。兩邊是磁碟上的同一份檔案，沒有複製，一邊改了另一邊馬上看得到。預設關閉，逐位同事開啟。
- **放入資料**：把 VM 上的一個資料夾複製一份到某位同事某個專案的 `data/<名稱>`，核對每個檔案的 SHA-256，並留下檔案清單讓同事核對。

容器的設定和掛載都不變：開啟、關閉指定資料夾都不用重新啟動容器，容器裡看不到 `/srv/tp-gpu/export`。

### 第一次使用前

1. 套用 R2.2.5 的設定包（見「日常維護」的「換新版的設定包」）。
2. 在 VM 上檢查這台支不支援：

   ```sh
   sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check
   ```

   它在 `/srv/tp-gpu` 底下的暫存資料夾試一次（掛上、實際讀寫、卸載、刪除），不碰同事的檔案。最後一行是「結論：支援。」才開啟；有 ✗ 的項目時不要開啟，保留整段輸出，照 `README-IT.md` 的「指定資料夾」核對。只用「放入資料」時不需要這一步。
3. 照下面的「交給同事以前：試用驗收」，用一位測試同事試一次。每一步都和預期相同，才為其他同事開啟或放入資料。

### 開啟、關閉、查看狀態

- **開啟**：選 13 →「開啟某位同事的指定資料夾」，輸入同事的名稱。腳本說明使用規則，回答 y 才開啟（預設「否」）。路徑是 `/srv/tp-gpu/export/user<編號>`，編號是「列出同事和容器」裡 `tp-gpu-user<編號>` 的那個數字。VM 重新開機後會自動掛上。沒有掛上時，腳本印出原因並改回關閉；開啟到一半按了 Ctrl-C 時也會改回關閉，要開啟就再選一次。開啟到一半 SSH 斷線時來不及改回：重新登入後選「查看狀態」，照它列出的處理。
- **關閉**：選 13 →「關閉某位同事的指定資料夾」。只卸載，檔案都不動。有程式還在用這個資料夾時（例如終端機停在裡面、正在複製）卸載不了，腳本會說明：離開以後再關閉一次。
- **查看狀態**：選 13 →「查看狀態」，列出每位同事是開啟還是關閉。登記和實際不一致時（例如上次關閉時卸載不了）會標出來，並說明要選哪一項。

### 使用規則

`/srv/tp-gpu/export` 只有 `tpadmin` 能進入（權限 700）。開啟後你看到的是這位同事的整個 `/workspace`：每個專案的程式、`data/`、`outputs/`、`checkpoints/`，以及 `tp env` 裝的環境。在這裡看，檔案的擁有者顯示成 `tpadmin`；磁碟上和容器裡仍然屬於同事，你新建的檔案同事在容器裡可以照常修改。

1. **可以讀寫**：每個專案的 `outputs/`、`runs/`、`checkpoints/`、`wandb/`。要拿結果時直接從這裡複製，不用請同事 `tp pull` 回 Claude 伺服器。
2. **`data/` 只用「放入資料」加入新的資料夾**：直接複製進去的沒有檔案清單，同事核對不了。已經放入的資料不要修改或刪除，要換就用新的名稱放新版。
3. **程式和 `.tp/` 只看不改**：同事從 Claude 伺服器同步時，程式會被蓋回去；`.tp/` 是 tp 的紀錄和環境，改了同事的指令會出錯。
4. **刪除沒有資源回收筒**：在這裡刪掉的，容器裡也跟著不見。改動或刪除前，先在 VM 選「列出同事和容器」看這位同事有沒有程式在跑：有的話等它結束，或請同事先停掉，不要改名或刪除它正在讀寫的檔案。寫到一半的檔案在這裡也看得到，最終結果等程式跑完再讀。
5. **都不用 sudo**：用 sudo 在指定資料夾裡新建檔案會失敗，但同事的檔案 root 仍然讀得到、改得了、也刪得掉。掛著的時候不要對 `/srv/tp-gpu/export` 或裡面的 `user<編號>` 用 `sudo rm -r`：刪掉的是同事的檔案；要收掉就用選單「關閉」。也不要用 sudo 改原來的路徑（`/srv/tp-gpu/user<編號>/workspace`），root 建立的檔案同事在容器裡改不了。
6. **只查看和複製，不要在裡面執行任何東西**：內容是同事的容器產生的，在這裡卻顯示成 `tpadmin` 的，而 `tpadmin` 在 VM 上可以用 sudo。掛載選項 `noexec` 只擋直接執行，擋不住工具去讀資料夾裡的設定或程式：
   - 不要在裡面執行 `git`（連 `git status` 也不要：資料夾裡的 `.git/config` 可以指定要執行的指令，而檔案顯示成你的，git 不會拒絕）、`make`、`pip`、`python3`（在裡面執行時會先載入同一個資料夾的模組）、`sh` 等，也不要用 IDE（例如 VS Code 遠端）開啟。
   - 終端機的提示字元會自動執行 git（顯示分支名稱的那種）時，先關掉再進去。
   - 用 `ls`、`less`、`cp`、`rsync`、`du`、`sha256sum` 這類只讀寫檔案的指令。要執行或用工具檢查的，先複製到別處、看過內容。
   - 符號連結不會被跟隨（`nosymfollow`，開啟時出現「Too many levels of symbolic links」；`ls -l`、`readlink` 仍然看得到它指向哪裡）。不要開啟 FIFO、socket 等特殊檔案：開啟 FIFO 的指令會一直等，另一端可能是容器裡的程式。
7. **放進去的檔案會進到容器**：容器裡的程式和 Claude 都讀得到，內容可能被傳至外部服務。只放核准給這位同事用的內容；文字檔也可能被 Claude 當成指示來讀，不要放來路不明的文件。
8. 從這裡複製出去的資料，照公司對這位同事資料的規定處理。指定資料夾不是備份：它和容器的 `/workspace` 是同一份檔案。以 root 執行的備份或掃描工具處理 `/srv/tp-gpu` 時請排除 `/srv/tp-gpu/export`（掛著時同一批檔案會出現兩次；`du` 也會算兩次，剩餘空間請看 `df`）。

### 放入資料

資料只給某位同事的某個專案用（不是所有容器共用的 `/data`）時用。不用先開啟指定資料夾。

1. 把資料夾放到 VM 上，例如在 GPU 伺服器執行 `scp -r <資料夾> tpadmin@172.31.251.2:`（放在 tpadmin 的家目錄）。VM 的磁碟要放得下這一份和放入的那一份。
2. 選 13 →「放入資料」，依序回答：放進誰的專案、哪個專案（同事用 `tp sync` 同步過的才會列出）、來源資料夾的完整路徑、放進 `data/` 的名稱（英數字和 `. _ + -`，以英數字開頭，最多 64 個字元，例如 `ecg-v2`）。
3. 腳本清點來源，印出檔案數、大小和最上層有什麼；同事的容器裡有程式在跑時也會列出來。確認列出的是核准給這位同事用的資料，回答 y 才開始複製（預設「否」，直接按 Enter 不放入）。
4. 腳本先複製到容器看不到的暫存區（`/srv/tp-gpu/user<編號>/incoming`），一邊計算 SHA-256；複製完把暫存區裡的每個檔案重算一次，兩次相同才一次改名放進 `data/<名稱>`（擁有者是同事），並寫下檔案清單 `data/.tp-manifest/<名稱>.sha256` 和放入記錄 `data/.tp-manifest/<名稱>.source`（放入時間、來源資料夾的名稱、檔案數和大小；同事和 Claude 讀得到，所以不寫 VM 上的完整路徑，完整路徑只記在 VM 的 `/var/log/tp-gpu-setup.log`）。容器不會看到放到一半的內容。
5. 把腳本最後印出的容器裡的路徑（`/workspace/<專案>/data/<名稱>`）、檔案數、大小和摘要值回覆同事。同事在 Claude 伺服器用 `tp data --verify <名稱> <摘要值>` 核對（Claude 角色 R2.2.5 起）。
6. 確認不再需要後，刪掉第 1 步放在 VM 上的那一份。

- 資料多時要一段時間，每 10 秒印一次進度。SSH 斷線時放入會中斷：資料多就先開 `tmux` 再執行選單，斷線後用 `tmux attach` 接回去。
- 中斷（斷線、Ctrl-C）時，複製到一半的不會出現在同事的 `data/`（放進去是最後一步的一次改名）。接回去後畫面上沒有「已放入」時，再放一次同一個名稱即可；若回答「已經有了」，表示上次在最後一刻放進去了：請同事用 `tp data --verify <名稱>` 核對，說沒有檔案清單時，刪掉那個資料夾再放一次。
- 斷線時複製到一半的會留在暫存區（容器看不到，但佔磁碟空間）：下次放入這位同事的資料時腳本會先清掉；不再放入時，刪除 VM 上的 `/srv/tp-gpu/user<編號>/incoming`（只有 root 讀得到，要用 sudo；不要動旁邊的 `workspace`）。
- 已經有同名的資料時會停止，不會覆蓋或合併：換一個名稱（例如加上版本 `ecg-v3`）。
- 名稱不能和核准的資料目錄（`/data`）裡已有的資料集相同：同事的 `tp data` 先查 `/data`，同名時查到、核對的是 `/data` 的那一份。腳本會請你換一個名稱；之後在 `/data` 匯入資料集時，也不要用已經放進同事專案的名稱。
- 來源裡有符號連結、特殊檔案（裝置、FIFO、socket），或檔名含反斜線、換行等控制字元、不是 UTF-8 時會停止，並指出是哪一個：換成實際的檔案或改名後再放入。資料夾最多 64 層。
- 放入途中來源有變動時（清點以後檔案多了、少了或大小不同，或某個檔案在複製時被修改）會停止，沒有放入：等來源不再變動後再放一次。
- 複製的這段時間，同事的專案資料夾或它的 `data/` 被改名或換掉時（例如容器裡的程式搬動了它）也會停止，沒有放入：和同事確認後再放一次。
- 放入以後 VM 的磁碟至少要留 5 GB，不夠時腳本不會開始。加大的做法見 `README-IT.md` 的「VM 的磁碟和記憶體」。
- 來源要是已經存在的資料夾，它和上層都不能是符號連結。不能是 `/`、系統的目錄（`/proc`、`/sys`、`/dev`、`/run`、`/etc`、`/root`、`/usr` 等，以及整個 `/var`：裡面只有 `/var/tmp` 底下的資料夾可以）、`tpadmin` 的家目錄本身或它的上層（少打一層時，整個家目錄會進到容器）、名稱以 `.` 開頭的資料夾和它裡面的資料夾（`.ssh`、`.config`、`.cache` 這類放的是設定和金鑰）、`/srv/tp-gpu` 本身，也不能是同事的檔案或 tp 的設定（`/srv/tp-gpu/user<編號>`、`export`、`build` 等）。這些檢查只擋常見的錯誤路徑：放入前仍要看第 3 步列出的內容是不是要放的那一份。
- 放入的資料夾權限是 755，檔案是 644（原本可執行的是 755），擁有者是同事；檔案的修改時間保留。
- 容器裡有程式在跑時也可以放入：新的資料放在新的資料夾，不會改到正在讀的檔案。程式要用新的資料，通常要重新執行，請和同事確認。

### 交給同事以前：試用驗收

第一次為同事開啟指定資料夾或放入資料以前，先用一位測試同事和一個沒有敏感資料的測試專案試一次。目的是在這台 VM 上實際確認三件事：兩邊真的是同一份檔案；保護都有生效；同事的容器不受影響。容器不用重新啟動，其他同事也不受影響。

每一步都寫了為什麼做、應該看到什麼。結果不同時停在那一步，不要往下做，也不要為其他同事開啟；保留那一步的畫面，交給發佈設定包的人。

- 只用「放入資料」、不開啟指定資料夾時，只做「準備」、第 1、5、7 步和「清理」。
- 下面以測試同事的編號 1（「列出同事和容器」裡的 `tp-gpu-user1`）和測試專案 `tp-accept` 為例。編號不是 1 時，把指令裡的 `user1` 都換成那個編號。
- 在 GPU 伺服器用 `ssh tpadmin@172.31.251.2` 登入 VM，下面的指令都在這裡以 `tpadmin` 執行。要用選單時執行 `sudo python3 -I tp-gpu-kit/gpu-side.py vm`，做完直接按 Enter 離開選單，回到命令列。
- 不要 `cd` 進指定資料夾，指令都用完整路徑：終端機停在裡面時，第 6 步的關閉會卸載不了。

**準備**（測試同事在 Claude 伺服器做）

目的：建立一個只有測試檔案的專案。「放入資料」只列出用 tp 同步過的專案，所以要先 `tp sync` 一次。第 5 步要這位同事用 `tp data --verify` 核對，所以 Claude 伺服器要已經換成 R2.2.5，這位同事也要照通知重新安裝過自己的 tp。

```sh
mkdir ~/tp-accept && cd ~/tp-accept
echo test > readme.txt
tp sync
```

1. **記下容器的啟動時間**（開啟以前）

   目的：第 7 步再看一次。時間沒變，表示整個過程容器都沒有重新啟動：同事在跑的程式沒有中斷，容器的掛載也沒有變（要改掛載只能重建容器，重建一定會重新啟動）。

   ```sh
   sudo docker inspect -f '{{.State.StartedAt}}' tp-gpu-user1
   ```

   應該看到：一個時間，例如 `2026-12-19T03:12:45.123456789Z`。抄下來。

2. **開啟指定資料夾**

   目的：為測試同事開啟，並確認登記、實際的掛載、開機時自動掛上的設定三者一致。

   在選單選 13 →「開啟某位同事的指定資料夾」，輸入測試同事的名稱。畫面會說明使用規則，看完回答 y。再選 13 →「查看狀態」。

   應該看到：開啟時印出「✓ 已開啟：/srv/tp-gpu/export/user1（…）」；查看狀態時，這位同事是「開啟：/srv/tp-gpu/export/user1」。

3. **確認保護都在、容器看不到**

   目的：指定資料夾裡的內容是容器產生的。掛載選項 `nosymfollow`（不跟隨符號連結）和 `noexec`（不能直接執行）讓你在 VM 上不會誤開容器放的連結、誤執行容器放的程式。容器裡看不到 `/srv/tp-gpu`，同事和 Claude 就碰不到指定資料夾和放入資料的暫存區。最後選 5，確認原有的防火牆和容器檢查照舊通過：容器檢查也會確認沒有容器掛著指定資料夾或暫存區，同事之間的資料夾沒有重疊。

   ```sh
   findmnt -no OPTIONS /srv/tp-gpu/export/user1
   sudo docker exec tp-gpu-user1 ls /srv/tp-gpu
   ```

   再在選單選 5「檢查（防火牆、容器設定）」。

   應該看到：第一個指令印出的選項裡有 `nosymfollow`、`noexec`、`nosuid`、`nodev`；第二個印出 `No such file or directory`；選 5 印出「規則都在，和設定一致。」和「tp-gpu-check：… 都符合規定。」，`tp-gpu.service`、`tp-gpu-firewall.timer` 都是「執行中」。

4. **兩邊是同一份，改了馬上看得到**

   目的：證明指定資料夾不是副本，而是同一份檔案的另一個入口：你在 VM 上新增、修改、刪除，容器裡馬上看到；容器裡改的，你也馬上看到。這些你都不用 sudo；你新建的檔案屬於同事，同事在容器裡照常能改。

   兩邊輪流寫同一個檔案，再從兩邊讀：

   ```sh
   echo 1-vm > /srv/tp-gpu/export/user1/tp-accept/check.txt
   sudo docker exec tp-gpu-user1 sh -c 'echo 2-container >> /workspace/tp-accept/check.txt'
   echo 3-vm >> /srv/tp-gpu/export/user1/tp-accept/check.txt
   cat /srv/tp-gpu/export/user1/tp-accept/check.txt
   sudo docker exec tp-gpu-user1 cat /workspace/tp-accept/check.txt
   ```

   應該看到：兩次 `cat` 都印出 `1-vm`、`2-container`、`3-vm` 三行，順序相同。

   看檔案屬於誰：

   ```sh
   ls -l /srv/tp-gpu/export/user1/tp-accept
   sudo docker exec tp-gpu-user1 ls -l /workspace/tp-accept
   ```

   應該看到：在 VM 上，`check.txt` 和 `readme.txt` 都屬於 `tpadmin`（所以你不用 sudo）；在容器裡都屬於 `dev`，也就是同事（所以同事照常能用）。

   刪掉測試檔：

   ```sh
   rm /srv/tp-gpu/export/user1/tp-accept/check.txt
   sudo docker exec tp-gpu-user1 ls /workspace/tp-accept
   ```

   應該看到：只剩 `readme.txt`。在指定資料夾刪掉的，容器裡也馬上不見，沒有資源回收筒。

5. **放入資料**

   目的：確認資料完整放進同事的專案，同事核對得了；同名的資料不會被蓋掉；同事的容器裡有程式在跑時，放入前會先提醒你。

   先準備一個小的測試資料夾，再在容器裡啟動一個 10 分鐘後自己結束的程式（代表同事正在跑的程式）：

   ```sh
   mkdir ~/tp-accept-data
   echo hello > ~/tp-accept-data/a.txt
   sudo docker exec -d tp-gpu-user1 sleep 600
   ```

   在選單選 13 →「放入資料」，依序輸入測試同事的名稱、`tp-accept`、`/home/tpadmin/tp-accept-data`；名稱直接按 Enter（用 `tp-accept-data`），確認後回答 y。

   應該看到：放入前印出「1 個檔案，共 6 B（6 bytes）」和「…的容器裡有程式在跑：sleep 600（已執行 …）」（同事自己有程式在跑時，列的可能是那個程式）；放入後印出「✓ 已放入 …」和「摘要值：…」。

   把摘要值交給測試同事（或經發佈設定包的人轉交），請這位同事在 Claude 伺服器的 `~/tp-accept` 執行：

   ```sh
   tp data --verify tp-accept-data <摘要值>
   ```

   應該看到（請同事回覆）：「相符：…」和「和你給的摘要值相同。」。

   再選一次 13 →「放入資料」，輸入同樣的同事、專案、資料夾和名稱。

   應該看到：「✗ … 已經有了：放入不會覆蓋或合併，請換一個名稱…」，沒有放入。

6. **關閉指定資料夾**

   目的：確認關閉只是卸載：VM 上的這個入口不見了，同事的檔案都還在（第 7 步核對）。

   在選單選 13 →「關閉某位同事的指定資料夾」，輸入測試同事的名稱。再選 13 →「查看狀態」。

   應該看到：關閉時印出「✓ 已關閉 …（/srv/tp-gpu/export/user1 已卸載，檔案都在原來的地方）」；查看狀態時，這位同事是「關閉」。

7. **最後檢查：容器沒有受影響**

   目的：和第 1 步比，確認整個過程容器沒有重新啟動、掛載沒有變；同事的檔案都在；原有的防火牆和容器檢查照舊通過。

   ```sh
   sudo docker inspect -f '{{.State.StartedAt}}' tp-gpu-user1
   sudo docker exec tp-gpu-user1 cat /workspace/tp-accept/readme.txt /workspace/tp-accept/data/tp-accept-data/a.txt
   ```

   再在選單選 5。

   應該看到：時間和第 1 步抄下的完全相同；接著印出 `test` 和 `hello`；選 5 印出「規則都在，和設定一致。」和「tp-gpu-check：… 都符合規定。」。

**清理**

目的：收掉測試用的檔案。`sleep 600` 會自己結束。第二個指令刪掉容器裡整個測試專案，只用在「準備」建立的 `tp-accept`。

```sh
rm -r ~/tp-accept-data
sudo docker exec tp-gpu-user1 rm -r /workspace/tp-accept
```

測試同事可以刪掉 Claude 伺服器上的 `~/tp-accept`。

**之後：下次 VM 重新開機以後**

目的：確認開啟的指定資料夾在重新開機後會自動掛上。不用為此專門重新開機（會中斷所有容器）。

下次 VM 因為別的原因重新開機以後（例如更新 VM 的套件、GPU 伺服器的更新），選 13 →「查看狀態」。

應該看到：重新開機前開啟的同事，仍然是「開啟：…」（那時要有同事是開啟的，這一項才確認得到）。顯示「狀態不一致」時，照畫面說的選 1 再開啟一次，並把畫面交給發佈設定包的人。

**沒有另外試的**：符號連結不會被跟隨、不能直接執行、`tpadmin` 不用 sudo 讀不到原來的路徑。「第一次使用前」第 2 步的 `check` 已經在這台 VM 上實際試過；第 3 步也確認了測試同事的指定資料夾掛著同樣的選項。逐項的完整做法（要更仔細核對，或 IT 複審時用）見 `README-IT.md`「驗收」的「指定資料夾、放入資料（VM 裡）」。

## 日常維護

- **重新啟動容器**：換共用映像、改資源上限或 `/data`、套用新版的設定包以後，容器要重新啟動才會用上新的設定。重新啟動會中斷容器裡在跑的程式（workspace 的檔案會留著），所以腳本先列出哪些容器有程式在跑（例如 `taro（tp-gpu-user1）：python train.py（已執行 03:12:45）`），再讓你選：
  1. **全部重新啟動**：列出的程式會中斷，請先通知同事，讓他們存好 checkpoint。
  2. **只重新啟動沒有程式在跑的容器**：有程式在跑的，等跑完再處理。
  3. **先不要**（直接按 Enter）。

  還沒重新啟動的容器，VM 的「列出同事和容器」會標出「新的設定還沒生效」，也列出裡面在跑的程式。等程式跑完，在 VM 選「重新啟動容器」，一樣會先列出、再讓你選。
- **更新 VM**　先在沒有維護代理的一般管理連線檢查任務。由管理員在選單 7 確認停機，等容器服務確實停止後才能使用有維護代理的連線，再選 7 更新。若已停機可直接進入維護階段。結束所有維護連線並按提示處理重啟。使用一般連線核實代理關閉、規則生效，再按需選 11 啟動，選 5 檢查。
- **GPU 伺服器的更新**：核心、QEMU、libvirt、OVMF。QEMU 更新後，VM 要重新啟動才會用到新版：`sudo virsh shutdown tp-gpu-vm`，關機後 `sudo virsh start tp-gpu-vm`。重新啟動 VM 會中斷所有容器：先在 VM 選「列出同事和容器」看誰有程式在跑，通知同事。
- **變更 Python 套件**　R2.2.4 起，只有某個專案要用的軟體（PyPI 套件、Ubuntu 套件），同事會用 `tp env` 在 Claude 端下載、核對後裝進自己容器的 `/workspace`，不用找你，也不改映像；這裡的加裝和完整重建是給所有容器共用的。換了共用映像或加裝套件以後，用了 `tp env` 的專案在 `tp run`、`tp bg` 前會提示同事重新執行 `tp env`（在容器裡重裝），請換之前一併通知。先在可信原始碼維護套件清單，重新發佈並使用新角色包。不同類型的變更見下文。
  - **加裝 Python 套件**
    1. 在發佈前維護原始碼中的 `container/requirements-extra.txt`，一行一個套件。發佈後保持角色包原樣。
    2. 執行 `python3 -I gpu-side.py build`，選 2。腳本找出這些套件和它們需要的其他套件（已經在共用映像裡的不再打包），產生 `tp-gpu-extra.tar.gz`，印出 SHA-256。
    3. 照共用映像的方式搬進 VM（先到 GPU 伺服器，再 `scp` 到 VM 的 tpadmin 家目錄），在 VM 選「加裝 Python 套件」→「裝新的一份」，貼上 SHA-256。腳本列出和目前裝的相比，加上、換版本、拿掉了哪些套件，問過才換上。換上後每個容器馬上能用。

    要注意：
    - 每次打包的是清單上的全部套件，新的一份取代 VM 上的舊的一份。要多加一個套件時，在清單加一行，原來的不要刪；要拿掉某個套件，刪掉那一行再打包。全部不要了：VM 選「加裝 Python 套件」→「全部清掉」。
    - 套件只從 PyPI 下載，而且只用預先編譯好的版本（wheel），不在建置用的電腦上編譯。
    - 有套件要換版本或拿掉時，腳本預設不換：容器裡在跑的程式可能正在用。不想讓套件跟著 PyPI 換新版，就在清單寫明版本。
    - 建置用的電腦上的 `tp-gpu-base`，要和 VM 裡的是同一個（最後建置、搬進 VM 的那一個）；不是的話，VM 會拒絕這一份。
    - 加裝不能換掉共用映像裡已經有的套件（例如升級 numpy），也不能加 torch、torchvision、torchaudio：打包時腳本會擋下來，說明原因，這些請用完整重建。
  - **完整重建**　在原始碼維護 `container/requirements.txt` 和 `container/Dockerfile.base` 後重新發佈。在新建置包執行 `build` 選 1，搬運並獨立核對映像，在 VM 選 6 換共用映像，必要時用選單 12 套用同版安裝檔，確認全部容器已重建，重新驗收。
    - 照舊映像打包的加裝套件，和新映像可能不合，VM 換映像時腳本會問要不要清掉（建議清掉）。所以完整重建前，先把 `requirements-extra.txt` 裡要一直用的套件移到 `requirements.txt`；其他的，換好映像後再用選 2 照新映像打包一次。
- **每個容器的記憶體、CPU 上限**：VM 選「改每個容器的資源上限（記憶體、CPU）」。**VM 本身的記憶體和 CPU**：GPU 伺服器選「VM 的 CPU 和記憶體」（見「保留給 VM 的 GPU、CPU、記憶體」）。
- **容器要重新啟動時**（更新了驅動，或 Docker 停過以後容器沒有回來）：VM 選「重新啟動容器」。
- **換新版的設定包**：
  1. 分別核對 GPU 和建置機的新角色包，解壓到新目錄。保全舊的檔案及映像，勿將其他版本資料混在一起。
  2. 在新 GPU 角色包執行 `sudo python3 -I gpu-side.py gpu`，確認變更內容後才套用。涉及網路或資源重設時安排停機。
  3. 選「再印一次進 VM 的指令」。保全並移開 VM 中舊的套件目錄後複製新的 GPU 角色包。一般更新用無代理的管理連線。程式不會代為刪除舊目錄。
  4. VM 選「套用新版的設定包」。腳本換上新的容器設定檔，容器的設定有改時，重建每位同事的映像，再問要不要重新啟動容器（同上，會先列出誰有程式在跑）。只改了說明文字的檔案，不用重建映像、不用重新啟動容器，腳本會說明。
     - **換到 R2.2.5**：只多了指定資料夾的檔案和新的設定檢查，不用重建映像、不用重新啟動容器；GPU 伺服器自己裝的檔案沒有變動。這一版起 `/srv/tp-gpu/export` 留給指定資料夾，容器不能掛載那裡。核准的資料目錄照本手冊設在 `/srv/tp-gpu/datasets` 的不受影響。設在 `/srv/tp-gpu/export` 底下的，或改過 `/data` 但還有容器沒重新啟動、仍掛著那裡的，腳本會先停下來，一個檔案都不更新，並說明要先做什麼（把資料搬到別的名稱、選 8 改路徑，或選 11 重新啟動那些容器）。
  5. 重新檢查授權、實際映像及工作負載。依 `REVIEW.md` 驗收通過才恢復服務。
- **同事換金鑰**：跳板機的管理員會送來新的申請碼。VM 選「新增同事」貼上，回答 y；把印出的開通碼交給 Switch 的管理員。
- **Switch 的來源 IP 改了**（例如 VPN 的設定改了，Switch 的「送出測試連線」會逾時）：GPU 伺服器選「重新找 SWITCH_IP（Switch 的來源 IP 改了）」，同時請 Switch 的管理員選「送出測試連線給 GPU 伺服器」。防火牆會換成新的位址；有啟用 ufw 時，舊位址的放行規則也會一起刪掉。
- **磁碟**：所有容器共用 VM 的磁碟，沒有個別的配額。同事的檔案在 VM 的 `/srv/tp-gpu/userN/workspace`。同事用 `tp env` 裝的套件環境也在這裡（專案的 `.tp/env` 和 `/workspace/.tp-cache/env`，一個裝了編譯器和中文字型的環境約 1.5 GB）；同事之後執行 `tp env` 安裝或更新環境時，會清掉 60 天沒用的下載檔和不再使用的舊環境。
- **GPU 伺服器的位址改了，或換一台 GPU 伺服器**：見下一節。

## GPU 伺服器換位址或換機器

**只換了位址**（同一台機器，VM 和容器都沒動）：

1. 核對新私網位址。分別在 GPU 主機、VM 和 Switch 的角色包中執行 `sudo python3 -I gpu-side.py ROLE --set-server`，把 ROLE 換成 `gpu`、`vm`、`switch`。只變更本機管理設定，仍需以下步驟。
2. 新介面就緒後在 GPU 主機選 4，核對代理埠和防火牆。VM 核對新開通碼所使用的地址。
3. **請 Switch 的管理員**在 Switch 選「GPU 伺服器的位址改了」。Switch 會產生新的 Switch 碼交給跳板機的管理員；同事不用做什麼，正在用的連線會斷一次，之後自動重連。
4. 如果 Switch 的「送出測試連線」逾時（VPN 的來源 IP 也變了），照「日常維護」的「Switch 的來源 IP 改了」做。

**換一台新的 GPU 伺服器**（VM 和容器都是新的，每位同事要重新開通一次）：

1. 先停舊入口並撤銷不再使用的授權。新機首次設定時輸入獨立確認的 VPN 位址。
2. 新機器照「第一次設定」的 GPU 伺服器和 VM 兩段做。
3. 位址不同時，請 Switch 的管理員照上面的第 3 步做。
4. **新的 VM**：向跳板機的管理員要每位同事的申請碼，選「新增同事（貼上申請碼）」逐一貼上。請照原來的容器埠由小到大的順序貼（Switch 的管理員在 Switch 選「列出已登記的同事」可以看到每個人的容器埠），這樣每個人的容器埠和資料夾（`userN`）才會和原來相同。
5. 把每個新的開通碼交給 Switch 的管理員（容器埠和原來相同的話，Switch 會說已經登記過了），再轉給跳板機的管理員。容器的主機金鑰換了，跳板機的管理員會給每位同事新的連線碼。
6. **同事的檔案不會自動搬**：要保留的話，把舊 VM 的 `/srv/tp-gpu/userN/workspace` 用你們核准的方式複製到新 VM 的同一個位置，擁有者和權限保持原樣。核准的資料照「放核准的資料（/data）」再放一次。
7. 舊機器停用時，照「移除這台的設定」移除；VM 的磁碟裡有同事的檔案，請照公司的規定清除。

## 另一個設定腳本正在執行

同一台機器一次只能執行一個設定腳本（`gpu-side.py`、`claude-side.py`），以免兩個同時改同一個設定。上一次的還沒結束（例如還停在「執行？」時 SSH 斷了，或開在另一個視窗）就再執行時，腳本會列出那一個是誰在什麼時候執行的、在哪個終端機（tmux、screen、SSH）、現在在做什麼（在等人輸入、正在執行某個指令，或被暫停了），再說明怎麼處理：

1. **找得到它的視窗**：回到那個視窗，把它做完，或按 Ctrl-C 結束它。tmux 裡的用 `tmux attach`、screen 裡的用 `screen -r` 接回去。狀態是「被暫停了」（在它的終端機按過 Ctrl-Z）時，在那個終端機輸入 `fg`。
2. **找不到它的視窗**（例如 SSH 已經斷線）：腳本問「在這裡停止它（PID …）？」時回答 y，等於在它的視窗按 Ctrl-C。已經完成的步驟不受影響，做到一半的那一步下次會從頭再做。15 秒內沒有結束時，腳本會印出強制結束的指令（`sudo kill -KILL <PID>`，它正在執行的指令會直接中斷）。
3. **它正在安裝套件或更新開機設定**（狀態是「正在執行 apt-get …」「dpkg …」「update-initramfs …」「update-grub …」）：腳本不會讓你在這時停止它，請等它做完再執行一次，通常幾分鐘。中途停止的話，套件可能只裝了一半，或下次開機會有問題。
   - 超過 30 分鐘還沒做完：先看它在做什麼，`ps -o pid,etime,args --ppid <PID>` 列出它啟動的指令和執行了多久，`sudo tail /var/log/apt/term.log` 看安裝的進度。確定卡住了（例如下載一直沒有進度），才停止那個指令：`sudo kill -INT <那個指令的 PID>`。
   - 安裝套件被停掉以後，先執行 `sudo dpkg --configure -a` 把裝到一半的套件做完，再執行設定腳本。
   - 更新開機設定被停掉以後，重新開機之前先執行 `sudo update-initramfs -u -k all` 和 `sudo update-grub`，兩個都成功了才重新開機。

腳本說查不到是哪一個程式，或你想自己處理時：

```sh
ps -eo pid,user,stat,lstart,args | grep -E '[g]pu-side[.]py|[c]laude-side[.]py'
sudo kill -INT <PID>       # 等於在它的視窗按 Ctrl-C
sudo kill -CONT <PID>      # STAT 那一欄有 T（被暫停了）時，再送這個，它才會處理 Ctrl-C
sudo kill -KILL <PID>      # 15 秒後還在才用：它正在執行的指令會直接中斷
```

- **不要刪 `/run/tp-gpu-setup.lock`**：鎖是執行中的程式拿著的，刪掉檔案不會讓它停下來，只會讓兩個腳本同時改設定。程式結束時（包括強制結束）鎖會自動放開，重新開機也會清掉。
- **別的程式正在安裝套件**（例如 Ubuntu 每天的自動更新 unattended-upgrades）：腳本要安裝套件時會等它做完，最多 10 分鐘，畫面上有「另一個程式正在安裝或更新套件（PID …）」。10 分鐘還沒做完時腳本會停下來：用 `ps -fp <PID>` 看它還在不在，做完了再執行一次。不要刪 `/var/lib/dpkg/` 裡的 lock 檔。

## 移除這台的設定

不再使用，或要整個重來時用。腳本先列出這台找到的 tp 設定（包括以前的版本留下的），問「移除上面這些？」（預設「否」）才動手；會刪掉資料的項目另外再問一次。執行的指令記在 `/var/log/tp-gpu-setup.log`（這個紀錄檔留著）。腳本不能用時，手動的指令見 `README-IT.md` 的「移除：手動做法」。

整套不用了的話，先請跳板機的管理員移除每位同事、停掉通道，再移除 GPU 端的機器（各台的管理員照自己的手冊）。

**GPU 伺服器**：`sudo python3 -I gpu-side.py remove gpu`

依序移除：

1. 每分鐘的檢查 tp-vm-guard（先停掉，免得移除到一半它又套用回去）。
2. VM tp-gpu-vm：先正常關機（最多等 3 分鐘，關不掉時問要不要強制關機），再刪除它的設定。
3. VM 的磁碟 `/var/lib/libvirt/images/tp-gpu-vm.qcow2`：**另外問，預設不刪**。VM 裡的一切（包括同事的檔案）都在裡面，刪了就救不回來。留著的話，之後重新設定 GPU 伺服器時會直接用它。
4. 下載的 Ubuntu 雲端映像、驗證用的檔案、VM 第一次開機用的設定光碟。
5. 轉送埠 tp-vm-proxy@2222–2299（正在用的連線會中斷）。
6. libvirt hook，之後重新啟動 libvirtd（執行中的其他 VM 不受影響）。
7. ufw 裡放行 Switch 的規則（換過位址留下的舊規則也一起刪）。
8. GPU 伺服器的防火牆（nftables 的 `inet tp_vm` 表）。
9. VM 專用的隔離網路 tp-vm。設定時停用了 libvirt 的 default 網路的話，改回開機自動啟動。
10. 保留給 VM 的資源：GPU 伺服器上的程式改回可以用所有的 CPU 和大分頁，放掉保留的大分頁；設定時限制過 CPU 的其他 VM，改回原來的設定。
11. `/etc/default/libvirt-guests` 改過的兩個值改回設定前的值。
12. GPU 直通的開機設定，再執行 update-grub、update-initramfs。**要重新開機**，4090 才會回到 GPU 伺服器原本的驅動。
13. systemd 的單元檔和 `/srv/tp-vm`。
14. 以前的版本留下的（見下面「舊版留下的設定」）。
15. 進度紀錄 `/var/lib/tp-gpu-setup/gpu.json`。

不會動：設定時安裝的套件（QEMU、libvirt 等，這台也許還有別的 VM；腳本會印出移除的指令），和 BIOS 的設定。

**VM**：在 GPU 伺服器上執行 `ssh -t tpadmin@172.31.251.2 sudo python3 -I tp-gpu-kit/gpu-side.py remove vm`

要留著 VM、只清掉 VM 裡的設定時用（例如 VM 裡要重新設定）。要整台 VM 都不要的話，在 GPU 伺服器移除就好，不用先做這個。

1. 指定資料夾：停用每位同事的 `tp-gpu-export@` 服務並卸載，刪掉空的掛載點 `/srv/tp-gpu/export` 和放入資料的暫存區 `userN/incoming`（同事的檔案不動）。還掛著時（有程式在用那個資料夾）腳本停在這裡，後面的都不做：離開以後再移除一次。
2. 停止 tp-gpu 服務和防火牆的檢查，移除所有容器（容器裡在跑的程式會中斷）。
3. VM 的防火牆（nftables 的 `inet tp_gpu` 表）。
4. 共用映像和每位同事的映像。
5. `/srv/tp-gpu` 裡的設定：`build`、`users.json`、加裝的 Python 套件、每位同事的金鑰。
6. 每位同事的檔案 `/srv/tp-gpu/userN`：**另外問，預設不刪**。留著的話，擁有者會顯示成數字 UID（61000 起），之後重新新增同事時不會自動接回去。
7. 進度紀錄。

不會動：NVIDIA 驅動、Docker，以及 `/srv/tp-gpu` 裡其他的資料夾（例如核准的資料 `/srv/tp-gpu/datasets`）。

**建置用的電腦**：腳本沒有在這台留下自己的設定，自己刪掉這些就好：

```sh
docker image rm tp-gpu-base:latest
docker image rm nvidia/cuda:12.6.3-runtime-ubuntu24.04   # 選過 CUDA 12.8 的話是 nvidia/cuda:12.8.1-runtime-ubuntu24.04；別的工作也用它時不要刪
docker builder prune                                     # 建置的快取：會清掉這台所有的建置快取，這台的 Docker 還有別的用途時不要執行
rm -f tp-gpu-base.tar.gz tp-gpu-extra.tar.gz             # 在執行 build 的資料夾
```

最後刪掉設定包資料夾。

Docker 是用 sudo 讓腳本裝的，而這台不再用 Docker 時，照 Docker 官方文件移除（會刪掉這台所有的映像、容器和建置快取）：

```sh
sudo apt-get purge docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-ce-rootless-extras
sudo rm -rf /var/lib/docker /var/lib/containerd
sudo rm -f /etc/apt/sources.list.d/docker.list /etc/apt/keyrings/docker.asc
```

**舊版留下的設定**

`remove gpu`、`remove vm` 也會找出以前的版本留下的設定，列在同一份清單裡一起移除：

- **12-09 以前的版本、`setup_gpu_server2` 部署的**：檔案的位置和這一版相同，上面的清單已經包含。
- **最早的 GPU 偵錯工具**（`setup-gpu-server` 資料夾的 `01_gpu_server.py`，在 GPU 伺服器上直接跑容器）。它的機器分法和現在不同，哪一台裝過哪一部分不一定，所以每台移除時都檢查全部，只動找到的：
  - 服務 `dbg-gpu-uplink.service`（反向通道）、`dbg-gpu-sshd.service`（容器入口的 sshd）
  - 有 `local.gpu-debug.setup` 標籤的容器（裡面在跑的程式會停掉；掛進去的專案資料夾不會動）
  - 帳號 `dbg-uplink`、`dbg-run`、`dbg-hop`、`dbg-relay`，和 `/etc/ssh/dbg-keys`
  - `sshd_config` 裡 `# BEGIN gpu-debug …` 到 `# END gpu-debug …` 的區塊、`/etc/ssh/sshd_config.d/10-gpu-debug-allow.conf`（改完先用 `sshd -t` 檢查，不通過就還原）
  - `/etc/dbg-gpu`、`/etc/dbg-uplink`、`/var/lib/dbg-uplink`、`/var/lib/dbg-run`、`/etc/sudoers.d/dbg-gpu`（和它寫到一半留下的 `/etc/sudoers.d/tmp…`）、`/usr/local/sbin/dbg-container-exec`、`/usr/local/libexec/dbg-ssh-command`
  - 不會動：舊版的專案資料夾和裡面的 `debug/`；`/etc/ssh/sshd_config.before-gpu-debug`（舊版的備份，確認不需要以後自己刪）

只想清掉舊版、保留這一版的設定時，照 `README-IT.md`「移除：手動做法」的「舊版 GPU 偵錯工具」逐項刪。

## 紀錄在哪裡

- 每台機器：`/var/log/tp-gpu-setup.log`（腳本執行過的指令和結果）
- GPU 伺服器：`journalctl -u tp-vm-guard.service`（每分鐘的檢查，包括「已修正：」「✗ 資源：」）、`journalctl -u 'tp-vm-proxy@*'`、`/var/log/libvirt/qemu/tp-gpu-vm.log`
- VM：`journalctl -u tp-gpu.service -u tp-gpu-firewall.service`；同事的 SSH 登入：`sudo docker logs tp-gpu-userN`（N 見 VM 的「列出同事和容器」）；指定資料夾的掛載：`journalctl -u 'tp-gpu-export@*'`。開啟、關閉指定資料夾和每次放入資料（來源、放進哪裡、檔案數、大小、摘要值）都記在 `/var/log/tp-gpu-setup.log`

## 既有環境

**更新前**　先保全既有檔案，核對協定版本與角色。只使用對應角色包。請參閱 `README.md` 的更新說明。
