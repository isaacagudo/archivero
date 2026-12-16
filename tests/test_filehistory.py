"""VMDK disks kept by Windows File History, which puts a date in the name of every version (ADR 0012)."""

import calendar
import os

import pytest

from archivero import config
from archivero.archives import inspect_containers, list_containers, open_member
from archivero.db import open_db
from archivero.diskimage import parent_folders
from archivero.filehistory import original_name, vmdk_states
from archivero.scanner import scan
from fatimage import fat16, mbr_disk, vmdk_descriptor, vmdk_extent

PIECE = 4 * 1024 * 1024
OLD, NEW = b"first draft\n" * 50, b"second draft\n" * 50
NOTE = "DOCS/NOTE.TXT"


def utc(s):
    y, mo, d, h, mi, sec = (int(x) for x in s.replace(" ", "_").split("_"))
    return calendar.timegm((y, mo, d, h, mi, sec))


def put(folder, name, stamp, mtime, data):
    """A version as File History stores it: the date of the copy in the name, the original modification time."""
    base, ext = os.path.splitext(name)
    os.makedirs(str(folder), exist_ok=True)
    path = os.path.join(str(folder), "%s (%s UTC)%s" % (base, stamp, ext))
    with open(path, "wb") as f:
        f.write(data)
    os.utime(path, (mtime, mtime))
    return path


