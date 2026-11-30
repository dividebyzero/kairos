"""A fake IMAP server and sample messages for the Email workspace suites; never a real mailbox."""
import re
from email.message import EmailMessage


def plain(uid, subject, body="Hello", sender="Ann <ann@example.test>", seen=True):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, "me@example.test", subject
    msg["Date"] = "Mon, 02 Nov 2026 10:00:00 +0100"
    msg["Message-ID"] = f"<m{uid}@example.test>"
    msg.set_content(body)
    return {"uid": uid, "raw": bytes(msg), "seen": seen}


def rich(uid):
    msg = EmailMessage()
    msg["From"] = '"Smith, Jo" <jo@example.test>'
    msg["To"] = "me@example.test, =?utf-8?q?J=C3=BCrgen?= <j@example.test>"
    msg["Cc"] = "team@example.test"
    msg["Subject"] = "=?utf-8?q?Gr=C3=BC=C3=9Fe_and_invoice?="
    msg["Date"] = "Tue, 03 Nov 2026 09:00:00 +0000"
    msg["Message-ID"] = "<rich@example.test>"
    msg["In-Reply-To"] = "<earlier@example.test>"
    msg.set_content("Plain version")
    msg.add_alternative(
        '<html><head><title>T</title><style>body{background:url(https://track.example/bg.png)}</style>'
        '<script>alert(1)</script></head><body onload="x()"><p onclick="steal()">Hi <b>there</b></p>'
        '<img src="https://track.example/pixel.gif" width="1"><img src="cid:logo@x">'
        '<a href="javascript:alert(1)">bad</a><a href="https://example.test/pay">pay</a>'
        '<form action="https://evil.example"><input name="pw"></form><svg><script>x</script></svg></body></html>',
        subtype="html")
    msg.get_payload()[1].add_related(b"\x89PNG fake", maintype="image", subtype="png", cid="<logo@x>")
    msg.add_attachment(b"%PDF-1.4 data", maintype="application", subtype="pdf", filename="invoice.pdf")
    return {"uid": uid, "raw": bytes(msg), "seen": False}


def unquote(name):
    return re.sub(r'\\(.)', r"\1", name[1:-1]) if name.startswith('"') else name


class FakeImap:
    """Enough of imaplib.IMAP4_SSL for the mailbox layer, with the server's quirks kept."""

    def __init__(self, folders, validity="7"):
        self.folders, self.validity, self.selected, self.literal, self.commands = folders, validity, None, None, []
        self.appended = []
        self.caps = {"IMAP4REV1", "MOVE", "UIDPLUS"}
        self.copyuid = None

    def capability(self):
        return "OK", [" ".join(sorted(self.caps)).encode()]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.logout()

    def login(self, user, password):
        self.commands.append(("LOGIN", user))

    def logout(self):
        self.commands.append(("LOGOUT",))

    def append(self, name, flags, date_time, message):
        self.commands.append(("APPEND", name, flags))
        self.appended.append((unquote(name), message))
        return "OK", [b"APPEND completed"]

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Trash) "/" "Trash"',
                      b'(\\Noselect \\HasChildren) "/" "[Gmail]"', b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
                      b'(\\HasNoChildren \\Drafts) "/" "Entw&APw-rfe"', b'(\\HasNoChildren) "/" Archive',
                      (b'(\\HasNoChildren) "/" {11}', b'Odd "Name"')]

    def status(self, name, items):
        messages = self.folders.get(unquote(name), [])
        return "OK", [f'{name} (MESSAGES {len(messages)} UNSEEN {sum(not m["seen"] for m in messages)})'.encode()]

    def select(self, name, readonly=False):
        self.commands.append(("SELECT", name, readonly))
        path = unquote(name)
        if path not in self.folders:
            return "NO", [b"no such folder"]
        self.selected = path
        return "OK", [str(len(self.folders[path])).encode()]

    def response(self, code):
        if code == "COPYUID":
            answer, self.copyuid = self.copyuid, None
            return code, [answer.encode()] if answer else [None]
        return code, [self.validity.encode()]

    def uid(self, command, *args):
        self.commands.append(("UID", command, args, self.literal))
        messages = self.folders[self.selected]
        if command in ("STORE", "MOVE", "COPY", "EXPUNGE"):
            return self._change(command, messages, {int(u) for u in args[0].split(",")}, *args[1:])
        if command == "SEARCH":
            found = list(messages)
            words = [a.strip('"') for a, prev in zip(args, (None,) + args) if prev == "TEXT"]
            if self.literal is not None:
                words.append(self.literal.decode())
                self.literal = None
            for word in words:
                found = [m for m in found if word.lower().encode() in m["raw"].lower()
                         or word.lower() in m["raw"].decode("utf-8", "replace").lower()]
            if "UNSEEN" in args:
                found = [m for m in found if not m["seen"]]
            return "OK", [" ".join(str(m["uid"]) for m in found).encode()]
        wanted = {int(u) for u in args[0].split(",")}
        out = []
        for m in messages:
            if m["uid"] not in wanted:
                continue
            flags = " ".join(f for f, key in (("\\Seen", "seen"), ("\\Flagged", "flagged"), ("\\Answered", "answered"),
                                               ("\\Deleted", "deleted")) if m.get(key))
            if "HEADER.FIELDS" in args[1]:
                header = m["raw"].split(b"\n\n", 1)[0] + b"\n\n"
                structure = '("application" "pdf" NIL NIL NIL "base64" 10 NIL ("attachment" ("filename" "a.pdf")))' \
                    if b"invoice.pdf" in m["raw"] else '("text" "plain" NIL NIL NIL "7bit" 5 1)'
                meta = (f'1 (UID {m["uid"]} FLAGS ({flags}) RFC822.SIZE {len(m["raw"])} '
                        f'INTERNALDATE "02-Nov-2026 10:00:00 +0000" BODY[HEADER.FIELDS (FROM)] {{{len(header)}}}').encode()
                out += [(meta, header), f' BODYSTRUCTURE {structure})'.encode()]
            else:
                meta = f'1 (UID {m["uid"]} FLAGS ({flags}) RFC822.SIZE {len(m["raw"])} BODY[]<0> {{{len(m["raw"])}}}'.encode()
                out += [(meta, m["raw"]), b")"]
        return "OK", out

    def _change(self, command, messages, uids, *args):
        chosen = [m for m in messages if m["uid"] in uids]
        if command == "STORE":
            key = {"\\Seen": "seen", "\\Flagged": "flagged", "\\Answered": "answered", "\\Deleted": "deleted"}[args[1].strip("()")]
            for m in chosen:
                m[key] = args[0].startswith("+")
            return "OK", [b""]
        if command == "EXPUNGE":
            messages[:] = [m for m in messages if not (m["uid"] in uids and m.get("deleted"))]
            return "OK", [b""]
        target = self.folders[unquote(args[0])]
        new = []
        for m in chosen:
            new.append(max((t["uid"] for t in target), default=0) + 1)
            target.append({**m, "uid": new[-1]})
        if "UIDPLUS" in self.caps and chosen:
            self.copyuid = f"{self.validity} {','.join(str(m['uid']) for m in chosen)} {','.join(map(str, new))}"
        if command == "MOVE":
            messages[:] = [m for m in messages if m["uid"] not in uids]
        return "OK", [b""]
