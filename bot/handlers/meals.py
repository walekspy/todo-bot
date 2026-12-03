"""/meals command: view today's meal anchors, log actual meals, configure usual times."""
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.db.models import MealEntry
from bot.db.repository import MealRepo
from bot.meals import (
    MEALS, MEAL_LABELS, default_anchor_dt, reschedule_anchored_tasks,
)
from bot.tz_utils import get_user_tz_name

logger = logging.getLogger(__name__)

_TIME_RE = re.compile(r"^(\d{1,2})[:.](\d{2})$")


class MealSettingsSG(StatesGroup):
    waiting_time = State()


class MealAddSG(StatesGroup):
    waiting_title = State()
    waiting_offset = State()       # offset chosen via buttons
    waiting_custom_offset = State()


_OFFSET_CHOICES = (("Во время", 0), ("+15 мин", 15), ("+30 мин", 30), ("За 30 мин до", -30))
_RECURRENCES = {
    "daily": "Каждый день",
    "weekdays": "По будням",
    "once": "Один раз",
}


def _fmt_offset(offset: int) -> str:
    if offset == 0:
        return "во время еды"
    if offset < 0:
        return f"за {-offset} мин до еды"
    return f"+{offset} мин после еды"


async def _schedule_task(scheduler, task, bot, task_repo, config) -> None:
    if scheduler is None or not task.remind_at:
        return
    from bot.scheduler.jobs import task_reminder_job
    scheduler.add_job(
        task_reminder_job,
        trigger="date",
        run_date=task.remind_at,
        id=f"reminder_{task.id}",
        replace_existing=True,
        kwargs={
            "task_id": task.id,
            "bot": bot,
            "task_repo": task_repo,
            "config": config,
            "scheduler": scheduler,
        },
        misfire_grace_time=300,
        coalesce=True,
    )


