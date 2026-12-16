"""Mailboxes found and marked for a mail archiver (ADR 0010). Synthetic mail only."""

import gzip
import os
import tarfile
import zipfile

import pytest

from archivero import config
from archivero.archives import list_containers
from archivero.db import open_db
from archivero.mail import find_mail, list_mail, sniff
from archivero.scanner import scan
from fatimage import fat16, mbr_disk


def msg(n, sender="ana@example.org"):
    return ("From: Ana <%s>\nTo: luis@example.org\nSubject: Note %d\nDate: Mon, 3 Mar 2003 10:%02d:00 +0100\n"
            "Message-ID: <%d@example.org>\n\nHello %d\n" % (sender, n, n, n, n)).encode()


def mbox(*ns):
    return b"".join(b"From ana@example.org Mon Mar  3 10:00:00 2003\n" + msg(n) + b"\n" for n in ns)


PST = b"!BDN" + b"\x00" * 600
DBX = b"\xcf\xad\x12\xfe" + b"\x00" * 600
MSG = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600


def w(path, data):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(str(path), "wb") as f:
        f.write(data)


@pytest.fixture
def cfg(tmp_path):
    c = config.load()
    c["image_index_dir"] = str(tmp_path / "gzindex")
    return c


@pytest.fixture
def nas(tmp_path):
    r = tmp_path / "nas"
    prof = r / "Old laptop" / "Thunderbird" / "Profiles" / "x1.default"
    w(prof / "prefs.js", b"user_pref('x', 1);\n")
    lf = prof / "Mail" / "Local Folders"
    w(lf / "Inbox", mbox(1, 2))                       # .msf next to it
    w(lf / "Inbox.msf", b"// index\n")
    w(lf / "Sent", mbox(3))                           # no .msf, named like a mailbox inside a profile
    w(lf / "Trash", b"")                              # empty: nothing to read
    w(lf / "Inbox.sbd" / "Trabajo", mbox(4))
    w(lf / "Inbox.sbd" / "Trabajo.msf", b"// index\n")
    w(r / "Varios" / "correo_viejo", mbox(5, 6, 7))   # no extension, no profile: found by its content
    w(r / "Varios" / "Inbox", b"not mail, just a note\n" * 10)   # named like a mailbox, is not one
    w(r / "Varios" / "README", b"Title: notes\nAuthor: me\n\nplain text\n" * 5)  # a header-like text, 1 key
    md = r / "Maildir"
    w(md / "cur" / "1046685600.M1P1.host:2,S", msg(8))
    w(md / "new" / "1046685601.M2P1.host", msg(9))
    w(md / "tmp" / "1046685602.M3P1.host", msg(10))   # tmp/ is not delivered mail
    w(md / ".Trabajo" / "cur" / "1046685603.M4P1.host:2,S", msg(11))
    w(r / "Mac" / "Mail" / "V2" / "Trabajo.mbox" / "Messages" / "12.emlx", b"%d\n" % len(msg(12)) + msg(12))
    w(r / "Export" / "a.eml", msg(13))
    w(r / "Export" / "b.eml", msg(14))
    w(r / "mh" / "inbox" / "1", msg(15))              # MH: numbered files, each a message
    w(r / "mh" / "inbox" / "2", msg(16))
    w(r / "Data" / "1", b"\x00\x01binary" * 20)       # a numbered file that is not mail
    app = r / "App" / ".sync" / "store"                 # an application's folders named like a Maildir
    w(app / "cur" / "1046685605.M6P1.host", b"\x00signature" * 30)
    w(app / "new" / "1046685606.M6P2.host", b"\x00signature" * 30)
    w(app / "tmp" / "x", b"")
    w(r / "App" / "cur" / "1046685607.bin", msg(1))      # not a Maildir file name
    w(r / "Outlook" / "archive.pst", PST)
    w(r / "Outlook" / "broken.pst", b"\x00" * 600)
    w(r / "OE" / "Inbox.dbx", DBX)
    w(r / "OE" / "Folders.dbx", DBX)                  # the folder tree, no messages
    w(r / "Saved" / "x.msg", MSG)
    w(r / "Saved" / "y.msg", b"not an Outlook item\n" * 40)
    # Archives: a zipped profile, a tarball with an mbox without extension
    os.makedirs(str(r / "Backups"))
    with zipfile.ZipFile(str(r / "Backups" / "tb.zip"), "w") as z:
        z.writestr("x2.default/prefs.js", "user_pref('x', 1);\n")
        z.writestr("x2.default/Mail/Local Folders/Inbox", mbox(20))
        z.writestr("x2.default/Mail/Local Folders/Inbox.msf", "// index\n")
        z.writestr("x2.default/Mail/Local Folders/Drafts", mbox(21))
        z.writestr("home/Maildir/cur/1046685604.M5P1.host:2,S", msg(22))
        z.writestr("home/Maildir/new/", "")
        z.writestr("home/Maildir/tmp/", "")
        z.writestr("home/.cache/sync/cur/1046685606.M7P1.host", "x" * 200)   # an application's folder, by name
        z.writestr("home/.cache/sync/new/1046685607.M8P1.host", "x" * 200)
    src = r.parent / "src"
    w(src / "old" / "saved-mail", mbox(23, 24))
    w(src / "old" / "notes", b"nothing to see\n" * 20)
    with tarfile.open(str(r / "Backups" / "home.tar"), "w") as t:
        t.add(str(src / "old"), arcname="old")
    return r


