// Editatron 2000 — dependency-free text editor with Java syntax highlighting.
//
// A transparent <textarea> owns the caret, selection and scrolling; a <pre>
// behind it re-renders the same text with colored spans. Both share identical
// font metrics and padding, and the <pre> is translated by the textarea's
// scroll offset, so the layers stay in register.
//
// JavaScript API (window.editor):
//   editor.getValue()          -> string
//   editor.setValue(text)      -> void
//   editor.insert(text)        -> void   insert at the caret, replacing selection
//   editor.onChange(fn)        -> unsubscribe  fn receives the new value
//   editor.focus()             -> void

(() => {
  "use strict";

  const ta = document.getElementById("input");
  const hl = document.getElementById("hl");
  const gutterInner = document.getElementById("gutter-inner");
  const undoButton = document.getElementById("undo");
  const redoButton = document.getElementById("redo");
  const history = new window.ChangeHistory(ta);

  /* ---------- Java tokenizer ---------- */

  const KEYWORDS = new Set(
    ("abstract assert boolean break byte case catch char class continue default do double else enum " +
     "extends final finally float for if implements import instanceof int interface long native new " +
     "package private protected public return short static strictfp super switch synchronized this " +
     "throw throws transient try var void volatile while record sealed permits yield true false null").split(" "),
  );

  // Groups: 1 comment, 2 string, 3 annotation, 4 number, 5 word.
  const TOKEN_RE = /(\/\/[^\n]*|\/\*[\s\S]*?(?:\*\/|$))|("""[\s\S]*?(?:"""|$)|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?)|(@[A-Za-z_$][\w$]*)|(\b0[xX][0-9a-fA-F_]+\b|\b\d[\d_]*(?:\.[\d_]+)?(?:[eE][+-]?\d+)?[fFdDlL]?\b)|([A-Za-z_$][\w$]*)/g;

  const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

  // Keyword, otherwise a function call when "(" follows, a type when
  // capitalized, else a plain variable.
  function wordClass(src, word, index) {
    if (KEYWORDS.has(word)) return "t-kw";
    let k = index + word.length;
    while (src[k] === " " || src[k] === "\t") k++;
    if (src[k] === "(") return "t-fn";
    if (/^[A-Z]/.test(word)) return "t-type";
    return "t-var";
  }

  function highlight(src) {
    let out = "";
    let last = 0;
    TOKEN_RE.lastIndex = 0;
    let m;
    while ((m = TOKEN_RE.exec(src))) {
      if (m.index > last) out += esc(src.slice(last, m.index));
      const [text, comment, string, annotation, number, word] = m;
      if (comment != null) out += `<span class="t-com">${esc(comment)}</span>`;
      else if (string != null) out += `<span class="t-str">${esc(string)}</span>`;
      else if (annotation != null) out += `<span class="t-ann">${esc(annotation)}</span>`;
      else if (number != null) out += `<span class="t-num">${esc(number)}</span>`;
      else if (word != null) {
        const cls = wordClass(src, word, m.index);
        if (cls === "t-var") out += `<span class="t-var">${esc(word)}</span>`;
        else out += `<span class="${cls}">${esc(word)}</span>`;
      }
      last = TOKEN_RE.lastIndex;
      if (TOKEN_RE.lastIndex === m.index) TOKEN_RE.lastIndex++;
    }
    return out + esc(src.slice(last));
  }

  /* ---------- rendering ---------- */

  const listeners = [];
  let raf = 0;
  let lastLines = -1;
  let lastValue = ta.value;
  let pendingInput = null;

  const selection = () => ({ start: ta.selectionStart, end: ta.selectionEnd });

  function recordChange(before, after, selectionBefore, selectionAfter, inputType, coalesce = false) {
    if (before !== after) {
      history.record(window.Change.between(before, after, selectionBefore, selectionAfter, inputType), coalesce);
    }
    lastValue = after;
    pendingInput = null;
  }

  function syncHistoryControls() {
    undoButton.disabled = !history.canUndo;
    redoButton.disabled = !history.canRedo;
  }

  function undo() {
    if (!history.undo()) return;
    lastValue = ta.value;
    update();
  }

  function redo() {
    if (!history.redo()) return;
    lastValue = ta.value;
    update();
  }

  function replaceSelection(text, inputType = "insertText") {
    const before = ta.value;
    const selectionBefore = selection();
    ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end");
    recordChange(before, ta.value, selectionBefore, selection(), inputType);
    update();
  }

  function update() {
    const value = ta.value;
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      hl.innerHTML = highlight(value);
      const n = value.split("\n").length;
      if (n !== lastLines) {
        gutterInner.textContent = Array.from({ length: n }, (_, i) => i + 1).join("\n");
        lastLines = n;
      }
    });
    for (const fn of listeners) fn(value);
    syncHistoryControls();
  }

  // Keep the highlight layer and gutter registered with the textarea's scroll.
  ta.addEventListener("scroll", () => {
    hl.style.transform = `translate(${-ta.scrollLeft}px, ${-ta.scrollTop}px)`;
    gutterInner.style.transform = `translateY(${-ta.scrollTop}px)`;
  });

  // Tab inserts four spaces instead of moving focus.
  ta.addEventListener("keydown", (e) => {
    const modifier = e.ctrlKey || e.metaKey;
    if (modifier && e.key.toLowerCase() === "z") {
      e.preventDefault();
      if (e.shiftKey) redo();
      else undo();
      return;
    }
    if (modifier && e.key.toLowerCase() === "y") {
      e.preventDefault();
      redo();
      return;
    }
    if (e.key === "Tab") {
      e.preventDefault();
      replaceSelection("    ");
    }
  });

  ta.addEventListener("beforeinput", (e) => {
    pendingInput = { selection: selection(), inputType: e.inputType };
  });

  ta.addEventListener("input", (e) => {
    const beforeSelection = pendingInput?.selection || selection();
    recordChange(lastValue, ta.value, beforeSelection, selection(), pendingInput?.inputType || e.inputType, true);
    update();
  });

  undoButton.addEventListener("click", undo);
  redoButton.addEventListener("click", redo);

  /* ---------- public API ---------- */

  window.editor = {
    getValue: () => ta.value,
    setValue(text) {
      const before = ta.value;
      const selectionBefore = selection();
      ta.value = String(text);
      recordChange(before, ta.value, selectionBefore, selection(), "setValue");
      update();
    },
    insert(text) {
      replaceSelection(String(text));
    },
    undo,
    redo,
    onChange(fn) {
      if (typeof fn !== "function") throw new TypeError("onChange expects a function");
      listeners.push(fn);
      return () => {
        const i = listeners.indexOf(fn);
        if (i !== -1) listeners.splice(i, 1);
      };
    },
    focus: () => ta.focus(),
  };

  update();
  ta.focus();
})();
