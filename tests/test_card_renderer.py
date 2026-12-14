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
        assert img.width / img.height >= 0.78
        # Проверяем чистый белый фон по краям (без серой рамки)
        assert img.getpixel((2, 2)) == (255, 255, 255)
        assert img.getpixel((837, img.height - 3)) == (255, 255, 255)


def test_render_mobile_card_single_photo_3_4_never_crops_top() -> None:
    # 3:4 инфографика (600x800) с красной полосой в самом верху (y=0..40)
    infographic = Image.new("RGB", (600, 800), (240, 240, 240))
    for y in range(40):
        for x in range(600):
            infographic.putpixel((x, y), (220, 30, 30))
    buf = io.BytesIO()
    infographic.save(buf, format="PNG")

    raw = render_product_card(
        {"brand": "", "title": "Механическая клавиатура AULA F75 беспроводная"},
        [buf.getvalue()],
    )
    with Image.open(io.BytesIO(raw)) as img:
        assert img.width == 840
        assert img.width / img.height >= 0.78
        # Верхняя красная полоса (y=pad+10=26, x=420) должна остаться на месте и не быть обрезанной
        top_px = img.getpixel((420, 26))
        assert top_px[0] > 180 and top_px[1] < 60 and top_px[2] < 60


def test_render_mobile_card_horizontal_photo_contained_without_side_crop() -> None:
    # Широкое горизонтальное фото (800x200) с синим левым/правым краями — должно вписаться целиком по ширине
    product = {
        "brand": "",
        "title": "Набор для специй 5 штук",
        "rating": None,
        "reviews_count": 0,
        "bought_text": None,
    }
    raw = render_product_card(
        product,
        [_img_bytes((35, 140, 210), size=(800, 200), mode="RGBA")],
        output_format="JPEG",
    )
    assert raw[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.format == "JPEG"
        assert img.width == 840
        assert img.getpixel((2, 2)) == (255, 255, 255)
        # По вертикальному центру (y=426) и у левого/правого краёв (x=24, x=815) объект целиком вписан
        assert img.width / img.height >= 0.78
        left_px = img.getpixel((24, 426))
        right_px = img.getpixel((815, 426))
        assert left_px[0] < 100 and left_px[2] > 150
        assert right_px[0] < 100 and right_px[2] > 150


def test_rating_meta_formats_bought_count_and_brand_fallback_from_title() -> None:
    from card_renderer import _format_rating_meta, _split_brand_and_title

    brand, title = _split_brand_and_title({"brand": "Xiaomi", "title": "Умная лампа Mi LED"})
    assert brand == "XIAOMI" and title == "Умная лампа Mi LED"

    # Фолбэк бренда из названия, если brand пустой
    inferred_brand, inferred_title = _split_brand_and_title(
        {"brand": "", "title": "Механическая клавиатура AULA F75 беспроводная RGB"}
    )
    assert inferred_brand == "AULA"
    assert "AULA F75" in inferred_title

    rating, meta = _format_rating_meta({"rating": 4.8, "reviews_count": 2900, "bought_count": 671})
    assert rating == 4.8
    assert meta == "4.8 (2.9K) · 671 купили"

    rating2, meta2 = _format_rating_meta({"rating": 4.8, "reviews_count": 2900, "bought_text": "Более 1,5 тыс. купили"})
    assert rating2 == 4.8
    assert meta2 == "4.8 (2.9K) · 1.5K купили"

    _, meta_empty = _format_rating_meta({"rating": 4.7, "reviews_count": 120, "bought_count": None, "bought_text": ""})
    assert meta_empty == "4.7 (120)"
    assert "·" not in meta_empty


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
