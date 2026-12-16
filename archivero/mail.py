"""`archivero mail`: find the mailboxes of a backup and mark them for a mail archiver (ADR 0010).

archivero does not read messages. It finds mail stores (mbox files, Maildir and MH folders, Apple Mail
`.emlx` mailboxes, folders of `.eml` or `.msg` files, Outlook PST/OST, Outlook Express DBX, Outlook for
Mac OLM), on disk and inside listed archives and disk images, and writes one row per store to the
`mail_sources` table. A mail archiver such as bitácora reads that table (read-only) and processes the
stores at its own pace.

Recognition uses names first (extension, a Thunderbird `.msf` index next to a file, a mailbox name inside
a Thunderbird profile, `cur`/`new` folders) and then the first bytes of each candidate (`From ` lines,
RFC 822 headers, the PST and DBX signatures), so an mbox without an extension outside any profile is found
too, and a file named like a mailbox that is not one is left out. Only the first 4 KiB of a file are read.
"""

import hashlib
import json
import os
import posixpath
import re
import time

from .categories import MBOX_NAMES
from .util import Progress, human

SNIFF_BYTES = 4096
MIN_BYTES = 64

# One row per message file: these formats are folders of files.
FOLDER_FORMATS = ("maildir", "emlx", "eml", "mh", "msg")
FORMATS = ("mbox",) + FOLDER_FORMATS + ("pst", "dbx", "olm")

PST_MAGIC = b"!BDN"
DBX_MAGIC = b"\xcf\xad\x12\xfe"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# Outlook Express keeps its folder tree and bookkeeping in .dbx files that hold no messages.
DBX_NOT_MAILBOXES = {"folders.dbx", "offline.dbx", "pop3uidl.dbx", "cleanup.dbx"}

HEADER = re.compile(rb"^[!-9;-~]+:[ \t]?")
KEY_HEADERS = {b"from", b"to", b"date", b"subject", b"message-id", b"received", b"return-path",
               b"delivered-to", b"x-mozilla-status", b"mime-version", b"reply-to", b"cc", b"in-reply-to"}
# Maildir file names: <seconds>.<unique part>.<host>[:2,<flags>] (also ';2,' or '!2,' where ':' is not allowed).
MAILDIR_NAME = re.compile(r"^\d{9,10}\.[A-Za-z0-9_=#-]+\.[^/:;!]+([:;!]2,[A-Za-z]*)?$")
MAILDIR_SAMPLE = 3      # files of each Maildir whose first bytes are read: they must be messages
MAIL_PARENTS = {"mail", "imapmail", "local folders", "mailboxes", "eudora", "mailbox"}


# ---------------------------------------------------------------- recognizing content
def _header_block(lines):
    """Do these lines start like an RFC 822 header (at least two of the usual fields, nothing else)?"""
    keys, n = set(), 0
    for line in lines:
        if not line.strip():
            break
        if line[:1] in (b" ", b"\t"):
            continue
        if not HEADER.match(line):
            return False
        keys.add(line.split(b":", 1)[0].strip().lower())
        n += 1
    return n >= 2 and len(keys & KEY_HEADERS) >= 2


def sniff(head):
    """Mail format of a file from its first bytes: 'mbox', 'eml', 'pst', 'dbx', 'ole' or None."""
    if head.startswith(PST_MAGIC):
        return "pst"
    if head.startswith(DBX_MAGIC):
        return "dbx"
    if head.startswith(OLE_MAGIC):
        return "ole"
    lines = head.replace(b"\r\n", b"\n").split(b"\n")
    if len(lines) > 1:
        lines = lines[:-1]   # the last line may be cut
    if head.startswith(b"From ") and len(lines) > 1:
        return "mbox" if _header_block(lines[1:]) else None
    return "eml" if _header_block(lines) else None


# ---------------------------------------------------------------- candidates by name
def _ext(name):
    low = name.lower()
    if low.endswith(".partial.emlx"):
        return "emlx"
    return low.rsplit(".", 1)[-1] if "." in low.lstrip(".") else ""


