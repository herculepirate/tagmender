#!/usr/bin/env python3
"""Build TagMender's local release index from a MusicBrainz core data dump.

    python3 tools/build_release_index.py --dump ~/.local/share/tagmender/dumps/<date>/mbdump.tar.bz2
    python3 tools/build_release_index.py --dump PATH --out PATH [--force] [--no-md5]
    python3 tools/build_release_index.py --dump PATH --with-data     (LOC-1: mb_data.sqlite too)

Streams the dump once and writes ``release_index.sqlite`` (default:
``$XDG_DATA_HOME/tagmender/release_index.sqlite``) to a temporary file that
replaces the old index only when complete, so it is safe to interrupt and
rerun.  When ``MD5SUMS`` sits beside the dump the archive is checked first (an
incomplete download is refused).  Prints progress lines, then the size and
timings.  See ``release_index.py`` for the index layout and the queries.

``--with-data`` also writes ``mb_data.sqlite`` beside the index (``--data-out``), in the same pass
and the same safe way: the MusicBrainz answers TagMender gives itself before asking the network
(mb_local.py, LOC-1).
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import release_index  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dump", required=True, help="path to mbdump.tar.bz2")
    ap.add_argument("--out", help="index path (default: %(default)s)",
                    default=str(release_index.default_index_path()))
    ap.add_argument("--force", action="store_true",
                    help="rebuild even when the index already comes from this dump")
    ap.add_argument("--no-md5", action="store_true", help="skip the MD5SUMS check")
    ap.add_argument("--decompressor", default="auto",
                    help="auto (lbzip2/pbzip2/bzip2 when installed), python, or a program")
    ap.add_argument("--with-data", action="store_true",
                    help="also write mb_data.sqlite: MusicBrainz answered from local data (LOC-1)")
    ap.add_argument("--data-out", help="the data file's path (default: beside the index)")
    args = ap.parse_args(argv)

    def progress(msg):
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)

    try:
        stats = release_index.build_index(
            args.dump, args.out, progress=progress, decompressor=args.decompressor,
            check_md5=not args.no_md5, force=args.force, with_data=args.with_data,
            data_out=args.data_out)
    except release_index.BuildError as e:
        progress(f"error: {e}")
        return 1
    except KeyboardInterrupt:
        progress("interrupted: the previous index (if any) is untouched")
        return 130
    if stats.get("skipped"):
        return 0
    rows = ", ".join(f"{k} {v:,}" for k, v in sorted(stats["rows"].items()))
    progress(f"rows read: {rows}")
    progress(f"media written: {stats.get('media', 0):,}; track rows not placed: "
             f"{stats.get('track_anomalies', 0):,}")
    progress(f"index {stats['out']}: {stats['size_bytes'] / 1e6:,.0f} MB; "
             f"{stats['total_seconds']:.0f}s total")
    if stats.get("data_out"):
        progress(f"data {stats['data_out']}: {stats['data_size_bytes'] / 1e6:,.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
