// Editatron 2000 — compact text-change history.

(() => {
  "use strict";

  class Change {
    constructor(start, removedText, insertedText, selectionBefore, selectionAfter, inputType, timestamp = Date.now()) {
      this.start = start;
      this.removedText = removedText;
      this.insertedText = insertedText;
      this.selectionBefore = selectionBefore;
      this.selectionAfter = selectionAfter;
      this.inputType = inputType;
      this.timestamp = timestamp;
    }

    static between(before, after, selectionBefore, selectionAfter, inputType, timestamp) {
      let start = 0;
      while (start < before.length && start < after.length && before[start] === after[start]) start++;

      let suffix = 0;
      while (
        suffix < before.length - start &&
        suffix < after.length - start &&
        before[before.length - 1 - suffix] === after[after.length - 1 - suffix]
      ) suffix++;

      return new Change(
        start,
        before.slice(start, before.length - suffix),
        after.slice(start, after.length - suffix),
        selectionBefore,
        selectionAfter,
        inputType,
        timestamp,
      );
    }

    apply(textarea, reverse) {
      const removedText = reverse ? this.insertedText : this.removedText;
      const insertedText = reverse ? this.removedText : this.insertedText;
      const selection = reverse ? this.selectionBefore : this.selectionAfter;
      textarea.setRangeText(insertedText, this.start, this.start + removedText.length, "preserve");
      textarea.setSelectionRange(selection.start, selection.end);
    }

    merge(next) {
      if (
        this.inputType !== next.inputType ||
        next.timestamp - this.timestamp > 750 ||
        this.selectionAfter.start !== this.selectionAfter.end ||
        next.selectionBefore.start !== next.selectionBefore.end ||
        this.selectionAfter.start !== next.selectionBefore.start
      ) return false;

      if (this.inputType === "insertText" && this.insertedText && next.insertedText && !next.removedText) {
        if (next.start !== this.start + this.insertedText.length) return false;
        this.insertedText += next.insertedText;
      } else if (this.inputType === "deleteContentBackward" && !this.insertedText && !next.insertedText) {
        if (next.start + next.removedText.length !== this.start) return false;
        this.start = next.start;
        this.removedText = next.removedText + this.removedText;
      } else if (this.inputType === "deleteContentForward" && !this.insertedText && !next.insertedText) {
        if (next.start !== this.start) return false;
        this.removedText += next.removedText;
      } else {
        return false;
      }

      this.selectionAfter = next.selectionAfter;
      this.timestamp = next.timestamp;
      return true;
    }
  }

  class ChangeHistory {
    constructor(textarea) {
      this.textarea = textarea;
      this.undoStack = [];
      this.redoStack = [];
    }

    get canUndo() { return this.undoStack.length > 0; }
    get canRedo() { return this.redoStack.length > 0; }

    record(change, coalesce = false) {
      if (coalesce && this.undoStack.length && this.undoStack[this.undoStack.length - 1].merge(change)) {
        this.redoStack.length = 0;
        return;
      }
      this.undoStack.push(change);
      this.redoStack.length = 0;
    }

    undo() {
      const change = this.undoStack.pop();
      if (!change) return false;
      change.apply(this.textarea, true);
      this.redoStack.push(change);
      return true;
    }

    redo() {
      const change = this.redoStack.pop();
      if (!change) return false;
      change.apply(this.textarea, false);
      this.undoStack.push(change);
      return true;
    }
  }

  window.Change = Change;
  window.ChangeHistory = ChangeHistory;
})();