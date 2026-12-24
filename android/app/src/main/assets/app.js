'use strict';

const view = document.getElementById('view');
const overlay = document.getElementById('overlay');

// ----- хранение -----
function load(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch (e) {
    return fallback;
  }
}
function save(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* память недоступна */ }
}

let session = load('av.session', null);
let lastServer = load('av.server', '') || window.AVTOVES_SERVER || '';
let lastLogin = load('av.login', '');
let data = null;
let screen = 'main';
let selectedDate = localDate();
let syncing = false;
let online = true;
let notice = '';
let weighResult = null;
let weighBusy = false;
let pollTimer = null;
let orderForUnload = null;

function emptyData() {
  return { queue: [], rejected: [], me: null, plate: '', trailer: '', picked: false, seenOrders: [] };
}
function dataKey() { return session.staff ? 'av.s.' + session.staff.id : 'av.d.' + session.driver.id; }
function saveData() { save(dataKey(), data); }

// ----- общее -----
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (value !== null && value !== undefined && value !== false) node.setAttribute(key, value === true ? '' : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child !== null && child !== undefined && child !== false) {
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
  }
  return node;
}
function show(...parts) {
  view.replaceChildren(el('div', null, ...parts));
}
function uuid() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
function localDate(moment) {
  const d = moment || new Date();
  return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
}
function fmt(value) {
  return Number(value).toLocaleString('ru-RU', { maximumFractionDigits: 2 });
}
const ICONS = {
  trip: 'M3 15V8h11v7M14 10h4l3 3v2h-7M6.5 18.5a1.8 1.8 0 1 0 0-.1M16.5 18.5a1.8 1.8 0 1 0 0-.1M8.5 17h6',
  scale: 'M4 19h16M6.5 19 8 12h8l1.5 7M12 12V6M8.5 6h7',
  day: 'M5 5h14v15H5zM5 9h14M9 3v4M15 3v4M8.5 13h3M8.5 16.5h6',
  route: 'M4 11 20 4l-7 16-2-7z',
  camera: 'M4 8h3l2-3h6l2 3h3v11H4zM12 17a4 4 0 1 0 0-8 4 4 0 0 0 0 8z',
  wrench: 'M14.7 6.3a4 4 0 0 0 5 5L21 13l-8 8-3-3 6.3-6.3a4 4 0 0 1-5-5L13 5zM3 21l6-6',
  fuel: 'M4 20V5a1.5 1.5 0 0 1 1.5-1.5h7A1.5 1.5 0 0 1 14 5v15M3 20h12M6.5 8h5M14 9h2.5a1.5 1.5 0 0 1 1.5 1.5V16a1.5 1.5 0 0 0 3 0V8l-3-3',
  phone: 'M6.6 3.5h3l1.5 4-2 1.3a11 11 0 0 0 6.1 6.1l1.3-2 4 1.5v3A2.1 2.1 0 0 1 18.2 20 15.6 15.6 0 0 1 4 5.8a2.1 2.1 0 0 1 2.6-2.3z',
  back: 'M15 5l-7 7 7 7',
  check: 'M5 12.5 10 17 19 7',
  drop: 'M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z',
  swap: 'M7 7h11l-3-3M17 17H6l3 3',
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('class', 'i');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', ICONS[name]);
  svg.append(path);
  return svg;
}
function stateLine() {
  const unsent = data.queue.length;
  const text = unsent ? `Не отправлено записей: ${unsent}. Отправятся, когда появится связь.`
    : (online ? 'Все записи отправлены' : 'Нет связи. Выгрузки сохранятся в телефоне.');
  return el('div', { class: 'state' + (unsent ? ' wait' : (online ? '' : ' off')), id: 'state' }, text);
}
function rigButton() {
  const missing = !data.plate ? 'Выбрать машину' : (needsTrailer() && !data.trailer ? 'Выбрать прицеп' : '');
  return el('button', { class: 'rig', id: 'change-vehicle', 'aria-label': 'Сменить машину или прицеп', onclick: () => { screen = 'vehicle'; render(); } },
    data.plate ? el('div', { class: 'plates' }, plate(data.plate), data.trailer ? plate(data.trailer) : null) : null,
    missing ? el('span', { class: 'none', id: data.plate ? 'no-trailer-hint' : 'no-vehicle' }, missing) : el('span', { class: 'change' }, icon('swap'), 'Сменить'));
}
function topBar(back) {
  if (back) {
    return el('div', { class: 'top' },
      el('button', { class: 'back', id: 'back', onclick: back }, icon('back'), 'Назад'),
      el('div', { class: 'who' }), data.plate ? el('div', { class: 'plates' }, plate(data.plate), data.trailer ? plate(data.trailer) : null) : null);
  }
  return [el('div', { class: 'top' }, el('div', { class: 'who' }, el('b', null, session.driver.name), stateLine())),
    el('div', { class: 'rig-wrap' }, rigButton())];
}
function tabs(active) {
  const tab = (id, name, label, go) => el('button', { id, 'aria-current': active === name || (active === 'weigh' && name === 'scale') || (active === 'main' && name === 'trip') ? 'page' : null, onclick: go }, icon(name), label);
  return el('nav', { class: 'tabs', 'aria-label': 'Разделы' }, el('div', null,
    tab('tab-main', 'trip', 'Рейс', () => { screen = 'main'; render(); }),
    tab('go-weigh', 'scale', 'Весы', () => { if (vehicleReady()) { weighResult = null; screen = 'weigh'; render(); } }),
    tab('tab-day', 'day', 'День', () => { selectedDate = localDate(); screen = 'day'; render(); })));
}
function dock(solo, ...children) {
  return el('div', { class: 'dock' + (solo ? ' solo' : '') }, el('div', { style: 'width:100%' }, children));
}
function page(cls, ...children) {
  return el('div', { class: 'page ' + (cls || '') }, children);
}
function plate(number) {
  return el('div', { class: 'plate' }, el('span', null, number), el('i', null, 'RUS'));
}
function toast(text) {
  document.querySelectorAll('.toast').forEach((t) => t.remove());
  const node = el('div', { class: 'toast', role: 'status' }, text);
  document.body.append(node);
  setTimeout(() => node.remove(), 2600);
}
function ask(text, yes, onYes) {
  const close = () => { overlay.replaceChildren(); };
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' },
    el('div', null,
      el('p', null, text),
      el('div', { class: 'twin' },
        el('button', { class: 'quiet', onclick: close }, 'Отмена'),
        el('button', { class: 'main', id: 'dialog-yes', onclick: () => { close(); onYes(); } }, yes)))));
}
const me = () => data.me || { plates: [], trailers: [], kinds: {}, tanks: {}, clients: [], unloads: [], weighings: [], scale: {}, road: null, orders: [] };
// Мост в Android: системные уведомления и адрес устройства для уведомлений через Google
const native = window.Android || null;
function activeOrders() {
  const closed = new Set(data.queue.filter((op) => op.order_id && (op.type === 'unload' || op.type === 'order_fail' || op.type === 'order_pass')).map((op) => op.order_id));
  return (me().orders || []).filter((o) => !closed.has(o.id));
}
function announceOrders() {
  const seen = new Set(data.seenOrders || []);
  const fresh = (me().orders || []).filter((o) => !seen.has(o.id));
  data.seenOrders = (me().orders || []).map((o) => o.id);
  if (!fresh.length) return;
  const text = fresh.length === 1 ? `${fresh[0].client}: ${fmt(fresh[0].liters)} л. ${fresh[0].address}` : `Новых заказов: ${fresh.length}`;
  toast('Новый заказ. ' + text);
  try { if (native && document.hidden) native.notify('Новый заказ', text); } catch (e) { /* нет моста */ }
}
window.avtovesPushToken = function (token) {
  if (!session || !token) return;
  authed(session.staff ? '/api/logist/push-token' : '/api/app/push-token', { method: 'POST', body: { token } }).catch(() => {});
};
function askPush() {
  try { if (native) native.requestPush(); } catch (e) { /* нет моста */ }
}
function tankOf() {
  const tanks = me().tanks || {};
  return tanks[data.trailer] || tanks[data.plate] || null;
}
function needsTrailer() {
  return isTractor() && !data.box;            // везёт контейнер — прицеп-цистерна не нужна
}
const isTractor = () => (me().kinds || {})[data.plate] === 'tractor';

