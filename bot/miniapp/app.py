"""FastAPI backend for the todo-bot Telegram Mini App (variant 2, local-only)."""
import json
import logging
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bot.config import Config
from bot.db.database import get_connection
from bot.db.models import Task, TaskStatus
from bot.db.repository import (
    MealRepo,
    TaskRepo,
    UserRepo,
    WatchedSourceRepo,
    _row_to_task,
)
from bot.meals import (
    MEALS,
    MEAL_LABELS,
    default_anchor_dt,
    default_meal_time,
    reschedule_anchored_tasks,
)
from bot.miniapp import service
from bot.miniapp.auth import InitDataError, validate_init_data
from bot.miniapp.stats import build_stats

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    remind_local: Optional[str] = None  # "YYYY-MM-DDTHH:MM" in user tz
    recurrence: Optional[str] = None    # "daily" | "weekdays" | None
    anchor_meal: Optional[str] = None
    anchor_offset_min: int = 15
    delivery_chat_id: Optional[int] = None  # private=user_id, group=notify_chat_id


class TaskPatch(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    remind_local: Optional[str] = None
    recurrence: Optional[str] = None  # explicit null clears
    anchor_meal: Optional[str] = None
    anchor_offset_min: Optional[int] = None
    delivery_chat_id: Optional[int] = None
    clear_anchor: bool = False


class SnoozeIn(BaseModel):
    minutes: int = 30


class MealTimeIn(BaseModel):
    time: str


class TzIn(BaseModel):
    timezone: str


class DeliveryIn(BaseModel):
    delivery_chat_id: int  # private=user_id, group=notify_chat_id


def _recurrence_cron(kind: Optional[str], local_dt: datetime) -> Optional[str]:
    if kind is None:
        return None
    if kind == "daily":
        return f"{local_dt.minute} {local_dt.hour} * * *"
    if kind == "weekdays":
        return f"{local_dt.minute} {local_dt.hour} * * 1-5"
    raise HTTPException(400, f"unknown recurrence: {kind}")


def _task_dict(task: Task, tz) -> dict:
    local = task.remind_at.astimezone(tz)
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status.value,
        "remind_local": local.strftime("%Y-%m-%dT%H:%M"),
        "remind_human": local.strftime("%d.%m %H:%M"),
        "snooze_human": (
            task.snoozed_until.astimezone(tz).strftime("%d.%m %H:%M") if task.snoozed_until else None
        ),
        "date": local.date().isoformat(),
        "recurrence": task.recurrence,
        "anchor_meal": task.anchor_meal,
        "anchor_offset_min": task.anchor_offset_min,
        "snoozed_until": task.snoozed_until.isoformat() if task.snoozed_until else None,
        "source": task.source,
        "notify_chat_id": task.notify_chat_id,
    }


