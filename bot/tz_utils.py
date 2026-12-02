"""Per-user timezone helpers: resolve city names / IANA names, geolocate, read DB."""
import logging
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Common city/country names (lowercase) → IANA timezone
CITY_ALIASES = {
    "владивосток": "Asia/Vladivostok",
    "москва": "Europe/Moscow",
    "мск": "Europe/Moscow",
    "moscow": "Europe/Moscow",
    "кемерово": "Asia/Novokuznetsk",
    "новосибирск": "Asia/Novosibirsk",
    "екб": "Asia/Yekaterinburg",
    "екатеринбург": "Asia/Yekaterinburg",
    "питер": "Europe/Moscow",
    "спб": "Europe/Moscow",
    "вьетнам": "Asia/Ho_Chi_Minh",
    "vietnam": "Asia/Ho_Chi_Minh",
    "нячанг": "Asia/Ho_Chi_Minh",
    "nha trang": "Asia/Ho_Chi_Minh",
    "хошимин": "Asia/Ho_Chi_Minh",
    "ho chi minh": "Asia/Ho_Chi_Minh",
    "ханой": "Asia/Ho_Chi_Minh",
    "дананг": "Asia/Ho_Chi_Minh",
    "фукуок": "Asia/Ho_Chi_Minh",
    "муйне": "Asia/Ho_Chi_Minh",
    "таиланд": "Asia/Bangkok",
    "бангкок": "Asia/Bangkok",
    "паттайя": "Asia/Bangkok",
    "пхукет": "Asia/Bangkok",
    "бали": "Asia/Makassar",
    "индонезия": "Asia/Jakarta",
    "дубай": "Asia/Dubai",
    "оаэ": "Asia/Dubai",
    "тбилиси": "Asia/Tbilisi",
    "армения": "Asia/Yerevan",
    "казахстан": "Asia/Almaty",
    "алматы": "Asia/Almaty",
    "турция": "Europe/Istanbul",
    "стамбул": "Europe/Istanbul",
    "шанхай": "Asia/Shanghai",
    "китай": "Asia/Shanghai",
    "сеул": "Asia/Seoul",
    "токио": "Asia/Tokyo",
}

# Lazy TimezoneFinder singleton (loads ~60MB of data on first use)
_tf = None


def resolve_tz_name(text: str) -> Optional[str]:
    """Resolve user input (city name or IANA name) to a valid IANA tz name."""
    query = (text or "").strip().lower().rstrip(".,!")
    if not query:
        return None
    if query in CITY_ALIASES:
        return CITY_ALIASES[query]
    # Try as IANA name ("Asia/Ho_Chi_Minh", case-insensitive: "asia/ho chi minh")
    iana = query.replace(" ", "_")
    for candidate in (iana, iana.title()):
        try:
            ZoneInfo(candidate)
            return candidate
        except Exception:
            continue
    return None


def tz_from_coords(lat: float, lon: float) -> Optional[str]:
    """Resolve IANA timezone from coordinates (offline, via timezonefinder)."""
    global _tf
    try:
        if _tf is None:
            from timezonefinder import TimezoneFinder
            _tf = TimezoneFinder()
        return _tf.timezone_at(lat=lat, lng=lon)
    except Exception as e:
        logger.warning("timezonefinder failed for (%s, %s): %s", lat, lon, e)
        return None


def format_offset(dt: datetime) -> str:
    """UTC offset like '+7' / '+10:30'."""
    off = dt.utcoffset()
    if off is None:
        return "UTC"
    total_min = int(off.total_seconds() // 60)
    sign = "+" if total_min >= 0 else "-"
    total_min = abs(total_min)
    h, m = divmod(total_min, 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


async def get_user_tz_name(user_repo, telegram_id: int, default: str) -> str:
    """User's stored timezone or the global default."""
    if user_repo is None:
        return default
    try:
        user = await user_repo.get(telegram_id)
    except Exception as e:
        logger.warning("get_user_tz_name failed: %s", e)
        return default
    tz_name = getattr(user, "timezone", None) if user else None
    if not tz_name:
        return default
    try:
        ZoneInfo(tz_name)
        return tz_name
    except Exception:
        logger.warning("Invalid stored tz %r for user %s", tz_name, telegram_id)
        return default
