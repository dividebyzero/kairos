// The composer: one Kairos draft, autosaved, with attachments and Send (services/email_drafts.py).
import { api, el, toast } from "./api.js";
import { ICONS } from "./icons.js";
import { workspaceConfirm as confirmDialog } from "./workspaceParts.js";

const SAVE_DELAY = 800;
const TITLES = { new: "New message", reply: "Reply", reply_all: "Reply all", forward: "Forward" };
const detail = (error) => String(error?.message || "").replace(/^\d+:\s*/, "") || "Something went wrong.";

function size(bytes) {
  if (!Number.isFinite(bytes)) return "";
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function icon(name) {
  const span = el("span", { class: "email-glyph", "aria-hidden": "true" });
  span.innerHTML = ICONS[name] || "";
  return span;
}

export function composer(draft, { accounts, onClose, onSent, onSaved, backButton }) {
  let current = draft;
  let timer = null;
  let pending = null;
  let dirty = false;
  let busy = false;

  const status = el("span", { class: "meta email-compose-status", role: "status", "aria-live": "polite" });
  const problem = el("p", { class: "email-compose-error", role: "alert", hidden: true });
  const sendable = accounts.filter((a) => a.can_send);
  const from = el("select", { class: "email-compose-from" }, accounts.map((a) =>
    el("option", { value: a.email, text: a.can_send ? a.email : `${a.email} (${a.note || "cannot send"})`, disabled: !a.can_send })));
  from.value = sendable.some((a) => a.email === current.from) ? current.from : sendable[0]?.email || "";
  const input = (name, value, label) => el("input", { type: "text", name, value: value || "", autocomplete: "off",
    spellcheck: "false", "aria-label": label });
  const to = input("to", current.to, "To");
  const cc = input("cc", current.cc, "Cc");
  const bcc = input("bcc", current.bcc, "Bcc");
  const subject = el("input", { type: "text", name: "subject", value: current.subject || "", "aria-label": "Subject", maxlength: "300" });
  const body = el("textarea", { name: "body", rows: "16", "aria-label": "Message", spellcheck: "true" });
  body.value = current.body || "";

  const row = (label, control, extra) => el("label", { class: "email-compose-row" }, [el("span", { class: "email-compose-label", text: label }), control, extra || null]);
  const ccRow = row("Cc", cc);
  const bccRow = row("Bcc", bcc);
  const showCopies = el("button", { type: "button", class: "btn quiet email-compose-copies", text: "Cc Bcc",
    "aria-expanded": "false", onclick: () => reveal(true) });
  const reveal = (focus) => {
    ccRow.hidden = bccRow.hidden = false;
    showCopies.hidden = true;
    showCopies.setAttribute("aria-expanded", "true");
    if (focus) cc.focus();
  };
  ccRow.hidden = bccRow.hidden = !(current.cc || current.bcc);
  showCopies.hidden = !ccRow.hidden;

  const files = el("ul", { class: "email-attachments email-compose-files", "aria-label": "Attachments" });
  const picker = el("input", { type: "file", multiple: true, hidden: true });
  const attach = el("button", { type: "button", class: "btn quiet", onclick: () => picker.click() }, [icon("plus"), el("span", { text: "Attach files" })]);
  const send = el("button", { type: "submit", class: "btn primary email-compose-send", text: "Send" });
  const discard = el("button", { type: "button", class: "btn quiet danger", text: "Discard", onclick: () => discardDraft() });
  const close = el("button", { type: "button", class: "btn quiet email-icon-btn", "aria-label": "Close and keep the draft",
    title: "Close and keep the draft", onclick: async () => { await flush(); onClose(); } });
  close.append(icon("close"));

  const form = el("form", { class: "email-compose", "aria-label": TITLES[current.mode] || "Message" }, [
    el("header", { class: "email-compose-head" }, [backButton || null, el("h2", { class: "email-compose-title", tabindex: "-1", text: TITLES[current.mode] || "Message" }), close]),
    sendable.length ? null : el("p", { class: "email-compose-error", text: "None of your accounts can send email yet. Connect one under Accounts." }),
    current.origin?.kind === "agent" ? el("p", { class: "email-compose-origin", role: "note",
      text: "Kairos prepared this draft. Read it, change anything you like, and send it only if it says what you mean." }) : null,
    row("From", from), row("To", to, showCopies), ccRow, bccRow, row("Subject", subject),
    body, files, problem,
    el("footer", { class: "email-compose-foot" }, [send, attach, picker, status, el("span", { class: "email-compose-spacer" }), discard]),
  ]);

  function drawFiles() {
    const chips = [
      ...current.attachments.map((file) => chip(file.filename, file.size, () => removeUpload(file))),
      ...current.forwarded.map((file) => chip(file.filename || file.content_type, file.size, () => dropForwarded(file))),
    ];
    files.replaceChildren(...chips);
    files.hidden = !chips.length;
  }

  function chip(name, bytes, remove) {
    const button = el("button", { type: "button", class: "btn quiet email-icon-btn email-chip-remove", "aria-label": `Remove ${name}`, onclick: remove });
    button.append(icon("close"));
    return el("li", { class: "email-attachment" }, [el("span", { class: "email-attachment-name", text: name }),
      el("span", { class: "meta", text: size(bytes) }), button]);
  }

  function fields() {
    return { from_account: from.value, to: to.value, cc: cc.value, bcc: bcc.value, subject: subject.value, body: body.value };
  }

  function changed() {
    dirty = true;
    status.textContent = "";
    clearTimeout(timer);
    timer = setTimeout(save, SAVE_DELAY);
  }

  async function save() {
    clearTimeout(timer);
    if (!dirty) return pending;
    dirty = false;
    status.textContent = "Saving…";
    const run = (async () => {
      try {
        current = await api(`/api/email/drafts/${current.id}`, { method: "PUT", body: JSON.stringify(fields()), toast: false });
        status.textContent = "Saved";
        onSaved?.(current);
      } catch (error) {
        dirty = true;
        status.textContent = `Not saved: ${detail(error)}`;
      }
    })();
    pending = run;
    await run;
    return run;
  }

  async function flush() {
    await pending;
    if (dirty) await save();
  }

  async function upload(list) {
    for (const file of list) {
      status.textContent = `Attaching ${file.name}…`;
      const data = new FormData();
      data.append("file", file, file.name);
      const response = await fetch(`/api/email/drafts/${current.id}/attachments`, { method: "POST", body: data, credentials: "same-origin" });
      if (!response.ok) {
        const reason = await response.json().catch(() => ({}));
        status.textContent = "";
        toast(`${file.name} was not attached: ${reason.detail || response.statusText}`, "error");
        continue;
      }
      current = await response.json();
      drawFiles();
    }
    status.textContent = "";
    picker.value = "";
  }

  async function removeUpload(file) {
    current = await api(`/api/email/drafts/${current.id}/attachments/${file.id}`, { method: "DELETE" });
    drawFiles();
    attach.focus();
  }

  async function dropForwarded(file) {
    const keep = current.forwarded.filter((f) => f.part !== file.part).map((f) => f.part);
    current = await api(`/api/email/drafts/${current.id}`, { method: "PUT", body: JSON.stringify({ forwarded: keep }) });
    drawFiles();
    attach.focus();
  }

  async function sendDraft() {
    if (busy) return;
    busy = true;
    send.disabled = true;
    problem.hidden = true;
    status.textContent = "Sending…";
    try {
      await flush();
      const result = await api(`/api/email/drafts/${current.id}/send`, { method: "POST", toast: false });
      toast(result.sent_copy === false ? "Sent. A copy could not be saved to your Sent folder." : "Sent", "success");
      onSent(current, result);
    } catch (error) {
      problem.textContent = detail(error);
      problem.hidden = false;
      status.textContent = "";
      send.disabled = false;
    } finally {
      busy = false;
    }
  }

  async function discardDraft() {
    const ok = await confirmDialog({ title: "Discard this draft?", message: "It will be deleted with its attachments.", confirmLabel: "Discard" });
    if (!ok) return;
    clearTimeout(timer);
    dirty = false;
    await api(`/api/email/drafts/${current.id}`, { method: "DELETE" });
    onClose({ discarded: current });
  }

  for (const control of [from, to, cc, bcc, subject, body]) control.addEventListener("input", changed);
  from.addEventListener("change", changed);
  picker.addEventListener("change", () => upload([...picker.files]));
  form.addEventListener("submit", (event) => { event.preventDefault(); sendDraft(); });
  form.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); sendDraft(); }
  });
  drawFiles();

  return {
    node: form,
    id: () => current.id,
    focus() {
      if (current.mode === "reply" || current.mode === "reply_all") {
        body.focus();
        body.setSelectionRange(0, 0);
        body.scrollTop = 0;
      } else (to.value ? subject : to).focus();
    },
    revealCopies: reveal,
    flush,
    dispose() { clearTimeout(timer); if (dirty) save(); },
  };
}
