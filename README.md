# cloud-hosts-setup

## tp-gpu-kit R2.2.2

[下载 Mac 管理包](releases/tp-gpu-r2.2.2-mac.zip?raw=true) · [单独下载 Claude 角色包](tp-gpu-kit/packages/tp-claude.zip?raw=true) · [安装与升级](tp-gpu-r2.2.2-mac/README.md) · [用户手册](tp-gpu-kit/手冊-用戶.md) · [安装复核记录](tp-gpu-r2.2.2-mac/INSTALL-REVIEW.md)

同事在 Claude 服务器的终端进入项目目录，运行 `tp mode` 选择项目程序的执行位置。切换须由本人在终端执行，Claude Code 只能用 `tp mode show` 查询。模式按个人账号和项目绝对路径保存，设置与查询均不联网、不上传文件、不修改项目。子目录另有 `.git` 或 `.tp-project` 而未单独设置时，沿用上层目录的模式。切换后请重新打开 Claude Code。

| 选择 | 命令 | 程序执行位置 |
| --- | --- | --- |
| 1 | `tp mode local` | 仅 Claude 服务器。`tp` 在连接前拒绝所有远端操作。 |
| 2 | `tp mode gpu` | 仅 GPU 容器，包括编译、测试和 CPU 任务。Claude Code、编辑和 Git 保留在 Claude 服务器。 |
| 3 | `tp mode auto` | 默认按需选择。轻量测试留在 Claude 服务器，GPU 或耗时计算交给容器。 |
| 0 | 直接回车也可 | 退出菜单，保留原模式。 |

`gpu` 模式用 Claude Code 的 `SessionStart` 和 `PreToolUse` Hooks 提醒并阻止常见的 Bash 误操作，各模式都阻止 Claude 修改 `~/.config/tp`。交给容器的命令含 `$` 或反引号时，整段用单引号，例如 `tp run 'echo $HOME'`。连接失败时应停止。普通终端仍需明确使用 `tp run "命令"` 在容器执行。初次同步请先核对 `tp info` 并征得同意，再执行 `tp sync`。

### GPU 端需要数据时

1. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。核对版本或摘要后直接使用已有数据。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入。计算容器保持离线。
2. **只传缺少的部分。** GPU 端缺少且已获准传输时，先用 `tp info` 核对本机范围。获准比对后可用 `tp sync --check` 或 `tp push --check data/ecg-v2` 查看待传字节数。比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。
3. **待传合计低于 1 GB** 才可从 Claude 服务器同步。`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 执行前都检查。达到 1 GB（1,073,741,824 字节）会停止，询问是否由 GPU 管理员导入。选择同意只显示交接说明，不会自动通知管理员。拒绝或未回答就等待另行安排。不得拆批规避。
4. **导入后直接使用。** 管理员回复路径后先核实版本和读取权限。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。

### 已部署 R2.1.2、R2.2 或 R2.2.1

只更新 Claude 角色。跳板角色包与 R2.1.2 完全相同。Switch、镜像构建机和 GPU 角色包只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包，其他功能不变，已部署的不必更新或重装。

1. 管理员核对新版 `tp-claude.zip`，在独立新目录解压。进入其中的 `tp-gpu-kit`，执行 `sudo python3 -I claude-side.py claude` 并选 **2**。
2. 每位同事在 Claude 服务器以个人账号执行 `python3 -I /opt/tp-gpu/install-tp.py`（会在 `~/.claude/settings.json` 补上编辑工具的 Hook），在终端进入项目执行 `tp mode`，用 `tp mode show` 核对后重开 Claude Code。
3. GPU 宿主机是 Ubuntu 22.04（OpenSSH 8.9p1）时，旧版打印的 VM 维护连接命令会挡下 archive.ubuntu.com。之后开维护连接时，改用 [README-IT.md](tp-gpu-kit/README-IT.md)「VM 的維護連線」中第一个网站写两次的命令。

首次部署请使用管理用 Mac 上的 [R2.2.2 分发目录](tp-gpu-r2.2.2-mac/)，保留同目录下的脚本和总包，每台机器只接收自己的角色包。

### 源码与验证

`tp-gpu-r2.2.2-mac.zip` 的 SHA-256 为 `e3f9412549fb4a67c2ae12a404884ed852db43f3aac7cb594fd1d17595a70115`。

[tp-gpu-kit](tp-gpu-kit/) 包含总包源码、角色手册、测试和[五个角色包](tp-gpu-kit/packages/)。在仓库根目录执行以下命令核对完整性。回归测试和重新构建步骤见[复核说明](tp-gpu-kit/REVIEW.md)。

```sh
cd tp-gpu-kit
shasum -a 256 -c MANIFEST.sha256
(cd packages && shasum -a 256 -c SHA256SUMS)
```

### 历史版本

[R2.2.1 Mac 管理包](releases/tp-gpu-r2.2.1-mac.zip?raw=true) · [R2.2.1 部署指南](tp-gpu-r2.2.1-mac/README.md) · [R2.2.1 安装复核](tp-gpu-r2.2.1-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.2.1-mac.zip` 的 SHA-256 为 `e5323180dcf01598c7d76888174220277e945b614d778eccd5535d6d66de07e2`。

[R2.2 Mac 管理包](releases/tp-gpu-r2.2-mac.zip?raw=true) · [R2.2 部署指南](tp-gpu-r2.2-mac/README.md) · [R2.2 安装复核](tp-gpu-r2.2-mac/INSTALL-REVIEW.md)

[R2.1.2 Mac 管理包](releases/tp-gpu-r2.1.2-mac.zip?raw=true) · [R2.1.2 部署指南](tp-gpu-r2.1.2-mac/README.md) · [R2.1.2 安装复核](tp-gpu-r2.1.2-mac/INSTALL-REVIEW.md)

`tp-gpu-r2.1.2-mac.zip` 的 SHA-256 为 `cf2fcf7a2a706e17bfb0ae20f67d2cc1d4d7aa331bdd62f5df880623176db772`。
