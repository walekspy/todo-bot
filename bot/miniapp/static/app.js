/* todo-bot miniapp — variant 2: vanilla JS, no build step. */
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) { tg.ready(); tg.expand(); }
const INIT_DATA = tg ? tg.initData : '';

const MEAL_NAMES = { breakfast: 'Завтрак', lunch: 'Обед', dinner: 'Ужин' };
const OFFSETS = [[0, 'Во время'], [15, '+15 мин'], [30, '+30 мин'], [-30, 'За 30 мин до']];
const WD = ['Вс', 'Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];

const state = { tab: 'dashboard', filter: 'today', period: 'week' };
const app = document.getElementById('app');

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function api(path, method = 'GET', body = null) {
  const opts = { method, headers: { 'x-telegram-init-data': INIT_DATA } };
  if (body !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch('/api' + path, opts);
  if (!resp.ok) {
    let detail = resp.status;
    try { detail = (await resp.json()).detail || detail; } catch (e) {}
    throw new Error(detail);
  }
  return resp.json();
}

function toast(text) {
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = text;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 2500);
}

function fail(e) { toast('Ошибка: ' + e.message); }

function topbar(title, sub) {
  return `<div class="topbar">${esc(title)}<span>${esc(sub)}</span></div>`;
}

function bars(days) {
  const max = Math.max(1, ...days.map(d => d.done));
  return '<div class="bars">' + days.map((d, i) => {
    const h = Math.round(90 * d.done / max);
    const wd = WD[new Date(d.date + 'T12:00').getDay()];
    const dim = (i >= days.length - 2) ? ' dim' : '';
    return `<div class="bar${dim}"><b>${d.done || ''}</b><i style="height:${Math.max(3, h)}px"></i>${wd}</div>`;
  }).join('') + '</div>';
}

function taskRow(t, actions = true) {
  const badges = [];
  if (t.anchor_meal) badges.push(`<span class="badge meal">${MEAL_NAMES[t.anchor_meal]}</span>`);
  if (t.recurrence) badges.push('<span class="badge">повтор</span>');
  if (t.source === 'google_doc') badges.push('<span class="badge doc">Google Doc</span>');
  const timeTxt = t.snoozed_until
    ? `<small>⏳ отложено до ${esc(t.snooze_human)} (было ${esc(t.remind_human)})</small>`
    : `<small>${esc(t.remind_human)}</small>`;
  const btns = actions ? `<div class="chips">
    <button class="iconbtn" onclick="act('${t.id}','done')">✓</button>
    <button class="iconbtn" onclick="act('${t.id}','snooze')">+30м</button>
    <button class="iconbtn" onclick="openTaskForm('${esc(t.id)}')">✎</button>
  </div>` : '';
  return `<div class="row"><div>${esc(t.title)}${badges.join('')}${timeTxt}</div>${btns}</div>`;
}

async function act(id, action) {
  try {
    if (action === 'snooze') await api(`/tasks/${id}/snooze`, 'POST', { minutes: 30 });
    else await api(`/tasks/${id}/${action}`, 'POST');
    toast(action === 'done' ? 'Выполнено' : action === 'snooze' ? 'Отложено на 30 мин' : 'Отменено');
    render();
  } catch (e) { fail(e); }
}

// ── Screens ──────────────────────────────────────────────────────────────

async function renderDashboard() {
  const [tasks, stats, meals] = await Promise.all([
    api('/tasks?filter=today'), api('/stats?period=week'), api('/meals'),
  ]);
  const today = new Date().toISOString().slice(0, 10);
  const todayDone = stats.days.length ? stats.days[stats.days.length - 1].done : 0;
  const anchoredToday = [];
  for (const m of meals.meals) {
    for (const t of m.tasks) if (t.date === today) anchoredToday.push(t);
  }
  anchoredToday.sort((a, b) => a.remind_local < b.remind_local ? -1 : 1);
  app.innerHTML = topbar('Главная', new Date().toLocaleDateString('ru-RU', { weekday: 'long', day: 'numeric', month: 'long' })) + `
    <div class="card stat">
      <div><b>${tasks.tasks.length}</b>задач сегодня</div>
      <div><b class="ok">${todayDone}</b>выполнено</div>
      <div><b class="wait">${stats.totals.snooze}</b>отложено за нед.</div>
    </div>
    <div class="card"><h3>Витамины сегодня</h3>
      ${anchoredToday.length ? anchoredToday.map(t => taskRow(t)).join('') : '<div class="muted">Привязанных к еде задач на сегодня нет</div>'}
    </div>
    <div class="card"><h3>Выполнено по дням</h3>${bars(stats.days)}</div>
    <div class="card"><h3>Серии без пропусков</h3>
      ${stats.series.length ? stats.series.slice(0, 5).map(s =>
        `<div class="row"><div>${esc(s.title)}</div><span class="${s.streak ? 'ok' : 'bad'}">${s.streak ? '🔥 ' + s.streak + ' дн.' : 'серия сброшена'}</span></div>`
      ).join('') : '<div class="muted">Серии появятся после первых выполнений</div>'}
    </div>`;
}

async function renderTasks() {
  const data = await api('/tasks?filter=' + state.filter);
  const filters = [['today', 'Сегодня'], ['week', 'Неделя'], ['all', 'Все'], ['done', 'Выполненные']];
  app.innerHTML = topbar('Задачи', 'список, фильтры, быстрые действия') + `
    <div class="card"><div class="chips">${filters.map(([k, label]) =>
      `<div class="chip${state.filter === k ? ' on' : ''}" onclick="setFilter('${k}')">${label}</div>`).join('')}</div></div>
    <div class="card">${data.tasks.length ? data.tasks.map(t => taskRow(t, state.filter !== 'done')).join('') : '<div class="muted">Пусто</div>'}</div>
    <button class="btn" onclick="openTaskForm()">+ Новая задача</button>`;
}

async function renderMeals() {
  const data = await api('/meals');
  app.innerHTML = topbar('Якоря еды', 'своё время, «поел», привязанные витамины') +
    data.meals.map(m => `
    <div class="card"><h3>${MEAL_NAMES[m.meal]}</h3>
      <div class="row"><div>Обычное время${m.custom ? '' : ' <span class="muted">(дефолт)</span>'}</div>
        <div class="chips"><input class="timeinput" id="time-${m.meal}" value="${esc(m.time)}">
        <button class="iconbtn" onclick="saveMealTime('${m.meal}')">✓</button></div></div>
      ${m.logged_at ? `<div class="muted" style="margin:4px 0">Сегодня отмечено: ${new Date(m.logged_at).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })}</div>` : ''}
      ${m.tasks.map(t => taskRow(t)).join('')}
      <button class="btn ghost" onclick="logMeal('${m.meal}')">Поел сейчас — сдвинуть напоминания</button>
    </div>`).join('') +
    `<div class="card"><div class="muted">Новое время применяется со следующего дня. «Поел» сдвигает только сегодняшние невыполненные напоминания (кроме «за N минут до»).</div></div>
     <button class="btn" onclick="openTaskForm(null, true)">+ Витамин к приёму пищи</button>`;
}

