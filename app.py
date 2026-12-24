import difflib
import os, json, hmac, hashlib, time, urllib.parse, logging, mimetypes, html
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from contextlib import contextmanager
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # Avoid logging Telegram API URLs containing the bot token
log = logging.getLogger("autpserv")
TOKEN=os.getenv("BOT_TOKEN",""); WEBHOOK_SECRET=os.getenv("WEBHOOK_SECRET","")
WEBAPP_URL=os.getenv("WEBAPP_URL",""); DATABASE_URL=os.getenv("DATABASE_URL","")
BOT_USERNAME=os.getenv("BOT_USERNAME","").lstrip("@")
OWNER_IDS={int(x.strip()) for x in os.getenv("OWNER_IDS","").split(",") if x.strip().isdigit()}
API=f"https://api.telegram.org/bot{TOKEN}"
EMOJI_SET_NAME="matrixmod_emoji_v1_by_MatrixGram_bot"
CUSTOM_EMOJI={}
app=FastAPI(title="dxglgram")
app.mount("/static",StaticFiles(directory="static"),name="static")

class DB:
    def __init__(self, conn): self.conn = conn
    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s"), params)

@contextmanager
def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is required. Configure the Neon connection string.")
    with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
        yield DB(conn)

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS connections (
            id TEXT PRIMARY KEY, owner_id BIGINT NOT NULL, username TEXT, first_name TEXT,
            enabled BOOLEAN NOT NULL DEFAULT FALSE, rights JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at BIGINT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS chats (
            id BIGINT NOT NULL, owner_id BIGINT NOT NULL, title TEXT, username TEXT, type TEXT,
            last_at BIGINT, avatar_file_id TEXT, first_name TEXT, last_name TEXT,
            PRIMARY KEY(id, owner_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS messages (
            id BIGINT NOT NULL, chat_id BIGINT NOT NULL, owner_id BIGINT NOT NULL,
            sender_id BIGINT, sender_name TEXT, sender_username TEXT, date BIGINT NOT NULL,
            text TEXT, caption TEXT, media_type TEXT, file_id TEXT, file_unique_id TEXT,
            raw JSONB, status TEXT NOT NULL DEFAULT 'normal', edited_at BIGINT, deleted_at BIGINT,
            file_data BYTEA, mime_type TEXT, file_name TEXT, file_size BIGINT,
            PRIMARY KEY(id, chat_id, owner_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS edits (
            id BIGSERIAL PRIMARY KEY, message_id BIGINT NOT NULL, chat_id BIGINT NOT NULL,
            owner_id BIGINT NOT NULL, old_text TEXT, new_text TEXT, old_caption TEXT,
            new_caption TEXT, changed_at BIGINT NOT NULL)""")
        c.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS file_data BYTEA")
        c.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS mime_type TEXT")
        c.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS file_name TEXT")
        c.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS file_size BIGINT")
        c.execute("ALTER TABLE messages DROP COLUMN IF EXISTS transcript")
        c.execute("ALTER TABLE messages DROP COLUMN IF EXISTS transcription_status")
        c.execute("""CREATE TABLE IF NOT EXISTS notification_settings (owner_id BIGINT PRIMARY KEY, deleted BOOLEAN NOT NULL DEFAULT TRUE, edited BOOLEAN NOT NULL DEFAULT TRUE, deleted_media BOOLEAN NOT NULL DEFAULT TRUE, deleted_photo BOOLEAN NOT NULL DEFAULT TRUE, deleted_video BOOLEAN NOT NULL DEFAULT TRUE, deleted_voice BOOLEAN NOT NULL DEFAULT TRUE, one_time_media BOOLEAN NOT NULL DEFAULT TRUE, updated_at BIGINT NOT NULL DEFAULT 0)""")
        c.execute("ALTER TABLE notification_settings ADD COLUMN IF NOT EXISTS deleted_photo BOOLEAN NOT NULL DEFAULT TRUE")
        c.execute("ALTER TABLE notification_settings ADD COLUMN IF NOT EXISTS deleted_video BOOLEAN NOT NULL DEFAULT TRUE")
        c.execute("ALTER TABLE notification_settings ADD COLUMN IF NOT EXISTS deleted_voice BOOLEAN NOT NULL DEFAULT TRUE")
        c.execute("ALTER TABLE notification_settings DROP COLUMN IF EXISTS voice_transcription")
        c.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS avatar_file_id TEXT")
        c.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS first_name TEXT")
        c.execute("ALTER TABLE chats ADD COLUMN IF NOT EXISTS last_name TEXT")
        c.execute("CREATE INDEX IF NOT EXISTS idx_messages_owner_date ON messages(owner_id,date DESC)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_edits_lookup ON edits(owner_id,chat_id,message_id,changed_at DESC)")
        c.execute("""CREATE TABLE IF NOT EXISTS autoresponder_settings (
            owner_id BIGINT PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT FALSE,
            default_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            default_text TEXT NOT NULL DEFAULT 'Привет! 👋 Это автоматический помощник. Хозяин сейчас отошёл и скоро вернётся. Он увидит твоё сообщение и ответит, как только сможет.',
            cooldown_minutes INTEGER NOT NULL DEFAULT 1440,
            updated_at BIGINT NOT NULL DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS autoresponder_rules (
            id BIGSERIAL PRIMARY KEY,
            owner_id BIGINT NOT NULL,
            trigger_type TEXT NOT NULL DEFAULT 'command',
            trigger_value TEXT NOT NULL,
            reply_text TEXT NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            priority INTEGER NOT NULL DEFAULT 100,
            created_at BIGINT NOT NULL DEFAULT 0,
            updated_at BIGINT NOT NULL DEFAULT 0)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_autoresponder_rules_owner ON autoresponder_rules(owner_id,enabled,priority)")
        c.execute("ALTER TABLE autoresponder_settings ADD COLUMN IF NOT EXISTS schedule_enabled BOOLEAN NOT NULL DEFAULT FALSE")
        c.execute("ALTER TABLE autoresponder_settings ADD COLUMN IF NOT EXISTS schedule_timezone TEXT NOT NULL DEFAULT 'UTC'")
        c.execute("ALTER TABLE autoresponder_settings ADD COLUMN IF NOT EXISTS schedule_intervals JSONB NOT NULL DEFAULT '[]'::jsonb")
        c.execute("""CREATE TABLE IF NOT EXISTS autoresponder_reply_log (
            owner_id BIGINT NOT NULL,
            chat_id BIGINT NOT NULL,
            last_sent_at BIGINT NOT NULL,
            PRIMARY KEY(owner_id,chat_id))""")

async def tg(method,payload=None):
    if not TOKEN: return {"ok":False}
    async with httpx.AsyncClient(timeout=20) as client:
        r=await client.post(f"{API}/{method}",json=payload or {})
        return r.json()

def get_media(m):
    for key in ("photo","video","animation","voice","video_note","audio","document","sticker"):
        if key in m:
            x=m[key]
            if isinstance(x,list): x=x[-1]
            return key,x.get("file_id"),x.get("file_unique_id")
    return None,None,None

def notification_enabled(owner, event):
    columns={"deleted":"deleted","edited":"edited","deleted_media":"deleted_media","deleted_photo":"deleted_photo","deleted_video":"deleted_video","deleted_voice":"deleted_voice","one_time_media":"one_time_media"}
    column=columns.get(event)
    if not column: return True
    with db() as c:
        row=c.execute("SELECT "+column+" AS enabled FROM notification_settings WHERE owner_id=?",(owner,)).fetchone()
    return bool(row["enabled"]) if row else True

def owner_for_connection(cid):
    with db() as c:
        x=c.execute("SELECT owner_id FROM connections WHERE id=? AND enabled=TRUE",(cid,)).fetchone()
        return x["owner_id"] if x else None

def fmt_time(ts):
    try: return datetime.fromtimestamp(int(ts)).strftime('%d.%m.%Y %H:%M:%S')
    except Exception: return '—'

def sender_label(m):
    u=m.get('from',{})
    name=' '.join(filter(None,[u.get('first_name'),u.get('last_name')])) or 'Неизвестно'
    return f"{name} (@{u['username']})" if u.get('username') else name

def chat_label(chat):
    return chat.get('title') or ' '.join(filter(None,[chat.get('first_name'),chat.get('last_name')])) or 'Личный чат'

def custom_emoji_html(value):
    if not CUSTOM_EMOJI: return html.escape(str(value or "")), False
    source=str(value or "")
    replacements=[]
    for symbol,emoji_id in sorted(CUSTOM_EMOJI.items(),key=lambda item:len(item[0]),reverse=True):
        if not symbol: continue
        token=f"__SAVE_EMOJI_{len(replacements)}__"
        if symbol in source:
            source=source.replace(symbol,token)
            replacements.append((token,f'<tg-emoji emoji-id="{html.escape(str(emoji_id),quote=True)}">{html.escape(symbol)}</tg-emoji>'))
    escaped=html.escape(source)
    for token,tag in replacements: escaped=escaped.replace(token,tag)
    return escaped, bool(replacements)

async def send_notice(owner, text, limit=4096):
    rendered,has_custom=custom_emoji_html(text)
    payload={"chat_id":owner,"text":rendered[:limit]}
    if has_custom: payload["parse_mode"]="HTML"
    result=await tg("sendMessage",payload)
    if not result.get("ok") and payload.get("parse_mode"):
        result=await tg("sendMessage",{"chat_id":owner,"text":text[:limit]})
    return result

async def send_html_notice(owner, rendered, fallback, limit=4096):
    result=await tg("sendMessage",{"chat_id":owner,"text":rendered[:limit],"parse_mode":"HTML"})
    if not result.get("ok"):
        result=await tg("sendMessage",{"chat_id":owner,"text":fallback[:limit]})
    if not result.get("ok"):
        log.warning("Could not send HTML notice to owner %s: %s",owner,result.get("description","Telegram error"))
    return result

async def send_start_screen(user_id):
    global BOT_USERNAME
    if not BOT_USERNAME:
        me=await tg("getMe")
        if me.get("ok"):
            BOT_USERNAME=me["result"].get("username","")
    username="@"+BOT_USERNAME if BOT_USERNAME else "@your_bot_username"
    web_button={"text":"dxglgram","web_app":{"url":WEBAPP_URL}} if WEBAPP_URL else {"text":"dxglgram","url":"https://t.me/"+BOT_USERNAME}
    keyboard={"inline_keyboard":[
        [
            {"text":"Скопировать юзернейм","copy_text":{"text":username}},
            {"text":"Подключиться","url":"tg://settings/edit","style":"success"}
        ],
        [web_button],
        [{"text":"Открыть настройки автоответчика","web_app":{"url":WEBAPP_URL}}] if WEBAPP_URL else []
    ]}
    message=(
        "<b>dxglgram — ничего не пропадёт.</b>\n\n"
        "Сохраняем историю изменений и удалённых сообщений из подключённых чатов.\n\n"
        "• <b>7 изменённых сообщений</b> — история правок текста и подписей\n"
        "• <b>Одноразовые</b> — сохраняем медиа, если на него ответить\n"
        "• <b>Удалённые сообщения</b> — сохраняем доступный оригинал\n\n"
        "<b>Как подключить</b>\n"
        "<blockquote>1. Скопируйте юзернейм кнопкой ниже.\n"
        "2. Нажмите «Подключиться» → «Автоматизация чатов».\n"
        "3. Вставьте юзернейм, выберите dxglgram и разрешите доступ к сообщениям и отправку сообщений от имени аккаунта (can_reply).</blockquote>"
    )
    return await tg("sendMessage",{"chat_id":user_id,"text":message,"parse_mode":"HTML","reply_markup":keyboard})

async def notify_owner(owner, text, media_type=None, file_id=None, caption=None):
    if not owner: return
    body=text + (("\n\n"+caption) if caption else '')
    methods={'photo':('sendPhoto','photo'),'video':('sendVideo','video'),'animation':('sendAnimation','animation'),'voice':('sendVoice','voice'),'video_note':('sendVideoNote','video_note'),'audio':('sendAudio','audio'),'document':('sendDocument','document'),'sticker':('sendSticker','sticker')}
    if media_type in methods and file_id:
        method,key=methods[media_type]
        payload={'chat_id':owner,key:file_id}
        if media_type not in ('video_note','sticker'):
            rendered,has_custom=custom_emoji_html(body)
            payload['caption']=rendered[:1024]
            if has_custom: payload['parse_mode']='HTML'
        else:
            note=await send_notice(owner,body)
            if not note.get("ok"): log.warning('Could not send archive notice to owner %s: %s',owner,note.get('description','Telegram error'))
        result=await tg(method,payload)
        if not result.get('ok') and payload.get('parse_mode'):
            payload.pop('parse_mode',None); payload['caption']=body[:1024]
            result=await tg(method,payload)
    else:
        result=await send_notice(owner,body)
    if not result.get('ok'): log.warning('Could not notify owner %s: %s',owner,result.get('description','Telegram error'))

async def notify_deleted_media(owner, notice_html, notice_text, archived):
    """Send a quoted deletion context, then reply to it with the saved original media."""
    if not owner: return
    context = await send_html_notice(owner, notice_html, notice_text)
    if not context.get("ok"):
        log.warning("Could not send deletion context to owner %s", owner)
        return
    context_id = context.get("result", {}).get("message_id")
    media_type = archived.get("media_type")
    methods = {
        "photo": ("sendPhoto", "photo"), "video": ("sendVideo", "video"),
        "animation": ("sendAnimation", "animation"), "video_note": ("sendVideoNote", "video_note"),
        "voice": ("sendVoice", "voice"), "audio": ("sendAudio", "audio"),
        "document": ("sendDocument", "document"), "sticker": ("sendSticker", "sticker")
    }
    if media_type not in methods: return
    method, key = methods[media_type]
    data = bytes(archived["file_data"]) if archived.get("file_data") is not None else None
    if data:
        fields = {"chat_id": str(owner)}
        if context_id: fields["reply_parameters"] = json.dumps({"message_id": context_id})
        if media_type not in ("video_note", "sticker") and archived.get("caption"):
            fields["caption"] = str(archived["caption"])[:1024]
        filename = archived.get("file_name") or ("autpserv-" + media_type)
        mime = archived.get("mime_type") or "application/octet-stream"
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(f"{API}/{method}", data=fields, files={key: (filename, data, mime)})
            result = response.json()
    elif archived.get("file_id"):
        payload = {"chat_id": owner, key: archived["file_id"]}
        if context_id: payload["reply_parameters"] = {"message_id": context_id}
        if media_type not in ("video_note", "sticker") and archived.get("caption"):
            payload["caption"] = str(archived["caption"])[:1024]
        result = await tg(method, payload)
    else:
        log.warning("Deleted media has no retrievable file for owner %s", owner)
        return
    if not result.get("ok"):
        log.warning("Could not send deleted media as a reply: %s", result.get("description", "Telegram error"))

async def download_telegram_file(file_id):
    if not file_id: return None, None, None
    meta=await tg("getFile",{"file_id":file_id})
    if not meta.get("ok"):
        log.warning("getFile failed: %s",meta.get("description"))
        return None,None,None
    path=meta["result"].get("file_path","")
    if not path: return None,None,None
    url=f"https://api.telegram.org/file/bot{TOKEN}/{path}"
    async with httpx.AsyncClient(timeout=90) as client:
        response=await client.get(url)
    if response.status_code!=200: return None,None,None
    data=response.content
    if len(data)>20*1024*1024:
        log.warning("Media exceeds Bot API download limit; keeping Telegram file_id only")
        return None,response.headers.get("content-type"),os.path.basename(path)
    mime=response.headers.get("content-type")
    if not mime or mime=="application/octet-stream": mime=mimetypes.guess_type(path)[0] or mime
    mime=mime or "application/octet-stream"
    return data,mime,os.path.basename(path) or "media"

async def send_bytes_to_owner(owner, media_type, data, mime, filename, caption):
    if not owner or not data: return False
    methods={"photo":("sendPhoto","photo"),"video":("sendVideo","video"),"animation":("sendAnimation","animation"),"voice":("sendVoice","voice"),"video_note":("sendVideoNote","video_note"),"audio":("sendAudio","audio"),"document":("sendDocument","document"),"sticker":("sendDocument","document")}
    method,key=methods.get(media_type,("sendDocument","document"))
    if media_type in ("video_note","sticker"):
        note=await send_notice(owner,caption[:3500] if caption else "dxglgram сохранил одноразовое медиа.")
        if not note.get("ok"): log.warning("Could not send archive context: %s",note.get("description"))
    data_fields={"chat_id":str(owner)}
    if media_type not in ("video_note","sticker") and caption:
        rendered,has_custom=custom_emoji_html(caption)
        data_fields["caption"]=rendered[:1024]
        if has_custom: data_fields["parse_mode"]="HTML"
    upload_name=filename or ("saved_media"+(mimetypes.guess_extension(mime or "") or ".bin"))
    async with httpx.AsyncClient(timeout=90) as client:
        response=await client.post(f"{API}/{method}",data=data_fields,files={key:(upload_name,data,mime or "application/octet-stream")})
        result=response.json()
        if not result.get("ok") and data_fields.pop("parse_mode",None):
            data_fields["caption"]=caption[:1024]
            response=await client.post(f"{API}/{method}",data=data_fields,files={key:(upload_name,data,mime or "application/octet-stream")})
            result=response.json()
    if not result.get("ok"): log.warning("Could not send saved media to owner: %s",result.get("description"))
    return bool(result.get("ok"))

async def archive_replied_media(reply, chat, owner):
    media,fid,fuid=get_media(reply)
    if not media or not fid: return
    rid=reply.get("message_id")
    cid=chat.get("id")
    if rid is None or cid is None: return
    with db() as c:
        exists=c.execute("SELECT id FROM messages WHERE id=? AND chat_id=? AND owner_id=?",(rid,cid,owner)).fetchone()
    if exists: return
    data,mime,filename=await download_telegram_file(fid)
    sender=reply.get("from",{})
    name=" ".join(filter(None,[sender.get("first_name"),sender.get("last_name")])) or "Неизвестно"
    caption=reply.get("caption","")
    text=reply.get("text","")
    with db() as c:
        media_obj=reply.get(media) or {}
        if isinstance(media_obj,list): media_obj=media_obj[-1] if media_obj else {}
        c.execute("""INSERT INTO messages(id,chat_id,owner_id,sender_id,sender_name,sender_username,date,text,caption,media_type,file_id,file_unique_id,raw,status,file_data,mime_type,file_name,file_size)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'normal',?,?,?,?) ON CONFLICT(id,chat_id,owner_id) DO NOTHING""",
        (rid,cid,owner,sender.get("id"),name,sender.get("username"),reply.get("date",int(time.time())),text,caption,media,fid,fuid,Jsonb(reply),data,mime,filename,media_obj.get("file_size")))
    if data:
        where=chat_label(chat)
        when=fmt_time(reply.get("date"))
        who=name+(f" (@{sender['username']})" if sender.get("username") else "")
        note=f"Сохранено медиа из ответа\n\nЧат: {where}\nОт: {who}\nКогда: {when}\n\nОригинал сохранён в архив dxglgram."
        if notification_enabled(owner,"one_time_media"):
            await send_bytes_to_owner(owner,media,data,mime,filename,note)

async def save_message(m,edited=False):
    cid=m.get("business_connection_id"); owner=owner_for_connection(cid) if cid else None
    if not owner: return
    chat=m.get("chat",{}); sender=m.get("from",{}); mid=m.get("message_id"); chat_id=chat.get("id")
    if mid is None or chat_id is None: return
    media, fid, fuid=get_media(m); txt=m.get("text",""); cap=m.get("caption",""); now=int(time.time())
    media_obj=m.get(media) if media else {}
    if isinstance(media_obj,list): media_obj=media_obj[-1] if media_obj else {}
    file_size=media_obj.get("file_size") if isinstance(media_obj,dict) else None
    file_data,mime_type,file_name=await download_telegram_file(fid) if fid else (None,None,None)
    file_name=(media_obj.get("file_name") or file_name) if isinstance(media_obj,dict) else file_name
    mime_type=(media_obj.get("mime_type") or mime_type) if isinstance(media_obj,dict) else mime_type
    name=" ".join(filter(None,[sender.get("first_name"),sender.get("last_name")])) or "Неизвестно"
    chatname=chat.get("title") or " ".join(filter(None,[chat.get("first_name"),chat.get("last_name")])) or "Чат"
    with db() as c:
        c.execute("""INSERT INTO chats(id,owner_id,title,username,type,last_at,first_name,last_name)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id,owner_id) DO UPDATE SET title=excluded.title,username=excluded.username,last_at=excluded.last_at,first_name=excluded.first_name,last_name=excluded.last_name""",
        (chat_id,owner,chatname,chat.get("username"),chat.get("type","private"),m.get("date",now),chat.get("first_name"),chat.get("last_name")))
        if chat.get("type")=="private" and chat_id>0:
            existing=c.execute("SELECT avatar_file_id FROM chats WHERE id=? AND owner_id=?",(chat_id,owner)).fetchone()
            if existing and not existing["avatar_file_id"]:
                photos=await tg("getUserProfilePhotos",{"user_id":chat_id,"limit":1})
                try:
                    photo_id=photos["result"]["photos"][0][-1]["file_id"]
                    c.execute("UPDATE chats SET avatar_file_id=? WHERE id=? AND owner_id=?",(photo_id,chat_id,owner))
                except (KeyError,IndexError,TypeError):
                    pass
        old=c.execute("SELECT * FROM messages WHERE id=? AND chat_id=? AND owner_id=?",(mid,chat_id,owner)).fetchone()
        status=old["status"] if old else "normal"
        if edited and old:
            c.execute("INSERT INTO edits(message_id,chat_id,owner_id,old_text,new_text,old_caption,new_caption,changed_at) VALUES(?,?,?,?,?,?,?,?)",(mid,chat_id,owner,old["text"],txt,old["caption"],cap,now))
            status="edited"
        c.execute("""INSERT INTO messages(id,chat_id,owner_id,sender_id,sender_name,sender_username,date,text,caption,media_type,file_id,file_unique_id,raw,status,edited_at,file_data,mime_type,file_name,file_size)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id,chat_id,owner_id) DO UPDATE SET sender_id=excluded.sender_id,sender_name=excluded.sender_name,sender_username=excluded.sender_username,text=excluded.text,caption=excluded.caption,media_type=excluded.media_type,file_id=excluded.file_id,file_unique_id=excluded.file_unique_id,raw=excluded.raw,status=CASE WHEN messages.status='deleted' THEN 'deleted' ELSE excluded.status END,edited_at=excluded.edited_at,file_data=COALESCE(excluded.file_data,messages.file_data),mime_type=COALESCE(excluded.mime_type,messages.mime_type),file_name=COALESCE(excluded.file_name,messages.file_name),file_size=COALESCE(excluded.file_size,messages.file_size)""",(mid,chat_id,owner,sender.get("id"),name,sender.get("username"),m.get("date",now),txt,cap,media,fid,fuid,Jsonb(m),status,now if edited else None,file_data,mime_type,file_name,file_size))
    who=sender_label(m); where=chat_label(chat); when=fmt_time(m.get('date',now))
    if edited and old:
        before=old['text'] or old['caption'] or ('['+str(old['media_type'] or 'медиа')+']')
        after=txt or cap or ('['+str(media or 'медиа')+']')
        safe_before=html.escape(str(before))
        safe_after=html.escape(str(after))
        safe_where=html.escape(str(where))
        safe_who=html.escape(str(who))
        notice_html=(
            "<b>✏️ Изменено сообщение</b>\n\n"
            f"💬 Чат: {safe_where}\n👤 От: {safe_who}\n🕒 Когда: {html.escape(str(when))}\n\n"
            "<b>Было:</b>\n<blockquote>"+safe_before+"</blockquote>\n"
            "<b>Стало:</b>\n<blockquote>"+safe_after+"</blockquote>"
        )
        notice_text=f"✏️ Изменено сообщение\n\nЧат: {where}\nОт: {who}\nКогда: {when}\n\nБыло:\n{before}\n\nСтало:\n{after}"
        if notification_enabled(owner,"edited"):
            await send_html_notice(owner,notice_html,notice_text)
    # Обычные сообщения сохраняются только в веб-архиве.
    replied=m.get('reply_to_message')
    if replied and get_media(replied)[0]:
        await archive_replied_media(replied,chat,owner)



def schedule_allows_reply(timezone_name, intervals):
    try:
        now = datetime.now(ZoneInfo(str(timezone_name or "UTC")))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        log.warning("Invalid autoresponder timezone %r; schedule is inactive", timezone_name)
        return False
    current = now.hour * 60 + now.minute
    today = now.weekday()
    for item in intervals if isinstance(intervals, list) else []:
        try:
            days = {int(day) for day in item.get("days", []) if 0 <= int(day) <= 6}
            sh, sm = (int(x) for x in str(item["start"]).split(":"))
            eh, em = (int(x) for x in str(item["end"]).split(":"))
            start, end = sh * 60 + sm, eh * 60 + em
            if not days or not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59) or start == end:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if start < end and today in days and start <= current < end:
            return True
        if start > end:
            if today in days and current >= start:
                return True
            if (today - 1) % 7 in days and current < end:
                return True
    return False


async def process_autoresponder(message):
    """Reply through the owner's Telegram Business connection; only incoming private chats."""
    connection_id=message.get("business_connection_id")
    chat=message.get("chat") or {}
    sender=message.get("from") or {}
    chat_id=chat.get("id")
    if not connection_id or chat.get("type")!="private" or not chat_id or int(chat_id)<=0:
        return
    with db() as c:
        connection=c.execute("SELECT owner_id,first_name,username,rights,enabled FROM connections WHERE id=?",(connection_id,)).fetchone()
    if not connection or not connection["enabled"]:
        return
    owner=int(connection["owner_id"])
    if sender.get("is_bot") or sender.get("id") is None or int(sender["id"])==owner:
        return
    rights=connection.get("rights") or {}
    if not rights.get("can_reply"):
        return
    raw_text=(message.get("text") or message.get("caption") or "").strip()
    if not raw_text:
        return
    with db() as c:
        settings=c.execute("SELECT * FROM autoresponder_settings WHERE owner_id=?",(owner,)).fetchone()
        if not settings or not settings["enabled"]:
            return
        if settings.get("schedule_enabled") and not schedule_allows_reply(settings.get("schedule_timezone"), settings.get("schedule_intervals") or []):
            return
        rules=c.execute("SELECT * FROM autoresponder_rules WHERE owner_id=? AND enabled=TRUE ORDER BY priority ASC,id ASC",(owner,)).fetchall()
    normalized=raw_text.casefold()
    matched=None
    for rule in rules:
        kind=rule["trigger_type"]
        trigger=str(rule["trigger_value"] or "").strip()
        if not trigger: continue
        if kind=="command":
            first=raw_text.split(maxsplit=1)[0].split("@",1)[0] if raw_text.startswith("/") else ""
            ok=first.casefold()==trigger.casefold()
        elif kind=="exact":
            ok=normalized==trigger.casefold()
        elif kind=="contains":
            ok=trigger.casefold() in normalized
        elif kind=="keyword":
            import re
            ok=bool(re.search(r"(?<!\w)"+re.escape(trigger)+r"(?!\w)",normalized))
        else:
            ok=False
        if ok:
            matched=rule
            break
    if matched:
        reply_text=str(matched["reply_text"] or "")
    elif settings["default_enabled"]:
        now=int(time.time())
        cooldown=max(1,min(10080,int(settings["cooldown_minutes"] or 1440)))
        with db() as c:
            reservation=c.execute("""INSERT INTO autoresponder_reply_log(owner_id,chat_id,last_sent_at) VALUES(?,?,?)
                ON CONFLICT(owner_id,chat_id) DO UPDATE SET last_sent_at=EXCLUDED.last_sent_at
                WHERE autoresponder_reply_log.last_sent_at <= ? RETURNING chat_id""",
                (owner,chat_id,now,now-cooldown*60)).fetchone()
        if not reservation: return
        reply_text=str(settings["default_text"] or "")
    else:
        return
    contact_first=sender.get("first_name") or ""
    contact_last=sender.get("last_name") or ""
    contact_full=" ".join(x for x in (contact_first,contact_last) if x).strip()
    owner_name=connection.get("first_name") or "Хозяин"
    owner_username=("@"+connection["username"]) if connection.get("username") else ""
    now_dt=datetime.now()
    values={
        "first_name":contact_first,"last_name":contact_last,"full_name":contact_full or "друг",
        "username":("@"+sender["username"]) if sender.get("username") else "",
        "owner_name":owner_name,"owner_username":owner_username,
        "chat_title":chat.get("title") or contact_full or "личный чат",
        "date":now_dt.strftime("%d.%m.%Y"),"time":now_dt.strftime("%H:%M")
    }
    import re
    rendered=re.sub(r"\{([a-z_]+)\}",lambda m:values.get(m.group(1),m.group(0)),reply_text)[:4096]
    result=await tg("sendMessage",{"business_connection_id":connection_id,"chat_id":chat_id,"text":rendered})
    if not result.get("ok"):
        log.warning("Auto reply failed for owner %s chat %s: %s",owner,chat_id,result.get("description","Telegram error"))
        if not matched:
            with db() as c:
                c.execute("DELETE FROM autoresponder_reply_log WHERE owner_id=? AND chat_id=?",(owner,chat_id))

async def handle_update(u):
    if "business_connection" in u:
        b=u["business_connection"]; user=b.get("user",{})
        with db() as c:
            c.execute("INSERT INTO connections VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET owner_id=excluded.owner_id,username=excluded.username,first_name=excluded.first_name,enabled=excluded.enabled,rights=excluded.rights,updated_at=excluded.updated_at",(b["id"],user.get("id"),user.get("username"),user.get("first_name"),bool(b.get("is_enabled",False)),Jsonb(b.get("rights",{})),int(time.time())))
    if "business_message" in u:
        try: await process_autoresponder(u["business_message"])
        except Exception: log.exception("Autoreply handler failed")
        await save_message(u["business_message"])
    if "edited_business_message" in u: await save_message(u["edited_business_message"],True)
    if "deleted_business_messages" in u:
        d=u["deleted_business_messages"]; owner=owner_for_connection(d.get("business_connection_id")); chat_id=d.get("chat",{}).get("id")
        if owner and chat_id:
            with db() as c:
                for mid in d.get('message_ids',[]):
                    archived=c.execute('SELECT * FROM messages WHERE id=? AND chat_id=? AND owner_id=?',(mid,chat_id,owner)).fetchone()
                    c.execute("UPDATE messages SET status='deleted',deleted_at=? WHERE id=? AND chat_id=? AND owner_id=?",(int(time.time()),mid,chat_id,owner))
                    if archived:
                        preview=archived['text'] or archived['caption'] or ('['+str(archived['media_type'])+']' if archived['media_type'] else '[Без текста]')
                        chatname=d.get('chat',{}).get('title') or d.get('chat',{}).get('username') or str(chat_id)
                        mt=archived["media_type"]
                        notice=f"🗑 Удалено сообщение\n\n💬 Чат: {chatname}\n👤 От: {archived['sender_name'] or 'Неизвестно'}\n🕒 Написано: {fmt_time(archived['date'])}\n🗑 Удалено: {fmt_time(int(time.time()))}\n\n{preview}"
                        notice_html=(
                            "<b>🗑 Удалено сообщение</b>\n\n"
                            f"💬 Чат: {html.escape(str(chatname))}\n"
                            f"👤 От: {html.escape(str(archived['sender_name'] or 'Неизвестно'))}\n"
                            f"🕒 Написано: {html.escape(fmt_time(archived['date']))}\n"
                            f"🗑 Удалено: {html.escape(fmt_time(int(time.time())))}\n\n"
                            "<b>Исходное содержимое:</b>\n"
                            "<blockquote>"+html.escape(str(preview))+"</blockquote>"
                        )
                        event=("deleted_photo" if mt=="photo" else "deleted_video" if mt in ("video","animation") else "deleted_voice" if mt in ("voice","audio","video_note") else "deleted_media") if mt else "deleted"
                        if notification_enabled(owner,event) and (not mt or notification_enabled(owner,"deleted_media")):
                            if mt:
                                await notify_deleted_media(owner,notice_html,notice,archived)
                            else:
                                await send_html_notice(owner,notice_html,notice)
                    else:
                        if notification_enabled(owner,"deleted"):
                            await notify_owner(owner,f'🗑 Удалено сообщение\n\n💬 Чат: {chat_id}\n🕒 Удалено: {fmt_time(int(time.time()))}\nID сообщения: {mid}\n\nОригинал не был в архиве dxglgram.')
    m=u.get("message")
    if m and m.get("chat",{}).get("type")=="private":
        command=m.get("text","").split(maxsplit=1)[0].split("@")[0] if m.get("text","") else ""
        if command=="/support":
            await tg("sendMessage",{
                "chat_id":m["from"]["id"],
                "text":"Нужна помощь с dxglgram? Напишите в поддержку — @autpserv_support. Постараемся разобраться и помочь.",
                "reply_markup":{"inline_keyboard":[[{"text":"Написать в поддержку","url":"https://t.me/fakeizz"}]]}
            })
            return
    if m and m.get("chat",{}).get("type")=="private" and m.get("text","").startswith("/start") and m.get("text","").split(maxsplit=1)[0].split("@")[0]=="/start":
        user_id=m["from"]["id"]
        if WEBAPP_URL:
            menu={"type":"web_app","text":"dxglgram","web_app":{"url":WEBAPP_URL}}
            configured=await tg("setChatMenuButton",{"chat_id":user_id,"menu_button":menu})
            if not configured.get("ok"):
                log.warning("Could not set dxglgram chat menu button for %s: %s",user_id,configured.get("description","Telegram error"))
        await send_start_screen(user_id)

@app.on_event("startup")
async def startup():
    init_db()
    global CUSTOM_EMOJI
    if TOKEN and WEBAPP_URL:
        menu_result=await tg("setChatMenuButton",{"menu_button":{"type":"web_app","text":"dxglgram","web_app":{"url":WEBAPP_URL}}})
        if not menu_result.get("ok"):
            log.warning("Could not set default dxglgram menu button: %s",menu_result.get("description","Telegram error"))
    if TOKEN:
        pack=await tg("getStickerSet",{"name":EMOJI_SET_NAME})
        if pack.get("ok"):
            CUSTOM_EMOJI={item.get("emoji"):item.get("custom_emoji_id") for item in pack["result"].get("stickers",[]) if item.get("emoji") and item.get("custom_emoji_id")}
            log.info("Loaded %s custom emoji from Telegram pack: %s",len(CUSTOM_EMOJI),list(CUSTOM_EMOJI.keys()))
        else:
            log.warning("Custom emoji pack could not be loaded: %s",pack.get("description"))
    if TOKEN and os.getenv("WEBHOOK_URL"):
        await tg("setWebhook",{"url":os.getenv("WEBHOOK_URL"),"secret_token":WEBHOOK_SECRET,"allowed_updates":["message","business_connection","business_message","edited_business_message","deleted_business_messages"]})

@app.get("/")
async def home(): return FileResponse("static/index.html")
@app.get("/health")
async def health(): return {"ok":True}
@app.post("/webhook")
async def webhook(request:Request):
    if WEBHOOK_SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token")!=WEBHOOK_SECRET: raise HTTPException(403,"Invalid webhook secret")
    try:
        await handle_update(await request.json())
    except Exception:
        log.exception("Update processing failed")
        raise HTTPException(500, "Update processing failed")
    return {"ok":True}

def validate_init_data(data):
    if not TOKEN or not data: return None
    p=dict(urllib.parse.parse_qsl(data,keep_blank_values=True)); received=p.pop("hash",None)
    if not received: return None
    check="\n".join(f"{k}={v}" for k,v in sorted(p.items()))
    secret=hmac.new(b"WebAppData",TOKEN.encode(),hashlib.sha256).digest()
    digest=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(digest,received): return None
    try:
        if int(time.time())-int(p.get("auth_date",0))>86400: return None
        user=json.loads(p["user"])
        return user if not OWNER_IDS or user.get("id") in OWNER_IDS else None
    except Exception: return None

async def auth(request):
    user=validate_init_data(request.headers.get("X-Telegram-Init-Data",""))
    if not user: raise HTTPException(401,"Откройте приложение через Telegram")
    return user

@app.get("/api/overview")
async def overview(request:Request):
    u=await auth(request); uid=u["id"]
    with db() as c:
        counts={}
        for key,where in [("chats",None),("messages",None),("deleted","status='deleted'"),("edited","status='edited'"),("media","media_type IS NOT NULL")]:
            table="chats" if key=="chats" else "messages"
            sql=f"SELECT COUNT(*) n FROM {table} WHERE owner_id=?"+(f" AND {where}" if where else "")
            counts[key]=c.execute(sql,(uid,)).fetchone()["n"]
        conns=[dict(x) for x in c.execute("SELECT id,username,first_name,enabled,rights,updated_at FROM connections WHERE owner_id=? ORDER BY updated_at DESC",(uid,)).fetchall()]
    connected=any(bool(x.get("enabled")) and bool((x.get("rights") or {}).get("can_read_messages")) for x in conns)
    return {"user":u,"stats":counts,"connections":conns,"connection_status":{"connected":connected,"ever_connected":bool(conns),"updated_at":max((int(x.get("updated_at") or 0) for x in conns),default=0),"bot_username":"@"+BOT_USERNAME if BOT_USERNAME else None}}

@app.get("/api/chats")
async def chats(request:Request):
    u=await auth(request)
    with db() as c:
        rows=c.execute("SELECT ch.*,COUNT(m.id) messages,SUM(CASE WHEN m.status='deleted' THEN 1 ELSE 0 END) deleted FROM chats ch LEFT JOIN messages m ON m.chat_id=ch.id AND m.owner_id=ch.owner_id WHERE ch.owner_id=? GROUP BY ch.id,ch.owner_id ORDER BY ch.last_at DESC",(u["id"],)).fetchall()
    return [dict(x) for x in rows]

@app.get("/api/avatar/{chat_id}")
async def chat_avatar(chat_id:int,request:Request):
    u=await auth(request)
    with db() as c:
        row=c.execute("SELECT avatar_file_id FROM chats WHERE id=? AND owner_id=?",(chat_id,u["id"])).fetchone()
    if not row or not row["avatar_file_id"]: raise HTTPException(404,"Аватар недоступен")
    result=await tg("getFile",{"file_id":row["avatar_file_id"]})
    if not result.get("ok"): raise HTTPException(404,"Аватар недоступен")
    file_url=f"https://api.telegram.org/file/bot{TOKEN}/{result['result']['file_path']}"
    async with httpx.AsyncClient(timeout=30) as client: remote=await client.get(file_url)
    if remote.status_code!=200: raise HTTPException(404,"Аватар недоступен")
    return Response(content=remote.content,media_type=remote.headers.get("content-type","image/jpeg"),headers={"Cache-Control":"private, max-age=3600"})

@app.get("/api/messages")
async def messages(request:Request,q:str="",kind:str="all",chat_id:int|None=None,limit:int=100,offset:int=0):
    u=await auth(request); args=[u["id"]]; sql="SELECT m.id,m.chat_id,m.owner_id,m.sender_id,m.sender_name,m.sender_username,m.date,m.text,m.caption,m.media_type,m.file_id,m.file_unique_id,m.file_name,m.mime_type,m.raw,m.status,m.edited_at,m.deleted_at,ch.title chat_title FROM messages m LEFT JOIN chats ch ON ch.id=m.chat_id AND ch.owner_id=m.owner_id WHERE m.owner_id=?"
    if kind in ("deleted","edited"): sql+=" AND m.status=?"; args.append(kind)
    elif kind=="media": sql+=" AND m.media_type IS NOT NULL"
    if chat_id is not None: sql+=" AND m.chat_id=?"; args.append(chat_id)
    if q: sql+=" AND (m.text LIKE ? OR m.caption LIKE ? OR m.sender_name LIKE ? OR m.sender_username LIKE ? OR ch.title LIKE ?)"; args += [f"%{q}%"]*5
    sql+=" ORDER BY COALESCE(m.deleted_at,m.edited_at,m.date) DESC LIMIT ? OFFSET ?"; args += [max(1,min(limit,200)),offset]
    with db() as c: rows=c.execute(sql,args).fetchall()
    return [dict(x) for x in rows]

@app.get("/api/edits/{message_id}")
async def edits(message_id:int,request:Request,chat_id:int):
    u=await auth(request)
    with db() as c: rows=c.execute("SELECT * FROM edits WHERE message_id=? AND chat_id=? AND owner_id=? ORDER BY changed_at DESC",(message_id,chat_id,u["id"])).fetchall()
    import html, re
    result=[]
    for row in rows:
        item=dict(row)
        before=item.get("old_text") or item.get("old_caption") or ""
        after=item.get("new_text") or item.get("new_caption") or ""
        old_kind="caption" if item.get("old_caption") or item.get("new_caption") else "text"
        a=re.findall(r"\s+|\w+|[^\w\s]",before,flags=re.UNICODE)
        b=re.findall(r"\s+|\w+|[^\w\s]",after,flags=re.UNICODE)
        matcher=difflib.SequenceMatcher(a=a,b=b,autojunk=False)
        old_html=[]; new_html=[]
        for tag,i1,i2,j1,j2 in matcher.get_opcodes():
            left=html.escape("".join(a[i1:i2])); right=html.escape("".join(b[j1:j2]))
            if tag=="equal": old_html.append(left); new_html.append(right)
            elif tag in ("delete","replace"): old_html.append('<mark class="diff-removed">'+left+'</mark>')
            if tag in ("insert","replace"): new_html.append('<mark class="diff-added">'+right+'</mark>')
        item["change_kind"]=old_kind
        item["old_diff_html"]="".join(old_html)
        item["new_diff_html"]="".join(new_html)
        result.append(item)
    return result

@app.get("/api/file/{message_id}")
async def media_file(message_id:int,request:Request,chat_id:int):
    u=await auth(request)
    with db() as c: row=c.execute("SELECT file_id,media_type,file_data,mime_type,file_name FROM messages WHERE id=? AND chat_id=? AND owner_id=?",(message_id,chat_id,u["id"])).fetchone()
    if not row: raise HTTPException(404,"Файл недоступен")
    if row["file_data"] is not None:
        payload=bytes(row["file_data"])
        safe_name=(row["file_name"] or "media").replace('"',"")
        return Response(content=payload,media_type=row["mime_type"] or "application/octet-stream",headers={"Cache-Control":"private, max-age=3600","Content-Disposition":f'inline; filename="{safe_name}"',"X-Content-Type-Options":"nosniff"})
    if not row["file_id"]: raise HTTPException(404,"Файл недоступен")
    result=await tg("getFile",{"file_id":row["file_id"]})
    if not result.get("ok"): raise HTTPException(404,"Telegram не вернул файл")
    file_url=f"https://api.telegram.org/file/bot{TOKEN}/{result['result']['file_path']}"
    async with httpx.AsyncClient(timeout=60) as client:
        remote=await client.get(file_url)
    if remote.status_code != 200: raise HTTPException(404,"Файл недоступен")
    mime=remote.headers.get("content-type")
    if not mime or mime=="application/octet-stream": mime=mimetypes.guess_type(result["result"].get("file_path",""))[0] or mime
    mime=mime or "application/octet-stream"
    payload=remote.content
    if len(payload)<=20*1024*1024:
        with db() as c:
            c.execute("UPDATE messages SET file_data=?,mime_type=?,file_name=COALESCE(file_name,?) WHERE id=? AND chat_id=? AND owner_id=? AND file_data IS NULL",(payload,mime,os.path.basename(result["result"].get("file_path","media")),message_id,chat_id,u["id"]))
    return Response(content=payload,media_type=mime,headers={"Cache-Control":"private, max-age=3600","X-Content-Type-Options":"nosniff"})

@app.get("/api/media")
async def media_library(request:Request,kind:str="all",sort:str="newest",limit:int=100,offset:int=0):
    u=await auth(request); args=[u["id"]]; clauses=["m.owner_id=?","m.media_type IS NOT NULL"]
    if kind=="round": clauses.append("m.media_type='video_note'")
    elif kind in ("photo","video","audio","voice","document","sticker"): clauses.append("m.media_type=?"); args.append(kind)
    order="m.date DESC"
    if sort=="oldest": order="m.date ASC"
    elif sort=="largest": order="COALESCE(m.file_size,octet_length(m.file_data),0) DESC,m.date DESC"
    elif sort=="smallest": order="COALESCE(m.file_size,octet_length(m.file_data),0) ASC,m.date DESC"
    query=("SELECT m.id,m.chat_id,m.sender_id,m.sender_name,m.sender_username,m.date,m.caption,m.text,m.media_type,m.file_name,m.mime_type,m.file_size,m.file_unique_id,m.raw,"
        "CASE WHEN m.file_data IS NOT NULL THEN octet_length(m.file_data) ELSE m.file_size END AS stored_size,(m.file_data IS NOT NULL) AS stored,ch.title AS chat_title FROM messages m "
        "LEFT JOIN chats ch ON ch.id=m.chat_id AND ch.owner_id=m.owner_id WHERE "+ " AND ".join(clauses) + " ORDER BY "+order+" LIMIT ? OFFSET ?")
    with db() as c: rows=c.execute(query,args+[max(1,min(limit,200)),offset]).fetchall()
    return [dict(x) for x in rows]

@app.get("/api/people")
async def people(request:Request):
    u=await auth(request)
    with db() as c:
        rows=c.execute("""SELECT sender_id,MAX(sender_name) AS name,MAX(sender_username) AS username,COUNT(*) AS messages,
            COUNT(*) FILTER (WHERE status='deleted') AS deleted,COUNT(*) FILTER (WHERE status='edited') AS edited,
            MAX(date) AS last_at,COUNT(*) FILTER (WHERE media_type IS NOT NULL) AS media FROM messages
            WHERE owner_id=? AND sender_id IS NOT NULL GROUP BY sender_id ORDER BY MAX(date) DESC""",(u["id"],)).fetchall()
    return [dict(x) for x in rows]

@app.get("/api/people/{sender_id}")
async def person_detail(sender_id:int,request:Request,limit:int=100,offset:int=0):
    u=await auth(request)
    with db() as c:
        person=c.execute("""SELECT sender_id,MAX(sender_name) AS name,MAX(sender_username) AS username,COUNT(*) AS messages,
            COUNT(*) FILTER (WHERE status='deleted') AS deleted,COUNT(*) FILTER (WHERE status='edited') AS edited,
            MAX(date) AS last_at,COUNT(*) FILTER (WHERE media_type IS NOT NULL) AS media FROM messages
            WHERE owner_id=? AND sender_id=? GROUP BY sender_id""",(u["id"],sender_id)).fetchone()
        rows=c.execute("""SELECT id,chat_id,sender_name,sender_username,date,text,caption,media_type,status,edited_at,deleted_at,file_name
            FROM messages WHERE owner_id=? AND sender_id=? ORDER BY date DESC LIMIT ? OFFSET ?""",(u["id"],sender_id,max(1,min(limit,100)),max(0,offset))).fetchall()
    if not person: raise HTTPException(404,"Собеседник не найден")
    return {"person":dict(person),"messages":[dict(x) for x in rows]}

@app.get("/api/person-avatar/{user_id}")
async def person_avatar(user_id:int,request:Request):
    await auth(request); photos=await tg("getUserProfilePhotos",{"user_id":user_id,"limit":1})
    try: fid=photos["result"]["photos"][0][-1]["file_id"]
    except (KeyError,IndexError,TypeError):
        with db() as c: cached=c.execute("SELECT avatar_file_id FROM chats WHERE id=? AND owner_id=?",(user_id,(await auth(request))["id"])).fetchone()
        fid=cached["avatar_file_id"] if cached else None
        if not fid: raise HTTPException(404,"Аватар недоступен")
    meta=await tg("getFile",{"file_id":fid})
    if not meta.get("ok"): raise HTTPException(404,"Аватар недоступен")
    url=f"https://api.telegram.org/file/bot{TOKEN}/{meta['result']['file_path']}"
    async with httpx.AsyncClient(timeout=30) as client: remote=await client.get(url)
    if remote.status_code!=200: raise HTTPException(404,"Аватар недоступен")
    return Response(content=remote.content,media_type=remote.headers.get("content-type","image/jpeg"),headers={"Cache-Control":"private, max-age=3600"})

@app.get("/api/analytics")
async def analytics(request:Request):
    u=await auth(request); uid=u["id"]
    with db() as c:
        totals=c.execute("""SELECT COUNT(*) AS messages,COUNT(*) FILTER (WHERE status='deleted') AS deleted,
            COUNT(*) FILTER (WHERE status='edited') AS edited,COUNT(*) FILTER (WHERE media_type IS NOT NULL) AS media,
            COUNT(DISTINCT chat_id) AS chats,COALESCE(SUM(COALESCE(file_size,octet_length(file_data),0)),0) AS bytes
            FROM messages WHERE owner_id=?""",(uid,)).fetchone()
        daily=c.execute("""SELECT to_char(to_timestamp(date)::date,'YYYY-MM-DD') AS day,COUNT(*) AS messages,
            COUNT(*) FILTER (WHERE status='deleted') AS deleted,COUNT(*) FILTER (WHERE status='edited') AS edited
            FROM messages WHERE owner_id=? AND date>=? GROUP BY to_timestamp(date)::date ORDER BY to_timestamp(date)::date""",(uid,int(time.time())-29*86400)).fetchall()
        top=c.execute("""SELECT ch.id,ch.title,ch.username,COUNT(m.id) AS messages,COUNT(*) FILTER (WHERE m.status='deleted') AS deleted
            FROM chats ch LEFT JOIN messages m ON m.chat_id=ch.id AND m.owner_id=ch.owner_id WHERE ch.owner_id=?
            GROUP BY ch.id,ch.owner_id ORDER BY COUNT(m.id) DESC LIMIT 8""",(uid,)).fetchall()
    return {"totals":dict(totals),"daily":[dict(x) for x in daily],"top_chats":[dict(x) for x in top]}

@app.get("/api/notification-settings")
async def get_notification_settings(request:Request):
    u=await auth(request); defaults={"deleted":True,"edited":True,"deleted_media":True,"deleted_photo":True,"deleted_video":True,"deleted_voice":True,"one_time_media":True}
    with db() as c: row=c.execute("SELECT deleted,edited,deleted_media,deleted_photo,deleted_video,deleted_voice,one_time_media FROM notification_settings WHERE owner_id=?",(u["id"],)).fetchone()
    return dict(row) if row else defaults

@app.post("/api/notification-settings")
async def set_notification_settings(request:Request):
    u=await auth(request); body=await request.json(); keys=("deleted","edited","deleted_media","deleted_photo","deleted_video","deleted_voice","one_time_media")
    values={key:bool(body.get(key,True)) for key in keys}
    with db() as c:
        c.execute("""INSERT INTO notification_settings(owner_id,deleted,edited,deleted_media,deleted_photo,deleted_video,deleted_voice,one_time_media,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET deleted=excluded.deleted,edited=excluded.edited,
            deleted_media=excluded.deleted_media,deleted_photo=excluded.deleted_photo,deleted_video=excluded.deleted_video,
            deleted_voice=excluded.deleted_voice,one_time_media=excluded.one_time_media,updated_at=excluded.updated_at""",
            (u["id"],values["deleted"],values["edited"],values["deleted_media"],values["deleted_photo"],values["deleted_video"],values["deleted_voice"],values["one_time_media"],int(time.time())))
    return values


@app.get("/api/autoresponder")
async def get_autoresponder(request:Request):
    u=await auth(request)
    with db() as c:
        settings=c.execute("SELECT enabled,default_enabled,default_text,cooldown_minutes,schedule_enabled,schedule_timezone,schedule_intervals FROM autoresponder_settings WHERE owner_id=?",(u["id"],)).fetchone()
        rules=c.execute("SELECT id,trigger_type,trigger_value,reply_text,enabled,priority FROM autoresponder_rules WHERE owner_id=? ORDER BY priority,id",(u["id"],)).fetchall()
    if not settings:
        settings={"enabled":False,"default_enabled":True,"default_text":"Привет! 👋 Это автоматический помощник. Хозяин сейчас отошёл и скоро вернётся. Он увидит твоё сообщение и ответит, как только сможет.","cooldown_minutes":1440,"schedule_enabled":False,"schedule_timezone":"UTC","schedule_intervals":[]}
    return {"settings":dict(settings),"rules":[dict(x) for x in rules]}

@app.post("/api/autoresponder")
async def save_autoresponder(request:Request):
    u=await auth(request)
    body=await request.json()
    enabled=body.get("enabled") is True
    default_enabled=body.get("default_enabled") is True
    default_text=str(body.get("default_text") or "").strip()
    if len(default_text)>1000: raise HTTPException(422,"Текст автоответа не должен превышать 1000 символов")
    try: cooldown=max(1,min(10080,int(body.get("cooldown_minutes",1440))))
    except (TypeError,ValueError): cooldown=1440
    schedule_enabled=body.get("schedule_enabled") is True
    schedule_timezone=str(body.get("schedule_timezone") or "UTC").strip()
    try:
        ZoneInfo(schedule_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(422,"Укажи корректный часовой пояс IANA, например Europe/Moscow")
    intervals=body.get("schedule_intervals") or []
    if not isinstance(intervals,list) or len(intervals)>100:
        raise HTTPException(422,"Можно добавить не более 100 интервалов расписания")
    clean_intervals=[]
    for item in intervals:
        try:
            days=sorted({int(day) for day in item.get("days",[])})
            start=str(item.get("start") or "")
            end=str(item.get("end") or "")
            sh,sm=(int(x) for x in start.split(":"))
            eh,em=(int(x) for x in end.split(":"))
            if not days or any(day<0 or day>6 for day in days) or not (0<=sh<=23 and 0<=eh<=23 and 0<=sm<=59 and 0<=em<=59) or start==end:
                raise ValueError()
        except (AttributeError,TypeError,ValueError):
            raise HTTPException(422,"Проверь дни и время каждого интервала расписания")
        clean_intervals.append({"days":days,"start":start,"end":end})
    if schedule_enabled and not clean_intervals:
        raise HTTPException(422,"Добавь хотя бы один интервал или выключи расписание")
    rules=body.get("rules") or []
    if not isinstance(rules,list) or len(rules)>50: raise HTTPException(422,"Можно создать не более 50 правил")
    allowed={"command","keyword","contains","exact"}
    clean=[]
    for i,r in enumerate(rules):
        kind=str(r.get("trigger_type") or "command")
        trigger=str(r.get("trigger_value") or "").strip()
        reply=str(r.get("reply_text") or "").strip()
        if kind not in allowed: raise HTTPException(422,"Неизвестный тип правила")
        if not trigger or len(trigger)>64 or not reply or len(reply)>1000: raise HTTPException(422,"Заполни условие и ответ (до 1000 символов)")
        if kind=="command" and not trigger.startswith("/"): trigger="/"+trigger
        clean.append((kind,trigger,reply,r.get("enabled") is not False,i*10))
    if enabled and default_enabled and not default_text: raise HTTPException(422,"Укажи текст стандартного автоответа")
    now=int(time.time())
    with db() as c:
        c.execute("""INSERT INTO autoresponder_settings(owner_id,enabled,default_enabled,default_text,cooldown_minutes,schedule_enabled,schedule_timezone,schedule_intervals,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET enabled=EXCLUDED.enabled,
            default_enabled=EXCLUDED.default_enabled,default_text=EXCLUDED.default_text,
            cooldown_minutes=EXCLUDED.cooldown_minutes,schedule_enabled=EXCLUDED.schedule_enabled,
            schedule_timezone=EXCLUDED.schedule_timezone,schedule_intervals=EXCLUDED.schedule_intervals,updated_at=EXCLUDED.updated_at""",
            (u["id"],enabled,default_enabled,default_text,cooldown,schedule_enabled,schedule_timezone,Jsonb(clean_intervals),now))
        c.execute("DELETE FROM autoresponder_rules WHERE owner_id=?",(u["id"],))
        for kind,trigger,reply,active,priority in clean:
            c.execute("INSERT INTO autoresponder_rules(owner_id,trigger_type,trigger_value,reply_text,enabled,priority,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (u["id"],kind,trigger,reply,active,priority,now,now))
    return {"ok":True,"rules_saved":len(clean)}

@app.get("/api/profile")
async def profile(request:Request):
    u=await auth(request)
    with db() as c: rows=[dict(x) for x in c.execute("SELECT * FROM connections WHERE owner_id=?",(u["id"],)).fetchall()]
    return {"user":u,"connections":rows}