def inventory(tmp_path, root, cfg, archives=False):
    con = open_db(str(tmp_path / "inv.db"))
    scan(con, str(root), cfg)
    list_containers(con, cfg)
    find_mail(con, cfg, archives=archives)
    return con


def found(con):
    return {(c, p): (fmt, how, n, note) for c, p, fmt, how, n, note in con.execute(
        "SELECT container, path, format, found_by, n_files, note FROM mail_sources")}


def test_sniff():
    assert sniff(mbox(1)) == "mbox"
    assert sniff(msg(1)) == "eml"
    assert sniff(msg(1).replace(b"\n", b"\r\n")) == "eml"
    assert sniff(PST) == "pst" and sniff(DBX) == "dbx" and sniff(MSG) == "ole"
    assert sniff(b"From here on, a letter.\nDear Ana,\n") is None
    assert sniff(b"Title: notes\nAuthor: me\n\ntext\n") is None
    assert sniff(b"") is None


def test_mailboxes_on_disk(tmp_path, nas, cfg):
    con = inventory(tmp_path, nas, cfg)
    got = {p[len(str(nas)) + 1:]: v for (c, p), v in found(con).items() if not c}
    lf = os.path.join("Old laptop", "Thunderbird", "Profiles", "x1.default", "Mail", "Local Folders")
    j = os.path.join
    assert got[j(lf, "Inbox")] == ("mbox", "msf", 1, None)
    assert got[j(lf, "Sent")] == ("mbox", "profile", 1, None)
    assert got[j(lf, "Inbox.sbd", "Trabajo")] == ("mbox", "msf", 1, None)
    assert got[j("Varios", "correo_viejo")] == ("mbox", "content", 1, None)
    assert got["Maildir"] == ("maildir", "name", 2, None)
    assert got[j("Maildir", ".Trabajo")] == ("maildir", "name", 1, None)
    assert got[j("Mac", "Mail", "V2", "Trabajo.mbox")] == ("emlx", "name", 1, None)
    assert got["Export"] == ("eml", "name", 2, None)
    assert got[j("mh", "inbox")] == ("mh", "name", 2, None)
    assert got[j("Outlook", "archive.pst")] == ("pst", "name", 1, None)
    assert got[j("Outlook", "broken.pst")] == ("pst", "name", 1, "no PST signature")
    assert got[j("OE", "Inbox.dbx")] == ("dbx", "name", 1, None)
    assert got[j("Saved")] == ("msg", "name", 1, None)
    assert len(got) == 13      # not: Trash (empty), Varios/Inbox, README, Data/1, Folders.dbx, tmp/
    profile = con.execute("SELECT profile FROM mail_sources WHERE path LIKE '%Sent'").fetchone()[0]
    assert profile.endswith("x1.default")
    fp = con.execute("SELECT fingerprint FROM mail_sources WHERE path LIKE '%correo_viejo'").fetchone()[0]
    assert fp.startswith("1:%d:" % len(mbox(5, 6, 7)))


