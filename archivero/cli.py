"""Command-line interface."""

import argparse
import sys

from . import __version__
from . import config as config_mod
from .db import open_db

EPILOG = """Typical workflow:
  archivero scan   /mnt/nas/alice --db nas.db
  archivero dupes  --db nas.db
  archivero archives list --db nas.db         # what is inside zips and disk images
  archivero archives list --db nas.db --deep  # also big tar.gz and compressed disk images (dd.gz)
  archivero media  --db nas.db                # photo/video index + thumbnails (for memento)
  archivero known  --db nas.db --bloom hashlookup-full.bloom   # recognize OS and software files
  archivero known  --db nas.db --archives     # … also inside archives and disk images
  archivero mail   --db nas.db --archives     # mailboxes, for bitácora (also inside archives)
  archivero mail stage inbox --db nas.db      # copy mailboxes inside archives to an inbox folder
  archivero mail prune receipt.json --db nas.db   # delete mail bitácora holds, asking for each file
  archivero report --db nas.db --out report
  archivero plan   --db nas.db --dest /Volumes/New --out plan.csv
  archivero apply  --plan plan.csv            # dry run
  archivero apply  --plan plan.csv --execute  # real copy (never deletes or moves)
"""


def main(argv=None):
    ap = argparse.ArgumentParser(prog="archivero", epilog=EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 description="Inventory, classify and plan the cleanup of large file trees.")
    ap.add_argument("--version", action="version", version="archivero " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--db", default="inventory.db", help="SQLite inventory database")
        p.add_argument("--config", help="TOML file with options (see config.py)")

    p = sub.add_parser("scan", help="phase 1: walk and classify (resumable)")
    p.add_argument("root")
    common(p)
    p.add_argument("--exif", action="store_true", help="read photo EXIF dates (requires Pillow)")
    p.add_argument("--probe-video", action="store_true", help="video duration and date (requires ffprobe)")
    p.add_argument("--tags", action="store_true", help="audio tags: artist, album (requires mutagen)")
    p.add_argument("--no-measure", action="store_true",
                   help="don't measure node_modules, .git, trash folders… (faster)")
    p.add_argument("--archives", action="store_true",
                   help="also list the contents of archives and disk images (reads their index only)")
    p.add_argument("--media", action="store_true",
                   help="then build the media index (see 'archivero media'; with --archives, inside them too)")

    p = sub.add_parser("media", help="index photos and videos: metadata, thumbnails, dHash (resumable)")
    common(p)
    p.add_argument("--archives", action="store_true",
                   help="also index pictures inside listed archives and disk images (streamed in memory)")
    p.add_argument("--long-videos", action="store_true", help="include long videos (movies), skipped by default")
    p.add_argument("--force", action="store_true", help="re-index everything, even content already indexed")
    p.add_argument("--workers", type=int, help="parallel reads (default 4)")

    p = sub.add_parser("known", help="recognize OS and software files by SHA-1 in public hash sets (resumable)")
    common(p)
    p.add_argument("--bloom", action="append", default=[], metavar="FILE",
                   help="CIRCL hashlookup Bloom filter (offline; can be repeated)")
    p.add_argument("--nsrl", action="append", default=[], metavar="FILE",
                   help="NIST NSRL RDSv3 SQLite database (offline; can be repeated)")
    p.add_argument("--online", action="store_true",
                   help="also ask the CIRCL hashlookup API, for executables only (sends their SHA-1)")
    p.add_argument("--images", action="store_true",
                   help="also look up pictures outside user folders, in the offline sets only")
    p.add_argument("--archives", action="store_true",
                   help="also inside listed archives and disk images: candidates and OS version files, "
                        "streamed in memory")
    p.add_argument("--force", action="store_true", help="hash every candidate again")
    p.add_argument("--workers", type=int, help="parallel reads (default 4)")

    p = sub.add_parser("mail", help="find mailboxes (mbox, Maildir, Apple Mail, EML, PST, DBX…) and mark them "
                                    "for a mail archiver such as bitácora (resumable)")
    p.add_argument("action", nargs="?", default="find",
                   choices=["find", "list", "stage", "release", "prune"],
                   help="find (default): fill the mail_sources table · list: print what was found · "
                        "stage DIR: copy the mailboxes inside archives to an inbox folder · release RECEIPT: "
                        "record what a mail archiver holds in full · prune RECEIPT: offer to delete those "
                        "mailbox files, asking for each one")
    p.add_argument("target", nargs="?", help="inbox folder (stage) or receipt file (release, prune)")
    common(p)
    p.add_argument("--max-gb", type=float, help="stage: copy at most this much now (the rest on the next run)")
    p.add_argument("--inbox", help="release: also remove the inbox copies of what the receipt holds")
    p.add_argument("--archives", action="store_true",
                   help="also read the first bytes of candidate members inside listed archives and disk images "
                        "(streamed in memory); without it, mailboxes inside them are found by name only")
    p.add_argument("--no-sniff", action="store_true",
                   help="names only: do not read the first bytes of candidate files on disk")
    p.add_argument("--force", action="store_true", help="read the first bytes of every candidate again")

    p = sub.add_parser("archives", help="list or inspect archives and disk images without extracting them")
    p.add_argument("action", choices=["list", "inspect"],
                   help="list: read indexes (cheap) · inspect: hash every member in memory (thorough)")
    p.add_argument("paths", nargs="*", help="archives to process (default for 'list': all)")
    common(p)
    p.add_argument("--suggested", action="store_true", help="inspect: the archives the report suggests")
    p.add_argument("--all", action="store_true", help="inspect: every archive")
    p.add_argument("--force", action="store_true", help="list: re-read archives already listed")
    p.add_argument("--deep", action="store_true",
                   help="list: also archives without an index above archive_stream_max_gb (tar.gz, compressed "
                        "disk images), by decompressing them once in memory")

    p = sub.add_parser("dupes", help="phase 2: confirm duplicates by hash")
    common(p)
    p.add_argument("--workers", type=int, help="parallel reads (default 4)")

    p = sub.add_parser("report", help="phase 3: HTML report + CSV + cleanup proposals")
    common(p)
    p.add_argument("--out", default="report")
    p.add_argument("--depth", type=int, default=3, help="folder depth shown in the HTML report")

    p = sub.add_parser("plan", help="phase 4: propose a reorganization by type and date (CSV)")
    common(p)
    p.add_argument("--dest", required=True, help="root folder of the new structure")
    p.add_argument("--out", default="plan.csv")

    p = sub.add_parser("apply", help="phase 5: carry out the plan by copying")
    p.add_argument("--plan", default="plan.csv")
    p.add_argument("--execute", action="store_true", help="actually copy (dry run otherwise)")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "apply":
            from .plan import apply_plan
            apply_plan(args.plan, args.execute)
            return
        cfg = config_mod.load(args.config)
        con = open_db(args.db)
        if args.cmd == "scan":
            from .scanner import scan
            scan(con, args.root, cfg, exif=args.exif, probe_video=args.probe_video, tags=args.tags,
                 measure_pruned=not args.no_measure)
            if args.archives:
                from .archives import list_containers
                list_containers(con, cfg)
            if args.media:
                from .media_index import build_media_index
                build_media_index(con, cfg, archives=args.archives)
        elif args.cmd == "media":
            from .media_index import build_media_index
            if args.workers:
                cfg["media_workers"] = args.workers
            build_media_index(con, cfg, archives=args.archives, long_videos=args.long_videos, force=args.force)
        elif args.cmd == "known":
            from .known import run_known
            if args.workers:
                cfg["known_workers"] = args.workers
            run_known(con, cfg, args.bloom, args.nsrl, args.online, args.images, args.force,
                      archives=args.archives)
        elif args.cmd == "mail":
            from . import mail
            if args.action in ("stage", "release", "prune") and not args.target:
                sys.exit("archivero mail %s needs a %s." % (args.action, "folder" if args.action == "stage"
                                                            else "receipt file"))
            if args.action == "find":
                mail.find_mail(con, cfg, archives=args.archives, sniff_files=not args.no_sniff, force=args.force)
            elif args.action == "list":
                mail.list_mail(con)
            elif args.action == "stage":
                mail.stage_mail(con, cfg, args.target, max_gb=args.max_gb)
            elif args.action == "release":
                mail.release_mail(con, args.target, inbox=args.inbox)
            else:
                mail.prune_mail(con, args.target)
        elif args.cmd == "archives":
            from .archives import inspect_containers, list_containers
            if args.action == "list":
                list_containers(con, cfg, args.paths or None, args.force, args.deep)
            else:
                inspect_containers(con, cfg, args.paths or None, args.suggested, args.all)
        elif args.cmd == "dupes":
            from .dupes import find_duplicates
            if args.workers:
                cfg["dupes_workers"] = args.workers
            find_duplicates(con, cfg)
        elif args.cmd == "report":
            from .analysis import Analysis
            from .report import report
            report(Analysis(con, cfg), args.out, args.depth)
        elif args.cmd == "plan":
            from .analysis import Analysis
            from .plan import make_plan
            make_plan(Analysis(con, cfg), args.dest, args.out)
        con.close()
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted. Run the same command again to resume where it stopped.\n")
        sys.exit(130)


if __name__ == "__main__":
    main()