// ----- сеть -----
async function api(path, options) {
  const opts = options || {};
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), opts.timeout || 15000);
  try {
    const resp = await fetch(opts.server + path, {
      method: opts.method || 'GET',
      headers: Object.assign({ 'Content-Type': 'application/json' },
        opts.token ? { Authorization: 'Bearer ' + opts.token } : {}),
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: ctrl.signal,
    });
    let payload = {};
    try { payload = await resp.json(); } catch (e) { /* ответ не JSON */ }
    if (!resp.ok) {
      const err = new Error(payload.error || 'Сервер ответил ошибкой ' + resp.status);
      err.status = resp.status;
      throw err;
    }
    return payload;
  } finally {
    clearTimeout(timer);
  }
}
function authed(path, options) {
  return api(path, Object.assign({ server: session.server, token: session.token }, options));
}
function normalizeServer(raw) {
  let url = raw.trim().replace(/\/+$/, '');
  if (url && !/^https?:\/\//i.test(url)) url = 'https://' + url;
  return url;
}

function sessionExpired() {
  session = null;
  save('av.session', null);
  notice = 'Войдите заново. Неотправленные выгрузки останутся в телефоне.';
  render();
}

async function sync(quiet) {
  if (session && session.staff) { staffSync(quiet); return; }
  if (!session || syncing) return;
  syncing = true;
  try {
    // записи с фото пломбы тяжёлые: в одном запросе не больше ~700 КБ (ограничение сервера — 1 МБ)
    const sent = [];
    let size = 0;
    for (const op of data.queue.slice(0, 200)) {
      const n = JSON.stringify(op).length;
      if (sent.length && size + n > 700000) break;
      sent.push(op);
      size += n;
    }
    if (sent.length) {
      const { results } = await authed('/api/app/sync', { method: 'POST', body: { ops: sent } });
      const done = new Set();
      for (const result of results) {
        done.add(result.op_id);
        const op = sent.find((item) => item.op_id === result.op_id);
        if (!result.ok) {
          data.rejected.push({ error: result.error, op });
        } else if (op && op.type === 'unload' && data.me && !data.me.unloads.some((u) => u.id === op.id)) {
          // Сервер принял выгрузку: она остаётся в итогах, даже если связь пропадёт до обновления списка.
          data.me.unloads.push(unloadFromOp(op));
        } else if (op && op.type === 'delete' && data.me) {
          data.me.unloads = data.me.unloads.filter((u) => u.id !== op.unload_id);
        }
        if (result.ok && op && op.order_id && data.me && (op.type === 'unload' || op.type === 'order_fail' || op.type === 'order_pass')) {
          data.me.orders = (data.me.orders || []).filter((o) => o.id !== op.order_id);
        }
      }
      data.queue = data.queue.filter((item) => !done.has(item.op_id));
      saveData();
    }
    const first = !data.me;
    data.me = await authed('/api/app/me' + (data.plate ? '?plate=' + encodeURIComponent(data.plate) + (data.trailer ? '&trailer=' + encodeURIComponent(data.trailer) : '') : ''));
    if (first) data.seenOrders = (data.me.orders || []).map((o) => o.id);
    else announceOrders();
    // логист назначил машину (или сменил назначение) — переключаемся на неё сами
    const as = data.me.assigned;
    let switched = false;
    if (as && as.at && as.at !== data.assignedAt) {
      switched = as.plate !== data.plate || (as.trailer || '') !== (data.trailer || '');
      data.plate = as.plate;
      data.trailer = as.trailer || '';
      data.assignedAt = as.at;
      data.picked = false;
      if (switched && !first) toast('Логист назначил машину: ' + as.plate + (as.trailer ? ' + ' + as.trailer : ''));
    } else if (!data.picked && !data.queue.some((op) => op.type === 'day_close')) {   // день закрыт, но сервер ещё не знает — машину не возвращаем
      data.plate = data.me.plate || '';
      data.trailer = data.me.trailer || '';
    }
    saveData();
    if (switched) {
      setTimeout(() => {
        if (screen === 'main' || screen === 'day' || screen === 'vehicle') render();   // в шапке — назначенная машина
        sync(true);                                    // остаток и датчик цистерны — уже по ней
      }, 50);
    }
    online = true;
    if (data.queue.length) setTimeout(sync, 200);
  } catch (err) {
    if (err.status === 401) {
      syncing = false;
      sessionExpired();
      return;
    }
    online = false;
  }
  syncing = false;
  if (quiet) updateLive();
  else if (screen === 'main' || screen === 'day' || screen === 'vehicle' || screen === 'containers' || (screen === 'weigh' && !weighBusy && !weighResult)
    || (screen === 'issue' && !(document.getElementById('issue-text') || {}).value)) render();   // заявки: обновить «Ждёт связи» → «Ждёт» → ✅
  maybeTour();
}

function enqueue(op) {
  op.op_id = uuid();
  data.queue.push(op);
  saveData();
}

// ----- данные дня -----
function unloadFromOp(op) {
  return { id: op.id, client: op.client_label, liters: op.liters, ts: op.at, day: op.day, plate: op.plate, trailer: op.trailer, comment: op.comment, paid: op.paid === true ? 'yes' : (op.paid === false ? 'no' : '') };
}
function dayOf(u) {
  return u.day || localDate(new Date(u.ts));
}
function unloadsFor(day) {
  const removed = new Set(data.queue.filter((op) => op.type === 'delete').map((op) => op.unload_id));
  const known = new Set(me().unloads.map((u) => u.id));
  const pending = data.queue.filter((op) => op.type === 'unload' && !known.has(op.id))
    .map((op) => Object.assign(unloadFromOp(op), { pending: true }));
  return pending.concat(me().unloads)
    .filter((u) => dayOf(u) === day && !removed.has(u.id))
    .sort((a, b) => (new Date(a.ts) < new Date(b.ts) ? 1 : -1));
}
function leftInTank() {
  const road = me().road;
  if (!road) return null;
  const queued = data.queue.filter((op) => op.type === 'unload' && op.plate === data.plate)
    .reduce((sum, op) => sum + op.liters, 0);
  // газ, долитый в пути и ещё не отправленный, тоже уже в цистерне
  const refilled = data.queue.filter((op) => op.type === 'refuel' && op.plate === data.plate)
    .reduce((sum, op) => sum + op.liters, 0);
  const atBases = data.queue.filter((op) => (op.type === 'base_load' || op.type === 'base_return') && op.plate === data.plate)
    .reduce((sum, op) => sum + (op.type === 'base_load' ? op.liters : -op.liters), 0);
  return Math.round(road.left_l - queued + refilled + atBases);
}

// ----- экраны -----
// Нижнее меню на планшете и с крупным системным шрифтом выше 68 px: кнопки над ним и отступ снизу
// считаются от его настоящей высоты, иначе они наезжают на меню.
let barObserver = null;
function fitBar() {
  const bar = document.querySelector('.tabs');
  const h = bar ? Math.ceil(bar.getBoundingClientRect().height) : 0;
  if (h && document.documentElement.style.getPropertyValue('--bar-h') !== h + 'px') {
    document.documentElement.style.setProperty('--bar-h', h + 'px');
  }
  if (bar && window.ResizeObserver && (!barObserver || barObserver.el !== bar)) {
    if (barObserver) barObserver.disconnect();
    barObserver = new ResizeObserver(() => fitBar());
    barObserver.el = bar;
    barObserver.observe(bar);
  }
}
window.addEventListener('resize', () => fitBar());

function render() {
  requestAnimationFrame(() => { fitBar(); tourPlace(); });
  clearInterval(pollTimer);
  pollTimer = null;
  if (!session) { renderLogin(); return; }
  if (session.staff) { renderStaff(); return; }       // кладовщик или механик: свои экраны (staff.js)
  if (screen === 'vehicle') renderVehicle();
  else if (screen === 'weigh') renderWeigh();
  else if (screen === 'day') renderDay();
  else if (screen === 'unload') renderUnloadForm();
  else if (screen === 'refuel') renderRefuelForm();
  else if (screen === 'fuel') renderFuelForm();
  else if (screen === 'baseload') renderBaseLoadForm(false);
  else if (screen === 'containers') renderContainers();
  else if (screen === 'container') renderContainerForm();
  else if (screen === 'basereturn') renderBaseLoadForm(true);
  else if (screen === 'issue') renderIssueForm();
  else renderMain();
}

function renderLogin() {
  const error = el('div', { class: 'error', role: 'alert' }, notice);
  const server = el('input', { id: 'server', value: lastServer, autocapitalize: 'off', autocomplete: 'off', inputmode: 'url', placeholder: 'например, ves.example.ru' });
  const login = el('input', { id: 'login', value: lastLogin, autocapitalize: 'off', autocomplete: 'username' });
  const password = el('input', { id: 'password', type: 'password', autocomplete: 'current-password' });
  const submit = el('button', { class: 'main', type: 'submit', id: 'enter' }, 'Войти');
  const form = el('form', {
    onsubmit: async (event) => {
      event.preventDefault();
      const url = normalizeServer(server.value);
      if (!url || !login.value.trim() || !password.value) {
        error.textContent = 'Заполните адрес сервера, логин и пароль.';
        return;
      }
      submit.disabled = true;
      error.textContent = '';
      try {
        const res = await api('/api/app/login', { server: url, method: 'POST', body: { login: login.value.trim(), password: password.value } });
        session = res.staff ? { server: url, token: res.token, staff: res.staff } : { server: url, token: res.token, driver: res.driver };
        save('av.session', session);
        lastServer = url; lastLogin = login.value.trim();
        save('av.server', lastServer); save('av.login', lastLogin);
        data = load(dataKey(), emptyData());
        notice = '';
        screen = 'main';
        selectedDate = localDate();
        render();
        sync();
        askPush();
      } catch (err) {
        submit.disabled = false;
        error.textContent = err.status ? err.message : 'Нет связи с сервером. Проверьте адрес и интернет.';
      }
    },
  },
  el('label', { for: 'server' }, 'Адрес сервера компании'), server,
  el('label', { for: 'login' }, 'Логин'), login,
  el('label', { for: 'password' }, 'Пароль'), password,
  submit, error);
  const logo = icon('trip');
  show(el('div', { class: 'login' },
    el('div', { class: 'brand' }, el('div', { class: 'logo' }, logo),
      el('div', null, el('h1', null, 'АвтоВес'), el('p', null, 'Водитель, кладовщик или механик. Логин и пароль выдаёт логист'))),
    form));
}

function vehicleReady() {
  if (!data.plate || (needsTrailer() && !data.trailer)) {
    screen = 'vehicle';
    render();
    return false;
  }
  return true;
}

function dayTotals(day) {
  const list = unloadsFor(day);
  const total = list.reduce((sum, u) => sum + Math.round(u.liters * 100), 0) / 100;
  return { list, total };
}

// ---- цистерна: по весам и по датчику ППМ (Ставтрэк); предупреждение, если газа не хватит на следующий заказ
function tankCard(left, tank, orders) {
  const live = me().tank_live;
  if (left === null && !live) return null;
  const now = left !== null ? Math.max(left, 0) : live.liters;
  const cap = tank || (live && live.tank_l) || null;
  const pct = live ? live.pct : (cap && now !== null ? Math.round(Math.max(0, Math.min(1, now / cap)) * 100) : null);
  const next = orders[0];
  const max = me().max_pct || 85;
  const over = pct !== null && pct > max;
  const short = next && now !== null && now !== undefined && next.liters > now;
  return el('section', { class: 'tank' + (over ? ' over' : short ? ' low' : ''), id: 'left' },
    el('div', { class: 'k' }, left !== null ? 'В цистерне по весам' : 'В цистерне по датчику'),
    el('div', { class: 'v' }, now !== null && now !== undefined ? fmt(now) : '—', el('small', null, 'л')),
    pct !== null ? [el('div', { class: 'gauge', role: 'img', 'aria-label': `Заполнено на ${pct} %` }, el('div', { style: `width:${Math.max(0, Math.min(100, pct))}%` })),
      el('div', { class: 's' }, el('span', { id: 'tank-pct' }, (live ? 'датчик ППМ: ' : '') + fmt(pct) + ' %'), cap ? el('span', null, 'объём ' + fmt(cap) + ' л') : null)] : null,
    over ? el('div', { class: 'warn', id: 'tank-over', role: 'alert' }, `Цистерна переполнена: можно не больше ${fmt(max)} %. Свяжитесь с логистом`) : null,
    short ? el('div', { class: 'warn', id: 'tank-warn' }, `На следующий заказ (${fmt(next.liters)} л) газа может не хватить`) : null);
}

// ---- база рядом по GPS: приложение само предлагает взвеситься
let atBase = false;
let geoWatch = null;
function distanceM(a, b) {
  const r = 6371000, k = Math.PI / 180;
  const dLat = (b.lat - a.lat) * k, dLon = (b.lon - a.lon) * k;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(a.lat * k) * Math.cos(b.lat * k) * Math.sin(dLon / 2) ** 2;
  return 2 * r * Math.asin(Math.sqrt(h));
}
let here = null;            // последнее место водителя по GPS: от него строится маршрут
function watchBase() {
  // следим за местом и без базы — для маршрута; базу берём на каждом обновлении (она приходит с сервера позже)
  if (geoWatch !== null || !navigator.geolocation || document.hidden) return;
  try { if (native && native.requestLocation) native.requestLocation(); } catch (e) { /* нет моста */ }
  geoWatch = navigator.geolocation.watchPosition((p) => {
    here = { lat: p.coords.latitude, lon: p.coords.longitude, at: Date.now() };
    const base = me().base;
    const near = !!base && distanceM({ lat: p.coords.latitude, lon: p.coords.longitude }, base) <= (base.radius_m || 400);
    if (near !== atBase) { atBase = near; if (screen === 'main') render(); }
  }, () => { /* нет доступа к местоположению — просто без подсказки */ }, { enableHighAccuracy: false, maximumAge: 60000, timeout: 30000 });
}
document.addEventListener('visibilitychange', () => {
  if (document.hidden && geoWatch !== null) { navigator.geolocation.clearWatch(geoWatch); geoWatch = null; }
});

function renderMain() {
  watchBase();
  const base = me().base;                // база могла прийти с сервера позже, чем GPS — сверяем по последнему месту
  if (here && base) atBase = distanceM(here, base) <= (base.radius_m || 400);
  const left = leftInTank();
  const tank = tankOf();
  const orders = activeOrders();
  const today = dayTotals(localDate());
  show(
    topBar(),
    page('has-dock',
      data.rejected.length ? el('div', { class: 'notice', id: 'rejected' },
        el('b', null, 'Сервер не принял записи:'),
        data.rejected.map((r) => el('p', null, describeOp(r.op) + ': ' + r.error)),
        el('button', { class: 'small', onclick: () => { data.rejected = []; saveData(); render(); } }, 'Понятно')) : null,
      atBase ? el('button', { class: 'base-banner', id: 'at-base', onclick: () => { if (vehicleReady()) { weighResult = null; screen = 'weigh'; render(); } } },
        icon('scale'), el('span', null, el('b', null, 'Вы на базе'), 'Нажмите, чтобы взвеситься')) : null,
      tankCard(left, tank, orders),
      el('button', { class: 'daystrip', onclick: () => { selectedDate = localDate(); screen = 'day'; render(); } },
        el('span', null, 'Слито сегодня', el('small', null, 'выгрузок: ' + today.list.length + (refuelsFor(localDate()).total ? ' · долито газа ' + fmt(refuelsFor(localDate()).tonnes) + ' т' : ''))), el('b', null, el('span', { id: 'total' }, fmt(today.total)), ' л')),
      boxStrip(),
      issueStrip(),
      orderList()),
    dock(false, el('div', { class: 'dock-row' },
      el('button', { class: orders.length ? '' : 'main', id: 'new-unload', onclick: () => { if (vehicleReady()) { orderForUnload = null; screen = 'unload'; render(); } } },
        icon('drop'), orders.length ? 'Выгрузка без заказа' : 'Записать выгрузку'),
      el('button', { id: 'new-refuel', 'aria-label': 'Дозаправка газом или топливом', onclick: () => {
        if (!vehicleReady()) return;
        sheet('Газ и топливо', [['pick-base', 'Газ на базе (тонны)', () => { screen = 'baseload'; render(); }],
          ['pick-gas', 'Газ на АГЗС в пути (тонны, накладная)', () => { screen = 'refuel'; render(); }],
          ['pick-fuel', 'Топливо в бак (литры, чек)', () => { screen = 'fuel'; render(); }],
          canReturn() ? ['pick-return', 'Слил газ с машины на базу (тонны)', () => { screen = 'basereturn'; render(); }] : null].filter(Boolean));
      } }, icon('fuel'), 'Заправка'))),
    tabs('main'));
}

function renderDay() {
  const today = localDate();
  const { list, total } = dayTotals(selectedDate);
  const byClient = new Map();
  for (const u of list) {
    const entry = byClient.get(u.client) || { cl: 0, n: 0 };
    entry.cl += Math.round(u.liters * 100);
    entry.n += 1;
    byClient.set(u.client, entry);
  }
  show(
    topBar(),
    page('',
      el('input', {
        type: 'date', id: 'day', value: selectedDate, max: today, 'aria-label': 'День',
        onchange: (event) => { if (event.target.value) { selectedDate = event.target.value; render(); } },
      }),
      el('div', { class: 'sum' }, el('strong', { id: 'total' }, fmt(total)), el('span', null, 'л ' + (selectedDate === today ? 'слито сегодня' : 'слито за день') + ', выгрузок: ' + list.length)),
      byClient.size ? el('div', { class: 'rows' }, Array.from(byClient.entries()).sort((a, b) => b[1].cl - a[1].cl).map(([name, entry]) =>
        el('div', { class: 'row point-row' }, el('span', null, name + ' (' + entry.n + ')'), el('b', null, fmt(entry.cl / 100) + ' л')))) : null,
      el('h2', null, 'Выгрузки'),
      list.length ? list.map(renderUnload) : el('p', { class: 'empty' }, 'За этот день выгрузок нет.'),
      refuelsFor(selectedDate).list.length ? [el('h2', null, 'Дозаправки газом: ', el('span', { id: 'refuel-total' }, fmt(refuelsFor(selectedDate).tonnes)), ' т'),
        refuelsFor(selectedDate).list.map((r) => el('article', { class: 'trip' + (r.pending ? ' pending' : '') },
          el('div', { class: 'top2' }, el('span', null, r.station || 'Газ в цистерну'), el('b', null, r.tonnes ? fmt(r.tonnes) + ' т' : fmt(r.liters) + ' л')),
          el('div', { class: 'meta' }, r.plate + ' · ' + new Date(r.ts).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
            + (r.comment ? '. ' + r.comment : '') + (r.pending ? '. Ждёт связи' : ''))))] : null,
      [false, true].map((back) => (baseLoadsFor(selectedDate, back).list.length ? [
        el('h2', null, back ? 'Слито на базу: ' : 'Загрузки на базе: ', el('span', { id: back ? 'basereturn-total' : 'baseload-total' }, fmt(baseLoadsFor(selectedDate, back).total)), ' т'),
        baseLoadsFor(selectedDate, back).list.map((r) => el('article', { class: 'trip' + (r.pending ? ' pending' : '') },
          el('div', { class: 'top2' }, el('span', null, 'База ' + r.base), el('b', null, fmt(r.tonnes) + ' т')),
          el('div', { class: 'meta' }, r.plate + ' · ' + new Date(r.ts).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }) + (r.pending ? '. Ждёт связи' : ''))))] : null)),
      fuelsFor(selectedDate).list.length ? [el('h2', null, 'Топливо: ', el('span', { id: 'fuel-total' }, fmt(fuelsFor(selectedDate).total)), ' л'),
        fuelsFor(selectedDate).list.map((r) => el('article', { class: 'trip' + (r.pending ? ' pending' : '') },
          el('div', { class: 'top2' }, el('span', null, 'Топливо в бак'), el('b', null, fmt(r.liters) + ' л')),
          el('div', { class: 'meta' }, r.plate + ' · ' + new Date(r.ts).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
            + (r.pending ? '. Ждёт связи' : ''))))] : null,
      shiftCard(selectedDate),
      tourButton(),
      el('h2', null, 'Оформление'), themePicker(),
      el('h2', null, 'Учётная запись'),
      el('button', { class: 'quiet', id: 'logout', onclick: logout }, 'Выйти из приложения')),
    tabs('day'));
}

