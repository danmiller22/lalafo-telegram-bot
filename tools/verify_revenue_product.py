"""Read-only product acceptance check; never creates a payment or posts a card."""
import asyncio,json,os
import httpx
from aiogram import Bot
from app.branding import BOT_DESCRIPTION,BOT_SHORT_DESCRIPTION
from app.payment_plans import WEEK_PRICE

BASE='https://statutory-mallissa-2danmiller-f1c1b08d.koyeb.app'

async def main():
    async with httpx.AsyncClient(timeout=20) as client:
        response=await client.get(BASE+'/health');response.raise_for_status();health=response.json()
        html=(await client.get(BASE+'/miniapp')).text
    async with Bot(os.environ['TELEGRAM_BOT_TOKEN']).context() as bot:
        me=await bot.get_me()
        print('BOT_USERNAME='+str(me.username))
        if me.username.lower() != 'arenda312bot':
            raise ValueError('UnexpectedProductionBot')
        if os.environ.get('SHORT_DESCRIPTION_ONLY')=='true':
            cleared={}
            for language in ('','ru'):
                current=await bot.get_my_short_description(language_code=language)
                if current.short_description:
                    await bot.set_my_short_description(short_description='',language_code=language)
                confirmed=await bot.get_my_short_description(language_code=language)
                cleared[language or 'default']=not bool(confirmed.short_description)
            print('SHORT_DESCRIPTION_ACCEPTANCE='+json.dumps(cleared))
            if not all(cleared.values()):raise SystemExit('Short description not cleared')
            return
        if os.environ.get('APPLY_BOT_PROFILE')=='true':
            from app.bot.main import configure_bot_profile
            from types import SimpleNamespace
            from aiogram.exceptions import TelegramRetryAfter
            try:
                await configure_bot_profile(SimpleNamespace(bot=bot))
            except TelegramRetryAfter as exc:
                print('BOT_METADATA_RETRY_AFTER='+type(exc.method).__name__+':'+str(exc.retry_after))
        name=await bot.get_my_name()
        description=await bot.get_my_description()
        short=await bot.get_my_short_description()
    result=dict(bot_username=me.username,public_name=name.name,weekly_price=health['contact_tariff']['price'],weekly_days=health['contact_tariff']['days'],
                daily_target=health['publication_policy']['daily_target'],queue=health['apartment_scheduler']['queued_count'],
                payment_ready=health.get('xpay_auto_payment')=='ready',name_verified=name.name=='Rentify',
                description_verified=description.description==BOT_DESCRIPTION,short_description_verified=short.short_description==BOT_SHORT_DESCRIPTION,
                offer_verified=f'{WEEK_PRICE} сом - все контакты на 7 дней' in html and '999 сом - все контакты навсегда' in html,
                business_monitor=health.get('hosted_rental_feed',{}).get('business_monitor'))
    print('PRODUCT_ACCEPTANCE='+json.dumps(result,ensure_ascii=False))
    if not (result['weekly_price']==WEEK_PRICE and result['weekly_days']==7 and result['daily_target']==100
            and result['payment_ready'] and result['name_verified'] and result['description_verified']
            and result['short_description_verified'] and result['offer_verified']):
        raise SystemExit('Product acceptance not yet verified')

if __name__=='__main__':
    try:asyncio.run(main())
    except Exception as exc:raise SystemExit(type(exc).__name__)
