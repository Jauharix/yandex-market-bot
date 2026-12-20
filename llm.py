"""Клиенты LLM (OpenAI-совместимый API / локальная Ollama), форматирование поста,
шаблонный фолбэк, когда ни один провайдер недоступен.

Минимальный патч поверх уже установленного httpx: openai SDK НЕ используется.
OpenAICompatClient: POST <LLM_BASE_URL>/chat/completions, Authorization: Bearer <LLM_API_KEY>,
response_format={"type": "json_object"}, модель по умолчанию hy4-flash; разбор choices[0].message.content.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from outbound_http import async_client

from config import Config


SYSTEM_PROMPT = """Ты — автор живого Telegram-канала скидок на Яндекс Маркете. Пишешь коротко и по делу: конкретная выгода, цена и реальные плюсы/нюансы вещи, без воды и рекламного пафоса.

СТОП-ЛИСТ AI-ШТАМПОВ (строго запрещены):
- «идеальный подарок», «незаменимый помощник», «порадует любого», «стильный и функциональный», «уникальное предложение», «не упустите шанс»
- «идеальное решение», «лучший выбор», «подарите себе», «инновационный», «революционный», «высочайшее качество», «порадует вас», «успейте купить», «широкий спектр задач».
- Без спама восклицательными знаками (не ставь «!!!» подряд).
- Не более 3 эмодзи на весь пост (лучше 0–2).
- Опирайся только на факты из карточки и заметку автора, не выдумывай характеристики.

ЖЁСТКОЕ ОГРАНИЧЕНИЕ ДЛИНЫ:
Итоговый пост в Telegram пойдёт под картинкой (лимит caption — 1024 символа, вместе со ссылкой и маркировкой весь пост должен уложиться в 900 символов).
Все текстовые поля объекта telegram_post суммарно — НЕ БОЛЕЕ 580–620 символов.