function stageOf(o) {
  const local = (data.stages || {})[o.id] || {};
  return { go_at: o.go_at || local.go_at || null, here_at: o.here_at || local.here_at || null };
}
function setStage(o, stage) {
  const at = new Date().toISOString();
  data.stages = data.stages || {};
  data.stages[o.id] = Object.assign({}, data.stages[o.id], { [stage + '_at']: at });
  enqueue({ type: 'order_status', order_id: o.id, stage, at, label: o.client });
  toast(stage === 'go' ? 'Логист видит: вы едете к клиенту' : 'Логист видит: вы на месте');
  render();
  sync();
}
function hhmm(iso) {
  return iso ? new Date(iso).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }) : '';
}
function orderCard(o, i, today) {
  const st = stageOf(o);
  const first = i === 0;
  const stageBtn = !st.go_at ? el('button', { class: 'stage', id: first ? 'stage-go' : null, onclick: () => setStage(o, 'go') }, icon('route'), 'Еду к клиенту')
    : (!st.here_at ? el('button', { class: 'stage', id: first ? 'stage-here' : null, onclick: () => setStage(o, 'here') }, icon('check'), 'Я на месте') : null);
  return el('article', { class: 'order' + (first ? ' first' : '') },
    el('div', { class: 'num' }, first ? 'Следующий заказ' : (i + 1) + '-й по маршруту',
      st.here_at ? el('span', { class: 'chip here' }, 'на месте с ' + hhmm(st.here_at)) : (st.go_at ? el('span', { class: 'chip go' }, 'в пути с ' + hhmm(st.go_at)) : null)),
    el('div', { class: 'head' }, el('span', { class: 'client' }, o.client), el('span', { class: 'lit' }, fmt(o.liters) + ' л')),
    o.address ? el('div', { class: 'addr' }, o.address) : null,
    (o.day !== today || orderNote(o)) ? el('div', { class: 'meta' }, (o.day !== today ? 'На ' + o.day.split('-').reverse().join('.') + '. ' : '') + orderNote(o)) : null,
    o.phone ? el('div', { class: 'phone-text' }, o.phone) : null,
    o.pass_from ? el('div', { class: 'passed' }, 'Передал ' + o.pass_from + (o.pass_note ? ': ' + o.pass_note : '')) : null,
    o.private ? el('div', { class: 'pay' }, 'Частное лицо: возьмите оплату') : null,
    (phonesOf(o).length || canRoute(o)) ? el('div', { class: 'acts go' },
      phonesOf(o).length ? el('button', { class: 'call', onclick: () => callClient(o) }, icon('phone'), 'Позвонить') : null,
      canRoute(o) ? el('button', { class: 'nav', onclick: () => chooseNavigator([o]) }, icon('route'), 'Маршрут') : null) : null,
    first && stageBtn ? el('div', { class: 'acts one' }, stageBtn) : null,
    el('div', { class: 'acts' },
      el('button', { class: 'quiet fail', onclick: () => sheet(o.client + ': что случилось?', [
        ['pick-pass', 'Передать другому водителю', () => passOrder(o)],
        ['pick-fail', 'Не получилось слить газ', () => failOrder(o)]]) }, 'Не могу'),
      el('button', { class: 'main order-done', onclick: () => { if (vehicleReady()) { orderForUnload = o; screen = 'unload'; render(); } } }, icon('check'), 'Слил газ')));
}
function orderList() {
  const orders = activeOrders();
  if (!orders.length) {
    return el('div', { class: 'empty-card' }, el('b', null, 'Заказов нет'), 'Когда логист назначит заказ, придёт уведомление.');
  }
  const today = localDate();
  const onMap = orders.filter((o) => o.lat !== null && o.lat !== undefined);
  const rest = orders.slice(1);
  return el('section', { id: 'orders' },
    orderCard(orders[0], 0, today),
    onMap.length > 1 ? el('button', { class: 'nav', id: 'route-all', onclick: () => chooseNavigator(onMap) }, icon('route'), `Весь маршрут (${onMap.length} точ.)`) : null,
    rest.length ? el('details', { class: 'more', id: 'more-orders', open: data.moreOpen ? true : null, ontoggle: (e) => { data.moreOpen = e.target.open; saveData(); } },
      el('summary', null, 'Дальше: ' + rest.length + ' ' + plural(rest.length, 'заказ', 'заказа', 'заказов') + ', ' + fmt(rest.reduce((a, o) => a + o.liters, 0)) + ' л'),
      rest.map((o, i) => orderCard(o, i + 1, today))) : null);
}
function plural(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  return m10 === 1 && m100 !== 11 ? one : (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? few : many);
}
// Телефон заявки из amoCRM показывается кнопкой звонка; в примечании он только для старых версий приложения
function orderNote(o) {
  const note = o.note || '';
  return o.phone && note.startsWith('Тел.: ' + o.phone) ? note.slice(('Тел.: ' + o.phone).length).replace(/^\.\s*/, '') : note;
}
// ---- звонок клиенту и маршрут в Яндекс Навигаторе или Яндекс Картах
const hasPoint = (o) => o.lat !== null && o.lat !== undefined && o.lon !== null && o.lon !== undefined;
const canRoute = (o) => hasPoint(o) || !!(o.address || '').trim();
function phonesOf(o) {
  return (o.phone || '').split(',').map((x) => x.trim()).filter((x) => x.replace(/\D/g, '').length >= 5);
}
function dial(number) {
  const tel = number.replace(/[^\d+]/g, '');
  try { if (native && native.dial) { native.dial(tel); return; } } catch (e) { /* нет моста */ }
  location.href = 'tel:' + tel;
}
function sheet(title, options) {
  const close = () => overlay.replaceChildren();
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true', onclick: (e) => { if (e.target === e.currentTarget) close(); } },
    el('div', { class: 'sheet' }, el('p', null, title),
      options.map(([id, label, act]) => el('button', { id, class: 'pick-app', onclick: () => { close(); act(); } }, label)),
      el('button', { class: 'quiet', onclick: close }, 'Отмена'))));
}
function callClient(o) {
  const list = phonesOf(o);
  if (list.length === 1) { dial(list[0]); return; }
  sheet('Позвонить: ' + o.client, list.map((x, i) => ['call-' + i, x, () => dial(x)]));
}
function chooseNavigator(list) {
  const title = list.length === 1 ? 'Маршрут: ' + list[0].client : `Маршрут через ${list.length} точ.`;
  sheet(title, [['route-navi', 'Яндекс Навигатор', () => openNavigator(list, 'navi')],
    ['route-maps', 'Яндекс Карты', () => openNavigator(list, 'maps')]]);
}
function openNavigator(list, app) {
  // Точки в порядке объезда, который рассчитал логист; маршрут строится от текущего места водителя.
  // Без координат — по адресу: Навигатор и Карты сами найдут его.
  const withPoints = list.filter(hasPoint);
  const points = withPoints.slice(0, 50).map((o) => `${o.lat},${o.lon}`).join('~');
  const text = withPoints.length ? '' : (list[0].address || '').trim().slice(0, 300);
  const fromPt = here && Date.now() - here.at < 15 * 60000 ? `${here.lat.toFixed(6)},${here.lon.toFixed(6)}` : '';
  try {
    if (native && native.routeFrom) { native.routeFrom(app || 'maps', fromPt, points, text); return; }
    if (native && native.route) { native.route(app || 'maps', points, text); return; }
    if (points && native && native.openRoute) { native.openRoute(points); return; }
  } catch (e) { /* нет моста */ }
  const from = here && Date.now() - here.at < 15 * 60000 ? `${here.lat.toFixed(6)},${here.lon.toFixed(6)}` : '';
  if (!points) {                       // нет координат: Карты по одному адресу маршрут не строят — показываем место
    window.open('https://yandex.ru/maps/?text=' + encodeURIComponent(text), '_blank');
    return;
  }
  window.open(`https://yandex.ru/maps/?rtext=${from}~${points}&rtt=auto`, '_blank');
}
// передать заказ другому водителю: кому и почему; заказ уходит ему в приложение, логист видит в уведомлениях
function passOrder(o) {
  const list = me().colleagues || [];
  if (!list.length) { toast('Нет других водителей с приложением'); return; }
  const who = el('select', { id: 'pass-driver' }, el('option', { value: '' }, 'Выберите водителя'), list.map((d) => el('option', { value: d.id }, d.name)));
  const note = el('textarea', { id: 'pass-comment', rows: 3, maxlength: 300, placeholder: 'Например: сломалась машина, не успеваю, ему по пути' });
  const error = el('div', { class: 'error', role: 'alert' });
  who.addEventListener('change', () => { error.textContent = ''; });
  const close = () => overlay.replaceChildren();
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, el('div', null,
    el('p', null, el('b', null, 'Передать заказ: ' + o.client), el('br'), fmt(o.liters) + ' л'),
    el('label', { for: 'pass-driver' }, 'Кому'), who,
    el('label', { for: 'pass-comment' }, 'Комментарий'), note, error,
    el('div', { class: 'twin' },
      el('button', { class: 'quiet', onclick: close }, 'Отмена'),
      el('button', { class: 'main', id: 'pass-send', onclick: () => {
        const to = list.find((d) => String(d.id) === who.value);
        if (!to) { error.textContent = 'Выберите, кому передать заказ.'; return; }
        enqueue({ type: 'order_pass', id: uuid(), order_id: o.id, to_driver_id: to.id, to_name: to.name, comment: note.value.trim(),
          at: new Date().toISOString(), label: o.client });
        close(); toast('Заказ передан: ' + to.name); render(); sync();
      } }, 'Передать')))));
}
function failOrder(o) {
  const reason = el('input', { id: 'fail-reason', maxlength: 200 });
  const error = el('div', { class: 'error', role: 'alert' });
  const close = () => overlay.replaceChildren();
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, el('div', null,
    el('p', null, `Почему не получилось слить газ: ${o.client}?`),
    el('label', { for: 'fail-reason' }, 'Причина'), reason, error,
    el('div', { class: 'twin' },
      el('button', { class: 'quiet', onclick: close }, 'Отмена'),
      el('button', { class: 'main', id: 'fail-send', onclick: () => {
        if (!reason.value.trim()) { error.textContent = 'Напишите причину: её увидит логист.'; return; }
        enqueue({ type: 'order_fail', order_id: o.id, reason: reason.value.trim(), at: new Date().toISOString(), label: o.client });
        close(); toast('Логист увидит, что заказ не выполнен'); render(); sync();
      } }, 'Отправить логисту')))));
  reason.focus();
}

