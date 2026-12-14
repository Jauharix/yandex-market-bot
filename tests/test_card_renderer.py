"""Тесты мобильного рендера карточки товара (840px, белый фон, карусель 1–2 фото, K-формат, прямое скачивание)."""

from __future__ import annotations

import io
from pathlib import Path

import httpx
from PIL import Image

from card_renderer import (
    download_product_images,
    format_compact_count,
    render_product_card,
    save_card_image,
)


def _img_bytes(
    color: tuple[int, int, int] = (200, 60, 60),
    size: tuple[int, int] = (400, 500),
    fmt: str = "PNG",
    mode: str = "RGB",
) -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format=fmt)
    return buf.getvalue()


def test_format_compact_count() -> None:
    assert format_compact_count(5800) == "5.8K"
    assert format_compact_count(1500) == "1.5K"
    assert format_compact_count(2000) == "2K"
    assert format_compact_count(927) == "927"


def test_render_mobile_card_white_bg_two_photos_carousel() -> None:
    product = {
        "brand": "Xiaomi",
        "title": "Беспроводные наушники Redmi Buds 6 с шумоподавлением и быстрой зарядкой",
        "rating": 4.8,
        "reviews_count": 5800,
        "bought_text": "1500 купили",
    }
    raw = render_product_card(
        product,
        [_img_bytes((220, 40, 40)), _img_bytes((40, 120, 220), fmt="WEBP")],
    )
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.width == 840
        assert img.height > 880
        # Проверяем чистый белый фон по краям (без серой рамки)
        assert img.getpixel((2, 2)) == (255, 255, 255)
        assert img.getpixel((837, img.height - 3)) == (255, 255, 255)


def test_render_mobile_card_single_photo_rgba_and_hidden_fields() -> None:
    product = {
        "brand": "",
        "title": "Набор для специй 5 штук",
        "rating": None,
        "reviews_count": 0,
        "bought_text": None,
    }
    raw = render_product_card(
        product,
        [_img_bytes((120, 180, 90), mode="RGBA")],
        output_format="JPEG",
    )
    assert raw[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.format == "JPEG"
        assert img.width == 840
        assert img.getpixel((2, 2)) == (255, 255, 255)


def test_save_card_image_writes_file(tmp_path: Path) -> None:
    raw = render_product_card({"title": "Тестовый товар"}, [_img_bytes()])
    out_path = save_card_image(raw, output_dir=str(tmp_path / "cards"), prefix="deal")
    saved = Path(out_path)
    assert saved.is_file()
    assert saved.read_bytes() == raw


async def test_download_product_images_uses_browser_headers_and_skips_broken() -> None:
    requested: list[httpx.Request] = []
    valid_webp = _img_bytes(fmt="WEBP")

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request)
        if "broken" in str(request.url):
            return httpx.Response(200, content=b"<html>not an image</html>")
        return httpx.Response(200, content=valid_webp)

    def factory(**kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    urls = [
        "https://avatars.mds.yandex.net/1.webp",
        "https://avatars.mds.yandex.net/2.webp",
        "https://avatars.mds.yandex.net/3.webp",
    ]
    imgs = await download_product_images(urls, max_images=2, direct=True, client_factory=factory)
    assert len(imgs) == 2
    assert len(requested) == 2
    assert requested[0].headers["Referer"] == "https://market.yandex.ru/"
    assert "image/webp" in requested[0].headers["Accept"]

    broken = await download_product_images(
        ["https://avatars.mds.yandex.net/broken.webp", "https://avatars.mds.yandex.net/ok.webp"],
        max_images=2,
        direct=True,
        client_factory=factory,
    )
    assert len(broken) == 1
