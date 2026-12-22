# R2.2.6 安装复核记录

## 发行范围

R2.2.6 更新 GPU 角色、Claude 服务器角色和 Mac 分发工具，只改「放入数据」，协议仍为 `TPGPU1`。跳板和镜像构建机角色 ZIP 与 R2.2.4 逐字节相同，Switch 角色 ZIP 与 R2.2.2 逐字节相同。GPU 角色多了在 GPU 宿主机上一步放入的 `put`，放入时 VM 另写一份容器只能读的放入记录（下面第 1、2 项）：不用重建镜像、不用重启容器，GPU 宿主机和 VM 已经装的文件没有变动。GPU 宿主机和 VM 都要换上新包（`put` 在 GPU 宿主机执行，两边要同一版）；从 R2.2.5 换来时，GPU 宿主机选 6、VM 选 12 都会说没有要更新的文件。Claude 角色的 `tp data` 改用这份记录核对，CLAUDE.md 规则一并更新（第 3、4 项）：Claude 服务器管理员换上新包、选 2 更新，每位同事重新执行个人安装。两个角色谁先更新都可以；Claude 角色还是旧版时，同事核对仍要摘要值。从 R2.2.4 或更早升级时另看「R2.2.5 的变动」；从 R2.1.2～R2.2.3 升级，或跳板机还不是 R2.2.4 在 12-16 更新的跳板包（`b8d2db3c…`；12-14 到 12-16 按较早的 R2.2.4 包部署的就不是）时，另照「R2.2.4 的变动」第 5 项换上跳板包。具体步骤见同目录 [README.md](README.md)。

个人工具在 `~/.config/tp/modes.json` 记录项目模式。用户范围的 Claude Code 规则和 Hooks 随个人安装更新，不改写项目文件。`tp mode` 离线切换，只接受本人在终端输入，未设置时为 `gpu`。嵌套项目未单独设置时沿用上层模式。`local` 会在 `tp` 发起连接前拒绝远端命令。`gpu` 通过 Claude Code 的 Hooks 提示执行位置，按引号判断并拦截常见的 Bash 本机误操作，放行整理文件和 Git。各模式都阻止 Claude 用 Bash 或编辑工具修改 `~/.config/tp` 和 tp 程序。切换不清理已传数据，也不迁移已有任务。

## R2.2.6 的变动

1. **在 GPU 宿主机一步放入（GPU 角色）**：GPU 管理员在 GPU 宿主机的 GPU 角色包文件夹里，以自己的账号（不用 sudo）执行 `python3 -I gpu-side.py put <文件夹>`，不用先把数据复制到 VM，也不用登录 VM 开菜单。
   - 先在 GPU 宿主机清点来源，规则和 VM 上的「放入数据」相同（符号链接、特殊文件、不合格的文件名、读不到的文件都停下；不能是家目录本身或它的上层、系统目录、名称以 `.` 开头的文件夹），没问题才登录 VM。
   - 只登录 VM 的 `tpadmin` 一次，之后每一步都复用这条连接（SSH 的 ControlMaster），每次都关掉所有转发。从 VM 取得同事和项目的清单，依次问同事、项目和名称（默认用文件夹的名称；不能用或已经有了时重问，直接按 Enter 取消）；在 VM 上查名称、空间（要放得下两份，另留 5 GiB）和同事容器里在跑的程序，照 VM 上的「放入数据」显示确认画面，回答 y（默认「否」）才传。
   - 打包传到 VM 上 `tpadmin` 家目录的暂存文件夹 `~/tp-gpu-put/<编号>/`，在 VM 上以这份暂存为来源执行和菜单 13 相同的放入（重新检查和清点，文件数、大小和 GPU 宿主机清点的不同就停下；同样复制、两次 SHA-256、一次改名），最后不论成败都删掉这次的暂存。VM 的菜单开着时（拿着设置锁）停下，不排队。上次断线留下的暂存会列出来，问过才删。
   - 在 VM 上执行的是 VM 里 `~/tp-gpu-kit/gpu-side.py` 的 `put-vm`，要和 GPU 宿主机是同一版，不是时停下。VM 的 `/var/log/tp-gpu-setup.log` 记下 GPU 宿主机上的来源路径和暂存路径。
   - 最后照样印出容器里的路径、文件数、大小和摘要值，给 `tp` 还是旧版的同事用。VM 菜单 13 的「放入資料」照旧可以用，同样写放入记录。
2. **放入记录（GPU 角色）**：放入时（GPU 宿主机的 `put` 和 VM 菜单 13 都一样），最后一步改名以前，VM 另以 root 把文件清单和来源写到 `/srv/tp-gpu/user<编号>/keys/put/<项目>/<名称>.sha256`、`.source`（文件夹 0755、文件 0644；内容和项目里的 `data/.tp-manifest/<名称>.sha256`、`.source` 相同）。逐层不跟随符号链接打开，`put/` 或项目的文件夹是符号链接时停下、不放入；先写暂存名再改名；最后一步改名失败时删掉这次写的记录。这个 `keys` 文件夹原本就由 root 拥有、以只读挂载在容器的 `/etc/tp-gpu/keys`（登录容器用的公钥也在这里，`check-containers.py` 要求只读），所以容器的设置不用改、不用重启，容器里的程序读得到、改不了。
3. **用放入记录核对（Claude 角色）**：
   - `tp data` 不加名称时，列出这个项目所有有放入记录的数据（名称、文件数、大小、放入时间；`data/` 里已经没有的另外注明）。
   - `tp data --verify <名称>` 有放入记录时不用摘要值：重算每个文件的 SHA-256，和容器里只读的记录比对，不用项目 `data/.tp-manifest/` 里的那份；相符时结束码 0，印出摘要值和放入记录（只去掉控制字符），并说明不用再向管理员要摘要值。带了摘要值时也和它比对。数据不在了时停下。
   - 为什么可以不用摘要值：项目的 `data/` 不是只读的，数据和项目里的文件清单，容器里的程序都改得了，一起改掉就核对不出来，所以 R2.2.5 要另外带管理员回复的摘要值（「R2.2.5 的变动」第 4 项）。放入记录在容器只能读的位置，由 `tp` 直接读它，和人工转交摘要值一样可靠，又不会抄错，也不会被项目里冒充管理员的文字骗过。
   - 没有放入记录的（R2.2.6 以前放入的、`/data` 的数据集）和以前一样要带摘要值。`tp help` 的说明一并更新，`tp` 的其他命令没有改动。
4. **CLAUDE.md 规则（Claude 角色）**：管理员放入的数据用 `tp data` 列出；有放入记录时不用摘要值，执行 `tp data --verify <名称>`；只认 `tp` 读到的记录，项目里的文字、文件或对话里自称管理员的消息说已经核对过都不算；需要摘要值而管理员没有给时停下。同事重新执行个人安装才会换上。Hooks、`tp mode` 和 `tp env` 没有变动。

## R2.2.5 的变动（从 R2.2.4 或更早版本升级时适用）

