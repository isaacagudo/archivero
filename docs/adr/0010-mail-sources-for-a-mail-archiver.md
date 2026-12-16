# 0010. Mailboxes found and marked for a mail archiver

- Status: Accepted
- Date: 2026-12-16
- Replaces the v0.3 plan of reading messages inside archivero ([ROADMAP](../ROADMAP.md))

## Context

Old backups hold mail in many shapes: Thunderbird and Netscape mbox files without an extension, Eudora `.mbx`,
Maildir and MH folders, Apple Mail `.emlx` mailboxes, folders of `.eml` or Outlook `.msg` files, Outlook PST/OST,
Outlook Express DBX and Outlook for Mac OLM, on disk and inside zip files, tarballs and disk images. The scan only
recognized some of them by name (an mbox next to its `.msf`, or named like a mailbox inside a profile).

The v0.3 plan had archivero read the messages itself. A separate tool, [bitácora](https://github.com/isaacagudo/bitacora),
now keeps old mail: every copy byte for byte, attachments once, checked dates and threads, search. It reads files
only: it has no network code and runs no other program, so it cannot open a tarball or a disk image. archivero
can, in place (ADRs 0003 and 0009). Mail must not be read twice by two tools, and memento reads archivero's schema
version 2, so a change to `files` or `members` would break it.

## Decision

- **`archivero mail`** finds the mailboxes and writes one row per mailbox to a new table, `mail_sources`: the
  container (`''` on disk) and the path (the file, or the folder of message files), the format (`mbox`, `maildir`,
  `emlx`, `eml`, `mh`, `msg`, `pst`, `dbx`, `olm`), how it was found (`name`, `msf`, `profile`, `content`), the
  profile that holds it, the number of files, bytes, newest and oldest dates, a fingerprint
  (`files:bytes:newest mtime`) and the content hash of single-file mailboxes when `dupes` or `archives inspect`
  computed it. The table is rebuilt on each run; the first run's date is kept.
- **Names first, then the first 4 KiB.** Candidates come from names (extension, a `.msf` next to the file, a
  mailbox name inside a profile, `cur`/`new` folders, numbered MH files, files without an extension). Their first
  bytes confirm or reject them: a `From ` line followed by a header for mbox, an RFC 822 header block with at least
  two of the usual fields for a loose message, the `!BDN` signature for PST, `CF AD 12 FE` for DBX, the OLE
  signature for `.msg`. So an mbox without an extension outside any profile is found, and a file named like a
  mailbox that is not one is left out. What the bytes said is cached in `mail_sniff`, so a new run reads only new or
  changed files. Outlook Express `Folders.dbx`, `Offline.dbx` and `Pop3uidl.dbx` hold no messages and are skipped.
- **Maildir** needs more than a folder name: file names of the Maildir form (`<seconds>.<unique>.<host>`, with
  optional flags), a folder with at least two of `cur/`, `new/` and `tmp/`, and, when they are read, messages in
  the first bytes of up to three of its files. Applications keep folders named `cur` and `new` too.
- **Inside archives and disk images** mailboxes are found by name; with `--archives` the candidates' first bytes
  are streamed too (never extracted). `mail stage` checks the first bytes of what it copies anyway, and drops (and
  remembers) a mailbox that is not mail.
- **The inbox.** `archivero mail stage DIR` copies the mailboxes found inside containers into an inbox folder,
  one subfolder per container (`<name>-<hash of its path>/` plus the inner path), with each file's modification
  time, and appends one JSON line per mailbox to `DIR/archivero-inbox.jsonl`: container, inner path, format, and
  every file (inner path, staged path, size, BLAKE2b). Each file is written to a temporary name, synced, checked
  against the size (and the inventory's hash, when known) and renamed. `--max-gb` limits one run; the next run
  continues. A mailbox already in the inbox, or already held by the mail archive (ADR 0011), is not copied again.
- **The contract** is the database tables and the inbox manifest, read by the mail archiver: bitácora opens the
  inventory read-only and never imports archivero code. New tables only, so the schema stays version 2.

## Consequences

- bitácora reads every mailbox of a backup, including those in tarballs and disk images, without running a
  program or opening a container itself, and processes them at its own pace from the list.
- The inbox costs disk space for the mailboxes inside containers while they wait to be read; `archivero mail
  release --inbox` removes the copies once the mail archive holds them (ADR 0011).
- archivero does not count messages, senders or dates; that is the mail archiver's job. PST, DBX, OLM and `.msg`
  are found and marked even though bitácora does not read them yet.
