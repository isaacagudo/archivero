"""Disk images (raw and gzip-compressed) and single compressed files, read in place (ADR 0009)."""

import bz2
import csv
import gzip
import hashlib
import io
import lzma
import os
import zipfile

import pytest

from archivero import config
from archivero.analysis import Analysis
from archivero.archives import container_format, inspect_containers, list_containers, open_member
from archivero.db import open_db
from archivero.diskimage import looks_like_disk
from archivero.known import BloomFilter, run_known
from archivero.report import report
from archivero.scanner import scan
from fatimage import fat16, mbr_disk
from test_osversion import make_hive

PHOTO = bytes(range(256)) * 40          # 10 KB, not a real picture
NOTES = b"shopping list\n" * 10
PRODSPEC = b"[Product Specification]\r\nProduct=Windows XP Professional\r\nVersion=5.0\r\n"
DLL = b"MZ" + b"\x90" * 3000           # a 'DLL' whose SHA-1 is in the test Bloom filter


def blake(data):
    return hashlib.blake2b(data, digest_size=20).hexdigest()


def w(path, data):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), "wb") as f:
        f.write(data)


def drive_c():
    return fat16({"WINDOWS/SYSTEM32/PRODSPEC.INI": PRODSPEC, "WINDOWS/SYSTEM32/SHELL32.DLL": DLL,
                  "DOCUME~1/ANA/MYDOCU~1/NOTES.TXT": NOTES})


def drive_d():
    return fat16({"DCIM/100CANON/IMG_0001.JPG": PHOTO})


@pytest.fixture
def cfg(tmp_path):
    c = config.load()
    c["image_index_dir"] = str(tmp_path / "gzindex")
    return c


@pytest.fixture
def nas(tmp_path):
    r = tmp_path / "nas"
    disk = mbr_disk([drive_c(), drive_d()])
    w(r / "Backups" / "old-pc.dd", disk)
    with gzip.open(str(r / "Backups" / "laptop.dd.gz"), "wb", compresslevel=1) as f:
        f.write(disk)
    w(r / "Backups" / "camera-card.img", drive_d())       # a bare file system, no partition table
    w(r / "Photos" / "IMG_0001.JPG", PHOTO)               # the photo is also on disk
    return r


def inventory(tmp_path, root, cfg):
    con = open_db(str(tmp_path / "inv.db"))
    scan(con, str(root), cfg)
    return con


def test_formats_and_magic():
    assert container_format("disk.dd") == "disk"
    assert container_format("Card.IMG") == "disk"
    assert container_format("laptop.dd.gz") == "gz"
    assert container_format("dump.sql.xz") == "xz"
    assert container_format("old.tar.gz") == "tar"
    assert looks_like_disk(mbr_disk([drive_d()])[:65536]) == "mbr_or_boot_sector"
    assert looks_like_disk(b"plain text " * 6000) is None


def test_list_and_inspect_disk_images(tmp_path, nas, cfg):
    pytest.importorskip("pytsk3")
    pytest.importorskip("indexed_gzip")
    con = inventory(tmp_path, nas, cfg)
    list_containers(con, cfg)
    rows = {os.path.basename(p): (fmt, b, st, n, note) for p, fmt, b, st, n, note in con.execute(
        "SELECT path, format, backend, status, n_members, note FROM containers")}
    assert rows["old-pc.dd"][:4] == ("disk", "tsk", "listed", 4)
    assert rows["laptop.dd.gz"][:4] == ("gz", "tsk+gzip-index", "listed", 4)
    assert "compressed disk image" in rows["laptop.dd.gz"][4]
    assert rows["camera-card.img"][:4] == ("disk", "tsk", "listed", 1)
    names = {i for (i,) in con.execute("SELECT inner_path FROM members WHERE container LIKE '%old-pc.dd' "
                                       "AND is_dir=0")}
    assert names == {"p1-fat16/WINDOWS/SYSTEM32/PRODSPEC.INI", "p1-fat16/WINDOWS/SYSTEM32/SHELL32.DLL",
                     "p1-fat16/DOCUME~1/ANA/MYDOCU~1/NOTES.TXT", "p2-fat16/DCIM/100CANON/IMG_0001.JPG"}
    # No partition table: no prefix
    assert con.execute("SELECT inner_path FROM members WHERE container LIKE '%camera-card.img'").fetchone()[0] \
        == "DCIM"
    # The gzip seek index was kept in the cache folder, not next to the image
    assert len(os.listdir(cfg["image_index_dir"])) == 1
    assert not [n for n in os.listdir(str(nas / "Backups")) if n.endswith(".gzidx")]

    inspect_containers(con, cfg, everything=True)
    got = dict(con.execute("SELECT container || '/' || inner_path, full_hash FROM members WHERE is_dir=0"))
    gz = str(nas / "Backups" / "laptop.dd.gz")
    assert got[gz + "/p2-fat16/DCIM/100CANON/IMG_0001.JPG"] == blake(PHOTO)
    assert got[gz + "/p1-fat16/DOCUME~1/ANA/MYDOCU~1/NOTES.TXT"] == blake(NOTES)
    assert got[str(nas / "Backups" / "camera-card.img") + "/DCIM/100CANON/IMG_0001.JPG"] == blake(PHOTO)

    # One member, with random access
    assert open_member(gz, "gz", "p1-fat16/DOCUME~1/ANA/MYDOCU~1/NOTES.TXT") == NOTES
    assert open_member(str(nas / "Backups" / "old-pc.dd"), "disk", "p2-fat16/DCIM/100CANON/IMG_0001.JPG") == PHOTO
    assert open_member(gz, "gz", "p1-fat16/nothing.txt") is None

    an = Analysis(con, cfg)
    assert an.containers[gz]["status"] == "inspected"


