"""Клиент локальной Ollama API и форматирование поста/сценария под лимиты Telegram."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from config import Config


SYSTEM_PROMPT = """Ты — опытный, немного скептичный покупатель и автор личного Telegram-канала с честными находками на Яндекс Маркете. Ты пишешь так, как реальный человек советует вещь хорошему знакомому: просто, конкретно, без воды, заискивания и рекламного глянца.

ЗАПРЕЩЕНО использовать ИИ-штампы и канцелярит:
- "незаменимый помощник", "идеальное решение", "подарите себе", "инновационный", "революционный", "высочайшее качество", "порадует вас", "успейте купить", "лучший выбор", "стильный дизайн" (если это не конкретика), "широкий спектр задач".
- Не ставь кучу восклицательных знаков и лишних эмодзи. Пиши живым разговорным русским языком, опираясь только на факты о товаре и заметку автора. Не выдумывай несуществующие характеристики.

ЖЁСТКОЕ ОГРАНИЧЕНИЕ ДЛИНЫ:
Итоговый пост в Telegram пойдёт под картинкой (лимит caption — 1024 символа, а вместе со ссылкой и строкой маркировки весь пост должен уложиться в 900 символов).
Поэтому ВСЕ текстовые поля объекта telegram_post суммарно должны занимать НЕ БОЛЕЕ 580–620 символов! Пиши ёмко и по делу.

Верни СТРОГО валидный JSON без пояснений и без markdown-обёрток следующей структуры:
{
  "telegram_post": {
    "problem": "1-2 коротких предложения: какую конкретную бытовую проблему или задачу решает товар (до 140 символов).",
    "pros": [
      "Конкретный плюс 1 (факт/польза, до 85 символов)",
      "Конкретный плюс 2 (факт/польза, до 85 символов)",
      "Конкретный плюс 3 (факт/польза, до 85 символов)"
    ],
    "con": "1 честный минус, ограничение или нюанс, из-за которого кому-то товар не подойдёт (до 120 символов).",
    "who_for": "1 короткое предложение, кому точно стоит брать, а кому лучше пройти мимо (до 110 символов).",
    "cta": "Короткий спокойный призыв посмотреть карточку, без давления (до 55 символов)."
  },
  "video_script": {
    "duration_sec": 20,
    "hook_0_2s": "Цепляющая фраза/кадр на первые 2 секунды без кликбейта.",
    "on_screen_points": [
      {"time": "02-07s", "screen_text": "Тезис 1 на экран (3-6 слов)", "voiceover": "Короткая озвучка тезиса 1"},
      {"time": "07-13s", "screen_text": "Тезис 2 на экран (3-6 слов)", "voiceover": "Короткая озвучка тезиса 2"},
      {"time": "13-19s", "screen_text": "Честный нюанс / вывод (3-6 слов)", "voiceover": "Короткая озвучка минуса или вывода"}
    ],
    "cta_plate": "Ссылка и разбор в Telegram-канале в шапке",
    "voiceover_cta": "Короткая финальная фраза в голос на 2-3 секунды."
  }
}"""


class LLMError(Exception):
    """Ошибка генерации контента через Ollama."""


@dataclass
class GeneratedContent:
    post_text: str
    video_script: dict[str, Any]
    raw_json: dict[str, Any]


def strip_html_tags(text: str) -> str:
    """Возвращает видимый текст без HTML-тегов (для точной проверки длины caption)."""
    plain = re.sub(r"<[^>]+>", "", text or "")
    return html.unescape(plain)


def _truncate_text(text: str, limit: int) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    if limit == 1:
        return "…"
    cut = clean[: limit - 1].rstrip(" ,;:-")
    return f"{cut}…"


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Удаляет <think>-блоки и markdown-разметку, затем парсит JSON."""
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text or "", flags=re.DOTALL | re.IGNORECASE).strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            raise LLMError(f"Ollama вернула невалидный JSON: {exc}") from exc

    raise LLMError("Ollama не вернула JSON-объект в ответе")


def build_ad_label(erid: str, ad_label_template: str, ad_label_no_erid: str) -> str:
    clean_erid = (erid or "").strip()
    if clean_erid:
        try:
            return ad_label_template.format(erid=clean_erid).strip()
        except Exception:
            return f"Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {clean_erid}"
    return ad_label_no_erid.strip()


