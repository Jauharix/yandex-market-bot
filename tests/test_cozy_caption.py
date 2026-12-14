"""Тесты строго минималистичного caption в стиле COZY SALE и флага SHOW_ERID."""

from __future__ import annotations

from llm import strip_html_tags
from monetization import check_monetization
from postcard import attach_partner_link, build_cozy_caption

CC_URL = "https://market.yandex.ru/cc/COZY123"


def test_cozy_caption_full_with_competitors_and_promo() -> None:
    caption = build_cozy_caption(
        {
            "old_price": 1990,
            "price": 1290,
            "wb_price": 1850,
            "ozon_price": 1790,
            "promo_code": "SREDA10",
        },
        CC_URL,
        erid="TESTERID",
        ad_label_template="Реклама. erid: {erid}",
        show_erid=False,
    )
    lines = strip_html_tags(caption).splitlines()
    assert lines == [
        "1990 > 1290",
        "WB: 1850 · Ozon: 1790",
        "Промокод: SREDA10",
        CC_URL,
    ]
    assert "<code>SREDA10</code>" in caption
    assert "erid" not in caption and "Реклама" not in caption


def test_cozy_caption_without_old_price_and_only_higher_competitors() -> None:
    caption = build_cozy_caption(
        {
            "old_price": None,
            "price": "1 290 ₽",
            "wb_price": 1100,  # ниже ЯМ -> не выводим
            "ozon_price": 1650,  # выше ЯМ -> выводим
            "promo_code": "",
        },
        CC_URL,
        show_erid=False,
    )
    lines = caption.splitlines()
    assert lines == [
        "1290 ₽",
        "Ozon: 1650",
        CC_URL,
    ]


def test_cozy_caption_respects_show_erid_true_and_monetization_guard() -> None:
    caption = build_cozy_caption(
        {"price": 990},
        CC_URL,
        erid="ERID42",
        ad_label_template="Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {erid}",
        ad_label_no_erid="Реклама. ООО «Яндекс Маркет», ИНН 9704254424.",
        show_erid=True,
    )
    assert "990 ₽" in caption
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
