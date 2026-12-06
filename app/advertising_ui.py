"""The separate, compact Rentify advertising Mini App."""
from app.payment_plans import WANTED_SEARCH_PRICE


def html(kind=None):
    return (_PAGE.replace("__SEARCH_PRICE__", str(WANTED_SEARCH_PRICE))
            .replace("__MODE__", kind or "")
            .replace("__HEADING__", {"rental": "Сдаю квартиру", "search": "Ищу квартиру"}.get(kind, "Разместить объявление"))
            .replace("__TABS_HIDDEN__", "hidden" if kind else ""))


_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Размещение · Rentify</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root { font: 16px system-ui,sans-serif; color:#17243e; background:#f4f6fb; color-scheme:light; }
* { box-sizing:border-box; }
main { max-width:480px; margin:auto; padding:24px 16px calc(24px + env(safe-area-inset-bottom)); }
h1 { font-size:28px; margin:8px 0 18px; }
.brand { color:#263a62; font-weight:750; }
.tabs { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:16px; }
button,input,textarea,select { font:inherit; }
button { cursor:pointer; min-height:46px; border-radius:12px; padding:10px; }
.tabs button { border:1px solid #c6cedd; background:white; color:#17243e; }
.tabs [aria-pressed=true] { border:2px solid #2455ce; background:#eaf0ff; }
form { display:grid; gap:12px; }
label { display:grid; gap:5px; font-size:14px; font-weight:600; }
input,select,textarea { width:100%; border:1px solid #c6cedd; border-radius:10px; padding:11px; background:white; color:#17243e; min-height:44px; }
textarea { min-height:72px; }
#submit { border:0; background:#2455ce; color:white; font-weight:700; }
button:disabled { opacity:.6; }
p { color:#465672; }
a { color:#2455ce; }
[hidden] { display:none !important; }
</style>
</head><body>
<main>
<div class="brand">Rentify</div>
<h1>__HEADING__</h1>
<div class="tabs" aria-label="Тип объявления" __TABS_HIDDEN__>
<button type="button" id="rental" aria-pressed="true">Сдаю квартиру</button>
<button type="button" id="search" aria-pressed="false">Ищу квартиру</button>
</div>
<form id="form">
<label id="seller-row">Кто сдаёт<select id="seller"><option value="owner">Собственник · 100 сом</option><option value="realtor">Риелтор · 200 сом</option></select></label>
<label>Комнаты<select id="rooms"><option value="studio">Студия</option><option value="1" selected>1 комната</option><option value="2">2 комнаты</option><option value="3">3 комнаты</option><option value="4+">4 и больше</option></select></label>
<label>Район в Бишкеке<input id="district" required minlength="2" maxlength="80" placeholder="Например, Филармония"></label>
<label><span id="budget-label">Аренда в месяц, сом</span><input id="budget" type="number" required min="1000" max="40000" inputmode="numeric"></label>
<label id="date-row" hidden>Когда нужно заселиться<input id="move-in" maxlength="60"></label>
<label id="tenants-row" hidden>Кто будет жить<input id="tenants" maxlength="100"></label>
<label>Описание<textarea id="notes" maxlength="400"></textarea></label>
<label id="photo-row">Фото квартиры · до 5<input id="photos" type="file" accept="image/*" multiple></label>
<label>Контакты<input id="contact" type="tel" required minlength="9" maxlength="30" autocomplete="tel" placeholder="+996 700 123 456"></label>
<p>После оплаты объявление с этим номером выйдет в @rentifykg.</p>
<button id="submit" type="submit">Оплатить 100 сом</button>
</form>
<p id="feedback" role="status" aria-live="polite"></p>
<a id="published" hidden href="https://t.me/rentifykg">Открыть объявление</a>
<button id="resume" type="button" hidden>Вернуться к оплате XPAY</button>
<button id="new" type="button" hidden>Новое объявление</button>
</main>
<script>
const tg = window.Telegram?.WebApp;
tg?.ready();
tg?.expand();
const el = id => document.getElementById(id);
const initialKind = "__MODE__" || "rental";
const key = initialKind === "search" ? "rentify_ad_search_placement" : "rentify_ad_placement";
function newDraft() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}
let draft = localStorage.getItem(key) || newDraft();
let kind = "rental", timer, busy = false, saved = null, reopened = false;
const price = () => kind === "search" ? __SEARCH_PRICE__ : (el("seller").value === "owner" ? 100 : 200);
function setKind(next) {
  kind = next;
  for (const name of ["search", "rental"]) el(name).setAttribute("aria-pressed", name === kind);
  for (const id of ["seller-row", "photo-row"]) el(id).hidden = kind !== "rental";
  for (const id of ["date-row", "tenants-row"]) el(id).hidden = kind !== "search";
  el("budget-label").textContent = kind === "rental" ? "Аренда в месяц, сом" : "Бюджет в месяц, сом";
  el("budget").max = kind === "rental" ? 40000 : 300000;
  el("photos").required = kind === "rental";
  el("submit").textContent = "Оплатить " + price() + " сом";
}
el("seller").onchange = () => setKind(kind);
for (const name of ["search", "rental"]) el(name).onclick = () => setKind(name);
async function api(path, body = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    const response = await fetch("/advertise/api/" + path, {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({init_data:tg?.initData || "", draft_id:draft, ...body}),
      signal:controller.signal
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Проверьте заполненные поля.");
    return data;
  } finally { clearTimeout(timeout); }
}
async function resize(file) {
  const url = URL.createObjectURL(file);
  try {
    const photo = new Image();
    await new Promise((resolve, reject) => {
      photo.onload = resolve;
      photo.onerror = () => reject(new Error("Не удалось открыть фото."));
      photo.src = url;
    });
    const scale = Math.min(1, 1280 / Math.max(photo.naturalWidth, photo.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(photo.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(photo.naturalHeight * scale));
    canvas.getContext("2d").drawImage(photo, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL("image/jpeg", .78).split(",")[1];
  } finally { URL.revokeObjectURL(url); }
}
function poll() {
  clearTimeout(timer);
  timer = setTimeout(() => refresh(true), 4000);
}
function render(data, repeat) {
  if (data.status === "missing") {
    localStorage.removeItem(key);
    reopened = false;
    draft = newDraft();
    return;
  }
  el("resume").hidden = data.status !== "awaiting_payment";
  if (data.status === "published") {
    el("feedback").textContent = "Объявление опубликовано.";
    el("published").href = "https://t.me/rentifykg/" + data.message_id;
    el("published").hidden = false;
    lockDraft();
    return;
  }
  if (["paid", "publishing"].includes(data.status)) {
    el("feedback").textContent = "Оплата подтверждена. Готовим публикацию.";
    lockDraft();
  } else {
    el("feedback").textContent = "Ожидаем подтверждение XPAY.";
    if (reopened && !saved) lockDraft();
  }
  if (repeat) poll();
}
function lockDraft() {
  el("form").hidden = true;
  for (const name of ["search", "rental"]) el(name).disabled = true;
  el("new").hidden = false;
}
async function refresh(repeat = false) {
  if (document.hidden || !tg?.initData) return;
  try { render(await api("status"), repeat); } catch (_) { if (repeat) poll(); }
}
function openPayment(url) {
  try { if (tg?.openLink) tg.openLink(url); else location.href = url; }
  catch (_) { location.href = url; }
}
el("resume").onclick = async () => {
  if (busy) return;
  busy = true;
  el("resume").disabled = true;
  try {
    const result = await api("resume");
    if (result.payment_url) openPayment(result.payment_url);
    render(result, true);
  } catch (e) { el("feedback").textContent = e.message; }
  finally { busy = false; el("resume").disabled = false; }
};
el("new").onclick = () => { localStorage.removeItem(key); location.reload(); };
el("form").onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  busy = true;
  el("submit").disabled = true;
  el("submit").textContent = "Открываем XPAY…";
  try {
    if (!saved) {
      const files = [...el("photos").files];
      if (kind === "rental" && files.length > 5) throw new Error("Выберите не больше пяти фото.");
      saved = {kind,seller_type:el("seller").value,rooms:el("rooms").value,
        district:el("district").value,budget:Number(el("budget").value), contact:el("contact").value,
        move_in:el("move-in").value,tenants:el("tenants").value,notes:el("notes").value,
        photos:kind === "rental" ? await Promise.all(files.map(resize)) : []};
    }
    localStorage.setItem(key, draft);
    const result = await api("checkout", saved);
    if (result.payment_url) {
      lockDraft();
      openPayment(result.payment_url);
    }
    render(result, true);
  } catch (e) {
    el("feedback").textContent = e.message || "Попробуйте ещё раз.";
    saved = null;
  } finally {
    busy = false;
    el("submit").disabled = false;
    el("submit").textContent = "Оплатить " + price() + " сом";
  }
};
document.addEventListener("visibilitychange", () => { if (localStorage.getItem(key)) refresh(true); });
setKind(initialKind);
if (localStorage.getItem(key)) { reopened = true; refresh(true); }
</script></body></html>"""
