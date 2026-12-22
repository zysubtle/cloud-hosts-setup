# R2.2.6 分发人手册

这份给**负责分发设定包的人**（下面称"你"）。你有最高权限，跳板机也由你操作。你要做三件事：

1. **发资料**：把每个角色的角色包和手册发给对应的人。
2. **排顺序**：告诉每个人什么时候开始做什么。其他人只看自己的手册，不知道别人做到哪里，要由你叫他们开始。
3. **转交**：他们之间要交接的代码和信息都经过你，他们彼此不直接联系。

| 角色 | 负责的机器 |
| --- | --- |
| 你（分发人） | 管理用 Mac、跳板机 |
| Claude 服务器管理员 | Claude 服务器（同事使用 Claude Code 的那台） |
| Switch 管理员 | Switch（VPN 云主机） |
| GPU 服务器管理员 | GPU 宿主机、上面的 VM、镜像构建机 |
| 用户 | 不管机器，在 Claude 服务器上用自己的账号 |

跳板机如果另有管理员，把本文标着"**你（跳板机）**"的步骤交给他做，代码仍然经你转交。

屏幕上的选单和讯息是繁体字，本文照屏幕原样引用，例如选 1「登記同事」。所有代码都以 `TPGPU1-` 开头。

## 你现在要做哪一件

| 情况 | 看哪一节 |
| --- | --- |
| 已经部署过 R2.1.2～R2.2.5，要升级到 R2.2.6 | 第 9 节。换 Claude 服务器的包；用或要用「放入数据」、指定文件夹的再换 GPU 的包；跳板机还不是 12-16 更新的跳板包时也换跳板机的包 |
| 第一次部署 | 第 1～5 节，按顺序做 |
| 加一位用户 | 第 5 节 |
| 有人连不上、要数据集、要加套件、要在 GPU 端直接取结果、要移除用户、丢了代码 | 第 7 节 |
| 某台机器的地址变了 | 第 8 节 |

## 1. 第一次部署的顺序

连接线（A）和计算线（B）同时进行。两条都做完，再开通第一位用户（U）。

| 步骤 | 谁做 | 什么时候开始 | 做完交给你 | 你再转给谁 |
| --- | --- | --- | --- | --- |
| 准备 | 你 | 一开始 | — | 把"开始前清单"发给各人（第 2 节） |
| 分发 | 你 | 核对过 Mac 管理包 | — | 角色包、校验值、手册（第 3 节） |
| A1 | 你（跳板机） | 分发完 | 跳板码 | Switch 管理员 |
| A2 | Switch 管理员 | 收到跳板码 | Switch 码、Switch 的主机指纹 | 你自己用 |
| A3 | 你（跳板机） | 收到 Switch 码 | 设定码 | Claude 服务器管理员 |
| A4 | Claude 服务器管理员 | 收到设定码 | "装好了" | 通知第一位用户开始 U1 |
| B1 | GPU 服务器管理员（构建机） | 分发完 | "镜像好了" | — |
| B2 | GPU 服务器管理员（GPU 宿主机） | 分发完，在约好的重启时段内 | 做到「找出 SWITCH_IP」时通知你 | 你约 Switch 管理员一起做 |
| B3 | GPU 服务器管理员（VM） | B2 做完 | "VM 好了" | — |
| U1 | 用户 | A4 做完、你通知他 | 同事码 | 你自己用 |
| U2 | 你（跳板机） | 收到同事码 | 申请码 | GPU 服务器管理员（B3 做完以后） |
| U3 | GPU 服务器管理员（VM） | 收到申请码 | 开通码 | Switch 管理员 |
| U4 | Switch 管理员 | 收到开通码 | "登记好了" | 你接着做 U5 |
| U5 | 你（跳板机） | Switch 登记好了 | 连线码 | 这位用户本人 |
| U6 | 用户 | 收到连线码 | 验收结果 | — |

第一位用户验收通过以后，其他用户逐一做 U1～U6。

## 2. 准备

### 2.1 核对 Mac 管理包

先核对下载的 Mac 管理包，和发布页上公布的 SHA-256 相同才解压：

```bash
shasum -a 256 tp-gpu-r2.2.6-mac.zip
```

解压到例如 `~/Downloads/tp-gpu-r2.2.6-mac`，里面有四个文件：

| 文件 | 是什么 |
| --- | --- |
| `README.md` | 这份手册 |
| `distribute.py` | 分发工具：经 SSH 把角色包放到各台机器，或提取到本机。需要 Python 3.9 以上和系统的 SSH |
| `tp-gpu-kit-r2.2.6.zip` | 总包：五个角色包、全部手册和源码 |
| `INSTALL-REVIEW.md` | 复核记录和各文件的校验值 |

```bash
cd ~/Downloads/tp-gpu-r2.2.6-mac
shasum -a 256 distribute.py tp-gpu-kit-r2.2.6.zip
```

两个值要和 `INSTALL-REVIEW.md`「文件核对」里的相同。

各角色的手册在总包里。解压一份到 Mac 上，后面要发给各人：

```bash
mkdir ~/tp-kit-r2.2.6
unzip tp-gpu-kit-r2.2.6.zip -d ~/tp-kit-r2.2.6
ls ~/tp-kit-r2.2.6/tp-gpu-kit/*.md
```

这些文件留在 Mac 这样的管理环境，不要放到 Claude 服务器上。

### 2.2 定人选、问清楚地址

先确认 Claude 服务器管理员、Switch 管理员、GPU 服务器管理员各是谁，再选一位用户做第一个试用，请他准备一个没有敏感资料的测试项目。

然后问清楚下面这些信息：

| 信息 | 向谁要 | 用在哪一步 | 你还要告诉谁 |
| --- | --- | --- | --- |
| Claude 服务器的 IP（跳板机看到的来源地址） | 网管或 Claude 服务器管理员 | A1 | — |
| 跳板机的出口 IP（连外网用的公网 IP；有两条线路就两个） | 网管 | A1 | Switch 管理员：他要设安全组和自动封锁的例外 |
| Claude 服务器连到跳板机用的地址和 SSH 端口（优先用固定 IP） | 你自己定 | A3 | 会写进设定码，不用另外说 |
| GPU 宿主机在 VPN 上的私网 IPv4（下面叫 GPU_VPN_IP） | GPU 服务器管理员或网管 | A2、B2、B3 | Switch 管理员。Switch、GPU 宿主机、VM 三处要填同一个值 |
| Switch 的公网 IP 和 SSH 端口 | Switch 管理员 | A2 | 会写进 Switch 码。跳板机的防火墙要允许连出去到这里 |
| GPU 宿主机的重启时段（先确认 GPU 上现有的作业可以中断） | GPU 服务器管理员 | B2 | — |

