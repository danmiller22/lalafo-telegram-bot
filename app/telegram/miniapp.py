from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from html import escape
from urllib.parse import parse_qsl

from app.payment_plans import LIFETIME_PRICE, WEEK_PRICE, SINGLE_PRICE
from app.terms import TERMS_TEXT
from app.support.faq import FAQ_ITEMS
from app.telegram.ad_links import AD_START_PARAMS


@dataclass(frozen=True, slots=True)
class TelegramMiniAppUser:
    id: int
    first_name: str
    username: str | None = None


def verify_telegram_init_data(
    init_data: str,
    *,
    bot_token: str,
    max_age_seconds: int = 86_400,
    now: int | None = None,
) -> TelegramMiniAppUser | None:
    """Validate Telegram Mini App initData and return its authenticated user."""
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            return None
        supplied_hash = fields.pop("hash")
        auth_date = int(fields["auth_date"])
        current_time = int(time.time()) if now is None else now
        if auth_date > current_time + 30 or current_time - auth_date > max_age_seconds:
            return None
        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(fields.items())
        )
        secret_key = hmac.new(
            b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
        ).digest()
        expected_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(supplied_hash, expected_hash):
            return None
        raw_user = json.loads(fields["user"])
        if not isinstance(raw_user, dict):
            return None
        user_id = raw_user["id"]
        if type(user_id) is not int or user_id <= 0:
            return None
        first_name = str(raw_user.get("first_name") or "Пользователь")[:255]
        username_value = raw_user.get("username")
        username = str(username_value)[:64] if username_value else None
        return TelegramMiniAppUser(user_id, first_name, username)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def mini_app_html(*, title: str = "Получить доступ", payment_urls: dict[str, str] | None = None, prefetch_checkout: bool = False, support_url: str = "https://t.me/arenda312bot?start=support") -> str:
    safe_title = escape(title)
    safe_terms = escape(TERMS_TEXT)
    safe_support_url = escape(support_url, quote=True)
    faq_html = "".join(f"<details><summary>{escape(item.button)}</summary><p>{escape(item.answer)}</p></details>" for item in FAQ_ITEMS)
    # Script-safe JSON: configured public checkout URLs are not credentials.
    checkout_json = json.dumps(payment_urls or {}, ensure_ascii=True).replace("<", "\\u003c")
    prefetch_json = "true" if prefetch_checkout else "false"
    ad_routes = json.dumps({**{param: f"/advertise/{kind}" for kind, param in AD_START_PARAMS.items()}, "catalog": "/catalog"})
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>{safe_title}</title>
  <script id="ad-entry">
    (() => {{
      const query = new URLSearchParams(location.search);
      const fragment = new URLSearchParams(location.hash.slice(1));
      const param = query.get("tgWebAppStartParam") || fragment.get("tgWebAppStartParam") ||
        new URLSearchParams(query.get("tgWebAppData") || fragment.get("tgWebAppData")).get("start_param");
      const routes = {ad_routes};
      if (Object.prototype.hasOwnProperty.call(routes, param)) {{
        document.documentElement.hidden = true;
        location.replace(routes[param] + location.search + location.hash);
      }}
    }})();
  </script>
  <script id="telegram-sdk" async src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {{ color-scheme: light; font-family: "SF Pro Text", -apple-system, BlinkMacSystemFont, system-ui, "Segoe UI", sans-serif; -webkit-font-smoothing: antialiased; font-optical-sizing: auto; --accent: #2455ce; --muted: #737579; --surface: #fff; }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; background: #f4f6fb; color: #17243e; }}
    main {{ position: relative; max-width: 480px; margin: 0 auto; padding: calc(24px + env(safe-area-inset-top)) 18px calc(22px + env(safe-area-inset-bottom)); }}
    .back-button {{ position: absolute; top: calc(16px + env(safe-area-inset-top)); left: 18px; width: auto; min-height: 44px; padding: 3px 0; border-radius: 6px; background: transparent; color: var(--accent); font-size: 14px; font-weight: 500; }}
    .brand {{ text-align: center; font-size: 18px; font-weight: 800; color: #263a62; margin: 0 0 18px; }}
    h1 {{ text-align: center; font-size: 32px; line-height: 1.15; letter-spacing: -.8px; margin: 0 0 10px; }}
    h1, .brand, .plan-heading, .plan-price, #pay-now {{ font-family: "SF Pro Display", -apple-system, BlinkMacSystemFont, system-ui, sans-serif; }}
    .intro {{ text-align: center; font-size: 16px; color: #4f5d75; line-height: 1.45; margin: 0 auto 28px; max-width: 350px; }}
    .listing-preview {{ margin: 0 0 14px; padding: 10px 12px; border-radius: 10px; background: #edf2fc; color: #263a62; text-align: center; font-size: 14px; }}
    .checkout {{ border: 1px solid #ddd; border-radius: 14px; padding: 18px; margin: 18px 0; }}
    button, .button {{ display: block; width: 100%; min-height: 50px; border: 0; border-radius: 16px; padding: 14px; font: inherit; font-size: 19px; font-weight: 700; text-align: center; text-decoration: none; cursor: pointer; touch-action: manipulation; }}
    .primary {{ background: var(--accent); color: #fff; }}
    .secondary {{ background: transparent; color: var(--accent); border: 1px solid #b8c5dd; }}
    button:disabled {{ cursor: default; opacity: .55; }}
    button.loading:disabled {{ opacity: 1; }}
    button.loading::after {{ content: ""; display: inline-block; width: 20px; height: 20px; border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%; vertical-align: middle; animation: payment-spin .7s linear infinite; }}
    @keyframes payment-spin {{ to {{ transform: rotate(360deg); }} }}
    @media (prefers-reduced-motion: reduce) {{ button.loading::after {{ animation: none; }} }}
    button:focus-visible, a:focus-visible {{ outline: 3px solid #2455ce; outline-offset: 3px; }}
    .status {{ padding: 12px 14px; margin: 0 0 14px; border-radius: 12px; background: #edf2fc; font-size: 15px; line-height: 1.4; }}
    .phone {{ display: block; background: var(--accent); color: #fff; border-radius: 12px; padding: 16px; font-size: 22px; font-weight: 800; text-align: center; text-decoration: none; word-break: break-word; margin-top: 16px; }}
    .photos {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-bottom: 16px; }}
    .photos img {{ width: 100%; height: 140px; object-fit: cover; border-radius: 12px; }}
    .details {{ white-space: pre-line; font-size: 16px; line-height: 1.6; }}
    .tariff-button {{ display: grid; grid-template-columns: 22px minmax(0, 1fr) auto; align-items: center; gap: 12px; text-align: left; padding: 16px 12px; border: 1px solid #c6cedd; border-radius: 16px; background: #fff; color: #17243e; margin: 0 0 10px; min-height: 68px; }}
    .tariff-button[aria-pressed="true"] {{ border-color: var(--accent); box-shadow: inset 0 0 0 1px var(--accent); background: #eaf0ff; }}
    .plan-marker {{ width: 20px; height: 20px; border: 1px solid #697890; border-radius: 50%; }}
    .tariff-button[aria-pressed="true"] .plan-marker {{ border: 6px solid var(--accent); background: white; }}
    .plan-heading {{ font-size: 16px; line-height: 1.25; }}
    .plan-price {{ font-size: 20px; font-weight: 800; white-space: nowrap; font-variant-numeric: tabular-nums; }}
    #pay-now {{ margin-top: 16px; min-height: 54px; font-size: 19px; box-shadow: 0 4px 12px #2455ce26; }}
    #pay-now:active:not(:disabled) {{ background: #1f46a7; }}
    .agreement-caption {{ text-align: center; font-size: 13px; font-weight: 400; color: #54627a; line-height: 1.5; margin: 14px 10px 0; }}
    .agreement-caption input {{ width: 18px; height: 18px; margin: 0 6px 0 0; vertical-align: middle; accent-color: var(--accent); }}
    .terms-link {{ color: var(--accent); text-underline-offset: 2px; }}
    .agreement-dialog {{ width: min(92vw, 460px); max-height: 82vh; border: 1px solid #879b9260; border-radius: 16px; padding: 20px; background: var(--tg-theme-bg-color, #fff); color: var(--tg-theme-text-color, #172b24); }}
    .agreement-text {{ white-space: pre-wrap; font-size: 15px; line-height: 1.5; margin-top: 16px; }}
    .access-benefits {{ margin: 14px 0; padding-left: 4px; color: #465672; text-align: left; font-size: 14px; line-height: 1.5; }}
    .access-benefits p {{ margin: 6px 0; }}
    .support-faq {{ position: fixed; right: 16px; bottom: max(16px, env(safe-area-inset-bottom)); z-index: 9999; margin: 0; text-align: left; }}
    .support-faq > summary {{ display: grid; place-items: center; width: 52px; height: 52px; border-radius: 50%; background: #2168d7; color: white; font-size: 24px; cursor: pointer; list-style: none; box-shadow: 0 4px 16px #0004; }}
    .support-faq > summary::-webkit-details-marker {{ display: none; }}
    .support-panel {{ position: absolute; bottom: 64px; right: 0; width: min(340px, calc(100vw - 32px)); max-height: min(65vh, 500px); overflow-y: auto; box-sizing: border-box; padding: 16px; border-radius: 16px; background: var(--tg-theme-bg-color, #fff); color: var(--tg-theme-text-color, #172b24); box-shadow: 0 4px 24px #0004; }}
    .support-panel h2 {{ font-size: 17px; margin: 0 0 10px; }}
    .support-panel summary {{ cursor: pointer; padding: 9px 0; font-weight: 600; }}
    .support-panel p {{ white-space: pre-wrap; line-height: 1.45; }}
    #support-operator, #support-operator:visited {{ display: inline-block; padding: 10px 14px; border-radius: 10px; background: #153735; color: #fff; text-decoration: none; }}
    .hidden {{ display: none !important; }}
  </style>
</head>
<body>
<main id="lifetime-checkout">
  <button id="back" class="back-button" aria-label="Назад">← Назад</button>
  <div class="brand">Rentify</div>
  <h1 id="title">Контакты квартир</h1>
  <p id="intro" class="intro">Выберите тариф</p>
  <div id="status" class="status hidden" role="status" aria-live="polite"></div>
  <button id="retry-session" class="secondary hidden">Повторить загрузку оплаты</button>
  <a id="other-apartments" class="button secondary hidden" href="https://t.me/rentifykg">Смотреть актуальные квартиры</a>
  <p id="listing-preview" class="listing-preview hidden"></p>
  <div id="tariff-description">
    <button id="pay-single" class="tariff-button" aria-pressed="false"{'' if payment_urls else ' disabled'}>
      <span class="plan-marker" aria-hidden="true"></span>
      <span class="plan-heading">Один номер</span>
      <span class="plan-price">{SINGLE_PRICE} сом</span>
    </button>
    <button id="pay-weekly" class="tariff-button" aria-pressed="true"{'' if payment_urls else ' disabled'}>
      <span class="plan-marker" aria-hidden="true"></span>
      <span class="plan-heading">На 7 дней · Популярный</span>
      <span class="plan-price">{WEEK_PRICE} сом</span>
    </button>
  </div>
  <section id="access-benefits" class="access-benefits" aria-label="Условия доступа">
    <p>{SINGLE_PRICE} сом - номер выбранной квартиры</p>
    <p>{WEEK_PRICE} сом - все контакты на 7 дней</p>
  </section>
  <details id="support-faq" class="support-faq"><summary aria-label="Техподдержка">🛟</summary>
    <div class="support-panel"><h2>Техподдержка и частые вопросы</h2>
      {faq_html}
      <a id="support-operator" href="{safe_support_url}" target="_blank" rel="noopener">Написать оператору</a>
    </div>
  </details>
  <button id="resume-payment" class="secondary hidden" style="margin-top:14px">Вернуться к оплате</button>
  <button id="pay-now" class="primary"{'' if payment_urls else ' disabled'}>Оплатить {WEEK_PRICE} сом</button>
  <p id="agreement-caption" class="agreement-caption"><input id="agreement-check" type="checkbox" checked aria-label="Согласие с пользовательским договором"> Оплачивая доступ, вы соглашаетесь с <a id="terms-link" class="terms-link" href="#agreement">пользовательским договором</a>.</p>
  <section id="checkout" class="checkout hidden">
    <button id="access" class="primary hidden">Я оплатил(а)</button>
    <button id="reopen-payment" class="secondary hidden" style="margin-top:10px">Открыть оплату ещё раз</button>
  </section>
  <div id="apartment" class="hidden">
    <div id="photos" class="photos"></div>
    <div id="details" class="details"></div>
  </div>
  <a id="phone" class="phone hidden"></a>
  <a id="personal-setup" class="button primary hidden">Настроить подбор в боте</a>
  <dialog id="agreement" class="agreement-dialog" aria-label="Пользовательский договор">
    <button id="close-agreement" class="secondary">Закрыть</button>
    <div class="agreement-text">{safe_terms}</div>
  </dialog>
</main>
<script>
(() => {{
  if (document.documentElement?.hidden) return;
  const query = new URLSearchParams(location.search);
  const hash = new URLSearchParams(location.hash.replace(/^#/, ""));
  const el = id => document.getElementById(id);
  let initData = query.get("tgWebAppData") || hash.get("tgWebAppData") || "";
  let startParam = query.get("tgWebAppStartParam") || hash.get("tgWebAppStartParam") || "";
  let paymentOpening = false;
  let paymentPoll = null;
  let paymentStart = null;
  let accessApproved = false;
  let apartmentUnavailable = false;
  let sessionReady = false;
  let sessionLoading = false;
  const offeredPlans = ["single_contact", "weekly_7d"];
  let selectedPlan = "weekly_7d";
  let lastSession = null;
  let tariffsView = false;
  let navigationVersion = 0;
  let paymentExpected = false;
  let automaticPayment = false;
  let pollingVersion = 0;
  let initializedWebApp = null;
  const paymentUrls = {checkout_json};
  const prefetchCheckout = {prefetch_json};
  const preparedUntil = {{week: Infinity}};
  const checkoutPreparation = {{}};
  const refreshCheckoutTimer = {{}};

  function prepareCheckout(plan = "weekly_7d", silent = false) {{
    if (!offeredPlans.includes(plan)) return;
    if (accessApproved || checkoutPreparation[plan]) return checkoutPreparation[plan];
    if (paymentUrls[plan] && preparedUntil[plan] > Date.now()) return Promise.resolve();
    // Buttons stay enabled: a click while the checkout is still being created
    // joins this request (see startPayment) instead of starting a second one.
    checkoutPreparation[plan] = api("/miniapp/api/prepare", {{plan}}).then(data => {{
      if (!data.payment_url) {{ if (data.status) render(data); return; }}
      paymentUrls[plan] = data.payment_url;
      preparedUntil[plan] = data.expires_at_ms;
      if (refreshCheckoutTimer[plan]) clearTimeout(refreshCheckoutTimer[plan]);
      refreshCheckoutTimer[plan] = setTimeout(() => {{
        paymentUrls[plan] = "";
      }}, Math.max(1000, preparedUntil[plan] - Date.now()));
    }}).catch(error => {{
      // A failed warm-up is not fatal: the click creates the checkout itself.
      if (!silent) {{ track("checkout_error"); message(error.message); }}
    }}).finally(() => {{ checkoutPreparation[plan] = null; }});
    return checkoutPreparation[plan];
  }}

  function telegramContext() {{
    const current = window.Telegram && window.Telegram.WebApp;
    if (current && current.initData) initData = current.initData;
    if (current && current.initDataUnsafe && current.initDataUnsafe.start_param) {{
      startParam = current.initDataUnsafe.start_param;
    }}
    if (!startParam && initData) {{
      startParam = new URLSearchParams(initData).get("start_param") || "";
    }}
    if (!current) return null;
    const nativeBack = current.BackButton && typeof current.BackButton.onClick === "function" && typeof current.BackButton.show === "function" && (!current.isVersionAtLeast || current.isVersionAtLeast("6.1"));
    if (initializedWebApp !== current) {{
      if (initializedWebApp && initializedWebApp.BackButton && initializedWebApp.BackButton.offClick) initializedWebApp.BackButton.offClick(goBack);
      current.ready();
      current.expand();
      if (nativeBack) {{
        current.BackButton.onClick(goBack);
        current.BackButton.show();
      }}
      initializedWebApp = current;
    }}
    show("back", !nativeBack);
    return current;
  }}
  async function prepareTelegramContext() {{
    for (let attempt = 0; attempt < 20; attempt += 1) {{
      telegramContext();
      if (initData && startParam) return;
      await new Promise(resolve => setTimeout(resolve, 50));
    }}
  }}

  function show(id, visible) {{ el(id).classList.toggle("hidden", !visible); }}
  function message(text) {{
    el("status").textContent = text;
    show("status", Boolean(text));
  }}
  async function api(path, body) {{
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {{
      const response = await fetch(path, {{
        method: "POST",
        headers: {{"Content-Type": "application/json"}},
        body: JSON.stringify({{init_data: initData, start_param: startParam, plan: selectedPlan, ...body}}),
        signal: controller.signal
      }});
      const data = await response.json().catch(() => ({{detail: "Ошибка сервиса"}}));
      if (!response.ok) {{
        const error = new Error(data.detail || "Ошибка сервиса");
        error.status = response.status;
        throw error;
      }}
      return data;
    }} catch (error) {{
      if (controller.signal.aborted) throw new Error("Соединение прервалось. Попробуйте ещё раз.");
      throw error;
    }} finally {{ clearTimeout(timeout); }}
  }}
  function render(data) {{
    // A response sent before access was granted must not undo the success screen.
    if (accessApproved && data.status !== "approved") return;
    lastSession = data;
    if (typeof data.automatic_payment === "boolean") automaticPayment = data.automatic_payment;
    const approved = data.status === "approved";
    const returnToBot = approved && data.plan === "personal" && paymentExpected;
    apartmentUnavailable = data.status === "unavailable";
    show("other-apartments", apartmentUnavailable);
    const serverWaiting = ([...offeredPlans, "week", "personal"].includes(data.plan)) && (data.status === "awaiting_receipt" || data.status === "pending");
    if (serverWaiting) paymentExpected = true;
    if (approved || apartmentUnavailable || data.status === "rejected") {{ paymentExpected = false; pausePaymentPolling(); }}
    const waiting = serverWaiting && !tariffsView;
    if (waiting) selectedPlan = data.plan;
    el("title").textContent = approved ? "Квартира" : waiting ? "Оплата" : "Контакты квартир";
    show("title", !apartmentUnavailable);
    el("intro").textContent = approved ? "" : waiting ? (data.plan === "single_contact" ? "Один номер · {SINGLE_PRICE} сом" : data.plan === "weekly_7d" ? "7 дней · {WEEK_PRICE} сом" : data.plan === "lifetime" ? "Навсегда · {LIFETIME_PRICE} сом" : "Подтверждение ранее начатой оплаты") : "Выберите тариф";
    show("intro", !approved && !apartmentUnavailable);
    show("apartment", approved);
    show("phone", approved);
    const canPay = !approved && !waiting && !apartmentUnavailable;
    if (data.listing_preview) {{
      const listing = data.listing_preview;
      el("listing-preview").textContent = [listing.district, `${{Number(listing.price).toLocaleString("ru-RU")}} сом/мес.`]
        .filter(Boolean).join(" · ");
    }}
    show("listing-preview", canPay && Boolean(el("listing-preview").textContent));
    show("tariff-description", canPay);
    show("access-benefits", canPay);
    show("checkout", waiting);
    show("agreement-caption", !approved && !apartmentUnavailable);
    show("pay-weekly", canPay);
    show("pay-single", canPay);
    show("personal-setup", approved && data.plan === "personal");
    if (data.personal_setup_url) el("personal-setup").href = data.personal_setup_url;
    if (returnToBot && data.personal_setup_url) {{
      const current = telegramContext();
      if (current && current.openTelegramLink) current.openTelegramLink(data.personal_setup_url);
    }}
    show("pay-now", canPay);
    show("resume-payment", serverWaiting && tariffsView && !approved);
    updatePlanSelection();
    show("access", waiting && data.status === "awaiting_receipt" && !automaticPayment);
    show("reopen-payment", waiting && data.status === "awaiting_receipt");
    if (serverWaiting) startPaymentPolling();
    if (approved) {{
      accessApproved = true;
      if (paymentPoll) clearTimeout(paymentPoll);
      paymentPoll = null;
      Object.values(refreshCheckoutTimer).forEach(clearTimeout);
      message("");
      const apartment = data.apartment || {{}};
      const photos = el("photos");
      photos.replaceChildren();
      (apartment.photo_urls || []).forEach(url => {{
        const image = document.createElement("img");
        image.src = url;
        image.alt = "Фото квартиры";
        image.loading = "eager";
        photos.appendChild(image);
      }});
      show("photos", photos.childElementCount > 0);
      const price = Number(apartment.price || 0).toLocaleString("ru-RU");
      const deposit = apartment.deposit ? "\\n🔐 Депозит: " + Number(apartment.deposit).toLocaleString("ru-RU") + " сом" : "";
      const room = apartment.rooms === "studio" ? "Студия" : (apartment.rooms || "—") + "-комнатная квартира";
      el("details").textContent = "🏠 " + room + "\\n📍 " + (apartment.district || "Центр") + "\\n🏙 " + (apartment.city || "Бишкек") + "\\n💰 " + price + " сом" + deposit;
      if (apartment.description) el("details").textContent += "\\n\\n" + apartment.description;
      el("phone").textContent = "📞 " + data.phone;
      el("phone").href = "tel:" + String(data.phone || "").replace(/\\s+/g, "");
    }} else if (apartmentUnavailable) {{
      message("Контакт этой квартиры сейчас недоступен. Выберите другой актуальный вариант.");
    }} else if (waiting && automaticPayment) {{
      message("Ожидаем подтверждение оплаты. Доступ откроется автоматически.");
      startPaymentPolling();
    }} else if (waiting && data.status === "pending") {{
      message("Заявка отправлена на проверку. Ожидайте подтверждения.");
      startPaymentPolling();
    }} else if (waiting) {{
      message("После оплаты нажмите «Я оплатил(а)».");
    }} else {{
      message("");
      show("status", false);
    }}
  }}
  async function load() {{
    if (sessionLoading || sessionReady || accessApproved) return;
    sessionLoading = true;
    show("retry-session", false);
    try {{
      await prepareTelegramContext();
      if (!initData || !startParam) {{
        message("Откройте это окно кнопкой под карточкой квартиры в Telegram.");
        return;
      }}
      message("");
      // Start the checkout in parallel with the session lookup instead of on click.
      if (prefetchCheckout) prepareCheckout(selectedPlan, true);
      render(await api("/miniapp/api/session", {{check_payment: true}}));
      sessionReady = true;
      el("pay-weekly").disabled = false;
      el("pay-single").disabled = false;
      el("pay-now").disabled = false;
    }}
    catch (error) {{
      if (error.status === 404) render({{status: "unavailable"}});
      else {{
        message(error.message);
        show("retry-session", true);
      }}
    }}
    finally {{ sessionLoading = false; }}
  }}
  async function startPayment(plan, buttonId) {{
    if (paymentOpening || accessApproved || apartmentUnavailable || (!sessionReady && !paymentUrls[plan])) return;
    if (!offeredPlans.includes(plan)) return;
    telegramContext();
    selectedPlan = plan;
    const clickId = globalThis.crypto?.randomUUID?.();
    track("checkout_clicked", clickId);
    tariffsView = false;
    paymentExpected = true;
    const navigation = ++navigationVersion;
    let checkoutStarted = false;
    paymentOpening = true;
    const button = el(buttonId);
    const originalText = button.textContent;
    button.disabled = true;
    message("");
    button.textContent = "Открываем XPAY… ";
    button.classList.toggle("loading", true);
    button.setAttribute("aria-busy", "true");
    button.setAttribute("aria-label", "Открываем XPAY");
    try {{
      if (planSwitch) await planSwitch;
      if (!paymentUrls[plan] || preparedUntil[plan] <= Date.now()) {{
        paymentUrls[plan] = "";
        // Join an existing warm-up; otherwise /start creates the checkout in
        // one request instead of a serial /prepare followed by /start.
        if (checkoutPreparation[plan]) await checkoutPreparation[plan];
      }}
      if (navigation !== navigationVersion || accessApproved || apartmentUnavailable) return;
      // Persist the checkout before leaving Telegram. Opening XPAY first can
      // suspend the WebView and lose the request, leaving no verification
      // button when the customer returns.
      checkoutStarted = true;
      paymentStart = api("/miniapp/api/start", {{plan, checkout_click_id: clickId}});
      const data = await paymentStart;
      render(data);
      if (data.status === "approved" || data.status === "unavailable" || data.status === "pending") return;
      startPaymentPolling();
      if (navigation !== navigationVersion) return;
      const targetUrl = data.payment_url;
      if (!targetUrl) throw new Error("Не удалось открыть оплату. Попробуйте ещё раз.");
      const current = telegramContext();
      if (current && typeof current.openLink === "function") {{
        try {{ current.openLink(targetUrl); }}
        catch (_) {{ location.href = targetUrl; }}
      }} else {{
        location.href = targetUrl;
      }}
    }} catch (error) {{
      message(error.message);
      // The server may have saved the checkout before the response was lost.
      startPaymentPolling();
    }}
    finally {{
      if (!checkoutStarted && !(lastSession && ["awaiting_receipt", "pending"].includes(lastSession.status))) {{ paymentExpected = false; pausePaymentPolling(); }}
      paymentStart = null;
      button.disabled = false;
      button.classList.toggle("loading", false);
      button.setAttribute("aria-busy", "false");
      button.setAttribute("aria-label", originalText);
      button.textContent = originalText;
      paymentOpening = false;
    }}
  }}
  function pausePaymentPolling() {{
    pollingVersion += 1;
    if (paymentPoll) clearTimeout(paymentPoll);
    paymentPoll = null;
  }}
  function startPaymentPolling(immediate = false) {{
    if (paymentPoll || accessApproved || apartmentUnavailable || !paymentExpected || document.hidden) return;
    const version = pollingVersion;
    let attempts = 0;
    const poll = async () => {{
      if (version !== pollingVersion || document.hidden) return;
      try {{
        const data = await api("/miniapp/api/session", {{track_open: false, check_payment: true}});
        if (version !== pollingVersion) return;
        render(data);
        if (data.status === "approved" || data.status === "rejected" || data.status === "unavailable") {{
          if (version === pollingVersion) paymentPoll = null;
          return;
        }}
      }} catch (error) {{
        if (version !== pollingVersion) return;
        if (error.status === 404) {{ render({{status: "unavailable"}}); return; }}
      }}
      attempts += 1;
      if (version === pollingVersion && paymentExpected && !accessApproved && !document.hidden) paymentPoll = setTimeout(poll, attempts < 15 ? 2000 : 5000);
    }};
    paymentPoll = setTimeout(poll, immediate ? 0 : 2000);
  }}
  function goBack() {{
    const agreement = el("agreement");
    if (agreement.open) {{
      document.body.appendChild(el("support-faq"));
    if (agreement.close) agreement.close(); else agreement.removeAttribute("open");
      return;
    }}
    const waiting = lastSession && ["awaiting_receipt", "pending"].includes(lastSession.status);
    if (!accessApproved && !tariffsView && (waiting || paymentOpening)) {{
      navigationVersion += 1;
      tariffsView = true;
      render(lastSession || {{status: "unpaid"}});
      return;
    }}
    const current = window.Telegram && window.Telegram.WebApp;
    if (current && typeof current.close === "function") current.close();
    else if (window.history && window.history.length > 1) window.history.back();
    else location.href = "https://t.me/rentifykg";
  }}
  el("back").onclick = goBack;
  el("resume-payment").onclick = () => {{ tariffsView = false; if (lastSession) render(lastSession); }};
  function resumeSession() {{
    if (document.hidden || accessApproved) return;
    if (!sessionReady) {{ load(); return; }}
    if (paymentExpected) startPaymentPolling(true);
  }}
  document.addEventListener("visibilitychange", () => {{
    if (document.hidden) pausePaymentPolling();
    else resumeSession();
  }});
  window.addEventListener?.("pageshow", resumeSession);
  window.addEventListener?.("focus", resumeSession);
  el("telegram-sdk").addEventListener("load", () => {{
    telegramContext();
    load();
  }});
  el("agreement").addEventListener("close", () => document.body.appendChild(el("support-faq")));
  el("terms-link").onclick = event => {{
    event.preventDefault();
    const agreement = el("agreement");
    agreement.appendChild(el("support-faq"));
    if (agreement.showModal) agreement.showModal(); else agreement.setAttribute("open", "");
  }};
  el("close-agreement").onclick = () => {{
    const agreement = el("agreement");
    document.body.appendChild(el("support-faq"));
    if (agreement.close) agreement.close(); else agreement.removeAttribute("open");
  }};
  function updatePlanSelection() {{
    el("pay-now").textContent = selectedPlan === "single_contact" ? "Оплатить {SINGLE_PRICE} сом" : "Оплатить {WEEK_PRICE} сом";
    el("pay-single").setAttribute("aria-pressed", String(selectedPlan === "single_contact"));
    el("pay-weekly").setAttribute("aria-pressed", String(selectedPlan === "weekly_7d"));
  }}
  let planSwitch = null;
  function switchPrefetchedPlan(previous, plan) {{
    // Only one XPAY checkout per customer may be live. Release the prefetched
    // one for the old tariff (the server refuses if it was ever opened), then
    // prefetch the newly chosen tariff.
    const had = paymentUrls[previous] || checkoutPreparation[previous];
    planSwitch = (async () => {{
      try {{
        if (had) {{
          if (checkoutPreparation[previous]) await checkoutPreparation[previous];
          const result = await api("/miniapp/api/discard", {{plan: previous}});
          if (result.discarded) paymentUrls[previous] = "";
        }}
      }} catch (_) {{}}
      await prepareCheckout(plan, true);
    }})().finally(() => {{ planSwitch = null; }});
  }}
  function track(event, clickId) {{
    if (initData && startParam) api("/miniapp/api/event", {{event, checkout_click_id: clickId}}).catch(() => {{}});
  }}
  function selectPlan(plan) {{
    if (accessApproved || apartmentUnavailable || paymentOpening || !offeredPlans.includes(plan)) return;
    const previous = selectedPlan;
    selectedPlan = plan;
    track("tariff_selected");
    updatePlanSelection();
    if (prefetchCheckout && sessionReady && previous !== plan) switchPrefetchedPlan(previous, plan);
  }}
  el("pay-single").onclick = () => selectPlan("single_contact");
  el("pay-weekly").onclick = () => selectPlan("weekly_7d");
  el("support-operator").onclick = event => {{
    const current = telegramContext();
    if (current && current.openTelegramLink) {{ event.preventDefault(); current.openTelegramLink(el("support-operator").href); }}
  }};
  el("retry-session").onclick = load;
  el("pay-now").onclick = () => {{
    if (!el("agreement-check").checked) {{
      message("Для оплаты подтвердите согласие с пользовательским договором.");
      return;
    }}
    return startPayment(selectedPlan, "pay-now");
  }};
  // XPAY links expire after five minutes. Revalidate with the server on every
  // reopen: WebView timers may have been suspended while the bank app was open,
  // and a payment may already have completed in another tab.
  el("reopen-payment").onclick = () => startPayment(selectedPlan, "reopen-payment");
  el("access").onclick = async () => {{
    el("access").disabled = true;
    try {{
      if (paymentStart) await paymentStart;
      render(await api("/miniapp/api/access", {{}}));
    }} catch (error) {{
      if (error.status === 404) render({{status: "unavailable"}});
      else message(error.message);
    }}
    finally {{ el("access").disabled = false; }}
  }};
  load();
}})();
</script>
</body>
</html>"""
