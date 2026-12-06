# Build a Candidate-03 USB image on Windows

[简体中文](README.zh-CN.md) · [Download the Windows builder](https://github.com/Usher-LiD/NIGHT-ARC/releases/tag/candidate-03-windows-builder)

1. On 64-bit Windows 10 or 11, download **NIGHT-ARC-Candidate-03-Windows.zip** from the release assets. Extract the entire ZIP to a writable folder on a drive with **7 GiB free**. Use a Windows installation with the built-in `curl.exe`.
2. Double-click **Build.cmd**. The first run needs internet access. It downloads CoreELEC 22.0-Piers_rc1 Generic for Amlogic-no.aarch64 from CoreELEC's GitHub release. It verifies the compressed download and the raw disk, and downloads the pinned tools and NumPy wheel directly from their publishers. Python and SquashFS tools run from the build directory with ordinary user permissions.
3. Wait for **Verified SHA-256**. The file to use is **output/NIGHT-ARC-Candidate-03-public-no-dovi.img** (1,619,001,344 bytes). Its SHA-256 is `040b28eaac920669b0d15c920ac884ff37bf054421e4947017e3d3a8c110aa55`. A repeated run verifies an existing result. If a file with the same name fails verification, move it aside and run again. Verified downloads can be reused.
4. Select that IMG and a **spare USB drive** in Rufus. Check the device and capacity before starting, as writing erases that drive. Check Cube 3 (gazelle) USB boot prerequisites in the device guide. [Rufus](https://rufus.ie/) · [Original XDA guide](https://xdaforums.com/t/usb-emmc-bootable-os-coreelec-22-beta2-for-firetv-3nd-gen-cube-gazelle.4800618/)

5. To use the Dolby module from the tested configuration, download the linked CoreELEC attachment after flashing. Rename it `dovi.ko`, then copy it to the root of the USB boot partition beside `kernel.img`. [Download the module](https://discourse.coreelec.org/uploads/short-url/wJROeCGU0FOTRm8FsZ0MoO9ZF5G.ko) · [Check the SHA-256](https://github.com/Usher-LiD/NIGHT-ARC/blob/main/docs/NIGHT-ARC-Candidate-03-README.md)

The project ZIP contains the NAC additions and disk-layout recipe. Mali libraries, firmware, the codec library, CoreELEC-specific tools and the system font come from the verified official image on your computer. Source for the NAC changes is in the GitHub tag. The same release provides the matching dependency-source supplement.

The public disk omits `dovi.ko` and clears the monitor serial numbers in two bench EDID samples. Its kernel and read-only SYSTEM match Candidate-03. The previously tested hardware configuration included a Dolby module. A cold boot and Dolby performance on the freshly generated public disk still need independent hardware confirmation. [Dolby module notes](https://github.com/Usher-LiD/NIGHT-ARC/blob/candidate-03-windows-builder/docs/DEVELOPMENT.md#dolby-module)