GPU_VPN_IP 和 Switch 的地址是 **GPU 端地址**：只在你、Switch 管理员、GPU 服务器管理员之间说，不告诉 Claude 服务器管理员和用户，也不要打进 Claude Code。

### 2.3 把"开始前清单"发给各人

请他们准备好再回复你。详细说明在各自手册的「開始前」或「安裝前」一节。

- **Switch 管理员**：
  - Switch 经 VPN 连得到 GPU_VPN_IP 的 2222–2299/tcp。这一项要和 GPU 服务器管理员一起确认，由你转达双方的结果。
  - 云端安全组：SSH 只开放给跳板机的出口 IP 和管理 Switch 用的地址。
  - 自动封锁的例外：fail2ban 的 `ignoreip`，OpenSSH 9.8 以上还有 `PerSourcePenaltyExemptList`，都加上跳板机的出口 IP。
  - sshd 有 `AllowUsers`、`AllowGroups` 或 PAM 限制时，要允许账号 `tp-relay` 登录。
- **GPU 服务器管理员**：
  - BIOS 开启 VT-x、VT-d（AMD 是 SVM、IOMMU）和 Above 4G Decoding，先关掉 Resizable BAR。
  - 有 BMC 或控制台；约好重启时段。
  - 决定分给 VM 多少 CPU 和内存；`/var/lib/libvirt/images` 放得下 VM 的磁盘（例子是 500 GB）。
  - GPU 宿主机已经配好 GPU_VPN_IP，连得到 Ubuntu、Docker、NVIDIA 的软件源。
  - 一台能上网、没有内部资料的 x86_64 Linux 构建机（不需要 GPU，不要用 GPU 宿主机或其他角色的机器兼任），家目录至少 12 GiB 可用空间。Docker 可以先装好；Ubuntu 22.04、24.04 也可以在 B1 让脚本装。
  - 准备登录 VM 用的 ed25519 公钥。
- **Claude 服务器管理员**：
  - 这台没有其他角色的管理账号、密钥或旧资料。
  - 有 ssh、rsync（没有的话安装时会提示补装）。
  - 请网管确认这台连到跳板机时的来源地址。
- **你自己（跳板机）**：
  - 跳板机的防火墙允许连出去到 Switch 的 SSH。
  - sshd 有 `AllowUsers`、`AllowGroups` 或 PAM 限制时，要允许 `tp-relay`。
  - fail2ban 的 `ignoreip`（和 `PerSourcePenaltyExemptList`）加上 Claude 服务器的 IP。
  - 跳板机和 Claude 服务器必须是不同的机器，跳板机上只放可信的账号。
  - 不要从 Claude 服务器登录跳板机做管理：A3 以后，从 Claude 服务器的 IP 只能登录 `tp-relay`，跳板机的其他账号（包括 root）都会被拒绝。

## 3. 发资料

### 3.1 谁拿什么

| 给谁 | 装到哪台 | 角色包 | 另外发的手册 |
| --- | --- | --- | --- |
| 你自己 | 跳板机 | `tp-jump.zip` | `手冊-跳板機.md` |
| Switch 管理员 | Switch | `tp-switch.zip` | `手冊-Switch伺服器.md`、总包的 `README.md` 和 `README-IT.md` |
| GPU 服务器管理员 | GPU 宿主机 | `tp-gpu.zip` | `手冊-GPU伺服器.md`、总包的 `README.md`、`README-IT.md`、`REVIEW.md` |
| GPU 服务器管理员 | 构建机 | `tp-build.zip` | （同上） |
| Claude 服务器管理员 | Claude 服务器 | `tp-claude.zip` | `手冊-Claude伺服器.md`、`手冊-用戶.md` |
| 用户 | 不装包 | — | `手冊-用戶.md`，等 A4 做完再发 |

- 手册发到对方自己的电脑上看，不要放到服务器上。
- VM 不用单独发：GPU 宿主机的脚本最后会印出把同一个 GPU 角色包复制进 VM 的指令。
- 每台机器只放自己的角色包。

各角色包的 SHA-256 如下。用**另一个渠道**告诉收件人（例如包用 distribute.py 或文件传输，校验值用电话或另一个聊天工具），请他收到后先核对：

```text
b8d2db3ccd22ea6a233a105fe7da19b16c3f8ec9e5e173621a3926c2da96d8a7  tp-jump.zip
a13dd8bb43034ea6a77753cec71f0e281949ed5bd54135678f4301f38c2baddb  tp-switch.zip
b5ca94b62813dde020d0618f16d34beff9151739548a99a4428fe6de2d37f778  tp-gpu.zip
f61daaaaffe70389eed4c6dd13bc50fc13b8c1cfed8892412ee99d18649a03f1  tp-build.zip
6f9004a935d36295e53bbe2ae12d636c9896fa180d1d65ee33654470b89ee5c0  tp-claude.zip
```

**Claude 服务器管理员和用户只拿上表列给他们的东西。** 不给其他角色包、总包、这份手册、`INSTALL-REVIEW.md`、`README-IT.md`、`REVIEW.md`，也不转给他们 Switch 码、开通码或 GPU 端地址。

### 3.2 方式一：用 distribute.py 放到机器上

适用于你能从 Mac 用 SSH 登录的机器。

先在 Mac 的 `~/.ssh/config` 给每台机器设 SSH 别名，第一次连线时核对主机指纹。SSH 端口和经哪台跳转也写在这里，但其他机器不能经 Claude 服务器转连。登录用的账号要是对方管理员会用的账号，因为包会放到这个账号的家目录。

1. **只读预检**。不传包、不安装、不用 sudo：

   ```bash
   cd ~/Downloads/tp-gpu-r2.2.6-mac
   python3 -I distribute.py --check-only
   ```

   依序输入每个角色的 SSH 别名。GPU 只填宿主机；暂时不发的按 Enter 跳过。核对清单后输入 `y`。有待核实项时，把那几行转给对应的管理员，处理完再预检一次。构建机只差 Docker（“构建机缺少 Docker”“当前账号无法使用 Docker 引擎”）而它是 Ubuntu 22.04、24.04 时，可以先分发，B1 会补齐。预检只看基本条件，sudo 权限、软件源、VPN、GPU 直通仍要各管理员确认。

