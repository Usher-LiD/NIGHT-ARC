"""Maintainer-only recipe creation from audited donor and candidate. No raw disk delta."""
import argparse
import json
import re
import zipfile
from pathlib import Path
from formats import BOOT, STORAGE, SECTOR, Fat, check, cpio, digest, file_hash, kernel_sections, pseudo

TARGET = "794b23c6fb236639f38c4d5b5cfee00da399ca633071a0fd34dc9127e3637308"
DEPENDENCY = "19c62cd590987bd322e95f5dd5df1517722fa702b4bbb6f329130dfb3563da78"


class Recipe:
    def __init__(self, directory):
        self.directory = directory
        self.blobs = {}
        self.parts = {}

    def blob(self, label, data):
        key = digest(data)
        if key not in self.blobs:
            self.blobs[key] = label
            (self.directory / key).write_bytes(data)
        return ["blob", key]

    def add(self, container, offset, length, source, start=0):
        if length:
            self.parts.setdefault(container, []).append([offset, length, source, start])

    def layout(self, container, raw, allowed=None):
        """Only filesystem metadata/padding may remain. Block numbers are checked separately."""
        parts = self.parts[container]
        end = 0
        gaps = []
        for pos, size, _, _ in sorted(parts + [[len(raw), 0, [], 0]]):
            if pos < end or pos + size > len(raw):
                raise ValueError(f"Overlapping {container} ranges at {pos}")
            if end < pos:
                gaps.append((end, pos))
            end = pos + size
        for left, right in gaps:
            for pos in range(left, right, 65536):
                chunk = raw[pos:min(right, pos+65536)]
                if not any(chunk):
                    continue
                if allowed:
                    for off in range(0, len(chunk), 512):
                        unit = chunk[off:off+512]
                        if any(unit) and not (allowed(pos+off) and allowed(pos+off+len(unit)-1)):
                            for i, byte in enumerate(unit):
                                if byte and not allowed(pos+off+i):
                                    raise ValueError(f"Unclassified {container} bytes at {pos+off+i}")
                self.add(container, pos, len(chunk), self.blob(container + " metadata", chunk))
        parts.sort(key=lambda row: row[0])


def public_edid(data):
    result = bytearray(data)
    for m in re.finditer(b"\x00\xff{6}\x00", data):
        start = m.start()
        block = result[start:start+128]
        check(sum(block) % 256, 0, "input EDID checksum")
        block[12:16] = bytes(4)
        for pos in range(54, 126, 18):
            if block[pos:pos+5] == b"\x00\x00\x00\xff\x00":
                block[pos+5:pos+18] = b"NIGHT ARC\n   "
        block[127] = -sum(block[:127]) % 256
        result[start:start+128] = block
    return bytes(result)


