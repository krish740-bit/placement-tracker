import logging
import os
from pathlib import Path
import time

from dotenv import load_dotenv
from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

QUOTA_MESSAGE = "AI usage limit reached. Please try again later."
UNAVAILABLE_MESSAGE = (
    "The AI service is temporarily unavailable. Please try again in a moment."
)
DEFAULT_PRIMARY_MODEL = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash-lite"
REQUEST_TIMEOUT_MS = 20000


class AIServiceError(Exception):
    """Structured error raised when the Gemini backend cannot fulfill a request."""

    def __init__(self, user_message, status_code=503):
        super().__init__(user_message)
        self.user_message = user_message
        self.status_code = status_code


def _clean_env(name):
    return (os.getenv(name) or "").strip().strip('"').strip("'").strip()


def _create_client():
    api_key = _clean_env("GEMINI_API_KEY")
    if not api_key:
        return None
    try:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
        )
    except Exception:
        logger.exception("Failed to initialize Gemini client")
        return None


client = _create_client()


def _get_models():
    primary = _clean_env("GEMINI_MODEL") or DEFAULT_PRIMARY_MODEL
    if primary == FALLBACK_MODEL:
        return [primary]
    return [primary, FALLBACK_MODEL]


def _error_status(error):
    """Classify provider exceptions without exposing sensitive details."""
    code = getattr(error, "code", None)
    if callable(code):
        try:
            code = code()
        except Exception:
            code = None

    status = getattr(error, "status", None)
    details = f"{code or ''} {status or ''} {error}"
    upper_details = details.upper()

    if "429" in details or "RESOURCE_EXHAUSTED" in upper_details:
        return "quota"
    if (
        "503" in details
        or "UNAVAILABLE" in upper_details
        or "TIMEOUT" in upper_details
        or "TIMED OUT" in upper_details
        or "DEADLINE_EXCEEDED" in upper_details
    ):
        return "unavailable"
    if "404" in details or "NOT_FOUND" in upper_details or "NOT FOUND" in upper_details:
        return "not_found"
    return "other"


def ask_gemini(message):
    active_client = client or _create_client()
    if active_client is None:
        logger.error("Gemini client is not initialized (missing GEMINI_API_KEY).")
        raise AIServiceError(UNAVAILABLE_MESSAGE, status_code=503)

    models = _get_models()
    saw_quota_error = False

    for model in models:
        for attempt in range(2):
            try:
                chat = active_client.chats.create(model=model)
                response = chat.send_message(message)
                text = getattr(response, "text", None)
                if not text or not str(text).strip():
                    logger.warning("Gemini returned an empty response (model=%s)", model)
                    break
                return text

            except Exception as error:
                logger.exception(
                    "Gemini API error (model=%s, attempt=%s)", model, attempt
                )
                status = _error_status(error)
                if status == "quota":
                    saw_quota_error = True
                    break
                if status == "unavailable":
                    if attempt == 0:
                        time.sleep(1.5)
                        continue
                    break
                # On model-not-found or other model-level errors, try fallback model
                break

    if saw_quota_error:
        raise AIServiceError(QUOTA_MESSAGE, status_code=429)
    raise AIServiceError(UNAVAILABLE_MESSAGE, status_code=503)