def _guess(name, ext, dirname, names_in_dir, in_profile, sep):
    """(format, how) suggested by the name alone, or (None, None). Also tells which files need a look at
    their first bytes: format 'sniff'."""
    low = name.lower()
    base = dirname.rsplit(sep, 1)[-1].lower() if dirname else ""
    if low.endswith(".msf") or low.startswith("._"):
        return None, None
    if base in ("cur", "new") and MAILDIR_NAME.match(name):
        return "maildir", "name"
    if ext in ("mbox", "mbx") or (low == "mbox" and dirname.lower().endswith(".mbox")):
        return "mbox", "name"
    if ext == "emlx":
        return "emlx", "name"
    if ext == "eml":
        return "eml", "name"
    if ext in ("pst", "ost"):
        return "pst", "name"
    if ext == "dbx":
        return (None, None) if low in DBX_NOT_MAILBOXES else ("dbx", "name")
    if ext == "olm":
        return "olm", "name"
    if ext == "msg":
        return "msg", "name"
    if not ext:
        if (low + ".msf") in names_in_dir:
            return "mbox", "msf"
        if in_profile and low in MBOX_NAMES:
            return "mbox", "profile"
        if low.isdigit():
            return "mh", "name"
        return "sniff", None
    return None, None


def _confirm(fmt, how, seen):
    """Combine the guess from the name with what the first bytes say: (format, how, note) or None to drop.
    seen is the sniff() result, or False when the bytes were not read."""
    if seen is False:
        return None if fmt in ("sniff", "mh") else (fmt, how, None)
    if fmt == "sniff":
        return ("mbox", "content", None) if seen == "mbox" else ("eml", "content", None) if seen == "eml" else None
    if fmt == "mbox":
        if seen == "mbox":
            return fmt, how, None
        return fmt, how, "does not start like an mbox"
    if fmt == "mh":
        return ("mh", how, None) if seen == "eml" else None
    if fmt == "pst" and seen != "pst":
        return fmt, how, "no PST signature"
    if fmt == "dbx" and seen != "dbx":
        return fmt, how, "no DBX signature"
    if fmt == "msg" and seen != "ole":
        return None
    return fmt, how, None


def _needs_sniff(fmt):
    return fmt in ("sniff", "mbox", "mh", "pst", "dbx", "msg", "maildir")


def _group(fmt, path, dirname, sep):
    """The path that stands for the mailbox: the file, or its folder."""
    if fmt == "maildir":
        return dirname.rsplit(sep, 1)[0] if sep in dirname else ""
    if fmt == "emlx":
        d = dirname
        while d:
            if d.lower().endswith(".mbox"):
                return d
            if sep not in d:
                break
            d = d.rsplit(sep, 1)[0]
        return dirname
    if fmt in FOLDER_FORMATS:
        return dirname
    return path


class _Acc:
    """A mailbox being assembled from its files."""

    def __init__(self, fmt, how):
        self.fmt, self.how, self.n, self.bytes, self.newest, self.oldest = fmt, how, 0, 0, None, None
        self.hash = None
        self.notes = set()
        self.profile = None

    def add(self, size, mtime, h, note):
        self.n += 1
        self.bytes += size or 0
        if mtime:
            self.newest = mtime if self.newest is None else max(self.newest, mtime)
            self.oldest = mtime if self.oldest is None else min(self.oldest, mtime)
        self.hash = h if self.n == 1 else None
        if note:
            self.notes.add(note)

    def fingerprint(self):
        return "%d:%d:%.0f" % (self.n, self.bytes, self.newest or 0)


