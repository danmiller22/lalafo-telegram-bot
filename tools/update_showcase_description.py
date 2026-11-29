"""Explicit manual update of the user's own public showcase description."""
import asyncio
import json
import os

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from app.payment_plans import WEEK_PRICE

CHAT_ID = -1004389602150
LINE = f'Оплата у нас чисто символическая — {WEEK_PRICE} сом/неделя.'


async def main():
    async with Bot(os.environ['TELEGRAM_BOT_TOKEN']).context() as bot:
        chat = await bot.get_chat(CHAT_ID)
        if chat.id != CHAT_ID or (chat.username and chat.username.lower() != 'rentifykg'):
            raise ValueError('UnexpectedShowcase')
        current = (chat.description or '').strip()
        requested = os.environ.get('SHOWCASE_DESCRIPTION', '').strip()
        base = '\n'.join(line for line in current.splitlines() if not (line.strip().lower().startswith('оплата у нас') and 'символическ' in line.lower()))
        proposed = requested or (base + '\n' + LINE).strip()
        if os.environ.get('APPLY_DESCRIPTION') != 'true':
            print(json.dumps({'current_description': current, 'proposed_description': proposed,
                              'length': len(proposed)}, ensure_ascii=False))
            return
        if not 1 <= len(proposed) <= 255 or 'символическ' not in proposed.lower() or str(WEEK_PRICE) not in proposed:
            raise ValueError('InvalidShowcaseDescription')
        if proposed != current:
            await bot.set_chat_description(CHAT_ID, description=proposed)
        confirmed = await bot.get_chat(CHAT_ID)
        if confirmed.description != proposed:
            raise ValueError('DescriptionNotVerified')
        print(json.dumps({'verified': True, 'description': confirmed.description}, ensure_ascii=False))


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except TelegramRetryAfter as exc:
        print('DESCRIPTION_RETRY_AFTER_SECONDS='+str(exc.retry_after))
        raise SystemExit('TelegramRetryAfter')
    except Exception as exc:
        # Do not expose HTTP URLs containing credentials on a transport failure.
        raise SystemExit(type(exc).__name__)
