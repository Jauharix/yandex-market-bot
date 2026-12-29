"""Минималистичная карточка товара (стиль крупных скидочных каналов), шаблон по умолчанию.

Фото (photo_ref) + короткое название/рейтинг + одна строка сравнения цен +
копируемый промокод + обязательная партнёрская ссылка + компактная маркировка erid.
"""

from __future__ import annotations

import html
import math
import re
from typing import Any

from llm import GeneratedContent, build_ad_label, limit_emojis, strip_ai_cliches, strip_html_tags


def _money(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        return f"{value:,.0f} ₽".replace(",", " ")
    text = str(value).strip()
    return text if "₽" in text else (f"{text} ₽" if re.fullmatch(r"[\d\s.,]+", text) else text)


def short_title(title: str, limit: int = 64) -> str:
    clean = strip_ai_cliches(re.sub(r"\s+", " ", (title or "").strip()))
    if not clean:
        return "Находка на Яндекс Маркете"
    if len(clean) <= limit:
        return clean
    cut = clean[: limit - 1].rstrip(" ,;:-")
    return f"{cut}…"


def attach_partner_link(text: str, url: str) -> str:
    """Вставляет /cc/-ссылку в карточку, где её ещё не было (без старой ссылки)."""
    if not url:
        return text
    body = text or ""
    safe = html.escape(url.strip(), quote=True)
    lines = body.split("\n")
    for index, line in enumerate(lines):
        if line.strip() == "Яндекс Маркет":  # только строка-заглушка, не заголовок карточки
            lines[index] = f'👉 <a href="{safe}">Посмотреть на Яндекс Маркете</a>'
            return "\n".join(lines)
        if line.strip() == "Ссылка появится здесь":
            lines[index] = f'👉 <a href="{safe}">Посмотреть на Яндекс Маркете</a>'
            return "\n".join(lines)
    if "<a href=" in body or safe in body or url.strip() in body:
        return body
    return f"{body}\n{safe}"


def _parse_int_price(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            return None
        return round(value) or None
    text = re.sub(r"[^\d.,]", "", str(value).replace("\u00a0", "").replace(" ", ""))
    if not text:
        return None
    text = text.replace(",", ".")
    try:
        num = int(round(float(text)))
        return num if num > 0 else None
    except ValueError:
        return None


def _format_rub(value: int) -> str:
    return f"{value:,}".replace(",", "\u00a0") + "\u00a0₽"


def build_cozy_caption(
    product_info: dict[str, Any],
    affiliate_url: str,
    erid: str = "",
    ad_label_template: str = "",
    ad_label_no_erid: str = "",
    *,
    show_erid: bool = False,
) -> str:
    """Компактный HTML-caption поста для канала (@lovec_ym).

    Формат:
      1) "Цена сейчас: <tg-spoiler>...</tg-spoiler>"
      2) '👉 <a href="URL">Посмотреть на Яндекс Маркете</a>'
      3) Опционально: пустая строка + только код промокода (например "NOV500"), без слова "Промокод:"
      Без текстовых строк «Реклама / ИНН / erid» в теле поста.
    """
    new_price = _parse_int_price(product_info.get("price"))
    old_price = _parse_int_price(product_info.get("old_price"))

    if new_price is not None and old_price is not None and old_price > new_price:
        discount_pct = int(round((old_price - new_price) / old_price * 100))
        old_str = _format_rub(old_price)
        new_str = _format_rub(new_price)
        if discount_pct > 0:
            spoiler_text = f"{new_str} (было {old_str}, −{discount_pct}%)"
        else:
            spoiler_text = f"{new_str} (было {old_str})"
        lines = [f"Цена сейчас: <tg-spoiler>{spoiler_text}</tg-spoiler>"]
    elif new_price is not None:
        lines = [f"Цена сейчас: <tg-spoiler>{_format_rub(new_price)}</tg-spoiler>"]
    else:
        raw_price = re.sub(r"\s*₽\s*", "", str(product_info.get("price") or "").strip())
        lines = (
            [f"Цена сейчас: <tg-spoiler>{html.escape(raw_price)}\u00a0₽</tg-spoiler>"]
            if raw_price
            else ["Цена сейчас: <tg-spoiler>в карточке</tg-spoiler>"]
        )

    clean_url = (affiliate_url or "").strip()
    if clean_url:
        safe_url = html.escape(clean_url, quote=True)
        lines.append(f'👉 <a href="{safe_url}">Посмотреть на Яндекс Маркете</a>')
    else:
        lines.append("Ссылка появится здесь")

    promo = str(product_info.get("promo_code") or "").strip()
    if promo:
        lines.append("")
        lines.append(f"<code>{html.escape(promo)}</code>")

    return "\n".join(lines)


def build_cozy_content(
    product_info: dict[str, Any],
    affiliate_url: str,
    erid: str = "",
    ad_label_template: str = "",
    ad_label_no_erid: str = "",
    *,
    show_erid: bool = False,
    regenerate: bool = False,
) -> GeneratedContent:
    """Обёртка над build_cozy_caption для совместимости с GeneratedContent."""
    post_text = build_cozy_caption(
        product_info,
        affiliate_url,
        erid,
        ad_label_template,
        ad_label_no_erid,
        show_erid=show_erid,
    )
    title = short_title(str(product_info.get("title") or ""))
    return GeneratedContent(
        post_text=post_text,
        video_script={"source": "cozy", "title": title},
        raw_json={"source": "cozy", "style": "cozy_sale", "regenerate": regenerate},
    )


def build_minimal_post(
    product_info: dict[str, Any],
    affiliate_url: str,
    erid: str,
    ad_label_template: str,
    ad_label_no_erid: str,
    *,
    show_ad_footer: bool = True,
    max_visible_chars: int = 900,
) -> str:
    """HTML-пост: короткие строки, без ИИ-штампов, ≤900 видимых символов.

    При show_ad_footer=False футер «Реклама / ИНН / erid» не добавляется.
    """
    title = short_title(str(product_info.get("short_title") or product_info.get("title") or ""))
    ym_price = _money(product_info.get("price"))
    wb_price = _money(product_info.get("wb_price"))
    ozon_price = _money(product_info.get("ozon_price"))
    old_price = _money(product_info.get("old_price"))

    rating = product_info.get("rating")
    reviews = product_info.get("reviews_count") or product_info.get("rating_count")
    rating_line = ""
    try:
        rating_num = float(rating)
        reviews_num = int(reviews)
        if rating_num > 0 and reviews_num > 0:
            rating_line = f"⭐ {rating_num:.1f} · {reviews_num:,} оценок".replace(",", " ")
        elif rating_num > 0:
            rating_line = f"⭐ {rating_num:.1f}"
    except (TypeError, ValueError):
        pass

    if wb_price and ozon_price and ym_price:
        compare_line = f"ЯМ: {ym_price} (WB: {wb_price} · Ozon: {ozon_price})"
    elif old_price and ym_price:
        compare_line = f"Старая {old_price} > Новая {ym_price}"
    elif ym_price:
        compare_line = f"ЯМ: {ym_price}"
    else:
        compare_line = "Цена в карточке"

    promo = str(product_info.get("promo_code") or "").strip()
    promo_line = f"🎟 Промокод: <code>{html.escape(promo)}</code>" if promo else ""

    safe_url = html.escape((affiliate_url or "").strip(), quote=True)
    link_line = (
        f'<a href="{safe_url}">Смотреть на Яндекс Маркете →</a>' if safe_url else "Яндекс Маркет"
    )
    label = build_ad_label(erid, ad_label_template, ad_label_no_erid)

    blocks = [f"<b>{html.escape(title)}</b>"]
    if rating_line:
        blocks.append(html.escape(rating_line))
    blocks.append(html.escape(compare_line))
    if promo_line:
        blocks.append(promo_line)
    blocks.append(link_line)
    if show_ad_footer:
        label = build_ad_label(erid, ad_label_template, ad_label_no_erid)
        blocks.append(f"<i>{html.escape(label)}</i>")
    text = limit_emojis("\n".join(blocks))

    # Жёсткий лимит: режем только название, ссылку и маркировку не трогаем
    if len(strip_html_tags(text)) > max_visible_chars:
        excess = len(strip_html_tags(text)) - max_visible_chars
        title = short_title(title, max(20, len(title) - excess - 1))
        blocks[0] = f"<b>{html.escape(title)}</b>"
        text = limit_emojis("\n".join(blocks))
    return text


def build_minimal_content(
    product_info: dict[str, Any],
    affiliate_url: str,
    erid: str,
    ad_label_template: str,
    ad_label_no_erid: str,
    regenerate: bool = False,
    show_ad_footer: bool = True,
) -> GeneratedContent:
    """Возвращает GeneratedContent для пайплайна generate_or_template()."""
    post_text = build_minimal_post(
        product_info, affiliate_url, erid, ad_label_template, ad_label_no_erid,
        show_ad_footer=show_ad_footer,
    )
    title = short_title(str(product_info.get("title") or ""))
    price = _money(product_info.get("price"))
    return GeneratedContent(
        post_text=post_text,
        video_script={
            "source": "minimal",
            "duration_sec": 20,
            "hook_0_2s": f"{title} — дешевле, чем на WB/Ozon",
            "on_screen_points": [
                {"time": "02-07s", "screen_text": title[:36], "voiceover": "Коротко о товаре"},
                {"time": "07-13s", "screen_text": f"ЯМ {price}" if price else "Цена", "voiceover": "Показываем цену"},
                {"time": "13-19s", "screen_text": "Партнёрская ссылка", "voiceover": "Ссылка в посте"},
            ],
            "cta_plate": "Ссылка и разбор в Telegram-канале в шапке",
            "voiceover_cta": "Полный разбор и ссылка уже в нашем Telegram-канале в шапке.",
        },
        raw_json={"source": "minimal", "style": "minimal_card", "regenerate": regenerate},
    )