def _assemble(rows, sep, sniffed, profiles, has_dir=None):
    """{location: _Acc} from (path, dir, name, ext, size, mtime, full_hash) rows. sniffed maps a path to
    what its first bytes said (missing: not read). has_dir(path) says whether a folder exists: a Maildir must
    have at least two of cur/, new/ and tmp/, unless the first bytes of its files show they are messages."""
    by_dir = {}
    for r in rows:
        by_dir.setdefault(r[1], set()).add(r[2].lower())
    out = {}
    veto, seen_mail = set(), set()
    for path, d, name, ext, size, mtime, h in rows:
        if not size:
            continue
        in_profile = _in_profile(d, sep, profiles)
        fmt, how = _guess(name, ext or _ext(name), d, by_dir.get(d, ()), in_profile, sep)
        if not fmt:
            continue
        seen = sniffed.get(path, False)
        if fmt == "maildir":
            root = _group(fmt, path, d, sep)
            if seen not in (False, "eml"):
                veto.add(root)      # a sample is not a message: not a Maildir (an application's own files)
            elif seen == "eml":
                seen_mail.add(root)
        got = _confirm(fmt, how, seen)
        if not got:
            continue
        fmt, how, note = got
        loc = _group(fmt, path, d, sep)
        acc = out.get(loc)
        if acc is None:
            acc = out[loc] = _Acc(fmt, how)
            acc.profile = in_profile or None
        elif acc.fmt != fmt:
            continue   # two formats in one folder: the first one found wins, the other files are not mail
        acc.add(size, mtime, h, note)
    for loc in list(out):
        if out[loc].fmt != "maildir":
            continue
        parts = sum(1 for sub in ("cur", "new", "tmp") if has_dir and has_dir(loc + sep + sub if loc else sub))
        if loc in veto or (parts < 2 and loc not in seen_mail):
            del out[loc]
    return out


def _in_profile(d, sep, profiles):
    """The Thunderbird/Eudora profile folder that holds d, or ''."""
    p = d
    while p:
        if p in profiles:
            return p
        if sep not in p:
            return ""
        p = p.rsplit(sep, 1)[0]
    return ""


def _member_profiles(rows):
    """Folders inside a container that look like a Thunderbird profile (prefs.js next to Mail/ or
    ImapMail/) or hold mail folders by name (Mail, ImapMail, Local Folders, Eudora)."""
    out = set()
    for path, d, name, *_ in rows:
        if name.lower() == "prefs.js":
            out.add(d)
        parts = d.split("/")
        for i, part in enumerate(parts):
            if part.lower() in MAIL_PARENTS:
                out.add("/".join(parts[:i + 1]))
    return out


# ---------------------------------------------------------------- reading first bytes
def _head(path):
    try:
        with open(path, "rb") as f:
            return f.read(SNIFF_BYTES)
    except OSError:
        return None


def _cached(con):
    return {(c, p): (s, m, f) for c, p, s, m, f in con.execute(
        "SELECT container, path, size, mtime, format FROM mail_sniff")}


def _remember(con, container, path, size, mtime, fmt):
    con.execute("INSERT OR REPLACE INTO mail_sniff(container, path, size, mtime, format) VALUES(?,?,?,?,?)",
                (container, path, size, mtime, fmt or ""))


def _to_sniff(rows, sep, profiles):
    by_dir = {}
    for r in rows:
        by_dir.setdefault(r[1], set()).add(r[2].lower())
    sampled = {}
    for path, d, name, ext, size, mtime, h in rows:
        if (size or 0) < MIN_BYTES:
            continue
        fmt, _ = _guess(name, ext or _ext(name), d, by_dir.get(d, ()), _in_profile(d, sep, profiles), sep)
        if fmt == "maildir":
            root = _group(fmt, path, d, sep)
            sampled[root] = sampled.get(root, 0) + 1
            if sampled[root] > MAILDIR_SAMPLE:
                continue
        if fmt and _needs_sniff(fmt):
            yield path, size, mtime


