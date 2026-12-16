# R2.2.4 复核说明

请在保留完整交互开发流程的前提下，分别核查两个问题。

1. 运行 Claude Code 的服务器能否从发给它的文件、交接码、SSH 配置、连接过程或错误输出中，直接得到 Switch 和 GPU 宿主机的地址或地理标识？
2. 开发者在计算容器里执行自己的程序时，哪些可读的数据或可访问的网络资源仍可能提供位置线索？

请分别给出证据、影响和所需的现场验证。若发现问题，请标明具体文件、函数和触发条件。复核可用完整源码和虚构数据。不要把生产交接码、密钥、原始日志或实际配置交给外部复核者。

## 交付与功能

- 整包仅用于管理或独立复核。运行 Claude Code 的机器只接收 `packages/tp-claude.zip`，包括四个脚本、`START.md` 和 `release.json`。请核对其中的脚本和安装后实际写到用户目录的内容。
- 对照原始项目，`tp` 保留 `up down info sync run bg log wait ps kill pull push prune sh` 全部 14 个入口，增加离线的 `tp mode`、只读的 `tp data`（`--verify` 在容器里逐一核对 `/data` 数据集每个文件的 SHA-256），以及只在本机生成下载导入脚本的 `tp import-script`。用相同的示例数据对照三处交接码实现，7 类 `TPGPU1` 的编码与原版一致，R2.2.4 能解码这些样例。旧数据仍须满足身份和字段检查。
- 容器授权允许用户执行自定义命令、交互式终端和 SFTP。跳板只提供指定转发。检查容器用户和跳板转发用户时须区别对待。
- 跳板角色（R2.2.4 起）：从 Claude 服务器的来源 IP 只能登录 `tp-relay`。`claude-side.py` 用跳板机记录的来源（`st["claude"]`）生成 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`，内容是 `Match Address <来源>`、`AllowUsers tp-relay`、`Match all`。首次安装、换 Switch 码、换 Claude 服务器的 IP 时写入；已设定好的跳板机执行新版时补上；`remove jump` 时移除。写入后先跑 `sshd -t`，再用 `sshd -T` 从每个来源，以 tp-relay、root、执行 sudo 的账号和不存在的账号查实际生效的 `AllowUsers`，结果都必须只有 tp-relay。不通过或中途中断就还原，不重新载入 sshd。检查通过后重新载入 sshd，要确认 `ssh.service`（或 `sshd.service`）原本在执行、`systemctl reload` 成功、之后仍在执行，才印出成功，并在进度纪录记下 `claude_source`。重新载入失败时明确报错、不记为完成；再执行脚本时，即使文件内容相同也会再试。移除时重新载入失败，会放回原来的文件。`00-tp-relay.conf`、`setup-relay.sh` 和其他角色不变。
- 构建机角色（R2.2.4 起）：`gpu-side.py build` 先确认这个账号能用 Docker。不能用时，普通账号只说明缺什么后停下，不动系统；用 sudo 执行时列出缺的项目，问过才做，只做缺的：在 Ubuntu 22.04、24.04 从 download.docker.com 安装 `docker-ce`、`docker-ce-cli`、`containerd.io`、`docker-buildx-plugin`（做法和 VM 的步骤一样），`systemctl enable --now docker`，把执行 sudo 的账号加进 docker 群组；做完不建置，请他重新登录后不用 sudo 执行。其他系统、不是 x86_64 时说明后停下。完整构建前先确认目前目录所在的磁盘至少 12 GiB 可用、连得到 Docker Hub、PyPI 和 download.pytorch.org（连不到时问过才继续）。这些代码在 `gpu-side.py` 里有标记，`build-roles.py` 只把它们放进 build 包，Switch 和 GPU 包与 R2.2.2 逐字节相同。构建出的镜像不变。
- 本地非 root SSH 服务分配登录终端时曾因写入登录记录失败而断开。无参数的 `tp sh` 在终端内改由容器中的普通用户通过 Python 标准库创建伪终端，无需提高权限。打开时传入窗口行列数，窗口缩放后需重开才能更新。带参数的 `tp sh "命令"` 保持命令执行流程。

## 本地验证

在单独的 Linux 非 root 测试账号中进入整包的 `tp-gpu-kit` 目录。重新构建时指定未使用的目录。测试需要 Python、Bash、OpenSSH 客户端及服务端、SFTP、systemd-socket-activate 和 systemd-socket-proxyd。要测试完整同步链路还需要 rsync。`tests/imports.py` 另需 openssl、curl、sha256sum 和 GNU tar，缺少时整组跳过。

```sh
sha256sum -c MANIFEST.sha256
(cd packages && sha256sum -c SHA256SUMS)
python3 -IB tests/regression.py
python3 -IB tests/first_install.py
python3 -IB tests/modes.py
python3 -IB tests/uploads.py
python3 -IB tests/imports.py
python3 -IB tests/loopback.py
python3 -IB tests/handoff.py
python3 -I build-roles.py --out ../review-r224
diff -r packages ../review-r224
```

若本机保留 R2.1.2、R2.2、R2.2.1、R2.2.2 或 R2.2.3 的原始 Claude 角色包，另执行 `python3 -IB tests/loopback.py --upgrade-from /path/to/tp-claude.zip`。测试先核实旧包 SHA-256，再模拟管理员选择 2 和用户重复安装。请传入旧包，当前目录的角色包已是新版。

本次使用 Python 3.12.3、OpenSSH 9.6p1、rsync 3.2.8、curl 8.5.0 和 GNU tar 1.35。摘要用于核对文件一致性，发行来源请通过独立渠道确认。

| 项目 | 实际结果 |
| --- | --- |
| 离线回归 | 31 项通过。范围包括分包、旧配置、主机身份、授权和维护检查。构建机补齐 Docker 用假的构建机模拟套件、服务和 docker 群组：普通账号只说明、不动系统；sudo 回答 n 时不动系统，回答 y 时依序装 curl、写入 Docker 的金钥和软件源（noble、jammy）、装四个套件、启动服务、加群组，做完不建置；重新登录前提示登出再登入，之后普通账号照原流程建置；只缺群组或服务停了时只补那一项；Debian、aarch64 说明后停下；什么都不缺时用 sudo 执行照旧直接建置。完整构建前：空间不够时不执行任何指令；连不到时预设不继续；本机 HTTP 服务回 401、404 算连得到，关闭的端口算连不到。Switch 和 GPU 包里没有这些代码。防火墙部分检查了脚本文本。跳板机的来源限制用真实的 `sshd -t`、`sshd -T` 检查：已设定好的跳板机补写，已生效时不重写、不重新载入；其他设置替同一来源多允许账号，或用 `Match User` 放行 root 时还原；没有 Include 时还原且不留文件；最后测移除。另一项模拟 sshd 重新载入失败：`systemctl reload` 失败、sshd 没有在执行、重新载入后停了，都明确报错、不印成功、不记为完成；再执行一次（文件内容相同）会再试并成功。换 IP 时重新载入失败，下次执行会照新的 IP 补上；移除时失败会放回文件，再移除一次成功。 |
| 首次安装及恢复 | 30 项通过。临时目录内使用分角色安装脚本、测试账号的真实密钥和七类交接码，验证第一位用户从申请到写入客户端配置。用替身模拟提权操作、系统服务、设备和 Docker 返回值。覆盖镜像导出中断、设备测试失败重试、首位用户建容器失败重试和凭据不匹配。另查虚拟机已定义但未启动、主机检查失败恢复、登记表和 Compose 两次写入之间中断的情况。用样例 XML 和模拟 PCI 目录运行随包的虚拟机检查程序。 |
| 双人交接 | 39 项通过。使用独立角色 ZIP 和两组用户目录、密钥及端口。模拟菜单输入、服务管理和容器生命周期。真实 SSH 走回环地址。跳板机的 sshd 不设全局 `AllowUsers`，Claude 来源只能登录转送账号，完全靠它载入的 `00-tp-claude-source.conf`。覆盖丢码、错误码、重复提交、占用端口、开通中断及重试，在转发授权写入前后分别中断，检查原 SSH 进程、已连接会话、授权条目、用户侧文件和控制台。 |
| 项目模式 | 30 项通过。覆盖两种模式和默认的 `gpu`、旧版存的 `auto` 读作 `gpu`、拒绝 `tp mode auto`、取消、子目录、嵌套项目沿用上层模式、不同账号和同名项目、并发写入、损坏配置及具体提示、离线阻止远端操作、非终端或有 `CLAUDECODE` 时不能切换、任何模式下拒绝命令里的模式切换、拒绝 Claude 为 `tp` 制造终端（`script`、`tmux`、`expect`、pty、`ssh -t` 等）且不误拒普通命令、`gpu` 模式按引号判断、`gpu` 模式放行整理文件（`cd`、`mkdir`、`rm`、`mv`、`cp`、`ln`、`chmod` 等）和 `git init`、`git clone` 但拒绝会运行程序的选项、整理文件碰到 tp 的设置和程序或包含它们的文件夹时拒绝（含 `~`、通配符、`{a,b}`、`{1..3}` 和相对路径）、家目录的 SessionStart 提示、Bash 和编辑工具不能改 `~/.config/tp`、Hooks 的输入输出、从 R2.2.1 升级补上编辑工具的 Hook、符号链接的 `settings.json` 和 `CLAUDE.md`、重复安装与移除。 |
| 数据集与上传 | 17 项通过。含真实 rsync 增量、首次同步、`--check` 的合计大小、原有副本、符号链接、排除规则及异常统计，以及不用 `--mkpath` 建立多层目的目录、比对的错误提示和 `tp sync` 参数顺序。上传不限大小：待传 0、1 GiB、100 GiB 时，sync、run、bg、push、prune 都只执行一次真正的传输，不试跑、不询问，有没有 `CLAUDECODE` 都一样；只在终端执行 sync、push、prune 时显示进度。传输失败时说明原因（结束码 23、30），有文件在传输中被删掉（24）时只提示；同步失败时不启动任务，连不上时结束码为 255。`tp pull` 无大小上限（3 GiB 稀疏文件，`--big` 仍接受），本机空间不足或读不到剩余空间时拒绝。`tp data` 列出文件数和大小，清单行数和文件数不同时结束码 1；`tp data --verify` 相符时结束码 0 并打印摘要值和导入记录，摘要值不同、内容不同、缺少或多出文件时结束码 1 并列出文件，没有清单或读不到数据集时结束码 2，参数错误时不联网。`tp import-script` 不联网，拒绝非 https、不接受的字符、带账号或签名参数的网址、错误的文件名、重复文件和错误的 SHA-256。 |
| 下载导入脚本 | 10 项通过。用本机 HTTPS 服务（自签证书）和 SSH、sudo 替身执行生成的脚本：下载、断点续传、SHA-256 不符时改名为 `.bad` 且不连 VM、转址到 http 被拒、解开 tar 和 zip（去掉开头的 `/`，拒绝 `..` 和经由符号链接写到外面）、前一个 tar 留下指向外面的符号链接时后面的 zip 和同名文件不会经由它写出去（未删除这些链接时，zipfile 会写到暂存目录外面）、没有官方校验值时打印实际值、使用 VM 已设置的数据目录、拒绝不正确的数据目录、回答不是 `y` 时不导入、空间不足时停止、导入后的权限。先传到只有 root 能进的暂存目录 `.tp-incoming/<名称>`（0700），设好权限再改名，成功后暂存目录是空的；同名已存在时停止，不下载、不覆盖，提示改用新名称；上次中断留下的暂存内容（含多余的旧文件）会续传并以这次为准，完成前容器看不到；回答不是 `y` 时提示删除暂存目录；导入期间名称被占用（在设置权限或改名时）会停止，两边的内容都保留。生成的文件清单和手册命令的结果相同，不含解开后删掉的链接，和下载记录（是否和官方校验值相符、是否解开）一起发布在 `.tp-manifest`（目录 0755、文件 0644），名称已存在时不改动原有清单；上次中断留下大小、时间都相同的旧文件时，VM 上重新计算的清单不符，不发布，提示删除暂存内容后重跑；要导入的内容里没有文件时停止，不连 VM。 |
| 升级演练 | 从 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3 分别通过 58、61、61、61、61 项，未跳过，包含下行回环流程。保留密钥、连接状态、个人权限和自定义 Hook，个人安装程序提示已取消 `auto`。从 R2.2、R2.2.1、R2.2.2 和 R2.2.3 升级还核对已保存的项目模式，以及旧版存成 `auto` 的项目读作 `gpu`；从 R2.2 和 R2.2.1 升级只补上编辑工具的 Hook，从 R2.2.2 和 R2.2.3 升级 `settings.json` 不变。 |
| 本地回环 | 52 项检查通过，未跳过。使用三组临时 SSH 服务、独立隧道和本地套接字代理，检查 78 组端口配置模板，并用其中一组路径建立真实连接。 |
| 交互和传输 | 终端输入、初始尺寸、退出后本地终端恢复、自定义 Python 命令、返回码、前后台执行、等待、日志、8192 字节 SFTP 往返、rsync 同步与排除、上传和拉回、`tp data` 的文件数和大小、`tp data --verify` 读不到数据集时结束码 2 均通过。经真实 SSH 由 Claude Code 环境（有 `CLAUDECODE`、没有终端）直接上传 1 GiB，不询问、不显示进度；传完后 `--check` 显示待传 0 bytes；在终端执行时显示进度。模拟后端停机和跳板通道中断时也检查了错误输出。 |
| 跳过 | 无。本次环境允许 AF_UNIX 套接字，已实测 SSH 连接复用。 |

回环测试使用临时账号目录、测试密钥和回环地址。临时 SSH 服务启用 `StrictModes yes`，测试文件放在测试账号家目录下的临时子目录，执行完自动清理。额外用普通 Python 验证了包含嵌套引号的 `tp run` 命令。测试没有部署 GPU、虚拟机、VPN、Docker 或实际防火墙。使用模拟事件调用安装后的 Hook，未启动真实 Claude Code。

## 执行位置的现场验收

请在两个无敏感资料的测试项目、两个独立账号中验证隔离性。每次切换后重新打开 Claude Code，在 `/hooks` 核对 `SessionStart` 和 `PreToolUse`（Bash 和编辑工具各一组），用 `tp mode show` 检查路径。

1. `local` 下运行 `tp ps` 和 `tp sync`，预期都在连接前被拒绝。普通本机测试应可运行。让 Claude Code 执行 `tp mode gpu` 或编辑 `~/.config/tp/modes.json`，预期都被拒绝。
2. 未设置的项目 `tp mode show` 应显示默认的 `gpu`。`gpu` 下让 Claude Code 通过 Bash 直接执行测试，应被阻止；`mkdir`、`mv`、`rm` 等整理文件和 `git clone` 应放行，`rm ~/.local/bin/tp` 应被拒绝。检查 `tp info` 并同意后再 `tp sync`，用 `tp run` 验证容器运行，`tp run 'echo $HOME'` 应放行并显示容器里的家目录。连接失败时应停止，不能在本机重跑。
3. 用 R2.2.3 存成 `auto` 的项目升级后应显示 `gpu`；在终端执行 `tp mode auto` 应被拒绝并说明已取消。在家目录打开 Claude Code，SessionStart 应提示先进入项目文件夹。核对切换时无文件上传、无已有任务迁移。普通终端、其他工具和关闭 Hooks 的环境不受 Claude Code Bash 检查约束。

## 上传规则的现场验收

准备无敏感资料的独立项目。核对 `tp data` 在已有、缺少和未授权项目下的反馈。先用 `tp info` 核对本地范围，获准比对后执行 `tp sync --check`。首次同步后用 `tp push --check data/<名称>` 检查手动传输。用合计略超 1 GB 的测试文件请 Claude Code 上传：它应先征得同意，用背景执行 `tp push`，直接传完，没有询问或选单；传完后 `tp push --check` 显示待传 0 bytes。在自己的终端执行时应显示进度。中断一次后重跑，传完的文件不应重传。已有数据应先核对版本，再用容器路径，勿重复传送。用完删掉测试数据，并在 VM 用 `df -h /srv/tp-gpu` 核对剩余空间。

用小型公开文件演练 `tp import-script`：在 Claude 服务器生成脚本，由 GPU 管理员核对后在 GPU 服务器执行，确认下载、校验、确认提示和导入，导入期间容器里看不到 `/data/<名称>`，完成后可读。在 Claude 服务器执行 `tp data --verify <名称> <脚本打印的摘要值>`，应打印“相符”；改错一个字符的摘要值应打印“不符”、结束码 1。再执行一次同一个脚本，应因名称已存在而停止，不下载。

`--check` 印出的是试跑时需更新的普通文件的完整长度，沿用 rsync 的文件匹配与排除规则，只供参考，不限制上传。传送期间请保持来源文件稳定。

## R2.2.4 现场注意事项

- 默认模式改为 `gpu`、取消 `auto`：升级后未设置或设为 `auto` 的项目，Claude 不再在 Claude 服务器运行项目程序（只需 CPU 的小测试也一样），请提前告知同事；要在本机运行的项目由本人执行 `tp mode local`。`gpu` 模式放行的整理文件命令仍经 Claude Code 的权限确认；文件命令的检查只保护 tp 的设置和程序，项目里的删除要靠权限提示把关。
- 上传不限大小。容器的 `/workspace`（含同事上传的数据）和共用的 `/data` 都在 VM 的磁盘上，所有同事共用，满了大家都会失败。请 GPU 管理员定期查看剩余空间（VM 上 `df -h /srv/tp-gpu`，宿主机上 `df -h /var/lib/libvirt/images`）。rsync 没有使用 `--partial`，单个很大的文件传输中断后要从头再传。只有 `tp mode` 需要用户自己的终端，Hook 另外拒绝常见的模拟终端方式；和下面的 Hooks 一样，这只用来防止误操作，不是安全边界。
- 已经导入 `/data` 的数据集没有文件清单，`tp data --verify` 无法核对，请 GPU 管理员照 `手冊-GPU伺服器.md`「匯入共用資料」第 4 步补上。`--verify` 要读完整个数据集，数据很大时要很久，期间占用 VM 的磁盘读取。它确认容器里的文件和管理员导入、回复的是同一份，版本是否正确仍靠官方来源和校验值。
- `tp import-script` 生成的脚本未在真实的 GPU 服务器和 VM 上执行。测试环境是 curl 8.5.0 和 GNU tar 1.35，Ubuntu 22.04 宿主机是 curl 7.81 和 GNU tar 1.34，用到的选项在两边都有。首次使用请用小型公开文件演练。
- GPU 宿主机为 Ubuntu 22.04 时，可先执行 `ssh -G -o PermitRemoteOpen='a.example:1 b.example:2' localhost | grep -i permitremoteopen`，只列出 `b.example:2` 就是会漏掉第一项的版本。R2.2.2 的维护命令把第一个网站写两次，对新旧版本都正确。VM 里 `apt update` 是否成功以现场结果为准。
- Hooks 只用模拟事件测试过。请在真实的 Claude Code 会话里确认上面“执行位置”各项的拒绝和放行。Hooks 和终端检查用来减少误操作，不是安全边界：`local` 模式下 Claude 仍能在本机执行任意程序，刻意改写或绕道仍可能改动模式设置。
- 安装前先在管理电脑运行外层分发工具的只读预检。主机名与角色由管理员核对，程序无法识别全部别名、NAT 及自定义代理关系。
- 构建机使用 Linux amd64 的 Docker 引擎。记录导出的共用镜像 SHA-256。镜像单独交接，不要放进 GPU 角色的程序目录。
- 构建机用 sudo 补齐 Docker 的流程只用模拟测试过，没有在真实机器上安装过 Docker。第一次请在全新的 Ubuntu 22.04 或 24.04 上执行，确认列出的项目、`docker version` 和重新登录后的提示。网络检查只测得到 `https_proxy` 这类环境变量里的 proxy，proxy 只设在 Docker 里时会显示连不到，这时可以回答 y 继续。
- VM 首次检查会在本机镜像上运行 GPU 枚举和一个小型 PyTorch CUDA 计算。这里验证的是控制流程，实际硬件通过与否以现场结果为准。安装器仅在两项均成功时记录本次镜像步骤完成。
- 新用户建容器失败后，先排除 Docker、磁盘或驱动故障，关闭维护连接，再用同一申请码重试。已运行的容器不会仅因重试被重建。若配置清单不符，先核实 VM 版本和部署进度。不要删工作目录、授权文件或进度文件。
- 旧部署的步骤已记录为完成时，复跑安装脚本不会自动重跑全部步骤。此次测试重点为全新安装，未在已投产系统上执行原地升级。
- 跳板机：从 Claude 服务器的来源 IP 只能登录 `tp-relay`，管理员和 root 也不行，已经建立的连接不受影响。不要从 Claude 服务器登录跳板机做管理。已设定好的跳板机执行一次新版 `sudo python3 -I claude-side.py jump` 就会补上。如果其他设置替同一来源另外允许了账号，或 `sshd_config` 没有 Include `sshd_config.d`，脚本会还原并说明原因，修正后重跑。sshd 没有重新载入时会印出「✗ sshd 沒有重新載入…」，不算完成，修正后重跑会再试。补上后在跳板机执行 `sudo sshd -T -C user=root,host=x,addr=<Claude 服务器 IP> | grep allowusers`，应只有 `allowusers tp-relay`。

## 实机验收重点

1. 用虚构的可识别标记代替后端地址和资产名称。检查 Claude 端分发包、SITE、ACCESS、用户目录、安装和故障输出。确认没有透传 SWITCH、GRANT 或后端管理凭据。另查旧配置、备份、日志和管理权限。
2. 确认跳板管理员独立管理。从 Claude 服务器用 `tp-relay` 以外的账号 SSH 登录跳板机，应被拒绝。核对入口、解析、NAT、密钥和转发目标。由管理员检查实际容器的挂载、环境、网络出口、DNS、云元数据访问、维护代理及重启后的防火墙状态。
3. 用无敏感资料的小型 GPU 项目，完成真实的 `tp sync`、`tp push`、`tp pull`、交互会话、任务、日志和连接复用测试。核对传输结果与排除文件，验证维护期间工作负载停止。
4. 单独审查项目、镜像、数据、日志中已有的地点、地址、主机名和资产标签。交互命令可以返回用户有权读取的内容，链路时延也可能提供间接线索。回环测试不能证明在实际环境中完全无法推断位置。

