"""Which mailboxes and messages a person may touch: one rule for the Email routes and for agents' email tools.

Email tab accounts belong to whoever added them (admins see all, and accounts
made before ownership are admins'); Gmail accounts are Google sign-ins, which
stay admin-only like every Google surface. Agents act as their chat's or run's
owner (core/tool_registry._tab_task_owner), never as a name a model supplies.
"""
from core import google_workspace as google
from core.auth import auth_manager
from services import mailbox
from services.email_service import email_service


def can_see(account: dict, user: str) -> bool:
    return auth_manager.is_admin(user) or account.get("owner") == user


def gmail_accounts(user: str) -> list[dict]:
    """The Google accounts this admin may use, each saying whether it allowed mail reading."""
    if not auth_manager.is_admin(user):
        return []
    try:
        return google.status(user)["accounts"]
    except google.GoogleError:
        return []


def visible(user: str) -> list[dict]:
    """Every mailbox the workspace can show this person: {"id", "email", "provider", "ready"}."""
    rows = [{"id": a["id"], "email": a["email"], "provider": "imap", "ready": True}
            for a in email_service.list_accounts() if can_see(a, user)]
    rows += [{"id": a["id"], "email": a.get("email") or "", "provider": "gmail", "ready": bool(a.get("can_read_mail")),
              "error": a.get("error")} for a in gmail_accounts(user)]
    return rows


def owned_account(account_id: str, user: str) -> dict:
    """{"id", "email", "provider"} when the account is this person's, else KeyError; never asks a server."""
    account = email_service.get_account(account_id)
    if account is not None:
        if not can_see(account, user):
            raise KeyError("account not found")
        return {"id": account_id, "email": account["email"], "provider": "imap"}
    match = next((a for a in gmail_accounts(user) if a["id"] == account_id), None)
    if match is None:
        raise KeyError("account not found")
    return {"id": account_id, "email": match.get("email") or "", "provider": "gmail"}


def owned_ref(ref: str, user: str) -> dict:
    """The account a message reference names, when it is this person's. ValueError for a malformed
    reference, KeyError for someone else's (the same answer as a missing one)."""
    account_id = mailbox.account_of(ref)
    try:
        return owned_account(account_id, user)
    except KeyError:
        raise KeyError("Email not found") from None


def find(user: str, name: str) -> dict:
    """A ready mailbox of this person's, by id or address (case-insensitive)."""
    wanted = (name or "").strip().lower()
    match = next((a for a in visible(user) if a["ready"] and wanted in (a["id"].lower(), a["email"].lower())), None)
    if match is None:
        raise KeyError(f"No mailbox called {name!r}. Use one of: " +
                       (", ".join(a["email"] for a in visible(user) if a["ready"]) or "none connected"))
    return match


def senders(user: str) -> list[dict]:
    """Who this person may send as: their own Email tab accounts, and Google accounts for admins only."""
    from core import email_send
    admin = auth_manager.is_admin(user)
    rows = []
    for row in email_send.accounts(user):
        if row["via"] == "Google":
            if admin:
                rows.append(row)
            continue
        account = email_service.get_account(row["id"])
        if account is not None and can_see(account, user):
            rows.append(row)
    return rows
