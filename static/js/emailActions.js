// Mailbox changes for the Email workspace: one request per change, plus the bulk selection bar.
import { api, el, toast } from "./api.js";

const DONE = { read: "Marked as read", unread: "Marked as unread", star: "Starred", unstar: "Unstarred",
               archive: "Archived", trash: "Moved to Trash" };

// Sends one change for these references; reports what failed and returns the references that changed.
export async function changeMail(action, refs, { folder = null, folderName = null, quiet = false } = {}) {
  let result;
  try {
    result = await api("/api/email/messages/action", { method: "POST", toast: false,
      body: JSON.stringify({ action, refs, ...(folder ? { folder } : {}) }) });
  } catch (error) {
    toast(`Not changed: ${String(error.message || "").replace(/^\d+:\s*/, "")}`, "error");
    return { changed: [], targets: {}, undo: [], label: "" };
  }
  const failed = new Set(result.failed.map((f) => f.ref));
  const changed = refs.filter((ref) => !failed.has(ref));
  const label = action === "move" ? `Moved to ${folderName || folder}` : DONE[action] || "Done";
  if (result.failed.length) {
    const first = result.failed[0].detail;
    toast(result.failed.length === refs.length ? `Not changed: ${first}` : `${result.failed.length} of ${refs.length} not changed: ${first}`, "error");
  } else if (!quiet) {
    toast(changed.length > 1 ? `${label} (${changed.length})` : label, "success");
  }
  return { changed, targets: result.targets, undo: result.undo || [], label };
}

// The bar shown while messages are selected: select-all for the page, the changes, Move to and Clear.
export function selectionBar({ onAction, onMove, onSelectAll, onClear }) {
  const all = el("input", { type: "checkbox", class: "email-select-all", "aria-label": "Select all on this page",
    onchange: () => onSelectAll(all.checked) });
  const count = el("span", { class: "email-select-count", role: "status", "aria-live": "polite" });
  const button = (text, action) => el("button", { type: "button", class: "btn quiet", text, onclick: () => onAction(action) });
  const move = el("select", { class: "email-move-select", "aria-label": "Move selected messages to a folder" });
  move.addEventListener("change", () => {
    if (move.value) onMove(move.value, move.selectedOptions[0].textContent);
    move.value = "";
  });
  const node = el("div", { class: "email-selectbar", role: "toolbar", "aria-label": "Selected messages", hidden: true }, [
    el("label", { class: "email-row-checkwrap" }, [all]), count, button("Read", "read"), button("Unread", "unread"), button("Star", "star"), button("Unstar", "unstar"),
    button("Archive", "archive"), button("Trash", "trash"), move,
    el("button", { type: "button", class: "btn quiet", text: "Clear", onclick: onClear })]);
  return {
    node,
    // `folders` is null when the selection spans accounts, which Move cannot cross.
    update(selected, onPage, folders) {
      node.hidden = !selected;
      count.textContent = `${selected} selected`;
      all.checked = selected > 0 && selected >= onPage;
      all.indeterminate = selected > 0 && selected < onPage;
      move.disabled = !folders;
      move.title = folders ? "" : "Select messages from one account to move them";
      move.replaceChildren(el("option", { value: "", text: "Move to…" }),
        ...(folders || []).map((f) => el("option", { value: f.path, text: "  ".repeat(f.depth || 0) + f.name })));
    },
  };
}
