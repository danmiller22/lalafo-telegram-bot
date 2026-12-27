import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import select

from app import advertising
from app.config import Settings
from app.models import XPayAttempt
from app.wanted.finik import publish_paid
from app.wanted.notifications import notify_ad_payments
from app.wanted.repository import WantedAdRepository
from app.xpay import XPayClient, reconcile


def jpg():
    handle = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(handle, "JPEG")
    return base64.b64encode(handle.getvalue()).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "seller", "fee"), [
    ("rental", "owner", 100), ("rental", "realtor", 200), ("search", "owner", 50),
])
async def test_advertising_payment_is_server_priced_and_publishes_once(
    repositories, monkeypatch, kind, seller, fee,
):
    _, _, sessions = repositories
    repo = WantedAdRepository(sessions)
    settings = Settings(xpay_client_id="id", xpay_client_secret="secret", xpay_service_uuid="uuid",
                        telegram_webhook_url="https://example.test/telegram/webhook",
                        showcase_card_interval_seconds=0, admin_user_id=789)
    user = SimpleNamespace(id=123, username=None, first_name="Client")
    runtime = SimpleNamespace(workflow_data={"wanted_ads": repo})
    monkeypatch.setattr(advertising, "_context", lambda _: (settings, runtime, user))
    create = AsyncMock(return_value=("Provider-ads", "https://pay.xpay.kg/test"))
    monkeypatch.setattr(XPayClient, "create", create)
    draft = advertising.AdvertisingDraft(init_data="signed", draft_id=uuid4(), kind=kind,
        seller_type=seller, rooms="1", district="Филармония", budget=32000, contact="0555 123 456",
        photos=[jpg()] if kind == "rental" else [])
    with pytest.raises(HTTPException) as blocked:
        await advertising.checkout(draft.model_copy(update={"contact": "0 (703) 108-500"}))
    assert blocked.value.status_code == 400
    create.assert_not_awaited()
    result = await advertising.checkout(draft)
    assert result["amount"] == fee
    assert create.await_args.kwargs["amount"] == fee
    assert (await advertising.resume_checkout(draft))["payment_url"] == result["payment_url"]
    create.assert_awaited_once()
    user.id = 456
    with pytest.raises(HTTPException) as denied:
        await advertising.resume_checkout(draft)
    assert denied.value.status_code == 404
    user.id = 123
    async with sessions() as session:
        attempt = await session.scalar(select(XPayAttempt))
    status = AsyncMock(return_value={
        "pay_status": "COMPLETED", "amount": (fee - 1) * 100,
        "request_amount": fee * 100, "transaction_uuid": "transaction",
    })
    monkeypatch.setattr(XPayClient, "status", status)
    assert (await reconcile(sessions, settings, attempt.token))[0] == "amount_mismatch"
    bot = SimpleNamespace(send_photo=AsyncMock(), send_media_group=AsyncMock(),
                          send_message=AsyncMock(return_value=SimpleNamespace(message_id=100)))
    admin_bot = SimpleNamespace(send_message=AsyncMock())
    await notify_ad_payments(repo, settings, admin_bot)
    admin_bot.send_message.assert_not_awaited()
    await publish_paid(repo, settings, bot, attempt.wanted_ad_id)
    bot.send_message.assert_not_awaited()
    status.return_value["amount"] = fee * 100
    assert (await reconcile(sessions, settings, attempt.token))[0] == "approved"
    await notify_ad_payments(repo, settings, admin_bot, ad_id=attempt.wanted_ad_id)
    assert (await reconcile(sessions, settings, attempt.token))[0] == "already_paid"
    await notify_ad_payments(repo, settings, admin_bot)
    admin_bot.send_message.assert_awaited_once()
    destination, receipt = admin_bot.send_message.await_args.args
    assert destination == settings.admin_user_id
    assert f"Сумма: {fee} сом" in receipt
    assert ("Сдаю квартиру" if kind == "rental" else "Ищу квартиру") in receipt
    await publish_paid(repo, settings, bot, attempt.wanted_ad_id)
    await publish_paid(repo, settings, bot, attempt.wanted_ad_id)
    state = await advertising.placement_status(draft)
    assert state["status"] == "published" and state["message_id"] == 100
    assert "+996555123456" in bot.send_message.await_args_list[0].args[1].replace(" ", "")
    if kind == "rental":
        bot.send_photo.assert_awaited_once()
        bot.send_message.assert_awaited_once()


def test_ad_heading_follows_active_tab():
    import json
    import shutil
    import subprocess
    from app.advertising_ui import html

    if not shutil.which("node"):
        pytest.skip("Node.js required to run the advertising UI")
    subprocess.run(["node", "-e", r"""
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const pages = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
        for (const [mode, page] of Object.entries(pages)) {
            const nodes = {};
            const el = id => nodes[id] ??= {setAttribute() {}, addEventListener() {}};
            el('heading').textContent = page.match(/<h1 id="heading">([^<]*)<\/h1>/)[1];
            const document = {getElementById: el, addEventListener() {}};
            vm.runInNewContext(page.split('<script>')[1].split('</script>')[0], {
                document, window: {}, localStorage: {getItem: () => null},
                crypto: require('node:crypto').webcrypto, clearTimeout
            });
            const first = mode === 'search' ? 'search' : 'rental';
            for (const tab of [first, first === 'search' ? 'rental' : 'search', first]) {
                el(tab).onclick();
                assert.equal(el('heading').textContent, tab === 'search' ? 'Ищу квартиру' : 'Сдаю квартиру');
                assert.equal(el('photo-row').hidden, tab === 'search');
            }
        }
    """], input=json.dumps({k or "default": html(k) for k in ("rental", "search", None)}),
        text=True, check=True)


@pytest.mark.parametrize("mode", ["search", "rental", None])
def test_ad_heading_and_selected_tab_before_javascript(mode):
    from bs4 import BeautifulSoup
    from app.advertising_ui import html

    page = BeautifulSoup(html(mode), "html.parser")
    assert page.h1.text == ("Ищу квартиру" if mode == "search" else "Сдаю квартиру")
    assert [tab["id"] for tab in page.select('button[aria-pressed="true"]')] == [mode or "rental"]
