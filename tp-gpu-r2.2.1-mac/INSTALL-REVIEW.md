# R2.2.1 安装复核记录

## 发行范围

R2.2.1 更新了 Claude 服务器角色和 Mac 分发工具。跳板、Switch、镜像构建机和 GPU 角色 ZIP 与 R2.1.2 逐字节相同，协议为 `TPGPU1`。从已开通的 R2.1.2 或 R2.2 升级时只分发 Claude 包。具体步骤见同目录 [README.md](README.md)。

个人工具在 `~/.config/tp/modes.json` 记录项目模式。用户范围的 Claude Code 规则和 Hooks 随个人安装更新，不改写项目文件。`tp mode` 离线切换，未设置时为 `auto`。`local` 会在 `tp` 发起连接前拒绝远端命令。`gpu` 通过 Claude Code 的 Hooks 提示执行位置，拦截常见的 Bash 本机误操作。切换不清理已传数据，也不迁移已有任务。

## GPU 端需要数据时

1. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。核对版本或摘要后直接使用已有数据。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入。计算容器保持离线。
2. **只传缺少的部分。** GPU 端缺少且已获准传输时，先用 `tp info` 核对本机范围。获准比对后可用 `tp sync --check` 或 `tp push --check data/ecg-v2` 查看待传字节数。比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。
3. **待传合计低于 1 GB** 才可从 Claude 服务器同步。`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 执行前都检查。达到 1 GB（1,073,741,824 字节）会停止，询问是否由 GPU 管理员导入。选择同意只显示交接说明，不会自动通知管理员。拒绝或未回答就等待另行安排。不得拆批规避。
4. **导入后直接使用。** 管理员回复路径后先核实版本和读取权限。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。

## 文件核对

在管理端使用 `shasum -a 256 distribute.py tp-gpu-kit-r2.2.1.zip`。角色包可通过 `python3 -I distribute.py --extract-only` 提取，再进入 `r2.2.1-packages` 执行 `shasum -a 256 -c SHA256SUMS`。下列摘要用于发现内容变动，来源请另行核实。

```text
0648a5449b7c68fbdc1b29f5f69261cf10da3feaaec6c871a4496e59ffd57eea  distribute.py
a5777198069bc880f09db5c77aca7c1081141fb51f55bb044cdcc076e3c0b804  tp-gpu-kit-r2.2.1.zip
7b962b05f04dc5dad6875831ec9a16f80be68cb6f6a8408f87f2d8d32724d73a  tp-build.zip
5047eb0e823083dc125efd3347ccb25d6c43ce53c77803d837e6064c6cc58596  tp-claude.zip
7eda5c251a407c864437682ee61c699a4c32ee6d067619b9d735d91207ae0e7e  tp-gpu.zip
1c2212e62c7ab1e6b23190dc4b29c4436709c74bccd5c37d0fea05f382793d38  tp-jump.zip
7fc301ee4dbece8abdac0e170bed7bc6d08b94ba84d941810bc244c1d00ec5c7  tp-switch.zip
```

## 已执行的复核

在 Linux 临时测试目录使用 Python 3.12 和 OpenSSH。提权、Docker、系统服务、GPU 设备以及部分主机条件由测试替身模拟。实际通过回环 SSH、受限转发、SFTP 和 rsync 3.5.2 测试连接与传输。不同套件有重叠，结果分别记录。

| 检查 | 结果 |
| --- | --- |
| 回归、首次安装、双人交接 | 分别通过 26、30、38 项。 |
| `tests/modes.py` | 17 项通过。含交互选择、离线切换、并发保存、账号与路径隔离、损坏配置、Hooks、安装和移除。 |
| `tests/uploads.py` | 12 项通过。验证真实 rsync 增量、合计大小、超限中止、排除项、链接、查询和交互。 |
| `tests/loopback.py` | 46 项通过，1 项跳过。可达时验证 `local` 的拒绝、`gpu` 远端执行和恢复 `auto`。 |
| `tests/loopback.py --upgrade-from` | 核对旧版 Claude ZIP 后从 R2.1.2 和 R2.2 演练升级。含共用流程分别通过 52、54 项，各跳过 1 项。保留原密钥、连接状态、个人权限和其他 Hooks。 |
| 管理包 | 核对总包与源码、五角色重建及提取、只读预检、单角色和多角色分发、重复处理、校验失败和旧目录保护。 |

详细测试步骤和现场复核清单在总包的 `tp-gpu-kit/REVIEW.md`。预检按当时的待传文件计算，传送期间请保持两端文件稳定。环境不允许使用本地 Unix 套接字，未实测 SSH 连接复用。分发脚本在 Linux 上以 Python 3.9 语法检查并演练，未在真实 macOS 上运行。Hooks 使用模拟事件调用。未连接生产服务器，未运行真实 Claude Code、GPU、VM、容器和生产网络。

## 上线前抽查

1. 用单个测试账号从项目目录执行 `tp mode local`，验证 `tp ps` 和 `tp sync` 都被拒绝。
2. 切到 `tp mode gpu` 并重新启动 Claude Code，检查 `/hooks`。确认直接在本机运行项目测试的 Bash 调用被阻止。经同意同步无敏感资料的小项目，按 Claude 包中 `START.md` 验证计算与结果取回，核对 SSH 复用和排除目录。
3. 切回 `tp mode auto` 并重开 Claude Code。确认其他项目、账号的选择不受影响。普通终端手动命令仍需显式使用 `tp run`。