def format_telegram_post(
    post_data: dict[str, Any],
    affiliate_url: str,
    erid: str,
    ad_label_template: str,
    ad_label_no_erid: str,
    title: str = "",
    price: str = "",
    max_visible_chars: int = 900,
) -> str:
    """Собирает HTML-пост для Telegram и гарантирует длину <= max_visible_chars."""
    problem = str(post_data.get("problem") or "").strip()
    raw_pros = post_data.get("pros") or []
    if not isinstance(raw_pros, list):
        raw_pros = [str(raw_pros)]
    pros = [str(item).strip() for item in raw_pros if str(item).strip()][:3]
    while len(pros) < 3:
        pros.append("Адекватная цена за свои характеристики")

    con = str(post_data.get("con") or "").strip() or "Чудес за эти деньги ждать не стоит, базовые материалы."
    who_for = str(post_data.get("who_for") or "").strip() or "Подойдёт тем, кто ищет практичный вариант без переплаты."
    cta = str(post_data.get("cta") or "").strip() or "Посмотреть актуальную цену"

    ad_label = build_ad_label(erid, ad_label_template, ad_label_no_erid)
    safe_url = html.escape(affiliate_url.strip(), quote=True)

    header_parts = []
    if title.strip():
        header_parts.append(title.strip())
    if price.strip():
        header_parts.append(f"({price.strip()})")
    header_line = " ".join(header_parts)

    def render(
        cur_header: str,
        cur_problem: str,
        cur_pros: list[str],
        cur_con: str,
        cur_who_for: str,
        cur_cta: str,
    ) -> str:
        blocks: list[str] = []
        if cur_header:
            blocks.append(f"<b>{html.escape(cur_header)}</b>")
        if cur_problem:
            blocks.append(html.escape(cur_problem))
        pros_lines = "\n".join(f"• {html.escape(p)}" for p in cur_pros if p)
        blocks.append(f"<b>Плюсы:</b>\n{pros_lines}")
        blocks.append(f"<b>Минус:</b> {html.escape(cur_con)}")
        blocks.append(f"<b>Кому подойдёт:</b> {html.escape(cur_who_for)}")

        link_html = f'<a href="{safe_url}">Яндекс Маркет</a>' if safe_url else "Яндекс Маркет"
        blocks.append(f"{html.escape(cur_cta)} → {link_html}")
        blocks.append(f"<i>{html.escape(ad_label)}</i>")
        return "\n\n".join(blocks)

    cur_header = _truncate_text(header_line, 95)
    cur_problem = _truncate_text(problem, 160)
    cur_pros = [_truncate_text(p, 95) for p in pros]
    cur_con = _truncate_text(con, 130)
    cur_who_for = _truncate_text(who_for, 120)
    cur_cta = _truncate_text(cta, 60)

    rendered = render(cur_header, cur_problem, cur_pros, cur_con, cur_who_for, cur_cta)
    if len(strip_html_tags(rendered)) <= max_visible_chars:
        return rendered

    # Пошагово сжимаем текстовые блоки, но никогда не режем ссылку и маркировку
    for _ in range(12):
        excess = len(strip_html_tags(rendered)) - max_visible_chars
        if excess <= 0:
            break

        if len(cur_problem) > 70:
            cur_problem = _truncate_text(cur_problem, max(60, len(cur_problem) - excess // 2 - 8))
        elif len(cur_who_for) > 60:
            cur_who_for = _truncate_text(cur_who_for, max(50, len(cur_who_for) - excess // 2 - 6))
        elif len(cur_con) > 60:
            cur_con = _truncate_text(cur_con, max(50, len(cur_con) - excess // 2 - 6))
        elif any(len(p) > 45 for p in cur_pros):
            cur_pros = [_truncate_text(p, max(40, len(p) - max(6, excess // 3))) for p in cur_pros]
        elif len(cur_header) > 45:
            cur_header = _truncate_text(cur_header, max(40, len(cur_header) - excess))
        else:
            cur_problem = _truncate_text(cur_problem, max(20, len(cur_problem) - excess))

        rendered = render(cur_header, cur_problem, cur_pros, cur_con, cur_who_for, cur_cta)

    return rendered


def _normalize_video_script(raw_script: Any, fallback_title: str = "") -> dict[str, Any]:
    data = raw_script if isinstance(raw_script, dict) else {}
    duration = data.get("duration_sec", 20)
    try:
        duration_int = max(15, min(25, int(duration)))
    except (TypeError, ValueError):
        duration_int = 20

    hook = str(data.get("hook_0_2s") or "").strip() or (
        f"Стоит ли брать {fallback_title or 'эту находку с Маркета'}?"
    )

    raw_points = data.get("on_screen_points")
    points: list[dict[str, str]] = []
    if isinstance(raw_points, list):
        default_times = ("02-07s", "07-13s", "13-19s")
        for idx, item in enumerate(raw_points[:3]):
            if isinstance(item, dict):
                points.append(
                    {
                        "time": str(item.get("time") or default_times[idx]),
                        "screen_text": str(item.get("screen_text") or "").strip(),
                        "voiceover": str(item.get("voiceover") or "").strip(),
                    }
                )
            elif str(item).strip():
                points.append(
                    {
                        "time": default_times[idx],
                        "screen_text": str(item).strip(),
                        "voiceover": str(item).strip(),
                    }
                )

    cta_plate = (
        str(data.get("cta_plate") or "").strip()
        or "Ссылка и разбор в Telegram-канале в шапке"
    )
    voiceover_cta = (
        str(data.get("voiceover_cta") or "").strip()
        or "Полный разбор и ссылка уже в нашем Telegram-канале в шапке."
    )

    return {
        "duration_sec": duration_int,
        "hook_0_2s": hook,
        "on_screen_points": points,
        "cta_plate": cta_plate,
        "voiceover_cta": voiceover_cta,
    }


class OllamaClient:
    """Асинхронный клиент локального Ollama /api/chat."""

    def __init__(self, config: Config) -> None:
        self.base_url = config.ollama_url
        self.model = config.ollama_model
        self.timeout = config.ollama_timeout
        self.ad_label_template = config.ad_label_template
        self.ad_label_no_erid = config.ad_label_no_erid

    async def generate_content(
        self,
        product_info: dict[str, str],
        affiliate_url: str,
        erid: str,
        regenerate: bool = False,
    ) -> GeneratedContent:
        title = (product_info.get("title") or "").strip()
        price = (product_info.get("price") or "").strip()
        note = (product_info.get("user_note") or "").strip()
        description = (product_info.get("description") or "").strip()
        stock = (product_info.get("stock_amount") or "").strip()

        user_prompt_lines = [
            "Сделай честный обзорный пост для Telegram и сценарий короткого ролика (15–25 сек) по данным ниже.",
            f"Название товара: {title or 'Не указано (ориентируйся на заметку автора)'}",
            f"Цена: {price or 'Не указана'}",
        ]
        if stock:
            user_prompt_lines.append(f"Остаток: {stock}")
        if note:
            user_prompt_lines.append(f"Личная заметка автора (главный контекст): {note}")
        if description:
            user_prompt_lines.append(f"Описание из карточки: {description[:600]}")
        if regenerate:
            user_prompt_lines.append(
                "Это перегенерация: сформулируй заход и плюсы свежими словами, сохраняя факты."
            )

        user_prompt = "\n".join(user_prompt_lines)
        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "think": False,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "options": {
                "temperature": 0.8 if regenerate else 0.65,
            },
        }

        url = f"{self.base_url}/api/chat"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 400 and "think" in resp.text.lower():
                    payload.pop("think", None)
                    resp = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"Не удалось подключиться к Ollama ({self.base_url}): {exc}") from exc

        if resp.status_code >= 400:
            raise LLMError(f"Ollama вернула HTTP {resp.status_code}: {resp.text[:400]}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise LLMError(f"Некорректный JSON-ответ от Ollama: {exc}") from exc

        content_str = ""
        if isinstance(body.get("message"), dict):
            content_str = str(body["message"].get("content") or "")
        elif body.get("response"):
            content_str = str(body.get("response") or "")

        if not content_str.strip():
            raise LLMError("Ollama вернула пустой ответ")

        parsed = _extract_json_object(content_str)
        raw_post = parsed.get("telegram_post")
        if not isinstance(raw_post, dict):
            raw_post = parsed

        post_text = format_telegram_post(
            post_data=raw_post,
            affiliate_url=affiliate_url,
            erid=erid,
            ad_label_template=self.ad_label_template,
            ad_label_no_erid=self.ad_label_no_erid,
            title=title,
            price=price,
            max_visible_chars=900,
        )
        video_script = _normalize_video_script(parsed.get("video_script"), fallback_title=title)

        return GeneratedContent(
            post_text=post_text,
            video_script=video_script,
            raw_json=parsed,
        )
