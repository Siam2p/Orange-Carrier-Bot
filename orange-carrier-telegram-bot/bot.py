import asyncio
import base64
import hashlib
import html as html_lib
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import httpx
import numpy as np
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# =============================================================================
# HTML / Table Selectors (update after inspecting DevTools: F12 -> Elements)
# =============================================================================
SELECTORS: dict[str, Any] = {
    # Page used to obtain Laravel CSRF token & XSRF-TOKEN cookie
    "csrf_page_url": "https://www.orangecarrier.com/CDR/mycdrs",
    "csrf_meta": 'meta[name="csrf-token"]',
    "csrf_input": 'input[name="_token"]',
    # Indicators that ORANGE_COOKIE has expired (redirect to login or 401/403)
    "login_redirect_parts": ["/login", "/signin", "/auth"],
    # Hidden countries table to skip completely
    "hidden_countries_selector": "#oc-cdr-countries-src",
    # Target the main clickable CDR rows (immune to duplicate class attribute)
    "cdr_rows": 'table[onclick*="LoadNumerCDR"] tr, #accordion tr.bg-gradient-gray',
    "cdr_cells": "td",
    # Empty-state phrases to skip
    "empty_state_texts": [
        "you don't have cdr for this period",
        "no data available",
        "no matching records",
    ],
    # Expected 6 columns in table.cdr.clickable
    "columns": [
        "Range",
        "Successful Calls",
        "Faild Calls",
        "Total Calls",
        "Duration",
        "Revenue",
    ],
}

ALLOWED_HOSTS = {"www.orangecarrier.com", "api.telegram.org"}
SEEN_RECORDS_FILE = Path(__file__).parent / "seen_records.json"
LIVE_CALLS_URL = "https://www.orangecarrier.com/live/calls"
LIVE_SOUND_FILE_URL = "https://www.orangecarrier.com/live/calls/sound-file"
SOCKETIO_URL = "https://www.orangecarrier.com/socket.io/"
ORANGE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_WHISPER_LOCK = threading.Lock()
_WHISPER_MODELS: dict[str, Any] = {}

_DIGIT_WORDS: dict[str, str] = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("orange-carrier-bot")


