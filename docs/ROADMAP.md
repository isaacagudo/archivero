# Roadmap

Every release must leave the tool usable and tested. Anything that touches the
source (deleting, moving) comes as late as possible and always with an undo.

## v0.1: inventory and proposals (done)

- [x] Resumable `scan` with classification by extension and best available date
- [x] Detectors: code projects, Thunderbird and Firefox profiles, mbox files, music
      folders, software bundles, pruned folders measured in bulk
- [x] Two-pass `dupes` (quick hash, then full hash), in parallel
- [x] Cleanup proposals: obsolete software, old installers, regenerable folders,
      trash, duplicates, system junk
- [x] `report` (HTML + CSV), `plan` (editable CSV), `apply` (copy only)
- [x] Archives and disk images without extracting: `archives list` (index only) and
      `archives inspect` (members hashed in memory); zip/tar built in, 7z/rar/cab/iso
      through libarchive, dmg/vmdk/vhd/vdi/qcow2/wim through 7-Zip
- [x] Archive ↔ folder matching (name+size to suggest, hash to propose cleanup),
      with suggestions: already extracted, inspect, software image
- [x] End-to-end tests on synthetic trees, plus a demo tree generator

## v0.2: personal data vs. system files

Goal: on a copied system disk, find what a person created and set aside what the OS
and installers put there. Design in [`OS_LAYOUTS.md`](OS_LAYOUTS.md).

- [x] Detect system drives and user profiles (Windows 9x to 10+, macOS, Linux/Unix)
      from scored markers, so **partial copies** are recognized too
- [x] Layout data that gives every file a **zone** (`user_data`, `user_appdata`,
      `cache`, `system`, `applications`, `trash`)
- [x] **Provenance**: describe each source from layout era, vendor tools, model
      names, drivers, software and file dates ("probably a Dell laptop (Latitude
      D630), personal files from 2006–2008"); inherited by Firefox/Thunderbird profiles
- [x] Zone-based cleanup proposals (OS files, installed programs, caches) that flag
      personal-looking files inside for review
- [x] Valuable application data (iPhone backups, mail stores, browser profiles, keys)
- [x] Exact OS versions from the files that state them: the Windows `SOFTWARE` registry
      hive (or `prodspec.ini`), `SystemVersion.plist`, `etc/os-release` and the Linux
      release files ([ADR 0008](adr/0008-exact-os-versions.md))
- [x] Known-file filter (`archivero known`, [ADR 0007](adr/0007-known-file-filter.md)): SHA-1
      of software candidates checked against the CIRCL hashlookup Bloom filter (offline),
      NSRL RDSv3 and, only with `--online`, the CIRCL API; known files become
      `known_software` proposals and unknown executables in system folders are listed
- [x] Exact OS versions for drives inside archives and disk images (`known --archives`)
- [x] "Where this came from" and "Personal data" views in the report, `sources.csv`,
      and zone/source columns in `files.csv`
- [ ] `Windows.old`, `*.photoslibrary` packages and iCloud Drive handled as special
      cases
- [x] Apply layouts to **members of archives and disk images**, so a zipped or imaged
      old drive is described and triaged without being extracted
- [x] Apply the known-file filter to archive members too (`known --archives`,
      [ADR 0009](adr/0009-disk-images-in-place.md))
- [x] Raw disk images (dd, img) and **gzip-compressed** ones read in place: partitions and
      NTFS/FAT/exFAT/ext/HFS+ through pytsk3, a saved seek index for gzip, members read in
      disk order, `archives list --deep`; single `.gz`/`.bz2`/`.xz` files as one-member
      containers ([ADR 0009](adr/0009-disk-images-in-place.md))
- [x] **Media index** (milestone M0 for memento, ADRs 0005 and 0006): `archivero media` and
      `scan --media` build a `media` table keyed by content hash, with normalized metadata
      (capture date and offset, GPS, camera, lens, size, orientation, duration, codecs),
      a 320 px WebP thumbnail cache, a 64-bit dHash and a non-personal flag; pictures inside
      archives are streamed in memory with `--archives`
