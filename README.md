# Lalafo → Telegram: аренда квартир

Автоматически находит подходящие квартиры в Бишкеке, публикует фотографии и короткую карточку в Telegram-группе, а номер телефона открывает оплатившему пользователю после подписанного callback от Finik. Ручная проверка остаётся резервным режимом, когда acquiring API не настроен.

Проект не публикует исходное описание, ссылку Lalafo, автора, тип продавца или телефон. При настроенном Finik acquiring API экран оплаты создаёт персональный checkout, связанный с Telegram ID и заявкой на доступ.

## Как устроено

В публикации допускаются студии, однокомнатные и двухкомнатные квартиры.

План публикаций — до 60 квартир в сутки. Риелторы, агентства и авторы с
неизвестным статусом вместе занимают не более 15% общего потока (до 9 из 60).
Остальные карточки — подтверждённые по данным источника собственники; при нехватке
таких квартир лимит посредников не увеличивается. Неизвестный автор сохраняет
свой статус и не помечается собственником. Lalafo опрашивается через 55 поисковых
маршрутов; действуют также Telegram-источники. Требования к цене, фотографиям,
контактам и проверке дубликатов сохраняются.

Все подтверждённые отправки, включая ручные повторы, учитываются в общем
дневном темпе. Просроченная очередь ускоряется только при отставании от
расписания; будущие 10,5-минутные слоты нельзя расходовать заранее. Health endpoint
показывает причину паузы и время доступности следующего дневного слота.

- Koyeb держит Telegram-бота, Mini App, health endpoint, сборщики и диспетчер очереди публикаций.
- GitHub Actions проверяет тесты и миграции, а каждые 10 минут дополнительно собирает объявления и проверяет очередь. Общие блокировки в PostgreSQL координируют облачные процессы.
- Квартиры собираются из Lalafo и Telegram. План публикаций хранится в базе: до 70 карточек за сутки с 05:00 до 02:00 по Бишкеку, с восстановлением пропущенных публикаций.
- Lalafo читается обычным HTTP через публичные JSON-маршруты `/api/search/v3/feed`, которые использует сама веб-страница; браузер/Playwright не нужен.
- Основная защита от дублей и платежи хранятся в Neon PostgreSQL; `data/posted_ads.json` остаётся резервным state для постоянных окружений.
- Payment bot получает обновления через защищённый Telegram webhook. Бессрочный контактный доступ стоит 399 сом. Подписанный Finik webhook с точной суммой атомарно выдаёт доступ; повторная доставка callback не создаёт второй grant.
- Production полностью облачный; локальный запуск для эксплуатации не требуется.
- Автоответчик Lalafo работает отдельно от платёжного бота. При проверке безопасности Lalafo он останавливается, не нарушая работу Telegram и оплаты.

## 1. Telegram bot и группа

1. Откройте `@BotFather`, создайте бота командой `/newbot` и сохраните token.
2. Добавьте бота в нужную Telegram-группу.
3. Назначьте бота администратором с правами отправлять сообщения, фотографии и удалять собственные сообщения.
4. Напишите боту в личку `/start`, затем `/myid`.
5. Скопируйте число из `Ваш Telegram ID: ...` в `ADMIN_USER_ID`.

Token нельзя добавлять в исходники, README или `posted_ads.json`.

## 2. Neon PostgreSQL

