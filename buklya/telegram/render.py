"""
Отображение писем в Telegram.

Письмо превращается в одно или несколько сообщений (лимит Telegram — 4096
символов на сообщение). Короткое письмо с вложениями уходит подписью к первому
файлу, остальные файлы отправляются без подписей (Telegram показывает имя файла).
"""

from __future__ import annotations

import html
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile

from buklya.mail.models import ParsedEmail
from buklya.services.render import email_body_text, email_header_html, has_multiple_recipients
from buklya.telegram.keyboards import email_actions
from buklya.telegram.texts import t

logger = logging.getLogger(__name__)

TG_LIMIT = 4096
#: Ограничение Telegram на длину подписи к файлу
CAPTION_LIMIT = 1024
#: Максимум сообщений с текстом одного письма; остальное — файлом
MAX_BODY_MESSAGES = 5


def esc(text: str) -> str:
    """Экранирование для parse_mode=HTML."""
    return html.escape(text or "", quote=False)


def split_text(text: str, limit: int = TG_LIMIT) -> list[str]:
    """
    Делит текст на части так, чтобы ПОСЛЕ html-экранирования каждая часть
    укладывалась в `limit`. Режет по границам строк, длинные строки — по символам.
    Возвращает уже экранированные части.
    """
    chunks: list[str] = []
    current = ""
    for line in (text or "").split("\n"):
        piece = esc(line) + "\n"
        # Строка сама по себе длиннее лимита — режем её
        while len(piece) > limit:
            cut = limit - len(current) if current else limit
            if cut <= 0:
                chunks.append(current)
                current = ""
                continue
            # Не разрываем html-сущность (&amp; и т.п.)
            amp = piece.rfind("&", max(cut - 6, 0), cut)
            if amp != -1 and ";" not in piece[amp:cut]:
                cut = amp
            chunks.append(current + piece[:cut])
            current = ""
            piece = piece[cut:]
        if len(current) + len(piece) > limit:
            chunks.append(current)
            current = ""
        current += piece
    if current.strip():
        chunks.append(current)
    return [c.rstrip("\n") for c in chunks if c.strip()] or [""]


def email_header(account_title: str, email: ParsedEmail, title: str) -> str:
    """Шапка письма: ящик, отправитель, тема и т.д."""
    return email_header_html(t, account_title, email, title)


async def send_email(
    bot: Bot,
    chat_id: int,
    *,
    account_title: str,
    email: ParsedEmail,
    ref_id: int,
    title: str | None = None,
) -> None:
    """Отправляет письмо в чат: шапка + текст + кнопки + вложения."""
    header = email_header(account_title, email, title or t.plain("email.new"))
    separator = "\n" + t("email.separator") + "\n"
    body = email_body_text(t, email)

    # Режем текст так, чтобы первая часть уместилась вместе с шапкой
    # (остальные части того же размера — так проще и надёжнее)
    part_limit = max(TG_LIMIT - len(header) - len(separator) - 10, 1000)
    chunks = split_text(body, part_limit)
    chunks[0] = header + separator + chunks[0]

    truncated = len(chunks) > MAX_BODY_MESSAGES
    if truncated:
        chunks = chunks[:MAX_BODY_MESSAGES]
        chunks[-1] += "\n\n" + t("email.too_long")

    multiple = has_multiple_recipients(email)
    # Если письмо короткое, Telegram позволяет прикрепить его текстом к вложению.
    # Отдельное сообщение с письмом тогда не нужно.
    first_attachment = email.attachments[0] if email.attachments else None
    text_as_caption = (
        first_attachment is not None
        and not truncated
        and len(chunks) == 1
        and len(chunks[0]) <= CAPTION_LIMIT
    )
    sent_as_caption = False
    if text_as_caption:
        try:
            await bot.send_document(
                chat_id,
                BufferedInputFile(first_attachment.content, filename=first_attachment.filename),
                caption=chunks[0],
                reply_markup=email_actions(ref_id, multiple),
            )
            sent_as_caption = True
        except TelegramAPIError as exc:
            logger.warning("Не удалось отправить письмо с вложением %s: %s", first_attachment.filename, exc)

    if not sent_as_caption:
        for i, chunk in enumerate(chunks):
            is_last = i == len(chunks) - 1
            await bot.send_message(
                chat_id,
                chunk,
                reply_markup=email_actions(ref_id, multiple) if is_last else None,
                disable_web_page_preview=True,
            )

    # Остальные вложения — без подписей, название файла Telegram показывает сам
    remaining = email.attachments[1:] if sent_as_caption else email.attachments
    for att in remaining:
        try:
            await bot.send_document(chat_id, BufferedInputFile(att.content, filename=att.filename))
        except TelegramAPIError as exc:
            logger.warning("Не удалось отправить вложение %s: %s", att.filename, exc)

    # Полный текст, если он не поместился
    if truncated:
        await bot.send_document(
            chat_id, BufferedInputFile(body.encode("utf-8"), filename="letter.txt"), caption=t("email.full_text_caption")
        )
