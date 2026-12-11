import asyncio
import html
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import yt_dlp
from telegram import ChatPermissions, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ================== SETTINGS ==================
BOT_TOKEN = "9159429701:AAG94RaYJrZYVuILbL16MOoHVpjQiBZH3yU"
OWNER_IDS = [7054168366]        # ye hamesha admin maane jaayenge
WARN_LIMIT = 3                  # itni warning ke baad mute
MUTE_MINUTES = 60               # auto-mute kitni der ka
BLOCK_MENTIONS = False          # True = @channel jaise mentions bhi delete honge
FLOOD_COUNT = 5                 # FLOOD_SECONDS me itne message = flood
FLOOD_SECONDS = 6
SAME_COUNT = 3                  # SAME_SECONDS me same message itni baar = spam
SAME_SECONDS = 60
SONG_COOLDOWN = 20              # ek user ke do /song ke beech seconds
MAX_SONG_SECONDS = 600          # 10 min se lamba gaana nahi
GROUP_REPLY_ALL = False         # True = group me har message ka jawab (spammy)
GROUP_REPLY_COOLDOWN = 10
WARN_FILE = "warns.json"
WELCOME_TEXT = (
    "🎉 <b>Welcome</b> {user}!\n"
    "━━━━━━━━━━━━━━━\n"
    "<b>{chat}</b> me aapka swagat hai ❤️\n"
    "📌 Link, gaali aur spam allowed nahi hai.\n"
    "🎵 Gaana sunna ho to: /song gaane ka naam"
)
# ==============================================

logging.basicConfig(level=logging.INFO)

BAD_WORDS = [
    "madarchod", "behenchod", "bhenchod", "bhosdike", "bhosdi", "bhosda",
    "chutiya", "chutiye", "gandu", "gaandu", "randi", "harami", "haramkhor",
    "lund", "loda", "lauda", "kutti", "kamina",
    "fuck", "fucker", "motherfucker", "bitch", "bastard", "asshole",
    "slut", "whore", "dick",
]


# ---------- small helpers ----------
def norm(t):
    t = t.lower()
    t = re.sub(r"[^\w\s]", "", t)
    return re.sub(r"(.)\1+", r"\1", t)


BAD_NORM = [norm(w) for w in BAD_WORDS]


