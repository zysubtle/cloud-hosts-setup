# R2.2.4 升级与首次部署

请在管理用 Mac 上解压，保留同目录下的 `distribute.py` 和 `tp-gpu-kit-r2.2.4.zip`。每台机器只接收自己的角色包，Claude 服务器只接收 `tp-claude.zip`。校验值见 [INSTALL-REVIEW.md](INSTALL-REVIEW.md)。

## 已经部署 R2.1.2、R2.2、R2.2.1、R2.2.2 或 R2.2.3

**只更新 Claude 服务器和同事的个人工具。** 跳板角色包与 R2.1.2 逐字节相同。Switch、镜像构建机和 GPU 角色包与 R2.2.2 逐字节相同，版本号仍为 R2.2.2（R2.2.2 只因共用的 `gpu-side.py` 修正了 VM 维护连接命令而重新打包）。无需重新分发它们、重建镜像或重启 GPU 服务器。请保全原配置、授权、密钥和工作数据，使用独立的新版目录。

R2.2.4 起项目程序默认都在 GPU 容器执行（`gpu`），取消按需选择的 `auto`：没有设置或原来设为 `auto` 的项目都是 `gpu`，Claude 不再在 Claude 服务器运行项目程序（只需 CPU、几秒钟就跑完的也一样）。极少数只在 Claude 服务器处理的项目，由同事本人执行 `tp mode local`。`gpu` 模式下 Claude 仍可在 Claude 服务器读写和整理文件（`cd`、`mkdir`、`mv`、`cp`、`rm` 等）和使用 Git（含 `git init`、`git clone`），但不能用这些命令改动 tp 的设置和程序。在家目录打开 Claude Code 时会提示先进入项目文件夹。升级前请告知同事这项改变。

从 R2.2.2 或更早版本升级时，另有 R2.2.3 的变动：数据集放在 GPU 端，Claude 服务器保留代码和文档，结果按需拉回；上传和 `tp pull` 都取消大小上限；新增 `tp import-script`，为公开数据集生成下载导入脚本，交给 GPU 管理员，脚本先传到暂存目录，传完才改名成容器看得到的 `/data/<名称>`，并生成文件清单（每个文件的 SHA-256）、打印摘要值；新增 `tp data --verify <名称> <摘要值>`，同事首次使用 `/data` 的数据集前在容器里逐一核对；`tp mode` 在 Claude Code 中执行时一律不能切换。

从 R2.2.1 或更早版本升级、GPU 宿主机是 Ubuntu 22.04（OpenSSH 8.9p1）时，旧版打印的 VM 维护连接命令会挡下 archive.ubuntu.com，VM 里的 `apt update` 失败。之后开维护连接时，改用总包 `tp-gpu-kit/README-IT.md`「VM 的維護連線」中第一个网站写两次的命令。

从 R2.2.2 或更早版本升级时，已经导入共用 `/data` 的数据集没有文件清单，`tp data --verify` 无法逐一核对：请 GPU 管理员先确认内容是正确的版本，再照总包 `tp-gpu-kit/手冊-GPU伺服器.md`「匯入共用資料」第 4 步补上，并把摘要值告诉在用的同事。GPU 角色包不用更新。

### 1. 管理用 Mac

将 `claude-admin` 换成已核实主机密钥的管理员 SSH 别名。先预检，通过后再执行最后一行。两次都请核对目标主机。已有单独的 Claude 角色包时，也可以手工核对摘要，在 Claude 服务器上解压到独立空目录，直接进入第 2 步。

```bash
cd ~/Downloads/tp-gpu-r2.2.4-mac
python3 -I distribute.py --check-only --target claude=claude-admin
python3 -I distribute.py --target claude=claude-admin
```

### 2. Claude 服务器管理员

使用 Mac 分发后执行以下命令。手工解压时进入实际解压出的 `tp-gpu-kit`。选择 **2** 更新 `/opt/tp-gpu`，保留已验证的站点配置。

```bash
cd ~/tp-r2.2.4/tp-gpu-kit
sudo python3 -I claude-side.py claude
```

### 3. 每位同事