def test_compressed_image_deferred_without_deep(tmp_path, nas, cfg):
    pytest.importorskip("pytsk3")
    pytest.importorskip("indexed_gzip")
    con = inventory(tmp_path, nas, cfg)
    cfg["archive_stream_max_gb"] = 0
    list_containers(con, cfg)
    st, note = con.execute("SELECT status, note FROM containers WHERE path LIKE '%laptop.dd.gz'").fetchone()
    assert st == "deferred" and "--deep" in note
    list_containers(con, cfg, deep=True)
    st, n = con.execute("SELECT status, n_members FROM containers WHERE path LIKE '%laptop.dd.gz'").fetchone()
    assert (st, n) == ("listed", 4)
    # With the seek index saved, the image is no longer index-less: a re-listing is not deferred
    list_containers(con, cfg, paths=[str(nas / "Backups" / "laptop.dd.gz")], force=True)
    assert con.execute("SELECT status FROM containers WHERE path LIKE '%laptop.dd.gz'").fetchone()[0] == "listed"


def test_single_compressed_files(tmp_path, cfg):
    r = tmp_path / "nas"
    big = os.urandom(1_500_000)
    w(r / "dump.bin.xz", lzma.compress(big))
    w(r / "notes.txt.bz2", bz2.compress(os.urandom(1_200_000)))
    w(r / "small.log.gz", gzip.compress(b"tiny log\n"))           # below archive_single_min_mb: skipped
    w(r / "big.csv.gz", gzip.compress(os.urandom(1_100_000)))
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    rows = {os.path.basename(c): (i, s) for c, i, s in con.execute(
        "SELECT container, inner_path, size FROM members")}
    assert set(rows) == {"dump.bin.xz", "notes.txt.bz2", "big.csv.gz"}
    assert rows["big.csv.gz"] == ("big.csv", 1_100_000)          # gzip records its size
    assert rows["dump.bin.xz"] == ("dump.bin", 0)                # known only once read
    inspect_containers(con, cfg, everything=True)
    size, h = con.execute("SELECT size, full_hash FROM members WHERE inner_path='dump.bin'").fetchone()
    assert (size, h) == (len(big), blake(big))
    assert open_member(str(r / "dump.bin.xz"), "xz", "dump.bin") == big


