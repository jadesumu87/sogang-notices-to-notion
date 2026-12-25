import copy
import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import socket
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    urlencode,
    unquote,
    urljoin,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)

from log import LOGGER
from settings import (
    ATTACHMENT_EXT_PATTERN,
    ATTACHMENT_HINTS,
    ATTACHMENT_LINK_PATTERN,
    BASE_SITE,
    BASE_URL,
    CONTENT_TYPE_OVERRIDES,
    IMAGE_EXT_PATTERN,
    USER_AGENT,
    get_attachment_allowed_domains,
    has_attachment_query_key,
)

DEFAULT_ANNOTATIONS = {
    "bold": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
    "code": False,
    "color": "default",
}

CSS_COLOR_MAP = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "blue": (0, 0, 255),
    "green": (0, 128, 0),
    "yellow": (255, 255, 0),
    "orange": (255, 165, 0),
    "purple": (128, 0, 128),
    "pink": (255, 192, 203),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "brown": (165, 42, 42),
}
URL_TEXT_PATTERN = re.compile(
    r"(https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+|"
    r"www\.[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+)"
)
TRAILING_URL_PUNCTUATION = ").,;]"
MAX_NORMALIZED_URL_LENGTH = 8192
MAX_NOTION_URL_LENGTH = 2000
MAX_INTEGER_TEXT_LENGTH = 128
MAX_INTEGER_DIGITS = 18
MAX_TABLE_ROWS = 200
MAX_TABLE_COLUMNS = 100
MAX_TABLE_CELLS = 5000
MAX_TABLE_ROWS_PER_BLOCK = 100
MAX_RICH_TEXT_ITEMS = 100
MAX_RICH_TEXT_CONTENT_LENGTH = 2000


def normalize_notion_text_identity(text: str) -> str:
    return (text or "").replace("\u200b", "")


def normalize_title_key(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def parse_datetime(date_text: str) -> Optional[str]:
    match = re.search(r"(\d{4})[.\-](\d{2})[.\-](\d{2})", date_text)
    if not match:
        return None
    year, month, day = match.groups()
    time_match = re.search(r"(\d{2}):(\d{2})(?::(\d{2}))?", date_text)
    if time_match:
        hour, minute, second = time_match.groups()
        if not second:
            second = "00"
    else:
        hour, minute, second = "00", "00", "00"
    try:
        parsed = datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            tzinfo=timezone(timedelta(hours=9)),
        )
    except ValueError:
        return None
    return parsed.isoformat()


def parse_compact_datetime(date_text: Optional[str]) -> Optional[str]:
    if not date_text:
        return None
    digits = re.sub(r"[^0-9]", "", str(date_text))
    if len(digits) >= 14:
        year, month, day = digits[0:4], digits[4:6], digits[6:8]
        hour, minute, second = digits[8:10], digits[10:12], digits[12:14]
        return parse_datetime(
            f"{year}-{month}-{day} {hour}:{minute}:{second}"
        )
    if len(digits) >= 8:
        year, month, day = digits[0:4], digits[4:6], digits[6:8]
        return parse_datetime(f"{year}-{month}-{day}")
    return parse_datetime(str(date_text))


def normalize_date_key(date_text: Optional[str]) -> str:
    if not date_text:
        return ""
    match = re.search(r"\d{4}-\d{2}-\d{2}", date_text)
    if match:
        return match.group(0)
    return date_text[:10]


