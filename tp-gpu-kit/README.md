# tp-gpu-kit R2.1.2

R2.1.2 只提供原有的交互式 GPU 开发工作流。可直接使用 `tp run` 运行自己的程序、`tp sh` 打开终端、`tp bg` 启动长任务，并使用同步、日志和结果下载。保留原项目的 `TPGPU1` 交接码格式。

**完整压缩包仅供独立管理和代码复核。运行 Claude Code 的服务器只接收 `packages/tp-claude.zip`。** 已经打好五个角色包，无需选择运行方式。复核人员请先读 `REVIEW.md`。

## 首次部署

Mac 管理包请先看外层 README。使用分发脚本时建议先选 3 进行只读预检，再选 1 分发。各角色进入 `~/tp-r2.1.2/tp-gpu-kit` 运行自己的安装入口。VM 的目录和交接指令以 GPU 宿主机提示为准。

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
python3 -I build-roles.py --out ../tp-r2.1.2-release
(cd ../tp-r2.1.2-release && sha256sum -c SHA256SUMS)
```

## 开通与使用

1. 跳板和 Claude 服务器分别管理。网络管理员独立确认来源。Claude 端应当只有本人使用的转发凭据和容器访问权，不持有跳板或后端的管理密钥、代理、资产台账、共享日志及控制台权限。
2. 跳板产生 JUMP，Switch 回传 SWITCH。跳板管理员独立确认入口归属、解析结果、NAT 和主机指纹，向 Claude 管理员提供 SITE。应使用中性的跳板名称和账号名称。优先使用固定地址。
3. 后端管理员在 Switch、GPU 宿主机、VM 各自的安装程序中输入相同的 GPU VPN 私网 IPv4。镜像在构建机制作，传到 GPU 端后核对 SHA-256。按照角色手册配置 VM、GPU 直通、规则和容器。镜像文件放在 GPU 角色目录之外。
4. Claude 管理员安装专用包，接收 SITE。用户本人运行 `python3 -I /opt/tp-gpu/install-tp.py`，将 USER 交给跳板管理员。跳板发 APPLY 给 VM，VM 发 GRANT 给 Switch 登记后转给跳板。跳板核实容器主机密钥，向用户发 ACCESS。用户再运行个人安装程序完成配置。
5. 用不含敏感资料的小型测试项目验证 `tp info`、`tp sync`、`tp run`、`tp sh`、`tp bg`、`tp wait`、`tp log`、`tp ps` 和 `tp pull`。终端使用 `tp sh`。`tp sh "命令"` 不同步文件，`tp run "命令"` 先同步再执行。更多用法见 `手冊-用戶.md`。

所有交接码均能解码，校验和不能证明来源。SWITCH、GRANT、真实后端配置、完整运维输出及截图只保存在可信管理端。容器中的任意命令可以返回所读到的内容，因此不能把位置敏感资料、原始资产标签或管理日志放进容器可读的项目、数据集、挂载和镜像。

## 更新与维护

- **已部署的环境**。保全旧版、密钥及工作数据，核对角色、历史 SSH 配置、备份、日志和现有授权。先在独立副本中验证。相容的 `TPGPU1` 允许复用已通过检查的进度。若使用其他协议、存在旧路由或身份不明，先停止。R2.1.2 不会自动将其他协议的现有账号扩大为交互权限。勿删除状态标记来跳过检查。
- **升级顺序**。分别使用新角色包。VM 按提示选 12 套用更新，核实用户镜像已重建、容器已重启，检查后再开通。Claude 端按提示更新 `/opt/tp-gpu`，用户再运行个人安装程序。仅替换客户端不能改变服务端授权。
- **换址**。后端分别在 `gpu`、`vm` 和 `switch` 角色参数后加 `--set-server`，宿主机选 4，Switch 选 9，核对 VM 交接码和跳板通道。预留中断时间。
- **维护**。先由普通管理连接检查任务。VM 菜单 7 先确认停机，核实容器已停止，再打开维护代理并按提示更新。关闭所有维护连接并核对规则后，使用普通管理连接按需选 11 恢复，选 5 检查。代理与工作负载同时存在时，守护程序可能停掉工作负载。

其余手册供相应管理员参考。`README-IT.md` 保留原架构的技术背景。实机验收以 `REVIEW.md` 为准。
