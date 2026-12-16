"""Archives and disk images: list and hash their contents WITHOUT extracting them.

Two levels:

* list     Read only the index (zip central directory, 7z header, ISO directory,
           file systems of a raw disk image, 7-Zip listing of other images).
           Cheap. Gives names, sizes, dates and, for many formats, CRC32.
           Compressed tarballs and compressed disk images have no index, so
           they are only listed when smaller than `archive_stream_max_gb`, or
           with deep=True (one decompression in memory).
* inspect  Stream every member through BLAKE2b in memory (nothing is written to
           disk), so members can be compared exactly with files on disk.

Backends, tried in order for each format:
  zip, tar            -> Python standard library (always available)
  7z, rar, cab, iso,
  xar, cpio           -> libarchive-c (pip install libarchive-c), then 7-Zip CLI
  disk images: dd, raw,
  img, pieces .001…,
  dd.gz, vmdk, vhd(x),
  qcow2, vdi, E01      -> The Sleuth Kit (pytsk3; indexed_gzip for .gz; libyal readers for
                          vmdk, vhd, qcow2, E01; see diskimage.py), then 7-Zip
  gz, bz2, xz (one
  compressed file)     -> Python standard library: one member, the file inside
  dmg, wim             -> 7-Zip CLI (7zz / 7z / 7za)

Every backend's streams(path, wanted=None) yields (Member, file object) for the members, or
only for the inner paths in `wanted`; open_member() reads one member, with random access
where the format allows it (zip, disk images).
"""

import bz2
import gzip
import hashlib
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from . import diskimage, filehistory
from .categories import classify
from .config import DEFAULTS
from .dates import best_date, from_filename, ts_to_str
from .util import Progress, human

CHUNK = 1024 * 1024

TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tbz2", ".tar.xz", ".txz",
                ".tar.zst", ".tar.lz", ".tar.lzma")
FORMAT_BY_EXT = {
    "zip": "zip", "7z": "7z", "rar": "rar", "cab": "cab", "iso": "iso", "xar": "xar",
    "cpio": "cpio", "dmg": "image", "vmdk": "image", "vhd": "image", "vhdx": "image",
    "vdi": "image", "qcow2": "image", "wim": "image", "toast": "iso", "vhdx": "image", "qcow": "image",
    "dd": "disk", "raw": "disk", "img": "disk", "dsk": "disk", "e01": "disk", "ex01": "disk",
    "gz": "gz", "bz2": "bz2", "xz": "xz",
}
SPLIT_FIRST = (".dd.001", ".img.001", ".raw.001", ".dsk.001", ".dd.000", ".img.000", ".raw.000")
VMDK_EXTENT = re.compile(r"(?i)^(.*)-(flat|s\d{3}|f\d{3}|delta|sesparse|ctk)\.vmdk$")
# Image formats 7-Zip reads but The Sleuth Kit cannot get to (no reader for their container).
SEVEN_ONLY = (".dmg", ".wim", ".toast")

# One compressed file (not a tarball): a container with a single member, or a compressed disk image.
SINGLE = {"gz": (".gz", gzip.open), "bz2": (".bz2", bz2.open), "xz": (".xz", lzma.open)}

# Settings the backends use (seek-index folder for compressed images…); see configure().
_cfg = dict(DEFAULTS)
_progress = None


def configure(cfg=None, progress=None):
    """Give the backends the run's settings and a progress callback (for long index builds)."""
    global _cfg, _progress
    if cfg is not None:
        _cfg = dict(DEFAULTS, **{k: v for k, v in cfg.items() if k in DEFAULTS})
    _progress = progress


def container_format(name):
    """Container format for a file name, or None if it is not an archive/image."""
    low = name.lower()
    if low.endswith(TAR_SUFFIXES):
        return "tar"
    if low.endswith(SPLIT_FIRST):
        return "disk"  # first piece of a raw image cut in pieces (disk.dd.001)
    ext = os.path.splitext(low)[1].lstrip(".")
    return FORMAT_BY_EXT.get(ext)



def _wants(wanted, inner):
    return wanted is None or inner.rstrip("/") in wanted


@dataclass
class Member:
    inner_path: str
    size: int
    mtime: Optional[float]
    crc32: Optional[str] = None
    is_dir: bool = False
    encrypted: bool = False