def test_inside_archives_by_name_then_by_content(tmp_path, nas, cfg):
    con = inventory(tmp_path, nas, cfg)
    inside = {(os.path.basename(c), p): v[:2] for (c, p), v in found(con).items() if c}
    # By name only, an application's folder named like a Maildir is taken too
    assert inside == {("tb.zip", "x2.default/Mail/Local Folders/Inbox"): ("mbox", "msf"),
                      ("tb.zip", "x2.default/Mail/Local Folders/Drafts"): ("mbox", "profile"),
                      ("tb.zip", "home/Maildir"): ("maildir", "name"),
                      ("tb.zip", "home/.cache/sync"): ("maildir", "name")}
    find_mail(con, cfg, archives=True)
    inside = {(os.path.basename(c), p): v[:2] for (c, p), v in found(con).items() if c}
    assert inside[("home.tar", "old/saved-mail")] == ("mbox", "content")
    assert ("home.tar", "old/notes") not in inside
    assert ("tb.zip", "home/.cache/sync") not in inside          # its first bytes are not a message
    assert ("tb.zip", "home/Maildir") in inside
    # A second run reads nothing again
    n = con.execute("SELECT count(*) FROM mail_sniff").fetchone()[0]
    find_mail(con, cfg, archives=True)
    assert con.execute("SELECT count(*) FROM mail_sniff").fetchone()[0] == n
    assert len(found(con)) == 13 + 4


def test_inside_a_compressed_disk_image(tmp_path, cfg):
    pytest.importorskip("pytsk3")
    pytest.importorskip("indexed_gzip")
    r = tmp_path / "nas"
    disk = mbr_disk([fat16({"MAIL/OLDBOX": mbox(30, 31), "MAIL/EXPORT/A.EML": msg(32),
                            "DOCS/NOTES.TXT": b"notes\n" * 50})])
    os.makedirs(str(r))
    with gzip.open(str(r / "pc.dd.gz"), "wb", compresslevel=1) as f:
        f.write(disk)
    con = inventory(tmp_path, r, cfg, archives=True)
    inside = {p: v[:3] for (c, p), v in found(con).items() if c}
    assert inside == {"MAIL/OLDBOX": ("mbox", "content", 1), "MAIL/EXPORT": ("eml", "name", 1)}


def test_list_and_rerun_keeps_found_at(tmp_path, nas, cfg):
    con = inventory(tmp_path, nas, cfg)
    t0 = dict(con.execute("SELECT path, found_at FROM mail_sources"))
    w(nas / "Export" / "c.eml", msg(40))
    scan(con, str(nas), cfg)
    find_mail(con, cfg)
    t1 = dict(con.execute("SELECT path, found_at FROM mail_sources"))
    assert t1 == t0
    assert con.execute("SELECT n_files FROM mail_sources WHERE path=?", (str(nas / "Export"),)).fetchone()[0] == 3
    lines = []
    list_mail(con, lines.append)
    assert lines[0].startswith("Mailboxes: ")
    assert len(lines) == 1 + 13 + 4      # by name only: the application folder in the zip is listed too


def blake(data):
    import hashlib
    return hashlib.blake2b(data, digest_size=20).hexdigest()


def receipt(tmp_path, boxes):
    import json
    p = tmp_path / "receipt.json"
    p.write_text(json.dumps({"bitacora_receipt": 1, "archive": "/archive", "mailboxes": boxes}))
    return str(p)


