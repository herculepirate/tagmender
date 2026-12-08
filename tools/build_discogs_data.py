#!/usr/bin/env python3
"""Build TagMender's local Discogs data from a Discogs monthly data dump (DGL-LOC).

    python3 tools/build_discogs_data.py --dump ~/.local/share/tagmender/dumps/<dir>/discogs_YYYYMMDD_releases.xml.gz
    python3 tools/build_discogs_data.py --dump PATH --out PATH [--force] [--no-checksum] [--workers N]

Streams the releases file once and writes ``discogs_data.sqlite`` (default:
``$XDG_DATA_HOME/tagmender/discogs_data.sqlite``, beside the release index) to a temporary file
that replaces the old one only when complete, so it is safe to interrupt and rerun. When
``CHECKSUM.txt`` sits beside the dump the file's SHA-256 is checked first (an incomplete download
is refused). Prints progress lines, then the size and timings. See ``discogs_local.py`` for the
layout and what is answered from it.
"""
import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discogs_local  # noqa: E402


def _built_from(out) -> str:
    """The dump file the data at OUT was built from ("" when none, unreadable or of an older
    layout: built again)."""
    conn = discogs_local.open_data(out)
    if conn is None:
        return ""
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('dump_file', 'data_schema_version')"))
        if meta.get("data_schema_version") != str(discogs_local.DATA_SCHEMA_VERSION):
            return ""
        return meta.get("dump_file") or ""
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dump", required=True, help="path to discogs_YYYYMMDD_releases.xml.gz")
    ap.add_argument("--out", help="data file path (default: %(default)s)",
                    default=str(discogs_local.default_data_path()))
    ap.add_argument("--date", help="the dump's date, YYYY-MM-DD (default: from the file name)")
    ap.add_argument("--force", action="store_true",
                    help="rebuild even when the data already comes from this dump")
    ap.add_argument("--no-checksum", action="store_true", help="skip the CHECKSUM.txt check")
    ap.add_argument("--workers", type=int, help="processes parsing the XML (default: up to 8)")
    ap.add_argument("--decompressor", default="auto", help="auto (gzip when installed), python, or a program")
    a = ap.parse_args(argv)
    dump = os.path.expanduser(a.dump)
    if not os.path.isfile(dump):
        print(f"no such file: {dump}", file=sys.stderr)
        return 2
    if not a.force and _built_from(a.out) == os.path.basename(dump):
        print(f"{a.out} already comes from {os.path.basename(dump)} (--force rebuilds it)")
        return 0
    if not a.no_checksum:
        t = time.time()
        bad = discogs_local.check_checksum(__import__("pathlib").Path(dump))
        if bad:
            print(bad, file=sys.stderr)
            return 1
        print(f"checksum checked ({time.time() - t:.0f} s)")
    got = discogs_local.build(dump, a.out, progress=lambda s: print(s, flush=True), decompressor=a.decompressor,
                              date=a.date, workers=a.workers)
    print(f"{got['releases']:,} releases in {got['seconds'] / 60:.1f} min; "
          f"{got['bytes'] / 1e9:.2f} GB at {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
