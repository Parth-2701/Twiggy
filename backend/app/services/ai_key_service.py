from __future__ import annotations

from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from langchain_core.messages import HumanMessage
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import User
from app.services.policy_engine import PolicyError

MIN_GEMINI_KEY_LENGTH = 16
MAX_GEMINI_KEY_LENGTH = 256


def _get_fernet() -> Fernet:
    raw = (settings.user_api_key_encryption_key or "").strip()
    if not raw:
        raise PolicyError(
            code="ENCRYPTION_NOT_CONFIGURED",
            message=(
                "Personal API-key storage is unavailable because USER_API_KEY_ENCRYPTION_KEY "
                "is not configured on the server. The shared Gemini key continues to work."
            ),
            http_status=503,
        )
    try:
        return Fernet(raw.encode("utf-8"))
    except (ValueError, TypeError):
        raise PolicyError(
            code="ENCRYPTION_NOT_CONFIGURED",
            message=(
                "Personal API-key storage is unavailable because USER_API_KEY_ENCRYPTION_KEY "
                "is invalid. Generate a valid key with Fernet.generate_key()."
            ),
            http_status=503,
        )


def is_encryption_configured() -> bool:
    raw = (settings.user_api_key_encryption_key or "").strip()
    if not raw:
        return False
    try:
        Fernet(raw.encode("utf-8"))
        return True
    except (ValueError, TypeError):
        return False


def encrypt_user_api_key(plaintext_key: str) -> str:
    """Encrypt a validated user Gemini API key with Fernet (never stored plaintext)."""
    cleaned = _sanitize_key_input(plaintext_key)
    fernet = _get_fernet()
    return fernet.encrypt(cleaned.encode("utf-8")).decode("utf-8")


def decrypt_user_api_key(ciphertext: str) -> str:
    """Decrypt a stored user Gemini API key; fail safely if key or ciphertext is invalid."""
    fernet = _get_fernet()
    try:
        return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        raise PolicyError(
            code="PERSONAL_KEY_DECRYPT_ERROR",
            message=(
                "Your saved personal Gemini API key could not be decrypted. "
                "Please remove it and re-enter it in Profile → AI Provider Settings."
            ),
            http_status=409,
        )


def _sanitize_key_input(raw_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        raise PolicyError(
            code="INVALID_API_KEY",
            message="Please enter a non-empty Gemini API key.",
            http_status=422,
        )
    if any(ch.isspace() for ch in cleaned):
        raise PolicyError(
            code="INVALID_API_KEY",
            message="Gemini API key must not contain spaces or line breaks.",
            http_status=422,
        )
    if len(cleaned) < MIN_GEMINI_KEY_LENGTH or len(cleaned) > MAX_GEMINI_KEY_LENGTH:
        raise PolicyError(
            code="INVALID_API_KEY",
            message=(
                f"Gemini API key length must be between {MIN_GEMINI_KEY_LENGTH} and "
                f"{MAX_GEMINI_KEY_LENGTH} characters."
            ),
            http_status=422,
        )
    return cleaned


def _scrub_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


async def validate_gemini_api_key(raw_key: str) -> str:
    """Validate format and run one minimal request against the primary Gemini model."""
    cleaned = _sanitize_key_input(raw_key)
    from app.agent.graph import build_default_llm

    try:
        model = build_default_llm(settings.gemini_model, api_key=cleaned)
        await model.ainvoke([HumanMessage(content="Reply OK")])
    except Exception as exc:
        safe_err = _scrub_secret(str(exc), cleaned)
        lower = safe_err.lower()
        if any(tok in lower for tok in ("api_key_invalid", "invalid api key", "api key not valid", "401", "403", "unauthenticated")):
            raise PolicyError(
                code="INVALID_API_KEY",
                message="Google AI Studio rejected this Gemini API key. Check the key and try again.",
                http_status=400,
            )
        if any(tok in lower for tok in ("429", "quota", "resource_exhausted", "rate limit")):
            raise PolicyError(
                code="API_KEY_QUOTA_EXCEEDED",
                message=(
                    "The Gemini API key reached its quota or rate limit during validation. "
                    "Please wait and try again."
                ),
                http_status=429,
            )
        raise PolicyError(
            code="API_KEY_VALIDATION_FAILED",
            message="Could not validate the Gemini API key with Google AI Studio. Please try again.",
            http_status=502,
        )
    return cleaned


def resolve_effective_gemini_key(user: User) -> tuple[str, str]:
    """Deterministically resolve (effective_api_key, source) for the authenticated user.

    Precedence: personal decrypted key -> shared settings.gemini_api_key -> error.
    If a personal key is stored but cannot be decrypted, FAIL SAFELY (never fall back
    silently to an unexpected credential).
    """
    if user.encrypted_gemini_api_key:
        plaintext = decrypt_user_api_key(user.encrypted_gemini_api_key)
        if not plaintext.strip():
            raise PolicyError(
                code="PERSONAL_KEY_DECRYPT_ERROR",
                message=(
                    "Your saved personal Gemini API key is empty or corrupted. "
                    "Please remove it and re-enter it in Profile → AI Provider Settings."
                ),
                http_status=409,
            )
        return plaintext.strip(), "personal"

    shared = (settings.gemini_api_key or "").strip()
    if shared:
        return shared, "shared"

    raise PolicyError(
        code="MISSING_API_KEY",
        message=(
            "No Gemini API key is configured. Add your personal key in Profile → "
            "AI Provider Settings, or ask the administrator to configure GEMINI_API_KEY."
        ),
        http_status=503,
    )


def get_ai_settings_status(user: User) -> dict[str, Any]:
    """Return safe AI key metadata only (never plaintext, masked, or encrypted key)."""
    personal_configured = bool(user.encrypted_gemini_api_key)
    shared_available = bool((settings.gemini_api_key or "").strip())
    if personal_configured:
        source = "personal"
    elif shared_available:
        source = "shared"
    else:
        source = "none"

    return {
        "provider": "gemini",
        "active_key_source": source,
        "personal_key_configured": personal_configured,
        "shared_key_available": shared_available,
    }


async def save_user_gemini_key(db: Session, user: User, raw_key: str) -> dict[str, Any]:
    """Validate encryption availability and Gemini key before storing encrypted ciphertext."""
    # Check encryption availability FIRST so we don't waste a user's Gemini quota if
    # USER_API_KEY_ENCRYPTION_KEY is missing on the server.
    _get_fernet()
    cleaned = await validate_gemini_api_key(raw_key)
    ciphertext = encrypt_user_api_key(cleaned)
    user.encrypted_gemini_api_key = ciphertext
    db.commit()
    db.refresh(user)
    return get_ai_settings_status(user)


def delete_user_gemini_key(db: Session, user: User) -> dict[str, Any]:
    """Erase the authenticated user's personal key and restore shared-key fallback."""
    user.encrypted_gemini_api_key = None
    db.commit()
    db.refresh(user)
    return get_ai_settings_status(user)
