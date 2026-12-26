# cloud-hosts-setup

## tp-gpu-kit R2.3.4

[下载 Mac 管理包](releases/tp-gpu-r2.3.4-mac.zip?raw=true) · [单独下载 Claude 角色包](tp-gpu-kit/packages/tp-claude.zip?raw=true) · [分发人手册（安装与升级）](tp-gpu-r2.3.4-mac/README.md) · [用户手册](tp-gpu-kit/手冊-用戶.md) · [安装复核记录](tp-gpu-r2.3.4-mac/INSTALL-REVIEW.md)

R2.3.4 补上 R2.3.3 缺的配置一致性检查（来自 R2.3.3 的独立复审），**用直连的请尽快换上，换好以前不要贴新的直连码，也不要换金钥**。直连的设置文件都在、ssh 也读得懂，但是私钥指到不存在的文件或另一条连接的私钥，或保存的主机金钥不是原来那台跳板机的时候，R2.3.3 仍当成完整的：连着的连接没有异常，贴上新的直连码照样换，新的跳板机没有完全连上时，就换不回原来的。现在照 ssh 自己读到的逐项核对，这台记下了直连码时以它为准；对不上的说出是哪一项、应该是什么，连着的连接不动，补回来以前不能换跳板机，也不能换金钥。不会自动接受别的主机金钥，核对主机金钥的要求也没有放宽。第一次设置、原来的跳板机已经连不上时的做法和换金钥都照旧。只有 GPU 宿主机和 VM 的角色包有变动，VPN（例如 WireGuard）、路由、防火墙、VM、容器和数据都不碰。说明见 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「設定檔或私鑰不見了、不能用時」。复审列出的三种情形都用真实的 ssh、sshd 和 systemd 重现并确认已经修正，但只在一台机器上测过，还没有在真实的线路上用过。

R2.3.3 修正 R2.3.2 自动换回来的两个问题。一是换回来的时候，GPU 服务器的 systemd 刚好有一次没有接受重新启动的要求，会一直停在用户连着新的、管理员连着原来的跳板机，画面还显示两条都连上了；现在每一条都确认真的用该用的设置重新启动过，没有的话自动再试，不会中断已经换好的另一条。二是直连的设置文件缺了一个时，贴上新的直连码会被当成第一次设置，直接覆盖并重新启动两条还连着的连接；现在会列出缺了什么（包括服务的账号读不到、ssh 读不懂的）、保留连着的连接，先补回来才能换。换金钥时也先确认换得了，才印出新的直连金钥码。说明见 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「換設定時，連不上會自動換回來」。

R2.3.2 让直连的设置改了以后，连不上时自动换回原来的。原来贴上新的直连码会直接覆盖设置，新的连不上就失去联系；停用 Switch 以后，这会让所有人同时连不上。现在 GPU 服务器先用新的设置另外登录跳板机，登录得了才换；用户和管理员的两条连接都连上、维持住才算换好，否则换回原来的设置、重新连接。这由 GPU 服务器上独立的服务完成，管理员的 SSH 断线、脚本退出或重新开机都不影响，也不用人确认；原来的跳板机也连不回去时会明确说恢复失败，并轮流试两组设置。只有 GPU 宿主机和 VM 的角色包有变动，VPN（例如 WireGuard）、路由、VM、容器和数据都不碰。说明见 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「換設定時，連不上會自動換回來」。只做过自动测试，和公司内网隔离以前请照 [README-IT.md](tp-gpu-kit/README-IT.md)「驗收」的「連入」最后一段在真实的机器上试一次。

R2.3.1 让「直连」可以从零开始用：全新的跳板机、全新的 Claude 服务器，配合已经部署好 VM 和容器的 GPU 服务器，**不需要 Switch** 就能完成首次安装、同事开通和正常使用。跳板机第一次设置时先选路线，选直连就跳过所有和 Switch 有关的步骤；GPU 服务器原有的 WireGuard、VM、容器和数据都不动，原来的同事用原名登记就接回自己的容器。已经部署好的环境照旧升级，不会被问路线。只有跳板机、GPU 宿主机和 VM 的角色包有变动。安排的顺序见[分发人手册](tp-gpu-r2.3.4-mac/README.md)第 4 节「不用 Switch 的首次部署」。和 R2.3.0 一样只做过自动测试，请先用一位测试同事试几天。

