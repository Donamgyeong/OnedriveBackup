import json
import sqlite3
import unittest
from unittest.mock import patch

import test_backup as fixtures
import test_browse_parallel as parallel
from onedrive_backup.browse import BrowsePublisher
from onedrive_backup.db import encode


class BrowseScalingTest(unittest.TestCase):
    setUp = fixtures.BackupTest.setUp
    seed = parallel.BrowseParallelTest.seed

    def test_pending_index_is_used_for_sparse_recovery_records(self):
        plan = self.db.all("EXPLAIN QUERY PLAN SELECT * FROM browse_files WHERE pending IS NOT NULL")
        self.assertTrue(any("browse_pending" in row["detail"] for row in plan))

    def test_pending_intents_are_committed_before_workers_copy(self):
        self.seed()
        publisher = BrowsePublisher(self.cfg, self.db, self.storage)
        original = publisher._copy_pending

        def copy(entry, source):
            reader = sqlite3.connect(self.cfg.sqlite_path)
            try:
                pending = reader.execute("SELECT pending FROM browse_files WHERE drive_id=? AND item_id=?",
                                         (entry["drive_id"], entry["item_id"])).fetchone()[0]
                self.assertEqual(json.loads(pending), json.loads(entry["pending"]))
            finally:
                reader.close()
            return original(entry, source)

        with patch.object(publisher, "_copy_pending", side_effect=copy):
            self.assertEqual(publisher.sync()["failed"], 0)

    def test_completion_and_queue_delete_use_fewer_durable_transactions(self):
        self.seed()
        statements = []
        self.db.conn.set_trace_callback(statements.append)
        try:
            self.assertEqual(BrowsePublisher(self.cfg, self.db, self.storage).sync()["failed"], 0)
        finally:
            self.db.conn.set_trace_callback(None)
        # Three files used to need 9 commits. One pending group plus at most
        # three independently completed groups now needs at most 4 commits.
        self.assertLessEqual(sum(sql == "COMMIT" for sql in statements), 4)

    def test_parent_metadata_cache_survives_batch_boundary(self):
        self.seed()
        source = self.db.one("SELECT * FROM objects LIMIT 1")
        with self.db.transaction() as conn:
            for index in range(3, 260):
                item_id = "extra" + str(index)
                item = {**fixtures.file_item(name=item_id + ".txt"), "id": item_id}
                object_id = "extra-object-" + str(index)
                conn.execute("INSERT INTO objects VALUES (?,?,?,?,?,?,?,?,?)",
                             (object_id, "drive1", item_id, source["relative_path"], source["sha256"],
                              source["size"], encode(item), source["created"], source["verification"]))
                conn.execute("INSERT INTO items(drive_id,item_id,payload,object_id) VALUES (?,?,?,?)",
                             ("drive1", item_id, encode(item), object_id))
                conn.execute("INSERT INTO browse_jobs VALUES (?,?)", ("drive1", item_id))
        publisher = BrowsePublisher(self.cfg, self.db, self.storage)
        original = self.db.one
        queries = []

        def one(sql, args=()):
            if "SELECT payload FROM items" in sql:
                queries.append(args)
            return original(sql, args)

        with patch.object(self.db, "one", side_effect=one):
            self.assertEqual(publisher.sync()["failed"], 0)
        self.assertEqual(queries.count(("drive1", "root1")), 1)

    def test_reused_publisher_refreshes_metadata_for_next_sync(self):
        self.seed()
        folder = {"id": "parent", "name": "Before", "folder": {}, "parentReference": {"id": "root1"}}
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO items(drive_id,item_id,payload) VALUES ('drive1','parent',?)", (encode(folder),))
            item = {**fixtures.file_item(name="parallel0.txt"), "id": "parallel0", "parentReference": {"id": "parent"}}
            conn.execute("UPDATE items SET payload=? WHERE drive_id='drive1' AND item_id='parallel0'", (encode(item),))
        publisher = BrowsePublisher(self.cfg, self.db, self.storage)
        self.assertEqual(publisher.sync()["failed"], 0)
        folder["name"] = "After"
        with self.db.transaction() as conn:
            conn.execute("UPDATE items SET payload=? WHERE drive_id='drive1' AND item_id='parent'", (encode(folder),))
            conn.execute("INSERT INTO browse_jobs VALUES ('drive1','parallel0')")
        self.assertEqual(publisher.sync()["failed"], 0)
        self.assertIn("After__", self.db.one("SELECT relative_path FROM browse_files WHERE item_id='parallel0'")[0])

    def test_crash_before_completion_commit_resumes_without_recopy(self):
        self.seed()
        publisher = BrowsePublisher(self.cfg, self.db, self.storage)
        with patch.object(publisher, "_commit_pending_on", side_effect=RuntimeError("simulated crash")):
            with self.assertRaises(RuntimeError):
                publisher.sync()
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_files WHERE pending IS NOT NULL")[0], 3)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_jobs")[0], 3)
        with patch("onedrive_backup.browse.shutil.copyfileobj", side_effect=AssertionError("unexpected recopy")):
            self.assertEqual(BrowsePublisher(self.cfg, self.db, self.storage).sync()["failed"], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM browse_jobs")[0], 0)

    def test_directory_cache_avoids_repeated_mkdir_and_recovers_missing_parent(self):
        self.seed()
        publisher = BrowsePublisher(self.cfg, self.db, self.storage)
        from pathlib import Path
        original = Path.mkdir
        calls = []

        def mkdir(path, *args, **kwargs):
            calls.append(str(path))
            return original(path, *args, **kwargs)

        with patch.object(Path, "mkdir", mkdir):
            self.assertEqual(publisher.sync()["failed"], 0)
        parent = self.storage.path(self.db.one("SELECT relative_path FROM browse_files LIMIT 1")[0]).parent
        self.assertEqual(calls.count(str(parent)), 1)
        relative = "browse/deleted-during-publish/temp.partial"
        temporary = publisher.path(relative)
        publisher._prepared_directories.add(temporary.parent)
        with publisher._open_temporary(temporary, temporary.parent, relative) as handle:
            handle.write(b"test")
        self.assertEqual(temporary.read_bytes(), b"test")