def split(disk, name):
    """{piece name: bytes} and the extent lines of a descriptor."""
    parts = [disk[i:i + PIECE] for i in range(0, len(disk), PIECE)]
    names = ["%s-s%03d.vmdk" % (name, i + 1) for i in range(len(parts))]
    return dict(zip(names, map(vmdk_extent, parts))), [(len(p) // 512, n) for p, n in zip(parts, names)]


def test_names():
    assert original_name("pc-s001 (2015_06_10 09_00_00 UTC).vmdk") == ("pc-s001.vmdk", "2015_06_10 09_00_00")
    assert original_name("README (2015_06_10 09_00_00 UTC)") == ("README", "2015_06_10 09_00_00")
    assert original_name("holiday (2015).vmdk") == ("holiday (2015).vmdk", None)


def test_states_are_grouped_by_modification_time():
    def f(piece, stamp, mtime, size=10):
        name = "pc%s (2015_06_%s 10_00_00 UTC).vmdk" % (piece, stamp)
        return "/b/" + name, name, size, mtime

    files = [f("", "01", 900), f("-s001", "01", 1000), f("-s002", "01", 1002),
             f("-s002", "03", 1002),                        # the same version copied again
             f("-s001", "05", 9000), f("", "05", 8000),     # a state whose second piece was never copied
             ("/b/other.vmdk", "other.vmdk", 5, 1000)]
    whole, partial = vmdk_states(files)
    assert (whole.disk, whole.missing, whole.size) == ("pc.vmdk", [], 20)
    assert whole.key == "/b/pc-s001 (2015_06_01 10_00_00 UTC).vmdk" and len(whole.paths) == 3
    assert whole.descriptor == "/b/pc (2015_06_01 10_00_00 UTC).vmdk"
    assert partial.missing == ["pc-s002.vmdk"]
    assert partial.descriptor == "/b/pc (2015_06_05 10_00_00 UTC).vmdk"


def test_parent_of_a_clone_in_another_folder(tmp_path):
    clone, server = tmp_path / "VMs" / "Clone", tmp_path / "VMs" / "Server"
    os.makedirs(str(clone))
    os.makedirs(str(server))
    folders, name = parent_folders(str(clone), "D:\\Work\\VMs\\Server\\Server.vmdk")
    assert name == "Server.vmdk" and folders == [str(clone), str(server)]
    assert parent_folders(str(clone), "Server.vmdk") == ([str(clone)], "Server.vmdk")


@pytest.fixture
def history(tmp_path):
    """Two whole states of a split disk (the first with a piece copied twice), one state cut short, and a
    snapshot taken on the first state."""
    r = tmp_path / "nas" / "FileHistory"
    old, ext = split(mbr_disk([fat16({NOTE: OLD})]), "pc")
    new, _ = split(mbr_disk([fat16({NOTE: NEW})]), "pc")
    assert len(old) > 1
    t1, t2, t3 = utc("2015_06_08 18_30_00"), utc("2015_07_03 12_00_00"), utc("2015_08_03 12_00_00")
    last = sorted(old)[-1]
    for name, data in old.items():
        put(r, name, "2015_06_10 09_00_00", t1 + (name == last), data)
    put(r, last, "2015_06_17 09_00_00", t1 + 1, old[last])
    put(r, "pc.vmdk", "2015_06_10 09_00_00", t1 - 900, vmdk_descriptor(ext, 0xA1))
    for name, data in new.items():
        put(r, name, "2015_07_06 09_00_00", t2, data)
    put(r, "pc.vmdk", "2015_07_06 09_00_00", t2 + 7, vmdk_descriptor(ext, 0xB2))
    put(r, last, "2015_08_05 09_00_00", t3, new[last])
    empty, snap_ext = split(b"\0" * sum(n * 512 for n, _ in ext), "pc-000001")
    for name, data in empty.items():
        put(r, name, "2015_09_01 09_00_00", t3 + 9000, data)
    put(r, "pc-000001.vmdk", "2015_09_01 09_00_00", t3 + 8000,
        vmdk_descriptor(snap_ext, 0xC3, parent_cid=0xA1, parent="pc.vmdk"))
    # A linked clone, in its own folder, names its parent by the path it had on the computer
    clone, clone_ext = split(b"\0" * sum(n * 512 for n, _ in ext), "clone")
    for name, data in clone.items():
        put(r.parent / "clone", name, "2015_09_01 09_00_00", t3 + 9000, data)
    put(r.parent / "clone", "clone.vmdk", "2015_09_01 09_00_00", t3 + 8000,
        vmdk_descriptor(clone_ext, 0xC4, parent_cid=0xA1, parent="D:\\VMs\\FileHistory\\pc.vmdk"))
    return tmp_path / "nas"


def test_split_disks_are_read_state_by_state(tmp_path, history):
    pytest.importorskip("pytsk3")
    pytest.importorskip("pyvmdk")
    cfg = config.load()
    con = open_db(str(tmp_path / "inv.db"))
    scan(con, str(history), cfg)
    stale = con.execute("SELECT path FROM files WHERE name LIKE 'pc-s002 (2015_06_10%'").fetchone()[0]
    con.execute("INSERT INTO containers(path, format, backend, status) VALUES(?, 'image', '7zip', 'listed')", (stale,))
    con.execute("INSERT INTO members(container, inner_path, size) VALUES(?, '0.img', 1)", (stale,))
    list_containers(con, cfg)
    rows = {os.path.basename(p): (b, st, note) for p, b, st, note in con.execute(
        "SELECT path, backend, status, note FROM containers")}
    first, second = "pc-s001 (2015_06_10 09_00_00 UTC).vmdk", "pc-s001 (2015_07_06 09_00_00 UTC).vmdk"
    snap = "pc-000001-s001 (2015_09_01 09_00_00 UTC).vmdk"
    clone = "clone-s001 (2015_09_01 09_00_00 UTC).vmdk"
    cut = [n for n, v in rows.items() if v[1] == "error"]
    assert set(rows) == {first, second, snap, clone} | set(cut) and len(cut) == 1
    assert "File History kept only 1 of the " in rows[cut[0]][2]
    assert rows[first][:2] == ("tsk+vmdk", "listed")
    assert "pc.vmdk as of 2015-06-08 18:30 UTC, from File History" in rows[first][2]
    inspect_containers(con, cfg, everything=True)

    folder = os.path.dirname(stale)
    assert open_member(os.path.join(folder, first), "image", NOTE) == OLD
    assert open_member(os.path.join(folder, second), "image", NOTE) == NEW
    # The snapshot reads through the state it was taken on, not through the latest one
    assert open_member(os.path.join(folder, snap), "image", NOTE) == OLD
    assert open_member(os.path.join(os.path.dirname(folder), "clone", clone), "image", NOTE) == OLD
    hashes = dict(con.execute("SELECT container, full_hash FROM members WHERE inner_path=?", (NOTE,)))
    assert len(hashes) == 4 and hashes[os.path.join(folder, first)] == hashes[os.path.join(folder, snap)]
    assert not con.execute("SELECT 1 FROM members WHERE container=?", (stale,)).fetchone()
