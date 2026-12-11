"""Tiny HFS+ volumes built in pure Python, for tests (no mkfs, no mounting).

Enough of HFS+ to look like a Time Machine backup: folders, files in contiguous blocks, and
hard links the way macOS writes them (file links point to "iNode<id>" in the private
"\\0\\0\\0\\0HFS+ Private Data" folder; folder links point to "dir_<id>" in
".HFS+ Private Directory Data\\r"). The whole catalog lives in one 32 KiB leaf node.
"""

import struct

BLOCK = 4096
CAT_NODE = 32768
EXT_NODE = 4096
DATE = 3_400_000_000          # seconds since 1904 (2011)
FILE_PRIVATE = "\0\0\0\0HFS+ Private Data"
DIR_PRIVATE = ".HFS+ Private Directory Data\r"


def _uni(name):
    return struct.pack(">H", len(name)) + name.encode("utf-16-be")


def _key(parent, name):
    body = struct.pack(">I", parent) + _uni(name)
    return struct.pack(">H", len(body)) + body


def _fold(name):
    return "".join("￿" if c == "\0" else c.lower() for c in name)


def _bsd(mode, special=0):
    return struct.pack(">IIBBHI", 501, 20, 0, 0, mode, special)


def _fork(size, start, blocks):
    ext = struct.pack(">II", start, blocks) if blocks else b""
    return struct.pack(">QII", size, 0, blocks) + ext.ljust(64, b"\0")


def _folder(cnid, valence, mode=0o40755, special=0, flags=0):
    return struct.pack(">hHII5I", 1, flags, valence, cnid, *([DATE] * 5)) + _bsd(mode, special) + \
        b"\0" * 32 + struct.pack(">II", 0, 0)


def _file(cnid, fork, ftype=b"\0\0\0\0", creator=b"\0\0\0\0", special=0, flags=0x2):
    user = ftype + creator + b"\0" * 8
    return struct.pack(">hHII5I", 2, flags, 0, cnid, *([DATE] * 5)) + _bsd(0o100644, special) + user + \
        b"\0" * 16 + struct.pack(">II", 0, 0) + fork + _fork(0, 0, 0)


def _thread(kind, parent, name):
    return struct.pack(">hhI", kind, 0, parent) + _uni(name)


def _node(kind, height, records, size):
    body = struct.pack(">IIbBHH", 0, 0, kind, height, len(records), 0)
    offs = []
    for r in records:
        offs.append(len(body))
        body += r + (b"\0" if len(r) % 2 else b"")
    offs.append(len(body))
    assert len(body) + 2 * len(offs) <= size, "catalog too big for one node"
    return body.ljust(size - 2 * len(offs), b"\0") + b"".join(struct.pack(">H", o) for o in reversed(offs))


