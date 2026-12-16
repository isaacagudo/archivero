# Architecture

## Principles

1. **Read-only on the source.** Nothing deletes or moves. Destructive actions
   (quarantine, deletion) will be separate commands, logged and undoable.
2. **Separate data collection from analysis.** `scan` and `dupes` are slow and touch
   the disk; what they collect goes into SQLite. `report` and `plan` only read the
   database, so they can be re-run with other thresholds in seconds.
3. **Everything is resumable.** A slow NAS over the network can take hours. If the
   process stops, running the same command again picks up where it left off.
4. **Cheap metadata before content.** Name, size and dates come first. Reading
   content (EXIF, ID3 tags, ffprobe, hashes) is optional or limited to candidates.
5. **Extensible through detectors.** The rules that give a folder its meaning are
   small functions registered in a list.

## Flow

```
           ┌────────┐   ┌────────┐            ┌──────────┐   ┌──────────────────────────┐
 source ──▶│  scan  │──▶│ dupes  │──▶ SQLite ─▶│ Analysis │──▶│ report (HTML + CSV)      │
           └────────┘   └────────┘            └──────────┘   │ plan (editable CSV)      │
              │ detectors                                     └────────────┬─────────────┘
              ▼                                                            ▼
        detections (units,                                         apply (copy)
        pruned, tags)
```

## Modules

| Module | Responsibility |
|---|---|
| `cli.py` | Commands and arguments |
| `config.py` | Defaults and TOML loading |
| `db.py` | Versioned SQLite schema (`meta.schema_version`) |
| `categories.py` | Extension → category; mbox recognition; what counts as software |
| `dates.py` | Best date: EXIF, file name, mtime; rejects impossible dates |
| `media.py` | ffprobe (video) and mutagen (audio), both optional |
| `detectors/` | Rules that recognize folders (see below) |
| `scanner.py` | Iterative walk with `os.scandir`; applies detectors and stores files |
| `dupes.py` | Size → quick hash (first and last 64 KB) → full BLAKE2b, in parallel |
| `archives.py` | List and hash archive / disk image members without extracting (zip, tar, single compressed files, libarchive, disk image and 7-Zip backends) |
| `diskimage.py` | Disk images opened in place: sources for raw, split, gzip (seek index), VDI, and VMDK/VHD/QCOW2/E01 (libyal); partitions and file systems through The Sleuth Kit |
| `filehistory.py` | VMDK disks renamed by Windows File History: which version of each piece belongs to each state of the disk |
| `layouts.py` | OS layout knowledge as data: scored markers, zone rules, provenance clues |
| `zones.py` | Rebuilds the folder tree, detects drives and profiles (partial copies too), assigns zones, describes sources |
| `analysis.py` | Per-folder aggregates, units, zones and sources, duplicates, cleanup proposals, folder labels |
| `report.py` | Self-contained HTML report and CSV exports |
| `plan.py` | Reorganization proposal and `apply` (copy) |
| `media_index.py` | `archivero media`: the media index (metadata, thumbnails, dHash, non-personal flags) |
| `known.py` | `archivero known`: SHA-1 of software-like files, looked up in the CIRCL Bloom filter, NSRL or the CIRCL API |
| `osversion.py` | Parsers for the files that state an OS version (registry hive, `SystemVersion.plist`, `os-release`…) |
| `mail.py` | `archivero mail`: mailboxes found and marked for a mail archiver, the inbox, receipts and `prune` |

## Data model

- **`files`**: one row per file. It holds the path, size, `mtime`, the category and
  subtype (`mbox`, `pst`…), the chosen date and where it came from, the hashes, and
  an `extra` JSON column for type-specific metadata (audio tags today; mail
  summaries or camera model tomorrow).
- **`detections`**: recognized folders, keyed by `(path, kind)`, with a `mode`:
  - `unit`: an indivisible whole in the plan (code project, Thunderbird profile).
    It is still walked, so its content is inventoried.
  - `pruned`: not walked (`node_modules`, `.git`, trash, `.app`). It is measured in
    bulk: number of files, bytes, and newest and oldest dates.
  - `tag`: annotation only (music folder, Apple Mail mailbox).
- **`containers`**: every archive or disk image found among the files, with its
  format, the backend that read it, a status (`listed`, `inspected`, `deferred`,
  `unsupported`, `error`), its number of members and uncompressed size.
