# cloud-hosts-setup

## tp-gpu-kit R2.2.4

[下载 Mac 管理包](releases/tp-gpu-r2.2.4-mac.zip?raw=true) · [单独下载 Claude 角色包](tp-gpu-kit/packages/tp-claude.zip?raw=true) · [分发人手册（安装与升级）](tp-gpu-r2.2.4-mac/README.md) · [用户手册](tp-gpu-kit/手冊-用戶.md) · [安装复核记录](tp-gpu-r2.2.4-mac/INSTALL-REVIEW.md)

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
2. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。它列出文件数和大小。`/data` 的数据集首次使用前，用 `tp data --verify ecg-v2 <摘要值>` 在容器里逐一核对每个文件的 SHA-256，摘要值由 GPU 管理员导入后回复；相符后直接使用，不再重传。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入：用 `tp import-script <名称> <官方网址> <SHA-256> …` 生成下载导入脚本（压缩包要解开时在名称前加 `--extract`，官方没有校验值时填 `-`），交给 GPU 管理员。这个命令只在本机生成文件，不联网、不通知任何人。计算容器保持离线。
3. **只有 Claude 服务器有的数据才上传。** 首次同步前先用 `tp info` 核对本机范围，同事同意后才 `tp sync`。项目根目录的 `data/` 不会自动同步，用 `tp push data/ecg-v2` 上传，上传前须先问同事。上传没有大小上限：`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接传，不预先试算，也不中途询问。想先知道要传多少，可用 `tp sync --check` 或 `tp push --check data/ecg-v2`，比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。容器磁盘由所有同事共用，多人要用的数据请管理员导入共用的 `/data`。
4. **导入后直接使用。** 管理员回复路径、版本和摘要值后，先用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。
5. **拉回结果不限大小。** `tp pull` 只在 Claude 服务器磁盘拉完会剩不到 1 GB，或读不到剩余空间时拒绝。旧版的 `--big` 仍可加，不起作用。只拉需要的文件，模型权重和原始数据留在容器里使用。

### 已部署 R2.1.2、R2.2、R2.2.1、R2.2.2 或 R2.2.3

更新 Claude 角色和跳板角色。Switch 和 GPU 角色包与 R2.2.2 完全相同（R2.2.2 只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包），已部署的不必更新或重装。镜像构建机的包只多了缺 Docker 时的补齐（Ubuntu 22.04、24.04 用 sudo 执行一次）和构建前的磁盘、网络检查，构建出的镜像不变，已经能用的构建机不用换。

1. 管理员核对新版 `tp-claude.zip`，在独立新目录解压。进入其中的 `tp-gpu-kit`，执行 `sudo python3 -I claude-side.py claude` 并选 **2**。
2. 每位同事在 Claude 服务器以个人账号执行 `python3 -I /opt/tp-gpu/install-tp.py`，换上新的 `tp` 和 CLAUDE.md 规则（从 R2.2 或 R2.2.1 升级时会在 `~/.claude/settings.json` 补上编辑工具的 Hook，从 R2.2.2 或 R2.2.3 升级不改动 `settings.json`）。升级后没有设置或原来设为 `auto` 的项目都是 `gpu`，Claude 不再在 Claude 服务器运行项目程序，请事先告知同事；只在本机处理的项目在终端进入项目执行 `tp mode local`，用 `tp mode show` 核对后重开 Claude Code。
3. 从 R2.2.1 或更早版本升级、GPU 宿主机是 Ubuntu 22.04（OpenSSH 8.9p1）时，旧版打印的 VM 维护连接命令会挡下 archive.ubuntu.com。之后开维护连接时，改用 [README-IT.md](tp-gpu-kit/README-IT.md)「VM 的維護連線」中第一个网站写两次的命令。
4. 从 R2.2.2 或更早版本升级时，已经导入共用 `/data` 的数据集没有文件清单，`tp data --verify` 无法逐一核对：请 GPU 管理员先确认内容是正确的版本，再照 [GPU 服务器手册](tp-gpu-kit/手冊-GPU伺服器.md)「匯入共用資料」第 4 步补上，并把摘要值告诉在用的同事。GPU 角色包不用更新。
5. 跳板机：核对新版 `tp-jump.zip`，在独立新目录解压，执行一次 `sudo python3 -I claude-side.py jump`。脚本会补上 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`：从 Claude 服务器的 IP 只能登录 `tp-relay`，跳板机的其他账号（包括 root）都不接受从那里登录，已经连着的会话不受影响。不用重贴代码，同事不用重新开通。12-16 以前已经按 R2.2.4 部署好的，做这一步；要用 `tp env` 时再做第 6 步。
6. 12-18 起 Claude 角色包加了 `tp env`（见上文“项目要用的软件”），稍后又放宽了 `gpu` 模式的 Bash 检查（见上文），并改成 `tp-env-check.sh` 任何一行失败都不通过（先发那版只看最后一行，用它装好的环境换包后要再执行一次 `tp env`），CLAUDE.md 规则也更正了 `tp run` 超时的说明（Claude Code 可能把超时的 `tp run` 转到后台继续执行，容器里的程序不会停）；之后又改成在 Claude 服务器停掉 `tp env` 时容器里的安装和检查也停下、解析不再下载整个套件，`gpu` 模式的查阅命令加了 `pgrep`。已经按 R2.2.4 部署好的，照第 1、2 步换上新的 `tp-claude.zip`，同事重新执行个人安装；12-18 已经换上先发那版（SHA-256 `a59cad61…`，只有 `tp env`）或第二版（`603c195a…`）的也要再换一次。要用 `tp env` 时 Claude 服务器先装好 `python3-pip`。其他角色包不变。

