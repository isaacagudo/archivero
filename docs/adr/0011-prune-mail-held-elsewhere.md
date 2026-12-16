# 0011. Deleting mailbox files that a mail archive holds, one confirmed file at a time

- Status: Accepted
- Date: 2026-12-16
- Extends [0001](0001-read-only-on-the-source.md): the first command that deletes, under its terms

## Context

Once a mail archive such as bitácora holds every message of a mailbox, the mailbox in the backup is one more
duplicate; the owner does not want to keep both. ADR 0001 keeps archivero read-only and leaves destructive actions,
if any, to separate commands that are logged. Moving files to a quarantine folder was considered and dropped: the
owner prefers to see what is safe to delete and decide himself, file by file, and a quarantine on a NAS needs a
writable mount and space on the same volume.

## Decision

- **The receipt.** The mail archive writes a receipt (JSON, `"bitacora_receipt": 1`): the archive, and for each
  mailbox it holds in full the container and path as in `mail_sources`, the format, the number of messages and
  every file it read with its size and BLAKE2b. bitácora writes one only for mailboxes whose every message is in
  the archive and after a verified backup of the archive (bitácora ADR 0009).
- **`archivero mail release RECEIPT`** records those mailboxes in `mail_kept`, after checking each file against the
  inventory (size, and hash when known); a mailbox whose files differ is not recorded. Nothing is touched. With
  `--inbox DIR`, the inbox copies of the recorded mailboxes are removed (archivero's own copies, after checking their
  hash). The report shows the held mailboxes, and each held file on disk becomes a `mail_held` cleanup proposal.
- **`archivero mail prune RECEIPT`** offers to delete the held files on disk, **asking for each file**, in a
  terminal only. Right before each question the file is hashed again and must still match the receipt; a file that
  changed since the archive read it (a Thunderbird mailbox that received mail) is not offered. The answer defaults
  to no; `q` stops. A Thunderbird `.msf` index goes with its mbox in the same question, since it is useless alone.
  Every deletion is recorded in `mail_pruned` (path, size, hash, receipt, archive, time).
- **Containers are never rewritten.** Mailboxes inside zip files, tarballs and disk images stay where they are,
  marked as held.

## Consequences

- No duplicate mail is left once the owner prunes, and each deletion is a decision on one file, against a hash
  checked seconds before.
- Deletion cannot be undone by archivero; the copy that remains is the mail archive and its verified backup.
- On a NAS mounted read-only, prune fails on the first deletion; run it where the share is writable.
- Space held in containers is not freed; a container whose personal content is all elsewhere is still proposed by
  the usual rules.
