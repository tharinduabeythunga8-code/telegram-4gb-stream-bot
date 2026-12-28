"""CULT CINEMAS: public downloads for explicitly published Telegram posts."""

from html import escape
from fastapi.responses import HTMLResponse
import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager

import uvicorn
from starlette.concurrency import run_in_threadpool
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from telethon import TelegramClient, errors, types, utils
from telethon.sessions import MemorySession

BLOCK = 512 * 1024
log = logging.getLogger("uvicorn.error")


import secrets
import hmac
import uuid
import psycopg
from psycopg.rows import dict_row
from fastapi import Depends
from pydantic import BaseModel, Field
from contextlib import contextmanager

SCHEMA = """CREATE TABLE IF NOT EXISTS cult_links_v2 (
    ref TEXT PRIMARY KEY, channel BIGINT NOT NULL, post INTEGER NOT NULL,
    document BIGINT NOT NULL, filename TEXT NOT NULL, signing_key BYTEA NOT NULL,
    size BIGINT NOT NULL, enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(channel,post,document,filename))"""


@contextmanager
def db():
    try:
        with psycopg.connect(
            os.environ["LINK_DATABASE_URL"],
            connect_timeout=12,
            row_factory=dict_row,
            prepare_threshold=None,
        ) as conn:
            yield conn
    except psycopg.Error as exc:
        log.warning("Registry unavailable (%s)", type(exc).__name__)
        raise HTTPException(503, "Link database unavailable") from None


def setup(channel_id):
    key = os.environ["LINK_ADMIN_KEY"].strip()
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise RuntimeError("Set LINK_ADMIN_KEY using Setup.cmd")
    app.state.admin = key
    app.state.channel = channel_id
    with db() as conn:
        conn.execute(SCHEMA)
        conn.execute(
            "ALTER TABLE cult_links_v2 ADD COLUMN IF NOT EXISTS page_title TEXT, ADD COLUMN IF NOT EXISTS poster_url TEXT"
        )


def admin(request: Request):
    supplied = request.headers.get("Authorization", "").encode()
    if not hmac.compare_digest(supplied, ("Bearer " + app.state.admin).encode()):
        raise HTTPException(403, "Generator authorization failed")


def signature(row):
    payload = "\n".join(
        str(row[k]) for k in ("ref", "channel", "post", "document", "filename")
    )
    return hmac.digest(bytes(row["signing_key"]), payload.encode(), "sha256").hex()


def display(row):
    data = {
        k: row[k] for k in ("ref", "post", "filename", "enabled", "created", "size")
    }
    data["path"] = f"/p/{row['ref']}/{signature(row)}" if row["enabled"] else None
    return data


class NewLink(BaseModel):
    post: int = Field(strict=True, ge=1, le=2147483647)
    filename: str = Field(max_length=180)
    title: str | None = Field(default=None, max_length=140)
    poster: str | None = Field(default=None, max_length=400)


class Toggle(BaseModel):
    enabled: bool = Field(strict=True)


def register(post, filename, document, size, title, poster):
    with db() as conn:
        row = conn.execute(
            """INSERT INTO cult_links_v2
          (ref,channel,post,document,filename,signing_key,size,page_title,poster_url)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
          ON CONFLICT(channel,post,document,filename) DO UPDATE SET size=EXCLUDED.size,
          page_title=COALESCE(EXCLUDED.page_title,cult_links_v2.page_title),
          poster_url=COALESCE(EXCLUDED.poster_url,cult_links_v2.poster_url)
          RETURNING *""",
            (
                uuid.uuid4().hex,
                app.state.channel,
                post,
                document,
                filename,
                secrets.token_bytes(32),
                size,
                title,
                poster,
            ),
        ).fetchone()
        if not row["enabled"]:
            raise HTTPException(
                409, "Disabled link. Find the message in Link Manager to enable it."
            )
        return display(row)


def resolve(ref, mac, filename):
    if re.fullmatch("[a-f0-9]{32}", ref) and re.fullmatch("[a-f0-9]{64}", mac):
        with db() as conn:
            row = conn.execute(
                "SELECT * FROM cult_links_v2 WHERE ref=%s AND channel=%s AND enabled",
                (ref, app.state.channel),
            ).fetchone()
        if (
            row
            and (filename is None or row["filename"] == filename)
            and hmac.compare_digest(signature(row), mac)
        ):
            return row
    raise HTTPException(404, "Link not available")


