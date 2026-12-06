"""Build a reproducible two-partition recovery archive of the verified Cube daily release."""
import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile


CE = Path(__file__).resolve().parent
INPUTS = CE / "nac-daily-inputs-a1h.tar.gz"
# Hash of sorted names, modes, content hashes and symbolic link targets.
INPUT_SHA = "8c4c20c387c9ccb1b9d49c1cf27b0bb8cb34f2b7c3a424b7a236887b2eb0801d"
FLASH = {
    "SYSTEM": ("nac-SYSTEM.squashfs", "923bbfd3fd1ea843c4c421058f59610474c8cd7f9107157dc4ca93f598d7cf1e"),
    "kernel.img": ("nac-hdr10plus-boot.img", "d9ffc67b06a5e2247d6b817ed6de07a29d51fb57502cebc9108bedcd94fe9cca"),
    "dtb.img": ("cube-emmc-fixed800-trial.dtb", "14b5cbe0a113d2254d9afb8b738a47777727a59af8003cc1e4afa89050bbd6ba"),
}


def entry(name, size, mode):
    member = tarfile.TarInfo(name)
    member.mode, member.size = mode, size
    return member


def read_inputs():
    files, links, modes = {}, {}, {}
    with tarfile.open(INPUTS, "r|gz") as archive:
        for member in archive:
            if member.isdir():
                continue
            name = member.name
            path = PurePosixPath(name)
            if (not path.parts or path.parts[0] not in ("flash", "storage") or
                    ".." in path.parts or str(path) != name or name in modes):
                raise ValueError(f"Unexpected input path {name}")
            modes[name] = member.mode
            if member.isfile():
                files[name] = archive.extractfile(member).read()
            elif member.issym():
                links[name] = member.linkname
            else:
                raise ValueError(f"Unsupported member {name}")
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    listing = "".join(f"{name} {modes[name]:o} {digest}\n"
                      for name, digest in sorted((hashes | links).items()))
    if hashlib.sha256(listing.encode()).hexdigest() != INPUT_SHA:
        raise ValueError("Daily release inputs differ from the verified installation")
    for name, target in links.items():
        if not target.startswith("/storage/.config/system.d/") or target[1:] not in files:
            raise ValueError(f"Unresolved service link {name}")
    return files, modes, hashes, links


def verify_archive(path, hashes, modes, links):
    seen = set()
    with tarfile.open(path, "r|gz") as archive:
        for member in archive:
            name = member.name
            if name in seen or member.mode != modes.get(name):
                raise ValueError(f"Unexpected archive member or mode {name}")
            seen.add(name)
            if name in links:
                if not member.issym() or member.linkname != links[name]:
                    raise ValueError(f"Broken service link {name}")
            elif not member.isfile() or hashlib.file_digest(archive.extractfile(member), "sha256").hexdigest() != hashes[name]:
                raise ValueError(f"Content verification failed for {name}")
    if seen != set(modes):
        raise ValueError("Incomplete recovery archive")


def package(output):
    files, modes, hashes, links = read_inputs()
    images = {}
    for name, (filename, pin) in FLASH.items():
        member = "flash/" + name
        images[member] = CE / filename
        modes[member], hashes[member] = 0o755, pin
    # A relative link also resolves when STORAGE is mounted off-device for recovery.
    links = {name: "../" + PurePosixPath(target).name for name, target in links.items()}
    files["SHA256SUMS"] = "".join(f"{digest}  {name}\n" for name, digest in sorted(hashes.items())).encode()
    modes["SHA256SUMS"] = 0o644
    hashes["SHA256SUMS"] = hashlib.sha256(files["SHA256SUMS"]).hexdigest()
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        with staged.open("wb") as raw, gzip.GzipFile(fileobj=raw, filename="", mode="wb", compresslevel=1, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w|") as archive:
                for name in sorted(modes):
                    if name in images:
                        with images[name].open("rb") as fh:
                            archive.addfile(entry(name, os.fstat(fh.fileno()).st_size, modes[name]), fh)
                    elif name in links:
                        member = entry(name, 0, modes[name])
                        member.type, member.linkname = tarfile.SYMTYPE, links[name]
                        archive.addfile(member)
                    else:
                        archive.addfile(entry(name, len(files[name]), modes[name]), io.BytesIO(files[name]))
        verify_archive(staged, hashes, modes, links)
        staged.replace(output)
    finally:
        staged.unlink(missing_ok=True)
    print(f"Verified {len(hashes)-1} payload files and {len(links)} service links: {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    package(parser.parse_args().output)
