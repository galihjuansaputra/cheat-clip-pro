"""Remember Gemini models whose quota ran out, so later calls skip them for a while.

Without this, every transcript window and every later analysis retried the
exhausted model first, waited for its error, and only then fell back. A model
that reports an exhausted daily/minute quota is skipped for
QUOTA_COOLDOWN_SECONDS (or the retry delay the API asks for, when longer).
"""

import re
import threading
import time
from typing import Dict, Iterable, List, Optional

QUOTA_COOLDOWN_SECONDS = 1800.0
_RETRY_DELAY_RE = re.compile(r"retry[_ ]?delay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", re.IGNORECASE)
_RETRY_IN_RE = re.compile(r"retry in (\d+(?:\.\d+)?)\s*s", re.IGNORECASE)

_lock = threading.Lock()
_cooldown_until: Dict[str, float] = {}


def is_quota_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(x in low for x in ("429", "resource_exhausted", "resource exhausted", "quota"))


def is_auth_error(err_text: str) -> bool:
    """Errors that no other model can fix with the same key."""
    low = (err_text or "").lower()
    return any(x in low for x in (
        "api key not valid", "api_key_invalid", "invalid api key", "permission_denied",
        "permission denied", "unauthenticated", " 401", " 403", "401 ", "403 ",
    ))


def _requested_delay(err_text: str) -> Optional[float]:
    for rx in (_RETRY_DELAY_RE, _RETRY_IN_RE):
        m = rx.search(err_text or "")
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    return None


def mark_exhausted(model: str, err_text: str = "", now: Optional[float] = None) -> float:
    """Put a model in cooldown; returns the cooldown length in seconds."""
    now = time.time() if now is None else now
    delay = max(QUOTA_COOLDOWN_SECONDS, _requested_delay(err_text) or 0.0)
    with _lock:
        _cooldown_until[model] = now + delay
    return delay


def in_cooldown(model: str, now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    with _lock:
        until = _cooldown_until.get(model)
        if until is None:
            return False
        if until <= now:
            _cooldown_until.pop(model, None)
            return False
        return True


def available(models: Iterable[str], now: Optional[float] = None) -> List[str]:
    """Models not in cooldown, in their original order."""
    return [m for m in models if not in_cooldown(m, now)]


def reset() -> None:
    with _lock:
        _cooldown_until.clear()