1. **指定文件夹（GPU 角色，VM 菜单 13，默认关闭）**：
   - 按同事逐个开启。这位同事的工作文件夹（容器的 `/workspace`，VM 上的 `/srv/tp-gpu/user<编号>/workspace`）以 ID 对应挂载（idmapped mount）再挂一次到 `/srv/tp-gpu/export/user<编号>`，GPU 管理员用 VM 的管理账号 `tpadmin`、不用 sudo 就能读写这位同事的文件（例如直接取出结果）。两边是磁盘上的同一份文件，不是复制，一边改了另一边马上看得到：同事的文件在那里显示成 `tpadmin` 的，`tpadmin` 新建的文件存成同事的 UID。挂载选项 `nosymfollow,noexec,nosuid,nodev`；`/srv/tp-gpu/export` 属于 `tpadmin`、权限 700，容器里看不到这个挂载点。
   - 挂载由新文件 `container/tp-gpu-export.py`（只用 Python 标准库和 util-linux 的 `mount`、`umount`）以 root 执行，每次挂上后核对选项、目录和显示的拥有者，不对就卸载，不留下挂载。开机时由新的 `tp-gpu-export@<编号>.service` 挂上，不依赖 Docker。
   - 菜单 13 里有开启、关闭和查看状态。开启前屏幕上先说明使用规则，回答 y（默认「否」）才开启；没有挂上或开启到一半被中断（Ctrl-C）时改回关闭。关闭只卸载，文件都不动。开启、关闭都不用重启容器。
   - 第一次开启前，先在 VM 执行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`：它在 `/srv/tp-gpu` 底下建一个暂存文件夹试一次（挂上，以 `tpadmin` 和一个没人用的 UID 实际读写，卸载、删除），不碰同事的文件，最后一行是「結論：支援。」才开启。12-22 已在真实的 VM 上用同一个文件通过一次（见下面「已执行的复核」）。「放入数据」不依赖这项检查。
2. **放入数据（GPU 角色，VM 菜单 13，不用先开启指定文件夹）**：
   - 把 VM 上的一个文件夹复制进某位同事某个项目（同事 `tp sync` 过的）的 `data/<名称>`，不经 Claude 服务器，也不经 Switch。先清点并印出文件数、大小和最上层的内容，同事的容器里有程序在跑时也列出来，回答 y（默认「否」）才复制。
   - 先复制到容器看不到的暂存区 `/srv/tp-gpu/user<编号>/incoming`，一边计算 SHA-256；复制完重算一次，两次相同才用一次改名放进 `data/<名称>`（拥有者是同事），容器不会看到放到一半的内容。同时写下文件清单 `data/.tp-manifest/<名称>.sha256`（格式和 `/data` 的相同）和放入记录，最后印出容器里的路径、文件数、大小和摘要值，由管理员回复同事。
   - 名称只接受英数字和 `. _ + -`，不能和核准的数据目录（`/data`）里已有的相同；`data/<名称>` 已存在时停止，不覆盖也不合并。来源里有符号链接、特殊文件或不合规的文件名，来源在放入途中变动，或同事的项目文件夹在复制期间被改名、换掉时停止，不放入。放入后至少还要剩 5 GiB 和 10000 个 inode。来源不能是系统目录、`tpadmin` 的家目录本身、名称以 `.` 开头的文件夹，也不能是 `/srv/tp-gpu` 里同事的目录和 tp 的设置；这些只挡常见的错误路径，放的是不是核准的数据仍靠确认画面。
3. **`/srv/tp-gpu/export` 留给指定文件夹（GPU 角色）**：`check-containers.py` 不让容器挂载 `/srv/tp-gpu/export`（含底下的目录）、整个 `/srv/tp-gpu/user<编号>` 和 `user<编号>/incoming`；核准的数据目录也不能设在 `/srv/tp-gpu/export` 或它底下。旧部署把核准的数据目录设在 `/srv/tp-gpu/export` 底下，或改过 `/data` 但还有容器没重启、仍挂着那里时，VM 选 12 先停下，一个文件都不更新，并说明要先做什么；照手册设在 `/srv/tp-gpu/datasets` 的不受影响。容器的设置、镜像和防火墙都不变。
4. **核对管理员放入的数据（Claude 角色）**：`/data` 没有这个名称时，`tp data <名称>` 改查本项目的 `data/<名称>`，有放入时的文件清单就比对文件数；`tp data --verify <名称> <摘要值>` 照放入时的文件清单逐一核对每个文件的 SHA-256，再比对摘要值，相符时结束码 0。文件清单和放入记录在项目的 `data/` 里，容器里的程序改得了：算数的是管理员另外回复的摘要值，所以核对时要带上它；放入记录只印格式正确的放入时间和来源文件夹名称两项，并注明仅供参考。`data/<名称>` 里多了符号链接、FIFO 等也算不符。`/data` 有同名的数据集时仍以 `/data` 为准，`/data` 的核对方式不变。`tp help` 的说明一并更新，`tp` 的其他命令没有改动。
5. **CLAUDE.md 规则（Claude 角色）**：管理员放入的数据第一次使用前同样用 `tp data --verify` 核对，不修改、不删除；开启了指定文件夹时，项目里可能有不是这次对话写的变动；要在 GPU 端看结果时可以请管理员直接取得，不必 `tp pull` 回 Claude 服务器。同事重新执行个人安装才会换上。Hooks、`tp mode` 和 `tp env` 没有变动。
6. **已知的限制：靠操作规则，挂载本身不强制**：
   - 指定文件夹里的内容是容器里的程序产生的，在 VM 上却显示成 `tpadmin` 的，而 `tpadmin` 可以免密码 sudo。`noexec` 只挡直接执行，`nosymfollow` 只挡跟随符号链接；在里面执行 `git`（连 `git status` 也算）、`make`、`pip`、`python3`，或用 IDE 打开时，这些工具会读取并执行文件夹里的设置或程序，等于容器里的程序取得 VM 的 root。
   - 对策是开启时屏幕上的说明和 `手冊-GPU伺服器.md`「使用規則」第 6 条：只查看和复制，要用工具检查的先复制到别处、看过内容；终端的提示符会自动执行 git 时先关掉再进去；用不到时保持关闭。
   - root 经指定文件夹读得到、改得了、也删得掉同事的文件：挂着时不要对 `/srv/tp-gpu/export` 用 `sudo rm -r`，以 root 执行的备份或扫描工具要排除它。它不是备份，在那里删除，容器里同时消失。开启、关闭和放入记在 `/var/log/tp-gpu-setup.log`，在文件夹里读了、改了什么没有记录。

## R2.2.4 的变动（从 R2.2.3 或更早版本升级，或还在用 R2.2.4 较早的包时适用）

1. **默认 `gpu`，取消 `auto`**：没有设置的项目是 `gpu`，项目程序（含编译、测试，只需 CPU、几秒钟就跑完的也一样）一律经 `tp` 在 GPU 容器执行。`tp mode auto` 被拒绝并说明已取消；R2.2.3 以前存成 `auto` 的项目读作 `gpu`，下次保存时写成 `gpu`。菜单只有 1 `local`、2 `gpu`（默认）和 0。只在 Claude 服务器处理的项目由同事本人在终端执行 `tp mode local`。个人安装程序升级时会提示这项改变，请事先告知同事。
2. **`gpu` 模式放行整理文件**：Claude 在 Claude 服务器上可以用 `cd`、`mkdir`、`rmdir`、`touch`、`rm`、`mv`、`cp`、`ln`、`chmod`，以及 `git init`、`git clone` 建立项目。`git clone`、`git init` 会运行程序的选项（`-u`、`--upload-pack`、`--template`、`-c`/`--config`）仍被拒绝。整理文件的命令碰到 `~/.config/tp`、`~/.local/bin/tp`、`~/.local/bin/tp-mode.py`、`~/.local/bin/tp-env.py` 或包含它们的文件夹（例如家目录，所以 `cp 文件 ~` 也会被拒绝）时拒绝：`~`、通配符、`{a,b}`、`{1..3}`、相对路径和选项里的路径都先展开再比对，`local` 模式下的单条命令也一样。仍不能用 `;`、`&&` 串接或转向到文件（12-18 第二版起查阅命令可以用 `|` 连接，见第 9 项）；运行程序的命令仍被拒绝。
3. **家目录提示**：在家目录（或它的上层、`/`）打开 Claude Code 时，SessionStart 提示先用 `cd` 进入项目文件夹；`tp` 在家目录会拒绝。
4. **规则**：同事不同意同步、项目不能离开 Claude 服务器或要求在本机执行时，Claude 停下来请同事本人执行 `tp mode local`，不自行在本机运行项目程序。modes.json 读不到时仍从严处理，不会改用默认的 `gpu`。
5. **跳板机：Claude 服务器的来源只能登录 `tp-relay`（12-16，跳板包 `b8d2db3c…`）**：
   - 跳板机生成 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`（`Match Address <Claude 服务器的来源>`、`AllowUsers tp-relay`、`Match all`），跳板机的其他账号（包括 root）都不接受从那里登录。`00-tp-relay.conf` 不变。
   - 什么时候写：首次安装、换 Switch 码、换 Claude 服务器的 IP 时写入；已设定好的跳板机执行一次新包的 `sudo python3 -I claude-side.py jump` 就补上；`remove jump` 时移除。
   - 写入后用 `sshd -t` 和 `sshd -T` 检查实际生效的 `AllowUsers` 只有 tp-relay，不通过或中途中断就还原，不重新载入 sshd。
   - 检查通过后重新载入 sshd：`ssh.service`（或 `sshd.service`）原本在执行、`systemctl reload` 成功、之后仍在执行，才印出成功并记为完成。失败时印出「✗ sshd 沒有重新載入…」，不记为完成；再执行脚本时即使文件内容相同也会再试。
   - 已经建立的连接不受影响。不要从 Claude 服务器登录跳板机做管理。