def compute_body_hash(
    blocks: list[dict[str, Any]],
    image_mode: str = "",
) -> str:
    payload_value: object
    if image_mode:
        payload_value = {"image_mode": image_mode, "blocks": blocks}
    else:
        payload_value = blocks
    payload = json.dumps(
        payload_value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_content_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def normalize_content_sha256(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        return ""
    return normalized


def has_image_blocks(blocks: list[dict[str, Any]]) -> bool:
    if not blocks:
        return False
    for block in blocks:
        if block.get("type") == "image":
            return True
    return False


# 본문 해시는 업로드 ID가 아닌 원본 URL을 기준으로 계산해 재업로드에도 유지한다.
def build_uploaded_image_hash_block(
    source_url: str,
    caption: Optional[list[dict[str, Any]]] = None,
    content_sha256: str = "",
) -> dict[str, Any]:
    identity_url = (
        normalize_attachment_identity_url(source_url)
        or str(source_url or "").strip()
    )
    block: dict[str, Any] = {
        "type": "image",
        "image": {
            "type": "uploaded_external",
            "source_url": identity_url,
        },
    }
    if caption:
        block["image"]["caption"] = caption
    normalized_content_sha256 = normalize_content_sha256(content_sha256)
    if normalized_content_sha256:
        block["image"]["content_sha256"] = normalized_content_sha256
    return block


# 파일과 PDF도 업로드 ID 대신 원본 URL로 정규화해 동기화 결과를 안정적으로 비교한다.
def build_uploaded_file_hash_block(
    source_url: str,
    as_pdf: bool,
    content_sha256: str = "",
) -> dict[str, Any]:
    identity_url = (
        normalize_attachment_identity_url(source_url)
        or str(source_url or "").strip()
    )
    block_type = "pdf" if as_pdf else "file"
    block: dict[str, Any] = {
        "type": block_type,
        block_type: {
            "type": "uploaded_external",
            "source_url": identity_url,
        },
    }
    normalized_content_sha256 = normalize_content_sha256(content_sha256)
    if normalized_content_sha256:
        block[block_type]["content_sha256"] = normalized_content_sha256
    return block


# 긴 JSON 상태도 Notion rich_text 속성에 안전하게 저장할 수 있게 짧은 조각으로 나눠 둔다.
def build_rich_text_chunks(
    text: str,
    chunk_size: int = 1900,
) -> list[dict[str, Any]]:
    if not text:
        return []
    chunks: list[dict[str, Any]] = []
    for idx in range(0, len(text), chunk_size):
        chunks.append(
            {
                "type": "text",
                "text": {"content": text[idx : idx + chunk_size]},
            }
        )
    return chunks


def normalize_body_blocks_for_hash(
    blocks: list[dict[str, Any]],
    upload_files: bool,
    media_content_state: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    if not blocks:
        return []
    normalized: list[dict[str, Any]] = []
    content_hashes = {
        (
            str(entry.get("type") or ""),
            normalize_attachment_identity_url(str(entry.get("source_url") or "")),
        ): normalize_content_sha256(entry.get("content_sha256"))
        for entry in media_content_state or []
    }
    for block in blocks:
        block_type = block.get("type")
        if block_type == "image":
            image = block.get("image", {})
            url = image.get("external", {}).get("url") or ""
            if (
                upload_files
                and image.get("type") == "external"
                and url
                and is_allowed_external_download_url(url)
            ):
                content_sha256 = content_hashes.get(
                    ("image", normalize_attachment_identity_url(url)), ""
                )
                if media_content_state is not None and not content_sha256:
                    normalized.append(block)
                    continue
                normalized.append(
                    build_uploaded_image_hash_block(
                        url,
                        image.get("caption"),
                        content_sha256,
                    )
                )
            else:
                normalized.append(block)
            continue
        if block_type == "embed":
            embed = block.get("embed", {})
            url = embed.get("url") or ""
            if (
                upload_files
                and is_embed_file_candidate(url)
                and is_allowed_external_download_url(url, require_file_hint=True)
            ):
                filename = derive_filename_from_url(url, fallback="file")
                marker_type = "pdf" if is_pdf_name_or_url(filename, url) else "file"
                content_sha256 = content_hashes.get(
                    (marker_type, normalize_attachment_identity_url(url)), ""
                )
                if media_content_state is not None and not content_sha256:
                    normalized.append(block)
                    continue
                normalized.append(
                    build_uploaded_file_hash_block(
                        url,
                        as_pdf=marker_type == "pdf",
                        content_sha256=content_sha256,
                    )
                )
            else:
                normalized.append(block)
            continue
        normalized.append(block)
    return normalized


def normalize_detail_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    raw_url = raw_url.strip()
    if (
        not raw_url
        or len(raw_url) > MAX_NORMALIZED_URL_LENGTH
        or any(ord(character) < 32 or ord(character) == 127 for character in raw_url)
    ):
        return None
    lowered = raw_url.lower()
    if lowered in {"#", "#/", "javascript:void(0)", "javascript:void(0);"}:
        return None
    if lowered.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    try:
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        parsed = urlparse(raw_url)
        if parsed.scheme in {"javascript", "mailto", "tel", "data"}:
            return None
        if not parsed.scheme or not parsed.netloc:
            if raw_url.startswith("/"):
                base = urlparse(BASE_URL)
                parsed = urlparse(f"{base.scheme}://{base.netloc}{raw_url}")
            else:
                return None
        base_site = urlparse(BASE_SITE)
        if (
            parsed.scheme != "https"
            or parsed.hostname != base_site.hostname
            or parsed.username is not None
            or parsed.password is not None
            or any(character.isspace() for character in parsed.netloc)
        ):
            return None
        if parsed.port not in {None, 443}:
            return None
        query = parse_qs(parsed.query)
        drop_keys = {"introPkId", "option", "page"}
        query_items: list[tuple[str, str]] = []
        for key in sorted(query):
            if key in drop_keys:
                continue
            for value in query[key]:
                query_items.append((key, value))
        new_query = urlencode(query_items, doseq=True)
        normalized = urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, "", new_query, "")
        )
    except (UnicodeError, ValueError):
        return None
    return (
        normalized
        if len(normalized) <= MAX_NORMALIZED_URL_LENGTH
        else None
    )


def normalize_file_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    raw_url = raw_url.strip()
    if (
        not raw_url
        or len(raw_url) > MAX_NORMALIZED_URL_LENGTH
        or any(ord(character) < 32 or ord(character) == 127 for character in raw_url)
    ):
        return None
    lowered = raw_url.lower()
    if lowered in {"#", "#/", "javascript:void(0)", "javascript:void(0);"}:
        return None
    if lowered.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    try:
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        absolute = urljoin(BASE_SITE, raw_url)
        if len(absolute) > MAX_NORMALIZED_URL_LENGTH:
            return None
        parsed = urlsplit(absolute)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or any(character.isspace() for character in parsed.netloc)
        ):
            return None
        parsed.port
        encoded = encode_url(absolute)
        if len(encoded) > MAX_NORMALIZED_URL_LENGTH:
            return None
        encoded_parts = urlsplit(encoded)
        encoded_parts.port
        normalized = urlunsplit(
            (
                encoded_parts.scheme,
                encoded_parts.netloc,
                encoded_parts.path,
                encoded_parts.query,
                "",
            )
        )
    except (UnicodeError, ValueError):
        return None
    return normalized


