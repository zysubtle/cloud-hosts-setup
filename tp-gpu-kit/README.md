# tp-gpu-kit R2.2.5

R2.2.5 改了 GPU 角色和 Claude 角色；跳板和构建机角色包与 R2.2.4 逐字节相同，Switch 角色包与 R2.2.2 逐字节相同。GPU 角色：VM 菜单新增第 13 项「指定資料夾…、放入資料」，默认关闭，容器的设置、镜像和防火墙都不变。**指定文件夹**按同事逐个开启：这位同事容器的 `/workspace` 在 VM 的 `/srv/tp-gpu/export/user<编号>` 也看得到，是磁盘上的同一份文件（带 ID 对应的 bind 挂载，不是复制），GPU 管理员用 `tpadmin`、不用 sudo 就能查看、取出结果和放入文件，两边的改动立即互相可见，容器里看不到这个挂载点。**放入数据**把 VM 上的一个文件夹复制进某位同事某个项目的 `data/<名称>`，逐个文件核对 SHA-256，留下文件清单并打印摘要值；同名数据已存在时停止，不覆盖也不合并。开启指定文件夹前，先在 VM 执行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`，最后一行是「結論：支援。」才开启。开启后照 `手冊-GPU伺服器.md`「指定資料夾、放入資料」的使用规则操作：里面的内容是容器里的程序产生的，只查看和复制，不在里面执行 `git`、`make`、`python3` 等会读取其中设置或程序的工具（这一条靠操作规则，挂载本身不强制，见 `README-IT.md`「指定資料夾」）。Claude 角色：`/data` 没有这个名称时，`tp data --verify <名称> <摘要值>` 改为核对管理员放进本项目 `data/<名称>` 的数据，照放入时的文件清单逐一比对，`tp data <名称>` 也会比对这份清单的文件数；CLAUDE.md 规则一并更新（管理员放入的数据首次使用前同样核对，不修改、不删除；开启了指定文件夹时，项目里可能有不是这次对话写的变动，管理员可以在 GPU 端直接取结果）。12-22 在真实的 VM（Ubuntu 24.04、核心 6.8、ext4）上执行过 `tp-gpu-export.py check`，结论是「支援」；菜单 13 的开启、关闭、开机后自动挂上和「放入数据」只用替身做过自动测试，还没有在真实的 VM 上验收，步骤见 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」（逐项的完整做法在 `README-IT.md`「驗收」的「指定資料夾、放入資料（VM 裡）」）。

R2.2.4 改了 Claude 角色、跳板角色和构建机角色。Claude 角色：`gpu` 成为默认模式，取消 `auto`。没有设置或原来设为 `auto` 的项目，Claude 不再在 Claude 服务器运行项目程序（只需 CPU、几秒钟就跑完的也一样），一律经 `tp` 在 GPU 容器执行；极少数只在本机处理的项目由同事本人执行 `tp mode local`。`gpu` 模式下 Claude 仍可在本机读写和整理文件（`cd`、`mkdir`、`mv`、`cp`、`rm` 等）和使用 Git（含 `git init`、`git clone`），但不能用这些命令改动 tp 的设置和程序。

Claude 角色 12-18 另加 `tp env`：项目要用的软件写在项目根目录的 `requirements.txt`（PyPI 套件，只接受 wheel）和 `apt.txt`（Ubuntu 套件），执行 `tp env`。Claude 服务器照容器现有的版本解析、下载并核对 SHA-256，传到容器，以普通用户装成这个项目自己的环境（不跑套件的维护脚本、去掉 setuid 和 setgid），装好后先检查（动态函式库、套件版本和 import、`pip check`、`tp env` 装进环境的 gcc 编译执行小程序、项目的 `tp-env-check.sh`，它任何一行或管道里任何一个命令失败都不通过），都通过才使用，`tp run`、`tp bg`、`tp sh` 自动使用；没通过时删掉新环境，原有的环境不动。会和容器原有的套件冲突，或要的 CUDA 比容器的 GPU 驱动新时，不下载、先说明。不改镜像、VM 和防火墙，容器仍不能上网，也不用再请管理员加装。Claude 服务器需要 `python3-pip` 并能连到 PyPI 和 Ubuntu 套件库。

Claude 角色 12-18 稍后又放宽了 `gpu` 模式的 Bash 检查：只读命令增加 `sha256sum`、`cmp`、`diff`、`find`、`sort`、`uniq`、`jq`、`sed -n '10,20p'` 等，会写文件或执行程序的选项（如 `sort -o`、`find -exec`、`sed -i`）仍会被拒绝；只读命令之间可以用 `|` 连接，最前面也可以是 `tp log`、`tp ps` 或 `git log`、`git diff` 这类查阅用的 Git；`tp` 以外的命令可以加 `2>&1`、`2>/dev/null`。`tp run`、`tp bg`、`tp sh` 仍不接 `|`：后面的命令先结束时，会连带停掉容器里的程序。`tp env` 也改用 `bash -e -o pipefail` 执行 `tp-env-check.sh`：任何一行或管道里任何一个命令失败都不通过（先发那版只看最后一行）；先发那版装好的环境，换上后要再执行一次 `tp env` 重新安装和检查（不重新下载、传送）。CLAUDE.md 规则一并更新，另外更正了 `tp run` 的说明：Claude 的 Bash 命令超时时，Claude Code 可能不停掉 `tp run`，而是把它转到后台继续执行，容器里的程序也继续跑（12-18 实测；原来写超时也会停掉），要停就停掉 Claude Code 的那个后台任务。`tp` 本身不变。

跳板角色：从 Claude 服务器的来源 IP 只能登录转送账号 `tp-relay`，跳板机的其他账号（包括 root）都不接受从那里登录。设置写在 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`，写入后用 `sshd -t` 和实际生效的 `AllowUsers` 检查，不通过就还原；检查通过后重新载入 sshd，确认成功才算完成，失败时明确报错，再执行一次会再试。`00-tp-relay.conf` 不变。