1. Создайте бесплатный проект на [Neon](https://console.neon.tech/).
2. В панели проекта скопируйте pooled connection string PostgreSQL.
3. Сохраните её как `DATABASE_URL`. Поддерживаются оба варианта:
   - `postgresql://user:password@host/database?sslmode=require`
   - `postgres://user:password@host/database?sslmode=require`
4. Примените схему: `alembic upgrade head`.

Для локального smoke test без Neon используйте `DATABASE_URL=sqlite:///data/bot.db`.

## 3. Опциональная среда разработчика

Требуется Python 3.12.

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # Windows: copy .env.example .env
```

Заполните `.env`:

- `TELEGRAM_BOT_TOKEN`
- `ADMIN_USER_ID`
- `CALLBACK_SECRET` — случайная строка не короче 16 символов
- `DATABASE_URL`

`.env` уже добавлен в `.gitignore`.

## 4. Безопасная проверка scraper

Оставьте в `.env`:

```dotenv
DRY_RUN=true
TEST_MODE=true
```

Одна команда безопасного теста:

```bash
python -m scripts.scrape_publish
```

Она покажет количество найденных объявлений, извлечённые поля, маскированный телефон и preview карточки. Telegram, база и state не изменятся.

После проверки можно установить `DRY_RUN=false`. `TEST_MODE=true` ограничивает публикацию одной квартирой. Не выключайте оба флага одновременно при первом live-запуске.

## 5. Запуск payment bot

```bash
alembic upgrade head
python -m app.bot
```

Команды:

- `/start` — начало работы;
- `/myid` — показать numeric Telegram ID;
- `/status` — health check;
- `/admin`, `/pending`, `/stats` — только для `ADMIN_USER_ID`.

### Проверка flow оплаты

1. Нажмите `Получить номер` под квартирой: откроется Mini App.
2. На экране одна кнопка `Оплатить 399 сом` — бессрочный доступ к контактам.
3. Кнопка создаёт персональную ссылку Finik на 399 сом.
4. После оплаты Finik отправляет RSA-подписанный callback. Сервис проверяет
   подпись, свежесть timestamp, `PaymentId` и точную сумму, затем атомарно
   открывает доступ и отправляет контакт пользователю. Checkout URL сразу
   удаляется из базы, а `PaymentId` остаётся в платёжном журнале. Повторный
   callback безопасен.
5. Если acquiring API недоступен, создание новых платёжных ссылок временно недоступно.
   Ранее отправленные платежи остаются в журнале для сверки.
6. Доступ закрепляется за Telegram ID без ограничения срока и действует для других
   и новых доступных карточек. Повторное подтверждение не создаёт второй платёж.

При наличии `FINIK_API_KEY`, `FINIK_ACCOUNT_ID` и приватного ключа персональные
ссылки создаются отдельно для каждой оплаты. Общие статические QR отключены,
поскольку у них нет гарантированного срока действия.
Персональная ссылка получает `endDate` через 5 минут и не хранится после
успеха, отказа или несовпадения суммы.
Ранее оплаченные доступы действуют до окончания своего срока.

Для создания персональных платёжных ссылок задайте секреты `FINIK_API_KEY`, `FINIK_ACCOUNT_ID` и
`FINIK_PRIVATE_KEY_B64`. Endpoint должен быть
`https://api.acquiring.averspay.kg/v1/payment`; callback создаётся автоматически как
`<PUBLIC_BASE_URL>/finik/webhook`. Пока эти секреты не заданы, новые платежи недоступны.

### Заявка «Ищу квартиру»

1. В личном чате с ботом нажмите `🔎 Разместить «Ищу квартиру»` или отправьте `/want`.
2. Укажите комнаты, район, бюджет, срок заселения, жильцов, пожелания и контакт.
3. Проверьте предварительный вид заявки и оплатите публикацию — 100 сом.
4. Нажмите `✅ Проверить оплату`.
5. После подтверждения администратора заявка автоматически публикуется в группе,
   а клиент получает уведомление в личном чате.

## 6. Облачная production-конфигурация

### Semaphore Secret

Создайте Secret, доступный только проекту `lalafo-telegram-bot`:

- `TELEGRAM_BOT_TOKEN`
- `DATABASE_URL`
- `CALLBACK_SECRET`
- `ADMIN_USER_ID`
- `TELEGRAM_GROUP_ID`

Secret называется `lalafo-production`. Scheduled Task запускает только `.semaphore/production.yml`; обычные push запускают безопасный `.semaphore/semaphore.yml` с `DRY_RUN=true`.

В production pipeline используются:

- `DRY_RUN=false`
- `TEST_MODE=true` для первого контролируемого запуска, затем `false`.

### Koyeb service

Koyeb запускает `uvicorn app.web:app` и получает те же Telegram/Neon secrets, а также:

- `RUN_BOT=true`
- `TELEGRAM_WEBHOOK_URL=https://statutory-mallissa-2danmiller-f1c1b08d.koyeb.app/telegram/webhook`;
- `TELEGRAM_WEBHOOK_SECRET` — отдельная URL-safe строка не короче 32 символов;
- `RUN_TRIGGER_SECRET` — случайная строка не короче 32 символов;
- `DRY_RUN=true` — HTTP-service сам не публикует объявления.
- `LALAFO_AUTO_REPLY_ENABLED=true`;
- `LALAFO_AUTO_REPLY_WEB_ENABLED=true` — запускает автоответчик только в
  единственном Koyeb web-процессе;
- `LALAFO_LOGIN` и `LALAFO_PASSWORD` — только в защищённых secrets Koyeb;
- `LALAFO_AUTO_REPLY_POLL_SECONDS=10`. Значение меньше десяти секунд
  принудительно повышается до 10 секунд; используется фиксированный шаблон с
  Telegram-каналом, очередь ограничена пятью ответами за проход и ста ответами
  за сутки, а одному диалогу бот отвечает не чаще одного раза в 24 часа.
  Авторизованный вход никогда не переключается на случайные публичные прокси.

Единственный авторизованный Lalafo-сеанс работает внутри Koyeb. Старый
Semaphore-запуск больше не входит в аккаунт и не отправляет сообщения: он
только проверяет `/health`. Это исключает параллельные входы с разных облачных
IP и конфликтующие автоответы.

При старте Koyeb платёжный Telegram-бот становится готов принимать клиентские webhook сразу, а сетевое обновление webhook и меню команд завершается в фоне с автоматическими повторами. Telegram повторяет доставку при временной недоступности сервиса. `GET /health` отражает прежде всего готовность payment bot: временный сбой автоответчика Lalafo или планировщика квартир больше не перезапускает оплату и выдачу доступов. Scraper в Semaphore вызывает health endpoint после каждого успешного цикла.

Для бесплатного Koyeb включён лёгкий внутренний keepalive: раз в 15 минут сервис
обращается к собственному публичному `/health`, а GitHub Actions остаётся независимым
резервным ping. Отдельный watchdog каждые 30 секунд проверяет Telegram setup,
планировщик квартир, Lalafo auto-reply и keepalive. Если одна задача завершилась,
перезапускается только она; платёжный runtime и остальные процессы не затрагиваются.
Состояние обоих механизмов доступно в `/health` как `free_cloud_keepalive` и
`background_watchdog`.

## 7. Активация публикации

1. Выполните Semaphore workflow с `DRY_RUN=true` и убедитесь, что Lalafo отвечает `200`, телефон замаскирован, а Telegram/БД не меняются.
2. Добавьте production secrets в Semaphore и Koyeb.
3. Запустите Koyeb с `RUN_BOT=true` и проверьте `/health`: `{"status":"ok","bot":"running"}`.
4. Для первой публикации оставьте `TEST_MODE=true`, установите `DRY_RUN=false` только в Semaphore и запустите Task вручную.
5. Проверьте одну карточку и полный flow оплаты. После этого установите `TEST_MODE=false`.
6. Активный Scheduled Task выполняется каждые 2 часа.

## 8. Тесты

```bash
pytest -q
```

Покрываются депозит, нормализация телефона, фильтры, deduplication, callback signatures, pending/approve/reject, повторная проверка, admin-only approval и доступ к номеру.

## Troubleshooting

- **Lalafo 403/429:** scraper не обходит защиту, ждёт с backoff и завершает run с понятным логом. State не очищается.
- **Облачный runner получает 403:** не используйте proxy/CAPTCHA bypass; смените легитимный runner. Проверенный для этого проекта runner — Semaphore Cloud.
- **Не приходит admin card:** проверьте `ADMIN_USER_ID`; username недостаточен для Bot API.
- **Telegram не скачал фото:** scraper повторит album с основной фотографией; объявление без доступного фото не публикуется.
- **Бот отвечает `Квартира больше недоступна`:** запись отсутствует, выключена или не содержит телефона.
- **Neon connection error:** используйте pooled URL и обязательный TLS-параметр провайдера.
- **Duplicate message после сбоя push:** PostgreSQL дополнительно блокирует повторную публикацию по Lalafo ID/fingerprint.
- **State conflict:** workflow сериализован через concurrency и делает `git pull --rebase` перед push.

## Повторы квартир текущего Lalafo-аккаунта

Workflow `managed-requested-repeats.yml` проверяет очередь каждые 5 минут.
Одноразовое подключение проверенных оригинальных карточек: workflow_dispatch,
`manifest=tools/managed_requested_repeats_20261016.json`, `confirm_enrollment=true`.
Повтор того же подключения не продлевает кампанию. Кампания действует 24 часа:
до трёх отправок, минимум шесть часов между ними, внутри общего лимита 70.
Перед каждой отправкой проверяются публичный статус, владелец и текущие условия
соответствующего объявления. Если проверка недоступна, публикация откладывается.
Оригинальный проверенный контакт сохраняется; при скрытом телефоне используется
кнопка связи через Lalafo. Регистрация в БД помечена как управляемая отдельно,
чтобы старый веб-процесс не обновил карточку из другого источника.

Лёгкий издатель очереди резервирует ближайший слот и отправляет карточку без ожидания
длительного сбора источников. Он публикует также обычные новые варианты, даже если
нет запрошенного повтора. Отставание восполняется с интервалом не меньше пяти минут.
Если свежие варианты есть, между запрошенными повторами выходят минимум две обычные
карточки. При нехватке свежего запаса очередь использует доступный запрошенный повтор.

### Бессрочный тариф 399 сом и ранее оплаченные доступы

Для новых покупок доступен только бессрочный доступ к контактам: **399 сом навсегда**.
Номера открываются после оплаты. Старые тарифы 999 сом, месячные и индивидуальные
подписки отключены в меню бота, Mini App и API создания платежей. Ранее оплаченные
бессрочные доступы продолжают работать без ограничения срока; их записи и
платёжный журнал сохраняются. Существующие срочные доступы действуют до окончания. Технический ID `week`
сохранён для совместимости checkout и подписанных кнопок; новые выдачи по нему
сохраняются в платёжном журнале без даты окончания.

При настроенном Finik acquiring API бот и Mini App создают персональный checkout,
связанный с Telegram ID и заявкой. Подписанный webhook с точной суммой 399 сом
атомарно выдаёт бессрочный доступ и отправляет контакт. Повторный callback не
продлевает срок и не создаёт второй grant. Чек и ручное подтверждение в этом
режиме не требуются.

Старые общие QR-ссылки отключены. Персональные ссылки действуют пять минут.
Ранее созданные счета на 499 сом сохраняют исходную сумму для подтверждения.


### Hosted rental feed

Koyeb owns both recurring rental processes. The ordinary dispatcher publishes
100 Lalafo apartments per Bishkek publication day, 05:00–02:00, with a nominal
12.6-minute interval. The source worker wakes every minute, reserves its next
collection in PostgreSQL, and refills toward 40 queued cards (minimum reserve:
20). It uses first-party JSON search snapshots when sufficient and at most three
concurrent bounded detail reads otherwise. Transport/server errors have bounded
retries; 403/429 are terminal for that cycle. The existing network-route preflight verifies search and detail access before
a cycle; its result is shared for ten minutes. Verified routes rotate only on
transport failures; an access restriction stops the cycle.

`app/profile_originals.py` scans `RENTAL_ORIGINALS_PROFILE_ID` (currently 18041923, resolved from the
user-provided active ad 116823000) every two hours. This is independent of the
legacy showcase/auto-reply profile.
It uses the public active-profile API and verifies every result's user ID.
Existing `DailyFeaturedPublication` mappings are reused. New matches require at
least two identical image filenames, matching room/location information and a
price difference no greater than 10%; area must agree when present in both ads.
Only one unambiguous candidate can become a saved original. Unmatched ads are
skipped. A profile with no active advertisements produces a successful empty
scan, not invented publications.

Ordinary stock has a 72-hour duplicate cooldown; verified profile originals are
an explicit two-hour exception and have their own durable pre-send reservation.
They use the same publisher, exclusions and eligibility rules as ordinary stock.
Their acknowledged receipts are recorded separately from the ordinary 100-card
budget. Unacknowledged sends remain uncertain across restarts. Existing channel
posts and persistent publication history are preserved.

`rental_feed_state` stores collection leases, daily district/room medians and
original-send reservations. Medians use deduplicated, eligible Lalafo inventory
observed over 30 days, require five observations per district/room, and refresh
once per Bishkek date. This is an observed-catalog reference, not a claim to cover
the entire rental market. Prices up to 1.1 times that reference win priority;
all existing hard price/room/contact filters still apply.

`/health` exposes the ordinary publication counters plus `hosted_rental_feed`
(`primary_feed`, `profile_originals`, `district_medians`). The scheduler watches
and restarts both child workers. Former recurring Actions publishers/refillers
are manual-only recovery tools; no external runner is required for these flows.


Reuploaded profile photos are compared by cached, independent difference and
average image hashes plus color agreement; two distinct frames must agree.
Room, normalized district, price (within 10%) and available area must also agree.
The candidate is re-read from Lalafo and must be active with a real public
contact before publication. Hashing is restricted to HTTPS Lalafo image hosts,
with bounded download size/concurrency, and caches signatures rather than images
or image URLs. Ambiguous matches and previously uncertain sends remain blocked.
The profile worker has a 15-minute collection budget and persists verified match
evidence. Its receipts and apartment metadata commit together and retain any
preceding ordinary delivery, so two-hour repeats cannot erase the daily count.

When reserve is below 20, the hosted source returns after two minutes and
advances a persisted page cursor through up to 30 pages per configured route.
The ordinary clock is independent of special original repeats, and catch-up
never reduces the minimum publication gap below ten minutes.

Актуальный недельный тариф, аналитика первого источника и журнал доставки: [операционная памятка Rentify](docs/revenue-operations.md).
