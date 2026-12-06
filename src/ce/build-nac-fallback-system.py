"""Repack the pinned CoreELEC SYSTEM, changing only the fallback logger's names."""
import hashlib
import mmap
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


BASE = Path(__file__).resolve().parent
ORIGINAL = BASE / "night-arc-SYSTEM.squashfs"
OUTPUT = BASE / "nac-SYSTEM.squashfs"
PIN = "21f594299d724f1badeb9142c1ab3e153e79d3398709719e8bdd00c8393d6ae6"
NATIVE = b"usr/lib/night-arc/native"
REGULAR = re.compile(rb"(.*) R (\d+ [0-7]+ \d+ \d+) (\d+) (\d+) ([01])")
LABELS = (b"OPEN_CE_SETTINGS", b"OSD_KEY visible=%d page=%d settings=%d\n",
          b"OSD_ACTIVE fb=%u width=%u height=%u\n")


def exported(image, pseudo):
    subprocess.run(["unsquashfs", "-pf", pseudo, image], stdout=subprocess.DEVNULL, check=True)
    metadata = []
    regular = {}
    with pseudo.open("rb") as f:
        for line in f:
            if line == b"# START OF DATA - DO NOT MODIFY\n":
                break
            match = REGULAR.fullmatch(line.rstrip(b"\n"))
            if match:
                name, attrs, size, offset, sparse = match.groups()
                regular[name] = (int(size), int(offset), int(sparse))
                metadata.append((name, b"R", attrs, size))
            else:
                metadata.append((line,))
        if f.readline() != b"#\n" or NATIVE not in regular:
            raise ValueError("Unexpected SquashFS export format")
        data_start = f.tell()
    return sorted(metadata), regular, data_start


def content_hash(buffer, entry, data_start, image, name):
    size, offset, sparse = entry
    if sparse:
        data = subprocess.check_output(["unsquashfs", "-cat", image, os.fsdecode(name)])
        if len(data) != size:
            raise ValueError(f"Incomplete sparse file {name!r}")
        return hashlib.sha256(data).digest()
    return hashlib.sha256(memoryview(buffer)[data_start + offset:data_start + offset + size]).digest()


def build():
    with ORIGINAL.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != PIN:
            raise ValueError("Unexpected starting SYSTEM")
    with tempfile.TemporaryDirectory(prefix="nac-system-") as tmp:
        work = Path(tmp)
        src, dst = work / "original.pseudo", work / "result.pseudo"
        before, files, first = exported(ORIGINAL, src)
        size, offset, sparse = files[NATIVE]
        native = subprocess.check_output(["unsquashfs", "-cat", ORIGINAL, os.fsdecode(NATIVE)])
        changed = native
        for suffix in LABELS:
            old = b"LUMA_" + suffix + b"\0"
            if changed.count(old) != 1:
                raise ValueError(f"Missing or ambiguous fallback label {suffix!r}")
            changed = changed.replace(old, b"NAC_" + suffix + b"\0\0")
        if sparse or len(native) != size or len(changed) != size or b"LUMA_" in changed:
            raise ValueError("Unexpected fallback ELF layout")
        with src.open("r+b") as f:
            f.seek(first + offset)
            if f.read(size) != native:
                raise ValueError("Unexpected fallback data offset")
            f.seek(first + offset)
            f.write(changed)
        empty = work / "empty"
        empty.mkdir()
        candidate = work / "SYSTEM"
        time = subprocess.check_output(["unsquashfs", "-mkfs-time", ORIGINAL], text=True).strip()
        root, = (row[0].split() for row in before if row[0].startswith(b"/ D "))
        _, _, root_time, mode, uid, gid = [field.decode() for field in root]
        subprocess.run(["mksquashfs", empty, candidate, "-pf", src, "-noappend", "-no-progress",
                        "-comp", "lzo", "-b", "524288", "-no-xattrs", "-processors", "4",
                        "-root-time", root_time, "-root-mode", mode, "-root-uid", uid, "-root-gid", gid,
                        "-mkfs-time", time], check=True, stdout=subprocess.DEVNULL)
        after, result, second = exported(candidate, dst)
        if before != after or files.keys() != result.keys():
            old, new = set(before), set(after)
            raise ValueError(f"Repack metadata differs: removed {len(old-new)} {sorted(old-new)[:4]!r}, "
                             f"added {len(new-old)} {sorted(new-old)[:4]!r}")
        with src.open("rb") as a, dst.open("rb") as b:
            with mmap.mmap(a.fileno(), 0, access=mmap.ACCESS_READ) as x, mmap.mmap(b.fileno(), 0, access=mmap.ACCESS_READ) as y:
                for name, entry in files.items():
                    if content_hash(x, entry, first, ORIGINAL, name) != content_hash(y, result[name], second, candidate, name):
                        raise ValueError(f"Repack changed content of {name!r}")
        with tempfile.NamedTemporaryFile(dir=BASE, delete=False) as out:
            staged = Path(out.name)
        try:
            shutil.copyfile(candidate, staged)
            with candidate.open("rb") as a, staged.open("rb") as b:
                digest = hashlib.file_digest(a, "sha256").hexdigest()
                if hashlib.file_digest(b, "sha256").hexdigest() != digest:
                    raise ValueError("Incomplete output copy")
            staged.replace(OUTPUT)
        finally:
            staged.unlink(missing_ok=True)
        print(f"{len(files)} regular file contents verified; fallback logger updated; {digest}  {OUTPUT.name}")


if __name__ == "__main__":
    build()
