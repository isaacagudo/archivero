"""Disk images read in place, never extracted: raw images (dd, img, also cut in pieces .001…),
gzip-compressed ones (dd.gz), virtual machine disks (VMDK, VHD/VHDX, QCOW2, VDI), EWF (E01) and
macOS sparse bundles (Time Machine network backups).

Every kind is a *source* with read_at(offset, n) and a size: raw files directly, VDI and split
raw images by small readers here, VMDK (sparse, stream-optimized, flat, split, snapshots),
VHD/VHDX, QCOW2 and E01 through the libyal bindings (pyvmdk, pyvhdi, pyqcow, pyewf).

A disk image holds a partition table and file systems, which can only be read with random
access. Raw images are files on disk, so they are opened directly. A gzip stream has no
random access, so the first read builds a *seek index* (indexed_gzip, the zran technique):
every `image_gz_spacing_mb` of uncompressed data it keeps a 32 KiB checkpoint of the
decompressor. With it, any offset is reached by decompressing at most one spacing. The
index lives in a cache folder on the local disk (about 1 MB per GiB of image at the default
32 MiB spacing), never next to the source, so a second command starts where the first one
left off. Nothing of the image itself is ever written anywhere.

The Sleuth Kit (pytsk3) reads the partition table (MBR, GPT, Apple, BSD) and each file system
it knows (NTFS, FAT, exFAT, ext2/3/4, HFS+, ISO 9660, UFS); APFS volumes are read with
libfsapfs (their current files; encrypted volumes and snapshots are not read). Only allocated
files are listed: deleted files and file system metadata ($MFT…) are not members. A file or
folder reached through several hard links is listed once, so a Time Machine backup on HFS+,
where every snapshot links to the same unchanged files and folders, counts each version of a
file once.

Members are read in the order they sit on the image, so hashing a whole image is close to one
sequential pass even through gzip.
"""

import bisect
import hashlib
import io
import os
import plistlib
import struct
import time
from collections import OrderedDict

from . import filehistory
from .util import human

BLOCK = 1024 * 1024          # read-cache granularity
CACHE_BLOCKS = 64            # 64 MiB of decompressed image kept in memory
HEAD = 64 * 1024

# NTFS metadata files at the root of the volume (not user content).
NTFS_META = {"$mft", "$mftmirr", "$logfile", "$volume", "$attrdef", "$bitmap", "$boot", "$badclus",
             "$secure", "$upcase", "$extend", "$quota", "$objid", "$reparse"}


class ImageError(Exception):
    pass


def _mod(name):
    try:
        return __import__(name)
    except (ImportError, OSError):
        return None


def have_tsk():
    return _mod("pytsk3") is not None


def have_indexed_gzip():
    return _mod("indexed_gzip") is not None


def looks_like_disk(head):
    """Does this start of a stream look like a disk or a file system? (first 64 KiB)"""
    if len(head) >= 512 and head[510:512] == b"\x55\xaa":
        return "mbr_or_boot_sector"
    if head[512:520] == b"EFI PART":
        return "gpt"
    if head[:2] == b"ER" and head[512:514] == b"PM":
        return "apple_partition_map"
    if len(head) > 1082 and head[1080:1082] == b"\x53\xef":
        return "ext"
    if head[1024:1026] in (b"H+", b"HX"):
        return "hfs+"
    if head[32769:32774] == b"CD001":
        return "iso9660"
    return None


# ------------------------------------------------------------------ seekable sources

def index_dir(cfg):
    d = cfg.get("image_index_dir") or ""
    if d == "-":
        return None
    if not d:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        d = os.path.join(base, "archivero", "gzindex")
    return d


def _index_path(cfg, path):
    d = index_dir(cfg)
    if not d:
        return None
    st = os.stat(path)
    key = hashlib.blake2b(("%s\0%d\0%d" % (os.path.abspath(path), st.st_size, int(st.st_mtime))).encode(),
                          digest_size=12).hexdigest()
    return os.path.join(d, key + ".gzidx")