def create_app(config: Config, bot=None, scheduler=None) -> FastAPI:
    app = FastAPI(title="todo-bot miniapp", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def no_store_frontend(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def current_user(request: Request) -> int:
        init_data = request.headers.get("x-telegram-init-data", "")
        if init_data:
            try:
                return validate_init_data(init_data, config.bot_token)
            except InitDataError as e:
                raise HTTPException(401, str(e))
        if config.miniapp_dev_user_id:
            return config.miniapp_dev_user_id
        raise HTTPException(401, "initData required")

    User = Depends(current_user)

    async def _get_owned_task(conn, task_id: str, user_id: int) -> Task:
        task = await TaskRepo(conn).get(task_id)
        if not task or task.owner_id != user_id:
            raise HTTPException(404, "task not found")
        return task

    def _parse_local(value: str, tz) -> datetime:
        try:
            naive = datetime.strptime(value, "%Y-%m-%dT%H:%M")
        except ValueError:
            raise HTTPException(400, "remind_local must be YYYY-MM-DDTHH:MM")
        return naive.replace(tzinfo=tz)

    async def _delivery_targets(conn, user_id: int) -> list[dict]:
        """Private chat plus delivery groups configured for chats the user is in."""
        targets = [{"id": user_id, "label": "Личка"}]
        async with conn.execute(
            """SELECT DISTINCT cs.notify_chat_id FROM chat_settings cs
               JOIN chat_members cm ON cm.chat_id = cs.chat_id
               WHERE cm.user_id=? AND cs.notify_chat_id IS NOT NULL""",
            (user_id,),
        ) as cur:
            chat_ids = [r[0] for r in await cur.fetchall()]
        for chat_id in chat_ids:
            label = f"Группа {chat_id}"
            if bot is not None:
                try:
                    chat = await bot.get_chat(chat_id)
                    label = chat.title or label
                except Exception:
                    pass
            targets.append({"id": chat_id, "label": label})
        return targets

    async def _resolve_delivery(conn, user_id: int, requested: Optional[int]) -> Optional[int]:
        targets = await _delivery_targets(conn, user_id)
        allowed = {t["id"] for t in targets}
        if requested is not None:
            target = requested
        else:
            # Explicit user choice from Settings; fall back to the first group.
            user = await UserRepo(conn).get(user_id)
            stored = user.default_delivery_chat_id if user else None
            target = stored if stored in allowed else next(
                (t["id"] for t in targets if t["id"] != user_id), user_id
            )
        if target not in allowed:
            raise HTTPException(400, "delivery chat is not allowed")
        return None if target == user_id else target

    # ── Tasks ────────────────────────────────────────────────────────────

    @app.get("/api/tasks")
    async def list_tasks(filter: str = "today", user_id: int = User):
        async with get_connection(config.database_path) as conn:
            tz = await service.get_tz(conn, config, user_id)
            today = datetime.now(tz).date()
            if filter == "done":
                query = "SELECT * FROM tasks WHERE owner_id=? AND status='done' ORDER BY updated_at DESC LIMIT 50"
                params = (user_id,)
            else:
                query = "SELECT * FROM tasks WHERE owner_id=? AND status IN ('pending','active') ORDER BY remind_at"
                params = (user_id,)
            async with conn.execute(query, params) as cur:
                tasks = [_row_to_task(r) for r in await cur.fetchall()]
            result = []
            for t in tasks:
                d = _task_dict(t, tz)
                if filter == "today" and d["date"] != today.isoformat():
                    continue
                if filter == "week" and not (today.isoformat() <= d["date"] <= (today + timedelta(days=7)).isoformat()):
                    continue
                result.append(d)
            return {"tasks": result, "timezone": str(tz)}

    @app.post("/api/tasks")
    async def create_task(payload: TaskIn, user_id: int = User):
        async with get_connection(config.database_path) as conn:
            tz = await service.get_tz(conn, config, user_id)
            now = datetime.now(tz)
            offset = max(-240, min(720, payload.anchor_offset_min))
            if payload.anchor_meal:
                if payload.anchor_meal not in MEALS:
                    raise HTTPException(400, "bad anchor_meal")
                overrides = await MealRepo(conn).get_default_times(user_id)
                local_dt = default_anchor_dt(payload.anchor_meal, now.date(), tz, offset, overrides)
                if local_dt <= now:
                    local_dt += timedelta(days=1)
            elif payload.remind_local:
                local_dt = _parse_local(payload.remind_local, tz)
            else:
                raise HTTPException(400, "remind_local or anchor_meal required")
            task = Task(
                title=payload.title.strip(),
                owner_id=user_id,
                chat_id=user_id,
                notify_chat_id=await _resolve_delivery(conn, user_id, payload.delivery_chat_id),
                remind_at=local_dt.astimezone(timezone.utc),
                due_at=local_dt.astimezone(timezone.utc),
                recurrence=_recurrence_cron(payload.recurrence, local_dt),
                anchor_meal=payload.anchor_meal,
                anchor_offset_min=offset,
            )
            repo = TaskRepo(conn)
            await repo.save(task)
            await service.schedule(scheduler, bot, config, repo, task)
            return {"task": _task_dict(task, tz)}

    @app.patch("/api/tasks/{task_id}")
    async def edit_task(task_id: str, payload: TaskPatch, user_id: int = User):
        async with get_connection(config.database_path) as conn:
            task = await _get_owned_task(conn, task_id, user_id)
            tz = await service.get_tz(conn, config, user_id)
            if "delivery_chat_id" in payload.model_fields_set:
                task.notify_chat_id = await _resolve_delivery(conn, user_id, payload.delivery_chat_id)
            if payload.title is not None:
                task.title = payload.title.strip() or task.title
            if payload.clear_anchor:
                task.anchor_meal = None
            elif payload.anchor_meal is not None:
                if payload.anchor_meal not in MEALS:
                    raise HTTPException(400, "bad anchor_meal")
                task.anchor_meal = payload.anchor_meal
            if payload.anchor_offset_min is not None:
                task.anchor_offset_min = max(-240, min(720, payload.anchor_offset_min))
            now = datetime.now(tz)
            time_changed = (
                payload.remind_local is not None
                or payload.clear_anchor
                or payload.anchor_meal is not None
                or payload.anchor_offset_min is not None
            )
            if task.anchor_meal:
                overrides = await MealRepo(conn).get_default_times(user_id)
                local_dt = default_anchor_dt(task.anchor_meal, now.date(), tz, task.anchor_offset_min, overrides)
                if local_dt <= now:
                    local_dt += timedelta(days=1)
            elif payload.remind_local:
                local_dt = _parse_local(payload.remind_local, tz)
            else:
                local_dt = task.remind_at.astimezone(tz)
            task.remind_at = local_dt.astimezone(timezone.utc)
            if time_changed:
                # An explicit time change must not stay hostage to an old
                # snooze: the snoozed_until gate silently defers the reminder.
                task.snoozed_until = None
            if "recurrence" in payload.model_fields_set:
                task.recurrence = _recurrence_cron(payload.recurrence, local_dt)
            repo = TaskRepo(conn)
            await repo.save(task)
            await service.schedule(scheduler, bot, config, repo, task)
            return {"task": _task_dict(task, tz)}

    @app.post("/api/tasks/{task_id}/done")
    async def done_task(task_id: str, user_id: int = User):
        async with get_connection(config.database_path) as conn:
            task = await _get_owned_task(conn, task_id, user_id)
            next_dt = await service.complete_task(conn, scheduler, bot, config, task)
            return {"ok": True, "next": next_dt.isoformat() if next_dt else None}

    @app.post("/api/tasks/{task_id}/snooze")
    async def snooze_task(task_id: str, payload: SnoozeIn, user_id: int = User):
        minutes = max(5, min(1440, payload.minutes))
        async with get_connection(config.database_path) as conn:
            task = await _get_owned_task(conn, task_id, user_id)
            until = await service.snooze_task(conn, scheduler, bot, config, task, minutes)
            return {"ok": True, "until": until.isoformat()}

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str, user_id: int = User):
        async with get_connection(config.database_path) as conn:
            task = await _get_owned_task(conn, task_id, user_id)
            await service.cancel_task(conn, task)
            return {"ok": True}

    # ── Meals ────────────────────────────────────────────────────────────

    @app.get("/api/meals")
    async def get_meals(user_id: int = User):
        async with get_connection(config.database_path) as conn:
            tz = await service.get_tz(conn, config, user_id)
            overrides = await MealRepo(conn).get_default_times(user_id)
            today = datetime.now(tz).date().isoformat()
            logged = await MealRepo(conn).get_for_date(user_id, today)
            meals = []
            for m in MEALS:
                async with conn.execute(
                    "SELECT * FROM tasks WHERE owner_id=? AND anchor_meal=? AND status IN ('pending','active') ORDER BY remind_at",
                    (user_id, m),
                ) as cur:
                    linked = [_row_to_task(r) for r in await cur.fetchall()]
                meals.append({
                    "meal": m,
                    "label": MEAL_LABELS[m],
                    "time": "%02d:%02d" % default_meal_time(m, overrides),
                    "custom": m in overrides,
                    "logged_at": logged[m].eaten_at.isoformat() if logged.get(m) else None,
                    "tasks": [_task_dict(t, tz) for t in linked],
                })
            return {"meals": meals}

    @app.post("/api/meals/{meal}/time")
    async def set_meal_time(meal: str, payload: MealTimeIn, user_id: int = User):
        if meal not in MEALS:
            raise HTTPException(400, "bad meal")
        try:
            dt_time.fromisoformat(payload.time)
        except ValueError:
            raise HTTPException(400, "time must be HH:MM")
        async with get_connection(config.database_path) as conn:
            await MealRepo(conn).set_default_time(user_id, meal, payload.time)
            return {"ok": True}

    @app.post("/api/meals/{meal}/log")
    async def log_meal(meal: str, user_id: int = User):
        if meal not in MEALS:
            raise HTTPException(400, "bad meal")
        async with get_connection(config.database_path) as conn:
            tz = await service.get_tz(conn, config, user_id)
            repo = TaskRepo(conn)
            now_utc = datetime.now(timezone.utc)
            today = now_utc.astimezone(tz).date()
            from bot.db.models import MealEntry
            await MealRepo(conn).upsert(MealEntry(
                owner_id=user_id, meal=meal, entry_date=today.isoformat(),
                eaten_at=now_utc, source="manual",
            ))
            shifted = await reschedule_anchored_tasks(
                repo, scheduler, bot, config, user_id, meal, now_utc, tz,
            )
            return {"ok": True, "moved": [
                {"title": t.title, "new_local": dt.isoformat()} for t, dt in shifted
            ]}

    # ── Stats / settings / export ────────────────────────────────────────

    @app.get("/api/stats")
    async def stats(period: str = "week", user_id: int = User):
        days = {"week": 7, "month": 30}.get(period)
        if days is None:
            raise HTTPException(400, "period must be week|month")
        async with get_connection(config.database_path) as conn:
            tz = await service.get_tz(conn, config, user_id)
            return await build_stats(conn, user_id, tz, days)

    @app.get("/api/settings")
    async def get_settings(user_id: int = User):
        async with get_connection(config.database_path) as conn:
            user = await UserRepo(conn).get(user_id)
            sources = [s for s in await WatchedSourceRepo(conn).list_all() if s.owner_id == user_id]
            targets = await _delivery_targets(conn, user_id)
            # User's own choice (Settings tab) wins; fall back to the first group.
            allowed = {t["id"] for t in targets}
            default_delivery = (
                user.default_delivery_chat_id
                if user and user.default_delivery_chat_id in allowed
                else next((t["id"] for t in targets if t["id"] != user_id), user_id)
            )
            return {
                "timezone": (user.timezone if user else None) or config.timezone,
                "delivery_targets": targets,
                "default_delivery_chat_id": default_delivery,
                "repeat_interval_min": 30,
                "sources": [
                    {"id": s.id, "url": s.url, "type": s.source_type,
                     "last_checked": s.last_checked.isoformat() if s.last_checked else None}
                    for s in sources
                ],
                "stt": "faster-whisper / vosk · локально",
                "backup": "ежедневно, /opt/backups",
            }

    @app.post("/api/settings/delivery")
    async def set_default_delivery(payload: DeliveryIn, user_id: int = User):
        async with get_connection(config.database_path) as conn:
            targets = await _delivery_targets(conn, user_id)
            if payload.delivery_chat_id not in {t["id"] for t in targets}:
                raise HTTPException(400, "delivery chat is not allowed")
            user_repo = UserRepo(conn)
            if await user_repo.get(user_id) is None:
                from bot.db.models import User
                await user_repo.upsert(User(telegram_id=user_id))
            await user_repo.set_default_delivery(user_id, payload.delivery_chat_id)
            return {"ok": True}

    @app.post("/api/settings/timezone")
    async def set_timezone(payload: TzIn, user_id: int = User):
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(payload.timezone)
        except Exception:
            raise HTTPException(400, "unknown IANA timezone")
        async with get_connection(config.database_path) as conn:
            await UserRepo(conn).set_timezone(user_id, payload.timezone)
            return {"ok": True}

    @app.get("/api/export")
    async def export(user_id: int = User):
        async with get_connection(config.database_path) as conn:
            tz = await service.get_tz(conn, config, user_id)
            async with conn.execute("SELECT * FROM tasks WHERE owner_id=?", (user_id,)) as cur:
                tasks = [_task_dict(_row_to_task(r), tz) for r in await cur.fetchall()]
            async with conn.execute(
                "SELECT task_id,event,title,created_at FROM task_events WHERE owner_id=? ORDER BY created_at",
                (user_id,),
            ) as cur:
                events = [dict(r) for r in await cur.fetchall()]
            return JSONResponse(
                {"tasks": tasks, "events": events},
                headers={"Content-Disposition": "attachment; filename=todo-bot-export.json"},
            )

    # ── Static frontend ──────────────────────────────────────────────────

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
