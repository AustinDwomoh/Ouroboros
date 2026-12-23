"""Cyan's notifications: an in-app inbox, plus push (Android) and opt-in email.

Everything goes through notify(). It writes the inbox row, then pushes and emails whoever has
those on. The API and the bot both call it, next to their existing Discord DMs, which are separate.
It never raises: a failed notification must not break the action that caused it."""

import asyncio
import html
import os
import secrets
import smtplib
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage

import httpx

from handle import handler
from rimiru import Rimiru

APP_URL = os.getenv("APP_URL", "https://cyan.austindwomoh.xyz/app").rstrip("/")
API_PUBLIC_URL = os.getenv("API_PUBLIC_URL", "https://ouroboros.austindwomoh.xyz").rstrip("/")
EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT") or "587")
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM = os.getenv("SMTP_FROM")  # e.g. Cyan <cyan@example.com>

# Worth an email. The rest (titles added, a list deleted) stays in the inbox and push.
EMAIL_KINDS = {"invite", "nudge", "party", "party_reminder", "episodes"}
KEEP_DAYS = 90
# The app re-registers its token on every launch, so one this old is an uninstalled app.
TOKEN_DAYS = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id BIGSERIAL PRIMARY KEY,
    user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind VARCHAR(24) NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '/notifications',  -- path inside the app
    event_at TIMESTAMPTZ,                        -- when the thing happens; the app shows it in local time
    group_count INT NOT NULL DEFAULT 1,
    read_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notifications_inbox ON notifications (user_id, created_at DESC);

