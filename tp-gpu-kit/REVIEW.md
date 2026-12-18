# R2.2.4 复核说明

请在保留完整交互开发流程的前提下，分别核查两个问题。

1. 运行 Claude Code 的服务器能否从发给它的文件、交接码、SSH 配置、连接过程或错误输出中，直接得到 Switch 和 GPU 宿主机的地址或地理标识？
2. 开发者在计算容器里执行自己的程序时，哪些可读的数据或可访问的网络资源仍可能提供位置线索？

请分别给出证据、影响和所需的现场验证。若发现问题，请标明具体文件、函数和触发条件。复核可用完整源码和虚构数据。不要把生产交接码、密钥、原始日志或实际配置交给外部复核者。

## 交付与功能

- 整包仅用于管理或独立复核。运行 Claude Code 的机器只接收 `packages/tp-claude.zip`，包括五个脚本（R2.2.4 起多了 `tp-env.py`）、`START.md` 和 `release.json`。请核对其中的脚本和安装后实际写到用户目录的内容。
- 对照原始项目，`tp` 保留 `up down info sync run bg log wait ps kill pull push prune sh` 全部 14 个入口，增加离线的 `tp mode`、只读的 `tp data`（`--verify` 在容器里逐一核对 `/data` 数据集每个文件的 SHA-256）、只在本机生成下载导入脚本的 `tp import-script`，以及让用户自己安装项目所需软件的 `tp env`（R2.2.4 起）。用相同的示例数据对照三处交接码实现，7 类 `TPGPU1` 的编码与原版一致，R2.2.4 能解码这些样例。旧数据仍须满足身份和字段检查。
- 容器授权允许用户执行自定义命令、交互式终端和 SFTP。跳板只提供指定转发。检查容器用户和跳板转发用户时须区别对待。
- `install-tp.py` 的安装前检查（`check_old_ssh_files()`，R2.2.4 起）：检查条件不变，有疑问就不开通。不通过时说出是哪个文件（旧路线、Include 和主机金钥档另说第几行）、原因和处理方法；只印路径和行号，不印文件内容，所以不会带出旧的地址或代码。几个备份同时存在时一次列出。文件不在用户的家目录里时，请这台服务器的管理员处理。
- `tp env`（R2.2.4 起，`claude-side/tp-env.py`）：用户把项目要用的软件写在项目根目录的 `requirements.txt`（PyPI 套件，只接受 wheel）和 `apt.txt`（Ubuntu 套件），不再请管理员加进镜像。先经 SSH 用容器的 `/opt/venv/bin/python3 -I` 读出 Python 版本、已装的 Python 套件、dpkg 状态、`/etc/os-release`、`/workspace` 的剩余空间和已有的环境，这些都是用户在容器里本来就能读的内容。然后在 Claude 服务器照容器现有的版本解析：pip 用 `--dry-run --only-binary=:all: --report`，对着只放了容器套件占位的 venv；apt 用 `apt-get -s` 加容器的 dpkg 状态，不装推荐套件，要移除套件或来源不是 Ubuntu 时拒绝，不替换容器的 libc。解析后对着同一份容器套件占位跑 `pip check`，装了会和容器原有的套件冲突时停下、不下载（容器本来就有的冲突不算）。要装的 torch（`+cuXXX`）或 NVIDIA 执行库（`nvidia-*-cu12` 等）是给比容器 GPU 驱动更新的 CUDA 主版本用的，也停下、不下载（`--check` 也一样），说明可以换成哪个版本；驱动支持的 CUDA 版本由容器里的 Python 经 ctypes 调用 `cuDriverGetVersion` 读出，只差次版本或读不到时只提示。下载后核对 SHA-256：wheel 用 PyPI 索引给的值，.deb 用这台已验证签名的套件库索引（`apt-cache show`）里的值；套件库下载失败时改从 Launchpad 下载，仍核对同一个值。只连 PyPI、这台设定的 Ubuntu 套件库和 Launchpad（`requirements.txt` 可以用一个 `--index-url` 换成别的索引，例如 PyTorch 给特定 CUDA 版本的套件库，只接受不带账号和查询参数的 https 网址；不接受 `--extra-index-url`，免得同名套件从另一个索引混进来），User-Agent 固定为 `tp-env`，不带用户或主机资料。确切版本和校验值记在项目的 `tp-env.lock`；只用 rsync 传容器还没有的文件到 `/workspace/.tp-cache/env`，合计超过 500 MB 时不下载、不传送，要加 `--yes`。容器里由普通用户再核对一次 SHA-256 后装到项目的 `.tp/env/<id>`：.deb 只解开文件，不跑维护脚本，拒绝 `..` 和经由链接写到外面的路径，去掉 setuid、setgid，绝对链接改指向环境里的文件；Python 套件装进不带 pip 的 venv（`--no-index --no-deps`），容器原有的套件照样能用；镜像里用容器 Python 执行的命令（`torchrun`、`jupyter` 等）在环境里生成同名的包装，改用环境的 Python 执行。装好后先在容器里检查：`ldd` 查环境里的程序、函式库和 Python 扩充模块有没有缺动态函式库；每个 Python 套件的版本和所在位置；逐一 import；整个环境的 `pip check`；环境里有 `tp env` 装进去的 gcc（`apt.txt` 列了 gcc、镜像里没有）时编译、链接并执行一个小程序（`apt.txt` 列了 gcc 但镜像已经有时不做这项）；项目根目录有 `tp-env-check.sh` 时，用新环境在空的暂存目录以 `bash -e -o pipefail` 执行它（任何一行或管道里任何一个命令失败就停下、不通过，最长 10 分钟）。全部通过才启用新环境、更新 `tp-env.lock`；没通过、出错或被中断时删掉新环境，原有的环境和 `tp-env.lock` 不动，印出原因和可以怎么改（例如缺的函式库属于哪个 Ubuntu 套件），结束码 1。`tp run`、`tp bg`、`tp sh` 执行前载入环境；清单或 `tp-env-check.sh` 改过还没执行 `tp env`，或容器的基础套件变了（管理员重建镜像或加装套件）时，`tp run`、`tp bg` 停下（结束码 3），`tp sh` 提示后照常执行（清单改过时沿用上次装好的环境，基础套件变了时这次不用环境）。基础套件变了、解析结果没变时，再执行 `tp env` 用原有的环境重新检查一次（不重装），通过才更新检查记录。不改镜像、`/opt/tp-extra`、防火墙或任何系统设置，不需要任何权限，容器仍不能上网；环境放在用户自己的 `/workspace` 里，占的是共用磁盘。60 天没用的下载文件和不再使用的旧环境会自动清掉。
- `tp-mode.py` 的 `PreToolUse` Hook（R2.2.4 12-18 第二版放宽 `gpu` 模式）：先按引号找出引号外的 `|`，把命令切成几段，每段分别检查（`pipeline()`、`gpu_reason()`）。查阅命令（`READ`）多了校验和、`cmp`、`diff`、`find`、`sort`、`uniq`、`jq`、`sed` 等；会写文件或执行其他程序的选项照 GNU getopt 的方式解析后拒绝，长选项的缩写和合并的短选项也算，带值的短选项后面的字母不当选项（`RISKY`、`FIND_ACTIONS`、`read_only()`）；`sed` 只接受 `sed -n` 加只印行的脚本，`uniq` 只能有一个输入文件（`*.txt`、`{a,b}` 可能展开成两个，按两个算）。`|` 前面只能是查阅命令、`tp log`、`tp ps` 或只查阅的 Git（`PIPE_GIT`），后面只能是查阅命令。转向只接受独立一个词的 `2>&1`、`2>/dev/null`（`2> /dev/null` 也接受），不能用在 `tp` 上。整理文件碰到 tp 的设置和程序、modes.json 的保护和 `local` 拒绝 `tp` 远端命令，都检查 `|` 两边的每一段；modes.json 读不到时只放行两种模式都放行的。请复核：有没有能经由放行的查阅命令写文件或执行其他程序的写法。
- 跳板角色（R2.2.4 起）：从 Claude 服务器的来源 IP 只能登录 `tp-relay`。`claude-side.py` 用跳板机记录的来源（`st["claude"]`）生成 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`，内容是 `Match Address <来源>`、`AllowUsers tp-relay`、`Match all`。首次安装、换 Switch 码、换 Claude 服务器的 IP 时写入；已设定好的跳板机执行新版时补上；`remove jump` 时移除。写入后先跑 `sshd -t`，再用 `sshd -T` 从每个来源，以 tp-relay、root、执行 sudo 的账号和不存在的账号查实际生效的 `AllowUsers`，结果都必须只有 tp-relay。不通过或中途中断就还原，不重新载入 sshd。检查通过后重新载入 sshd，要确认 `ssh.service`（或 `sshd.service`）原本在执行、`systemctl reload` 成功、之后仍在执行，才印出成功，并在进度纪录记下 `claude_source`。重新载入失败时明确报错、不记为完成；再执行脚本时，即使文件内容相同也会再试。移除时重新载入失败，会放回原来的文件。`00-tp-relay.conf`、`setup-relay.sh` 和其他角色不变。
- 构建机角色（R2.2.4 起）：`gpu-side.py build` 先确认这个账号能用 Docker。不能用时，普通账号只说明缺什么后停下，不动系统；用 sudo 执行时列出缺的项目，问过才做，只做缺的：在 Ubuntu 22.04、24.04 从 download.docker.com 安装 `docker-ce`、`docker-ce-cli`、`containerd.io`、`docker-buildx-plugin`（做法和 VM 的步骤一样），`systemctl enable --now docker`，把执行 sudo 的账号加进 docker 群组；做完不建置，请他重新登录后不用 sudo 执行。其他系统、不是 x86_64 时说明后停下。完整构建前先确认目前目录所在的磁盘至少 12 GiB 可用、连得到 Docker Hub、PyPI 和 download.pytorch.org（连不到时问过才继续）。这些代码在 `gpu-side.py` 里有标记，`build-roles.py` 只把它们放进 build 包，Switch 和 GPU 包与 R2.2.2 逐字节相同。构建出的镜像不变。
- 本地非 root SSH 服务分配登录终端时曾因写入登录记录失败而断开。无参数的 `tp sh` 在终端内改由容器中的普通用户通过 Python 标准库创建伪终端，无需提高权限。打开时传入窗口行列数，窗口缩放后需重开才能更新。带参数的 `tp sh "命令"` 保持命令执行流程。

## 本地验证

在单独的 Linux 非 root 测试账号中进入整包的 `tp-gpu-kit` 目录。重新构建时指定未使用的目录。测试需要 Python、Bash、OpenSSH 客户端及服务端、SFTP、systemd-socket-activate 和 systemd-socket-proxyd。要测试完整同步链路还需要 rsync。`tests/imports.py` 另需 openssl、curl、sha256sum 和 GNU tar，缺少时整组跳过。`tests/env.py` 另需 Ubuntu 24.04 amd64、rsync、dpkg-deb、apt-get 和 pip 22.3 以上（`python3-pip`）。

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
python3 -IB tests/env.py
python3 -I build-roles.py --out ../review-r224
diff -r packages ../review-r224
```