class GzipImage:
    """Random access to a gzip stream through a seek index (indexed_gzip), saved between runs."""

    def __init__(self, path, cfg, progress=None):
        ig = _mod("indexed_gzip")
        if ig is None:
            raise ImageError("reading inside a compressed disk image needs indexed_gzip "
                             "(pip install \"archivero[images]\")")
        self.path = path
        self.idx = _index_path(cfg, path)
        self.raw = open(path, "rb")
        self.f = ig.IndexedGzipFile(fileobj=self.raw, spacing=int(cfg.get("image_gz_spacing_mb", 32)) * BLOCK,
                                    readbuf_size=4 * BLOCK, buffer_size=4 * BLOCK)
        self._saved_points = 0
        if self.idx and os.path.isfile(self.idx):
            try:
                self.f.import_index(self.idx)
                self._saved_points = len(self._points())
            except Exception:
                self._saved_points = 0  # unreadable index: it is built again
        try:
            self.size = self._find_size(progress)
        except Exception:
            self.close()
            raise

    def _points(self):
        try:
            return list(self.f.seek_points())
        except Exception:
            return []

    def _find_size(self, progress):
        """Uncompressed size. The first time this decompresses the whole stream once, which also builds the
        seek index; the progress is reported and the index is saved even if the run is interrupted. With a
        saved index, only the part after its last checkpoint is decompressed."""
        total = os.path.getsize(self.path)
        pts = self._points()
        pos = max(p[0] for p in pts) if pts else 0
        self.f.seek(pos)
        t0, c0 = time.time(), self.raw.tell()
        try:
            while True:
                chunk = self.f.read(16 * BLOCK)
                if not chunk:
                    break
                pos += len(chunk)
                if progress:
                    cpos = self.raw.tell()
                    progress("indexing %s · %s of image · %.0f%% of the file · %.1f MB/s" % (
                        os.path.basename(self.path), human(pos), 100.0 * cpos / max(total, 1),
                        (cpos - c0) / 1048576 / max(time.time() - t0, 0.001)))
            return pos
        finally:
            self.save()

    def save(self):
        if not self.idx:
            return
        n = len(self._points())
        if n <= self._saved_points:
            return
        os.makedirs(os.path.dirname(self.idx), exist_ok=True)
        tmp = self.idx + ".tmp"
        try:
            self.f.export_index(tmp)
            os.replace(tmp, self.idx)
            self._saved_points = n
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def read_at(self, off, n):
        self.f.seek(off)
        return self.f.read(n)

    def close(self):
        try:
            self.save()
            self.f.close()
        finally:
            self.raw.close()


class RawImage:
    def __init__(self, path):
        self.f = open(path, "rb")
        self.size = os.fstat(self.f.fileno()).st_size

    def read_at(self, off, n):
        self.f.seek(off)
        return self.f.read(n)

    def save(self):
        pass

    def close(self):
        self.f.close()


class SplitRawImage:
    """A raw image cut in numbered pieces (disk.dd.001, .002…), read as one."""

    def __init__(self, path):
        base, num = path[:-3], path[-3:]
        if not num.isdigit():
            raise ImageError("not a numbered piece: %s" % path)
        self.parts = []
        i, width = int(num), len(num)
        while os.path.isfile(base + str(i).zfill(width)):
            p = base + str(i).zfill(width)
            self.parts.append((p, os.path.getsize(p)))
            i += 1
        self.starts, pos = [], 0
        for _, size in self.parts:
            self.starts.append(pos)
            pos += size
        self.size = pos
        self._open = {}

    def _f(self, i):
        f = self._open.get(i)
        if f is None:
            f = self._open[i] = open(self.parts[i][0], "rb")
        return f

    def read_at(self, off, n):
        out = []
        i = max(0, bisect.bisect_right(self.starts, off) - 1)
        while n > 0 and i < len(self.parts):
            f = self._f(i)
            f.seek(off - self.starts[i])
            b = f.read(min(n, self.parts[i][1] - (off - self.starts[i])))
            if not b:
                break
            out.append(b)
            off += len(b)
            n -= len(b)
            i += 1
        return b"".join(out)

    def save(self):
        pass

    def close(self):
        for f in self._open.values():
            f.close()