在 Claude 服务器上以个人账号执行一次 `python3 -I /opt/tp-gpu/install-tp.py`，不要加 sudo。安装程序会测试原有连接，换上新的 `tp` 和 CLAUDE.md 规则，合并个人 Claude 设置：从 R2.2 或 R2.2.1 升级时在 `~/.claude/settings.json` 补上编辑工具的 Hook，从 R2.2.2 或 R2.2.3 升级不改动 `settings.json`，其他项目不动。`settings.json` 是符号链接时不改写，会打印需要手动合并的内容。遇到错误请先按提示核查。

升级后没有设置或原来设为 `auto` 的项目都是 `gpu`，已设为 `local` 或 `gpu` 的不变。只在 Claude 服务器处理的项目，在终端进入项目目录运行 `tp mode`（或直接 `tp mode local`），用 `tp mode show` 核对路径和当前模式，然后重新打开 Claude Code。切换须由本人在终端执行，Claude Code 只能查询。

| 选择 | 等效命令 | 适用场景 |
| --- | --- | --- |
| 1 | `tp mode local` | 只在 Claude 服务器运行。拒绝全部 tp 远端操作，包括 `tp ps` 和 `tp sync`。 |
| 2 | `tp mode gpu` | 默认。所有项目程序、编译、测试都在 GPU 容器执行。Claude Code、编辑、整理文件和 Git 保留在 Claude 服务器。连接失败就停止。 |
| 0 | 直接回车也可 | 保留原设置。 |

设置只写入本人的 `~/.config/tp/modes.json`。子目录另有 `.git` 或 `.tp-project` 而未单独设置时，沿用上层目录的模式。请在 Claude Code 的 `/hooks` 核对 `SessionStart` 和 `PreToolUse`（Bash、编辑工具各一组）。Hooks 用于提醒并阻止常见的 Bash 误操作，并阻止 Claude 修改 `~/.config/tp` 和 tp 程序。`gpu` 模式下交给容器的命令含 `$` 或反引号时，整段用单引号，例如 `tp run 'echo $HOME'`。普通终端需要手动使用 `tp run "命令"` 才会在容器运行。切换模式不上传文件，也不停止已有任务。首次同步请先核对 `tp info` 列表，得到同意后执行 `tp sync`。可先在无敏感资料的小项目上按 `START.md` 验收。

## GPU 端需要数据时

