import html
import re

from aiohttp.test_utils import TestClient, TestServer

from deal_metrics import click_app, mark_published, telegram_post_text
from tests.conftest import make_config, make_post


async def test_click_redirect_keeps_original_partner_url_and_counts_by_format(db):
    deal = {
        **make_post(), "id": 13, "price": "800", "wb_price": "1000", "price_check_status": "verified",
    }
    config = make_config(deal_click_base_url="https://track.example")
    text = telegram_post_text(db, config, deal)
    assert text == telegram_post_text(db, config, deal)
    assert "Дешевле рынка на" in text and "Реклама." in text
    href = html.unescape(re.search(r'href="https://track.example([^"]+)"', text)[1])
    assert "?erid=" in href
    mark_published(db, deal, "telegram")
    async with TestClient(TestServer(click_app(db))) as client:
        for _ in range(2):
            result = await client.get(href + "&url=https://other.example", allow_redirects=False)
            assert result.status == 302
            assert result.headers["Location"] == deal["affiliate_url"]
        assert (await client.get("/deal/AAAAAAAAAAAAAAAAAAAAAAAA", allow_redirects=False)).status == 404
    with db._connect() as conn:
        assert tuple(conn.execute("SELECT destination, format, clicks FROM deal_post_metrics").fetchone()) == (
            "telegram", "market_saving", 2,
        )