R2.3.0 新增「直连」（选用）：GPU 服务器主动用 SSH 连到跳板机，同事和管理员的连接沿着它进来，不经 Switch 和 VPN。同事一位一位换，随时可以换回去；全部换完以后可以停用 Switch，把 GPU 服务器和公司内网隔离。同事的连接码、SSH 设置和 Claude 服务器都不变。跳板机、GPU 宿主机和 VM 换上新的角色包才能用，不用重建镜像、不用重启容器；不设置时一切和以前一样。直连只在一台机器上用真实的 sshd、ssh 和 systemd 做过自动测试，请先用一位测试同事试几天。做法见 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)和[跳板机手册](tp-gpu-kit/手冊-跳板機.md)的「直連」，安排的顺序见[分发人手册](tp-gpu-r2.3.4-mac/README.md)第 10 节。

R2.2.7 只改 GPU 角色的「放入数据」，改成用选单选：GPU 管理员在 GPU 宿主机上执行 `python3 -I gpu-side.py put`（不写文件夹），从自己的家目录开始用 ↑↓ 移动、→ 进入、← 回上一层、Enter 选定要放入的文件夹（只列文件夹）；接着同样用 ↑↓ 和 Enter 选同事和项目（只有一个时直接用，也可以按编号）。名称就用文件夹的名称，不能用或已经有了才问；最后列出要放进的位置，输入 y 才放入，整个过程只确认这一次。`put <文件夹>` 照旧可用，VM 菜单 13 的「放入資料」也用同一套选单。GPU 宿主机和 VM 都换上新的 `tp-gpu.zip`，不用重建镜像、不用重启容器；Claude 服务器、跳板机和同事都不用动。选单只用模拟的按键和终端画面做过自动测试，换上后照 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「交給同事以前：試用驗收」第 5 步在 GPU 宿主机的终端里实际用一次。

R2.2.6 把「放入数据」改成一步：GPU 管理员在 GPU 宿主机上执行 `python3 -I gpu-side.py put <文件夹>`，选同事、项目和名称，确认后就放进去了，不用先把数据复制到 VM、再登录 VM 用菜单。VM 同时在容器只读的位置留一份放入记录，管理员只要告诉同事数据的名称；同事用 `tp data` 列出、用 `tp data --verify <名称>` 核对，不用再转告摘要值（项目里的清单容器里的程序改得了，只读的记录改不了，由 `tp` 读它比手抄摘要值更不容易出错）。GPU 宿主机、VM 和 Claude 服务器都要换上 R2.2.6，容器的设置不变、不用重启。12-22 GPU 管理员已在真实的 GPU 宿主机和 VM 上照 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「交給同事以前：試用驗收」的「準備」、第 1、5、7 步和「清理」用测试同事试过一次，通过。

R2.2.5 在 GPU 端的 VM 菜单新增第 13 项「指定資料夾…、放入資料」，两件事都在 VM 上做，不经 Claude 服务器和 Switch：

- **放入数据**：只给某个项目用、GPU 端已经有的数据，由 GPU 管理员直接放进这个项目的 `data/<名称>`，同事用 `tp data --verify` 核对后使用（下文“GPU 端需要数据时”第 6 点）。
- **指定文件夹**：默认关闭，按同事逐个开启。开启后 GPU 管理员不用 sudo 就能在 VM 上读写这位同事容器的 `/workspace`，直接取出结果，不必 `tp pull` 回 Claude 服务器（第 7 点）。里面的内容是容器里的程序产生的，管理员只查看和复制，不在里面执行 `git`、`make`、`python3` 等工具，见 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「指定資料夾、放入資料」。

Claude 角色同时更新了 `tp data` 和 CLAUDE.md 规则。12-22 已在真实的 VM 上通过指定文件夹的支持检查（结论「支援」）；菜单 13 的开启、关闭、开机后自动挂上和放入数据还要在真实的 VM 上验收，步骤见 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「交給同事以前：試用驗收」，每一步写了目的和应该看到什么（逐项的完整做法在 [README-IT.md](tp-gpu-kit/README-IT.md)「驗收」的「指定資料夾、放入資料（VM 裡）」）。