class _TelegramTokenMaskFilter(logging.Filter):
    """Mask Telegram bot tokens in log output (e.g., httpx request URLs)."""

    _BOT_URL_RE = re.compile(r"(/bot)([^/\s]+)")

    def __init__(self, bot_token: str = "") -> None:
        super().__init__()
        self.bot_token = bot_token

    def _redact(self, text: str) -> str:
        if self.bot_token and self.bot_token in text:
            text = text.replace(self.bot_token, "***REDACTED***")
        return self._BOT_URL_RE.sub(r"\1***REDACTED***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        message = self._redact(record.getMessage())
        record.msg = message
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self._redact(record.exc_text)
        return True


def _install_log_token_mask(bot_token: str) -> None:
    """Attach token masking filter to all root logging handlers."""
    mask_filter = _TelegramTokenMaskFilter(bot_token)
    for handler in logging.getLogger().handlers:
        handler.addFilter(mask_filter)


def _validate_allowed_url(url: str) -> None:
    """Ensure outbound requests only target www.orangecarrier.com or api.telegram.org."""
    host = (urlparse(url).hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"Blocked request to disallowed host: {host!r}")


def _validate_webhook_url(url: str) -> None:
    """Validate optional NumberHub webhook URL (must be http/https)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid NUMBERHUB_WEBHOOK_URL: {url!r}")


_DIAL_CODE_FLAGS: tuple[tuple[str, str], ...] = (
    ("880", "🇧🇩"),
    ("593", "🇪🇨"),
    ("591", "🇧🇴"),
    ("595", "🇵🇾"),
    ("598", "🇺🇾"),
    ("971", "🇦🇪"),
    ("966", "🇸🇦"),
    ("92", "🇵🇰"),
    ("91", "🇮🇳"),
    ("90", "🇹🇷"),
    ("86", "🇨🇳"),
    ("84", "🇻🇳"),
    ("82", "🇰🇷"),
    ("81", "🇯🇵"),
    ("66", "🇹🇭"),
    ("65", "🇸🇬"),
    ("63", "🇵🇭"),
    ("62", "🇮🇩"),
    ("61", "🇦🇺"),
    ("60", "🇲🇾"),
    ("58", "🇻🇪"),
    ("57", "🇨🇴"),
    ("56", "🇨🇱"),
    ("55", "🇧🇷"),
    ("54", "🇦🇷"),
    ("52", "🇲🇽"),
    ("51", "🇵🇪"),
    ("49", "🇩🇪"),
    ("48", "🇵🇱"),
    ("44", "🇬🇧"),
    ("39", "🇮🇹"),
    ("34", "🇪🇸"),
    ("33", "🇫🇷"),
    ("31", "🇳🇱"),
    ("27", "🇿🇦"),
    ("20", "🇪🇬"),
    ("7", "🇷🇺"),
    ("1", "🇺🇸"),
)


def _flag_for_number(did: str) -> str:
    """Return a best-effort country flag emoji for an E.164/numeric phone number."""
    digits = re.sub(r"\D", "", did or "")
    for prefix, flag in _DIAL_CODE_FLAGS:
        if digits.startswith(prefix):
            return flag
    return "📞"


def load_config() -> dict[str, Any]:
    """Load and validate configuration from .env."""
    load_dotenv(dotenv_path=Path(__file__).parent / ".env")

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    orange_cookie = os.getenv("ORANGE_COOKIE", "").strip()
    cdr_url = os.getenv("CDR_URL", "https://www.orangecarrier.com/CDR/getTermination").strip()
    poll_interval = float(os.getenv("POLL_INTERVAL_SECONDS", "30").strip())
    live_calls_enabled = os.getenv("LIVE_CALLS_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    whisper_model = os.getenv("WHISPER_MODEL", "tiny").strip() or "tiny"
    numberhub_webhook_url = (
        os.getenv("NUMBERHUB_WEBHOOK_URL", "http://127.0.0.1:5000/api/webhooks/otp").strip()
    )
    otp_forward_secret = os.getenv("OTP_FORWARD_SECRET", "").strip()
    extra_chat_ids = [
        cid.strip()
        for cid in os.getenv("EXTRA_CHAT_IDS", "").split(",")
        if cid.strip() and cid.strip() != chat_id
    ]
    target_chat_ids = [chat_id, *dict.fromkeys(extra_chat_ids)]

    if not bot_token or bot_token == "your_telegram_bot_token":
        raise RuntimeError("BOT_TOKEN is missing or still set to the placeholder value in .env.")
    if not chat_id or chat_id == "your_telegram_chat_id":
        raise RuntimeError("CHAT_ID is missing or still set to the placeholder value in .env.")
    if not orange_cookie or orange_cookie == "orange-carrier-session=your_session_cookie_value":
        raise RuntimeError("ORANGE_COOKIE is missing or still set to the placeholder value in .env.")
    if poll_interval < 0:
        raise RuntimeError("POLL_INTERVAL_SECONDS must be >= 0.")

    _validate_allowed_url(cdr_url)
    _validate_allowed_url(SELECTORS["csrf_page_url"])
    _validate_allowed_url(LIVE_CALLS_URL)
    _validate_allowed_url(LIVE_SOUND_FILE_URL)
    _validate_allowed_url(SOCKETIO_URL)
    if numberhub_webhook_url:
        _validate_webhook_url(numberhub_webhook_url)

    return {
        "bot_token": bot_token,
        "chat_id": chat_id,
        "target_chat_ids": target_chat_ids,
        "orange_cookie": orange_cookie,
        "cdr_url": cdr_url,
        "poll_interval": poll_interval,
        "live_calls_enabled": live_calls_enabled,
        "whisper_model": whisper_model,
        "numberhub_webhook_url": numberhub_webhook_url,
        "otp_forward_secret": otp_forward_secret,
    }


def _build_cookie_jar(cookie_header: str) -> httpx.Cookies:
    """Parse a Cookie header string into an httpx.Cookies jar for www.orangecarrier.com."""
    jar = httpx.Cookies()
    for part in cookie_header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        jar.set(name.strip(), value.strip(), domain="www.orangecarrier.com", path="/")
    return jar


def resolve_cdr_date_range() -> tuple[str, str]:
    """Recompute (start, end) in UTC (yesterday..today) unless overridden in .env."""
    utc_today = datetime.now(timezone.utc).date()
    default_start = (utc_today - timedelta(days=1)).isoformat()
    default_end = utc_today.isoformat()
    start_date = os.getenv("CDR_START_DATE", "").strip() or default_start
    end_date = os.getenv("CDR_END_DATE", "").strip() or default_end
    return start_date, end_date


def load_seen_records() -> set[str]:
    """Load seen row hashes from seen_records.json."""
    if not SEEN_RECORDS_FILE.exists():
        logger.info("%s not found; starting with empty seen set.", SEEN_RECORDS_FILE.name)
        return set()
    try:
        data = json.loads(SEEN_RECORDS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            loaded = {str(item) for item in data}
            logger.info("Loaded %d seen records from %s.", len(loaded), SEEN_RECORDS_FILE.name)
            return loaded
        logger.warning("%s did not contain a JSON list; starting with empty seen set.", SEEN_RECORDS_FILE.name)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read %s (%s); starting with empty seen set.", SEEN_RECORDS_FILE.name, exc)
    return set()


def save_seen_records(seen: set[str]) -> None:
    """Atomically persist seen row hashes to seen_records.json."""
    payload = json.dumps(sorted(seen), indent=2)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=SEEN_RECORDS_FILE.parent,
            prefix=f"{SEEN_RECORDS_FILE.stem}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(payload)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, SEEN_RECORDS_FILE)
    except OSError as exc:
        logger.exception("Failed to save %s: %s", SEEN_RECORDS_FILE.name, exc)
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def hash_row(query_date: str, cells: tuple[str, ...]) -> str:
    """Create a deterministic SHA-256 hash for a 6-column row tuple + date."""
    payload = "|".join((query_date, *(cell.strip() for cell in cells)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_empty_state_row(cells: list[str]) -> bool:
    """Return True if the row is blank or matches a known empty-state message."""
    if not any(cells):
        return True
    joined = " ".join(cells).lower()
    return any(phrase in joined for phrase in SELECTORS["empty_state_texts"])


def parse_cdr_html(html: str) -> list[tuple[str, ...]]:
    """Parse 6-column CDR rows from the getTermination HTML fragment."""
    soup = BeautifulSoup(html, "html.parser")
    for hidden in soup.select(SELECTORS["hidden_countries_selector"]):
        hidden.decompose()

    expected_cols = len(SELECTORS["columns"])
    rows: list[tuple[str, ...]] = []

    for tr in soup.select(SELECTORS["cdr_rows"]):
        cells = [td.get_text(" ", strip=True) for td in tr.select(SELECTORS["cdr_cells"])]
        if len(cells) != expected_cols or _is_empty_state_row(cells):
            continue
        rows.append(tuple(cells))

    return rows


def format_cdr_alert(query_date: str, cells: tuple[str, ...]) -> str:
    """Format a 6-column CDR row into a readable Telegram notification."""
    lines = [f"{col}: {val}" for col, val in zip(SELECTORS["columns"], cells)]
    return f"Orange Carrier CDR ({query_date})\n" + "\n".join(lines)


def _parse_telegram_send_response(
    resp: httpx.Response,
    method_name: str,
    log_tag: str,
    row_range: str | None = None,
) -> tuple[bool, int | None]:
    """Parse Telegram Bot API JSON response, log status/ok/message_id, and return (ok, message_id)."""
    try:
        data = resp.json()
    except ValueError:
        logger.error(
            "Telegram %s non-JSON response: HTTP=%s body=%s",
            method_name,
            resp.status_code,
            resp.text[:500],
        )
        return False, None

    ok_field = data.get("ok") if isinstance(data, dict) else None
    logger.info("Telegram %s HTTP=%s ok=%s", method_name, resp.status_code, ok_field)
    if resp.status_code == 200 and ok_field is True:
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        message_id = result.get("message_id")
        logger.info(
            "%s ok message_id=%s range=%s",
            log_tag,
            message_id,
            row_range if row_range is not None else "-",
        )
        return True, message_id if isinstance(message_id, int) else None

    logger.error(
        "Telegram %s failed: HTTP=%s ok=%s response=%s",
        method_name,
        resp.status_code,
        ok_field,
        data,
    )
    return False, None


def _build_otp_reply_markup(otp: str | None) -> dict[str, Any] | None:
    """Build an inline Copy OTP button matching the Telegram UI."""
    if not otp:
        return None
    return {"inline_keyboard": [[{"text": str(otp), "copy_text": {"text": str(otp)}}]]}


async def _forward_otp_to_numberhub(
    telegram_client: httpx.AsyncClient,
    config: dict[str, Any],
    did: str,
    uuid: str,
    otp: str | None,
    transcript: str,
    caller: str,
    audio_bytes: bytes | None = None,
) -> None:
    """Forward extracted OTP, transcript, and original call audio to NumberHub webhook."""
    webhook_url = config.get("numberhub_webhook_url")
    if not webhook_url:
        return
    if not otp and not transcript and not audio_bytes:
        return

    headers: dict[str, str] = {"Content-Type": "application/json"}
    secret = config.get("otp_forward_secret")
    if secret:
        headers["x-webhook-secret"] = secret

    payload: dict[str, Any] = {
        "number": did,
        "otp": otp or "",
        "body": transcript or (f"Your verification code is {otp}" if otp else "(Voice call recording attached)"),
        "from": caller if caller and caller != "-" else "OrangeCarrier",
        "messageId": f"orange-call:{uuid}",
    }
    if audio_bytes:
        payload["audioBase64"] = base64.b64encode(audio_bytes).decode("ascii")
        payload["audioFilename"] = f"call_{did}_{uuid}.wav"

    try:
        async with httpx.AsyncClient(trust_env=False, timeout=12.0) as local_client:
            resp = await local_client.post(webhook_url, json=payload, headers=headers)
        logger.info(
            "Forwarded OTP to NumberHub (status=%s, did=%s, otp=%s, audio=%s): %s",
            resp.status_code,
            did,
            otp or "-",
            bool(audio_bytes),
            resp.text[:200],
        )
    except Exception as exc:
        logger.warning("Failed to forward OTP to NumberHub (%s): %s", webhook_url, exc)


async def send_telegram_alert(
    telegram_client: httpx.AsyncClient,
    bot_token: str,
    chat_id: str,
    text: str,
    row_range: str | None = None,
    reply_to_message_id: int | None = None,
    parse_mode: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Send a notification message directly via Telegram Bot API sendMessage."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    _validate_allowed_url(url)

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    if parse_mode is not None:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    try:
        resp = await telegram_client.post(url, json=payload)
        ok, _ = _parse_telegram_send_response(resp, "sendMessage", "TELEGRAM SENT", row_range)
        return ok
    except Exception:
        logger.exception("Failed to send Telegram message via sendMessage.")
        return False


async def send_telegram_audio_alert(
    telegram_client: httpx.AsyncClient,
    bot_token: str,
    chat_id: str,
    audio_bytes: bytes,
    filename: str,
    caption: str,
    title: str,
    row_range: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> tuple[bool, int | None]:
    """Send call audio recording + extracted OTP caption directly via Telegram sendAudio."""
    url = f"https://api.telegram.org/bot{bot_token}/sendAudio"
    _validate_allowed_url(url)

    form_data: dict[str, str] = {
        "chat_id": chat_id,
        "caption": caption[:1024],
        "parse_mode": "HTML",
        "title": title[:64],
    }
    if reply_markup is not None:
        form_data["reply_markup"] = json.dumps(reply_markup)

    try:
        resp = await telegram_client.post(
            url,
            data=form_data,
            files={"audio": (filename, audio_bytes, "audio/wav")},
        )
        return _parse_telegram_send_response(resp, "sendAudio", "TELEGRAM AUDIO SENT", row_range)
    except Exception:
        logger.exception("Failed to send Telegram audio via sendAudio.")
        return False, None


def _get_whisper_model(model_name: str) -> Any:
    """Lazily load and cache the local faster-whisper model (thread-safe)."""
    with _WHISPER_LOCK:
        cached = _WHISPER_MODELS.get(model_name)
        if cached is not None:
            return cached
        from faster_whisper import WhisperModel

        logger.info("Loading local faster-whisper model '%s' (CPU/int8)...", model_name)
        model = WhisperModel(model_name, device="cpu", compute_type="int8")
        _WHISPER_MODELS[model_name] = model
        logger.info("Loaded faster-whisper model '%s'.", model_name)
        return model


def extract_otp_from_transcript(transcript: str) -> str | None:
    """Extract a 4-8 digit OTP code from spoken or numeric transcript text."""
    if not transcript.strip():
        return None

    # Expand "double X" / "triple X" spoken digit phrases before word mapping
    text = re.sub(
        r"\bdouble\s+(zero|oh|o|one|two|three|four|five|six|seven|eight|nine|\d)\b",
        r"\1 \1",
        transcript.lower(),
    )
    text = re.sub(
        r"\btriple\s+(zero|oh|o|one|two|three|four|five|six|seven|eight|nine|\d)\b",
        r"\1 \1 \1",
        text,
    )

    tokens = re.findall(r"[a-z]+|\d+|[^\w\s]", text)
    mapped_tokens: list[str] = []
    for i, tok in enumerate(tokens):
        if tok in _DIGIT_WORDS:
            # Avoid converting standalone "o" unless adjacent to another digit/number word
            if tok == "o":
                prev_is_digit = i > 0 and (tokens[i - 1].isdigit() or tokens[i - 1] in _DIGIT_WORDS)
                next_is_digit = i + 1 < len(tokens) and (tokens[i + 1].isdigit() or tokens[i + 1] in _DIGIT_WORDS)
                if not (prev_is_digit or next_is_digit):
                    mapped_tokens.append(tok)
                    continue
            mapped_tokens.append(_DIGIT_WORDS[tok])
        else:
            mapped_tokens.append(tok)

    normalized = " ".join(mapped_tokens)
    # Strip single-digit IVR prompts (e.g. "press 7.") so prompt digits never merge with the OTP
    cleaned = re.sub(r"\b(?:press|dial|enter|hit)\s+\d\b[.,]?", " ", normalized)

    # First pass: merge space/hyphen-separated digits within clauses (keeps sentence dots separate)
    space_merged = re.sub(r"(?<=\d)[\s\-]+(?=\d)", "", cleaned)
    candidates = re.findall(r"\b\d{4,8}\b", space_merged)

    # Second pass: handle comma/hyphen/space-separated digit groups per sentence (e.g. "4, 8, 2, 9, 1, 0.")
    if not candidates:
        for sentence in re.split(r"\.+", cleaned):
            for grp in re.findall(r"(?<!\d)\d{1,3}(?:[\s\-,]+\d{1,3}){1,7}(?!\d)", sentence):
                digits_only = re.sub(r"\D", "", grp)
                if 4 <= len(digits_only) <= 8:
                    candidates.append(digits_only)

    # Fallback pass: allow dots inside a single digit-by-digit sequence (e.g. "4. 8. 2. 9. 1. 0")
    if not candidates:
        for grp in re.findall(r"(?<!\d)\d{1,3}(?:[\s\-.,]+\d{1,3}){1,7}(?!\d)", cleaned):
            digits_only = re.sub(r"\D", "", grp)
            if 4 <= len(digits_only) <= 8:
                candidates.append(digits_only)

    if not candidates:
        return None
    for code in candidates:
        if len(code) == 6:
            return code
    return candidates[0]


def _decode_wav_to_16k_float32(audio_bytes: bytes) -> np.ndarray:
    """Decode PCM WAV bytes into a mono 16kHz float32 numpy array without PyAV."""
    with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())

    if sampwidth == 2:
        samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 1:
        samples = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 4:
        samples = np.frombuffer(frames, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)

    if sample_rate != 16000 and len(samples) > 1:
        target_len = max(1, int(round(len(samples) * 16000.0 / float(sample_rate))))
        x_old = np.arange(len(samples), dtype=np.float64)
        x_new = np.linspace(0.0, float(len(samples) - 1), target_len, dtype=np.float64)
        samples = np.interp(x_new, x_old, samples).astype(np.float32)

    return samples


def transcribe_audio_bytes(audio_bytes: bytes, model_name: str) -> tuple[str | None, str, str]:
    """Translate/transcribe WAV bytes to English text with faster-whisper and extract any OTP."""
    try:
        model = _get_whisper_model(model_name)
        audio_16k = _decode_wav_to_16k_float32(audio_bytes)
        if len(audio_16k) == 0:
            return None, "", ""

        segments, info = model.transcribe(
            audio_16k,
            beam_size=1,
            vad_filter=False,
            task="translate",
        )
        transcript = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        detected_lang = str(getattr(info, "language", "") or "").strip().lower()
        otp = extract_otp_from_transcript(transcript)
        return otp, transcript, detected_lang
    except Exception:
        logger.exception("Failed to transcribe/translate call audio with faster-whisper.")
        return None, "", ""


def _decode_eio_packets(raw: bytes) -> list[str]:
    """Decode Engine.IO v3 HTTP long-polling packets (binary or string length-prefixed)."""
    packets: list[str] = []
    if raw.startswith(b"\x00"):
        i = 0
        n = len(raw)
        while i < n:
            if raw[i] not in (0, 1):
                break
            i += 1
            length = 0
            while i < n and raw[i] != 0xFF:
                length = length * 10 + raw[i]
                i += 1
            if i >= n or raw[i] != 0xFF:
                break
            i += 1
            packets.append(raw[i : i + length].decode("utf-8", errors="replace"))
            i += length
        if packets:
            return packets

    text = raw.decode("utf-8", errors="replace")
    i = 0
    while i < len(text):
        colon = text.find(":", i)
        if colon == -1 or not text[i:colon].isdigit():
            if text[i:]:
                packets.append(text[i:])
            break
        length = int(text[i:colon])
        start = colon + 1
        packets.append(text[start : start + length])
        i = start + length
    return packets


async def _fetch_live_calls_tokens(
    orange_client: httpx.AsyncClient,
) -> tuple[str | None, str | None, httpx.Response | None]:
    """Fetch /live/calls and extract the Socket.IO token and user hash."""
    _validate_allowed_url(LIVE_CALLS_URL)
    try:
        resp = await orange_client.get(
            LIVE_CALLS_URL,
            headers={
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            },
        )
    except httpx.HTTPError as exc:
        logger.warning("Failed to fetch %s: %s", LIVE_CALLS_URL, exc)
        return None, None, None

    if _is_auth_failure(resp) or resp.status_code >= 400:
        return None, None, resp

    tok_match = re.search(r"token:\s*'([^']+)'", resp.text)
    usr_match = re.search(r'user:\s*"([^"]+)"', resp.text)
    if not tok_match or not usr_match:
        logger.warning("Could not extract Socket.IO token/user from %s.", LIVE_CALLS_URL)
        return None, None, resp
    return tok_match.group(1), usr_match.group(1), resp


async def _fetch_call_audio(
    orange_client: httpx.AsyncClient,
    did: str,
    uuid: str,
) -> tuple[bytes | None, bool]:
    """
    Download completed call WAV recording from /live/calls/sound-file.

    Returns (audio_bytes_or_none, auth_failed).
    """
    _validate_allowed_url(LIVE_SOUND_FILE_URL)
    retry_delays = (0.2, 0.8, 1.5, 2.5)
    permanent_errors = {"e1", "e2", "e3", "e4", "e6", "e7", "e8"}

    for attempt, delay in enumerate(retry_delays, start=1):
        await asyncio.sleep(delay)
        try:
            resp = await orange_client.get(
                LIVE_SOUND_FILE_URL,
                params={"did": did, "uuid": uuid, "_": str(int(time.time() * 1000))},
                headers={
                    "Referer": LIVE_CALLS_URL,
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                },
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Error fetching recording uuid=%s attempt=%d/%d: %s",
                uuid,
                attempt,
                len(retry_delays),
                exc,
            )
            continue

        if _is_auth_failure(resp) or resp.status_code == 419:
            return None, True

        ctype = resp.headers.get("content-type", "").lower()
        sound_err = resp.headers.get("x-sound-error", "").strip().lower()
        if resp.status_code in (200, 206) and ctype.startswith("audio/") and len(resp.content) > 44:
            return resp.content, False

        logger.info(
            "Recording not ready uuid=%s attempt=%d/%d status=%s ctype=%s x-sound-error=%s len=%d",
            uuid,
            attempt,
            len(retry_delays),
            resp.status_code,
            ctype,
            sound_err,
            len(resp.content),
        )
        if sound_err in permanent_errors:
            break

    return None, False


async def _process_ended_call(
    orange_client: httpx.AsyncClient,
    telegram_client: httpx.AsyncClient,
    config: dict[str, Any],
    seen: set[str],
    in_flight_calls: set[str],
    call_info: dict[str, Any],
) -> None:
    """Download recording for an ended call, extract OTP via Whisper, and forward to Telegram."""
    uuid = str(call_info.get("uuid") or "").strip()
    did = str(call_info.get("cid_num") or "").strip()
    if not uuid or not did:
        return

    call_key = f"call:{uuid}"
    if call_key in seen or uuid in in_flight_calls:
        return

    in_flight_calls.add(uuid)
    try:
        audio_bytes, auth_failed = await _fetch_call_audio(orange_client, did, uuid)
        if auth_failed:
            logger.warning("Session expired while fetching audio for uuid=%s.", uuid)
            return
        if not audio_bytes:
            logger.info("No downloadable recording for ended call uuid=%s did=%s.", uuid, did)
            return

        model_name = config["whisper_model"]
        termination = str(call_info.get("termination") or "-")
        caller = str(call_info.get("initial_dest") or "-")
        duration = str(call_info.get("duration") or "-")

        otp: str | None = None
        transcript = ""
        detected_lang = ""
        transcribed_inline = False

        if model_name in _WHISPER_MODELS:
            try:
                otp, transcript, detected_lang = await asyncio.wait_for(
                    asyncio.to_thread(transcribe_audio_bytes, audio_bytes, model_name),
                    timeout=25.0,
                )
                transcribed_inline = True
            except asyncio.TimeoutError:
                logger.warning("Inline Whisper translation timed out for uuid=%s; sending audio first.", uuid)

        if transcribed_inline:
            asyncio.create_task(
                _forward_otp_to_numberhub(
                    telegram_client,
                    config,
                    did,
                    uuid,
                    otp,
                    transcript,
                    caller,
                    audio_bytes=audio_bytes,
                )
            )
        else:
            otp, transcript, detected_lang = await asyncio.to_thread(
                transcribe_audio_bytes,
                audio_bytes,
                model_name,
            )
            asyncio.create_task(
                _forward_otp_to_numberhub(
                    telegram_client,
                    config,
                    did,
                    uuid,
                    otp,
                    transcript,
                    caller,
                    audio_bytes=audio_bytes,
                )
            )

        seen.add(call_key)
        save_seen_records(seen)
        logger.info(
            "Forwarded call to NumberHub only (otp=%s, lang=%s) for uuid=%s did=%s.",
            otp or "none",
            detected_lang or "-",
            uuid,
            did,
        )
    except Exception:
        logger.exception("Failed processing ended call uuid=%s did=%s.", uuid, did)
    finally:
        in_flight_calls.discard(uuid)


def _iter_active_call_entries(calls_pages: Any) -> list[dict[str, Any]]:
    """Flatten Socket.IO data.calls.calls page structures into a list of call dicts."""
    entries: list[dict[str, Any]] = []
    if not isinstance(calls_pages, list):
        return entries
    for page in calls_pages:
        if isinstance(page, dict):
            for val in page.values():
                if isinstance(val, dict):
                    entries.append(val)
        elif isinstance(page, list):
            for val in page:
                if isinstance(val, dict):
                    entries.append(val)
    return entries


def _iter_ended_call_entries(end_data: Any) -> list[dict[str, Any]]:
    """Normalize Socket.IO data.calls.end (list or dict) into a list of ended-call dicts."""
    if isinstance(end_data, list):
        return [item for item in end_data if isinstance(item, dict)]
    if isinstance(end_data, dict):
        return [item for item in end_data.values() if isinstance(item, dict)]
    return []


async def live_calls_loop(
    config: dict[str, Any],
    stop_event: asyncio.Event,
    seen: set[str],
) -> None:
    """Listen to /live/calls Socket.IO stream, fetch ended call audio, extract OTP, and send to Telegram."""
    orange_client = httpx.AsyncClient(
        headers={
            "User-Agent": ORANGE_USER_AGENT,
            "Referer": LIVE_CALLS_URL,
            "Origin": "https://www.orangecarrier.com",
        },
        cookies=_build_cookie_jar(config["orange_cookie"]),
        follow_redirects=False,
        timeout=35.0,
    )
    telegram_client = httpx.AsyncClient(timeout=30.0)
    active_calls: dict[str, dict[str, Any]] = {}
    in_flight_calls: set[str] = set()
    notified_live_uuids: set[str] = set()
    call_tasks: set[asyncio.Task[None]] = set()
    expired_alert_sent = False

    def _spawn_live_call_notice(info: dict[str, Any]) -> None:
        did = str(info.get("cid_num") or "").strip() or "-"
        msg = f"📞 Incoming call received on <code>{html_lib.escape(did)}</code>."
        target_chats = config.get("target_chat_ids") or [config["chat_id"]]
        for target_chat in target_chats:
            task = asyncio.create_task(
                send_telegram_alert(
                    telegram_client,
                    config["bot_token"],
                    target_chat,
                    msg,
                    row_range=f"live:{did}",
                    parse_mode="HTML",
                )
            )
            call_tasks.add(task)
            task.add_done_callback(call_tasks.discard)

        webhook_url = config.get("numberhub_webhook_url")
        if webhook_url and did != "-":
            call_started_url = re.sub(r"/otp/?$", "/call-started", webhook_url)
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if config.get("otp_forward_secret"):
                headers["x-webhook-secret"] = config["otp_forward_secret"]

            async def _notify_numberhub_call_started() -> None:
                try:
                    async with httpx.AsyncClient(trust_env=False, timeout=5.0) as local_client:
                        await local_client.post(call_started_url, json={"number": did}, headers=headers)
                except Exception:
                    pass

            nh_task = asyncio.create_task(_notify_numberhub_call_started())
            call_tasks.add(nh_task)
            nh_task.add_done_callback(call_tasks.discard)

    def _spawn_ended_call(info: dict[str, Any]) -> None:
        task = asyncio.create_task(
            _process_ended_call(
                orange_client,
                telegram_client,
                config,
                seen,
                in_flight_calls,
                info,
            )
        )
        call_tasks.add(task)
        task.add_done_callback(call_tasks.discard)

    try:
        while not stop_event.is_set():
            try:
                token, user, page_resp = await _fetch_live_calls_tokens(orange_client)
                if page_resp is not None and _is_auth_failure(page_resp):
                    logger.warning(
                        "Live calls auth failed (HTTP %s); refresh ORANGE_COOKIE in .env.",
                        page_resp.status_code,
                    )
                    if not expired_alert_sent:
                        sent = await send_telegram_alert(
                            telegram_client,
                            config["bot_token"],
                            config["chat_id"],
                            (
                                "Orange Carrier session expired on /live/calls (HTTP "
                                f"{page_resp.status_code}). Please refresh ORANGE_COOKIE in .env."
                            ),
                            row_range="live-auth-expired",
                        )
                        if sent:
                            expired_alert_sent = True
                    await asyncio.sleep(15)
                    continue

                if not token or not user:
                    await asyncio.sleep(5)
                    continue

                expired_alert_sent = False
                base_params = {
                    "token": token,
                    "user": user,
                    "EIO": "3",
                    "transport": "polling",
                }
                _validate_allowed_url(SOCKETIO_URL)
                open_resp = await orange_client.get(SOCKETIO_URL, params=base_params)
                if open_resp.status_code != 200:
                    logger.warning("Socket.IO handshake failed (HTTP %s).", open_resp.status_code)
                    await asyncio.sleep(5)
                    continue

                sid = None
                ping_interval_s = 25.0
                for pkt in _decode_eio_packets(open_resp.content):
                    if pkt.startswith("0"):
                        hs = json.loads(pkt[1:])
                        sid = hs.get("sid")
                        ping_interval_s = max(5.0, float(hs.get("pingInterval", 25000)) / 1000.0)
                        break

                if not sid:
                    logger.warning("Socket.IO handshake missing sid.")
                    await asyncio.sleep(5)
                    continue

                logger.info("Connected to /live/calls Socket.IO stream (sid=%s).", sid)
                connected_at = time.monotonic()
                session_closed = asyncio.Event()

                async def _ping_sender() -> None:
                    interval = max(5.0, ping_interval_s - 5.0)
                    while not stop_event.is_set() and not session_closed.is_set():
                        await asyncio.sleep(interval)
                        if stop_event.is_set() or session_closed.is_set():
                            break
                        try:
                            ping_resp = await orange_client.post(
                                SOCKETIO_URL,
                                params={**base_params, "sid": sid},
                                content=b"1:2",
                                headers={"Content-Type": "text/plain;charset=UTF-8"},
                            )
                            if ping_resp.status_code != 200:
                                logger.info("Socket.IO ping returned HTTP %s; reconnecting.", ping_resp.status_code)
                                session_closed.set()
                                break
                        except httpx.HTTPError as exc:
                            logger.info("Socket.IO ping error (%s); reconnecting.", exc)
                            session_closed.set()
                            break

                ping_task = asyncio.create_task(_ping_sender())
                try:
                    while not stop_event.is_set() and not session_closed.is_set():
                        if time.monotonic() - connected_at >= 1200.0:
                            logger.info("Refreshing /live/calls Socket.IO token after 20m.")
                            break

                        poll_resp = await orange_client.get(
                            SOCKETIO_URL,
                            params={**base_params, "sid": sid},
                        )
                        if poll_resp.status_code != 200:
                            logger.info("Socket.IO poll returned HTTP %s; reconnecting.", poll_resp.status_code)
                            break

                        reconnect_needed = False
                        for pkt in _decode_eio_packets(poll_resp.content):
                            if pkt == "1" or pkt.startswith("41"):
                                reconnect_needed = True
                                break
                            if pkt.startswith("42"):
                                try:
                                    event_payload = json.loads(pkt[2:])
                                except json.JSONDecodeError:
                                    continue
                                if (
                                    not isinstance(event_payload, list)
                                    or len(event_payload) < 2
                                    or event_payload[0] != "call"
                                    or not isinstance(event_payload[1], dict)
                                ):
                                    continue

                                calls_obj = event_payload[1].get("calls")
                                if not isinstance(calls_obj, dict):
                                    continue

                                current_uuids: set[str] = set()
                                for entry in _iter_active_call_entries(calls_obj.get("calls")):
                                    uuid = str(entry.get("uuid") or "").strip()
                                    if not uuid:
                                        continue
                                    current_uuids.add(uuid)
                                    if uuid not in active_calls:
                                        logger.info(
                                            "Live call detected: uuid=%s did=%s caller=%s range=%s",
                                            uuid,
                                            entry.get("cid_num"),
                                            entry.get("initial_dest"),
                                            entry.get("termination"),
                                        )
                                        if uuid not in notified_live_uuids and f"call:{uuid}" not in seen:
                                            if len(notified_live_uuids) > 1000:
                                                notified_live_uuids.clear()
                                            notified_live_uuids.add(uuid)
                                            _spawn_live_call_notice(entry)
                                    active_calls[uuid] = entry

                                for end_entry in _iter_ended_call_entries(calls_obj.get("end")):
                                    end_uuid = str(end_entry.get("uuid") or "").strip()
                                    if not end_uuid:
                                        continue
                                    merged = {**active_calls.pop(end_uuid, {}), **end_entry}
                                    _spawn_ended_call(merged)

                                # Fallback: if a tracked call disappears without an explicit end entry
                                for stale_uuid in [u for u in active_calls if u not in current_uuids]:
                                    stale_info = active_calls.pop(stale_uuid)
                                    _spawn_ended_call(stale_info)

                        if reconnect_needed:
                            break
                finally:
                    session_closed.set()
                    ping_task.cancel()
                    await asyncio.gather(ping_task, return_exceptions=True)
            except Exception:
                logger.exception("Unexpected error in /live/calls listener; reconnecting in 5s.")
                await asyncio.sleep(5)
    finally:
        for task in list(call_tasks):
            task.cancel()
        if call_tasks:
            await asyncio.gather(*call_tasks, return_exceptions=True)
        await orange_client.aclose()
        await telegram_client.aclose()


def _is_auth_failure(resp: httpx.Response) -> bool:
    """Check if the response indicates an expired/invalid session cookie."""
    if resp.status_code in (401, 403):
        return True
    if resp.status_code in (301, 302, 303, 307, 308):
        location = resp.headers.get("location", "").lower()
        return any(part in location for part in SELECTORS["login_redirect_parts"])
    return False


def _extract_csrf_token(html: str) -> str | None:
    """Extract Laravel CSRF token from meta[name='csrf-token'] or input[name='_token']."""
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.select_one(SELECTORS["csrf_meta"])
    if meta and meta.get("content"):
        return str(meta["content"]).strip()
    token_input = soup.select_one(SELECTORS["csrf_input"])
    if token_input and token_input.get("value"):
        return str(token_input["value"]).strip()
    return None


async def fetch_csrf_token(
    orange_client: httpx.AsyncClient,
) -> tuple[str | None, httpx.Response | None]:
    """Fetch /CDR/mycdrs to obtain the CSRF token and any updated XSRF-TOKEN cookie."""
    csrf_url = SELECTORS["csrf_page_url"]
    _validate_allowed_url(csrf_url)

    try:
        resp = await orange_client.get(
            csrf_url,
            headers={
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
                "Connection": "close",
            },
        )
    except httpx.HTTPError as exc:
        logger.warning("Failed to fetch CSRF page %s: %s", csrf_url, exc)
        return None, None

    if _is_auth_failure(resp) or resp.status_code >= 400:
        return None, resp

    token = await asyncio.to_thread(_extract_csrf_token, resp.text)
    if not token:
        logger.warning("Could not find CSRF token on %s.", csrf_url)
    return token, resp


async def fetch_termination_cdr(
    orange_client: httpx.AsyncClient,
    cdr_url: str,
    start_date: str,
    end_date: str,
    csrf_token: str | None,
) -> tuple[httpx.Response | None, str | None, bool]:
    """
    Request CDR data via POST with CSRF token, retrying once on HTTP 419.

    Returns (response, latest_csrf_token, auth_failed).
    """
    _validate_allowed_url(cdr_url)

    async def _do_request(token: str | None) -> httpx.Response:
        unix_ms = str(int(time.time() * 1000))
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://www.orangecarrier.com",
            "Referer": SELECTORS["csrf_page_url"],
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Connection": "close",
        }
        if token:
            headers["X-CSRF-TOKEN"] = token

        xsrf_cookie = orange_client.cookies.get("XSRF-TOKEN")
        if xsrf_cookie:
            headers["X-XSRF-TOKEN"] = unquote(xsrf_cookie)

        payload: dict[str, str] = {"from": start_date, "to": end_date}
        if token:
            payload["_token"] = token

        resp = await orange_client.post(
            cdr_url,
            params={"_": unix_ms},
            data=payload,
            headers=headers,
        )
        if resp.status_code == 405:
            resp = await orange_client.get(
                cdr_url,
                params={"from": start_date, "to": end_date, "_": unix_ms},
                headers=headers,
            )
        return resp

    if not csrf_token:
        csrf_token, csrf_resp = await fetch_csrf_token(orange_client)
        if csrf_resp is not None and _is_auth_failure(csrf_resp):
            return csrf_resp, None, True

    try:
        resp = await _do_request(csrf_token)
    except httpx.HTTPError as exc:
        logger.warning("Failed to fetch CDR_URL: %s", exc)
        return None, csrf_token, False

    if resp.status_code == 419:
        logger.info("Received HTTP 419 (CSRF mismatch); refreshing CSRF token and retrying once.")
        csrf_token, csrf_resp = await fetch_csrf_token(orange_client)
        if csrf_resp is not None and _is_auth_failure(csrf_resp):
            return csrf_resp, None, True
        if csrf_token:
            try:
                resp = await _do_request(csrf_token)
            except httpx.HTTPError as exc:
                logger.warning("Failed to retry CDR_URL after CSRF refresh: %s", exc)
                return None, csrf_token, False

    return resp, csrf_token, _is_auth_failure(resp)


async def poll_loop(config: dict[str, Any], stop_event: asyncio.Event, seen: set[str]) -> None:
    """Continuously poll CDR_URL using the configured browser session cookie."""
    orange_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.orangecarrier.com/",
    }

    orange_client = httpx.AsyncClient(
        headers=orange_headers,
        cookies=_build_cookie_jar(config["orange_cookie"]),
        follow_redirects=False,
        timeout=20.0,
    )
    telegram_client = httpx.AsyncClient(timeout=20.0)
    expired_alert_sent = False
    cached_csrf_token: str | None = None
    had_rows_previously = False

    try:
        await send_telegram_alert(
            telegram_client,
            config["bot_token"],
            config["chat_id"],
            "Orange Carrier bot connected to this chat.",
            row_range="startup",
        )

        while not stop_event.is_set():
            backoff_needed = False
            try:
                start_date, end_date = resolve_cdr_date_range()
                date_label = start_date if start_date == end_date else f"{start_date}..{end_date}"
                resp, cached_csrf_token, auth_failed = await fetch_termination_cdr(
                    orange_client,
                    config["cdr_url"],
                    start_date,
                    end_date,
                    cached_csrf_token,
                )

                if resp is None:
                    backoff_needed = True
                elif auth_failed:
                    cached_csrf_token = None
                    logger.warning(
                        "Orange Carrier session expired or unauthorized (HTTP %s). "
                        "Refresh ORANGE_COOKIE in .env (orange-carrier-session expires after 2 hours).",
                        resp.status_code,
                    )
                    if not expired_alert_sent:
                        sent = await send_telegram_alert(
                            telegram_client,
                            config["bot_token"],
                            config["chat_id"],
                            (
                                "Orange Carrier session expired (HTTP "
                                f"{resp.status_code}). Please refresh ORANGE_COOKIE in .env "
                                "(orange-carrier-session expires after 2 hours)."
                            ),
                            row_range="auth-expired",
                        )
                        if sent:
                            expired_alert_sent = True
                elif resp.status_code == 429:
                    logger.warning("Rate limited (HTTP 429) by Orange Carrier; backing off for 15s.")
                    backoff_needed = True
                elif resp.status_code >= 400:
                    logger.warning("Unexpected HTTP %s from CDR_URL.", resp.status_code)
                else:
                    expired_alert_sent = False
                    rows = await asyncio.to_thread(parse_cdr_html, resp.text)

                    if len(rows) == 0 and had_rows_previously:
                        logger.info(
                            "0 rows returned after previously receiving rows; "
                            "refreshing CSRF token from %s and retrying once.",
                            SELECTORS["csrf_page_url"],
                        )
                        cached_csrf_token, csrf_resp = await fetch_csrf_token(orange_client)
                        if csrf_resp is not None and _is_auth_failure(csrf_resp):
                            cached_csrf_token = None
                            logger.warning(
                                "Orange Carrier session expired during CSRF refresh (HTTP %s).",
                                csrf_resp.status_code,
                            )
                            if not expired_alert_sent:
                                sent = await send_telegram_alert(
                                    telegram_client,
                                    config["bot_token"],
                                    config["chat_id"],
                                    (
                                        "Orange Carrier session expired (HTTP "
                                        f"{csrf_resp.status_code}). Please refresh ORANGE_COOKIE in .env "
                                        "(orange-carrier-session expires after 2 hours)."
                                    ),
                                    row_range="auth-expired",
                                )
                                if sent:
                                    expired_alert_sent = True
                            rows = []
                            had_rows_previously = False
                        elif cached_csrf_token:
                            retry_resp, cached_csrf_token, retry_auth_failed = await fetch_termination_cdr(
                                orange_client,
                                config["cdr_url"],
                                start_date,
                                end_date,
                                cached_csrf_token,
                            )
                            if retry_auth_failed and retry_resp is not None:
                                cached_csrf_token = None
                                logger.warning(
                                    "Orange Carrier session expired on retry (HTTP %s).",
                                    retry_resp.status_code,
                                )
                            elif retry_resp is not None and retry_resp.status_code < 400:
                                resp = retry_resp
                                rows = await asyncio.to_thread(parse_cdr_html, resp.text)

                    if len(rows) > 0:
                        had_rows_previously = True
                    else:
                        had_rows_previously = False

                    new_count = 0
                    for cells in rows:
                        row_hash = hash_row(date_label, cells)
                        if row_hash in seen:
                            continue
                        seen.add(row_hash)
                        save_seen_records(seen)
                        new_count += 1
                        logger.info("Recorded CDR row without group alert for %s", cells[0])

                    logger.info(
                        "Polled [%s..%s]: parsed %d rows, %d new",
                        start_date,
                        end_date,
                        len(rows),
                        new_count,
                    )
                    if len(rows) == 0:
                        logger.info("0 rows matched; response preview (first 500 chars): %s", resp.text[:500])
            except Exception:
                logger.exception("Unexpected error during CDR polling iteration.")
                backoff_needed = True

            await asyncio.sleep(15 if backoff_needed else max(0.25, config["poll_interval"]))
    finally:
        await orange_client.aclose()
        await telegram_client.aclose()


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start health-check command and notify configured CHAT_ID group."""
    if not update.message:
        return

    logger.info("Received /start command from chat_id=%s.", update.message.chat_id)
    text = "Orange Carrier notification bot is running."
    try:
        await update.message.reply_text(text)
    except Exception:
        logger.exception("Failed to reply to /start in chat_id=%s.", update.message.chat_id)

    cfg = context.application.bot_data.get("config")
    if cfg and str(update.message.chat_id) != str(cfg["chat_id"]):
        async with httpx.AsyncClient(timeout=20.0) as telegram_client:
            await send_telegram_alert(
                telegram_client,
                cfg["bot_token"],
                cfg["chat_id"],
                text,
                row_range="start-command",
            )


def main() -> None:
    config = load_config()
    _install_log_token_mask(config["bot_token"])
    seen = load_seen_records()

    stop_event = asyncio.Event()
    poll_task: asyncio.Task[None] | None = None
    live_calls_task: asyncio.Task[None] | None = None
    whisper_preload_task: asyncio.Task[Any] | None = None

    async def post_init(application: Application) -> None:
        nonlocal poll_task, live_calls_task, whisper_preload_task
        poll_task = asyncio.create_task(poll_loop(config, stop_event, seen))
        logger.info("Started CDR polling loop (interval: %ss).", config["poll_interval"])
        if config["live_calls_enabled"]:
            whisper_preload_task = asyncio.create_task(
                asyncio.to_thread(_get_whisper_model, config["whisper_model"])
            )
            live_calls_task = asyncio.create_task(live_calls_loop(config, stop_event, seen))
            logger.info("Started /live/calls audio + OTP forwarding loop.")

    async def post_shutdown(application: Application) -> None:
        stop_event.set()
        for task in (poll_task, live_calls_task, whisper_preload_task):
            if task and not task.done():
                task.cancel()
        tasks = [t for t in (poll_task, live_calls_task, whisper_preload_task) if t]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Stopped CDR polling and live calls loops.")

    app = (
        Application.builder()
        .token(config["bot_token"])
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.bot_data["config"] = config
    app.add_handler(CommandHandler("start", start_command))

    logger.info("Starting Telegram bot...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