function renderUnload(u) {
  const canDelete = dayOf(u) === localDate() && u.invoice !== 'done';
  return el('article', { class: 'trip' + (u.pending ? ' pending' : '') },
    el('div', { class: 'top2' }, el('span', null, u.client), el('b', null, fmt(u.liters) + ' л')),
    el('div', { class: 'meta' }, u.plate + (u.trailer ? ' + ' + u.trailer : '') + (u.paid === 'yes' ? '. Оплачено' : (u.paid === 'no' ? '. Не оплачено' : '')) + (u.comment ? '. ' + u.comment : '')),
    u.lpg_pct !== null && u.lpg_pct !== undefined ? el('div', { class: 'meta lpg' }, 'В цистерне после выгрузки: ' + fmt(u.lpg_pct) + ' % (датчик)') : null,
    el('div', { class: 'act' },
      el('span', { class: 'meta' }, u.pending ? 'Ждёт связи' : ''),
      canDelete ? el('button', {
        class: 'small quiet',
        onclick: () => ask(`Удалить выгрузку ${u.client}, ${fmt(u.liters)} л?`, 'Удалить', () => deleteUnload(u)),
      }, 'Удалить') : null));
}

// ----- дозаправка цистерны газом в пути -----
function refuelsFor(day) {
  const known = new Set((me().refuels || []).map((r) => r.id));
  const pending = data.queue.filter((op) => op.type === 'refuel' && !known.has(op.id))
    .map((op) => ({ id: op.id, plate: op.plate, station: op.station_label, liters: op.liters, tonnes: op.tonnes, ts: op.at, comment: op.comment,
      pending: true }));
  const list = pending.concat(me().refuels || []).filter((r) => localDate(new Date(r.ts)) === day)
    .sort((a, b) => (new Date(a.ts) < new Date(b.ts) ? 1 : -1));
  const dens = me().density || 0.55;
  return { list, total: list.reduce((sum, r) => sum + Math.round(r.liters * 100), 0) / 100,
    tonnes: Math.round(list.reduce((sum, r) => sum + (r.tonnes || r.liters * dens / 1000), 0) * 1000) / 1000 };
}

// ----- заправка машины топливом (дизель): литры, сумма, фото чека — механик видит по машинам за месяц
function fuelsFor(day) {
  const known = new Set((me().fuels || []).map((r) => r.id));
  const pending = data.queue.filter((op) => op.type === 'fuel' && !known.has(op.id))
    .map((op) => ({ id: op.id, plate: op.plate, liters: op.liters, ts: op.at, pending: true }));
  const list = pending.concat(me().fuels || []).filter((r) => localDate(new Date(r.ts)) === day)
    .sort((a, b) => (new Date(a.ts) < new Date(b.ts) ? 1 : -1));
  return { list, total: list.reduce((sum, r) => sum + Math.round(r.liters * 100), 0) / 100 };
}
// ----- заявки механику: что не так с машиной; механик ставит ✅, водитель это видит
function myIssues() {
  const known = new Set((me().issues || []).map((r) => r.id));
  const pending = data.queue.filter((op) => op.type === 'issue' && !known.has(op.id))
    .map((op) => ({ id: op.id, plate: op.plate, text: op.text, created: op.at, pending: true }));
  return pending.concat(me().issues || []);
}
function issueStrip() {
  const open = myIssues().filter((i) => !i.done_at).length;
  return el('button', { class: 'daystrip issue-strip', id: 'open-issues', onclick: () => { if (vehicleReady()) { screen = 'issue'; render(); } } },
    el('span', null, 'Механику', el('small', null, open ? 'ждут ремонта: ' + open : 'перегорела лампочка, что-то стучит — напишите')),
    el('b', null, icon('wrench')));
}
function renderIssueForm() {
  const error = el('div', { class: 'error', role: 'alert', id: 'issue-error' });
  const txt = el('textarea', { id: 'issue-text', rows: 3, maxlength: 500, placeholder: 'Например: перегорела лампочка ближнего света слева' });
  let photo = '';
  txt.addEventListener('input', () => { error.textContent = ''; });
  const form = el('form', {
    id: 'issue-form',
    onsubmit: (event) => {
      event.preventDefault();
      const t = txt.value.trim();
      if (t.length < 3) { error.textContent = 'Напишите, что случилось или что заменить.'; return; }
      enqueue({ type: 'issue', id: uuid(), plate: data.plate, text: t, at: new Date().toISOString(), photo });
      toast('Отправлено механику');
      render();
      sync();
    },
  },
  el('div', { class: 'target' }, el('b', null, 'Что не так с машиной'), el('div', null, data.plate)),
  el('label', { for: 'issue-text' }, 'Что случилось или что заменить'), txt,
  el('label', null, 'Фото, если нужно'),
  photoField((v) => { photo = v; }, { id: 'issue-photo', what: 'поломки', button: 'Сфотографировать' }),
  error);
  const list = myIssues();
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('solo', el('h1', null, 'Механику'), form,
      list.length ? [el('h2', null, 'Мои заявки'), list.map((i) => el('article', { class: 'trip issue' + (i.done_at ? ' done' : '') + (i.pending ? ' pending' : ''), 'data-issue': i.id },
        el('div', { class: 'top2' }, el('span', null, i.text), el('b', { class: 'st' }, i.done_at ? '✅ Сделано' : i.pending ? 'Ждёт связи' : 'Ждёт')),
        i.parts ? el('div', { class: 'meta parts-state' }, 'Механик: ' + i.parts) : null,
        el('div', { class: 'meta' }, i.plate + ' · ' + new Date(i.created).toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit' })
          + (i.done_at ? ' · ' + (i.done_by || 'механик') + (i.done_note ? ': ' + i.done_note : '') : ''))))] : null),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'issue-form', id: 'save-issue' }, icon('wrench'), 'Отправить механику')));
}

