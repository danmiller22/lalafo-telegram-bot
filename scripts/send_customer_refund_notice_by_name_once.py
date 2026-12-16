import asyncio
import os
import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.database import create_engine_and_session
from app.models import LalafoAutoReplyMeta, SupportTicket, PaymentRequest, PaymentHistory

TARGET = 'budushkin_08'
KEY = 'refund-details-followup:budushkin_08:2026-12-16'
MESSAGE = 'Здравствуйте! Чтобы оформить возврат, нажмите кнопку ниже и отправьте номер телефона или счёта и название банка. Пароль, CVV и коды подтверждения присылать не нужно.'

async def main():
    engine, sessions = create_engine_and_session(os.environ['DATABASE_URL'])
    try:
        async with sessions() as session:
            ids = set()
            for model in (SupportTicket, PaymentRequest, PaymentHistory):
                ids.update(await session.scalars(select(model.telegram_user_id)))
            old = await session.get(LalafoAutoReplyMeta, KEY)
            if old:
                print('already_reserved_or_sent:', old.value)
                return
        async with httpx.AsyncClient(timeout=20) as client:
            matches = []
            for pos in range(0, len(ids), 20):
                batch = sorted(ids)[pos:pos+20]
                results = await asyncio.gather(*(client.post('https://api.telegram.org/bot'+os.environ['TELEGRAM_BOT_TOKEN']+'/getChat', json={'chat_id': uid}) for uid in batch), return_exceptions=True)
                for uid, result in zip(batch, results):
                    if isinstance(result, Exception): continue
                    try: data = result.json()
                    except ValueError: continue
                    chat = data.get('result') or {}
                    if data.get('ok') and (chat.get('username') or '').casefold() == TARGET:
                        matches.append(uid)
                await asyncio.sleep(.3)
            if len(matches) != 1:
                print('unique_target_not_confirmed:', len(matches))
                raise SystemExit(2)
            try:
                async with sessions.begin() as session:
                    session.add(LalafoAutoReplyMeta(key=KEY, value='sending'))
            except IntegrityError:
                print('already_reserved')
                return
            try:
                response = await client.post('https://api.telegram.org/bot'+os.environ['TELEGRAM_BOT_TOKEN']+'/sendMessage', json={'chat_id': matches[0], 'text': MESSAGE, 'reply_markup': {'inline_keyboard': [[{'text': 'Отправить реквизиты', 'callback_data': 'support:operator'}]]}})
                data = response.json()
            except Exception:
                print('delivery_uncertain; do not retry')
                raise SystemExit(3)
            if not data.get('ok'):
                print('telegram_rejected:', data.get('error_code'))
                raise SystemExit(4)
            async with sessions.begin() as session:
                marker = await session.get(LalafoAutoReplyMeta, KEY)
                marker.value = 'sent'
            print('sent_confirmed; message_id:', data['result']['message_id'])
    finally:
        await engine.dispose()

if __name__ == '__main__': asyncio.run(main())
