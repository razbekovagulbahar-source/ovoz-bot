#!/usr/bin/env python3
"""Ovoz Bot — matnni ovozga (nutqqa) aylantiruvchi BEPUL Telegram bot.

Ovoz Microsoft Edge TTS (edge-tts) orqali yaratiladi:
API kalit kerak emas, to'lov yo'q, o'zbek tili qo'llab-quvvatlanadi.

Faqat serverda (webhook rejimida) ishlaydi: Telegram update'larni botning
HTTPS manziliga yuboradi. Manzil WEBHOOK_URL yoki hostingning o'z
muhit o'zgaruvchisidan (RENDER_EXTERNAL_URL / RAILWAY_PUBLIC_DOMAIN) olinadi.
GET / manzili health-check uchun javob beradi.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import secrets
import shutil
import signal
import sqlite3
import time
from pathlib import Path

import aiohttp
import edge_tts
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

load_dotenv()

# ------------------------------------------------------------------ sozlamalar

BASE_DIR = Path(__file__).resolve().parent
TMP_DIR = BASE_DIR / "tmp_audio"
TMP_DIR.mkdir(exist_ok=True)

MAX_CHARS = 3000          # bitta ovozli xabar uchun eng ko'p belgi
MAX_TOTAL_CHARS = 50_000  # bitta so'rovda qabul qilinadigan eng ko'p belgi
COOLDOWN_SEC = 3          # bir foydalanuvchi uchun urinishlar orasidagi pauza
MAX_PARALLEL = 3          # bir vaqtda nechta ovoz yaratiladi
CHUNK_SEND_DELAY = 0.7    # qismlar orasidagi pauza (Telegram flood limitidan himoya)

VOICES: dict[str, tuple[str, str, str]] = {
    # key: (lotin (o'zbek) ovoz, kirill ovoz, tugma yozuvi)
    "sardor": ("uz-UZ-SardorNeural", "kk-KZ-DauletNeural", "👨 Erkak — Sardor"),
    "madina": ("uz-UZ-MadinaNeural", "kk-KZ-AigulNeural", "👩 Ayol — Madina"),
}

# Kirill matn uchun zaxira ovozlar: birinchisi ishlamasa keyingisiga o'tiladi.
# ru-RU ovozlari Microsoft tomonida vaqti-vaqti bilan butunlay yopiladi
# (ConnectionClosedBeforeAudio, code 1006), shu sabab ular faqat zaxira.
CYRILLIC_FALLBACKS: dict[str, tuple[str, ...]] = {
    "sardor": ("ru-RU-DmitryNeural", "uk-UA-OstapNeural"),
    "madina": ("ru-RU-SvetlanaNeural", "uk-UA-PolinaNeural"),
}
# Rus matn uchun ovozlar. ru-RU-* ovozlari Microsoft tomonida yopilgan
# (ConnectionClosedBeforeAudio), shu sabab "multilingual" neyron ovozlar
# ishlatiladi — ular ruschani ona tili talaffuzida o'qiydi.
# Tartib muhim: birinchisi eng tabiiy. Brian/Emma — yangi avlod modellari,
# Andrew/Ava'ga qaraganda ancha jonli va barqaror o'qiydi.
RUSSIAN_VOICES: dict[str, tuple[str, ...]] = {
    "sardor": (
        "en-US-BrianMultilingualNeural",
        "en-US-AndrewMultilingualNeural",
        "en-AU-WilliamMultilingualNeural",
    ),
    "madina": (
        "en-US-EmmaMultilingualNeural",
        "en-US-AvaMultilingualNeural",
        "pt-BR-ThalitaMultilingualNeural",
    ),
}
# Qozoq/o'zbek kirill yozuviga xos harflar. Ular bo'lmasa kirill matn rus
# matni deb hisoblanadi.
CYRILLIC_MARKERS = set("әғқңөұүһіўҳ")
# Til turi -> SSML xml:lang
LANG_TO_SSML = {"uz": "uz-UZ", "en": "en-US", "ru": "ru-RU", "kk": "kk-KZ"}
# Ingliz matn uchun ovozlar (birinchisi ishlamasa keyingisi sinaladi).
# Ingliz matn uchun ovozlar. Birinchi ikkitasi yangi "multilingual"
# neyron ovozlar (Copilot ovozi) — eng tabiiy eshitiladiganlari.
ENGLISH_VOICES: dict[str, tuple[str, ...]] = {
    "sardor": (
        "en-US-AndrewMultilingualNeural",
        "en-US-BrianMultilingualNeural",
        "en-US-GuyNeural",
    ),
    "madina": (
        "en-US-AvaMultilingualNeural",
        "en-US-EmmaMultilingualNeural",
        "en-US-AriaNeural",
    ),
}

# ElevenLabs (pullik, ixtiyoriy): API kalit bo'lsa shu rejim ham ishlaydi.
ELEVEN_KEY = (os.getenv("ELEVENLABS_API_KEY") or "").strip()
ELEVEN_MODEL = "eleven_multilingual_v2"
ELEVEN_VOICES: dict[str, str] = {
    "sardor": "pNInz6obpgDQGcFmaJgB",   # Adam — erkak
    "madina": "21m00Tcm4TlvDq8ikWAM",   # Rachel — ayol
}
ENGINES: dict[str, str] = {
    "edge": "🎙 Oddiy (bepul)",
    "elevenlabs": "✨ ElevenLabs (pullik)",
}
DEFAULT_ENGINE = "edge"

DEFAULT_VOICE = "sardor"
DEFAULT_RATE = "+0%"
DEFAULT_PITCH = "+0Hz"
DEFAULT_LANG = "auto"      # "auto" | "uz" | "ru" | "en"

RATES: dict[str, str] = {
    "-25%": "🐢 Sekin",
    "+0%": "🚶 Normal",
    "+25%": "🏃 Tez",
    "+50%": "🚀 Juda tez",
}

PITCHES: dict[str, str] = {
    "-5Hz": "⬇️ Past",
    "+0Hz": "➡️ Normal",
    "+5Hz": "⬆️ Balan",
}

LANGUAGES: dict[str, str] = {
    "auto": "🌐 Avtomatik (matnga qarab)",
    "uz": "🇺🇿 O'zbek",
    "ru": "🇷🇺 Rus (kirill)",
    "en": "🇬🇧 Ingliz",
}

# ------------------------------------------------- server (webhook) sozlamalari

WEBHOOK_PATH = (os.getenv("WEBHOOK_PATH") or "/webhook").strip()
WEBHOOK_SECRET = (os.getenv("WEBHOOK_SECRET") or "").strip()
HOST = (os.getenv("HOST") or "0.0.0.0").strip()


def _port() -> int:
    try:
        return int(os.getenv("PORT") or "8080")
    except ValueError:
        return 8080


PORT = _port()


def _detect_webhook_url() -> str:
    """Serverlarning o'z muhit o'zgaruvchilaridan HTTPS manzilni topadi."""
    for name in ("WEBHOOK_URL", "RENDER_EXTERNAL_URL"):
        value = (os.getenv(name) or "").strip()
        if value:
            return value.rstrip("/")
    domain = (os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    if domain:
        return f"https://{domain.strip('/')}"
    return ""


def resolve_webhook_url() -> str:
    """Botning tashqi HTTPS manzili (bo'lmasa bo'sh satr)."""
    return _detect_webhook_url()

def _find_ffmpeg() -> str | None:
    """Tizimdagi ffmpeg yoki pip bilan o'rnatilgan (imageio-ffmpeg) nusxasi."""
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 — ixtiyoriy bog'liqlik
        return None


# ffmpeg bo'lsa mp3 -> ogg/opus qilinadi va bot "ovozli xabar" yuboradi.
FFMPEG = _find_ffmpeg()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
log = logging.getLogger("ovoz-bot")

router = Router()

# --------------------------------------------------------- persistent prefs (SQLite)
def _resolve_data_dir() -> Path:
    """Baza saqlanadigan papka.

    Railway volume `/data` ga ulangan bo'lsa, baza o'sha yerda turadi va
    qayta deploy qilinganda (konteyner yangilanganda) o'chib ketmaydi.
    Volume bo'lmasa loyiha papkasiga qaytamiz.
    """
    candidates: list[Path] = []
    env_dir = (os.getenv("DATA_DIR") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.extend([Path("/data"), BASE_DIR])
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if os.access(path, os.W_OK):
            return path
    return BASE_DIR


DATA_DIR = _resolve_data_dir()
DB_PATH = DATA_DIR / "bot_data.db"


def _db_exec(sql: str, params: tuple = ()) -> list | None:
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        if cur.description:
            return cur.fetchall()
        return None
    finally:
        conn.close()


async def db_init() -> None:
    await asyncio.to_thread(
        _db_exec,
        "CREATE TABLE IF NOT EXISTS user_prefs ("
        "user_id INTEGER PRIMARY KEY, voice TEXT, rate TEXT, pitch TEXT, lang TEXT)",
    )
    await asyncio.to_thread(
        _db_exec,
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)",
    )
    # eski bazalarga lang/engine ustunlarini qo'shish (migratsiya)
    for column in ("lang TEXT", "engine TEXT", "emotion INTEGER"):
        try:
            await asyncio.to_thread(
                _db_exec, f"ALTER TABLE user_prefs ADD COLUMN {column}"
            )
        except sqlite3.OperationalError:
            pass  # ustun allaqachon mavjud


async def load_all_prefs() -> None:
    rows = await asyncio.to_thread(
        _db_exec, "SELECT user_id, voice, rate, pitch, lang, engine, emotion FROM user_prefs"
    )
    for uid, v, r, pi, lang, eng, emo in (rows or []):
        user_voice[uid] = v or DEFAULT_VOICE
        user_rate[uid] = r or DEFAULT_RATE
        user_pitch[uid] = pi or DEFAULT_PITCH
        user_lang[uid] = lang or DEFAULT_LANG
        user_engine[uid] = eng or DEFAULT_ENGINE
        user_emotion[uid] = (emo is None) or bool(emo)


async def db_save_engine(user_id: int, engine: str) -> None:
    await asyncio.to_thread(
        _db_exec,
        "INSERT INTO user_prefs (user_id, engine) VALUES (?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET engine = excluded.engine",
        (user_id, engine),
    )