// ----- загрузка газа на базе без весов: водитель вносит килограммы, остаток базы уменьшается
const canReturn = () => Array.isArray(me().base_returns);       // сервер ещё не обновлён — кнопки «Слил на базу» нет
function baseLoadsFor(day, back) {
  const sent = (back ? me().base_returns : me().base_loads) || [];
  const known = new Set(sent.map((r) => r.id));
  const pending = data.queue.filter((op) => op.type === (back ? 'base_return' : 'base_load') && !known.has(op.id))
    .map((op) => ({ id: op.id, plate: op.plate, tonnes: op.tonnes, base: op.base_label, ts: op.at, pending: true }));
  const list = pending.concat(sent).filter((r) => localDate(new Date(r.ts)) === day)
    .sort((a, b) => (new Date(a.ts) < new Date(b.ts) ? 1 : -1));
  return { list, total: Math.round(list.reduce((sum, r) => sum + (r.tonnes || 0), 0) * 1000) / 1000 };
}
// back — слил газ из цистерны обратно на базу: это не продажа, остаток базы увеличится
function renderBaseLoadForm(back) {
  const all = me().bases || [];
  const bases = all.filter((b) => back || !b.scale);
  const scaled = back ? [] : all.filter((b) => b.scale);
  const error = el('div', { class: 'error', role: 'alert', id: 'baseload-error' });
  const base = el('select', { id: 'load-base' }, bases.map((b) => el('option', { value: b.id }, b.name)));
  const kg = el('input', { id: 'load-tonnes', inputmode: 'none', autocomplete: 'off', class: 'big-num' });
  const comment = el('input', { id: 'load-comment', maxlength: 200 });
  kg.addEventListener('input', () => { error.textContent = ''; });
  const form = el('form', {
    id: 'baseload-form',
    onsubmit: (event) => {
      event.preventDefault();
      const b = bases.find((x) => String(x.id) === base.value);
      const value = Number(kg.value.replace(',', '.').trim());
      if (!b) { error.textContent = 'Выберите базу.'; return; }
      if (!Number.isFinite(value) || value <= 0) { error.textContent = back ? 'Укажите, сколько тонн газа слили.' : 'Укажите, сколько тонн газа залили.'; return; }
      if (value > 60) { error.textContent = 'Слишком большое значение: не больше 60 т.'; return; }
      const dens = me().density || 0.55;
      const t = Math.round(value * 1000) / 1000;
      enqueue({ type: back ? 'base_return' : 'base_load', id: uuid(), plate: data.plate, trailer: data.trailer, base_id: b.id, base_label: b.name,
        tonnes: t, liters: Math.round(t * 1000 / dens), at: new Date().toISOString(), comment: comment.value.trim() });
      screen = 'main';
      toast((back ? 'Слив на базу записан: ' : 'Загрузка записана: ') + fmt(t) + ' т');
      render();
      sync();
    },
  },
  el('div', { class: 'target' }, el('b', null, back ? 'Газ из цистерны на базу' : 'Газ в цистерну на базе'), el('div', null, data.plate + (data.trailer ? ' + ' + data.trailer : ''))),
  bases.length ? [el('label', { for: 'load-base' }, 'На какой базе'), base] : el('p', { class: 'hint' }, back ? 'Логист ещё не добавил базы.' : 'Нет баз без весов.'),
  scaled.length ? el('p', { class: 'hint' }, 'На базе ' + scaled.map((b) => b.name).join(', ') + ' весы АвтоВес: там взвесьтесь при въезде и выезде, загрузка запишется сама.') : null,
  el('label', { for: 'load-tonnes' }, back ? 'Сколько газа слили, тонн' : 'Сколько газа залили, тонн'), kg,
  numberPad(kg, back && leftInTank() > 0 ? [['Весь остаток: ' + fmt(Math.round(leftInTank() * (me().density || 0.55)) / 1000) + ' т', Math.round(leftInTank() * (me().density || 0.55)) / 1000, 'all-back']] : [], [['−1 т', -1], ['+1 т', 1], ['−0,1', -0.1], ['+0,1', 0.1]]),
  el('label', { for: 'load-comment' }, 'Комментарий, если нужен'), comment,
  error);
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('solo', el('h1', null, back ? 'Слив на базу' : 'Загрузка на базе'), form),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'baseload-form', id: 'save-baseload', disabled: !bases.length }, icon('check'), back ? 'Записать слив на базу' : 'Записать загрузку')));
}

// ----- танк-контейнеры: водитель тягача выбирает номер и отмечает, кто привёз или увёз
let boxKind = 'in';
// записи с учётом тех, что ещё не ушли на сервер
function boxMoves() {
  const sent = me().container_moves || [];
  const known = new Set(sent.map((m) => m.op_id));
  const gone = new Set(data.queue.filter((op) => op.type === 'container_delete').map((op) => op.id));
  // новые — первыми; записи одной секунды остаются в том порядке, в каком их сделали
  return data.queue.filter((op) => op.type === 'container' && !known.has(op.id)).reverse()
    .map((op) => ({ op_id: op.id, number: op.number, kind: op.kind, base_id: op.base_id, base: op.base_label, driver: op.driver_name, plate: op.plate,
      ts: localStamp(op.at), t: op.tonnes === null ? null : op.tonnes, mine: true, pending: true }))
    .concat(sent.map((m) => ({ ...m, mine: m.by_driver_id === session.driver.id }))).filter((m) => !gone.has(m.op_id))
    .sort((a, b) => (a.ts === b.ts ? 0 : a.ts < b.ts ? 1 : -1));
}
const localStamp = (iso) => { const d = new Date(iso); return localDate(d) + 'T' + d.toTimeString().slice(0, 8); };
function boxes() {
  const gone = new Set(data.queue.filter((op) => op.type === 'container_delete').map((op) => op.id));
  const all = new Map((me().containers || []).map((c) => [c.number, { number: c.number, id: c.id, last: c.last && gone.has(c.last.op_id) ? null : c.last }]));
  for (const m of boxMoves().reverse()) {
    if (!all.has(m.number) && !m.pending) continue;            // убран логистом из списка
    const c = all.get(m.number) || { number: m.number, last: null };
    if (!c.last || c.last.ts <= m.ts) c.last = m;
    all.set(m.number, c);
  }
  return [...all.values()].sort((a, b) => (a.number < b.number ? -1 : 1));
}
const boxPlace = (c) => (!c.last ? 'ещё не возили' : c.last.kind === 'in' ? 'база ' + c.last.base + ', привёз ' + c.last.driver : 'в пути, увёз ' + c.last.driver);
const boxTime = (ts) => new Date(ts).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
function boxStrip() {
  if (!isTractor() || !Array.isArray(me().containers)) return null;
  const mine = boxes().filter((c) => c.last && c.last.kind === 'out' && c.last.driver === session.driver.name);
  return el('button', { class: 'daystrip issue-strip', id: 'open-boxes', onclick: () => { screen = 'containers'; render(); } },
    el('span', null, 'Контейнеры', el('small', null, mine.length ? 'за вами: ' + mine.map((c) => c.number).join(', ') : 'кто привёз, кто увёз')), el('b', null, icon('trip')));
}
function renderContainers() {
  const list = boxes(), moves = boxMoves();
  const open = (kind) => { boxKind = kind; screen = 'container'; render(); };
  const drop = (m) => ask(`Удалить запись: ${m.number}, ${m.kind === 'in' ? 'привёз' : 'увёз'} ${m.driver}?`, 'Удалить', () => {
    // саму запись из очереди не убираем: она могла уже уйти. Сервер примет её и сразу удалит
    enqueue({ type: 'container_delete', id: m.op_id, label: m.number });
    render(); sync();
  });
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('has-dock',
      el('h1', null, 'Контейнеры'), el('p', null),
      list.length ? list.map((c) => el('article', { class: 'trip', 'data-box': c.number },
        el('div', { class: 'top2' }, el('span', null, c.number), el('b', null, c.last && c.last.t !== null && c.last.t !== undefined ? (c.last.t ? fmt(c.last.t) + ' т' : 'пустой') : '')),
        el('div', { class: 'meta' }, boxPlace(c) + (c.last ? ', ' + boxTime(c.last.ts) : ''))))
        : el('p', { class: 'empty' }, 'Контейнеров пока нет. Нажмите «Привёз» и впишите номер.'),
      moves.length ? el('h2', null, 'Кто привёз и кто увёз') : null,
      moves.slice(0, 40).map((m) => el('article', { class: 'trip box-move' + (m.pending ? ' pending' : '') },
        el('div', { class: 'top2' }, el('span', null, (m.kind === 'in' ? 'Привёз ' : 'Увёз ') + m.driver), el('b', null, m.number)),
        el('div', { class: 'meta' }, boxTime(m.ts) + ', база ' + m.base + (m.t ? ', газ ' + fmt(m.t) + ' т' : m.t === 0 ? ', пустой' : '') + (m.pending ? '. Ждёт связи' : '')),
        m.mine && m.ts.slice(0, 10) === localDate() ? el('div', { class: 'act' }, el('span', null), el('button', { class: 'small quiet', onclick: () => drop(m) }, 'Удалить')) : null))),
    dock(true, el('div', { class: 'twin' },
      el('button', { class: 'main', id: 'box-in', onclick: () => open('in') }, 'Привёз'),
      el('button', { class: 'main', id: 'box-out', onclick: () => open('out') }, 'Увёз'))));
}
// контрольная цифра в номере контейнера (ISO 6346): ловит опечатку в одной букве или цифре
function boxNumberOk(n) {
  if (!/^[A-Z]{4}\d{7}$/.test(n)) return true;
  let sum = 0;
  for (let i = 0; i < 10; i++) {
    const c = n.charCodeAt(i);
    const v = c < 58 ? c - 48 : (c - 55) + Math.floor((c - 56) / 10);
    sum += v * 2 ** i;
  }
  return sum % 11 % 10 === Number(n[10]);
}
const boxNorm = (v) => v.toUpperCase().replace(/[АВЕКМНОРСТУХ]/g, (c) => 'ABEKMHOPCTYX'['АВЕКМНОРСТУХ'.indexOf(c)]).replace(/[^0-9A-ZЁА-Я]/g, '');
function renderContainerForm() {
  const come = boxKind === 'in';
  const bases = me().bases || [];
  const error = el('div', { class: 'error', role: 'alert', id: 'box-error' });
  const base = el('select', { id: 'box-base' }, bases.map((b) => el('option', { value: b.id }, b.name)));
  const pick = el('select', { id: 'box-number' });
  const own = el('input', { id: 'box-new', maxlength: 20, autocapitalize: 'characters', autocomplete: 'off', placeholder: 'например, TCNU 123456 7' });
  const ownHint = el('p', { class: 'hint', id: 'box-hint' });
  const ownWrap = el('div', null, el('label', { for: 'box-new' }, 'Номер контейнера'), own, ownHint);
  const who = el('select', { id: 'box-driver' }, el('option', { value: session.driver.id }, session.driver.name + ' (я)'),
    (me().colleagues || []).map((c) => el('option', { value: c.id }, c.name)));
  const gas = el('input', { id: 'box-tonnes', inputmode: 'none', autocomplete: 'off', class: 'big-num' });
  const quick = el('div');
  const comment = el('input', { id: 'box-comment', maxlength: 200 });
  // увозят то, что стоит на этой базе; привозят то, чего на ней ещё нет
  const fill = () => {
    const here = (c) => !!c.last && c.last.kind === 'in' && String(c.last.base_id) === base.value;
    const all = boxes();
    const fit = all.filter((c) => here(c) !== come), rest = all.filter((c) => here(c) === come);
    const opt = (c) => el('option', { value: c.number }, c.number);
    pick.replaceChildren(el('option', { value: '' }, 'Выберите номер'), ...fit.map(opt),
      ...(rest.length ? [el('optgroup', { label: come ? 'Уже стоят на этой базе' : 'Числятся в другом месте' }, rest.map(opt))] : []),
      el('option', { value: '+' }, 'Другой номер…'));
    if (!all.length) pick.value = '+';
    changed();
  };
  const changed = () => {
    error.textContent = '';
    ownWrap.hidden = pick.value !== '+';
    const c = boxes().find((x) => x.number === pick.value);
    const t = c && c.last ? c.last.t : null;
    quick.replaceChildren(numberPad(gas, [['Пустой', 0, 'box-empty']].concat(t ? [[(c.last.kind === 'in' ? 'Как привезли: ' : 'Как увезли: ') + fmt(t) + ' т', t, 'box-same']] : []), [['−1 т', -1], ['+1 т', 1], ['−0,1', -0.1], ['+0,1', 0.1]]));
  };
  base.addEventListener('change', fill);
  pick.addEventListener('change', changed);
  own.addEventListener('input', () => { error.textContent = ''; ownHint.textContent = boxNumberOk(boxNorm(own.value)) ? '' : 'Похоже на опечатку: сверьте номер с контейнером.'; });
  gas.addEventListener('input', () => { error.textContent = ''; });
  const form = el('form', {
    id: 'box-form',
    onsubmit: (event) => {
      event.preventDefault();
      const b = bases.find((x) => String(x.id) === base.value);
      const number = pick.value === '+' ? boxNorm(own.value) : pick.value;
      const raw = gas.value.replace(',', '.').trim(), t = raw === '' ? null : Number(raw);
      if (!b) { error.textContent = 'Выберите базу.'; return; }
      if (!number) { error.textContent = 'Выберите номер контейнера.'; return; }
      if (number.length < 4 || number.length > 15 || !/\d/.test(number)) { error.textContent = 'Проверьте номер: от 4 до 15 букв и цифр.'; return; }
      if (t !== null && !(t >= 0 && t <= 40)) { error.textContent = 'Газ в контейнере: от 0 до 40 т.'; return; }
      const mine = who.value === String(session.driver.id);
      enqueue({ type: 'container', id: uuid(), number, kind: boxKind, base_id: b.id, base_label: b.name, driver_id: Number(who.value),
        driver_name: mine ? session.driver.name : who.selectedOptions[0].textContent, plate: mine ? data.plate : '', tonnes: t, comment: comment.value.trim(), at: new Date().toISOString() });
      screen = 'containers';
      toast('Записано: ' + number + (come ? ' привезён' : ' увезён'));
      render();
      sync();
    },
  },
  bases.length ? [el('label', { for: 'box-base' }, come ? 'На какую базу привезли' : 'С какой базы увезли'), base] : el('p', { class: 'hint' }, 'Логист ещё не добавил базы.'),
  el('label', { for: 'box-number' }, 'Контейнер'), pick, ownWrap,
  el('label', { for: 'box-driver' }, come ? 'Кто привёз' : 'Кто увёз'), who,
  el('label', { for: 'box-tonnes' }, 'Сколько газа в контейнере, тонн'), gas,
  el('p', { class: 'hint' }, 'Не знаете — оставьте пустым: посчитаем по весам, если контейнер взвешивали, или укажет логист.'),
  quick, el('label', { for: 'box-comment' }, 'Комментарий, если нужен'), comment, error);
  fill();
  show(
    topBar(() => { screen = 'containers'; render(); }),
    page('solo', el('h1', null, come ? 'Привёз контейнер' : 'Увёз контейнер'), form),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'box-form', id: 'save-box', disabled: !bases.length }, icon('check'), 'Записать')));
}

