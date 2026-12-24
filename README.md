# dxglgram

Telegram Business message archive with a Telegram Mini App dashboard. Backend: FastAPI + Neon PostgreSQL.

## What Telegram allows

The bot archives messages only after the account owner explicitly connects it through Telegram Business and grants access to selected chats. Telegram sends business_message, edited_business_message, and deleted_business_messages updates. A deletion update contains message IDs, not the deleted message body or media. dxglgram can show the original only if it was received and stored before deletion. It cannot recover messages from before connection, inaccessible chats, or self-destructing media Telegram does not expose.

## Features

- Telegram Business connection lifecycle and selected-chat permissions
- Archive text, captions, photos, videos, animations, voice notes, video notes, audio, documents and stickers when included in updates
- Edited-message before/after snapshots
- Deleted-message markers linked to previously archived content
- Telegram Mini App authentication using initData HMAC validation
- Search, chat filter, deleted/edited/media tabs, statistics and responsive dark dashboard
- Neon PostgreSQL persistence (no ephemeral SQLite database)

## Setup

1. Create a bot with @BotFather and enable Business Mode.
2. Create a Neon project/database and copy its pooled or direct PostgreSQL connection string.
3. Deploy this repository to Render using render.yaml.
4. Set BOT_TOKEN, DATABASE_URL, WEBHOOK_URL, WEBAPP_URL, OWNER_IDS and BOT_USERNAME in Render environment variables. Use a strong WEBHOOK_SECRET.
5. WEBHOOK_URL must be https://YOUR-SERVICE.onrender.com/webhook and WEBAPP_URL must be https://YOUR-SERVICE.onrender.com.
6. In BotFather configure the bot's Main Mini App URL to WEBAPP_URL.
7. In Telegram Business settings connect dxglgram, select the chats it may access, and grant message access and permission to send messages on behalf of the business account (`can_reply`).
8. Open the bot and press Start, then open the Mini App.

## Local development

Python 3.11+: create a virtual environment, install requirements.txt, configure environment variables from .env.example, then run `uvicorn app:app --reload`. Telegram requires a public HTTPS webhook URL. Do not commit .env or publish DATABASE_URL / BOT_TOKEN.

## Privacy

Only the account that owns a Telegram Business connection can access its archive. The Mini App verifies Telegram initData on every API request. Archive only conversations for which you have permission and an appropriate basis to retain the content.


## Automatic replies

The Mini App has a separate **Автоответчик** tab. Enable it, edit the default away message, configure a per-chat cooldown, and add up to 50 command/keyword/contains/exact-match rules. Template tags: `{first_name}`, `{last_name}`, `{full_name}`, `{username}`, `{owner_name}`, `{owner_username}`, `{chat_title}`, `{date}`, `{time}`. Rules and settings are stored in Neon. Replies are sent through the connected Telegram Business account and require `can_reply`; the default state is OFF.
