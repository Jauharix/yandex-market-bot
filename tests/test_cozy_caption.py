"""Тесты компактного HTML-caption (@lovec_ym) и флага SHOW_ERID."""

from __future__ import annotations

from llm import strip_html_tags
from monetization import check_monetization
from postcard import attach_partner_link, build_cozy_caption

CC_URL = "https://market.yandex.ru/cc/COZY123"


def test_cozy_caption_formats_price_discount_and_html() -> None:
    caption = build_cozy_caption(
        {
            "old_price": 34692,
            "price": 19576,
            "wb_price": 18500,
            "ozon_price": 17900,
            "promo_code": "",
        },
        CC_URL,
        erid="TESTERID",
        ad_label_template="Реклама. erid: {erid}",
        show_erid=False,
    )
    assert caption.splitlines() == [
        "Цена сейчас: <tg-spoiler>19\u00a0576\u00a0₽ (было 34\u00a0692\u00a0₽, −44%)</tg-spoiler>",
        f'👉 <a href="{CC_URL}">Посмотреть на Яндекс Маркете</a>',
    ]
    assert strip_html_tags(caption).splitlines() == [
        "Цена сейчас: 19\u00a0576\u00a0₽ (было 34\u00a0692\u00a0₽, −44%)",
        "👉 Посмотреть на Яндекс Маркете",
    ]
    assert "WB" not in caption and "Ozon" not in caption
    assert "erid" not in caption and "Реклама" not in caption and "ИНН" not in caption


def test_cozy_caption_without_old_price_or_old_lte_new_and_bare_promo() -> None:
    caption = build_cozy_caption(
        {
            "old_price": None,
            "price": "19 576 ₽",
            "wb_price": 16500,
            "promo_code": "NOV500",
        },
        CC_URL,
        show_erid=False,
    )
    assert caption.splitlines() == [
        "Цена сейчас: <tg-spoiler>19\u00a0576\u00a0₽</tg-spoiler>",
        f'👉 <a href="{CC_URL}">Посмотреть на Яндекс Маркете</a>',
        "",
        "<code>NOV500</code>",
    ]
    assert "Промокод" not in caption
    assert "WB" not in caption

    caption_same = build_cozy_caption({"old_price": 15000, "price": 19576}, CC_URL, show_erid=False)
    assert caption_same.splitlines()[0] == "Цена сейчас: <tg-spoiler>19\u00a0576\u00a0₽</tg-spoiler>"
    assert "<s>" not in caption_same


def test_cozy_caption_omits_ad_footer_even_when_show_erid_true() -> None:
    caption = build_cozy_caption(
        {"price": 990},
        CC_URL,
        erid="ERID42",
        ad_label_template="Реклама. ООО «Яндекс Маркет», ИНН 9704254424. erid: {erid}",
        ad_label_no_erid="Реклама. ООО «Яндекс Маркет», ИНН 9704254424.",
        show_erid=True,
    )
    assert caption.startswith("Цена сейчас: <tg-spoiler>990\u00a0₽</tg-spoiler>\n")
    assert f'👉 <a href="{CC_URL}">Посмотреть на Яндекс Маркете</a>' in caption
    assert "erid" not in caption.lower()
    assert "реклама" not in caption.lower()
    assert "инн" not in caption.lower()
    post = {
        "original_url": "https://market.yandex.ru/product--x/123",
        "affiliate_url": CC_URL,
        "erid": "ERID42",
        "post_text": caption,
    }
    assert check_monetization(post, require_ad_label=False)[0] is True


def test_attach_partner_link_handles_cozy_placeholder() -> None:
    draft = build_cozy_caption({"price": 500}, "")
    assert "Ссылка появится здесь" in draft
    attached = attach_partner_link(draft, CC_URL)
    assert f'👉 <a href="{CC_URL}">Посмотреть на Яндекс Маркете</a>' in attached
    assert attach_partner_link(attached, CC_URL) == attached
