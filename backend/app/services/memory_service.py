from __future__ import annotations

import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.database.models import User, UserMemory
from app.security import ensure_utc, utcnow
from app.services import order_service
from app.services.policy_engine import PolicyError

VALID_MEMORY_SCOPES = ("all_chats", "thread_only")
MAX_TITLE_LEN = 50
MAX_MEMORIES_IN_PROMPT = 12

# Reject sensitive content from ever entering persistent long-term memory.
_SECRET_LIKE_RE = re.compile(
    r"(?:aiza[0-9a-z_\-]{12,}|bearer\s+\S+|eyj[a-z0-9_\-]{10,}\.|"
    r"\b(?:password|passwd|api[\s_-]?key|secret[\s_-]?key|access[\s_-]?token|jwt)\b)",
    re.IGNORECASE,
)

# Deterministic natural-language memory-mode commands (English + Hinglish).
_ONE_TURN_THREAD_ONLY_RE = re.compile(
    r"\b(?:"
    r"(?:for\s+this\s+(?:answer|reply|response|turn|message)\s+only|just\s+for\s+this\s+(?:answer|reply|response|turn|message))"
    r"[,:\s]+(?:please\s+)?(?:do\s+not|don'?t|ignore|skip|without)\s+(?:use|using|consider|considering)?\s*"
    r"(?:my\s+)?(?:previous|past|other|older|prior)\s+(?:chats?|conversations?|memories|memory|preferences?|orders?)"
    r"|is\s+(?:jawab|reply|response|turn)\s+ke\s+liye\s+(?:purani|pehle\s+wali|pichli)\s+"
    r"(?:chats?|conversations?|memories|preferences?)\s+(?:mat|nahi)\s+(?:use\s+karna|consider\s+karna|dekhna)"
    r")\b",
    re.IGNORECASE,
)

_THREAD_ONLY_RE = re.compile(
    r"\b(?:"
    r"consider\s+this\s+(?:chat|conversation|thread)\s+only"
    r"|only\s+(?:use|consider)\s+this\s+(?:chat|conversation|thread)"
    r"|use\s+(?:only\s+)?this\s+(?:chat|conversation|thread)\s+only"
    r"|(?:do\s+not|don'?t|stop)\s+(?:use|using|consider|considering|remember|remembering|reference|referencing)\s+"
    r"(?:my\s+)?(?:previous|past|other|older|prior)\s+(?:chats?|conversations?|threads?|memories|memory)"
    r"|ignore\s+(?:my\s+)?(?:previous|past|other|older|prior)\s+(?:chats?|conversations?|threads?|memories|memory)"
    r"|forget\s+(?:previous|past|other|prior)\s+(?:chat|conversation|thread)\s+(?:context|history|memory)"
    r"(?:\s+for\s+this\s+(?:chat|conversation|thread))?"
    r"|switch\s+to\s+thread[\s_-]?only\s+(?:mode|memory)"
    r"|sirf\s+(?:is|yeh|ye)\s+(?:chat|conversation)\s+ko\s+(?:consider|use)\s+kar(?:o|na)"
    r"|(?:purani|purane|pehle\s+wal[ei]|pichl[ei])\s+(?:chats?|conversations?)\s+ko\s+ignore\s+kar(?:o|na)"
    r"|(?:purani|purane|pehle\s+wal[ei]|pichl[ei])\s+(?:chats?|conversations?)\s+mat\s+(?:consider|use)\s+kar(?:o|na)"
    r")\b",
    re.IGNORECASE,
)

_ALL_CHATS_RE = re.compile(
    r"\b(?:"
    r"use\s+(?:my\s+)?(?:previous|past|other|saved|all)\s+(?:chats?|conversations?|preferences?|memories|memory|orders?)(?:\s+again)?"
    r"|consider\s+(?:my\s+)?(?:previous|past|saved|all)\s+(?:chats?|conversations?|preferences?|memories|memory|orders?)(?:\s+again)?"
    r"|you\s+can\s+(?:use|consider)\s+(?:my\s+)?(?:previous|past|saved|all)\s+(?:chats?|conversations?|preferences?|memories|memory|orders?)"
    r"|enable\s+(?:cross[\s-]?chat|all[\s-]?chats?|long[\s-]?term)\s+memory"
    r"|meri\s+(?:purani|saved)\s+(?:preferences?|chats?|memory|orders?)\s+(?:bhi\s+)?(?:use|consider)\s+kar(?:o|na)"
    r")\b",
    re.IGNORECASE,
)


