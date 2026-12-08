"""Miniapp backend tests: auth, task CRUD, meals, stats."""
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest

from bot.config import Config
from bot.db.database import get_connection
from bot.miniapp.app import create_app
from bot.miniapp.auth import validate_init_data, InitDataError


def make_config(tmp_path) -> Config:
    return Config(
        bot_token="test-token",
        llm_provider="groq", llm_api_key="x", llm_model="", llm_fallback_key="",
        database_path=tmp_path / "test.db",
        gdrive_service_account_json=Path("unused"),
        gdrive_backup_folder_id=None, backup_chat_id=None,
        snooze_morning_hour=9, night_start_hour=23, night_end_hour=7,
        escalation_snooze_count=3, daily_summary_hour=22,
        timezone="UTC", google_tasks_token_path=None,
        miniapp_enabled=True, miniapp_dev_user_id=123,
    )


@pytest.fixture
async def client(tmp_path):
    config = make_config(tmp_path)
    async with get_connection(config.database_path):
        pass  # creates schema
    app = create_app(config)  # no bot/scheduler: scheduling is a no-op
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def signed_init_data(user_id: int = 123, token: str = "test-token") -> str:
    import time
    auth_date = str(int(time.time()))
    user = json.dumps({"id": user_id, "first_name": "Test"})
    pairs = {"auth_date": auth_date, "query_id": "AAtest", "user": user}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    from urllib.parse import urlencode
    return urlencode(pairs)


def test_init_data_signature():
    data = signed_init_data()
    assert validate_init_data(data, "test-token") == 123
    with pytest.raises(InitDataError):
        validate_init_data(data, "wrong-token")
    with pytest.raises(InitDataError):
        validate_init_data("", "test-token")


@pytest.mark.asyncio
async def test_auth_required_and_dev_mode(client):
    # Dev mode: no header -> dev user 123
    r = await client.get("/api/tasks?filter=all")
    assert r.status_code == 200
    # Bad signature is rejected even in dev mode
    r = await client.get("/api/tasks", headers={"x-telegram-init-data": "bad=1&hash=x"})
    assert r.status_code == 401
    # Valid signature accepted
    r = await client.get("/api/tasks?filter=all",
                         headers={"x-telegram-init-data": signed_init_data()})
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_anchored_task_lifecycle(client):
    r = await client.post("/api/tasks", json={
        "title": "Омега", "anchor_meal": "dinner", "anchor_offset_min": 0,
    })
    assert r.status_code == 200, r.text
    task = r.json()["task"]
    assert task["remind_local"].endswith("T19:00")  # default dinner 19:00, offset 0
    assert task["anchor_meal"] == "dinner"
    assert task["recurrence"] is None

    # Personal dinner time applies to new anchored tasks
    await client.post("/api/meals/dinner/time", json={"time": "20:30"})
    r = await client.post("/api/tasks", json={
        "title": "Магний", "anchor_meal": "dinner", "anchor_offset_min": 15,
        "recurrence": "daily",
    })
    t2 = r.json()["task"]
    assert t2["remind_local"].endswith("T20:45")
    assert t2["recurrence"] == "45 20 * * *"

    # Done on non-recurring -> status done + event logged
    r = await client.post(f"/api/tasks/{task['id']}/done")
    assert r.json()["next"] is None
    r = await client.get("/api/tasks?filter=done")
    assert any(t["id"] == task["id"] for t in r.json()["tasks"])

    # Done on recurring daily -> advances, stays pending
    r = await client.post(f"/api/tasks/{t2['id']}/done")
    assert r.json()["next"] is not None
    r = await client.get("/api/tasks?filter=all")
    titles = [t["title"] for t in r.json()["tasks"]]
    assert "Магний" in titles and "Омега" not in titles

    # Stats count both done events
    r = await client.get("/api/stats?period=week")
    assert r.json()["totals"]["done"] == 2


