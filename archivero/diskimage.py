"""Disk images read in place: raw images (dd, img) and gzip-compressed ones (dd.gz), never extracted.

A disk image holds a partition table and file systems, which can only be read with random
access. Raw images are files on disk, so they are opened directly. A gzip stream has no
random access, so the first read builds a *seek index* (indexed_gzip, the zran technique):
every `image_gz_spacing_mb` of uncompressed data it keeps a 32 KiB checkpoint of the
decompressor. With it, any offset is reached by decompressing at most one spacing. The
index lives in a cache folder on the local disk (about 1 MB per GiB of image at the default
32 MiB spacing), never next to the source, so a second command starts where the first one
left off. Nothing of the image itself is ever written anywhere.

The Sleuth Kit (pytsk3) reads the partition table (MBR, GPT, Apple, BSD) and each file system
it knows (NTFS, FAT, exFAT, ext2/3/4, HFS+, ISO 9660, UFS). Only allocated files are listed:
deleted files and file system metadata ($MFT…) are not members.

Members are read in the order they sit on the image, so hashing a whole image is close to one
sequential pass even through gzip.
"""

import hashlib
import io
import os
import time
from collections import OrderedDict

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


def open_source(path, compressed, cfg, progress=None):
    return GzipImage(path, cfg, progress) if compressed else RawImage(path)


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


class Volume:
    def __init__(self, fs, prefix, label, offset):
        self.fs, self.prefix, self.label, self.offset = fs, prefix, label, offset
        self.block_size = fs.info.block_size


class DiskImage:
    """Open file systems of a disk image. Use as a context manager."""

    def __init__(self, path, compressed, cfg, progress=None):
        pytsk3 = _mod("pytsk3")
        if pytsk3 is None:
            raise ImageError("reading inside disk images needs pytsk3 (pip install \"archivero[images]\")")
        self.pytsk3 = pytsk3
        self.src = open_source(path, compressed, cfg, progress)
        try:
            self.img = _tsk_image_class()(self.src)
            self.volumes = self._open_volumes()
        except Exception:
            self.src.close()
            raise
        if not self.volumes:
            self.src.close()
            raise ImageError("no file system that The Sleuth Kit can read (encrypted, APFS or damaged?)")

    def _open_volumes(self):
        t = self.pytsk3
        found = []
        try:
            vs = t.Volume_Info(self.img)
            bs = vs.info.block_size
            for p in vs:
                if not int(p.flags) & int(t.TSK_VS_PART_FLAG_ALLOC):
                    continue
                try:
                    fs = t.FS_Info(self.img, offset=p.start * bs)
                except IOError:
                    continue
                found.append((p.addr, fs, p.start * bs))
        except IOError:
            pass
        if not found:
            try:
                found.append((None, t.FS_Info(self.img, offset=0), 0))
            except IOError:
                return []
        vols = []
        for n, (addr, fs, off) in enumerate(found, 1):
            label = _fs_label(fs)
            prefix = "" if len(found) == 1 else "p%d-%s" % (n, label)
            vols.append(Volume(fs, prefix, label, off))
        return vols

    def describe(self):
        return ", ".join(v.label for v in self.volumes)

    def walk(self):
        """(volume, inner_path, inode, size, mtime, is_dir) of every allocated file and folder."""
        t = self.pytsk3
        DIR, REG = t.TSK_FS_META_TYPE_DIR, t.TSK_FS_META_TYPE_REG
        VIRT = (t.TSK_FS_META_TYPE_VIRT, t.TSK_FS_META_TYPE_VIRT_DIR)
        NAME_ALLOC, META_ALLOC = int(t.TSK_FS_NAME_FLAG_ALLOC), int(t.TSK_FS_META_FLAG_ALLOC)
        for v in self.volumes:
            root = v.fs.open_dir(path="/")
            stack = [(root, v.prefix)]
            seen = {root.info.addr}
            ntfs = v.label == "ntfs"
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
                    if ntfs and base == v.prefix and name.lower() in NTFS_META:
                        continue
                    inner = base + "/" + name if base else name
                    if meta.type == DIR:
                        yield v, inner, meta.addr, 0, meta.mtime or None, True
                        if meta.addr in seen:
                            continue
                        seen.add(meta.addr)
                        try:
                            stack.append((e.as_directory(), inner))
                        except (IOError, RuntimeError):
                            continue
                    elif meta.type == REG:
                        yield v, inner, meta.addr, meta.size or 0, meta.mtime or None, False

    def location(self, v, inode):
        """Byte offset in the image of the first data block of a file (to read files in disk order)."""
        t = self.pytsk3
        try:
            f = v.fs.open_meta(inode=inode)
            for a in f:
                if a.info.type not in (t.TSK_FS_ATTR_TYPE_DEFAULT, t.TSK_FS_ATTR_TYPE_NTFS_DATA,
                                       t.TSK_FS_ATTR_TYPE_HFS_DATA, t.TSK_FS_ATTR_TYPE_HFS_DEFAULT):
                    continue
                if a.info.name:  # NTFS alternate data stream
                    continue
                for r in a:
                    if r.addr and not int(r.flags) & (int(t.TSK_FS_ATTR_RUN_FLAG_SPARSE) |
                                                      int(t.TSK_FS_ATTR_RUN_FLAG_FILLER)):
                        return v.offset + r.addr * v.block_size
                break
        except (IOError, RuntimeError):
            pass
        return v.offset  # resident or unknown: read it with the file system metadata

    def read_path(self, inner):
        """Content of the file at an inner path (as walk() names it), or None. Only the folders on its
        way are read."""
        for v in self.volumes:
            rel = inner
            if v.prefix:
                if not inner.startswith(v.prefix + "/"):
                    continue
                rel = inner[len(v.prefix) + 1:]
            try:
                f = v.fs.open(path="/" + rel)
            except (IOError, RuntimeError):
                return None
            meta = f.info.meta
            if meta is None or meta.type != self.pytsk3.TSK_FS_META_TYPE_REG:
                return None
            return TskReader(f, meta.size or 0).readall()
        return None

    def open_file(self, v, inode, size):
        return TskReader(v.fs.open_meta(inode=inode), size)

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
