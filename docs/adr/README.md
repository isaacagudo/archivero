# Architecture decision records

One file per decision: the context, what was decided and what follows. A record is not rewritten when the decision
changes; a new record supersedes it and the old one's status points to the new one. Copy
[0000-template.md](0000-template.md) to start a new one. *Proposed* means decided but not implemented yet.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-read-only-on-the-source.md) | Read-only on the source | Accepted |
| [0002](0002-two-stage-hashing.md) | Duplicates by size, quick hash, then full BLAKE2b | Accepted |
| [0003](0003-archives-without-extracting.md) | Archives and disk images inspected without extracting | Accepted |
| [0004](0004-zones-and-partial-copies.md) | Zones from OS layouts, tolerant of partial copies | Accepted |
| [0005](0005-media-index.md) | Media index keyed by content hash, with thumbnails | Accepted |
| [0006](0006-non-personal-images.md) | archivero flags images nobody took | Accepted |
| [0007](0007-known-file-filter.md) | Known-file filter from public hash sets | Accepted |
| [0008](0008-exact-os-versions.md) | Exact OS versions from the files that state them | Accepted |
| [0009](0009-disk-images-in-place.md) | Disk images, virtual machine disks, Time Machine and single compressed files read in place | Accepted |
| [0010](0010-mail-sources-for-a-mail-archiver.md) | Mailboxes found and marked for a mail archiver, with an inbox for those inside containers | Accepted |
| [0011](0011-prune-mail-held-elsewhere.md) | Deleting mailbox files a mail archive holds, one confirmed file at a time | Accepted |
| [0012](0012-file-history-disks.md) | Virtual disks kept by Windows File History are read state by state | Accepted |

0001–0003 were recorded after v0.1 was built; 0004 describes v0.2 (zones and provenance); 0005 and 0006 are
milestone M0, the media index that memento reads; 0007 and 0008 complete the system-file side of v0.2;
0009 extends 0003 to disk images (also gzip-compressed) and single compressed files, and 0012 to
the virtual disks kept by Windows File History; 0010 and 0011 hand mail to bitácora (find, mark, inbox,
receipt) and let the owner delete what it holds, file by file.