function renderFuelForm() {
  const error = el('div', { class: 'error', role: 'alert', id: 'fuel-error' });
  const liters = el('input', { id: 'fuel-liters', inputmode: 'none', autocomplete: 'off', class: 'big-num' });
  const comment = el('input', { id: 'fuel-comment', maxlength: 200 });
  let photo = '';
  liters.addEventListener('input', () => { error.textContent = ''; });
  const form = el('form', {
    id: 'fuel-form',
    onsubmit: (event) => {
      event.preventDefault();
      const value = Number(liters.value.replace(',', '.').trim());
      if (!Number.isFinite(value) || value <= 0) { error.textContent = 'Укажите, сколько литров топлива заправили.'; return; }
      if (value > 2000) { error.textContent = 'Слишком большое значение: не больше 2000 л.'; return; }
      if (!photo) { error.textContent = 'Сфотографируйте чек.'; return; }
      enqueue({ type: 'fuel', id: uuid(), plate: data.plate, liters: Math.round(value * 100) / 100,
        at: new Date().toISOString(), comment: comment.value.trim(), photo });
      screen = 'main';
      toast('Заправка топливом записана');
      render();
      sync();
    },
  },
  el('div', { class: 'target' }, el('b', null, 'Топливо в бак'), el('div', null, data.plate)),
  el('label', { for: 'fuel-liters' }, 'Сколько топлива заправили, литров'), liters,
  numberPad(liters, [], [['−50', -50], ['+50', 50], ['−10', -10], ['+10', 10]]),
  el('label', null, 'Чек'),
  photoField((v) => { photo = v; error.textContent = ''; }, { id: 'fuel-photo', what: 'чека', button: 'Сфотографировать чек' }),
  el('label', { for: 'fuel-comment' }, 'Комментарий, если нужен'), comment,
  error);
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('solo', el('h1', null, 'Заправка топливом'), form),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'fuel-form', id: 'save-fuel' }, icon('check'), 'Записать заправку')));
}
function renderRefuelForm() {
  const stations = me().stations || [];
  const error = el('div', { class: 'error', role: 'alert', id: 'refuel-error' });
  const station = el('select', { id: 'station' }, el('option', { value: '' }, stations.length ? 'Где дозаправились (если нужно)' : 'нет точек'),
    stations.map((st) => el('option', { value: st.id }, st.name + (st.address ? ' — ' + st.address : ''))));
  if (stations.length === 1) station.value = String(stations[0].id);
  const liters = el('input', { id: 'refuel-tonnes', inputmode: 'none', autocomplete: 'off', class: 'big-num' });
  const dens = me().density || 0.55;
  const inL = el('div', { class: 'hint', id: 'refuel-liters-hint' });
  let docPhoto = '';
  const comment = el('input', { id: 'refuel-comment', maxlength: 200 });
  // забыл записать сразу — можно указать, когда заправлялся (до 3 суток назад)
  const localIso = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  const when = el('input', { id: 'refuel-at', type: 'datetime-local', value: localIso(new Date()), max: localIso(new Date()),
    min: localIso(new Date(Date.now() - 3 * 86400000)) });
  liters.addEventListener('input', () => {
    error.textContent = '';
    const t = Number(liters.value.replace(',', '.'));
    inL.textContent = t > 0 ? '≈ ' + fmt(Math.round(t * 1000 / dens)) + ' л газа' : '';
  });
  const form = el('form', {
    id: 'refuel-form',
    onsubmit: (event) => {
      event.preventDefault();
      const st = stations.find((x) => String(x.id) === station.value);
      const value = Number(liters.value.replace(',', '.').trim());
      if (!Number.isFinite(value) || value <= 0) { error.textContent = 'Укажите, сколько тонн газа долили.'; return; }
      if (value > 100) { error.textContent = 'Слишком большое значение: не больше 100 т.'; return; }
      if (!docPhoto) { error.textContent = 'Сфотографируйте накладную.'; return; }
      const picked = when.value ? new Date(when.value) : new Date();
      if (isNaN(picked) || picked > new Date(Date.now() + 10 * 60000)) { error.textContent = 'Проверьте время заправки: оно не может быть позже, чем сейчас.'; return; }
      if (picked < new Date(Date.now() - 3 * 86400000)) { error.textContent = 'Заправку старше 3 суток внесёт логист.'; return; }
      const now = picked;
      enqueue({ type: 'refuel', id: uuid(), plate: data.plate, station_id: st ? st.id : null, station_label: st ? st.name : '',
        tonnes: Math.round(value * 1000) / 1000, liters: Math.round(value * 1000 / dens), at: now.toISOString(), comment: comment.value.trim(), doc_photo: docPhoto });
      screen = 'main';
      toast('Дозаправка записана');
      render();
      sync();
    },
  },
  el('div', { class: 'target' }, el('b', null, 'Газ в цистерну'), el('div', null, data.plate + (data.trailer ? ' + ' + data.trailer : ''))),
  el('label', { for: 'refuel-tonnes' }, 'Сколько газа долили в цистерну, тонн'), liters, inL,
  numberPad(liters, [], [['−1 т', -1], ['+1 т', 1], ['−0,1', -0.1], ['+0,1', 0.1]]),
  el('label', null, 'Накладная'),
  photoField((v) => { docPhoto = v; error.textContent = ''; }, { id: 'doc-photo', what: 'накладной', button: 'Сфотографировать накладную' }),
  stations.length ? [el('label', { for: 'station' }, 'Точка заправки'), station] : null,
  el('label', { for: 'refuel-at' }, 'Когда заправились (если забыли записать сразу — поменяйте)'), when,
  el('label', { for: 'refuel-comment' }, 'Комментарий, если нужен'), comment,
  error);
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('solo', el('h1', null, 'Дозаправка газом'), form),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'refuel-form', id: 'save-refuel' }, icon('check'), 'Записать дозаправку')));
}

function deleteUnload(u) {
  if (u.pending) {
    data.queue = data.queue.filter((op) => !(op.type === 'unload' && op.id === u.id));
    saveData();
  } else {
    enqueue({ type: 'delete', unload_id: u.id, label: `${u.client}, ${fmt(u.liters)} л` });
  }
  toast('Выгрузка удалена');
  render();
  sync();
}

function describeOp(op) {
  if (!op) return 'Запись';
  if (op.type === 'unload') return `Выгрузка ${op.client_label}, ${fmt(op.liters)} л`;
  if (op.type === 'order_fail') return `Отказ от заказа ${op.label}`;
  if (op.type === 'order_pass') return `Передача заказа ${op.label} водителю ${op.to_name}`;
  if (op.type === 'order_status') return `${op.stage === 'go' ? 'Еду к клиенту' : 'На месте'}: ${op.label}`;
  if (op.type === 'refuel') return `Дозаправка газом ${op.station_label}, ${op.tonnes ? fmt(op.tonnes) + ' т' : fmt(op.liters) + ' л'}`;
  if (op.type === 'fuel') return `Заправка топливом ${op.plate}, ${fmt(op.liters)} л`;
  if (op.type === 'day_close') return `Закрытие дня, машина ${op.plate}`;
  if (op.type === 'issue') return `Механику: ${op.plate}, «${op.text.slice(0, 40)}»`;
  if (op.type === 'base_load') return `Загрузка на базе ${op.base_label}, ${op.tonnes ? fmt(op.tonnes) + ' т' : fmt(op.kg) + ' кг'}`;
  if (op.type === 'base_return') return `Слив на базу ${op.base_label}, ${fmt(op.tonnes)} т`;
  if (op.type === 'container') return `Контейнер ${op.number}: ${op.kind === 'in' ? 'привёз' : 'увёз'} ${op.driver_name}`;
  if (op.type === 'container_delete') return `Удаление записи о контейнере ${op.label}`;
  return `Удаление выгрузки ${op.label}`;
}

function logout() {
  const text = data.queue.length
    ? `Не отправлено записей: ${data.queue.length}. Они сохранятся в телефоне и уйдут после входа под этим логином. Выйти?`
    : 'Выйти из приложения?';
  ask(text, 'Выйти', () => {
    session = null;
    save('av.session', null);
    notice = '';
    render();
  });
}

function renderVehicle() {
  const m = me();
  const choose = (kind, value) => {
    data[kind] = value;
    if (kind === 'plate' && (m.kinds || {})[value] !== 'tractor') data.trailer = '';
    data.box = false;
    data.picked = true;
    saveData();
    render();
    sync(true);          // остаток и датчик цистерны — уже для выбранной машины
  };
  const list = (kind, items) => items.map((p) => el('button', {
    class: 'pick' + (data[kind] === p ? ' on' : ''), onclick: () => choose(kind, p),
  }, plate(p), (m.tanks || {})[p] ? el('span', { class: 'cap' }, fmt(m.tanks[p]) + ' л') : null, data[kind] === p ? icon('check') : null));
  const ready = data.plate && !(needsTrailer() && !data.trailer);
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('solo',
      el('h1', null, 'На какой машине работаете?'),
      m.assigned ? el('p', { class: 'hint', id: 'assigned-hint' }, 'Логист назначил: ' + m.assigned.plate + (m.assigned.trailer ? ' + ' + m.assigned.trailer : '')) : null,
      el('p', null),
      m.plates.length ? list('plate', m.plates)
        : el('p', { class: 'empty' }, 'Списка машин пока нет. Нужна связь с сервером, а машины добавляет весовщик в справочник ТС.'),
      data.plate && m.trailers.length ? [el('h2', null, needsTrailer() ? 'Какой прицеп подцепили?' : 'Прицеп, если есть'),
        list('trailer', m.trailers),
        data.trailer ? el('button', { class: 'quiet', id: 'no-trailer', onclick: () => choose('trailer', '') }, 'Без прицепа') : null] : null,
      isTractor() && Array.isArray(m.containers) && !data.trailer ? el('button', { class: 'pick' + (data.box ? ' on' : ''), id: 'with-box', onclick: () => { data.box = !data.box; saveData(); render(); } },
        'Везу контейнер, без прицепа-цистерны', data.box ? icon('check') : null) : null),
    ready ? dock(true, el('button', { class: 'main', id: 'vehicle-done', onclick: () => { screen = 'main'; render(); } }, icon('check'), 'Готово')) : null,
  );
}