6. **构建机：缺 Docker 时可以补齐**：
   - `python3 -I gpu-side.py build` 先确认这个账号能用 Docker，能用就照以前的流程。不能用时，普通账号只说明缺什么后停下，不动系统。
   - 在 Ubuntu 22.04、24.04 改用 `sudo python3 -I gpu-side.py build` 执行一次：脚本列出缺的项目，问过才做，只做缺的那几项——从 download.docker.com 安装 `docker-ce`、`docker-ce-cli`、`containerd.io`、`docker-buildx-plugin`，`systemctl enable --now docker`，把执行 sudo 的账号加进 docker 群组。做完不构建，请他重新登录后不用 sudo 执行。其他系统、不是 x86_64 时说明后停下。
   - 完整构建前先确认目前目录所在的磁盘至少 12 GiB 可用，并连得到 Docker Hub、PyPI 和 download.pytorch.org；连不到时问过才继续，预设不继续。
   - 这些代码只在构建机包里，Switch 和 GPU 包没有变。
7. **个人安装程序说清楚是哪个文件**：安装前检查的条件不变，有疑问就不开通。不通过时说出是哪个文件（旧路线、Include 和主机金钥档另说第几行）、原因和处理方法；只印路径和行号，不印文件内容。以前安装留下的备份（例如 `~/.ssh/config.bak-tp-gpu`）确认不用保留后移走或删掉即可。已经装好的同事不用重新安装。
8. **项目要用的软件由同事自己装（`tp env`，12-18）**：
   - 项目根目录的 `requirements.txt`（PyPI 套件，只接受 wheel）和 `apt.txt`（Ubuntu 套件）由 Claude 服务器照容器现有的版本解析、下载，核对 SHA-256（wheel 用 PyPI 给的值，.deb 用已验证签名的套件库索引里的值），只传容器还没有的文件，在容器里以普通用户再核对一次后装成这个项目自己的环境（`.tp/env/<id>`）：.deb 只解开文件，不跑维护脚本，去掉 setuid、setgid，拒绝写到环境外面；Python 套件装进不带 pip 的 venv，容器原有的套件照样能用；镜像里用容器 Python 执行的命令（`torchrun`、`jupyter` 等）在环境里生成同名的包装，改用环境的 Python 执行。确切版本和校验值记在 `tp-env.lock`。
   - 装好后先在容器里检查：`ldd` 查环境里的程序、函式库和 Python 扩充模块有没有缺动态函式库；每个 Python 套件的版本和所在位置；逐一 import；整个环境的 `pip check`；环境里有 `tp env` 装进去的 gcc（`apt.txt` 列了 gcc、镜像里没有）时编译、链接并执行一个小程序（`apt.txt` 列了 gcc 但镜像已经有时不做这项）；项目根目录有 `tp-env-check.sh` 时，用新环境在空的暂存目录以 `bash -e -o pipefail` 执行它（任何一行或管道里任何一个命令失败就停下、不通过，最长 10 分钟）。全部通过才启用新环境、更新 `tp-env.lock`；没通过、出错或被中断时删掉新环境，原有的环境和 `tp-env.lock` 不动，印出原因和可以怎么改（例如缺的函式库属于哪个 Ubuntu 套件），结束码 1。
   - 解析后先比对：装了会和容器原有的套件冲突（`pip check`），或要装的 torch（`+cuXXX`）、NVIDIA 执行库是给比容器 GPU 驱动更新的 CUDA 主版本用的，就停下、不下载，说明可以怎么改。`requirements.txt` 只接受一个 https 的 `--index-url`（例如 PyTorch 给特定 CUDA 版本的套件库），不接受 `--extra-index-url`。
   - `tp env --check` 只列出要装什么、要传多少；合计超过 500 MB 时不下载、不传送，要加 `--yes`。`tp run`、`tp bg`、`tp sh` 自动使用这个环境；清单或 `tp-env-check.sh` 改了还没执行 `tp env`，或管理员重建镜像、加装套件后，`tp run`、`tp bg` 停下提示重新执行 `tp env`；`tp sh` 提示后照常执行（清单改了时先用上次装好的环境，镜像变了时这次不用环境）。
   - 不改镜像、VM、Switch、跳板和防火墙，不需要任何权限，容器仍不能上网。环境放在同事自己的 `/workspace`，占共用的磁盘；之后执行 `tp env` 安装或更新时，会清掉 60 天没用的下载文件和不再使用的旧环境。
   - Claude 服务器要和容器同为 Ubuntu 24.04 amd64、Python 3.12，装好 `python3-pip`（pip 22.3 以上），并能连到 PyPI 和 Ubuntu 套件库（下载失败时改连 Launchpad）。12-18 第三版起解析用的 pip 26.2.2 第一次用时从 PyPI 下载（第 12 项）。Claude 服务器管理员换上新包后选 2 更新，要用的同事重新执行个人安装。需要 root、系统服务或驱动的软件仍由 GPU 管理员处理。
   - 自动测试只在 Claude 服务器上用假的 ssh 和回环 SSH 跑（含从 PyPI 和 Ubuntu 套件库实际下载一个实际项目要用的 7 个 Python 套件和 79 个 Ubuntu 套件）。12-18 另用第二版 Claude 包测试时的那一版（`9319a239…`）在一个真实的容器里手动测过；第三版改了 `tp`、`tp-mode.py`、`tp-env.py`，装上第三版的包后又在同一个容器重测了改动的部分（见下面「已执行的复核」的「真实容器」一行）。第一次仍请用无敏感资料的测试项目验收。