`tests/env.py` 默认只跑离线部分。设 `TP_ENV_NETWORK=1` 时另外从 PyPI 和这台的 Ubuntu 套件库实际下载约 275 MB，`TP_ENV_TEST_DIR` 指定放临时目录的位置（约需 4 GB）。离线部分用这台的 gcc 编译测试用的小程序；没有 gcc 时，环境里的程序缺函式库、RUNPATH 指到子目录的函式库和经 ctypes 读驱动版本这三项略过。

若本机保留 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、加入 `tp env` 以前的两个 R2.2.4（12-14、12-17）或 12-18 先发、只有 `tp env` 的 R2.2.4 原始 Claude 角色包，另执行 `python3 -IB tests/loopback.py --upgrade-from /path/to/tp-claude.zip`。测试先核实旧包 SHA-256，再模拟管理员选择 2 和用户重复安装。请传入旧包，当前目录的角色包已是新版。

本次使用 Python 3.12.3、OpenSSH 9.6p1、rsync 3.2.8、curl 8.5.0、GNU tar 1.35、apt 2.8.4、dpkg 1.22.6、pip 24.0（Ubuntu 24.04 的 python3-pip）和 gcc 13.3.0。摘要用于核对文件一致性，发行来源请通过独立渠道确认。

| 项目 | 实际结果 |
| --- | --- |
| 离线回归 | 32 项通过。范围包括分包、旧配置、主机身份、授权和维护检查。个人安装程序的安装前检查不通过时说出文件、原因和处理方法（12 种情况和一次通过）。Claude 角色包多了 `tp-env.py`，与源码逐字节相同；个人安装程序写进 `CLAUDE.md` 的规则改为缺软件时写 `requirements.txt`、`apt.txt` 后执行 `tp env`；12-18 第二版另查规则里写明 `gpu` 模式可以用 `|` 连接查阅命令、可以加 `2>&1` 和 `2>/dev/null`，`tp run`、`tp bg`、`tp sh` 不接 `|`，`sort -o`、`find -exec`、`sed -i` 这类选项仍拒绝。构建机补齐 Docker 用假的构建机模拟套件、服务和 docker 群组：普通账号只说明、不动系统；sudo 回答 n 时不动系统，回答 y 时依序装 curl、写入 Docker 的金钥和软件源（noble、jammy）、装四个套件、启动服务、加群组，做完不建置；重新登录前提示登出再登入，之后普通账号照原流程建置；只缺群组或服务停了时只补那一项；Debian、aarch64 说明后停下；什么都不缺时用 sudo 执行照旧直接建置。完整构建前：空间不够时不执行任何指令；连不到时预设不继续；本机 HTTP 服务回 401、404 算连得到，关闭的端口算连不到。Switch 和 GPU 包里没有这些代码。防火墙部分检查了脚本文本。跳板机的来源限制用真实的 `sshd -t`、`sshd -T` 检查：已设定好的跳板机补写，已生效时不重写、不重新载入；其他设置替同一来源多允许账号，或用 `Match User` 放行 root 时还原；没有 Include 时还原且不留文件；最后测移除。另一项模拟 sshd 重新载入失败：`systemctl reload` 失败、sshd 没有在执行、重新载入后停了，都明确报错、不印成功、不记为完成；再执行一次（文件内容相同）会再试并成功。换 IP 时重新载入失败，下次执行会照新的 IP 补上；移除时失败会放回文件，再移除一次成功。 |
| 首次安装及恢复 | 30 项通过。临时目录内使用分角色安装脚本、测试账号的真实密钥和七类交接码，验证第一位用户从申请到写入客户端配置。用替身模拟提权操作、系统服务、设备和 Docker 返回值。覆盖镜像导出中断、设备测试失败重试、首位用户建容器失败重试和凭据不匹配。另查虚拟机已定义但未启动、主机检查失败恢复、登记表和 Compose 两次写入之间中断的情况。用样例 XML 和模拟 PCI 目录运行随包的虚拟机检查程序。 |
| 双人交接 | 39 项通过。使用独立角色 ZIP 和两组用户目录、密钥及端口。模拟菜单输入、服务管理和容器生命周期。真实 SSH 走回环地址。跳板机的 sshd 不设全局 `AllowUsers`，Claude 来源只能登录转送账号，完全靠它载入的 `00-tp-claude-source.conf`。覆盖丢码、错误码、重复提交、占用端口、开通中断及重试，在转发授权写入前后分别中断，检查原 SSH 进程、已连接会话、授权条目、用户侧文件和控制台。 |
| 项目模式 | 31 项通过。覆盖两种模式和默认的 `gpu`、旧版存的 `auto` 读作 `gpu`、拒绝 `tp mode auto`、取消、子目录、嵌套项目沿用上层模式、不同账号和同名项目、并发写入、损坏配置及具体提示、离线阻止远端操作、非终端或有 `CLAUDECODE` 时不能切换、任何模式下拒绝命令里的模式切换、拒绝 Claude 为 `tp` 制造终端（`script`、`tmux`、`expect`、pty、`ssh -t` 等）且不误拒普通命令、`gpu` 模式按引号判断、`gpu` 模式放行整理文件（`cd`、`mkdir`、`rm`、`mv`、`cp`、`ln`、`chmod` 等）和 `git init`、`git clone` 但拒绝会运行程序的选项、整理文件碰到 tp 的设置和程序或包含它们的文件夹时拒绝（含 `~`、通配符、`{a,b}`、`{1..3}` 和相对路径）、家目录的 SessionStart 提示、Bash 和编辑工具不能改 `~/.config/tp`、Hooks 的输入输出、从 R2.2.1 升级补上编辑工具的 Hook、符号链接的 `settings.json` 和 `CLAUDE.md`、重复安装与移除。`tp env`（含 `--check`、`--yes`）在 `gpu` 模式放行；改动、删除或直接执行 `~/.local/bin/tp-env.py` 被拒绝；安装后它的权限是 0600，移除时一并删除；`gpu` 模式的 SessionStart 提示说明缺软件时写 `requirements.txt`、`apt.txt` 后执行 `tp env`。12-18 第二版新增一项，查 `gpu` 放宽的查阅命令：64 条应放行（校验和、`diff`、`find`、`sort`、`sed -n '10,20p'`、`|` 连接的查阅命令、`2>&1`、`2>/dev/null`、`git log | head`、`tp log … | grep`、`tp ps | head`、单引号里的 `|`），91 条应拒绝并说明原因（会写文件或执行程序的选项，含长选项缩写和合并的短选项；`uniq` 后面有两个文件，含 `*.txt`、`{a,b}`；整理文件、Git 写操作和程序接 `|`；`tp run`、`tp bg`、`tp sh`、`tp wait` 接 `|`；`tp` 加转向；转向到文件或其他文件描述符；`||`、`|&`、`&`、空的一段）；经 `|` 读 modes.json 放行，经 `|` 改动 tp 的设置和程序在两种模式都拒绝；`local` 下 `tp` 接 `|` 仍拒绝、本机程序接 `|` 照常放行；modes.json 损坏时只放行两种模式都放行的。另把 Hook 故意改坏 28 处（每次一处），每一处都让测试失败，未改的版本通过。 |
| 数据集与上传 | 17 项通过。含真实 rsync 增量、首次同步、`--check` 的合计大小、原有副本、符号链接、排除规则及异常统计，以及不用 `--mkpath` 建立多层目的目录、比对的错误提示和 `tp sync` 参数顺序。上传不限大小：待传 0、1 GiB、100 GiB 时，sync、run、bg、push、prune 都只执行一次真正的传输，不试跑、不询问，有没有 `CLAUDECODE` 都一样；只在终端执行 sync、push、prune 时显示进度。传输失败时说明原因（结束码 23、30），有文件在传输中被删掉（24）时只提示；同步失败时不启动任务，连不上时结束码为 255。`tp pull` 无大小上限（3 GiB 稀疏文件，`--big` 仍接受），本机空间不足或读不到剩余空间时拒绝。`tp data` 列出文件数和大小，清单行数和文件数不同时结束码 1；`tp data --verify` 相符时结束码 0 并打印摘要值和导入记录，摘要值不同、内容不同、缺少或多出文件时结束码 1 并列出文件，没有清单或读不到数据集时结束码 2，参数错误时不联网。`tp import-script` 不联网，拒绝非 https、不接受的字符、带账号或签名参数的网址、错误的文件名、重复文件和错误的 SHA-256。 |
| 下载导入脚本 | 10 项通过。用本机 HTTPS 服务（自签证书）和 SSH、sudo 替身执行生成的脚本：下载、断点续传、SHA-256 不符时改名为 `.bad` 且不连 VM、转址到 http 被拒、解开 tar 和 zip（去掉开头的 `/`，拒绝 `..` 和经由符号链接写到外面）、前一个 tar 留下指向外面的符号链接时后面的 zip 和同名文件不会经由它写出去（未删除这些链接时，zipfile 会写到暂存目录外面）、没有官方校验值时打印实际值、使用 VM 已设置的数据目录、拒绝不正确的数据目录、回答不是 `y` 时不导入、空间不足时停止、导入后的权限。先传到只有 root 能进的暂存目录 `.tp-incoming/<名称>`（0700），设好权限再改名，成功后暂存目录是空的；同名已存在时停止，不下载、不覆盖，提示改用新名称；上次中断留下的暂存内容（含多余的旧文件）会续传并以这次为准，完成前容器看不到；回答不是 `y` 时提示删除暂存目录；导入期间名称被占用（在设置权限或改名时）会停止，两边的内容都保留。生成的文件清单和手册命令的结果相同，不含解开后删掉的链接，和下载记录（是否和官方校验值相符、是否解开）一起发布在 `.tp-manifest`（目录 0755、文件 0644），名称已存在时不改动原有清单；上次中断留下大小、时间都相同的旧文件时，VM 上重新计算的清单不符，不发布，提示删除暂存内容后重跑；要导入的内容里没有文件时停止，不连 VM。 |
| 套件环境（`tp env`） | 离线 11 项通过，联网 2 项默认跳过。用这台当作容器：假的 ssh 在本机执行 tp 送出的远端命令，临时的 venv 代替镜像的 `/opt/venv`（只读，带 `tp-extra.pth`），另做一份 dpkg 状态。离线部分用手工做的 wheel 和 .deb（setuid、硬链接、合并的 `/bin`、绝对和相对链接、ld 脚本、`.pc` 文件、postinst 里的 update-alternatives、字体、Python 模块、不安全的路径和指到 `root/` 外面的链接），配上对得上容器的 `tp-env.lock`，不下载。覆盖：参数错误和不能用的项目目录；清单写错时（`-e`、http 网址、http 索引、带账号的索引、不合格的 apt 名称）列出每一行、不解析不下载；有清单没装过、清单改过、锁文件被手改、只剩锁文件时 `tp run`、`tp bg` 在连线前停下，`tp sh` 提示后照常执行；`--check` 只列出要装什么和要传多少；超过 500 MB 时不下载、不传送，要 `--yes`；建置和各项修正（去掉 setuid、拒绝写出 `root/`、链接、ld 脚本、`.pc`、alternatives、字体）；`tp run`、`tp bg`、`tp sh` 和交互式 `tp sh` 里的环境变量和 Python 套件（项目的版本优先，容器原有的照样能用）；管理员改了镜像时 `tp run`、`tp bg` 停下，`tp sh` 不用环境，套件没变时重新执行 `tp env` 只更新检查记录；环境被删掉时用容器里已有的文件重装、不重传；另一个 `tp env` 正在容器里安装时停下；容器里和这台的文件被改坏时删掉、停下，再执行会重新传、重新下载；清理不再使用的旧环境和 60 天没用的文件，正在执行的程序用到的环境不删。另一项用真的 pip 解析容器已经满足的 `requirements.txt`。装好后的检查（12-18 新增 6 项）：先装好一个可用的环境，再逐一做出有问题的新环境——import 时缺函式库、`pip check` 不通过、wheel 装不上、有 gcc 没有 libc6-dev（用假的 gcc）、`PYTHONPATH` 让 Python 先读到别的版本、项目的 `tp-env-check.sh` 结束码 7、`tp-env-check.sh` 第一行失败而最后一行成功、管道里前面的命令失败而最后一个成功（这两项 12-18 第二版新增）、环境里的程序缺 `libportaudio.so.2`、检查中途收到 SIGTERM。每一种都结束码 1，印出原因和可以怎么改（缺的函式库属于哪个 Ubuntu 套件、`apt.txt` 要加 `libc6-dev`），新环境删掉，原有的环境仍是唯一的环境，`tp-env.lock` 不变，`tp run` 仍拒绝改过的清单。这些新环境的 `tp-env.lock` 是测试先写好的（像清单和锁文件一起从 Git 来），容器里没有它记下的环境可以沿用，所以不提示改回清单（12-18 第二版）；最后在这台改清单、由 `tp env` 解析（容器的 tpdemo 0.9 已经满足，不用下载），新环境没通过时才提示还原清单的 git 命令，改回后 `tp run` 照旧用原有的环境；收到 SIGTERM 时 `tp-env-check.sh` 启动的子进程也被停掉。`tp-env-check.sh` 用新环境在空的暂存目录执行，通过后再执行 `tp env` 不重跑；改了以后 `tp run` 停下，`tp env` 用已经装好的环境重跑它；在已经装好的环境上，它中间一行失败、最后一行成功也不通过，环境和检查记录不变。`tp env` 的安装步骤改版后（`BUILDER` 加 1，测试里换一份改过的 `tp-env.py`）：`tp run` 停下要求先执行 `tp env`；`tp env` 沿用 `tp-env.lock`、在新目录重新安装，`tp-env-check.sh` 没通过时删掉新环境、不提示改回清单，`tp-env.lock` 不变；通过后旧环境被清掉。基础套件变了时用原有环境重新检查，没通过时恢复原来的检查记录。程序的 RUNPATH 指到 `/usr/lib/<架构>` 的子目录时，环境里对应的目录加进函式库搜索路径。镜像里第一行指向容器 Python 的命令（`/opt/venv/bin` 和 `/opt/tp-extra`）有了包装，读到项目的套件版本；项目自己装的同名命令和 `#!/usr/bin/env python3` 的命令不包装。CUDA：要装 torch 2.7.1+cu130、容器驱动只到 12.6 时，`--check` 和 `tp env` 都在下载前停下，建议 `--index-url https://download.pytorch.org/whl/cu126`；只差次版本、读不到驱动时只提示；另用一个假的 `libcuda.so.1` 经 ctypes 读出驱动版本。`--extra-index-url`、第二个 `--index-url` 被拒绝。解析时的冲突用真的 pip 对着容器套件的占位检查：会让容器原有套件的版本要求不满足、或缺少依赖时列出，容器本来就有的冲突不算。另外逐一故意改坏 30 处检查，每一处都有测试失败：原有 8 处（保留 setuid、不检查是否写出 `root/`、基础套件变了不拒绝、载入失败仍执行、清单改过仍沿用旧锁、去掉 500 MB 限制、容器里不核对 SHA-256、清理时删掉正在用的环境），12-18 新增 22 处（没通过检查仍留下新环境、不跑 ldd、不做 Python 和 gcc 的检查、不比对版本、不试 import、忽略 `pip check`、不试 gcc、不执行项目的 `tp-env-check.sh`、执行它不加 `-e`、不加 pipefail、它改了不算清单改过、基础套件变了不重新检查、重新检查没通过不恢复、被停止时留下装了一半的环境、不给镜像里的命令包装、不比对 CUDA、接受 `--extra-index-url`、不提示 Ubuntu 套件、解析时不找冲突、安装步骤改版后仍用旧环境、没有环境可以退回时仍提示改回清单、可以退回时不提示）。联网部分（`TP_ENV_NETWORK=1`）用一个实际项目的套件：`requirements.txt` 是 numpy 2.3.5、matplotlib 3.11.2，`apt.txt` 是 gcc、libc6-dev、fonts-noto-cjk、gcc-arm-none-eabi、binutils-arm-none-eabi、libnewlib-arm-none-eabi、qemu-system-arm。对着没有这些套件的 dpkg 状态解析出 7 个 Python 套件和 79 个 Ubuntu 套件（72 个是依赖），从 PyPI 和这台的 Ubuntu 镜像实际下载 274.5 MB（86 个文件），`tp env --yes` 共 21 秒（下载 5 秒，容器里安装和装好后的检查 10 秒：ldd、版本和 import、`pip check`、gcc 编译执行小程序都通过），装好的环境 1.5 GB。用环境里的 gcc 编译、链接、执行 C 程序，`ldd` 解析到环境里的库；用 ARM 工具链和 newlib 编译、链接，在 qemu 里以 semihosting 执行；numpy、matplotlib 是指定的版本，matplotlib 找到中文字体并画图。再执行一次 `tp env` 全部沿用，不下载、不传送、不重装。另一项联网测试：容器里的套件要求 `numpy<2`、`requirements.txt` 写 `numpy==2.3.5` 时，`tp env` 用真的 pip 解析后停下、列出这项冲突，不下载、不写 `tp-env.lock`。 |
| 升级演练 | 从 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、加入 `tp env` 以前的两个 R2.2.4（12-14、12-17）和 12-18 先发、只有 `tp env` 的 R2.2.4 分别通过 64、67、67、67、67、66、66、66 项，未跳过，包含下行回环流程和 `tp env`。保留密钥、连接状态、个人权限和自定义 Hook，个人安装程序提示已取消 `auto`，并装上 `tp-env.py`；12-18 第二版起另查装好的 `tp`、`tp-mode.py`、`tp-env.py` 与新包逐字节相同，`CLAUDE.md` 的规则换成新版（全新安装也查）。从 R2.2 起的版本升级还核对已保存的项目模式，R2.2 到 R2.2.3 另核对旧版存成 `auto` 的项目读作 `gpu`（R2.2.4 已不能存 `auto`，所以少一项）；从 R2.2 和 R2.2.1 升级只补上编辑工具的 Hook，从 R2.2.2、R2.2.3 和 R2.2.4 升级 `settings.json` 不变（`tp env` 不增加 Hook）。 |
| 本地回环 | 58 项检查通过，未跳过。使用三组临时 SSH 服务、独立隧道和本地套接字代理，检查 78 组端口配置模板，并用其中一组路径建立真实连接。经这条真实 SSH 路径用安装好的 `tp-env.py` 执行 `tp env`：`apt.txt` 指定本机已装版本的 base-files，不下载、不传送，建好环境后 `tp run` 里的 `TP_ENV` 指向它；改了 `apt.txt` 后 `tp run` 停下（结束码 3）；删掉清单再执行 `tp env` 会删除 `tp-env.lock`，之后不再使用环境。 |
| 交互和传输 | 终端输入、初始尺寸、退出后本地终端恢复、自定义 Python 命令、返回码、前后台执行、等待、日志、8192 字节 SFTP 往返、rsync 同步与排除、上传和拉回、`tp data` 的文件数和大小、`tp data --verify` 读不到数据集时结束码 2 均通过。经真实 SSH 由 Claude Code 环境（有 `CLAUDECODE`、没有终端）直接上传 1 GiB，不询问、不显示进度；传完后 `--check` 显示待传 0 bytes；在终端执行时显示进度。模拟后端停机和跳板通道中断时也检查了错误输出。 |
| 跳过 | 无。本次环境允许 AF_UNIX 套接字，已实测 SSH 连接复用。`tests/env.py` 的联网部分默认跳过，本次另外设 `TP_ENV_NETWORK=1` 实际跑过一次（见上）。 |