# ---------------------------------------------------------------- the command
def find_mail(con, cfg=None, archives=False, sniff_files=True, force=False):
    """Fill mail_sources from the inventory. Returns the number of mailboxes found."""
    prog = Progress()
    cache = {} if force else _cached(con)
    found = {}   # (container, location) -> _Acc

    # On disk
    rows = [(p, d, n, e or "", s, m, h) for p, d, n, e, s, m, h in con.execute(
        "SELECT path, dir, name, ext, size, mtime, full_hash FROM files ORDER BY path")]
    profiles = {p for (p,) in con.execute(
        "SELECT path FROM detections WHERE kind IN ('thunderbird_profile', 'mozilla_dir')")}
    sniffed, n_read = {}, 0
    if sniff_files:
        todo = list(_to_sniff(rows, os.sep, profiles))
        for i, (path, size, mtime) in enumerate(todo, 1):
            c = cache.get(("", path))
            if c and c[0] == size and abs((c[1] or 0) - (mtime or 0)) < 1:
                sniffed[path] = c[2] or None
                continue
            head = _head(path)
            if head is None:
                continue
            sniffed[path] = sniff(head)
            _remember(con, "", path, size, mtime, sniffed[path])
            n_read += 1
            prog.show("Mail: first bytes of %d/%d candidate files" % (i, len(todo)))
        con.commit()
    for loc, acc in _assemble(rows, os.sep, sniffed, profiles, os.path.isdir).items():
        found[("", loc)] = acc

    # Inside archives and disk images
    n_cont = 0
    fmts = dict(con.execute("SELECT path, format FROM containers WHERE status IN ('listed', 'inspected')"))
    by_cont = {}
    for c, inner, name, ext, size, mtime, h in con.execute(
            "SELECT container, inner_path, name, ext, size, mtime, full_hash FROM members "
            "WHERE is_dir = 0 AND encrypted = 0 ORDER BY container, inner_path"):
        if c in fmts:
            inner = inner.replace("\\", "/").strip("/")
            by_cont.setdefault(c, []).append((inner, posixpath.dirname(inner), name or posixpath.basename(inner),
                                              ext or "", size, mtime, h))
    folders = {}
    for c, inner in con.execute("SELECT container, inner_path FROM members WHERE is_dir = 1"):
        folders.setdefault(c, set()).add(inner.replace("\\", "/").strip("/"))

    def dirs_of(c):
        out = folders.setdefault(c, set())
        for r in by_cont.get(c, ()):
            d = r[1]
            while d and d not in out:
                out.add(d)
                d = posixpath.dirname(d)
        return out

    for c, mrows in sorted(by_cont.items()):
        mprof = _member_profiles(mrows)
        msniffed = {}
        want = {}
        for inner, size, mtime in _to_sniff(mrows, "/", mprof):
            cc = cache.get((c, inner))
            if cc and cc[0] == size:
                msniffed[inner] = cc[2] or None    # read before, by --archives or by 'mail stage'
            else:
                want[inner] = (size, mtime)
        if archives:
            if want:
                msniffed.update(_sniff_members(con, cfg, c, fmts[c], want, prog))
        accs = _assemble(mrows, "/", msniffed, mprof, dirs_of(c).__contains__)
        if accs:
            n_cont += 1
        for loc, acc in accs.items():
            found[(c, loc)] = acc

    _save(con, found)
    n_disk = sum(1 for (c, _) in found if not c)
    prog.done("Mail: %d mailboxes found (%d on disk, %d in %d archives or disk images), %s; "
              "%d files had their first bytes read, in %.0f s." % (
                  len(found), n_disk, len(found) - n_disk, n_cont,
                  human(sum(a.bytes for a in found.values())), n_read, prog.elapsed()))
    return len(found)


def _sniff_members(con, cfg, container, fmt, want, prog):
    """First bytes of some members of one container, streamed (never extracted)."""
    from .archives import backend_for, configure
    out = {}
    b = backend_for(fmt)
    if b is None:
        return out
    configure(cfg, lambda msg: prog.show("Mail inside %s · %s" % (os.path.basename(container), msg)))
    try:
        for m, f in b.streams(container, set(want)):
            key = m.inner_path.replace("\\", "/").strip("/")
            if key not in want:
                continue
            out[key] = sniff(f.read(SNIFF_BYTES) or b"")
            size, mtime = want[key]
            _remember(con, container, key, size, mtime, out[key])
    except Exception as err:
        con.execute("INSERT INTO errors(path,error,at) VALUES(?,?,?)",
                    (container, "mail: %s" % str(err)[:300], time.time()))
    finally:
        configure(cfg)
    con.commit()
    return out


def _save(con, found):
    now = time.time()
    old = {(c, p): t for c, p, t in con.execute("SELECT container, path, found_at FROM mail_sources")}
    con.execute("DELETE FROM mail_sources")
    for (c, loc), a in sorted(found.items()):
        con.execute(
            "INSERT INTO mail_sources(container, path, format, found_by, profile, n_files, bytes, newest, oldest, "
            "full_hash, fingerprint, note, found_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (c, loc, a.fmt, a.how, a.profile, a.n, a.bytes, a.newest, a.oldest, a.hash, a.fingerprint(),
             "; ".join(sorted(a.notes)) or None, old.get((c, loc), now)))
    con.commit()