2. **正式分发**：

   ```bash
   python3 -I distribute.py
   ```

   选 1，输入别名，核对后输入 `y`。可以只选一台。每台收到 `~/tp-r2.2.6/tp-<角色>.zip` 和解开的 `~/tp-r2.2.6/tp-gpu-kit/`。只放文件，不安装，不重启。

3. **通知对方**：包在哪个账号的 `~/tp-r2.2.6/`，校验值是多少（另一个渠道）。请他先执行 `sha256sum ~/tp-r2.2.6/tp-<角色>.zip` 核对，然后**等你通知再开始**。

只完成一部分时，在同一个目录重跑，已经收到同一个包的机器会跳过。提示已有内容不同时，先到那台核对，不要把新旧目录合并。

### 3.3 方式二：手动交付

适用于你不能登录的机器。

```bash
python3 -I distribute.py --extract-only
```

五个 ZIP 和 `SHA256SUMS` 会提取到 `r2.2.6-packages/`。把对应的一个 ZIP 用文件传输发给对方，校验值另走一个渠道。对方在目标机上执行：

```bash
mkdir ~/tp-r2.2.6 && cd ~/tp-r2.2.6      # 要是新的空目录
# 把 tp-<角色>.zip 放进来
sha256sum tp-<角色>.zip                   # 和分发人另外给的值比对，不同就停
unzip tp-<角色>.zip                       # 得到 ~/tp-r2.2.6/tp-gpu-kit；没有 unzip 时先 sudo apt-get install unzip
```

两种方式最后都在 `~/tp-r2.2.6/tp-gpu-kit` 里执行。里面的 `START.md` 是这台的简要说明。

## 4. 第一次部署

### 连接线

**A1　你（跳板机）**

- 什么时候：分发完就可以开始。
- 另开一个终端登录跳板机。不要在 Claude Code 里做，也不要用 `!` 执行：画面上会出现 GPU 端地址，经过 Claude Code 的内容会传到 Anthropic。

  ```bash
  cd ~/tp-r2.2.6/tp-gpu-kit
  sudo python3 -I claude-side.py jump
  ```

  输入 Claude 服务器的 IP 和跳板机的出口 IP，屏幕印出**跳板码**（JUMP）。
- 你接着做：把跳板码发给 Switch 管理员，同时告诉他 GPU_VPN_IP 和跳板机的出口 IP，请他做 A2。等 Switch 码的时候可以按 Enter 离开，之后重跑同一个指令会再显示跳板码。

**A2　Switch 管理员**

- 什么时候：收到你转来的跳板码。
- 在 Switch 上：

  ```bash
  cd ~/tp-r2.2.6/tp-gpu-kit
  sudo python3 -I gpu-side.py switch
  ```

  第一次执行先输入 GPU_VPN_IP（和你给的相同），再贴上跳板码。然后输入 Switch 的公网 IP 和从外面连进来的 SSH 端口。公网 IP 是云端控制台上的 EIP，不是内网 IP，也不是 VPN 地址。屏幕印出 **Switch 码**（SWITCH）。最后设好安全组和自动封锁的例外。