def normalize_attachment_identity_url(raw_url: Optional[str]) -> str:
    normalized = normalize_file_url(raw_url)
    if not normalized:
        return ""
    parsed = urlsplit(normalized)
    identity_keys = {
        "sg",
        "fileid",
        "file_id",
        "fileno",
        "file_no",
        "fileseq",
        "file_seq",
        "attachid",
        "attach_id",
        "attachno",
        "attach_no",
    }
    identity_query = sorted(
        (key.lower(), value)
        for key, value in parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        if key.lower() in identity_keys
    )
    return urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            urlencode(identity_query, doseq=True),
            "",
        )
    )


def is_allowed_attachment_host(host: str, allowed_domains: tuple[str, ...]) -> bool:
    if not host:
        return False
    host = host.strip().lower().rstrip(".")
    for domain in allowed_domains:
        domain = domain.strip().lower().rstrip(".")
        if domain and (host == domain or host.endswith(f".{domain}")):
            return True
    return False


def is_attachment_candidate(
    url: str,
    text: str,
    allow_domain_only: bool = False,
) -> tuple[bool, bool]:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    allowed_domains = get_attachment_allowed_domains()
    lowered_url = url.lower()
    ext_match = bool(
        ATTACHMENT_EXT_PATTERN.search(url) or ATTACHMENT_EXT_PATTERN.search(text)
    )
    hint_match = any(hint in lowered_url for hint in ATTACHMENT_HINTS)
    link_match = bool(ATTACHMENT_LINK_PATTERN.search(url))
    path_match = "/file-fe-prd/board/" in parsed.path
    strong_match = ext_match or hint_match or link_match or path_match
    text_hint = "첨부" in text or "다운로드" in text
    query_hint = has_attachment_query_key(url)
    minimal_signal = strong_match or text_hint or query_hint
    allowed_host = is_allowed_attachment_host(host, allowed_domains)

    if not allowed_host:
        return False, False

    if allow_domain_only:
        if not minimal_signal:
            return False, False
        return True, not strong_match

    if strong_match:
        return True, False
    return False, False


