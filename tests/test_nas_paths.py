import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path, PurePosixPath
from unittest.mock import patch

import test_backup as fixtures
from onedrive_backup.browse import BrowsePublisher, safe_name
from onedrive_backup.config import Config, ConfigError


class NasPathTest(unittest.TestCase):
    setUp = fixtures.BackupTest.setUp

    def seed(self):
        self.graph.responses.append({"value": [fixtures.ROOT, fixtures.file_item()], "@odata.deltaLink": "delta"})
        self.engine.scan("drive1")
        self.engine.process_jobs()

    def row(self):
        return dict(self.db.one("""SELECT o.*,i.payload AS source_payload,i.deleted FROM objects o
            JOIN items i ON i.object_id=o.object_id"""))

    def test_nas_keeps_hierarchy_beyond_windows_limit(self):
        self.seed()
        parent = "root1"
        folders = []
        for i in range(8):
            folder = {"id": "folder" + str(i), "name": "긴폴더" * 6,
                      "folder": {}, "parentReference": {"id": parent}}
            folders.append(folder)
            parent = folder["id"]
        self.graph.responses.append({"value": folders + [{**fixtures.file_item(), "parentReference": {"id": parent}}],
                                     "@odata.deltaLink": "delta2"})
        self.engine.scan("drive1")
        path = BrowsePublisher(self.cfg, self.db, self.storage).destination(self.row())
        self.assertNotIn("_long_paths", path)
        self.assertGreater(len(str(self.storage.root / path)), 240)
        self.assertLess(len(str(self.storage.root / path).encode("utf-8")), 4095)

    def test_utf8_names_extensions_and_collision_fit_component_limit(self):
        self.seed()
        row = self.row()
        row["source_payload"] = json.dumps(fixtures.file_item(name="한" * 100 + ".docx"))
        cfg = replace(self.cfg, browse_name_max_bytes=143, browse_path_max_bytes=2047)
        publisher = BrowsePublisher(cfg, self.db, self.storage)
        relative = publisher.destination(row)
        self.assertTrue(PurePosixPath(relative).name.endswith(".docx"))
        self.assertTrue(all(len(part.encode("utf-8")) <= 143 for part in PurePosixPath(relative).parts))
        collided = publisher.allocate(relative, row, {relative.casefold(): ("other", "other")})
        self.assertNotEqual(collided, relative)
        self.assertLessEqual(len(PurePosixPath(collided).name.encode("utf-8")), 143)
        self.assertTrue(PurePosixPath(collided).name.endswith(".docx"))
        self.assertEqual(safe_name("한" * 100 + ".txt", "id", limit=None, max_bytes=255).encode("utf-8").decode("utf-8")[-4:], ".txt")

    def test_legacy_flattened_copy_is_republished_without_redownload(self):
        self.seed()
        old = "browse/_long_paths/u/d/i/document.txt"
        legacy = BrowsePublisher(replace(self.cfg, browse_path_max_bytes=256), self.db, self.storage)
        with patch.object(legacy, "destination", return_value=old):
            self.assertEqual(legacy.sync()["published"], 1)
        destination = "browse/restored/document.txt"
        publisher = BrowsePublisher(self.cfg, self.db, self.storage)
        with patch.object(publisher, "destination", return_value=destination):
            self.assertEqual(publisher.sync()["published"], 1)
        self.assertEqual(self.storage.path(destination).read_bytes(), b"hello")
        self.assertFalse(self.storage.path(old).exists())
        self.assertEqual(self.graph.download_count, 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM objects")[0], 1)

    def test_path_budget_validation(self):
        path = Path(self.temp.name) / "config.json"
        for key, value in (("browse_name_max_bytes", 256), ("browse_name_max_bytes", True),
                           ("browse_path_max_bytes", 4096), ("browse_path_max_bytes", 0)):
            with self.subTest(key=key, value=value):
                data = asdict(self.cfg)
                data[key] = value
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(ConfigError):
                    Config.load(path)