1. **数据放在 GPU 端。** 原始数据和用到数据的计算都在 GPU 端，Claude 服务器保留代码和文档，结果按需用 `tp pull` 拉回。默认的 `gpu` 已经是这样：项目程序都经 `tp` 在 GPU 容器执行。
2. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。它列出文件数和大小。`/data` 的数据集首次使用前，用 `tp data --verify ecg-v2 <摘要值>` 在容器里逐一核对每个文件的 SHA-256，摘要值由 GPU 管理员导入后回复；相符后直接使用，不再重传。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入：用 `tp import-script <名称> <官方网址> <SHA-256> …` 生成下载导入脚本（压缩包要解开时在名称前加 `--extract`，官方没有校验值时填 `-`），交给 GPU 管理员。这个命令只在本机生成文件，不联网、不通知任何人。计算容器保持离线。
3. **只有 Claude 服务器有的数据才上传。** 首次同步前先用 `tp info` 核对本机范围，同事同意后才 `tp sync`。项目根目录的 `data/` 不会自动同步，用 `tp push data/ecg-v2` 上传，上传前须先问同事。上传没有大小上限：`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接传，不预先试算，也不中途询问。想先知道要传多少，可用 `tp sync --check` 或 `tp push --check data/ecg-v2`，比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。容器磁盘由所有同事共用，多人要用的数据请管理员导入共用的 `/data`。
4. **导入后直接使用。** 管理员回复路径、版本和摘要值后，先用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。
5. **拉回结果不限大小。** `tp pull` 只在 Claude 服务器磁盘拉完会剩不到 1 GB，或读不到剩余空间时拒绝。旧版的 `--big` 仍可加，不起作用。只拉需要的文件，模型权重和原始数据留在容器里使用。

## 首次部署

## 三地怎么安排

先让构建机制作镜像并交付，GPU 管理员提前核对镜像摘要和重启窗口。跳板管理员与 Switch 管理员可分别收发交接码。需要约好时间的是 GPU 管理员启动自动探测后，Switch 管理员在 **3 分钟内选 5**。现场只先开通一名测试用户。

如果管理 Mac 不能登录全部目标，可只检查或分发能登录的机器。另用 `python3 -I distribute.py --extract-only` 提取到本地，分别把一个角色 ZIP 和独立核对的对应摘要交给各自管理员。手动交付时在目标机解压到独立空目录，进入 `tp-gpu-kit` 阅读 `START.md`。请勿把五个 ZIP、此说明和复核报告一起转发给 Claude 端。

## 1　先做只读预检

Mac 需要 Python 3.9 或更高版本及系统 SSH。先用自己核实过主机密钥的管理员账号，确认 SSH 别名指向正确的机器。目标环境按照原项目采用 Ubuntu，目标机的 `/usr/bin/python3` 需要 3.10 或更高版本。在 Mac 终端执行以下两行。

```bash
cd ~/Downloads/tp-gpu-r2.2.4-mac
python3 -I distribute.py --check-only
```

填写本机 SSH 别名或 `user@host`，回车跳过暂不检查的角色。SSH 端口和跳板配置沿用本机 `~/.ssh/config`，也可用 `-F 文件路径` 指定可信配置。不要把私钥路径或密码当成别名输入。

核对清单后输入 `y`。程序通过 SSH 启动临时检查，读目标目录和基础条件，不传 ZIP、不运行安装器、不申请 sudo。它会汇总已选机器的待核实项。若 SSH 配置无法解析或目标重复，可能在连接前停止。不要跳过主机密钥核验。

| 谁负责 | 第一次安装前确认 |
| --- | --- |
| 跳板管理员 | SSH 工具和服务正常，已独立核实来源、入口和主机指纹。 |
| Switch 管理员 | 已知跳板出口，VPN 可用。与 GPU 宿主机及 VM 管理员核对同一 GPU VPN 私网地址。 |
| 构建机管理员 | Linux amd64 Docker 引擎可用，构建账号有权限。核对镜像源、软件源和大文件存储空间。 |
| GPU 管理员 | CPU 虚拟化、GPU 设备、KVM、IOMMU、cgroup v2 的 cpuset 和 hugetlb、2 MiB 大页、磁盘及运维控制台。安排宿主机重启窗口，先确认现有 GPU 作业可以中断。 |
| Claude 管理员 | 已隔离历史资料和其他角色权限。SSH 客户端和 rsync 可用，或安装时可以从软件源补齐。 |

GPU 宿主机脚本按 Ubuntu 22.04 编写，VM 使用 Ubuntu 24.04 镜像。若宿主机有多张相同设备 ID 的卡，先核对 vfio-pci 会接管哪些卡，确认其他作业不受影响后再操作。

预检中的空间提示仅用于初筛，不能证明空间足够。新机器在安装驱动或调整启动项之前可能没有 KVM 设备或 IOMMU 分组。请由 GPU 管理员结合实际配置核实。SSH 登录成功不能证明有 sudo 权限。自定义代理和多级转发路径须由管理员逐项核对。

## 2　正式分发

在同一个 Mac 目录中运行 `python3 -I distribute.py`。选 `1`，输入角色对应的 SSH 别名，核对后输入 `y`。可只选一台。所有选中目标通过分发前检查后才会传包。分发时不会自动安装，也不会自动重启任何机器。

- 每台主机收到一个 ZIP 和解压目录。安装前进入 `~/tp-r2.2.4/tp-gpu-kit`，查看 `START.md`。
- 文件相同则核对后跳过。已有内容不同、目录混用或校验失败则停止，保留现状。多台机器之间没有统一回滚，已完成的目标可直接保留。
- 选 `2` 可仅提取到本机。使用 `--dry-run` 只预览主机分配，不连接 SSH。菜单 `3` 与 `--check-only` 相同。
- 核对原始文件摘要请参阅本包的 `INSTALL-REVIEW.md`。具体角色手册在内层总包中，留在受信任的管理环境查阅。

## 3　按两条路径并行准备

**连接路径**。跳板管理员执行 `sudo python3 -I claude-side.py jump`，把 JUMP 交给 Switch。Switch 管理员执行 `sudo python3 -I gpu-side.py switch`，把 SWITCH 交回跳板。跳板继续完成设置并只把 SITE 交给 Claude 管理员，后者执行 `sudo python3 -I claude-side.py claude`。

**计算路径**。构建机执行 `python3 -I gpu-side.py build`，首次选择完整构建。将产出的 `tp-gpu-base.tar.gz` 单独交给 GPU 管理员，放入 GPU 宿主机管理账号的家目录，保留原件和 SHA-256。GPU 宿主机执行 `sudo python3 -I gpu-side.py gpu`，需要确认 Switch 来源时，由 Switch 管理员按脚本第 5 项配合。由 GPU 管理员先选「现在侦测」，看到等待提示再通知 Switch 管理员。Switch 端即使显示连接被拒绝，GPU 端仍可能看到来源。以 GPU 管理员核实收到的来源为准，逾时后重新约定再探测。按提示重启后回到原目录，重新执行相同命令。

宿主机创建 VM 后，按屏幕提示将 GPU 角色目录及镜像交给 VM。不要把镜像混入程序目录。VM 里使用同一 GPU 包，执行 `sudo python3 -I tp-gpu-kit/gpu-side.py vm`。安装软件包阶段使用维护连接，重启后关闭所有维护连接，改用普通管理连接继续验证镜像和创建用户。管理员须核对 VM 指纹。执行 SSH 或 SCP 的电脑要能使用对应私钥。从管理电脑中转时，把复制命令的源路径改为该电脑上 GPU 角色目录和镜像的实际路径，勿把管理私钥拷到宿主机。GPU 直通会改变宿主机显卡的可用性，宿主机重启前确认有可用控制台。

虚拟机创建或交接时中断，可以从宿主机同一目录重跑 GPU 安装命令。脚本会重新核对磁盘、网络、GPU 和运行状态。已关机时核实无误后按提示启动，已运行时不重启。虚拟机暂停、异常或配置不一致时，先由管理员核查。

## 4　只开通一位同事试用

1. 在 Claude 服务器上用本人的普通账号执行 `python3 -I /opt/tp-gpu/install-tp.py`。将 USER 交给跳板管理员。
2. 跳板选 1，产生 APPLY 交给 VM 管理员。VM 选 1 创建容器，产生 GRANT。Switch 选 1 登记后把 GRANT 交给跳板。跳板选 2，核实后只把本人的 ACCESS 发给该同事。
3. 同事再执行个人安装命令，按提示重新登录。使用 Claude 角色包 `START.md` 中的两段测试指令，先检查 `tp info` 的范围，再同步小程序、执行 CUDA 计算，最后用 `tp pull outputs/verify.txt` 取回文件。核对屏幕和取回的结果均为 `4.0`。若任何一步失败，先保留进度交给相应管理员核对。
4. 开通其他人前，再验证交互式终端、后台任务、日志、断线重连、文件排除和容器实际可访问的网络与数据。只反馈出错步骤与必要错误类型，避免在 Claude 端粘贴后台运维资料。

## 5　中断和补发

| 遇到的情况 | 在哪里接着做 |
| --- | --- |
| 只完成了部分分发 | 同一管理目录重跑，已完整收到相同包的目标会跳过。有冲突时请先保留并核对原目录，勿把新旧目录合并。 |
| 等待 `SWITCH` 时丢失了 `JUMP` | 重跑原跳板命令，自动显示原码。初设完成后，跳板选 7 可重印 `JUMP`，选 8 可重印 `SITE`。Switch 选 6 可重印 `SWITCH`。 |
| 等待个人码或在登记中途退出 | 普通用户重跑个人安装命令可取回 `USER`。跳板选 6 并填名称，开通前取 `APPLY`，开通后重新核验再取 `ACCESS`。 |
| VM 建容器中断或已建好但遗失码 | 先排除故障再选 1 重贴原 `APPLY`。已完成时选 4 补发 `GRANT`，仍交 Switch 选 1 登记后转给跳板。 |
| 跳板选 2 中断 | 核对同事姓名后重贴原 `GRANT`。若提示端口、身份或通道配置不符，先选 5 检查，请勿自行停止不明服务、删除密钥或清空进度。 |

从 R2.1.2 以前的版本升级，先核对原有协议、权限和部署进度。不要混用不同发行版的总包、分发工具和解压目录。