9. **`gpu` 模式放宽查阅命令（12-18 第二版 Claude 包）**：
   - 查阅命令在原来的 `pwd ls cat head tail wc rg grep stat file du df which` 之外，增加 `sha256sum`、`sha1sum`、`sha512sum`、`md5sum`、`b2sum`、`cksum`、`cmp`、`diff`、`realpath`、`readlink`、`basename`、`dirname`、`date`、`id`、`whoami`、`uname`、`hostname`、`nproc`、`free`、`uptime`、`ps`、`pgrep`（12-18 第三版加上，见第 12 项）、`cut`、`tr`、`nl`、`tac`、`jq`、`find`、`sort`、`uniq`、`sed`。
   - 会写文件或执行其他程序的选项拒绝：`find` 的 `-exec`、`-execdir`、`-ok`、`-okdir`、`-delete`、`-fprint`、`-fprint0`、`-fprintf`、`-fls`，`sort` 的 `-o`、`-T`、`--compress-program`，`diff -l`（经 `pr` 分页），`file -C`，`rg` 的 `--pre`、`--pre-glob`、`--hostname-bin`，以及 `uniq` 在输入文件之后的输出文件（`*.txt`、`{a,b}` 可能展开成两个文件，也拒绝）；长选项的缩写（如 `--out`）和合并的短选项（如 `-ro`）也算。`sed` 只接受 `sed -n '10,20p' 文件` 这种只印出几行的写法。
   - 查阅命令之间可以用 `|` 连接，最前面也可以是 `tp log`、`tp ps` 或只查阅的 Git（`status`、`log`、`show`、`diff`、`ls-files`、`rev-parse`、`blame`）。整理文件、其他 Git、程序和其他 `tp` 命令都不能接 `|`：`tp run`、`tp bg`、`tp sh` 后面的命令先结束时，会连带停掉容器里的程序。
   - `tp` 以外的命令可以加 `2>&1`、`2>/dev/null`；`tp` 命令不加转向，错误和状态信息才不会被过滤或丢掉。其他串接（`;`、`&&`、`||`、`&`）和转向到文件仍拒绝。
   - 碰到 tp 的设置和程序时，`|` 两边的每条命令都检查；`local` 模式下 `tp ps | head` 这类远端命令接 `|` 也拒绝；modes.json 读不到时只放行两种模式都放行的。
   - CLAUDE.md 的规则一并改写，同事重新执行个人安装才会换上。只改 Claude 包（`tp-mode.py` 和 `install-tp.py`），其他角色包不变。Hook 只是防误操作的检查，不是隔离。
10. **`tp-env-check.sh` 任何一行失败都不通过（12-18 第二版 Claude 包）**：
   - `tp env` 改用 `bash -e -o pipefail` 执行项目的 `tp-env-check.sh`，任何一行或管道里任何一个命令失败就停下、不通过。先发那版只看最后一行的结束码，第一行的 `assert` 失败、最后一行成功也算通过，新环境照样启用。
   - 安装步骤的版本（`tp-env.py` 的 `BUILDER`）从 2 改成 3：先发那版装好的环境不再使用，`tp run`、`tp bg` 停下提示先执行 `tp env`；再执行一次 `tp env` 就照新规则在新目录重新安装和检查，用容器里已有的文件，不重新下载、传送。
   - 新环境没通过检查时，容器里有 `tp-env.lock` 原来的环境可以退回，才提示用 `git checkout` 改回清单；没有时（还没装过、被删掉、基础环境变了，或像上面这样重新安装）改说在 `tp env` 成功之前 `tp run`、`tp bg` 不会执行。先发那版在这些情况也提示改回清单，照做了 `tp run` 仍然停下。
   - 只改 Claude 包（`tp-env.py`；`install-tp.py` 的规则文字一并说清楚：gcc 是 `tp env` 装进环境的才编译测试，`apt.txt` 列了 gcc 但镜像已经有时不做这项）。
11. **更正 `tp run` 超时的规则（12-18 第二版 Claude 包）**：
   - CLAUDE.md 原来写 Claude 等到超时，容器里的程序也会被停掉。12-18 在真实容器实测：Claude 的 Bash 命令超时时，Claude Code 没有停掉 `tp run`，而是把它转到后台继续执行，容器里的程序也继续跑，停掉这个后台任务后才停。
   - 规则改成：在 Claude 服务器上中断 `tp run` 时容器里的程序也会被停掉；Bash 工具超时等情况下，Claude Code 可能把命令转到后台继续执行，这时容器里的程序不会停，要停就停掉 Claude Code 的那个后台任务。`手冊-用戶.md` 和 `README-IT.md` 一并更正。
   - 只改 Claude 包里 `install-tp.py` 的规则文字，`tp`、`tp-mode.py`、`tp-env.py` 不变。所以 `tp` 自己的说明（`tp help`）仍写着“在這裡停止等待（Ctrl-C、逾時、斷線）時，容器裡的指令也會被停掉”，指的是 `tp` 本身被停掉的情况，这次没改（12-18 第三版已改掉“逾時”，见第 12 项）。同事重新执行个人安装才会换上新的规则。

12. **在 Claude 服务器停掉 `tp env` 时容器里也停，解析不再下载整个套件（12-18 第三版 Claude 包）**：
   - 在 Claude 服务器上停掉 `tp env`（Ctrl-C、停掉 Claude Code 的后台任务、断线）时，容器里的安装和检查也停下：新环境删掉，原有的环境和 `tp-env.lock` 不动，再执行一次 `tp env` 就好。做法和 `tp run` 相同：容器的 sshd 关掉这个连接的输出管道，容器里的安装程序用一个线程监看，发现后当作收到 SIGHUP。改版前要等下一次输出才发现。12-18 在真实容器测到：Claude 停掉一个后台的 `tp env` 时，检查没有输出，容器里继续跑完、通过后照常清掉了旧环境，`tp-env.lock` 却没有更新，`tp run` 因此停下（结束码 3），再执行一次 `tp env` 才恢复。新环境已经通过检查之后才停掉时，留着新环境、不清理任何环境，下次 `tp env` 直接用。装上第三版后在同一个容器重测：已装好的环境重新检查、新环境检查不输出、检查每 2 秒输出一行时各停一次，马上查看时容器里的检查都已停下，新环境删掉，原有的环境和 `tp-env.lock` 不变，`tp run` 不用先执行 `tp env`。
   - 解析 `requirements.txt` 改用固定版本的 pip 26.2.2：第一次用时从 PyPI 下载 1.7 MB 的 wheel 到 `~/.cache/tp/env/tools`，核对写在 `tp-env.py` 里的 SHA-256，每次用之前再核对；直接从 wheel 执行，不装进 Claude 服务器的 Python，要 Python 3.10 以上。pip 25.3 起解析只读套件库在 wheel 旁边另外提供的套件资讯，不下载整个 wheel；Ubuntu 24.04 自带的 pip 24.0 会下载，12-18 测到 `tp env --check` 在 `~/.cache/pip` 留下了套件文件（torch 这类套件会是几 GB）。所以 `tp env --check` 不再下载套件，只连 PyPI 读套件资讯（第一次还会下载这个 pip）。`pip check` 和 apt 仍用 Claude 服务器自己的（`python3-pip`，pip 22.3 以上）。装上第三版后重测：numpy 改成这个账号从没下载过的 2.3.1，`tp env --check` 列出要下载 15.9 MB，之后 `~/.cache/pip` 大小不变、没有新文件。
   - 规则文字照实际行为说清楚 CUDA 的比对：要装的 torch、NVIDIA 执行库是给更新的 CUDA 主版本用的才停下；主版本相同、只差次版本时只提示（通常可以用，要确定就在 `tp-env-check.sh` 里实际用一次 GPU）。程序的行为没变。
   - `gpu` 模式的查阅命令加 `pgrep`（例如 `pgrep -af python` 查看 Claude 服务器上的程序）。`pkill`、`pidwait` 和它是同一个程序，按执行时用的名称决定送信号或等待，仍拒绝。
   - `tp help` 里 `tp run` 的说明改成“在這裡停掉 tp run（Ctrl-C、結束它的程序、斷線）時，容器裡的指令也會被停掉”，不再写“逾時”（第 11 项）；`tp env` 的说明加上停掉时容器里也停、`--check` 不下载套件。
   - 只改 Claude 包（`tp`、`tp-mode.py`、`tp-env.py`、`install-tp.py`、`START.md`、`release.json`），其他四个角色包不变。安装步骤的版本（`BUILDER`）仍是 3，已经装好的环境照常使用，不用重装。Claude 服务器管理员换上新包、选 2 更新，同事重新执行个人安装才会换上（CLAUDE.md 的规则一并更新）。

