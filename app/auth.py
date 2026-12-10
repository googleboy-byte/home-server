"""Login for the pages. The credentials live in config.yaml.

The session cookie holds the user name and a date, signed with a key made from
the password. Nothing secret is stored in the browser, and a password change
ends every session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from .drives import DriveError, load_config

COOKIE = "hs_session"
SESSION_SECONDS = 7 * 24 * 3600

# Pages that stay open: the dashboard, the status, the drive, the chat, the
# login page and its files.
OPEN_PATHS = {
    "/",
    "/drive",
    "/login",
    "/logout",
    "/health",
    "/status",
    "/status/data",
    "/chat",
    "/message-board",
    "/messages",
    "/board",
    "/favicon.ico",
}
OPEN_PREFIXES = ("/static/", "/drive/")


def is_open(path):
    """True for a page that needs no login."""
    if path in OPEN_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in OPEN_PREFIXES)


def credentials():
    """Read (username, password, problem) from config.yaml."""
    try:
        data = load_config()
    except DriveError as exc:
        return "", "", str(exc)
    section = data.get("auth")
    if not isinstance(section, dict):
        return "", "", "No login is set. Add auth.username and auth.password to config.yaml."
    user = str(section.get("username") or "").strip()
    password = str(section.get("password") or "")
    if not user or not password:
        return "", "", "The login needs both a username and a password in config.yaml."
    return user, password, ""


def _key(user, password):
    return hashlib.sha256(f"hs-session:{user}:{password}".encode("utf-8")).digest()


def make_token(user, password):
    """A signed cookie value for this user."""
    expires = int(time.time()) + SESSION_SECONDS
    body = base64.urlsafe_b64encode(f"{user}|{expires}".encode("utf-8")).decode().rstrip("=")
    sign = hmac.new(_key(user, password), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}.{sign}"


def read_token(value, user, password):
    """True for a cookie this server signed, for this user, and not too old."""
    try:
        body, sign = (value or "").split(".", 1)
    except ValueError:
        return False
    want = hmac.new(_key(user, password), body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sign, want):
        return False
    try:
        text = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
        name, expires = text.rsplit("|", 1)
    except (ValueError, UnicodeDecodeError):
        return False
    try:
        return name == user and int(expires) > time.time()
    except ValueError:
        return False


def check_login(user, password, given_user, given_password):
    """True when both parts match. The comparison takes the same time either way."""
    same_user = secrets.compare_digest(user.encode("utf-8"), (given_user or "").encode("utf-8"))
    same_password = secrets.compare_digest(
        password.encode("utf-8"), (given_password or "").encode("utf-8")
    )
    return same_user and same_password


def safe_next(target):
    """Only a path on this server is a safe place to go after the login."""
    text = (target or "").strip()
    if not text.startswith("/") or text.startswith("//"):
        return "/"
    return text
