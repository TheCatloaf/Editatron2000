"""Collaborative document room: revisions, strict apply, undo/redo runs.

The server is the single authority for each shared file. Every client change
is anchored at the exact revision the client's mirror was at (`base`) and is
validated with strict context checks before it may produce the next revision.
A client that races another gets a "rebase" message and re-sends its diff
against the newer base — no server-side transform machinery, divergence
impossible by construction. Undo/redo operate on stored document snapshots
via character diffs: undo reapplies the inverse diff of the last edit run,
redo reapplies the run's own diff.
"""

import difflib
import re
import threading

MAX_HISTORY = 500   # retained change entries per room
MAX_RUNS = 100      # retained undo runs per room
RUN_SPLIT_MS = 1500  # ms of server-receive silence that starts a new run

SAFE_FILE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})*$"
)


class ResyncNeeded(Exception):
    """An edit does not apply to the current document; the client must reload."""


def diff_hunks(before, after):
    """Hunks turning `before` into `after`, sorted and disjoint.

    A hunk is {"start", "removed", "inserted"}: replace
    before[start:start+len(removed)] with inserted. Coordinates are base-text
    indices; with disjoint sorted hunks, applying in reverse order needs no
    position adjustment.
    """
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    hunks = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        start, removed, inserted = i1, before[i1:i2], after[j1:j2]
        # Shrink the hunk's context so two editors typing next to each other
        # produce minimal, independent hunks.
        while removed and inserted and removed[-1] == inserted[-1]:
            removed, inserted = removed[:-1], inserted[:-1]
        while removed and inserted and removed[0] == inserted[0]:
            start, removed, inserted = start + 1, removed[1:], inserted[1:]
        if removed or inserted:
            hunks.append({"start": start, "removed": removed, "inserted": inserted})
    return hunks


def apply_hunks(doc, hunks):
    """Apply sorted disjoint hunks to `doc`.

    Returns the new text; raises ResyncNeeded when a hunk is malformed or no
    longer matches the document, so state is never partially applied.
    """
    for raw in sorted(hunks, key=lambda h: h.get("start", 0), reverse=True):
        if not isinstance(raw, dict):
            raise ResyncNeeded("malformed hunk")
        start = raw.get("start")
        removed = str(raw.get("removed", ""))
        inserted = str(raw.get("inserted", ""))
        if not isinstance(start, int) or isinstance(start, bool) or start < 0 or start + len(removed) > len(doc):
            raise ResyncNeeded(f"edit at {start!r} out of bounds")
        if doc[start:start + len(removed)] != removed:
            raise ResyncNeeded(f"edit at {start} does not match document")
        doc = doc[:start] + inserted + doc[start + len(removed):]
    return doc


class Run:
    """A contiguous run of edits by one client — the unit of undo."""

    __slots__ = ("origin", "start_doc", "end_doc", "entries", "last_seen")

    def __init__(self, origin, start_doc, entry, seen):
        self.origin = origin
        self.start_doc = start_doc
        self.end_doc = entry["doc_after"]
        self.entries = [entry]
        self.last_seen = seen


class Room:
    """Shared state of one file: current text, revision history, undo/redo."""

    def __init__(self, name, path):
        self.name = name
        self.path = path
        self.lock = threading.Lock()
        self.members = set()   # live Connection objects currently in the room
        try:
            self.initial = path.read_text()
        except FileNotFoundError:
            self.initial = ""
        self.doc = self.initial
        self.rev = 0
        self.history = []      # entries, see Room.apply
        self.undo_runs = []
        self.redo_runs = []
        self.save()

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(self.doc)
        except OSError:
            pass  # the live document still exists in memory

    def load_doc(self):
        return {
            "type": "load",
            "file": self.name,
            "rev": self.rev,
            "text": self.doc,
            "canUndo": bool(self.undo_runs),
            "canRedo": bool(self.redo_runs),
        }

    # -- editing ----------------------------------------------------------

    def apply(self, origin, seq, hunks, seen, track=True):
        """Validate `hunks` against the current revision and apply them.

        Returns the broadcast entry dict. `seen` (ms) drives run grouping;
        `track=False` marks server-generated (undo/redo) applications, which
        never join or start an edit run. Raises ResyncNeeded — and leaves
        state untouched — when a hunk is out of bounds or mismatched.
        """
        new_doc = apply_hunks(self.doc, hunks)
        entry = {
            "base": self.rev,
            "rev": self.rev + 1,
            "origin": origin,
            "seq": seq,
            "hunks": hunks,
            "doc_after": new_doc,
            "seen": seen,
        }
        self.doc = new_doc
        self.rev += 1
        self.history.append(entry)
        if len(self.history) > MAX_HISTORY:
            self.history = self.history[-MAX_HISTORY:]
        if track:
            self._track_run(origin, entry, seen)
        self.redo_runs.clear()
        self.save()
        return entry

    def _track_run(self, origin, entry, seen):
        run = self.undo_runs[-1] if self.undo_runs else None
        if run and run.origin == origin and run.entries[-1]["rev"] == entry["base"]:
            if run.last_seen is not None and seen - run.last_seen <= RUN_SPLIT_MS:
                run.entries.append(entry)
                run.end_doc = entry["doc_after"]
                run.last_seen = seen
                return
        start_doc = self._doc_before(entry["base"])
        self.undo_runs.append(Run(origin, start_doc if start_doc is not None else "", entry, seen))
        if len(self.undo_runs) > MAX_RUNS:
            self.undo_runs = self.undo_runs[-MAX_RUNS:]

    def _doc_before(self, rev):
        """Document text at revision `rev` (0 = initial)."""
        if rev == 0:
            return self.initial
        for entry in self.history:
            if entry["rev"] == rev:
                return entry["doc_after"]
        return None

    def entry_json(self, entry):
        return {
            "type": "change",
            "file": self.name,
            "base": entry["base"],
            "rev": entry["rev"],
            "origin": entry["origin"],
            "seq": entry["seq"],
            "hunks": entry["hunks"],
            "canUndo": bool(self.undo_runs),
            "canRedo": bool(self.redo_runs),
        }

    # -- undo / redo ------------------------------------------------------

    def undo(self, seen):
        """Revert the newest edit run. Returns its broadcast entry, or None."""
        if not self.undo_runs:
            return None
        run = self.undo_runs.pop()
        hunks = diff_hunks(self.doc, run.start_doc)
        if not hunks:
            return None
        entry = self.apply(f"undo:{run.origin}", None, hunks, seen, track=False)
        self.redo_runs.append(run)
        return entry

    def redo(self, seen):
        """Reapply the most recently undone run. Returns broadcast entry, or None."""
        if not self.redo_runs:
            return None
        run = self.redo_runs.pop()
        hunks = diff_hunks(self.doc, run.end_doc)
        if not hunks:
            return None
        return self.apply(f"redo:{run.origin}", None, hunks, seen, track=False)