-- No row means the defaults: push on, email off.
CREATE TABLE IF NOT EXISTS notification_prefs (
    user_id INT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    push BOOLEAN NOT NULL DEFAULT true,
    email BOOLEAN NOT NULL DEFAULT false,
    unsubscribe_token TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS push_tokens (
    token TEXT PRIMARY KEY,
    user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS push_tokens_user ON push_tokens (user_id);
"""

_ready = False
_background: set[asyncio.Task] = set()  # asyncio only keeps weak references to tasks


async def ensure_tables() -> None:
    global _ready
    if _ready:
        return
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        await connection.execute(SCHEMA)
    _ready = True


def email_available() -> bool:
    return bool(SMTP_HOST and SMTP_FROM)


# ------------------------------------------------------------------ #
#                               sending                              #
# ------------------------------------------------------------------ #
def notify_later(coro) -> None:
    """Run notify() (or a notify_* helper) without making the request wait for it."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def notify(
    user_ids: list[int],
    kind: str,
    title: str,
    body: str = "",
    url: str = "/notifications",
    event_at: datetime | None = None,
) -> None:
    """Notify users.id's. Discord-only users have no Cyan account and are skipped."""
    if not user_ids:
        return
    try:
        await ensure_tables()
        conn = await Rimiru.shion()
        async with conn.pool.acquire() as connection:
            async with connection.transaction():
                rows = await connection.fetch(
                    """
                    INSERT INTO notifications (user_id, kind, title, body, url, event_at)
                    SELECT id, $2, $3, $4, $5, $6 FROM users
                    WHERE id = ANY($1::int[]) AND google_sub IS NOT NULL
                    RETURNING user_id
                    """,
                    list(set(user_ids)), kind, title, body, url, event_at,
                )
                await connection.execute(
                    "DELETE FROM notifications WHERE user_id = ANY($1::int[]) "
                    "AND created_at < now() - make_interval(days => $2)",
                    list(set(user_ids)), KEEP_DAYS,
                )
        recipients = [r["user_id"] for r in rows]
        if not recipients:
            return
        if event_at:
            # Push and email can't know the reader's time zone.
            when = event_at.astimezone(timezone.utc).strftime("%a, %b %d at %H:%M UTC")
            body = f"{when}. {body}" if body else when
        await asyncio.gather(
            _push(recipients, title, body, url),
            _email(recipients, kind, title, body, url),
        )
    except Exception as e:
        handler.error_handle(e, context=f"notify({kind})")


async def _push(user_ids: list[int], title: str, body: str, url: str) -> None:
    try:
        conn = await Rimiru.shion()
        async with conn.pool.acquire() as connection:
            await connection.execute(
                "DELETE FROM push_tokens WHERE updated_at < now() - make_interval(days => $1)", TOKEN_DAYS
            )
            rows = await connection.fetch(
                """
                SELECT t.token FROM push_tokens t LEFT JOIN notification_prefs p ON p.user_id = t.user_id
                WHERE t.user_id = ANY($1::int[]) AND COALESCE(p.push, true)
                """,
                user_ids,
            )
        tokens = [r["token"] for r in rows]
        dead: list[str] = []
        async with httpx.AsyncClient(timeout=10) as client:
            for i in range(0, len(tokens), 100):  # Expo's limit per request
                batch = tokens[i : i + 100]
                response = await client.post(
                    EXPO_PUSH_URL,
                    json=[
                        {"to": t, "title": title, "body": body, "data": {"url": url},
                         "sound": "default", "channelId": "default", "priority": "high"}
                        for t in batch
                    ],
                )
                response.raise_for_status()
                for token, ticket in zip(batch, response.json().get("data", [])):
                    if ticket.get("status") != "error":
                        continue
                    if (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                        dead.append(token)
                    else:
                        handler.log_task(context="PUSH", message=ticket.get("message", "push failed"), level="warning")
        if dead:
            async with conn.pool.acquire() as connection:
                await connection.execute("DELETE FROM push_tokens WHERE token = ANY($1::text[])", dead)
    except Exception as e:
        handler.error_handle(e, context="notify: push")


async def _email(user_ids: list[int], kind: str, title: str, body: str, url: str) -> None:
    if kind not in EMAIL_KINDS or not email_available():
        return
    try:
        conn = await Rimiru.shion()
        async with conn.pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT u.email, p.unsubscribe_token
                FROM notification_prefs p JOIN users u ON u.id = p.user_id
                WHERE p.user_id = ANY($1::int[]) AND p.email AND u.email IS NOT NULL
                """,
                user_ids,
            )
        if rows:
            messages = [_build_email(r["email"], r["unsubscribe_token"], title, body, url) for r in rows]
            await asyncio.to_thread(_send_emails, messages)
    except Exception as e:
        handler.error_handle(e, context="notify: email")


def _build_email(to: str, unsubscribe_token: str, title: str, body: str, url: str) -> EmailMessage:
    link = APP_URL + url
    unsubscribe = f"{API_PUBLIC_URL}/api/notifications/unsubscribe?token={unsubscribe_token}"
    message = EmailMessage()
    message["Subject"] = " ".join(title.split())  # titles hold user text; a newline would be a header
    message["From"] = SMTP_FROM
    message["To"] = to
    message["List-Unsubscribe"] = f"<{unsubscribe}>"
    message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    message.set_content(f"{title}\n\n{body}\n\nOpen Cyan: {link}\n\nStop these emails: {unsubscribe}\n")
    message.add_alternative(
        f"""<div style="font-family:sans-serif;max-width:480px;margin:auto;padding:24px">
<h2 style="font-size:18px">{html.escape(title)}</h2>
<p>{html.escape(body)}</p>
<p><a href="{html.escape(link)}">Open Cyan</a></p>
<p style="font-size:12px;color:#60646c">You turned on email notifications in Cyan.
<a href="{html.escape(unsubscribe)}">Unsubscribe</a></p></div>""",
        subtype="html",
    )
    return message


def _send_emails(messages: list[EmailMessage]) -> None:
    """Blocking; run in a thread. Port 465 is TLS from the start, anything else upgrades."""
    context = ssl.create_default_context()
    if SMTP_PORT == 465:
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15, context=context)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)
    with server:
        if SMTP_PORT != 465:
            server.starttls(context=context)
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASSWORD or "")
        for message in messages:
            try:
                server.send_message(message)
            except smtplib.SMTPRecipientsRefused as e:  # one bad address shouldn't stop the rest
                handler.error_handle(e, context="notify: email recipient")


# ------------------------------------------------------------------ #
#                 events raised by both the API and the bot          #
# ------------------------------------------------------------------ #
async def notify_invite(collection_id: int, inviter_id: int, invitee_id: int) -> None:
    try:
        conn = await Rimiru.shion()
        async with conn.pool.acquire() as connection:
            row = await connection.fetchrow(
                "SELECT (SELECT name FROM shared_collections WHERE id = $1) AS list, "
                "(SELECT username FROM users WHERE id = $2) AS inviter",
                collection_id, inviter_id,
            )
    except Exception as e:
        handler.error_handle(e, context="notify_invite")
        return
    await notify(
        [invitee_id], "invite", f"{row['inviter'] or 'Someone'} invited you to {row['list']}",
        "Accept or decline on your Home tab.", "/home",
    )


async def notify_item_added(actor_id: int, result: dict) -> None:
    """`result` is SharedCollectionManager.add_item's. Several titles added to one list within an
    hour share a single unread notification, and only the first one pushes."""
    if not result["added"]:
        return
    others = [m for m in result["member_ids"] if m != actor_id]
    if not others:
        return
    url = f"/shared?collection={result['collection_id']}"
    try:
        await ensure_tables()
        conn = await Rimiru.shion()
        async with conn.pool.acquire() as connection:
            grouped = await connection.fetch(
                """
                UPDATE notifications SET group_count = group_count + 1, created_at = now(),
                    title = (group_count + 1) || ' new titles in ' || $3, body = 'Latest: ' || $4
                WHERE user_id = ANY($1::int[]) AND kind = 'item_added' AND url = $2
                  AND read_at IS NULL AND created_at > now() - interval '1 hour'
                RETURNING user_id
                """,
                others, url, result["collection_name"], result["title"],
            )
    except Exception as e:
        handler.error_handle(e, context="notify_item_added")
        return
    done = {r["user_id"] for r in grouped}
    await notify(
        [m for m in others if m not in done], "item_added",
        f"{result['title']} was added to {result['collection_name']}", "", url,
    )


# ------------------------------------------------------------------ #
#                          inbox and settings                        #
# ------------------------------------------------------------------ #
async def inbox(user_id: int, limit: int = 50) -> list[dict]:
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        rows = await connection.fetch(
            """
            SELECT id, kind, title, body, url, event_at, read_at, created_at
            FROM notifications WHERE user_id = $1 ORDER BY created_at DESC, id DESC LIMIT $2
            """,
            user_id, max(1, min(limit, 100)),
        )
    return [dict(r) for r in rows]


async def unread_count(user_id: int) -> int:
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        return await connection.fetchval(
            "SELECT count(*) FROM notifications WHERE user_id = $1 AND read_at IS NULL", user_id
        )


async def mark_read(user_id: int, ids: list[int]) -> None:
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        await connection.execute(
            "UPDATE notifications SET read_at = now() "
            "WHERE user_id = $1 AND id = ANY($2::bigint[]) AND read_at IS NULL",
            user_id, ids,
        )


async def get_settings(user_id: int) -> dict:
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        row = await connection.fetchrow("SELECT push, email FROM notification_prefs WHERE user_id = $1", user_id)
    return {
        "push": row["push"] if row else True,
        "email": row["email"] if row else False,
        "email_available": email_available(),
    }


async def update_settings(user_id: int, push: bool | None, email: bool | None) -> dict:
    if email and not email_available():
        raise ValueError("Email notifications aren't set up on the server yet")
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        await connection.execute(
            """
            INSERT INTO notification_prefs (user_id, push, email, unsubscribe_token)
            VALUES ($1, COALESCE($2, true), COALESCE($3, false), $4)
            ON CONFLICT (user_id) DO UPDATE
            SET push = COALESCE($2, notification_prefs.push), email = COALESCE($3, notification_prefs.email)
            """,
            user_id, push, email, secrets.token_urlsafe(24),
        )
    return await get_settings(user_id)


async def unsubscribe_email(token: str) -> None:
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        await connection.execute("UPDATE notification_prefs SET email = false WHERE unsubscribe_token = $1", token)


async def save_push_token(user_id: int, token: str) -> None:
    """A token is a device, so signing in as someone else on it moves the token to them."""
    if not (token.startswith("ExponentPushToken[") and token.endswith("]") and len(token) < 200):
        raise ValueError("Not an Expo push token")
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        await connection.execute(
            """
            INSERT INTO push_tokens (token, user_id) VALUES ($1, $2)
            ON CONFLICT (token) DO UPDATE SET user_id = EXCLUDED.user_id, updated_at = now()
            """,
            token, user_id,
        )


async def delete_push_token(user_id: int, token: str) -> None:
    await ensure_tables()
    conn = await Rimiru.shion()
    async with conn.pool.acquire() as connection:
        await connection.execute("DELETE FROM push_tokens WHERE token = $1 AND user_id = $2", token, user_id)