构建机角色：缺 Docker 或账号还不能用 Docker 时，`python3 -I gpu-side.py build` 说明缺什么后停下；在 Ubuntu 22.04、24.04 改用 `sudo` 执行一次，脚本列出要做的事，问过才从 Docker 官方软件源安装 Docker 和 Buildx、启动服务、把账号加进 docker 群组，做完请重新登录，再不用 sudo 构建。完整构建前先确认磁盘至少 12 GiB 可用、连得到 Docker Hub、PyPI 和 download.pytorch.org。构建出的镜像与 R2.2.2 相同。

R2.2.3 调整了数据的放置和传输规则：数据集放在 GPU 端，Claude 服务器保留代码和文档，结果按需拉回。上传和 `tp pull` 都取消大小上限。新增 `tp import-script`，为公开数据集生成下载导入脚本，交给 GPU 管理员；脚本先传到暂存目录，传完才改名成容器看得到的 `/data/<名称>`，同名已存在时停止，不覆盖也不混入。导入时生成文件清单（每个文件的 SHA-256）并打印摘要值，同事首次使用前用新增的 `tp data --verify <名称> <摘要值>` 在容器里逐一核对。`tp mode` 在 Claude Code 中执行时一律不能切换。数据集查询和 R2.2.2 的各项修正保持不变。可直接使用 `tp run` 运行自己的程序、`tp sh` 打开终端、`tp bg` 启动长任务，并使用同步、日志和结果下载。保留原项目的 `TPGPU1` 交接码格式。

**完整压缩包仅供独立管理和代码复核。运行 Claude Code 的服务器只接收 `packages/tp-claude.zip`。** 五个角色包已打好。复核人员请先读 `REVIEW.md`。

## 从 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3 或 R2.2.4 升级

更新 Claude 角色和跳板角色（跳板机已经换上 R2.2.4 在 12-16 更新的跳板包、SHA-256 `b8d2db3c…` 的不用再更新；12-14 到 12-16 按 R2.2.4 较早的包部署的仍要更新）；要用指定文件夹或「放入数据」时再更新 GPU 角色（第 8 步）。Switch 角色包与 R2.2.2 逐字节相同（R2.2.2 只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包），跳板和构建机角色包与 R2.2.4 逐字节相同。构建机角色包只多了补齐 Docker 和构建前检查，构建出的镜像不变，已经能用的构建机不用换包。GPU 角色包 R2.2.5 只多了指定文件夹和「放入数据」：用不到的可以暂不更新；更新时不用重建镜像、不用重启容器。请先保全已有配置和密钥。

