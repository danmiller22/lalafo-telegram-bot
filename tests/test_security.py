import re

from app.security import TokenSigner
from app.telegram.keyboards import (
    apartment_keyboard,
    payment_keyboard,
    private_contact_keyboard,
    private_payment_keyboard,
    reveal_keyboard,
    status_keyboard,
)


def test_signed_callback_and_tampering():
    signer = TokenSigner("a-very-long-test-secret")
    token = signer.sign_id("contact", 152)
    assert signer.verify_id("contact", token) == 152
    assert signer.verify_id("contact", token + "x") is None
    assert signer.verify_id("paid", token) is None


def test_callback_data_is_short_and_contains_no_phone():
    signer = TokenSigner("a-very-long-test-secret")
    support_url = "https://t.me/support_test"
    group = apartment_keyboard(
        123456789,
        signer=signer,
        bot_username="arenda312bot",
        support_url=support_url,
    )
    payment = payment_keyboard(
        123456789,
        signer=signer,
        payment_url="https://qr.finik.kg/payment",
        support_url=support_url,
    )
    status = status_keyboard(
        123456789,
        signer=signer,
        payment_url="https://qr.finik.kg/payment",
        support_url=support_url,
    )
    reveal = reveal_keyboard(123456789, signer=signer, support_url=support_url)
    private_payment = private_payment_keyboard(
        123456789,
        signer=signer,
        payment_url="https://qr.finik.kg/payment",
        support_url=support_url,
    )
    private_contact = private_contact_keyboard(support_url=support_url)
    for callback in (
        payment.inline_keyboard[1][0].callback_data,
        status.inline_keyboard[1][0].callback_data,
        reveal.inline_keyboard[0][0].callback_data,
        private_payment.inline_keyboard[0][0].callback_data,
    ):
        assert len(callback.encode()) <= 64
        assert "+996" not in callback

    private_url = group.inline_keyboard[0][0].url
    assert private_url.startswith("https://t.me/arenda312bot/access?startapp=")
    payload = private_url.split("?startapp=", 1)[1]
    assert re.fullmatch(r"[A-Za-z0-9_-]+", payload)
    assert len(payload) <= 64
    assert "." not in payload
    assert signer.verify_start_id("miniapp-apartment", payload) == 123456789
    assert group.inline_keyboard[0][0].text == "Получить номер"
    assert len(group.inline_keyboard) == 3
    assert group.inline_keyboard[1][0].url == "https://t.me/arenda312bot/access?startapp=rentify_ad_rental"
    assert group.inline_keyboard[2][0].text == "О нас"
    assert group.inline_keyboard[2][0].url == "https://t.me/arenda312bot?start=about"
    assert all("start=search" not in (b.url or "") for row in group.inline_keyboard for b in row)
    assert all(
        button.text != "🔄 Проверить актуальность"
        for row in group.inline_keyboard
        for button in row
    )
    assert all(
        "Политика" not in button.text
        for row in group.inline_keyboard
        for button in row
    )
    assert payment.inline_keyboard[0][0].url == "https://qr.finik.kg/payment"
    for keyboard in (
        group,
        payment,
        status,
        reveal,
        private_contact,
    ):
        assert any(
            button.text == ("О нас" if keyboard is group else "🛟 Техподдержка")
            for row in keyboard.inline_keyboard
            for button in row
        )
        assert any(
            button.url == ("https://t.me/arenda312bot?start=about" if keyboard is group else support_url)
            for row in keyboard.inline_keyboard
            for button in row
        )

    assert [row[0].text for row in private_payment.inline_keyboard] == [
        "Доступ на 7 дней — 499 сом",
        "Бессрочный доступ — 999 сом",
        "🔒 Политика конфиденциальности",
    ]
    assert private_payment.inline_keyboard[2][0].url.endswith("?start=privacy")
    assert all(
        button.text != "🛟 Техподдержка"
        for row in private_payment.inline_keyboard
        for button in row
    )
    assert len(private_contact.inline_keyboard) == 1


def test_payment_and_status_keyboards_keep_recovery_actions():
    signer = TokenSigner("a-very-long-test-secret")
    payment = payment_keyboard(
        7,
        signer=signer,
        payment_url="https://pay.example/7",
        support_url="https://t.me/support_test",
    )
    status = status_keyboard(
        7,
        signer=signer,
        payment_url="https://pay.example/7",
        support_url="https://t.me/support_test",
    )
    assert [row[0].text for row in payment.inline_keyboard] == [
        "💳 Оплатить 499 сом",
        "Получить номер",
        "🛟 Техподдержка",
    ]
    assert [row[0].text for row in status.inline_keyboard] == [
        "💳 Оплатить 499 сом",
        "Получить номер",
        "🛟 Техподдержка",
    ]


def test_multi_value_signature_rejects_tampering():
    signer = TokenSigner("a-very-long-test-secret")
    token = signer.sign_values("finik-redirect", 1, 2, 3)
    assert signer.verify_values("finik-redirect", token, count=3) == (1, 2, 3)
    assert signer.verify_values("finik-redirect", token + "x", count=3) is None


def test_start_signature_is_telegram_safe_and_rejects_tampering():
    signer = TokenSigner("a-very-long-test-secret")
    token = signer.sign_start_id("payment-link", 152)

    assert re.fullmatch(r"[A-Za-z0-9_-]+", token)
    assert signer.verify_start_id("payment-link", token) == 152
    assert signer.verify_start_id("payment-link", token + "x") is None
    assert signer.verify_start_id("other-purpose", token) is None


def test_public_callback_id_can_be_read_across_worker_secrets():
    worker = TokenSigner("worker-secret-long-enough")
    bot = TokenSigner("bot-secret-long-enough-value")
    token = worker.sign_id("availability", 152)

    assert bot.verify_id("availability", token) is None
    assert bot.decode_public_id(token) == 152