async def db_save_emotion(user_id: int, enabled: bool) -> None:
    await asyncio.to_thread(
        _db_exec,
        "INSERT INTO user_prefs (user_id, emotion) VALUES (?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET emotion = excluded.emotion",
        (user_id, 1 if enabled else 0),
    )


async def db_save(
    user_id: int,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
    lang: str | None = None,
) -> None:
    await asyncio.to_thread(
        _db_exec,
        "INSERT INTO user_prefs (user_id, voice, rate, pitch, lang) VALUES (?,?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "voice=COALESCE(?, voice), rate=COALESCE(?, rate), pitch=COALESCE(?, pitch), "
        "lang=COALESCE(?, lang)",
        (user_id, voice, rate, pitch, lang, voice, rate, pitch, lang),
    )


async def db_setting_get(key: str) -> str | None:
    """Bazadagi sozlama (masalan, bot tokeni) — volume'da saqlanadi."""
    rows = await asyncio.to_thread(
        _db_exec, "SELECT value FROM settings WHERE key = ?", (key,)
    )
    return rows[0][0] if rows else None


async def db_setting_set(key: str, value: str) -> None:
    await asyncio.to_thread(
        _db_exec,
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# in-memory cache (backed by SQLite)
user_voice: dict[int, str] = {}
user_rate: dict[int, str] = {}
user_pitch: dict[int, str] = {}
user_lang: dict[int, str] = {}
user_engine: dict[int, str] = {}
user_emotion: dict[int, bool] = {}
DEFAULT_EMOTION = True
last_request: dict[int, float] = {}
slot = asyncio.Semaphore(MAX_PARALLEL)
active_jobs: dict[int, asyncio.Task] = {}   # foydalanuvchi bo'yicha davom etayotgan ish


# ------------------------------------------------------------------ yordamchi

TEXT_START = (
    "<b>Salom! Men Ovoz Botman</b> 🎙\n\n"
    "Menga <b>istalgan matnni</b> yozib yuboring — men uni ovozga "
    "aylantirib, ovozli xabar qilib qaytaraman.\n\n"
    "Misol uchun: <i>Assalomu alaykum! Bugun havo juda issiq.</i>\n\n"
    "Buyruqlar:\n"
    "/ovoz — ovozni tanlash (erkak / ayol)\n"
    "/tezlik — ovoz tezligini sozlash\n"
    "/ton — ovoz tonini sozlash\n"
    "/til — tilni tanlash (avtomatik / o'zbek / rus / ingliz)\n"
    "/elevenlabs — ElevenLabs rejimi (pullik, API kalit kerak)\n"
    "/oddiy — bepul rejimga qaytish\n"
    "/yordam — yordam\n\n"
    "Fayl yuborish: .txt, .docx, .pdf fayllarni ham qabul qilaman.\n\n"
    "O'zbek, rus va ingliz tilidagi matnni ham o'qiy olaman (ovoz avtomatik moslashadi).\n\n"
    "Bot mutlaqo bepul — hech qanday to'lov yoki kalit kerak emas."
)

TEXT_HELP = (
    "<b>Qanday ishlataman?</b>\n\n"
    "1. Shunchaki matn yuboring — javoban ovoz keladi.\n"
    f"2. Matn uzunligi {MAX_CHARS} belgidan oshsa, avtomatik bo'lib yuboriladi.\n"
    f"3. Bitta so'rovda {MAX_TOTAL_CHARS} belgigacha matn yuborish mumkin.\n"
    "4. Ovozni almashtirish: /ovoz\n"
    "5. Tezlikni sozlash: /tezlik\n"
    "6. Tonni sozlash: /ton\n"
    "7. Fayl yuborish: .txt, .docx, .pdf\n"
    "8. Tilni qo'lda tanlash: /til\n"
    "9. Ruscha va inglizcha matn yuborsangiz ham o'qiyman (ovoz avtomatik almashadi).\n"
    "10. Tokenni yangilash: /token\n"
    "11. ElevenLabs rejimi: /elevenlabs (API kalit kerak), bepul rejim: /oddiy\n\n"
    "Pastdagi tugmalar orqali ham barcha sozlamalarni o'zgartirish mumkin.\n\n"
    "<b>Nima qila olmayman?</b>\n"
    "• Rasm, video va stikerlarni ovozga aylantirmayman.\n"
    "• Boshqa formatdagi fayllarni qabul qilmayman.\n\n"
    "Ovoz Microsoft Edge TTS xizmatida yaratiladi, shuning uchun internet uzilsa "
    "xato berishi mumkin — bir oz kutib qayta yuboring."
)


def token_keyboard(url: str) -> InlineKeyboardMarkup:
    """Token yangilash sahifasiga olib boradigan tugma."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Tokenni yangilash", url=url)]
        ]
    )


def eleven_keyboard(url: str) -> InlineKeyboardMarkup:
    """ElevenLabs API kalitini kiritish sahifasiga olib boradigan tugma."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ ELEVENLABS_API_KEY qo'shish", url=url)]
        ]
    )


# Matn yozmasdan bosib ishlatish uchun doimiy tugmalar.
BTN_VOICE = "🎙 Ovoz"
BTN_RATE = "⚡ Tezlik"
BTN_PITCH = "🎚 Ton"
BTN_LANG = "🌐 Til"
BTN_HELP = "ℹ️ Yordam"
BTN_ELEVEN = "✨ ElevenLabs"
BTN_NORMAL = "🎙 Oddiy rejim"
BTN_EMOTION = "🎭 Emotsiya"
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_VOICE), KeyboardButton(text=BTN_RATE)],
        [KeyboardButton(text=BTN_PITCH), KeyboardButton(text=BTN_LANG)],
        [KeyboardButton(text=BTN_ELEVEN), KeyboardButton(text=BTN_NORMAL)],
        [KeyboardButton(text=BTN_EMOTION), KeyboardButton(text=BTN_HELP)],
    ],
    resize_keyboard=True,
    input_field_placeholder="Matn yozing yoki tugmani bosing…",
)


def voice_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=label, callback_data=f"voice:{key}")]
        for key, (_uz, _ru, label) in VOICES.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


# O'zbek va ingliz tilini ajratish uchun eng ko'p uchraydigan so'zlar.
UZ_WORDS = frozenset(
    """
    va bu uchun bilan ham emas bor men sen biz siz ular qanday nima kerak keyin
    juda deb salom rahmat yaxshi hamma hammasi menga sizga bizga endi lekin
    chunki shu shuning ularning bolgan bogan boshqa yana faqat
    """.split()
)
EN_WORDS = frozenset(
    """
    the and is are was were of to in it you that this for with on be have has
    had not but they we he she his her my your from at as an or by will would
    can could should do does did been there their what when where who how all
    just about into more also than then so if no yes one two thank thanks
    hello please good today time day name world new like want need know see
    """.split()
)


# O'zbek va ingliz tilini ajratish uchun so'zlar va qo'shimchalar.
UZ_WORDS = frozenset(
    """
    va bu uchun bilan ham emas bor men sen biz siz ular qanday nima kerak keyin
    juda deb salom rahmat yaxshi hamma hammasi menga sizga bizga endi lekin
    chunki shu shuning ularning bolgan bogan boshqa yana faqat qalaysan
    qayerda nechta qancha nimaga kim
    """.split()
)
EN_WORDS = frozenset(
    """
    the and is are was were of to in it you i that this for with on be have has
    had not but they we he she his her him my your from at as an or by will
    would can could should do does did been there their what when where who
    how all just about into more also than then so if no yes one two thank
    thanks hello hi please good morning evening night today tomorrow time day
    name world new like love want need know see fine great nice sorry welcome
    help work home school water food book friend family mother father brother
    sister child children man woman people year week month hour minute money
    city country language english uzbek russian right left again always never
    maybe here now let us our because while both each other some any much many
    very only even still well back down up out off over under between through
    after before during without around against why story once long ago
    """.split()
)

# Qo'shimchalar: avval o'zbekchani tekshiramiz, mos kelsa inglizcha hisoblanmaydi.
UZ_SUFFIXES = (
    "lar", "ning", "dan", "ga", "da", "ni", "miz", "siz", "im", "si", "dagi",
    "ding", "gan", "man", "san", "yap", "moq", "qan", "dir", "mi",
)
EN_SUFFIXES = ("ing", "tion", "sion", "ed", "ly", "ous", "ive", "ness", "ment", "ful", "ally")


def _language_scores(text: str) -> tuple[float, float]:
    """Matn uchun (o'zbek, ingliz) baholarini hisoblaydi."""
    low = text.lower()
    for apos in ("\u02bb", "\u2018", "\u2019", "`"):
        low = low.replace(apos, "'")

    uz = 0.0
    en = 0.0
    for w in _re.findall(r"[a-z']+", low):
        if w in UZ_WORDS:
            uz += 2
        if w in EN_WORDS:
            en += 2
        if len(w) > 2:
            if w.endswith(UZ_SUFFIXES):
                uz += 0.6
            elif w.endswith(EN_SUFFIXES):
                en += 0.8

    # o' / g' — o'zbek lotin yozuvining aniq belgisi
    uz += 2.5 * len(_re.findall(r"[a-z][og]'", low))
    # ingliz tiliga xos harf birikmalari
    en += 0.8 * len(_re.findall(r"th|wh|gh|ck|qu|ee|oo", low))
    # yakka "c" va "w" o'zbek lotin yozuvida deyarli uchramaydi (ch dan tashqari)
    en += 0.8 * len(_re.findall(r"c(?!h)", low))
    en += 0.6 * len(_re.findall(r"w", low))
    return uz, en


def detect_language(text: str) -> str:
    """Matn tilini aniqlaydi: "uz", "en", "ru" yoki "kk"."""
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return "uz"
    cyr = sum(1 for ch in letters if "\u0400" <= ch <= "\u04ff")
    if cyr / len(letters) > 0.5:
        # maxsus harflar bo'lsa qozoq/o'zbek kirill, aks holda rus tili
        if any(ch.lower() in CYRILLIC_MARKERS for ch in letters):
            return "kk"
        return "ru"

    uz_score, en_score = _language_scores(text)
    if en_score > uz_score:
        return "en"
    return "uz"