1. 管理员在新 `tp-claude.zip` 解压后的 `tp-gpu-kit` 目录执行 `sudo python3 -I claude-side.py claude`，选 **2** 更新。
2. 同事以个人账号执行 `python3 -I /opt/tp-gpu/install-tp.py`，换上新的 `tp` 和 CLAUDE.md 规则。从 R2.2 或 R2.2.1 升级时会在 `~/.claude/settings.json` 补上编辑工具的 Hook，从 R2.2.2、R2.2.3 或 R2.2.4 升级不改动 `settings.json`，其他项目不动。升级后没有设置或原来设为 `auto` 的项目都是 `gpu`，已设为 `local` 或 `gpu` 的保持不变。只在 Claude 服务器处理的项目，在终端进入项目目录运行 `tp mode`，选 **1** 只在 Claude 服务器执行（`local`），**2** 项目程序在 GPU 容器执行（`gpu`，默认），**0** 取消；也可直接执行 `tp mode local`。切换须由本人在终端执行，Claude Code 只能查询。用 `tp mode show` 核对，切换后重开 Claude Code。
3. 选择模式只写入用户目录。首次同步仍须先检查 `tp info`，得到同意后执行 `tp sync`。`local` 会拒绝全部远端子命令。`gpu` 由 Claude Code Hooks 提示并拦截常见的本机 Bash 误操作，保留本机编辑、整理文件及 Git，普通终端仍需手动使用 `tp run`。详见[用户手册](手冊-用戶.md)。
4. 从 R2.2.1 或更早版本升级、GPU 宿主机是 Ubuntu 22.04 时，之后开 VM 维护连接请改用 `README-IT.md`「VM 的維護連線」中的命令（第一个网站写两次）。旧命令会让 VM 里的 `apt update` 连不上 archive.ubuntu.com。
5. 从 R2.2.2 或更早版本升级时，已经导入共用 `/data` 的数据集没有文件清单，`tp data --verify` 无法逐一核对：请 GPU 管理员先确认内容是正确的版本，再照 `手冊-GPU伺服器.md`「匯入共用資料」第 4 步补上，并把摘要值告诉在用的同事。这一步不用更新 GPU 角色包。
6. 跳板管理员在新 `tp-jump.zip` 解压后的 `tp-gpu-kit` 目录执行一次 `sudo python3 -I claude-side.py jump`。设置都做完的跳板机会补上 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf` 并检查，不用重贴代码，同事不用重新开通。之后从 Claude 服务器的 IP 不能再登录跳板机的其他账号，已经连着的会话不受影响。不确定跳板机装的是哪一版时也可以执行一次：这项限制已经生效的跳板机不会再改它，照常进入菜单。
7. 已经部署 R2.2.4 的，照第 1、2 步换上新的 `tp-claude.zip`（在独立新目录解压），同事重新执行个人安装，就能用 12-18 加入的 `tp env` 和放宽后的 `gpu` 模式 Bash 检查（`tp-env-check.sh` 也改成任何一行失败都不通过，先发那版装好的环境要再执行一次 `tp env`）；12-18 已经换上先发那版（SHA-256 `a59cad61…`，只有 `tp env`）的也要再换一次。要用 `tp env` 时 Claude 服务器先装好 `python3-pip`（`手冊-Claude伺服器.md`「套件環境（tp env）」）。R2.2.5 的 `tp-claude.zip` 另外带上新的 `tp data` 和 CLAUDE.md 规则，同样照第 1、2 步换上。构建机和 Switch 角色包不变；跳板机还不是 12-16 更新的跳板包时照第 6 步更新。
8. 要用指定文件夹或「放入数据」时更新 GPU 角色（R2.2.5），和 Claude 角色谁先更新都可以：GPU 管理员照 `手冊-GPU伺服器.md`「日常維護」的「換新版的設定包」换上新的 `tp-gpu.zip`，在 VM 选 12 套用。这一版只多了指定文件夹的文件和新的设置检查，不用重建镜像、不用重启容器，GPU 宿主机自己装的文件没有变动。`/srv/tp-gpu/export` 从这一版起留给指定文件夹：核准的数据目录设在它底下，或还有容器挂着那里时，脚本会先停下、一个文件都不更新，并说明要先做什么。套用后在 VM 执行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`，最后一行是「結論：支援。」才开启指定文件夹；「放入数据」不依赖这项检查。同事要核对管理员放入的数据，Claude 角色也要是 R2.2.5（第 1、2 步）。

## 项目要用的软件

容器不能上网，在容器里 `pip install`、`apt install` 都会失败。把 PyPI 套件写在项目根目录的 `requirements.txt`、Ubuntu 套件写在 `apt.txt`，执行 `tp env`；`tp env --check` 只列出要装什么、要传多少，合计超过 500 MB 时要加 `--yes`。装好后先在容器里检查，没通过时说明原因和可以怎么改，原有的环境不动。确切版本和校验值记在 `tp-env.lock`，和清单一起提交到 Git。清单或 `tp-env-check.sh` 改了还没执行 `tp env`，或管理员重建镜像、加装套件后，`tp run`、`tp bg` 会停下提示重新执行。需要 root、系统服务或驱动的软件仍请管理员处理。详见[用户手册](手冊-用戶.md)「專案要用的軟體（tp env）」。