- 交给你：Switch 码。另外在 Switch 上执行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`，打电话把指纹念给你。

**A3　你（跳板机）**

- 什么时候：收到 Switch 码。
- 再执行 A1 的同一个指令，贴上 Switch 码。屏幕显示 Switch 的主机金钥类型和指纹，和电话里念的相同才继续，不同就停下来查。类型不是 `ssh-ed25519` 时，请对方改查同类型的文件（例如 `ssh_host_ecdsa_key.pub`）。脚本连到 Switch，建立通道服务和转送账号 `tp-relay`，并让 Claude 服务器的 IP 只能登录 `tp-relay`（写入 `/etc/ssh/sshd_config.d/00-tp-claude-source.conf`，检查不通过就还原并说明原因）。接着输入 Claude 服务器连到跳板机用的地址和 SSH 端口，对照资产记录核对后，屏幕印出**设定码**（SITE）。
- 你接着做：把设定码发给 Claude 服务器管理员，请他做 A4。

**A4　Claude 服务器管理员**

- 什么时候：收到设定码。
- 在 Claude 服务器上：

  ```bash
  cd ~/tp-r2.2.6/tp-gpu-kit
  sudo python3 -I claude-side.py claude
  ```

  贴上设定码。脚本从这台连到跳板机核对主机金钥，把 `site.code`、`install-tp.py`、`tp`、`tp-mode.py`、`tp-env.py` 放到 `/opt/tp-gpu`。
- 交给你："装好了"。
- 你接着做：连接线完成，可以叫第一位用户做 U1。

### 计算线

**B1　GPU 服务器管理员（构建机）**

- 什么时候：分发完马上开始。这一步要上网下载，花的时间最长。
- 在构建机上（不用 sudo）：

  ```bash
  cd ~/tp-r2.2.6/tp-gpu-kit
  python3 -I gpu-side.py build
  ```

  构建机还没有 Docker，或他的账号还不能用 Docker 时，脚本说明缺什么后停下。Ubuntu 22.04、24.04 请他改用 `sudo python3 -I gpu-side.py build` 执行一次：脚本列出要做的事（安装 Docker、启动服务、把他的账号加进 docker 群组），他核对后回答 y。做完脚本会请他登出再登入，再不用 sudo 执行上面的命令。其他系统请他先照 Docker 官方文档装好 Docker。

  选 1「建置完整的共用映像」，再选 CUDA 版本（脚本会先检查磁盘空间和网络）。完成后得到 `tp-gpu-base.tar.gz` 和它的 SHA-256。他自己把文件搬到 GPU 宿主机管理账号的家目录（不要放进 `tp-gpu-kit` 目录），记下 SHA-256，B3 要用。构建机上的镜像要留着，以后加装套件会用到。
- 交给你："镜像好了"。镜像和校验值不用给你。

**B2　GPU 服务器管理员（GPU 宿主机）**

- 什么时候：分发完就可以开始，但要在约好的重启时段内做。
- 在 GPU 宿主机上：

  ```bash
  cd ~/tp-r2.2.6/tp-gpu-kit
  sudo python3 -I gpu-side.py gpu
  ```

  第一次执行先输入 GPU_VPN_IP。脚本安装套件，把 4090 交给 vfio-pci，然后要重启。重启后回到同一个目录，再执行同一个指令。做到「找出 SWITCH_IP」时，**他先通知你**，你安排下面的配合。之后脚本设定防火墙、保留给 VM 的 CPU 和内存（这里可能还要重启一次）、建立 VM（会问磁盘大小和登录 VM 的公钥），最后印出把角色包和镜像复制进 VM、登录 VM 的指令。
- 交给你：做到「找出 SWITCH_IP」时通知你。

**你安排的配合：找出 SWITCH_IP**

- 什么时候：GPU 服务器管理员说他做到这一步了。
- 约 GPU 服务器管理员和 Switch 管理员同时在线（电话或同一个群）：
  1. GPU 服务器管理员选 1「現在偵測」，看到等待讯息后说"开始"。
  2. Switch 管理员在 **3 分钟内**执行：A2 已经做完的话，`sudo python3 -I gpu-side.py` 选 5「送出測試連線給 GPU 伺服器」；A2 还没做完的话，`nc -vz -w 5 <GPU_VPN_IP> 2222`。
  3. 以 GPU 服务器管理员看到的来源 IP 为准，Switch 那边显示连接被拒绝也没关系。3 分钟内没收到的话，重新侦测再来一次。
- 已经知道 Switch 的来源 IP 时，GPU 服务器管理员可以选 2「已經知道，直接輸入」。

**B3　GPU 服务器管理员（VM）**

- 什么时候：B2 印出进 VM 的指令以后。
- 用 B2 印出的指令，把 GPU 角色目录和镜像分开复制进 VM（镜像不要放进 `tp-gpu-kit`），再登录 VM：

  ```bash
  sudo python3 -I tp-gpu-kit/gpu-side.py vm
  ```

  第一次执行输入同一个 GPU_VPN_IP。脚本经维护连线安装驱动和 Docker，然后重启。重启后关闭所有维护连线，用一般的管理连线再执行同一个指令：载入镜像（核对 B1 的 SHA-256），设定容器的资源上限、防火墙和服务。
- 交给你："VM 好了，可以新增用户"。

A4 和 B3 都完成后，开通第一位用户。

## 5. 开通用户

先只开通一位，验收通过再开通其他人。每一位都走 U1～U6。

**U1　用户**

- 什么时候：A4 完成后，你通知他，并把 `手冊-用戶.md` 发给他。
- 在 Claude 服务器上用自己的账号执行（不要加 sudo）：

  ```bash
  python3 -I /opt/tp-gpu/install-tp.py
  ```

  输入登记名称。名称要中性，不要含地点或机房。屏幕印出**同事码**（USER）。
- 交给你：同事码，私下用确认过的渠道传。等待时可以离开，重跑同一个指令会再显示。

**U2　你（跳板机）**

- 什么时候：收到同事码。不用等 VM。
- 在跳板机上执行 `sudo python3 -I claude-side.py`，选 1「登記同事」，贴上同事码。屏幕印出**申请码**（APPLY）。
- 你接着做：B3 完成后，把申请码发给 GPU 服务器管理员。

**U3　GPU 服务器管理员（VM）**

- 什么时候：收到申请码。
- 登录 VM，执行 `sudo python3 -I tp-gpu-kit/gpu-side.py vm`，选 1「新增同事（貼上申請碼）」，贴上。脚本建立并启动这位用户的容器，印出**开通码**（GRANT）。
- 交给你：开通码。

**U4　Switch 管理员**

- 什么时候：收到你转来的开通码。
- 在 Switch 上执行 `sudo python3 -I gpu-side.py`，选 1「登記同事（貼上 VM 產生的開通碼）」，贴上。
- 交给你："登记好了"。开通码你手上已经有；他照手册把同一个开通码传回来时，确认电话核对码相同就好。

**U5　你（跳板机）**

- 什么时候：Switch 管理员说登记好了。
- 在跳板机上执行 `sudo python3 -I claude-side.py`，选 2「開通同事」，贴上同一个开通码。脚本启动这位用户的通道，确认通到他的容器，印出**连线码**（ACCESS）。
- 没通时，脚本说明原因，不印连线码（例如 Switch 还没登记）。把原因转给对应的管理员，处理好后再选 2，贴同一个开通码。
- 你接着做：把连线码只发给这位用户本人。

**U6　用户**

- 什么时候：收到连线码。
- 再执行一次 `python3 -I /opt/tp-gpu/install-tp.py`，贴上连线码。它设定 SSH、测试连线、安装 `tp`。然后登出再登录，进入任一个项目文件夹执行 `tp ps`，看得到 GPU 就完成了。
- 交给你：结果。失败时只报哪一步失败、错误类型和时间，不要传完整的设定、日志或截图。

### 第一位用户的验收

U6 通过后，把下面两段发给这位用户。第一段建立一个新的空测试目录，列出同步范围：

```bash
work=$(mktemp -d "$HOME/tp-check.XXXXXXXX") && cd "$work" && (
  unset TP_PROJECT
  basename "$work" > .tp-project &&
  cat > verify_gpu.py <<'PY'
from pathlib import Path
import torch
out = Path("outputs")
out.mkdir(exist_ok=True)
value = torch.ones(4, device="cuda").sum().item()
(out / "verify.txt").write_text(str(value) + "\n")
print(value)
PY
  tp info
)
```

确认 `tp info` 列出的只有测试文件，再在同一个终端执行第二段：

```bash
unset TP_PROJECT
tp sync &&
tp run "python3 verify_gpu.py" &&
tp pull outputs/verify.txt &&
grep -Fx '4.0' outputs/verify.txt
```

最后一行是 `4.0` 就通过。连不上时先执行 `tp up`。

接着请他试互动终端（`tp sh`）、后台任务（`tp bg`、`tp log`、`tp ps`、`tp kill`）、断线后重连、`.tpignore` 排除文件。再请 GPU 服务器管理员照 `REVIEW.md`「实机验收重点」核对容器实际能访问的网络和数据；要用指定文件夹或「放入数据」时，也请对方用这位用户的测试项目照 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」做一遍。都没问题，再开通其他用户。

### 其他用户

每人走一次 U1～U6。可以先收齐几个人的同事码一起做 U2，再把申请码一起转给 GPU 服务器管理员。

## 6. 代码转交表

| 代码 | 屏幕上的名称 | 谁产生 | 你转给谁 | 用在 | 有 GPU 端地址 |
| --- | --- | --- | --- | --- | --- |
| JUMP | 跳板碼 | 你（跳板机） | Switch 管理员 | A2 | 无（有跳板机的出口 IP） |
| SWITCH | Switch 碼 | Switch 管理员 | 你自己用 | A3 | **有** |
| SITE | 設定碼 | 你（跳板机） | Claude 服务器管理员 | A4 | 无 |
| USER | 同事碼 | 用户 | 你自己用 | U2 | 无 |
| APPLY | 申請碼 | 你（跳板机） | GPU 服务器管理员 | U3 | 无 |
| GRANT | 開通碼 | GPU 服务器管理员（VM） | Switch 管理员；之后你自己用 | U4、U5 | **有** |
| ACCESS | 連線碼 | 你（跳板机） | 这位用户本人 | U6 | 无 |

- **Switch 码和开通码**只在你、Switch 管理员、GPU 服务器管理员之间传：不给 Claude 服务器管理员和用户，不存到 Claude 服务器，不贴进 Claude Code。
- **连线码**只给本人。
- 代码没有加密，拿到的人都能解开看内容，要用可信的渠道传。
- 每个代码印出时附一组「電話核對碼」，对方贴上后会看到同一组。担心代码在传送途中被换掉时，打电话把这一组念一遍。
- 聊天软件把代码断成几行也能贴；少复制一个字元，脚本会发现。

## 7. 平时：有人来找你

| 事情 | 谁先找你 | 你做什么 |
| --- | --- | --- |
| 新用户要用 | 用户 | 第 5 节 U1～U6 |
| 用户连不上超过几分钟 | 用户，带着 `tp up` 的讯息 | 跳板机选 5「檢查設定」，照结果转给 Switch 或 GPU 服务器管理员（对照 `手冊-跳板機.md`「同事連不上時」）。对方修好后给了新的开通码时，照 U4、U5 重新开通，新的连线码给用户；用户执行 `install-tp.py`，选「貼上新的連線碼」 |
| 用户要用数据集 | 用户 | 先请他用 `tp data <名称>` 查有没有现成的。要导入公开数据集时，他把 `tp import-script` 产生的 `tp-import-<名称>.sh` 给你，你转给 GPU 服务器管理员。对方导入后回复容器里的路径 `/data/<名称>`、版本、摘要值和可用范围，你转给用户，用户用 `tp data --verify <名称> <摘要值>` 核对。数据只给他某个项目用、GPU 端已经有时（R2.2.5 起），请 GPU 服务器管理员放进这个项目的 `data/<名称>`（R2.2.6 起在 GPU 宿主机用 `put` 一步放入，也可以照旧在 VM 选 13 →「放入資料」，`手冊-GPU伺服器.md`「指定資料夾、放入資料」）：项目要先 `tp sync` 过，名称不能和 `/data` 里已有的相同。R2.2.6 起对方只要回复名称，你转给用户，用户用 `tp data --verify <名称>` 核对，不用摘要值（Claude 服务器要已经换上 R2.2.6 的包，用户重新执行过个人安装；还是 R2.2.5 的，或数据是 R2.2.6 以前放入的，仍要对方回复的摘要值，用 `tp data --verify <名称> <摘要值>` 核对） |
| 用户要在 GPU 端直接取结果（例如交给 GPU 端的同事） | 用户 | 转给 GPU 服务器管理员（R2.2.5 起）：他在 VM 选 13 开启这位用户的指定文件夹，从 `/srv/tp-gpu/export/user<编号>` 直接复制，不用先 `tp pull` 回 Claude 服务器（`手冊-GPU伺服器.md`「指定資料夾、放入資料」）。第一次开启前，VM 要已经套用 R2.2.5 起的设定包，`check` 的最后一行是「結論：支援。」。开启后他看得到这位用户整个 `/workspace`，在里面只查看和复制 |
| 用户缺软件（Python 或 Ubuntu 套件） | 用户 | 先请他用 `tp env` 自己装：套件写在项目根目录的 `requirements.txt`、`apt.txt`，执行 `tp env`（`手冊-用戶.md`「專案要用的軟體（tp env）」），不用找 GPU 服务器管理员。`tp env` 装好后会先检查，没通过时说明缺什么、可以怎么改（例如 `apt.txt` 再加哪个套件），原有的环境不动，请他照说明改清单再执行。`tp env` 说 Claude 服务器连不到 PyPI 或 Ubuntu 套件库、缺 pip 时，转给 Claude 服务器管理员（`手冊-Claude伺服器.md`「套件環境（tp env）」）。`tp env` 装不了的（要 root、系统服务、驱动）或要给所有人共用的，才转给 GPU 服务器管理员：套件清单在角色包里，加套件要改清单、重新发布角色包（`手冊-GPU伺服器.md`「日常維護」）；新的角色包照第 3 节发给他 |
| 用户换金钥（怀疑外泄） | 用户，给你新的同事码 | 跳板机选 1 贴上。问是否取代时，只有同一个人才选 y。之后照 U3～U6 |
| 某人的容器重建了 | GPU 服务器管理员，给你新的开通码 | 照 U4、U5，把新的连线码给用户 |
| 移除用户（离职、调职） | 用户或主管 | 照下面的顺序 |

**移除用户的顺序**：

1. 请用户先用 `tp pull` 拉回要留的结果、用 `tp kill` 停掉不要的任务，再执行 `python3 -I /opt/tp-gpu/install-tp.py --remove`。移除以后就停不了容器里的任务了。
2. 你在跳板机选 3「移除同事」。
3. 然后通知 GPU 服务器管理员在 VM 选 2、Switch 管理员在 Switch 选 2。

第 2、3 步不能反过来：先在 Switch 或 VM 移除的话，跳板机上那条通道会每 10 秒重试、一直失败，可能让 Switch 封锁跳板机的出口 IP，所有人都连不上。

**丢了代码或做到一半中断**：

| 情况 | 怎么补 |
| --- | --- |
| 跳板码 | 初次设定没做完时，重跑 `sudo python3 -I claude-side.py jump` 会再显示；做完了选 7 |
| 设定码 | 跳板机选 8 |
| Switch 码 | Switch 管理员选 6 |
| 同事码 | 用户重跑 `install-tp.py`，还没开通时会再显示 |
| 申请码、连线码 | 跳板机选 6，输入用户名称 |
| 开通码 | GPU 服务器管理员在 VM 选 4 |
| VM 建容器中断 | GPU 服务器管理员查明原因后，在 VM 选 1 贴回原来的申请码 |
| 跳板机选 2 中途断线 | 再选 2 贴同一个开通码；提示端口、身分或通道不符时，先选 5 检查 |
| 分发只完成一部分 | 同一个目录重跑 `distribute.py`，已经收到同一个包的会跳过 |

不要为了重来而删除进度纪录或密钥，也不要停掉不明的服务。

## 8. 地址或机器变了

| 变动 | 谁先做 | 产生 | 你转给谁 | 对方做什么 |
| --- | --- | --- | --- | --- |
| 跳板机的出口 IP | 你：跳板机选 11 | 新跳板码 | Switch 管理员 | 选 7 贴上，再改安全组和自动封锁的例外 |
| Claude 服务器的 IP | 你：跳板机选 10（`00-tp-claude-source.conf` 一起更新） | — | — | — |
| 跳板机的地址或 SSH 端口 | 你：跳板机选 12 | 新设定码 | Claude 服务器管理员 | 执行 `sudo python3 -I claude-side.py claude`，选 1 贴上。之后你通知每位用户重跑 `install-tp.py` |
| 跳板机的主机金钥 | 你：先通知用户（`tp` 会说主机金钥不符，这是预期的），再选 8 | 设定码 | Claude 服务器管理员 | 同上 |
| Switch 的地址或 SSH 端口 | Switch 管理员选 8（只换了主机金钥时选 6） | 新 Switch 码 | 你自己用 | 跳板机选 9 贴上 |
| GPU_VPN_IP | GPU 服务器管理员在 GPU 宿主机和 VM、Switch 管理员在 Switch，各自执行 `sudo python3 -I gpu-side.py <gpu、vm 或 switch> --set-server`，填同一个新地址；宿主机再选 4，Switch 再选 9 | 新 Switch 码 | 你自己用 | 跳板机选 9 贴上 |
| Switch 的来源 IP（Switch 选 5 会逾时） | 你约时间：GPU 服务器管理员在宿主机选 3「重新找 SWITCH_IP」，同时 Switch 管理员选 5 | — | — | 和第一次的配合相同 |

换一台 GPU 服务器，看 `手冊-GPU伺服器.md`「GPU 伺服器換位址或換機器」。整套不用时，先移除跳板机（`sudo python3 -I claude-side.py remove jump`），再通知其他人照各自手册的「移除這台的設定」移除。

## 9. 从 R2.1.2～R2.2.5 升级到 R2.2.6

**换 Claude 服务器的包；用或要用「放入数据」、指定文件夹的再换 GPU 的包；跳板机还不是 12-16 更新的跳板包时也换跳板机的包。** 比 R2.1.2 更早的版本不适用这一节，先核对原有的协议、权限和部署进度。

| 机器 | 从 R2.2.5 升级 | 从 R2.1.2～R2.2.4 升级 |
| --- | --- | --- |
| Claude 服务器 | 换包，用户重新执行个人安装（第 2～4 步） | 同左 |
| GPU 宿主机和 VM | 换包（第 5 步），两边都换 | 要用「放入数据」或指定文件夹时换包（第 5 步），用不到可以先不换 |
| 跳板机 | 不用动：R2.2.5 的跳板包就是 12-16 更新的那一版（`b8d2db3c…`，第 3.1 节）；当时没有换的，照右栏 | 还不是 12-16 更新的跳板包（R2.2.3 或更早的，和 12-14 到 12-16 按较早的 R2.2.4 包部署的都不是）时换包（第 6 步），已经是的不用动 |
| Switch | 不用动：包和 R2.2.2 逐字节相同 | 同左 |
| 构建机 | 不用动：包和 R2.2.4 逐字节相同 | 已经能用的不用换：R2.2.4 起的包只多了补齐 Docker 和构建前检查 |

这一版只改了「放入数据」：

- **GPU 的包**：GPU 服务器管理员可以在 GPU 宿主机上用一条命令放入数据：在 GPU 角色包的文件夹里，用自己的账号（不用 sudo）执行 `python3 -I gpu-side.py put <文件夹>`，选用户、项目和名称，确认后它把文件夹传到 VM、放进去，再删掉暂存。不用先把数据复制到 VM，也不用登录 VM 开选单；VM 选单 13 的「放入資料」照旧可以用。放入时 VM 另外写一份**放入记录**（文件清单和来源），放在容器原本就只能读的位置。换包不用重建镜像、不用重启容器，GPU 宿主机和 VM 已经装的文件都没有变动，用户不用重新开通。
- **Claude 服务器的包**：`tp data` 不加名称时列出管理员放进项目的数据；`tp data --verify <名称>` 不用摘要值，直接和只读的放入记录比对；用户的 CLAUDE.md 规则一并更新。`tp` 的其他命令没有改动。R2.2.4、R2.2.5 各次更新的内容都在里面。
- **为什么不用摘要值了**：项目里的文件清单，容器里的程序改得了；放入记录在容器只能读的位置，改不了。由 `tp` 直接读它，和管理员另外回复摘要值一样可靠，又不会抄错，也不会被项目里冒充管理员的文字骗过。管理员放好后只要告诉用户名称，你也不用再转交摘要值。
- **照旧要摘要值的**：R2.2.6 以前放入的数据没有放入记录；共用的 `/data` 的数据集也照旧。

Claude 服务器和 GPU 的包谁先换都可以。Claude 服务器的包先换时，`tp` 照常使用；GPU 的包先换时，用户的 `tp` 还是旧的，管理员放入后仍要回复摘要值（`put` 最后照样印出）。

开始前照第 2.1 节核对 Mac 管理包，解压一份手册：下面要发的手册都在 `~/tp-kit-r2.2.6/tp-gpu-kit/`。

1. **你：先通知所有用户。** 可以直接转发这段：

   > R2.2.6 起，GPU 服务器管理员把数据放进你某个项目的 `data/<名称>` 以后，只告诉你名称。`tp data`（不加名称）列出管理员放进这个项目的数据；第一次用之前执行 `tp data --verify <名称>`，不用摘要值，它直接和放入时留下的只读记录比对，印出「相符」才用。R2.2.6 以前放入的数据，和共用的 `/data` 的数据集，仍要带管理员回复的摘要值：`tp data --verify <名称> <摘要值>`。放入的数据不要修改或删除。详见新的 `手冊-用戶.md`「管理員放進專案的資料」。

   原来的版本更旧时，再加上适用的几句：

   - 从 R2.2.4 或更早升级：R2.2.5 起，GPU 服务器管理员可以把只给你某个项目用、GPU 端已经有的数据直接放进容器里这个项目的 `data/<名称>`（「放入数据」），也可以为你开启「指定文件夹」，在 GPU 端直接取你容器里的结果（默认关闭，由管理员逐位开启）。开启指定文件夹以后，管理员看得到你整个 `/workspace`，`outputs/`、`data/` 里可能出现不是你或 Claude 写的变动。详见新的 `手冊-用戶.md`「資料放哪裡」。
   - 从 R2.2.3 或更早升级：R2.2.4 起，项目程序默认都在 GPU 容器执行（`gpu` 模式），取消 `auto`。没有设定或原来设成 `auto` 的项目，Claude 不再在 Claude 服务器上执行项目程序，只需 CPU、几秒钟跑完的也一样。只在 Claude 服务器处理的项目，请自己在终端进入项目目录执行 `tp mode local`。
   - 从 R2.2.2 或更早升级：上传和 `tp pull` 取消大小上限；新增 `tp import-script`（请管理员导入公开数据集）和 `tp data --verify`（核对 `/data` 的数据集）。
   - 原来的 Claude 包不是 R2.2.4 最后发布的那一版（SHA-256 `82239843…`）或更新的版本：项目缺软件时，把 PyPI 套件写在项目根目录的 `requirements.txt`、Ubuntu 套件写在 `apt.txt`，执行 `tp env` 自己装进容器，不用再请管理员加装；装好后它会先检查，没通过时照它的说明改清单再执行；要 root、系统服务或驱动的软件仍找管理员。重新执行个人安装以后，Claude 在 `gpu` 模式下可以用 `|` 把查阅命令接起来（例如 `cat 文件 | grep x | head`），`sha256sum`、`diff`、`find` 等也不再被拦下；`tp run` 仍不能接 `|`，要过滤容器里的输出时写在单引号里，例如 `tp run 'python a.py 2>&1 | tail -20'`。在 Claude 服务器停掉 `tp env`（中断、请 Claude 停掉后台任务、断线）时，容器里的安装和检查也会停下，原有的环境不动，再执行一次 `tp env` 就好；`tp env --check` 不再下载套件。
2. **你：把 Claude 角色包放到 Claude 服务器。** Claude 服务器上如果已经有之前发过的 `~/tp-r2.2.6`，请 Claude 服务器管理员先改名移开（例如 `mv ~/tp-r2.2.6 ~/tp-r2.2.6-old`；已经有 `~/tp-r2.2.6-old` 时换个名字，例如 `~/tp-r2.2.6-old2`，否则会被移进那个目录里），否则 distribute.py 会停下、不覆盖。`claude-admin` 换成 Claude 服务器的 SSH 别名：

   ```bash
   cd ~/Downloads/tp-gpu-r2.2.6-mac
   python3 -I distribute.py --check-only --target claude=claude-admin
   python3 -I distribute.py --target claude=claude-admin
   ```

   把新的 `手冊-Claude伺服器.md` 发给 Claude 服务器管理员，`tp-claude.zip` 的校验值（第 3.1 节）另走一个渠道告诉他，请他做第 3 步。
3. **Claude 服务器管理员：**

   ```bash
   cd ~/tp-r2.2.6/tp-gpu-kit
   sudo python3 -I claude-side.py claude
   ```

   选 2「更新 /opt/tp-gpu 的檔案」，核对 `/opt/tp-gpu` 里有 `site.code`、`install-tp.py`、`tp`、`tp-mode.py`、`tp-env.py`。设定码不变，不用重贴。原来的包还没有 `tp env` 的，要让用户用 `tp env` 时，这台要先装好 `python3-pip`，并能连到 PyPI 和 Ubuntu 套件库（`手冊-Claude伺服器.md`「套件環境（tp env）」）。做完告诉你。
4. **你：通知每位用户**在 Claude 服务器上用自己的账号执行 `python3 -I /opt/tp-gpu/install-tp.py`（不要加 sudo），用 `tp mode show` 核对模式，再重新打开 Claude Code，并把新的 `手冊-用戶.md` 发给他们。这一步换上新的 `tp` 和 CLAUDE.md 规则；金钥和授权沿用，不用重新开通。用 R2.2.4 12-18 先发的那版 Claude 包（SHA-256 `a59cad61…`）装好 `tp env` 环境的项目，换包后要再执行一次 `tp env`（不重新下载、传送）。
5. **GPU 服务器管理员：换 GPU 角色包（从 R2.2.5 升级的都换；更早的版本要用「放入数据」或指定文件夹时再换）。**
   - 你把新的 `tp-gpu.zip` 发到 GPU 宿主机（VM 不用单独发），连同新的 `手冊-GPU伺服器.md`、总包的 `README.md`、`README-IT.md`、`REVIEW.md`；校验值（第 3.1 节）另走一个渠道。GPU 宿主机上已经有之前发过的 `~/tp-r2.2.6` 时，先请他改名移开。用 distribute.py 时，`gpu-admin` 换成 GPU 宿主机的 SSH 别名：

     ```bash
     cd ~/Downloads/tp-gpu-r2.2.6-mac
     python3 -I distribute.py --check-only --target gpu=gpu-admin
     python3 -I distribute.py --target gpu=gpu-admin
     ```

   - 他照 `手冊-GPU伺服器.md`「日常維護」的「換新版的設定包」换上：在 GPU 宿主机执行新包的 `sudo python3 -I gpu-side.py gpu`，选「再印一次進 VM 的指令」，把新的 GPU 角色包复制进 VM（VM 里旧的目录先保全、移开），在 VM 选 12「套用新版的設定包（換了這個資料夾的檔案以後）」。GPU 宿主机和 VM 都要换：一步放入的 `put` 在 GPU 宿主机执行，两边要同一版。不用重建镜像、不用重启容器。
   - 从 R2.2.5 换来的：GPU 宿主机选 6 会说「這台裝的檔案和這份設定包相同，不用做什麼」，VM 选 12 会说「和已經裝的相同，不用做什麼」，这是正常的：这一版改的只在角色包的 `gpu-side.py` 里。
   - 从 R2.2.4 或更早换来的：核准的数据目录设在 `/srv/tp-gpu/export` 底下，或还有容器挂着那里时，脚本会先停下、一个文件都不更新，并说明要先做什么。要用指定文件夹的，他先在 VM 执行 `sudo python3 -I /srv/tp-gpu/build/tp-gpu-export.py check`，最后一行是「結論：支援。」才开启；只用「放入数据」不需要这项检查。
   - 交给用户用以前，GPU 管理员用一位测试用户和不放敏感资料的测试项目，照 `手冊-GPU伺服器.md`「交給同事以前：試用驗收」做一遍。每一步都写了目的和应该看到什么。只用「放入数据」，或从 R2.2.5 换来、R2.2.5 的试用验收已经做过时，只做其中标明的几步（「準備」、第 1、5、7 步和「清理」）：确认在 GPU 宿主机一步放入，和用户不用摘要值的核对。准备和第 5 步要这位用户在 Claude 服务器做（建测试项目、用 `tp data --verify` 核对），所以 Claude 服务器要先做完第 2～4 步。你在中间转交：对方给的名称转给这位用户（不用摘要值），用户的 `tp data` 和核对结果转回给 GPU 管理员。
   - 交给你："GPU 的包换好了"和验收结果。
6. **你（跳板机还不是 12-16 更新的跳板包时，例如从 R2.2.3 或更早升级）：换跳板角色包。**
   - 跳板机上如果已经有之前发过的 `~/tp-r2.2.6`，先改名移开（例如 `mv ~/tp-r2.2.6 ~/tp-r2.2.6-old`），否则 distribute.py 会停下、不覆盖。
   - 分发。`jump-admin` 换成跳板机的 SSH 别名：

     ```bash
     cd ~/Downloads/tp-gpu-r2.2.6-mac
     python3 -I distribute.py --target jump=jump-admin
     ```

   - 另开一个终端登录跳板机（不要在 Claude Code 里做），核对 `tp-jump.zip` 的校验值（第 3.1 节）后执行：

     ```bash
     cd ~/tp-r2.2.6/tp-gpu-kit
     sudo python3 -I claude-side.py jump
     ```

     设定都做完的跳板机会先印出「這一版新增：…」（已经套用过这个限制的印「確認 sshd 已載入…」），要看到「✓ 從 … 只能登入 tp-relay：sshd 已重新載入…」才算完成，然后进入选单，按 Enter 离开。不用重贴代码，用户不用重新开通。
   - 之后从 Claude 服务器不能再登录跳板机的其他账号，已经连着的会话不受影响。
   - 看到「✗」开头的说明（例如 sshd 没有重新载入，或别的设定替同一个来源另外允许了账号）时，照着修正后再执行一次，会再试。
   - 记不清跳板机装的是哪一版时，照这一步做一次也可以：这项限制已经生效的跳板机不会再改它，也不会印「這一版新增」「確認 sshd 已載入」和「✓」那几行，照常进入选单。
   - 在跳板机执行 `sudo sshd -T -C user=root,host=x,addr=<Claude 服务器 IP> | grep allowusers` 核对，应只有 `allowusers tp-relay`。
7. 另外几种情况要告诉 GPU 服务器管理员：
   - 从 R2.2.5 升级、已经放入过数据：那些数据没有放入记录，用户核对时仍要摘要值（在 VM 的 `/var/log/tp-gpu-setup.log` 找得到）。要让用户不用摘要值，用新的名称再放一次。
   - 从 R2.2.1 或更早升级、GPU 宿主机是 Ubuntu 22.04：以后开 VM 维护连线，改用 `README-IT.md`「VM 的維護連線」里第一个网站写两次的指令。
   - 从 R2.2.2 或更早升级、共用的 `/data` 已经有数据集：照 `手冊-GPU伺服器.md`「匯入共用資料」第 4 步补上文件清单，把每个数据集的摘要值给你，你再转给在用的用户。
   - 原来的 Claude 包还没有 `tp env`、用户开始用 `tp env` 以后：每个项目自己的套件环境放在各自的 `/workspace`，占共用的磁盘（装了编译器和中文字体的环境约 1.5 GB），请他照样留意剩余空间；他重建镜像或加装套件后，用到 `tp env` 的项目会提示用户重新执行 `tp env`，请事先通知。

## 10. 测试状态

测试套件只在模拟环境跑：没有连正式的服务器，也没有用真的 GPU、VM 和正式网络。12-18 另在 Claude 服务器上，经正式的跳板机和 Switch 连到一个真实的容器，手动测过 Claude 端的 `tp`、`tp env` 和一部分 Hook 规则（用的是 R2.2.4 的 Claude 包，R2.2.5、R2.2.6 改的 `tp data` 和规则还没有在真实的容器上用过，见 `INSTALL-REVIEW.md`）；GPU 服务器、VM、Switch 和跳板机的安装脚本没有在这次执行。12-22 在一台真实的 VM（Ubuntu 24.04）上执行了 `tp-gpu-export.py check`，结论是「支援」；套用设定包（VM 选 12）、选单 13 的开启和关闭、开机后自动挂上、「放入数据」和容器那一边都还没有在真实的 VM 上做过。R2.2.6 的 GPU 宿主机一步放入和放入记录只用假的 ssh、sudo 做过自动测试，还没有在真实的 GPU 宿主机和 VM 上执行过。所以交给用户用以前要先验收（第 5 节「第一位用户的验收」、第 9 节第 5 步）。`distribute.py` 只在 Linux 上演练过，没在真的 macOS 上跑过，也没经过真实的 SSH 连到其他主机。所以第一次一定先做只读预检，先只开通一位用户，验收通过再开通其他人。测试的细节在 `INSTALL-REVIEW.md`。

不同版本的总包、分发工具和解压目录不要混用。
