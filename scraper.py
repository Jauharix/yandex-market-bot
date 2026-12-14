"""Лёгкий фолбэк-парсер OpenGraph / JSON-LD (используется только без API-токена)."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from outbound_http import async_client


CAPTCHA_MARKERS = (
    "showcaptcha",
    "smartcaptcha",
    "вы не робот",
    "подтвердите, что запросы отправляли вы",
    "доступ ограничен",
)

STUB_TITLES = frozenset(
    {
        "яндекс маркет",
        "яндекс.маркет",
        "yandex market",
        "маркет",
        "ой!",
        "вы не робот",
        "проверка браузера",
    }
)


def is_stub_title(title: str) -> bool:
    clean = re.sub(r"\s+", " ", (title or "").strip()).lower()
    if not clean:
        return True
    return clean in STUB_TITLES

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}


@dataclass
class ScrapedProduct:
    title: str = ""
    brand: str = ""
    price: str = ""
    description: str = ""
    photo_url: str = ""
    rating: str = ""
    reviews_count: int = 0
    resolved_url: str = ""
    blocked: bool = False
    error: str = ""


def parse_bought_count(raw: Any) -> int | None:
    """Разбирает количество покупок из числа или текста вида '671 купили', '1,5K купили', 'Более 1 тыс. купили'."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(round(float(raw)))
        return val if val > 0 else None
    text = str(raw).strip().lower().replace("\u00a0", " ")
    if not text or text == "none":
        return None

    m_mult = re.search(r"(\d+(?:[.,]\d+)?)\s*(k|к|тыс\.?)\b", text)
    if m_mult:
        try:
            num = float(m_mult.group(1).replace(",", ".")) * 1000.0
            val = int(round(num))
            return val if val > 0 else None
        except ValueError:
            pass

    m_digits = re.search(r"(\d[\d\s]*)", text)
    if m_digits:
        try:
            val = int(re.sub(r"\s+", "", m_digits.group(1)))
            return val if val > 0 else None
        except ValueError:
            pass
    return None


KNOWN_BRANDS = (
    "AULA", "RIDBERG", "REDMOND", "HAIER", "XIAOMI", "ONKRON", "LOGITECH",
    "ANKER", "BASEUS", "UGREEN", "KEYCHRON", "DREAME", "ROBOROCK", "SAMSUNG",
    "PHILIPS", "BOSCH", "MAKITA", "DEKO", "TUVIO", "COMMO", "KITFORT",
    "POLARIS", "TEFAL", "BRAUN", "GARMIN", "APPLE", "HUAWEI", "HONOR",
    "REALME", "ONEPLUS", "LENOVO", "ASUS", "ACER", "MSI", "HYPERX", "RAZER",
    "STEELSERIES", "JBL", "SONY", "MARSHALL", "EDIFIER", "YANDEX", "ЯНДЕКС",
    "SBER", "СБЕР", "BEKO", "INDESIT", "LG", "HISENSE", "TCL", "MIDEA",
    "KARCHER", "DYSON", "DEWALT", "METABO", "INTERSKOL", "ИНТЕРСКОЛ", "ЗУБР",
)

_NON_BRAND_LATIN = frozenset(
    {
        "USB", "RGB", "LED", "TWS", "PRO", "MAX", "MINI", "PLUS", "LITE", "ULTRA",
        "AIR", "WIFI", "WI-FI", "BT", "NFC", "ANC", "ENC", "SSD", "HDD", "NVME",
        "SATA", "DDR", "HDMI", "TYPE", "TYPE-C", "GAN", "ATX", "IPS", "OLED",
        "AMOLED", "QLED", "LCD", "UHD", "FHD", "QHD", "DPI", "FPS", "RPM",
        "MAH", "EAC", "GLOBAL", "OEM", "NEW", "SET", "KIT", "HOME", "SMART",
        "BLACK", "WHITE", "GRAY", "GREY", "BLUE", "RED", "GREEN", "GOLD", "SILVER",
        "RU", "EU", "US", "CN", "PC", "TV", "AC", "DC", "IP",
    }
)