首次部署请使用管理用 Mac 上的 [R2.2.4 分发目录](tp-gpu-r2.2.4-mac/)，保留同目录下的脚本和总包，每台机器只接收自己的角色包。负责分发的人照[分发人手册](tp-gpu-r2.2.4-mac/README.md)安排各角色的顺序、转交代码。

### 源码与验证

`tp-gpu-r2.2.4-mac.zip` 的 SHA-256 为 `2b31c66088ecf6012a0791df939285b3148be5c428f2d55adc95d585ee8a2abc`。

[tp-gpu-kit](tp-gpu-kit/) 包含总包源码、角色手册、测试和[五个角色包](tp-gpu-kit/packages/)。在仓库根目录执行以下命令核对完整性。回归测试和重新构建步骤见[复核说明](tp-gpu-kit/REVIEW.md)。

```sh
cd tp-gpu-kit
shasum -a 256 -c MANIFEST.sha256
(cd packages && shasum -a 256 -c SHA256SUMS)
```

### 历史版本

[R2.2.3 Mac 管理包](releases/tp-gpu-r2.2.3-mac.zip?raw=true) · [R2.2.3 部署指南](tp-gpu-r2.2.3-mac/README.md) · [R2.2.3 安装复核](tp-gpu-r2.2.3-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.3-mac.zip` 的 SHA-256 为 `f16b0cb219ea2205ec275b2504cdf1d099fa36839332cf787aa06c83a8359463`。

[R2.2.2 Mac 管理包](releases/tp-gpu-r2.2.2-mac.zip?raw=true) · [R2.2.2 部署指南](tp-gpu-r2.2.2-mac/README.md) · [R2.2.2 安装复核](tp-gpu-r2.2.2-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.2-mac.zip` 的 SHA-256 为 `e3f9412549fb4a67c2ae12a404884ed852db43f3aac7cb594fd1d17595a70115`。

[R2.2.1 Mac 管理包](releases/tp-gpu-r2.2.1-mac.zip?raw=true) · [R2.2.1 部署指南](tp-gpu-r2.2.1-mac/README.md) · [R2.2.1 安装复核](tp-gpu-r2.2.1-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.1-mac.zip` 的 SHA-256 为 `e5323180dcf01598c7d76888174220277e945b614d778eccd5535d6d66de07e2`。

[R2.2 Mac 管理包](releases/tp-gpu-r2.2-mac.zip?raw=true) · [R2.2 部署指南](tp-gpu-r2.2-mac/README.md) · [R2.2 安装复核](tp-gpu-r2.2-mac/INSTALL-REVIEW.md)

[R2.1.2 Mac 管理包](releases/tp-gpu-r2.1.2-mac.zip?raw=true) · [R2.1.2 部署指南](tp-gpu-r2.1.2-mac/README.md) · [R2.1.2 安装复核](tp-gpu-r2.1.2-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.1.2-mac.zip` 的 SHA-256 为 `cf2fcf7a2a706e17bfb0ae20f67d2cc1d4d7aa331bdd62f5df880623176db772`。