# ----------------------------------------------------------------------------------------
# Backends
# ----------------------------------------------------------------------------------------

class ZipBackend:
    name = "zipfile"
    formats = {"zip"}

    def available(self):
        return True

    def indexed(self, fmt, path):
        return True

    def list(self, path):
        with zipfile.ZipFile(path) as z:
            for i in z.infolist():
                try:
                    mt = time.mktime(i.date_time + (0, 0, -1))
                except (OverflowError, ValueError):
                    mt = None
                yield Member(i.filename.rstrip("/"), i.file_size, mt, "%08X" % i.CRC, i.is_dir(),
                             bool(i.flag_bits & 0x1))

    def streams(self, path, wanted=None):
        with zipfile.ZipFile(path) as z:
            for i in z.infolist():
                m = Member(i.filename.rstrip("/"), i.file_size, None, "%08X" % i.CRC, i.is_dir(),
                           bool(i.flag_bits & 0x1))
                if m.is_dir or m.encrypted or not _wants(wanted, m.inner_path):
                    continue
                with z.open(i) as f:
                    yield m, f


class TarBackend:
    name = "tarfile"
    formats = {"tar"}

    def available(self):
        return True

    def indexed(self, fmt, path):
        return path.lower().endswith(".tar")  # compressed tarballs must be fully decompressed

    def list(self, path):
        with tarfile.open(path, "r:*") as t:
            for ti in t:
                yield Member(ti.name.rstrip("/"), ti.size if ti.isfile() else 0, ti.mtime, None, ti.isdir())

    def streams(self, path, wanted=None):
        with tarfile.open(path, "r|*") as t:
            for ti in t:
                if not ti.isfile() or not _wants(wanted, ti.name):
                    continue
                f = t.extractfile(ti)
                if f is not None:
                    yield Member(ti.name, ti.size, ti.mtime), f


class _Blocks:
    """File-like wrapper over libarchive's block iterator."""

    def __init__(self, blocks):
        self._it = iter(blocks)

    def read(self, n=-1):
        if n is None or n < 0:  # everything left (read() for a whole member)
            return b"".join(bytes(b) for b in self._it)
        try:
            return bytes(next(self._it))
        except StopIteration:
            return b""


class LibarchiveBackend:
    name = "libarchive"
    formats = {"7z", "rar", "cab", "iso", "xar", "cpio", "zip", "tar"}

    def __init__(self):
        self._mod = None

    def available(self):
        if self._mod is None:
            try:
                import libarchive  # noqa: F401
                self._mod = libarchive
            except (ImportError, OSError):
                self._mod = False
        return bool(self._mod)

    def indexed(self, fmt, path):
        return fmt in ("7z", "iso", "zip", "xar", "cab", "rar")

    def list(self, path):
        with self._mod.file_reader(path) as a:
            for e in a:
                yield Member(e.pathname.rstrip("/"), e.size or 0, e.mtime, None, e.isdir)

    def streams(self, path, wanted=None):
        with self._mod.file_reader(path) as a:
            for e in a:
                if not e.isfile or not _wants(wanted, e.pathname):
                    continue
                yield Member(e.pathname, e.size or 0, e.mtime), _Blocks(e.get_blocks())