- **`members`**: the files inside each container, read from its index (name, size,
  date, CRC32 when the format stores it) and, after `archives inspect`, their
  BLAKE2b hash. They are classified like any other file, but are not part of
  `files`, so they never end up in the reorganization plan on their own.
- **`media`**: one row per unique photo or video, keyed by content hash (the same
  BLAKE2b as `files.full_hash` and `members.full_hash`). See [Media index](#media-index-media_indexpy).
  The **`media_instances`** view lists every copy of each one: files on disk and archive members.
- **`known`**: one row per hashed content (keyed by the same BLAKE2b), with its SHA-1 and what the
  known-file sets said about it. See [Known-file filter](#known-file-filter-knownpy).
- **`member_versions`**: OS version files found inside containers (`known --archives`), the same JSON
  record that files on disk keep in `files.extra.os_version`.
- **`mail_sources`**: one row per mailbox found by `archivero mail`, on disk or inside a container; `mail_sniff`
  caches what the first bytes of each candidate said; `mail_kept` records what a mail archiver holds in full (its
  receipt); `mail_pruned` the files deleted by `archivero mail prune`. See [Mail](#mail-mailpy).
- **`errors`**: paths that could not be read.
- **`meta`**: inventory root, the configuration used, and the schema version.

### Migrations

`db.SCHEMA_VERSION` goes up with every schema change; memento depends on it (`files`,
`members`, `media`). `open_db()` runs the pending migrations in order: add a
`_migrate_N_to_N+1(con)` function to `db.MIGRATIONS` for each step. New tables need no
code, since the schema only uses `CREATE … IF NOT EXISTS`. A database created by a newer
version is rejected.

| Version | Change |
|---|---|
| 1 | v0.1–v0.2 tables |
| 2 | `media` table and `media_instances` view (milestone M0); later also the `known`, `member_versions` and `mail_*` tables, new tables only, so the version did not change |

## Detectors

There are two signatures. Neither reads file contents:

```python
def detect_child(name, path) -> Detection | None                    # before entering a subfolder
def detect_dir(path, entries, names_low, cfg) -> Detection | None   # when entering a folder
```

To add one, write the function in `detectors/` and register it in
`detectors/__init__.py`. If it represents an indivisible unit, add its `kind` to
`UNIT_KINDS` and its destination folder to `plan.UNIT_DEST`.

Current detectors:

| Detector | Recognizes | Mode |
|---|---|---|
| `prune` | `node_modules`, `.git`, `__pycache__`, `.venv`, trash folders, system folders | pruned |
| `software` | `.app`, `.framework`, `.pkg` bundles…; `.sparsebundle` disk images (kind `sparsebundle`, read later as containers) | pruned |
| `code` | Project roots (`package.json`, `.git`, `pom.xml`, `*.xcodeproj`…) | unit |
| `mail` | Thunderbird profile (`prefs.js` plus `Mail/`, `ImapMail/`, `abook.*`…), Firefox profile, Apple Mail `.mbox` folders, `.sbd` folders | unit / tag |
| `music` | Folder with 3 or more tracks that make up at least 60% of its files | tag |

Thunderbird mbox files have no extension. They are recognized by a same-named `.msf`
file next to them or, inside a profile, by their name (`Inbox`, `Sent`, and
localized names such as `Enviados`).

## Cleanup rules (`analysis.py`)

| Type | Rule |
|---|---|
| `obsolete_software` | A folder where at least 80% of the bytes are software (executables, disk images, bundles, archives named like installers) and nothing changed in `obsolete_years`. Only the top-most qualifying folder is proposed, never inside a project |
| `old_installer` | A stand-alone software file of 1 MB or more, old, outside the folders above |
| `regenerable` | `node_modules`, caches and virtual environments |
| `trash`, `system` | Local or network trash folders, internal OS folders |
| `duplicate` | Identical copies. The copy kept is the one inside a unit, or the one that does not look like a backup, or the oldest, or the one with the shortest path |
| `system_junk` | `.DS_Store`, `._*`, `Thumbs.db`… |
| `os_files`, `installed_programs`, `cache_files` | Top-most folder of each `system`, `applications` or `cache` zone found by the layout engine. If personal-looking files sit inside, the reason says how many, so they can be reviewed |
| `known_software` | After `archivero known`: the top-most folder where files known to the hash sets hold at least `software_share` of the bytes (personal-looking files inside are counted in the reason), and single known files of `software_min_bytes` or more. Known files also count as software in folder totals |

## Archives and disk images (`archives.py`, `analysis.py`)

Two levels, so the cost is only paid where it pays off:

1. **`archives list`** reads only the index: the zip central directory (which
   includes CRC32), the 7z header, the ISO directory, the file systems of a raw disk
   image, or the `7z l -slt` listing of other images. Compressed tarballs and compressed
   disk images have no index, so they are listed only below `archive_stream_max_gb`;
   above it they are marked `deferred`, and `archives list --deep` lists them anyway by
   decompressing each once in memory.
2. **`archives inspect`** streams every member through BLAKE2b in memory: nothing is
   written to disk, and members above `archive_member_max_gb` are skipped. It then
   hashes the files on disk that share a size with a hashed member, so matches are
   exact.

Matching an archive with a folder on disk works with name and size, which is enough to
*suggest*, and with hashes, which is required to *propose deleting*. For each member
found on disk, the folder corresponding to the archive root is computed by going up
as many levels as the member is deep inside the archive. The folder with most votes
wins, so a renamed folder is still found. The suggestions are:

| Suggestion | Rule |
|---|---|
| `already_extracted` | ≥ `archive_match_share` (90%) of its files found on disk. Proposed for cleanup (`extracted_archive`) only when **confirmed by hash** |
| `inspect` | Personal files (photos, documents, mail, audio…) not found anywhere on disk |
| `software_image` | ≥ 60% of its bytes are software |
| `partially_extracted` | 30–90% found on disk |
| `deferred` / `unsupported` / `error` | Could not be listed: too big without an index, missing backend, or corrupt |

Archives with personal content are never treated as software, so an old `.dmg` or
`.zip` holding photos is not proposed as an "old installer". Files that `known --archives`
found in the hash sets count as software for `software_image`, and OS version files read
inside a container complete its description ("Windows 7 Professional Service Pack 1").

Every backend yields members through `streams(path, wanted=None)`; `wanted` limits it to some
inner paths (the media index and `known --archives` read only what they need).
`open_member(path, format, inner_path)` reads one member, with random access for zip files
and disk images.

### Disk images (`diskimage.py`, [ADR 0009](adr/0009-disk-images-in-place.md))

- **Sources.** Each image kind becomes the bytes of a disk (`read_at`, `size`), read-only:
  raw files (`dd`, `raw`, `img`, `dsk`); raw images cut in pieces (`x.dd.001`…, only the first
  piece is a container); gzip streams through a seek index (below); VirtualBox VDI through its
  block map; macOS sparse bundles (Time Machine on a NAS) through `Info.plist` and their band
  files (the scan measures a `.sparsebundle` folder in bulk, detection `sparsebundle`); VMDK (sparse, stream-optimized, flat, split, snapshots through their parent),
  VHD/VHDX, QCOW2 and EWF `.E01` through the libyal bindings. VMDK extents next to their
  descriptor are not containers. VMDK disks kept by Windows File History, with a date in the name of every
  piece, are put together by modification time, one container per whole state of the disk
  (`filehistory.py`, [ADR 0012](adr/0012-file-history-disks.md)). Images that 7-Zip listed before a reader was installed are
  listed again.
- **File systems.** The source is handed to The Sleuth Kit (`pytsk3`) through a small image
  class with a 64 MiB read cache. It reads the
  partition table (MBR, GPT, Apple, BSD) and each file system it knows (NTFS, FAT, exFAT,
  ext2/3/4, HFS+, ISO 9660, UFS). Members are the allocated files and folders; deleted
  entries, virtual files and NTFS metadata (`$MFT`…) are left out. With more than one file
  system, member paths start with `p<n>-<type>/`. Without pytsk3, or when it cannot read
  the image, 7-Zip is used as before (it is also the only reader for DMG and WIM). APFS
  volumes are read with libfsapfs (current files only; encrypted volumes are skipped with a note).
- **Hard links** count once: a file or folder already listed is not listed again under another
  path. On a Time Machine HFS+ volume (`Backups.backupdb/<Mac>/<date>/…`, every backup linking to
  the unchanged files and folders of the previous one) that gives each version of each file
  once, and the container note sums up the backups. HFS+ private folders (the link targets) and
  metadata files are left out.
- **Single compressed files** (`x.gz`, `x.bz2`, `x.xz`) are containers with one member, the
  file inside, from `archive_single_min_mb` (1 MB) up or when the inner name is itself a
  container. If the first 64 KiB of a gzip stream look like a disk (boot sector or MBR
  signature, GPT, Apple partition map, ext, HFS+, ISO 9660), it is read as a disk image.
- **Seek index for gzip** (`indexed_gzip`): a gzip stream can only be decompressed from the
  start, so random access keeps a checkpoint (the decompressor's 32 KiB window) every
  `image_gz_spacing_mb` (32) MiB of image. The first opening decompresses the whole
  stream once to build it (with progress) and to learn the image size; it is saved to
  `image_index_dir` (default `~/.cache/archivero/gzindex/<key>.gzidx`, keyed by path, size
  and mtime; `-` keeps nothing). An interrupted build is saved and resumed. Later openings
  only decompress what follows the last checkpoint.
- **Disk order**: `streams()` sorts the files by the offset of their first data block, so
  hashing every member of an image reads it nearly sequentially, through gzip too.

## Media index (`media_index.py`)

`archivero media` (or `scan --media`) builds the index memento reads ([ADR 0005](adr/0005-media-index.md)).
It needs Pillow; ffmpeg and `pillow-heif` are optional.

- **Read once.** A photo is read into memory once (up to `media_max_read_mb`), and those bytes
  give the hash, the metadata, the thumbnail and the dHash. A video is hashed in one streaming
  pass; then ffprobe reads its header and ffmpeg decodes one frame.
- **Once per content.** Copies whose hash is already known (from `dupes`, `archives inspect`
  or an earlier run) are not read again. Copies not hashed yet must be read to be hashed, but
  are not decoded twice. The hash is saved to `files.full_hash` / `members.full_hash`.
- **Resumable.** A run picks up whatever has no `media` row yet. Rows are `ok`, `error` (not
  retried; `--force` re-indexes everything) or `partial`, with what was `missing`:
  `ffmpeg`, `heif` (both retried once the tool is installed), `archive_video` (a video seen
  only inside an archive: completed when a copy on disk turns up) or `raw` (no preview found).
- **Metadata** comes only from the content: EXIF `DateTimeOriginal` (then `DateTimeDigitized`,
  then `DateTime`) with its offset, GPS, make, model, body serial, lens, software and
  orientation; for videos, codecs, duration, rotation, the QuickTime local creation date (else
  `creation_time`, in UTC), ISO 6709 location and the Apple/Android make and model. Dates per
  copy (file name, `mtime`) stay in `files` and `members`; memento weighs them all.
- **Thumbnails**: WebP, 320 px on the longest side, orientation applied, stored by hash in
  `<db>.media/ab/cd/<hash>.webp` (relative path in `media.thumb`). JPEGs are decoded at a reduced
  scale (`draft`). RAW files use their largest embedded JPEG preview, and its full size (before the reduced
  decoding) is the RAW's width and height, which is the sensor size when the camera embeds a full-size
  preview; their EXIF is read from the TIFF structure when there is one. Indexes built before this was
  fixed recorded the reduced size: the next run indexes their RAW files again, once. HEIC/HEIF needs `pillow-heif`.
- **dHash**: 64-bit difference hash (9×8 greyscale), 16 hex digits, from the oriented image or
  the video frame. Near duplicates are within a few bits of each other.
- **Long videos** (`video_long`, usually films) are left out unless `--long-videos`.
- **Archives**: with `--archives`, pictures inside listed archives and disk images are streamed
  in memory through the archive backends, as `archives inspect` does. Nothing is extracted.

### Non-personal flags ([ADR 0006](adr/0006-non-personal-images.md))

Recomputed at the end of every run, from the content and from **every** copy:

| Reason | Rule |
|---|---|
| `zone:system`, `zone:applications`, `zone:cache` | The copy sits in that zone (`zones.py`). `trash` and `user_appdata` are not reasons |
| `icon_folder`, `wallpaper_or_sample_folder`, `cache_folder` | A folder on the way is named like one (`icons`, `Sample Pictures`, `Wallpaper`, `Temporary Internet Files`…) |
| `code_project`, `browser_profile` | The copy is inside one of those units |
| `tiny` | At most `media_tiny_px` (256) on its longest side, with no camera in EXIF |
| `stock_name` | Named like a picture shipped with Windows or macOS (`Koala.jpg`, `Bliss.jpg`…), with no camera in EXIF |
| `known_file` | Its hash is in a known-file set (`archivero known --images`, [ADR 0007](adr/0007-known-file-filter.md)) |

An asset is flagged when a content reason applies (`tiny`, `stock_name`, `known_file`) or when **all** of its
copies have a place reason: a photo that is in a browser cache and also in `Pictures` stays
personal. The flag (`nonpersonal`, with the reasons in `nonpersonal_why`) is data: memento hides
flagged assets by default, and nothing is deleted.

## Exact OS versions (`osversion.py`, [ADR 0008](adr/0008-exact-os-versions.md))

`scan` reads the file where an OS records its version when it meets one at the expected path
(`layouts.VERSION_FILES`), and stores what it says in `files.extra` as `os_version`:

| OS | File (relative to the drive) | What it gives |
|---|---|---|
| Windows | `Windows/System32/config/SOFTWARE` | Registry hive, `Microsoft\Windows NT\CurrentVersion`: product, service pack or display version (`22H2`), build |
| Windows 2000/XP | `Windows/System32/prodspec.ini` | Product (`Windows XP Professional`), when the hive was not copied |
| macOS | `System/Library/CoreServices/SystemVersion.plist` | Product, version and build; the release name is added (`10.6` → Snow Leopard) |
| Linux | `etc/os-release`, `usr/lib/os-release`, `etc/lsb-release`, `etc/*-release`, `etc/debian_version` | Distribution and version |

The hive reader is a minimal read-only regf parser that seeks along the path to one key, so it reads a few
kilobytes; text files are read up to 64 KB. The analysis attaches the version to the drive the file belongs to
and it replaces the era guess in the description.

## Known-file filter (`known.py`)

`archivero known` ([ADR 0007](adr/0007-known-file-filter.md)) recognizes OS and software files by content, so a
program folder copied out of its drive, or a loose installer, is recognized too.

1. **Candidates**, by category and zone: software (executables, libraries, disk images, archives named like
   installers) anywhere; code, configuration, unknown types and files with no extension outside `user_data`;
   pictures outside `user_data` only with `--images`. Never documents, photos, video, audio, mail, keys or
   databases, nor `pagefile.sys`/`hiberfil.sys`, nor files above `known_max_gb` (0.5).
2. **Hashing**: one read gives BLAKE2b (saved to `files.full_hash` when missing) and SHA-1. A content already in
   `known` is not read again, so the command is resumable.
3. **Lookups** of every content not known yet, against each set given:
   - `--bloom FILE`: the CIRCL hashlookup Bloom filter (DCSO format: a 48-byte header, then the bit array; 64-bit
     FNV-1 of the upper-case SHA-1). It is checked in place with `mmap`; nothing is loaded or sent.
   - `--nsrl FILE`: an NSRL RDSv3 SQLite database, opened read-only; one pass over its `FILE` view per batch.
   - `--online`: the CIRCL bulk API, only for the SHA-1s of executables that no offline set knows and that were
     never sent before.
4. The sets used are kept in `meta.known_sets`; the media index's non-personal flags are recomputed.
5. **Inside archives** (`--archives`): the same candidate rules, with the zone a member has inside its container,
   plus the OS version files of [ADR 0008](adr/0008-exact-os-versions.md). Only those members are streamed (never
   extracted), BLAKE2b and SHA-1 in one read; versions go to `member_versions`. The online API also only sees
   executables found inside archives.

`known_bloom` and `known_nsrl` in the configuration name default sets. The report gains a "Known files" section
(counts, sets, and unknown executables in system or program folders) and `files.csv` a `known` column.

The unit tests use small filters built with `BloomFilter.write`. `tests/test_known_sets.py` checks the real CIRCL
filter (`ARCHIVERO_BLOOM=path`) and API (`ARCHIVERO_ONLINE=1`) and is skipped without them; the *Known-file sets*
workflow (`.github/workflows/known-sets.yml`) runs it on a GitHub-hosted runner, with the filter in the Actions
cache (refreshed monthly).

## Mail (`mail.py`)

archivero finds mail and hands it to a mail archiver ([bitácora](https://github.com/isaacagudo/bitacora)); it does
not read messages ([ADR 0010](adr/0010-mail-sources-for-a-mail-archiver.md),
[ADR 0011](adr/0011-prune-mail-held-elsewhere.md)).

```
scan ─▶ archives list ─▶ mail ─▶ mail_sources ──────────────▶ bitacora import --inventory inv.db
                            │                                          │
                            └▶ mail stage inbox/ (mailboxes inside     │ --inbox inbox/
                                 archives, copied with a manifest) ────┘
bitacora receipt ─▶ receipt.json ─▶ mail release ─▶ mail_kept ─▶ report, mail prune (asks per file)
```

- **Finding** (`archivero mail`, resumable): candidates by name, then their first 4 KiB:

  | Format | Found by |
  | --- | --- |
  | `mbox` | `.mbox`, `.mbx`, `X.mbox/mbox`; a file without an extension next to its `.msf`, or named like a mailbox (`Inbox`, `Enviados`…) inside a Thunderbird profile; any file without an extension that starts with `From ` and a header |
  | `maildir` | files named `<seconds>.<unique>.<host>[:2,<flags>]` in `cur/` and `new/`, in a folder with at least two of `cur/`, `new/`, `tmp/` (one mailbox per folder; maildir++ subfolders apart); the first bytes of up to three of its files must be messages |
  | `emlx` | `.emlx`, `.partial.emlx`, grouped by their `.mbox` folder |
  | `eml` | `.eml` files, by folder; a file without an extension that is one message (RFC 822 header) |
  | `mh` | numbered files that are messages, by folder |
  | `msg` | `.msg` files with the OLE signature, by folder |
  | `pst`, `dbx`, `olm` | `.pst`/`.ost` (signature `!BDN`), `.dbx` (`CF AD 12 FE`; not `Folders.dbx`…), `.olm` |

  Inside listed containers names are enough; `--archives` streams the candidates' first bytes too. `--no-sniff`
  uses names only on disk. `archivero mail list` prints what was found.
- **Inbox** (`archivero mail stage DIR [--max-gb N]`): the mailboxes inside containers are copied (streamed,
  checked, renamed into place) to `DIR/<container name>-<hash>/<inner path>`, and `DIR/archivero-inbox.jsonl`
  gets one line per mailbox: `container`, `path`, `format`, `inbox` and `files` (`inner`, `staged`, `size`,
  `blake2b`, `mtime`). The files of a container are looked up once per container, and synced once before the
  manifest names them. A mailbox found by name only whose first files turn out not to be mail (an application's
  folders named `cur/` and `new/`) is not added, its copies are removed, and the next `archivero mail` leaves it out.
- **Receipt** (written by the mail archiver): `{"bitacora_receipt": 1, "archive": …, "mailboxes": [{"container",
  "path", "format", "messages", "files": [{"path", "size", "blake2b"}]}]}`, paths as in `mail_sources` (inside
  containers, inner paths). `archivero mail release RECEIPT [--inbox DIR]` records it in `mail_kept` after checking
  the files against the inventory, and removes the inbox copies it covers.
- **Prune** (`archivero mail prune RECEIPT`, in a terminal): for each held file on disk, hashed again just before,
  asks `Delete … ? [s/N]`; `.msf` goes with its mbox; `q` stops; logged in `mail_pruned`. Containers are never
  rewritten. The report's Email section counts mailboxes by format, inside containers and held, and each held file
  is a `mail_held` cleanup proposal.

## Performance

- The walk is iterative (no recursion) with `os.scandir`, which reuses the
  directory listing.
- Over NFS, the latency of every `stat` dominates. A million files take hours, not
  days. Parallel scanning by subtree is on the roadmap.
- `dupes` only reads files that share their size with another file, and reads in
  full only those whose quick hashes also match.
- `Analysis` keeps one tuple per file in memory, which is fine for several million
  files. For more, the roadmap moves the aggregates into SQL.
