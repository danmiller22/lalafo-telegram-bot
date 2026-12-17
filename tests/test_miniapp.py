from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlencode

from app.telegram.miniapp import mini_app_html, verify_telegram_init_data


def signed_init_data(*, bot_token: str, user_id: int, auth_date: int) -> str:
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAE-test-query",
        "user": json.dumps(
            {
                "id": user_id,
                "first_name": "Айжан",
                "username": "aizhan_test",
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_telegram_init_data_authenticates_user():
    token = "123456:telegram-test-token"
    init_data = signed_init_data(bot_token=token, user_id=778899, auth_date=1_700_000_000)

    user = verify_telegram_init_data(
        init_data,
        bot_token=token,
        now=1_700_000_100,
    )

    assert user is not None
    assert user.id == 778899
    assert user.first_name == "Айжан"
    assert user.username == "aizhan_test"


def test_telegram_init_data_rejects_tampering_and_stale_payload():
    token = "123456:telegram-test-token"
    init_data = signed_init_data(bot_token=token, user_id=778899, auth_date=1_700_000_000)

    assert verify_telegram_init_data(
        init_data.replace("778899", "778898"),
        bot_token=token,
        now=1_700_000_100,
    ) is None
    assert verify_telegram_init_data(
        init_data,
        bot_token=token,
        now=1_700_100_000,
    ) is None


def test_mini_app_page_has_three_contact_tariffs_without_footer_links():
    html = mini_app_html()

    assert "/miniapp/api/session" in html
    assert "/miniapp/api/start" in html
    assert "Выберите тариф" in html
    assert ">Навсегда<" not in html
    assert "На 7 дней · Популярный" in html
    assert ">На 3 дня<" in html
    assert ">299 сом</span>" in html
    assert "Одна оплата открывает номера всех актуальных квартир на 7 дней." not in html
    assert ">499 сом</span>" in html
    assert 'id="pay-now"' in html
    assert ">Оплатить 499 сом</button>" in html
    assert "500 сом" not in html and "699" not in html
    assert ">999 сом</span>" not in html
    assert "Без ограничения срока" not in html
    assert "Доступ навсегда" not in html
    assert "Месячный доступ" not in html
    assert 'id="hero"' not in html
    assert 'id="apartment"' in html
    assert 'id="photos"' in html
    assert 'id="details"' in html
    assert "current.openLink(targetUrl)" in html
    assert '<script id="telegram-sdk" async src="https://telegram.org/js/telegram-web-app.js"></script>' in html
    assert 'query.get("tgWebAppData")' in html
    assert "prepareTelegramContext" in html
    assert "Выберите банк" not in html
    assert "Выберите доступ:" not in html
    assert '>Я оплатил(а)</button>' in html
    assert "Проверить оплату" not in html
    assert 'show("access", waiting && data.status === "awaiting_receipt" && !automaticPayment)' in html
    assert 'Уже оплатил(а), но доступ не открылся' not in html
    assert "Доступ откроется автоматически" in html
    assert "Оплата через Finik" not in html
    assert "Оплатили 499 сом?" not in html
    assert "Я оплатил(а) — открыть номер" not in html
    assert 'id="receipt-file"' not in html
    assert "receipt_data" not in html
    assert "Статус: оплата проверяется" not in html
    assert "Загрузите чек об оплате." not in html
    assert "openTelegramLink" in html
    assert "/miniapp/api/access" in html
    assert "/miniapp/api/consent" not in html
    assert 'id="agreement-check" type="checkbox" checked' in html
    assert '<dialog id="agreement"' in html
    assert "искусственного интеллекта" in html
    assert "Риелторы и другие лица могут выдавать себя за хозяев" in html
    first_screen = html.split('id="tariff-description"', 1)[1].split('id="checkout"', 1)[0]
    assert first_screen.count("<button") == 4
    assert 'id="pay-personal"' not in html
    assert 'Под вас' not in html
    assert '499 сом' in html
    assert ">1499 сом</span>" not in html
    assert 'id="pay-forever"' not in html
    assert 'id="back"' in html
    assert 'const canPay = !approved && !waiting && !apartmentUnavailable' in html
    assert 'id="pay-lifetime"' not in html
    assert "Техподдержка и частые вопросы" in html
    assert 'id="support-faq"' in html
    assert "position: fixed; right: 16px" in html
    assert "border-radius: 50%" in html
    assert 'id="support-operator"' in html
    assert "Открываю Finik" not in html
    assert "Создаём защищённую ссылку" not in html
    assert 'id="terms"' not in html
    assert 'id="accept"' not in html
    assert 'id="availability"' not in html
    assert 'id="support"' not in html
    assert 'id="privacy"' not in html
    assert 'id="share-apartment"' not in html
    assert 'id="refresh"' not in html
    assert '"\n🔐 Депозит: "' not in html
    assert '"\\n🔐 Депозит: "' in html
    assert "Без перехода в личный чат" not in html
    assert "команды /start" not in html


def test_ready_checkout_is_recorded_before_opening_xpay():
    html = mini_app_html(payment_urls={"week": "https://example.com/pay?x=1"})
    assert '"week": "https://example.com/pay?x=1"' in html
    assert html.index("const data = await paymentStart") < html.index("current.openLink(targetUrl)")
    assert "if (paymentStart) await paymentStart" in html
    assert 'button.classList.toggle("loading", true)' in html
    assert 'button.setAttribute("aria-busy", "true")' in html
    assert 'Открываем XPAY' in html
    assert "setInterval" not in html
    assert "attempts < 15 ? 2000 : 5000" in html
    assert "setTimeout(poll, immediate ? 0 : 2000)" in html


def test_checkout_configuration_is_script_safe():
    html = mini_app_html(payment_urls={"week": "https://example.com/</script>"})
    assert "https://example.com/</script>" not in html
    assert "https://example.com/\\u003c/script>" in html


def test_miniapp_checkout_reopening_and_late_status_response():
    if not shutil.which("node"):
        import pytest
        pytest.skip("Node.js is required for the browser script regression checks")
    html = mini_app_html(payment_urls={
        "weekly_7d": "https://example.com/week",
    })
    subprocess.run(
        ["node", str(Path(__file__).with_name("miniapp_ui_regression.cjs"))],
        input=json.dumps(html), text=True, check=True, capture_output=True, timeout=15,
    )


def test_miniapp_checkout_prefetch_and_tariff_switch():
    if not shutil.which("node"):
        import pytest
        pytest.skip("Node.js is required for the browser script regression checks")
    assert "const prefetchCheckout = false;" in mini_app_html()
    subprocess.run(
        ["node", str(Path(__file__).with_name("miniapp_prefetch_regression.cjs"))],
        input=json.dumps(mini_app_html(prefetch_checkout=True)), text=True, check=True, capture_output=True, timeout=15,
    )