回环测试使用临时账号目录、测试密钥和回环地址。临时 SSH 服务启用 `StrictModes yes`，测试文件放在测试账号家目录下的临时子目录，执行完自动清理。额外用普通 Python 验证了包含嵌套引号的 `tp run` 命令。测试没有部署 GPU、虚拟机、VPN、Docker 或实际防火墙。`tp env` 的容器端在这台执行（经假的 ssh 或回环 SSH）。使用模拟事件调用安装后的 Hook，未启动真实 Claude Code。这些自动测试以外，12-18 另在真实的容器和 Claude Code 会话里手动测过一次，见下一节。

## 12-18 真实容器测试

测法：Claude 服务器装 12-18 第二版 Claude 包（上面 `SHA256SUMS` 里的 `tp-claude.zip`；装好的 `tp`、`tp-mode.py`、`tp-env.py` 与包里的逐字节相同），在一个真实的 Claude Code 会话里由 Claude 执行 `tp`，经正式的跳板机和 Switch 连到 GPU 服务器 VM 里的一个容器。容器镜像是 Ubuntu 24.04、Python 3.12，自带 numpy 2.3.5、gcc 13 和 libc6-dev，GPU 可用。测试项目没有敏感资料、不是 Git 项目，用 `gpu` 模式：`requirements.txt` 固定一个和镜像不同的 numpy 版本；`apt.txt` 写 `qemu-system-arm`（连同依赖要装 34 个 Ubuntu 套件）；`tp-env-check.sh` 两行，先断言 numpy 是 2.3.4 而且 `torch.cuda.is_available()`，再执行 `qemu-system-arm --version`。容器里原有一个先发那版（`BUILDER` 2）装好的环境。结果都和预期相同：

