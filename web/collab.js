// Editatron 2000 — collab protocol client.
//
// Speaks the room protocol of collab.py over a WebSocket and keeps the
// editor's textarea in sync with the server document:
//
//   welcome -> {type:"welcome", session}                    our session id
//   load    -> {type:"load", file, rev, text, canUndo, canRedo}
//   change  -> {type:"change", file, base, rev, origin, seq, hunks, …}
//   undo/redo (client→server) are applied server-side and broadcast as changes
//
// Invariant while connected:
//   ackedText == server document at revision `this.rev`
//   textarea  == ackedText + any local typing not yet confirmed
// Typing raises onUserEdit(before, after); collab sends one hunk (the
// prefix/suffix-trimmed diff) based at `this.rev` and waits for its echo.
// While a change is in flight, further typing accumulates in the textarea;
// the echo handler diffs the server-confirmed text against the textarea and
// sends the next burst. Remote changes apply through editor.applyRemote,
// which preserves the caret; a mismatching mirror falls back to a full load.

(() => {
  "use strict";

  function wsUrl() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}/ws`;
  }

  class CollabClient {
    constructor(editor) {
      this.editor = editor;
      this.file = null;
      this.openFiles = new Set();
      this.session = null;
      this.rev = -1;          // last server revision we have mirrored
      this.seq = 0;
      this.awaiting = false;  // a change of ours is in flight
      this.ackedText = null;  // server doc at this.rev
      this.pendingAfter = null; // textarea content when our in-flight change was sent
      this.reconnectDelay = 500;

      this.editor.setUndoHandlers({
        undo: () => this.file && this.send({ type: "undo", file: this.file }),
        redo: () => this.file && this.send({ type: "redo", file: this.file }),
      });
      this.editor.onUserEdit((before, after) => this.onUserEdit(before, after));

      this.connect();
    }

    openFile(file) {
      if (typeof file !== "string" || !file) return;
      this.file = file;
      this.openFiles.add(file);
      this.rev = -1;
      this.awaiting = false;
      this.ackedText = null;
      this.pendingAfter = null;
      this.editor.setValue("");
      document.getElementById("status").textContent = `Loading ${file}…`;
      this.send({ type: "load", file });
      window.dispatchEvent(new CustomEvent("file-opened", { detail: file }));
    }

    connect() {
      this.ws = new WebSocket(wsUrl());
      this.ws.onopen = () => {
        this.reconnectDelay = 500;
        // welcome determines the session; project_files chooses the first file.
      };
      this.ws.onmessage = (e) => this.receive(e.data);
      this.ws.onclose = () => {
        this.session = null;
        this.rev = -1;
        this.awaiting = false;
        this.editor.syncHistoryButtons(false, false);
        document.getElementById("status").textContent = "Disconnected — reconnecting…";
        setTimeout(() => this.connect(), this.reconnectDelay);
        this.reconnectDelay = Math.min(this.reconnectDelay * 2, 5000);
      };
    }

    send(message) {
      if (this.ws && this.ws.readyState === WebSocket.OPEN) {
        this.ws.send(JSON.stringify(message));
      }
    }

    receive(raw) {
      let message;
      try {
        message = JSON.parse(raw);
      } catch {
        return;
      }
      switch (message.type) {
        case "welcome":
          this.session = message.session;
          this.send({ type: "watch" });
          if (this.file) this.send({ type: "load", file: this.file });
          break;
        case "load": this.onLoad(message); break;
        case "change": this.onChange(message); break;
        case "noop": this.syncButtons(message); break;
        case "project_files":
          window.dispatchEvent(new CustomEvent("project-files", { detail: message.files }));
          if (!this.file && message.files.length) this.openFile(message.files[0]);
          break;
        case "file_added":
        case "file_removed":
        case "file_changed":
        case "file_renamed":
        case "project_changed":
          if (message.type === "file_renamed" && this.file &&
              (this.file === message.old_file || this.file.startsWith(`${message.old_file}/`))) {
            this.file = message.file + this.file.slice(message.old_file.length);
            this.openFiles.delete(message.old_file);
            this.openFiles.add(this.file);
            document.getElementById("status").textContent = this.file;
          }
          if (message.type === "file_removed" && message.file === this.file) {
            this.file = null;
            this.rev = -1;
            this.ackedText = null;
            this.awaiting = false;
            this.editor.setValue("");
          }
          window.dispatchEvent(new CustomEvent("project-event", { detail: message }));
          if (message.type === "file_changed" && message.file === this.file) {
            this.send({ type: "load", file: this.file });
          }
          break;
        case "error": console.error("[collab]", message.error); break;
      }
    }

    onLoad(message) {
      if (message.file !== this.file) return;
      const rebase = message.rebase === true;
      const localText = rebase ? this.editor.getValue() : null;
      this.rev = message.rev;
      this.ackedText = message.text;
      this.awaiting = false;
      this.pendingAfter = null;
      this.editor.setValue(message.text);
      if (rebase && localText !== null && localText !== message.text) {
        const hunks = diff(message.text, localText);
        if (hunks.length) {
          const seq = ++this.seq;
          this.awaiting = true;
          this.pendingAfter = localText;
          this.send({ type: "change", file: this.file, base: this.rev, seq, hunks });
        }
      }
      this.syncButtons(message);
      document.getElementById("status").textContent = `${this.file} · revision ${this.rev}`;
    }

    onUserEdit(before, after) {
      if (this.rev < 0 || this.ackedText === null) return;
      if (this.awaiting) return;      // echo handler will send the next burst
      // No change in flight: the mirror was exactly ackedText before this burst.
      const hunks = diff(this.ackedText, after);
      if (!hunks.length) return;
      const seq = ++this.seq;
      this.awaiting = true;
      this.pendingAfter = after;
      this.send({ type: "change", file: this.file, base: this.rev, seq, hunks });
    }

    onChange(message) {
      if (message.file !== this.file) return;

      if (this.awaiting && message.origin === this.session && message.seq === this.seq) {
        // Apply the echo's hunks to the known server text. Remote edits that
        // arrived while this change was in flight are already reflected in
        // this.ackedText, so pendingAfter alone is not authoritative.
        const ackedAfter = applyHunks(this.ackedText, message.hunks);
        if (ackedAfter === null) {
          this.send({ type: "load", file: this.file });
          return;
        }
        this.rev = message.rev;
        this.ackedText = ackedAfter;
        this.pendingAfter = null;
        this.awaiting = false;

        const mirror = this.editor.getValue();
        if (mirror === this.ackedText) return;
        const hunks = diff(this.ackedText, mirror);
        if (!hunks.length) return;
        const seq = ++this.seq;
        this.awaiting = true;
        this.pendingAfter = mirror;
        this.send({ type: "change", file: this.file, base: this.rev, seq, hunks });
        return;
      }

      // Remote change (another user, or an undo/redo echo): apply to mirror.
      const ackedAfter = applyHunks(this.ackedText, message.hunks);
      const ok = this.editor.applyRemote(message.hunks);
      this.rev = message.rev;
      if (!ok || ackedAfter === null) {
        // Mirror diverged from what the server expects — full resync.
        this.send({ type: "load", file: this.file });
      } else {
        this.ackedText = ackedAfter;
      }
      this.syncButtons(message);
    }

    syncButtons(message) {
      if (message && typeof message.canUndo === "boolean") {
        this.editor.syncHistoryButtons(message.canUndo, message.canRedo === true);
      }
    }
  }

  function applyHunks(text, hunks) {
    if (!Array.isArray(hunks)) return null;
    let result = text;
    for (const hunk of [...hunks].sort((a, b) => b.start - a.start)) {
      if (!hunk || !Number.isInteger(hunk.start) || hunk.start < 0) return null;
      const removed = hunk.removed ?? "";
      const inserted = hunk.inserted ?? "";
      if (result.slice(hunk.start, hunk.start + removed.length) !== removed) return null;
      result =
        result.slice(0, hunk.start) +
        inserted +
        result.slice(hunk.start + removed.length);
    }
    return result;
  }

  /* ---------- hunk diff (one hunk: shared prefix/suffix trimmed) --------- */

  function diff(before, after) {
    let start = 0;
    while (start < before.length && start < after.length && before[start] === after[start]) start++;
    let endB = before.length;
    let endA = after.length;
    while (endB > start && endA > start && before[endB - 1] === after[endA - 1]) {
      endB--;
      endA--;
    }
    if (start === endB && start === endA) return [];
    return [{ start, removed: before.slice(start, endB), inserted: after.slice(start, endA) }];
  }

  window.CollabClient = CollabClient;

  // Boot once the editor exists (scripts are loaded after editor.js).
  if (window.editor) window.collab = new CollabClient(window.editor);
})();