@pytest.mark.asyncio
async def test_fixed_task_and_snooze_cancel(client):
    r = await client.post("/api/tasks", json={
        "title": "Позвонить", "remind_local": "2027-01-10T15:00",
    })
    task = r.json()["task"]
    assert task["remind_local"] == "2027-01-10T15:00"

    r = await client.post(f"/api/tasks/{task['id']}/snooze", json={"minutes": 30})
    assert r.status_code == 200

    r = await client.patch(f"/api/tasks/{task['id']}", json={"title": "Позвонить врачу"})
    assert r.json()["task"]["title"] == "Позвонить врачу"
    # Title-only edit keeps remind_at and recurrence semantics
    assert r.json()["task"]["recurrence"] is None

    r = await client.post(f"/api/tasks/{task['id']}/cancel")
    assert r.status_code == 200
    r = await client.get("/api/tasks?filter=all")
    assert r.json()["tasks"] == []


@pytest.mark.asyncio
async def test_ownership_isolation(client):
    r = await client.post("/api/tasks", json={
        "title": "Чужая", "remind_local": "2027-01-10T15:00",
    })
    task_id = r.json()["task"]["id"]
    other = signed_init_data(user_id=999)
    r = await client.post(f"/api/tasks/{task_id}/done",
                          headers={"x-telegram-init-data": other})
    assert r.status_code == 404
    r = await client.get("/api/tasks?filter=all",
                         headers={"x-telegram-init-data": other})
    assert r.json()["tasks"] == []


@pytest.mark.asyncio
async def test_reminder_job_survives_closed_injected_repo(tmp_path, monkeypatch):
    """Regression: miniapp used to schedule jobs with a per-request repo whose
    connection was closed before the job fired -> ValueError: no active connection."""
    from datetime import datetime, timezone
    from bot.db.models import Task
    from bot.db.repository import TaskRepo
    from bot.scheduler.jobs import task_reminder_job

    config = make_config(tmp_path)
    task = Task(title="Витамины", owner_id=123, chat_id=123,
                remind_at=datetime.now(timezone.utc))
    async with get_connection(config.database_path) as conn:
        await TaskRepo(conn).save(task)
        closed_repo = TaskRepo(conn)
    # `closed_repo` now points at a closed connection, like the old miniapp jobs.

    sent = []
    async def fake_send(bot, task, config):
        sent.append(task.id)
    monkeypatch.setattr("bot.scheduler.jobs.send_task_reminder", fake_send)

    await task_reminder_job(task.id, bot=None, task_repo=closed_repo,
                            config=config, scheduler=None)
    assert sent == [task.id]


@pytest.mark.asyncio
async def test_default_delivery_setting_persists_and_validates(tmp_path):
    config = make_config(tmp_path)
    async with get_connection(config.database_path) as conn:
        await conn.execute("INSERT INTO chat_members(chat_id,user_id) VALUES(?,?)",
                           (-1003900901220, 123))
        await conn.execute("INSERT INTO chat_settings(chat_id,notify_chat_id) VALUES(?,?)",
                           (-1003900901220, -1003905697895))
        await conn.commit()
    app = create_app(config)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        # Without an explicit setting the default is the delivery group.
        r = await c.get("/api/settings")
        assert r.json()["default_delivery_chat_id"] == -1003905697895

        # User picks private delivery in Settings.
        r = await c.post("/api/settings/delivery", json={"delivery_chat_id": 123})
        assert r.status_code == 200
        r = await c.get("/api/settings")
        assert r.json()["default_delivery_chat_id"] == 123

        # New task without explicit delivery now goes to private.
        r = await c.post("/api/tasks", json={
            "title": "Личное", "remind_local": "2027-01-10T07:00",
        })
        assert r.json()["task"]["notify_chat_id"] is None

        # Chats outside delivery_targets are rejected.
        r = await c.post("/api/settings/delivery", json={"delivery_chat_id": -42})
        assert r.status_code == 400

        # Stale stored value (user left the chat) falls back to computed default.
        async with get_connection(config.database_path) as conn:
            await conn.execute("DELETE FROM chat_settings")
            await conn.commit()
        r = await c.get("/api/settings")
        assert r.json()["default_delivery_chat_id"] == 123