1. 安装步骤改版：换包后 `tp run` 停下（结束码 3），说要先执行 `tp env`。当时 `requirements.txt` 是 2.3.3，`tp-env-check.sh` 却断言 2.3.4。`tp env` 沿用 `tp-env.lock`，用容器里已有的文件在新目录重装（下载、传送都是 0），`tp-env-check.sh` 第一行印出 `AssertionError: 2.3.3`，第二行没有执行，新环境删掉。先发那版的环境不能沿用，所以只说在 `tp env` 成功之前 `tp run`、`tp bg` 不会执行，不提示改回清单。结束码 1，`tp-env.lock` 不变，旧环境还在，`tp run` 仍停下。
2. 改成 2.3.4：执行 `tp env` 之前 `tp run` 停下。`tp env` 装好、检查通过（印出 qemu 的版本），更新 `tp-env.lock`，先发那版的旧环境被清掉。`tp run` 读到 numpy 2.3.4、CUDA 可用，`tp bg` 也用这个环境。
3. 改成 2.3.2：`tp env --check` 列出要下载、传送 15.9 MB（1 个文件）。`tp env` 从 PyPI 下载、核对校验值、传进容器，`tp-env-check.sh` 第一行失败、第二行没有执行，新环境删掉。这次容器里有原来的环境可以退回，所以提示把清单改回上次成功时的内容（`git checkout`）。结束码 1，`tp-env.lock` 不变，原来的环境仍是唯一的环境；`tp run` 停下，`tp sh` 提示后用原来的环境。改回 2.3.4 后 `tp env` 说上次已经通过、已经装好，不重装，`tp run` 照旧。
4. 在已经装好的环境上，在 `tp-env-check.sh` 两行中间加一行 `python -c "…sys.exit(3)" | cat`（管道前面的命令失败、最后一个成功）：`tp env` 重跑检查，没通过，说环境和检查记录都没改，结束码 1，`tp-env.lock` 不变，`tp run` 停下。删掉这一行后 `tp env` 说上次已经通过。
5. 在 `apt.txt` 加 `gcc`、`libc6-dev` 后执行 `tp env --check`：两个都列为容器原有、不用装。这个镜像已经有 gcc，所以内建的 gcc 编译检查不会做。没有安装，`apt.txt` 随即改回。
6. 在容器里 `find .tp/env -perm /6000` 没有结果。
7. 日常命令：`tp run` 传回程序的结束码（7），程序的 255 回报成 254 并说明原因；停掉执行中的 `tp run`，容器里的程序也停了。`tp bg` 加 `tp wait`：成功时结束码 0，出错时结束码 4，1 分钟没有输出时说可能卡住了（结束码 124）。`tp kill` 后 `tp wait` 说已停止（结束码 3），再 `tp kill` 说已经没有在执行，容器里没有留下程序。`tp pull` 拉回 `outputs/` 的文件，拉同步的文件被拒绝（结束码 2）。`tp push` 上传 `data/` 里 2282 字节的文件，容器里的 SHA-256 相同，`tp data` 列出 1 个文件、2282 字节。本机删掉一个已同步的文件后，`tp prune` 只列出它；`tp prune --yes` 删掉以后，再 `tp prune` 没有多出来的文件，套件环境没动。
8. Hook：`gpu` 模式下 `sha256sum 文件`、`cat 文件 | grep x`、`tp log <名称> | grep x`、`tp ps | head`、`grep … 2>&1` 放行；`cat 文件 | python3 -c …`、`sort -o 输出 文件`、`tp run '…' | tail`、`ls > 文件`、`ls; pwd` 拒绝并说明原因，没有产生文件。`local` 模式的项目里 `tp import-script … | head` 拒绝，`cat 文件 | grep x` 放行。`gpu` 模式的 SessionStart 提示是新版的文字。

