# 0009. Disk images, virtual machine disks and single compressed files read in place

- Status: Accepted
- Date: 2026-12-11
- Extends [0003](0003-archives-without-extracting.md)

## Context

Old backups often keep whole drives as raw images (`dd`, `img`), usually gzip-compressed (`disk.dd.gz`), and
virtual machines as VMDK, VHD/VHDX, QCOW2 or VDI disks; they can make up a large share of a collection. ADR 0003
left them out: 7-Zip only sees the partitions of a disk image, not the files inside them, and a gzip stream has
no random access, while a file system can only be read by seeking. Extracting the image first would need as much free disk space as the drive it came from, which is
exactly what the tool must not require.

Single compressed files (`dump.sql.gz`, `notes.txt.xz`) were not containers at all, and the known-file filter
(ADR 0007) and exact OS versions (ADR 0008) were only applied to files on disk.

## Decision

- **Disk images** are read with The Sleuth Kit (`pytsk3`): partition tables (MBR, GPT, Apple, BSD) and the file
  systems it knows (NTFS, FAT, exFAT, ext2/3/4, HFS+, ISO 9660, UFS). It reads the disk through a *source* that
  turns each container into the bytes of the disk, all read-only:
  - raw images (`dd`, `raw`, `img`, `dsk`) directly, and raw images cut in pieces (`disk.dd.001`, `.002`…, or from
    `.000`) as one; only the first piece is a container;
  - VirtualBox VDI (fixed and dynamic) by a small reader of its block map;
  - VMDK (monolithic sparse, stream-optimized, flat, split in 2 GB extents, and snapshots read through their
    parent disk), VHD and VHDX, QCOW2, and EWF (`.E01`, with its segments) through the libyal bindings (`pyvmdk`,
    `pyvhdi`, `pyqcow`, `pyewf`). VMDK extents (`-flat.vmdk`, `-s001.vmdk`) whose descriptor sits in the same
    folder are read through it and are not containers of their own.

  7-Zip remains the fallback when a reader is missing or cannot read the image, and for DMG and WIM. Images that
  7-Zip listed before a reader was installed are listed again automatically. Only allocated files
  are members: deleted files and file system metadata (`$MFT`…) are not. With more than one file system, member
  paths start with `p<n>-<type>/` (`p2-ntfs/Users/…`).
- **gzip-compressed disk images** are recognized by their first decompressed bytes (partition table, boot sector,
  ext/HFS+/ISO signatures), whatever their name. Random access comes from a **seek index** (`indexed_gzip`, the
  zran technique): a checkpoint of the decompressor every `image_gz_spacing_mb` (32 MiB) of image, about 1 MB of
  index per GiB. Building it costs one full decompression, in memory, the first time the image is opened; the
  index is then saved to a local cache folder (`image_index_dir`, by default `~/.cache/archivero/gzindex`, never
  next to the source) and later commands reach any offset by decompressing at most one spacing. An interrupted
  build keeps what it indexed and resumes from there.
- Index-less containers above `archive_stream_max_gb` are still **deferred** by `archives list`; the new
  `archives list --deep` lists them anyway, decompressing each once in memory. A compressed image whose seek
  index is already saved is no longer index-less.
- Members of disk images are **read in the order they sit on the image**, so hashing a whole image is close to
  one sequential pass, also through gzip. `open_member()` reads one member with random access (zip, disk images),
  for callers such as memento that need a single file.
- **Single compressed files** (`gz`, `bz2`, `xz`, not tarballs) are containers with one member, the file inside,
  when they are at least `archive_single_min_mb` (1 MB) or hold a disk image or archive by name. gzip states the
  member's size; for bz2 and xz it is filled in when the member is read.
- **`archivero known --archives`** streams, in memory, only the members of listed containers that the known-file
  rules pick (by category and by their zone inside the container) and the OS version files (ADR 0008 places),
  computing BLAKE2b and SHA-1 in one read. Results go to the same `known` table; OS versions to a new
  `member_versions` table, so the description of a zipped or imaged drive gains its exact version. The online API
  still only ever sees executables.
- pytsk3 (Apache 2.0, bundling The Sleuth Kit), indexed_gzip (zlib licence) and the libyal bindings (LGPL 3.0 or
  later: libvmdk, libvhdi, libqcow, libewf) are optional: `pip install "archivero[images]"`. Without them, images
  fall back to 7-Zip and a compressed image is listed as one member with a note.

## Consequences

- A compressed drive image is analysed with no extra disk space beyond its seek index (about 0.1% of the image).
- Listing a compressed image the first time reads all of it once (as fast as the network and one gzip core
  allow); `inspect` and `media --archives` then read only what they need, in disk order.
- The schema keeps version 2: `member_versions` is a new table, and existing tables are unchanged.
- Not covered yet: bz2/xz/zstd-compressed images (no seek index), DMG and WIM contents (7-Zip only lists them),
  APFS, BitLocker/FileVault/LUKS-encrypted volumes, and archives nested inside archives or images.