class SparseBundleImage:
    """A macOS sparse bundle (x.sparsebundle/, also Time Machine's network backups): the disk cut in
    fixed-size band files under bands/, named by their number in hexadecimal. A band that was
    never written is missing and reads as zeros."""

    def __init__(self, path):
        info = None
        for name in ("Info.plist", "Info.bckup"):
            try:
                with open(os.path.join(path, name), "rb") as f:
                    info = plistlib.load(f)
                break
            except (OSError, ValueError, plistlib.InvalidFileException):
                continue
        if not isinstance(info, dict) or "band-size" not in info or "size" not in info:
            raise ImageError("not a sparse bundle (no readable Info.plist)")
        self.dir = os.path.join(path, "bands")
        self.band, self.size = int(info["band-size"]), int(info["size"])
        if self.band <= 0:
            raise ImageError("bad band size in Info.plist")
        for probe in (os.path.join(path, "token"), os.path.join(self.dir, "0")):
            try:
                with open(probe, "rb") as f:
                    if f.read(8) == b"encrcdsa":
                        raise ImageError("encrypted sparse bundle: it needs its password, not supported yet")
            except OSError:
                pass
        self._f = OrderedDict()

    def _band(self, i):
        f = self._f.get(i, False)
        if f is False:
            try:
                f = open(os.path.join(self.dir, "%x" % i), "rb")
            except FileNotFoundError:
                f = None
            self._f[i] = f
            if len(self._f) > 32:
                old = self._f.popitem(last=False)[1]
                if old:
                    old.close()
        else:
            self._f.move_to_end(i)
        return f

    def read_at(self, off, n):
        out = []
        end = min(off + n, self.size)
        while off < end:
            i, o = divmod(off, self.band)
            k = min(end - off, self.band - o)
            f = self._band(i)
            b = b""
            if f is not None:
                f.seek(o)
                b = f.read(k)
            out.append(b.ljust(k, b"\0"))
            off += k
        return b"".join(out)

    def save(self):
        pass

    def close(self):
        for f in self._f.values():
            if f:
                f.close()


class VdiImage:
    """VirtualBox VDI (fixed or dynamic): a header, a block map and the allocated blocks."""

    SIGNATURE = 0xBEDA107F

    def __init__(self, path):
        self.f = open(path, "rb")
        try:
            h = self.f.read(0x200)
            if len(h) < 0x188 or struct.unpack_from("<I", h, 0x40)[0] != self.SIGNATURE:
                raise ImageError("not a VirtualBox VDI image")
            if struct.unpack_from("<I", h, 0x44)[0] >> 16 != 1:
                raise ImageError("unsupported VDI version")
            off_blocks, self.off_data = struct.unpack_from("<II", h, 0x154)
            self.size, self.block, self.extra, n = struct.unpack_from("<QIII", h, 0x170)
            if not self.block or self.block & (self.block - 1):
                raise ImageError("bad VDI block size")
            self.f.seek(off_blocks)
            self.map = struct.unpack("<%dI" % n, self.f.read(4 * n))
        except (struct.error, ImageError):
            self.f.close()
            raise

    def read_at(self, off, n):
        out = []
        end = min(off + n, self.size)
        while off < end:
            i, o = divmod(off, self.block)
            k = min(end - off, self.block - o)
            entry = self.map[i] if i < len(self.map) else 0xFFFFFFFF
            if entry >= 0xFFFFFFFE:  # not allocated or zeroed
                out.append(bytes(k))
            else:
                self.f.seek(self.off_data + entry * (self.block + self.extra) + self.extra + o)
                b = self.f.read(k)
                out.append(b.ljust(k, b"\0"))
            off += k
        return b"".join(out)

    def save(self):
        pass

    def close(self):
        self.f.close()