// ----- взвешивание -----
function updateLive() {
  const node = document.getElementById('live-weight');
  if (!node) return;
  const sc = me().scale || {};
  node.textContent = !online ? 'нет связи' : (!sc.connected ? 'весы не на связи' : fmt(sc.weight || 0) + ' кг');
  const hint = document.getElementById('live-hint');
  if (hint) hint.textContent = online && sc.connected ? (sc.stable ? 'Вес стабилен' : 'Вес меняется') : '';
}

function renderWeigh() {
  const leave = () => { screen = 'main'; weighResult = null; render(); sync(); };
  if (weighResult) {
    const r = weighResult;
    show(topBar(leave),
      page('has-dock',
        el('div', { class: 'done-mark' }, icon('check'), r.direction === 'arrival' ? 'Приезд записан' : 'Выезд записан'),
        el('div', { class: 'scale' }, el('div', { class: 'weight', id: 'fixed-weight' }, fmt(r.weight) + ' кг'),
          el('div', { class: 'meta' }, 'Можно съезжать с весов')),
        r.gas ? el('div', { class: 'info' }, 'Газа в машине по весам: ', el('b', null, fmt(r.gas.liters) + ' л'), r.gas.pct ? ' · ' + fmt(r.gas.pct) + ' %' : '') : null,
        r.gas && r.gas.over_l > 0 ? el('div', { class: 'overfill', id: 'overfill', role: 'alert' }, el('b', null, 'Цистерна переполнена'),
          `Можно не больше ${fmt(r.gas.max_pct)} %. Лишних примерно ${fmt(r.gas.over_l)} л: слейте их на базу и взвеситесь снова. Свяжитесь с логистом.`) : null,
        r.photo ? el('img', { class: 'photo', alt: 'Фото машины на весах', src: session.server + r.photo }) : null),
      dock(false, el('button', { class: 'main', id: 'weigh-done', onclick: leave }, 'Готово')),
      tabs('weigh'));
    return;
  }
  const error = el('div', { class: 'error', role: 'alert', id: 'weigh-error' });
  const buttons = [];
  const weigh = async (direction) => {
    if (weighBusy) return;
    weighBusy = true;
    buttons.forEach((b) => { b.disabled = true; });
    error.textContent = 'Ждём, пока вес успокоится…';
    try {
      weighResult = await authed('/api/app/weigh', {
        method: 'POST', timeout: 45000, body: { plate: data.plate, trailer: data.trailer, direction, container: !!data.box },
      });
      weighBusy = false;
      render();
      sync(true);
    } catch (err) {
      weighBusy = false;
      buttons.forEach((b) => { b.disabled = false; });
      if (err.status === 401) { sessionExpired(); return; }
      error.textContent = err.status ? err.message : 'Нет связи с сервером. Взвешивание работает только при связи.';
    }
  };
  buttons.push(
    el('button', { class: 'main', id: 'arrival', onclick: () => weigh('arrival') }, 'Приехал на базу'),
    el('button', { class: 'go', id: 'departure', onclick: () => weigh('departure') }, 'Уехал с базы'));
  show(topBar(leave),
    page('has-dock tall',
      el('h1', null, 'Взвешивание'),
      el('div', { class: 'scale' },
        el('div', { class: 'weight', id: 'live-weight' }, ''),
        el('div', { class: 'meta', id: 'live-hint' }, '')),
      el('p', { class: 'hint' }, 'Заедьте на весы, остановитесь и нажмите кнопку. Вес записывается с весов базы.'),
      error),
    dock(false, el('div', { class: 'weigh-btns' }, buttons)),
    tabs('weigh'));
  updateLive();
  sync(true);
  pollTimer = setInterval(() => { if (!weighBusy) sync(true); }, 3000);
}

// ----- выгрузка -----
// ---- своя цифровая клавиатура: крупные кнопки, без системной клавиатуры
function numberPad(input, quick, steps) {
  const put = (fn) => { input.value = fn(input.value); input.dispatchEvent(new Event('input')); };
  const key = (label, fn, cls) => el('button', { type: 'button', class: 'key' + (cls ? ' ' + cls : ''), 'aria-label': label === '⌫' ? 'Стереть' : null, onclick: () => put(fn) }, label);
  const digit = (d) => key(d, (v) => (v === '0' ? d : v + d));
  const num = (v) => Number(String(v).replace(',', '.')) || 0;
  const step = (n) => (v) => String(Math.max(0, Math.round((num(v) + n) * 100) / 100)).replace('.', ',');
  return el('div', { class: 'numpad' },
    quick && quick.length ? el('div', { class: 'chips quick' }, quick.map(([text, value, id]) => el('button', { type: 'button', id, onclick: () => put(() => String(value).replace('.', ',')) }, text))) : null,
    steps ? (steps.length ? el('div', { class: 'chips steps' }, steps.map(([text, n]) => el('button', { type: 'button', onclick: () => put(step(n)) }, text))) : null)
      : el('div', { class: 'chips steps' }, el('button', { type: 'button', id: 'minus-500', onclick: () => put(step(-500)) }, '−500'), el('button', { type: 'button', id: 'plus-500', onclick: () => put(step(500)) }, '+500'),
        el('button', { type: 'button', onclick: () => put(step(-100)) }, '−100'), el('button', { type: 'button', onclick: () => put(step(100)) }, '+100')),
    el('div', { class: 'keys' }, ['1', '2', '3', '4', '5', '6', '7', '8', '9'].map(digit),
      key(',', (v) => (v.includes(',') || v.includes('.') ? v : (v || '0') + ',')), digit('0'), key('⌫', (v) => v.slice(0, -1), 'erase')));
}
// ---- фото пломбы: сжимаем на телефоне до 1280 px, JPEG — уходит вместе с выгрузкой
function photoField(onChange, opt) {
  const o = Object.assign({ id: 'seal-photo', what: 'пломбы', button: 'Сфотографировать пломбу' }, opt || {});
  let current = '';
  const preview = el('div', { class: 'photo-preview', hidden: true });
  const file = el('input', { type: 'file', id: o.id + '-file', accept: 'image/*', capture: 'environment', hidden: true,
    onchange: async () => {
      const f = file.files && file.files[0];
      if (!f) return;
      try { current = await shrinkPhoto(f); } catch (e) { toast('Не удалось открыть фото'); return; }
      onChange(current);
      preview.hidden = false;
      preview.replaceChildren(el('img', { src: current, alt: 'Фото ' + o.what }),
        el('button', { type: 'button', class: 'small quiet', id: o.id + '-remove', onclick: () => { current = ''; onChange(''); preview.hidden = true; file.value = ''; } }, 'Убрать фото'));
    } });
  return el('div', { class: 'photo-field' }, file,
    el('button', { type: 'button', id: o.id, onclick: () => file.click() }, icon('camera'), o.button), preview);
}
function shrinkPhoto(fileObj) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(fileObj);
    const img = new Image();
    img.onload = () => {
      const k = Math.min(1, 1280 / Math.max(img.width, img.height));
      const canvas = document.createElement('canvas');
      canvas.width = Math.round(img.width * k); canvas.height = Math.round(img.height * k);
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
      URL.revokeObjectURL(url);
      resolve(canvas.toDataURL('image/jpeg', 0.72));
    };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('photo')); };
    img.src = url;
  });
}