def lang_kind(text: str, lang_pref: str = DEFAULT_LANG) -> str:
    """Til turi: "uz" | "en" | "ru" | "kk" (qo'lda tanlov ustuvor)."""
    if lang_pref in ("uz", "en", "ru"):
        return lang_pref
    return detect_language(text)


def pick_voice_codes(voice_key: str, text: str, lang_pref: str = DEFAULT_LANG) -> list[str]:
    """Matn tiliga mos ovozlar zanjirini qaytaradi.

    Qo'lda tanlangan til ("uz", "ru", "en") bo'lsa aniqlash o'tkazib
    yuboriladi; "auto" bo'lsa matn tiliga qarab tanlanadi.
    """
    uz_code, cyr_code, _label = VOICES[voice_key]
    kind = lang_kind(text, lang_pref)

    if kind == "ru":
        # ruscha: multilingual neyron ovoz (ona tili talaffuzi), zaxira — kk
        return [*RUSSIAN_VOICES.get(voice_key, ()), cyr_code]
    if kind == "kk":
        return [cyr_code, *CYRILLIC_FALLBACKS.get(voice_key, ())]
    if kind == "en":
        return [*ENGLISH_VOICES.get(voice_key, ()), uz_code]
    return [uz_code]


def _clamp_percent(value: str, limit: int) -> str:
    """Tezlikni ±limit% ichida ushlaydi (juda tez o'qish sun'iy eshitiladi)."""
    m = _re.fullmatch(r"\s*([+-]?)(\d+)\s*%\s*", value or "")
    if not m:
        return value
    sign, num = m.groups()
    n = int(num) * (-1 if sign == "-" else 1 if sign == "+" else 1)
    return f"{max(-limit, min(limit, n)):+d}%"


def _clamp_hz(value: str, limit: int) -> str:
    """Tonni ±limit Hz ichida ushlaydi (baland/past ton robotga o'xshatadi)."""
    m = _re.fullmatch(r"\s*([+-]?)(\d+)\s*Hz\s*", value or "")
    if not m:
        return value
    sign, num = m.groups()
    n = int(num) * (-1 if sign == "-" else 1)
    return f"{max(-limit, min(limit, n)):+d}Hz"


def prosody_for(kind: str, rate: str, pitch: str) -> tuple[str, str]:
    """Ovozga mos tezlik va tonni qaytaradi.

    Ingliz matn foydalanuvchi tanlagan +50%/+5Hz kabi sozlamalarda sun'iy
    eshitiladi, shu sabab ingliz matn doim neytral (+0%/+0Hz) ohangda
    o'qiladi. Boshqa tillarda tanlov saqlanadi.
    """
    if kind == "en":
        return DEFAULT_RATE, DEFAULT_PITCH
    if kind == "ru":
        # ruscha tabiiy ohang: chegaradan chiqqan tezlik/ton robotga o'xshatadi
        return _clamp_percent(rate, 15), _clamp_hz(pitch, 10)
    return rate, pitch


def rate_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"rate:{val}")] for val, label in RATES.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pitch_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"pitch:{val}")] for val, label in PITCHES.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lang_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"lang:{key}")] for key, label in LANGUAGES.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_engine(user_id: int) -> str:
    return user_engine.get(user_id, DEFAULT_ENGINE)


def get_emotion(user_id: int) -> bool:
    return user_emotion.get(user_id, DEFAULT_EMOTION)


def get_prefs(user_id: int) -> tuple[str, str, str, str]:
    if user_id not in user_voice:
        user_voice[user_id] = DEFAULT_VOICE
        user_rate[user_id] = DEFAULT_RATE
        user_pitch[user_id] = DEFAULT_PITCH
        user_lang[user_id] = DEFAULT_LANG
    return (
        user_voice[user_id],
        user_rate[user_id],
        user_pitch[user_id],
        user_lang.get(user_id, DEFAULT_LANG),
    )


import re as _re


def _sanitize_text(text: str) -> str:
    """Edge TTS notanish belgilarni (emoji va boshqalar) olib tashlaydi."""
    # emoji va boshqa symbol diapazonlarini olib tashlash
    text = _re.sub(
        r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE00-\U0000FE0F\U0000200D]",
        "",
        text,
    )
    # ortiqcha bo'shliqlarni birlashtirish
    text = _re.sub(r"\s+", " ", text).strip()
    return text


# --------------------------------------------------------------- SSML til belgisi
# edge-tts SSML ichida xml:lang doim 'en-US' bo'ladi. Multilingual ovozlar matn
# tilini o'zi aniqlasa ham, to'g'ri belgi bilan rus/o'zbek matnni aniq ona tili
# talaffuzida o'qiydi.
# Patch edge-tts ichki `mkssml` funksiyasiga tayanadi. Kutubxona yangilanib
# bu funksiya yo'qolsa yoki boshqa SSML qaytarsa, patch o'rnatilmaydi va bot
# avvalgidek ishlaydi (xml:lang='en-US' bilan) — ishga tushmay qolmaydi.
_SSML_LANG: contextvars.ContextVar[str | None] = contextvars.ContextVar("ssml_lang", default=None)
_SSML_PATCH_OK = False


class _SsmlProbe:
    """mkssml sinovi uchun TTSConfig o'rnini bosuvchi eng kichik obyekt."""

    voice = "en-US-GuyNeural"
    pitch = "+0Hz"
    rate = "+0%"
    volume = "+0%"


def _install_ssml_lang_patch() -> bool:
    """edge-tts SSML'iga xml:lang qo'shadigan patch'ni xavfsiz o'rnatadi.

    Funksiya topilmasa yoki kutilgan SSML'ni qaytarmasa, False qaytaradi
    (patch qo'llanmaydi, TTS o'zgarishsiz ishlaydi).
    """
    module = getattr(edge_tts, "communicate", None)
    original = getattr(module, "mkssml", None)
    if not callable(original):
        return False

    try:
        probe = original(_SsmlProbe(), "test")
    except Exception:  # noqa: BLE001 — imzo o'zgargan bo'lishi mumkin
        return False
    if not isinstance(probe, str) or "xml:lang='en-US'" not in probe:
        return False

    def patched(tc, escaped_text):  # noqa: ANN001, ANN201 — edge-tts internallari
        ssml = original(tc, escaped_text)
        lang = _SSML_LANG.get()
        if not lang or not isinstance(ssml, str):
            return ssml
        # Faqat ildiz xml:lang almashtiriladi. <lang>/<break>/ichki <prosody>
        # kabi qo'shimcha teglar bepul endpoint tomonidan rad etiladi (ulanish
        # 1007 xato bilan yopiladi), shu sabab ular qo'shilmaydi.
        return ssml.replace("xml:lang='en-US'", f"xml:lang='{lang}'", 1)

    try:
        module.mkssml = patched
    except Exception:  # noqa: BLE001
        return False
    return True


try:
    _SSML_PATCH_OK = _install_ssml_lang_patch()
except Exception:  # noqa: BLE001 — bot hech qanday holatda to'xtamaydi
    _SSML_PATCH_OK = False


def _voice_locale(voice: str) -> str:
    parts = voice.split("-")
    return "-".join(parts[:2]) if len(parts) >= 2 else "en-US"


async def synthesize(
    text: str,
    voices: list[str] | str,
    rate: str = DEFAULT_RATE,
    pitch: str = DEFAULT_PITCH,
    ssml_lang: str | None = None,
    volume: str = "+0%",
) -> tuple[Path, str]:
    """Matnni mp3 faylga aylantiradi va ishlatilgan ovozni qaytaradi.

    Edge TTS vaqti-vaqti bilan ulanishni uzadi yoki bo'sh audio qaytaradi
    (NoAudioReceived / ConnectionClosedBeforeAudio). Shu sabab avval shu
    ovozda uch xil SSML bilan (matn tili, ovoz tili, til belgisisiz), keyin
    ro'yxatdagi keyingi ovozlarda urinamiz.
    """
    if isinstance(voices, str):
        voices = [voices]
    # Uzun bo'laklar sekinroq yaratiladi: har 25 belgi uchun 1s, kamida 60s.
    timeout = max(60.0, len(text) / 25)
    last_exc: Exception | None = None
    for voice in voices:
        # 1: matn tiliga mos xml:lang, 2: ovozning o'z tili, 3: til belgisisiz
        lang_plan: tuple[str | None, ...] = (ssml_lang, _voice_locale(voice), None)
        for attempt, attempt_lang in enumerate(lang_plan):
            out = TMP_DIR / f"tts_{time.time_ns()}.mp3"
            token = _SSML_LANG.set(attempt_lang) if _SSML_PATCH_OK and attempt_lang else None
            try:
                communicate = edge_tts.Communicate(
                    text=text, voice=voice, rate=rate, pitch=pitch, volume=volume
                )
                await asyncio.wait_for(communicate.save(str(out)), timeout=timeout)
                if not out.exists() or out.stat().st_size < 800:
                    out.unlink(missing_ok=True)
                    raise RuntimeError("Ovoz fayli bo'sh keldi")
                return out, voice
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                cleanup(out)
                if attempt < len(lang_plan) - 1:
                    await asyncio.sleep(0.8 * (attempt + 1))
            finally:
                if token is not None:
                    _SSML_LANG.reset(token)
        log.warning(
            "Ovoz ishlamadi: %s (%s), keyingi variant sinaladi",
            voice,
            type(last_exc).__name__ if last_exc else "?",
        )
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Ovoz yaratilmadi")