# 실제 다운로드에도 같은 허용 목록을 적용해 본문 미디어와 첨부파일 정책을 맞춘다.
def is_allowed_external_download_url(
    url: str,
    require_file_hint: bool = False,
) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    allowed_domains = get_attachment_allowed_domains()
    if not is_allowed_attachment_host(host, allowed_domains):
        return False
    if not require_file_hint:
        return True
    allowed, _ = is_attachment_candidate(url, url, allow_domain_only=True)
    return allowed


def is_public_network_address(raw_address: str) -> bool:
    try:
        address = ipaddress.ip_address(raw_address)
    except ValueError:
        return False
    return (
        address.is_global
        and not address.is_loopback
        and not address.is_private
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


class HostLookupError(socket.gaierror):
    """주소를 조회하지 못한 일시적 장애. 위험한 주소로 확인된 경우와 구분한다."""

    def __init__(self, hostname: str, cause: OSError) -> None:
        super().__init__(cause.errno, cause.strerror or str(cause))
        self.hostname = hostname


def resolve_public_network_address_info(
    hostname: str,
    port: int,
) -> tuple[Any, ...]:
    """공개 주소면 조회 결과를, 위험한 주소면 빈 값을 돌려준다.

    조회 자체가 실패하면 HostLookupError를 올린다.
    """
    try:
        address_info = socket.getaddrinfo(
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
    except (UnicodeError, ValueError):
        return ()
    except OSError as exc:
        raise HostLookupError(hostname, exc) from exc
    if not address_info:
        return ()
    addresses = {str(entry[4][0]) for entry in address_info if entry[4]}
    if not addresses or not all(
        is_public_network_address(address) for address in addresses
    ):
        return ()
    return tuple(address_info)


def is_safe_external_download_target(
    url: str,
    require_file_hint: bool = False,
) -> bool:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or port not in {None, 443}:
        return False
    if not is_allowed_external_download_url(
        url,
        require_file_hint=require_file_hint,
    ):
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    return bool(resolve_public_network_address_info(hostname, 443))


def normalize_attachment_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "")).strip().lower()


def extract_attachment_name(attachment: dict[str, Any]) -> str:
    name = attachment.get("name") or ""
    if name:
        return name
    url = attachment.get("external", {}).get("url") or ""
    if not url:
        return ""
    params = parse_qs(urlparse(url).query)
    name = params.get("sg", [""])[0].strip()
    if name:
        return name
    return Path(urlparse(url).path).name


def strip_dataview_prefix(filename: str) -> str:
    if re.match(r"^\d{10}", filename):
        return filename[10:]
    return filename


