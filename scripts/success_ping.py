import http.client
import os
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from log import LOGGER

REQUEST_TIMEOUT_SECONDS = 10.0
RETRY_DELAYS_SECONDS = (1.0, 2.0, 4.0, 8.0)


def is_ping_url(url: str) -> bool:
    if not url.isascii() or any(character.isspace() for character in url):
        return False
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.port != 0
        )
    except ValueError:
        return False


def describe_ping_error(error: Exception) -> str:
    """주소가 로그에 남지 않게 오류의 종류만 돌려준다."""
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    reason = getattr(error, "reason", None)
    return type(reason if isinstance(reason, Exception) else error).__name__


def send_success_ping() -> bool:
    """SUCCESS_PING_URL이 있으면 동기화에 성공했다고 그 주소에 요청한다.

    요청이 끊기면 받는 서비스가 알려 주므로 서버가 꺼진 것도 알 수 있다. 요청이
    실패해도 이미 끝난 동기화는 성공으로 둔다.
    """
    url = os.environ.get("SUCCESS_PING_URL", "").strip()
    if not url:
        return False
    if not is_ping_url(url):
        LOGGER.warning(
            "SUCCESS_PING_URL이 https 주소가 아니어서 성공 신호를 보내지 않습니다"
        )
        return False

    reason = ""
    for delay in (0.0, *RETRY_DELAYS_SECONDS):
        if delay:
            time.sleep(delay)
        try:
            with urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT_SECONDS):
                LOGGER.info("성공 신호를 보냈습니다")
                return True
        except (OSError, http.client.HTTPException) as exc:
            reason = describe_ping_error(exc)
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
    LOGGER.warning("성공 신호를 보내지 못했습니다: %s", reason)
    return False
