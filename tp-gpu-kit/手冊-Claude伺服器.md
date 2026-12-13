# Claude 伺服器 · R2.1.2 管理手冊

## 安裝前

本機只接收 `tp-claude.zip`。完整審查包、其他管理手冊、後端日誌、其他角色金鑰與設定資料留在獨立管理環境。不要保留能登入跳板管理 Shell 的帳號、密鑰或代理，亦不能從雲控制台、共享系統和備份取得管理資料。

請網路管理員獨立確認本機到跳板的來源位址。若地址、主機身分或權限有疑問，先停止開通。在獨立管理端核對舊資料，包含帳戶、SSH 設定、歷史日誌、專案、同步資料與備份。不要刪除進度檔略過檢查。

## 初次部署

1. 從可信管道獨立核對 ZIP 的 SHA-256。解壓到新的受控目錄。核對 `START.md` 和 `release.json` 的角色、版本和檔案。資料夾內只應有這兩個檔案、`claude-side.py`、`claude-side/install-tp.py` 和 `claude-side/tp`。
2. 進入解壓後的 `tp-gpu-kit`，確認程式由可信人員管理，執行 `sudo python3 -I claude-side.py claude`。管理員只貼獨立核實的 SITE 設定碼，核對入口和主機指紋。無法核對主機身分時先停止。
3. 檢查 `/opt/tp-gpu/` 應有 `site.code`、`install-tp.py` 和 `tp`。一般帳戶只能讀取或執行。這個目錄的檔案清單不代表整台伺服器已完成歷史資料檢查。
4. 每位用戶以自己的帳戶執行 `python3 -I /opt/tp-gpu/install-tp.py`，不要加 sudo。登記中性名稱，將 USER 同事碼交給跳板管理員，只收自己的 ACCESS 連線碼。拿到後再執行同一指令。不要代轉其他代碼，也不要把完整代碼或錯誤截圖貼入對話。
5. 執行 `tp ps` 檢查狀態。選一個可公開的測試專案，依序執行 `tp info`、`tp sync`、`tp sh` 和 `tp run "python3 -c 'print(6 * 7)'"`，確認可以開啟終端、執行程式和返回結果。

## 檢查與維護

- `tp` 使用 `~/.ssh/tp-gpu.conf` 連線，另在一般 SSH 設定中加入 Include。容器支援互動式開發、同步與取回結果。進入互動終端請用 `tp sh`。設備名稱、日誌和路徑若含敏感資訊，應於資料放入容器前處理。
- 個人設定主要在 `~/.ssh/tp-gpu.conf`、`~/.ssh/tp-gpu.known_hosts`、`~/.ssh/tp-gpu.json`、`~/.ssh/tp_gpu_ed25519` 及其公鑰、`~/.local/bin/tp` 和 `~/.claude/CLAUDE.md` 的受管區塊。必要時安裝程式會補上 PATH。
- 若發現舊檔、舊指紋或無法核實的設定，暫停安裝並保全資料。程式只檢查已知的歷史紀錄，不會清除所有歷史紀錄。可在管理員選單 3 檢查工具及跳板主機指紋。換 SITE 用選單 1，更新本機工具用選單 2。各帳戶仍須重新執行個人安裝程式。
- 離職或撤銷授權時，先由獨立管理員停用入口、撤銷相應金鑰和現有連線。個人用 `python3 -I /opt/tp-gpu/install-tp.py --remove` 預覽並按提示確認。整機移除由管理員在核准的角色目錄執行 `sudo python3 -I claude-side.py remove claude`。移除可能刪除設定、專用金鑰及舊工具，先保存必要資料並核對範圍。