def replace_body_image_urls(
    body_blocks: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not body_blocks or not attachments:
        return body_blocks
    name_map: dict[str, list[str]] = {}
    for attachment in attachments:
        name = extract_attachment_name(attachment)
        key = normalize_attachment_name(name)
        url = attachment.get("external", {}).get("url") or ""
        if key and url:
            candidates = name_map.setdefault(key, [])
            if url not in candidates:
                candidates.append(url)
    if not name_map:
        return body_blocks
    image_groups: dict[str, list[dict[str, Any]]] = {}
    for block in body_blocks:
        if block.get("type") != "image":
            continue
        image = block.get("image", {})
        if image.get("type") != "external":
            continue
        url = image.get("external", {}).get("url") or ""
        if not url:
            continue
        parsed = urlparse(url)
        if "/dataview/board/" not in parsed.path:
            continue
        filename = unquote(Path(parsed.path).name)
        if not filename:
            continue
        key = normalize_attachment_name(strip_dataview_prefix(filename))
        if key:
            image_groups.setdefault(key, []).append(image)
    replaced = 0
    for key, images in image_groups.items():
        candidates = name_map.get(key, [])
        if not candidates:
            continue
        if len(candidates) == 1:
            replacements = candidates * len(images)
        elif len(candidates) == len(images):
            replacements = candidates
        else:
            continue
        for image, replacement in zip(
            images,
            replacements,
            strict=True,
        ):
            url = image.get("external", {}).get("url") or ""
            if replacement != url:
                image["external"]["url"] = replacement
                replaced += 1
    if replaced:
        LOGGER.info("본문 이미지 URL 치환: %s개", replaced)
    return body_blocks

def build_site_headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Referer": BASE_URL,
        "Accept-Encoding": "identity",
    }


def is_image_name_or_url(name: str, url: str) -> bool:
    if IMAGE_EXT_PATTERN.search(name or ""):
        return True
    return bool(IMAGE_EXT_PATTERN.search(url or ""))


def is_pdf_name_or_url(name: str, url: str) -> bool:
    # PDF 판별도 쿼리 문자열 앞까지만 정확히 끊어야 .pdfx 같은 오탐을 막을 수 있다.
    if re.search(r"\.pdf(?:$|\?)", name or "", re.IGNORECASE):
        return True
    return bool(re.search(r"\.pdf(?:$|\?)", url or "", re.IGNORECASE))


def is_embed_file_candidate(url: str) -> bool:
    if not url:
        return False
    if ATTACHMENT_EXT_PATTERN.search(url):
        return True
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    for key in ("filename", "fileName", "file_name", "sg"):
        value = params.get(key)
        if not value:
            continue
        candidate = value[0]
        if candidate and ATTACHMENT_EXT_PATTERN.search(candidate):
            return True
    allowed, _ = is_attachment_candidate(url, url, allow_domain_only=True)
    return allowed
def truncate_utf8(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes]
    while truncated and (truncated[-1] & 0xC0) == 0x80:
        truncated = truncated[:-1]
    return truncated.decode("utf-8", errors="ignore")


def sanitize_filename(name: str, fallback: str = "file") -> str:
    cleaned = re.sub(r"[\r\n]+", " ", (name or "")).strip()
    if not cleaned:
        return fallback
    cleaned = cleaned.replace("\"", "'")
    max_bytes = 900
    if len(cleaned.encode("utf-8")) <= max_bytes:
        return cleaned
    stem, ext = os.path.splitext(cleaned)
    if ext:
        ext_bytes = len(ext.encode("utf-8"))
        trimmed_stem = truncate_utf8(stem, max_bytes - ext_bytes)
        return f"{trimmed_stem}{ext}" if trimmed_stem else truncate_utf8(cleaned, max_bytes)
    return truncate_utf8(cleaned, max_bytes)


def derive_filename_from_url(url: str, fallback: str = "file") -> str:
    parsed = urlparse(url)
    name = unquote(Path(parsed.path).name)
    params = parse_qs(parsed.query)
    query_name = ""
    for key in ("filename", "fileName", "file_name", "sg", "name"):
        value = params.get(key)
        if value:
            candidate = value[0].strip()
            if candidate:
                query_name = candidate
                break
    if query_name:
        if not name:
            return query_name
        if "." not in name and "." in query_name:
            return query_name
        if name.lower() in {"download", "download3", "file"}:
            return query_name
    if name:
        return name
    return fallback


