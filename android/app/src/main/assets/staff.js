'use strict';
// Экраны кладовщика и механика. Они входят в то же приложение своим логином; общие помощники — в app.js.
// Кладовщик: остатки на своих базах, приход газа в тоннах с фото накладной, отчёт за месяц в тоннах.
// Механик: машины с пробегом из Ставтрэка, работы ТО (скоро / пора), «ТО выполнено», топливо по машинам за месяц.

let staffBusy = false;
let staffError = '';
let staffMonth = '';          // месяц отчёта: задаётся при первом показе (localDate — из app.js)
let staffCar = null;          // госномер открытой машины у механика
let staffPlan = null;         // работа ТО, которую механик меняет (null — новая)

const isStore = () => session.staff.role === 'storekeeper';
const cache = () => (data.staffCache = data.staffCache || {});
const T3 = (v) => (v === null || v === undefined ? '—' : fmt(Math.round(v * 1000) / 1000) + ' т');

async function staffSync(quiet) {
  if (!session || !session.staff || staffBusy) return;
  if (!staffMonth) staffMonth = localDate().slice(0, 7);
  staffBusy = true;
  try {
    if (isStore()) {
      const [bases, month] = await Promise.all([authed('/api/logist/bases'), authed('/api/logist/bases/month-report?month=' + staffMonth)]);
      Object.assign(cache(), { bases, month });
    } else {
      const [cars, fuel] = await Promise.all([authed('/api/mech/vehicles'), authed('/api/mech/fuel?month=' + staffMonth)]);
      Object.assign(cache(), { cars, fuel });
    }
    cache().at = new Date().toISOString();
    online = true;
    staffError = '';
    saveData();
  } catch (err) {
    if (err.status === 401) { staffBusy = false; sessionExpired(); return; }
    online = false;
    staffError = err.status ? err.message : '';
  }
  staffBusy = false;
  // формы не перерисовываем, чтобы не потерять введённое
  if (!['st-receipt', 'm-plan'].includes(screen) && !overlay.childElementCount) render();
  maybeTour();
}