@asynccontextmanager
async def lifespan(app):
    channel_id = int(os.environ["OWNER_ID"].strip())
    if not -2000000000000 < channel_id < -1000000000000:
        raise ValueError("OWNER_ID must be a marked channel ID beginning with -100")
    await asyncio.to_thread(setup, channel_id)
    client = TelegramClient(
        MemorySession(),
        int(os.environ["API_ID"]),
        os.environ["API_HASH"].strip(),
        receive_updates=False,
        flood_sleep_threshold=0,
        request_retries=2,
    )
    app.state.client = client
    stage = "bot login"
    try:
        try:
            async with asyncio.timeout(45):
                await client.start(bot_token=os.environ["BOT_TOKEN"].strip())
                me = await client.get_me()
                stage = "verify @CultFilesbot identity"
                if (
                    not me
                    or not me.bot
                    or (me.username or "").lower() != "cultfilesbot"
                ):
                    raise RuntimeError("Unexpected bot")
                stage = "channel lookup"
                channel = await client.get_entity(channel_id)
                if (
                    not isinstance(channel, types.Channel)
                    or utils.get_peer_id(channel) != channel_id
                    or channel.left
                ):
                    raise RuntimeError("Channel unavailable")
                if getattr(channel, "noforwards", False):
                    stage = "channel has protected content"
                    raise RuntimeError("Protected content")
                app.state.peer = utils.get_input_peer(channel)
        except Exception as exc:
            raise RuntimeError(
                f"Startup failed during {stage}: {type(exc).__name__}"
            ) from None
        log.info("@CultFilesbot verified. Channel resolved. Signed links v3 ready.")
        yield
    finally:
        await client.disconnect()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.api_route("/", methods=["GET", "HEAD"])
async def status():
    connected = app.state.client.is_connected()
    if not connected:
        raise HTTPException(503, "Telegram disconnected")
    return {
        "status": "ready",
        "bot": "@CultFilesbot",
        "telegram_connected": True,
        "channel_resolved_at_startup": True,
        "links": "signed-v3",
    }


def interval(header, size):
    if header is None:
        return 0, size - 1
    m = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header.strip(), re.I)
    if m:
        a, b = m.groups()
        start = int(a) if a else max(0, size - int(b or 0))
        end = min(size - 1, int(b)) if a and b else size - 1
        if 0 <= start <= end < size:
            return start, end
    raise HTTPException(
        416, "Invalid range", headers={"Content-Range": f"bytes */{size}"}
    )


async def chunks(client, msg, start, end):
    offset = start // BLOCK * BLOCK
    skip = start - offset
    remaining = end - start + 1
    stream = client.iter_download(msg, offset=offset, request_size=BLOCK)
    try:
        async for block in stream:
            data = bytes(block[skip : skip + remaining])
            skip = 0
            remaining -= len(data)
            if data:
                yield data
            if remaining == 0:
                return
        raise IOError("Telegram stream ended early")
    finally:
        await stream.close()


async def fetch_message(msg_id: int):
    client = app.state.client
    try:
        msg = await asyncio.wait_for(
            client.get_messages(app.state.peer, ids=msg_id), timeout=20
        )
    except errors.FloodWaitError as exc:
        raise HTTPException(
            429, "Retry later", headers={"Retry-After": str(exc.seconds)}
        ) from None
    except Exception as exc:
        log.warning("Message lookup failed: %s", type(exc).__name__)
        raise HTTPException(503, "Telegram lookup unavailable") from None
    if (
        not msg
        or getattr(msg, "noforwards", False)
        or not isinstance(msg.media, types.MessageMediaDocument)
        or not msg.document
        or not msg.document.size
    ):
        raise HTTPException(404, "No downloadable file")
    return msg


@app.post("/manage/links", dependencies=[Depends(admin)])
async def issue(body: NewLink):
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*\.(mp4|mkv|webm|mov)", body.filename
    ):
        raise HTTPException(400, "Choose a simple video filename")
    msg = await fetch_message(body.post)
    return await run_in_threadpool(
        register,
        body.post,
        body.filename,
        msg.document.id,
        msg.document.size,
        body.title,
        body.poster if poster_ok(body.poster) else None,
    )


@app.get("/manage/links", dependencies=[Depends(admin)])
def listing(post: int | None = None, page: int = 1):
    if page < 1 or page > 100000 or (post is not None and not 1 <= post <= 2147483647):
        raise HTTPException(400, "Check the message ID or page")
    with db() as conn:
        where = "channel=%s" + (" AND post=%s" if post else "")
        args = [app.state.channel] + ([post] if post else []) + [(page - 1) * 20]
        rows = conn.execute(
            "SELECT * FROM cult_links_v2 WHERE "
            + where
            + " ORDER BY created DESC, ref LIMIT 21 OFFSET %s",
            args,
        ).fetchall()
    return {"items": [display(row) for row in rows[:20]], "more": len(rows) > 20}