## GPU 端需要数据时

1. **数据放在 GPU 端。** 原始数据和用到数据的计算都在 GPU 端，Claude 服务器保留代码和文档，结果按需用 `tp pull` 拉回。默认的 `gpu` 已经是这样：项目程序都经 `tp` 在 GPU 容器执行。
2. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。它列出文件数和大小。`/data` 的数据集，和 GPU 管理员放进本项目 `data/` 的数据（R2.2.5 起，见第 6 点），首次使用前都用 `tp data --verify ecg-v2 <摘要值>` 在容器里逐一核对每个文件的 SHA-256，摘要值由 GPU 管理员导入或放入后回复；相符后直接使用，不再重传。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入：用 `tp import-script <名称> <官方网址> <SHA-256> …` 生成下载导入脚本（压缩包要解开时在名称前加 `--extract`，官方没有校验值时填 `-`），交给 GPU 管理员。这个命令只在本机生成文件，不联网、不通知任何人。计算容器保持离线。
3. **只有 Claude 服务器有的数据才上传。** 首次同步前先用 `tp info` 核对本机范围，同事同意后才 `tp sync`。项目根目录的 `data/` 不会自动同步，用 `tp push data/ecg-v2` 上传，上传前须先问同事。上传没有大小上限：`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接传，不预先试算，也不中途询问。想先知道要传多少，可用 `tp sync --check` 或 `tp push --check data/ecg-v2`，比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。容器磁盘由所有同事共用，多人要用的数据请管理员导入共用的 `/data`。
4. **导入后直接使用。** 管理员回复路径、版本和摘要值后，先用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。
5. **拉回结果不限大小。** `tp pull` 只在 Claude 服务器磁盘拉完会剩不到 1 GB，或读不到剩余空间时拒绝。旧版的 `--big` 仍可加，不起作用。只拉需要的文件，模型权重和原始数据留在容器里使用。
6. **只给某个项目用、GPU 端已经有的数据（R2.2.5 起）。** 不放进所有容器共用的 `/data`：项目先 `tp sync` 过，再请 GPU 管理员用 VM 菜单 13 的「放入資料」放进这个项目的 `data/<名称>`，不经 Claude 服务器，也不经 Switch。管理员回复容器里的路径、文件数、大小和摘要值后，用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。`/data` 有同名的数据集时，查到和核对的是 `/data` 的那一份，所以名称不能和 `/data` 里已有的相同（放入时脚本会拒绝）。放入的数据不要修改或删除，也不要再对同一个 `data/<名称>` 执行 `tp push`；要换版本就请管理员用新的名称再放一次。
7. **在 GPU 端直接取结果（R2.2.5 起）。** GPU 管理员为某位同事开启指定文件夹后，在 VM 的 `/srv/tp-gpu/export/user<编号>` 就能读到这位同事各项目的 `outputs/`、`checkpoints/` 等，不必先 `tp pull` 回 Claude 服务器。它和容器的 `/workspace` 是同一份文件，不是备份：在那里改动或删除，容器里同时生效。管理员在里面只查看和复制。

## 首次部署

Mac 管理包请先看外层 README。使用分发脚本时建议先选 3 进行只读预检，再选 1 分发。各角色进入 `~/tp-r2.2.5/tp-gpu-kit` 运行自己的安装入口。VM 的目录和交接指令以 GPU 宿主机提示为准。

镜像构建机用另一台能上网、没有内部资料的 x86_64 Linux，不需要 GPU，需有 Linux amd64 Docker 引擎；Ubuntu 22.04、24.04 缺 Docker 时，先以 `sudo python3 -I gpu-side.py build` 执行一次补齐，重新登录后再不用 sudo 构建。镜像由构建机另行交接，保留原件和 SHA-256 至 GPU 冒烟测试通过。VM 中须先关闭维护连接，再做本地 GPU 验证、容器启动和账号开通。

## 角色分发

在可信管理环境进入解压后的 `tp-gpu-kit`。通过独立渠道核实来源后，检查文件完整性。

```sh
sha256sum -c MANIFEST.sha256
(cd packages && sha256sum -c SHA256SUMS)
```

每位管理员只接收自己对应的 ZIP 和从独立途径取得的摘要。将角色包单独解压到新目录，进入其 `tp-gpu-kit` 目录，按 `START.md` 执行。角色包内的 `release.json` 用于发现混用、缺件或误改，无法认证发行人。完整源码目录中的管理脚本会拒绝直接部署。

| 角色 | 在 packages 下分发 | 交互式脚本 |
| --- | --- | --- |
| 跳板机 | `tp-jump.zip` | `sudo python3 -I claude-side.py jump` |
| Switch | `tp-switch.zip` | `sudo python3 -I gpu-side.py switch` |
| 镜像构建机 | `tp-build.zip` | `python3 -I gpu-side.py build` |
| GPU 宿主机及其 VM | `tp-gpu.zip` | 宿主机用 `sudo python3 -I gpu-side.py gpu`，VM 用 `sudo python3 -I gpu-side.py vm` |
| Claude 服务器 | `tp-claude.zip` | `sudo python3 -I claude-side.py claude` |

如果管理员修改依赖或源码，重新测试并在独立新目录构建。不要手改已经发布的 ZIP。`--out` 需要一个尚不存在的目录。

```sh
python3 -I build-roles.py --out ../tp-r2.2.5-release
(cd ../tp-r2.2.5-release && sha256sum -c SHA256SUMS)
```

## 开通与使用

1. 跳板和 Claude 服务器分别管理。网络管理员独立确认来源。Claude 端应当只有本人使用的转发凭据和容器访问权，不持有跳板或后端的管理密钥、代理、资产台账、共享日志及控制台权限。
2. 跳板产生 JUMP，Switch 回传 SWITCH。跳板管理员独立确认入口归属、解析结果、NAT 和主机指纹，向 Claude 管理员提供 SITE。应使用中性的跳板名称和账号名称。优先使用固定地址。
3. 后端管理员在 Switch、GPU 宿主机、VM 各自的安装程序中输入相同的 GPU VPN 私网 IPv4。镜像在构建机制作，传到 GPU 端后核对 SHA-256。按照角色手册配置 VM、GPU 直通、规则和容器。镜像文件放在 GPU 角色目录之外。
4. Claude 管理员安装专用包，接收 SITE。用户本人运行 `python3 -I /opt/tp-gpu/install-tp.py`，将 USER 交给跳板管理员。跳板发 APPLY 给 VM，VM 发 GRANT 给 Switch 登记后转给跳板。跳板核实容器主机密钥，向用户发 ACCESS。用户再运行个人安装程序完成配置。
5. 用不含敏感资料的小型测试项目验证 `tp info`、`tp sync`、`tp run`、`tp sh`、`tp bg`、`tp wait`、`tp log`、`tp ps` 和 `tp pull`。终端使用 `tp sh`。`tp sh "命令"` 不同步文件，`tp run "命令"` 先同步再执行。更多用法见 `手冊-用戶.md`。

所有交接码均能解码，校验和不能证明来源。SWITCH、GRANT、真实后端配置、完整运维输出及截图只保存在可信管理端。容器中的任意命令可以返回所读到的内容，因此不能把位置敏感资料、原始资产标签或管理日志放进容器可读的项目、数据集、挂载和镜像。

## 更新与维护

- **已部署的环境**。保全旧版、密钥及工作数据，核对角色、历史 SSH 配置、备份、日志和现有授权。先在独立副本中验证。相容的 `TPGPU1` 允许复用已通过检查的进度。若使用其他协议、存在旧路由或身份不明，先停止。R2.2.5 不会自动将其他协议的现有账号扩大为交互权限。勿删除状态标记来跳过检查。
- **版本范围**。上述升级步骤适用于已开通的 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3 或 R2.2.4 环境。更早的版本应先检查对应的升级说明和服务端授权。
- **换址**。后端分别在 `gpu`、`vm` 和 `switch` 角色参数后加 `--set-server`，宿主机选 4，Switch 选 9，核对 VM 交接码和跳板通道。预留中断时间。
- **维护**。先由普通管理连接检查任务。VM 菜单 7 先确认停机，核实容器已停止，再打开维护代理并按提示更新。关闭所有维护连接并核对规则后，使用普通管理连接按需选 11 恢复，选 5 检查。代理与工作负载同时存在时，守护程序可能停掉工作负载。

其余手册供相应管理员参考。`README-IT.md` 保留原架构的技术背景。实机验收以 `REVIEW.md` 为准。
