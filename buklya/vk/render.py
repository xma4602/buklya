"""
Отображение писем во ВКонтакте.

Письмо превращается в одно или несколько сообщений (лимит ВКонтакте — 4096
символов). Вложения загружаются (картинки — как фото, остальное — как
документы) и прикрепляются к этим сообщениям, а не отправляются отдельно.
"""

from __future__ import annotations

import logging

from buklya.i18n import Safe
from buklya.mail.models import Attachment, ParsedEmail
from buklya.services.render import email_body_text, email_header_html, has_multiple_recipients
from buklya.vk.api import VkApiError, VkGateway, VkUserUnavailable
from buklya.vk.keyboards import email_actions
from buklya.vk.markup import VK_TEXT_LIMIT, html_to_vk, linkify_plain, split_plain
from buklya.vk.texts import t

logger = logging.getLogger(__name__)

#: Максимум сообщений с текстом одного письма; остальное — файлом
MAX_BODY_MESSAGES = 5
#: ВКонтакте принимает не больше 10 вложений в одном сообщении
MAX_ATTACHMENTS_PER_MESSAGE = 10

#: Картинки, которые отправляются как фото (остальные файлы — документами)
PHOTO_TYPES = {"image/jpeg", "image/png", "image/gif"}
#: ВКонтакте не принимает фото больше 50 МБ
MAX_PHOTO_SIZE = 50 * 1024 * 1024


async def upload_attachment(api: VkGateway, peer_id: int, att: Attachment) -> str:
    """Загружает вложение во ВКонтакте; картинки — как фото, при ошибке — как документ."""
    if att.content_type in PHOTO_TYPES and att.size <= MAX_PHOTO_SIZE:
        try:
            return await api.upload_photo(peer_id, att.content, att.filename)
        except VkUserUnavailable:
            raise
        except VkApiError as exc:
            logger.info("Фото %s не загрузилось (%s), отправляю документом", att.filename, exc)
    return await api.upload_doc(peer_id, att.content, att.filename)


async def send_email(
    api: VkGateway,
    peer_id: int,
    *,
    account_title: str,
    email: ParsedEmail,
    ref_id: int,
    title: str | None = None,
) -> None:
    """Отправляет письмо в чат: шапка + текст + кнопки + вложения."""
    header = email_header_html(t, account_title, email, title or t.plain("email.new"))
    separator = Safe("\n" + t("email.separator") + "\n")
    body = email_body_text(t, email)

    # Первая часть должна уместиться вместе с шапкой (длина считается по тексту без разметки)
    header_len = len(html_to_vk(header + separator).text)
    part_limit = max(VK_TEXT_LIMIT - header_len - 10, 1000)
    chunks = [linkify_plain(chunk) for chunk in split_plain(body, part_limit)]
    chunks[0] = header + separator + chunks[0]

    truncated = len(chunks) > MAX_BODY_MESSAGES
    if truncated:
        chunks = chunks[:MAX_BODY_MESSAGES]
        chunks[-1] += "\n\n" + t("email.too_long")

    # Вложения загружаем заранее и прикрепляем к сообщению с письмом
    attachments: list[str] = []
    for att in email.attachments:
        try:
            attachments.append(await upload_attachment(api, peer_id, att))
        except VkUserUnavailable:
            raise
        except VkApiError as exc:
            logger.warning("Не удалось отправить вложение %s: %s", att.filename, exc)

    groups = [
        attachments[index:index + MAX_ATTACHMENTS_PER_MESSAGE]
        for index in range(0, len(attachments), MAX_ATTACHMENTS_PER_MESSAGE)
    ]
    keyboard = email_actions(ref_id, has_multiple_recipients(email))
    for index, chunk in enumerate(chunks):
        is_last = index == len(chunks) - 1
        group = groups[index] if index < len(groups) else []
        await api.send(
            peer_id,
            html_to_vk(chunk),
            keyboard=keyboard if is_last else None,
            attachment=",".join(group) or None,
        )

    # Совсем много вложений: остальные группы — отдельными сообщениями без подписей
    for group in groups[len(chunks):]:
        await api.send(peer_id, html_to_vk(""), attachment=",".join(group))

    # Полный текст, если он не поместился
    if truncated:
        await _send_file(api, peer_id, body.encode("utf-8"), "letter.txt", t("email.full_text_caption"))


async def _send_file(api: VkGateway, peer_id: int, data: bytes, filename: str, caption: str) -> None:
    """Служебный файл (полный текст письма); ошибка загрузки не критична."""
    try:
        attachment = await api.upload_doc(peer_id, data, filename)
        await api.send(peer_id, html_to_vk(caption), attachment=attachment)
    except VkUserUnavailable:
        raise
    except VkApiError as exc:
        logger.info("Не удалось отправить %s: %s", filename, exc)
