"""/meals command: view today's meal anchors, log actual meals, configure usual times."""
import logging
import re
from datetime import datetime, timezone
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
            [InlineKeyboardButton(text=f"{MEAL_LABELS[m]} — поел сейчас", callback_data=f"meal:log:{m}")]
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

    return router
