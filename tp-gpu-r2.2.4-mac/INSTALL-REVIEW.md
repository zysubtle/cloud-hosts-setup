# R2.2.4 安装复核记录

## 发行范围

R2.2.4 更新 Claude 服务器角色、跳板角色、镜像构建机角色和 Mac 分发工具，协议仍为 `TPGPU1`。Switch 和 GPU 角色 ZIP 与 R2.2.2 逐字节相同。从已开通的 R2.1.2、R2.2、R2.2.1、R2.2.2 或 R2.2.3 升级时分发 Claude 包和跳板包；构建机包只多了补齐 Docker 和构建前检查，构建出的镜像不变，已经能用的构建机不用换。Claude 服务器管理员选 2 更新，每位同事重新执行个人安装；跳板机执行一次新包的 `claude-side.py jump`。12-18 起 Claude 包加了 `tp env`（第 8 项），其他四个角色包不变；已经部署 R2.2.4 的，要用时换上新的 Claude 包、选 2 更新，要用的同事重新执行个人安装。12-18 稍后的 Claude 包又放宽了 `gpu` 模式的 Bash 检查（第 9 项），并改成 `tp-env-check.sh` 任何一行失败都不通过（第 10 项），还更正了 CLAUDE.md 规则里 `tp run` 超时的说明（第 11 项）；已经换上 12-18 先发那版（`a59cad61…`）的，再换一次 Claude 包、选 2 更新，同事重新执行个人安装。12-18 第三版的 Claude 包让在 Claude 服务器停掉 `tp env` 时容器里也停，解析改用固定版本的 pip、不再下载整个套件，查阅命令加 `pgrep`（第 12 项）；换包的做法相同。具体步骤见同目录 [README.md](README.md)。

个人工具在 `~/.config/tp/modes.json` 记录项目模式。用户范围的 Claude Code 规则和 Hooks 随个人安装更新，不改写项目文件。`tp mode` 离线切换，只接受本人在终端输入，未设置时为 `gpu`。嵌套项目未单独设置时沿用上层模式。`local` 会在 `tp` 发起连接前拒绝远端命令。`gpu` 通过 Claude Code 的 Hooks 提示执行位置，按引号判断并拦截常见的 Bash 本机误操作，放行整理文件和 Git。各模式都阻止 Claude 用 Bash 或编辑工具修改 `~/.config/tp` 和 tp 程序。切换不清理已传数据，也不迁移已有任务。

## R2.2.4 的变动