def _header_node(size, depth, root, leaves, n_leaf_records, total_nodes, max_key, cmp_type, attrs, btype=0):
    head = struct.pack(">HIIIIHHIIHIBBI", depth, root, n_leaf_records, leaves, leaves, size, max_key,
                       total_nodes, 0, 0, 0, btype, cmp_type, attrs) + b"\0" * 64
    map_len = size - 14 - len(head) - 128 - 2 * 4
    used = bytearray(map_len)
    for i in range(total_nodes):
        used[i // 8] |= 0x80 >> (i % 8)
    return _node(1, 0, [head, b"\0" * 128, bytes(used)], size)


def hfsplus(files=None, linked_files=None, file_links=None, linked_dirs=None, dir_links=None, blocks=2048):
    """An HFS+ volume as bytes, laid out the way Time Machine leaves it.

    files:        {"a/b/name": bytes} ordinary files (folders are created on the way)
    linked_files: {key: bytes} hard-linked contents, stored as iNode<id> in the private folder
    file_links:   {"a/b/name": key} file hard links to a linked content
    linked_dirs:  {key: {"rel/name": bytes}} hard-linked folders, stored as dir_<id>
    dir_links:    {"a/b/name": key} folder hard links
    """
    files, linked_files, file_links = files or {}, linked_files or {}, file_links or {}
    linked_dirs, dir_links = linked_dirs or {}, dir_links or {}
    nodes = {(): {"cnid": 2, "kind": "dir", "children": {}}}
    next_id = [16]

    def new(parts, kind, **kw):
        parent = folder(parts[:-1])
        n = nodes[parts] = dict(cnid=next_id[0], kind=kind, children={}, **kw)
        next_id[0] += 1
        parent["children"][parts[-1]] = parts
        return n

    def folder(parts):
        return nodes[parts] if parts in nodes else new(parts, "dir")

    def split(path):
        return tuple(p for p in path.split("/") if p)

    targets = {}
    for key, data in linked_files.items():
        folder((FILE_PRIVATE,))
        cnid = next_id[0]
        targets[("f", key)] = new((FILE_PRIVATE, "iNode%d" % cnid), "file", data=data, link_id=cnid)
    for key, content in linked_dirs.items():
        folder((DIR_PRIVATE,))
        cnid = next_id[0]
        name = (DIR_PRIVATE, "dir_%d" % cnid)
        targets[("d", key)] = new(name, "dir", link_id=cnid)
        for rel, data in content.items():
            new(name + split(rel), "file", data=data)
    for path, data in files.items():
        new(split(path), "file", data=data)
    for path, key in file_links.items():
        new(split(path), "link", to=targets[("f", key)])
    for path, key in dir_links.items():
        new(split(path), "link", to=targets[("d", key)])

    # Data blocks: header block 0, bitmap 1, extents tree 2, catalog 3-18, then file data
    first_data = 3 + CAT_NODE // BLOCK * 2
    data, nxt = {}, first_data
    for n in nodes.values():
        if n["kind"] == "file":
            d = n.get("data") or b""
            nb = (len(d) + BLOCK - 1) // BLOCK
            n["fork"] = _fork(len(d), nxt if nb else 0, nb)
            if nb:
                data[nxt] = d
            nxt += nb
    assert nxt < blocks - 1

    # Catalog records
    recs = []
    for parts, n in nodes.items():
        cnid = n["cnid"]
        if parts == ():
            recs.append((_key(1, "TM"), _folder(2, len(n["children"]))))
            recs.append((_key(2, ""), _thread(3, 1, "TM")))
            continue
        parent = nodes[parts[:-1]]["cnid"]
        name = parts[-1]
        if n["kind"] == "dir":
            special = 2 if "link_id" in n else 0  # link count of a linked folder
            recs.append((_key(parent, name), _folder(cnid, len(n["children"]), special=special)))
            recs.append((_key(cnid, ""), _thread(3, parent, name)))
        elif n["kind"] == "file":
            flags = 0x2 | (0x20 if "link_id" in n else 0)
            recs.append((_key(parent, name), _file(cnid, n["fork"], special=1 if "link_id" in n else 0,
                                                   flags=flags)))
            recs.append((_key(cnid, ""), _thread(4, parent, name)))
        else:
            t = n["to"]
            if t["kind"] == "file":
                rec = _file(cnid, _fork(0, 0, 0), b"hlnk", b"hfs+", special=t["link_id"], flags=0x22)
            else:
                rec = _file(cnid, _fork(0, 0, 0), b"fdrp", b"MACS", special=t["link_id"], flags=0x22)
            recs.append((_key(parent, name), rec))
            recs.append((_key(cnid, ""), _thread(4, parent, name)))

    def sort_key(kr):
        k = kr[0]
        parent = struct.unpack(">I", k[2:6])[0]
        n = struct.unpack(">H", k[6:8])[0]
        return parent, _fold(k[8:8 + 2 * n].decode("utf-16-be"))

    recs.sort(key=sort_key)
    leaf = _node(-1, 1, [k + v for k, v in recs], CAT_NODE)
    cat = _header_node(CAT_NODE, 1, 1, 1, len(recs), 2, 516, 0xCF, 6) + leaf
    ext = _header_node(EXT_NODE, 0, 0, 0, 0, 1, 10, 0, 2, btype=0)

    used = set(range(nxt)) | {blocks - 1}
    bitmap = bytearray(BLOCK)
    for b in used:
        bitmap[b // 8] |= 0x80 >> (b % 8)

    n_files = sum(1 for n in nodes.values() if n["kind"] in ("file", "link"))
    n_dirs = sum(1 for n in nodes.values() if n["kind"] == "dir") - 1
    vh = struct.pack(">2sHI4sI4I5I3IIIQ", b"H+", 4, 0x100, b"10.0", 0, DATE, DATE, DATE, DATE,
                     n_files, n_dirs, BLOCK, blocks, blocks - len(used), nxt, 0, 0, next_id[0], 1, 1)
    vh += b"\0" * 32
    vh += _fork(BLOCK, 1, 1) + _fork(EXT_NODE, 2, 1) + _fork(len(cat), 3, len(cat) // BLOCK)
    vh += _fork(0, 0, 0) + _fork(0, 0, 0)
    assert len(vh) == 512

    img = bytearray(blocks * BLOCK)
    img[1024:1536] = vh
    img[len(img) - 1024:len(img) - 512] = vh
    img[BLOCK:2 * BLOCK] = bitmap
    img[2 * BLOCK:3 * BLOCK] = ext
    img[3 * BLOCK:3 * BLOCK + len(cat)] = cat
    for start, d in data.items():
        img[start * BLOCK:start * BLOCK + len(d)] = d
    return bytes(img)