def guess_content_type_from_filename(filename: str) -> Optional[str]:
    ext = os.path.splitext(filename)[1].lower()
    if ext in CONTENT_TYPE_OVERRIDES:
        return CONTENT_TYPE_OVERRIDES[ext]
    return mimetypes.guess_type(filename)[0]


def normalize_content_type(
    raw_content_type: Optional[str],
    filename: str,
    url: str,
) -> str:
    cleaned = (raw_content_type or "").split(";", 1)[0].strip().lower()
    if cleaned and cleaned not in {"application/octet-stream", "binary/octet-stream"}:
        return cleaned
    guessed = guess_content_type_from_filename(filename)
    if not guessed:
        guessed = mimetypes.guess_type(url)[0]
    if guessed:
        return guessed
    return cleaned or "application/octet-stream"
def normalize_content_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    raw_url = raw_url.strip()
    if (
        not raw_url
        or len(raw_url) > MAX_NORMALIZED_URL_LENGTH
        or any(ord(character) < 32 or ord(character) == 127 for character in raw_url)
    ):
        return None
    try:
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        parsed = urlsplit(raw_url)
        if parsed.scheme in {"javascript", "mailto", "tel", "data"}:
            return None
        if not parsed.scheme:
            raw_url = urljoin(BASE_SITE, raw_url)
            parsed = urlsplit(raw_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or any(character.isspace() for character in parsed.netloc)
        ):
            return None
        parsed.port
        encoded = encode_url(raw_url)
        if len(encoded) > MAX_NORMALIZED_URL_LENGTH:
            return None
        encoded_parts = urlsplit(encoded)
        encoded_parts.port
    except (UnicodeError, ValueError):
        return None
    return encoded


QUERY_SAFE_CHARS = "/?:@-._~!$&'()*+,;=%"


def encode_url(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    path = quote(parsed.path, safe="/%")
    query = quote(parsed.query, safe=QUERY_SAFE_CHARS)
    fragment = quote(parsed.fragment, safe=QUERY_SAFE_CHARS)
    return urlunsplit((parsed.scheme, parsed.netloc, path, query, fragment))


def is_valid_notion_url(url: Optional[str], allow_mailto: bool = True) -> bool:
    if (
        not url
        or len(url) > MAX_NOTION_URL_LENGTH
        or any(ch.isspace() for ch in url)
    ):
        return False
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme in {"http", "https"}:
            parsed.port
            return bool(
                parsed.hostname
                and parsed.username is None
                and parsed.password is None
            )
        if allow_mailto and scheme in {"mailto", "tel"}:
            return bool(parsed.path)
    except (UnicodeError, ValueError):
        return False
    return False


def resolve_iframe_embed_url(raw_url: Optional[str]) -> Optional[str]:
    normalized = normalize_content_url(raw_url)
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    qs = parse_qs(parsed.query)
    file_values = qs.get("file")
    if file_values:
        candidate = file_values[0]
        if candidate:
            file_url = normalize_content_url(candidate)
            if file_url:
                return file_url
    return normalized


def normalize_link_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    lowered = cleaned.lower()
    if lowered.startswith(("mailto:", "tel:")):
        return cleaned
    return normalize_content_url(cleaned)


def split_text_with_links(text: str) -> list[tuple[str, Optional[str]]]:
    if not text:
        return []
    parts: list[tuple[str, Optional[str]]] = []
    last_index = 0
    for match in URL_TEXT_PATTERN.finditer(text):
        start, end = match.span()
        if start > last_index:
            parts.append((text[last_index:start], None))
        url_text = match.group(0)
        trimmed = url_text.rstrip(TRAILING_URL_PUNCTUATION)
        suffix = url_text[len(trimmed) :]
        if trimmed:
            link = trimmed
            if link.lower().startswith("www."):
                link = "https://" + link
            normalized_link = normalize_content_url(link)
            parts.append((trimmed, normalized_link or None))
        if suffix:
            parts.append((suffix, None))
        last_index = end
    if last_index < len(text):
        parts.append((text[last_index:], None))
    return parts


def build_image_block(url: str) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "image",
        "image": {"type": "external", "external": {"url": url}},
    }