def detect_memory_mode_command(text: str) -> str | None:
    """Return 'thread_only_once', 'thread_only', 'all_chats', or None.

    Order matters: one-turn suppression is checked before persistent thread_only.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    if _ONE_TURN_THREAD_ONLY_RE.search(raw):
        return "thread_only_once"
    if _THREAD_ONLY_RE.search(raw):
        return "thread_only"
    if _ALL_CHATS_RE.search(raw):
        return "all_chats"
    return None


def generate_conversation_title(first_message: str) -> str:
    """Build a deterministic, concise title (<=50 chars) without calling an LLM."""
    cleaned = " ".join((first_message or "").strip().split())
    if not cleaned:
        return "New chat"
    cleaned = re.sub(r"[`*_#]+", "", cleaned).strip()
    cleaned = cleaned.strip("\"'.,!?;:")
    if not cleaned:
        return "New chat"
    title = cleaned[0].upper() + cleaned[1:]
    if len(title) <= MAX_TITLE_LEN:
        return title
    cut = title[: MAX_TITLE_LEN - 1]
    if " " in cut[20:]:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:-") + "…"


def _norm_key(value: str) -> str:
    return "_".join(re.sub(r"[^a-z0-9\s]", " ", (value or "").lower()).split())[:100]


def _display_phrase(raw: str) -> str:
    return " ".join(re.sub(r"\s+", " ", (raw or "").strip(" .!?,;:")).split())[:80]


# Known cuisines for conservative extraction
_KNOWN_CUISINES = (
    "south indian",
    "north indian",
    "hyderabadi",
    "street food",
    "indo-chinese",
    "chinese",
    "italian",
    "punjabi",
    "gujarati",
    "bengali",
    "coastal",
    "mughlai",
    "biryani",
    "desserts",
    "healthy",
    "continental",
    "tandoori",
)

# Conservative English + Hinglish preference patterns
_LIKES_ITEM_EN = re.compile(
    r"\b(?:i\s+(?:really\s+)?(?:like|love|enjoy)|i\s+(?:usually|always|generally)\s+prefer|"
    r"my\s+fav(?:ou)?rite\s+(?:dish|food|item)\s+is)\s+"
    r"(?P<item>[a-z][a-z\s'\-]{2,40}?)(?=[.,;!?\n]|\s+(?:and|but|because|since|usually|please|over)\b|$)",
    re.IGNORECASE,
)
_DISLIKES_ITEM_EN = re.compile(
    r"\b(?:i\s+(?:don'?t|do\s+not)\s+(?:like|enjoy|eat)|i\s+(?:hate|dislike))\s+"
    r"(?P<item>[a-z][a-z\s'\-]{2,40}?)(?=[.,;!?\n]|\s+(?:and|but|because|since|please)\b|$)",
    re.IGNORECASE,
)
_FAV_RESTAURANT_EN = re.compile(
    r"\bmy\s+fav(?:ou)?rite\s+restaurant\s+is\s+"
    r"(?P<rest>[a-z0-9][a-z0-9\s'\-&]{1,50}?)(?=[.,;!?\n]|\s+(?:and|but|because)\b|$)",
    re.IGNORECASE,
)
_HINGLISH_LIKE_RE = re.compile(
    r"\bmujhe\s+(?P<item>[a-z][a-z\s'\-]{2,35}?)\s+(?:bahut\s+)?pasand\s+hai\b",
    re.IGNORECASE,
)
_HINGLISH_DISLIKE_RE = re.compile(
    r"\bmujhe\s+(?P<item>[a-z][a-z\s'\-]{2,35}?)\s+(?:bilkul\s+)?(?:nahi|nahin|nhi)\s+pasand\b",
    re.IGNORECASE,
)
_SPICE_MILD_RE = re.compile(
    r"\b(?:i\s+(?:don'?t|do\s+not)\s+like\s+(?:very\s+|too\s+)?spicy(?:\s+food)?|"
    r"i\s+(?:usually\s+)?prefer\s+(?:mild|less|low|non[\s-]?spicy)(?:\s+spice|\s+food)?|"
    r"mujhe\s+(?:kam|thoda\s+kam)\s+(?:teekha|tikha|spicy)\s+pasand\s+hai|"
    r"mujhe\s+(?:zyada|jyada)\s+(?:teekha|tikha|spicy)\s+nahi\s+pasand)\b",
    re.IGNORECASE,
)
_SPICE_MEDIUM_RE = re.compile(
    r"\b(?:i\s+(?:usually\s+)?prefer\s+medium\s+(?:spice|spicy)(?:\s+food)?|"
    r"mujhe\s+medium\s+(?:teekha|tikha|spicy)\s+pasand\s+hai)\b",
    re.IGNORECASE,
)
_SPICE_HIGH_RE = re.compile(
    r"\b(?:i\s+(?:usually\s+)?(?:prefer|like|love)\s+(?:very\s+|extra\s+)?spicy(?:\s+food)?|"
    r"mujhe\s+(?:zyada\s+)?(?:teekha|tikha)\s+pasand\s+hai)\b",
    re.IGNORECASE,
)
_SWEET_MOD_RE = re.compile(
    r"\b(?:i\s+(?:usually\s+)?prefer\s+(?:moderately|lightly|less|not\s+too)\s+sweet(?:\s+desserts?)?|"
    r"i\s+(?:don'?t|do\s+not)\s+like\s+(?:very|too|overly)\s+sweet(?:\s+desserts?)?|"
    r"mujhe\s+(?:zyada|jyada)\s+meetha\s+(?:nahi|nahin|nhi)\s+pasand|"
    r"mujhe\s+kam\s+meetha\s+pasand\s+hai)\b",
    re.IGNORECASE,
)
_SWEET_HIGH_RE = re.compile(
    r"\b(?:i\s+(?:usually\s+)?(?:prefer|love|like)\s+(?:very\s+)?sweet\s+desserts?|"
    r"mujhe\s+meetha\s+pasand\s+hai)\b",
    re.IGNORECASE,
)
_PRICE_PREF_RE = re.compile(
    r"\b(?:i\s+(?:usually|always|generally)\s+prefer\s+(?:budget|cheap|affordable|low[\s-]?cost|under\s*(?:₹|rs\.?|inr)?\s*\d{2,5}))\b",
    re.IGNORECASE,
)

# Phrases that are vague / mode-commands / spice / sweetness rather than a dish name
_NON_DISH_EXACT = {
    "it", "this", "that", "something", "anything", "everything", "food",
    "spicy", "spicy food", "very spicy food", "too spicy food", "mild food",
    "less spicy", "kam tikha", "kam teekha", "tikha", "teekha",
    "meetha", "zyada meetha", "sweet", "moderately sweet desserts",
    "too sweet desserts", "very sweet desserts", "previous chats",
    "my previous chats", "this chat", "this conversation", "good food",
    "nice food", "something nice", "dinner", "lunch", "breakfast",
}


def extract_long_term_memories(text: str) -> list[dict[str, str]]:
    """Conservatively extract explicit, stable food preferences (no LLM calls).

    Returns list of dicts: {category, memory_key, memory_value, op ('upsert' | 'remove_key')}.
    """
    raw = (text or "").strip()
    if not raw or _SECRET_LIKE_RE.search(raw):
        return []
    # Never extract memories from memory-mode switching commands
    if detect_memory_mode_command(raw) is not None:
        return []

    items: list[dict[str, str]] = []

    # 1. Explicit spice preferences (single canonical key so corrections overwrite cleanly)
    if _SPICE_MILD_RE.search(raw):
        items.append({
            "category": "spice_preference",
            "memory_key": "spice_level",
            "memory_value": "Prefers mild spice",
        })
    elif _SPICE_MEDIUM_RE.search(raw):
        items.append({
            "category": "spice_preference",
            "memory_key": "spice_level",
            "memory_value": "Prefers medium spice",
        })
    elif _SPICE_HIGH_RE.search(raw):
        items.append({
            "category": "spice_preference",
            "memory_key": "spice_level",
            "memory_value": "Prefers spicy food",
        })

    # 2. Explicit sweetness preferences
    if _SWEET_MOD_RE.search(raw):
        items.append({
            "category": "sweetness_preference",
            "memory_key": "sweetness_level",
            "memory_value": "Prefers moderately sweet desserts",
        })
    elif _SWEET_HIGH_RE.search(raw):
        items.append({
            "category": "sweetness_preference",
            "memory_key": "sweetness_level",
            "memory_value": "Likes sweet desserts",
        })

    # 3. Price preference
    pm = _PRICE_PREF_RE.search(raw)
    if pm:
        phrase = _display_phrase(pm.group(0))
        items.append({
            "category": "price_preference",
            "memory_key": "price_style",
            "memory_value": phrase[0].upper() + phrase[1:],
        })

    # 4. Favourite restaurant
    rm = _FAV_RESTAURANT_EN.search(raw)
    if rm:
        rest_name = _display_phrase(rm.group("rest"))
        if rest_name and len(rest_name) >= 2:
            items.append({
                "category": "favourite_restaurant",
                "memory_key": _norm_key(rest_name),
                "memory_value": f"Favourite restaurant: {rest_name}",
            })

    # 5. Dislikes (check before likes so "don't like X" overrides "like X")
    disliked_keys: set[str] = set()
    for pat in (_DISLIKES_ITEM_EN, _HINGLISH_DISLIKE_RE):
        for m in pat.finditer(raw):
            phrase = _display_phrase(m.group("item"))
            low = phrase.lower()
            if not phrase or low in _NON_DISH_EXACT or len(low) < 3:
                continue
            if any(w in low for w in ("spicy", "tikha", "teekha", "meetha", "sweet", "chat", "conversation", "order")):
                continue
            key = _norm_key(phrase)
            disliked_keys.add(key)
            items.append({
                "category": "food_dislikes",
                "memory_key": key,
                "memory_value": f"Dislikes {phrase}",
            })

    # 6. Likes / cuisines
    for pat in (_LIKES_ITEM_EN, _HINGLISH_LIKE_RE):
        for m in pat.finditer(raw):
            phrase = _display_phrase(m.group("item"))
            low = phrase.lower()
            if not phrase or low in _NON_DISH_EXACT or len(low) < 3:
                continue
            if any(w in low for w in ("spicy", "tikha", "teekha", "meetha", "sweet", "chat", "conversation", "order")):
                continue
            # Avoid matching "don't like X" as a like
            prefix = raw[max(0, m.start() - 15) : m.start()].lower()
            if any(neg in prefix for neg in ("don't", "dont", "do not", "not ")):
                continue
            key = _norm_key(phrase)
            if key in disliked_keys:
                continue
            stripped_cuisine = re.sub(r"\s+food$", "", low).strip()
            if stripped_cuisine in _KNOWN_CUISINES:
                items.append({
                    "category": "favourite_cuisine",
                    "memory_key": _norm_key(stripped_cuisine),
                    "memory_value": f"Likes {phrase.title() if not phrase.lower().endswith(' food') else stripped_cuisine.title() + ' food'}",
                })
            else:
                items.append({
                    "category": "favourite_dish",
                    "memory_key": key,
                    "memory_value": f"Likes {phrase}",
                })

    return items


def upsert_extracted_memories(
    db: Session,
    user: User,
    text: str,
    *,
    source_conversation_id: str | None = None,
) -> list[UserMemory]:
    """Persist extracted stable preferences for user (deduplicating & handling corrections)."""
    extracted = extract_long_term_memories(text)
    if not extracted:
        return []

    now = utcnow()
    saved: list[UserMemory] = []
    for entry in extracted:
        cat = entry["category"]
        key = entry["memory_key"]
        val = entry["memory_value"]
        if not key or _SECRET_LIKE_RE.search(val):
            continue

        # Handle direct preference correction between favourite_dish and food_dislikes
        if cat == "food_dislikes":
            conflict = db.scalars(
                select(UserMemory).where(
                    UserMemory.user_id == user.id,
                    UserMemory.category == "favourite_dish",
                    UserMemory.memory_key == key,
                )
            ).first()
            if conflict is not None:
                db.delete(conflict)
        elif cat == "favourite_dish":
            conflict = db.scalars(
                select(UserMemory).where(
                    UserMemory.user_id == user.id,
                    UserMemory.category == "food_dislikes",
                    UserMemory.memory_key == key,
                )
            ).first()
            if conflict is not None:
                db.delete(conflict)

        existing = db.scalars(
            select(UserMemory).where(
                UserMemory.user_id == user.id,
                UserMemory.category == cat,
                UserMemory.memory_key == key,
            )
        ).first()
        if existing is not None:
            existing.memory_value = val
            existing.source = "chat"
            existing.source_conversation_id = source_conversation_id
            existing.updated_at = now
            saved.append(existing)
        else:
            row = UserMemory(
                user_id=user.id,
                category=cat,
                memory_key=key,
                memory_value=val,
                source="chat",
                source_conversation_id=source_conversation_id,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            saved.append(row)

    db.flush()
    return saved


def serialize_memory(row: UserMemory) -> dict[str, Any]:
    return {
        "id": row.id,
        "category": row.category,
        "memory_value": row.memory_value,
        "source": row.source,
        "updated_at": ensure_utc(row.updated_at).isoformat(),
    }


def list_user_memories(db: Session, user: User) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(UserMemory)
        .where(UserMemory.user_id == user.id)
        .order_by(UserMemory.updated_at.desc())
    ).all()
    return [serialize_memory(r) for r in rows]


def delete_user_memory(db: Session, user: User, memory_id: str) -> None:
    row = db.get(UserMemory, memory_id.strip())
    if row is None or row.user_id != user.id:
        raise PolicyError(
            code="MEMORY_NOT_FOUND",
            message="Saved memory not found.",
            http_status=404,
        )
    db.delete(row)
    db.commit()


def clear_user_memories(db: Session, user: User) -> int:
    res = db.execute(delete(UserMemory).where(UserMemory.user_id == user.id))
    db.commit()
    return int(res.rowcount or 0)


def build_memory_context(
    db: Session,
    user: User,
    *,
    query: str,
    allow_cross_chat: bool,
) -> str:
    """Build untrusted preference context for the current turn (empty when thread-only)."""
    if not allow_cross_chat:
        return ""

    rows = db.scalars(
        select(UserMemory)
        .where(UserMemory.user_id == user.id)
        .order_by(UserMemory.updated_at.desc())
        .limit(40)
    ).all()

    q_words = {w for w in re.sub(r"[^a-z0-9\s]", " ", (query or "").lower()).split() if len(w) >= 3}

    def _score(m: UserMemory) -> int:
        m_words = set(re.sub(r"[^a-z0-9\s]", " ", m.memory_value.lower()).split())
        return len(q_words & m_words)

    ranked = sorted(rows, key=lambda m: (_score(m), m.updated_at), reverse=True)[:MAX_MEMORIES_IN_PROMPT]
    lines: list[str] = []
    for m in ranked:
        lines.append(f"- {m.memory_value}")

    # Reuse existing G2 SQL past-order preference summary (strictly revalidated live!)
    try:
        prefs = order_service.get_user_preferences(db, user, limit=3)
        if prefs.get("has_history"):
            fav_dishes = [
                f"{d['name']} ({d['restaurant_name']})"
                for d in (prefs.get("favorite_dishes") or [])[:3]
                if d.get("is_currently_orderable", True)
            ]
            fav_cuisines = [c["cuisine"] for c in (prefs.get("favorite_cuisines") or [])[:3]]
            if fav_dishes:
                lines.append(f"- Past ordered dishes (currently orderable): {', '.join(fav_dishes)}")
            if fav_cuisines:
                lines.append(f"- Frequently ordered cuisines: {', '.join(fav_cuisines)}")
    except Exception:
        pass

    if not lines:
        return ""

    return "\n".join(lines)
