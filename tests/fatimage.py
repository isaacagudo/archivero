"""Tiny FAT16 disk images built in pure Python, for tests (no mkfs, no mounting).

Only what the tests need: 8.3 names, folders at any depth, files stored in contiguous
clusters, and an optional MBR partition table around the file system.
"""

import struct

SECTOR = 512


def _short(name):
    base, _, ext = name.upper().partition(".")
    assert 0 < len(base) <= 8 and len(ext) <= 3, "8.3 names only: %r" % name
    return base.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")


def _entry(name, attr, cluster, size, date=(2009, 7, 14, 10, 30, 0)):
    raw = name.encode("ascii").ljust(11) if name in (".", "..") else _short(name)
    y, mo, d, h, mi, s = date
    fdate = ((y - 1980) << 9) | (mo << 5) | d
    ftime = (h << 11) | (mi << 5) | (s // 2)
    return struct.pack("<11sBBBHHHHHHHI", raw, attr, 0, 0, ftime, fdate, fdate, 0, ftime, fdate,
                       cluster, size)


def fat16(files, sectors=16384):
    """A FAT16 file system as bytes. files: {"DIR/SUB/NAME.EXT": bytes}."""
    spc, reserved, nfats, root_entries = 1, 1, 2, 512
    clusters_est = sectors
    fat_sectors = (clusters_est * 2 + SECTOR - 1) // SECTOR
    root_sectors = root_entries * 32 // SECTOR
    data_start = reserved + nfats * fat_sectors + root_sectors
    n_clusters = (sectors - data_start) // spc
    assert 4085 <= n_clusters < 65525
    cluster_bytes = spc * SECTOR

    # Tree of folders
    tree = {(): {}}
    for path, data in files.items():
        parts = tuple(path.split("/"))
        for i in range(1, len(parts)):
            tree.setdefault(parts[:i], {})
            tree[parts[:i - 1]][parts[i - 1]] = parts[:i]
        tree[parts[:-1]][parts[-1]] = data

    fat = [0xFFF8, 0xFFFF]
    data_area = {}
    next_cluster = [2]

    def alloc(payload):
        n = max(1, (len(payload) + cluster_bytes - 1) // cluster_bytes)
        first = next_cluster[0]
        for i in range(n):
            c = first + i
            while len(fat) <= c:
                fat.append(0)
            fat[c] = c + 1 if i < n - 1 else 0xFFFF
            data_area[c] = payload[i * cluster_bytes:(i + 1) * cluster_bytes].ljust(cluster_bytes, b"\0")
        next_cluster[0] += n
        return first

    def write_dir(key, parent_cluster):
        entries = tree[key]
        # Folders need their cluster before their parent's entries are written.
        n_entries = len(entries) + (2 if key else 0)
        own = None
        if key:
            own = next_cluster[0]
            alloc(b"\0" * max(n_entries * 32, 1))
        body = b""
        if key:
            body += _entry(".", 0x10, own, 0) + _entry("..", 0x10, parent_cluster or 0, 0)
        for name, val in sorted(entries.items()):
            if isinstance(val, tuple):
                sub = write_dir(val, own)
                body += _entry(name, 0x10, sub, 0)
            else:
                c = alloc(val) if val else 0
                body += _entry(name, 0x20, c, len(val))
        if key:
            first = own
            n = max(1, (n_entries * 32 + cluster_bytes - 1) // cluster_bytes)
            for i in range(n):
                data_area[first + i] = body[i * cluster_bytes:(i + 1) * cluster_bytes].ljust(cluster_bytes, b"\0")
            return own
        return body

    root = write_dir((), None)
    assert len(root) <= root_entries * 32

    boot = bytearray(SECTOR)
    boot[0:3] = b"\xEB\x3C\x90"
    boot[3:11] = b"MSWIN4.1"
    struct.pack_into("<HBHBHHBHHHII", boot, 11, SECTOR, spc, reserved, nfats, root_entries, sectors, 0xF8,
                     fat_sectors, 32, 64, 0, 0)
    struct.pack_into("<BBBI11s8s", boot, 36, 0x80, 0, 0x29, 0x12345678, b"NO NAME    ", b"FAT16   ")
    boot[510:512] = b"\x55\xAA"

    fat_bytes = b"".join(struct.pack("<H", v) for v in fat).ljust(fat_sectors * SECTOR, b"\0")
    img = bytearray(sectors * SECTOR)
    img[0:SECTOR] = boot
    for i in range(nfats):
        off = (reserved + i * fat_sectors) * SECTOR
        img[off:off + len(fat_bytes)] = fat_bytes
    off = (reserved + nfats * fat_sectors) * SECTOR
    img[off:off + len(root)] = root
    for c, payload in data_area.items():
        off = (data_start + (c - 2) * spc) * SECTOR
        img[off:off + cluster_bytes] = payload
    return bytes(img)


def mbr_disk(partitions, start=2048):
    """A disk with an MBR partition table: partitions is a list of file system images (bytes)."""
    table = b""
    body = []
    lba = start
    for fs in partitions:
        n = len(fs) // SECTOR
        table += struct.pack("<B3sB3sII", 0, b"\0\0\0", 0x06, b"\0\0\0", lba, n)
        body.append((lba, fs))
        lba += n + 2048
    mbr = bytearray(SECTOR)
    mbr[446:446 + len(table)] = table
    mbr[510:512] = b"\x55\xAA"
    disk = bytearray(lba * SECTOR)
    disk[0:SECTOR] = mbr
    for at, fs in body:
        disk[at * SECTOR:at * SECTOR + len(fs)] = fs
    return bytes(disk)


def vdi(disk, block=1024 * 1024):
    """A dynamic VirtualBox VDI holding `disk`; all-zero blocks are left unallocated."""
    n = (len(disk) + block - 1) // block
    blocks, bmap = [], []
    for i in range(n):
        b = disk[i * block:(i + 1) * block].ljust(block, b"\0")
        if b.count(0) == block:
            bmap.append(0xFFFFFFFF)
        else:
            bmap.append(len(blocks))
            blocks.append(b)
    off_blocks = 0x200
    off_data = (off_blocks + 4 * n + SECTOR - 1) // SECTOR * SECTOR
    h = bytearray(off_blocks)
    h[0:40] = b"<<< Oracle VM VirtualBox Disk Image >>>\n"
    struct.pack_into("<II", h, 0x40, 0xBEDA107F, 0x00010001)
    struct.pack_into("<III", h, 0x48, 0x180, 1, 0)
    struct.pack_into("<II", h, 0x154, off_blocks, off_data)
    struct.pack_into("<QIIII", h, 0x170, len(disk), block, 0, n, len(blocks))
    table = struct.pack("<%dI" % n, *bmap)
    return bytes(h) + table.ljust(off_data - off_blocks, b"\0") + b"".join(blocks)


def sparsebundle(path, disk, band=1024 * 1024):
    """Write `disk` as a macOS sparse bundle folder: Info.plist, token and bands/<hex>; all-zero bands
    are left out, as macOS does for blocks never written."""
    import os
    import plistlib
    os.makedirs(os.path.join(path, "bands"), exist_ok=True)
    info = {"CFBundleInfoDictionaryVersion": "6.0", "band-size": band, "bundle-backingstore-version": 1,
            "diskimage-bundle-type": "com.apple.diskimage.sparsebundle", "size": len(disk)}
    for name in ("Info.plist", "Info.bckup"):
        with open(os.path.join(path, name), "wb") as f:
            plistlib.dump(info, f)
    open(os.path.join(path, "token"), "wb").close()
    for i in range(0, len(disk), band):
        chunk = disk[i:i + band]
        if chunk.count(0) != len(chunk):
            with open(os.path.join(path, "bands", "%x" % (i // band)), "wb") as f:
                f.write(chunk.rstrip(b"\0") if i + band >= len(disk) else chunk)


def vmdk_extent(data):
    """One sparse VMDK extent (a piece of a split disk) holding `data`; all-zero grains are left out."""
    grain, per_table = 64 * 1024, 512
    sectors = (len(data) + SECTOR - 1) // SECTOR
    n = (len(data) + grain - 1) // grain
    tables = (n + per_table - 1) // per_table
    dir_sectors, table_sectors = (tables * 4 + SECTOR - 1) // SECTOR, per_table * 4 // SECTOR
    copies = [1, 1 + dir_sectors + tables * table_sectors]     # redundant directory, then the main one
    overhead = (copies[1] + dir_sectors + tables * table_sectors + 127) // 128 * 128
    entries, grains = [], []
    for i in range(n):
        g = data[i * grain:(i + 1) * grain].ljust(grain, b"\0")
        if g.count(0) == grain:
            entries.append(0)
        else:
            entries.append(overhead + len(grains) * 128)
            grains.append(g)
    entries += [0] * (tables * per_table - n)
    h = struct.pack("<4sIIQQQQIQQQB4sH", b"KDMV", 1, 3, sectors, 128, 0, 0, per_table, copies[0], copies[1],
                    overhead, 0, b"\n \r\n", 0).ljust(SECTOR, b"\0")
    meta = b""
    for at in copies:
        meta += struct.pack("<%dI" % tables, *(at + dir_sectors + t * table_sectors for t in range(tables))
                            ).ljust(dir_sectors * SECTOR, b"\0")
        meta += struct.pack("<%dI" % len(entries), *entries)
    return (h + meta).ljust(overhead * SECTOR, b"\0") + b"".join(grains)


def vmdk_descriptor(extents, cid, parent_cid=0xFFFFFFFF, parent=None):
    """The text descriptor of a split VMDK. extents: [(sectors, file name)]."""
    lines = ["# Disk DescriptorFile", "version=1", 'encoding="windows-1252"', "CID=%08x" % cid,
             "parentCID=%08x" % parent_cid, 'isNativeSnapshot="no"', 'createType="twoGbMaxExtentSparse"']
    if parent:
        lines.append('parentFileNameHint="%s"' % parent)
    lines += ["", "# Extent description"] + ['RW %d SPARSE "%s"' % e for e in extents]
    lines += ["", "# The Disk Data Base", "#DDB", "", 'ddb.adapterType = "lsilogic"', ""]
    return "\n".join(lines).encode()