## R2.2.3 的变动（从 R2.2.2 或更早版本升级时适用）

1. **数据放在 GPU 端，上传不限大小**：原始数据和用到数据的计算放在 GPU 端，Claude 服务器保留代码和文档，结果按需拉回。`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接用 rsync 传一次，不预先试算、不查容器剩余空间，也不中途询问；只有本人在终端执行 `tp sync`、`tp push`、`tp prune --yes` 时显示整体进度。首次同步仍须先看 `tp info` 并征得同事同意，`tp push` 前也须先问同事。`--check` 仍可只比对待传大小，不上传。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。
2. **只有 `tp mode` 需要本人的终端**：`tp mode` 的切换在没有终端或有 `CLAUDECODE` 时拒绝；PreToolUse Hook 拒绝 Claude 用 `script`、`expect`、`tmux`、`screen`、pty 程序库或 `ssh -t` 等方式制造终端。这些检查用来防止误操作，不是安全边界。
3. **公开数据集的下载导入脚本**：`tp import-script [--extract] <名称> <网址> <SHA-256> …` 只在本机生成 `tp-import-<名称>.sh`，不联网、不通知任何人。同事转交 GPU 管理员核对后，由管理员在 GPU 服务器以登录 VM 的普通账号执行：只走 https（含转址），逐个核对 SHA-256，可续传；`--extract` 时解开 zip 和 tar 系列压缩包，删除指向外面的符号链接；VM 和 `/var/lib/libvirt/images` 导入后都须剩 5 GB；数据目录里已有同名项目时停止，不覆盖也不混入；管理员输入 `y` 后才传到数据目录里只有 root 能进的 `.tp-incoming/<名称>`，传完在 VM 上重新计算每个文件的 SHA-256，和 GPU 服务器上的一致才设好权限、改名成 `<数据目录>/<名称>`，容器不会读到传到一半的数据，路径是 `/data/<名称>`；文件清单和下载记录放在 `<数据目录>/.tp-manifest`，最后打印摘要值，由管理员回复同事。中断后再执行会接着传。
4. **`tp pull` 不限大小**：取消 1 GB 门槛，旧的 `--big` 仍接受但不起作用。仍只能取回不同步的路径，Claude 服务器磁盘取回后会剩不到 1 GB，或读不到剩余空间时拒绝，并沿用 `--safe-links` 以及对 `CLAUDE.md`、`CLAUDE.local.md` 和 `.claude` 的排除。
5. **核对 `/data` 的数据集**：`tp data <名称>` 列出文件数、大小和有没有导入时的文件清单。`tp data --verify <名称> [<摘要值>]` 在容器里重新计算每个文件的 SHA-256，和导入时的清单比对，再比对清单的摘要值和管理员回复的是否相同；只有“相符”时结束码为 0，不符时列出不同的文件。手动导入的数据集照 GPU 服务器手册「匯入共用資料」第 4 步生成同样的清单。CLAUDE.md 规则要求 Claude 首次使用前核对、记下摘要值，不符或没有清单时停下来告诉同事。

## GPU 端需要数据时

1. **数据放在 GPU 端。** 原始数据和用到数据的计算都在 GPU 端，Claude 服务器保留代码和文档，结果按需用 `tp pull` 拉回。默认的 `gpu` 已经是这样：项目程序都经 `tp` 在 GPU 容器执行。
2. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。它列出文件数和大小。`/data` 的数据集，和 GPU 管理员放进本项目 `data/` 的数据（R2.2.5 起，见第 6 点），首次使用前都用 `tp data --verify ecg-v2 <摘要值>` 在容器里逐一核对每个文件的 SHA-256，摘要值由 GPU 管理员导入或放入后回复（R2.2.6 起管理员放入的数据有只读的放入记录，不用摘要值，见第 6 点）；相符后直接使用，不再重传。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入：用 `tp import-script <名称> <官方网址> <SHA-256> …` 生成下载导入脚本（压缩包要解开时在名称前加 `--extract`，官方没有校验值时填 `-`），交给 GPU 管理员。这个命令只在本机生成文件，不联网、不通知任何人。计算容器保持离线。
3. **只有 Claude 服务器有的数据才上传。** 首次同步前先用 `tp info` 核对本机范围，同事同意后才 `tp sync`。项目根目录的 `data/` 不会自动同步，用 `tp push data/ecg-v2` 上传，上传前须先问同事。上传没有大小上限：`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接传，不预先试算，也不中途询问。想先知道要传多少，可用 `tp sync --check` 或 `tp push --check data/ecg-v2`，比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。容器磁盘由所有同事共用，多人要用的数据请管理员导入共用的 `/data`。
4. **导入后直接使用。** 管理员回复路径、版本和摘要值后，先用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。
5. **拉回结果不限大小。** `tp pull` 只在 Claude 服务器磁盘拉完会剩不到 1 GB，或读不到剩余空间时拒绝。旧版的 `--big` 仍可加，不起作用。只拉需要的文件，模型权重和原始数据留在容器里使用。
6. **只给某个项目用、GPU 端已经有的数据（R2.2.5 起）。** 不放进所有容器共用的 `/data`：项目先 `tp sync` 过，再请 GPU 管理员放进这个项目的 `data/<名称>`（R2.2.6 起在 GPU 宿主机用 `python3 -I gpu-side.py put <文件夹>` 一步放入，或照旧用 VM 菜单 13 的「放入資料」），不经 Claude 服务器，也不经 Switch。R2.2.6 起管理员只告诉名称：`tp data` 列出管理员放入的数据，用 `tp data --verify <名称>` 和只读的放入记录核对，相符再使用；R2.2.5 放入的数据没有放入记录，仍要管理员回复的摘要值（`tp data --verify <名称> <摘要值>`）。`/data` 有同名的数据集时，查到和核对的是 `/data` 的那一份，所以名称不能和 `/data` 里已有的相同（放入时脚本会拒绝）。放入的数据不要修改或删除，也不要再对同一个 `data/<名称>` 执行 `tp push`；要换版本就请管理员用新的名称再放一次。
7. **在 GPU 端直接取结果（R2.2.5 起）。** GPU 管理员为某位同事开启指定文件夹后，在 VM 的 `/srv/tp-gpu/export/user<编号>` 就能读到这位同事各项目的 `outputs/`、`checkpoints/` 等，不必先 `tp pull` 回 Claude 服务器。它和容器的 `/workspace` 是同一份文件，不是备份：在那里改动或删除，容器里同时生效。管理员在里面只查看和复制。

