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
    : [['m-cars', 'trip', 'Машины'], ['m-fuel', 'fuel', 'Топливо'], ['st-more', 'day', 'Ещё']];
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
  if (screen === 'm-car') return mechCar();
  if (screen === 'm-plan') return mechPlanForm();
  if (screen === 'm-fuel') return mechFuel();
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
        el('div', { class: 'top2' }, el('span', null, m.base), el('b', null, '+' + T3(m.t))),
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
    i.done_at ? null : el('button', { class: 'small main ok-btn', onclick: (e) => { e.stopPropagation(); done(); } }, '✅ Сделано'));
}

function mechCars() {
  const r = cache().cars;
  if (!r) { show(staffTop(), page('', el('p', { class: 'hint' }, staffError || 'Загрузка…')), staffTabs('m-cars')); return; }
  const cars = r.vehicles.filter((v) => v.kind !== 'trailer' || v.plans.length);
  show(staffTop(),
    page('has-dock',
      staffError ? el('div', { class: 'error' }, staffError) : null,
      openIssues(r).length ? [el('h2', null, 'Заявки водителей'), openIssues(r).map((i) => issueCard(i, true))] : null,
      r.alerts.length ? [el('h2', null, 'Нужно сделать'), r.alerts.map((a) => el('article', { class: 'alert-m st-' + STAGES[a.stage][1], 'data-plan': a.plan_id,
        onclick: () => { staffCar = a.plate; screen = 'm-car'; render(); } },
        el('div', { class: 'top2' }, el('span', null, a.plate + ': ' + a.name), stageChip(a.stage)),
        el('div', { class: 'meta' }, (a.text.split(' — ')[1] || '')))) ] : null,
      el('h2', null, 'Машины'),
      cars.map((c) => el('button', { class: 'car-row', 'data-plate': c.plate, onclick: () => { staffCar = c.plate; screen = 'm-car'; render(); } },
        el('div', { class: 'l' }, plate(c.plate), el('span', { class: 'km' }, c.km !== null ? fmt(c.km) + ' км' : 'пробег не известен')),
        el('div', { class: 'r' }, c.open_issues ? el('span', { class: 'chip st-warn' }, 'заявок: ' + c.open_issues) : stageChip(c.stage), c.plans[0] && c.stage !== 'ok' ? el('small', null, c.plans[0].name + ': ' + leftText(c.plans[0])) : null)))),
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
      el('h2', null, 'Работы ТО'),
      c.plans.length ? c.plans.map((p) => el('article', { class: 'plan-m st-' + STAGES[p.stage][1], 'data-plan': p.id },
        el('div', { class: 'top2' }, el('span', null, p.name), stageChip(p.stage)),
        el('div', { class: 'meta' }, leftText(p) + (p.every_km ? ` · каждые ${fmt(p.every_km)} км` : '') + (p.every_days ? ` · каждые ${p.every_days} дн` : '')),
        p.parts ? el('div', { class: 'meta parts' }, 'Купить: ' + p.parts) : null,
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