def list_mail(con, out=print):
    """Print the mailboxes found, largest first."""
    rows = con.execute("SELECT container, path, format, found_by, n_files, bytes, note FROM mail_sources "
                       "ORDER BY bytes DESC").fetchall()
    if not rows:
        out("No mailboxes found. Run 'archivero mail' after 'scan' (and 'archives list').")
        return
    by_fmt = {}
    for c, p, fmt, how, n, b, note in rows:
        t = by_fmt.setdefault(fmt, [0, 0, 0])
        t[0] += 1
        t[1] += b or 0
        t[2] += 1 if c else 0
    out("Mailboxes: " + ", ".join("%s %d (%s%s)" % (f, t[0], human(t[1]), ", %d inside archives" % t[2] if t[2]
                                                     else "") for f, t in sorted(by_fmt.items())))
    for c, p, fmt, how, n, b, note in rows:
        where = "%s!/%s" % (c, p) if c else p
        out("%-7s %9s %6d  %s%s" % (fmt, human(b), n, where, "  (%s)" % note if note else ""))


# ---------------------------------------------------------------- the inbox (ADR 0010)
MANIFEST = "archivero-inbox.jsonl"


def _blake():
    return hashlib.blake2b(digest_size=20)


def source_files(con, container, path, fmt):
    """(inner path or file path, size, mtime, full_hash) of the files that make up one mailbox."""
    if container:
        q = ("SELECT inner_path, size, mtime, full_hash FROM members WHERE container=? AND is_dir=0 AND "
             "encrypted=0 AND (inner_path=? OR inner_path LIKE ? ESCAPE '\\') ORDER BY inner_path")
        rows = con.execute(q, (container, path, _like(path) + "/%")).fetchall()
        rows = [(r[0].replace("\\", "/").strip("/"),) + tuple(r[1:]) for r in rows]
        return pick_files(rows, path, fmt, "/")
    q = ("SELECT path, size, mtime, full_hash FROM files WHERE path=? OR path LIKE ? ESCAPE '\\' "
         "ORDER BY path")
    rows = con.execute(q, (path, _like(path.rstrip(os.sep)) + os.sep + "%")).fetchall()
    return pick_files(rows, path, fmt, os.sep)


def _under(srt, path, sep):
    """The rows of a _Sorted at path or below it, found by bisection."""
    import bisect
    pre = path.rstrip(sep) + sep
    out = []
    for r in srt.rows[bisect.bisect_left(srt.keys, path):]:
        if not r[0].startswith(path):
            break           # sorted: nothing further down starts with path
        if r[0] == path or r[0].startswith(pre):
            out.append(r)
    return out


def pick_files(rows, path, fmt, sep):
    """Of (path, size, mtime, hash) rows at or below path, those that make up a mailbox of this format."""
    if fmt not in FOLDER_FORMATS:
        return [r for r in rows if r[0] == path]
    out = []
    for r in rows:
        if r[0] == path:
            continue
        rel = r[0][len(path):].lstrip(sep) if path else r[0]
        parts = rel.split(sep)
        name = parts[-1]
        if not r[1]:
            continue
        if fmt == "maildir":
            ok = len(parts) == 2 and parts[0] in ("cur", "new") and bool(MAILDIR_NAME.match(name))
        elif fmt == "emlx":
            ok = _ext(name) == "emlx" and not any(p.lower().endswith(".mbox") for p in parts[:-1])
        elif fmt == "eml":
            ok = len(parts) == 1 and _ext(name) == "eml"
        elif fmt == "mh":
            ok = len(parts) == 1 and name.isdigit()
        else:   # msg
            ok = len(parts) == 1 and _ext(name) == "msg"
        if ok:
            out.append(r)
    return out


class _Sorted:
    """Rows sorted by their first column, with the keys kept for bisection."""

    def __init__(self, rows):
        self.rows = sorted(rows)
        self.keys = [r[0] for r in self.rows]


def _like(s):
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _slot(container):
    """Folder of the inbox that receives the mailboxes of one container."""
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(container))[:60]
    return "%s-%s" % (base, hashlib.blake2b(container.encode("utf-8", "surrogateescape"),
                                            digest_size=6).hexdigest())


def _safe_rel(inner):
    parts = [p for p in inner.split("/") if p not in ("", ".", "..")]
    return os.path.join(*parts) if parts else "_"


