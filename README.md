<p align="center">
  <img src="docs/img/banner.svg" alt="archivero" width="820">
</p>

<p align="center">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/python-3.9%2B-4a78c2">
  <img alt="No required dependencies" src="https://img.shields.io/badge/dependencies-none-3fa37a">
  <img alt="Read-only" src="https://img.shields.io/badge/source-read--only-1f2937">
  <img alt="Status: alpha" src="https://img.shields.io/badge/status-alpha-e8a33d">
  <img alt="MIT license" src="https://img.shields.io/badge/license-MIT-6b7280">
</p>

<p align="center">
  <b>That old NAS. That backup drive. That "Misc" folder with fifteen years of history.</b><br>
  archivero walks through it, works out what each folder is, finds what is duplicated or obsolete,<br>
  and proposes how to reorganize it by type and date. <b>You decide. It never deletes anything.</b>
</p>

<p align="center"><sub><i>archivero</i> /ar.tʃiˈβe.ɾo/ is Spanish for <i>archivist</i> and, in Mexico, for a
<i>filing cabinet</i>.</sub></p>

---

## ✨ What it finds

| | |
|---|---|
| 📸 **Photos and videos** | The real date of every photo (EXIF, the file name or the modification date). Tells home videos apart from movies. A **media index** with metadata, thumbnails and perceptual hashes for [memento](https://github.com/isaacagudo/memento) |
| 🎵 **Music** | Album folders and, if you want, artist and album from the ID3 tags |
| 📄 **Documents** | PDFs, Word files, spreadsheets and slides, grouped by year |
| 🧑‍💻 **Code projects** | Recognized as a whole (`package.json`, `.git`, `pom.xml`…), without getting lost in `node_modules` |
| ✉️ **Email** | Every mailbox (mbox with or without extension, Maildir, Apple Mail, EML, PST, DBX…), also inside archives and disk images, found by name and content and handed to [bitácora](https://github.com/isaacagudo/bitacora); once bitácora holds a mailbox, `mail prune` deletes it asking for each file |
| 🗜️ **Old software** | Folders of installers, ISOs and `.app` bundles that nobody has touched in years |
| 🖥️ **Old computers** | Recognizes copied Windows, macOS and Linux drives and profiles, **even partial copies**, keeps personal files apart from system files, and says where they came from: *"Windows XP Service Pack 3, probably a Dell laptop (Latitude D630), personal files from 2006–2008"*. The exact version comes from the drive itself (registry, `SystemVersion.plist`, `os-release`) when it is there |
| 🔎 **Known software** | Recognizes OS and program files **by content**, even copied out of place, with the public NSRL and CIRCL hashlookup sets, **offline** |
| 🗃️ **Archives and disk images** | Looks inside zip, tar, 7z, rar, ISO, whole-drive images (even **gzip-compressed** `disk.dd.gz`), virtual machine disks (VMDK, VHD, QCOW2, VDI; also the versions **Windows File History** keeps) and **Time Machine** backups, **without extracting them** or needing free space, and tells you whether a backup zip is already extracted somewhere else |
| 👯 **Duplicates** | Confirmed by content in two passes, with a sensible rule for which copy to keep |
| 🧹 **Junk** | `.DS_Store`, `Thumbs.db`, network trash folders, caches and regenerable dependencies |

## 🖼️ What it looks like

<p align="center">
  <img src="docs/img/report.png" alt="archivero HTML report" width="820">
</p>

Besides the HTML report, everything is exported to **CSV**, ready for a spreadsheet.

## 🚀 Quick start

```bash
git clone https://github.com/isaacagudo/archivero.git
cd archivero
pip install .                 # or: pipx install .   (extras: pip install ".[all]")

archivero scan   /path/to/nas --db nas.db --archives   # 1. walk and classify (+ archive indexes)
archivero dupes  --db nas.db                             # 2. confirm duplicates by hash
archivero report --db nas.db --out report                # 3. HTML report + CSV
open report/report.html
```

### Archives and disk images, without extracting

```bash
archivero archives list    --db nas.db               # read indexes only: names, sizes, dates, CRC32
archivero archives list    --db nas.db --deep        # also big tar.gz and compressed disk images (one read)
archivero archives inspect --db nas.db --suggested   # hash members in memory, only where it pays off
```

`list` is cheap: it reads the zip central directory, the 7z header or the ISO
directory, never the data. From that alone archivero tells you, for each archive:

- **Already extracted.** Its files are already in a folder on disk (it even notices
  when that folder was renamed).
- **Worth inspecting.** It holds photos, documents or mail that exist nowhere else.
- **Software or OS image.** Installers and system files.

`inspect` streams every member through a hash in memory, with no temporary files.
That confirms or rules out the matches: an archive is only proposed for cleanup when
**every file is confirmed by hash** to exist on disk.

| Formats | Backend |
|---|---|
| zip, tar, tar.gz/bz2/xz | Python standard library (built in) |
| a single compressed file: x.gz, x.bz2, x.xz | Python standard library (built in): one member, the file inside |
| 7z, rar, cab, iso, xar, cpio | [`libarchive-c`](https://pypi.org/project/libarchive-c/) (`pip install ".[archives]"`) or 7-Zip |
| disk images: raw (dd, img, raw, pieces .001…), gzip-compressed (dd.gz), VMDK, VHD/VHDX, QCOW2, VDI, E01, macOS sparse bundles (Time Machine) | [The Sleuth Kit](https://www.sleuthkit.org/) through `pytsk3`, with `indexed_gzip` for .gz and the [libyal](https://github.com/libyal) readers for VMDK, VHD, QCOW2, E01 and APFS (`pip install ".[images]"`): partitions (MBR, GPT) and NTFS, FAT, exFAT, ext, HFS+, APFS |
| dmg, wim (and the images above when their reader is missing) | [7-Zip](https://www.7-zip.org/) command line (`brew install sevenzip`, `apt install 7zip`): partitions only for disk images |

A **gzip-compressed drive image** has no random access, so the first time it is opened
archivero decompresses it once, in memory, and keeps a small **seek index** (about 1 MB per
GiB of image, in `~/.cache/archivero/gzindex`). From then on any file inside is reached
directly, and `inspect` reads members in the order they sit on the image. Nothing of the
image is ever written to disk. Details in [ADR 0009](docs/adr/0009-disk-images-in-place.md).

A **Time Machine** backup on a NAS (`Mac.sparsebundle`) is read the same way. Every backup in
it links to the unchanged files of the previous one, so archivero lists **each version of each
file once** and sums up the backups it holds ("12 backups of Mac, 2011-01-01 to 2012-03-04").

### Photo and video index

```bash
pip install ".[photos]"                   # Pillow; ".[heif]" adds HEIC, ffmpeg adds videos
archivero media --db nas.db               # or: archivero scan … --media
archivero media --db nas.db --archives    # also pictures inside listed archives and disk images
```

`media` reads every photo **once** and keeps, for each unique picture (identical copies count
once): capture date and time zone offset, GPS, camera, lens, size, orientation, video duration
and codecs, a **320 px WebP thumbnail** (in `nas.db.media/`, next to the database) and a
**perceptual hash** to find resized copies. Icons, wallpapers, sample pictures and cached web
images are **flagged, not removed**. It is resumable, like everything else, and it is what
[memento](https://github.com/isaacagudo/memento) builds its timeline from. Details in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md#media-index-media_indexpy).

### Known OS and software files

```bash
curl -O https://cra.circl.lu/hashlookup/hashlookup-full.bloom   # once, about 1 GB
archivero known --db nas.db --bloom hashlookup-full.bloom          # and/or --nsrl RDS_modern_minimal.db
archivero known --db nas.db --bloom hashlookup-full.bloom --archives   # also inside archives and disk images
```

`known` computes the SHA-1 of the files that could be software (programs, libraries,
installers, and other non-personal files outside user folders; never documents, photos
or mail) and looks them up in public sets of files shipped by operating systems and
software vendors. The CIRCL Bloom filter and NIST's NSRL RDSv3 databases are checked
**on your machine**; nothing is sent anywhere unless you add `--online`, and then only
the SHA-1 of executables the offline sets do not know. Known files become cleanup
proposals even when they were copied out of place (an old `Program Files` inside
`Backup/old`, a loose installer), and executables in system folders that no set knows
are listed for review. Hashing is done once and resumable, so a new set can be checked
later without reading the files again.

### Mail, for bitácora

```bash
archivero mail       --db nas.db --archives     # every mailbox, also inside archives and disk images
archivero mail list  --db nas.db
archivero mail stage inbox --db nas.db          # copy the ones inside archives to an inbox folder
bitacora import --inventory nas.db --inbox inbox
bitacora receipt receipt.json                   # what bitácora holds in full, after a verified backup
archivero mail release receipt.json --db nas.db --inbox inbox
archivero mail prune   receipt.json --db nas.db # asks before deleting each file
```

`mail` finds mbox files (with or without an extension, inside Thunderbird profiles or not), Maildir and MH
folders, Apple Mail mailboxes, `.eml` and `.msg` folders, Outlook PST/OST, Outlook Express DBX and Outlook for
Mac OLM, by name and by their first bytes, and marks them in the inventory. [bitácora](https://github.com/isaacagudo/bitacora)
reads that list and keeps the mail. Mailboxes inside archives and disk images reach it through an inbox folder,
so bitácora only ever reads plain files. Once bitácora holds a mailbox in full and its archive has a verified
backup, its receipt lets archivero mark it, and `mail prune` offers to delete each of its files, checking its hash
again right before asking ([ADR 0011](docs/adr/0011-prune-mail-held-elsewhere.md)). Mailboxes inside archives are
never rewritten.

Happy with the proposal? Generate a plan and apply it **by copying** into a new
structure:

```bash
archivero plan  --db nas.db --dest /Volumes/New --out plan.csv   # editable CSV
archivero apply --plan plan.csv                                   # dry run
archivero apply --plan plan.csv --execute                         # real copy
```

Want to try it without touching your data? `python3 scripts/demo_tree.py /tmp/demo`
builds a sample tree that looks like 21 GB but uses under 300 MB of disk. With Pillow
(and ffmpeg) its photos and clips are real, so `archivero media` has something to index.

## 🧭 How it works

```mermaid
flowchart LR
    A[(Source<br/>NAS · drive)] -->|scan| B[Classification<br/>+ detectors]
    B --> D[(SQLite)]
    D -->|dupes| C[Size → quick hash<br/>→ full hash]
    C --> D
    D -->|report| R[report.html<br/>CSV]
    D -->|plan| P[plan.csv<br/>editable]
    D -->|media| M[Media index<br/>+ thumbnails]
    D -->|known| K[SHA-1 → NSRL /<br/>CIRCL hashlookup]
    D -->|mail| E[Mailboxes<br/>for bitácora]
    P -->|apply| N[(New structure<br/>copy only)]
```

- **Resumable.** If it stops after three hours, run the same command again and it
  continues where it was.
- **Fast where it matters.** It only reads file contents when needed: hashes only for
  duplicate candidates, and EXIF, ID3 tags or video duration only if you ask.
- **Repeatable.** Reports and plans are built from the database in seconds, so you
  can try other thresholds without scanning again.

## 🛡️ Safety promise

- No command **deletes or moves** anything in the source, except `mail prune`, which deletes
  only mailbox files a mail archive holds in full, checks each one's hash just before, and
  asks you about every file.
- Cleanup is a **proposal** (`cleanup_proposals.csv`), with the reason for every item
  and an `approve` column for you to fill in.
- For every group of duplicates it states **which copy is kept and why**: the one
  inside a project, the one that does not look like a backup, the oldest.
- `apply` only copies, and never overwrites what is already there.

## 📦 What `report` produces

| File | Use it to |
|---|---|
| `report.html` | Browse a summary: cleanup, types, years, email, music, folders, duplicates |
| `cleanup_proposals.csv` | See what could go, how much space it frees, and why |
| `folders.csv` | Get every folder with its type ("Photos and videos", "Software", "Code project"…), size and dates |
| `files.csv` | Get one row per file: category, zone, date, where the date came from, hash, and whether a known-file set knows it |
| `duplicates.csv` | Review groups of identical copies, with the one to keep marked |
| `units.csv` | List code projects and mail profiles, with their mailboxes |
| `sources.csv` | See every copied drive or profile, what it looks like, its exact OS version when known, and the evidence behind it |
| `containers.csv` | Review every archive and disk image: content, how much is already on disk, suggestion |
| `archive_members.csv` | Browse the files inside archives without opening them |

## ⚙️ Configuration

```toml
# archivero.toml  →  archivero report --config archivero.toml ...
[archivero]
obsolete_years = 6       # years untouched before software counts as obsolete
software_share = 0.8     # minimum share of software in a folder
long_video_min = 40      # minutes before a video counts as a movie (with --probe-video)
known_bloom = "/data/hashlookup-full.bloom"   # default set for 'archivero known'

[categories]
code = ["cairo", "move"]
```

Optional extras: `pillow` (EXIF dates, `--exif`, and the media index), `pillow-heif`
(HEIC photos in the media index), `mutagen` (audio tags, `--tags`), `libarchive-c` and
7-Zip (more archive and disk image formats), `pytsk3`, `indexed_gzip` and the libyal readers
(files inside raw, gzip-compressed and virtual machine disk images, `pip install ".[images]"`) and
ffmpeg (video duration with
`--probe-video`; video metadata and thumbnails in the media index).

## 🔌 Extensible

Every rule that gives a folder its meaning is a **detector**: a small function that
looks at the names in a folder and says what it is. A new one, for Lightroom
catalogs, WhatsApp backups or virtual machines, takes a few lines. See
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## 🗺️ Roadmap

- **v0.2. Personal data vs. system files** (in progress): OS layouts, zones,
  provenance, exact OS versions, the known-file filter (NSRL and CIRCL hashlookup) and
  the media index are done, and disk images (also gzip-compressed) are read in place with
  the known-file filter and OS versions inside archives; left are `Windows.old`, Photos
  libraries and iCloud Drive as special cases ([design](docs/OS_LAYOUTS.md)).
- **v0.3. Email, handed to bitácora** (done): every mailbox found and marked, an inbox for
  those inside archives, receipts and `mail prune`.
- **v0.4:** whole duplicated folders (Merkle hash) and near-identical photos.
- **v0.5:** quarantine with `undo`, and hash verification when copying.
- **v0.6–0.7:** parallel scanning, tens of millions of files, interactive report,
  PyPI release.

Full details in [`docs/ROADMAP.md`](docs/ROADMAP.md).

## 💡 Tips

- **NAS over NFS:** NFS v3 grants access by numeric UID. If your local user does not
  match the NAS user, [`docs/NAS_NFS.md`](docs/NAS_NFS.md) shows how to handle it on
  Linux and macOS.
- Run archivero as close to the data as you can: wired beats Wi-Fi, and NFS or SMB
  beat SSH.

## 🤝 Contributing

Ideas, new detectors and bug reports are welcome. Before opening a PR:

```bash
pip install ".[dev]"
python -m pytest
```

## 📄 License

[MIT](LICENSE) © Isaac Agudo