def test_stage_inside_archives_into_an_inbox(tmp_path, nas, cfg):
    import json
    con = inventory(tmp_path, nas, cfg, archives=True)
    inbox = tmp_path / "inbox"
    from archivero.mail import MANIFEST, stage_mail
    assert stage_mail(con, cfg, str(inbox)) == 4
    entries = [json.loads(x) for x in (inbox / MANIFEST).read_text().splitlines()]
    by = {(os.path.basename(e["container"]), e["path"]): e for e in entries}
    md = by[("tb.zip", "home/Maildir")]
    assert md["format"] == "maildir" and len(md["files"]) == 1
    staged = inbox / md["files"][0]["staged"]
    assert staged.read_bytes() == msg(22)
    assert md["files"][0]["blake2b"] == blake(msg(22))
    old = by[("home.tar", "old/saved-mail")]
    assert (inbox / old["inbox"]).read_bytes() == mbox(23, 24)
    # The sources are untouched, and a second run copies nothing
    assert zipfile.ZipFile(str(nas / "Backups" / "tb.zip")).read("home/Maildir/cur/1046685604.M5P1.host:2,S") \
        == msg(22)
    assert stage_mail(con, cfg, str(inbox)) == 0
    # Found by name only, an application's folder is copied, found not to be mail, and left out from then on
    con2 = open_db(str(tmp_path / "inv2.db"))
    scan(con2, str(nas), cfg)
    list_containers(con2, cfg)
    find_mail(con2, cfg)
    assert any(p == "home/.cache/sync" for (p,) in con2.execute("SELECT path FROM mail_sources"))
    lines = []
    assert stage_mail(con2, cfg, str(tmp_path / "inbox3"), out=lines.append) == 3   # of 4 found by name
    assert any("not mail after all" in x for x in lines)
    assert not [n for d, _, fs in os.walk(str(tmp_path / "inbox3")) for n in fs if "1046685606" in n]
    find_mail(con2, cfg)
    assert not any(p == "home/.cache/sync" for (p,) in con2.execute("SELECT path FROM mail_sources"))
    # A budget: one mailbox at a time
    inbox2 = tmp_path / "inbox2"
    assert stage_mail(con, cfg, str(inbox2), max_gb=1e-9) == 1
    assert stage_mail(con, cfg, str(inbox2), max_gb=1e-9) == 1


def test_release_and_prune_asking_for_each_file(tmp_path, nas, cfg):
    from archivero.mail import prune_mail, release_mail, stage_mail
    con = inventory(tmp_path, nas, cfg, archives=True)
    inbox = tmp_path / "inbox"
    stage_mail(con, cfg, str(inbox))
    lf = nas / "Old laptop" / "Thunderbird" / "Profiles" / "x1.default" / "Mail" / "Local Folders"
    inb, varios = str(lf / "Inbox"), str(nas / "Varios" / "correo_viejo")
    export = str(nas / "Export")
    zip_path = str(nas / "Backups" / "tb.zip")
    boxes = [
        {"container": "", "path": inb, "format": "mbox", "messages": 2,
         "files": [{"path": inb, "size": len(mbox(1, 2)), "blake2b": blake(mbox(1, 2))}]},
        {"container": "", "path": varios, "format": "mbox", "messages": 3,
         "files": [{"path": varios, "size": len(mbox(5, 6, 7)), "blake2b": blake(mbox(5, 6, 7))}]},
        {"container": "", "path": export, "format": "eml", "messages": 2,
         "files": [{"path": os.path.join(export, n), "size": len(msg(i)), "blake2b": blake(msg(i))}
                   for n, i in (("a.eml", 13), ("b.eml", 14))]},
        {"container": zip_path, "path": "home/Maildir", "format": "maildir", "messages": 1,
         "files": [{"path": "home/Maildir/cur/1046685604.M5P1.host:2,S",
                    "inner": "home/Maildir/cur/1046685604.M5P1.host:2,S", "size": len(msg(22)),
                    "blake2b": blake(msg(22))}]},
    ]
    r = receipt(tmp_path, boxes)
    lines = []
    assert release_mail(con, r, inbox=str(inbox), out=lines.append) == 4
    assert "1 inbox copies removed" in lines[-1]
    # The marks survive a new 'archivero mail' run, and held mailboxes are not staged again
    find_mail(con, cfg, archives=True)
    assert con.execute("SELECT count(*) FROM mail_kept").fetchone()[0] == 4
    assert stage_mail(con, cfg, str(inbox)) == 0

    # The old mbox changed after the archiver read it: it is not offered
    with open(varios, "ab") as f:
        f.write(mbox(8))
    questions = []
    answers = iter(["s", "", "y"])

    def ask(q):
        questions.append(q)
        return next(answers)

    lines = []
    n, nb = prune_mail(con, r, ask=ask, out=lines.append)
    assert len(questions) == 3                       # Inbox (with its .msf), a.eml, b.eml
    assert "and its index Inbox.msf" in questions[0] and "2 messages" in questions[0]
    assert any("changed since" in x for x in lines) and any("inside archives" in x for x in lines)
    assert not os.path.exists(inb) and not os.path.exists(inb + ".msf")
    assert os.path.exists(os.path.join(export, "a.eml"))          # answered no (Enter)
    assert not os.path.exists(os.path.join(export, "b.eml"))
    assert os.path.exists(varios)
    assert n == 3 and {os.path.basename(p) for (p,) in con.execute("SELECT path FROM mail_pruned")} == \
        {"Inbox", "Inbox.msf", "b.eml"}
    assert zipfile.ZipFile(zip_path).read("home/Maildir/cur/1046685604.M5P1.host:2,S") == msg(22)
    # q stops at once
    assert prune_mail(con, r, ask=lambda q: "q", out=lines.append) == (0, 0)
    assert os.path.exists(os.path.join(export, "a.eml"))