- [ ] Media index: thumbnails for videos inside archives, sensor size and serial numbers
      from RAW maker notes

## v0.3: email, handed to bitácora

Reading messages moved to [bitácora](https://github.com/isaacagudo/bitacora), the mail archive
([ADR 0010](adr/0010-mail-sources-for-a-mail-archiver.md)); archivero finds the mail and frees the space.

- [x] `archivero mail`: every mailbox (mbox with or without extension, Maildir, MH, Apple Mail, `.eml`, `.msg`,
      PST/OST, DBX, OLM), on disk and inside archives and disk images, by name and by its first bytes, in a
      `mail_sources` table
- [x] `archivero mail stage`: an inbox folder with the mailboxes inside containers and a manifest of their origin
- [x] Receipts from the mail archive, `mail release`, held mail in the report and cleanup proposals, and
      `mail prune` asking for each file ([ADR 0011](adr/0011-prune-mail-held-elsewhere.md))
- [ ] A container whose mail is held and whose other personal files exist elsewhere, proposed as a whole

## v0.3.5: deeper into archives and images

- [ ] Nested archives (a zip inside a zip inside an ISO), up to a configurable depth
- [x] Partitioned raw images (`dd` with MBR/GPT, NTFS/FAT/ext/HFS+) through pytsk3, also
      gzip-compressed (v0.2, ADR 0009)
- [x] VMDK (sparse, stream-optimized, flat, split, snapshots), VHD/VHDX, QCOW2, VDI, E01 and
      raw images in pieces (`.001`), all read in place (ADR 0009)
- [x] VMDK disks kept by Windows File History, one container per whole state of the disk (ADR 0012)
- [x] Time Machine sparse bundles on a NAS (HFS+, hard links counted once) and APFS volumes
      (current files) (ADR 0009)
- [ ] Older APFS snapshots (Time Machine on APFS), loose `Backups.backupdb` copies, encrypted
      volumes, DMG/WIM contents, bz2/xz/zstd-compressed images (no seek index today)
- [ ] Classify members by content when they are inspected (EXIF dates, video
      duration), not only by name
- [ ] `archives extract`: extract only selected members, or only what is missing
      on disk, into a chosen folder

## v0.4: folder-level duplicates and photos

- [ ] Merkle folder hash to find **whole duplicated folders** (copies of a project,
      "Photos (copy)"), even when they were renamed
- [ ] Near-identical folders: percentage of shared files
- [x] Richer EXIF: camera, GPS (in the media index)
- [x] Perceptual hashing for near-duplicate photos (dHash in the media index; grouping is done by memento)
- [ ] Grouping into events

## v0.5: safe actions

- [ ] `quarantine`: move the proposals marked `approve = yes` to a quarantine folder
      **on the same volume**, with a log for `undo`
- [ ] `apply --move` within one volume, also with a log and `undo`
- [ ] `apply --verify`: check hashes after copying

## v0.6: scale

- [ ] Parallel scanning by subtree, to hide NFS and SMB latency
- [ ] Aggregates in SQL instead of memory, for tens of millions of files
- [ ] Incremental inventories: what changed since the last scan
- [ ] Several roots in one database, to compare the NAS with an external drive and
      see what is already safe
- [ ] Run it on the server itself (single binary or container)

## v0.7: interface and community

- [ ] Interactive report: filter, mark proposals and export the approved CSV from the
      browser (or serve the database with Datasette)
- [ ] Translatable messages (en, es, …)
- [ ] PyPI release and CI (GitHub Actions) on Linux, macOS and Windows
- [ ] Detector writing guide, with examples (Lightroom catalogs, WhatsApp backups,
      virtual machines, Moodle backups…)

## Ideas without a release

- `libmagic` content sniffing for files with no extension
- Flag sensitive personal documents (ID scans, payslips, private keys) for
  encryption or special handling
- Folder summaries from a local LLM ("what is this folder?"), from file names and a
  small sample