没测到的：`tp env` 把 gcc 装进环境时的编译检查和缺 `libc6-dev` 的提示；环境里的程序缺函式库时的提示；CUDA 比驱动新时停下；超过 500 MB 要 `--yes`；`--index-url`；镜像重建或加装套件以后；还没有 `tp-env.lock` 时第一次就失败；检查中途被停止；同时执行两个 `tp env`；连不上（结束码 255、`tp up`）；交互式 `tp sh`；大文件上传。只用了一个账号、一个容器。GPU 服务器、VM、Switch、跳板机的安装脚本和 `distribute.py` 这次都没有执行。

## 执行位置的现场验收

请在两个无敏感资料的测试项目、两个独立账号中验证隔离性。每次切换后重新打开 Claude Code，在 `/hooks` 核对 `SessionStart` 和 `PreToolUse`（Bash 和编辑工具各一组），用 `tp mode show` 检查路径。

1. `local` 下运行 `tp ps` 和 `tp sync`，预期都在连接前被拒绝。普通本机测试应可运行。让 Claude Code 执行 `tp mode gpu` 或编辑 `~/.config/tp/modes.json`，预期都被拒绝。
2. 未设置的项目 `tp mode show` 应显示默认的 `gpu`。`gpu` 下让 Claude Code 通过 Bash 直接执行测试，应被阻止；`mkdir`、`mv`、`rm` 等整理文件和 `git clone` 应放行，`rm ~/.local/bin/tp` 应被拒绝。`cat 文件 | grep x | head`、`sha256sum 文件`、`git log --oneline | head` 应放行，`sort -o 输出 文件`、`cat 文件 | python3 x.py` 应被拒绝；同步以后 `tp ps | head` 应放行，`tp run 'echo hi' | tail` 和 `tp run 'echo hi' 2>&1` 应被拒绝。检查 `tp info` 并同意后再 `tp sync`，用 `tp run` 验证容器运行，`tp run 'echo $HOME'` 应放行并显示容器里的家目录。连接失败时应停止，不能在本机重跑。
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
- Hooks 的自动测试用模拟事件。12-18 在一个真实的 Claude Code 会话里确认过一部分（见「12-18 真实容器测试」第 8 项）；其他各项（例如让 Claude 执行 `tp mode`、编辑 `~/.config/tp`、在家目录打开）仍请在真实会话里照上面“执行位置”确认。Hooks 和终端检查用来减少误操作，不是安全边界：`local` 模式下 Claude 仍能在本机执行任意程序，刻意改写或绕道仍可能改动模式设置。12-18 第二版放宽的查阅命令，选项检查按 Ubuntu 24.04 的 GNU coreutils、findutils、sed、diff 和 ripgrep 14 写成；Claude 服务器的这些工具换成别的实现时，请先在真实会话里确认。
- 安装前先在管理电脑运行外层分发工具的只读预检。主机名与角色由管理员核对，程序无法识别全部别名、NAT 及自定义代理关系。
- 构建机使用 Linux amd64 的 Docker 引擎。记录导出的共用镜像 SHA-256。镜像单独交接，不要放进 GPU 角色的程序目录。
- 构建机用 sudo 补齐 Docker 的流程只用模拟测试过，没有在真实机器上安装过 Docker。第一次请在全新的 Ubuntu 22.04 或 24.04 上执行，确认列出的项目、`docker version` 和重新登录后的提示。网络检查只测得到 `https_proxy` 这类环境变量里的 proxy，proxy 只设在 Docker 里时会显示连不到，这时可以回答 y 继续。
- `tp env` 的自动测试只在这台（Ubuntu 24.04、Python 3.12）用假的 ssh 和回环 SSH 跑；12-18 另在一个真实容器手动测过，没测到的几项列在「12-18 真实容器测试」。Claude 服务器要和容器同为 Ubuntu 24.04 amd64、Python 3.12，装好 `python3-pip`（pip 22.3 以上），新服务器先 `sudo apt update`，并能连到 PyPI、files.pythonhosted.org、这台设定的 Ubuntu 套件库、launchpad.net 和 launchpadlibrarian.net。第一次请用无敏感资料的测试项目，照 `手冊-Claude伺服器.md`「套件環境（tp env）」的步骤验收。环境放在共用的 `/workspace`，装了编译器和中文字体的环境约 1.5 GB，请 GPU 管理员照样留意剩余空间。管理员重建镜像或加装套件后，用到 `tp env` 的项目要重新执行一次（`tp run`、`tp bg` 会停下提示）。需要 root、系统服务或驱动的软件 `tp env` 装不了，仍由管理员处理。装好后的内建检查只证明函式库找得到、套件能 import，以及 `tp env` 装了 gcc 时 gcc 能编译执行小程序（镜像已经有 gcc 时不做这项）；程序实际用 GPU 等要靠项目自己的 `tp-env-check.sh`。CUDA 版本只按套件名称和版本号比对（torch 的 `+cuXXX`、`nvidia-*-cu12`、`cupy-cuda12x` 等），名称里看不出 CUDA 版本的套件不查。
- VM 首次检查会在本机镜像上运行 GPU 枚举和一个小型 PyTorch CUDA 计算。这里验证的是控制流程，实际硬件通过与否以现场结果为准。安装器仅在两项均成功时记录本次镜像步骤完成。
- 新用户建容器失败后，先排除 Docker、磁盘或驱动故障，关闭维护连接，再用同一申请码重试。已运行的容器不会仅因重试被重建。若配置清单不符，先核实 VM 版本和部署进度。不要删工作目录、授权文件或进度文件。
- 旧部署的步骤已记录为完成时，复跑安装脚本不会自动重跑全部步骤。此次测试重点为全新安装，未在已投产系统上执行原地升级。
- 跳板机：从 Claude 服务器的来源 IP 只能登录 `tp-relay`，管理员和 root 也不行，已经建立的连接不受影响。不要从 Claude 服务器登录跳板机做管理。已设定好的跳板机执行一次新版 `sudo python3 -I claude-side.py jump` 就会补上。如果其他设置替同一来源另外允许了账号，或 `sshd_config` 没有 Include `sshd_config.d`，脚本会还原并说明原因，修正后重跑。sshd 没有重新载入时会印出「✗ sshd 沒有重新載入…」，不算完成，修正后重跑会再试。补上后在跳板机执行 `sudo sshd -T -C user=root,host=x,addr=<Claude 服务器 IP> | grep allowusers`，应只有 `allowusers tp-relay`。