def build_embed_block(url: str) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "embed",
        "embed": {"url": url},
    }


def build_file_block(upload_id: str) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "file",
        "file": {"type": "file_upload", "file_upload": {"id": upload_id}},
    }


def build_pdf_block(upload_id: str) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "pdf",
        "pdf": {"type": "file_upload", "file_upload": {"id": upload_id}},
    }


def build_space_rich_text() -> list[dict[str, Any]]:
    return [
        {
            "type": "text",
            "text": {"content": "\u00a0"},
            "annotations": dict(DEFAULT_ANNOTATIONS),
        }
    ]


def build_container_block(
    rich_text: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "quote",
        "quote": {
            "rich_text": rich_text or [],
            "color": "default",
        },
    }


def rich_text_item_content(item: dict[str, Any]) -> str:
    text_payload = item.get("text")
    if not isinstance(text_payload, dict):
        return ""
    return str(text_payload.get("content") or "")


def rich_text_item_link(item: dict[str, Any]) -> object:
    text_payload = item.get("text")
    if not isinstance(text_payload, dict):
        return None
    return text_payload.get("link")


def visible_character_count(text: str) -> int:
    return sum(1 for character in text if not character.isspace())


def rich_text_pair_mergeable(
    first: dict[str, Any],
    second: dict[str, Any],
) -> bool:
    return (
        first.get("type") == "text"
        and second.get("type") == "text"
        and isinstance(first.get("text"), dict)
        and isinstance(second.get("text"), dict)
        and len(rich_text_item_content(first))
        + len(rich_text_item_content(second))
        <= MAX_RICH_TEXT_CONTENT_LENGTH
    )


def merge_rich_text_pair(
    first: dict[str, Any],
    second: dict[str, Any],
) -> dict[str, Any]:
    first_content = rich_text_item_content(first)
    second_content = rich_text_item_content(second)
    base = (
        first
        if visible_character_count(first_content)
        >= visible_character_count(second_content)
        else second
    )
    merged = copy.deepcopy(base)
    merged["text"]["content"] = first_content + second_content
    return merged