def parent_folders(folder, hint):
    """(folders, name): where the parent disk of a snapshot or linked clone may be, and its file name.

    The hint is a name, or the full path the disk had on its own computer
    (`D:\\VMs\\Server\\Server.vmdk`). The copy rarely keeps the whole path, so the end of it is looked for
    next to the disk and then from each folder above."""
    *dirs, name = [p for p in hint.replace("\\", "/").split("/") if p]
    dirs = [d for d in dirs if d not in (".", "..") and not d.endswith(":")]
    out, above = [folder], folder
    while dirs:
        for i in range(len(dirs)):
            f = os.path.join(above, *dirs[i:])
            if f not in out and os.path.isdir(f):
                out.append(f)
        if os.path.dirname(above) == above:
            break
        above = os.path.dirname(above)
    return out, name


class LibyalImage:
    """VMDK, VHD/VHDX, QCOW2 and EWF (E01) through the libyal Python bindings (read-only)."""

    MODULES = {"vmdk": "pyvmdk", "vhd": "pyvhdi", "qcow2": "pyqcow", "ewf": "pyewf"}

    def __init__(self, path, kind):
        mod = _mod(self.MODULES[kind])
        if mod is None:
            raise ImageError("reading inside %s images needs %s (pip install \"archivero[images]\")" % (
                kind.upper(), self.MODULES[kind].replace("py", "lib", 1) + "-python"))
        self.kind, self.mod = kind, mod
        self.chain = []  # VMDK snapshots: the parent disks they read through
        self.files = []  # pieces opened here (File History versions)
        self.notes = []
        try:
            if kind == "vmdk" and filehistory.is_vmdk_version(os.path.basename(path)):
                self.h = self._open_version(path)
            else:
                self.h = self._open(path)
            self.size = self.h.get_media_size()
        except (IOError, OSError, ValueError) as err:
            self.close()
            raise ImageError("%s: %s" % (kind.upper(), err))

    def _open(self, path, depth=0):
        m = self.mod
        if self.kind == "vmdk":
            h = m.handle()
            h.open(path)
            h.open_extent_data_files()
            parent = h.get_parent_filename() if h.get_parent_content_identifier() not in (None, 0xFFFFFFFF) else None
            if parent and depth < 32:
                folders, name = parent_folders(os.path.dirname(path), parent)
                ppath = next((p for p in (os.path.join(f, name) for f in folders) if os.path.isfile(p)), None)
                if ppath is None:
                    raise ImageError("snapshot or clone of %s, which was not found" % parent)
                ph = self._open(ppath, depth + 1)
                self.chain.append(ph)
                h.set_parent(ph)
            return h
        if self.kind == "ewf":
            h = m.handle()
            h.open(m.glob(path))
            return h
        h = m.file()
        h.open(path)
        return h

    def _open_version(self, path):
        """A VMDK kept by Windows File History: its pieces and parents are found by date, not by name."""
        states = filehistory.folder_states(os.path.dirname(path))
        state = next((s for s in states if path in s.paths), None)
        if state is None:
            raise ImageError("not a disk File History kept whole")
        if state.missing:
            raise ImageError("File History kept only %d of the %d pieces of this state of %s" % (
                len(state.pieces), len(state.pieces) + len(state.missing), state.disk))
        self.notes.append("%s as of %s, from File History" % (
            state.disk, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(state.mtime))))
        return self._open_state(state)

    def _open_state(self, state, depth=0):
        if state.descriptor is None:
            raise ImageError("File History kept no descriptor of %s" % state.disk)
        h = self.mod.handle()
        h.open(state.descriptor)
        try:
            paths = []
            if state.pieces:
                for i in range(h.get_number_of_extents()):
                    name = h.get_extent_descriptor(i).get_filename() or ""
                    if name.lower() not in state.pieces:
                        raise ImageError("File History kept no copy of %s" % (name or "a piece"))
                    paths.append(state.pieces[name.lower()])
            else:
                paths.append(state.descriptor)
            files = []
            for p in paths:
                files.append(open(p, "rb"))
                self.files.append(files[-1])
            h.open_extent_data_files_as_file_objects(files)
            cid = h.get_parent_content_identifier()
            parent = h.get_parent_filename() if cid not in (None, 0xFFFFFFFF) else None
            if parent and depth < 32:
                ph = self._open_parent(os.path.dirname(state.descriptor), parent, cid, state, depth)
                self.chain.append(ph)
                h.set_parent(ph)
        except Exception:
            h.close()
            raise
        return h

    def _open_parent(self, folder, hint, cid, child, depth):
        """The state of the parent disk that a snapshot or linked clone was made on: the one with its
        content identifier, looking first at the last ones before the child's own date."""
        folders, name = parent_folders(folder, hint)
        for f in folders:
            found = [s for s in filehistory.folder_states(f)
                     if s.disk.lower() == name.lower() and s.descriptor and not s.missing]
            found.sort(key=lambda s: (s.mtime <= child.mtime, s.mtime), reverse=True)
            for s in found:
                h = self.mod.handle()
                h.open(s.descriptor)
                same = h.get_content_identifier() == cid
                h.close()
                if same:
                    return self._open_state(s, depth + 1)
        raise ImageError("snapshot or clone of %s, and File History kept no whole copy of the state it "
                         "needs" % name)

    def read_at(self, off, n):
        if off >= self.size:
            return b""
        return self.h.read_buffer_at_offset(min(n, self.size - off), off)

    def save(self):
        pass

    def close(self):
        for h in [getattr(self, "h", None)] + self.chain[::-1]:
            if h is not None:
                try:
                    h.close()
                except Exception:
                    pass
        for f in self.files:
            f.close()


