"""memebot — Telegram bot that archives media from URLs via yt-dlp.

Flow: user posts a URL in the allowed chat -> bot asks for a filename -> asks for a
format (webm/mp4/mp3) -> downloads into MEME_DIR, one at a time, and confirms.
"""

import asyncio
import os
import re
from glob import glob
from pathlib import Path
from urllib.parse import quote

import yt_dlp
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

# --- config (from systemd EnvironmentFile / process env) --------------------


def _bot_token() -> str:
    """Prefer the systemd-provided credential; fall back to the env var.

    systemd sets CREDENTIALS_DIRECTORY (a 0400 tmpfs) when the unit declares
    LoadCredentialEncrypted=bot_token:... — this keeps the token out of the
    process environment (and thus out of /proc/<pid>/environ, `systemctl show`,
    and inherited ffmpeg/yt-dlp subprocesses).
    """
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        cred = Path(cred_dir) / "bot_token"
        if cred.exists():
            return cred.read_text().strip()
    return os.environ["TELEGRAM_BOT_TOKEN"]


TOKEN = _bot_token()
CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"])
MEME_DIR = os.environ["MEME_DIR"]
FFMPEG = "/usr/bin/ffmpeg"
# Optional Netscape-format cookies file (e.g. for public Instagram posts that
# yt-dlp can't fetch anonymously). If it doesn't exist, downloads run without cookies.
COOKIES_FILE = os.environ.get(
    "COOKIES_FILE", str(Path(__file__).resolve().parent / "cookies.txt")
)
# Public base URL that serves MEME_DIR (no trailing slash). The download filename
# is appended to build a shareable link sent after the success message.
BASE_URL = os.environ.get("BASE_URL", "https://sami.httpster.io/memes")

# --- conversation states ----------------------------------------------------

WAIT_NAME, WAIT_FORMAT = range(2)

URL_RE = re.compile(r"https?://\S+")
SANITISE_RE = re.compile(r"[^A-Za-z0-9\-_. ]")

# --- yt-dlp format definitions ----------------------------------------------

FORMATS = {
    "mp4": {
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
    },
    "webm": {
        "format": "bestvideo[ext=webm]+bestaudio[ext=webm]/best[ext=webm]/best",
        "merge_output_format": "webm",
    },
    "mp3": {
        "format": "bestaudio/best",
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }
        ],
    },
}

# Module-level download queue and per-user cancellation set, populated at startup.
queue: "asyncio.Queue[dict]" = None  # type: ignore[assignment]
cancelled: set[int] = set()


# --- helpers ----------------------------------------------------------------


def sanitise(name: str) -> str:
    """Strip junk chars, spaces -> underscores; fall back to 'meme' if empty."""
    name = SANITISE_RE.sub("", name.strip())
    name = name.replace(" ", "_")
    return name or "meme"


def unique_stem(stem: str, ext: str) -> str:
    """Return a stem whose `<stem>.<ext>` does not yet exist in MEME_DIR."""
    if not os.path.exists(os.path.join(MEME_DIR, f"{stem}.{ext}")):
        return stem
    n = 1
    while os.path.exists(os.path.join(MEME_DIR, f"{stem}_{n}.{ext}")):
        n += 1
    return f"{stem}_{n}"


def fmt_duration(seconds) -> str | None:
    """Format a duration in seconds as mm:ss, or None if unavailable."""
    if not seconds:
        return None
    seconds = int(seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def probe(url: str) -> dict:
    """Blocking metadata-only extract (no download). Returns the info dict."""
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def available_formats(info: dict) -> list[str]:
    """Which of webm/mp4/mp3 the source can actually produce, in display order."""
    fmts = info.get("formats") or [info]
    has_video = lambda ext: any(  # noqa: E731
        f.get("ext") == ext and f.get("vcodec") not in (None, "none") for f in fmts
    )
    has_audio = any(f.get("acodec") not in (None, "none") for f in fmts)
    out = []
    if has_video("webm"):
        out.append("webm")
    if has_video("mp4"):
        out.append("mp4")
    if has_audio:  # mp3 is extracted/transcoded, so any audio track qualifies
        out.append("mp3")
    return out


def do_download(url: str, stem: str, fmt: str) -> dict:
    """Blocking yt-dlp download. Returns the info dict. Runs in a thread."""
    opts = {
        "outtmpl": os.path.join(MEME_DIR, stem + ".%(ext)s"),
        "ffmpeg_location": FFMPEG,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        **FORMATS[fmt],
    }
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=True)


