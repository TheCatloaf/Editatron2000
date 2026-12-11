"""Unit tests for collab (Room, diff_hunks, apply_hunks, undo/redo)."""

import shutil
import tempfile
import time
import unittest
from pathlib import Path

import collab
from collab import Room, ResyncNeeded, diff_hunks, apply_hunks


class TempRoom(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def room(self, initial=""):
        path = self.tmp / "doc"
        path.write_text(initial)
        return Room("doc", path)


class DiffHunksTest(TempRoom):
    def test_insert(self):
        self.assertEqual(diff_hunks("hello", "hexllo"), [{"start": 2, "removed": "", "inserted": "x"}])

    def test_delete(self):
        self.assertEqual(diff_hunks("hello", "hlo"), [{"start": 1, "removed": "el", "inserted": ""}])

    def test_replace(self):
        # Replace hunks shrink to their minimal core (shared chars trimmed).
        self.assertEqual(diff_hunks("hello", "heilo"), [{"start": 2, "removed": "l", "inserted": "i"}])

    def test_no_change(self):
        self.assertEqual(diff_hunks("same", "same"), [])

    def test_hunks_apply_round_trip(self):
        before = "line one\nline two\nline three"
        after = "line ONE\nline two edited\nline three"
        hunks = diff_hunks(before, after)
        self.assertEqual(apply_hunks(before, hunks), after)


class ApplyHunksTest(TempRoom):
    def test_reverse_order_apply_is_position_correct(self):
        doc = "abcdef"
        hunks = [
            {"start": 0, "removed": "ab", "inserted": "AB"},
            {"start": 4, "removed": "ef", "inserted": "EF"},
        ]
        self.assertEqual(apply_hunks(doc, hunks), "ABcdEF")

    def test_mismatch_raises(self):
        with self.assertRaises(ResyncNeeded):
            apply_hunks("abcdef", [{"start": 0, "removed": "zz", "inserted": "y"}])

    def test_out_of_bounds_raises(self):
        with self.assertRaises(ResyncNeeded):
            apply_hunks("abc", [{"start": 5, "removed": "x", "inserted": "y"}])

    def test_partial_application_never_happens(self):
        # A bad second hunk must not let the first hunk through.
        with self.assertRaises(ResyncNeeded):
            apply_hunks("abcdef", [
                {"start": 0, "removed": "a", "inserted": "A"},
                {"start": 2, "removed": "zz", "inserted": "B"},
            ])


class RoomTest(TempRoom):
    def test_apply_bumps_revision(self):
        room = self.room("hello")
        entry = room.apply("c1", 1, [{"start": 5, "removed": "", "inserted": " world"}], seen=0)
        self.assertEqual(room.doc, "hello world")
        self.assertEqual(entry["rev"], 1)
        self.assertEqual(room.rev, 1)

    def test_invalid_change_leaves_state_untouched(self):
        room = self.room("hello")
        with self.assertRaises(ResyncNeeded):
            room.apply("c1", 1, [{"start": 3, "removed": "zz", "inserted": "x"}], seen=0)
        self.assertEqual((room.doc, room.rev), ("hello", 0))
        self.assertEqual(room.history, [])

    def test_history_truncation(self):
        room = self.room("")
        old_limit = collab.MAX_HISTORY
        collab.MAX_HISTORY = 5
        try:
            for i in range(10):
                room.apply("c1", i, [{"start": 0, "removed": "", "inserted": "x"}], seen=0)
            self.assertEqual(len(room.history), 5)
            self.assertEqual(room.rev, 10)  # rev numbering is monotonic
        finally:
            collab.MAX_HISTORY = old_limit

    def test_persistence_to_file(self):
        room = self.room("hello")
        room.apply("c1", 1, [{"start": 0, "removed": "h", "inserted": "H"}], seen=0)
        self.assertEqual(self.tmp.joinpath("doc").read_text(), "Hello")


class UndoRunTest(TempRoom):
    def make_room_with_runs(self):
        room = self.room("")
        room.apply("c1", 1, [{"start": 0, "removed": "", "inserted": "a"}], seen=0)
        room.apply("c1", 2, [{"start": 1, "removed": "", "inserted": "b"}], seen=100)  # same run
        room.apply("c1", 3, [{"start": 2, "removed": "", "inserted": "c"}], seen=10_000)  # new run
        return room

    def test_run_grouping_by_gap(self):
        room = self.make_room_with_runs()
        self.assertEqual(len(room.undo_runs), 2)
        self.assertEqual(room.undo_runs[0].end_doc, "ab")
        self.assertEqual(room.undo_runs[1].end_doc, "abc")

    def test_two_authors_two_runs(self):
        room = self.room("")
        room.apply("c1", 1, [{"start": 0, "removed": "", "inserted": "a"}], seen=0)
        room.apply("c2", 1, [{"start": 1, "removed": "", "inserted": "b"}], seen=1)
        self.assertEqual(len(room.undo_runs), 2)

    def test_undo_reverts_last_run(self):
        room = self.make_room_with_runs()
        room.undo(seen=20_000)
        self.assertEqual(room.doc, "ab")   # second run ("c") gone
        self.assertEqual(len(room.redo_runs), 1)

    def test_undo_then_redo_restores(self):
        room = self.make_room_with_runs()
        room.undo(seen=20_000)
        room.redo(seen=21_000)
        self.assertEqual(room.doc, "abc")

    def test_interleaved_edit_clears_redo(self):
        room = self.room("")
        room.apply("c1", 1, [{"start": 0, "removed": "", "inserted": "a"}], seen=0)
        room.undo(seen=1)
        room.apply("c2", 1, [{"start": 0, "removed": "", "inserted": "z"}], seen=2)
        self.assertEqual(room.redo_runs, [])

    def test_undo_does_not_join_runs(self):
        # A server-generated undo must not extend the author's typing run.
        room = self.room("")
        room.apply("c1", 1, [{"start": 0, "removed": "", "inserted": "a"}], seen=0)
        room.undo(seen=10_000)
        self.assertEqual(len(room.undo_runs), 0)   # only run was reverted
        room.apply("c1", 2, [{"start": 0, "removed": "", "inserted": "b"}], seen=10_001)
        self.assertEqual(len(room.undo_runs), 1)   # fresh run, undo stayed out

    def test_undo_with_empty_diff_returns_none(self):
        room = self.room("")
        self.assertIsNone(room.undo(seen=0))
        self.assertIsNone(room.redo(seen=0))

    def test_run_across_many_entries_undo_reverts_whole_run(self):
        room = self.room("")
        for i in range(20):
            room.apply("c1", i, [{"start": i, "removed": "", "inserted": "x"}], seen=i * 100)
        self.assertEqual(len(room.undo_runs), 1)
        room.undo(seen=9999)
        self.assertEqual(room.doc, "")


class UndoAcrossRunsTest(TempRoom):
    def test_undo_twice_walks_back_history(self):
        room = self.room("")
        room.apply("c1", 1, [{"start": 0, "removed": "", "inserted": "one"}], seen=0)
        room.apply("c2", 1, [{"start": 3, "removed": "", "inserted": " two"}], seen=1)
        room.undo(seen=10_000)
        self.assertEqual(room.doc, "one")
        room.undo(seen=10_001)
        self.assertEqual(room.doc, "")

    def test_undo_run_then_edit_then_undo_old_run(self):
        room = self.room("")
        room.apply("c1", 1, [{"start": 0, "removed": "", "inserted": "one"}], seen=0)
        room.apply("c2", 1, [{"start": 3, "removed": "", "inserted": " two"}], seen=1)
        room.undo(seen=10_000)          # reverts " two"
        room.apply("c1", 2, [{"start": 3, "removed": "", "inserted": "!"}], seen=20_000)
        self.assertEqual(room.doc, "one!")
        room.undo(seen=21_000)          # reverts the "!" edit only
        self.assertEqual(room.doc, "one")
        room.redo(seen=22_000)          # restores "!"
        self.assertEqual(room.doc, "one!")


if __name__ == "__main__":
    unittest.main(verbosity=2)
