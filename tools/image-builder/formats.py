"""Read the fixed Candidate-03 image formats without mounting or opening devices."""
import hashlib
import re
import struct

SECTOR = 512
BOOT = 16384 * SECTOR
STORAGE = 1064960 * SECTOR
DISK_BYTES = STORAGE + (1 << 30)
REGULAR = re.compile(rb"(.+) R \d+ \d+ \d+ \d+ (\d+) (\d+) ([01])\n$")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check(actual, wanted, label):
    if actual != wanted:
        raise ValueError(f"{label}: expected {wanted}, got {actual}")


def pseudo(stream):
    files = {}
    while line := stream.readline():
        if line == b"# START OF DATA - DO NOT MODIFY\n":
            check(stream.readline(), b"#\n", "pseudo delimiter")
            return stream.tell(), files
        match = REGULAR.fullmatch(line)
        if match:
            name, size, offset, sparse = match.groups()
            check(sparse, b"0", "sparse SYSTEM member")
            files[name.decode()] = (int(offset), int(size))
    raise ValueError("Incomplete SquashFS pseudo file")


def cpio(raw):
    files = {}
    pos = 0
    while raw[pos:pos + 6] in (b"070701", b"070702"):
        fields = [int(raw[pos+6+i*8:pos+14+i*8], 16) for i in range(13)]
        name = raw[pos+110:pos+109+fields[11]].decode()
        start = (pos+110+fields[11]+3) & ~3
        size = fields[6]
        if name == "TRAILER!!!":
            return files
        files[name] = (start, size)
        pos = (start+size+3) & ~3
    raise ValueError("Incomplete initramfs")


def kernel_sections(data):
    check(data[:8], b"ANDROID!", "boot envelope")
    page = struct.unpack_from("<I", data, 36)[0]
    check(page, 2048, "page size")
    size = struct.unpack_from("<I", data, 8)[0]
    start = page + (size + page - 1) // page * page
    rd = struct.unpack_from("<I", data, 16)[0]
    return (page, size), (start, rd)


class Fat:
    """Read FAT16 using its cluster chains, including long directory names."""

    def __init__(self, stream, origin):
        self.stream = stream
        self.origin = origin
        stream.seek(origin)
        boot = stream.read(512)
        sector, count, reserved, fats, entries = struct.unpack_from("<HBHBH", boot, 11)
        check(sector, 512, "FAT sector")
        fat_size = struct.unpack_from("<H", boot, 22)[0] * sector
        self.cluster = sector * count
        stream.seek(origin + sector * reserved)
        table = stream.read(fat_size)
        for _ in range(fats - 1):
            check(stream.read(fat_size) == table, True, "FAT mirrors")
        self.table = struct.unpack("<" + "H" * (fat_size // 2), table)
        root = stream.read(entries * 32)
        self.first = stream.tell() - 2 * self.cluster
        self.files = {}
        self.directories = []
        self._directory(root, "")

    def _runs(self, cluster):
        runs, seen = [], set()
        while 2 <= cluster < 0xfff8:
            if cluster in seen or cluster >= len(self.table):
                raise ValueError("Invalid FAT chain")
            seen.add(cluster)
            address = self.first + cluster * self.cluster
            if runs and runs[-1][0] + runs[-1][1] == address:
                runs[-1][1] += self.cluster
            else:
                runs.append([address, self.cluster])
            cluster = self.table[cluster]
        return runs

    def _directory(self, data, prefix):
        lfn = []
        for pos in range(0, len(data), 32):
            row = data[pos:pos+32]
            if row[0] == 0:
                break
            if row[0] == 229:
                lfn = []
                continue
            if row[11] == 15:
                lfn.insert(0, row[1:11] + row[14:26] + row[28:32])
                continue
            short = row[:8].decode("ascii").strip()
            ext = row[8:11].decode("ascii").strip()
            name = (b"".join(lfn).decode("utf-16le").split("\0")[0].rstrip("\uffff")
                    if lfn else short + ("." + ext if ext else ""))
            lfn = []
            if row[11] & 8 or name in (".", ".."):
                continue
            path = (prefix + name).lower()
            runs = self._runs(int.from_bytes(row[26:28], "little"))
            if row[11] & 16:
                self.directories.extend(runs)
                self._directory(self.read_runs(runs), path + "/")
            else:
                self.files[path] = (int.from_bytes(row[28:32], "little"), runs)

    def read_runs(self, runs):
        chunks = []
        for offset, size in runs:
            self.stream.seek(offset)
            chunks.append(self.stream.read(size))
        return b"".join(chunks)

    def read(self, name):
        size, runs = self.files[name]
        return self.read_runs(runs)[:size]