# Kind of image by file name; the kind decides how the bytes of the disk are reached.
KIND_BY_EXT = {".vmdk": "vmdk", ".vhd": "vhd", ".vhdx": "vhd", ".qcow2": "qcow2", ".qcow": "qcow2",
               ".e01": "ewf", ".ex01": "ewf", ".vdi": "vdi", ".gz": "gzip"}


def image_kind(path):
    low = path.lower().rstrip("/" + os.sep)
    if low.endswith(".sparsebundle"):
        return "sparsebundle"
    if low[-4:-3] == "." and low[-3:].isdigit():
        return "split"
    return KIND_BY_EXT.get(os.path.splitext(low)[1], "raw")


def kind_available(kind):
    if kind == "gzip":
        return have_indexed_gzip()
    if kind in LibyalImage.MODULES:
        return _mod(LibyalImage.MODULES[kind]) is not None
    return True


def open_source(path, kind, cfg, progress=None):
    if kind is True or kind == "gzip":
        return GzipImage(path, cfg, progress)
    if kind == "split":
        return SplitRawImage(path)
    if kind == "sparsebundle":
        return SparseBundleImage(path)
    if kind == "vdi":
        return VdiImage(path)
    if kind in LibyalImage.MODULES:
        return LibyalImage(path, kind)
    return RawImage(path)


def _tsk_image_class():
    pytsk3 = _mod("pytsk3")

    class CachedImg(pytsk3.Img_Info):
        """pytsk3 image over any random-access source, with an LRU cache of 1 MiB blocks."""

        def __init__(self, src):
            self.src = src
            self.cache = OrderedDict()
            super().__init__(url="", type=pytsk3.TSK_IMG_TYPE_EXTERNAL)

        def _block(self, i):
            b = self.cache.get(i)
            if b is None:
                b = self.src.read_at(i * BLOCK, BLOCK)
                self.cache[i] = b
                if len(self.cache) > CACHE_BLOCKS:
                    self.cache.popitem(last=False)
            else:
                self.cache.move_to_end(i)
            return b

        def read(self, offset, size):
            out = []
            end = min(offset + size, self.src.size)
            while offset < end:
                i, o = divmod(offset, BLOCK)
                b = self._block(i)
                piece = b[o:o + (end - offset)]
                if not piece:
                    break
                out.append(piece)
                offset += len(piece)
            return b"".join(out)

        def get_size(self):
            return self.src.size

        def close(self):
            pass

    return CachedImg


