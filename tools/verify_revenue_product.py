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
        name=await bot.get_my_name()
        description=await bot.get_my_description()
        short=await bot.get_my_short_description()
    result=dict(weekly_price=health['contact_tariff']['price'],weekly_days=health['contact_tariff']['days'],
                daily_target=health['publication_policy']['daily_target'],queue=health['apartment_scheduler']['queued_count'],
                payment_ready=health.get('xpay_auto_payment')=='ready',name_verified=name.name=='Rentify',
                description_verified=description.description==BOT_DESCRIPTION,short_description_verified=short.short_description==BOT_SHORT_DESCRIPTION,
                offer_verified=f'{WEEK_PRICE} сом — все доступные контакты на 7 дней' in html,
                business_monitor=health.get('hosted_rental_feed',{}).get('business_monitor'))
    print('PRODUCT_ACCEPTANCE='+json.dumps(result,ensure_ascii=False))
    if not (result['weekly_price']==WEEK_PRICE and result['weekly_days']==7 and result['daily_target']==100
            and result['payment_ready'] and result['name_verified'] and result['description_verified']
            and result['short_description_verified'] and result['offer_verified']):
        raise SystemExit('Product acceptance not yet verified')

if __name__=='__main__':
    try:asyncio.run(main())
    except Exception as exc:raise SystemExit(type(exc).__name__)