def test_known_and_os_versions_inside_archives(tmp_path, nas, cfg):
    pytest.importorskip("pytsk3")
    pytest.importorskip("indexed_gzip")
    hive = make_hive({"ProductName": "Windows 7 Professional", "CSDVersion": "Service Pack 1",
                      "CurrentVersion": "6.1", "CurrentBuildNumber": "7601"})
    with zipfile.ZipFile(str(nas / "Backups" / "win7-drive.zip"), "w") as z:
        z.writestr("C/Windows/System32/config/SOFTWARE", hive)
        z.writestr("C/Windows/System32/shell32.dll", DLL)
        z.writestr("C/Program Files/Tool/tool.exe", b"MZ unknown tool" * 50)
        z.writestr("C/Users/ana/Documents/letter.docx", b"PK personal letter")
    bloom = str(tmp_path / "known.bloom")
    BloomFilter.write(bloom, [hashlib.sha1(DLL).hexdigest().upper().encode()], n=100)
    con = inventory(tmp_path, nas, cfg)
    list_containers(con, cfg)
    run_known(con, cfg, bloom=[bloom], archives=True)

    status = dict(con.execute("SELECT m.container || '/' || m.inner_path, k.status FROM members m "
                              "JOIN known k ON k.hash = m.full_hash"))
    zpath = str(nas / "Backups" / "win7-drive.zip")
    gz = str(nas / "Backups" / "laptop.dd.gz")
    assert status[zpath + "/C/Windows/System32/shell32.dll"] == "known"
    assert status[zpath + "/C/Program Files/Tool/tool.exe"] == "unknown"
    assert status[gz + "/p1-fat16/WINDOWS/SYSTEM32/SHELL32.DLL"] == "known"
    assert not [k for k in status if k.endswith("letter.docx") or k.endswith("NOTES.TXT")]  # personal: never

    vers = dict(con.execute("SELECT container || '/' || inner_path, os_version FROM member_versions"))
    assert '"Windows 7 Professional Service Pack 1"' in vers[zpath + "/C/Windows/System32/config/SOFTWARE"]
    assert "Windows XP" in vers[gz + "/p1-fat16/WINDOWS/SYSTEM32/PRODSPEC.INI"]

    an = Analysis(con, cfg)
    assert "Windows 7 Professional Service Pack 1" in an.containers[zpath]["hint"]
    assert an.containers[gz]["known"] == 1
    out = tmp_path / "report"
    report(an, str(out), 3)
    with open(str(out / "archive_members.csv"), encoding="utf-8") as f:
        rows = {(r["container"].split("/")[-1], r["inner_path"]): r["known"] for r in csv.DictReader(f)}
    assert rows[("win7-drive.zip", "C/Windows/System32/shell32.dll")].startswith("bloom:")
    assert rows[("win7-drive.zip", "C/Users/ana/Documents/letter.docx")] == ""

    # A second run reads nothing again
    from archivero.known import archive_candidates
    assert archive_candidates(con, cfg) == {}


def test_media_inside_disk_image(tmp_path, cfg):
    pytest.importorskip("pytsk3")
    pytest.importorskip("indexed_gzip")
    Image = pytest.importorskip("PIL.Image")
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 30, 30)).save(buf, "JPEG")
    jpg = buf.getvalue()
    r = tmp_path / "nas"
    with gzip.open(_mk(r / "card.img.gz"), "wb") as f:
        f.write(fat16({"DCIM/100CANON/IMG_0042.JPG": jpg}))
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    from archivero.media_index import build_media_index
    build_media_index(con, cfg, archives=True)
    row = con.execute("SELECT width, height, status FROM media WHERE hash=?", (blake(jpg),)).fetchone()
    assert row == (64, 48, "ok")
    inst = con.execute("SELECT origin, inner_path FROM media_instances WHERE hash=?", (blake(jpg),)).fetchall()
    assert inst == [("member", "DCIM/100CANON/IMG_0042.JPG")]


def _mk(path):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    return str(path)


# ---------------------------------------------------------------- virtual machine disks and pieces

def _members(con, name):
    return dict(con.execute("SELECT inner_path, full_hash FROM members WHERE is_dir=0 AND container LIKE ?",
                            ("%/" + name,)))


def _photo_path(prefix=""):
    return prefix + "DCIM/100CANON/IMG_0001.JPG"


