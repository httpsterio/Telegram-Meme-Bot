# memebot

Telegram bot that downloads media from URLs with yt-dlp and saves it to a local folder.

## How it works

Post a link in the allowed chat. The bot asks for a filename, then shows the formats
that link actually supports (`webm` / `mp4` / `mp3`). Pick one and it downloads the file
into `MEME_DIR`, then replies with the result and a link to the file.

- Only responds in the chat set by `TELEGRAM_CHAT_ID`; ignores everything else.
- Downloads run one at a time; extra links queue up.
- `/cancel` aborts the current flow.

## Setup

1. **Create the bot.** Message [@BotFather](https://t.me/BotFather), send `/newbot`,
   follow the prompts, copy the token it gives you.

2. **Get the chat ID.** Add the bot to your group, send a message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `chat.id` (groups are
   negative, e.g. `-1001234567890`).

3. **Config.** Copy `.env.example` to `.env` and fill in `TELEGRAM_CHAT_ID` and `MEME_DIR`.

4. **Token.** Store it as a systemd encrypted credential (keeps it out of the environment):
   ```bash
   sudo mkdir -p /etc/memebot
   printf '%s' '<TOKEN>' | sudo systemd-creds encrypt --name=bot_token - /etc/memebot/bot_token.cred
   ```
   For a manual run instead, just put `TELEGRAM_BOT_TOKEN=<TOKEN>` in `.env`.

5. **Install deps and run.**
   ```bash
   uv sync
   sudo cp memebot.service /etc/systemd/system/
   sudo systemctl enable --now memebot
   ```

   Manual run: `uv run python bot.py`

## cookies.txt

Some sites won't download anonymously from a server. Put a Netscape-format `cookies.txt`
in the project root and yt-dlp uses it automatically; without it, downloads run
anonymously.

- **Instagram** needs it. Export `cookies.txt` from a logged-in browser (e.g. the
  "Get cookies.txt LOCALLY" extension) and copy it over. Session cookies expire every
  few weeks — re-export when downloads start failing.
- YouTube, X/Twitter, TikTok, Reddit, etc. generally work without it.

## Requirements

`ffmpeg` (merging/mp3), `yt-dlp`, `uv`, Python 3.11+.