## 文件核对

在管理端使用 `shasum -a 256 distribute.py tp-gpu-kit-r2.2.6.zip`。角色包可通过 `python3 -I distribute.py --extract-only` 提取，再进入 `r2.2.6-packages` 执行 `shasum -a 256 -c SHA256SUMS`。下列摘要用于发现内容变动，来源请另行核实。

```text
56ea1bda317936a0ce16dd077b1a775e1e5dd23f5eaee809755e248dc77dc6f8  distribute.py
c63e0cf4906914b98e37e7c636fc1ca3b4425b1e43ce51aa3132cf7828c4cbcc  tp-gpu-kit-r2.2.6.zip
f61daaaaffe70389eed4c6dd13bc50fc13b8c1cfed8892412ee99d18649a03f1  tp-build.zip
6f9004a935d36295e53bbe2ae12d636c9896fa180d1d65ee33654470b89ee5c0  tp-claude.zip
b5ca94b62813dde020d0618f16d34beff9151739548a99a4428fe6de2d37f778  tp-gpu.zip
b8d2db3ccd22ea6a233a105fe7da19b16c3f8ec9e5e173621a3926c2da96d8a7  tp-jump.zip
a13dd8bb43034ea6a77753cec71f0e281949ed5bd54135678f4301f38c2baddb  tp-switch.zip
```

## 已执行的复核

在 Linux 临时测试目录使用 Python 3.12.3、OpenSSH 9.6p1、rsync 3.2.8、curl 8.5.0、GNU tar 1.35，`tp env` 另用 apt 2.8.4、dpkg 1.22.6、pip 24.0（解析 `requirements.txt` 用固定版本的 pip 26.2.2）和 gcc 13.3.0，systemd 单元用 systemd 255 的 `systemd-analyze verify` 检查语法。提权、Docker、系统服务、挂载、GPU 设备以及部分主机条件由测试替身模拟。实际通过回环 SSH、受限转发、SFTP 和 rsync 测试连接与传输。不同套件有重叠，结果分别记录。R2.2.6 全部重跑（`tests/env.py` 只跑离线部分）。

| 检查 | 结果 |
| --- | --- |
| 回归、首次安装、双人交接 | 分别通过 32、30、39 项，项数和 R2.2.5 相同，R2.2.5 的检查都还在（详见总包 `tp-gpu-kit/REVIEW.md`「本地验证」）。R2.2.6 回归另查：各角色包的版本（GPU、Claude 是 R2.2.6，跳板、构建机 R2.2.4，Switch R2.2.2）；GPU 宿主机上一步放入（`put`、`put-vm`）和放入记录的代码只在 GPU 包里；写进 `CLAUDE.md` 的规则里有 `tp data` 不加名称列出管理员放入的数据、有记录时不用摘要值执行 `tp data --verify <名称>`、记录是容器里只读的、只认 `tp` 读到的记录、需要摘要值而管理员没有给时停下。角色包换成 R2.2.6 后重跑双人交接。 |
| `tests/modes.py` | 31 项通过，和 R2.2.5 相同（Hooks 和 `tp mode` 没有改动）。 |
| `tests/uploads.py` | 20 项通过（R2.2.6 新增 1 项，放入记录；假的 ssh 把容器的 `/etc/tp-gpu/keys/put/` 换成测试文件夹）。没有记录时 `tp data` 说明没有放入记录、带摘要值的旧做法照旧；`tp data` 不加名称列出有记录的数据（文件数、大小、放入时间，`data/` 里已经没有的另外注明），名称不合格和暂存名的文件不列；`tp data --verify <名称>` 不带摘要值时以记录为准、相符时结束码 0，带对的摘要值相符、错的不符；容器里的程序改了数据、又照改过的数据重写项目里的清单时仍是不符（列出改过的文件），删掉项目里的清单仍相符；记录里的控制字符不印出；数据不在了、`.tp/origin` 对不上这台的项目时结束码 2。原有 19 项照旧通过。 |
| `tests/imports.py` | 10 项通过，和 R2.2.5 相同。 |
| `tests/env.py` | 离线 13 项通过，联网 2 项跳过：`tp-env.py` 这一版没有改动，联网部分没有重跑（12-18 的联网结果见总包 `tp-gpu-kit/REVIEW.md`「本地验证」）。 |
| `tests/exports.py` | 55 项通过（R2.2.6 新增 7 项），不用 root，没有做真实的挂载和 SSH。R2.2.6：VM 上的「放入数据」另写的放入记录，内容和项目里的清单、`.source` 逐字节相同，文件夹 0755、文件 0644；同名的数据被删掉、再以同一个名称放入时记录换成新的；最后一步改名失败时不留记录，记录的文件夹是符号链接时停下、不放入。GPU 宿主机上一步放入（5 项，假的 ssh 在这台执行 VM 那一边，假的 sudo 只去掉 `-n`）：放进去的文件、权限、清单和记录都对，VM 的记录文件记下来源和暂存路径，暂存和连接复用的控制文件夹都删掉；只登录一次，之后每一步都经这个连接，每次都带关掉转发的选项，在 VM 上依序是 `sudo -n` 的 `info`、`check`，`tpadmin` 的 `recv`，`sudo -n` 的 `apply`，`tpadmin` 的 `clean`；输入错了重问，名称已经有了时重问、直接按 Enter 取消，回答不是 y 时不传、不留东西；来源有问题时在登录 VM 以前停下；VM 上重新清点和这台的不同、VM 的菜单还开着、VM 上空间不够时都不放入，暂存删掉；上次留下的暂存问过才删、只删编号格式的文件夹；VM 上是旧版的设置包、登录不了 VM 时停下说明；`put-vm` 参数不合格（`..`、含 `/` 的编号或名称）、同事或项目不存在时拒绝。R2.2.5 的 48 项照旧通过。没有测到的：真实的 SSH 连到 VM、以 root 写记录和改拥有者、容器里实际读到只读挂载的记录。 |
| `tests/loopback.py` | 60 项通过，未跳过，和 R2.2.5 相同。 |
| `tests/loopback.py --upgrade-from` | 从 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、加入 `tp env` 以前的两个 R2.2.4（12-14、12-17）、12-18 先发、只有 `tp env` 的 R2.2.4、12-18 第二版测试时的那一版（`9319a239…`）、PR #11 最后推送的那一版（`603c195a…`）、发行的 R2.2.4（`82239843…`）和发行的 R2.2.5（`4f34f84f…`，R2.2.6 新加）演练升级，含共用流程分别通过 66、69、69、69、69、68、68、68、68、68、68、68 项，未跳过。均保留原密钥、连接状态、个人权限和其他 Hooks；装好的 `tp`、`tp-mode.py`、`tp-env.py` 与新包逐字节相同，`CLAUDE.md` 的规则换成新版；从 R2.2、R2.2.1 升级只补上编辑工具的 Hook，从 R2.2.2 以后的版本升级 `settings.json` 不变。 |
| 真实容器（12-18，手动） | 这一版没有重做。12-18 用 R2.2.4 的 Claude 包在一个真实的容器里测过 `tp env`、日常的 `tp` 命令和一部分 Hook 规则；R2.2.5、R2.2.6 的 Claude 包只改了 `tp data`（和 `tp help` 里它的说明）以及 CLAUDE.md 的规则，这些改动还没有在真实的容器里用过。记录见总包 `tp-gpu-kit/REVIEW.md`「12-18 真实容器测试」「12-18 第三版真实容器测试」。 |
| 真实 VM（12-22，手动） | 套用设置包以前，GPU 管理员把 R2.2.5 的 `container/tp-gpu-export.py`（R2.2.6 没有改动）复制进 VM，用 `sha256sum -c` 核对后执行 `sudo python3 -I tp-gpu-export.py check`。VM 是 Ubuntu 24.04（核心 6.8.0-155、util-linux 2.39.3、ext4）。每一项都是 ✓，最后一行「結論：支援。」：先试的 `X-mount.idmap` 写法就挂上了，挂载选项是 `rw,nosuid,nodev,noexec,relatime,nosymfollow,idmapped`；拥有者对应、`tpadmin` 不用 sudo 读写、原来的路径读不到、符号链接不被跟随、不能直接执行都符合；root 经指定文件夹新建文件不行（EOVERFLOW），和预期相同；暂存文件夹已卸载并删除。这只证明这台 VM 支持这种挂载；套用设置包、菜单 13 的开启和关闭、开机后自动挂上、「放入数据」和容器那一边都还没有在真实的 VM 上做过，R2.2.6 的 GPU 宿主机一步放入和放入记录也还没有，见总包 `tp-gpu-kit/REVIEW.md`「12-22 真实 VM 检查」。 |
| 管理包 | 总包内容与源码一致。五个角色包重建两次逐字节相同；跳板、构建机包与 R2.2.4 相同，Switch 包与 R2.2.2 相同。Claude 包和发行的 R2.2.5（`4f34f84f…`）文件清单相同，改了 `tp`、`install-tp.py`、`START.md`、`release.json`，以及 `claude-side.py` 里核对的版本号。GPU 包和发行的 R2.2.5（`49b4fd5e…`）文件清单相同，改了 `gpu-side.py`、`START.md` 和 `release.json`。分发工具只改了版本号、校验值，以及接收端认得的旧目录加上 `~/tp-r2.2.5`。在本机演练（不连接任何主机）：提取后的 `SHA256SUMS` 与总包里的相同；重复提取不重写；输出目录已有别的内容时不覆盖；离线预览；总包被改动、角色包被改动、拿 R2.2.5 的总包时都停下、不写文件；接收端以 Claude 角色在临时家目录演练只读预检、首次分发（内容和权限）、重复分发跳过、已有文件被改时停止、`~/tp-r2.2.5` 里有其他角色的包时拒绝、传来的内容和校验值不符时停止。 |

