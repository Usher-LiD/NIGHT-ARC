# Candidate-03 · Development / 开发与验收

[English overview](../README.md) · [中文导读](../README.zh-CN.md)

## Reference platform / 开发平台

| Item / 项目 | Reference / 实际环境 |
|---|---|
| Host / 主机 | Windows, PowerShell, Git for Windows, WSL2 Ubuntu 24.04 LTS x86-64 |
| Target / 目标 | Amazon Fire TV Cube 3 (gazelle), Amlogic T7 / POP1-G, ARM64, Mali-G52, USB boot |
| OS build / 系统 | CoreELEC 22.0-Piers_rc1 Amlogic-no.aarch64, build `75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af`, with the NIGHT ARC foreground and Linux 5.15.196 changes |
| Tools / 工具 | CoreELEC cross toolchain, LLVM kernel build, AArch64 GCC 13.3.0 for the native controller, Meson, Ninja, SquashFS tools |
| Renderer / 渲染器 | OpenGL ES / EGL on Mali, libplacebo v7.387.0 (`275f7dea27924cdd34ab2e6c20e448b6bc4fab65`), native scene statistics, 81³ LUT; 900 MHz GPU development profile |
| Bench / 主要实机 | External CoreELEC source, Philips 27M2N6800ML, USB keyboard and Bluetooth remote. Tests with other displays and disc players have narrower coverage. / 外挂 CE、飞利浦显示器、USB 键盘及蓝牙遥控器。其他播放机、电视与投影仅覆盖部分组合。 |