# ------------------------------------------------------------------ file systems

FS_LABELS = {1: "ntfs", 2: "fat12", 4: "fat16", 8: "fat32", 10: "exfat", 16: "ufs1", 32: "ufs1b", 64: "ufs2",
             128: "ext2", 256: "ext3", 8192: "ext4", 2048: "iso9660", 4096: "hfs", 16384: "yaffs2",
             65536: "apfs"}


def _fs_label(fs):
    try:
        return FS_LABELS.get(int(fs.info.ftype), "fs")
    except (TypeError, ValueError):
        return "fs"


# HFS+ keeps the targets of hard links in two hidden folders at the root; files and folders are
# reached through the links (Time Machine relies on them), so the folders themselves are skipped.
HFS_HIDDEN = {"hfs+ private data", ".hfs+ private directory data", "$extentsfile", "$catalogfile",
              "$badblockfile", "$allocationfile", "$attributesfile", "$startupfile", ".journal",
              ".journal_info_block"}


def _hidden_name(name):
    """Root names compared without the NUL and CR characters HFS+ puts in its private folders (The Sleuth
    Kit shows them as '^')."""
    return name.lower().strip("\0\r^")


class TskVolume:
    """A file system The Sleuth Kit reads (NTFS, FAT, exFAT, ext, HFS+, ISO 9660, UFS)."""

    def __init__(self, t, fs, offset):
        self.t, self.fs, self.offset = t, fs, offset
        self.label = _fs_label(fs)
        self.block_size = fs.info.block_size
        self.prefix = ""

    def walk(self):
        """(inner_path, inode, size, mtime, is_dir) of every allocated file and folder. A file or folder
        reached through several hard links (Time Machine snapshots, NTFS links) is listed once."""
        t = self.t
        DIR, REG = t.TSK_FS_META_TYPE_DIR, t.TSK_FS_META_TYPE_REG
        VIRT = (t.TSK_FS_META_TYPE_VIRT, t.TSK_FS_META_TYPE_VIRT_DIR)
        NAME_ALLOC, META_ALLOC = int(t.TSK_FS_NAME_FLAG_ALLOC), int(t.TSK_FS_META_FLAG_ALLOC)
        root = self.fs.open_dir(path="/")
        stack = [(root, self.prefix)]
        seen = {root.info.addr}
        files = set()
        hidden = NTFS_META if self.label == "ntfs" else HFS_HIDDEN if self.label == "hfs" else ()
        while stack:
            d, base = stack.pop()
            for e in d:
                name = e.info.name.name
                if name in (b".", b".."):
                    continue
                meta = e.info.meta
                if meta is None or meta.type in VIRT:
                    continue
                if not int(e.info.name.flags) & NAME_ALLOC or not int(meta.flags) & META_ALLOC:
                    continue
                name = name.decode("utf-8", "replace")
                if base == self.prefix and _hidden_name(name) in hidden:
                    continue
                inner = base + "/" + name if base else name
                if meta.type == DIR:
                    if meta.addr in seen:
                        continue  # a folder hard link to a folder already listed
                    seen.add(meta.addr)
                    yield inner, meta.addr, 0, meta.mtime or None, True
                    try:
                        stack.append((e.as_directory(), inner))
                    except (IOError, RuntimeError):
                        continue
                elif meta.type == REG:
                    if meta.addr in files:
                        continue  # another hard link to a file already listed
                    files.add(meta.addr)
                    yield inner, meta.addr, meta.size or 0, meta.mtime or None, False

    def location(self, inode):
        """Byte offset in the image of the first data block of a file (to read files in disk order)."""
        t = self.t
        try:
            f = self.fs.open_meta(inode=inode)
            for a in f:
                if a.info.type not in (t.TSK_FS_ATTR_TYPE_DEFAULT, t.TSK_FS_ATTR_TYPE_NTFS_DATA,
                                       t.TSK_FS_ATTR_TYPE_HFS_DATA, t.TSK_FS_ATTR_TYPE_HFS_DEFAULT):
                    continue
                if a.info.name and a.info.type == t.TSK_FS_ATTR_TYPE_NTFS_DATA:
                    continue  # NTFS alternate data stream
                for r in a:
                    if r.addr and not int(r.flags) & (int(t.TSK_FS_ATTR_RUN_FLAG_SPARSE) |
                                                      int(t.TSK_FS_ATTR_RUN_FLAG_FILLER)):
                        return self.offset + r.addr * self.block_size
                break
        except (IOError, RuntimeError):
            pass
        return self.offset  # resident or unknown: read it with the file system metadata

    def open_file(self, inode, size):
        return TskReader(self.fs.open_meta(inode=inode), size)

    def read_path(self, rel):
        try:
            f = self.fs.open(path="/" + rel)
        except (IOError, RuntimeError):
            return None
        meta = f.info.meta
        if meta is None or meta.type != self.t.TSK_FS_META_TYPE_REG:
            return None
        return TskReader(f, meta.size or 0).readall()


