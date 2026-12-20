"""Wrap a candidate Image.lzo with a verified working Cube boot-v0 envelope."""
from hashlib import sha1, sha256
from pathlib import Path
from struct import pack, pack_into, unpack_from
import sys

base_path, kernel_path, target = map(Path, sys.argv[1:])
base = base_path.read_bytes()
kernel = kernel_path.read_bytes()
if sha256(base).hexdigest() not in {
    "ea4332f1a2bb3b7f724ffe95cd627b88087712a4fab4b3d92b498b272cef8852",
    "5363097070750e5e48321cb4b4cc721c9dc410404c51c893cd9ef23be36b56ef",
    "60bb1d0b5dfb188a275d121c875cb024066944d5b3c9cdee0035ea0b6c141833",
    "d9ffc67b06a5e2247d6b817ed6de07a29d51fb57502cebc9108bedcd94fe9cca",
    "6547f00ef992d49e2d8430052fdbbbbceb915babe970c0fd97d4734161f86cfa",
    "693ba411e8810b97e7b990d40132c25d267e50225912ba9b4f88920833225c3e",
}:
    raise ValueError("unexpected base image")
if not kernel.startswith(bytes.fromhex("894c5a4f000d0a1a0a")):
    raise ValueError("unexpected kernel compression")
page = unpack_from("<I", base, 36)[0]
if page != 2048 or base[:8] != b"ANDROID!":
    raise ValueError("unexpected boot header")


def padded(size):
    return (size + page - 1) // page * page


def parts(image):
    k, r, s = (unpack_from("<I", image, n)[0] for n in (8, 16, 24))
    ro = page + padded(k)
    so = ro + padded(r)
    if so + padded(s) > len(image):
        raise ValueError("truncated image")
    return image[page:page+k], image[ro:ro+r], image[so:so+s], image[ro:]


def identifier(*components):
    h = sha1()
    for part in components:
        h.update(part)
        h.update(pack("<I", len(part)))
    return h.digest()


old_kernel, ramdisk, second, suffix = parts(base)
if base[576:596] != identifier(old_kernel, ramdisk, second):
    raise ValueError("base ID mismatch")
header = bytearray(base[:page])
pack_into("<I", header, 8, len(kernel))
header[576:596] = identifier(kernel, ramdisk, second)
image = header + kernel + bytes(padded(len(kernel))-len(kernel)) + suffix
if parts(image) != (kernel, ramdisk, second, suffix):
    raise ValueError("component round trip failed")
tmp = target.with_suffix(".tmp")
tmp.write_bytes(image)
if tmp.read_bytes() != image:
    raise IOError("output readback failed")
tmp.replace(target)
print(f"boot-v0 {len(image)} bytes, kernel {len(kernel)} bytes, original ramdisk and suffix verified")
print(sha256(image).hexdigest(), target.name)
