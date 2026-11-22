"""Разовый анонс эфира: исходное фото, полная подпись и кнопка одним сообщением."""

import hashlib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

CAMPAIGN_KEY = "live-2026-11-23-1230-msk-auto"
SEND_AT = datetime(2026, 11, 23, 12, 30, tzinfo=ZoneInfo("Europe/Moscow"))
PHOTO = Path(__file__).with_name("assets") / "live_2026_11_23.png"
PHOTO_SHA256 = "55ace4d3ac20975ec68d6af96acd2890d90826d5d37e86cc24efd32b2bd75588"
CLUB_URL = "https://t.me/+xb3ZBglvse5kMGEy"

TEXT = """вы готовы погрузиться в <b>КИНО</b>?? 🎬

<b>уже сегодня вас ждёт эфир, где мы поговорим:</b>

<blockquote>//про портфолио, личный бренд и постоянных клиентов

//как фильм видит человек, который работает с материалом по ту сторону экрана🎥

//разберем, почему кино не устаревает, а тренды живут неделю

//чем монтажёр с почерком отличается от монтажёра «по ТЗ» и из чего складывается цена🎞️

//про киномастерскую и путь от стажёра до главного режиссёра</blockquote>

<b>в итоге вы получите четкое понимание</b>, как отличаться от монтажеров «по ТЗ», поймёте, <b>как проявить свой стиль</b>, привлекать постоянных клиентов

<b>встречаемся сегодня в 18:00 по МСК🍿</b>"""


def keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Хочу на эфир🍿", url=CLUB_URL)
    ]])


def register_automatic(db, *, now: datetime | None = None) -> int | None:
    """Ставит готовый анонс в очередь при запуске, без участия администратора."""
    if not PHOTO.is_file() or hashlib.sha256(PHOTO.read_bytes()).hexdigest() != PHOTO_SHA256:
        raise ValueError("Не найдено исходное фото анонса эфира или файл был изменён")
    return db.ensure_automatic_campaign(
        CAMPAIGN_KEY, SEND_AT, content_kind="live_event", now=now,
    )
