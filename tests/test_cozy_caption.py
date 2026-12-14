"""Тесты ультра-минималистичного 2-строчного caption (COZY SALE / ELECTRONIC SALES) и флага SHOW_ERID."""

from __future__ import annotations

from llm import strip_html_tags
from monetization import check_monetization
from postcard import attach_partner_link, build_cozy_caption

CC_URL = "https://market.yandex.ru/cc/COZY123"


def test_cozy_caption_strict_two_lines_no_currency_no_competitors() -> None:
    caption = build_cozy_caption(
        {
            "old_price": 1990,
            "price": 1290,
            "wb_price": 1850,
            "ozon_price": 1790,
            "promo_code": "",
        },
        CC_URL,
        erid="TESTERID",
        ad_label_template="Реклама. erid: {erid}",
        show_erid=False,
    )
    lines = strip_html_tags(caption).splitlines()
    assert lines == [
        "1990 > 1290",
        CC_URL,
    ]
    assert "₽" not in caption
    assert "WB" not in caption and "Ozon" not in caption
    assert "erid" not in caption and "Реклама" not in caption


def test_cozy_caption_without_old_price_and_with_bare_promo() -> None:
    caption = build_cozy_caption(
        {
            "old_price": None,
            "price": "1 290 ₽",
            "wb_price": 1650,
            "promo_code": "NOV500",
        },
        CC_URL,
        show_erid=False,
    )
    lines = strip_html_tags(caption).splitlines()
    assert lines == [
        "1290",
        CC_URL,
        "",
        "NOV500",
    ]
    assert "Промокод" not in caption
    assert "<code>NOV500</code>" in caption
    assert "₽" not in caption and "WB" not in caption


def test_cozy_caption_respects_show_erid_true_and_monetization_guard() -> None:
    caption = build_cozy_caption(
        {"price": 990},
        CC_URL,
        erid="ERID42",
        ad_label_template="Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {erid}",
        ad_label_no_erid="Реклама. ООО «Яндекс Маркет», ИНН 9704254424.",
        show_erid=True,
    )
    assert caption.startswith("990\n")
    assert "erid: ERID42" in caption
    post = {
        "original_url": "https://market.yandex.ru/product--x/123",
        "affiliate_url": CC_URL,
        "erid": "ERID42",
        "post_text": caption,
    }
    assert check_monetization(post, require_ad_label=True)[0] is True


def test_attach_partner_link_handles_cozy_placeholder() -> None:
    draft = build_cozy_caption({"price": 500}, "")
    assert "Ссылка появится здесь" in draft
    attached = attach_partner_link(draft, CC_URL)
    assert attached.endswith(CC_URL)
    assert attach_partner_link(attached, CC_URL) == attached