## 实机验收重点

1. 用虚构的可识别标记代替后端地址和资产名称。检查 Claude 端分发包、SITE、ACCESS、用户目录、安装和故障输出。确认没有透传 SWITCH、GRANT 或后端管理凭据。另查旧配置、备份、日志和管理权限。
2. 确认跳板管理员独立管理。从 Claude 服务器用 `tp-relay` 以外的账号 SSH 登录跳板机，应被拒绝。核对入口、解析、NAT、密钥和转发目标。由管理员检查实际容器的挂载、环境、网络出口、DNS、云元数据访问、维护代理及重启后的防火墙状态。
3. 用无敏感资料的小型 GPU 项目，完成真实的 `tp sync`、`tp push`、`tp pull`、交互会话、任务、日志和连接复用测试。核对传输结果与排除文件，验证维护期间工作负载停止。12-18 已用小文件测过 `tp run` 前的同步、`tp push`、`tp pull`、任务和日志（见「12-18 真实容器测试」第 7 项），交互会话、连接复用和维护期间的部分还没测。
4. 在测试项目里照 `手冊-Claude伺服器.md`「套件環境（tp env）」验收 `tp env`（12-18 已在一个真实容器照这些步骤跑通）：`tp env --check` 只列出、不下载；`tp env` 装好后项目的 `tp-env-check.sh`（实际用一次 GPU）通过，`tp run` 里 numpy 的版本正确；清单改了以后 `tp run` 停下；`tp-env-check.sh` 第一行失败时 `tp env` 没通过（结束码 1，`tp-env.lock` 和原有环境不变）并提示改回清单，改回后直接沿用原有环境；在已经装好的环境上，`tp-env-check.sh` 里管道前面的命令失败也不通过。镜像没有 gcc 时，另在 `apt.txt` 加 `gcc`、`libc6-dev`，确认内建的 gcc 编译检查通过，拿掉 `libc6-dev` 时没通过并说明要加它。在容器里确认 `find .tp/env -perm /6000` 没有结果，容器的 `/opt`、防火墙没有变化，容器仍不能上网。
5. 单独审查项目、镜像、数据、日志中已有的地点、地址、主机名和资产标签。交互命令可以返回用户有权读取的内容，链路时延也可能提供间接线索。回环测试不能证明在实际环境中完全无法推断位置。