def test_prune_needs_a_terminal(tmp_path, nas, cfg, monkeypatch):
    import io
    from archivero.mail import prune_mail
    con = inventory(tmp_path, nas, cfg)
    monkeypatch.setattr("sys.stdin", io.StringIO("s\n"))
    with pytest.raises(SystemExit):
        prune_mail(con, receipt(tmp_path, []), out=lambda x: None)


def test_receipt_that_disagrees_with_the_inventory(tmp_path, nas, cfg):
    from archivero.mail import release_mail
    con = inventory(tmp_path, nas, cfg)
    p = str(nas / "Varios" / "correo_viejo")
    con.execute("UPDATE files SET full_hash=? WHERE path=?", (blake(b"something else"), p))
    r = receipt(tmp_path, [{"container": "", "path": p, "format": "mbox", "messages": 3,
                            "files": [{"path": p, "size": len(mbox(5, 6, 7)), "blake2b": blake(mbox(5, 6, 7))}]}])
    lines = []
    assert release_mail(con, r, out=lines.append) == 0
    assert "differ" in lines[0]
    bad = tmp_path / "bad.json"
    bad.write_text('{"something": 1}')
    with pytest.raises(ValueError):
        release_mail(con, str(bad))


def test_report_shows_mail_and_held_files(tmp_path, nas, cfg):
    import csv
    from archivero.analysis import Analysis
    from archivero.mail import release_mail
    from archivero.report import report
    con = inventory(tmp_path, nas, cfg)
    p = str(nas / "Varios" / "correo_viejo")
    release_mail(con, receipt(tmp_path, [{"container": "", "path": p, "format": "mbox", "messages": 3, "files": [
        {"path": p, "size": len(mbox(5, 6, 7)), "blake2b": blake(mbox(5, 6, 7))}]}]), out=lambda x: None)
    an = Analysis(con, cfg)
    assert an.mail["by_format"]["mbox"]["n"] == 6 and an.mail["by_format"]["mbox"]["inside"] == 2 and an.mail["held"] == 1
    report(an, str(tmp_path / "report"))
    html = (tmp_path / "report" / "report.html").read_text()
    assert "Outlook Express DBX" in html and "archivero mail prune" in html
    with open(str(tmp_path / "report" / "cleanup_proposals.csv"), newline="") as f:
        rows = [r for r in csv.DictReader(f) if r["type"] == "mail_held"]
    assert len(rows) == 1 and "3 messages" in rows[0]["reason"]