async function renderReports() {
  const stats = await api('/stats?period=' + state.period);
  app.innerHTML = topbar('Отчёты', 'история выполнений (task_events)') + `
    <div class="card"><div class="chips">
      <div class="chip${state.period === 'week' ? ' on' : ''}" onclick="setPeriod('week')">Неделя</div>
      <div class="chip${state.period === 'month' ? ' on' : ''}" onclick="setPeriod('month')">Месяц</div>
    </div></div>
    <div class="card stat">
      <div><b class="ok">${stats.completion_rate == null ? '—' : stats.completion_rate + '%'}</b>выполнено/отменено</div>
      <div><b>${stats.totals.done}</b>выполнено</div>
      <div><b>${stats.totals.snooze}</b>отложено</div>
    </div>
    <div class="card"><h3>По дням</h3>${bars(stats.days)}</div>
    <div class="card"><h3>По сериям</h3>
      ${stats.series.length ? stats.series.map(s =>
        `<div class="row"><div>${esc(s.title)}<small>выполнено ${s.done} · отложено ${s.snooze}${s.last_done ? ' · последнее ' + s.last_done : ''}</small></div>
        <span class="${s.streak ? 'ok' : 'muted'}">${s.streak ? '🔥 ' + s.streak : '—'}</span></div>`).join('') : '<div class="muted">Данных пока нет</div>'}
    </div>
    ${stats.hints.length ? `<div class="card"><h3>Подсказки</h3>${stats.hints.map(h => `<div class="muted" style="margin:4px 0">${esc(h)}</div>`).join('')}</div>` : ''}
    <button class="btn ghost" style="margin:14px" onclick="exportData()">Скачать экспорт (JSON)</button>`;
}

