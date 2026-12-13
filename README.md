# cloud-hosts-setup

## tp-gpu-kit R2.1.2

[下载 Mac 管理包](releases/tp-gpu-r2.1.2-mac.zip?raw=true) · [首次部署指南](tp-gpu-r2.1.2-mac/README.md) · [安装复核记录](tp-gpu-r2.1.2-mac/INSTALL-REVIEW.md)

在管理用 Mac 上解压下载的 ZIP，或从仓库直接进入 [tp-gpu-r2.1.2-mac](tp-gpu-r2.1.2-mac/) 目录。请保留同目录下的分发脚本和总包。每台目标机只接收对应的角色包。

原始文件 `tp-gpu-r2.1.2-mac.zip` 的 SHA-256 为 `cf2fcf7a2a706e17bfb0ae20f67d2cc1d4d7aa331bdd62f5df880623176db772`。

### 源码与验证

[tp-gpu-kit](tp-gpu-kit/) 目录包含本版总包展开后的源码、角色手册、测试和[五个角色包](tp-gpu-kit/packages/)。在仓库根目录执行以下命令可核对文件完整性。回归测试和重新构建步骤见[复核说明](tp-gpu-kit/REVIEW.md)。

```sh
cd tp-gpu-kit
shasum -a 256 -c MANIFEST.sha256
(cd packages && shasum -a 256 -c SHA256SUMS)
```