Верни СТРОГО валидный JSON без пояснений и без markdown-обёрток следующей структуры:
{
  "telegram_post": {
    "problem": "1-2 коротких предложения: какая выгода по цене и какую задачу закрывает товар (до 140 символов).",
    "pros": [
      "Конкретный плюс 1 (факт/польза, до 85 символов)",
      "Конкретный плюс 2 (факт/польза, до 85 символов)",
      "Конкретный плюс 3 (факт/польза, до 85 символов)"
    ],
    "con": "1 честный минус, ограничение или нюанс (до 120 символов).",
    "who_for": "1 короткое предложение, кому брать и кому мимо (до 110 символов).",
    "cta": "Короткий спокойный призыв открыть карточку (до 55 символов)."
  },
  "video_script": {
    "duration_sec": 20,
    "hook_0_2s": "Короткий заход на первые 2 секунды с ценой/выгодой без кликбейта.",
    "on_screen_points": [
      {"time": "02-07s", "screen_text": "Тезис 1 на экран (3-6 слов)", "voiceover": "Короткая озвучка тезиса 1"},
      {"time": "07-13s", "screen_text": "Тезис 2 на экран (3-6 слов)", "voiceover": "Короткая озвучка тезиса 2"},
      {"time": "13-19s", "screen_text": "Честный нюанс / вывод (3-6 слов)", "voiceover": "Короткая озвучка минуса или вывода"}
    ],
    "cta_plate": "Ссылки и скидки в Telegram-канале",
    "voiceover_cta": "Короткая финальная фраза в голос на 2-3 секунды."
  }
}"""


class LLMError(Exception):
    """Ошибка генерации контента через LLM-провайдера."""


@dataclass
class GeneratedContent:
    post_text: str
    video_script: dict[str, Any]
    raw_json: dict[str, Any]


_AI_CLICHE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bидеальн\w*\s+подар\w*\b",
        r"\bнезаменим\w*\s+помощник\w*\b",
        r"\bпорадует\s+любо\w*\b",
        r"\bстильн\w*\s+и\s+функциональн\w*\b",
        r"\bуникальн\w*\s+предложени\w*\b",
        r"\bне\s+упустите\s+шанс\w*\b",
        r"\bидеальн\w*\s+решени\w*\b",
        r"\bидеальн\w*\s+выбор\w*\b",
        r"\bлучш\w*\s+выбор\w*\b",
        r"\bподарите\s+себе\b",
        r"\bвысочайш\w*\s+качеств\w*\b",
        r"\bпорадует\s+вас\b",
        r"\bуспейте\s+купить\b",
        r"\bширок\w*\s+спектр\w*\s+задач\b",
        r"\bстанет\s+отличн\w*\s+дополнени\w*\b",
        r"\bотличается\s+высок\w*\s+качеств\w*\b",
        r"\bинновационн\w*\b",
        r"\bреволюционн\w*\b",
        r"\bпремиальн\w*\s+качеств\w*\b",
    )
)

_EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]\ufe0f?")


def limit_emojis(text: str, max_emojis: int = 3) -> str:
    """Оставляет не более max_emojis эмодзи в тексте поста, убирая лишние пробелы."""
    count = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return match.group(0) if count <= max_emojis else ""

    cleaned = _EMOJI_RE.sub(_replace, text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r" *\n", "\n", cleaned)
    return cleaned


def strip_ai_cliches(text: str) -> str:
    """Убирает типичные AI-штампы, спам восклицаниями и нормализует пробелы/пунктуацию."""
    cleaned = text or ""
    for pat in _AI_CLICHE_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"!{2,}", "!", cleaned)
    cleaned = re.sub(r"\s+([,.!?;:])", r"\1", cleaned)
    cleaned = re.sub(r"([,.!?;:]){2,}", r"\1", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"^\s*[,.;:—–-]+\s*", "", cleaned)
    return cleaned.strip(" ,;:-–—")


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
            raise LLMError(f"Модель вернула невалидный JSON: {exc}") from exc

    raise LLMError("Модель не вернула JSON-объект в ответе")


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
    problem = strip_ai_cliches(str(post_data.get("problem") or "").strip())
    raw_pros = post_data.get("pros") or []
    if not isinstance(raw_pros, list):
        raw_pros = [str(raw_pros)]
    pros = [strip_ai_cliches(str(item).strip()) for item in raw_pros]
    pros = [item for item in pros if item][:3]
    while len(pros) < 3:
        pros.append("Адекватная цена за свои характеристики")

    con = strip_ai_cliches(str(post_data.get("con") or "").strip()) or "Чудес за эти деньги ждать не стоит, базовые материалы."
    who_for = strip_ai_cliches(str(post_data.get("who_for") or "").strip()) or "Подойдёт тем, кто ищет практичный вариант без переплаты."
    cta = strip_ai_cliches(str(post_data.get("cta") or "").strip()) or "Посмотреть актуальную цену"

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

    rendered = limit_emojis(render(cur_header, cur_problem, cur_pros, cur_con, cur_who_for, cur_cta))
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

        rendered = limit_emojis(render(cur_header, cur_problem, cur_pros, cur_con, cur_who_for, cur_cta))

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


def build_user_prompt(product_info: dict[str, str], regenerate: bool = False) -> str:
    title = (product_info.get("title") or "").strip()
    price = (product_info.get("price") or "").strip()
    note = (product_info.get("user_note") or "").strip()
    description = (product_info.get("description") or "").strip()
    stock = (product_info.get("stock_amount") or "").strip()

    lines = [
        "Напиши живой короткий пост для канала скидок и сценарий ролика (15–25 сек). Главный фокус — конкретная выгода и цена, без воды и штампов (макс. 3 эмодзи, без «!!!»).",
        f"Название товара: {title or 'Не указано (ориентируйся на заметку автора)'}",
        f"Цена: {price or 'Не указана'}",
    ]
    if stock:
        lines.append(f"Остаток: {stock}")
    if note:
        lines.append(f"Личная заметка автора (главный контекст): {note}")
    if description:
        lines.append(f"Описание из карточки: {description[:600]}")
    if regenerate:
        lines.append("Это перегенерация: сформулируй заход и плюсы свежими словами, сохраняя факты.")
    return "\n".join(lines)


def build_generated_content(
    parsed: dict[str, Any],
    product_info: dict[str, str],
    affiliate_url: str,
    erid: str,
    ad_label_template: str,
    ad_label_no_erid: str,
) -> GeneratedContent:
    raw_post = parsed.get("telegram_post")
    if not isinstance(raw_post, dict):
        raw_post = parsed
    title = (product_info.get("title") or "").strip()
    post_text = format_telegram_post(
        post_data=raw_post,
        affiliate_url=affiliate_url,
        erid=erid,
        ad_label_template=ad_label_template,
        ad_label_no_erid=ad_label_no_erid,
        title=title,
        price=(product_info.get("price") or "").strip(),
        max_visible_chars=900,
    )
    return GeneratedContent(
        post_text=post_text,
        video_script=_normalize_video_script(parsed.get("video_script"), fallback_title=title),
        raw_json=parsed,
    )


async def _post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    client_factory: Callable[..., httpx.AsyncClient],
    timeout: float,
    retries: int,
    backoff: float,
    label: str,
    drop_key: str = "",
    drop_marker: str = "",
) -> dict[str, Any]:
    """POST с ретраями на сетевых ошибках/429/5xx. Ниогда не печатает заголовки (API-ключ)."""
    body_payload = dict(payload)
    dropped = False
    last_error = "нет ответа"

    for attempt in range(max(1, retries)):
        try:
            async with client_factory(timeout=timeout) as client:
                resp = await client.post(url, json=body_payload, headers=headers)
        except httpx.HTTPError as exc:
            last_error = f"сетевая ошибка: {exc}"
            if attempt + 1 < retries:
                await asyncio.sleep(backoff * (attempt + 1))
                continue
            raise LLMError(f"{label}: {last_error}") from exc

        # Некоторые провайдеры не принимают think / response_format — убираем и повторяем сразу
        if (
            resp.status_code == 400
            and drop_key
            and not dropped
            and drop_key in body_payload
            and drop_marker.lower() in resp.text.lower()
        ):
            dropped = True
            body_payload = {k: v for k, v in body_payload.items() if k != drop_key}
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            last_error = f"HTTP {resp.status_code}"
            if attempt + 1 < retries:
                await asyncio.sleep(backoff * (attempt + 1))
                continue
            raise LLMError(f"{label}: {last_error} после {retries} попыток")

        if resp.status_code >= 400:
            raise LLMError(f"{label}: HTTP {resp.status_code}: {resp.text[:400]}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise LLMError(f"{label}: некорректный JSON-ответ") from exc
        if not isinstance(body, dict):
            raise LLMError(f"{label}: ожидался JSON-объект в ответе")
        return body

    raise LLMError(f"{label}: {last_error}")


def _openai_message_content(body: dict[str, Any]) -> str:
    choices = body.get("choices") or []
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content") if message else ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
            elif item:
                parts.append(str(item))
        content = "".join(parts)
    if not content:
        content = first.get("text") or ""
    return str(content or "")


class OpenAICompatClient:
    """Клиент любого OpenAI-совместимого /chat/completions (OpenCode Go и др.)."""

    label = "OpenAI-совместимый API"

    def __init__(
        self,
        config: Config,
        client_factory: Callable[..., httpx.AsyncClient] | None = None,
    ) -> None:
        self.base_url = config.llm_base_url.rstrip("/")
        self.model = config.resolved_llm_model
        self.api_key = config.llm_api_key
        self.timeout = config.llm_timeout
        self.temperature = config.llm_temperature
        self.regenerate_temperature = min(1.0, config.llm_temperature + 0.15)
        self.json_mode = config.llm_json_mode
        self.retries = config.api_retry_attempts
        self.backoff = config.api_retry_backoff
        self.ad_label_template = config.ad_label_template
        self.ad_label_no_erid = config.ad_label_no_erid
        self.client_factory = client_factory or async_client

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    async def generate_content(
        self,
        product_info: dict[str, str],
        affiliate_url: str,
        erid: str,
        regenerate: bool = False,
    ) -> GeneratedContent:
        if not self.is_configured:
            raise LLMError(
                "OpenAI-совместимый API не настроен (нужны LLM_BASE_URL, LLM_API_KEY, LLM_MODEL)"
            )
        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "temperature": self.regenerate_temperature if regenerate else self.temperature,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(product_info, regenerate)},
            ],
        }
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}

        # Ключ передаётся только в заголовке и никогда не попадает в тексты ошибок/логи
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = await _post_json(
            f"{self.base_url}/chat/completions",
            payload,
            headers,
            client_factory=self.client_factory,
            timeout=self.timeout,
            retries=self.retries,
            backoff=self.backoff,
            label=self.label,
            drop_key="response_format",
            drop_marker="response_format",
        )
        content_str = _openai_message_content(body)
        if not content_str.strip():
            raise LLMError(f"{self.label} вернул пустой ответ")
        parsed = _extract_json_object(content_str)
        return build_generated_content(
            parsed, product_info, affiliate_url, erid,
            self.ad_label_template, self.ad_label_no_erid,
        )


class OllamaClient:
    """Асинхронный клиент локальной Ollama /api/chat (опциональный фолбэк)."""

    label = "Ollama"

    def __init__(
        self,
        config: Config,
        client_factory: Callable[..., httpx.AsyncClient] | None = None,
    ) -> None:
        self.base_url = config.ollama_url.rstrip("/")
        self.model = config.ollama_model
        self.timeout = config.ollama_timeout
        self.retries = config.api_retry_attempts
        self.backoff = config.api_retry_backoff
        self.ad_label_template = config.ad_label_template
        self.ad_label_no_erid = config.ad_label_no_erid
        self.client_factory = client_factory or async_client

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.model)

    async def generate_content(
        self,
        product_info: dict[str, str],
        affiliate_url: str,
        erid: str,
        regenerate: bool = False,
    ) -> GeneratedContent:
        if not self.is_configured:
            raise LLMError("Ollama не настроена (нужны OLLAMA_URL и OLLAMA_MODEL)")
        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "think": False,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": build_user_prompt(product_info, regenerate)},
            ],
            "options": {"temperature": 0.8 if regenerate else 0.65},
        }
        body = await _post_json(
            f"{self.base_url}/api/chat",
            payload,
            {},
            client_factory=self.client_factory,
            timeout=self.timeout,
            retries=self.retries,
            backoff=self.backoff,
            label=self.label,
            drop_key="think",
            drop_marker="think",
        )
        content_str = ""
        if isinstance(body.get("message"), dict):
            content_str = str(body["message"].get("content") or "")
        elif body.get("response"):
            content_str = str(body.get("response") or "")
        if not content_str.strip():
            raise LLMError("Ollama вернула пустой ответ")
        parsed = _extract_json_object(content_str)
        return build_generated_content(
            parsed, product_info, affiliate_url, erid,
            self.ad_label_template, self.ad_label_no_erid,
        )


class LLMClient:
    """Фасад: основной провайдер + опциональный фолбэк на второй провайдер."""

    def __init__(
        self,
        config: Config,
        openai_client: OpenAICompatClient | None = None,
        ollama_client: OllamaClient | None = None,
    ) -> None:
        self.config = config
        self.openai = openai_client or OpenAICompatClient(config)
        self.ollama = ollama_client or OllamaClient(config)
        if config.llm_provider == "ollama":
            order = [self.ollama, self.openai]
        elif config.llm_provider == "openai_compat" or config.openai_compat_configured:
            order = [self.openai, self.ollama]
        else:
            order = [self.ollama, self.openai]
        if not config.llm_enable_fallback:
            order = order[:1]
        self.chain = [client for client in order if client.is_configured]

    @property
    def provider_label(self) -> str:
        if not self.chain:
            return "нет LLM-провайдера (шаблоны)"
        primary = self.chain[0].label
        if len(self.chain) > 1:
            return f"{primary} → {self.chain[1].label}"
        return primary

    @property
    def active_provider(self) -> str:
        return self.chain[0].label if self.chain else "template"

    async def generate_content(
        self,
        product_info: dict[str, str],
        affiliate_url: str,
        erid: str,
        regenerate: bool = False,
    ) -> GeneratedContent:
        errors: list[str] = []
        for client in self.chain:
            try:
                return await client.generate_content(
                    product_info=product_info,
                    affiliate_url=affiliate_url,
                    erid=erid,
                    regenerate=regenerate,
                )
            except LLMError as exc:
                errors.append(f"{client.label}: {exc}")
        if not errors:
            errors.append("ни один провайдер не настроен")
        raise LLMError("Все LLM-провайдеры недоступны: " + " | ".join(errors))


def build_llm_client(config: Config) -> LLMClient:
    return LLMClient(config)


# --- Шаблонный фолбэк: пост без единого LLM-провайдера (Y1) ---

_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "problem": "Вещь на вид простая, но закрывает конкретную бытовую задачу без лишних наворотов.",
        "pros": ["Понятное назначение без переплаты за бренд", "Быстро разобраться, что к чему", "Можно сравнить цену перед покупкой"],
        "con": "Комплект базовый, чудес за эти деньги ждать не стоит.",
        "who_for": "Тем, кому нужна рабочая вещь, а не витрина с лишними функциями.",
        "cta": "Посмотреть карточку и цену",
    },
    {
        "problem": "Искал недорогой вариант, чтобы не переплачивать за лишние функции.",
        "pros": ["Цена против аналогов выглядит адекватно", "Характеристики без маркетингового тумана", "Есть смысл дождаться скидки и сравнить"],
        "con": "По отзывам и комплектации стоит проверить мелочи заранее.",
        "who_for": "Практичным покупателям, которые считают деньги и читают карточку.",
        "cta": "Проверить актуальную цену",
    },
    {
        "problem": "Полка/стол/сумка быстро зарастают мелочами — нужен порядок без большого бюджета.",
        "pros": ["Компактное решение под повседневную задачу", "Не требует настройки и привыкания", "Легко заменить, если не подойдёт"],
        "con": "Универсальность имеет обратную сторону: это не профессиональный инструмент.",
        "who_for": "Тем, кому важна понятная польза здесь и сейчас.",
        "cta": "Глянуть цену и наличие",
    },
    {
        "problem": "Присматривал вариант после скидки: переплачивать в обычные дни не хочется.",
        "pros": ["Выгода видна сразу в карточке", "Можно сверить цену с другими предложениями", "Нет скрытых доплат за «премиальность»"],
        "con": "Скидка может закончиться, а остаток — быстро разобрать.",
        "who_for": "Тем, кто умеет ждать адекватную цену и не покупает импульсивно.",
        "cta": "Посмотреть, что по цене сейчас",
    },
)


def choose_template(product_info: dict[str, str], regenerate: bool = False) -> dict[str, Any]:
    text = " ".join(
        str(product_info.get(key) or "")
        for key in ("title", "user_note", "description", "potential_discount")
    ).lower()
    if any(word in text for word in ("скидк", "распродаж", "дешевле", "выгод")):
        index = 3
    elif any(word in text for word in ("наушник", "колонк", "звук", "аудио")):
        index = 2
    elif any(word in text for word in ("креплени", "держател", "кронштейн", "органайзер", "полк")):
        index = 2
    elif any(word in text for word in ("цена", "бюджет", "недорог")):
        index = 1
    else:
        index = 0
    if regenerate:
        index = (index + 1) % len(_TEMPLATES)
    return dict(_TEMPLATES[index])


def build_template_post(
    product_info: dict[str, str],
    affiliate_url: str,
    erid: str,
    ad_label_template: str,
    ad_label_no_erid: str,
    regenerate: bool = False,
    max_visible_chars: int = 900,
) -> str:
    """Продающая карточка с ценой/скидкой, обязательной ссылкой и маркировкой, ≤900 симв."""
    post_data = choose_template(product_info, regenerate)
    price = str(product_info.get("price") or "").strip()
    discount = str(product_info.get("potential_discount") or "").strip()
    promise = str(product_info.get("promise") or "").strip()
    stock = str(product_info.get("stock_amount") or "").strip()
    note = str(product_info.get("user_note") or "").strip()

    pros = list(post_data["pros"])
    if price:
        pros[0] = f"Цена в карточке: {price}"
    if discount:
        pros[1] = f"Скидка/выгода: {discount}"
    if stock:
        pros[2] = f"Остаток: {stock}"
    if note:
        post_data["problem"] = f"{post_data['problem']} Заметка автора: {note[:110]}"
    post_data["pros"] = pros

    return format_telegram_post(
        post_data=post_data,
        affiliate_url=affiliate_url,
        erid=erid,
        ad_label_template=ad_label_template,
        ad_label_no_erid=ad_label_no_erid,
        title=str(product_info.get("title") or "").strip(),
        price=price,
        max_visible_chars=max_visible_chars,
    )


def build_template_content(
    product_info: dict[str, str],
    affiliate_url: str,
    erid: str,
    ad_label_template: str,
    ad_label_no_erid: str,
    regenerate: bool = False,
    style: str = "minimal",
    show_ad_footer: bool = True,
) -> GeneratedContent:
    """Шаблон по умолчанию — минималистичная карточка (POST_STYLE=minimal).

    Классические 4 шаблона остаются доступны через POST_STYLE=classic.
    """
    if style != "classic":
        from postcard import build_minimal_content

        return build_minimal_content(
            product_info, affiliate_url, erid,
            ad_label_template, ad_label_no_erid, regenerate,
            show_ad_footer=show_ad_footer,
        )
    title = str(product_info.get("title") or "").strip()
    price = str(product_info.get("price") or "").strip()
    post_text = build_template_post(
        product_info, affiliate_url, erid,
        ad_label_template, ad_label_no_erid, regenerate,
    )
    video_script = {
        "source": "template",
        "duration_sec": 20,
        "hook_0_2s": f"Стоит ли брать {title or 'эту находку с Маркета'}?",
        "on_screen_points": [
            {"time": "02-07s", "screen_text": title[:40] or "Что за товар", "voiceover": "Коротко о находке"},
            {"time": "07-13s", "screen_text": f"Цена {price}" if price else "Цена и наличие", "voiceover": "Смотрим цену и наличие"},
            {"time": "13-19s", "screen_text": "Честный нюанс", "voiceover": "Кому подойдёт, а кому нет"},
        ],
        "cta_plate": "Ссылка и разбор в Telegram-канале в шапке",
        "voiceover_cta": "Полный разбор и ссылка уже в нашем Telegram-канале в шапке.",
    }
    return GeneratedContent(
        post_text=post_text,
        video_script=video_script,
        raw_json={"source": "template", "telegram_post": choose_template(product_info, regenerate)},
    )


async def generate_or_template(
    client: LLMClient,
    config: Config,
    product_info: dict[str, str],
    affiliate_url: str,
    erid: str,
    regenerate: bool = False,
) -> tuple[GeneratedContent, bool]:
    """Возвращает (контент, использован_ли_шаблон). Никогда не роняет воронку."""
    if not getattr(config, "llm_enabled", False):
        return build_template_content(
            product_info, affiliate_url, erid,
            config.ad_label_template, config.ad_label_no_erid,
            regenerate, style=config.post_style,
            show_ad_footer=config.show_ad_footer,
        ), True
    try:
        return await client.generate_content(
            product_info=product_info,
            affiliate_url=affiliate_url,
            erid=erid,
            regenerate=regenerate,
        ), False
    except LLMError:
        return build_template_content(
            product_info, affiliate_url, erid,
            config.ad_label_template, config.ad_label_no_erid,
            regenerate, style=config.post_style,
            show_ad_footer=config.show_ad_footer,
        ), True