def infer_brand_from_title(title: str) -> str:
    """Лёгкий фолбэк извлечения бренда из названия товара, если brand/brandName пустой."""
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        return ""

    upper = clean.upper()
    for brand in KNOWN_BRANDS:
        if re.search(rf"(?<![A-ZА-ЯЁ0-9]){re.escape(brand)}(?![A-ZА-ЯЁ0-9])", upper):
            return brand

    # Ищем первый осмысленный латинский токен бренда (например, Aula, Keychron, Varmilo)
    for token in re.findall(r"[A-Za-z][A-Za-z0-9-]{1,20}", clean):
        tok_up = token.upper()
        if tok_up in _NON_BRAND_LATIN or len(token) < 3 or token.isdigit():
            continue
        if re.fullmatch(r"[A-Z]?\d+[A-Za-z]*", token):
            continue
        return tok_up
    return ""


_PROMO_STOP_WORDS = frozenset(
    {
        "promokey", "promocode", "promo", "promos", "discount", "voucher", "coupon",
        "default", "null", "none", "true", "false", "undefined", "unknown", "active",
        "expired", "market", "yandex", "price", "value", "code", "text", "item",
    }
)


def extract_valid_promo_code(raw: Any) -> str:
    """Фильтрует мусор и возвращает только человекочитаемый промокод (4..24 символа без пробелов)."""
    if raw is None or isinstance(raw, (bool, dict, list)):
        return ""
    code = str(raw).strip()
    if not code or len(code) < 4 or len(code) > 24:
        return ""
    if any(ch.isspace() for ch in code):
        return ""
    if not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_-]{4,24}", code):
        return ""
    low = code.lower()
    if low in _PROMO_STOP_WORDS:
        return ""
    # Отсекаем UUID и длинные hex-хэши / чисто числовые технические ID
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", low):
        return ""
    if re.fullmatch(r"[0-9a-f]{12,}", low):
        return ""
    if code.isdigit() and len(code) > 8:
        return ""
    # Технические snake_case / camelCase идентификаторы вроде "promo_key_1" или "promoCode"
    if "_" in code and code == low:
        return ""
    if re.fullmatch(r"[a-z]+(?:[A-Z][a-zA-Z]*)+", code):
        return ""
    # Обычное английское слово в нижнем регистре без цифр чаще является тех. значением, чем промокодом
    if code.islower() and not any(ch.isdigit() for ch in code):
        return ""
    if not any(ch.isalpha() for ch in code) and len(code) < 5:
        return ""
    return code


