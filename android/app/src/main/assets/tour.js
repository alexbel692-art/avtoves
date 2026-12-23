'use strict';
// Обзорный тур: при первом входе показывает водителю, механику и кладовщику настоящие кнопки приложения и что ими делать.
// Тур ничего не нажимает и не записывает. Повторить: водитель — «День», механик и кладовщик — «Ещё», кнопка «Как пользоваться».

let tour = null;           // { steps, i, box, spot, card }

const DRIVER_TOUR = [
  { title: 'Как работать в приложении', text: 'Покажем главные кнопки, это займёт минуту. Во время показа ничего не записывается.' },
  { at: ['#change-vehicle'], title: 'Ваша машина', text: 'Проверьте номер машины и прицепа перед выездом. Если машина не та, нажмите сюда и выберите нужную. Логист тоже может назначить её сам.' },
  { at: ['#go-weigh'], title: 'Весы', text: 'Взвешивайтесь каждый раз: заехали на базу — «Приехал на базу», выезжаете — «Уехал с базы». Иначе остаток газа посчитается неверно. Нужна связь.' },
  { at: ['.order.first', '#orders', '.empty-card'], title: 'Заказы', text: 'Здесь адрес, телефон и маршрут. Нажимайте по порядку:', chips: ['Еду к клиенту', 'Я на месте', 'Слил газ'],
    more: 'Не получается слить — «Не могу»: можно передать заказ другому водителю или написать причину.' },
  { at: ['#new-unload'], title: 'Выгрузка без заказа', text: 'Слили газ, а заказа в списке нет — запишите здесь. Если заказ есть, нажимайте в нём «Слил газ», чтобы не записать дважды. Слили не клиенту, а на базу — там же кнопка «Слил на базу».' },
  { at: ['#new-refuel'], title: 'Заправка', text: 'Газ в цистерну — в тоннах, топливо в бак — в литрах. Сфотографируйте накладную или чек. На базе с весами газ запишется сам, по взвешиванию.' },
  { at: ['#open-issues'], title: 'Поломка', text: 'Что-то сломалось или стучит — напишите механику, можно с фото. Когда он починит, здесь появится ✅.' },
  { at: ['#state'], title: 'Нет связи — не страшно', text: 'Выгрузки и заправки сохранятся в телефоне и уйдут сами, когда появится интернет. Здесь видно, всё ли отправлено.' },
  { go: 'day', at: ['#close-day', '#shift'], title: 'Конец смены', text: 'Проверьте итог и нажмите «Закрыть день». Машина освободится для другого водителя.' },
  { go: 'day', at: ['#show-tour'], title: 'Готово', text: 'Забыли, что куда нажимать? Откройте «День» и нажмите эту кнопку.' },
];
const MECH_TOUR = [
  { title: 'Как работать в приложении', text: 'Покажем главные кнопки, это займёт минуту. Во время показа ничего не записывается.' },
  { go: 'm-cars', at: ['[data-issue]', '#tab-m-cars'], title: 'Заявки водителей', text: 'Водитель написал о поломке — заявка появится вверху этого экрана. Починили — отметьте в ней, и водитель увидит ✅.' },
  { go: 'm-cars', at: ['.car-row[data-plate]'], title: 'Машины', text: 'Нажмите на машину, чтобы открыть её пробег, ремонт, запчасти, документы и ТО. Срочное видно по цветной метке.' },
  { go: 'm-car', at: ['#set-mileage'], title: 'Пробег', text: 'Пробег приходит из Ставтрэка. Если он не такой, как на панели машины, впишите верный здесь.' },
  { go: 'm-car', at: ['#car-repair'], title: 'Ремонт', text: 'Поставили машину в ремонт — начните его здесь и укажите примерный срок.' },
  { go: 'm-car', at: ['#add-plan'], title: 'Работы ТО', text: 'Добавьте работу и как часто её делать: по километрам или по дням. Приложение предупредит заранее. Сделали — нажмите «Выполнено».' },
  { go: 'm-parts', at: ['#add-part'], title: 'Запчасти', text: 'Добавьте запчасть и ведите её до установки. Срок доставки поможет увидеть задержку.', chips: ['Нужна', 'Заказана', 'Пришла', 'Установлена'] },
  { go: 'm-fuel', at: ['#tab-m-fuel'], title: 'Топливо', text: 'Сколько литров заправила каждая машина за месяц. Если известен пробег, виден и расход на 100 км.' },
  { go: 'st-more', at: ['#show-tour'], title: 'Готово', text: 'Забыли, что куда нажимать? Откройте «Ещё» и нажмите эту кнопку.' },
];
const STORE_TOUR = [
  { title: 'Как работать в приложении', text: 'Покажем главные кнопки, это займёт минуту. Во время показа ничего не записывается.' },
  { at: ['.tank[data-base]', '#tab-st-main'], title: 'Остаток на базе', text: 'Сколько газа сейчас на вашей базе. Приложение считает само: приход прибавляет, загрузку газовозов вычитает.' },
  { at: ['#new-receipt'], title: 'Пришёл газ', text: 'Привезли газ на базу — сразу запишите приход этой кнопкой. Нужна связь.' },
  { go: 'st-receipt', at: ['#receipt-tonnes'], title: 'Сколько пришло', text: 'Впишите тонны из накладной. Литры приложение посчитает само.' },
  { go: 'st-receipt', at: ['#receipt-doc'], title: 'Накладная', text: 'Укажите номер накладной и ниже сфотографируйте её. Без номера и фото приход не запишется.' },
  { go: 'st-receipt', at: ['#save-receipt'], title: 'Сохранить', text: 'Проверьте цифры и нажмите «Записать приход». Ошиблись — удалите его в списке «Последние приходы» и запишите снова.' },
  { go: 'st-month', at: ['#tab-st-month'], title: 'Отчёт за месяц', text: 'Сколько было, пришло, отгрузили и осталось, в тоннах. Месяц меняется стрелками вверху.' },
  { go: 'st-more', at: ['#show-tour'], title: 'Готово', text: 'Забыли, что куда нажимать? Откройте «Ещё» и нажмите эту кнопку.' },
];

