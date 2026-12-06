# Windows 一键生成 Candidate-03 刷机镜像

[English](README.md) · [下载 Windows 制镜工具](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder)

1. 使用 64 位 Windows 10 或 11，在发行页的 **Assets** 中下载 **NIGHT-ARC-Candidate-03-Windows.zip**。完整解压到可写目录，所在盘至少留 **7 GiB**。Windows 需要自带 `curl.exe`。
2. 双击 **Build.cmd**。首次运行需要联网。工具从 CoreELEC 官方 GitHub 下载固定版本 22.0-Piers_rc1 的 Amlogic-no.aarch64 Generic 镜像，校验压缩包和裸盘 SHA-256。其余构建工具及 NumPy 包也从各自上游下载并校验。全程使用普通用户权限，Python 和 SquashFS 工具在构建目录内运行。
3. 出现 **Verified SHA-256** 后，取 **output/NIGHT-ARC-Candidate-03-public-no-dovi.img**。大小为 1,619,001,344 字节，SHA-256 为 `040b28eaac920669b0d15c920ac884ff37bf054421e4947017e3d3a8c110aa55`。再次双击会校验已有成品；若同名成品校验失败，请移走后重跑。已通过校验的下载文件可复用。
4. 在 Rufus 中选这个 IMG 和**备用 U 盘**。写入会清空所选设备，请核对盘符和容量。三代 Cube（gazelle）的 USB 启动条件见原帖。[Rufus](https://rufus.ie/zh/) · [XDA 刷机原帖](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/)

5. 如需使用实测配置中的杜比模块，写完 U 盘后下载 CoreELEC 原帖附件，改名为 `dovi.ko`，复制到 U 盘启动分区根目录，与 `kernel.img` 放在一起。[下载模块](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko) · [核对 SHA-256](https://github.com/Usher-LiD/NIGHT-ARC/blob/main/docs/NIGHT-ARC-Candidate-03-README.md)

工具包提供 NAC 改动、分区结构和制镜配方。Mali 库、固件、编解码库、CoreELEC 专用工具和系统字体均从用户电脑上的官方原盘读取。NAC 项目源码见同一发行标签，构建所用的依赖源码补充包也在该发行页。

公开盘已移除 `dovi.ko`，并清除了两份开发用 EDID 样本里的显示器序列号。内核和只读 SYSTEM 与 Candidate-03 一致。此前的实机记录来自带杜比模块的配置；公开制镜版的冷启动和 Dolby 功能仍需另外上机验证。[杜比模块说明](https://github.com/Usher-LiD/NIGHT-ARC/blob/candidate-03-windows-builder/docs/DEVELOPMENT.md#dolby-module)

