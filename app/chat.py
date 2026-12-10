"""A small file-based message board for the server chat page."""

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from .storage import WORKSPACE

CHAT_FILE = Path(os.environ.get("CHAT_FILE", str(WORKSPACE / ".chat.json")))
MAX_MESSAGES = 500
MAX_NAME = 40
MAX_TEXT = 1000


def _load():
    """Read the saved messages. A broken file gives an empty list."""
    try:
        data = json.loads(CHAT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    result = []
    for item in data:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        result.append(
            {
                "id": str(item.get("id") or uuid.uuid4().hex),
                "name": str(item.get("name") or "Anonymous").strip()[:MAX_NAME]
                or "Anonymous",
                "text": text[:MAX_TEXT],
                "created_at": str(item.get("created_at") or ""),
            }
        )
    return result[-MAX_MESSAGES:]


def _save(messages):
    CHAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CHAT_FILE.with_name(CHAT_FILE.name + ".tmp")
    tmp.write_text(
        json.dumps(messages, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(CHAT_FILE)


def list_messages():
    return _load()


def clear_messages():
    """Remove every saved chat message."""
    _save([])
    return True


def post_message(name="", text=""):
    name = (name or "").strip()[:MAX_NAME]
    text = (text or "").strip()
    if not text:
        raise ValueError("Write a message first.")
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT]
    messages = _load()
    messages.append(
        {
            "id": uuid.uuid4().hex,
            "name": name or "Anonymous",
            "text": text,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    )
    if len(messages) > MAX_MESSAGES:
        messages = messages[-MAX_MESSAGES:]
    _save(messages)
    return messages[-1]