R2.2.4 起项目程序默认都在 GPU 容器执行（`gpu`），取消了按需选择的 `auto`。没有设置或原来设为 `auto` 的项目都是 `gpu`；极少数只在 Claude 服务器处理的项目，由同事本人在终端进入项目目录执行 `tp mode local`（或运行 `tp mode` 选 1）。切换须由本人在终端执行，Claude Code 只能用 `tp mode show` 查询。模式按个人账号和项目绝对路径保存，设置与查询均不联网、不上传文件、不修改项目。子目录另有 `.git` 或 `.tp-project` 而未单独设置时，沿用上层目录的模式。切换后请重新打开 Claude Code。

| 选择 | 命令 | 程序执行位置 |
| --- | --- | --- |
| 1 | `tp mode local` | 仅 Claude 服务器。`tp` 在连接前拒绝所有远端操作。 |
| 2 | `tp mode gpu` | 默认。项目程序都在 GPU 容器执行，包括编译、测试和只需 CPU 的任务。Claude Code、编辑、整理文件和 Git 保留在 Claude 服务器。 |
| 0 | 直接回车也可 | 退出菜单，保留原模式。 |

`gpu` 模式用 Claude Code 的 `SessionStart` 和 `PreToolUse` Hooks 提醒并阻止常见的 Bash 误操作：本机只放行 `tp`、只读命令、整理文件（`cd`、`mkdir`、`mv`、`cp`、`rm` 等）和 Git（含 `git init`、`git clone`）。只读命令之间可以用 `|` 连接，最前面也可以是 `tp log`、`tp ps` 或 `git log`、`git diff` 这类查阅用的 Git；`tp` 以外的命令可以加 `2>&1`、`2>/dev/null`。`tp run`、`tp bg`、`tp sh` 不接 `|`，会写文件或执行程序的选项（如 `sort -o`、`find -exec`、`sed -i`）也会被拒绝。各模式都阻止 Claude 修改 `~/.config/tp` 和 tp 程序。交给容器的命令含 `$` 或反引号时，整段用单引号，例如 `tp run 'echo $HOME'`。连接失败时应停止，不改在本机执行。普通终端仍需明确使用 `tp run "命令"` 在容器执行。初次同步请先核对 `tp info` 并征得同意，再执行 `tp sync`。

### 项目要用的软件

容器不能上网，`pip install`、`apt install` 在容器里都会失败。12-18 更新的 Claude 角色包起，不必再请管理员把软件加进镜像：把 PyPI 套件写在项目根目录的 `requirements.txt`（只接受 wheel）、Ubuntu 套件写在 `apt.txt`，执行 `tp env`。Claude 服务器照容器现有的版本解析、下载并核对 SHA-256，传到容器，以普通用户装成这个项目自己的环境，`tp run`、`tp bg`、`tp sh` 自动使用，确切版本记在 `tp-env.lock`（和清单一起提交到 Git）。`tp env --check` 只列出要装什么、要传多少，不下载套件（解析用固定版本的 pip 26.2.2，只读套件库的套件资讯，第一次用时从 PyPI 下载 1.7 MB、核对 SHA-256）；合计超过 500 MB 时要加 `--yes`。装好后先在容器里检查（动态函式库、套件版本和 import、`pip check`，gcc 由 `tp env` 装进环境时编译执行小程序，项目有 `tp-env-check.sh` 时也以 `bash -e -o pipefail` 执行它，任何一行或管道里任何一个命令失败都不通过），都通过才使用新环境；没通过时删掉新环境、原有的环境不动，并说明原因；在 Claude 服务器停掉 `tp env`（中断、停掉后台任务、断线）时，容器里的安装和检查也会停下，原有的环境不动。会和容器原有的套件冲突，或要装的 torch、NVIDIA 执行库要的 CUDA 主版本比容器的 GPU 驱动支持的新时，不下载、先说明（只差次版本时只提示）。清单改了还没执行 `tp env` 时，`tp run`、`tp bg` 会停下提示；管理员重建镜像或加装套件后也会提示重新执行。需要 root、系统服务或驱动的软件仍请管理员处理。Claude 服务器要能连到 PyPI 和 Ubuntu 套件库，并装好 `python3-pip`，见 [Claude 服务器手册](tp-gpu-kit/手冊-Claude伺服器.md)「套件環境（tp env）」。

