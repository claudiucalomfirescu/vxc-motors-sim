"""Email: messages between staff, and to and from customers and BMW (external addresses)."""
from apps.common import Param, ToolError, staff_id_for, personas, tool

COMPANY_DOMAIN = "@vxcmotors.example"


def _address(who):
    """Accept a staff id ('daniel-reed'), a staff email or name, or any external address."""
    who = who.strip()
    if pid := staff_id_for(who):
        return personas()[pid]["email"]
    if "," in who or ";" in who:
        raise ToolError("one address per field; use cc for a second recipient or send another email")
    if "@" not in who:
        raise ToolError(f"unknown recipient {who}; use a staff id or an email address")
    if who.lower().endswith(COMPANY_DOMAIN):
        raise ToolError(f"nobody at VXC Motors has the address {who}; see mail_directory")
    return who.lower()


def deliver(ctx, sender, to, subject, body, cc=None, thread_id=None, sent_at=None):
    """Put a message in the mailboxes. Also used for automatic mail (web forms, BMW notices)."""
    mid = ctx.next_id("messages")
    return ctx.create("messages", msg_id=mid, thread_id=thread_id or mid, from_addr=sender, to_addr=to, cc=cc,
                      subject=subject, body=body, sent_at=sent_at or ctx.now)


MINE = "? IN (from_addr, to_addr, coalesce(cc, ''))"


@tool("mail", "Send an email. 'to' is a staff id (e.g. daniel-reed), a staff email or a customer's email.",
      writes=True, to=Param("string", "Recipient"), subject=Param("string", "Subject"),
      body=Param("string", "Message text"), cc=Param("string", "Optional CC, same formats", default=None),
      reply_to=Param("string", "msg_id you are replying to (keeps the thread)", default=None))
def mail_send(ctx, to, subject, body, cc=None, reply_to=None):
    me, to_addr = ctx.persona["email"], _address(to)
    if not body.strip():
        raise ToolError("the message is empty")
    # only a message in your own mailbox can be replied to; anything else starts a new thread
    thread = ctx.scalar(f"SELECT thread_id FROM messages WHERE msg_id = ? AND {MINE}", [reply_to, me])
    mid = deliver(ctx, me, to_addr, subject, body, cc=_address(cc) if cc else None, thread_id=thread)
    return {"msg_id": mid, "thread_id": thread or mid, "to": to_addr, "external": not to_addr.endswith(COMPANY_DOMAIN)}


@tool("mail", "Your inbox, newest first.",
      unread_only=Param("boolean", "Only unread", default=True), limit=Param("integer", "Max", default=15))
def mail_inbox(ctx, unread_only=True, limit=15):
    me = ctx.persona["email"]
    return ctx.rows("SELECT * FROM (SELECT msg_id, thread_id, from_addr, subject, sent_at, "
                    "(CASE WHEN to_addr = ? THEN read_at ELSE cc_read_at END) IS NOT NULL AS read, "
                    "left(body, 160) AS preview FROM messages WHERE ? IN (to_addr, cc)) "
                    "WHERE NOT (? AND read) ORDER BY sent_at DESC LIMIT ?", [me, me, unread_only, min(limit, 50)])


@tool("mail", "Read one message (marks it read) and the earlier messages in its thread.", writes=True,
      msg_id=Param("string", "Message id"))
def mail_read(ctx, msg_id):
    me = ctx.persona["email"]
    m = ctx.row(f"SELECT * EXCLUDE (cc_read_at) FROM messages WHERE msg_id = ? AND {MINE}", [msg_id, me])
    if not m:
        raise ToolError(f"no message {msg_id} in your mailbox")
    for address, column in ((m["to_addr"], "read_at"), (m["cc"], "cc_read_at")):
        if address == me:
            ctx.db.execute(f"UPDATE messages SET {column} = ? WHERE msg_id = ? AND {column} IS NULL", [ctx.now, msg_id])
    m["thread"] = ctx.rows(f"SELECT msg_id, from_addr, to_addr, sent_at, body FROM messages WHERE thread_id = ? "
                           f"AND msg_id <> ? AND sent_at <= ? AND {MINE} ORDER BY sent_at",
                           [m["thread_id"], msg_id, m["sent_at"], me])
    return m


@tool("mail", "Company directory: who does what and their email.")
def mail_directory(ctx):
    return ctx.rows("SELECT staff_id, name, role, department, email, phone_ext FROM staff ORDER BY department, name")
