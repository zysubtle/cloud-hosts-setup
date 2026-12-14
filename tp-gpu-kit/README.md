# tp-gpu-kit R2.2.2

R2.2.2 修正 R2.2.1 复核发现的问题：Ubuntu 22.04 宿主机打印的 VM 维护连接命令会挡下 archive.ubuntu.com；`gpu` 模式误拒引号里的 `$` 和换行；Claude 可以绕过 `local` 模式；`tp push` 依赖 rsync 3.2.3 才有的 `--mkpath`；模式设置出错时整个账号的 Bash 被拒且提示笼统。项目执行模式、数据集查询和上传前的 1 GB 检查保持不变。可直接使用 `tp run` 运行自己的程序、`tp sh` 打开终端、`tp bg` 启动长任务，并使用同步、日志和结果下载。保留原项目的 `TPGPU1` 交接码格式。

**完整压缩包仅供独立管理和代码复核。运行 Claude Code 的服务器只接收 `packages/tp-claude.zip`。** 五个角色包已打好。复核人员请先读 `REVIEW.md`。

## 从 R2.1.2、R2.2 或 R2.2.1 升级

只需更新 Claude 角色。跳板角色包与 R2.1.2 逐字节相同。Switch、构建机和 GPU 角色包只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包，已部署的无需更新 VM、镜像或容器。请先保全已有配置和密钥。

1. 管理员在新 `tp-claude.zip` 解压后的 `tp-gpu-kit` 目录执行 `sudo python3 -I claude-side.py claude`，选 **2** 更新。
2. 同事以个人账号执行 `python3 -I /opt/tp-gpu/install-tp.py`（会在 `~/.claude/settings.json` 补上编辑工具的 Hook，其他项目不动），然后在终端进入项目目录运行 `tp mode`。选 **1** 只在 Claude 服务器执行，**2** 所有项目程序都交给 GPU 容器，**3** 按需选择（默认），**0** 取消。切换须由本人在终端执行，Claude Code 只能查询。用 `tp mode show` 核对，切换后重开 Claude Code。
3. 选择模式只写入用户目录。首次同步仍须先检查 `tp info`，得到同意后执行 `tp sync`。`local` 会拒绝全部远端子命令。`gpu` 由 Claude Code Hooks 提示并拦截常见的本机 Bash 误操作，保留本机编辑及 Git，普通终端仍需手动使用 `tp run`。详见[用户手册](手冊-用戶.md)。
4. GPU 宿主机是 Ubuntu 22.04 时，之后开 VM 维护连接请改用 `README-IT.md`「VM 的維護連線」中的命令（第一个网站写两次）。旧命令会让 VM 里的 `apt update` 连不上 archive.ubuntu.com。

## GPU 端需要数据时

1. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。核对版本或摘要后直接使用已有数据。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入。计算容器保持离线。
2. **只传缺少的部分。** GPU 端缺少且已获准传输时，先用 `tp info` 核对本机范围。获准比对后可用 `tp sync --check` 或 `tp push --check data/ecg-v2` 查看待传字节数。比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。
3. **待传合计低于 1 GB** 才可从 Claude 服务器同步。`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 执行前都检查。达到 1 GB（1,073,741,824 字节）会停止，询问是否由 GPU 管理员导入。选择同意只显示交接说明，不会自动通知管理员。拒绝或未回答就等待另行安排。不得拆批规避。
4. **导入后直接使用。** 管理员回复路径后先核实版本和读取权限。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。

## 首次部署

Mac 管理包请先看外层 README。使用分发脚本时建议先选 3 进行只读预检，再选 1 分发。各角色进入 `~/tp-r2.2.2/tp-gpu-kit` 运行自己的安装入口。VM 的目录和交接指令以 GPU 宿主机提示为准。

镜像构建机需有 Linux amd64 Docker 引擎。镜像由构建机另行交接，保留原件和 SHA-256 至 GPU 冒烟测试通过。VM 中须先关闭维护连接，再做本地 GPU 验证、容器启动和账号开通。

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
python3 -I build-roles.py --out ../tp-r2.2.2-release
(cd ../tp-r2.2.2-release && sha256sum -c SHA256SUMS)
```

## 开通与使用

1. 跳板和 Claude 服务器分别管理。网络管理员独立确认来源。Claude 端应当只有本人使用的转发凭据和容器访问权，不持有跳板或后端的管理密钥、代理、资产台账、共享日志及控制台权限。
2. 跳板产生 JUMP，Switch 回传 SWITCH。跳板管理员独立确认入口归属、解析结果、NAT 和主机指纹，向 Claude 管理员提供 SITE。应使用中性的跳板名称和账号名称。优先使用固定地址。
3. 后端管理员在 Switch、GPU 宿主机、VM 各自的安装程序中输入相同的 GPU VPN 私网 IPv4。镜像在构建机制作，传到 GPU 端后核对 SHA-256。按照角色手册配置 VM、GPU 直通、规则和容器。镜像文件放在 GPU 角色目录之外。
4. Claude 管理员安装专用包，接收 SITE。用户本人运行 `python3 -I /opt/tp-gpu/install-tp.py`，将 USER 交给跳板管理员。跳板发 APPLY 给 VM，VM 发 GRANT 给 Switch 登记后转给跳板。跳板核实容器主机密钥，向用户发 ACCESS。用户再运行个人安装程序完成配置。
5. 用不含敏感资料的小型测试项目验证 `tp info`、`tp sync`、`tp run`、`tp sh`、`tp bg`、`tp wait`、`tp log`、`tp ps` 和 `tp pull`。终端使用 `tp sh`。`tp sh "命令"` 不同步文件，`tp run "命令"` 先同步再执行。更多用法见 `手冊-用戶.md`。

所有交接码均能解码，校验和不能证明来源。SWITCH、GRANT、真实后端配置、完整运维输出及截图只保存在可信管理端。容器中的任意命令可以返回所读到的内容，因此不能把位置敏感资料、原始资产标签或管理日志放进容器可读的项目、数据集、挂载和镜像。

## 更新与维护

- **已部署的环境**。保全旧版、密钥及工作数据，核对角色、历史 SSH 配置、备份、日志和现有授权。先在独立副本中验证。相容的 `TPGPU1` 允许复用已通过检查的进度。若使用其他协议、存在旧路由或身份不明，先停止。R2.2.2 不会自动将其他协议的现有账号扩大为交互权限。勿删除状态标记来跳过检查。
- **版本范围**。上述升级步骤适用于已开通的 R2.1.2、R2.2 或 R2.2.1 环境。更早的版本应先检查对应的升级说明和服务端授权。
- **换址**。后端分别在 `gpu`、`vm` 和 `switch` 角色参数后加 `--set-server`，宿主机选 4，Switch 选 9，核对 VM 交接码和跳板通道。预留中断时间。
- **维护**。先由普通管理连接检查任务。VM 菜单 7 先确认停机，核实容器已停止，再打开维护代理并按提示更新。关闭所有维护连接并核对规则后，使用普通管理连接按需选 11 恢复，选 5 检查。代理与工作负载同时存在时，守护程序可能停掉工作负载。

其余手册供相应管理员参考。`README-IT.md` 保留原架构的技术背景。实机验收以 `REVIEW.md` 为准。