# ------------------------------------------------------- ruscha emotsiya bilan
# Bepul Edge endpoint SSML ichida faqat tashqi <prosody> ni qabul qiladi:
# <lang>, <break>, ichki <prosody> yoki <mstts:express-as> yuborilsa ulanish
# 1007 xato bilan yopiladi (tekshirilgan). Shu sabab emotsiya boshqacha
# beriladi: matn gaplarga bo'linadi, har bir gap ma'nosi va kuchiga qarab
# biroz tezroq/sekinroq, balandroq/pastroq o'qiladi, gaplar orasiga tinish
# belgisiga mos tabiiy pauza qo'shiladi va hammasi bitta faylga ulanadi.
RU_EMOTION_WORDS: dict[str, tuple[str, ...]] = {
    "happy": (
        "рад", "радост", "отличн", "прекрасн", "супер", "класс", "здоров",
        "любл", "счаст", "ура", "поздрав", "спасибо", "молодц", "приятн",
        "хорош", "восхит", "обожа",
    ),
    "sad": (
        "грустн", "печальн", "жаль", "жалко", "увы", "извин", "прости",
        "прощай", "потеря", "скучн", "устал", "болит", "плохо", "тяжело",
        "одинок", "больно", "несчаст",
    ),
    "angry": (
        "ненавиж", "бесит", "достало", "злюсь", "злит", "отврат", "надоел",
        "хватит", "оскорб",
    ),
}

# O'zbekcha va inglizcha emotsiya so'zlari (ildizlar). Ruscha uchun RU_EMOTION_WORDS ishlatiladi.
UZ_EMOTION_WORDS: dict[str, tuple[str, ...]] = {
    "happy": (
        "yaxshi", "zo'r", "ajoyib", "rahmat", "barakalla", "tabrik", "quvon",
        "super", "zo'r", "baxt", "xursand", "marhamat", "alo", "zor", "rahat",
    ),
    "sad": (
        "afsus", "kechir", "uzr", "yomon", "qiyin", "og'ir", "achinarli",
        "tushkun", "yig'la", "yolg'iz", "xafa", "noroz", "alam", "dard",
    ),
    "angry": (
        "nafrat", "jahl", "bezor", "g'azab", "yomon", "yaramas", "bema'ni",
        "to'xta", "bas", "qahar", "g'azablan", "jirkan",
    ),
}

EN_EMOTION_WORDS: dict[str, tuple[str, ...]] = {
    "happy": (
        "great", "awesome", "wonderful", "amazing", "thanks", "thank", "love",
        "happy", "congrat", "excellent", "fantastic", "joy", "glad", "super",
        "nice", "beautiful", "perfect",
    ),
    "sad": (
        "sorry", "sad", "unfortunate", "miss", "lost", "alone", "pain",
        "hurt", "regret", "apolog", "tragic", "grief", "depress", "upset",
    ),
    "angry": (
        "hate", "angry", "terrible", "awful", "stupid", "idiot", "furious",
        "annoy", "disgust", "outrage", "mad", "rage", "worst", "horrible",
    ),
}

EMOTION_WORDS_BY_LANG: dict[str, dict[str, tuple[str, ...]]] = {
    "ru": RU_EMOTION_WORDS,
    "kk": RU_EMOTION_WORDS,
    "uz": UZ_EMOTION_WORDS,
    "en": EN_EMOTION_WORDS,
}

# emotsiya -> (tezlik %, ton Hz, ovoz balandligi %)
# Ataylab yumshoq qiymatlar: bir gapdan ikkinchisiga o'tish sezilarli, lekin
# sun'iy "sakrash" bo'lib eshitilmaydigan darajada.
RU_EMOTION_PROFILE: dict[str, tuple[int, int, int]] = {
    "happy": (5, 3, 5),
    "sad": (-8, -3, -5),
    "angry": (6, 3, 7),
    "question": (-3, 3, 0),
    "exclaim": (4, 2, 4),
    "neutral": (0, 0, 0),
}
# Qo'shni bo'laklar orasidagi eng katta farq (tezlik %, ton Hz, balandlik %).
# Kattaroq farq talab qilinsa ham, ohang bir necha gapda asta siljiydi.
RU_MAX_STEP: tuple[int, int, int] = (4, 2, 4)
MAX_RU_SEGMENTS = 4      # bitta xabar uchun eng ko'p ohang bo'lagi (kechikish chegarasi)

# Gap oxiridagi belgi -> undan keyingi pauza (ms). Bepul Edge endpoint SSML
# ichida <break> qabul qilmaydi, shuning uchun pauza bo'laklar orasiga
# sukunat qo'shib beriladi — bu tabiiy nafas/ma'no ajratishini eslatadi.
# Bo'laklarning o'z chetidagi sukunati kesib tashlanadi (_concat_mp3),
# shuning uchun bu qiymatlar butun gap oralig'ini bildiradi.
RU_PAUSES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("…", "..."), 620),
    (("?",), 520),
    (("!",), 500),
    ((".",), 430),
    ((",", ";", ":", "—", "-"), 260),
)
RU_PAUSE_DEFAULT = 330


def _sentence_split(text: str) -> list[str]:
    return [p for p in _re.split(r"(?<=[.!?…])\s+", text.strip()) if p.strip()]


def _emotion_of(sentence: str, kind: str = "ru") -> tuple[str, float]:
    """Gap ohangi va kuchi: ("sad", 1.0..1.6).

    Kuch gapdagi emotsional so'zlar soni va "!!" kabi belgilardan olinadi.
    Tilga qarab mos so'zlar ro'yxati ishlatiladi; topilmasa tinish belgilari
    bo'yicha (savol, undov, katta harflar) ohang tanlanadi.
    """
    low = sentence.lower()
    if kind in ("ru", "kk"):
        word_re = r"[а-яё]+"
    else:
        word_re = r"[a-zʻʼ'’\-]+"
    words = _re.findall(word_re, low)
    lang_words = EMOTION_WORDS_BY_LANG.get(kind, EMOTION_WORDS_BY_LANG["en"])
    for name in ("angry", "sad", "happy"):
        stems = lang_words.get(name, ())
        hits = sum(1 for w in words if any(stem in w for stem in stems))
        if hits:
            boost = 1.0 + 0.3 * (min(hits, 3) - 1)
            if sentence.count("!") >= 2:
                boost += 0.2
            return name, min(boost, 1.6)
    if "?" in sentence:
        return "question", 1.0
    if "!" in sentence:
        return "exclaim", 1.2 if sentence.count("!") >= 2 else 1.0
    # KATTA harflar bilan yozilgan so'z urg'u bo'lib o'qiladi.
    if _re.search(r"\b[А-ЯЁ]{3,}\b", sentence) or _re.search(r"\b[A-Z]{3,}\b", sentence):
        return "exclaim", 1.1
    return "neutral", 1.0


def _pause_after(text: str) -> int:
    """Bo'lak oxiridagi belgiga qarab pauza (ms)."""
    tail = text.rstrip()
    for marks, ms in RU_PAUSES:
        if tail.endswith(marks):
            return ms
    return RU_PAUSE_DEFAULT


def _percent_int(base: str, limit: int) -> int:
    m = _re.fullmatch(r"\s*([+-]?)(\d+)\s*%\s*", base or "")
    n = 0 if not m else int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
    return max(-limit, min(limit, n))


def _hz_int(base: str, limit: int) -> int:
    m = _re.fullmatch(r"\s*([+-]?)(\d+)\s*Hz\s*", base or "")
    n = 0 if not m else int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
    return max(-limit, min(limit, n))


def emotion_segments(
    text: str, rate: str, pitch: str, kind: str = "ru"
) -> list[tuple[str, str, str, str, int]]:
    """Matnni ohang bo'laklariga bo'ladi: (matn, tezlik, ton, balandlik, pauza).

    Ohang keskin sakramasligi uchun har bo'lak oldingi bo'lakdan cheklangan
    qadam bilan siljiydi (RU_MAX_STEP): foydalanuvchi tanlagan tezlik/ton
    asos bo'lib qoladi, emotsiya esa ustiga yumshoq qatlam bo'lib qo'shiladi.
    """
    sentences = _sentence_split(text)
    # "Ура! Мы победили!" kabi qisqa xabarlar ham emotsiya bilan o'qilsin.
    if len(sentences) < 2 or len(text) < 12:
        return [(text, rate, pitch, "+0%", 0)]

    groups: list[list] = []  # [emotsiya, kuch, [gaplar]]
    for sentence in sentences:
        emo, boost = _emotion_of(sentence, kind)
        if groups and groups[-1][0] == emo:
            groups[-1][1] = max(groups[-1][1], boost)
            groups[-1][2].append(sentence)
        else:
            groups.append([emo, boost, [sentence]])
    # Juda ko'p bo'lak so'rovni sekinlashtiradi: oxirgilarini birlashtiramiz.
    while len(groups) > MAX_RU_SEGMENTS:
        _emo, boost, tail = groups.pop()
        groups[-1][1] = max(groups[-1][1], boost)
        groups[-1][2].extend(tail)
    # Bir xil ohangdagi qo'shni bo'laklarga bo'lib yubormaymiz.
    merged: list[list] = []
    for emo, boost, parts in groups:
        if merged and merged[-1][0] == emo:
            merged[-1][1] = max(merged[-1][1], boost)
            merged[-1][2].extend(parts)
        else:
            merged.append([emo, boost, parts])
    groups = merged

    base_rate = _percent_int(rate, 25)
    base_pitch = _hz_int(pitch, 14)
    prev = (base_rate, base_pitch, 0)

    segments: list[tuple[str, str, str, str, int]] = []
    for emo, boost, parts in groups:
        d_rate, d_pitch, d_volume = RU_EMOTION_PROFILE.get(
            emo, RU_EMOTION_PROFILE["neutral"]
        )
        # Kuchli gapda ohang ko'proq siljiydi, lekin chegaradan chiqmaydi.
        d_rate = int(round(d_rate * boost))
        d_pitch = int(round(d_pitch * boost))
        d_volume = int(round(d_volume * boost))
        # "..." bilan tugagan gap cho'zilib, pasayib o'qiladi.
        if parts[-1].rstrip().endswith(("…", "...")):
            d_rate -= 3
            d_pitch -= 1
        target = (base_rate + d_rate, base_pitch + d_pitch, d_volume)
        # Har bo'lak oldingi ohangdan eng ko'p RU_MAX_STEP uzoqlashadi.
        cur = tuple(
            prev[i] + max(-RU_MAX_STEP[i], min(RU_MAX_STEP[i], target[i] - prev[i]))
            for i in range(3)
        )
        prev = cur
        segments.append(
            (
                " ".join(parts),
                f"{cur[0]:+d}%",
                f"{cur[1]:+d}Hz",
                f"{cur[2]:+d}%",
                _pause_after(parts[-1]),
            )
        )
    return segments