def make(a, ref, out):
    out.mkdir(parents=True, exist_ok=False)
    r = Recipe(out)
    disk = a / "NAC-20261206-Candidate-03-no-dovi.img"
    check(file_hash(disk), TARGET, "reference disk")
    check(file_hash(ref / "official-raw.img"), DEPENDENCY, "donor disk")
    with (ref / "official-raw.img").open("rb") as base, disk.open("rb") as target:
        donor = Fat(base, BOOT)
        fat = Fat(target, BOOT)
        donor_hash = {digest(donor.read(k)): k for k in donor.files}
        donor_kernel = donor.read("kernel.img")
        kernel = fat.read("kernel.img")
        first, rd = kernel_sections(kernel)
        k, size = first
        r.add("kernel", k, size, r.blob("NAC Linux Image.lzo", kernel[k:k+size]))
        r.add("kernel", *rd, ["file", "ramdisk.zst"])
        r.layout("kernel", kernel)
        donor_cpio = (ref / "donor.cpio").read_bytes()
        raw = (ref / "target.cpio").read_bytes()
        source_entries = cpio(donor_cpio)
        for name,(offset,length) in cpio(raw).items():
            if not length:
                continue
            start, size = source_entries[name]
            data = raw[offset:offset+length]
            source = ["file","donor.cpio"]
            if data != donor_cpio[start:start+size]:
                if name not in ("usr/sbin/e2fsck", "usr/bin/busybox"):
                    raise ValueError("unreviewed initramfs file " + name)
                source = r.blob(name, data)
                start = 0
            r.add("cpio",offset,length,source,start)
        r.layout("cpio",raw)

        # Hash each regular logical file, including fragments, before choosing its origin.
        with (ref / "win-donor.pseudo").open("rb") as ds, (ref / "win-target.pseudo").open("rb") as ts:
            db, de = pseudo(ds)
            tb, te = pseudo(ts)
            ts.seek(0)
            r.add("pseudo",0,tb,r.blob("SYSTEM inode and path metadata",ts.read(tb)))
            donors = {}
            for n,(off,length) in de.items():
                ds.seek(db+off)
                donors[digest(ds.read(length))] = (n, db+off)
            for n,(off,length) in te.items():
                if not length:
                    continue
                ts.seek(tb+off)
                chunk = ts.read(length)
                same = donors.get(digest(chunk))
                if same:
                    src = ["file","donor.pseudo"]
                    start = same[1]
                else:
                    if chunk.startswith(b"\x7fELF") and n not in (
                            "usr/lib/night-arc/native","usr/lib/night-arc/settings-display"):
                        raise ValueError("unreviewed SYSTEM executable " + n)
                    if not chunk.startswith(b"\x7fELF"):
                        chunk.decode("utf8")
                    src = r.blob(n,chunk)
                    start = 0
                r.add("pseudo",tb+off,length,src,start)
            r.parts["pseudo"].sort()
            font = de["usr/share/kodi/media/Fonts/arial.ttf"]

        # Only explicitly reviewed changed boot files may originate in the release.
        for name,(length,runs) in fat.files.items():
            if name.endswith("dovi.ko"):
                raise ValueError(name)
            value = fat.read(name)
            if name in ("system","kernel.img"):
                source = ["file", "SYSTEM" if name == "system" else "kernel.img"]
            elif digest(value) in donor_hash:
                source = ["fat",donor_hash[digest(value)]]
            else:
                allowed = {"config.ini","resolution.ini","system.md5","oemsplash-1080.png",
                           "dtb.xml","dtb.img","kernel.img.md5","remote.conf","remote.conf.config"}
                if name not in allowed:
                    raise ValueError("unreviewed boot file " + name)
                source = r.blob(name,value)
            done = 0
            for pos,allocated in runs:
                count = min(length-done,allocated)
                r.add("flash",pos,count,source,done)
                done += count
            check(done,length,name)
        # Allow MBR, FAT headers and directories. File slack and all free clusters must be zero.
        first_data = fat.first + 2*fat.cluster
        def flash_meta(pos):
            return pos < 512 or BOOT <= pos < first_data or any(x <= pos < x+n for x,n in fat.directories)
        target.seek(0)
        r.layout("flash",target.read(STORAGE),flash_meta)

    ext = json.loads((ref/"extents.json").read_text())
    storage = bytearray((a/"storage.ext4").read_bytes())
    changed = {}
    edit_manifest = "/nac-file-owner/a1h-cec-20261206/development.sha256"
    def extract(desc):
        value = bytearray(desc["size"])
        for logical, block, count in desc["runs"]:
            off = logical*4096
            n = min(count*4096,len(value)-off)
            value[off:off+n] = storage[block*4096:block*4096+n]
        return bytes(value)

    for n in ext:
        if n.endswith(("/candidate-sink.bin","/port1-candidate.bin")):
            old = extract(ext[n])
            changed[n] = (old, public_edid(old))
    old_manifest = extract(ext[edit_manifest])
    new_manifest = old_manifest
    for n,(old,new) in changed.items():
        before = (digest(old)+"  "+n.rsplit("/",1)[-1]).encode()
        check(new_manifest.count(before),1,n)
        new_manifest = new_manifest.replace(before,(digest(new)+"  "+n.rsplit("/",1)[-1]).encode())
    changed[edit_manifest] = (old_manifest,new_manifest)
    journal_offset = int.from_bytes(storage[1024+224:1024+228],"little")
    check(journal_offset,8,"journal inode")
    # Verified clean filesystem, every nonzero residual block must be classified metadata.
    groups = []
    for group in range(8):
        gdt = 4096+64*group
        pointers = [int.from_bytes(storage[gdt+i:gdt+i+4],"little") for i in (0,4,8)]
        base = group*32768
        groups.extend([(pointers[0],1),(pointers[1],1),(pointers[2],512)])
        if group in (0,1,3,5,7):
            groups.append((base,129))
    for parent in ("ext-metadata-blocks.json",):
        groups.extend(json.loads((ref/parent).read_text()))
    with zipfile.ZipFile(ref/"numpy.whl") as wheel:
        for n,desc in ext.items():
            value = extract(desc)
            if n in changed:
                value = changed[n][1]
            if not value:
                continue
            start = 0
            if "/overlay-numpy-2.4.6/" in n:
                member = n.split("/overlay-numpy-2.4.6/")[1]
                check(digest(wheel.read(member)),digest(value),member)
                src = ["wheel",member]
            elif n.endswith("/ui.ttf"):
                check(digest(value) in donors,True,n)
                src = ["file","donor.pseudo"]
                start = db + font[0]
            else:
                if not (n.startswith(("/.config/system.d/","/.config/night-arc-wifi/",
                                     "/.config/nac-gpu-clock/","/nac-file-owner/a1h-cec-20261206/"))):
                    raise ValueError("unreviewed storage path " + n)
                src = r.blob(n,value)
            for logical,block,count in desc["runs"]:
                off = logical*4096
                size = min(count*4096,len(value)-off)
                r.add("storage",block*4096,size,src,start+off)
                if n in changed:
                    storage[block*4096:block*4096+size] = value[off:off+size]
    def ext_meta(pos):
        block=pos//4096
        return any(first <= block < first+count for first,count in groups)
    r.layout("storage",storage,ext_meta)
    h = __import__("hashlib").sha256()
    with disk.open("rb") as f:
        for _ in range(STORAGE//(1<<20)):
            h.update(f.read(1<<20))
    h.update(storage)
    recipe = {"parts":r.parts,"sizes":{"flash":STORAGE,"kernel":len(kernel),"cpio":len(raw),
              "pseudo":(ref/"win-target.pseudo").stat().st_size,"storage":len(storage)},
              "public_sha256":h.hexdigest(),"system_sha256":file_hash(a/"SYSTEM"),
              "kernel_sha256":digest(kernel),"storage_sha256":digest(storage)}
    (out/"recipe.json").write_text(json.dumps(recipe,separators=(",",":")),encoding="utf-8")
    (out/"origins.json").write_text(json.dumps(r.blobs,indent=2)+"\n",encoding="utf-8")
    print("Public disk",h.hexdigest(),"unique project/metadata objects",len(r.blobs))


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for key in ("audit","reference","out"):
        p.add_argument(key,type=Path)
    args=p.parse_args()
    make(args.audit,args.reference,args.out)