def setup_meals_router(task_repo, config, scheduler=None, bot: Bot = None, user_repo=None) -> Router:
    router = Router()
    meal_repo = MealRepo(task_repo.conn)

    async def _tz(user_id: int) -> ZoneInfo:
        tz_name = await get_user_tz_name(user_repo, user_id, config.timezone) if user_repo else config.timezone
        return ZoneInfo(tz_name)

    async def _render(user_id: int, tz: ZoneInfo) -> tuple[str, InlineKeyboardMarkup]:
        today = datetime.now(tz).date()
        entries = await meal_repo.get_for_date(user_id, today.isoformat())
        overrides = await meal_repo.get_default_times(user_id)
        lines = ["🍽 <b>Якоря еды на сегодня</b>\n"]
        for meal in MEALS:
            entry = entries.get(meal)
            if entry:
                t = entry.eaten_at.astimezone(tz).strftime("%H:%M")
                lines.append(f"{MEAL_LABELS[meal]}: <b>{t}</b> (отмечено)")
            else:
                t = default_anchor_dt(meal, today, tz, overrides=overrides).strftime("%H:%M")
                note = "настроено" if meal in overrides else "по расписанию"
                lines.append(f"{MEAL_LABELS[meal]}: {t} ({note})")
        lines.append("\nНажми «поел» — привязанные напоминания сдвинутся.")
        lines.append("Без отметки напоминания придут по расписанию. ⚙️ — настроить своё время.")
        buttons = [
            [
                InlineKeyboardButton(text=f"{MEAL_LABELS[m]} — поел сейчас", callback_data=f"meal:log:{m}"),
                InlineKeyboardButton(text="➕", callback_data=f"meal:add:{m}"),
            ]
            for m in MEALS
        ]
        buttons.append([
            InlineKeyboardButton(text=f"⚙️ {MEAL_LABELS[m].split()[-1]}", callback_data=f"meal:set:{m}")
            for m in MEALS
        ])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)

    @router.message(Command("meals"))
    async def cmd_meals(message: Message) -> None:
        tz = await _tz(message.from_user.id)
        text, markup = await _render(message.from_user.id, tz)
        await message.answer(text, parse_mode="HTML", reply_markup=markup)

    @router.callback_query(F.data.startswith("meal:log:"))
    async def on_meal_log(callback: CallbackQuery) -> None:
        meal = callback.data.split(":", 2)[2]
        if meal not in MEALS:
            await callback.answer()
            return
        user_id = callback.from_user.id
        tz = await _tz(user_id)
        now_utc = datetime.now(timezone.utc)
        today = now_utc.astimezone(tz).date()
        await meal_repo.upsert(MealEntry(
            owner_id=user_id, meal=meal, entry_date=today.isoformat(),
            eaten_at=now_utc, source="manual",
        ))
        shifted = await reschedule_anchored_tasks(
            task_repo, scheduler, bot, config, user_id, meal, now_utc, tz,
        )
        text = f"✅ {MEAL_LABELS[meal]} отмечен: <b>{now_utc.astimezone(tz).strftime('%H:%M')}</b>"
        if shifted:
            text += "\n\n⏰ Сдвинуты напоминания:"
            for task, new_local in shifted:
                text += f"\n• {task.title} → <b>{new_local.strftime('%H:%M')}</b>"
        else:
            text += "\n\nПривязанных напоминаний на сегодня нет — они придут по расписанию."
        await callback.message.edit_text(text, parse_mode="HTML")
        await callback.answer("Отмечено!")

    @router.callback_query(F.data.startswith("meal:set:"))
    async def on_meal_set(callback: CallbackQuery, state: FSMContext) -> None:
        meal = callback.data.split(":", 2)[2]
        if meal not in MEALS:
            await callback.answer()
            return
        await state.set_state(MealSettingsSG.waiting_time)
        await state.update_data(meal=meal)
        await callback.message.answer(
            f"⚙️ Во сколько у тебя обычно {MEAL_LABELS[meal].split()[-1].lower()}?\n"
            "Введи время, например <b>13:30</b>:",
            parse_mode="HTML",
        )
        await callback.answer()

    @router.message(MealSettingsSG.waiting_time)
    async def on_meal_time_input(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        meal = data.get("meal")
        if meal not in MEALS:
            await state.clear()
            return
        match = _TIME_RE.match((message.text or "").strip())
        if not match:
            await message.answer("Не понял время. Введи в формате <b>ЧЧ:ММ</b>, например 08:30:",
                                 parse_mode="HTML")
            return
        h, m = int(match.group(1)), int(match.group(2))
        if h > 23 or m > 59:
            await message.answer("Такого времени не бывает 🙂 Введи ещё раз, например 13:30:")
            return
        hhmm = f"{h:02d}:{m:02d}"
        await meal_repo.set_default_time(message.from_user.id, meal, hhmm)
        await state.clear()
        tz = await _tz(message.from_user.id)
        text, markup = await _render(message.from_user.id, tz)
        await message.answer(
            f"✅ {MEAL_LABELS[meal]}: твоё обычное время — <b>{hhmm}</b>.\n\n" + text,
            parse_mode="HTML", reply_markup=markup,
        )

    # ── Manual add: /meals ➕ -> title -> offset -> recurrence (no LLM) ──

    def _offset_keyboard(prefix: str) -> InlineKeyboardMarkup:
        rows = [[InlineKeyboardButton(text=label, callback_data=f"{prefix}:{value}")]
                for label, value in _OFFSET_CHOICES]
        rows.append([InlineKeyboardButton(text="Своё…", callback_data=f"{prefix}:custom")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @router.callback_query(F.data.startswith("meal:add:"))
    async def on_add_start(callback: CallbackQuery, state: FSMContext) -> None:
        meal = callback.data.split(":", 2)[2]
        if meal not in MEALS:
            await callback.answer()
            return
        await state.set_state(MealAddSG.waiting_title)
        await state.update_data(meal=meal)
        await callback.message.answer(
            f"➕ Новый витамин/лекарство к якорю {MEAL_LABELS[meal]}.\nВведи название, например <b>Цинк</b>:",
            parse_mode="HTML",
        )
        await callback.answer()

    @router.message(MealAddSG.waiting_title)
    async def on_add_title(message: Message, state: FSMContext) -> None:
        title = (message.text or "").strip()
        if not title:
            await message.answer("Название пустое, введи ещё раз:")
            return
        await state.update_data(title=title[:200])
        await state.set_state(MealAddSG.waiting_offset)
        await message.answer(
            f"«{title}» — когда напоминать относительно еды?",
            reply_markup=_offset_keyboard("meal:addoff"),
        )

    @router.callback_query(F.data.startswith("meal:addoff:"))
    async def on_add_offset(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        if not data.get("title"):
            await callback.answer("Сессия истекла, начни заново из /meals", show_alert=True)
            return
        raw = callback.data.rsplit(":", 1)[1]
        if raw == "custom":
            await state.set_state(MealAddSG.waiting_custom_offset)
            await callback.message.answer(
                "Введи минуты относительно еды: <b>20</b> = через 20 мин после, "
                "<b>-20</b> = за 20 мин до, <b>0</b> = во время:",
                parse_mode="HTML",
            )
            await callback.answer()
            return
        await state.update_data(offset=int(raw))
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"meal:addrec:{key}")]
            for key, (label, _) in _RECURRENCES.items()
        ])
        await callback.message.edit_text(
            f"«{data['title']}» — {_fmt_offset(int(raw))}. Как повторять?",
            reply_markup=kb,
        )
        await callback.answer()

    @router.message(MealAddSG.waiting_custom_offset)
    async def on_add_custom_offset(message: Message, state: FSMContext) -> None:
        try:
            offset = int((message.text or "").strip())
            if not -240 <= offset <= 720:
                raise ValueError
        except ValueError:
            await message.answer("Нужно целое число от -240 до 720. Попробуй ещё раз:")
            return
        await state.update_data(offset=offset)
        await state.set_state(MealAddSG.waiting_offset)
        data = await state.get_data()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"meal:addrec:{key}")]
            for key, (label, _) in _RECURRENCES.items()
        ])
        await message.answer(
            f"«{data['title']}» — {_fmt_offset(offset)}. Как повторять?",
            reply_markup=kb,
        )

    @router.callback_query(F.data.startswith("meal:addrec:"))
    async def on_add_recurrence(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        key = callback.data.rsplit(":", 1)[1]
        if not data.get("title") or key not in _RECURRENCES:
            await callback.answer("Сессия истекла, начни заново из /meals", show_alert=True)
            return
        meal = data["meal"]
        offset = data.get("offset", 15)
        rec_label = _RECURRENCES[key]
        user_id = callback.from_user.id
        tz = await _tz(user_id)
        overrides = await meal_repo.get_default_times(user_id)
        today = datetime.now(tz).date()
        local_dt = default_anchor_dt(meal, today, tz, offset, overrides)
        if local_dt <= datetime.now(tz):
            local_dt += timedelta(days=1)
        rrule = None  # cron expression in the user's local time (engine: croniter)
        if key == "daily":
            rrule = f"{local_dt.minute} {local_dt.hour} * * *"
        elif key == "weekdays":
            rrule = f"{local_dt.minute} {local_dt.hour} * * 1-5"
        from bot.db.models import Task
        task = Task(
            title=data["title"],
            owner_id=user_id,
            chat_id=callback.message.chat.id,
            remind_at=local_dt.astimezone(timezone.utc),
            due_at=local_dt.astimezone(timezone.utc),
            recurrence=rrule,
            anchor_meal=meal,
            anchor_offset_min=offset,
        )
        await task_repo.save(task)
        await _schedule_task(scheduler, task, bot, task_repo, config)
        await state.clear()
        await callback.message.edit_text(
            f"✅ Создано: <b>{task.title}</b>\n"
            f"{MEAL_LABELS[meal]}, {_fmt_offset(offset)}, {rec_label.lower()}.\n"
            f"Первое напоминание: <b>{local_dt.strftime('%d.%m в %H:%M')}</b>",
            parse_mode="HTML",
        )
        await callback.answer("Создано!")

    # ── Bind existing task to a meal anchor (🍽 in task lists) ──

    @router.callback_query(F.data.startswith("meal:bind:"))
    async def on_bind_start(callback: CallbackQuery) -> None:
        task_id = callback.data.split(":", 2)[2]
        task = await task_repo.get(task_id)
        if not task or task.owner_id != callback.from_user.id:
            await callback.answer("Задача не найдена", show_alert=True)
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=MEAL_LABELS[m], callback_data=f"meal:bindmeal:{task_id}:{m}")]
            for m in MEALS
        ])
        await callback.message.answer(
            f"🍽 Привязать «{task.title}» к какому приёму пищи?",
            reply_markup=kb,
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("meal:bindmeal:"))
    async def on_bind_meal(callback: CallbackQuery) -> None:
        _, _, task_id, meal = callback.data.split(":", 3)
        if meal not in MEALS:
            await callback.answer()
            return
        rows = [[InlineKeyboardButton(text=label, callback_data=f"meal:bindoff:{task_id}:{meal}:{value}")]
                for label, value in _OFFSET_CHOICES]
        await callback.message.edit_text(
            f"{MEAL_LABELS[meal]} — когда напоминать?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer()

    @router.callback_query(F.data.startswith("meal:bindoff:"))
    async def on_bind_offset(callback: CallbackQuery) -> None:
        _, _, task_id, meal, raw_offset = callback.data.split(":", 4)
        task = await task_repo.get(task_id)
        if not task or task.owner_id != callback.from_user.id or meal not in MEALS:
            await callback.answer("Задача не найдена", show_alert=True)
            return
        offset = int(raw_offset)
        user_id = callback.from_user.id
        tz = await _tz(user_id)
        overrides = await meal_repo.get_default_times(user_id)
        today = datetime.now(tz).date()
        local_dt = default_anchor_dt(meal, today, tz, offset, overrides)
        if local_dt <= datetime.now(tz):
            local_dt += timedelta(days=1)
        task.anchor_meal = meal
        task.anchor_offset_min = offset
        task.remind_at = local_dt.astimezone(timezone.utc)
        if not task.due_at:
            task.due_at = task.remind_at
        await task_repo.save(task)
        await _schedule_task(scheduler, task, bot, task_repo, config)
        await callback.message.edit_text(
            f"✅ «{task.title}» привязано: {MEAL_LABELS[meal]}, {_fmt_offset(offset)}.\n"
            f"Следующее напоминание: <b>{local_dt.strftime('%d.%m в %H:%M')}</b>",
            parse_mode="HTML",
        )
        await callback.answer("Привязано!")

    return router