async def _concat_mp3(parts: list[Path], pauses: list[int] | None = None) -> Path | None:
    """Bo'laklarni pauzalar bilan bitta mp3 ga ulaydi (ffmpeg bo'lmasa None)."""
    if not FFMPEG or len(parts) < 2:
        return None
    out = TMP_DIR / f"tts_{time.time_ns()}.mp3"
    n = len(parts)
    gaps = list(pauses or [])
    while len(gaps) < n - 1:
        gaps.append(RU_PAUSE_DEFAULT)

    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    for part in parts:
        args += ["-i", str(part)]
    # Har bo'lak orasiga sukunat: gap chegarasidagi tabiiy nafas/pauza.
    for i in range(n - 1):
        args += [
            "-f", "lavfi", "-t", f"{max(0, gaps[i]) / 1000:.3f}",
            "-i", "anullsrc=r=24000:cl=mono",
        ]
    # Har bo'lakning bosh/oxiridagi sukunat kesiladi (pastda o'zimiz qo'shamiz),
    # aks holda pauza ikki marta qo'shilib o'qish cho'zilib ketadi.
    # apad: kesilgan so'z oxiri zaiflashib qolmasligi uchun 50 ms himoya.
    trim = (
        "silenceremove=start_periods=1:start_duration=0.06:start_threshold=-45dB,"
        "areverse,"
        "silenceremove=start_periods=1:start_duration=0.06:start_threshold=-45dB,"
        "areverse,apad=pad_dur=0.05"
    )
    chain = "".join(f"[{i}:a]{trim}[p{i}];" for i in range(n))
    # Input tartibi: bo'lak, sukunat, bo'lak, sukunat, ...
    order: list[str] = []
    for i in range(n):
        order.append(f"[p{i}]")
        if i < n - 1:
            order.append(f"[{n + i}:a]")
    chain += "".join(order) + f"concat=n={len(order)}:v=0:a=1[out]"
    args += [
        "-filter_complex", chain, "-map", "[out]",
        "-c:a", "libmp3lame", "-b:a", "64k", "-ar", "24000", "-ac", "1",
        str(out),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await proc.communicate()
    except OSError as exc:
        log.warning("ffmpeg birlashtira olmadi: %s", exc)
        return None
    if proc.returncode == 0 and out.exists() and out.stat().st_size > 800:
        return out
    log.warning("Birlashtirish xatosi: %s", (stderr or b"").decode("utf-8", "ignore")[:200])
    cleanup(out)
    return None


async def synthesize_emotional(
    text: str,
    voices: list[str] | str,
    rate: str = DEFAULT_RATE,
    pitch: str = DEFAULT_PITCH,
    ssml_lang: str | None = None,
    kind: str | None = None,
) -> tuple[Path, str]:
    """Matnni emotsiya bilan o'qiydi (barcha tillar).

    Har bir gap ohangi bilan alohida yaratiladi va bitta faylga ulanadi.
    Biror qadam ishlamasa (ffmpeg yo'q, ulanish uzildi), oddiy usulga
    qaytiladi — foydalanuvchi baribir ovoz oladi.
    """
    if kind is None:
        k = (ssml_lang or "en-US").split("-")[0].lower()
        kind = k if k in ("ru", "uz", "en", "kk") else "en"
    segments = emotion_segments(text, rate, pitch, kind)
    if len(segments) < 2 or not FFMPEG:
        return await synthesize(text, voices, rate, pitch, ssml_lang)

    parts: list[Path] = []
    used_voice: str | None = None
    try:
        # Bo'laklar parallel yaratiladi: kechikish bo'laklar soniga qarab
        # cho'zilib ketmaydi (eng sekin bo'lak qancha olsa, shuncha kutamiz).
        results = await asyncio.gather(
            *[
                synthesize(t, voices, r, p, ssml_lang, v)
                for t, r, p, v, _pause in segments
            ],
            return_exceptions=True,
        )
        failed: BaseException | None = None
        voices_used: set[str] = set()
        for item in results:
            if isinstance(item, BaseException):
                failed = failed or item
                continue
            seg_part, seg_voice = item
            parts.append(seg_part)
            voices_used.add(seg_voice)
        if failed is not None:
            raise failed
        if len(voices_used) > 1:
            # Turli ovozlar aralashib ketmasin: bitta ovozda qaytadan o'qiymiz.
            log.warning("Emotsiyada ovozlar mos kelmadi: %s", sorted(voices_used))
            return await synthesize(text, voices, rate, pitch, ssml_lang)
        used_voice = next(iter(voices_used), None)
        merged = await _concat_mp3(parts, [seg[4] for seg in segments[:-1]])
        if merged is not None:
            return merged, used_voice or str(voices)
        log.warning("Emotsiyali o'qish birlashtirilmadi, oddiy usulga qaytildi")
        return await synthesize(text, voices, rate, pitch, ssml_lang)
    finally:
        for part in parts:
            cleanup(part)


async def to_voice_note(src: Path) -> Path | None:
    """mp3 -> ogg/opus (Telegram ovozli xabari). ffmpeg bo'lmasa None."""
    if not FFMPEG:
        return None
    dst = src.with_suffix(".ogg")
    proc = await asyncio.create_subprocess_exec(
        FFMPEG, "-y", "-i", str(src),
        "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-ac", "1",
        str(dst),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.communicate()
    if proc.returncode == 0 and dst.exists() and dst.stat().st_size > 0:
        return dst
    return None


def cleanup(*paths: Path | None) -> None:
    for path in paths:
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def split_chunks(text: str, max_len: int = MAX_CHARS) -> list[str]:
    """Matnni jumlalar/so'zlar bo'yicha bo'laklarga ajratadi."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    import re

    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks: list[str] = []
    current = ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        if len(current) + len(s) + 1 <= max_len:
            current = (current + " " + s).strip() if current else s
        else:
            if current:
                chunks.append(current)
            if len(s) > max_len:
                words = s.split()
                cur = ""
                for w in words:
                    if len(cur) + len(w) + 1 <= max_len:
                        cur = (cur + " " + w).strip() if cur else w
                    else:
                        if cur:
                            chunks.append(cur)
                        cur = w
                if cur:
                    chunks.append(cur)
                current = ""
            else:
                current = s
    if current:
        chunks.append(current)
    return chunks or [text]


def extract_text_from_file(path: Path, name: str) -> str:
    name = name.lower()
    if name.endswith(".txt"):
        for enc in ("utf-8", "cp1251", "latin-1"):
            try:
                return path.read_text(encoding=enc)
            except UnicodeDecodeError:
                continue
        return path.read_text(encoding="utf-8", errors="replace")
    if name.endswith(".docx"):
        from docx import Document

        doc = Document(str(path))
        return "\n".join(p.text for p in doc.paragraphs)
    if name.endswith(".pdf"):
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    return ""


# ------------------------------------------------------------------ buyruqlar

OWNER_CHAT_ID: int | None = None


async def remember_owner(message: Message) -> None:
    """Token yangilanganda tasdiq xabari shu chatga yuboriladi."""
    global OWNER_CHAT_ID
    if OWNER_CHAT_ID == message.chat.id:
        return
    OWNER_CHAT_ID = message.chat.id
    with contextlib.suppress(Exception):
        await db_setting_set("owner_chat_id", str(message.chat.id))


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await remember_owner(message)
    await message.answer(TEXT_START, reply_markup=MAIN_KEYBOARD)
    url = _token_page_url()
    owner = await _owner_chat_id()
    if url and owner is not None and message.chat.id == owner:
        await message.answer("🔑 Tokenni yangilash", reply_markup=token_keyboard(url))


@router.message(Command("token"))
async def cmd_token(message: Message) -> None:
    """Token bekor qilinsa, yangi tokenni kiritish sahifasini beradi."""
    url = _token_page_url()
    if not url:
        await message.answer("Token sahifasi hozircha tayyor emas.")
        return
    owner = await _owner_chat_id()
    is_owner = message.chat.type == "private" and (
        owner is None or message.chat.id == owner
    )
    if not is_owner:
        await message.answer("Token sahifasi faqat bot egasiga ko'rinadi.")
        return
    await message.answer(
        "🔑 <b>Tokenni yangilash</b>\n\n"
        "Token bekor qilingan yoki almashtirmoqchi bo'lsangiz, shu sahifadan "
        "yangi tokenni kiriting — bot darhol ishlaydi.",
        reply_markup=token_keyboard(url),
    )


@router.message(Command("help", "yordam"))
@router.message(F.text == BTN_HELP)
async def cmd_help(message: Message) -> None:
    await message.answer(TEXT_HELP, reply_markup=MAIN_KEYBOARD)


@router.message(Command("ovoz"))
@router.message(F.text == BTN_VOICE)
async def cmd_voice(message: Message) -> None:
    uid = message.from_user.id
    voice_key, _rate, _pitch, _lang = get_prefs(uid)
    await message.answer(
        f"Hozirgi ovoz: <b>{VOICES[voice_key][2]}</b>\n\nBoshqa ovozni tanlang:",
        reply_markup=voice_keyboard(),
    )


@router.message(Command("tezlik"))
@router.message(F.text == BTN_RATE)
async def cmd_rate(message: Message) -> None:
    uid = message.from_user.id
    _voice, rate, _pitch, _lang = get_prefs(uid)
    label = RATES.get(rate, rate)
    await message.answer(
        f"Hozirgi tezlik: <b>{label}</b>\n\nYangi tezlikni tanlang:",
        reply_markup=rate_keyboard(),
    )


@router.message(Command("ton"))
@router.message(F.text == BTN_PITCH)
async def cmd_pitch(message: Message) -> None:
    uid = message.from_user.id
    _voice, _rate, pitch, _lang = get_prefs(uid)
    label = PITCHES.get(pitch, pitch)
    await message.answer(
        f"Hozirgi ton: <b>{label}</b>\n\nYangi tonni tanlang:",
        reply_markup=pitch_keyboard(),
    )


@router.callback_query(F.data.startswith("voice:"))
async def on_voice_pick(callback: CallbackQuery) -> None:
    key = (callback.data or "").split(":", 1)[1]
    if key not in VOICES:
        await callback.answer("Bunday ovoz yo'q", show_alert=True)
        return
    uid = callback.from_user.id
    user_voice[uid] = key
    get_prefs(uid)
    await db_save(uid, voice=key)
    await callback.answer("Ovoz almashtirildi ✅")
    await callback.message.edit_text(
        f"Tanlangan ovoz: <b>{VOICES[key][2]}</b>\n\nEndi matn yuboring — shu ovozda o'qib beraman."
    )


@router.callback_query(F.data.startswith("rate:"))
async def on_rate_pick(callback: CallbackQuery) -> None:
    val = (callback.data or "").split(":", 1)[1]
    if val not in RATES:
        await callback.answer("Bunday tezlik yo'q", show_alert=True)
        return
    uid = callback.from_user.id
    user_rate[uid] = val
    get_prefs(uid)
    await db_save(uid, rate=val)
    await callback.answer("Tezlik almashtirildi ✅")
    await callback.message.edit_text(
        f"Tanlangan tezlik: <b>{RATES[val]}</b>\n\nEndi matn yuboring."
    )


@router.callback_query(F.data.startswith("pitch:"))
async def on_pitch_pick(callback: CallbackQuery) -> None:
    val = (callback.data or "").split(":", 1)[1]
    if val not in PITCHES:
        await callback.answer("Bunday ton yo'q", show_alert=True)
        return
    uid = callback.from_user.id
    user_pitch[uid] = val
    get_prefs(uid)
    await db_save(uid, pitch=val)
    await callback.answer("Ton almashtirildi ✅")
    await callback.message.edit_text(
        f"Tanlangan ton: <b>{PITCHES[val]}</b>\n\nEndi matn yuboring."
    )


@router.message(Command("til", "lang"))
@router.message(F.text == BTN_LANG)
async def cmd_lang(message: Message) -> None:
    uid = message.from_user.id
    _voice, _rate, _pitch, lang = get_prefs(uid)
    await message.answer(
        f"Hozirgi rejim: <b>{LANGUAGES.get(lang, LANGUAGES[DEFAULT_LANG])}</b>\n\n"
        "Tilni qo'lda tanlang yoki avtomatik qoldiring "
        "(avtomatik rejimda til matndan aniqlanadi):",
        reply_markup=lang_keyboard(),
    )


@router.callback_query(F.data.startswith("lang:"))
async def on_lang_pick(callback: CallbackQuery) -> None:
    val = (callback.data or "").split(":", 1)[1]
    if val not in LANGUAGES:
        await callback.answer("Bunday til yo'q", show_alert=True)
        return
    uid = callback.from_user.id
    user_lang[uid] = val
    get_prefs(uid)
    await db_save(uid, lang=val)
    await callback.answer("Til almashtirildi ✅")
    await callback.message.edit_text(
        f"Tanlangan til: <b>{LANGUAGES[val]}</b>\n\nEndi matn yuboring."
    )


@router.message(Command("elevenlabs", "eleven"))
@router.message(F.text == BTN_ELEVEN)
async def cmd_eleven(message: Message) -> None:
    """ElevenLabs rejimini yoqadi (faqat API kalit mavjud bo'lsa)."""
    uid = message.from_user.id
    if not ELEVEN_KEY:
        url = _eleven_page_url()
        text = (
            "✨ <b>ElevenLabs rejimi</b>\n\n"
            "Bu rejim eng tabiiy o'qishni beradi, lekin <b>pullik</b> — API kalit kerak.\n\n"
            "Pastdagi «➕ ELEVENLABS_API_KEY qo'shish» tugmasini bosing, kalitni kiriting — "
            "keyin bu rejim darhol ishlaydi.\n\n"
            "Kalitni elevenlabs.io → Profile → API Keys dan olasiz.\n\n"
            "Hozircha <b>oddiy (bepul)</b> rejim ishlayapti."
        )
        if url:
            await message.answer(text, reply_markup=eleven_keyboard(url))
        else:
            await message.answer(text)
        return
    user_engine[uid] = "elevenlabs"
    await db_save_engine(uid, "elevenlabs")
    log.info("Engine: elevenlabs user=%s", uid)
    await message.answer(
        "✨ <b>ElevenLabs rejimi yoqildi</b>\n\n"
        f"Ovoz: <b>{VOICES[get_prefs(uid)[0]][2]}</b>\n"
        "Endi matn yuboring. Bu rejimda tezlik/ton qo'llanmaydi.\n\n"
        "Bepul rejimga qaytish: /oddiy yoki «🎙 Oddiy rejim» tugmasi.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message(Command("oddiy", "edge", "bepul"))
@router.message(F.text == BTN_NORMAL)
async def cmd_normal(message: Message) -> None:
    """Oddiy (bepul, Edge TTS) rejimga qaytaradi."""
    uid = message.from_user.id
    user_engine[uid] = "edge"
    await db_save_engine(uid, "edge")
    log.info("Engine: edge user=%s", uid)
    await message.answer(
        "🎙 <b>Oddiy rejim yoqildi</b> — bepul va cheklovsiz.\n\n"
        "Ovoz, tezlik va ton sozlamalari avvalgidek ishlaydi. Matn yuboring.",
        reply_markup=MAIN_KEYBOARD,
    )


@router.message(Command("emotsiya", "emotion"))
@router.message(F.text == BTN_EMOTION)
async def cmd_emotion(message: Message) -> None:
    """Emotsiyani yoqadi/o'chiradi (barcha tillarda)."""
    uid = message.from_user.id
    new_state = not get_emotion(uid)
    user_emotion[uid] = new_state
    await db_save_emotion(uid, new_state)
    if new_state:
        await message.answer(
            "🎭 <b>Emotsiya yoqildi</b> — gaplar ohang va pauzalar bilan, "
            "inson gapirganday o'qiladi.\nMatn yuboring.",
            reply_markup=MAIN_KEYBOARD,
        )
    else:
        await message.answer(
            "🔇 <b>Emotsiya o'chirildi</b> — tekis, bir xil ohangda o'qiladi.\n"
            "Qayta yoqish: «🎭 Emotsiya» tugmasi.",
            reply_markup=MAIN_KEYBOARD,
        )


# ------------------------------------------------------------------ asosiy ish

async def synthesize_eleven(text: str, voice_key: str) -> Path:
    """ElevenLabs API orqali mp3 yaratadi (ELEVENLABS_API_KEY bo'lsa)."""
    voice_id = ELEVEN_VOICES.get(voice_key, ELEVEN_VOICES[DEFAULT_VOICE])
    path = TMP_DIR / f"tts_eleven_{time.time_ns()}.mp3"
    payload = {
        "text": text,
        "model_id": ELEVEN_MODEL,
        "voice_settings": {
            "stability": 0.45,
            "similarity_boost": 0.75,
            "style": 0.35,
            "use_speaker_boost": True,
        },
    }
    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
            headers={
                "xi-api-key": ELEVEN_KEY,
                "accept": "audio/mpeg",
                "content-type": "application/json",
            },
            json=payload,
        ) as resp:
            if resp.status != 200:
                body = (await resp.text())[:200]
                raise RuntimeError(f"ElevenLabs {resp.status}: {body}")
            data = await resp.read()
    if not data:
        raise RuntimeError("ElevenLabs bo'sh audio qaytardi")
    path.write_bytes(data)
    return path


async def _render_chunks(
    bot: Bot,
    chat_id: int,
    user_id: int,
    chunks: list[str],
    voice_key: str,
    rate: str,
    pitch: str,
    lang: str = DEFAULT_LANG,
) -> None:
    """Bo'laklarni ketma-ket ovozga aylantirib yuboradi (fonda ishlaydi)."""
    total = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        mp3: Path | None = None
        ogg: Path | None = None
        prefix = f"({i}/{total})" if total > 1 else ""
        voice_codes = pick_voice_codes(voice_key, chunk, lang)
        used_voice = voice_codes[0]
        kind = lang_kind(chunk, lang)
        chunk_rate, chunk_pitch = prosody_for(kind, rate, pitch)
        chunk_ssml_lang = LANG_TO_SSML.get(kind, "en-US")
        engine = get_engine(user_id)
        used_engine = engine
        try:
            async with slot:
                await bot.send_chat_action(chat_id, ChatAction.RECORD_VOICE)
                if engine == "elevenlabs" and ELEVEN_KEY:
                    try:
                        mp3 = await synthesize_eleven(chunk, voice_key)
                        used_voice = ELEVEN_MODEL
                    except Exception as exc:  # noqa: BLE001 — kalit/limit muammosi
                        log.warning("ElevenLabs ishlamadi, oddiy rejimga qaytildi: %s", exc)
                        used_engine = "edge"
                if used_engine == "edge":
                    if get_emotion(user_id):
                        mp3, used_voice = await synthesize_emotional(
                            chunk, voice_codes, chunk_rate, chunk_pitch, chunk_ssml_lang,
                            kind=kind,
                        )
                    else:
                        mp3, used_voice = await synthesize(
                            chunk, voice_codes, chunk_rate, chunk_pitch, chunk_ssml_lang
                        )
                ogg = await to_voice_note(mp3)

            caption = prefix if prefix else None
            if ogg is not None:
                await bot.send_voice(chat_id, FSInputFile(ogg, filename="ovoz.ogg"), caption=caption)
            else:
                await bot.send_audio(
                    chat_id,
                    FSInputFile(mp3, filename="ovoz.mp3"),
                    title="Ovoz Bot",
                    performer="Edge TTS",
                    caption=caption,
                )
            log.info(
                "OK user=%s chunk=%d/%d chars=%d voice=%s rate=%s pitch=%s engine=%s",
                user_id, i, total, len(chunk), used_voice, chunk_rate, chunk_pitch,
                used_engine,
            )

        except asyncio.TimeoutError:
            await bot.send_message(chat_id, f"Ovoz yaratish cho'zilib ketdi. {prefix}".strip())
        except Exception as exc:  # noqa: BLE001 — foydalanuvchiga xato ko'rsatamiz
            log.exception("TTS xatosi user=%s text=%r", user_id, chunk[:80])
            await bot.send_message(chat_id, f"Ovoz yaratishda xato yuz berdi 😔\n{prefix}".strip())
            log.debug("xato turi: %s", type(exc).__name__)
        finally:
            cleanup(mp3, ogg)

        if i < total:
            await asyncio.sleep(CHUNK_SEND_DELAY)


async def process_text(message: Message, text: str) -> None:
    user_id = message.from_user.id
    text = _sanitize_text((text or "").strip())

    if len(text) < 2:
        await message.answer("Iltimos, ovozga aylantirish uchun matn yozing 🙂")
        return

    if len(text) > MAX_TOTAL_CHARS:
        await message.answer(
            f"Matn juda uzun ({len(text)} belgi). Iltimos, {MAX_TOTAL_CHARS} belgidan "
            "qisqaroq qiling."
        )
        return

    now = time.monotonic()
    if now - last_request.get(user_id, 0.0) < COOLDOWN_SEC:
        await message.answer("Biroz sekinroq 🙂 Oldingi ovoz tugashini kuting.")
        return

    running = active_jobs.get(user_id)
    if running is not None and not running.done():
        await message.answer("Oldingi matningiz hali ovozga aylantirilmoqda 🙂 Tugashini kuting.")
        return

    last_request[user_id] = now
    voice_key, rate, pitch, lang = get_prefs(user_id)

    chunks = split_chunks(text, MAX_CHARS)
    total = len(chunks)
    if total > 1:
        await message.answer(
            f"⏳ Matn {total} qismga bo'lindi ({len(text)} belgi) — ovozlar ketma-ket yuboriladi."
        )

    # Uzun matn Telegram webhook javobini kutdirib qo'ymasligi uchun ish fonda bajariladi.
    bot = message.bot
    if bot is None:  # amalda bo'lmaydi, xavfsizlik uchun
        return
    task = asyncio.create_task(
        _render_chunks(bot, message.chat.id, user_id, chunks, voice_key, rate, pitch, lang)
    )
    active_jobs[user_id] = task

    def _forget(done: asyncio.Task, uid: int = user_id) -> None:
        if active_jobs.get(uid) is done:
            active_jobs.pop(uid, None)

    task.add_done_callback(_forget)


@router.message(F.text)
async def on_text(message: Message) -> None:
    await remember_owner(message)
    text = (message.text or "").strip()

    if text.startswith("/"):
        await message.reply("Bunday buyruq yo'q. Buyruqlar ro'yxati: /yordam")
        return

    await process_text(message, text)


@router.message(F.document)
async def on_document(message: Message) -> None:
    doc = message.document
    name = (doc.file_name or "").lower()
    if not (name.endswith(".txt") or name.endswith(".docx") or name.endswith(".pdf")):
        await message.reply("Men faqat <b>.txt, .docx, .pdf</b> fayllarni qabul qilaman.")
        return

    await message.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
    dest = TMP_DIR / f"upload_{time.time_ns()}"
    try:
        await message.bot.download(doc, destination=dest)
        text = await asyncio.to_thread(extract_text_from_file, dest, name)
    except Exception:  # noqa: BLE001
        log.exception("Fayl o'qish xatosi")
        await message.reply("Faylni o'qishda xato yuz berdi 😔")
        return
    finally:
        cleanup(dest)

    if not text or not text.strip():
        await message.reply("Faylda matn topilmadi.")
        return

    await process_text(message, text)


@router.message()
async def on_other(message: Message) -> None:
    await message.reply(
        "Men faqat <b>matn</b> yoki <b>.txt/.docx/.pdf fayl</b> qabul qilaman ✍️\n"
        "Matn yozib yuboring yoki /yordam buyrug'ini bosing."
    )


# ------------------------------------------------------------------ ishga tushish

# Token holati: /health da ko'rinadi, shunda token bekor qilingani darhol bilinadi.
_TOKEN_STATE: dict[str, object] = {"ok": False, "error": "hali tekshirilmagan"}

# Token yangilash sahifasi: token bekor qilinsa, yangi token shu yerdan kiritiladi.
_CURRENT_BOT: Bot | None = None
_TOKEN_PAGE_KEY = ""
_WEBHOOK_BASE = ""
TOKEN_FORMAT = _re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")


class _LiveBotHandler(SimpleRequestHandler):
    """Har so'rovda joriy Bot'ni ishlatadi (token almashsa ham server to'xtamaydi)."""

    async def resolve_bot(self, request: web.Request) -> Bot:
        return _CURRENT_BOT or self.bot


def _token_page_url() -> str:
    """Token yangilash sahifasining to'liq havolasi (kalit bilan)."""
    if not _WEBHOOK_BASE or not _TOKEN_PAGE_KEY:
        return ""
    return f"{_WEBHOOK_BASE.rstrip('/')}/token?key={_TOKEN_PAGE_KEY}"


def _token_page_html(message: str = "", ok: bool = False) -> str:
    color = "#1e8e3e" if ok else "#b3261e"
    note = f'<p style="color:{color};font-weight:600">{message}</p>' if message else ""
    return f"""<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ovoz Bot — token yangilash</title>
<style>body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#0f172a;color:#e6edf7;margin:0;padding:24px;display:flex;justify-content:center}}
.card{{background:#16223a;border:1px solid #26324c;border-radius:14px;padding:22px;max-width:520px;width:100%}}
h1{{font-size:19px;margin:0 0 6px}}p{{font-size:14px;line-height:1.5;color:#b9c6da}}
input{{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #33415e;background:#0f172a;color:#e6edf7;font-family:ui-monospace,Consolas,monospace;font-size:14px}}
button{{margin-top:12px;width:100%;padding:12px;border:0;border-radius:10px;background:#2f6fed;color:#fff;font-size:15px;font-weight:600}}
code{{background:#0f172a;padding:2px 5px;border-radius:5px;font-size:12px}}</style></head><body><div class="card">
<h1>🔑 Bot tokenini yangilash</h1>
{note}
<p>Telegramda <b>@BotFather</b> → <code>/mybots</code> → botni tanlang → <b>API Token</b> →
<b>Revoke current token</b>. Chiqqan yangi tokenni shu yerga qo'ying.</p>
<form method="post">
<input name="token" placeholder="123456789:AAH..." autocomplete="off" spellcheck="false" required>
<button type="submit">Saqlash va ishga tushirish</button>
</form>
<p>Token botning o'z bazasida (<code>/data</code>) saqlanadi — keyingi deploylarda ham saqlanib qoladi.</p>
</div></body></html>"""


def _eleven_page_url() -> str:
    """ElevenLabs kaliti sahifasining to'liq havolasi (kalit bilan)."""
    if not _WEBHOOK_BASE or not _TOKEN_PAGE_KEY:
        return ""
    return f"{_WEBHOOK_BASE.rstrip('/')}/eleven?key={_TOKEN_PAGE_KEY}"


def _eleven_page_html(message: str = "", ok: bool = False) -> str:
    color = "#1e8e3e" if ok else "#b3261e"
    note = f'<p style="color:{color};font-weight:600">{message}</p>' if message else ""
    return f"""<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ovoz Bot — ElevenLabs kaliti</title>
<style>body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#0f172a;color:#e6edf7;margin:0;padding:24px;display:flex;justify-content:center}}
.card{{background:#16223a;border:1px solid #26324c;border-radius:14px;padding:22px;max-width:520px;width:100%}}
h1{{font-size:19px;margin:0 0 6px}}p{{font-size:14px;line-height:1.5;color:#b9c6da}}
input{{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #33415e;background:#0f172a;color:#e6edf7;font-family:ui-monospace,Consolas,monospace;font-size:14px}}
button{{margin-top:12px;width:100%;padding:12px;border:0;border-radius:10px;background:#2f6fed;color:#fff;font-size:15px;font-weight:600}}
code{{background:#0f172a;padding:2px 5px;border-radius:5px;font-size:12px}}</style></head><body><div class="card">
<h1>✨ ElevenLabs API kaliti</h1>
{note}
<p>elevenlabs.io → <b>Profile</b> → <b>API Keys</b> → yangi kalit yarating va shu yerga qo'ying.
Kalit <code>sk_...</code> bilan boshlanadi.</p>
<form method="post">
<input name="eleven_key" placeholder="sk_..." autocomplete="off" spellcheck="false" required>
<button type="submit">Saqlash</button>
</form>
<p>Kalit botning bazasida saqlanadi va keyingi deploylarda ham qoladi.
Bu pullik xizmat: har bir o'qish ElevenLabs hisobingizdan pul yechadi.</p>
</div></body></html>"""


async def apply_eleven_key(new_key: str) -> tuple[bool, str]:
    """ElevenLabs kalitini tekshiradi, bazaga va xotiraga saqlaydi."""
    global ELEVEN_KEY
    new_key = (new_key or "").strip()
    if len(new_key) < 20 or not new_key.startswith("sk_"):
        return False, "Kalit noto'g'ri ko'rinadi. elevenlabs.io dagi API key ni to'liq nusxalang (sk_... bilan boshlanadi)."
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://api.elevenlabs.io/v1/user",
                headers={"xi-api-key": new_key},
            ) as resp:
                status = resp.status
    except Exception as exc:  # noqa: BLE001 — tarmoq xatosi
        return False, f"ElevenLabs bilan bog'lanib bo'lmadi ({type(exc).__name__}). Keyinroq urinib ko'ring."
    if status == 401:
        return False, "ElevenLabs bu kalitni rad etdi. Yangi kalit yarating: elevenlabs.io → Profile → API Keys."
    if status != 200:
        return False, f"ElevenLabs javobi: HTTP {status}. Keyinroq urinib ko'ring."

    await db_setting_set("elevenlabs_key", new_key)
    ELEVEN_KEY = new_key
    log.info("ElevenLabs kaliti qabul qilindi va saqlandi")
    chat_id = await _owner_chat_id()
    if chat_id and _CURRENT_BOT is not None:
        with contextlib.suppress(Exception):
            await _CURRENT_BOT.send_message(
                chat_id,
                "✅ <b>ElevenLabs kaliti qo'shildi</b>\n"
                "Endi «✨ ElevenLabs» tugmasini bosing — shu rejimda o'qiyman.",
            )
    return True, "✅ Kalit qabul qilindi va saqlandi. Endi botda «✨ ElevenLabs» tugmasini bosing."


async def _owner_chat_id() -> int | None:
    """Token tasdiq xabarini yuborish uchun egasining chat id'si."""
    if OWNER_CHAT_ID is not None:
        return OWNER_CHAT_ID
    env_id = (os.getenv("OWNER_ID") or "").strip()
    if env_id.isdigit():
        return int(env_id)
    saved = (await db_setting_get("owner_chat_id") or "").strip()
    if saved.lstrip("-").isdigit():
        return int(saved)
    rows = await asyncio.to_thread(
        _db_exec, "SELECT user_id FROM user_prefs ORDER BY rowid DESC LIMIT 1"
    )
    return rows[0][0] if rows else None


async def apply_new_token(new_token: str) -> tuple[bool, str]:
    """Tokenni tekshiradi, bazaga saqlaydi va botni qayta ishga tushirmasdan almashtiradi."""
    global _CURRENT_BOT
    new_token = (new_token or "").strip()
    if not TOKEN_FORMAT.match(new_token):
        return False, "Token formati noto'g'ri. @BotFather bergan tokenni to'liq nusxalang."

    probe = Bot(token=new_token, default=DefaultBotProperties(parse_mode="HTML"))
    try:
        me = await probe.get_me()
    except TelegramUnauthorizedError:
        await probe.session.close()
        return False, (
            "Telegram bu tokenni rad etdi (401). @BotFather → /mybots → bot → "
            "API Token → Revoke current token qilib, yangi tokenni oling."
        )
    except Exception as exc:  # noqa: BLE001 — sababni foydalanuvchiga ko'rsatamiz
        await probe.session.close()
        return False, f"Telegramga ulanib bo'lmadi ({type(exc).__name__}). Birozdan keyin qayta urinib ko'ring."

    await db_setting_set("bot_token", new_token)
    if _WEBHOOK_BASE:
        path = WEBHOOK_PATH if WEBHOOK_PATH.startswith("/") else "/" + WEBHOOK_PATH
        with contextlib.suppress(Exception):
            await probe.set_webhook(
                _WEBHOOK_BASE.rstrip("/") + path,
                secret_token=WEBHOOK_SECRET or None,
                drop_pending_updates=False,
            )

    old = _CURRENT_BOT
    _CURRENT_BOT = probe
    _TOKEN_STATE.update(ok=True, error=None)
    if old is not None and old is not probe:
        with contextlib.suppress(Exception):
            await old.session.close()

    log.info("Yangi token qabul qilindi: @%s", me.username)
    chat_id = await _owner_chat_id()
    if chat_id:
        with contextlib.suppress(Exception):
            await probe.send_message(
                chat_id,
                "✅ <b>Yangi token qabul qilindi</b>\n"
                "Bot yana ishlayapti. Matn yuboring — ovozga aylantirib beraman.",
            )
    return True, f"✅ Token qabul qilindi: @{me.username}. Endi Telegramda bot ishlaydi."


def build_webhook_app(bot: Bot, dp: Dispatcher, username: str) -> web.Application:
    """HTTP ilova: Telegram update'lari + health-check (GET /)."""
    path = WEBHOOK_PATH if WEBHOOK_PATH.startswith("/") else "/" + WEBHOOK_PATH

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "bot": f"@{username}",
            "mode": "webhook",
            "telegram_ok": bool(_TOKEN_STATE["ok"]),
            "telegram": _TOKEN_STATE["error"] or "ok",
            "db": str(DB_PATH),
            "prefs": len(user_lang),
            "db_mtime": int(DB_PATH.stat().st_mtime) if DB_PATH.exists() else None,
        })

    async def token_page(request: web.Request) -> web.Response:
        if request.query.get("key") != _TOKEN_PAGE_KEY:
            return web.Response(status=403, text="Ruxsat yo'q")
        return web.Response(text=_token_page_html(), content_type="text/html")

    async def token_save(request: web.Request) -> web.Response:
        if request.query.get("key") != _TOKEN_PAGE_KEY:
            return web.Response(status=403, text="Ruxsat yo'q")
        data = await request.post()
        ok, message = await apply_new_token(str(data.get("token") or ""))
        return web.Response(
            text=_token_page_html(message, ok),
            content_type="text/html",
            status=200 if ok else 400,
        )

    async def eleven_page(request: web.Request) -> web.Response:
        if request.query.get("key") != _TOKEN_PAGE_KEY:
            return web.Response(status=403, text="Ruxsat yo'q")
        return web.Response(text=_eleven_page_html(), content_type="text/html")

    async def eleven_save(request: web.Request) -> web.Response:
        if request.query.get("key") != _TOKEN_PAGE_KEY:
            return web.Response(status=403, text="Ruxsat yo'q")
        data = await request.post()
        ok, message = await apply_eleven_key(str(data.get("eleven_key") or ""))
        return web.Response(
            text=_eleven_page_html(message, ok),
            content_type="text/html",
            status=200 if ok else 400,
        )

    app = web.Application()
    _LiveBotHandler(
        dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET or None
    ).register(app, path=path)
    setup_application(app, dp, bot=bot)
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/token", token_page)
    app.router.add_post("/token", token_save)
    app.router.add_get("/eleven", eleven_page)
    app.router.add_post("/eleven", eleven_save)
    return app


