import json
import os
import threading
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import test_backup as fixtures
from onedrive_backup.browse import BrowsePublisher
from onedrive_backup.config import Config, ConfigError
from onedrive_backup.db import encode
from onedrive_backup.cli import execute, parser
from onedrive_backup.compat import is_path_within
from onedrive_backup.storage import StorageError


class BrowseParallelTest(unittest.TestCase):
    setUp = fixtures.BackupTest.setUp

    def seed(self):
        self.graph.responses.append({"value": [fixtures.ROOT, fixtures.file_item()], "@odata.deltaLink": "delta"})
        self.engine.scan("drive1")
        self.engine.process_jobs()
        BrowsePublisher(self.cfg, self.db, self.storage).sync()
        source = self.db.one("SELECT * FROM objects")
        with self.db.transaction() as conn:
            for index in range(3):
                item_id = "parallel" + str(index)
                item = {**fixtures.file_item(name=item_id + ".txt"), "id": item_id}
                object_id = "parallel-object-" + str(index)
                conn.execute("INSERT INTO objects VALUES (?,?,?,?,?,?,?,?,?)",
                             (object_id, "drive1", item_id, source["relative_path"], source["sha256"],
                              source["size"], encode(item), source["created"], source["verification"]))
                conn.execute("INSERT INTO items(drive_id,item_id,payload,object_id) VALUES (?,?,?,?)",
                             ("drive1", item_id, encode(item), object_id))
                conn.execute("INSERT INTO browse_jobs VALUES (?,?)", ("drive1", item_id))

    def test_parallel_copy_refills_slots_and_keeps_sqlite_on_coordinator(self):
        self.seed()
        publisher = BrowsePublisher(replace(self.cfg, browse_concurrency=2), self.db, self.storage)
        original = publisher._copy_pending
        lock, third = threading.Lock(), threading.Event()
        active = maximum = 0
        main_thread = threading.get_ident()
        original_one = self.db.one

        def copy(entry, source):
            nonlocal active, maximum
            self.assertNotEqual(threading.get_ident(), main_thread)
            with lock:
                active += 1
                maximum = max(maximum, active)
            try:
                if entry["item_id"] == "parallel0":
                    self.assertTrue(third.wait(5), "slow first copy blocked later jobs")
                if entry["item_id"] == "parallel2":
                    third.set()
                return original(entry, source)
            finally:
                with lock:
                    active -= 1

        def one(*args):
            self.assertEqual(threading.get_ident(), main_thread)
            return original_one(*args)

        with patch.object(publisher, "_copy_pending", side_effect=copy), patch.object(self.db, "one", side_effect=one):
            result = publisher.sync()
        self.assertEqual(maximum, 2)
        self.assertEqual(result["published"], 3)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_jobs")[0], 0)
        for entry in self.db.all("SELECT relative_path FROM browse_files"):
            self.assertEqual(self.storage.path(entry["relative_path"]).read_bytes(), b"hello")

    def test_browse_concurrency_validation(self):
        path = Path(self.temp.name) / "config.json"
        for invalid in (0, 17, True):
            values = asdict(self.cfg)
            values["browse_concurrency"] = invalid
            path.write_text(json.dumps(values), encoding="utf-8")
            with self.assertRaises(ConfigError):
                Config.load(path)

    def test_new_copies_do_not_reread_destination_for_hashing(self):
        self.seed()
        with patch("onedrive_backup.browse.digest", side_effect=AssertionError("unexpected destination rehash")):
            result = BrowsePublisher(self.cfg, self.db, self.storage).sync()
        self.assertEqual(result["published"], 3)
        self.assertEqual(result["failed"], 0)

    def test_truncated_write_is_rejected_before_publishing(self):
        self.seed()

        def truncate(src, dst, chunk):
            # Consume the whole source (and hash it), but simulate a short write.
            src.read()
            dst.write(b"he")

        with patch("onedrive_backup.browse.shutil.copyfileobj", side_effect=truncate):
            result = BrowsePublisher(self.cfg, self.db, self.storage).sync()
        self.assertEqual(result["published"], 0)
        self.assertEqual(result["failed"], 3)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_jobs")[0], 3)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_files WHERE error='browse_copy_size_mismatch'")[0], 3)
        for entry in self.db.all("SELECT pending FROM browse_files WHERE pending IS NOT NULL"):
            self.assertFalse(self.storage.path(json.loads(entry["pending"])["path"]).exists())

    def test_source_corruption_is_still_detected_during_copy(self):
        self.seed()
        source = self.db.one("SELECT relative_path FROM objects LIMIT 1")[0]
        self.storage.path(source).write_bytes(b"HELLO")
        result = BrowsePublisher(self.cfg, self.db, self.storage).sync()
        self.assertEqual(result["published"], 0)
        self.assertEqual(result["failed"], 3)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_files WHERE error='browse_copy_checksum_mismatch'")[0], 3)

    def test_browse_only_alias_skips_all_graph_and_backup_stages(self):
        self.seed()
        with self.db.transaction():
            self.db.queue("drive1", "not-downloaded-yet")
        for argv in (["--browse-only"], ["run", "--browse-only"], ["--browse-only", "run"], ["browse"]):
            with self.subTest(argv=argv):
                args = parser().parse_args(argv)
                self.assertEqual(args.command, "browse")
                with patch("onedrive_backup.cli.GraphClient", side_effect=AssertionError("Graph must not initialize")), \
                        patch("onedrive_backup.cli.Engine", side_effect=AssertionError("Engine must not initialize")), \
                        patch("builtins.print"):
                    self.assertEqual(execute(args, self.cfg, self.db, self.storage), 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_jobs")[0], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM jobs")[0], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM runs")[0], 0)

    def test_browse_only_rejects_conflicting_command(self):
        for argv in (["--browse-only", "serve"], ["--browse-only", "prune"], []):
            with self.subTest(argv=argv), patch("sys.stderr"):
                with self.assertRaises(SystemExit) as error:
                    parser().parse_args(argv)
                self.assertEqual(error.exception.code, 2)

    @unittest.skipUnless(os.name == "nt", "Windows path namespace regression")
    def test_extended_windows_paths_preserve_containment_boundaries(self):
        self.assertTrue(is_path_within(r"\\?\C:\backup\child\file", r"C:\backup"))
        self.assertTrue(is_path_within(r"\\?\UNC\server\share\backup\file", r"\\server\share\backup"))
        self.assertFalse(is_path_within(r"\\?\C:\backup-other\file", r"C:\backup"))
        self.assertFalse(is_path_within(r"\\?\GLOBALROOT\Device\file", r"C:\backup"))
        with patch("pathlib.Path.resolve", return_value=Path("\\\\?\\" + str(self.storage.root))):
            with self.assertRaises(StorageError):
                self.storage.path(".")
