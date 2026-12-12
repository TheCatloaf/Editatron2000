"""Tests for project file operations."""

import tempfile
import unittest
from pathlib import Path

from app import Server


class FakeConnection:
    def __init__(self, file):
        self.current_file = file


class ProjectOperationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server = Server(self.root, watch=False)

    def test_create_file_and_folder(self):
        self.server.mutate_project("create_folder", "src")
        self.server.mutate_project("create_file", "src/Main.java")

        self.assertEqual(self.server.list_project_directories(), ["src"])
        self.assertEqual(self.server.list_project_files(), ["src/Main.java"])
        self.assertEqual((self.root / "src/Main.java").read_text(), "")

    def test_rename_file_and_folder(self):
        (self.root / "src").mkdir()
        (self.root / "src/Main.java").write_text("class Main {}")

        self.server.mutate_project("rename", "src/Main.java", "src/App.java")
        self.server.mutate_project("rename", "src", "source")

        self.assertEqual(self.server.list_project_files(), ["source/App.java"])
        self.assertEqual((self.root / "source/App.java").read_text(), "class Main {}")

    def test_delete_folder_removes_contents(self):
        (self.root / "src").mkdir()
        (self.root / "src/Main.java").write_text("class Main {}")
        (self.root / "src/empty").mkdir()

        self.server.mutate_project("delete", "src")

        self.assertFalse((self.root / "src").exists())
        self.assertEqual(self.server.list_project_files(), [])

    def test_rejects_invalid_paths_and_overwrites(self):
        with self.assertRaises(ValueError):
            self.server.mutate_project("create_file", "../outside")
        (self.root / "existing").write_text("")
        with self.assertRaises(FileExistsError):
            self.server.mutate_project("create_file", "existing")

    def test_rename_keeps_active_room_attached(self):
        (self.root / "Main.java").write_text("class Main {}")
        room = self.server.room("Main.java")
        connection = FakeConnection("Main.java")
        room.members.add(connection)

        self.server.mutate_project("rename", "Main.java", "App.java")

        self.assertIs(self.server.room("App.java"), room)
        self.assertEqual(connection.current_file, "App.java")
        self.assertEqual(room.path, self.root / "App.java")

    def test_delete_detaches_active_room(self):
        (self.root / "Main.java").write_text("class Main {}")
        room = self.server.room("Main.java")
        connection = FakeConnection("Main.java")
        room.members.add(connection)

        self.server.mutate_project("delete", "Main.java")

        self.assertIsNone(self.server.room("Main.java"))
        self.assertIsNone(connection.current_file)
        self.assertEqual(room.members, set())

    def test_server_save_is_not_reported_as_external_change(self):
        (self.root / "Main.java").write_text("hello")
        room = self.server.room("Main.java")
        room.doc = "hello world"
        (self.root / "Main.java").write_text(room.doc)

        self.assertFalse(self.server.refresh_external_file("Main.java"))

    def test_external_edit_refreshes_room(self):
        (self.root / "Main.java").write_text("before")
        room = self.server.room("Main.java")
        old_rev = room.rev
        (self.root / "Main.java").write_text("after")

        self.assertTrue(self.server.refresh_external_file("Main.java"))
        self.assertEqual(room.doc, "after")
        self.assertEqual(room.initial, "after")
        self.assertEqual(room.rev, old_rev + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
