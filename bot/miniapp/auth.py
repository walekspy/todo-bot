"""Telegram Mini App initData validation (HMAC-SHA256 per Telegram docs)."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


class InitDataError(ValueError):
    pass


def validate_init_data(init_data: str, bot_token: str, max_age_sec: int = 86400) -> int:
    """Validate Telegram WebApp initData, return telegram user_id.

    Raises InitDataError on any signature/expiry/format problem.
    """
    if not init_data:
        raise InitDataError("empty initData")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise InitDataError("missing hash")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        raise InitDataError("bad signature")
    auth_date = int(pairs.get("auth_date", "0") or 0)
    if max_age_sec and time.time() - auth_date > max_age_sec:
        raise InitDataError("initData expired")
    try:
        user = json.loads(pairs.get("user", "{}"))
        return int(user["id"])
    except (ValueError, KeyError, TypeError) as e:
        raise InitDataError(f"bad user field: {e}") from e
