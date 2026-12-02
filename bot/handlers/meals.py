"""/meals command: view today's meal anchors and log actual meal times."""
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.db.models import MealEntry
from bot.db.repository import MealRepo
from bot.meals import (
    MEALS, MEAL_LABELS, default_anchor_dt,
    effective_anchor_dt, reschedule_anchored_tasks,
)
from bot.tz_utils import get_user_tz_name

logger = logging.getLogger(__name__)


def setup_meals_router(task_repo, config, scheduler=None, bot: Bot = None, user_repo=None) -> Router:
    router = Router()
    meal_repo = MealRepo(task_repo.conn)

    async def _tz(user_id: int) -> ZoneInfo:
        tz_name = await get_user_tz_name(user_repo, user_id, config.timezone) if user_repo else config.timezone
        return ZoneInfo(tz_name)

    @router.message(Command("meals"))
    async def cmd_meals(message: Message) -> None:
        tz = await _tz(message.from_user.id)
        today = datetime.now(tz).date()
        entries = await meal_repo.get_for_date(message.from_user.id, today.isoformat())
        lines = ["🍽 <b>Якоря еды на сегодня</b>\n"]
        for meal in MEALS:
            entry = entries.get(meal)
            if entry:
                t = entry.eaten_at.astimezone(tz).strftime("%H:%M")
                lines.append(f"{MEAL_LABELS[meal]}: <b>{t}</b> (отмечено)")
            else:
                t = default_anchor_dt(meal, today, tz).strftime("%H:%M")
                lines.append(f"{MEAL_LABELS[meal]}: {t} (по расписанию)")
        lines.append("\nНажми кнопку, когда поел — привязанные напоминания сдвинутся.")
        lines.append("Без отметки напоминания придут по расписанию.")
        buttons = [
            [InlineKeyboardButton(text=f"{MEAL_LABELS[m]} — поел сейчас", callback_data=f"meal:log:{m}")]
            for m in MEALS
        ]
        await message.answer("\n".join(lines), parse_mode="HTML",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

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

    return router
