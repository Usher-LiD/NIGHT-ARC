# Candidate-03 release audit / 镜像核对记录

GitHub provides the source update. The USB disk without `dovi.ko` has been assembled locally. The redistribution terms of several binaries and the whole-image source inventory are still open. Only the original disk has a hardware boot record. The two disk checksums are distinct. [Original disk](../checksums/NAC-20261206-Candidate-03.img.sha256) · [Disk without the module](../checksums/NAC-20261206-Candidate-03-no-dovi.img.sha256)

去掉 `dovi.ko` 的 Rufus 镜像已在本地生成。启动分区的文件、长文件名记录和原数据簇均已清理，两张 FAT 表一致，第二分区与原盘完全相同。去模块版尚未独立上机验证。GitHub 先提供已核验的源码，整盘分发仍有下述第三方许可和源码清单问题。

## Controller builds / 控制器重建

The storage partition contains three controller revisions. Choosing the matching generators reproduced every executable byte, including the ELF build ID. The historical common builder applied the newest capture generator to all capture targets. Its output matched the LLDV player. The active foreground selects a controller according to the route. [Runtime selection](../src/runtime/foreground.py) · [Verified build script](../src/ce/appliance/build-controller.sh)

之前的哈希差异来自把同一套生成脚本的产物与不同年代的控制器比较。三个选项分别使用实装版本的输入，通过原 GCC 重编及自测。只读 SYSTEM 另有一套备用界面，使用它自己的源文件、OSD 字模和打包时的三处定长日志名称修改。备用程序也已逐字节核对。[备用界面构建](../src/ce/appliance/candidate-03/fallback/build.sh) · [成品文件指纹](component-hashes.tsv)

| Installed file / 安装文件 | Build target / 构建目标 | SHA-256 prefix |
|---|---|---|
| `native` | `build-controller.sh` | `bf51eb4934a0` |
| `native-capture-trial` | `build-controller.sh --capture-trial` | `f48654cc7d19` |
| `player/native-ll422-candidate` | `build-controller.sh --ll422-controller` | `f30a8179c91f` |
| SYSTEM `usr/lib/night-arc/native` | `fallback/build.sh` | `db0e49a3d052` |
| SYSTEM `usr/lib/night-arc/settings-display` | `fallback/build.sh` | `e30bafff9f8d` |

The rebuilt storage settings display, the 81³ mapper and the three LLDV player libraries also match the disk. For the player libraries, point `NAC_UAPI` at the prepared common drivers' `include/uapi`, `NAC_PLACEBO_WORK` at the libplacebo work directory ending in `60ce738d6a4f4550`, and `NIGHT_ARC_CE_TOOLCHAIN` at the CoreELEC toolchain directory. Run the script with Bash and an output directory. The controller and display helpers use Ubuntu's AArch64 GCC 13.3.0 and the static controllers contain the Ubuntu cross libc from `libc6-dev-arm64-cross 2.39-0ubuntu8cross1`. The mapper and `chain.so` use CoreELEC GCC 16.2.0. [Player library build](../src/ce/appliance/candidate-03/build-player-libs.sh) · [libplacebo build](../src/gpu/placebo/build-native-peak.sh)

存储分区的设置显示库、81³ 映射库、LLDV 的显示库、队列接口与 GPU 处理库均已从源码重编对上。LLDV 显示库使用自己那一版设置显示源码。维护时可用各脚本内的 SHA-256 校验直接发现生成目标选错。

## Kernel and board / 内核与设备树