class SevenZipBackend:
    name = "7zip"
    formats = {"7z", "rar", "cab", "iso", "xar", "cpio", "image", "disk", "zip", "tar"}

    def __init__(self):
        self.exe = None

    def available(self):
        if self.exe is None:
            self.exe = shutil.which("7zz") or shutil.which("7z") or shutil.which("7za") or False
        return bool(self.exe)

    def indexed(self, fmt, path):
        return not (fmt == "tar" and not path.lower().endswith(".tar"))

    def list(self, path):
        out = subprocess.run([self.exe, "l", "-slt", "-ba", "-p-", path], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, errors="replace", timeout=3600)
        if out.returncode not in (0, 1):
            raise OSError((out.stderr or out.stdout).strip().splitlines()[-1:] or "7-Zip error")
        rec = {}
        for line in out.stdout.splitlines() + [""]:
            if not line.strip():
                if "Path" in rec:
                    yield self._member(rec)
                rec = {}
                continue
            k, sep, v = line.partition(" = ")
            if sep:
                rec[k.strip()] = v.strip()

    @staticmethod
    def _member(rec):
        is_dir = rec.get("Folder") == "+" or rec.get("Attributes", "").startswith("D")
        mt = None
        if rec.get("Modified"):
            try:
                mt = time.mktime(datetime.strptime(rec["Modified"][:19], "%Y-%m-%d %H:%M:%S").timetuple())
            except ValueError:
                mt = None
        try:
            size = int(rec.get("Size") or 0)
        except ValueError:
            size = 0
        return Member(rec["Path"], size, mt, rec.get("CRC") or None, is_dir, rec.get("Encrypted") == "+")

    def streams(self, path, wanted=None):
        members = [m for m in self.list(path) if not m.is_dir and not m.encrypted and _wants(wanted, m.inner_path)]
        for m in members:
            p = subprocess.Popen([self.exe, "x", "-so", "-p-", path, m.inner_path], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                yield m, p.stdout
            finally:
                p.stdout.close()
                p.wait()


class _Tsk:
    """Files inside a disk image through The Sleuth Kit (diskimage.py), read in disk order."""

    @staticmethod
    def list(path, kind):
        with diskimage.DiskImage(path, kind, _cfg, _progress) as d:
            members = [Member(inner, size, mtime, None, is_dir) for _, inner, _, size, mtime, is_dir in d.walk()]
            desc = "; ".join([d.describe()] + time_machine_summary(m.inner_path for m in members if m.is_dir)
                             + d.notes)
            return members, desc

    @staticmethod
    def streams(path, kind, wanted=None):
        with diskimage.DiskImage(path, kind, _cfg, _progress) as d:
            todo = []
            for v, inner, inode, size, mtime, is_dir in d.walk():
                if not is_dir and _wants(wanted, inner):
                    todo.append((d.location(v, inode), inner, v, inode, size, mtime))
            todo.sort(key=lambda t: t[0])
            for _, inner, v, inode, size, mtime in todo:
                yield Member(inner, size, mtime), d.open_file(v, inode, size)

    @staticmethod
    def open_member(path, kind, inner):
        with diskimage.DiskImage(path, kind, _cfg, _progress) as d:
            return d.read_path(inner.rstrip("/"))


TM_SNAPSHOT = re.compile(r"(?:^|/)Backups\.backupdb/([^/]+)/(\d{4}-\d{2}-\d{2}-\d{6})$")


def time_machine_summary(dirs):
    """['Time Machine: 12 backups of Mac, 2011-01-01 to 2012-03-04'] from the folders of an HFS+ backup."""
    snaps = {}
    for p in dirs:
        m = TM_SNAPSHOT.search(p)
        if m:
            snaps.setdefault(m.group(1), []).append(m.group(2))
    out = []
    for machine, dates in sorted(snaps.items()):
        dates.sort()
        out.append("Time Machine: %d backups of %s, %s to %s (each version of a file counted once)" % (
            len(dates), machine, dates[0][:10], dates[-1][:10]))
    return out


class DiskBackend:
    """Disk images: raw (dd, img, pieces .001…), virtual machine disks (VMDK, VHD/VHDX, QCOW2, VDI) and
    E01, through The Sleuth Kit when installed and able to read them, else 7-Zip (also for DMG and WIM)."""

    name = "tsk"
    formats = {"disk", "image", "sparsebundle"}

    def __init__(self):
        self.seven = SevenZipBackend()

    def available(self):
        return diskimage.have_tsk() or self.seven.available()

    def indexed(self, fmt, path):
        return True

    @staticmethod
    def kind(path):
        """How The Sleuth Kit reaches this image's bytes, or None if it cannot."""
        if not diskimage.have_tsk() or path.lower().endswith(SEVEN_ONLY):
            return None
        k = diskimage.image_kind(path)
        return k if diskimage.kind_available(k) else None

    def _fallback(self, path, err):
        # 7-Zip takes one piece of a File History disk for a whole disk.
        if filehistory.is_vmdk_version(os.path.basename(path)):
            raise err or diskimage.ImageError("VMDK disks kept by File History need pytsk3 and libvmdk "
                                              "(pip install \"archivero[images]\")")
        # 7-Zip cannot read a folder (sparse bundle) nor an encrypted image: say what The Sleuth Kit found.
        if err is not None and (diskimage.image_kind(path) == "sparsebundle" or "encrypted" in str(err)):
            raise err
        if not self.seven.available():
            if err is None:
                k = diskimage.image_kind(path)
                raise diskimage.ImageError("needs 7-Zip, or pytsk3 and the reader for %s images "
                                           "(pip install \"archivero[images]\")" % k.upper())
            raise err

    def list(self, path):
        kind, err = self.kind(path), None
        if kind:
            try:
                members, desc = _Tsk.list(path, kind)
                label = "tsk" if kind == "raw" else "tsk+" + kind
                self.last = (label, "file systems: " + desc)
                return members
            except diskimage.ImageError as e:
                err = e
        self._fallback(path, err)
        self.last = ("7zip", "The Sleuth Kit could not read it: %s" % err if err else "")
        return list(self.seven.list(path))

    def streams(self, path, wanted=None):
        kind, err = self.kind(path), None
        if kind:
            try:
                yield from _Tsk.streams(path, kind, wanted)
                return
            except diskimage.ImageError as e:
                err = e
        self._fallback(path, err)
        yield from self.seven.streams(path, wanted)


class SingleBackend:
    """One compressed file (x.gz, x.bz2, x.xz): one member, the file inside, streamed.

    A gzip-compressed disk image (disk.dd.gz) is recognized by its first bytes and read with
    The Sleuth Kit through a seek index (diskimage.GzipImage): its members are the files
    inside its file systems. Listing it needs one full decompression the first time (it
    builds the index); with the index saved, later commands go straight to what they read.
    """

    name = "single"
    formats = set(SINGLE)

    def available(self):
        return True

    @staticmethod
    def inner_name(path, fmt):
        base = os.path.basename(path)
        suffix = SINGLE[fmt][0]
        return base[:-len(suffix)] if base.lower().endswith(suffix) and len(base) > len(suffix) else base + ".out"

    @staticmethod
    def disk_kind(path, fmt):
        """What the start of the stream looks like when it is a disk or file system image, else None."""
        try:
            with SINGLE[fmt][1](path, "rb") as f:
                return diskimage.looks_like_disk(f.read(diskimage.HEAD))
        except (OSError, EOFError, lzma.LZMAError):
            return None

    def as_disk(self, path, fmt):
        return fmt == "gz" and diskimage.have_tsk() and diskimage.have_indexed_gzip() and \
            bool(self.disk_kind(path, fmt))

    def indexed(self, fmt, path):
        # A compressed disk image without a saved seek index needs a full decompression to be listed.
        if self.as_disk(path, fmt):
            idx = diskimage._index_path(_cfg, path)
            return bool(idx and os.path.isfile(idx))
        return True

    @staticmethod
    def _gzip_size(path):
        """gzip's ISIZE (size mod 4 GiB): trusted only when it cannot have wrapped."""
        try:
            csize = os.path.getsize(path)
            with open(path, "rb") as f:
                f.seek(-4, os.SEEK_END)
                isize = int.from_bytes(f.read(4), "little")
            return isize if csize < 4 * 1024 ** 3 and isize >= csize // 1032 else 0
        except OSError:
            return 0

    def _fmt(self, path):
        return container_format(os.path.basename(path))

    def list(self, path):
        fmt = self._fmt(path)
        if self.as_disk(path, fmt):
            try:
                members, desc = _Tsk.list(path, "gzip")
                self.last = ("tsk+gzip-index", "compressed disk image; file systems: " + desc)
                return members
            except diskimage.ImageError as err:
                note = "looks like a disk image, but: %s" % err
        else:
            note = ""
            if fmt == "gz" and self.disk_kind(path, fmt):
                note = "compressed disk image: install pytsk3 and indexed_gzip (pip install \"archivero[images]\"), " \
                       "then 'archivero archives list --force' on it, to list the files inside"
        self.last = (fmt, note)
        st = os.stat(path)
        size = self._gzip_size(path) if fmt == "gz" else 0
        return [Member(self.inner_name(path, fmt), size, st.st_mtime)]

    def streams(self, path, wanted=None):
        fmt = self._fmt(path)
        if self.as_disk(path, fmt):
            try:
                yield from _Tsk.streams(path, "gzip", wanted)
                return
            except diskimage.ImageError:
                pass
        inner = self.inner_name(path, fmt)
        if not _wants(wanted, inner):
            return
        with SINGLE[fmt][1](path, "rb") as f:
            yield Member(inner, 0, None), f


BACKENDS = [ZipBackend(), TarBackend(), LibarchiveBackend(), DiskBackend(), SingleBackend(), SevenZipBackend()]


def backend_for(fmt):
    for b in BACKENDS:
        if fmt in b.formats and b.available():
            return b
    return None


def open_member(path, fmt, inner):
    """Bytes of one member, or None if it is not there. Random access for zip and disk images; other
    formats are streamed up to the member."""
    want = inner.rstrip("/")
    if fmt == "zip":
        with zipfile.ZipFile(path) as z:
            try:
                return z.read(want)
            except KeyError:
                return None
    kind = None
    if fmt in ("disk", "image"):
        kind = DiskBackend.kind(path)
    elif fmt == "gz" and SingleBackend().as_disk(path, fmt):
        kind = "gzip"
    if kind:
        try:
            return _Tsk.open_member(path, kind, want)
        except diskimage.ImageError:
            pass
    b = backend_for(fmt)
    if b is None:
        return None
    for m, f in b.streams(path, {want}):
        if m.inner_path.rstrip("/") == want:
            return f.read()
    return None


def missing_backend_hint(fmt):
    if fmt in ("image", "disk"):
        return "install 7-Zip (macOS: brew install sevenzip · Debian/Ubuntu: apt install 7zip), " \
               "or pip install \"archivero[images]\" for raw disk images"
    return "pip install libarchive-c, or install 7-Zip"


# ----------------------------------------------------------------------------------------
# Listing and inspection
# ----------------------------------------------------------------------------------------

def _bundles(con, rows):
    """macOS sparse bundles (folders): seen as a folder detection, or by their Info.plist when the scan
    walked into them."""
    found = {}
    for path, b, newest in con.execute("SELECT path, bytes, newest FROM detections WHERE kind='sparsebundle'"):
        found[path] = (b or 0, newest)
    for path, d, name, size, mtime in rows:
        if name == "Info.plist" and d.lower().endswith(".sparsebundle") and d not in found:
            found[d] = (con.execute("SELECT COALESCE(SUM(size), 0) FROM files WHERE dir LIKE ? ESCAPE '\\'",
                                    (_like_prefix(d) + "%",)).fetchone()[0], mtime)
    return [(p, s, m) for p, (s, m) in sorted(found.items())]


def _like_prefix(d):
    return d.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _vmdk_versions(rows):
    """The states of the VMDK disks kept by Windows File History, and the paths of all their files."""
    folders = {}
    for path, d, name, size, mtime in rows:
        if filehistory.is_vmdk_version(name):
            folders.setdefault(d, []).append((path, name, size, mtime))
    states = [s for _, files in sorted(folders.items()) for s in filehistory.vmdk_states(files)]
    return states, {f[0] for files in folders.values() for f in files}


def _forget_vmdk_pieces(con):
    """Drop what earlier versions recorded for single pieces of File History disks (7-Zip took each one
    for a disk), so their disks are listed whole."""
    rows = con.execute("SELECT path, dir, name, size, mtime FROM files WHERE name LIKE '%UTC).vmdk'").fetchall()
    states, versions = _vmdk_versions(rows)
    keys = {s.key for s in states}
    for path, backend in con.execute("SELECT path, backend FROM containers").fetchall():
        if path in versions and (path not in keys or backend == "7zip"):
            con.execute("DELETE FROM members WHERE container=?", (path,))
            con.execute("DELETE FROM containers WHERE path=?", (path,))
    con.commit()


def _containers(con, paths=None, cfg=None):
    rows = con.execute("SELECT path, dir, name, size, mtime FROM files ORDER BY path").fetchall()
    sel = set(os.path.abspath(p) for p in paths) if paths else None
    min_single = (cfg or DEFAULTS)["archive_single_min_mb"] * 1024 * 1024
    vmdks = {(d, name.lower()) for _, d, name, _, _ in rows if name.lower().endswith((".vmdk", ".000"))}
    for path, size, mtime in _bundles(con, rows):
        if sel is None or path in sel:
            yield path, os.path.basename(path), size, mtime, "sparsebundle"
    states, versions = _vmdk_versions(rows)
    for s in states:  # one container per state of the disk, whatever its number of pieces and copies
        if sel is None or sel.intersection(s.paths):
            yield s.key, os.path.basename(s.key), s.size, s.mtime, "image"
    for path, d, name, size, mtime in rows:
        fmt = container_format(name)
        if not fmt or path in versions or (sel is not None and path not in sel):
            continue
        m = VMDK_EXTENT.match(name) if name.lower().endswith(".vmdk") else None
        if m and (d, (m.group(1) + ".vmdk").lower()) in vmdks:
            continue  # an extent (disk-flat.vmdk, disk-s001.vmdk): read through its descriptor
        if name.lower().endswith(".001") and (d, name.lower()[:-3] + "000") in vmdks:
            continue  # the pieces start at .000
        # Small single compressed files are mostly logs and manual pages: not worth a container,
        # unless asked for by path or they hold a disk image or an archive (disk.dd.gz).
        if fmt in SINGLE and sel is None and (size or 0) < min_single and \
                not container_format(SingleBackend.inner_name(name, fmt)):
            continue
        yield path, name, size or 0, mtime, fmt


def _save_members(con, cpath, members):
    con.execute("DELETE FROM members WHERE container=?", (cpath,))
    n = nd = total = 0
    enc = False
    for m in members:
        name = os.path.basename(m.inner_path) or m.inner_path
        if m.is_dir:
            nd += 1
            cat = sub = ext = date = None
        else:
            n += 1
            total += m.size or 0
            ext, cat, sub = classify(name)
            if cat == "video":
                cat = "video_short"  # refined only if the member is ever probed
            date, _ = best_date([(from_filename(name), "filename"), (ts_to_str(m.mtime), "mtime")])
        enc = enc or m.encrypted
        con.execute("""INSERT OR REPLACE INTO members(container,inner_path,name,ext,size,mtime,crc32,
                       is_dir,encrypted,category,subtype,date_best) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (cpath, m.inner_path, name, ext, m.size, m.mtime, m.crc32, int(m.is_dir),
                     int(m.encrypted), cat, sub, date))
    return n, nd, total, enc


def _set_container(con, path, fmt, backend, status, n=None, nd=None, total=None, note=""):
    con.execute("""INSERT INTO containers(path,format,backend,status,n_members,n_dirs,total_size,note,listed_at)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET format=excluded.format, backend=excluded.backend,
                     status=excluded.status, n_members=excluded.n_members, n_dirs=excluded.n_dirs,
                     total_size=excluded.total_size, note=excluded.note, listed_at=excluded.listed_at""",
                (path, fmt, backend, status, n, nd, total, note, time.time()))


def list_containers(con, cfg, paths=None, force=False, deep=False):
    """Read the index of every archive / disk image in the inventory (no extraction).

    Archives without an index (tar.gz, compressed disk images) above archive_stream_max_gb are
    deferred unless deep=True: listing them means decompressing them once, in memory."""
    max_stream = cfg["archive_stream_max_gb"] * 1024 ** 3
    _forget_vmdk_pieces(con)
    done = {r[0]: r[1] for r in con.execute("SELECT path, status FROM containers")}
    # Images that 7-Zip listed before The Sleuth Kit could read them (it only sees their partitions):
    # listed again, now with the files inside.
    for path, fmt in con.execute("SELECT path, format FROM containers WHERE backend = '7zip' "
                                 "AND format IN ('image', 'disk') AND COALESCE(note, '') NOT LIKE "
                                 "'The Sleuth Kit could not%'").fetchall():
        if DiskBackend.kind(path):
            done.pop(path, None)
    todo = [c for c in _containers(con, paths, cfg) if force or done.get(c[0]) not in ("listed", "inspected")]
    prog = Progress()
    stats = {}
    for i, (path, name, size, mtime, fmt) in enumerate(todo, 1):
        prog.show("Listing %d/%d · %s" % (i, len(todo), name))
        configure(cfg, lambda msg, i=i: prog.show("Listing %d/%d · %s" % (i, len(todo), msg)))
        b = backend_for(fmt)
        if b is None:
            status, note = "unsupported", missing_backend_hint(fmt)
            _set_container(con, path, fmt, None, status, note=note)
        elif not deep and not b.indexed(fmt, path) and size > max_stream:
            status, note = "deferred", "no index: listing needs one full decompression in memory (%s); " \
                                       "use 'archives list --deep' or 'inspect'" % human(size)
            _set_container(con, path, fmt, b.name, status, note=note)
        else:
            b.last = None
            try:
                n, nd, total, enc = _save_members(con, path, b.list(path))
                status = "listed"
                bname, note = getattr(b, "last", None) or (b.name, "")
                note = "; ".join(filter(None, [note, "some members are encrypted" if enc else ""]))
                _set_container(con, path, fmt, bname, status, n, nd, total, note)
            except Exception as err:  # corrupt or unreadable archive
                status = "error"
                _set_container(con, path, fmt, b.name, status, note=str(err)[:300])
        stats[status] = stats.get(status, 0) + 1
        con.commit()
    configure(cfg)
    prog.done("Archives and disk images: %d processed (%s)." % (
        len(todo), ", ".join("%s %d" % kv for kv in sorted(stats.items())) or "nothing new"))


def inspect_containers(con, cfg, paths=None, suggested=False, everything=False):
    """Hash every member by streaming it through memory (no extraction to disk)."""
    from .dupes import full_hash  # local import to avoid a cycle

    max_member = cfg["archive_member_max_gb"] * 1024 ** 3
    if suggested:
        from .analysis import Analysis
        an = Analysis(con, cfg)
        paths = [c["path"] for c in an.containers.values() if c["suggestion"] in ("inspect", "already_extracted")]
        if not paths:
            print("No archives are suggested for inspection.")
            return
    elif not paths and not everything:
        sys.exit("Say which archives to inspect: give paths, --suggested or --all.")
    targets = list(_containers(con, paths, cfg))
    prog = Progress()
    total_bytes = 0
    for i, (path, name, size, mtime, fmt) in enumerate(targets, 1):
        configure(cfg, lambda msg, i=i: prog.show("Inspecting %d/%d · %s" % (i, len(targets), msg)))
        b = backend_for(fmt)
        if b is None:
            _set_container(con, path, fmt, None, "unsupported", note=missing_backend_hint(fmt))
            continue
        try:
            listed = con.execute("SELECT status FROM containers WHERE path=?", (path,)).fetchone()
            if not listed or listed[0] not in ("listed", "inspected"):
                b.last = None
                n, nd, total, enc = _save_members(con, path, b.list(path))
                bname, note = getattr(b, "last", None) or (b.name, "")
                _set_container(con, path, fmt, bname, "listed", n, nd, total, note)
            for m, f in b.streams(path):
                if m.size and m.size > max_member:
                    continue
                h = hashlib.blake2b(digest_size=20)
                read = 0
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                    read += len(chunk)
                    total_bytes += len(chunk)
                    prog.show("Inspecting %d/%d · %s · %s read · %.1f MB/s" % (
                        i, len(targets), name, human(total_bytes), total_bytes / 1048576 / max(prog.elapsed(), .001)))
                    if read > max_member:
                        break
                if read > max_member:
                    continue
                # Single compressed files (x.bz2) do not record their size: it is known once read.
                con.execute("UPDATE members SET full_hash=?, size=CASE WHEN size>0 THEN size ELSE ? END "
                            "WHERE container=? AND inner_path=?", (h.hexdigest(), read, path, m.inner_path.rstrip("/")))
            con.execute("UPDATE containers SET status='inspected', inspected_at=? WHERE path=?", (time.time(), path))
        except Exception as err:
            con.execute("UPDATE containers SET status='error', note=? WHERE path=?", (str(err)[:300], path))
        con.commit()
    configure(cfg)
    prog.done("Inspected %d archives (%s decompressed in memory)." % (len(targets), human(total_bytes)))

    # Hash the files on disk that could match an inspected member, so matches are exact.
    rows = con.execute("""SELECT id, path, size FROM files WHERE full_hash IS NULL AND size > 0 AND size IN
                          (SELECT size FROM members WHERE full_hash IS NOT NULL)""").fetchall()
    if rows:
        from .dupes import _phase
        _phase(con, rows, full_hash, "full_hash", "Hashing files that may match archive members",
               cfg["dupes_workers"], lambda s: s)
