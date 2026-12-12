"""Минималистичная карточка по умолчанию: фото, рейтинг, строка цен, промокод, /cc/ и erid."""

from __future__ import annotations

import asyncio
import html

from llm import build_template_content, generate_or_template, strip_html_tags
from monetization import check_monetization
from postcard import build_minimal_content, build_minimal_post, short_title
from tests.conftest import PARTNER_URL, make_config

CC_URL = "https://market.yandex.ru/cc/ABC123"


def _info(**overrides):
    data = {
        "title": "Беспроводные TWS наушники с цифровым дисплеем заряда, Bluetooth",
        "price": 600,
        "wb_price": 1190,
        "ozon_price": 1050,
        "rating": 4.8,
        "reviews_count": 1240,
        "promo_code": "SALE15",
    }
    data.update(overrides)
    return data


def _text(**overrides) -> str:
    cfg = make_config()
    return build_minimal_post(_info(**overrides), CC_URL, "TESTERID", cfg.ad_label_template, cfg.ad_label_no_erid)


def test_minimal_card_contains_all_required_blocks() -> None:
    text = _text()
    assert "TWS наушники" in text
    assert "⭐ 4.8" in text and "1 240 оценок" in text
    assert "ЯМ: 600 ₽ (WB: 1 190 ₽ · Ozon: 1 050 ₽)" in text
    assert "<code>SALE15</code>" in text
    assert html.escape(CC_URL, quote=True) in text
    assert "Реклама." in text and "erid: TESTERID" in text
    assert len(strip_html_tags(text)) <= 900
    assert len(strip_html_tags(text).splitlines()) <= 6


def test_minimal_card_passes_monetization_guard() -> None:
    cfg = make_config()
    post = {
        "original_url": "https://market.yandex.ru/product--x/1",
        "affiliate_url": CC_URL,
        "erid": "TESTERID",
        "post_text": _text(),
    }
    assert check_monetization(post, cfg.ad_label_template, cfg.ad_label_no_erid)[0] is True


def test_old_price_line_when_no_competitors() -> None:
    visible = strip_html_tags(_text(wb_price=None, ozon_price=None, old_price=1190))
    assert "Старая 1 190 ₽ > Новая 600 ₽" in visible
    assert "WB:" not in visible


def test_no_promo_and_no_rating_lines_when_absent() -> None:
    text = _text(promo_code="", rating=None, reviews_count=0)
    assert "<code>" not in text
    assert "⭐" not in text
    assert "Реклама." in text


def test_short_title_bounded() -> None:
    assert len(short_title("A" * 300)) <= 64
    assert short_title("") == "Находка на Яндекс Маркете"


def test_build_minimal_content_shape() -> None:
    cfg = make_config()
    content = build_minimal_content(_info(), CC_URL, "TESTERID", cfg.ad_label_template, cfg.ad_label_no_erid)
    assert content.raw_json["source"] == "minimal"
    assert content.video_script["source"] == "minimal"
    assert len(content.video_script["on_screen_points"]) == 3
    assert CC_URL in content.post_text


def test_default_template_is_minimal_classic_available() -> None:
    cfg = make_config(ad_label_template="Реклама. erid: {erid}", ad_label_no_erid="Реклама.")
    default = build_template_content(_info(), CC_URL, "E", cfg.ad_label_template, cfg.ad_label_no_erid)
    assert default.raw_json["source"] == "minimal"
    classic = build_template_content(
        _info(), CC_URL, "E", cfg.ad_label_template, cfg.ad_label_no_erid, style="classic"
    )
    assert classic.raw_json["source"] == "template"


async def test_generate_or_template_falls_back_to_minimal_card() -> None:
    from llm import LLMClient

    cfg = make_config(llm_base_url="", llm_api_key="", ollama_url="", ollama_model="")
    content, used_template = await generate_or_template(LLMClient(cfg), cfg, _info(), CC_URL, "TESTERID")
    assert used_template is True
    assert content.raw_json["source"] == "minimal"
    assert "ЯМ: 600 ₽" in content.post_text
    assert PARTNER_URL not in content.post_text  # используется именно /cc/-ссылка


def test_footer_hidden_by_show_ad_footer_false() -> None:
    cfg = make_config(show_ad_footer=False)
    text = build_minimal_post(
        _info(), CC_URL, "TESTERID", cfg.ad_label_template, cfg.ad_label_no_erid,
        show_ad_footer=False,
    )
    assert "Реклама" not in text
    assert "ИНН" not in text and "erid:" not in text
    assert "⭐ 4.8" in text
    assert "ЯМ: 600 ₽ (WB: 1 190 ₽ · Ozon: 1 050 ₽)" in text
    assert html.escape(CC_URL, quote=True) in text
    assert "<code>SALE15</code>" in text
    assert len(strip_html_tags(text).splitlines()) == 5


def test_footer_returned_when_enabled() -> None:
    cfg = make_config(show_ad_footer=True)
    text = build_minimal_post(
        _info(promo_code=""), CC_URL, "TESTERID", cfg.ad_label_template, cfg.ad_label_no_erid,
        show_ad_footer=True,
    )
    assert "Реклама." in text and "erid: TESTERID" in text
    assert len(strip_html_tags(text).splitlines()) == 5


def test_generate_or_template_respects_show_ad_footer() -> None:
    from llm import LLMClient

    cfg = make_config(
        show_ad_footer=False, llm_base_url="", llm_api_key="",
        ollama_url="", ollama_model="",
    )
    content, used = asyncio.run(generate_or_template(LLMClient(cfg), cfg, _info(), CC_URL, "TESTERID"))
    assert used is True
    assert "Реклама" not in content.post_text
    assert "ЯМ: 600 ₽" in content.post_text
    assert html.escape(CC_URL, quote=True) in content.post_text


def test_partial_comparison_still_yields_ym_price_only_line() -> None:
    cfg = make_config(show_ad_footer=False)
    info = _info(wb_price=None, ozon_price=None, promo_code="", rating=None, reviews_count=0)
    text = build_minimal_post(
        info, CC_URL, "TESTERID", cfg.ad_label_template, cfg.ad_label_no_erid,
        show_ad_footer=False,
    )
    assert "ЯМ: 600 ₽" in text
    assert "WB:" not in text and "Ozon:" not in text
    assert "Реклама" not in text
    assert html.escape(CC_URL, quote=True) in text