Extract the pinned Linux source and place the pinned Amlogic common drivers under `common_drivers/`. Apply `prepared-tree.patch` once with `patch --fuzz=0 -p1` in that fresh tree. Its 15 affected files were reconstructed from the upstream archives and compared byte for byte with the reference build tree. The Candidate-03 kernel uses the subsequent `--hdr10plus-boot` build path with the supplied kernel configuration and the known USB boot envelope. The recorded final kernel SHA-256 matches the file on the disk. The reference recovery image also matches the official Generic release. [Prepared-tree patch](../src/ce/prepared-tree.patch) · [Kernel build](../src/ce/build-object.sh) · [CoreELEC release](https://github.com/CoreELEC/CoreELEC/releases/tag/22.0-Piers_rc1)

设备树差异以官方 Generic 镜像的 `device_trees/t7_pop1-g_amazon_3rd_gen_cube.dtb` 为起点。使用 `dtc -s -I dtb -O dts` 生成 `gazelle.dts` 再应用补丁，已核对结果与成品反编译所得的全部节点属性一致。包含 HDMI IN、VDIN 写完成中断及 eMMC 时钟设置。内核文件与原构建记录一致，整盘从零重建仍待验证。[设备树补丁](../src/ce/candidate-03-devicetree.patch) · [组件源码归档校验](source-archives.tsv)

## Mali, firmware and recovery / Mali、固件与恢复镜像

| Component / 组件 | Evidence / 核对结果 |
|---|---|
| Mali r44p0 | CoreELEC's recipe copies five vendor libraries. All five installed ELF files match the Git blobs at `2e7fc9325857953a3ced495b752d42e055bc9ddc`. The package tree contains headers and libraries with no accompanying package-wide binary redistribution grant identified. Arm publishes redistribution conditions for covered downloads. Applicability to these particular Amlogic builds remains unverified. [CoreELEC recipe](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/projects/Amlogic-ce/packages/opengl-meson/package.mk) · [Binary tree](https://github.com/CoreELEC/opengl-meson/tree/2e7fc9325857953a3ced495b752d42e055bc9ddc) · [Arm terms](https://developer.arm.com/Downloads/-/Mali%20GPUs%20User-Space%20Binary%20Drivers) |
| Firmware | 837 regular files, including notices, and 66 symbolic links beneath the base firmware directory match the official system. CoreELEC documents its collection as redistributable subject to the respective vendor terms. For example, Realtek supplies terms on redistribution of unmodified firmware and the TechniSat notice specifies the SkyStar USB HD device. [File inventory](firmware-inventory.tsv) · [Collection terms](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/licenses/LicenseRef-Free-to-use.txt) |
| CoreELEC tools | The image contains `ceemmc` and `inject_bl301`. Both match the official image. Their pinned recipes mark the payloads proprietary. Both official tarballs passed their declared SHA-256 checks and each contained only one executable. A redistribution grant applicable to NIGHT ARC has yet to be identified. [ceemmc recipe](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/projects/Amlogic-ce/packages/tools/ceemmc/package.mk) · [inject_bl301 recipe](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/projects/Amlogic-ce/packages/sysutils/inject_bl301/package.mk) |
| `libamcodec.so.0.0` | On-disk SHA-256 `16addd9f506e1cc481cc7a8ea0624b0242bdbe1cd9383c376b70125ee378f3b9` matches the library in the pinned official archive. The recipe marks it proprietary. The archive contains 13 regular files and no separate redistribution notice was identified. [Codec package recipe](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/projects/Amlogic-ce/packages/multimedia/libamcodec/package.mk) |
| `recovery.img` | Identical to the asset in the upstream Generic disk, SHA-256 `4919ed93d4fcb56dbe537c5fd4a1fdc1c4e6846c2b100adf4961aee842f9bed9`. CoreELEC supplies a kernel and initramfs build recipe. [Recovery recipe](https://github.com/CoreELEC/CoreELEC/blob/75626f5a6e955cdee0aa1a4c97b0d8660e1ea1af/projects/Amlogic-ce/packages/aml_recovery/package.mk) |

CoreELEC 的五份 Mali 库、固件目录、两个专用工具及 `libamcodec` 均已对到官方原件。官方固件集合要求遵守各厂商条款。Mali、两个专用工具及 `libamcodec` 仍缺能覆盖 NIGHT ARC 公开再分发的许可依据。系统组件的完整对应源码、所需构建安装脚本及许可证也需随二进制发行落实。

## Base distribution sources / 基础系统源码

CoreELEC's official `scripts/pkgjson` and `scripts/genbuildplan.py --build image` resolved 315 recipes across 367 build and install steps for Amlogic-no.aarch64 at the pinned commit. The inventory lists host and target steps separately within each row and includes 285 upstream source URLs. SHA-256 values in this table come from the recipes. The smaller verified archive list records independent checks on downloaded files. [Official build inputs](upstream-build-packages.tsv) · [Verified archives](source-archives.tsv)

上游参考清单包含构建主机用的工具，以及后来从 NIGHT ARC 移除的 Kodi 等组件。查具体版本、许可证或源码地址时可按包名检索。核对 Candidate-03 实际装入了哪些文件，仍应以成品分区为准。[上游构建清单](upstream-build-packages.tsv)