def merge_matching_rich_text(
    items: list[dict[str, Any]],
    matches: Callable[[dict[str, Any], dict[str, Any]], bool],
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for item in items:
        if (
            merged
            and rich_text_pair_mergeable(merged[-1], item)
            and matches(merged[-1], item)
        ):
            merged[-1] = merge_rich_text_pair(merged[-1], item)
        else:
            merged.append(item)
    return merged


def merge_smallest_rich_text_pairs(
    items: list[dict[str, Any]],
    matches: Callable[[dict[str, Any], dict[str, Any]], bool],
) -> list[dict[str, Any]]:
    merged = list(items)
    counts = [
        visible_character_count(rich_text_item_content(item))
        for item in merged
    ]
    while len(merged) > MAX_RICH_TEXT_ITEMS:
        best: Optional[tuple[int, int]] = None
        for index in range(len(merged) - 1):
            if not (
                rich_text_pair_mergeable(merged[index], merged[index + 1])
                and matches(merged[index], merged[index + 1])
            ):
                continue
            candidate = (min(counts[index], counts[index + 1]), index)
            if best is None or candidate < best:
                best = candidate
        if best is None:
            break
        index = best[1]
        merged[index:index + 2] = [
            merge_rich_text_pair(merged[index], merged[index + 1])
        ]
        counts[index:index + 2] = [counts[index] + counts[index + 1]]
    return merged


def fit_rich_text_items(
    rich_text: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if len(rich_text) <= MAX_RICH_TEXT_ITEMS:
        return rich_text
    items = merge_matching_rich_text(
        rich_text,
        lambda first, second: (
            first.get("annotations") == second.get("annotations")
            and rich_text_item_link(first) == rich_text_item_link(second)
        ),
    )
    if len(items) > MAX_RICH_TEXT_ITEMS:
        items = merge_matching_rich_text(
            items,
            lambda first, second: (
                rich_text_item_link(first) == rich_text_item_link(second)
                and (
                    not rich_text_item_content(first).strip()
                    or not rich_text_item_content(second).strip()
                )
            ),
        )
    if len(items) > MAX_RICH_TEXT_ITEMS:
        items = merge_smallest_rich_text_pairs(
            items,
            lambda first, second: (
                rich_text_item_link(first) == rich_text_item_link(second)
            ),
        )
    if len(items) > MAX_RICH_TEXT_ITEMS:
        items = merge_smallest_rich_text_pairs(
            items,
            lambda first, second: True,
        )
    return items


def build_table_row_block(
    cells: list[list[dict[str, Any]]],
) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "table_row",
        "table_row": {"cells": cells},
    }


def build_table_blocks(
    rows: list[list[list[dict[str, Any]]]],
    has_column_header: bool,
    has_row_header: bool,
) -> list[dict[str, Any]]:
    if not rows or len(rows) > MAX_TABLE_ROWS:
        return []
    table_width = max((len(row) for row in rows), default=0)
    source_cell_count = sum(len(row) for row in rows)
    normalized_cell_count = len(rows) * table_width
    if (
        table_width <= 0
        or table_width > MAX_TABLE_COLUMNS
        or source_cell_count > MAX_TABLE_CELLS
        or normalized_cell_count > MAX_TABLE_CELLS
    ):
        return []
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        if len(row) < table_width:
            row = row + [[] for _ in range(table_width - len(row))]
        normalized_rows.append(build_table_row_block(row))
    if len(normalized_rows) <= MAX_TABLE_ROWS_PER_BLOCK:
        row_groups = [normalized_rows]
    else:
        header_rows = normalized_rows[:1] if has_column_header else []
        body_rows = normalized_rows[len(header_rows):]
        group_size = MAX_TABLE_ROWS_PER_BLOCK - len(header_rows)
        row_groups = [
            copy.deepcopy(header_rows) + body_rows[start:start + group_size]
            for start in range(0, len(body_rows), group_size)
        ]
    return [
        {
            "object": "block",
            "type": "table",
            "table": {
                "table_width": table_width,
                "has_column_header": has_column_header,
                "has_row_header": has_row_header,
                "children": group,
            },
        }
        for group in row_groups
    ]


def build_table_text_blocks(
    rows: list[list[list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for row in rows:
        if not any(
            rich_text_item_content(item).strip()
            for cell in row
            for item in cell
        ):
            continue
        rich_text: list[dict[str, Any]] = []
        for index, cell in enumerate(row):
            if index:
                rich_text.append(
                    {
                        "type": "text",
                        "text": {"content": " | "},
                        "annotations": dict(DEFAULT_ANNOTATIONS),
                    }
                )
            rich_text.extend(copy.deepcopy(cell))
        blocks.append(
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": fit_rich_text_items(rich_text)},
            }
        )
    return blocks
def chunks(
    items: list[dict[str, Any]],
    size: int,
) -> list[list[dict[str, Any]]]:
    return [items[i : i + size] for i in range(0, len(items), size)]
def parse_int(value: str) -> Optional[int]:
    if len(value) > MAX_INTEGER_TEXT_LENGTH:
        return None
    digits = "".join(
        character
        for character in value
        if character.isascii() and character.isdigit()
    )
    if not digits or len(digits) > MAX_INTEGER_DIGITS:
        return None
    return int(digits)