@pytest.mark.asyncio
async def test_delivery_defaults_to_hugin_and_validates(tmp_path):
    config = make_config(tmp_path)
    async with get_connection(config.database_path) as conn:
        await conn.execute("INSERT INTO chat_members(chat_id,user_id) VALUES(?,?)",
                           (-1003900901220, 123))
        await conn.execute("INSERT INTO chat_settings(chat_id,notify_chat_id) VALUES(?,?)",
                           (-1003900901220, -1003905697895))
        await conn.commit()
    app = create_app(config)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/api/settings")
        assert r.json()["default_delivery_chat_id"] == -1003905697895
        assert r.json()["delivery_targets"][0]["label"] == "Личка"

        # Omitted delivery -> configured group (Hugin)
        r = await c.post("/api/tasks", json={
            "title": "Витамины", "remind_local": "2027-01-10T07:00",
        })
        task = r.json()["task"]
        assert task["notify_chat_id"] == -1003905697895

        # Explicit private delivery -> notify_chat_id cleared
        r = await c.post("/api/tasks", json={
            "title": "Личное", "remind_local": "2027-01-10T08:00",
            "delivery_chat_id": 123,
        })
        assert r.json()["task"]["notify_chat_id"] is None

        # Existing task can be moved between delivery targets
        r = await c.patch(f"/api/tasks/{task['id']}", json={"delivery_chat_id": 123})
        assert r.json()["task"]["notify_chat_id"] is None
        r = await c.patch(f"/api/tasks/{task['id']}", json={"delivery_chat_id": -1003905697895})
        assert r.json()["task"]["notify_chat_id"] == -1003905697895

        # Arbitrary chats are forbidden
        r = await c.post("/api/tasks", json={
            "title": "Чужой чат", "remind_local": "2027-01-10T08:00",
            "delivery_chat_id": -999999,
        })
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_edit_clears_snooze_and_preserves_on_other_fields(client):
    # Create a task and snooze it.
    r = await client.post("/api/tasks", json={
        "title": "Эдвент", "remind_local": "2027-01-10T17:00",
    })
    task = r.json()["task"]
    r = await client.post(f"/api/tasks/{task['id']}/snooze", json={"minutes": 30})
    assert r.status_code == 200
    r = await client.get("/api/tasks?filter=all")
    task = next(t for t in r.json()["tasks"] if t["id"] == task["id"])
    assert task["snoozed_until"] is not None

    # Changing only the title keeps the snooze.
    r = await client.patch(f"/api/tasks/{task['id']}", json={"title": "Эдвент 2"})
    assert r.json()["task"]["snoozed_until"] is not None

    # Changing the time explicitly clears the snooze — the reminder must
    # follow the new time, not the old snooze.
    r = await client.patch(f"/api/tasks/{task['id']}", json={"remind_local": "2027-01-10T20:00"})
    body = r.json()["task"]
    assert body["snoozed_until"] is None
    assert body["remind_local"] == "2027-01-10T20:00"


@pytest.mark.asyncio
async def test_meals_endpoint_and_validation(client):
    r = await client.get("/api/meals")
    meals = {m["meal"]: m for m in r.json()["meals"]}
    assert meals["breakfast"]["time"] == "08:00"
    assert meals["breakfast"]["custom"] is False
    r = await client.post("/api/meals/breakfast/time", json={"time": "09:15"})
    assert r.status_code == 200
    r = await client.get("/api/meals")
    meals = {m["meal"]: m for m in r.json()["meals"]}
    assert meals["breakfast"]["time"] == "09:15"
    assert meals["breakfast"]["custom"] is True
    r = await client.post("/api/meals/breakfast/time", json={"time": "25:99"})
    assert r.status_code == 400
    r = await client.post("/api/meals/breakfast/log")
    assert r.status_code == 200
    assert r.json()["moved"] == []