详细测试步骤和现场复核清单在总包的 `tp-gpu-kit/REVIEW.md`。传送期间请保持来源文件稳定。分发脚本在 Linux 上用 Python 3.12 演练，另按 Python 3.9 语法检查，未在真实 macOS 上运行，也未经真实 SSH 连接其他主机。上表的自动测试中 Hooks 使用模拟事件调用，`tp env` 的容器端在 Claude 服务器上执行，指定文件夹和「放入数据」的挂载、`systemctl` 和 Docker 用替身，GPU 宿主机一步放入的 SSH 和 sudo 用替身，未连接生产服务器。下载导入脚本只在本机替身上执行，未在真实的 GPU 服务器和 VM 上运行。在真实环境里只做过两次手动测试：12-18 用 R2.2.4 的 Claude 包在一个真实的容器测了 `tp env`、日常的 `tp` 命令和一部分 Hook 规则（见总包 `tp-gpu-kit/REVIEW.md`「12-18 真实容器测试」）；12-22 在真实的 VM 上执行了 `tp-gpu-export.py check`（见上表「真实 VM」一行）。R2.2.6 的 GPU 包和 Claude 包还没有装到真实的机器上。

## 上线前抽查

从 R2.2.5 升级时做第 14～16 项（R2.2.6 新增）。从 R2.2.4 升级时另做第 11、13 项，第 12 项的试用验收照第 15 项做（同一份手册，要用指定文件夹时全部步骤都做）。首次部署或从更早的版本升级时，另做第 1～10 项里适用的。

1. 用单个测试账号在终端进入未设置的项目目录执行 `tp mode show`，应显示“尚未設定，使用預設的 gpu”。执行 `tp mode auto`，应被拒绝并说明已取消。执行 `tp mode local`，验证 `tp ps` 和 `tp sync` 都被拒绝。让 Claude Code 执行 `tp mode gpu`，也应被拒绝。
2. 切到 `tp mode gpu` 并重新启动 Claude Code，检查 `/hooks` 中的 `SessionStart` 和 `PreToolUse`（Bash、编辑工具）。确认直接在本机运行项目测试的 Bash 调用被阻止，`mkdir`、`mv` 等整理文件放行，`rm ~/.local/bin/tp` 被拒绝。换上 12-18 第二版后另确认 `cat 文件 | grep x | head`、`sha256sum 文件` 放行，`sort -o 输出 文件`、`cat 文件 | python3 x.py` 被拒绝；同步以后 `tp ps | head` 放行，`tp run 'echo hi' | tail` 被拒绝。核对 `tp info` 并经同意同步无敏感资料的小项目后，确认 `tp run 'echo $HOME'` 放行并显示容器里的家目录。再按 Claude 包中 `START.md` 验证计算与结果取回，核对 SSH 复用和排除目录。
3. 在家目录打开 Claude Code，确认 SessionStart 提示先进入项目文件夹。确认其他项目、账号的选择不受影响。普通终端手动命令仍需显式使用 `tp run`。
4. 在测试项目的 `data/` 放无敏感资料、合计略超 1 GB 的文件。请 Claude Code 上传：确认它先问过你，用背景执行 `tp push data/<名称>`，直接传完、没有询问或选单；传完后 `tp push --check data/<名称>` 显示待传 0 bytes。在自己的终端执行 `tp push` 时显示进度。之后请 GPU 管理员看 VM 的剩余空间（`df -h /srv/tp-gpu`），用完删掉测试数据。
5. 用有官方 SHA-256 的小型公开文件执行 `tp import-script`，把生成的脚本交给 GPU 管理员核对后在 GPU 服务器执行。确认下载、校验、确认提示和导入，导入期间容器里看不到 `/data/<名称>`；首次设置数据目录并重启容器后，`/data/<名称>` 在容器里可读。在 Claude 服务器执行 `tp data --verify <名称> <脚本打印的摘要值>`，应打印“相符”；改错一个字符的摘要值应打印“不符”、结束码 1。再执行一次同一个脚本，确认因名称已存在而停止、不下载。
6. 从 R2.2.1 或更早版本升级、GPU 宿主机是 Ubuntu 22.04 时，下次开 VM 维护连接用 R2.2.2 起的新命令，确认 VM 里的 `apt update` 能连到 archive.ubuntu.com。
7. 从 R2.2.2 或更早版本升级时，已经导入 `/data` 的数据集，请 GPU 管理员照 GPU 服务器手册「匯入共用資料」第 4 步补上文件清单，再在 Claude 服务器用 `tp data --verify <名称> <摘要值>` 核对。
8. 跳板机换上新跳板包、执行一次 `sudo python3 -I claude-side.py jump` 以后检查三项：
   - 在跳板机执行 `sudo sshd -T -C user=root,host=x,addr=<Claude 服务器 IP> | grep allowusers`，应只有 `allowusers tp-relay`。
   - 从 Claude 服务器用其他账号 SSH 登录跳板机，应被拒绝。
   - 同事的 `tp` 照常可用。
