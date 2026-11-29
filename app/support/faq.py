from __future__ import annotations

import re
from dataclasses import dataclass

from app.payment_plans import LIFETIME_PRICE, WEEK_PRICE, WANTED_SEARCH_PRICE


@dataclass(frozen=True, slots=True)
class FAQItem:
    key: str
    button: str
    phrases: tuple[str, ...]
    answer: str


FAQ_ITEMS = (
    FAQItem(
        key="about",
        button="ℹ️ О сервисе",
        phrases=("о сервисе", "что делает сервис", "откуда квартиры"),
        answer=(
            "ℹ️ Rentify собирает объявления из открытых источников и публикует "
            "отобранные ИИ квартиры от собственников и посредников. Мы не риелторы и не агентство недвижимости. ИИ может ошибаться. "
            "Иногда риелторы могут разместить объявление под видом собственника и "
            "попасть в группу. Мы не проверяем личность автора и не отвечаем за "
            "достоверность указанного им статуса."
        ),
    ),
    FAQItem(
        key="payment",
        button="💳 Тарифы и оплата",
        phrases=(
            "недельный доступ",
            "доступ на неделю",
            "сколько стоит доступ",
            "цена доступа",
            "тариф",
            f"{WEEK_PRICE} сом",
            "как оплатить",
            "куда оплатить",
            "ссылка на оплату",
            "я оплатил",
            "оплата",
        ),
        answer=(
            f"💳 Доступ к контактам на 7 дней — {WEEK_PRICE} сом. Бессрочно — {LIFETIME_PRICE} сом.\n\n"
            "Ранее оплаченный бессрочный доступ сохраняется.\n\n"
            "Нажмите «Посмотреть номер», выберите тариф "
            "и оплатите по открывшейся ссылке. Оплата предоставляет доступ к "
            "контактам объявлений, а не гарантию аренды или актуальности квартиры. "
            "После оплаты XPAY подтвердит её автоматически, и карточка с номером "
            "откроется без ручной проверки. Срок доступа зависит от выбранного тарифа: 7 дней или бессрочно."
        ),
    ),
    FAQItem(
        key="review",
        button="❓ Оплатил, но номер не открылся",
        phrases=(
            "оплатил но номера нет",
            "не открылся номер",
            "не пришел доступ",
            "не пришёл доступ",
        ),
        answer=(
            "❓ Вернитесь к экрану оплаты и подождите несколько секунд: XPAY "
            "подтвердит платёж автоматически. Если доступ не открылся, обратитесь "
            "в поддержку. Писать сумму, дату или время оплаты в чат не требуется."
        ),
    ),
    FAQItem(
        key="wanted",
        button="🔎 Как подать заявку?",
        phrases=(
            "подать заявку",
            "заявка на поиск",
            "ищу квартиру",
            "найти квартиру",
            "разместить заявку",
        ),
        answer=(
            "🔎 В главном меню нажмите «Разместить „Ищу квартиру“», заполните "
            f"короткую анкету и оплатите {WANTED_SEARCH_PRICE} сом. После подтверждения заявка будет "
            "опубликована в группе."
        ),
    ),
    FAQItem(
        key="refund",
        button="↩️ Деньги списались дважды",
        phrases=(
            "деньги списались",
            "оплатил дважды",
            "ошибка оплаты",
            "возврат",
            "не пришел доступ",
            "не пришёл доступ",
        ),
        answer=(
            "↩️ Не нажимайте кнопку оплаты повторно. Проверьте историю операций "
            "XPAY: одна подтверждённая заявка соответствует одной оплате. "
            "Данные карты и коды из SMS никому не отправляйте."
        ),
    ),
)

FAQ_BY_KEY = {item.key: item for item in FAQ_ITEMS}


def normalize_question(text: str) -> str:
    normalized = text.casefold().replace("ё", "е")
    normalized = re.sub(r"[^a-zа-я0-9]+", " ", normalized)
    return " ".join(normalized.split())


def faq_for_text(text: str) -> FAQItem | None:
    """Return the most relevant deterministic self-service answer."""
    normalized = normalize_question(text)
    if not normalized:
        return None
    matches: list[tuple[int, FAQItem]] = []
    for item in FAQ_ITEMS:
        for phrase in item.phrases:
            normalized_phrase = normalize_question(phrase)
            if normalized_phrase in normalized:
                matches.append((len(normalized_phrase), item))
    return max(matches, key=lambda pair: pair[0])[1] if matches else None


def fallback_answer(text: str) -> str:
    """Answer unknown questions without creating a human-support ticket."""
    normalized = normalize_question(text)
    if normalized.startswith(("want", "mywanted")):
        return (
            "Все действия доступны кнопками. Закройте помощь и выберите "
            "«Подать заявку на поиск квартиры» или «Мои заявки» в главном меню."
        )
    return (
        "Я отвечаю по тарифам, оплате и заявкам на поиск квартиры. "
        "Выберите подходящий раздел кнопкой ниже."
    )