async function renderSettings() {
  const s = await api('/settings');
  app.innerHTML = topbar('Ещё', 'настройки бота и источники') + `
    <div class="card"><h3>Основное</h3>
      <div class="row"><div>Часовой пояс</div>
        <div class="chips"><input class="timeinput" style="width:180px" id="tz-input" value="${esc(s.timezone)}">
        <button class="iconbtn" onclick="saveTz()">✓</button></div></div>
      <div class="row"><div>Авто-повтор напоминания<small>каждые ${s.repeat_interval_min} минут до действия (настраивается в боте)</small></div></div>
      <div class="row"><div>Доставка напоминаний<small>куда приходят новые задачи по умолчанию</small></div>
        <div class="chips" id="f-def-delivery">
          ${s.delivery_targets.map(x =>
            `<div class="chip${x.id === s.default_delivery_chat_id ? ' on' : ''}" data-defdelivery="${x.id}" onclick="pickDefDelivery(${x.id})">${esc(x.label)}</div>`).join('')}
        </div></div>
    </div>
    <div class="card"><h3>Отслеживаемые документы</h3>
      ${s.sources.length ? s.sources.map(x =>
        `<div class="row"><div><a href="${esc(x.url)}" target="_blank">${esc(x.url.slice(0, 42))}…</a><span class="badge doc">${esc(x.type)}</span>
        <small>${x.last_checked ? 'проверен ' + new Date(x.last_checked).toLocaleString('ru-RU') : 'ещё не проверен'}</small></div></div>`).join('') : '<div class="muted">Источников нет — добавляются командой /watch в боте</div>'}
    </div>
    <div class="card"><h3>Распознавание и данные</h3>
      <div class="row"><div>Голос → текст</div><span class="muted">${esc(s.stt)}</span></div>
      <div class="row"><div>Резервная копия</div><span class="ok">${esc(s.backup)}</span></div>
      <button class="btn ghost" onclick="exportData()">Экспорт задач и событий (JSON)</button>
    </div>`;
}

// ── Task form (create + edit) ────────────────────────────────────────────

let editing = null;

async function openTaskForm(taskId = null, anchorOnly = false) {
  editing = null;
  if (taskId) {
    const data = await api('/tasks?filter=all');
    editing = data.tasks.find(t => t.id === taskId) || null;
  }
  const t = editing;
  const settings = await api('/settings');
  const anchored = anchorOnly || (t && t.anchor_meal);
  const selectedDelivery = t
    ? (t.notify_chat_id || settings.delivery_targets[0].id)
    : settings.default_delivery_chat_id;
  document.getElementById('modal-root').innerHTML = `
  <div class="modal-bg" onclick="if(event.target===this)closeModal()"><div class="modal">
    <h2>${t ? 'Редактировать задачу' : anchorOnly ? 'Новый витамин' : 'Новая задача'}</h2>
    <div class="label">Название</div>
    <input class="textinput" id="f-title" value="${t ? esc(t.title) : ''}" placeholder="Например: Магний">
    <div class="label">Доставка напоминаний</div>
    <div class="chips" id="f-delivery">
      ${settings.delivery_targets.map(x =>
        `<div class="chip${x.id === selectedDelivery ? ' on' : ''}" data-delivery="${x.id}" onclick="pickDelivery(${x.id})">${esc(x.label)}</div>`).join('')}
    </div>
    <div class="label">Привязка к еде</div>
    <div class="chips" id="f-meals">
      <div class="chip${!anchored ? ' on' : ''}" data-meal="" onclick="pickMeal('')">Нет, по времени</div>
      ${Object.entries(MEAL_NAMES).map(([k, v]) =>
        `<div class="chip${t && t.anchor_meal === k ? ' on' : anchorOnly && k === 'dinner' && !t ? '' : ''}" data-meal="${k}" onclick="pickMeal('${k}')">${v}</div>`).join('')}
    </div>
    <div id="f-anchor-block" style="display:${anchored ? 'block' : 'none'}">
      <div class="label">Когда напоминать</div>
      <div class="chips" id="f-offsets">
        ${OFFSETS.map(([v, label]) => `<div class="chip${t && t.anchor_offset_min === v ? ' on' : !t && v === 15 ? ' on' : ''}" data-offset="${v}" onclick="pickOffset(${v})">${label}</div>`).join('')}
      </div>
    </div>
    <div id="f-time-block" style="display:${anchored ? 'none' : 'block'}">
      <div class="label">Дата и время</div>
      <input class="textinput" id="f-time" type="datetime-local" value="${t ? esc(t.remind_local) : ''}">
    </div>
    <div class="label">Повторение</div>
    <div class="chips" id="f-rec">
      ${[['', 'Один раз'], ['daily', 'Каждый день'], ['weekdays', 'По будням']].map(([k, label]) =>
        `<div class="chip${t && t.recurrence && k === 'daily' ? ' on' : !t || !t.recurrence ? (k === '' ? ' on' : '') : ''}" data-rec="${k}" onclick="pickRec('${k}')">${label}</div>`).join('')}
    </div>
    <button class="btn" onclick="saveTask()">Сохранить</button>
    ${t ? `<button class="btn ghost" onclick="act('${t.id}','cancel');closeModal()">Отменить задачу / серию</button>` : ''}
  </div></div>`;
  if (anchorOnly && !t) pickMeal('breakfast');
  if (t && t.recurrence) pickRec(t.recurrence.includes('1-5') ? 'weekdays' : 'daily');
}