### GPU 端需要数据时

1. **数据放在 GPU 端。** 原始数据和用到数据的计算都在 GPU 端，Claude 服务器保留代码和文档，结果按需用 `tp pull` 拉回。默认的 `gpu` 已经是这样：项目程序都经 `tp` 在 GPU 容器执行。
2. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。它列出文件数和大小。`/data` 的数据集，和 GPU 管理员放进本项目 `data/` 的数据（R2.2.5 起，见第 6 点），首次使用前都用 `tp data --verify ecg-v2 <摘要值>` 在容器里逐一核对每个文件的 SHA-256，摘要值由 GPU 管理员导入或放入后回复（R2.2.6 起管理员放入的数据有只读的放入记录，不用摘要值，见第 6 点）；相符后直接使用，不再重传。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入：用 `tp import-script <名称> <官方网址> <SHA-256> …` 生成下载导入脚本（压缩包要解开时在名称前加 `--extract`，官方没有校验值时填 `-`），交给 GPU 管理员。这个命令只在本机生成文件，不联网、不通知任何人。计算容器保持离线。
3. **只有 Claude 服务器有的数据才上传。** 首次同步前先用 `tp info` 核对本机范围，同事同意后才 `tp sync`。项目根目录的 `data/` 不会自动同步，用 `tp push data/ecg-v2` 上传，上传前须先问同事。上传没有大小上限：`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接传，不预先试算，也不中途询问。想先知道要传多少，可用 `tp sync --check` 或 `tp push --check data/ecg-v2`，比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。容器磁盘由所有同事共用，多人要用的数据请管理员导入共用的 `/data`。
4. **导入后直接使用。** 管理员回复路径、版本和摘要值后，先用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。
5. **拉回结果不限大小。** `tp pull` 只在 Claude 服务器磁盘拉完会剩不到 1 GB，或读不到剩余空间时拒绝。旧版的 `--big` 仍可加，不起作用。只拉需要的文件，模型权重和原始数据留在容器里使用。
6. **只给某个项目用、GPU 端已经有的数据（R2.2.5 起）。** 不放进所有容器共用的 `/data`：项目先 `tp sync` 过，再请 GPU 管理员放进这个项目的 `data/<名称>`（R2.2.6 起在 GPU 宿主机一步放入，R2.2.7 起不写文件夹时用选单选文件夹、同事和项目；或照旧用 VM 菜单 13 的「放入資料」），不经 Claude 服务器，也不经 Switch。R2.2.6 起管理员只告诉名称：`tp data` 列出管理员放入的数据，用 `tp data --verify <名称>` 和只读的放入记录核对，相符再使用；R2.2.5 放入的数据没有放入记录，仍要管理员回复的摘要值（`tp data --verify <名称> <摘要值>`）。`/data` 有同名的数据集时，查到和核对的是 `/data` 的那一份，所以名称不能和 `/data` 里已有的相同（放入时脚本会拒绝）。放入的数据不要修改或删除，也不要再对同一个 `data/<名称>` 执行 `tp push`；要换版本就请管理员用新的名称再放一次。
7. **在 GPU 端直接取结果（R2.2.5 起）。** GPU 管理员为某位同事开启指定文件夹后，在 VM 的 `/srv/tp-gpu/export/user<编号>` 就能读到这位同事各项目的 `outputs/`、`checkpoints/` 等，不必先 `tp pull` 回 Claude 服务器。它和容器的 `/workspace` 是同一份文件，不是备份：在那里改动或删除，容器里同时生效。管理员在里面只查看和复制。

### 已部署 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、R2.2.4、R2.2.5、R2.2.6、R2.2.7、R2.3.0、R2.3.1、R2.3.2 或 R2.3.3

已经是 R2.3.0、R2.3.1、R2.3.2 或 R2.3.3 的：用直连时，GPU 宿主机和 VM 照第 8 步换上新的 `tp-gpu.zip`（VM 选 12 会说不用做什么；宿主机选 6 也是，只有用 R2.3.2 或 R2.3.3 改过直连设置的会列出 `tp-direct-change.py` 换成这一版，回答 y；直连不会中断），跳板机不用换；不用直连的不用换包。从 R2.3.2 或 R2.3.3 来的请尽快换，换好以前不要贴新的直连码，也不要换金钥；换好以后在 GPU 宿主机选 7，列出不能用的文件时先补回来。已经是 R2.2.7 的，要用直连时才做第 10 步。已经是 R2.2.6 的做第 9 步，要用直连时再做第 10 步；Claude 服务器和同事都不用动。从更早的版本升级时，更新 Claude 角色；跳板机还不是 R2.2.4 在 12-16 更新的跳板包（SHA-256 `b8d2db3c…`；12-14 到 12-16 按较早的 R2.2.4 包部署的就不是）时也更新跳板角色（第 5 步）；要用指定文件夹或「放入数据」时再更新 GPU 角色（第 7 步；已经是 R2.2.5 的见第 8 步），用不到的可以暂不更新。Switch 角色包与 R2.2.2 完全相同（R2.2.2 只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包），已部署的不必更新或重装。镜像构建机的包与 R2.2.4 相同，比 R2.2.3 只多了缺 Docker 时的补齐（Ubuntu 22.04、24.04 用 sudo 执行一次）和构建前的磁盘、网络检查，构建出的镜像不变，已经能用的构建机不用换。

1. 管理员核对新版 `tp-claude.zip`，在独立新目录解压。进入其中的 `tp-gpu-kit`，执行 `sudo python3 -I claude-side.py claude` 并选 **2**。
2. 每位同事在 Claude 服务器以个人账号执行 `python3 -I /opt/tp-gpu/install-tp.py`，换上新的 `tp` 和 CLAUDE.md 规则（从 R2.2 或 R2.2.1 升级时会在 `~/.claude/settings.json` 补上编辑工具的 Hook，从 R2.2.2、R2.2.3、R2.2.4 或 R2.2.5 升级不改动 `settings.json`）。升级后没有设置或原来设为 `auto` 的项目都是 `gpu`，Claude 不再在 Claude 服务器运行项目程序，请事先告知同事；只在本机处理的项目在终端进入项目执行 `tp mode local`，用 `tp mode show` 核对后重开 Claude Code。
3. 从 R2.2.1 或更早版本升级、GPU 宿主机是 Ubuntu 22.04（OpenSSH 8.9p1）时，旧版打印的 VM 维护连接命令会挡下 archive.ubuntu.com。之后开维护连接时，改用 [README-IT.md](tp-gpu-kit/README-IT.md)「VM 的維護連線」中第一个网站写两次的命令。
4. 从 R2.2.2 或更早版本升级时，已经导入共用 `/data` 的数据集没有文件清单，`tp data --verify` 无法逐一核对：请 GPU 管理员先确认内容是正确的版本，再照 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「匯入共用資料」第 4 步补上，并把摘要值告诉在用的同事。这一步不用更新 GPU 角色包。
5. 跳板机：核对新版 `tp-jump.zip`，在独立新目录解压，执行一次 `sudo python3 -I claude-side.py jump`。脚本会补上 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`：从 Claude 服务器的 IP 只能登录 `tp-relay`，跳板机的其他账号（包括 root）都不接受从那里登录，已经连着的会话不受影响。不用重贴代码，同事不用重新开通。跳板机已经换上 12-16 更新的跳板包（`b8d2db3c…`）的不用做；12-14 到 12-16 按较早的 R2.2.4 包部署的仍要做。不确定时也可以执行一次：这项限制已经生效的跳板机不会再改它，照常进入菜单。
6. 12-18 起 Claude 角色包加了 `tp env`（见上文“项目要用的软件”），稍后又放宽了 `gpu` 模式的 Bash 检查（见上文），并改成 `tp-env-check.sh` 任何一行失败都不通过（先发那版只看最后一行，用它装好的环境换包后要再执行一次 `tp env`），CLAUDE.md 规则也更正了 `tp run` 超时的说明（Claude Code 可能把超时的 `tp run` 转到后台继续执行，容器里的程序不会停）；之后又改成在 Claude 服务器停掉 `tp env` 时容器里的安装和检查也停下、解析不再下载整个套件，`gpu` 模式的查阅命令加了 `pgrep`。R2.2.5 起的 `tp-claude.zip` 包含以上全部，另外带上新的 `tp data` 和 CLAUDE.md 规则（见上文“GPU 端需要数据时”第 2、6、7 点；R2.2.6 再加上用放入记录核对）：已经按 R2.2.4 部署好的（包括 12-18 换过任何一版的），都照第 1、2 步换上，同事重新执行个人安装。要用 `tp env` 时 Claude 服务器先装好 `python3-pip`。构建机和 Switch 角色包不变，跳板机见第 5 步。
7. 要用指定文件夹或「放入数据」时更新 GPU 角色（R2.2.5），和 Claude 角色谁先更新都可以：GPU 管理员照 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「日常維護」的「換新版的設定包」换上新的 `tp-gpu.zip`，在 VM 选 12 套用。这一版只多了指定文件夹的文件和新的设置检查，不用重建镜像、不用重启容器，GPU 宿主机自己装的文件没有变动。`/srv/tp-gpu/export` 从这一版起留给指定文件夹：核准的数据目录设在它底下，或还有容器挂着那里时，脚本会先停下、一个文件都不更新，并说明要先做什么。套用后在 VM 执行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`，最后一行是「結論：支援。」才开启指定文件夹；「放入数据」不依赖这项检查。同事要核对管理员放入的数据，Claude 角色也要是 R2.2.5（第 1、2 步）。交给同事用以前，照 GPU 服务器手册的「交給同事以前：試用驗收」用一位测试同事验收。
8. 已经是 R2.2.5 的换到 R2.3.4：GPU 管理员在 GPU 宿主机和 VM 都换上新的 `tp-gpu.zip`（做法和第 7 步相同；GPU 宿主机上的 `put` 要两边是同一版），宿主机选 6 会换上新的 `vm-firewall.sh` 并重新套用（算出来的规则和原来一样，连接不会中断），VM 选 12 会说没有要更新的文件，不用重建镜像、不用重启容器。Claude 服务器照第 1、2 步换上 `tp-claude.zip`（与 R2.2.6 的相同），同事重新执行个人安装后，才能不带摘要值核对。然后照试用验收的「準備」、第 1、5、7 步和「清理」，用测试同事试一次（第 5 步在 GPU 宿主机的终端里实际用一次选单）。
9. 已经是 R2.2.6 的换到 R2.3.4：GPU 管理员在 GPU 宿主机和 VM 都换上新的 `tp-gpu.zip`（做法和第 8 步相同，两边要同一版）。Claude 服务器不用换，同事不用重新安装。然后照试用验收的「準備」、第 1、5、7 步和「清理」用测试同事试一次，第 5 步在 GPU 宿主机的终端里实际用一次选单（见[分发人手册](tp-gpu-r2.3.4-mac/README.md)第 9 节）。
10. 要用直连：GPU 宿主机和 VM 照第 8 步换上新的 `tp-gpu.zip`；跳板机核对新的 `tp-jump.zip`，在独立新目录解压，执行一次 `sudo python3 -I claude-side.py jump`，选单多一项 13，现有的同事和通道都不变。然后照[分发人手册](tp-gpu-r2.3.4-mac/README.md)第 10 节设置，先换一位测试同事。

首次部署请使用管理用 Mac 上的 [R2.3.4 分发目录](tp-gpu-r2.3.4-mac/)，保留同目录下的脚本和总包，每台机器只接收自己的角色包。负责分发的人照[分发人手册](tp-gpu-r2.3.4-mac/README.md)安排各角色的顺序、转交代码。

### 源码与验证

`tp-gpu-r2.3.4-mac.zip` 的 SHA-256 为 `35ca636b171ec93aa505886a596283d3d47fbe6ca2de45ea79a7283fd46a044e`。

[tp-gpu-kit](tp-gpu-kit/) 包含总包源码、角色手册、测试和[五个角色包](tp-gpu-kit/packages/)。在仓库根目录执行以下命令核对完整性。回归测试和重新构建步骤见[复核说明](tp-gpu-kit/REVIEW.md)。

```sh
cd tp-gpu-kit
shasum -a 256 -c MANIFEST.sha256
(cd packages && shasum -a 256 -c SHA256SUMS)
```

### 历史版本

[R2.3.0 Mac 管理包](releases/tp-gpu-r2.3.0-mac.zip?raw=true) · [R2.3.0 部署指南](tp-gpu-r2.3.0-mac/README.md) · [R2.3.0 安装复核](tp-gpu-r2.3.0-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.3.0-mac.zip` 的 SHA-256 为 `583501f359f9087881ee249dd16905269f23af5744d50b65028ad72f2c7f23ba`。

