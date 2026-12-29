"""Кросспостинг сделок на стену сообщества VK после публикации в Telegram."""

from __future__ import annotations

import asyncio
from io import BytesIO
import logging
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import httpx
from PIL import Image

from card_renderer import download_product_images
from deal_metrics import mark_published, market_saving, tracked_url
from llm import build_ad_label
from monetization import has_partner_marker, is_yandex_market_url
from postcard import _money, short_title

logger = logging.getLogger(__name__)
API = "https://api.vk.com/method"
API_VERSION = "5.199"


class VkApiError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"VK API error {code}")
        self.code = code


async def _call(client: httpx.AsyncClient, token: str, method: str, **params):
    # Ошибки соединения и явные отказы по лимиту не доставляют пост.
    # После потери ответа wall.post не отправляем его повторно.
    for attempt in range(3):
        try:
            response = await client.post(
                f"{API}/{method}", data={**params, "access_token": token, "v": API_VERSION},
            )
            response.raise_for_status()
            payload = response.json()
            if "error" in payload:
                raise VkApiError(int(payload["error"]["error_code"]))
            return payload["response"]
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if attempt == 2:
                raise
            delay = 0.5 * 2**attempt
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 429 or attempt == 2:
                raise
            delay = 0.5 * 2**attempt
            retry_after = exc.response.headers.get("Retry-After", "").strip()
            if retry_after:
                if not retry_after.isdigit() or int(retry_after) > 5:
                    raise
                delay = max(delay, int(retry_after))
        except VkApiError as exc:
            if exc.code not in (6, 29) or attempt == 2:
                raise
            delay = 0.5 * 2**attempt
        await asyncio.sleep(delay)


async def _photo_bytes(post: dict, config) -> bytes:
    ref = str(post.get("photo_ref") or "")
    if ref and not ref.startswith(("https://", "http://")) and Path(ref).is_file():
        raw = await asyncio.to_thread(Path(ref).read_bytes)
    else:
        url = str(post.get("photo_url") or ref)
        photos = await download_product_images(
            [url] if url.startswith(("https://", "http://")) else [],
            max_images=1, direct=config.direct_image_download,
        )
        if not photos:
            raise ValueError("Нет доступного фото товара")
        raw = photos[0]

    def jpeg() -> bytes:
        with Image.open(BytesIO(raw)) as image, BytesIO() as output:
            image.convert("RGB").save(output, "JPEG", quality=90)
            return output.getvalue()

    return await asyncio.to_thread(jpeg)


async def crosspost_deal(db, config, post: dict, *, client_factory=httpx.AsyncClient) -> int | None:
    if not config.vk_group_crosspost_enabled:
        return None
    post_id = post["id"]
    try:
        group_id = abs(int(config.vk_group_id))
        token = config.vk_group_token
        erid = str(post.get("erid") or "").strip()
        saving = market_saving(post)
        label = build_ad_label(erid, config.ad_label_template, config.ad_label_no_erid)
        if not group_id or not token or not erid or not label.startswith("Реклама") or erid not in label:
            logger.warning("VK: у поста #%s нет параметров группы или полной маркировки", post_id)
            return None
        affiliate_url = str(post.get("affiliate_url") or "").strip()
        if not saving or not is_yandex_market_url(affiliate_url) or not has_partner_marker(affiliate_url):
            return None
        if not db.claim_vk_group_post(post_id, group_id):
            return None
        wall_started = False
        try:
            async with asyncio.timeout(40), client_factory(timeout=8.0) as client:
                photo = await _photo_bytes(post, config)
                server = await _call(client, token, "photos.getWallUploadServer", group_id=group_id)
                upload = await client.post(
                    server["upload_url"], files={"photo": ("deal.jpg", photo, "image/jpeg")},
                )
                upload.raise_for_status()
                result = upload.json()
                saved, *_ = await _call(
                    client, token, "photos.saveWallPhoto", group_id=group_id,
                    **{key: result[key] for key in ("server", "photo", "hash")},
                )
                attachment = f"photo{saved['owner_id']}_{saved['id']}"
                prices = [f"Яндекс Маркет: {_money(post['price'])}"]
                for key, name in (("wb_price", "Wildberries"), ("ozon_price", "Ozon")):
                    if post.get(key):
                        prices.append(f"{name}: {_money(post[key])}")
                destination = f"vk:{group_id}"
                link = tracked_url(db, config, post, destination, "market_saving_photo")
                message = "\n".join([
                    saving, short_title(str(post.get("title") or "Товар")), " · ".join(prices),
                    "", link, "", label,
                ])
                wall_started = True
                response = await _call(
                    client, token, "wall.post", owner_id=-group_id, from_group=1, mark_as_ads=1,
                    message=message, attachments=attachment,
                    guid=uuid5(NAMESPACE_URL, f"{group_id}:{post_id}:{affiliate_url}").hex,
                )
                vk_post_id = int(response["post_id"])
                if vk_post_id <= 0:
                    raise ValueError("VK не вернул ID публикации")
                db.finish_vk_group_post(post_id, group_id, "published", vk_post_id)
                logger.info("VK: пост #%s опубликован, group_id=%s vk_post_id=%s", post_id, group_id, vk_post_id)
                mark_published(db, post, destination)
                return vk_post_id
        except Exception:
            db.finish_vk_group_post(post_id, group_id, "uncertain" if wall_started else "failed")
            raise
    except Exception as exc:
        detail = str(exc) if isinstance(exc, VkApiError) else type(exc).__name__
        logger.warning("VK: кросспостинг #%s не выполнен (%s)", post_id, detail)
        return None