function closeModal() { document.getElementById('modal-root').innerHTML = ''; }

function _select(containerId, attr, value) {
  document.querySelectorAll(`#${containerId} .chip`).forEach(el =>
    el.classList.toggle('on', el.dataset[attr] === String(value)));
}
function pickMeal(meal) {
  _select('f-meals', 'meal', meal);
  document.getElementById('f-anchor-block').style.display = meal ? 'block' : 'none';
  document.getElementById('f-time-block').style.display = meal ? 'none' : 'block';
}
function pickOffset(v) { _select('f-offsets', 'offset', v); }
function pickRec(v) { _select('f-rec', 'rec', v); }
function pickDelivery(v) { _select('f-delivery', 'delivery', v); }
function _picked(containerId, attr) {
  const el = document.querySelector(`#${containerId} .chip.on`);
  return el ? el.dataset[attr] : '';
}

async function saveTask() {
  const title = document.getElementById('f-title').value.trim();
  if (!title) { toast('Введи название'); return; }
  const meal = _picked('f-meals', 'meal');
  const body = {
    title,
    anchor_meal: meal || null,
    anchor_offset_min: parseInt(_picked('f-offsets', 'offset') || '15', 10),
    recurrence: _picked('f-rec', 'rec') || null,
    delivery_chat_id: parseInt(_picked('f-delivery', 'delivery'), 10),
    remind_local: meal ? null : document.getElementById('f-time').value || null,
  };
  try {
    if (editing) {
      body.clear_anchor = !meal;
      await api('/tasks/' + editing.id, 'PATCH', body);
    } else {
      await api('/tasks', 'POST', body);
    }
    closeModal();
    toast('Сохранено');
    render();
  } catch (e) { fail(e); }
}

// ── Small actions ────────────────────────────────────────────────────────

async function saveMealTime(meal) {
  try {
    await api(`/meals/${meal}/time`, 'POST', { time: document.getElementById('time-' + meal).value });
    toast('Время сохранено'); render();
  } catch (e) { fail(e); }
}
async function logMeal(meal) {
  try {
    const r = await api(`/meals/${meal}/log`, 'POST');
    toast(r.moved.length ? `Сдвинуто: ${r.moved.length}` : 'Отмечено, сдвигать нечего');
    render();
  } catch (e) { fail(e); }
}
async function pickDefDelivery(chatId) {
  try {
    await api('/settings/delivery', 'POST', { delivery_chat_id: chatId });
    _select('f-def-delivery', 'defdelivery', chatId);
    toast('Доставка по умолчанию обновлена');
  } catch (e) { fail(e); }
}
async function saveTz() {
  try {
    await api('/settings/timezone', 'POST', { timezone: document.getElementById('tz-input').value.trim() });
    toast('Часовой пояс сохранён');
  } catch (e) { fail(e); }
}
function exportData() {
  fetch('/api/export', { headers: { 'x-telegram-init-data': INIT_DATA } })
    .then(r => r.blob()).then(blob => {
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'todo-bot-export.json';
      a.click();
    }).catch(fail);
}

function setFilter(f) { state.filter = f; render(); }
function setPeriod(p) { state.period = p; render(); }

// ── Router ───────────────────────────────────────────────────────────────

const SCREENS = { dashboard: renderDashboard, tasks: renderTasks, meals: renderMeals, reports: renderReports, settings: renderSettings };
async function render() {
  document.querySelectorAll('#tabs div').forEach(el => el.classList.toggle('on', el.dataset.tab === state.tab));
  app.innerHTML = '<div class="card muted">Загрузка…</div>';
  try { await SCREENS[state.tab](); } catch (e) {
    app.innerHTML = `<div class="err">Не удалось загрузить: ${esc(e.message)}. Открой миниапп из Telegram (нужна подпись initData) или включи dev-режим.</div>`;
  }
}
document.getElementById('tabs').addEventListener('click', e => {
  if (e.target.dataset.tab) {
    state.tab = e.target.dataset.tab;
    history.replaceState(null, '', '#' + state.tab);
    render();
  }
});
const initialTab = location.hash.slice(1);
if (SCREENS[initialTab]) state.tab = initialTab;
render();