1. **默认 `gpu`，取消 `auto`**：没有设置的项目是 `gpu`，项目程序（含编译、测试，只需 CPU、几秒钟就跑完的也一样）一律经 `tp` 在 GPU 容器执行。`tp mode auto` 被拒绝并说明已取消；R2.2.3 以前存成 `auto` 的项目读作 `gpu`，下次保存时写成 `gpu`。菜单只有 1 `local`、2 `gpu`（默认）和 0。只在 Claude 服务器处理的项目由同事本人在终端执行 `tp mode local`。个人安装程序升级时会提示这项改变，请事先告知同事。
2. **`gpu` 模式放行整理文件**：Claude 在 Claude 服务器上可以用 `cd`、`mkdir`、`rmdir`、`touch`、`rm`、`mv`、`cp`、`ln`、`chmod`，以及 `git init`、`git clone` 建立项目。`git clone`、`git init` 会运行程序的选项（`-u`、`--upload-pack`、`--template`、`-c`/`--config`）仍被拒绝。整理文件的命令碰到 `~/.config/tp`、`~/.local/bin/tp`、`~/.local/bin/tp-mode.py`、`~/.local/bin/tp-env.py` 或包含它们的文件夹（例如家目录，所以 `cp 文件 ~` 也会被拒绝）时拒绝：`~`、通配符、`{a,b}`、`{1..3}`、相对路径和选项里的路径都先展开再比对，`local` 模式下的单条命令也一样。仍不能用 `;`、`&&` 串接或转向到文件（12-18 第二版起查阅命令可以用 `|` 连接，见第 9 项）；运行程序的命令仍被拒绝。
3. **家目录提示**：在家目录（或它的上层、`/`）打开 Claude Code 时，SessionStart 提示先用 `cd` 进入项目文件夹；`tp` 在家目录会拒绝。
4. **规则**：同事不同意同步、项目不能离开 Claude 服务器或要求在本机执行时，Claude 停下来请同事本人执行 `tp mode local`，不自行在本机运行项目程序。modes.json 读不到时仍从严处理，不会改用默认的 `gpu`。
5. **跳板机：Claude 服务器的来源只能登录 `tp-relay`**：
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
2. **先查已有副本。** 在 Claude 服务器的项目目录执行 `tp data ecg-v2`（替换为实际名称）。会按名称检查容器的 `/data` 和当前项目的 `data`，首次同步前也能查。它列出文件数和大小。`/data` 的数据集首次使用前，用 `tp data --verify ecg-v2 <摘要值>` 在容器里逐一核对每个文件的 SHA-256，摘要值由 GPU 管理员导入后回复；相符后直接使用，不再重传。查不到时先核对 GPU 端的企业备份。公开数据集优先请 GPU 管理员在 GPU 端从官方来源下载、校验后导入：用 `tp import-script <名称> <官方网址> <SHA-256> …` 生成下载导入脚本（压缩包要解开时在名称前加 `--extract`，官方没有校验值时填 `-`），交给 GPU 管理员。这个命令只在本机生成文件，不联网、不通知任何人。计算容器保持离线。
3. **只有 Claude 服务器有的数据才上传。** 首次同步前先用 `tp info` 核对本机范围，同事同意后才 `tp sync`。项目根目录的 `data/` 不会自动同步，用 `tp push data/ecg-v2` 上传，上传前须先问同事。上传没有大小上限：`tp sync`、`tp run`、`tp bg`、`tp push` 和 `tp prune --yes` 直接传，不预先试算，也不中途询问。想先知道要传多少，可用 `tp sync --check` 或 `tp push --check data/ecg-v2`，比对会向容器发送文件清单，不上传内容。手动上传前须已完成项目首次同步。中断后再执行一次：传完的文件不重传，没传完的那个文件从头再传。容器磁盘由所有同事共用，多人要用的数据请管理员导入共用的 `/data`。
4. **导入后直接使用。** 管理员回复路径、版本和摘要值后，先用 `tp data --verify <名称> <摘要值>` 核对，相符再使用。示例为 `tp run "python train.py --data /data/ecg-v2"`。本地副本留在项目根目录 `data/` 下或加入 `.tpignore`，避免重复同步。`local` 模式禁止所有远端查询和传输。
5. **拉回结果不限大小。** `tp pull` 只在 Claude 服务器磁盘拉完会剩不到 1 GB，或读不到剩余空间时拒绝。旧版的 `--big` 仍可加，不起作用。只拉需要的文件，模型权重和原始数据留在容器里使用。

## 文件核对

在管理端使用 `shasum -a 256 distribute.py tp-gpu-kit-r2.2.4.zip`。角色包可通过 `python3 -I distribute.py --extract-only` 提取，再进入 `r2.2.4-packages` 执行 `shasum -a 256 -c SHA256SUMS`。下列摘要用于发现内容变动，来源请另行核实。

```text
40c216430c922c281cb5ce265e13486cfc5f3ede424e7bcc9014574d7f3c5b5b  distribute.py
2e50547d90209762827de7e380fc6c5f7c72f36ef6d3730ca5edcb826df371a6  tp-gpu-kit-r2.2.4.zip
f61daaaaffe70389eed4c6dd13bc50fc13b8c1cfed8892412ee99d18649a03f1  tp-build.zip
822398432c6ada41e9f9413917bb1861f66efcadf5dc13b14c8b15120c5c24c4  tp-claude.zip
4bd7a3c714227b3b5402dd558cf5696f8096d2a8f96f8604b8394b78ae508846  tp-gpu.zip
b8d2db3ccd22ea6a233a105fe7da19b16c3f8ec9e5e173621a3926c2da96d8a7  tp-jump.zip
a13dd8bb43034ea6a77753cec71f0e281949ed5bd54135678f4301f38c2baddb  tp-switch.zip
```

## 已执行的复核

在 Linux 临时测试目录使用 Python 3.12.3、OpenSSH 9.6p1、rsync 3.2.8、curl 8.5.0、GNU tar 1.35，`tp env` 另用 apt 2.8.4、dpkg 1.22.6、pip 24.0（12-18 第三版起解析 `requirements.txt` 改用固定版本的 pip 26.2.2）和 gcc 13.3.0。提权、Docker、系统服务、GPU 设备以及部分主机条件由测试替身模拟。实际通过回环 SSH、受限转发、SFTP 和 rsync 测试连接与传输。不同套件有重叠，结果分别记录。

