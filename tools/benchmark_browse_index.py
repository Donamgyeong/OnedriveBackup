"""Local metadata-only benchmark. No Graph calls or backup content writes."""
import argparse
import json
import sqlite3
import tempfile
import time
from pathlib import Path

from onedrive_backup.db import SCHEMA


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=400000)
    parser.add_argument("--queries", type=int, default=32)
    parser.add_argument("--directory", required=True)
    args = parser.parse_args()
    if args.files < 4 or args.queries < 1:
        parser.error("--files must be >=4 and --queries must be positive")
    Path(args.directory).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.directory) as folder:
        conn = sqlite3.connect(str(Path(folder) / "browse-benchmark.sqlite"))
        try:
            conn.executescript(SCHEMA)
            conn.execute("DROP INDEX browse_pending")
            with conn:
                conn.executemany("INSERT INTO browse_files(drive_id,item_id,relative_path) VALUES ('d',?,?)",
                                 ((str(i), "browse/user/folder/file-" + str(i)) for i in range(args.files)))
                conn.execute("UPDATE browse_files SET pending='{}' WHERE item_id IN ('0','1','2','3')")
            query = "SELECT * FROM browse_files WHERE pending IS NOT NULL"
            def measure():
                started = time.perf_counter()
                for _ in range(args.queries):
                    assert len(conn.execute(query).fetchall()) == 4
                return time.perf_counter() - started
            before = measure()
            conn.execute("CREATE INDEX browse_pending ON browse_files(drive_id,item_id) WHERE pending IS NOT NULL")
            after = measure()
            print(json.dumps({"files": args.files, "pending": 4, "queries": args.queries,
                              "scan_seconds": round(before, 6), "indexed_seconds": round(after, 6),
                              "plan": list(conn.execute("EXPLAIN QUERY PLAN " + query))}, indent=2))
        finally:
            conn.close()


if __name__ == "__main__":
    main()
