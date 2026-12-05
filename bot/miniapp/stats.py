"""Stats for the miniapp reports/dashboard, built from task_events history."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from bot.db.repository import EventRepo


def _streak(done_dates: set, today) -> int:
    """Consecutive days with at least one done, ending today or yesterday."""
    if not done_dates:
        return 0
    cursor = today if today in done_dates else today - timedelta(days=1)
    if cursor not in done_dates:
        return 0
    streak = 0
    while cursor in done_dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


async def build_stats(conn, owner_id: int, tz, days: int) -> dict:
    now_local = datetime.now(tz)
    today = now_local.date()
    start_local = datetime.combine(today - timedelta(days=days - 1), datetime.min.time(), tzinfo=tz)
    events = await EventRepo(conn).list_for_owner(owner_id, start_local.astimezone(timezone.utc))

    per_day = defaultdict(int)
    totals = {"done": 0, "snooze": 0, "cancel": 0}
    series = {}
    for ev in events:
        created = datetime.fromisoformat(ev["created_at"]).astimezone(tz)
        kind = ev["event"]
        totals[kind] += 1
        if kind == "done":
            per_day[created.date()] += 1
        if ev["recurrence"]:  # series = recurring task id
            s = series.setdefault(ev["task_id"], {
                "task_id": ev["task_id"], "title": ev["title"],
                "done_dates": set(), "snooze": 0, "cancel": 0,
            })
            s["title"] = ev["title"]
            if kind == "done":
                s["done_dates"].add(created.date())
            elif kind == "snooze":
                s["snooze"] += 1
            else:
                s["cancel"] += 1

    days_list = []
    for i in range(days):
        d = today - timedelta(days=days - 1 - i)
        days_list.append({"date": d.isoformat(), "weekday": d.strftime("%a"), "done": per_day.get(d, 0)})

    series_list = []
    for s in series.values():
        done_count = len(s["done_dates"])
        entry = {
            "task_id": s["task_id"],
            "title": s["title"],
            "done": done_count,
            "snooze": s["snooze"],
            "streak": _streak(s["done_dates"], today),
            "last_done": max(s["done_dates"]).isoformat() if s["done_dates"] else None,
        }
        series_list.append(entry)
    series_list.sort(key=lambda x: (-x["streak"], -x["done"]))

    hints = []
    for s in series_list:
        if s["snooze"] >= 3 and s["snooze"] > s["done"]:
            hints.append(f"«{s['title']}» откладывается чаще, чем выполняется — стоит сдвинуть время")
    if totals["done"] == 0 and totals["snooze"] == 0:
        hints.append("История событий пока пуста: статистика накапливается с момента обновления")

    decided = totals["done"] + totals["cancel"]
    return {
        "days": days_list,
        "totals": totals,
        "completion_rate": round(100 * totals["done"] / decided) if decided else None,
        "series": series_list,
        "hints": hints,
    }