async def _wait_for_stop() -> None:
    """SIGTERM/SIGINT kelguncha kutadi (serverlar shu signal bilan to'xtatadi)."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, ValueError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    await stop.wait()


async def _run_webhook(bot: Bot, dp: Dispatcher, base_url: str, allowed: list[str]) -> None:
    global _CURRENT_BOT, _WEBHOOK_BASE
    path = WEBHOOK_PATH if WEBHOOK_PATH.startswith("/") else "/" + WEBHOOK_PATH
    full_url = base_url.rstrip("/") + path
    _CURRENT_BOT = bot
    _WEBHOOK_BASE = base_url

    username = "bot"
    try:
        me = await bot.get_me()
        username = me.username or "bot"
        await bot.set_webhook(
            full_url,
            secret_token=WEBHOOK_SECRET or None,
            allowed_updates=allowed,
            drop_pending_updates=False,
        )
        _TOKEN_STATE.update(ok=True, error=None)
        log.info("Webhook o'rnatildi: %s", full_url)
    except TelegramUnauthorizedError:
        # Bot o'chmaydi: server ishlab turadi va /health da sabab ko'rinadi.
        _TOKEN_STATE.update(ok=False, error="401 Unauthorized — BOT_TOKEN eskirgan")
        log.error(
            "BOT_TOKEN Telegram tomonidan rad etildi (401 Unauthorized).\n"
            "Token @BotFather da qayta yaratilgan yoki bekor qilingan.\n"
            "Yangi tokenni shu sahifadan kiriting: %s/token?key=%s",
            base_url.rstrip("/"),
            _TOKEN_PAGE_KEY,
        )

    runner = web.AppRunner(build_webhook_app(bot, dp, username), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, HOST, PORT).start()
    log.info("Server %s:%s da tinglayapti (bot: @%s)", HOST, PORT, username)

    try:
        await _wait_for_stop()
    finally:
        await runner.cleanup()
        log.info("HTTP server to'xtatildi")


async def main() -> None:
    global _TOKEN_PAGE_KEY, ELEVEN_KEY

    await db_init()
    await load_all_prefs()

    # Token tartibi: bazadagi (saytdan yangilangan) token > muhit o'zgaruvchisi.
    env_token = (os.getenv("BOT_TOKEN") or "").strip()
    saved_token = (await db_setting_get("bot_token") or "").strip()
    token = saved_token or env_token
    if saved_token and saved_token != env_token:
        log.info("Token bazadan olindi (saytdan yangilangan)")

    saved_eleven = (await db_setting_get("elevenlabs_key") or "").strip()
    if saved_eleven:
        ELEVEN_KEY = saved_eleven
        log.info("ElevenLabs kaliti bazadan olindi")
    if not token:
        # Token bo'lmasa ham server ishga tushadi: /token sahifasidan kiritiladi.
        token = "1:" + "A" * 35
        log.error("BOT_TOKEN yo'q — /token sahifasidan token kiritilishini kutmoqda.")

    base_url = resolve_webhook_url()
    if not base_url:
        log.error(
            "Bot faqat serverda ishlaydi, lekin umumiy HTTPS manzil topilmadi.\n"
            "Yechim: WEBHOOK_URL=https://sizning-domen.uz qo'shing.\n"
            "Render/Railway'da bu manzil avtomatik beriladi "
            "(RENDER_EXTERNAL_URL / RAILWAY_PUBLIC_DOMAIN) — Railway'da\n"
            "Settings → Networking → Generate Domain qiling."
        )
        raise SystemExit(1)

    _TOKEN_PAGE_KEY = (await db_setting_get("token_page_key") or "").strip()
    if not _TOKEN_PAGE_KEY:
        _TOKEN_PAGE_KEY = secrets.token_urlsafe(12)
    await db_setting_set("token_page_key", _TOKEN_PAGE_KEY)
    log.info("Token sahifasi: %s/token?key=%s", base_url.rstrip("/"), _TOKEN_PAGE_KEY)

    # eski vaqtinchalik fayllarni tozalash
    for old in TMP_DIR.glob("tts_*"):
        try:
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        except OSError:
            pass

    log.info("Baza: %s | saqlangan sozlamalar: %d", DB_PATH, len(user_lang))

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    allowed = dp.resolve_used_update_types()

    log.info("Rejim: webhook | ffmpeg: %s", FFMPEG or "yo'q (audio fayl yuboriladi)")
    log.info(
        "SSML til patch: %s",
        "faol" if _SSML_PATCH_OK else "o'chirilgan (edge-tts internallari o'zgargan)",
    )

    try:
        await _run_webhook(bot, dp, base_url, allowed)
    finally:
        await bot.session.close()
        log.info("Bot to'xtatildi")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nTo'xtatildi.")