def test_split_raw_and_vdi(tmp_path, cfg):
    pytest.importorskip("pytsk3")
    from fatimage import vdi
    r = tmp_path / "nas"
    disk = mbr_disk([drive_c(), drive_d()])
    piece = 3 * 1024 * 1024
    for i in range(0, len(disk), piece):
        w(r / "split" / ("pc.dd.%03d" % (i // piece + 1)), disk[i:i + piece])
    w(r / "vm" / "xp.vdi", vdi(disk))
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    rows = {os.path.basename(p): (b, n) for p, b, n in con.execute(
        "SELECT path, backend, n_members FROM containers")}
    assert rows == {"pc.dd.001": ("tsk+split", 4), "xp.vdi": ("tsk+vdi", 4)}   # .002… are not containers
    inspect_containers(con, cfg, everything=True)
    for name in ("pc.dd.001", "xp.vdi"):
        assert _members(con, name)[_photo_path("p2-fat16/")] == blake(PHOTO)
        assert _members(con, name)["p1-fat16/DOCUME~1/ANA/MYDOCU~1/NOTES.TXT"] == blake(NOTES)


def _run(*cmd):
    import subprocess
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_vmdk_vhd_qcow2_through_libyal(tmp_path, cfg):
    """VMDK (sparse, stream-optimized, flat, split, snapshot), VHD, VHDX and QCOW2, made with qemu-img."""
    import shutil
    pytest.importorskip("pytsk3")
    for mod in ("pyvmdk", "pyvhdi", "pyqcow"):
        pytest.importorskip(mod)
    if not shutil.which("qemu-img"):
        pytest.skip("qemu-img is needed to build the test images")
    r = tmp_path / "nas"
    os.makedirs(str(r / "vms"))
    raw = tmp_path / "disk.raw"
    w(raw, mbr_disk([drive_c(), drive_d()]))
    out = str(r / "vms")
    for sub in ("monolithicSparse", "streamOptimized", "monolithicFlat", "twoGbMaxExtentSparse"):
        _run("qemu-img", "convert", "-f", "raw", "-O", "vmdk", "-o", "subformat=" + sub, str(raw),
             os.path.join(out, sub + ".vmdk"))
    _run("qemu-img", "create", "-q", "-f", "vmdk", "-b", "monolithicSparse.vmdk", "-F", "vmdk",
         os.path.join(out, "monolithicSparse-000001.vmdk"))
    _run("qemu-img", "convert", "-f", "raw", "-O", "vpc", str(raw), os.path.join(out, "dynamic.vhd"))
    _run("qemu-img", "convert", "-f", "raw", "-O", "vhdx", str(raw), os.path.join(out, "disk.vhdx"))
    _run("qemu-img", "convert", "-f", "raw", "-O", "qcow2", str(raw), os.path.join(out, "disk.qcow2"))
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    rows = {os.path.basename(p): (b, n) for p, b, n in con.execute(
        "SELECT path, backend, n_members FROM containers")}
    # Extents (-flat.vmdk, -s001.vmdk) are read through their descriptor, never on their own
    assert rows == {"monolithicSparse.vmdk": ("tsk+vmdk", 4), "streamOptimized.vmdk": ("tsk+vmdk", 4),
                    "monolithicFlat.vmdk": ("tsk+vmdk", 4), "twoGbMaxExtentSparse.vmdk": ("tsk+vmdk", 4),
                    "monolithicSparse-000001.vmdk": ("tsk+vmdk", 4), "dynamic.vhd": ("tsk+vhd", 4),
                    "disk.vhdx": ("tsk+vhd", 4), "disk.qcow2": ("tsk+qcow2", 4)}
    inspect_containers(con, cfg, everything=True)
    for name in rows:
        assert _members(con, name)[_photo_path("p2-fat16/")] == blake(PHOTO), name
    vm = os.path.join(out, "streamOptimized.vmdk")
    assert open_member(vm, "image", "p1-fat16/DOCUME~1/ANA/MYDOCU~1/NOTES.TXT") == NOTES


def test_images_listed_by_7zip_before_are_listed_again(tmp_path, cfg):
    pytest.importorskip("pytsk3")
    from fatimage import vdi
    r = tmp_path / "nas"
    w(r / "xp.vdi", vdi(mbr_disk([drive_d()])))
    con = inventory(tmp_path, r, cfg)
    path = str(r / "xp.vdi")
    con.execute("INSERT INTO containers(path, format, backend, status, n_members) VALUES(?, 'image', '7zip', "
                "'listed', 1)", (path,))
    con.execute("INSERT INTO members(container, inner_path, size) VALUES(?, '0.fat', 1)", (path,))
    list_containers(con, cfg)
    assert con.execute("SELECT backend FROM containers").fetchone()[0] == "tsk+vdi"
    assert _photo_path() in _members(con, "xp.vdi")


def test_ewf_e01(tmp_path, cfg):
    import shutil
    import subprocess
    pytest.importorskip("pytsk3")
    pytest.importorskip("pyewf")
    if not shutil.which("ewfacquirestream"):
        pytest.skip("ewfacquirestream (ewf-tools) is needed to build the test image")
    r = tmp_path / "nas"
    os.makedirs(str(r))
    subprocess.run(["ewfacquirestream", "-q", "-t", str(r / "evidence"), "-c", "none", "-C", "x", "-D", "x",
                    "-E", "x", "-e", "x", "-N", "x"], input=mbr_disk([drive_c(), drive_d()]), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    assert con.execute("SELECT backend, n_members FROM containers").fetchone() == ("tsk+ewf", 4)
    inspect_containers(con, cfg, everything=True)
    assert _members(con, "evidence.E01")[_photo_path("p2-fat16/")] == blake(PHOTO)


# ---------------------------------------------------------------- Time Machine and macOS sparse bundles

def time_machine_volume():
    """Two Time Machine backups on HFS+: an unchanged photo (a file hard link), an unchanged folder
    (a folder hard link) and a document that changed between them."""
    from hfsimage import hfsplus
    first, second = "Backups.backupdb/Mac/2011-01-01-120000/HD/", "Backups.backupdb/Mac/2011-02-01-120000/HD/"
    return hfsplus(files={first + "Users/ana/notes.txt": b"version 1\n", second + "Users/ana/notes.txt": b"version 2\n"},
                   linked_files={"photo": PHOTO},
                   file_links={first + "Users/ana/photo.jpg": "photo", second + "Users/ana/photo.jpg": "photo"},
                   linked_dirs={"apps": {"Calc.txt": b"calculator" * 50}},
                   dir_links={first + "Applications": "apps", second + "Applications": "apps"})


def test_time_machine_sparsebundle(tmp_path, cfg):
    pytest.importorskip("pytsk3")
    from fatimage import sparsebundle
    r = tmp_path / "nas"
    bundle = r / "Backups" / "Mac.sparsebundle"
    sparsebundle(str(bundle), mbr_disk([time_machine_volume()]), band=256 * 1024)
    con = inventory(tmp_path, r, cfg)
    # The bands are measured in bulk, not inventoried one by one
    assert not con.execute("SELECT 1 FROM files WHERE dir LIKE '%sparsebundle%'").fetchone()
    assert con.execute("SELECT kind FROM detections WHERE path=?", (str(bundle),)).fetchone() == ("sparsebundle",)
    list_containers(con, cfg)
    fmt, backend, n, note = con.execute("SELECT format, backend, n_members, note FROM containers").fetchone()
    assert (fmt, backend) == ("sparsebundle", "tsk+sparsebundle")
    assert "Time Machine: 2 backups of Mac, 2011-01-01 to 2011-02-01" in note
    files = _members(con, "Mac.sparsebundle")
    # Each version of each file once, wherever its hard links are; no private HFS+ folders
    assert sorted(p.split("/HD/")[1] for p in files) == ["Applications/Calc.txt", "Users/ana/notes.txt",
                                                        "Users/ana/notes.txt", "Users/ana/photo.jpg"]
    inspect_containers(con, cfg, everything=True)
    got = sorted(_members(con, "Mac.sparsebundle").values())
    assert got == sorted([blake(PHOTO), blake(b"version 1\n"), blake(b"version 2\n"), blake(b"calculator" * 50)])
    photo = [p for p in files if p.endswith("photo.jpg")][0]
    assert open_member(str(bundle), "sparsebundle", photo) == PHOTO


def test_encrypted_sparsebundle_is_reported(tmp_path, cfg):
    pytest.importorskip("pytsk3")
    from fatimage import sparsebundle
    r = tmp_path / "nas"
    bundle = r / "Secret.sparsebundle"
    sparsebundle(str(bundle), mbr_disk([drive_d()]))
    w(bundle / "token", b"encrcdsa" + b"\0" * 100)
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    status, note = con.execute("SELECT status, note FROM containers").fetchone()
    assert status == "error" and "encrypted" in note


def test_apfs_volume(tmp_path, cfg):
    import shutil
    import subprocess
    pytest.importorskip("pytsk3")
    pytest.importorskip("pyfsapfs")
    if not shutil.which("mkapfs"):
        pytest.skip("mkapfs (apfsprogs) is needed to build the test image")
    r = tmp_path / "nas"
    img = r / "mac.img"
    w(img, b"")
    os.truncate(str(img), 512 * 1024 * 1024)
    subprocess.run(["mkapfs", str(img)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    con = inventory(tmp_path, r, cfg)
    list_containers(con, cfg)
    status, note = con.execute("SELECT status, note FROM containers").fetchone()
    assert status == "listed" and note.startswith("file systems: apfs")
