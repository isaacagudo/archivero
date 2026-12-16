# 0012. Virtual disks kept by Windows File History are read state by state

- Status: Accepted
- Date: 2026-12-16
- Extends [0009](0009-disk-images-in-place.md)

## Context

Windows File History puts the date of each copy in the name of the file: `disk-s001.vmdk` is kept as
`disk-s001 (2015_06_10 09_00_00 UTC).vmdk`, once per version. A VMDK split in pieces does not survive the
renaming: its descriptor names pieces that are no longer there, and each piece has its own list of dates, since
File History copies them one by one, sometimes days apart, repeats versions that did not change and misses others.
Every piece was therefore taken for a disk of its own, and either failed or was listed as a useless fragment.

## Decision

- **The modification time ties the pieces together**, not the date in the name. File History keeps it, and the
  pieces of one state of a disk are closed together when the virtual machine stops. Pieces modified within 60
  seconds of each other are one state; copies of the same version count once.
- **One container per state**, represented in the inventory by its first piece (or by the file itself when the disk
  is a single file). Its note says the disk and the date of the state. A disk with five whole states is five
  containers, as each one can hold files the others do not; equal files are found by their hash, as always.
- **Incomplete states are reported, never completed** with a piece from another date, which would show a file system
  that never existed. They are containers with status `error` and a note such as "File History kept only 3 of the
  4 pieces of this state".
- **Parents are found by content identifier.** A snapshot or linked clone is read through the state of its parent
  whose `CID` is the `parentCID` it names. The parent is looked for in the same folder and, when the descriptor
  gives the full path it had on its computer, by the end of that path from each folder above. The same search
  now serves clones that File History did not rename.
- Pieces are handed to libvmdk as open files. Nothing is renamed, linked or copied.
- 7-Zip is not used for these files, and what earlier versions recorded for single pieces is removed from the
  inventory the next time archives are listed.

## Consequences

- Old versions of virtual machines in a File History backup are analysed like any other disk image.
- Listing again an inventory made before this decision drops the containers that were only pieces.
- Not covered: other formats split in pieces (`.001`, `.E01`) when File History renamed them, and File History
  copies of ordinary files, which are still inventoried as separate files.