def mention_id(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def perms(allow):
    return ChatPermissions(
        can_send_messages=allow, can_send_audios=allow, can_send_documents=allow,
        can_send_photos=allow, can_send_videos=allow, can_send_video_notes=allow,
        can_send_voice_notes=allow, can_send_polls=allow,
        can_send_other_messages=allow, can_add_web_page_previews=allow,
    )


async def _del_job(context: ContextTypes.DEFAULT_TYPE):
    cid, mid = context.job.data
    try:
        await context.bot.delete_message(cid, mid)
    except Exception:
        pass


def delete_later(context, chat_id, message_id, seconds):
    context.job_queue.run_once(_del_job, seconds, data=(chat_id, message_id))


def load_warns():
    if os.path.exists(WARN_FILE):
        try:
            with open(WARN_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_warns(w):
    tmp = WARN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(w, f)
    os.replace(tmp, WARN_FILE)


# ---------- admin check (cache ke saath) ----------
_admin_cache = {}


async def is_admin(chat, uid):
    if uid in OWNER_IDS or uid == 1087968824:   # 1087968824 = anonymous admin
        return True
    key = (chat.id, uid)
    hit = _admin_cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        m = await chat.get_member(uid)
        ok = m.status in ("administrator", "creator")
    except Exception:
        ok = False
    _admin_cache[key] = (time.time(), ok)
    return ok


# ======================================================
# 1) AUTO MODERATION  (link / bad words / spam) + warning
# ======================================================
URL_RE = re.compile(r"(https?://|www\.|t\.me/|telegram\.me/|telegram\.dog/)", re.I)
DOMAIN_RE = re.compile(
    r"\b[a-z0-9-]+\.(com|in|me|net|org|io|xyz|link|co|app|gg|ly|info|site|online|shop|store|live|club|top|bio)\b",
    re.I,
)
_history = {}
_last_punish = {}


def has_link(msg, text):
    ents = list(msg.entities or ()) + list(msg.caption_entities or ())
    for e in ents:
        if e.type in ("url", "text_link"):
            return True
        if BLOCK_MENTIONS and e.type == "mention":
            return True
    fo = msg.forward_origin
    if fo is not None and getattr(fo, "type", None) == "channel":
        return True
    return bool(URL_RE.search(text) or DOMAIN_RE.search(text))


def has_bad_word(text):
    n = norm(text)
    tokens = set(n.split())
    joined = n.replace(" ", "")
    for w in BAD_NORM:
        if " " in w:
            if w in n:
                return True
        elif w in tokens:
            return True
        elif len(w) >= 7 and w in joined:
            return True
    return False


def is_spam(chat_id, uid, text):
    now = time.time()
    dq = _history.setdefault((chat_id, uid), deque(maxlen=20))
    t = text.strip().lower()
    dq.append((now, t))
    if len([x for x in dq if now - x[0] <= FLOOD_SECONDS]) >= FLOOD_COUNT:
        return "Spam / flood"
    if t and len([x for x in dq if now - x[0] <= SAME_SECONDS and x[1] == t]) >= SAME_COUNT:
        return "Same message baar-baar bhejna"
    return None


async def apply_warn(context, chat_id, uid, name, reason):
    w = load_warns()
    key = f"{chat_id}:{uid}"
    n = w.get(key, 0) + 1
    who = mention_id(uid, name)
    if n >= WARN_LIMIT:
        w[key] = 0
        save_warns(w)
        try:
            await context.bot.restrict_chat_member(
                chat_id, uid, perms(False),
                until_date=datetime.now(timezone.utc) + timedelta(minutes=MUTE_MINUTES),
            )
            return (
                f"🔇 {who}, {WARN_LIMIT}/{WARN_LIMIT} warning poori hui.\n"
                f"📌 Reason: {reason}\n⏳ {MUTE_MINUTES} minute ke liye mute."
            )
        except Exception:
            return f"⚠️ {who}, {WARN_LIMIT}/{WARN_LIMIT} warning. (Mute nahi ho paya, bot ko admin banao.)"
    w[key] = n
    save_warns(w)
    return (
        f"⚠️ {who}, tumhara message delete kiya gaya.\n"
        f"📌 Reason: {reason}\n🚨 Warning: {n}/{WARN_LIMIT}"
    )


async def moderate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or chat.type not in ("group", "supergroup"):
        return
    if msg.sender_chat or msg.is_automatic_forward or user.is_bot:
        return
    if await is_admin(chat, user.id):
        return

    text = msg.text or msg.caption or ""
    reason = None
    if has_link(msg, text):
        reason = "Link / channel promo allowed nahi hai"
    elif has_bad_word(text):
        reason = "Gaali / bad words allowed nahi hain"
    elif update.edited_message is None:
        reason = is_spam(chat.id, user.id, text)
    if not reason:
        return

    try:
        await msg.delete()
    except Exception:
        pass

    # flood ke dauran har message par alag warning nahi, sirf delete
    key = (chat.id, user.id)
    if time.time() - _last_punish.get(key, 0) >= 10:
        _last_punish[key] = time.time()
        text_out = await apply_warn(context, chat.id, user.id, user.full_name, reason)
        sent = await chat.send_message(text_out, parse_mode=ParseMode.HTML)
        delete_later(context, chat.id, sent.message_id, 20)
    raise ApplicationHandlerStop


# ======================================================
# 2) WELCOME
# ======================================================
async def welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    for m in msg.new_chat_members:
        if m.is_bot:
            continue
        sent = await msg.reply_text(
            WELCOME_TEXT.format(
                user=mention_id(m.id, m.full_name),
                chat=html.escape(update.effective_chat.title or "group"),
            ),
            parse_mode=ParseMode.HTML,
        )
        delete_later(context, update.effective_chat.id, sent.message_id, 120)


# ======================================================
# 3) ADMIN COMMANDS
# ======================================================
async def admin_guard(update, context):
    chat, user = update.effective_chat, update.effective_user
    if chat.type not in ("group", "supergroup"):
        await update.message.reply_text("❌ Ye command sirf group me chalta hai.")
        return False
    if not await is_admin(chat, user.id):
        await update.message.reply_text("❌ Ye command sirf admin ke liye hai.")
        return False
    return True


async def get_target(update, context):
    r = update.message.reply_to_message
    if r and r.from_user:
        return r.from_user.id, r.from_user.full_name, 0
    if context.args and context.args[0].isdigit():
        return int(context.args[0]), context.args[0], 1
    await update.message.reply_text("❌ Member ke message par reply karke command do (ya user ID likho).")
    return None


async def run_target(update, context, act, done, protect=True):
    if not await admin_guard(update, context):
        return
    t = await get_target(update, context)
    if not t:
        return
    uid, name, idx = t
    chat = update.effective_chat
    if protect and (uid == context.bot.id or await is_admin(chat, uid)):
        await update.message.reply_text("❌ Admin par ye action nahi ho sakta.")
        return
    try:
        extra = await act(chat.id, uid, idx)
        await update.message.reply_text(
            done.format(user=mention_id(uid, name), extra=extra or ""),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Fail hua (bot ke paas admin permission hai?): {e}")


async def cmd_ban(update, context):
    async def act(cid, uid, i):
        await context.bot.ban_chat_member(cid, uid)
    await run_target(update, context, act, "🚫 {user} ko ban kar diya gaya.")


async def cmd_unban(update, context):
    async def act(cid, uid, i):
        await context.bot.unban_chat_member(cid, uid, only_if_banned=True)
    await run_target(update, context, act, "✅ {user} unban ho gaya.", protect=False)


async def cmd_kick(update, context):
    async def act(cid, uid, i):
        await context.bot.ban_chat_member(cid, uid)
        await context.bot.unban_chat_member(cid, uid)
    await run_target(update, context, act, "👢 {user} ko group se nikal diya gaya.")


async def cmd_mute(update, context):
    async def act(cid, uid, i):
        mins = int(context.args[i]) if len(context.args) > i and context.args[i].isdigit() else 0
        until = datetime.now(timezone.utc) + timedelta(minutes=mins) if mins else None
        await context.bot.restrict_chat_member(cid, uid, perms(False), until_date=until)
        return f"{mins} minute" if mins else "unmute hone tak"
    await run_target(update, context, act, "🔇 {user} mute ho gaya ({extra}).")


async def cmd_unmute(update, context):
    async def act(cid, uid, i):
        await context.bot.restrict_chat_member(cid, uid, perms(True))
    await run_target(update, context, act, "🔊 {user} unmute ho gaya.", protect=False)


async def cmd_warn(update, context):
    if not await admin_guard(update, context):
        return
    t = await get_target(update, context)
    if not t:
        return
    uid, name, idx = t
    if uid == context.bot.id or await is_admin(update.effective_chat, uid):
        await update.message.reply_text("❌ Admin ko warn nahi kar sakte.")
        return
    reason = " ".join(context.args[idx:]) or "Admin warning"
    text = await apply_warn(context, update.effective_chat.id, uid, name, reason)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_warns(update, context):
    if not await admin_guard(update, context):
        return
    t = await get_target(update, context)
    if not t:
        return
    uid, name, _ = t
    n = load_warns().get(f"{update.effective_chat.id}:{uid}", 0)
    await update.message.reply_text(
        f"📋 {mention_id(uid, name)} ki warnings: {n}/{WARN_LIMIT}", parse_mode=ParseMode.HTML
    )


async def cmd_resetwarns(update, context):
    if not await admin_guard(update, context):
        return
    t = await get_target(update, context)
    if not t:
        return
    uid, name, _ = t
    w = load_warns()
    w.pop(f"{update.effective_chat.id}:{uid}", None)
    save_warns(w)
    await update.message.reply_text(f"♻️ {mention_id(uid, name)} ki warnings reset.", parse_mode=ParseMode.HTML)


async def cmd_pin(update, context):
    if not await admin_guard(update, context):
        return
    r = update.message.reply_to_message
    if not r:
        await update.message.reply_text("❌ Jis message ko pin karna hai us par reply karo.")
        return
    try:
        await context.bot.pin_chat_message(update.effective_chat.id, r.message_id)
        await update.message.reply_text("📌 Message pin ho gaya.")
    except Exception as e:
        await update.message.reply_text(f"❌ Pin nahi hua: {e}")


async def cmd_unpin(update, context):
    if not await admin_guard(update, context):
        return
    r = update.message.reply_to_message
    try:
        if r:
            await context.bot.unpin_chat_message(update.effective_chat.id, r.message_id)
        else:
            await context.bot.unpin_chat_message(update.effective_chat.id)
        await update.message.reply_text("📍 Unpin ho gaya.")
    except Exception as e:
        await update.message.reply_text(f"❌ Unpin nahi hua: {e}")


# ======================================================
# 4) /song
# ======================================================
SONG_SEM = asyncio.Semaphore(2)
_song_last = {}


def download_song(query, tmpdir):
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 2,
        "match_filter": yt_dlp.utils.match_filter_func(f"duration < {MAX_SONG_SECONDS}"),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ],
    }
    if os.path.exists("cookies.txt"):
        opts["cookiefile"] = "cookies.txt"
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch1:{query}", download=True)
    files = [f for f in os.listdir(tmpdir) if f.endswith(".mp3")]
    if not files:
        return None
    entry = ((info or {}).get("entries") or [None])[0] or {}
    return (
        os.path.join(tmpdir, files[0]),
        entry.get("title") or query,
        entry.get("uploader") or "Unknown",
        int(entry.get("duration") or 0),
    )


async def cmd_song(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    q = " ".join(context.args).strip()
    if not q:
        await msg.reply_text("🎵 Use: /song gaane ka naam\nExample: /song kesariya")
        return
    now = time.time()
    if user.id not in OWNER_IDS and now - _song_last.get(user.id, 0) < SONG_COOLDOWN:
        wait = int(SONG_COOLDOWN - (now - _song_last[user.id])) + 1
        await msg.reply_text(f"⏳ {wait} second ruko, phir dobara /song karo.")
        return
    _song_last[user.id] = now

    status = await msg.reply_text(f"🔎 <b>{html.escape(q)}</b> dhoondh raha hoon...", parse_mode=ParseMode.HTML)
    tmp = tempfile.mkdtemp(prefix="song_")
    try:
        async with SONG_SEM:
            res = await asyncio.get_running_loop().run_in_executor(None, download_song, q, tmp)
        if not res:
            await status.edit_text("❌ Gaana nahi mila (ya 10 minute se lamba hai).")
            return
        path, title, artist, dur = res
        if os.path.getsize(path) > 49 * 1024 * 1024:
            await status.edit_text("❌ Gaana bahut bada hai, Telegram limit se zyada.")
            return
        await status.edit_text("📤 Bhej raha hoon...")
        with open(path, "rb") as f:
            await msg.reply_audio(
                f, title=title, performer=artist, duration=dur,
                filename=f"{title[:60]}.mp3",
                caption=f"🎵 {title}\n🙋 Requested by {user.full_name}",
                write_timeout=120, read_timeout=120,
            )
        await status.delete()
    except Exception:
        logging.exception("song failed")
        try:
            await status.edit_text("❌ Gaana download nahi ho paya. Thodi der baad try karo.")
        except Exception:
            pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ======================================================
# 5) CHAT (har kisi se baat)
# ======================================================
RULES = [
    (r"\b(hi+|hello+|hey+|hlo+|helo|namaste|salam|assalam)\b",
     ["Hello! 👋 Kaise ho?", "Hii! 😊 Kya haal hai?", "Namaste! 🙏 Bolo kya madad karun?"]),
    (r"(kaise ho|kese ho|kaisa hai|kya haal|kya hal|how are you|kaise hain)",
     ["Main badhiya hoon 😎 Tum batao?", "Ekdum mast! Tum kaise ho? 😊"]),
    (r"\b(thanks|thank you|thnx|thx|shukriya|dhanyavad)\b",
     ["Welcome! 😊", "Koi baat nahi, ye to mera kaam hai 🤝"]),
    (r"\b(good morning|gm|suprabhat)\b",
     ["Good morning! ☀️ Din shubh ho!", "GM! 🌞 Chai pee li?"]),
    (r"\b(good night|gn|shubh ratri)\b",
     ["Good night! 🌙 Meethe sapne!", "GN! 😴 Kal milte hain."]),
    (r"\b(bye|tata|alvida|chalta hoon)\b",
     ["Bye! 👋 Phir milenge.", "Tata! 😊 Dhyan rakhna."]),
    (r"(kaun ho|kon ho|who are you|tum kaun|tera naam|aapka naam|naam kya)",
     ["Main is group ka bot hoon 🤖 Gaane sunata hoon aur group sambhalta hoon."]),
    (r"(i love you|love you|luv u|pyar)",
     ["Aww 🥰 Main bhi bot-bot pyar karta hoon!"]),
    (r"\b(song|gana|gaana|gaane|music)\b",
     ["🎵 Gaana sunna hai? Likho: /song gaane ka naam"]),
    (r"\b(help|madad)\b",
     ["Commands dekhne ke liye /help likho 📖"]),
    (r"\b(ok|okay|okk|hmm|acha|accha|theek hai)\b",
     ["👍", "Theek hai! 😊"]),
]
FALLBACK = [
    "Hmm, samajh gaya 🙂", "Achha! Aur batao 😊", "Interesting! 🤔",
    "Main sun raha hoon, bolo 👂", "Gaana sunna ho to /song likho 🎵",
]
_group_last = {}


async def chat_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not msg.text or not user or user.is_bot:
        return
    text = msg.text.lower()

    answer = None
    for pat, replies in RULES:
        if re.search(pat, text):
            answer = random.choice(replies)
            break

    if chat.type == "private":
        await msg.reply_text(answer or random.choice(FALLBACK))
        return

    # group: sirf tab jab rule match ho, bot tag/reply ho, ya GROUP_REPLY_ALL on ho
    uname = (context.bot.username or "").lower()
    addressed = (uname and f"@{uname}" in text) or (
        msg.reply_to_message and msg.reply_to_message.from_user
        and msg.reply_to_message.from_user.id == context.bot.id
    )
    if not (answer or addressed or GROUP_REPLY_ALL):
        return
    if not addressed and time.time() - _group_last.get(chat.id, 0) < GROUP_REPLY_COOLDOWN:
        return
    _group_last[chat.id] = time.time()
    await msg.reply_text(answer or random.choice(FALLBACK))


# ======================================================
# /start  /help
# ======================================================
HELP_TEXT = (
    "🤖 <b>BOT COMMANDS</b>\n━━━━━━━━━━━━━━━\n"
    "🎵 <code>/song gaane ka naam</code> — gaana sunao\n\n"
    "👮 <b>Admin (reply karke):</b>\n"
    "/ban  /unban  /kick\n"
    "/mute [minutes]  /unmute\n"
    "/warn [reason]  /warns  /resetwarns\n"
    "/pin  /unpin\n\n"
   
