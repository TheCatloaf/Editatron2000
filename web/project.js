// Editatron 2000 — project file explorer and open-file tabs.

(() => {
  "use strict";

  const tree = document.getElementById("file-tree");
  const tabs = document.getElementById("tabs");
  const openFiles = new Map();

  function renderTree(project) {
    const files = Array.isArray(project) ? project : project.files || [];
    const directories = Array.isArray(project) ? [] : project.directories || [];
    const entries = [
      ...directories.map((path) => ({ path, directory: true })),
      ...files.map((path) => ({ path, directory: false })),
    ].sort((a, b) => a.path.localeCompare(b.path));

    tree.replaceChildren();
    for (const entry of entries) {
      const { path, directory } = entry;
      const row = document.createElement("div");
      row.className = "tree-row";
      row.style.paddingLeft = `${(path.split("/").length - 1) * 12 + 8}px`;

      const label = document.createElement(directory ? "span" : "button");
      if (!directory) {
        label.type = "button";
        label.className = "file-entry";
        label.dataset.file = path;
        label.addEventListener("click", () => window.collab?.openFile(path));
      } else {
        label.className = "folder-entry";
      }
      label.textContent = `${directory ? "▸ " : ""}${path.split("/").at(-1)}`;
      label.title = path;
      row.appendChild(label);

      const actions = document.createElement("span");
      actions.className = "entry-actions";
      actions.append(
        actionButton("Rename", () => renameEntry(path)),
        actionButton("Delete", () => deleteEntry(path, directory)),
      );
      row.appendChild(actions);
      tree.appendChild(row);
    }

    syncActiveFile();
  }

  function actionButton(label, callback) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.title = label;
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      callback();
    });
    return button;
  }

  function syncActiveFile() {
    const active = window.collab?.file;
    tree.querySelectorAll(".file-entry").forEach((button) => {
      button.classList.toggle("active", button.dataset.file === active);
    });
    tabs.querySelectorAll("button").forEach((button) => {
      button.classList.toggle("active", button.dataset.file === active);
      button.setAttribute("aria-selected", button.dataset.file === active ? "true" : "false");
    });
  }

  function openTab(file) {
    if (!openFiles.has(file)) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.file = file;
      button.textContent = file.split("/").at(-1);
      button.title = file;
      button.setAttribute("role", "tab");
      button.addEventListener("click", () => window.collab?.openFile(button.dataset.file));
      openFiles.set(file, button);
      tabs.appendChild(button);
    }
    syncActiveFile();
  }

  async function refreshTree() {
    const response = await fetch("/api/files");
    if (!response.ok) throw new Error("Unable to load project files");
    renderTree(await response.json());
  }

  async function mutate(action, name, newName) {
    const response = await fetch("/api/files", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, name, new_name: newName }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Project operation failed");
    renderTree(result);
  }

  async function createEntry(action, label) {
    const name = prompt(`${label} path (relative to project):`);
    if (!name) return;
    try {
      await mutate(action, name);
    } catch (error) {
      showError(error);
    }
  }

  async function renameEntry(path) {
    const newName = prompt("New path (relative to project):", path);
    if (!newName || newName === path) return;
    try {
      await mutate("rename", path, newName);
    } catch (error) {
      showError(error);
    }
  }

  async function deleteEntry(path, directory) {
    const description = directory ? "folder and all its contents" : "file";
    if (!confirm(`Delete ${description} "${path}"?`)) return;
    try {
      await mutate("delete", path);
    } catch (error) {
      showError(error);
    }
  }

  function showError(error) {
    document.getElementById("status").textContent = error.message;
  }

  document.getElementById("new-file").addEventListener("click", () => createEntry("create_file", "File"));
  document.getElementById("new-folder").addEventListener("click", () => createEntry("create_folder", "Folder"));

  window.addEventListener("project-files", (event) => renderTree(event.detail));
  window.addEventListener("file-opened", (event) => openTab(event.detail));
  window.addEventListener("project-event", (event) => {
    const change = event.detail;
    if (change.type === "file_removed") {
      const button = openFiles.get(change.file);
      if (button) {
        button.remove();
        openFiles.delete(change.file);
      }
      if (window.collab?.file === change.file) {
        window.collab.file = null;
        window.editor.setValue("");
        document.getElementById("status").textContent = "File deleted";
      }
    } else if (change.type === "file_renamed") {
      for (const [oldPath, button] of [...openFiles]) {
        if (oldPath === change.old_file || oldPath.startsWith(`${change.old_file}/`)) {
          const newPath = change.file + oldPath.slice(change.old_file.length);
          openFiles.delete(oldPath);
          button.dataset.file = newPath;
          button.textContent = newPath.split("/").at(-1);
          button.title = newPath;
          openFiles.set(newPath, button);
        }
      }
    }
    refreshTree().catch(showError);
  });

  refreshTree().catch(showError);
})();
