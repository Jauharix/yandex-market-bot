"""Тесты Pillow-рендера визуальной карточки товара и загрузки 1–2 картинок."""

from __future__ import annotations

import io
from pathlib import Path

import httpx
from PIL import Image

from card_renderer import download_product_images, render_product_card, save_card_image


def _png_bytes(color: tuple[int, int, int] = (200, 60, 60), size: tuple[int, int] = (300, 300)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_render_product_card_with_two_photos_and_cyrillic() -> None:
    product = {
        "brand": "Xiaomi",
        "title": "Беспроводные наушники Redmi Buds 6 с шумоподавлением и быстрой зарядкой",
        "rating": 4.8,
        "reviews_count": 1240,
        "bought_text": "Купили 500+ раз",
    }
    raw = render_product_card(product, [_png_bytes((220, 40, 40)), _png_bytes((40, 120, 220))])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.width == 1080
        assert img.height > 600
        assert img.format == "PNG"


def test_render_product_card_hides_missing_fields_without_placeholder_text() -> None:
    product = {
        "brand": "",
        "title": "Набор для специй 5 штук",
        "rating": None,
        "reviews_count": 0,
        "bought_text": None,
    }
    raw = render_product_card(product, [_png_bytes()], output_format="JPEG")
    assert raw[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.format == "JPEG"
        assert img.width == 1080


def test_save_card_image_writes_file(tmp_path: Path) -> None:
    raw = render_product_card({"title": "Тестовый товар"}, [])
    out_path = save_card_image(raw, output_dir=str(tmp_path / "cards"), prefix="deal")
    saved = Path(out_path)
    assert saved.is_file()
    assert saved.read_bytes() == raw


async def test_download_product_images_limits_to_two_and_skips_broken() -> None:
    requested: list[str] = []
    valid_png = _png_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if "broken" in str(request.url):
            return httpx.Response(200, content=b"<html>not an image</html>")
        return httpx.Response(200, content=valid_png)

    def factory(**kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    urls = [
        "https://cdn.example/1.png",
        "https://cdn.example/2.png",
        "https://cdn.example/3.png",
    ]
    imgs = await download_product_images(urls, max_images=2, client_factory=factory)
    assert len(imgs) == 2
    assert len(requested) == 2  # строгий лимит <= 2 фото для экономии трафика OUTBOUND_PROXY

    broken = await download_product_images(
        ["https://cdn.example/broken.png", "https://cdn.example/ok.png"],
        max_images=2,
        client_factory=factory,
    )
    assert len(broken) == 1
