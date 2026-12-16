"""Disks kept by Windows File History, which renames every version it copies (ADR 0010).

File History stores `disk-s001.vmdk` as `disk-s001 (2015_06_10 09_00_00 UTC).vmdk`, once per
version. A VMDK split in pieces then loses its structure: its descriptor names pieces that no
longer exist, and each piece has its own list of copy dates. What ties them together again is the
modification time, which File History keeps: the pieces of one state of the disk were closed
together, seconds apart, when the virtual machine stopped.
"""

import os
import re

# 'name (2015_06_10 09_00_00 UTC).ext'
VERSION = re.compile(r"^(.+) \((\d{4}_\d\d_\d\d \d\d_\d\d_\d\d) UTC\)(\.[^.]*)?$")
PIECE = re.compile(r"(?i)^(.*)-(flat|s\d{3}|f\d{3}|delta|sesparse)\.vmdk$")

SAME_STATE_S = 60       # pieces of one state are closed within this many seconds of each other
DESCRIPTOR_LAG_S = 300  # the descriptor may be written a little after the pieces


def original_name(name):
    """('disk.vmdk', '2015_06_10 09_00_00') for a File History version, else (name, None)."""
    m = VERSION.match(name)
    return (m.group(1) + (m.group(3) or ""), m.group(2)) if m else (name, None)


def is_vmdk_version(name):
    orig, stamp = original_name(name)
    return stamp is not None and orig.lower().endswith(".vmdk") and not orig.lower().endswith("-ctk.vmdk")


class DiskState:
    """One state of a virtual disk: its descriptor and the version of each piece that belongs to it.

    `key` is the file that stands for the state in the inventory: its first piece or, for a disk in a
    single file, that file."""

    def __init__(self, disk, mtime, descriptor, pieces, missing, size, paths):
        self.disk, self.mtime, self.descriptor = disk, mtime, descriptor
        self.pieces, self.missing = pieces, missing     # {original name, lower case: path}, [names]
        self.size, self.paths = size, paths             # paths: every copy of this state's files
        self.key = pieces[min(pieces)] if pieces else descriptor


def vmdk_states(files):
    """The states of every VMDK disk among the File History versions of one folder.

    files: (path, name, size, mtime) of the folder's files; other files are ignored. Copies of the
    same version (same piece, same modification time) count once."""
    disks = {}
    for path, name, size, mtime in files:
        if not is_vmdk_version(name):
            continue
        orig, stamp = original_name(name)
        m = PIECE.match(orig)
        disk = (m.group(1) + ".vmdk") if m else orig
        d = disks.setdefault(disk.lower(), {"name": disk, "pieces": [], "descriptors": []})
        d["pieces" if m else "descriptors"].append((mtime or 0, stamp, orig.lower(), path, size or 0))
    out = []
    for _, d in sorted(disks.items()):
        descriptors = sorted(d["descriptors"])
        names = {p[2] for p in d["pieces"]}
        for group in _together(sorted(d["pieces"] or descriptors)):
            end = group[-1][0]
            pieces, size = {}, 0
            for _, _, orig, path, n in group:
                if orig not in pieces:
                    pieces[orig] = path
                    size += n
            if not names:
                out.append(DiskState(d["name"], end, group[0][3], {}, [], group[0][4], [g[3] for g in group]))
                continue
            before = [x for x in descriptors if x[0] <= end + DESCRIPTOR_LAG_S]
            # Versions of the descriptor differ only in the content identifier.
            desc = before[-1][3] if before else descriptors[0][3] if descriptors else None
            out.append(DiskState(d["name"], end, desc, pieces, sorted(names - set(pieces)), size,
                                 [g[3] for g in group]))
    return out


def _together(files):
    """Split a list sorted by modification time where two neighbours are too far apart."""
    groups = []
    for f in files:
        if groups and f[0] - groups[-1][-1][0] <= SAME_STATE_S:
            groups[-1].append(f)
        else:
            groups.append([f])
    return groups


def folder_states(folder):
    """vmdk_states of a folder on disk."""
    files = []
    with os.scandir(folder) as it:
        for e in it:
            if is_vmdk_version(e.name):
                st = e.stat()
                files.append((e.path, e.name, st.st_size, st.st_mtime))
    return vmdk_states(files)