| 检查 | 结果 |
| --- | --- |
| 回归、首次安装、双人交接 | 分别通过 32、30、39 项。回归另查个人安装程序的安装前检查（12 种不通过的情况和一次通过），以及 Claude 包里的 `tp-env.py` 与源码相同、写进 CLAUDE.md 的规则改为缺软件时写 `requirements.txt`、`apt.txt` 后执行 `tp env`；12-18 第二版另查规则里写明 `gpu` 模式可以用 `|`、`2>&1`，`tp run`、`tp bg`、`tp sh` 不接 `|`，以及 Bash 工具超时等情况下 Claude Code 可能把 `tp run` 转到后台、容器里的程序不会停（原来写超时也会停掉的那句已删掉）；12-18 第三版另查规则里写明在这里停掉 `tp env` 时容器里也停、`--check` 不下载套件、只有 CUDA 主版本较新时才停下。角色包换成 R2.2.4 后重跑双人交接。回归新增三项构建机检查：用假的构建机模拟 Docker 套件、服务和 docker 群组，普通账号只说明、不动系统；sudo 回答 n 时不动系统，回答 y 时依序装好并加进群组，做完不构建；重新登录后普通账号照原流程构建；只缺群组或服务停了时只补那一项；Debian、aarch64 说明后停下；空间不够时不执行任何命令，连不到网站时预设不继续。另查 Switch、GPU 包里没有这些代码。回归新增跳板机的来源限制，用真实的 `sshd -t`、`sshd -T` 检查：写入、已生效时不重写，其他设置替同一来源多允许账号、放行 root 或没有 Include 时还原，以及移除。另一项模拟 sshd 重新载入失败（reload 失败、没有在执行、重新载入后停了）：明确报错、不印成功、不记为完成，再执行一次会再试并成功；换 IP 和移除时失败也能再试成功。双人交接时，跳板机的 sshd 不设全局 `AllowUsers`，Claude 来源完全靠载入的 `00-tp-claude-source.conf` 限制，用户照常连接。 |
| `tests/modes.py` | 31 项通过。含两种模式和默认的 `gpu`、拒绝 `tp mode auto`、旧版存的 `auto` 读作 `gpu`、交互选择、终端限制（非终端或有 `CLAUDECODE` 时不能切换）、离线切换、并发保存、账号与路径隔离、嵌套项目、损坏配置的具体提示（不会改用默认的 `gpu`）、按引号判断、`gpu` 放行整理文件和 `git init`、`git clone` 但拒绝会运行程序的选项、整理文件碰到 tp 的设置和程序或包含它们的文件夹时拒绝（含 `~`、通配符、`{a,b}`、`{1..3}` 和相对路径）、家目录提示、拒绝为 `tp` 制造终端且不误拒普通命令、编辑工具保护、Hooks、升级补 Hook、符号链接、安装和移除；`tp env`（含 `--check`、`--yes`）在 `gpu` 放行，改动、删除或直接执行 `tp-env.py` 被拒绝，安装后它的权限是 0600、移除时一并删除。12-18 第二版新增一项：64 条放宽后的查阅命令（含 `|` 连接、`2>&1`、`tp ps | head`）放行，91 条会写文件或执行程序、`tp run` 接 `|`、`tp` 加转向、转向到文件的写法拒绝并说明原因，`local` 和 modes.json 损坏时的结果也查；另把 Hook 故意改坏 28 处，每一处都让测试失败。12-18 第三版在这一项加上 `pgrep`（放行 67 条、拒绝 94 条，`pkill`、`pidwait` 拒绝；实际执行一次带 `--signal KILL` 的 `pgrep`，找到的程序没有被停掉），再故意改坏 3 处（不放行 `pgrep`、也放行 `pkill` 或 `pidwait`），都让测试失败。 |
| `tests/uploads.py` | 17 项通过。验证真实 rsync 增量、`--check` 的合计大小、排除项、链接和查询，以及不用 `--mkpath` 建立多层目的目录。上传不限大小：0、1 GiB、100 GiB 的待传量在 sync、run、bg、push、prune 下都只传一次，不试算、不询问、不显示进度（有无 `CLAUDECODE` 相同）；只在终端执行 sync、push、prune 时显示进度；传输失败时提示原因、不启动任务，连不上时结束码为 255。`tp pull` 不限大小（3 GiB 稀疏文件），本机空间不足或读不到时拒绝。`tp data` 的文件数、大小和清单行数比对；`tp data --verify` 相符、摘要值不同、内容不同、缺少和多出文件、没有清单、读不到数据集时的结果和结束码，参数错误时不联网。`tp import-script` 的参数检查。 |
| `tests/imports.py` | 10 项通过。用本机 HTTPS 服务（自签证书）和 SSH、sudo 替身执行生成的脚本：下载、续传、SHA-256 不符时停止且不连 VM、转址到 http 被拒、解开 tar 和 zip 时不写到暂存目录外面（含前一个 tar 留下的符号链接）、没有官方校验值时打印实际值、使用 VM 已设置的数据目录、拒绝不正确的数据目录、回答不是 `y` 时不导入、空间不足时停止、导入后的权限；先传到只有 root 能进的暂存目录再改名，同名已存在时停止且不下载，中断后接着传且容器看不到未完成的数据，导入期间名称被占用时停止并保留两边内容；生成的文件清单和手册命令的结果相同，和下载记录一起发布在 `.tp-manifest`（目录 0755、文件 0644）；上次中断留下大小、时间都相同的旧文件时，VM 上的核对不符，不发布；要导入的内容里没有文件时停止。 |
| `tests/env.py` | 离线 13 项通过（12-18 第三版新增 2 项），联网 2 项默认跳过、另外实际跑过（第三版也重跑了）。用 Claude 服务器当作容器（假的 ssh、只读的 venv 代替 `/opt/venv`、另做的 dpkg 状态），用手工做的 wheel 和 .deb 测：清单写错时逐行列出、不下载；清单改过、锁文件被手改、只剩锁文件或还没装时，`tp run`、`tp bg` 在连线前停下，`tp sh` 提示后照常执行；`--check` 和 500 MB 的限制；安装时去掉 setuid、拒绝写到环境外面、修正链接、ld 脚本、`.pc`、alternatives 和字体；`tp run`、`tp bg`、`tp sh` 和交互式 `tp sh` 里的环境；镜像变了时停下提示；环境被删掉时不重传就重装；同时执行两个 `tp env`；这台和容器里的文件被改坏；清理旧环境和旧文件（正在用的不删）。装好后的检查：先装好一个可用的环境，再逐一做出 import 时缺函式库、`pip check` 不通过、wheel 装不上、有 gcc 没有 libc6-dev、`PYTHONPATH` 让 Python 读到别的版本、项目的 `tp-env-check.sh` 失败（含第一行失败、最后一行成功，和管道里前面的命令失败）、程序缺动态函式库、检查中途被停止的新环境，每一种都结束码 1、说明原因和可以怎么改，新环境删掉，原有的环境和 `tp-env.lock` 不变；容器里有原来的环境可以退回时才提示改回清单；`tp env` 的安装步骤改版后，`tp run` 停下等 `tp env` 在新目录重装，重装没通过时不提示改回清单，通过后清掉旧环境；镜像里的命令改用环境的 Python；CUDA 比驱动新时在下载前停下；解析时找出和容器套件的冲突。12-18 第三版新增：在这台停掉 `tp env` 时，新环境检查到一半（检查不出声、另外启动了 `sleep`）、已经装好的环境重跑检查、新环境刚通过所有检查三种时刻，前两种容器那边的检查和它启动的程序都结束、新环境删掉或原有的环境和检查记录不变，第三种留下新环境、再执行 `tp env` 直接使用；解析用的 pip 第一次下载、每次使用前核对、被改坏时重新下载、来源不符时停下。逐一故意改坏 35 处检查（12-18 新增 22 处、第三版再加 5 处），每一处都有测试失败。联网部分用一个实际项目的 numpy 2.3.5、matplotlib 3.11.2 和 gcc、中文字体、ARM 交叉编译器、qemu 等 7 个 Ubuntu 套件：解析出 7 个 Python 套件和 79 个 Ubuntu 套件，从 PyPI 和 Ubuntu 镜像实际下载 274.5 MB，`tp env --yes` 共 21 秒（含装好后的检查），环境 1.5 GB；C 程序编译执行、ARM 程序在 qemu 里执行、matplotlib 用中文字体画图都通过，再执行一次不下载、不传送、不重装。另一项联网测试：容器的套件要求 `numpy<2` 时，`requirements.txt` 写 `numpy==2.3.5` 会在下载前停下并列出冲突。12-18 第三版重跑联网部分：两项都从 PyPI 实际下载解析用的 pip 26.2.2（1.7 MB）并核对，`--check` 没有下载任何套件，`tp env --yes` 19 秒，其余结果相同。 |
| `tests/loopback.py` | 60 项通过，未跳过。经真实 SSH 用安装好的 `tp-env.py` 执行 `tp env`（不需下载的清单）：建好环境后 `tp run` 使用它；不出声的 `tp-env-check.sh` 执行时停掉这台的 `tp env`，经真实的 sshd 容器那边的检查也结束，环境和 `tp-env.lock` 不变（12-18 第三版新增）；清单改了 `tp run` 停下，删掉清单再执行 `tp env` 会删除 `tp-env.lock`。本次环境允许 Unix 套接字，专用 SSH 配置按原样启用连接复用。可达时验证默认的 `gpu`、`local` 的拒绝、非终端不能切换、`gpu` 远端执行和拒绝 `tp mode auto`。经真实 SSH 执行 `tp data`（文件数和大小）和 `tp data --verify`（读不到时结束码 2）。经真实 SSH 由 Claude Code 环境（有 `CLAUDECODE`、无终端）直接上传 1 GiB，不询问、不显示进度；传完后 `--check` 显示待传 0 bytes；在终端执行时显示进度。 |
| `tests/loopback.py --upgrade-from` | 核对旧版 Claude ZIP 后从 R2.1.2、R2.2、R2.2.1、R2.2.2、R2.2.3、加入 `tp env` 以前的两个 R2.2.4（12-14、12-17）、12-18 先发、只有 `tp env` 的 R2.2.4、12-18 第二版测试时的那一版（`9319a239…`）和 PR #11 最后推送的那一版（`603c195a…`）演练升级，含共用流程分别通过 66、69、69、69、69、68、68、68、68、68 项（12-18 第三版各多 2 项），未跳过。均保留原密钥、连接状态、个人权限和其他 Hooks，个人安装程序提示已取消 `auto` 并装上 `tp-env.py`；装好的 `tp`、`tp-mode.py`、`tp-env.py` 与新包逐字节相同，`CLAUDE.md` 的规则换成新版。从 R2.2 起的版本升级还核对已保存的项目模式，R2.2 到 R2.2.3 另核对旧版存成 `auto` 的项目读作 `gpu`；从 R2.2、R2.2.1 升级只补上编辑工具的 Hook，从 R2.2.2、R2.2.3、R2.2.4 升级 `settings.json` 不变。 |
| 真实容器（12-18，手动） | 用 12-18 第二版 Claude 包测试时的那一版（`9319a239…`；PR #11 最后推送的 `603c195a…` 只另外改了 `install-tp.py` 的一句规则和 `START.md`；第三版才改了 `tp`、`tp-mode.py`、`tp-env.py`，另外重测，见本行最后），在真实的 Claude Code 会话里经正式的跳板机和 Switch 连到一个容器（Ubuntu 24.04、Python 3.12，镜像自带 numpy 2.3.5 和 gcc，GPU 可用）。测试项目固定 numpy 版本，`apt.txt` 写 `qemu-system-arm`，`tp-env-check.sh` 断言 numpy 版本和 CUDA。除了下面说的 `tp run` 超时，结果都和预期相同：先发那版装的环境不再使用，`tp run` 停下，`tp env` 用容器里已有的文件重装；`tp-env-check.sh` 第一行失败时后面不再执行、新环境删掉、`tp-env.lock` 不变，没有环境可以退回时不提示改回清单，有时才提示；版本改对后装好、旧环境清掉，`tp run`、`tp bg` 用新环境、CUDA 可用；从 PyPI 实际下载、核对、传进容器；改回清单直接沿用；已装好的环境上，管道前面的命令失败也不通过；`find .tp/env -perm /6000` 没有结果。日常的 `tp run`（结束码、255 回报成 254、停掉 `tp run` 时容器里的程序也停）、`tp bg`、`tp wait`、`tp kill`（成功、出错、卡住、停止）、`tp pull`、`tp push`、`tp data`、`tp prune` 和一部分 Hook 规则也都符合。和规则不符的一项：Claude 的 Bash 命令设 20 秒超时执行 `tp run 'sleep 300'`，超时后 Claude Code 没有停掉 `tp run`，而是转到后台继续执行，容器里的程序也还在跑，停掉这个后台任务后才停；规则原来写超时也会停掉，已更正（第 11 项），更正后的规则还没有在真实会话里用过。镜像已经有 gcc，所以 gcc 编译检查没有做；CUDA 比驱动新、500 MB 的确认、连不上等几项也没有出现，清单在 `tp-gpu-kit/REVIEW.md`「12-18 真实容器测试」。12-18 晚用 `603c195a…` 再测 5 种情况（超过 500 MB、同时执行两个、第一次就失败、检查中途被停止、CUDA 比驱动新）：超过 500 MB 要 `--yes`、同时执行两个 `tp env`、还没有 `tp-env.lock` 时第一次就失败、容器里收到 SIGTERM 都符合；在 Claude 服务器停掉 `tp env` 时容器里继续跑完、`--check` 把套件下载到 `~/.cache/pip`、CUDA 只差次版本时不停下，这 3 处和规则不符（后两处出自 CUDA 那一项），改成第 12 项。装上第三版（`82239843…`，装好的三个程序与包里逐字节相同）后重测：照 `手冊-Claude伺服器.md` 第 2 步，`--check` 先下载并核对解析用的 pip，`~/.cache/pip` 不变；numpy 改成这个账号从没下载过的 2.3.1，`--check` 列出要下载 15.9 MB，`~/.cache/pip` 和 `tp env` 的下载目录都没有新文件；在 Claude 服务器停掉 `tp env` 三次（已装好的环境重新检查、新环境检查不输出、检查每 2 秒输出一行），马上查看时容器里的检查都已停下，新环境删掉，原有的环境和 `tp-env.lock` 不变，`tp run` 不用先执行 `tp env`；`gpu` 模式下 `pgrep` 放行。没测到的列在 `tp-gpu-kit/REVIEW.md`「12-18 第三版真实容器测试」。 |
| 管理包 | 总包内容与源码一致。五个角色包重建两次逐字节相同，Switch 和 GPU 包与 R2.2.2 相同。12-18 只有 Claude 包是新的（多了 `tp-env.py`），构建机、跳板、Switch、GPU 包与上一版 Mac 管理包里的逐字节相同；总包多了 `claude-side/tp-env.py` 和 `tests/env.py`，分发工具只改了校验值。12-18 第二版又只改了 Claude 包：和先发那版（`a59cad61…`）的文件清单相同，内容只改了 `tp-mode.py`、`tp-env.py`、`install-tp.py`、`START.md` 和 `release.json`，`tp` 没变；其他四个角色包逐字节相同。总包另改了文档和测试，分发工具只改了校验值。之后为更正 `tp run` 超时的规则（第 11 项）又改了一次 Claude 包：和真实容器测试时的那一版（`9319a239…`）相比，只改了 `install-tp.py`、`START.md` 和 `release.json`，其他四个角色包仍逐字节相同；总包另改了文档和测试，分发工具只改了校验值。12-18 第三版（第 12 项）又只改了 Claude 包：和上一个 Claude 包（`603c195a…`）的文件清单相同，内容改了 `tp`、`tp-mode.py`、`tp-env.py`、`install-tp.py`、`START.md` 和 `release.json`，其他四个角色包仍逐字节相同；总包另改了文档和测试，分发工具只改了校验值。以下是 12-15 构建机包改版时的记录：Claude 包和跳板包与上一版 Mac 管理包里的相同，只有构建机包是新的。这次改版后重新验证了提取、离线预览，总包或构建机包被改动时停止。分发工具只改了校验值、构建机包的版本标签，以及预检发现构建机缺 Docker 时的提示。12-15 用本机替身代替 SSH 演练过接收端（只读预检、首次分发、重复分发跳过、已有文件被改时停止、旧目录有其他角色包时拒绝，含 `~/tp-r2.2.3`），这次没有重做。 |

详细测试步骤和现场复核清单在总包的 `tp-gpu-kit/REVIEW.md`。传送期间请保持来源文件稳定。分发脚本在 Linux 上用 Python 3.12 演练，另按 Python 3.9 语法检查，未在真实 macOS 上运行，也未经真实 SSH 连接其他主机。上表的自动测试中 Hooks 使用模拟事件调用，`tp env` 的容器端在 Claude 服务器上执行，未连接生产服务器。下载导入脚本只在本机替身上执行，未在真实的 GPU 服务器和 VM 上运行。12-18 另在 Claude 服务器经正式的跳板机和 Switch 连到一个真实的容器，用真实的 Claude Code 会话手动测了 `tp env`、日常的 `tp` 命令和一部分 Hook 规则（见上表「真实容器」一行）；GPU 服务器、VM、Switch 和跳板机的安装脚本这次没有执行。

## 上线前抽查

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
