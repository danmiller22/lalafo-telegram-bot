"""Explicit manual update of the user's own public showcase description."""
import asyncio
import json
import os

from aiogram import Bot

CHAT_ID = -1004389602150
LINE = 'Оплата у нас чисто символическая — 399 сом за 7 дней доступа к контактам.'


async def main():
    async with Bot(os.environ['TELEGRAM_BOT_TOKEN']).context() as bot:
        chat = await bot.get_chat(CHAT_ID)
        if chat.id != CHAT_ID or (chat.username and chat.username.lower() != 'rentifykg'):
            raise ValueError('UnexpectedShowcase')
        current = chat.description or ''
        requested = os.environ.get('SHOWCASE_DESCRIPTION', '').strip()
        proposed = requested or (current if LINE in current else (current + '\n\n' + LINE).strip())
        if os.environ.get('APPLY_DESCRIPTION') != 'true':
            print(json.dumps({'current_description': current, 'proposed_description': proposed,
                              'length': len(proposed)}, ensure_ascii=False))
            return
        if not 1 <= len(proposed) <= 255 or 'символическ' not in proposed.lower() or '399' not in proposed:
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
    except Exception as exc:
        # Do not expose HTTP URLs containing credentials on a transport failure.
        raise SystemExit(type(exc).__name__)