function staffTop(back) {
  if (back) return topBar(back);
  const c = cache();
  const line = !online ? 'Нет связи. Показаны данные от ' + (c.at ? new Date(c.at).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—')
    : (isStore() ? 'Кладовщик' : 'Механик');
  return el('div', { class: 'top' }, el('div', { class: 'who' }, el('b', null, session.staff.name),
    el('div', { class: 'state' + (online ? '' : ' off'), id: 'state' }, line)));
}
function staffTabs(active) {
  const items = isStore()
    ? [['st-main', 'trip', 'Приход'], ['st-month', 'day', 'Месяц']]
    : [['m-cars', 'trip', 'Машины'], ['m-parts', 'wrench', 'Запчасти'], ['m-fuel', 'fuel', 'Топливо'], ['st-more', 'day', 'Ещё']];
  if (isStore()) items.push(['st-more', 'scale', 'Ещё']);
  return el('nav', { class: 'tabs', 'aria-label': 'Разделы' }, el('div', null,
    items.map(([id, ico, label]) => el('button', { id: 'tab-' + id, 'aria-current': active === id ? 'page' : null, onclick: () => { screen = id; render(); } }, icon(ico), label))));
}
function promptBox(title, label, value, yes, onOk, mode) {
  const input = el('input', { id: 'prompt-input', value: value ?? '', inputmode: mode || 'decimal', autocomplete: 'off' });
  const error = el('div', { class: 'error', role: 'alert' });
  const close = () => overlay.replaceChildren();
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, el('div', null,
    el('p', null, el('b', null, title)), el('label', { for: 'prompt-input' }, label), input, error,
    el('div', { class: 'twin' }, el('button', { class: 'quiet', onclick: close }, 'Отмена'),
      el('button', { class: 'main', id: 'prompt-yes', onclick: async () => {
        try { await onOk(input.value.trim()); close(); } catch (err) { error.textContent = err.status ? err.message : 'Нет связи с сервером'; }
      } }, yes)))));
}
function monthSwitcher() {
  const shift = (n) => { const [y, m] = staffMonth.split('-').map(Number); const d = new Date(y, m - 1 + n, 1); staffMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`; staffSync(); };
  const [y, m] = staffMonth.split('-').map(Number);
  return el('div', { class: 'month-sw' }, el('button', { class: 'small quiet', 'aria-label': 'Предыдущий месяц', onclick: () => shift(-1) }, '‹'),
    el('b', { id: 'staff-month' }, new Date(y, m - 1, 1).toLocaleString('ru-RU', { month: 'long', year: 'numeric' })),
    el('button', { class: 'small quiet', 'aria-label': 'Следующий месяц', disabled: staffMonth >= localDate().slice(0, 7), onclick: () => shift(1) }, '›'));
}
function moreScreen() {
  show(staffTop(), page('has-dock',
    tourButton(),
    el('h2', null, 'Оформление'), themePicker(),
    el('h2', null, 'Учётная запись'),
    el('p', { class: 'hint' }, session.staff.name + ' · ' + (isStore() ? 'кладовщик' : 'механик')),
    el('button', { class: 'quiet', id: 'logout', onclick: logout }, 'Выйти из приложения')), staffTabs('st-more'));
}

function renderStaff() {
  if (!data) data = load(dataKey(), emptyData());
  if (!staffMonth) staffMonth = localDate().slice(0, 7);
  if (isStore()) {
    if (screen === 'st-receipt') return storeReceipt();
    if (screen === 'st-month') return storeMonth();
    if (screen === 'st-more') return moreScreen();
    screen = 'st-main';
    return storeMain();
  }
  // список машин мог сохраниться от прошлой версии приложения или сервера — без запчастей
  if (cache().cars) for (const v of cache().cars.vehicles) { v.parts = v.parts || []; v.repairs = v.repairs || []; v.parts_year_n = v.parts_year_n || 0; v.docs = v.docs || {}; }
  if (screen === 'm-car') return mechCar();
  if (screen === 'm-plan') return mechPlanForm();
  if (screen === 'm-fuel') return mechFuel();
  if (screen === 'm-parts') return mechParts();
  if (screen === 'm-hist' && staffCar) return mechHistory();
  if (screen === 'st-more') return moreScreen();
  screen = 'm-cars';
  return mechCars();
}

// ---------------- кладовщик
function storeMain() {
  const r = cache().bases;
  if (!r) { show(staffTop(), page('', el('p', { class: 'hint' }, staffError || 'Загрузка…')), staffTabs('st-main')); return; }
  const receipts = r.moves.filter((m) => m.kind === 'receipt').slice(0, 30);
  const del = (m) => ask(`Удалить приход ${T3(m.t)} на базу ${m.base}?`, 'Удалить', async () => {
    try { await authed('/api/logist/bases/moves/' + m.id, { method: 'DELETE' }); toast('Приход удалён'); staffSync(); } catch (err) { toast(err.message || 'Нет связи'); }
  });
  show(staffTop(),
    page('has-dock',
      staffError ? el('div', { class: 'error' }, staffError) : null,
      r.now.bases.length ? r.now.bases.map((b) => el('section', { class: 'tank', 'data-base': b.id },
        el('div', { class: 'k' }, 'База ' + b.name),
        el('div', { class: 'v' }, fmt(b.t), el('small', null, 'т')),
        b.pct !== null ? el('div', { class: 'gauge', role: 'img', 'aria-label': `Заполнено на ${b.pct} %` }, el('div', { style: `width:${Math.max(0, Math.min(100, b.pct))}%` })) : null,
        el('div', { class: 's' }, el('span', null, fmt(b.liters) + ' л' + (b.pct !== null ? ' · ' + fmt(b.pct) + ' %' : '')), b.capacity_l ? el('span', null, 'ёмкости ' + fmt(b.capacity_l) + ' л') : null)))
        : el('p', { class: 'hint' }, 'Логист ещё не отметил ваши базы. Позвоните ему.'),
      el('h2', null, 'Последние приходы'),
      receipts.length ? receipts.map((m) => el('article', { class: 'trip', 'data-move': m.id },
        el('div', { class: 'top2' }, el('span', null, m.base), el('b', null, (m.t > 0 ? '+' : '') + T3(m.t))),
        el('div', { class: 'meta' }, new Date(m.ts).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
          + (m.doc ? ' · накладная ' + m.doc : '') + (m.photo ? ' · есть фото' : '') + (m.comment ? '. ' + m.comment : '')),
        m.mine ? el('div', { class: 'act' }, el('span', null), el('button', { class: 'small quiet', onclick: () => del(m) }, 'Удалить')) : null))
        : el('p', { class: 'hint' }, 'Приходов ещё не было.')),
    dock(false, el('button', { class: 'main', id: 'new-receipt', disabled: !r.now.bases.length, onclick: () => { screen = 'st-receipt'; render(); } }, icon('fuel'), 'Приход газа')),
    staffTabs('st-main'));
}

function storeReceipt() {
  const bases = (cache().bases || { now: { bases: [] } }).now.bases;
  const error = el('div', { class: 'error', role: 'alert', id: 'receipt-error' });
  const base = el('select', { id: 'receipt-base' }, bases.map((b) => el('option', { value: b.id }, b.name)));
  const amount = el('input', { id: 'receipt-tonnes', inputmode: 'none', autocomplete: 'off', class: 'big-num' });
  const dens = (cache().bases || {}).density || 0.55;
  const inL = el('div', { class: 'hint', id: 'receipt-liters' });
  const doc = el('input', { id: 'receipt-doc', maxlength: 60, autocomplete: 'off' });
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  const when = el('input', { id: 'receipt-ts', type: 'datetime-local', value: `${localDate()}T${pad(d.getHours())}:${pad(d.getMinutes())}` });
  const comment = el('input', { id: 'receipt-comment', maxlength: 200 });
  let photo = '';
  amount.addEventListener('input', () => {
    error.textContent = '';
    const t = Number(amount.value.replace(',', '.'));
    inL.textContent = t > 0 ? '≈ ' + fmt(Math.round(t * 1000 / dens)) + ' л газа' : '';
  });
  const form = el('form', {
    id: 'receipt-form',
    onsubmit: async (event) => {
      event.preventDefault();
      const t = Number(amount.value.replace(',', '.').trim());
      if (!Number.isFinite(t) || t <= 0) { error.textContent = 'Укажите, сколько тонн газа пришло.'; return; }
      if (t > 1000) { error.textContent = 'Слишком большое значение: не больше 1000 т.'; return; }
      if (!doc.value.trim()) { error.textContent = 'Укажите номер накладной.'; return; }
      if (!photo) { error.textContent = 'Сфотографируйте накладную.'; return; }
      const btn = document.getElementById('save-receipt');
      if (btn) btn.disabled = true;
      try {
        await authed('/api/logist/bases/moves', { method: 'POST', timeout: 60000, body: { kind: 'receipt', base_id: Number(base.value), amount: String(t), unit: 't',
          doc: doc.value.trim(), photo, ts: when.value, comment: comment.value.trim() } });
        toast('Приход записан: ' + fmt(t) + ' т');
        screen = 'st-main';
        staffSync();
      } catch (err) {
        if (btn) btn.disabled = false;
        error.textContent = err.status ? err.message : 'Нет связи с сервером. Приход не записан — попробуйте, когда появится интернет.';
      }
    },
  },
  bases.length > 1 ? [el('label', { for: 'receipt-base' }, 'На какую базу'), base]
    : el('div', { class: 'target' }, el('b', null, 'База ' + (bases[0] || {}).name), base),
  el('label', { for: 'receipt-tonnes' }, 'Сколько газа пришло, тонн'), amount, inL,
  numberPad(amount, [], [['−1 т', -1], ['+1 т', 1], ['−0,1', -0.1], ['+0,1', 0.1]]),
  el('label', { for: 'receipt-doc' }, 'Номер накладной'), doc,
  photoField((v) => { photo = v; error.textContent = ''; }, { id: 'receipt-photo', what: 'накладной', button: 'Сфотографировать накладную' }),
  el('label', { for: 'receipt-ts' }, 'Когда пришёл газ'), when,
  el('label', { for: 'receipt-comment' }, 'Комментарий, если нужен'), comment,
  error);
  if (bases.length <= 1) base.hidden = true;
  show(topBar(() => { screen = 'st-main'; render(); }),
    page('solo', el('h1', null, 'Приход газа'), form),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'receipt-form', id: 'save-receipt' }, icon('check'), 'Записать приход')));
}

function storeMonth() {
  const r = cache().month;
  const row = (k, v, b) => el('div', { class: 'mrow' + (b ? ' b' : '') }, el('span', null, k), el('b', null, T3(v)));
  show(staffTop(),
    page('has-dock', el('h1', null, 'Отчёт за месяц'), monthSwitcher(),
      !r ? el('p', { class: 'hint' }, 'Загрузка…') : (r.month !== staffMonth ? el('p', { class: 'hint' }, 'Загрузка…')
        : r.bases.map((b) => el('section', { class: 'card-m', 'data-base': b.id }, el('h2', null, b.name),
          row('Остаток на 1-е число', b.start_t), row('Пришло', b.received_t), row('Отгружено в газовозы', b.loaded_t),
          b.other_t ? row('Поправки и замеры', b.other_t) : null, row('Остаток на конец месяца', b.end_t, true)))),
      r ? el('p', { class: 'hint' }, `Литры переведены в тонны по плотности ${fmt(r.density)} кг/л.`) : null),
    staffTabs('st-month'));
}

// ---------------- механик
const STAGES = { due: ['Пора ТО', 'bad'], soon: ['Скоро ТО', 'warn'], ok: ['В порядке', 'ok'], unknown: ['Нет пробега', 'mute'], none: ['ТО не заведено', 'mute'] };
function stageChip(stage) { return el('span', { class: 'chip st-' + STAGES[stage][1] }, STAGES[stage][0]); }
function leftText(p) {
  const out = [];
  if (p.left_km !== null && p.left_km !== undefined) out.push(p.left_km <= 0 ? `просрочено на ${fmt(-p.left_km)} км` : `через ${fmt(p.left_km)} км`);
  if (p.left_days !== null && p.left_days !== undefined) out.push(p.left_days <= 0 ? `просрочено на ${fmt(-p.left_days)} дн` : `через ${fmt(p.left_days)} дн`);
  return out.join(' или ') || 'пробег не известен';
}
// заявки водителей: механик ставит ✅ — водителю приходит уведомление «сделано»
function openIssues(r) {
  return r.vehicles.flatMap((v) => v.issues.filter((i) => !i.done_at));
}
function issueCard(i, withPlate) {
  const done = () => promptBox((withPlate ? i.plate + ': ' : '') + i.text, 'Что сделали, если нужно', '', '✅ Сделано', async (note) => {
    await authed(`/api/mech/issues/${encodeURIComponent(i.id)}/done`, { method: 'POST', body: { note } });
    toast('Отмечено ✅');
    staffSync();
  }, 'text');
  return el('article', { class: 'plan-m issue-m' + (i.done_at ? ' done' : ''), 'data-issue': i.id },
    el('div', { class: 'top2' }, el('span', null, (withPlate ? i.plate + ': ' : '') + i.text), i.done_at ? el('b', null, '✅') : null),
    el('div', { class: 'meta' }, i.driver + ' · ' + new Date(i.created).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
      + (i.done_at ? ' · сделано' + (i.done_note ? ': ' + i.done_note : '') : '')),
    i.photo ? el('a', { class: 'meta', href: `${session.server}/api/mech/issues/${encodeURIComponent(i.id)}/photo?t=${encodeURIComponent(session.token)}`, target: '_blank' }, 'Фото') : null,
    i.done_at ? null : el('div', { class: 'twin' }, el('button', { class: 'small quiet need-part', onclick: (e) => { e.stopPropagation(); partForm(null, { plate: i.plate, issue: i.id }); } }, 'Нужна запчасть'),
      el('button', { class: 'small main ok-btn', onclick: (e) => { e.stopPropagation(); done(); } }, '✅ Сделано')));
}
// «масло 40 л, фильтр масляный» из работы ТО — отдельными строками в список «Заказать»
function partsFromPlan(c, p) {
  const have = new Set(c.parts.map((x) => x.name.toLowerCase()));
  const names = p.parts.split(/[,;]\s+/).map((s) => s.trim()).filter((s) => s && !have.has(s.toLowerCase()));
  if (!names.length) { toast('Эти запчасти уже в списке'); return; }
  ask(`Добавить в список запчастей ${c.plate}: ${names.join('; ')}?`, 'Добавить', async () => {
    try {
      for (const name of names) await authed('/api/mech/parts', { method: 'POST', body: { plate: c.plate, name, note: 'к работе: ' + p.name } });
      toast('Добавлено: ' + names.length);
    } catch (err) { toast(err.status ? err.message : 'Нет связи с сервером'); }
    staffSync();
  });
}

function mechCars() {
  const r = cache().cars;
  if (!r) { show(staffTop(), page('', el('p', { class: 'hint' }, staffError || 'Загрузка…')), staffTabs('m-cars')); return; }
  const cars = r.vehicles, papers = r.docs_soon || [];
  show(staffTop(),
    page('has-dock',
      staffError ? el('div', { class: 'error' }, staffError) : null,
      openIssues(r).length ? [el('h2', null, 'Заявки водителей'), openIssues(r).map((i) => issueCard(i, true))] : null,
      r.alerts.length ? [el('h2', null, 'Нужно сделать'), r.alerts.map((a) => el('article', { class: 'alert-m st-' + STAGES[a.stage][1], 'data-plan': a.plan_id,
        onclick: () => { staffCar = a.plate; screen = 'm-car'; render(); } },
        el('div', { class: 'top2' }, el('span', null, a.plate + ': ' + a.name), stageChip(a.stage)),
        el('div', { class: 'meta' }, (a.text.split(' — ')[1] || '')))) ] : null,
      papers.length ? [el('h2', null, 'Документы'), papers.map((d) => el('article', { class: 'alert-m st-' + (d.left_days <= 7 ? 'bad' : 'warn'), 'data-paper': d.plate + d.kind,
        onclick: () => { staffCar = d.plate; screen = 'm-car'; render(); } }, el('div', { class: 'top2' }, el('span', null, d.text))))] : null,
      el('h2', null, 'Машины'),
      cars.map((c) => el('button', { class: 'car-row', 'data-plate': c.plate, onclick: () => { staffCar = c.plate; screen = 'm-car'; render(); } },
        el('div', { class: 'l' }, plate(c.plate), el('span', { class: 'km' }, c.km !== null ? fmt(c.km) + ' км' : c.kind === 'trailer' ? 'прицеп' : 'пробег не известен')),
        el('div', { class: 'r' }, c.stands ? el('span', { class: 'chip st-bad' }, 'В ремонте' + (c.repairs[0].eta ? ' до ' + dm(c.repairs[0].eta) : ''))
          : c.open_issues ? el('span', { class: 'chip st-warn' }, 'заявок: ' + c.open_issues) : stageChip(c.stage),
          c.parts.length ? el('small', { class: 'n-parts' }, 'запчастей: ' + c.parts.length + (c.parts[0].late_days ? ', задержка' : '')) : null, c.plans[0] && c.stage !== 'ok' ? el('small', null, c.plans[0].name + ': ' + leftText(c.plans[0])) : null)))),
    staffTabs('m-cars'));
}
function mechCar() {
  const r = cache().cars;
  const c = r && r.vehicles.find((v) => v.plate === staffCar);
  if (!c) { screen = 'm-cars'; render(); return; }
  const done = (p) => promptBox(`${c.plate}: ${p.name} — выполнено`, 'Пробег сейчас, км', c.km ?? '', 'ТО выполнено', async (km) => {
    await authed(`/api/mech/plans/${p.id}/done`, { method: 'POST', body: { km: km || null } });
    toast('Отмечено: ' + p.name);
    staffSync();
  });
  const mileage = () => promptBox('Пробег ' + c.plate, 'Пробег по одометру на панели, км', c.km ?? '', 'Сохранить', async (km) => {
    await authed('/api/mech/mileage', { method: 'POST', body: { plate: c.plate, km } });
    toast('Пробег сохранён');
    staffSync();
  });
  show(topBar(() => { screen = 'm-cars'; render(); }),
    page('has-dock',
      el('div', { class: 'car-head' }, plate(c.plate), c.model ? el('span', null, c.model) : null),
      el('section', { class: 'tank' }, el('div', { class: 'k' }, 'Пробег' + (c.km_src === 'tracker' ? ' по Ставтрэку' : c.km_src === 'manual' ? ', внесён вручную' : '')),
        el('div', { class: 'v' }, c.km !== null ? fmt(c.km) : '—', el('small', null, 'км')),
        el('div', { class: 's' }, el('span', null, 'Топливо за месяц: ' + fmt(c.fuel_month_l) + ' л'), el('span', null, ''))),
      el('button', { class: 'quiet', id: 'set-mileage', onclick: mileage }, 'Сверить пробег с одометром'),
      c.issues.length ? [el('h2', null, 'Заявки водителей'), c.issues.map((i) => issueCard(i, false))] : null,
      el('h2', null, 'Ремонт'),
      c.repairs.map((x) => repairCard(x, false)),
      el('button', { class: 'quiet', id: 'car-repair', onclick: () => repairForm(null, { plate: c.plate }) }, 'Начать ремонт'),
      el('h2', null, 'Запчасти'),
      c.parts.map((p) => partCard(p, false)),
      el('button', { class: 'quiet', id: 'car-part', onclick: () => partForm(null, { plate: c.plate }) }, 'Нужна запчасть'),
      el('button', { class: 'quiet', id: 'car-hist', onclick: () => openHistory(c.plate) }, 'История машины: установлено за год ' + c.parts_year_n + (c.parts_year_rub ? ' на ' + rub(c.parts_year_rub) : '')),
      Object.keys(r.doc_kinds || {}).length ? [el('h2', null, 'Документы'), Object.entries(r.doc_kinds).map(([k, t]) => { const d = c.docs[k]; return el('button', { class: 'car-row', 'data-paper': k, onclick: () => paperForm(c, k, t) },
        el('div', { class: 'l' }, el('b', null, t), el('span', { class: 'km' }, d ? 'до ' + dm(d.until) + '.' + d.until.slice(0, 4) : 'срок не указан')),
        el('div', { class: 'r' }, d && d.stage !== 'ok' ? el('span', { class: 'chip st-' + (d.left_days <= 7 ? 'bad' : 'warn') }, d.left_days < 0 ? 'просрочен' : `${d.left_days} дн`) : null)); })] : null,
      el('h2', null, 'Работы ТО'),
      c.plans.length ? c.plans.map((p) => el('article', { class: 'plan-m st-' + STAGES[p.stage][1], 'data-plan': p.id },
        el('div', { class: 'top2' }, el('span', null, p.name), stageChip(p.stage)),
        el('div', { class: 'meta' }, leftText(p) + (p.every_km ? ` · каждые ${fmt(p.every_km)} км` : '') + (p.every_days ? ` · каждые ${p.every_days} дн` : '')),
        p.parts ? el('div', { class: 'meta parts' }, 'Купить: ' + p.parts, ' ', el('button', { class: 'small quiet to-list', onclick: () => partsFromPlan(c, p) }, 'В список запчастей')) : null,
        el('div', { class: 'twin' }, el('button', { class: 'small quiet', onclick: () => { staffPlan = p; screen = 'm-plan'; render(); } }, 'Изменить'),
          el('button', { class: 'small main', onclick: () => done(p) }, 'Выполнено'))))
        : el('p', { class: 'hint' }, 'Работы ТО не заведены. Например: замена масла каждые 15 000 км.')),
    dock(false, el('button', { class: 'main', id: 'add-plan', onclick: () => { staffPlan = null; screen = 'm-plan'; render(); } }, icon('check'), 'Добавить работу ТО')),
    staffTabs('m-cars'));
}
function mechPlanForm() {
  const r = cache().cars;
  const c = r && r.vehicles.find((v) => v.plate === staffCar);
  if (!c) { screen = 'm-cars'; render(); return; }
  const p = staffPlan;
  const f = (id, label, value, mode) => [el('label', { for: id }, label), el('input', { id, value: value ?? '', inputmode: mode || 'text', autocomplete: 'off' })];
  const error = el('div', { class: 'error', role: 'alert' });
  const form = el('form', {
    id: 'plan-form',
    onsubmit: async (event) => {
      event.preventDefault();
      const v = (id) => document.getElementById(id).value.trim();
      try {
        await authed('/api/mech/plans', { method: 'POST', body: { id: p ? p.id : undefined, plate: c.plate, name: v('plan-name'), every_km: v('plan-km'),
          every_days: v('plan-days'), parts: v('plan-parts'), last_km: v('plan-last'), warn_km: v('plan-warn-km'), warn_days: v('plan-warn-days') } });
        toast(p ? 'Работа сохранена' : 'Работа добавлена');
        screen = 'm-car';
        staffSync();
      } catch (err) { error.textContent = err.status ? err.message : 'Нет связи с сервером'; }
    },
  },
  f('plan-name', 'Что сделать', p ? p.name : ''),
  f('plan-km', 'Каждые, км (пусто — не по пробегу)', p ? p.every_km : '5000', 'numeric'),
  f('plan-days', 'Или каждые, дней (пусто — не по сроку)', p ? p.every_days : '', 'numeric'),
  f('plan-parts', 'Что закупить к работе', p ? p.parts : ''),
  f('plan-last', 'Пробег при последнем ТО, км', p ? p.last_km : c.km, 'numeric'),
  f('plan-warn-km', 'Предупредить за, км', p ? p.warn_km : 2000, 'numeric'),
  f('plan-warn-days', 'Предупредить за, дней', p ? p.warn_days : 7, 'numeric'),
  error,
  p ? el('button', { type: 'button', class: 'quiet', onclick: () => ask(`Убрать работу «${p.name}»?`, 'Убрать', async () => {
    try { await authed('/api/mech/plans/' + p.id, { method: 'DELETE' }); screen = 'm-car'; staffSync(); } catch (err) { toast(err.message || 'Нет связи'); }
  }) }, 'Убрать работу') : null);
  show(topBar(() => { screen = 'm-car'; render(); }),
    page('solo', el('h1', null, (p ? 'Изменить работу: ' : 'Работа ТО: ') + c.plate), form),
    dock(true, el('button', { class: 'main', type: 'submit', form: 'plan-form', id: 'save-plan' }, icon('check'), 'Сохранить')));
}
// ---------------- запчасти и ремонты
const PART = { need: ['Заказать', 'bad'], ordered: ['Едет', 'warn'], arrived: ['Пришла', 'ok'], installed: ['Установлена', 'mute'] };
const dm = (day) => (day ? day.slice(8, 10) + '.' + day.slice(5, 7) : '');
const rub = (v) => fmt(v) + ' ₽';
function dayLeft(day) {
  const n = Math.round((new Date(day + 'T12:00') - new Date(localDate() + 'T12:00')) / 86400000);
  return n < 0 ? `опоздание ${-n} дн` : n === 0 ? 'сегодня' : n === 1 ? 'завтра' : `через ${n} дн`;
}
// окно с несколькими полями: [{ id, label, value, type, mode, options, hint }]
function fieldSheet(title, fields, yes, onOk, extra) {
  const error = el('div', { class: 'error', role: 'alert' });
  const close = () => overlay.replaceChildren();
  const inputs = {};
  const rows = fields.map((f) => {
    const input = f.options
      ? el('select', { id: f.id }, f.options.map(([v, t]) => el('option', { value: v, selected: String(v) === String(f.value ?? '') }, t)))
      : el('input', { id: f.id, type: f.type || 'text', value: f.value ?? '', inputmode: f.mode || null, placeholder: f.hint || null, maxlength: f.max || 160, autocomplete: 'off' });
    inputs[f.id] = input;
    return [el('label', { for: f.id }, f.label), input];
  });
  const send = el('button', { class: 'main', type: 'submit', id: 'sheet-yes' }, yes);
  overlay.replaceChildren(el('div', { class: 'dialog', role: 'dialog', 'aria-modal': 'true' }, el('form', { class: 'sheet', onsubmit: async (e) => {
    e.preventDefault();
    if (send.disabled) return;
    send.disabled = true;                      // двойное нажатие не создаёт вторую запись
    const v = {};
    for (const [k, i] of Object.entries(inputs)) v[k] = i.value.trim();
    try { await onOk(v); close(); staffSync(); } catch (err) { error.textContent = err.status ? err.message : 'Нет связи с сервером'; send.disabled = false; }
  } }, el('p', null, el('b', null, title)), rows, error,
  el('div', { class: 'twin' }, el('button', { class: 'quiet', type: 'button', onclick: close }, 'Отмена'), send),
  extra ? el('button', { class: 'quiet danger', type: 'button', id: 'sheet-extra', onclick: extra[1] }, extra[0]) : null)));
}
const post = (path, body) => authed(path, { method: 'POST', body });
function paperForm(c, kind, title) {
  const d = c.docs[kind];
  fieldSheet(`${c.plate}: ${title}`, [{ id: 'paper-until', label: 'Действует до', type: 'date', value: d ? d.until : '' },
    { id: 'paper-note', label: 'Номер или комментарий', value: d ? d.note : '', max: 120 }], 'Сохранить', async (v) => {
    await post('/api/logist/docs', { plate: c.plate, kind, until: v['paper-until'], note: v['paper-note'] });
    toast(v['paper-until'] ? 'Срок сохранён' : 'Срок убран');
  });
}
function carOptions() {
  return [['', 'Выберите машину']].concat(cache().cars.vehicles.map((v) => [v.plate, v.plate + (v.kind === 'trailer' ? ' (прицеп)' : v.model ? ' · ' + v.model : '')]));
}
// p — запчасть, которую меняем; opt — { plate, issue, name } для новой
function partForm(p, opt) {
  const o = opt || {};
  const known = p ? p.plate : o.plate;
  fieldSheet(p ? 'Запчасть: ' + p.plate : 'Нужна запчасть' + (known ? ': ' + known : ''), [
    known ? null : { id: 'part-plate', label: 'Машина', options: carOptions() },
    { id: 'part-name', label: 'Что нужно', value: p ? p.name : o.name, hint: 'Например: колодки тормозные передние' },
    { id: 'part-qty', label: 'Сколько', value: p ? p.qty : '', hint: '2 шт', max: 40 },
    { id: 'part-article', label: 'Номер детали, если знаете', value: p ? p.article : '', max: 80 },
    p ? { id: 'part-supplier', label: 'Поставщик', value: p.supplier, max: 120 } : null,
    p ? { id: 'part-price', label: 'Цена за всё, ₽', value: p.price, mode: 'decimal' } : null,
    p ? { id: 'part-eta', label: 'Когда привезут, примерно', type: 'date', value: p.eta } : null,
    { id: 'part-note', label: 'Комментарий, если нужен', value: p ? p.note : '', max: 300 },
  ].filter(Boolean), p ? 'Сохранить' : 'Добавить', async (v) => {
    await post('/api/mech/parts', { id: p ? p.id : undefined, plate: known || v['part-plate'], issue_id: o.issue, name: v['part-name'], qty: v['part-qty'],
      article: v['part-article'], supplier: v['part-supplier'], price: v['part-price'], eta: v['part-eta'], note: v['part-note'] });
    toast(p ? 'Сохранено' : 'Добавлено в список «Заказать»');
  }, p ? ['Удалить запчасть', () => ask(`Удалить «${p.name}» у ${p.plate}?`, 'Удалить', async () => {
    try { await authed('/api/mech/parts/' + p.id, { method: 'DELETE' }); toast('Удалено'); staffSync(); } catch (err) { toast(err.message || 'Нет связи'); }
  })] : null);
}
function partNext(p) {
  const go = (body) => post(`/api/mech/parts/${p.id}/status`, body);
  if (p.status === 'need') {
    fieldSheet(`Заказана: ${p.name}`, [{ id: 'ord-eta', label: 'Когда привезут, примерно', type: 'date', value: p.eta },
      { id: 'ord-supplier', label: 'У кого заказали', value: p.supplier, max: 120 }, { id: 'ord-price', label: 'Цена за всё, ₽ (если известна)', value: p.price, mode: 'decimal' }],
    'Заказана', async (v) => { await go({ status: 'ordered', eta: v['ord-eta'], supplier: v['ord-supplier'], price: v['ord-price'] }); toast('Заказана: ' + p.name); });
  } else if (p.status === 'ordered') {
    ask(`${p.plate}: «${p.name}» пришла?`, 'Пришла', async () => {
      try { await go({ status: 'arrived' }); toast('Пришла: ' + p.name); staffSync(); } catch (err) { toast(err.message || 'Нет связи'); }
    });
  } else {
    const car = cache().cars.vehicles.find((v) => v.plate === p.plate);
    fieldSheet(`Установлена: ${p.name}`, [{ id: 'ins-km', label: 'Пробег, км', value: car ? car.km : '', mode: 'numeric' },
      { id: 'ins-price', label: 'Цена за всё, ₽ (если известна)', value: p.price, mode: 'decimal' }], 'Установлена', async (v) => {
      await go({ status: 'installed', km: v['ins-km'], price: v['ins-price'] }); toast('Записано в историю ' + p.plate);
    });
  }
}
function partCard(p, withPlate) {
  const late = p.late_days > 0;
  return el('article', { class: 'plan-m part-m st-' + (late ? 'bad' : PART[p.status][1]), 'data-part': p.id },
    el('div', { class: 'top2' }, el('span', null, p.name + (p.qty ? ', ' + p.qty : '')), el('span', { class: 'chip st-' + (late ? 'bad' : PART[p.status][1]) }, late ? 'Задержка' : PART[p.status][0])),
    withPlate ? el('div', { class: 'meta parts' }, el('b', null, p.plate)) : null,
    p.status === 'ordered' ? el('div', { class: 'meta parts' }, p.eta ? `Привезут ${dm(p.eta)} — ${dayLeft(p.eta)}` : 'Срок доставки не указан') : null,
    [p.article && '№ ' + p.article, p.supplier, p.price !== null && rub(p.price)].filter(Boolean).length
      ? el('div', { class: 'meta' }, [p.article && '№ ' + p.article, p.supplier, p.price !== null && rub(p.price)].filter(Boolean).join(' · ')) : null,
    p.note ? el('div', { class: 'meta' }, p.note) : null,
    el('div', { class: 'twin' }, el('button', { class: 'small quiet', onclick: () => partForm(p) }, late ? 'Новый срок' : 'Изменить'),
      el('button', { class: 'small main next', onclick: () => partNext(p) }, { need: 'Заказал', ordered: 'Пришла', arrived: 'Установил' }[p.status])));
}
function repairForm(r, opt) {
  const o = opt || {};
  const known = r ? r.plate : o.plate;
  fieldSheet((r ? 'Ремонт: ' : 'Начать ремонт') + (r ? r.plate : known ? ': ' + known : ''), [
    known ? null : { id: 'rep-plate', label: 'Машина', options: carOptions() },
    { id: 'rep-title', label: 'Что ремонтируем', value: r ? r.title : o.title, hint: 'Например: замена сцепления', max: 200 },
    { id: 'rep-started', label: 'Начало', type: 'date', value: r ? r.started : localDate() },
    { id: 'rep-eta', label: 'Когда будет готова, примерно', type: 'date', value: r ? r.eta : '' },
    { id: 'rep-stands', label: 'Машина на это время', value: r && !r.stands ? '0' : '1', options: [['1', 'стоит, ездить нельзя'], ['0', 'пока ездит']] },
    { id: 'rep-note', label: 'Комментарий, если нужен', value: r ? r.note : '', max: 300 },
  ].filter(Boolean), r ? 'Сохранить' : 'Начать ремонт', async (v) => {
    await post('/api/mech/repairs', { id: r ? r.id : undefined, plate: known || v['rep-plate'], title: v['rep-title'], started: v['rep-started'], eta: v['rep-eta'],
      stands: v['rep-stands'], note: v['rep-note'] });
    toast(r ? 'Сохранено' : 'Ремонт записан, логист видит срок');
  }, r ? ['Удалить ремонт', () => ask(`Удалить ремонт «${r.title}»?`, 'Удалить', async () => {
    try { await authed('/api/mech/repairs/' + r.id, { method: 'DELETE' }); toast('Удалено'); staffSync(); } catch (err) { toast(err.message || 'Нет связи'); }
  })] : null);
}
function repairCard(r, withPlate) {
  const late = r.late_days > 0;
  const car = cache().cars.vehicles.find((v) => v.plate === r.plate);
  return el('article', { class: 'plan-m repair-m st-' + (late || r.stands ? 'bad' : 'warn'), 'data-repair': r.id },
    el('div', { class: 'top2' }, el('span', null, (withPlate ? r.plate + ': ' : '') + r.title), el('span', { class: 'chip st-' + (r.stands ? 'bad' : 'warn') }, r.stands ? 'Стоит' : 'Ездит')),
    el('div', { class: 'meta parts' }, r.eta ? `Готова примерно ${dm(r.eta)} — ${dayLeft(r.eta)}` : 'Срок ремонта не указан'),
    el('div', { class: 'meta' }, 'в ремонте с ' + dm(r.started) + (r.note ? ' · ' + r.note : '')),
    r.parts_later ? el('div', { class: 'meta late' }, `Запчасти придут ${dm(r.parts_later)}, позже срока ремонта — сдвиньте срок`) : null,
    el('div', { class: 'twin' }, el('button', { class: 'small quiet', onclick: () => repairForm(r) }, 'Изменить срок'),
      el('button', { class: 'small main done', onclick: () => fieldSheet(`${r.plate}: ремонт закончен`, [{ id: 'fin-note', label: 'Что сделали', value: '', max: 300 },
        { id: 'fin-km', label: 'Пробег, км', value: car ? car.km : '', mode: 'numeric' }], 'Готова', async (v) => {
        await post(`/api/mech/repairs/${r.id}/done`, { note: v['fin-note'], km: v['fin-km'] }); toast(r.plate + ' готова');
      }) }, 'Готова')));
}
function mechParts() {
  const r = cache().cars;
  if (!r) { show(staffTop(), page('', el('p', { class: 'hint' }, staffError || 'Загрузка…')), staffTabs('m-parts')); return; }
  const all = r.vehicles.flatMap((v) => v.parts || []), repairs = r.vehicles.flatMap((v) => v.repairs || []);
  const block = (title, list) => (list.length ? [el('h2', null, `${title}: ${list.length}`), list.map((p) => partCard(p, true))] : null);
  show(staffTop(), page('has-dock',
    el('h1', null, 'Запчасти и ремонт'),
    repairs.length ? [el('h2', null, `В ремонте: ${repairs.length}`), repairs.map((x) => repairCard(x, true))] : null,
    block('Задерживаются', all.filter((p) => p.late_days > 0)),
    block('Пришли, можно ставить', all.filter((p) => p.status === 'arrived')),
    block('Нужно заказать', all.filter((p) => p.status === 'need')),
    block('Едут', all.filter((p) => p.status === 'ordered' && !p.late_days).sort((a, b) => ((a.eta || '9') < (b.eta || '9') ? -1 : 1))),
    !all.length && !repairs.length ? el('p', { class: 'hint' }, 'Список пуст. Добавьте запчасть: программа проведёт её от заказа до установки и запомнит в истории машины.') : null),
  dock(false, el('div', { class: 'twin' }, el('button', { class: 'quiet', id: 'add-repair', onclick: () => repairForm() }, 'Начать ремонт'),
    el('button', { class: 'main', id: 'add-part', onclick: () => partForm() }, 'Нужна запчасть'))),
  staffTabs('m-parts'));
}
// учёт по машине: что ставили, когда, на каком пробеге, сколько стоило и сколько дней стояла
let staffHist = null;
async function openHistory(plateNo) {
  staffHist = null;
  screen = 'm-hist';
  render();
  try { staffHist = await authed('/api/mech/parts?plate=' + encodeURIComponent(plateNo)); } catch (err) { staffHist = { error: err.status ? err.message : 'Нет связи с сервером' }; }
  if (screen === 'm-hist') render();
}
function mechHistory() {
  const h = staffHist;
  const d = (s) => dm(s) + '.' + s.slice(2, 4);
  const done = h && h.parts ? h.parts.filter((p) => p.status === 'installed') : [];
  show(topBar(() => { screen = 'm-car'; render(); }), page('solo', el('h1', null, 'История: ' + staffCar),
    !h ? el('p', { class: 'hint' }, 'Загрузка…') : h.error ? el('div', { class: 'error' }, h.error) : [
      el('section', { class: 'tank', id: 'hist-total' }, el('div', { class: 'k' }, 'Потрачено на запчасти'), el('div', { class: 'v' }, fmt(h.installed_rub), el('small', null, '₽')),
        el('div', { class: 's' }, el('span', null, 'установлено: ' + h.installed_n), el('span', null, 'простой в ремонте: ' + h.stood_days + ' дн'))),
      el('h2', null, 'Установленные запчасти'),
      done.length ? done.map((p) => el('article', { class: 'trip' }, el('div', { class: 'top2' }, el('span', null, p.name + (p.qty ? ', ' + p.qty : '')), el('b', null, p.price !== null ? rub(p.price) : '')),
        el('div', { class: 'meta' }, [d(p.installed_at), p.installed_km !== null && fmt(p.installed_km) + ' км', p.article && '№ ' + p.article, p.supplier].filter(Boolean).join(' · ')),
        el('button', { class: 'small quiet', onclick: () => ask(`Вернуть «${p.name}» в «Пришла»?`, 'Вернуть', async () => {
          try { await post(`/api/mech/parts/${p.id}/status`, { status: 'arrived' }); staffSync(); openHistory(staffCar); } catch (err) { toast(err.message || 'Нет связи'); }
        }) }, 'Отметил по ошибке'))) : el('p', { class: 'hint' }, 'Пока ничего не ставили.'),
      el('h2', null, 'Ремонты'),
      h.repairs.length ? h.repairs.map((r) => el('article', { class: 'trip' }, el('div', { class: 'top2' }, el('span', null, r.title), el('b', null, r.days + ' дн')),
        el('div', { class: 'meta' }, d(r.started) + (r.done_at ? ' – ' + d(r.done_at) : ' – сейчас') + (r.done_km !== null ? ' · ' + fmt(r.done_km) + ' км' : '') + (r.done_note ? ' · ' + r.done_note : ''))))
        : el('p', { class: 'hint' }, 'Ремонтов не было.')]));
}
function mechFuel() {
  const r = cache().fuel;
  show(staffTop(),
    page('has-dock', el('h1', null, 'Топливо по машинам'), monthSwitcher(),
      !r || r.month !== staffMonth ? el('p', { class: 'hint' }, 'Загрузка…') : [
        el('section', { class: 'tank' }, el('div', { class: 'k' }, 'Заправлено за месяц'), el('div', { class: 'v' }, fmt(r.total_l), el('small', null, 'л')),
          el('div', { class: 's' }, el('span', null, 'машин: ' + r.cars.length))),
        r.cars.length ? r.cars.map((x) => el('article', { class: 'trip', 'data-plate': x.plate },
          el('div', { class: 'top2' }, el('span', null, x.plate), el('b', null, fmt(x.liters) + ' л')),
          el('div', { class: 'meta' }, `заправок: ${x.n}` + (x.run_km ? ` · пробег ${fmt(x.run_km)} км · ${fmt(Math.round(x.liters / x.run_km * 1000) / 10)} л/100 км` : ''))))
          : el('p', { class: 'hint' }, 'В этом месяце заправок не было.')]),
    staffTabs('m-fuel'));
}