[R2.2.7 Mac 管理包](releases/tp-gpu-r2.2.7-mac.zip?raw=true) · [R2.2.7 部署指南](tp-gpu-r2.2.7-mac/README.md) · [R2.2.7 安装复核](tp-gpu-r2.2.7-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.7-mac.zip` 的 SHA-256 为 `98cb627d0276975dbb68686639a6af7667c52ad0884074a0d1d572b42f87ce45`。

[R2.2.6 Mac 管理包](releases/tp-gpu-r2.2.6-mac.zip?raw=true) · [R2.2.6 部署指南](tp-gpu-r2.2.6-mac/README.md) · [R2.2.6 安装复核](tp-gpu-r2.2.6-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.6-mac.zip` 的 SHA-256 为 `d7d29c7a9b2d4a2b703b021d6e4be2d0ed62e8feeaf21f7e07f6b3296c7f6231`。

[R2.2.5 Mac 管理包](releases/tp-gpu-r2.2.5-mac.zip?raw=true) · [R2.2.5 部署指南](tp-gpu-r2.2.5-mac/README.md) · [R2.2.5 安装复核](tp-gpu-r2.2.5-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.5-mac.zip` 的 SHA-256 为 `d34834b5eb2b29d3255f0ba2c70019a7301e6700fa1bb2e7f55715cd9fe06833`。

[R2.2.4 Mac 管理包](releases/tp-gpu-r2.2.4-mac.zip?raw=true) · [R2.2.4 部署指南](tp-gpu-r2.2.4-mac/README.md) · [R2.2.4 安装复核](tp-gpu-r2.2.4-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.4-mac.zip` 的 SHA-256 为 `ac51210e8217d9ebbba277176c4b9b0e87f4a9cdc1e82d8ccb4efe5844a2cc2d`。

[R2.2.3 Mac 管理包](releases/tp-gpu-r2.2.3-mac.zip?raw=true) · [R2.2.3 部署指南](tp-gpu-r2.2.3-mac/README.md) · [R2.2.3 安装复核](tp-gpu-r2.2.3-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.3-mac.zip` 的 SHA-256 为 `f16b0cb219ea2205ec275b2504cdf1d099fa36839332cf787aa06c83a8359463`。

[R2.2.2 Mac 管理包](releases/tp-gpu-r2.2.2-mac.zip?raw=true) · [R2.2.2 部署指南](tp-gpu-r2.2.2-mac/README.md) · [R2.2.2 安装复核](tp-gpu-r2.2.2-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.2-mac.zip` 的 SHA-256 为 `e3f9412549fb4a67c2ae12a404884ed852db43f3aac7cb594fd1d17595a70115`。

[R2.2.1 Mac 管理包](releases/tp-gpu-r2.2.1-mac.zip?raw=true) · [R2.2.1 部署指南](tp-gpu-r2.2.1-mac/README.md) · [R2.2.1 安装复核](tp-gpu-r2.2.1-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.1-mac.zip` 的 SHA-256 为 `e5323180dcf01598c7d76888174220277e945b614d778eccd5535d6d66de07e2`。

[R2.2 Mac 管理包](releases/tp-gpu-r2.2-mac.zip?raw=true) · [R2.2 部署指南](tp-gpu-r2.2-mac/README.md) · [R2.2 安装复核](tp-gpu-r2.2-mac/INSTALL-REVIEW.md)

[R2.1.2 Mac 管理包](releases/tp-gpu-r2.1.2-mac.zip?raw=true) · [R2.1.2 部署指南](tp-gpu-r2.1.2-mac/README.md) · [R2.1.2 安装复核](tp-gpu-r2.1.2-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.1.2-mac.zip` 的 SHA-256 为 `cf2fcf7a2a706e17bfb0ae20f67d2cc1d4d7aa331bdd62f5df880623176db772`。
