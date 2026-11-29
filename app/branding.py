"""Customer-facing product identity; Telegram username remains unchanged."""
from app.payment_plans import WEEK_PRICE
BRAND = 'Rentify'
BOT_DESCRIPTION = (
    'Rentify — мы не риелторы и не агентство недвижимости. '
    'Мы даём доступ к контактам отобранных квартир в Бишкеке. '
    'Объявления отбирает ИИ: он может ошибаться. '
    'Риелторы могут выдавать себя за собственников. '
    f'Доступ к контактам на 7 дней — {WEEK_PRICE} сом. '
    'Оплата не гарантирует доступность конкретной квартиры или аренду без комиссии.'
)
BOT_SHORT_DESCRIPTION = ''