[CoreELEC build tree](https://github.com/CoreELEC/CoreELEC/tree/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af) · [Linux tree](https://github.com/CoreELEC/linux-amlogic/tree/968a93c28223f72ff94e706eabb0277292bac878) · [Amlogic common drivers](https://github.com/CoreELEC/common_drivers/tree/4dbe1c27ae176fde4c1cbef7506618fd7f62b976) · [libplacebo upstream](https://github.com/haasn/libplacebo/tree/275f7dea27924cdd34ab2e6c20e448b6bc4fab65) · [StreamBox driver implementation consulted during development](https://github.com/aml-streambox/common_drivers/tree/9baca1e54f68c1e87b46da807772247f914fdb24)

## Source layout / 源码目录

- [src/runtime](../src/runtime) holds the text runtime extracted from the shipping storage partition, including the 10-/12-bit readers, foreground, HDMI status, EDID, CEC, web console and the field logger. / 来自成品分区的文本程序，包含读帧器、前台、EDID、CEC、网页和现场记录器。
- [src/ce](../src/ce) holds the capture, release and route patches, original build scripts and controller templates. [src/controller-base](../src/controller-base) contains the controller's C source and DRM headers. Legacy diagnostic identifiers in build inputs help verify source provenance. / 提供内核补丁、构建脚本和原生控制器输入，保留必要的历史标识以便核对。
- [src/gpu/placebo](../src/gpu/placebo) contains the mapper, scene statistics integration, 12-bit unpack shaders, cross file and build recipe. The libplacebo patch comes from the build whose shared library exactly matches the installed binary. / 包含映射器、统计接入、12-bit 解包和交叉构建配置，补丁取自与实装库哈希相同的构建目录。

To inspect the renderer, check out the pinned libplacebo revision with its submodules. The native build helper expects the checkout at `$NIGHT_ARC_PL_BUILD/v7.387.0` and the CoreELEC toolchain at `$NIGHT_ARC_CE_TOOLCHAIN`. Run `bash src/gpu/placebo/build-native-peak.sh` in Ubuntu after installing Meson and Ninja. The controller builder accepts `NAC_CONTROLLER_BASE` and `NAC_UAPI`. The kernel helper uses a private Linux mount namespace over an already configured CoreELEC kernel tree. These are component build recipes. A clean-room rebuild of the whole disk has not been verified.

复核渲染器时，按固定提交检出 libplacebo 并初始化其子模块，通过上述两个环境变量指定源码和工具链。原生控制器使用仓库内的基础源码和 CoreELEC 内核 UAPI。内核增量构建脚本需要已有配置的树及私有挂载命名空间。当前公开的是组件构建方法，仍需完成整盘从零重建验证。

All three controller binaries on the storage partition now reproduce byte for byte. The former mismatch came from comparing one generated controller against other build targets. The fallback controller in SYSTEM also has its own source revision. Build targets, checksums, the firmware inventory and distribution status are in the [Candidate-03 release audit](CANDIDATE-03.md).

存储分区里的三个控制器已分别重编，与对应成品逐字节一致。此前比较时混用了不同的生成目标。SYSTEM 里的备用控制器也已找回对应版本。各构建入口、校验值、固件清单及公开发行状态见 [Candidate-03 核对记录](CANDIDATE-03.md)。

## Hardware evidence / 实机记录

| Test | Result / 结果 |
|---|---|
| 4K24 mapped image | A horizontal-mirror marker moved the projected content, and shrinking the native layer left the mapped picture full screen. / 镜像标记随映射画面移动，缩小底层原生画面后映射画面仍铺满全屏。 |
| Fixed-scene curve A/B | On the reference monitor, BT.2390 made the face and wall brighter than Spline while bright blind slats remained distinguishable. This is one scene and one display. / 同一帧人脸、白墙和百叶窗对照中，BT.2390 较亮，亮缝仍可区分。 |
| 4K24 motion | One 90 s acceptance window recorded 2,158 consecutive page flips and no adjacent display repeats. / 一次 90 秒验收窗口连续翻页 2,158 次，未见相邻重复刷新。 |
| Input loss / menu return | Prior mapping tests covered unplug/replug, menu return, same-boot re-entry and DMA-BUF counts. Candidate-03 booted on USB, restored the menu and OSD, and recovered after a manual handshake on the Philips. / 已测映射中拔插、退片再进及缓冲回收；Candidate-03 在飞利浦上重新握手后菜单与 OSD 自动恢复。 |
| Field work still needed | Blu-ray 4K50 input lock, Epson hot-plug recovery on real hardware, long films, AVR-specific lip sync and other display firmware. / 蓝光机 4K50 输入失锁、爱普生实机热插拔、整片长测，以及不同功放和显示设备的音画延迟仍欢迎复测。 |

<a id="dolby-module"></a>

## USB image and Dolby module / 镜像与杜比模块

The enabled preload service calls the CoreELEC Dolby loader at boot. The module on the tested Candidate-03 USB drive matches the 471,896-byte `5.15_2.6_dovi_patched_fix_fel.ko` attachment on the CoreELEC forum. After Rufus finishes, rename the attachment to `dovi.ko` and copy it beside `kernel.img`. [Direct download](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko) · [USB instructions and SHA-256](NIGHT-ARC-Candidate-03-README.md) · [Boot service](../src/system-base/usr/lib/systemd/system/opentee_linuxdriver.service) · [Loader](../src/system-base/usr/lib/coreelec/dovi-loader)

实测原盘所用模块已与 CoreELEC 论坛首帖的 `5.15_2.6_dovi_patched_fix_fel.ko` 附件逐字节核对。Rufus 写盘完成后改名为 `dovi.ko`，复制到 U 盘启动分区，与 `kernel.img` 放在一起。加载器会在开机时尝试载入。[直接下载](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko) · [刷盘后操作与 SHA-256](NIGHT-ARC-Candidate-03-README.md)

Candidate-03 was tested with a `dovi.ko` on the boot partition. Its embedded license identifier is `AML`. The CoreELEC loader in this image tries `/storage/.config/dovi.ko`, `/flash/dovi.ko` and `/storage/dovi.ko` before its device-firmware fallback. For a legally obtained module compatible with this Cube and kernel, the USB boot partition root corresponds to `/flash`. See the third-generation device guide for prerequisites. This project does not host the module. TV-led passthrough and LLDV mapping without it have not been established by an A/B hardware test.

实测原盘的启动分区含 `dovi.ko`，内部许可证标记为 `AML`。镜像内加载器会依次尝试以上三个位置，然后尝试设备固件。自行合法取得与三代 Cube 和此内核匹配的模块时，放在 U 盘启动分区根目录即对应 `/flash/dovi.ko`。三代设备准备与 USB 刷写见原帖；本项目不托管模块，也尚未完成去模块的 TV-LED／LLDV 对照实测。[XDA original USB installation thread / XDA 刷机原帖](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/)

The [Windows builder](../tools/image-builder/README.md) obtains the official base on the user’s PC and reconstructs the public USB disk. The source preview and original image checksum are public. Public binary distribution is pending a matching source inventory for the entire image and review of separate firmware, recovery-image and Mali userspace distribution terms. The original SHA-256 applies to the previously tested USB disk only.

[Windows 制镜工具](../tools/image-builder/README.zh-CN.md) 在用户电脑上读取官方原盘，生成公开版 USB 镜像。源码及历史原盘校验值可公开取得。公开可刷镜像前，仍需对齐整盘所含组件的对应源码，并核实固件、恢复镜像和 Mali 用户态库各自的再分发条件。原盘校验值只适用于此前已验证的那份整盘文件。

## Licensing / 许可证

NIGHT ARC project contributions in this source snapshot are offered under GPL-2.0-or-later, to the extent the maintainer owns the rights. Individual file notices and upstream terms take precedence for their respective portions. Linux-derived contributions follow the applicable kernel file's license; libplacebo retains its LGPL-2.1-or-later terms. The documentation and diagrams created for this project are included under the same project license. Retain copyright, modification and license notices when redistributing.

本仓库中维护者有权授权的 NIGHT ARC 原创代码、文档和原创示意图采用 GPL-2.0-or-later。Linux、libplacebo、DRM 头文件以及其他第三方材料遵守各自文件和上游的许可证。再分发时保留版权、修改说明和许可证文本。整盘二进制还涉及相应版本的完整源码、接口、构建与安装脚本，以及各独立组件的再分发条件。[GPL v2](../COPYING) · [LGPL text](../LICENSES/libplacebo.txt) · [GNU guidance on source and binaries](https://www.gnu.org/licenses/gpl-faq.html#SourceAndBinaryOnDifferentSites)

The CoreELEC recipe classifies the installed Mali userspace package as `nonfree`. Module removal alone does not settle the distribution terms of this separate component. / CoreELEC 配方将 Mali 用户态包标为 `nonfree`，其分发条件仍需独立核实。[Pinned package recipe](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/projects/Amlogic-ce/packages/opengl-meson/package.mk)