class Region(io.RawIOBase):
    """A window of a source as a seekable file object (for the libyal readers)."""

    def __init__(self, src, offset, size):
        self.src, self.offset, self.size, self.pos = src, offset, size, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else self.pos + off if whence == 1 else self.size + off
        return self.pos

    def tell(self):
        return self.pos

    def get_size(self):
        return self.size

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        n = max(0, min(n, self.size - self.pos))
        data = self.src.read_at(self.offset + self.pos, n) if n else b""
        self.pos += len(data)
        return data


class ApfsVolume:
    """One volume of an APFS container (libfsapfs), with its current files. Older snapshots (such as
    Time Machine's on APFS) are not read yet."""

    label = "apfs"

    def __init__(self, vol, offset, name):
        self.vol, self.offset, self.name = vol, offset, name
        self.prefix = ""

    def walk(self):
        stack = [(self.vol.get_root_directory(), self.prefix)]
        seen, files = set(), set()
        while stack:
            d, base = stack.pop()
            for i in range(d.get_number_of_sub_file_entries()):
                try:
                    e = d.get_sub_file_entry(i)
                except IOError:
                    continue
                inner = base + "/" + e.name if base else e.name
                kind = (e.file_mode or 0) & 0o170000
                ident = e.identifier
                mtime = e.get_modification_time_as_integer() / 1e9 if e.modification_time else None
                if kind == 0o040000:
                    if ident in seen:
                        continue
                    seen.add(ident)
                    yield inner, ident, 0, mtime, True
                    stack.append((e, inner))
                elif kind == 0o100000:
                    if ident in files:
                        continue
                    files.add(ident)
                    yield inner, ident, e.size or 0, mtime, False

    def location(self, inode):
        try:
            e = self.vol.get_file_entry_by_identifier(inode)
            if e.number_of_extents:
                return self.offset + e.get_extent(0)[0]
        except (IOError, TypeError, IndexError):
            pass
        return self.offset

    def open_file(self, inode, size):
        return LibyalReader(self.vol.get_file_entry_by_identifier(inode), size)

    def read_path(self, rel):
        try:
            e = self.vol.get_file_entry_by_path("/" + rel)
        except IOError:
            return None
        if e is None or (e.file_mode or 0) & 0o170000 != 0o100000:
            return None
        return LibyalReader(e, e.size or 0).readall()


class LibyalReader(io.RawIOBase):
    def __init__(self, e, size):
        self.e, self.size, self.pos = e, size, 0

    def readable(self):
        return True

    def read(self, n=-1):
        if n is None or n < 0:
            return self.readall()
        n = min(n, self.size - self.pos, 16 * BLOCK)
        if n <= 0:
            return b""
        data = self.e.read_buffer_at_offset(n, self.pos)
        if not data:
            raise IOError("short read inside the disk image at %d" % self.pos)
        self.pos += len(data)
        return data

    def readall(self):
        parts = []
        while True:
            b = self.read(16 * BLOCK)
            if not b:
                return b"".join(parts)
            parts.append(b)