# --- download worker --------------------------------------------------------


async def worker(app: Application) -> None:
    """Single consumer: process queued downloads strictly one at a time."""
    loop = asyncio.get_running_loop()
    while True:
        job = await queue.get()
        try:
            if job["user_id"] in cancelled:
                cancelled.discard(job["user_id"])
                continue
            try:
                info = await loop.run_in_executor(
                    None, do_download, job["url"], job["stem"], job["fmt"]
                )
            except Exception as exc:  # noqa: BLE001 - surface any yt-dlp error
                await app.bot.send_message(
                    job["chat_id"], f"Failed: {exc}"
                )
                continue

            matches = glob(os.path.join(MEME_DIR, glob_escape(job["stem"]) + ".*"))
            filename = os.path.basename(matches[0]) if matches else f"{job['stem']}.{job['fmt']}"
            duration = fmt_duration((info or {}).get("duration"))
            text = f"Done: `{filename}`"
            if duration:
                text += f" ({duration})"
            await app.bot.send_message(job["chat_id"], text, parse_mode="Markdown")
            await app.bot.send_message(
                job["chat_id"],
                f"{BASE_URL}/{quote(filename)}",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        finally:
            queue.task_done()


def glob_escape(stem: str) -> str:
    """Escape glob metacharacters in a stem so the `.*` glob matches literally."""
    return re.sub(r"([\[\]*?])", r"[\1]", stem)


# --- conversation handlers --------------------------------------------------


async def on_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    match = URL_RE.search(update.message.text or "")
    if not match:
        return ConversationHandler.END
    context.user_data["url"] = match.group(0)
    await update.message.reply_text("What should I call this file? (no extension)")
    return WAIT_NAME


async def on_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["stem"] = sanitise(update.message.text or "")
    status = await update.message.reply_text("Checking available formats...")
    loop = asyncio.get_running_loop()
    try:
        info = await loop.run_in_executor(None, probe, context.user_data["url"])
    except Exception as exc:  # noqa: BLE001 - surface any yt-dlp error
        await status.edit_text(f"Failed: {exc}")
        return ConversationHandler.END

    formats = available_formats(info)
    if not formats:
        await status.edit_text("Failed: no downloadable media found at that URL.")
        return ConversationHandler.END

    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f, callback_data=f) for f in formats]]
    )
    await status.edit_text("Format?", reply_markup=keyboard)
    return WAIT_FORMAT


async def on_format(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    fmt = query.data
    stem = unique_stem(context.user_data["stem"], fmt)
    await query.edit_message_text(f"Downloading `{stem}.{fmt}`...", parse_mode="Markdown")
    await queue.put(
        {
            "url": context.user_data["url"],
            "stem": stem,
            "fmt": fmt,
            "chat_id": query.message.chat_id,
            "user_id": query.from_user.id,
        }
    )
    context.user_data.clear()
    return ConversationHandler.END


async def on_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cancelled.add(update.effective_user.id)
    context.user_data.clear()
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


# --- startup ----------------------------------------------------------------


async def post_init(app: Application) -> None:
    global queue
    queue = asyncio.Queue()
    # Keep a reference so the worker task isn't garbage-collected.
    app.bot_data["worker"] = asyncio.create_task(worker(app))


def main() -> None:
    app = Application.builder().token(TOKEN).post_init(post_init).build()

    # filters.UpdateType.MESSAGE excludes edited messages — Telegram edits a link
    # message to attach its preview, which would otherwise fire handlers a 2nd time.
    in_chat = filters.Chat(chat_id=CHAT_ID) & filters.UpdateType.MESSAGE
    conv = ConversationHandler(
        entry_points=[MessageHandler(in_chat & filters.Regex(URL_RE), on_url)],
        states={
            # Exclude URLs so a link is never consumed as a filename — it should
            # (re)start the flow via the entry point instead.
            WAIT_NAME: [
                MessageHandler(
                    in_chat & filters.TEXT & ~filters.COMMAND & ~filters.Regex(URL_RE),
                    on_name,
                )
            ],
            WAIT_FORMAT: [CallbackQueryHandler(on_format)],
        },
        fallbacks=[CommandHandler("cancel", on_cancel, filters=in_chat)],
        per_user=True,
        per_chat=True,
        # A new URL always restarts the flow, even if a previous one was left
        # hanging in WAIT_NAME/WAIT_FORMAT.
        allow_reentry=True,
    )
    app.add_handler(conv)
    app.run_polling()


if __name__ == "__main__":
    main()
