"""Meal anchor tests: default times, LLM-anchor parsing, rescheduling on meal log."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from bot.db.database import get_connection
from bot.db.models import Task, MealEntry
from bot.db.repository import TaskRepo, MealRepo
from bot.meals import default_anchor_dt, snap_next_to_default_anchor, reschedule_anchored_tasks
from bot.llm.extractor import extract_tasks


TZ = ZoneInfo("Asia/Vladivostok")


def test_default_anchor_dt():
    day = datetime(2026, 12, 2).date()
    dt = default_anchor_dt("dinner", day, TZ, offset_min=15)
    assert (dt.hour, dt.minute) == (19, 15)
    assert dt.tzinfo == TZ


def test_default_anchor_dt_user_override():
    day = datetime(2026, 12, 2).date()
    dt = default_anchor_dt("lunch", day, TZ, offset_min=15,
                           overrides={"lunch": "14:30"})
    assert (dt.hour, dt.minute) == (14, 45)
    # Other meals unaffected by the override
    dt2 = default_anchor_dt("dinner", day, TZ, overrides={"lunch": "14:30"})
    assert (dt2.hour, dt2.minute) == (19, 0)


@pytest.mark.asyncio
async def test_meal_settings_repo_roundtrip(tmp_path):
    async with get_connection(tmp_path / "test.db") as conn:
        meals = MealRepo(conn)
        assert await meals.get_default_times(1) == {}
        await meals.set_default_time(1, "lunch", "14:30")
        await meals.set_default_time(1, "lunch", "12:45")  # update
        await meals.set_default_time(1, "dinner", "20:00")
        times = await meals.get_default_times(1)
        assert times == {"lunch": "12:45", "dinner": "20:00"}
        # Per-user isolation
        assert await meals.get_default_times(2) == {}


def test_snap_next_to_default_anchor():
    task = Task(title="Магний", owner_id=1, chat_id=1,
                remind_at=datetime.now(timezone.utc),
                anchor_meal="dinner", anchor_offset_min=20)
    # Series advanced from a shifted time (e.g. 22:40) — snap back to 19:20
    next_local = datetime(2026, 12, 3, 22, 40, tzinfo=TZ)
    snapped = snap_next_to_default_anchor(task, next_local, TZ)
    assert (snapped.hour, snapped.minute) == (19, 20)
    assert snapped.date() == next_local.date()


@pytest.mark.asyncio
async def test_extract_anchor_from_llm_json():
    payload = ('[{"title": "Магний", "notes": null, "priority": "medium", '
               '"time_expression": null, "recurrence": "0 19 * * *", '
               '"anchor_meal": "dinner", "anchor_offset_min": 20}]')
    client = AsyncMock()
    client.complete = AsyncMock(return_value=payload)
    tasks = await extract_tasks(client, "напоминай магний каждый день через 20 минут после ужина",
                                tz_name="Asia/Vladivostok")
    assert len(tasks) == 1
    t = tasks[0]
    assert t.anchor_meal == "dinner"
    assert t.anchor_offset_min == 20
    assert t.recurrence == "0 19 * * *"
    local = t.remind_at.astimezone(TZ)
    assert (local.hour, local.minute) == (19, 20)
    # remind_at must be in the future
    assert t.remind_at > datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_extract_anchor_during_meal_zero_offset():
    """'Во время ужина' → offset=0 must survive (regression: `or 15` killed 0)."""
    payload = ('[{"title": "Омега", "notes": null, "priority": "medium", '
               '"time_expression": null, "recurrence": "0 19 * * *", '
               '"anchor_meal": "dinner", "anchor_offset_min": 0}]')
    client = AsyncMock()
    client.complete = AsyncMock(return_value=payload)
    tasks = await extract_tasks(client, "омега во время ужина каждый день", tz_name="Asia/Vladivostok")
    assert tasks[0].anchor_offset_min == 0
    local = tasks[0].remind_at.astimezone(TZ)
    assert (local.hour, local.minute) == (19, 0)


@pytest.mark.asyncio
async def test_extract_anchor_before_meal_negative_offset():
    """'За 30 минут до ужина' → offset=-30, remind at 18:30."""
    payload = ('[{"title": "Таблетка", "notes": null, "priority": "medium", '
               '"time_expression": null, "recurrence": null, '
               '"anchor_meal": "dinner", "anchor_offset_min": -30}]')
    client = AsyncMock()
    client.complete = AsyncMock(return_value=payload)
    tasks = await extract_tasks(client, "за 30 минут до ужина принять таблетку", tz_name="Asia/Vladivostok")
    assert tasks[0].anchor_offset_min == -30
    local = tasks[0].remind_at.astimezone(TZ)
    assert (local.hour, local.minute) == (18, 30)


@pytest.mark.asyncio
async def test_before_meal_task_not_shifted_on_meal_log(tmp_path):
    """Before-meal reminders are not rescheduled after the meal happened."""
    async with get_connection(tmp_path / "test.db") as conn:
        repo = TaskRepo(conn)
        now_utc = datetime.now(timezone.utc)
        today_local = now_utc.astimezone(TZ).date()
        before = Task(title="До ужина", owner_id=1, chat_id=1,
                      remind_at=default_anchor_dt("dinner", today_local, TZ, -30).astimezone(timezone.utc),
                      anchor_meal="dinner", anchor_offset_min=-30)
        await repo.save(before)
        shifted = await reschedule_anchored_tasks(repo, None, None, None, 1, "dinner", now_utc, TZ)
        assert shifted == []
        assert (await repo.get(before.id)).remind_at == before.remind_at


@pytest.mark.asyncio
async def test_meal_log_shifts_pending_tasks(tmp_path):
    async with get_connection(tmp_path / "test.db") as conn:
        repo = TaskRepo(conn)
        meals = MealRepo(conn)
        now_utc = datetime.now(timezone.utc)
        today_local = now_utc.astimezone(TZ).date()

        anchored = Task(title="Магний", owner_id=1, chat_id=1,
                        remind_at=default_anchor_dt("dinner", today_local, TZ, 15).astimezone(timezone.utc),
                        anchor_meal="dinner", anchor_offset_min=15)
        other_meal = Task(title="Витамин D", owner_id=1, chat_id=1,
                          remind_at=default_anchor_dt("breakfast", today_local, TZ, 15).astimezone(timezone.utc),
                          anchor_meal="breakfast")
        tomorrow = Task(title="Завтрашний", owner_id=1, chat_id=1,
                        remind_at=(now_utc + timedelta(days=1)),
                        anchor_meal="dinner")
        for t in (anchored, other_meal, tomorrow):
            await repo.save(t)

        eaten = now_utc - timedelta(minutes=10)  # ate 10 min ago
        await meals.upsert(MealEntry(owner_id=1, meal="dinner",
                                     entry_date=today_local.isoformat(),
                                     eaten_at=eaten, source="manual"))

        shifted = await reschedule_anchored_tasks(repo, None, None, None, 1, "dinner", eaten, TZ)
        # Only today's dinner-anchored task shifts
        assert len(shifted) == 1
        task, new_local = shifted[0]
        assert task.id == anchored.id
        updated = await repo.get(anchored.id)
        expected = eaten + timedelta(minutes=15)
        assert abs((updated.remind_at - expected).total_seconds()) < 2

        # Untouched: other meal + tomorrow's task
        assert (await repo.get(other_meal.id)).remind_at == other_meal.remind_at
        assert (await repo.get(tomorrow.id)).remind_at == tomorrow.remind_at