const tourSteps = () => (session.staff ? (isStore() ? STORE_TOUR : MECH_TOUR) : DRIVER_TOUR);
const tourKey = () => 'av.tour.' + (session.staff ? 's' + session.staff.id : 'd' + session.driver.id);
const tourHome = () => (!session.staff ? 'main' : isStore() ? 'st-main' : 'm-cars');

// после первой загрузки данных: только на главном экране и если не открыто другое окно
function maybeTour() {
  if (window.AVTOVES_NO_TOUR || !session || tour || overlay.childElementCount || load(tourKey(), false)) return;
  if (screen !== tourHome() || !(!session.staff ? data.me : isStore() ? cache().bases : cache().cars)) return;
  startTour();
}
function startTour() {
  let steps = tourSteps();
  if (session.staff && isStore()) {
    if (!(cache().bases || { now: { bases: [] } }).now.bases.length) steps = steps.filter((s) => s.go !== 'st-receipt');     // базы ещё не отмечены
  } else if (session.staff) {
    const cars = (cache().cars || { vehicles: [] }).vehicles;
    if (cars.length) staffCar = cars[0].plate;
    else steps = steps.filter((s) => s.go !== 'm-car' && s.title !== 'Машины');
  }
  const spot = el('div', { class: 'tour-spot' }), card = el('div', { class: 'tour-card' });
  const box = el('div', { class: 'tour', id: 'tour', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'tour-title' }, spot, card);
  tour = { steps, i: 0, box, spot, card };
  overlay.replaceChildren(box);
  tourStep(0);
}
function tourStep(i) {
  const s = tour.steps[i], n = tour.steps.length;
  tour.i = i;
  screen = s.go || tourHome();
  render();
  const next = el('button', { class: 'main', id: 'tour-next', onclick: () => (i + 1 < n ? tourStep(i + 1) : endTour()) }, i + 1 < n ? (i ? 'Дальше' : 'Показать') : 'Понятно');
  tour.card.replaceChildren(
    el('div', { class: 'tour-top' }, el('span', { id: 'tour-count' }, `${i + 1} из ${n}`),
      i + 1 < n ? el('button', { id: 'tour-skip', onclick: endTour }, 'Пропустить') : null),
    el('h2', { id: 'tour-title' }, s.title),
    el('p', null, s.text),
    s.chips ? el('ol', { class: 'tour-chips' }, s.chips.map((c) => el('li', null, c))) : '',
    s.more ? el('p', null, s.more) : '',
    el('div', { class: i ? 'twin' : '' }, i ? el('button', { class: 'quiet', id: 'tour-back', onclick: () => tourStep(i - 1) }, 'Назад') : null, next));
  tourPlace();
  next.focus({ preventScroll: true });
}
// подсветка и карточка: экран мог перерисоваться после обмена с сервером, поэтому место ищем заново
function tourPlace() {
  if (!tour) return;
  if (!session || !tour.box.isConnected) { if (tour.box.isConnected) overlay.replaceChildren(); view.style.paddingBottom = ''; tour = null; return; }
  const { spot, card } = tour, vh = window.innerHeight;
  const target = (tour.steps[tour.i].at || []).map((q) => view.querySelector(q)).find(Boolean);
  card.style.top = card.style.bottom = '';
  spot.classList.toggle('none', !target);
  card.classList.toggle('mid', !target);
  if (!target) { spot.removeAttribute('style'); return; }
  view.style.paddingBottom = '';
  target.scrollIntoView({ block: 'center' });
  let r = target.getBoundingClientRect();
  const need = card.offsetHeight + 34;
  if (Math.max(r.top, vh - r.bottom) < need) {           // высокая карточка заказа: поднимаем её, снизу освобождается место
    view.style.paddingBottom = '100vh';                  // чтобы было куда прокрутить короткий экран
    target.scrollIntoView({ block: 'start' });
    const bar = view.querySelector('.top');
    if (bar && getComputedStyle(bar).position === 'sticky') window.scrollBy(0, -bar.offsetHeight - 8);
    r = target.getBoundingClientRect();
  }
  const least = Math.min(56, r.height + 12);             // подсвечиваем хотя бы верх высокой карточки
  const below = vh - r.bottom >= r.top;
  let top = Math.max(6, r.top - 6), bottom = Math.min(vh - 6, r.bottom + 6);
  if (below) bottom = Math.max(top + least, Math.min(bottom, vh - need)); else top = Math.min(bottom - least, Math.max(top, need));
  Object.assign(spot.style, { left: Math.max(4, r.left - 6) + 'px', width: Math.min(window.innerWidth - 8, r.width + 12) + 'px', top: top + 'px', height: bottom - top + 'px' });
  if (below) card.style.top = bottom + 12 + 'px'; else card.style.bottom = vh - top + 12 + 'px';
}
function endTour() {
  save(tourKey(), true);
  tour = null;
  view.style.paddingBottom = '';
  overlay.replaceChildren();
  screen = tourHome();
  render();
  window.scrollTo(0, 0);
  checkUpdate(false);
}
// кнопка «Назад» телефона: предыдущий шаг, с первого шага — выход из тура
function tourBack() {
  if (tour.i) tourStep(tour.i - 1); else endTour();
}
function tourButton() {
  return [el('h2', null, 'Помощь'), el('button', { class: 'quiet', id: 'show-tour', onclick: startTour }, 'Как пользоваться')];
}
window.addEventListener('resize', () => tourPlace());