function renderUnloadForm() {
  const NEW = '__new';
  const m = me();
  const tank = tankOf();
  const left = leftInTank();
  const recent = [];
  for (const u of m.unloads) {
    if (!recent.includes(u.client)) recent.push(u.client);
  }
  const clients = m.clients.slice().sort((a, b) => {
    const ra = recent.indexOf(a.name); const rb = recent.indexOf(b.name);
    if (ra !== rb && (ra < 0 || rb < 0)) return ra < 0 ? 1 : -1;
    if (ra !== rb) return ra - rb;
    return a.name.localeCompare(b.name, 'ru');
  });
  const error = el('div', { class: 'error', role: 'alert', id: 'unload-error' });
  const newName = el('input', { id: 'client-new', maxlength: 120 });
  const newWrap = el('div', { hidden: true }, el('label', { for: 'client-new' }, 'Название клиента'), newName);
  const select = el('select', {
    id: 'client',
    onchange: () => { newWrap.hidden = select.value !== NEW; if (!newWrap.hidden) newName.focus(); },
  },
  el('option', { value: '' }, 'Выберите клиента'),
  clients.map((c) => el('option', { value: c.id }, c.name)),
  el('option', { value: NEW }, 'Другой клиент'));
  const order = orderForUnload;
  const amount = el('input', { id: 'liters', inputmode: 'none', autocomplete: 'off', class: 'big-num', value: order ? String(order.liters) : '' });
  let sealPhoto = '';
  const comment = el('input', { id: 'comment', maxlength: 200 });
  // Пломба на ёмкости клиента и гарантийный талон — видит логист в отчёте и в заявке
  const seal = el('input', { id: 'seal', maxlength: 40, autocomplete: 'off', autocapitalize: 'characters' });
  const warranty = el('input', { type: 'checkbox', id: 'warranty' });
  // Цена за литр и как клиент оплатил: наличные / карта — деньги получены, по счёту — юрлицу, не оплатил — уведомление логисту
  const price = el('input', { id: 'unload-price', inputmode: 'decimal', autocomplete: 'off', placeholder: 'например, 32,50' });
  const sum = el('div', { class: 'hint', id: 'unload-sum' });
  // заказ прошлых дней: газ мог быть слит тогда, а не сегодня
  const old = !!order && order.day < localDate();
  const when = el('input', { id: 'unload-when', type: 'datetime-local', value: old ? order.day + 'T12:00' : '', max: localDate() + 'T23:59' });
  const recount = () => {
    const l = Number(amount.value.replace(',', '.')), p = Number(price.value.replace(',', '.'));
    sum.textContent = l > 0 && p > 0 ? 'Сумма: ' + fmt(Math.round(l * p * 100) / 100) + ' ₽' : '';
  };
  price.addEventListener('input', () => { recount(); error.textContent = ''; });
  amount.addEventListener('input', recount);
  const PAY = [['cash', 'Наличные'], ['card', 'Карта / перевод'], ['invoice', 'По счёту (безнал)'], ['unpaid', 'Не оплатил']];
  let pay = '';
  const payBox = el('div', { class: 'pay-pick', id: 'unload-pay', role: 'group', 'aria-label': 'Форма оплаты' },
    PAY.map(([id, label]) => el('button', { type: 'button', id: 'pay-' + id, 'data-pay': id, 'aria-pressed': 'false', onclick: () => {
      pay = id;
      error.textContent = '';
      payBox.querySelectorAll('button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.pay === pay)));
    } }, label)));
  const payWrap = el('div', { id: 'pay' }, el('label', { for: 'unload-price' }, 'Цена за литр, ₽'), price, sum,
    el('label', null, 'Форма оплаты'), payBox);
  const isPrivate = () => {
    if (order) return !!order.private;
    if (select.value === NEW) return true;
    const c = m.clients.find((x) => String(x.id) === select.value);
    return !!(c && c.private);
  };

  const store = (litersValue, clientId, label) => {
    const now = old ? new Date(when.value) : new Date();
    const op = {
      type: 'unload', id: uuid(), plate: data.plate, trailer: data.trailer, liters: litersValue,
      at: now.toISOString(), day: localDate(now), comment: comment.value.trim(), client_label: label,
      seal: seal.value.trim(), warranty: warranty.checked, seal_photo: sealPhoto || undefined,
    };
    if (clientId) op.client_id = clientId; else op.client_name = label;
    if (order) op.order_id = order.id;
    const cost = Number(price.value.replace(',', '.').trim());
    if (cost > 0) op.price = Math.round(cost * 100) / 100;
    if (pay) op.pay = pay;
    if (pay === 'cash' || pay === 'card') op.paid = true;
    else if (pay === 'unpaid') op.paid = false;
    enqueue(op);
    orderForUnload = null;
    selectedDate = op.day;
    screen = 'main';
    toast('Выгрузка записана');
    render();
    sync();
  };
  const form = el('form', {
    id: 'unload-form',
    onsubmit: (event) => {
      event.preventDefault();
      error.textContent = '';
      let clientId = null;
      let label;
      if (order) {
        clientId = order.client_id; label = order.client;
      } else if (select.value === NEW) {
        label = newName.value.trim();
        if (!label) { error.textContent = 'Укажите название клиента.'; return; }
      } else if (select.value) {
        const client = m.clients.find((c) => String(c.id) === select.value);
        clientId = client.id; label = client.name;
      } else {
        error.textContent = 'Выберите, кому слили газ.';
        return;
      }
      const value = Number(amount.value.replace(',', '.').trim());
      if (!Number.isFinite(value) || value <= 0) { error.textContent = 'Укажите, сколько литров слили.'; return; }
      if (old && (!when.value || new Date(when.value) > new Date())) { error.textContent = 'Укажите, когда слили газ: день и время.'; return; }
      if (value > 200000) { error.textContent = 'Слишком большое значение: не больше 200 000 л.'; return; }
      if (isPrivate() && !pay && (order || select.value !== NEW)) { error.textContent = 'Отметьте форму оплаты: оплатил ли клиент.'; return; }
      const cost = Number(price.value.replace(',', '.').trim());
      if (price.value.trim() && (!Number.isFinite(cost) || cost <= 0 || cost > 1000)) { error.textContent = 'Цена за литр: число от 0 до 1000 ₽.'; return; }
      if ((pay === 'cash' || pay === 'card') && !(cost > 0)) { error.textContent = 'Укажите цену за литр, ₽ — клиент заплатил на месте.'; return; }
      const rounded = Math.round(value * 100) / 100;
      const limit = old ? tank : left !== null ? left : tank;       // нынешний остаток к старой выгрузке не относится
      if (limit !== null && rounded > limit) {
        const what = left !== null && !old ? `остатка в цистерне по весам (${fmt(left)} л)` : `объёма цистерны (${fmt(tank)} л)`;
        ask(`${fmt(rounded)} л больше ${what}. Записать всё равно?`, 'Записать', () => store(rounded, clientId, label));
        return;
      }
      store(rounded, clientId, label);
    },
  },
  order ? el('div', { class: 'target' }, el('b', null, order.client), order.address ? el('div', null, order.address) : null, el('div', { class: 'lit' }, 'По заказу: ' + fmt(order.liters) + ' л'),
    old ? [el('label', { for: 'unload-when' }, 'Когда слили газ'), when, el('p', { class: 'hint' }, 'Заказ прошлых дней. Проверьте день: литры запишутся на него.')] : null)
    : [canReturn() ? el('button', { type: 'button', class: 'quiet', id: 'to-base', onclick: () => { screen = 'basereturn'; render(); } }, 'Слил на базу, а не клиенту') : null,
      el('label', { for: 'client' }, 'Кому слили'), select, newWrap],
  el('label', { for: 'liters' }, 'Сколько слили, литров'), amount,
  numberPad(amount, [order ? ['Как в заказе: ' + fmt(order.liters) + ' л', order.liters, 'as-order'] : null,
    left !== null && left > 0 ? ['Весь остаток: ' + fmt(left) + ' л', left, 'all-left'] : null].filter(Boolean)),
  payWrap,
  el('label', { for: 'seal' }, 'Номер пломбы'), seal,
  photoField((v) => { sealPhoto = v; }),
  el('label', { class: 'check-row', for: 'warranty' }, warranty, el('span', null, 'Гарантийный талон выдан')),
  el('label', { for: 'comment' }, 'Комментарий, если нужен'), comment,
  error);
  recount();
  show(
    topBar(() => { screen = 'main'; render(); }),
    page('solo', el('h1', null, order ? 'Выгрузка по заказу' : 'Новая выгрузка'), form),
    dock(true, order
      ? el('div', { class: 'dock-row done-row' },
        el('button', { class: 'main', type: 'submit', form: 'unload-form', id: 'save-unload' }, icon('check'), 'Заказ выполнен'),
        el('button', { type: 'button', id: 'unload-failed', class: 'quiet bad-btn', onclick: () => failOrder(order) }, 'Не получилось'))
      : el('button', { class: 'main', type: 'submit', form: 'unload-form', id: 'save-unload' }, icon('check'), 'Записать выгрузку')));
}

// ----- оформление: светлое, тёмное, для яркого солнца (выбор хранится в телефоне)
function applyTheme() {
  const t = load('av.theme', 'auto');
  const dark = t === 'dark' || (t === 'auto' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.classList.toggle('theme-dark', dark);
  document.documentElement.classList.toggle('theme-sun', t === 'sun');
}
applyTheme();
if (window.matchMedia) window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', applyTheme);
function themePicker() {
  const t = load('av.theme', 'auto');
  return el('div', { class: 'seg', id: 'theme', role: 'group', 'aria-label': 'Оформление' },
    [['auto', 'Как в телефоне'], ['light', 'Светлое'], ['dark', 'Тёмное'], ['sun', 'Для солнца']].map(([v, text]) =>
      el('button', { type: 'button', 'aria-pressed': t === v ? 'true' : 'false', 'data-theme': v, onclick: () => { save('av.theme', v); applyTheme(); render(); } }, text)));
}
// ----- итог смены: рейсы, слито, долито, что не отправлено
function shiftCard(day) {
  const ws = (me().weighings || []).filter((w) => localDate(new Date(w.ts)) === day);
  const u = dayTotals(day), r = refuelsFor(day);
  const unsent = data.queue.length;
  return el('section', { class: 'shift', id: 'shift' }, el('h2', null, day === localDate() ? 'Итог смены' : 'Итог дня'),
    el('div', { class: 'shift-grid' },
      el('div', null, el('b', null, String(ws.filter((w) => w.kind === 'departure').length)), el('span', null, 'выездов с базы')),
      el('div', null, el('b', null, fmt(u.total)), el('span', null, 'л слито, выгрузок: ' + u.list.length)),
      el('div', null, el('b', null, fmt(r.tonnes)), el('span', null, 'т газа долито')),
      el('div', null, el('b', null, fmt(fuelsFor(day).total)), el('span', null, 'л топлива заправлено')),
      el('div', { class: unsent ? 'bad' : '' }, el('b', null, String(unsent)), el('span', null, unsent ? 'не отправлено — нужна связь' : 'всё отправлено'))),
    day !== localDate() ? null
      : data.plate ? el('button', { class: 'main', id: 'close-day', onclick: closeDay }, icon('check'), 'Закрыть день')
        : data.dayClosed && localDate(new Date(data.dayClosed)) === day
          ? el('p', { class: 'hint', id: 'day-closed' }, 'День закрыт в ' + new Date(data.dayClosed).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }) + '. Машина свободна.') : null);
}
// закрыть день: водитель снимается с машины; завтра выбирает её сам или назначает логист
function closeDay() {
  const left = activeOrders().filter((o) => !o.day || o.day <= localDate()).length;
  ask(`Закрыть день и освободить машину ${data.plate}${data.trailer ? ' + ' + data.trailer : ''}?`
    + (left ? ` Невыполненных заказов: ${left}, они останутся за вами.` : ''), 'Закрыть день', () => {
    const at = new Date().toISOString();
    enqueue({ type: 'day_close', at, plate: data.plate });
    data.plate = '';
    data.trailer = '';
    data.box = false;
    data.picked = false;
    data.dayClosed = at;
    if (data.me) { data.me.assigned = null; data.me.road = null; }
    saveData();
    toast('День закрыт, машина свободна');
    render();
    sync();
  });
}

// ----- обновление приложения: сервер знает последнюю версию, приложение предлагает «Обновить» -----
let updateAsked = 0;
function myBuild() {
  try { if (native && native.appBuild) return Number(native.appBuild()) || 0; } catch (e) { /* нет моста */ }
  return Number(window.AVTOVES_BUILD) || 0;
}
async function checkUpdate(force) {
  const server = (session && session.server) || window.AVTOVES_SERVER && ((/^https?:/.test(window.AVTOVES_SERVER) ? '' : 'https://') + window.AVTOVES_SERVER);
  if (!server || !native || !native.installUpdate) return;
  try { if (native.fromPlay && native.fromPlay()) return; } catch (e) { /* нет моста */ }
  if (!force && Date.now() - updateAsked < 6 * 3600 * 1000) return;     // «Позже» — снова спросим через 6 часов
  let r;
  try { r = await api('/api/app/update', { server, timeout: 10000 }); } catch (e) { return; }
  const mine = myBuild();
  if (!r.build || !mine || r.build <= mine || overlay.childElementCount) return;
  updateAsked = Date.now();
  const close = () => overlay.replaceChildren();
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, el('div', { id: 'update-box' },
    el('p', null, el('b', null, 'Доступна новая версия АвтоВес' + (r.version ? ' ' + r.version : ''))),
    el('p', { class: 'hint' }, 'Обновление ставится поверх: вход, машина и неотправленные записи сохранятся.' + (r.size ? ' Размер ' + (Math.round(r.size / 104857.6) / 10) + ' МБ.' : '')),
    el('p', { class: 'hint', id: 'update-state' }),
    el('div', { class: 'twin' },
      el('button', { class: 'quiet', id: 'update-later', onclick: close }, 'Позже'),
      el('button', { class: 'main', id: 'update-now', onclick: (e) => {
        e.target.disabled = true;
        document.getElementById('update-state').textContent = 'Скачиваем…';
        native.installUpdate(server + r.url);
      } }, 'Обновить')))));
}
window.avtovesUpdateState = function (state) {
  const box = document.getElementById('update-state');
  const text = { downloading: 'Скачиваем… ход загрузки виден в шторке уведомлений.',
    install: 'Нажмите «Установить». Если Android попросит — разрешите установку из АвтоВес.',
    error: 'Не получилось скачать. Проверьте интернет и нажмите «Обновить» ещё раз.' }[state];
  if (box && text) box.textContent = text;
  const btn = document.getElementById('update-now');
  if (btn && state !== 'downloading') btn.disabled = false;
};

// ----- запуск -----
if (session) data = load(dataKey(), emptyData());
render();
if (session) { sync(); askPush(); }
setTimeout(() => checkUpdate(true), 1500);
setInterval(() => checkUpdate(false), 30 * 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) checkUpdate(false); });
window.addEventListener('online', () => sync());
document.addEventListener('visibilitychange', () => { if (!document.hidden && session && (session.staff || screen === 'main' || screen === 'day' || screen === 'containers')) sync(); });
setInterval(() => { if (session && (session.staff || screen === 'main' || screen === 'day' || screen === 'containers') && !overlay.childElementCount) sync(true); }, 60000);
// Кнопка «Назад» Android вызывает эту функцию из MainActivity.
window.avtovesBack = function () {
  if (tour) { tourBack(); return true; }
  if (overlay.childElementCount) { overlay.replaceChildren(); return true; }
  if (session && screen !== 'main' && !weighBusy) { screen = 'main'; weighResult = null; render(); return true; }
  return false;
};