def _not_mail(fmt, keys, heads):
    """The sampled files of a mailbox whose first bytes do not fit its format (empty when it looks right)."""
    want = "mbox" if fmt == "mbox" else "eml" if fmt in ("maildir", "mh", "eml", "emlx") else None
    if want is None:
        return set()
    sample = keys[:MAILDIR_SAMPLE]
    if fmt == "emlx":   # a byte count line first, then the message
        return {k for k in sample if sniff(heads[k].split(b"\n", 1)[-1]) != "eml"}
    return {k for k in sample if sniff(heads[k]) != want}


def stage_mail(con, cfg, dest, max_gb=None, paths=None, out=print):
    """Copy the mailboxes found inside archives and disk images into the inbox folder dest, with a
    manifest of where each came from, so a mail archiver reads plain files. Sources are only read. A
    mailbox already staged (and still there) is skipped. Returns the number of mailboxes staged."""
    from .archives import backend_for, configure
    dest = os.path.abspath(os.path.expanduser(dest))
    os.makedirs(dest, exist_ok=True)
    manifest = os.path.join(dest, MANIFEST)
    done = set()
    if os.path.exists(manifest):
        with open(manifest, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if all(os.path.exists(os.path.join(dest, x["staged"])) for x in e["files"]):
                    done.add((e["container"], e["path"]))
    fmts = dict(con.execute("SELECT path, format FROM containers"))
    rows = con.execute("SELECT container, path, format, bytes FROM mail_sources WHERE container != '' "
                       "ORDER BY container, path").fetchall()
    if paths:
        sel = [os.path.abspath(p) for p in paths]
        rows = [r for r in rows if r[0] in sel]
    kept = set(con.execute("SELECT container, path FROM mail_kept WHERE container != ''"))
    todo = [r for r in rows if (r[0], r[1]) not in done and (r[0], r[1]) not in kept]
    budget = max_gb * 1024 ** 3 if max_gb else None
    if budget is not None:
        keep, used = [], 0
        for r in todo:
            if keep and used + (r[3] or 0) > budget:
                break
            keep.append(r)
            used += r[3] or 0
        todo = keep
    there = sum(1 for r in rows if (r[0], r[1]) in done)
    out("Inbox %s: %d mailboxes inside archives, %d already there, %d to copy now (%s)." % (
        dest, len(rows), there, len(todo), human(sum(r[3] or 0 for r in todo))))
    prog = Progress()
    by_cont = {}
    for c, p, fmt, b in todo:
        by_cont.setdefault(c, []).append((p, fmt))
    n_ok = 0
    for c, boxes in sorted(by_cont.items()):
        b = backend_for(fmts.get(c))
        if b is None:
            out("  no reader for %s (format %s): left out" % (c, fmts.get(c)))
            continue
        want, owner = {}, {}
        members = _Sorted((r[0].replace("\\", "/").strip("/"),) + tuple(r[1:]) for r in con.execute(
            "SELECT inner_path, size, mtime, full_hash FROM members WHERE container=? AND is_dir=0 AND encrypted=0",
            (c,)))      # once per container, not once per mailbox
        for p, fmt in boxes:
            for inner, size, mtime, h in pick_files(_under(members, p, "/"), p, fmt, "/"):
                want[inner] = (size, mtime, h)
                owner[inner] = (p, fmt)
        got, heads = {}, {}
        configure(cfg, lambda msg: prog.show("Inbox · %s · %s" % (os.path.basename(c), msg)))
        try:
            for m, f in b.streams(c, set(want)):
                key = m.inner_path.replace("\\", "/").strip("/")
                if key not in want:
                    continue
                rel = os.path.join(_slot(c), _safe_rel(key))
                target = os.path.join(dest, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                tmp = target + ".part"
                bl, n, head = _blake(), 0, None
                with open(tmp, "wb") as o:
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        if head is None:
                            head = chunk[:SNIFF_BYTES]
                        bl.update(chunk)
                        o.write(chunk)
                        n += len(chunk)
                size, mtime, h = want[key]
                if (size is not None and n != size) or (h and bl.hexdigest() != h):
                    os.remove(tmp)
                    raise OSError("%s: read %d bytes, expected %s (or a different hash)" % (key, n, size))
                os.replace(tmp, target)
                if mtime:
                    os.utime(target, (mtime, mtime))
                got[key] = (rel, n, bl.hexdigest(), mtime)
                heads[key] = head or b""
                prog.show("Inbox · %s · %s" % (os.path.basename(c), key[-80:]))
        except Exception as err:
            out("  cannot read %s: %s" % (c, err))
            con.execute("INSERT INTO errors(path,error,at) VALUES(?,?,?)", (c, "mail stage: %s" % str(err)[:300],
                                                                            time.time()))
            con.commit()
        finally:
            configure(cfg)
        if hasattr(os, "sync"):
            os.sync()       # the copies on disk before the manifest names them (one sync, not one per file)
        with open(manifest, "a", encoding="utf-8") as mf:
            for p, fmt in boxes:
                inners = [k for k, v in owner.items() if v[0] == p]
                if not inners or any(k not in got for k in inners):
                    continue
                bad = _not_mail(fmt, sorted(inners), heads)
                if bad:
                    # Found by name only, and its bytes are not mail (an application's folder named like one):
                    # remembered, so the next 'archivero mail' leaves it out, and its copies are removed.
                    for k in bad:
                        _remember(con, c, k, want[k][0], want[k][1], sniff(heads[k]))
                    for k in inners:
                        try:
                            os.remove(os.path.join(dest, got[k][0]))
                        except OSError:
                            pass
                    con.commit()
                    out("  %s!/%s: not mail after all (%s), left out" % (c, p, fmt))
                    continue
                files = [{"inner": k, "staged": got[k][0], "size": got[k][1], "blake2b": got[k][2],
                          "mtime": got[k][3]} for k in sorted(inners)]
                mf.write(json.dumps({"container": c, "path": p, "format": fmt,
                                     "inbox": os.path.join(_slot(c), _safe_rel(p)), "files": files,
                                     "staged_at": time.time()}, ensure_ascii=False) + "\n")
                n_ok += 1
    prog.done("Inbox: %d mailboxes copied in %.0f s. A mail archiver reads %s (bitacora import --inbox)."
              % (n_ok, prog.elapsed(), dest))
    return n_ok


# ---------------------------------------------------------------- receipts and pruning (ADR 0011)


def read_receipt(path):
    """A mail archiver's receipt: {"bitacora_receipt": 1, "archive", "mailboxes": [{container, path, format,
    messages, files: [{path, size, blake2b}]}]}."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or data.get("bitacora_receipt") != 1 or not isinstance(data.get("mailboxes"),
                                                                                         list):
        raise ValueError("%s is not a mail archiver receipt (version 1)" % path)
    return data


def _hash_file(path):
    bl, n = _blake(), 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            bl.update(chunk)
            n += len(chunk)
    return n, bl.hexdigest()


def release_mail(con, receipt, inbox=None, out=print):
    """Record the mailboxes the receipt says are held in full. With inbox, also remove their copies from the
    inbox folder (archivero's own copies). Nothing in the sources is touched. Returns the number recorded."""
    data = read_receipt(receipt)
    receipt = os.path.abspath(receipt)
    n = skipped = 0
    for box in data["mailboxes"]:
        c, p, files = box.get("container") or "", box.get("path"), box.get("files") or []
        if not p or not files:
            continue
        bad = []
        for fe in files:
            row = None
            if c:
                row = con.execute("SELECT size, full_hash FROM members WHERE container=? AND inner_path=?",
                                  (c, fe.get("inner") or fe["path"])).fetchone()
            else:
                row = con.execute("SELECT size, full_hash FROM files WHERE path=?", (fe["path"],)).fetchone()
            if row and ((row[0] is not None and row[0] != fe.get("size")) or (row[1] and row[1] != fe.get("blake2b"))):
                bad.append(fe["path"])
        if bad:
            skipped += 1
            out("  %s: %d files differ from the inventory (changed since?), not recorded" % (p, len(bad)))
            continue
        con.execute("INSERT OR REPLACE INTO mail_kept(container, path, archive, receipt, messages, files, kept_at) "
                    "VALUES(?,?,?,?,?,?,?)", (c, p, data.get("archive"), receipt, box.get("messages"),
                                              json.dumps(files, ensure_ascii=False), time.time()))
        n += 1
    con.commit()
    removed = 0
    if inbox:
        removed = _clean_inbox(con, inbox, out)
    out("Receipt %s: %d mailboxes recorded as held by %s%s%s." % (
        receipt, n, data.get("archive") or "the mail archive", ", %d skipped" % skipped if skipped else "",
        ", %d inbox copies removed" % removed if inbox else ""))
    return n


def _clean_inbox(con, inbox, out):
    """Remove from the inbox the copies of mailboxes recorded as held, when their bytes still match."""
    inbox = os.path.abspath(inbox)
    manifest = os.path.join(inbox, MANIFEST)
    if not os.path.exists(manifest):
        return 0
    kept = {(c, p) for c, p in con.execute("SELECT container, path FROM mail_kept WHERE container != ''")}
    removed = 0
    with open(manifest, encoding="utf-8") as f:
        entries = [json.loads(line) for line in f if line.strip()]
    for e in entries:
        if (e["container"], e["path"]) not in kept:
            continue
        for fe in e["files"]:
            fp = os.path.join(inbox, fe["staged"])
            if os.path.exists(fp) and _hash_file(fp)[1] == fe["blake2b"]:
                os.remove(fp)
                removed += 1
    return removed


def prune_mail(con, receipt, ask=None, out=print):
    """Offer to delete, one file at a time, the mailbox files on disk that a mail archiver holds in full
    (ADR 0011). Each file is hashed again right before the question, and must still match the receipt; the
    answer defaults to no. A Thunderbird .msf index goes with its mbox in the same question. Mailboxes inside
    archives and disk images are never touched. Every deletion is recorded in mail_pruned.
    ask(question) -> answer; by default the terminal (and only a terminal). Returns (files deleted, bytes)."""
    data = read_receipt(receipt)
    receipt = os.path.abspath(receipt)
    if ask is None:
        import sys
        if not sys.stdin.isatty():
            raise SystemExit("archivero mail prune asks before deleting each file: run it in a terminal.")
        ask = input
    kept = {p for (p,) in con.execute("SELECT path FROM mail_kept WHERE container = ''")}
    archive = data.get("archive") or "the mail archive"
    boxes = [b for b in data["mailboxes"] if not b.get("container")]
    inside = len(data["mailboxes"]) - len(boxes)
    if inside:
        out("%d mailboxes inside archives or disk images stay where they are (marked as held)." % inside)
    files = [(b, fe) for b in boxes for fe in b.get("files") or []]
    out("%d mailbox files on disk are held by %s. For each one: s/y = delete, n/Enter = keep, q = stop." % (
        len(files), archive))
    n = nb = 0
    for i, (box, fe) in enumerate(files, 1):
        src = fe["path"]
        if box.get("path") not in kept:
            out("  %s: not recorded yet (run 'archivero mail release' with this receipt)" % src)
            continue
        if not os.path.exists(src):
            continue
        try:
            size, h = _hash_file(src)
        except OSError as err:
            out("  %s: %s" % (src, err))
            continue
        if size != fe.get("size") or h != fe.get("blake2b"):
            out("  %s: changed since %s read it, kept" % (src, archive))
            continue
        extra = [src + ".msf"] if box.get("format") == "mbox" and os.path.exists(src + ".msf") else []
        msgs = box.get("messages")
        q = "[%d/%d] Delete %s (%s%s)%s? [s/N] " % (
            i, len(files), src, human(size), ", %d message%s in %s" % (msgs, "" if msgs == 1 else "s", archive) if msgs is not None and
            len(box.get("files") or []) == 1 else "", " and its index %s" % os.path.basename(extra[0])
            if extra else "")
        a = (ask(q) or "").strip().lower()
        if a in ("q", "quit", "salir"):
            break
        if a not in ("s", "si", "sí", "y", "yes"):
            continue
        for path in [src] + extra:
            psize = os.path.getsize(path)
            os.remove(path)
            con.execute("INSERT OR REPLACE INTO mail_pruned(path, size, blake2b, receipt, archive, pruned_at) "
                        "VALUES(?,?,?,?,?,?)", (path, psize, h if path == src else None, receipt,
                                                data.get("archive"), time.time()))
            n += 1
            nb += psize
        con.commit()
    out("Deleted %d files (%s)." % (n, human(nb)))
    return n, nb