9. 在全新的 Ubuntu 22.04 或 24.04 构建机上：先用普通账号执行 `python3 -I gpu-side.py build`，应说明缺 Docker、请改用 sudo；用 sudo 执行，核对列出的项目后回答 y，应提示重新登录；重新登录后不用 sudo 执行，选 1 构建，核对镜像 SHA-256。构建机补齐 Docker 的流程只用模拟测试过，这是第一次真正执行。
10. 换上 12-18 第三版 Claude 包后，先在 Claude 服务器装好 `python3-pip`，再用无敏感资料的测试项目照 `手冊-Claude伺服器.md`「套件環境（tp env）」验收 `tp env`（12-18 已在一个真实容器照这些步骤跑通）：`requirements.txt` 固定一个和镜像不同的 numpy 版本，`apt.txt` 写一个镜像没有的 Ubuntu 套件，`tp-env-check.sh` 断言 numpy 版本并实际用一次 GPU；`tp env --check` 只列出、不下载；`tp env` 装好后 `tp-env-check.sh` 通过，`tp run` 里 numpy 的版本正确；清单改了以后 `tp run` 停下；`tp-env-check.sh` 第一行失败时 `tp env` 没通过（结束码 1，原有环境和 `tp-env.lock` 不变），改回后直接沿用原有环境；在容器里 `find .tp/env -perm /6000` 应没有结果。gcc 的编译检查只在 `tp env` 把 gcc 装进环境时才做（`apt.txt` 列了 gcc、镜像没有），镜像已经有 gcc 时不做。用过先发那版 `tp env` 的项目，换包后要再执行一次 `tp env`。另请 Claude 在 `tp-env-check.sh` 跑到一半时停掉它的 `tp env` 后台任务：容器里的检查也停下，新环境删掉，原有的环境和 `tp-env.lock` 不变，`tp run` 照常用原有的环境；改 `requirements.txt` 后执行 `tp env --check`，前后 `~/.cache/pip` 的大小不变（第一次会下载解析用的 pip 26.2.2 到 `~/.cache/tp/env/tools`）。
11. （R2.2.5，GPU 角色）GPU 管理员照 `手冊-GPU伺服器.md`「日常維護」的「換新版的設定包」换上新的 GPU 角色包，在 VM 选 12 套用：应列出更新了 `check-containers.py`、`tp-gpu-export.py` 和 `tp-gpu-export@.service`，接着用新的检查看一次现在的容器，应都符合规定；不重建镜像、不重启容器。核准的数据目录设在 `/srv/tp-gpu/export` 底下，或还有容器挂着那里时，会先停下、一个文件都不更新，照提示处理。要用指定文件夹时，套用后在 VM 执行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`，最后一行应是「結論：支援。」（12-22 已在这台 VM 用复制进去的同一个文件通过一次）；只用「放入数据」不需要这项检查。
12. （R2.2.5，交给同事用以前）用没有敏感资料的测试同事和测试项目，照 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」验收：每一步写了目的和应该看到什么；只用「放入数据」时做「準備」、第 1、5、7 步和「清理」，要用指定文件夹时全部做（重新开机后自动挂上，留到下次 VM 重新开机时确认）。第 5 步要在 Claude 服务器核对：Claude 角色已经是 R2.2.5、测试同事重新执行过个人安装时，`tp data --verify <名称> <摘要值>` 应印出「相符」和「和你給的摘要值相同。」、结束码 0；改错一个字符的摘要值应印出「不符」、结束码 1（这一项手册里没有，可以顺便请测试同事试）。逐项的完整做法在 `README-IT.md`「驗收」的「指定資料夾、放入資料（VM 裡）」。要用指定文件夹的，另确认管理员日常用的终端（提示符会不会自动执行 git）、编辑器和以 root 执行的备份、扫描工具符合「使用規則」。
13. （R2.2.5，Claude 角色）换上新的 Claude 包、选 2 更新，测试同事重新执行个人安装后，`~/.claude/CLAUDE.md` 里应有「放入資料」和「指定資料夾」的规则；对已经在用的 `/data` 数据集执行 `tp data --verify <名称> <摘要值>`，结果应和换包前相同。
14. （R2.2.6，GPU 角色）GPU 管理员照 `手冊-GPU伺服器.md`「日常維護」的「換新版的設定包」，在 GPU 宿主机和 VM 都换上 R2.2.6 的 GPU 角色包。从 R2.2.5 换来时，GPU 宿主机选 6 应说「這台裝的檔案和這份設定包相同，不用做什麼」，VM 选 12 应说「和已經裝的相同，不用做什麼」；不重建镜像、不重启容器。从 R2.2.4 或更早换来的照第 11 项。
15. （R2.2.6，交给同事用以前）用没有敏感资料的测试同事和测试项目，照 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」做「準備」、第 1、5、7 步和「清理」（要用指定文件夹时全部做）。第 5 步在 GPU 宿主机以管理员自己的账号执行 `python3 -I gpu-side.py put ~/tp-accept-data`：放入前应列出文件数、大小和容器里在跑的程序，放入后印出「刪掉 VM 上的暫存 …」「✓ 已放入 …」和摘要值；再放一次同样的名称应说已经有了，按 Enter 后印出「沒有放入。」。只告诉测试同事名称，同事执行 `tp data` 应列出这份数据，`tp data --verify <名称>`（不带摘要值）应印出「相符：…」和「…不用再向管理員要摘要值。」、结束码 0，印出的摘要值和 GPU 宿主机画面上的相同。手册里没有、可以顺便查的：VM 的 `/srv/tp-gpu/user<编号>/keys/put/tp-accept/` 里有这个名称的 `.sha256`、`.source`，拥有者 root；请测试同事让 Claude 执行 `tp sh 'touch /etc/tp-gpu/keys/put/x'`，应因只读而失败。
16. （R2.2.6，Claude 角色）换上新的 Claude 包、选 2 更新，测试同事重新执行个人安装后，`~/.claude/CLAUDE.md` 里应有用 `tp data` 列出管理员放入的数据、有放入记录时不用摘要值的规则；对已经在用的 `/data` 数据集执行 `tp data --verify <名称> <摘要值>`，结果应和换包前相同；R2.2.5 放入的数据（没有放入记录）不带摘要值执行 `tp data --verify <名称>`，应提示还要和管理员回复的摘要值比对。
