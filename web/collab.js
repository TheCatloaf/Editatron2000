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

  const FILE = "test.java";   // single shared file for now — rooms scale later

  function wsUrl() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}/ws`;
  }

  class CollabClient {
    constructor(editor, file = FILE) {
      this.editor = editor;
      this.file = file;
      this.session = null;
      this.rev = -1;          // last server revision we have mirrored
      this.seq = 0;
      this.awaiting = false;  // a change of ours is in flight
      this.ackedText = null;  // server doc at this.rev
      this.pendingAfter = null; // textarea content when our in-flight change was sent
      this.reconnectDelay = 500;

      this.editor.setUndoHandlers({
        undo: () => this.send({ type: "undo", file }),
        redo: () => this.send({ type: "redo", file }),
      });
      this.editor.onUserEdit((before, after) => this.onUserEdit(before, after));

      this.connect();
    }

    connect() {
      this.ws = new WebSocket(wsUrl());
      this.ws.onopen = () => {
        this.reconnectDelay = 500;
        // welcome determines the session; load follows to fetch the file.
      };
      this.ws.onmessage = (e) => this.receive(e.data);
      this.ws.onclose = () => {
        this.session = null;
        this.rev = -1;
        this.awaiting = false;
        this.editor.syncHistoryButtons(false, false);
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
          this.send({ type: "load", file: this.file });
          break;
        case "load": this.onLoad(message); break;
        case "change": this.onChange(message); break;
        case "noop": this.syncButtons(message); break;
        case "error": console.error("[collab]", message.error); break;
      }
    }

    onLoad(message) {
      if (message.file !== this.file) return;
      this.rev = message.rev;
      this.ackedText = message.text;
      this.awaiting = false;
      this.pendingAfter = null;
      this.editor.setValue(message.text);
      this.syncButtons(message);
    }

    onUserEdit(before, after) {
      if (this.rev < 0 || this.ackedText === null) return;
      if (this.awaiting) return;      // echo handler will send the next burst
      // No change in flight: the mirror was exactly ackedText before this burst.
      const hunks = diff(before === this.ackedText ? before : this.ackedText, after);
      if (!hunks.length) return;
      const seq = ++this.seq;
      this.awaiting = true;
      this.pendingAfter = after;
      this.send({ type: "change", file: this.file, base: this.rev, seq, hunks });
    }

    onChange(message) {
      if (message.file !== this.file) return;

      if (this.awaiting && message.origin === this.session && message.seq === this.seq) {
        // Our echo: the server document now equals pendingAfter.
        this.rev = message.rev;
        this.ackedText = this.pendingAfter;
        this.pendingAfter = null;
        this.awaiting = false;
        // The user may have kept typing while in flight: send the next burst.
        const mirror = this.editor.getValue();
        if (mirror !== this.ackedText) {
          const hunks = diff(this.ackedText, mirror);
          if (hunks.length) {
            const seq = ++this.seq;
            this.awaiting = true;
            this.pendingAfter = mirror;
            this.send({ type: "change", file: this.file, base: this.rev, seq, hunks });
          }
        }
        return;
      }

      // Remote change (another user, or an undo/redo echo): apply to mirror.
      const ok = this.editor.applyRemote(message.hunks);
      this.rev = message.rev;
      if (ok) {
        this.ackedText = this.editor.getValue();
      } else {
        // Mirror diverged from what the server expects — full resync.
        this.send({ type: "load", file: this.file });
      }
      this.syncButtons(message);
    }

    syncButtons(message) {
      if (message && typeof message.canUndo === "boolean") {
        this.editor.syncHistoryButtons(message.canUndo, message.canRedo === true);
      }
    }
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