def _apfs_volumes(src, offset, size):
    mod = _mod("pyfsapfs")
    if mod is None:
        return None, "APFS needs libfsapfs-python (pip install \"archivero[images]\")"
    region = Region(src, offset, size)
    try:
        c = mod.container()
        c.open_file_object(region)
    except (IOError, OSError):
        return [], None
    vols, locked = [], 0
    for i in range(c.get_number_of_volumes()):
        v = c.get_volume(i)
        if v.is_locked():
            locked += 1
            continue
        vols.append(ApfsVolume(v, offset, v.name or "volume %d" % (i + 1)))
    note = "%d encrypted APFS volume(s) not read (they need their password)" % locked if locked else None
    return vols, note


class DiskImage:
    """Open file systems of a disk image. Use as a context manager."""

    def __init__(self, path, kind, cfg, progress=None):
        pytsk3 = _mod("pytsk3")
        if pytsk3 is None:
            raise ImageError("reading inside disk images needs pytsk3 (pip install \"archivero[images]\")")
        self.pytsk3 = pytsk3
        self.notes = []
        self.src = open_source(path, kind, cfg, progress)
        try:
            self.img = _tsk_image_class()(self.src)
            self.volumes = self._open_volumes()
        except Exception:
            self.src.close()
            raise
        if not self.volumes:
            self.src.close()
            raise ImageError("; ".join(self.notes) or
                             "no file system that can be read (empty, encrypted, unknown or damaged?)")
        self.notes += getattr(self.src, "notes", [])

    def _try_fs(self, offset, size):
        t = self.pytsk3
        try:
            return [TskVolume(t, t.FS_Info(self.img, offset=offset), offset)]
        except IOError:
            pass
        vols, note = _apfs_volumes(self.src, offset, size)
        if note:
            self.notes.append(note)
        return vols or []

    def _open_volumes(self):
        t = self.pytsk3
        found = []
        try:
            vs = t.Volume_Info(self.img)
            bs = vs.info.block_size
            for p in vs:
                if int(p.flags) & int(t.TSK_VS_PART_FLAG_ALLOC):
                    found += self._try_fs(p.start * bs, p.len * bs)
        except IOError:
            pass
        if not found:
            found = self._try_fs(0, self.src.size)
        for n, v in enumerate(found, 1):
            v.prefix = "" if len(found) == 1 else "p%d-%s" % (n, v.label)
        return found

    def describe(self):
        return ", ".join(v.label for v in self.volumes)

    def walk(self):
        """(volume, inner_path, inode, size, mtime, is_dir) of every allocated file and folder."""
        for v in self.volumes:
            for item in v.walk():
                yield (v,) + item

    def location(self, v, inode):
        return v.location(inode)

    def read_path(self, inner):
        """Content of the file at an inner path (as walk() names it), or None. Only the folders on its
        way are read."""
        for v in self.volumes:
            rel = inner
            if v.prefix:
                if not inner.startswith(v.prefix + "/"):
                    continue
                rel = inner[len(v.prefix) + 1:]
            return v.read_path(rel)
        return None

    def open_file(self, v, inode, size):
        return v.open_file(inode, size)

    def close(self):
        self.src.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class TskReader(io.RawIOBase):
    """Sequential reader over one file inside an image (default data stream)."""

    def __init__(self, f, size):
        self.f, self.size, self.pos = f, size, 0

    def readable(self):
        return True

    def read(self, n=-1):
        if n is None or n < 0:
            return self.readall()
        if self.pos >= self.size:
            return b""
        n = min(n, self.size - self.pos, 16 * BLOCK)
        data = self.f.read_random(self.pos, n)
        if not data:
            raise IOError("short read inside the disk image at %d" % self.pos)
        self.pos += len(data)
        return data

    def readall(self):
        parts = []
        while True:
            b = self.read(16 * BLOCK)
            if not b:
                return b"".join(parts)
            parts.append(b)
