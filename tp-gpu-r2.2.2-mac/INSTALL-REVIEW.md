# R2.2.2 安装复核记录

## 发行范围

R2.2.2 更新了 Claude 服务器角色、共用的 `gpu-side.py` 和 Mac 分发工具，协议仍为 `TPGPU1`。跳板角色 ZIP 与 R2.1.2 逐字节相同。Switch、镜像构建机和 GPU 角色 ZIP 只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包，其他功能不变。从已开通的 R2.1.2、R2.2 或 R2.2.1 升级时只分发 Claude 包。具体步骤见同目录 [README.md](README.md)。

个人工具在 `~/.config/tp/modes.json` 记录项目模式。用户范围的 Claude Code 规则和 Hooks 随个人安装更新，不改写项目文件。`tp mode` 离线切换，只接受本人在终端输入，未设置时为 `auto`。嵌套项目未单独设置时沿用上层模式。`local` 会在 `tp` 发起连接前拒绝远端命令。`gpu` 通过 Claude Code 的 Hooks 提示执行位置，按引号判断并拦截常见的 Bash 本机误操作。各模式都阻止 Claude 用 Bash 或编辑工具修改 `~/.config/tp`。切换不清理已传数据，也不迁移已有任务。

## R2.2.2 修正的问题

1. **VM 维护连接**：OpenSSH 8.7–9.1（含 Ubuntu 22.04 的 8.9p1）会漏掉 `PermitRemoteOpen` 的第一项，旧命令因此挡下 archive.ubuntu.com。现在第一个网站写两次，新旧版本都放行四个网站。
2. **`gpu` 模式误拒**：改为按引号判断。单引号里的 `$`、换行和 `;|&` 原样交给容器。双引号里和引号外的 `$`、反引号，以及引号外的串接、转向和换行仍会拒绝，提示改用单引号。
3. **`local` 模式可被绕过**：`tp mode` 切换只接受终端输入。命令里任何位置出现的模式切换都拒绝。嵌套项目沿用上层模式。Bash 和编辑工具都不能改 `~/.config/tp`。
4. **`tp push` 依赖 `--mkpath`**：改为通过容量检查后在容器建立目的目录，不再要求 rsync 3.2.3。
5. **出错时影响面过大**：`modes.json` 无法安全读取时，`tp` 不连接，Claude 仍可执行只读命令和 Git，提示写明原因和修正命令。`settings.json` 是符号链接时继续安装，并打印要手动合并的 Hooks。`CLAUDE.md` 是符号链接时说明如何换成普通文件。

## GPU 端需要数据时

1. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。核对版本或摘要后直接使用已有数据。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入。计算容器保持离线。
2. **只传缺少的部分。** GPU 端缺少且已获准传输时，先用 `tp info` 核对本机范围。获准比对后可用 `tp sync --check` 或 `tp push --check data/ecg-v2` 查看待传字节数。比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。
3. **待传合计低于 1 GB** 才可从 Claude 服务器同步。`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 执行前都检查。达到 1 GB（1,073,741,824 字节）会停止，询问是否由 GPU 管理员导入。选择同意只显示交接说明，不会自动通知管理员。拒绝或未回答就等待另行安排。不得拆批规避。
4. **导入后直接使用。** 管理员回复路径后先核实版本和读取权限。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。

## 文件核对

在管理端使用 `shasum -a 256 distribute.py tp-gpu-kit-r2.2.2.zip`。角色包可通过 `python3 -I distribute.py --extract-only` 提取，再进入 `r2.2.2-packages` 执行 `shasum -a 256 -c SHA256SUMS`。下列摘要用于发现内容变动，来源请另行核实。

```text
fb08f5a7bb05fb9166fa4f627fc69d3700eef6be773574975a791bd01efe2fb3  distribute.py
d68d6a869841412efa19fae0bca1634d142fa84383e64b6e3edc5ccc0818a7e9  tp-gpu-kit-r2.2.2.zip
174c83ed554b934445e26c400c3d3c0a4fad50a6b67ab9f487ffabbcaf692ce4  tp-build.zip
f46640fe16e0b429ef4d2331bcaf94ef2cc5234b919cce737f9b94f036ae6e6f  tp-claude.zip
4bd7a3c714227b3b5402dd558cf5696f8096d2a8f96f8604b8394b78ae508846  tp-gpu.zip
1c2212e62c7ab1e6b23190dc4b29c4436709c74bccd5c37d0fea05f382793d38  tp-jump.zip
a13dd8bb43034ea6a77753cec71f0e281949ed5bd54135678f4301f38c2baddb  tp-switch.zip
```

## 已执行的复核

在 Linux 临时测试目录使用 Python 3.12.3、OpenSSH 9.6p1 和 rsync 3.2.8。提权、Docker、系统服务、GPU 设备以及部分主机条件由测试替身模拟。实际通过回环 SSH、受限转发、SFTP 和 rsync 测试连接与传输。不同套件有重叠，结果分别记录。

| 检查 | 结果 |
| --- | --- |
| 回归、首次安装、双人交接 | 分别通过 26、30、38 项。核对 GPU 角色卡片和 `gpu-side.py` 打印的维护命令一致，且第一个网站写了两次。 |
| `tests/modes.py` | 26 项通过。含交互选择、终端限制、离线切换、并发保存、账号与路径隔离、嵌套项目、损坏配置的具体提示、按引号判断、编辑工具保护、Hooks、升级补 Hook、符号链接、安装和移除。 |
| `tests/uploads.py` | 14 项通过。验证真实 rsync 增量、合计大小、超限中止、排除项、链接、查询和交互，以及不用 `--mkpath` 建立多层目的目录。 |
| `tests/loopback.py` | 47 项通过，未跳过。本次环境允许 Unix 套接字，专用 SSH 配置按原样启用连接复用。可达时验证 `local` 的拒绝、非终端不能切换、`gpu` 远端执行和恢复 `auto`。 |
| `tests/loopback.py --upgrade-from` | 核对旧版 Claude ZIP 后从 R2.1.2、R2.2、R2.2.1 演练升级，含共用流程分别通过 53、55、55 项，未跳过。均保留原密钥、连接状态、个人权限和其他 Hooks。从 R2.2、R2.2.1 升级时还核对已保存的项目模式，以及只补上编辑工具的 Hook。 |
| 管理包 | 总包内容与源码一致。五个角色包重建两次逐字节相同，跳板包与 R2.1.2 相同。验证了提取、重复提取、离线预览，以及总包或角色包被改动时停止。用本机替身代替 SSH 演练接收端：只读预检、首次分发、重复分发跳过、已有文件被改时停止、旧目录有其他角色包时拒绝。 |

详细测试步骤和现场复核清单在总包的 `tp-gpu-kit/REVIEW.md`。预检按当时的待传文件计算，传送期间请保持两端文件稳定。分发脚本在 Linux 上用 Python 3.12 演练，另按 Python 3.9 语法检查，未在真实 macOS 上运行，也未经真实 SSH 连接其他主机。Hooks 使用模拟事件调用。OpenSSH 8.9p1 的行为依据上游源码和发行说明判断，未在 Ubuntu 22.04 实机验证。未连接生产服务器，未运行真实 Claude Code、GPU、VM、容器和生产网络。

## 上线前抽查

1. 用单个测试账号在终端进入项目目录执行 `tp mode local`，验证 `tp ps` 和 `tp sync` 都被拒绝。让 Claude Code 执行 `tp mode auto`，也应被拒绝。
2. 切到 `tp mode gpu` 并重新启动 Claude Code，检查 `/hooks` 中的 `SessionStart` 和 `PreToolUse`（Bash、编辑工具）。确认直接在本机运行项目测试的 Bash 调用被阻止。核对 `tp info` 并经同意同步无敏感资料的小项目后，确认 `tp run 'echo $HOME'` 放行并显示容器里的家目录。再按 Claude 包中 `START.md` 验证计算与结果取回，核对 SSH 复用和排除目录。
3. 切回 `tp mode auto` 并重开 Claude Code。确认其他项目、账号的选择不受影响。普通终端手动命令仍需显式使用 `tp run`。
4. GPU 宿主机是 Ubuntu 22.04 时，下次开 VM 维护连接用新命令，确认 VM 里的 `apt update` 能连到 archive.ubuntu.com。