def normalize_title_key(title: str) -> str:
    """Нормализует название товара для надёжного сопоставления с HTML-дампом."""
    clean = re.sub(r"[^\w\s]", " ", (title or "").lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    return f"title:{clean[:90]}" if clean else ""


def extract_ids_from_url(url: str) -> list[str]:
    """Извлекает числовые ID товара из /card/.../<id>, /product--.../<id> и query."""
    if not url:
        return []
    ids: list[str] = []
    for m in re.finditer(r"/(?:card|product--[^/]+|offer)/(?:[^/?#]+/)?(\d{5,})", url):
        if m.group(1) not in ids:
            ids.append(m.group(1))
    for m in re.finditer(
        r"[?&](?:productId|modelId|model_id|skuId|market_sku|marketSku|itemId|item_id|sku|modelid)=(\d{5,})",
        url,
        re.IGNORECASE,
    ):
        if m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def _extract_brand_from_node(node: dict[str, Any]) -> str:
    for key in ("brandName", "vendorName", "brand", "vendor", "manufacturer"):
        raw_brand = node.get(key)
        if isinstance(raw_brand, dict):
            name = str(raw_brand.get("name") or raw_brand.get("title") or "").strip()
            if name:
                return name
        elif isinstance(raw_brand, str) and raw_brand.strip():
            return raw_brand.strip()
    return ""


def _extract_bought_from_node(node: dict[str, Any]) -> tuple[int | None, str]:
    raw_bought = None
    for key in (
        "purchaseCount",
        "ordersCount",
        "boughtCount",
        "soldCount",
        "orders_count",
        "bought_count",
        "sold_count",
    ):
        val = node.get(key)
        if val is not None and str(val).strip() != "":
            raw_bought = val
            break
    bought_text = str(
        node.get("boughtText")
        or node.get("bought_text")
        or node.get("ordersText")
        or ""
    ).strip()
    bought_count = parse_bought_count(raw_bought if raw_bought is not None else bought_text)
    if bought_count and not bought_text:
        bought_text = f"{bought_count} купили"
    return bought_count, bought_text


def _extract_promo_from_node(node: dict[str, Any]) -> str:
    for key in ("promocodeText", "promoCode", "promocode"):
        code = extract_valid_promo_code(node.get(key))
        if code:
            return code
    for container_key in ("promoCodeSnippet", "promocodeItem", "promo", "promos"):
        sub = node.get(container_key)
        items = sub if isinstance(sub, list) else ([sub] if isinstance(sub, dict) else [])
        for entry in items:
            if not isinstance(entry, dict):
                continue
            for field_key in ("promocodeText", "promoCode", "promocode", "code"):
                code = extract_valid_promo_code(entry.get(field_key))
                if code:
                    return code
    return ""


def _normalize_mpic_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if u.startswith("//"):
        u = f"https:{u}"
    if not u.startswith(("http://", "https://")):
        return ""
    return u


def canonical_yandex_image_key(url: str) -> str:
    """Возвращает канонический ключ картинки (без размера /orig, /600x800, /9hq, протокола и query).

    Пример:
      https://avatars.mds.yandex.net/get-mpic/5234567/img_id_123/orig?a=1 -> "5234567/img_id_123"
      https://avatars.mds.yandex.net/get-marketpic/1234/abc/600x800 -> "1234/abc"
    """
    raw = _normalize_mpic_url(url)
    if not raw:
        return ""
    parsed = urlparse(raw)
    path = (parsed.path or "").strip("/")
    m = re.match(r"^(?:get-mpic|get-marketpic)/([^/]+/[^/]+)(?:/.*)?$", path, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    host = (parsed.hostname or "").lower()
    return f"{host}/{path}".lower()


def _image_quality_score(url: str) -> tuple[int, int]:
    """Приоритет разрешения при выборе лучшего URL одного и того же фото."""
    parsed = urlparse(_normalize_mpic_url(url))
    path_low = (parsed.path or "").lower()
    if "/orig" in path_low or path_low.endswith("orig"):
        return (5, 10_000_000)
    if "/9hq" in path_low or path_low.endswith("9hq"):
        return (4, 9_000_000)
    m_size = re.search(r"/(\d{2,4})x(\d{2,4})", path_low)
    if m_size:
        area = int(m_size.group(1)) * int(m_size.group(2))
        return (3, area)
    if "/optimize" in path_low:
        return (2, 1000)
    if "trim" in path_low:
        return (1, 100)
    return (2, 0)


def dedupe_image_urls(urls: list[str], *, limit: int = 3) -> list[str]:
    """Дедуплицирует URL по canonical_yandex_image_key, сохраняя порядок и наибольшее разрешение."""
    by_key: dict[str, str] = {}
    order: list[str] = []
    for raw in urls or []:
        u = _normalize_mpic_url(raw)
        if not u:
            continue
        key = canonical_yandex_image_key(u)
        if not key:
            continue
        if key not in by_key:
            by_key[key] = u
            order.append(key)
        else:
            if _image_quality_score(u) > _image_quality_score(by_key[key]):
                by_key[key] = u
    return [by_key[k] for k in order[: max(1, limit)]]


def _extract_images_from_node(node: dict[str, Any]) -> list[str]:
    urls: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            u = _normalize_mpic_url(val)
            if u and ("get-mpic" in u or "get-marketpic" in u or "avatars.mds.yandex.net" in u):
                urls.append(u)
        elif isinstance(val, dict):
            for k in ("url", "src", "href", "original", "preview"):
                if val.get(k):
                    _add(val.get(k))
        elif isinstance(val, list):
            for item in val:
                _add(item)

    for key in ("pictures", "photos", "gallery", "images", "image", "picture", "photo"):
        if node.get(key):
            _add(node.get(key))
    return dedupe_image_urls(urls, limit=3)


def _extract_rating_reviews_title(node: dict[str, Any]) -> tuple[float | None, int | None, str]:
    rating_val: float | None = None
    for rk in ("rating", "preciseRating"):
        raw_r = node.get(rk)
        if raw_r is not None and not isinstance(raw_r, (dict, list, bool)):
            try:
                num = float(str(raw_r).replace(",", "."))
                if 0 < num <= 5.0:
                    rating_val = round(num, 1)
                    break
            except ValueError:
                pass

    reviews_val: int | None = None
    for gk in ("gradesCount", "ratingCount", "reviewsCount", "opinions", "rating_count", "reviews_count"):
        raw_g = node.get(gk)
        if raw_g is not None and not isinstance(raw_g, (dict, list, bool)):
            try:
                num_g = int(float(str(raw_g).replace(" ", "")))
                if num_g > 0:
                    reviews_val = num_g
                    break
            except ValueError:
                pass

    title_val = ""
    for tk in ("title", "rawTitle", "name"):
        raw_t = node.get(tk)
        if isinstance(raw_t, str) and len(raw_t.strip()) >= 4:
            title_val = re.sub(r"\s+", " ", raw_t.strip())
            break
    return rating_val, reviews_val, title_val


def extract_search_extras_from_html(page_html: str) -> dict[str, dict[str, Any]]:
    """Извлекает из HTML выдачи market.yandex.ru/search purchaseCount, brandName, promo_code, фото и ID."""
    if not page_html:
        return {}

    # Yandex Market SSR хранит JSON-состояние экранированным (&quot;purchaseCount&quot;:&quot;10702&quot;)
    decoded = html.unescape(page_html)
    extras: dict[str, dict[str, Any]] = {}

    def _merge(
        key: str,
        *,
        brand: str = "",
        bought_count: int | None = None,
        bought_text: str = "",
        promo_code: str = "",
        images: list[str] | None = None,
        rating: float | None = None,
        reviews_count: int | None = None,
        title: str = "",
    ) -> None:
        if not key:
            return
        entry = extras.setdefault(key, {})
        if brand and not entry.get("brand"):
            entry["brand"] = brand
        if bought_count and not entry.get("bought_count"):
            entry["bought_count"] = bought_count
        if bought_text and not entry.get("bought_text"):
            entry["bought_text"] = bought_text
        if promo_code and not entry.get("promo_code"):
            entry["promo_code"] = promo_code
        if images:
            existing_imgs = list(entry.get("images") or [])
            entry["images"] = dedupe_image_urls([*existing_imgs, *images], limit=3)
        if rating and not entry.get("rating"):
            entry["rating"] = rating
        if reviews_count and not entry.get("reviews_count"):
            entry["reviews_count"] = reviews_count
        if title and not entry.get("title"):
            entry["title"] = title

    def _keys_for_node(node: dict[str, Any]) -> list[str]:
        keys: list[str] = []
        for k in (
            "productId", "product_id", "modelId", "model_id",
            "skuId", "sku_id", "marketSku", "market_sku",
            "itemId", "item_id", "sku", "wareMd5", "ware_md5",
        ):
            val = str(node.get(k) or "").strip()
            if val and val not in keys:
                keys.append(val)
        raw_id = str(node.get("id") or "").strip()
        if raw_id.isdigit() and len(raw_id) >= 5 and raw_id not in keys:
            keys.append(raw_id)
        for u_key in ("url", "href", "link"):
            u_val = node.get(u_key)
            if isinstance(u_val, str):
                for uid in extract_ids_from_url(u_val):
                    if uid not in keys:
                        keys.append(uid)
        for t_key in ("title", "rawTitle", "name"):
            t_val = node.get(t_key)
            if isinstance(t_val, str) and len(t_val.strip()) >= 4:
                t_norm = normalize_title_key(t_val)
                if t_norm and t_norm not in keys:
                    keys.append(t_norm)
        r_val, g_val, _ = _extract_rating_reviews_title(node)
        if r_val and g_val:
            rg_key = f"rg:{r_val:.1f}:{g_val}"
            if rg_key not in keys:
                keys.append(rg_key)
        return keys

    def _walk(node: Any, parent_keys: list[str] | None = None) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item, parent_keys)
            return
        if not isinstance(node, dict):
            return

        own_keys = _keys_for_node(node)
        active_keys = own_keys or list(parent_keys or [])

        brand_name = _extract_brand_from_node(node)
        bought_count, bought_text = _extract_bought_from_node(node)
        promo_code = _extract_promo_from_node(node)
        images = _extract_images_from_node(node)
        r_val, g_val, t_val = _extract_rating_reviews_title(node)
        if active_keys and (brand_name or bought_count or bought_text or promo_code or images):
            for k in active_keys:
                _merge(
                    k,
                    brand=brand_name,
                    bought_count=bought_count,
                    bought_text=bought_text,
                    promo_code=promo_code,
                    images=images,
                    rating=r_val,
                    reviews_count=g_val,
                    title=t_val,
                )

        for val in node.values():
            if isinstance(val, (dict, list)):
                _walk(val, active_keys)

    # 1. Разбор JSON из <script>, <noframes> и data-zone-data / data-apiary-patch
    json_blobs: list[str] = []
    json_blobs.extend(re.findall(r"<script[^>]*>(.*?)</script>", decoded, re.IGNORECASE | re.DOTALL))
    json_blobs.extend(re.findall(r"<noframes[^>]*>(.*?)</noframes>", decoded, re.IGNORECASE | re.DOTALL))
    json_blobs.extend(
        re.findall(
            r'data-(?:zone-data|apiary-patch|state)=["\'](\{.*?\})["\']',
            decoded,
            re.IGNORECASE | re.DOTALL,
        )
    )

    markers = (
        "purchaseCount", "brandName", "vendorName", "ordersCount",
        "boughtCount", "soldCount", "productId", "modelId", "skuId",
        "promocodeText", "promoCode", "promocode", "promoCodeSnippet",
    )
    for raw_blob in json_blobs:
        stripped = raw_blob.strip()
        if not stripped or "{" not in stripped:
            continue
        if not any(marker in stripped for marker in markers):
            continue
        for candidate in (stripped, stripped[stripped.find("{") : stripped.rfind("}") + 1]):
            if not candidate:
                continue
            try:
                data = json.loads(candidate)
                _walk(data)
                break
            except Exception:
                continue

    # 2. Оконный разбор JSON-фрагментов вокруг ключевых маркеров без смешивания соседних карточек
    for m in re.finditer(
        r'"(?:purchaseCount|ordersCount|boughtCount|soldCount|brandName|vendorName|promocodeText|promoCode|promocode)"\s*:\s*"?([^",}\]]+)"?',
        decoded,
    ):
        left_bound = max(0, m.start() - 800)
        right_bound = min(len(decoded), m.end() + 800)

        prev_article = decoded.rfind("<article", left_bound, m.start())
        if prev_article != -1:
            left_bound = max(left_bound, prev_article)
        next_article = decoded.find("</article>", m.end(), right_bound)
        if next_article != -1:
            right_bound = min(right_bound, next_article)

        window = decoded[left_bound:right_bound]
        rel_pos = m.start() - left_bound

        pids = list(
            re.finditer(
                r'"(?:productId|product_id|modelId|model_id|skuId|sku_id|marketSku|market_sku|itemId|item_id)"\s*:\s*"?(\d{5,})"?',
                window,
            )
        )
        if len(pids) > 1:
            nearest = min(pids, key=lambda pm: abs(pm.start() - rel_pos))
            sorted_pids = sorted(pids, key=lambda pm: pm.start())
            idx = sorted_pids.index(nearest)
            seg_start = sorted_pids[idx - 1].end() if idx > 0 else 0
            seg_end = sorted_pids[idx + 1].start() if idx + 1 < len(sorted_pids) else len(window)
            window = window[seg_start:seg_end]

        found_keys: list[str] = []
        for km in re.finditer(
            r'"(?:productId|product_id|modelId|model_id|skuId|sku_id|marketSku|market_sku|itemId|item_id|sku|id)"\s*:\s*"?(\d{5,})"?',
            window,
        ):
            if km.group(1) not in found_keys:
                found_keys.append(km.group(1))
        for wm in re.finditer(r'"(?:wareMd5|ware_md5)"\s*:\s*"([^"]+)"', window):
            if wm.group(1) not in found_keys:
                found_keys.append(wm.group(1))
        for um in re.finditer(r'/(?:card|product--[^/]+)/(?:[^/"\'\s?]+/)?(\d{5,})', window):
            if um.group(1) not in found_keys:
                found_keys.append(um.group(1))

        win_title = ""
        for tm in re.finditer(r'"(?:title|rawTitle|name)"\s*:\s*"([^"]{5,160})"', window):
            if not win_title:
                win_title = re.sub(r"\s+", " ", tm.group(1).strip())
            t_norm = normalize_title_key(tm.group(1))
            if t_norm and t_norm not in found_keys:
                found_keys.append(t_norm)

        r_match = re.search(r'"(?:rating|preciseRating)"\s*:\s*"?([1-5](?:[.,]\d)?)"?', window)
        g_match = re.search(r'"(?:gradesCount|ratingCount|reviewsCount|opinions)"\s*:\s*"?(\d+)"?', window)
        win_rating = float(r_match.group(1).replace(",", ".")) if r_match else None
        win_reviews = int(g_match.group(1)) if g_match else None
        if win_rating and win_reviews:
            rg_key = f"rg:{round(win_rating, 1):.1f}:{win_reviews}"
            if rg_key not in found_keys:
                found_keys.append(rg_key)

        if not found_keys:
            continue

        b_match = re.search(r'"(?:brandName|vendorName|brand|vendor)"\s*:\s*"([^"]{1,80})"', window)
        p_match = re.search(r'"(?:purchaseCount|ordersCount|boughtCount|soldCount)"\s*:\s*"?(\d+)"?', window)
        promo_val = ""
        for pm in re.finditer(
            r'"(?:promocodeText|promoCode|promocode|code)"\s*:\s*"([^"]{4,24})"',
            window,
        ):
            promo_val = extract_valid_promo_code(pm.group(1))
            if promo_val:
                break

        win_imgs: list[str] = []
        for im in re.finditer(r'(?:https?:)?//avatars\.mds\.yandex\.net/get-(?:mpic|marketpic)/[^"\'\s<>\\]+', window):
            u = _normalize_mpic_url(im.group(0))
            if u:
                win_imgs.append(u)
        win_imgs = dedupe_image_urls(win_imgs, limit=3)

        brand_val = b_match.group(1).strip() if b_match else ""
        bought_val = parse_bought_count(p_match.group(1)) if p_match else None
        if brand_val or bought_val or promo_val or win_imgs:
            for k in found_keys:
                _merge(
                    k,
                    brand=brand_val,
                    bought_count=bought_val,
                    bought_text=f"{bought_val} купили" if bought_val else "",
                    promo_code=promo_val,
                    images=win_imgs,
                    rating=round(win_rating, 1) if win_rating else None,
                    reviews_count=win_reviews,
                    title=win_title,
                )

    # 3. DOM-фолбэк: видимые строки вида "Оценок: (2.2K) · 10.7K купили" и картинки get-mpic строго внутри карточки
    for m_link in re.finditer(r'href=["\']([^"\']*/(?:card|product--[^/]+)/[^"\']+)["\']', decoded, re.IGNORECASE):
        link_ids = extract_ids_from_url(m_link.group(1))
        if not link_ids:
            continue
        dom_start = max(0, m_link.start() - 200)
        dom_end = min(len(decoded), m_link.end() + 1200)
        prev_art = decoded.rfind("<article", dom_start, m_link.start())
        if prev_art != -1:
            dom_start = prev_art
        next_art = decoded.find("</article>", m_link.end(), dom_end)
        if next_art != -1:
            dom_end = next_art
        raw_dom = decoded[dom_start:dom_end]
        dom_win = re.sub(r"<[^>]+>", " ", raw_dom)
        dom_win = re.sub(r"\s+", " ", dom_win)

        dom_imgs: list[str] = []
        for im in re.finditer(r'(?:https?:)?//avatars\.mds\.yandex\.net/get-(?:mpic|marketpic)/[^"\'\s<>]+', raw_dom):
            u = _normalize_mpic_url(im.group(0))
            if u:
                dom_imgs.append(u)
        dom_imgs = dedupe_image_urls(dom_imgs, limit=3)

        m_bought = re.search(
            r"(?:·|\b)\s*((?:более\s+)?\d+(?:[.,]\d+)?\s*(?:тыс\.?|[kк])?\s*купили)",
            dom_win,
            re.IGNORECASE,
        )
        cnt = parse_bought_count(m_bought.group(1)) if m_bought else None
        b_txt = m_bought.group(1).strip() if m_bought else ""
        if cnt or dom_imgs:
            for pid in link_ids:
                _merge(pid, bought_count=cnt, bought_text=b_txt, images=dom_imgs)

    return extras


def _clean_text(text: str) -> str:
    cleaned = html.unescape(text or "")
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_meta(page_html: str, attr_name: str, attr_value: str) -> str:
    patterns = (
        rf'<meta[^>]+{attr_name}=["\']{re.escape(attr_value)}["\'][^>]+content=["\']([^"\']*)["\']',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+{attr_name}=["\']{re.escape(attr_value)}["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, page_html, re.IGNORECASE | re.DOTALL)
        if match:
            return _clean_text(match.group(1))
    return ""


def _extract_from_json_ld(page_html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    scripts = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    )

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return

        node_type = str(node.get("@type", "")).lower()
        if "product" in node_type:
            if not out.get("title") and node.get("name"):
                out["title"] = _clean_text(str(node["name"]))
            if not out.get("brand") and node.get("brand"):
                raw_b = node["brand"]
                if isinstance(raw_b, dict):
                    out["brand"] = _clean_text(str(raw_b.get("name") or ""))
                elif isinstance(raw_b, str):
                    out["brand"] = _clean_text(raw_b)
            if not out.get("description") and node.get("description"):
                out["description"] = _clean_text(str(node["description"]))
            if not out.get("photo_url") and node.get("image"):
                img = node["image"]
                if isinstance(img, list) and img:
                    img = img[0]
                if isinstance(img, dict):
                    img = img.get("url", "")
                out["photo_url"] = str(img).strip()

            offers = node.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict) and not out.get("price"):
                raw_price = offers.get("price") or offers.get("lowPrice")
                if raw_price is not None:
                    out["price"] = f"{raw_price} ₽"

            aggregate = node.get("aggregateRating")
            if isinstance(aggregate, dict):
                value = aggregate.get("ratingValue")
                count = aggregate.get("ratingCount") or aggregate.get("reviewCount")
                if value is not None and not out.get("rating"):
                    out["rating"] = str(value)
                if count is not None and not out.get("rating_count"):
                    try:
                        out["rating_count"] = str(int(float(count)))
                    except (TypeError, ValueError):
                        pass

        for value in node.values():
            if isinstance(value, (dict, list)):
                walk(value)

    for raw_json in scripts:
        try:
            data = json.loads(raw_json.strip())
            walk(data)
        except Exception:
            continue

    return out


async def scrape_product(url: str, timeout: float = 12.0) -> ScrapedProduct:
    """Пробует извлечь OpenGraph / JSON-LD из страницы товара без обхода антибота."""
    try:
        async with async_client(
            timeout=timeout, follow_redirects=True, headers=HEADERS
        ) as client:
            resp = await client.get(url.strip())
    except httpx.HTTPError as exc:
        return ScrapedProduct(blocked=True, error=f"Ошибка сети: {exc}")

    if resp.status_code in (403, 429, 503):
        return ScrapedProduct(
            blocked=True,
            resolved_url=str(resp.url),
            error=f"Антибот/ограничение доступа (HTTP {resp.status_code})",
        )

    body = resp.text or ""
    lower_body = body.lower()
    final_url = str(resp.url).lower()

    if any(marker in final_url or marker in lower_body for marker in CAPTCHA_MARKERS):
        return ScrapedProduct(
            blocked=True,
            resolved_url=str(resp.url),  # редирект /cc/ -> карточка ЯМ всё равно известен
            error="Страница закрыта антибот-проверкой (капча)",
        )

    ld = _extract_from_json_ld(body)

    og_title = _extract_meta(body, "property", "og:title")
    og_desc = _extract_meta(body, "property", "og:description")
    og_image = _extract_meta(body, "property", "og:image")
    meta_desc = _extract_meta(body, "name", "description")

    title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
    html_title = _clean_text(title_match.group(1)) if title_match else ""

    title = ld.get("title") or og_title or html_title
    # Отрезаем хвост вида " — купить по выгодной цене на Яндекс Маркете"
    title = re.sub(r"\s*[—|-]\s*купить.*яндекс\s*маркет.*$", "", title, flags=re.IGNORECASE).strip()
    if is_stub_title(title):
        title = ""

    description = ld.get("description") or og_desc or meta_desc
    photo_url = ld.get("photo_url") or og_image
    if photo_url.startswith("//"):
        photo_url = f"https:{photo_url}"

    price = ld.get("price") or ""
    if not price:
        price_meta = _extract_meta(body, "property", "product:price:amount")
        if price_meta:
            price = f"{price_meta} ₽"

    if not title and (not description or not price):
        return ScrapedProduct(
            blocked=True,
            resolved_url=str(resp.url),
            error="Страница отдала заглушку вместо карточки товара",
        )

    return ScrapedProduct(
        title=title,
        brand=ld.get("brand", ""),
        price=price,
        description=description[:600],
        photo_url=photo_url,
        rating=ld.get("rating", ""),
        reviews_count=int(ld.get("rating_count") or 0),
        resolved_url=str(resp.url),
        blocked=False,
    )
