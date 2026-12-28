"""CULT CINEMAS: public downloads for explicitly published Telegram posts."""
import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from telethon import TelegramClient, errors, types, utils
from telethon.sessions import MemorySession

BLOCK = 512 * 1024
log = logging.getLogger("uvicorn.error")


def allowed_ids(raw):
    if not raw.strip():
        return set()
    parts = [x.strip() for x in raw.split(",")]
    if not all(re.fullmatch(r"[1-9][0-9]{0,9}", x) and int(x) <= 2147483647 for x in parts):
        raise ValueError("ALLOWED_MESSAGE_IDS must be comma-separated positive message numbers")
    return set(map(int, parts))


@asynccontextmanager
async def lifespan(app):
    channel_id = int(os.environ["OWNER_ID"].strip())
    if not -2000000000000 < channel_id < -1000000000000:
        raise ValueError("OWNER_ID must be a marked channel ID beginning with -100")
    app.state.allowed = allowed_ids(os.getenv("ALLOWED_MESSAGE_IDS", ""))
    client = TelegramClient(MemorySession(), int(os.environ["API_ID"]),
                            os.environ["API_HASH"].strip(), receive_updates=False,
                            flood_sleep_threshold=0, request_retries=2)
    app.state.client = client
    stage = "bot login"
    try:
        try:
            async with asyncio.timeout(45):
                await client.start(bot_token=os.environ["BOT_TOKEN"].strip())
                me = await client.get_me()
                stage = "verify @CultFilesbot identity"
                if not me or not me.bot or (me.username or "").lower() != "cultfilesbot":
                    raise RuntimeError("Unexpected bot")
                stage = "channel lookup"
                channel = await client.get_entity(channel_id)
                if not isinstance(channel, types.Channel) or utils.get_peer_id(channel) != channel_id or channel.left:
                    raise RuntimeError("Channel unavailable")
                if getattr(channel, "noforwards", False):
                    stage = "channel has protected content"
                    raise RuntimeError("Protected content")
                app.state.peer = utils.get_input_peer(channel)
        except Exception as exc:
            raise RuntimeError(f"Startup failed during {stage}: {type(exc).__name__}") from None
        log.info("@CultFilesbot verified. Channel resolved. Published IDs: %d", len(app.state.allowed))
        yield
    finally:
        await client.disconnect()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.api_route("/", methods=["GET", "HEAD"])
async def status():
    connected = app.state.client.is_connected()
    if not connected:
        raise HTTPException(503, "Telegram disconnected")
    return {"status": "ready", "bot": "@CultFilesbot", "telegram_connected": True,
            "channel_resolved_at_startup": True, "published_id_count": len(app.state.allowed)}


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
    raise HTTPException(416, "Invalid range", headers={"Content-Range": f"bytes */{size}"})


async def chunks(client, msg, start, end):
    offset = start // BLOCK * BLOCK
    skip = start - offset
    remaining = end - start + 1
    stream = client.iter_download(msg, offset=offset, request_size=BLOCK)
    try:
        async for block in stream:
            data = bytes(block[skip:skip + remaining])
            skip = 0
            remaining -= len(data)
            if data:
                yield data
            if remaining == 0:
                return
        raise IOError("Telegram stream ended early")
    finally:
        await stream.close()


@app.api_route("/download/{msg_id}/{file_name}", methods=["GET", "HEAD"])
async def download(request: Request, msg_id: int, file_name: str):
    if msg_id not in app.state.allowed:
        raise HTTPException(404, "File not published")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._ -]{0,190}\.(?i:mp4|mkv|webm|mov)", file_name):
        raise HTTPException(400, "Use a simple video filename")
    client = app.state.client
    try:
        msg = await asyncio.wait_for(client.get_messages(app.state.peer, ids=msg_id), timeout=20)
    except errors.FloodWaitError as exc:
        raise HTTPException(429, "Retry later", headers={"Retry-After": str(exc.seconds)}) from None
    except Exception as exc:
        log.warning("Message lookup failed: %s", type(exc).__name__)
        raise HTTPException(503, "Telegram lookup unavailable") from None
    if (not msg or getattr(msg, "noforwards", False)
            or not isinstance(msg.media, types.MessageMediaDocument)
            or not msg.document or not msg.document.size):
        raise HTTPException(404, "No downloadable file")
    size = msg.document.size
    tag = f'"{msg.document.id}-{size}"'
    header = request.headers.get("range") if request.method == "GET" else None
    if request.headers.get("if-range", tag) != tag:
        header = None
    start, end = interval(header, size)
    headers = {"Content-Disposition": f'attachment; filename="{file_name}"',
               "Content-Length": str(end - start + 1), "Content-Type": "application/octet-stream",
               "Accept-Ranges": "bytes", "ETag": tag, "Cache-Control": "private, no-store",
               "X-Content-Type-Options": "nosniff"}
    if request.method == "HEAD":
        return Response(headers=headers)
    if header:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(client, msg, start, end), headers=headers,
                             status_code=206 if header else 200)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
