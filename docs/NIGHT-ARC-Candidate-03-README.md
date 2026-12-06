# NIGHT ARC Candidate-03 · USB setup / U 盘刷写与杜比模块

## 简体中文

1. 使用已满足 USB 启动条件的第三代 Fire TV Cube（gazelle）。从发行页下载 `NIGHT-ARC-Candidate-03-Windows.zip`，完整解压，双击 `Build.cmd`。工具会下载并校验官方 CoreELEC，在 `output` 目录生成 IMG。[Windows 工具](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder) · [XDA 设备原帖](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/)
2. 用 Rufus 把 IMG 写入备用 U 盘。写入会清空所选 U 盘。Rufus 显示完成后，如果需要复现 Candidate-03 的杜比测试配置，再下载下面的模块。[Rufus](https://rufus.ie/zh/) · **[下载杜比模块（CoreELEC 原帖附件）](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko)**
3. 将下载的文件重命名为 **`dovi.ko`**。打开 U 盘上包含 `kernel.img`、`dtb.img` 和 `SYSTEM` 的启动分区，把文件复制到这三个文件旁边。假设盘符为 `E:`，目标就是 **`E:\dovi.ko`**。如 Windows 提示格式化另一个分区，请选“取消”。
4. 安全弹出 U 盘并用于启动 Cube。系统中的文件位置是 `/flash/dovi.ko`。下面的 SHA-256 来自此前实测原盘，已与上游附件逐字节核对。原帖列有两个版本，请选 **`5.15_2.6_dovi_patched_fix_fel.ko`**。[CoreELEC 发布原帖](https://discourse.coreelec.org/t/fel-amlogic-no-support/58631/1)

## English

1. Use a third-generation Fire TV Cube (gazelle) prepared for USB boot. Download and extract `NIGHT-ARC-Candidate-03-Windows.zip`, then double-click `Build.cmd`. It verifies the official CoreELEC download and creates the IMG in `output`. [Windows builder](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder) · [Original XDA device guide](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/)
2. Write the IMG to a spare USB drive with Rufus. Writing erases the selected drive. Once Rufus finishes, download the module if you want the Dolby module used in the Candidate-03 hardware tests. [Rufus](https://rufus.ie/) · **[Download the Dolby module from the CoreELEC forum](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko)**
3. Rename the downloaded file to **`dovi.ko`**. On the USB drive, open the boot partition containing `kernel.img`, `dtb.img` and `SYSTEM`. Copy the module alongside them. For drive letter `E:`, the destination is **`E:\dovi.ko`**. If Windows offers to format the other partition, select **Cancel**.
4. Eject the drive and boot the Cube. The file appears as `/flash/dovi.ko`. On the upstream post, select **`5.15_2.6_dovi_patched_fix_fel.ko`**. Its bytes match the module on the tested Candidate-03 disk. [CoreELEC release post](https://discourse.coreelec.org/t/fel-amlogic-no-support/58631/1)

## SHA-256

| File / 文件 | Bytes / 字节 | SHA-256 |
|---|---:|---|
| `dovi.ko` | 471,896 | `f6c26659a255447685ceac9441e399c999b1fae9c6435c48d70e14a14dd7f8f7` |
| `NIGHT-ARC-Candidate-03-public-no-dovi.img` | 1,619,001,344 | `040b28eaac920669b0d15c920ac884ff37bf054421e4947017e3d3a8c110aa55` |

Windows PowerShell · substitute your USB drive letter / 请替换为实际 U 盘盘符

```powershell
Get-FileHash -Algorithm SHA256 -LiteralPath 'E:\dovi.ko'
```