@app.patch("/manage/links/{ref}", dependencies=[Depends(admin)])
def toggle(ref: str, body: Toggle):
    with db() as conn:
        row = conn.execute(
            "UPDATE cult_links_v2 SET enabled=%s WHERE ref=%s AND channel=%s RETURNING *",
            (body.enabled, ref, app.state.channel),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Unknown link")
        return display(row)


def poster_ok(value):
    return bool(
        value
        and re.fullmatch(
            r"https://image\.tmdb\.org/t/p/(?:w[0-9]+|original)/[A-Za-z0-9_-]+\.(?:jpg|png|webp)",
            value,
        )
    )


@app.api_route("/p/{ref}/{mac}", methods=["GET", "HEAD"])
def landing(ref: str, mac: str):
    row = resolve(ref, mac, None)
    filename = row["filename"]
    label, ext = filename.rsplit(".", 1)
    pieces = label.split(".")
    quality = (
        pieces.pop() if pieces[-1] in {"480p", "720p", "1080p", "2160p", "4K"} else ""
    )
    episode = pieces.pop() if pieces and re.fullmatch(r"S\d+E\d+", pieces[-1]) else ""
    year = (
        pieces.pop() if len(pieces) > 1 and re.fullmatch(r"\d{4}", pieces[-1]) else ""
    )
    title = escape(row.get("page_title") or " ".join(pieces) or label)
    image = row.get("poster_url")
    art = f'<img alt="" src="{escape(image)}">' if poster_ok(image) else ""
    size = row["size"]
    amount = f"{size/2**30:.2f} GiB" if size >= 2**30 else f"{size/2**20:.2f} MiB"
    facts = " &nbsp; · &nbsp; ".join(
        filter(None, [year, episode, quality, escape(ext.upper()), amount])
    )
    action = escape(f"/d/{ref}/{mac}/{filename}")
    page = (
        """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>"""
        + title
        + """ | Cult Cinemas</title>
<style>
*{box-sizing:border-box}body{margin:0;color:#f9f8fa;background:radial-gradient(ellipse at 20% 35%,#351421,transparent 58%),#090a0f;font:16px/1.5 system-ui,sans-serif;min-height:100svh;display:grid;place-items:center;padding:4vw}
main{width:min(820px,100%);min-width:0}header{font-weight:900;letter-spacing:.18em;font-size:16px;margin:0 0 24px}header span{color:#ff5064}article{display:flex;align-items:center;gap:clamp(24px,4vw,52px);padding:clamp(22px,4vw,46px);border:1px solid #ffffff22;border-radius:23px;background:linear-gradient(125deg,#231e28,#12141b 70%);box-shadow:0 24px 85px #0006}
figure{background:linear-gradient(30deg,#471e2c,#111523);box-shadow:0 12px 32px #0006;overflow:hidden;margin:0;flex:0 0 35%;aspect-ratio:2/3;border-radius:12px;position:relative;display:grid;place-items:center;color:#ff6d7b;font-weight:900;font-size:42px;letter-spacing:-.06em}
img{width:100%;height:100%;object-fit:cover;position:absolute;inset:0}section{min-width:0;flex:1}small{color:#ff8c98;font-weight:700;letter-spacing:.2em;font-size:11px}h1{font-size:clamp(28px,4.6vw,46px);line-height:1.09;letter-spacing:-.04em;margin:12px 0 16px;overflow-wrap:anywhere}p{color:#d0cdd8;font-size:15px}form{margin:30px 0 14px}button{cursor:pointer;display:flex;width:100%;justify-content:center;align-items:center;gap:12px;padding:16px;border:none;border-radius:11px;background:#e33149;color:white;font:bold 17px system-ui}button:hover{background:#bf203b}button:focus-visible{outline:3px solid white;outline-offset:4px}aside,footer{color:#aaa9b7;font-size:12px;overflow-wrap:anywhere}footer{margin:24px 0;text-align:center}
@media(max-width:620px){main{text-align:center}article{flex-direction:column}figure{width:min(48vw,190px);flex:none}section{width:100%}form{margin-top:20px}header{margin-top:14px}}
</style><main><header><span>CULT</span> CINEMAS</header>
<article><figure aria-hidden="true">CC"""
        + art
        + """</figure><section><small>FILE DOWNLOAD</small>
<h1>"""
        + title
        + """</h1><p>"""
        + facts
        + """</p>
<form action='"""
        + action
        + """' method="get"><button type="submit">
<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/></svg>Download</button></form>
<aside>"""
        + escape(filename)
        + """</aside></section></article>
<footer>Only share files you have permission to distribute.</footer></main></html>"""
    )
    return HTMLResponse(
        page,
        headers={
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow, noarchive",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src https://image.tmdb.org; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.api_route("/d/{ref}/{mac}/{file_name}", methods=["GET", "HEAD"])
async def download(request: Request, ref: str, mac: str, file_name: str):
    row = await run_in_threadpool(resolve, ref, mac, file_name)
    client = app.state.client
    msg = await fetch_message(row["post"])
    if msg.document.id != row["document"] or msg.document.size != row["size"]:
        raise HTTPException(410, "The original file changed")
    size = msg.document.size
    tag = f'"{msg.document.id}-{size}"'
    header = request.headers.get("range") if request.method == "GET" else None
    if request.headers.get("if-range", tag) != tag:
        header = None
    start, end = interval(header, size)
    headers = {
        "Content-Disposition": f'attachment; filename="{file_name}"',
        "Content-Length": str(end - start + 1),
        "Content-Type": "application/octet-stream",
        "Accept-Ranges": "bytes",
        "ETag": tag,
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if request.method == "HEAD":
        return Response(headers=headers)
    if header:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        chunks(client, msg, start, end),
        headers=headers,
        status_code=206 if header else 200,
    )


if __name__ == "__main__":
    uvicorn.run(
        app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")), access_log=False
    )
