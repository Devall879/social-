import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import uuid
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


# Use Flask's standard templates/ and static/ directories.
app = Flask(__name__)
IS_VERCEL = bool(os.environ.get("VERCEL"))
MAX_MEDIA_UPLOAD_BYTES = (4 if IS_VERCEL else 100) * 1024 * 1024
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "local-development-key-change-before-deploying"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_HTTPS", "").lower() in {"1", "true", "yes"},
    MAX_CONTENT_LENGTH=(4_500_000 if IS_VERCEL else MAX_MEDIA_UPLOAD_BYTES + 1024 * 1024),
)

INSTANCE_DIR = Path(app.instance_path)
DATABASE = INSTANCE_DIR / "users.sqlite3"
UPLOAD_DIR = INSTANCE_DIR / "uploads"
DATABASE_URL = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("POSTGRES_URL")
    or os.environ.get("POSTGRES_PRISMA_URL")
    or os.environ.get("NEON_DATABASE_URL")
    or os.environ.get("POSTGRES_URL_NON_POOLING")
)
USE_POSTGRES = bool(DATABASE_URL)
USE_REMOTE_MEDIA = IS_VERCEL or bool(
    os.environ.get("BLOB_STORE_ID") or os.environ.get("BLOB_READ_WRITE_TOKEN")
)
USERNAME_PATTERN = re.compile(r"^[a-z0-9_]{3,20}$")
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".webm"}
ALLOWED_MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
MESSAGE_REACTION_EMOJIS = ("❤️", "👍", "😂", "😮", "😢", "🙏")


class DatabaseConnection:
    """Small adapter that lets the app keep SQLite locally and use Postgres on Vercel."""

    def __init__(self, connection, is_postgres):
        self.connection = connection
        self.is_postgres = is_postgres

    def execute(self, statement, parameters=()):
        if not self.is_postgres:
            return self.connection.execute(statement, parameters)

        ignore_conflicts = bool(
            re.match(r"\s*INSERT\s+OR\s+IGNORE\s+INTO\b", statement, flags=re.IGNORECASE)
        )
        statement = re.sub(
            r"\bINSERT\s+OR\s+IGNORE\s+INTO\b",
            "INSERT INTO",
            statement,
            flags=re.IGNORECASE,
        )
        statement = re.sub(r"\s+COLLATE\s+NOCASE\b", "", statement, flags=re.IGNORECASE)
        statement = re.sub(
            r"instr\(\s*lower\(([^)]+)\)\s*,\s*lower\(\?\)\s*\)\s*>\s*0",
            r"POSITION(LOWER(?) IN LOWER(\1)) > 0",
            statement,
            flags=re.IGNORECASE,
        )
        statement = statement.replace("?", "%s")
        if ignore_conflicts:
            statement = statement.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return self.connection.execute(statement, parameters)


@contextmanager
def get_db():
    """Open a short-lived connection to Postgres in production or SQLite locally."""
    if USE_POSTGRES:
        import psycopg
        from psycopg.rows import dict_row

        connection = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        database = DatabaseConnection(connection, is_postgres=True)
    else:
        if IS_VERCEL:
            raise RuntimeError(
                "Connect a Postgres database to this Vercel project and set its database URL."
            )
        INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(DATABASE)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        database = DatabaseConnection(connection, is_postgres=False)
    try:
        with connection:
            yield database
    finally:
        connection.close()


def insert_id(connection, statement, parameters):
    """Insert a row and return its generated id on either database backend."""
    if connection.is_postgres:
        cursor = connection.execute(statement.rstrip().rstrip(";") + " RETURNING id", parameters)
        return cursor.fetchone()["id"]
    return connection.execute(statement, parameters).lastrowid


def is_integrity_error(error):
    if isinstance(error, sqlite3.IntegrityError):
        return True
    if USE_POSTGRES:
        import psycopg

        return isinstance(error, psycopg.IntegrityError)
    return False


def init_sqlite_db():
    with get_db() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                display_name TEXT NOT NULL,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                profile_image_filename TEXT,
                bio TEXT NOT NULL DEFAULT ''
            )
            """
        )
        user_columns = {
            column["name"] for column in connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "profile_image_filename" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN profile_image_filename TEXT")
        if "bio" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN bio TEXT NOT NULL DEFAULT ''")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                caption TEXT NOT NULL DEFAULT '',
                media_filename TEXT,
                media_original_name TEXT,
                media_kind TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        post_columns = {
            column["name"] for column in connection.execute("PRAGMA table_info(posts)").fetchall()
        }
        if "archived_at" not in post_columns:
            connection.execute("ALTER TABLE posts ADD COLUMN archived_at TEXT")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS saved_posts (
                post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )"""
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS stories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                media_filename TEXT NOT NULL,
                media_kind TEXT NOT NULL CHECK (media_kind IN ('image', 'video')),
                caption TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS story_views (
                story_id INTEGER NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
                viewer_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                viewed_at TEXT NOT NULL,
                PRIMARY KEY (story_id, viewer_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                data_saver INTEGER NOT NULL DEFAULT 0,
                autoplay_videos INTEGER NOT NULL DEFAULT 1,
                reduce_motion INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS push_subscriptions (
                endpoint TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS push_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                public_key TEXT NOT NULL,
                private_key TEXT NOT NULL
            )"""
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS post_likes (
                post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                parent_comment_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        comment_columns = {
            column["name"] for column in connection.execute("PRAGMA table_info(comments)").fetchall()
        }
        if "parent_comment_id" not in comment_columns:
            connection.execute(
                "ALTER TABLE comments ADD COLUMN parent_comment_id INTEGER REFERENCES comments(id) ON DELETE CASCADE"
            )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS follows (
                follower_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                followed_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (follower_id, followed_id),
                CHECK (follower_id != followed_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                actor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL CHECK (event_type IN ('like', 'comment', 'follow')),
                post_id INTEGER REFERENCES posts(id) ON DELETE CASCADE,
                comment_id INTEGER REFERENCES comments(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                read_at TEXT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_one_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                user_two_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (user_one_id, user_two_id),
                CHECK (user_one_id < user_two_id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS direct_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT
            )
            """
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS message_reactions (
                message_id INTEGER NOT NULL REFERENCES direct_messages(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                emoji TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (message_id, user_id)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS posts_created_at_idx ON posts(created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS saved_posts_user_idx ON saved_posts(user_id, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS stories_created_at_idx ON stories(created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS story_views_story_idx ON story_views(story_id, viewed_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS push_subscriptions_user_idx ON push_subscriptions(user_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS comments_post_id_idx ON comments(post_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS follows_followed_id_idx ON follows(followed_id)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS notifications_recipient_idx ON notifications(recipient_id, created_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS conversations_updated_at_idx ON conversations(updated_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS direct_messages_conversation_idx ON direct_messages(conversation_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS message_reactions_message_idx ON message_reactions(message_id)"
        )


def init_postgres_db():
    with get_db() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                display_name TEXT NOT NULL,
                username TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                profile_image_filename TEXT,
                bio TEXT NOT NULL DEFAULT ''
            )"""
        )
        connection.execute(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS profile_image_filename TEXT"
        )
        connection.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS bio TEXT NOT NULL DEFAULT ''")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS posts (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                caption TEXT NOT NULL DEFAULT '',
                media_filename TEXT,
                media_original_name TEXT,
                media_kind TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        connection.execute("ALTER TABLE posts ADD COLUMN IF NOT EXISTS archived_at TEXT")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS saved_posts (
                post_id BIGINT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS stories (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                media_filename TEXT NOT NULL,
                media_kind TEXT NOT NULL CHECK (media_kind IN ('image', 'video')),
                caption TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS story_views (
                story_id BIGINT NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
                viewer_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                viewed_at TEXT NOT NULL,
                PRIMARY KEY (story_id, viewer_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS user_settings (
                user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                data_saver BOOLEAN NOT NULL DEFAULT FALSE,
                autoplay_videos BOOLEAN NOT NULL DEFAULT TRUE,
                reduce_motion BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS push_subscriptions (
                endpoint TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS push_settings (
                id SMALLINT PRIMARY KEY CHECK (id = 1),
                public_key TEXT NOT NULL,
                private_key TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS post_likes (
                post_id BIGINT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (post_id, user_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS comments (
                id BIGSERIAL PRIMARY KEY,
                post_id BIGINT NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                parent_comment_id BIGINT REFERENCES comments(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            "ALTER TABLE comments ADD COLUMN IF NOT EXISTS parent_comment_id BIGINT REFERENCES comments(id) ON DELETE CASCADE"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS follows (
                follower_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                followed_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (follower_id, followed_id),
                CHECK (follower_id != followed_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS notifications (
                id BIGSERIAL PRIMARY KEY,
                recipient_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                actor_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                event_type TEXT NOT NULL CHECK (event_type IN ('like', 'comment', 'follow')),
                post_id BIGINT REFERENCES posts(id) ON DELETE CASCADE,
                comment_id BIGINT REFERENCES comments(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                read_at TEXT
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS conversations (
                id BIGSERIAL PRIMARY KEY,
                user_one_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                user_two_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (user_one_id, user_two_id),
                CHECK (user_one_id < user_two_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS direct_messages (
                id BIGSERIAL PRIMARY KEY,
                conversation_id BIGINT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                sender_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS message_reactions (
                message_id BIGINT NOT NULL REFERENCES direct_messages(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                emoji TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (message_id, user_id)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS posts_created_at_idx ON posts(created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS saved_posts_user_idx ON saved_posts(user_id, created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS stories_created_at_idx ON stories(created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS story_views_story_idx ON story_views(story_id, viewed_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS push_subscriptions_user_idx ON push_subscriptions(user_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS comments_post_id_idx ON comments(post_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS follows_followed_id_idx ON follows(followed_id)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS notifications_recipient_idx ON notifications(recipient_id, created_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS conversations_updated_at_idx ON conversations(updated_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS direct_messages_conversation_idx ON direct_messages(conversation_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS message_reactions_message_idx ON message_reactions(message_id)"
        )


def init_db():
    if USE_POSTGRES:
        init_postgres_db()
    else:
        if IS_VERCEL:
            raise RuntimeError(
                "Connect a Postgres database to this Vercel project and set its database URL."
            )
        init_sqlite_db()


# Also initialize when started with `flask --app app run`.
init_db()


def csrf_token():
    token = session.get("csrf_token")
    if token is None:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


def email_is_admin(email):
    configured_email = os.environ.get("ADMIN_EMAIL", "").strip().casefold()
    member_email = str(email or "").strip().casefold()
    return bool(configured_email and member_email and hmac.compare_digest(configured_email, member_email))


@app.context_processor
def inject_notification_count():
    user_id = session.get("user_id")
    unread_count = 0
    unread_message_count = 0
    is_admin = False
    if user_id is not None:
        with get_db() as connection:
            admin_row = connection.execute(
                "SELECT email FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            is_admin = bool(admin_row and email_is_admin(admin_row["email"]))
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM notifications WHERE recipient_id = ? AND read_at IS NULL",
                (user_id,),
            ).fetchone()
            unread_count = row["total"]
            message_row = connection.execute(
                """SELECT COUNT(*) AS total
                   FROM direct_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.sender_id != ? AND m.read_at IS NULL
                     AND (c.user_one_id = ? OR c.user_two_id = ?)""",
                (user_id, user_id, user_id),
            ).fetchone()
            unread_message_count = message_row["total"]
    return {
        "is_admin": is_admin,
        "unread_notification_count": unread_count,
        "unread_message_count": unread_message_count,
        "max_post_upload_mb": MAX_MEDIA_UPLOAD_BYTES // (1024 * 1024),
        "max_profile_upload_mb": min(8 * 1024 * 1024, MAX_MEDIA_UPLOAD_BYTES) // (1024 * 1024),
    }


def valid_csrf():
    submitted = request.headers.get("X-CSRF-Token", "")
    if not submitted and request.is_json:
        payload = request.get_json(silent=True) or {}
        submitted = payload.get("csrf_token", "")
    if not submitted:
        submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(submitted and expected and hmac.compare_digest(submitted, expected))


def current_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    with get_db() as connection:
        user = connection.execute(
            "SELECT id, display_name, username, email, profile_image_filename FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    if user is None:
        session.clear()
    return user


def get_user_settings(user_id):
    with get_db() as connection:
        settings = connection.execute(
            "SELECT data_saver, autoplay_videos, reduce_motion FROM user_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if settings is None:
        return {"data_saver": False, "autoplay_videos": True, "reduce_motion": False}
    return {name: bool(settings[name]) for name in ("data_saver", "autoplay_videos", "reduce_motion")}


def create_notification(connection, recipient_id, actor_id, event_type, post_id=None, comment_id=None):
    if recipient_id is None or recipient_id == actor_id:
        return
    connection.execute(
        """INSERT INTO notifications
           (recipient_id, actor_id, event_type, post_id, comment_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            recipient_id,
            actor_id,
            event_type,
            post_id,
            comment_id,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def get_vapid_keys():
    configured_public = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    configured_private = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    if configured_public and configured_private:
        if configured_private.startswith("-----BEGIN"):
            configured_private = "".join(configured_private.splitlines()[1:-1])
        return configured_public, configured_private

    with get_db() as connection:
        settings = connection.execute(
            "SELECT public_key, private_key FROM push_settings WHERE id = 1"
        ).fetchone()
    if settings:
        return settings["public_key"], settings["private_key"]

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ModuleNotFoundError:
        app.logger.warning(
            "Phone notifications are unavailable because cryptography is not installed; "
            "install the dependencies in requirements.txt to enable them."
        )
        return "", ""

    private_key = ec.generate_private_key(ec.SECP256R1())
    public_bytes = private_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    private_der = private_key.private_bytes(
        serialization.Encoding.DER,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public_key = urlsafe_b64encode(public_bytes).decode("ascii").rstrip("=")
    private_value = urlsafe_b64encode(private_der).decode("ascii").rstrip("=")

    with get_db() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO push_settings (id, public_key, private_key) VALUES (1, ?, ?)",
            (public_key, private_value),
        )
        settings = connection.execute(
            "SELECT public_key, private_key FROM push_settings WHERE id = 1"
        ).fetchone()
    return settings["public_key"], settings["private_key"]


def send_push_notification(recipient_id, title, body, target_url):
    try:
        public_key, private_key = get_vapid_keys()
        if not public_key or not private_key:
            return
        with get_db() as connection:
            subscriptions = connection.execute(
                "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = ?",
                (recipient_id,),
            ).fetchall()
        if not subscriptions:
            return

        from pywebpush import WebPushException, webpush

        payload = json.dumps(
            {"title": title, "body": body, "url": target_url},
            ensure_ascii=False,
        )
        vapid_subject = os.environ.get("VAPID_SUBJECT", "").strip()
        if not vapid_subject:
            admin_email = os.environ.get("ADMIN_EMAIL", "").strip()
            vapid_subject = f"mailto:{admin_email}" if admin_email else "mailto:admin@example.com"
        for subscription in subscriptions:
            try:
                webpush(
                    subscription_info={
                        "endpoint": subscription["endpoint"],
                        "keys": {
                            "p256dh": subscription["p256dh"],
                            "auth": subscription["auth"],
                        },
                    },
                    data=payload,
                    vapid_private_key=private_key,
                    vapid_claims={"sub": vapid_subject},
                    ttl=60 * 60 * 24,
                    timeout=8,
                )
            except WebPushException as error:
                status_code = getattr(error, "status_code", None) or getattr(
                    getattr(error, "response", None), "status_code", None
                )
                app.logger.info("Push delivery failed with status %s", status_code)
                if status_code in {404, 410}:
                    with get_db() as connection:
                        connection.execute(
                            "DELETE FROM push_subscriptions WHERE endpoint = ?",
                            (subscription["endpoint"],),
                        )
            except Exception:
                app.logger.exception("Could not send a push notification")
    except Exception:
        app.logger.exception("Web push is unavailable")


def get_or_create_conversation(connection, first_user_id, second_user_id):
    user_one_id, user_two_id = sorted((first_user_id, second_user_id))
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """INSERT OR IGNORE INTO conversations (user_one_id, user_two_id, created_at, updated_at)
           VALUES (?, ?, ?, ?)""",
        (user_one_id, user_two_id, now, now),
    )
    return connection.execute(
        "SELECT id FROM conversations WHERE user_one_id = ? AND user_two_id = ?",
        (user_one_id, user_two_id),
    ).fetchone()


def render_auth(mode, **values):
    return render_template("auth.html", mode=mode, **values)


def mark_onboarding_seen(response):
    response.set_cookie(
        "gather_onboarding_seen",
        "1",
        max_age=60 * 60 * 24 * 365,
        httponly=True,
        secure=app.config["SESSION_COOKIE_SECURE"],
        samesite="Lax",
        path="/",
    )
    return response


def detect_media_kind(upload, extension):
    """Check the file signature rather than trusting the uploaded extension alone."""
    header = upload.stream.read(12)
    upload.stream.seek(0)

    if extension in {".jpg", ".jpeg"} and header.startswith(b"\xff\xd8\xff"):
        return "image"
    if extension == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image"
    if extension == ".gif" and header[:6] in {b"GIF87a", b"GIF89a"}:
        return "image"
    if extension == ".webp" and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image"
    if extension == ".mp4" and header[4:8] == b"ftyp":
        return "video"
    if extension == ".webm" and header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video"
    return None


def optimized_media_filename(filename):
    return f"{Path(filename).stem}.preview.webp"


def make_image_preview(source):
    """Create a smaller WebP display copy while retaining the original upload."""
    try:
        from PIL import Image, ImageOps

        with Image.open(source) as original:
            if original.format == "GIF" or getattr(original, "n_frames", 1) > 1:
                return None
            image = ImageOps.exif_transpose(original)
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            if image.mode not in {"RGB", "RGBA"}:
                image = image.convert("RGBA" if "transparency" in image.info else "RGB")
            preview = io.BytesIO()
            image.save(preview, format="WEBP", quality=80, method=4)
            return preview.getvalue()
    except Exception:
        app.logger.info("Could not optimize uploaded image", exc_info=True)
        return None


def save_uploaded_file(upload, filename):
    """Save the original and a cached WebP display copy where possible."""
    preview_content = None
    is_optimizable_image = Path(filename).suffix.lower() in IMAGE_EXTENSIONS - {".gif"}
    if USE_REMOTE_MEDIA and is_optimizable_image:
        upload.stream.seek(0)
        preview_content = make_image_preview(upload.stream)

    if USE_REMOTE_MEDIA:
        from vercel.blob import sync as blob

        upload.stream.seek(0)
        content = upload.stream.read()
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        blob.put_blob(filename, content, access="private", content_type=content_type)
        if preview_content:
            try:
                blob.put_blob(
                    optimized_media_filename(filename),
                    preview_content,
                    access="private",
                    content_type="image/webp",
                )
            except Exception:
                app.logger.info("Could not store an optimized image preview", exc_info=True)
        return filename

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    upload.stream.seek(0)
    upload.save(UPLOAD_DIR / filename)
    if is_optimizable_image:
        preview_content = make_image_preview(UPLOAD_DIR / filename)
    if preview_content:
        try:
            (UPLOAD_DIR / optimized_media_filename(filename)).write_bytes(preview_content)
        except OSError:
            app.logger.info("Could not store an optimized image preview", exc_info=True)
    return filename


def delete_uploaded_file(filename):
    if not filename:
        return
    if USE_REMOTE_MEDIA:
        from vercel.blob import sync as blob

        blob.delete_blob(filename)
        try:
            blob.delete_blob(optimized_media_filename(filename))
        except Exception:
            pass
        return
    saved_path = UPLOAD_DIR / filename
    if saved_path.exists():
        saved_path.unlink()
    preview_path = UPLOAD_DIR / optimized_media_filename(filename)
    if preview_path.exists():
        preview_path.unlink()


def send_uploaded_file(filename, as_attachment=False, download_name=None):
    if USE_REMOTE_MEDIA:
        from vercel.blob import sync as blob

        result = blob.get_blob(filename, access="private")
        response = send_file(
            io.BytesIO(result.body),
            mimetype=result.metadata.content_type or mimetypes.guess_type(filename)[0],
            as_attachment=as_attachment,
            download_name=download_name or Path(filename).name,
            conditional=True,
        )
    else:
        response = send_from_directory(
            UPLOAD_DIR,
            filename,
            as_attachment=as_attachment,
            download_name=download_name or filename,
            conditional=True,
        )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


def send_optimized_uploaded_file(filename):
    preview_filename = optimized_media_filename(filename)
    if Path(filename).suffix.lower() not in IMAGE_EXTENSIONS - {".gif"}:
        return send_uploaded_file(filename)

    if not USE_REMOTE_MEDIA:
        preview_path = UPLOAD_DIR / preview_filename
        if not preview_path.is_file():
            preview_content = make_image_preview(UPLOAD_DIR / filename)
            if preview_content:
                try:
                    preview_path.write_bytes(preview_content)
                except OSError:
                    app.logger.info("Could not store an optimized image preview", exc_info=True)
        if preview_path.is_file():
            return send_uploaded_file(preview_filename)
        return send_uploaded_file(filename)

    try:
        return send_uploaded_file(preview_filename)
    except Exception:
        try:
            from vercel.blob import sync as blob

            original = blob.get_blob(filename, access="private")
            preview_content = make_image_preview(io.BytesIO(original.body))
            if preview_content:
                blob.put_blob(
                    preview_filename,
                    preview_content,
                    access="private",
                    content_type="image/webp",
                )
                return send_uploaded_file(preview_filename)
        except Exception:
            app.logger.info("Could not build a cached image preview", exc_info=True)
        return send_uploaded_file(filename)


def get_upload_size(upload):
    upload.stream.seek(0, os.SEEK_END)
    size = upload.stream.tell()
    upload.stream.seek(0)
    return size


@app.route("/")
def index():
    user = current_user()
    if user is not None:
        response = app.make_response(
            render_template("welcome.html", is_authenticated=True)
        )
        return mark_onboarding_seen(response)
    if request.cookies.get("gather_onboarding_seen") == "1":
        return redirect(url_for("login"))
    response = app.make_response(
        render_template("welcome.html", is_authenticated=False)
    )
    return mark_onboarding_seen(response)


@app.route("/launch")
def launch_app():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    session["show_login_preloader"] = True
    return redirect(url_for("home"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("home"))

    email = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not valid_csrf():
            flash("That form has expired. Please try again.", "error")
        elif not email or not password:
            flash("Enter your email and password to continue.", "error")
        else:
            with get_db() as connection:
                user = connection.execute(
                    "SELECT id, password_hash FROM users WHERE email = ?", (email,)
                ).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                session.clear()
                session["user_id"] = user["id"]
                session["show_login_preloader"] = True
                csrf_token()
                return mark_onboarding_seen(redirect(url_for("home")))
            flash("We couldn't find a match for that email and password.", "error")

    return render_auth("login", email=email)


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user():
        return redirect(url_for("home"))

    values = {"name": "", "username": "", "email": ""}
    if request.method == "POST":
        values = {
            "name": request.form.get("name", "").strip(),
            "username": request.form.get("username", "").strip().lower(),
            "email": request.form.get("email", "").strip().lower(),
        }
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not valid_csrf():
            flash("That form has expired. Please try again.", "error")
        elif not values["name"] or len(values["name"]) > 80:
            flash("Add your name (up to 80 characters).", "error")
        elif not USERNAME_PATTERN.fullmatch(values["username"]):
            flash("Choose a username with 3 to 20 letters, numbers, or underscores.", "error")
        elif not EMAIL_PATTERN.fullmatch(values["email"]):
            flash("Enter a valid email address.", "error")
        elif len(password) < 8:
            flash("Your password needs at least 8 characters.", "error")
        elif len(password) > 128:
            flash("Keep your password to 128 characters or fewer.", "error")
        elif password != confirm_password:
            flash("Those passwords don't match yet.", "error")
        else:
            try:
                with get_db() as connection:
                    user_id = insert_id(
                        connection,
                        """INSERT INTO users (display_name, username, email, password_hash, created_at)
                           VALUES (?, ?, ?, ?, ?)""",
                        (
                            values["name"],
                            values["username"],
                            values["email"],
                            generate_password_hash(password),
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )
            except Exception as error:
                if not is_integrity_error(error):
                    raise
                flash("That email or username is already in use. Try signing in instead.", "error")
            else:
                session.clear()
                session["user_id"] = user_id
                csrf_token()
                return mark_onboarding_seen(redirect(url_for("home")))

    return render_auth("register", **values)


@app.route("/home")
def home():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    app_settings = get_user_settings(user["id"])
    show_login_preloader = session.pop("show_login_preloader", False)
    vapid_public_key, _ = get_vapid_keys()

    expired_story_media = []
    with get_db() as connection:
        story_cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        expired_story_media = connection.execute(
            "SELECT media_filename FROM stories WHERE created_at < ?", (story_cutoff,)
        ).fetchall()
        connection.execute("DELETE FROM stories WHERE created_at < ?", (story_cutoff,))
        story_rows = connection.execute(
            """SELECT s.id, s.user_id, s.media_filename, s.media_kind, s.caption,
                      s.created_at, u.display_name, u.username, u.profile_image_filename
               FROM stories s JOIN users u ON u.id = s.user_id
               WHERE s.created_at >= ?
               ORDER BY s.created_at ASC""",
            (story_cutoff,),
        ).fetchall()
        story_groups_by_user = {}
        for story in story_rows:
            group = story_groups_by_user.setdefault(
                story["user_id"],
                {
                    "user_id": story["user_id"],
                    "display_name": story["display_name"],
                    "username": story["username"],
                    "profile_image_filename": story["profile_image_filename"],
                    "items": [],
                },
            )
            group["items"].append(
                {
                    "media_url": url_for(
                        "view_media",
                        filename=story["media_filename"],
                        **({"optimized": 1} if story["media_kind"] == "image" else {}),
                    ),
                    "views_url": url_for("record_story_view", story_id=story["id"]),
                    "id": story["id"],
                    "media_kind": story["media_kind"],
                    "caption": story["caption"],
                    "created_at": story["created_at"],
                }
            )

        own_story_group = story_groups_by_user.pop(user["id"], None)
        story_groups = list(story_groups_by_user.values())
        if own_story_group:
            story_groups.insert(0, own_story_group)
        story_data = []
        story_owner_index = {}
        for group in story_groups:
            group["avatar_url"] = (
                url_for("serve_avatar", filename=group["profile_image_filename"])
                if group["profile_image_filename"]
                else None
            )
            story_owner_index[group["user_id"]] = len(story_data)
            story_data.append(group)

        post_rows = connection.execute(
            """
            SELECT p.id, p.user_id, p.caption, p.media_filename, p.media_original_name,
                   p.media_kind, p.created_at, u.display_name, u.username, u.profile_image_filename,
                   (SELECT COUNT(*) FROM post_likes l WHERE l.post_id = p.id) AS like_count,
                   (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) AS comment_count,
                   EXISTS(SELECT 1 FROM post_likes l WHERE l.post_id = p.id AND l.user_id = ?) AS liked_by_user,
                   EXISTS(SELECT 1 FROM saved_posts s WHERE s.post_id = p.id AND s.user_id = ?) AS saved_by_user
            FROM posts p JOIN users u ON u.id = p.user_id
            WHERE p.archived_at IS NULL
            ORDER BY p.id DESC
            """,
            (user["id"], user["id"]),
        ).fetchall()

        post_ids = [post["id"] for post in post_rows]
        comments_by_post = {post_id: [] for post_id in post_ids}
        comments_by_id = {}
        if post_ids:
            placeholders = ",".join("?" for _ in post_ids)
            comment_rows = connection.execute(
                f"""SELECT c.id, c.post_id, c.parent_comment_id, c.body, c.created_at,
                           u.display_name, u.username
                    FROM comments c JOIN users u ON u.id = c.user_id
                    WHERE c.post_id IN ({placeholders})
                    ORDER BY c.id ASC""",
                post_ids,
            ).fetchall()
            for comment in comment_rows:
                item = dict(comment)
                item["replies"] = []
                comments_by_id[item["id"]] = item
                parent = comments_by_id.get(item["parent_comment_id"])
                if parent:
                    parent["replies"].append(item)
                else:
                    comments_by_post[item["post_id"]].append(item)

    for expired_story in expired_story_media:
        try:
            delete_uploaded_file(expired_story["media_filename"])
        except Exception:
            app.logger.exception("Could not remove expired story media")

    posts = []
    for post in post_rows:
        item = dict(post)
        item["comments"] = comments_by_post[post["id"]]
        posts.append(item)
    return render_template(
        "home.html",
        user=user,
        posts=posts,
        story_groups=story_groups,
        story_data=story_data,
        story_owner_index=story_owner_index,
        vapid_public_key=vapid_public_key,
        app_settings=app_settings,
        show_login_preloader=show_login_preloader,
    )


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))

    if request.method == "POST":
        if not valid_csrf():
            flash("That form has expired. Please try again.", "error")
            return redirect(url_for("settings_page"))
        data_saver = request.form.get("data_saver") == "on"
        autoplay_videos = request.form.get("autoplay_videos") == "on"
        reduce_motion = request.form.get("reduce_motion") == "on"
        with get_db() as connection:
            connection.execute(
                """INSERT INTO user_settings
                   (user_id, data_saver, autoplay_videos, reduce_motion, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     data_saver = excluded.data_saver,
                     autoplay_videos = excluded.autoplay_videos,
                     reduce_motion = excluded.reduce_motion,
                     updated_at = excluded.updated_at""",
                (
                    user["id"], data_saver, autoplay_videos, reduce_motion,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        flash("Your settings have been saved.", "success")
        return redirect(url_for("settings_page"))

    return render_template(
        "settings.html",
        user=user,
        app_settings=get_user_settings(user["id"]),
    )


@app.route("/profile/<username>")
def profile_page(username):
    viewer = current_user()
    if viewer is None:
        return redirect(url_for("login"))
    app_settings = get_user_settings(viewer["id"])

    with get_db() as connection:
        profile_user = connection.execute(
            """SELECT id, display_name, username, profile_image_filename, bio
               FROM users WHERE lower(username) = lower(?)""",
            (username,),
        ).fetchone()
        if profile_user is None:
            abort(404)

        follower_rows = connection.execute(
            """SELECT u.id, u.display_name, u.username, u.profile_image_filename
               FROM follows f JOIN users u ON u.id = f.follower_id
               WHERE f.followed_id = ? ORDER BY f.created_at DESC""",
            (profile_user["id"],),
        ).fetchall()
        following_rows = connection.execute(
            """SELECT u.id, u.display_name, u.username, u.profile_image_filename
               FROM follows f JOIN users u ON u.id = f.followed_id
               WHERE f.follower_id = ? ORDER BY f.created_at DESC""",
            (profile_user["id"],),
        ).fetchall()
        post_rows = connection.execute(
            """SELECT p.id, p.caption, p.media_filename, p.media_kind, p.created_at,
                      (SELECT COUNT(*) FROM post_likes l WHERE l.post_id = p.id) AS like_count,
                      (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) AS comment_count
               FROM posts p WHERE p.user_id = ? AND p.archived_at IS NULL ORDER BY p.id DESC""",
            (profile_user["id"],),
        ).fetchall()

        is_following = False
        if viewer["id"] != profile_user["id"]:
            is_following = connection.execute(
                "SELECT 1 FROM follows WHERE follower_id = ? AND followed_id = ?",
                (viewer["id"], profile_user["id"]),
            ).fetchone() is not None

    return render_template(
        "profile.html",
        user=viewer,
        profile_user=profile_user,
        posts=post_rows,
        followers=follower_rows,
        following=following_rows,
        follower_count=len(follower_rows),
        following_count=len(following_rows),
        is_own_profile=viewer["id"] == profile_user["id"],
        is_following=is_following,
        app_settings=app_settings,
    )


@app.route("/profile/bio", methods=["POST"])
def update_profile_bio():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    bio = request.form.get("bio", "").strip()
    if len(bio) > 160:
        flash("Keep your bio to 160 characters or fewer.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    with get_db() as connection:
        connection.execute("UPDATE users SET bio = ? WHERE id = ?", (bio, user["id"]))
    flash("Your bio has been updated.", "success")
    return redirect(url_for("profile_page", username=user["username"]))


@app.route("/people")
def people_directory():
    viewer = current_user()
    if viewer is None:
        return redirect(url_for("login"))

    query = request.args.get("q", "").strip().lstrip("@").strip()[:50]
    with get_db() as connection:
        if query:
            members = connection.execute(
                """SELECT u.id, u.display_name, u.username, u.profile_image_filename,
                          (SELECT COUNT(*) FROM follows f WHERE f.followed_id = u.id) AS follower_count,
                          EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = ? AND f.followed_id = u.id) AS is_following
                   FROM users u
                   WHERE u.id != ?
                     AND (instr(lower(u.username), lower(?)) > 0
                          OR instr(lower(u.display_name), lower(?)) > 0)
                   ORDER BY CASE WHEN lower(u.username) = lower(?) THEN 0 ELSE 1 END,
                            u.username COLLATE NOCASE
                   LIMIT 100""",
                (viewer["id"], viewer["id"], query, query, query),
            ).fetchall()
        else:
            members = connection.execute(
                """SELECT u.id, u.display_name, u.username, u.profile_image_filename,
                          (SELECT COUNT(*) FROM follows f WHERE f.followed_id = u.id) AS follower_count,
                          EXISTS(SELECT 1 FROM follows f WHERE f.follower_id = ? AND f.followed_id = u.id) AS is_following
                   FROM users u
                   WHERE u.id != ?
                   ORDER BY u.id DESC
                   LIMIT 100""",
                (viewer["id"], viewer["id"]),
            ).fetchall()

    return render_template("people.html", user=viewer, members=members, query=query)


@app.route("/admin/users")
def admin_users():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not email_is_admin(user["email"]):
        abort(403)

    with get_db() as connection:
        members = connection.execute(
            """SELECT id, display_name, username, email, created_at
               FROM users ORDER BY created_at DESC, id DESC"""
        ).fetchall()

    return render_template("admin_users.html", user=user, members=members)


@app.route("/admin/users/<int:member_id>/delete", methods=["POST"])
def delete_member(member_id):
    admin = current_user()
    if admin is None:
        return redirect(url_for("login"))
    if not email_is_admin(admin["email"]):
        abort(403)
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("admin_users"))
    if member_id == admin["id"]:
        flash("You can't delete the admin account you're using.", "error")
        return redirect(url_for("admin_users"))

    with get_db() as connection:
        member = connection.execute(
            "SELECT id, display_name, username, profile_image_filename FROM users WHERE id = ?",
            (member_id,),
        ).fetchone()
        if member is None:
            flash("That member no longer exists.", "error")
            return redirect(url_for("admin_users"))
        media_rows = connection.execute(
            "SELECT media_filename FROM posts WHERE user_id = ? AND media_filename IS NOT NULL",
            (member_id,),
        ).fetchall()
        media_files = {row["media_filename"] for row in media_rows}
        if member["profile_image_filename"]:
            media_files.add(member["profile_image_filename"])
        connection.execute("DELETE FROM users WHERE id = ?", (member_id,))

    for filename in media_files:
        try:
            delete_uploaded_file(filename)
        except Exception:
            app.logger.exception("Could not remove media for deleted member %s", member_id)

    flash(f"Deleted {member['display_name']} (@{member['username']}) and their app data.", "success")
    return redirect(url_for("admin_users"))


@app.route("/notifications")
def notification_center():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))

    with get_db() as connection:
        notifications = connection.execute(
            """SELECT n.id, n.event_type, n.post_id, n.comment_id, n.created_at, n.read_at,
                      actor.display_name AS actor_name,
                      actor.username AS actor_username,
                      actor.profile_image_filename AS actor_profile_image,
                       p.caption AS post_caption, c.body AS comment_body,
                       c.parent_comment_id AS parent_comment_id
               FROM notifications n
               JOIN users actor ON actor.id = n.actor_id
               LEFT JOIN posts p ON p.id = n.post_id
               LEFT JOIN comments c ON c.id = n.comment_id
               WHERE n.recipient_id = ?
               ORDER BY n.id DESC
               LIMIT 100""",
            (user["id"],),
        ).fetchall()
        unread_ids = [item["id"] for item in notifications if item["read_at"] is None]
        if unread_ids:
            placeholders = ",".join("?" for _ in unread_ids)
            connection.execute(
                f"UPDATE notifications SET read_at = ? WHERE recipient_id = ? AND id IN ({placeholders})",
                [datetime.now(timezone.utc).isoformat(), user["id"], *unread_ids],
            )

    return render_template("notifications.html", user=user, notifications=notifications)


@app.route("/notifications/unread-count")
def notification_count_api():
    user = current_user()
    if user is None:
        return jsonify(error="authentication_required"), 401
    with get_db() as connection:
        row = connection.execute(
            "SELECT COUNT(*) AS total FROM notifications WHERE recipient_id = ? AND read_at IS NULL",
            (user["id"],),
        ).fetchone()
    response = jsonify(count=row["total"])
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/service-worker.js")
def service_worker():
    response = send_from_directory(app.static_folder, "service-worker.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/push/subscribe", methods=["POST"])
def subscribe_push():
    user = current_user()
    if user is None:
        return jsonify(error="authentication_required"), 401
    if not valid_csrf():
        return jsonify(error="invalid_csrf_token"), 400

    data = request.get_json(silent=True) or {}
    subscription = data.get("subscription") or {}
    keys = subscription.get("keys") or {}
    endpoint = str(subscription.get("endpoint") or "").strip()
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    parsed_endpoint = urlparse(endpoint)
    hostname = (parsed_endpoint.hostname or "").casefold()
    allowed_push_host = (
        hostname == "fcm.googleapis.com"
        or hostname.endswith(".push.services.mozilla.com")
        or hostname.endswith(".push.apple.com")
        or hostname.endswith(".notify.windows.com")
    )
    if (
        parsed_endpoint.scheme != "https"
        or not allowed_push_host
        or len(endpoint) > 2048
        or not re.fullmatch(r"[A-Za-z0-9_=-]{20,256}", p256dh)
        or not re.fullmatch(r"[A-Za-z0-9_=-]{8,128}", auth)
    ):
        return jsonify(error="invalid_subscription"), 400

    with get_db() as connection:
        connection.execute(
            """INSERT INTO push_subscriptions (endpoint, user_id, p256dh, auth, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (endpoint) DO UPDATE SET
                 user_id = excluded.user_id,
                 p256dh = excluded.p256dh,
                 auth = excluded.auth,
                 created_at = excluded.created_at""",
            (endpoint, user["id"], p256dh, auth, datetime.now(timezone.utc).isoformat()),
        )
    return jsonify(subscribed=True)


@app.route("/push/unsubscribe", methods=["POST"])
def unsubscribe_push():
    user = current_user()
    if user is None:
        return jsonify(error="authentication_required"), 401
    if not valid_csrf():
        return jsonify(error="invalid_csrf_token"), 400
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "").strip()
    if not endpoint or len(endpoint) > 2048:
        return jsonify(error="invalid_subscription"), 400
    with get_db() as connection:
        connection.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ? AND user_id = ?",
            (endpoint, user["id"]),
        )
    return jsonify(subscribed=False)


@app.route("/guide")
def guide():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    return render_template("guide.html", user=user)


@app.route("/messages")
def messages():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))

    with get_db() as connection:
        conversations = connection.execute(
            """SELECT c.id, c.updated_at,
                      partner.id AS partner_id,
                      partner.display_name AS partner_name,
                      partner.username AS partner_username,
                      partner.profile_image_filename AS partner_profile_image,
                      (SELECT m.body FROM direct_messages m
                       WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_message,
                      (SELECT m.sender_id FROM direct_messages m
                       WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_sender_id,
                      (SELECT m.created_at FROM direct_messages m
                       WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_message_at,
                      (SELECT COUNT(*) FROM direct_messages m
                       WHERE m.conversation_id = c.id AND m.sender_id != ? AND m.read_at IS NULL) AS unread_count
               FROM conversations c
               JOIN users partner
                 ON partner.id = CASE WHEN c.user_one_id = ? THEN c.user_two_id ELSE c.user_one_id END
               WHERE c.user_one_id = ? OR c.user_two_id = ?
               ORDER BY c.updated_at DESC""",
            (user["id"], user["id"], user["id"], user["id"]),
        ).fetchall()
    return render_template("messages.html", user=user, conversations=conversations)


@app.route("/messages/unread-count")
def unread_message_count_api():
    user = current_user()
    if user is None:
        return jsonify(error="authentication_required"), 401
    with get_db() as connection:
        row = connection.execute(
            """SELECT COUNT(*) AS total
               FROM direct_messages m JOIN conversations c ON c.id = m.conversation_id
               WHERE m.sender_id != ? AND m.read_at IS NULL
                 AND (c.user_one_id = ? OR c.user_two_id = ?)""",
            (user["id"], user["id"], user["id"]),
        ).fetchone()
    response = jsonify(count=row["total"])
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/messages/new/<int:user_id>", methods=["POST"])
def start_conversation(user_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("messages"))
    if user_id == user["id"]:
        flash("You can't message yourself.", "error")
        return redirect(url_for("messages"))

    with get_db() as connection:
        target = connection.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if target is None:
            abort(404)
        conversation = get_or_create_conversation(connection, user["id"], user_id)
    return redirect(url_for("conversation_page", conversation_id=conversation["id"]))


@app.route("/messages/<int:conversation_id>")
def conversation_page(conversation_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))

    with get_db() as connection:
        conversation = connection.execute(
            """SELECT c.id, partner.id AS partner_id, partner.display_name AS partner_name,
                      partner.username AS partner_username,
                      partner.profile_image_filename AS partner_profile_image
               FROM conversations c
               JOIN users partner
                 ON partner.id = CASE WHEN c.user_one_id = ? THEN c.user_two_id ELSE c.user_one_id END
               WHERE c.id = ? AND (c.user_one_id = ? OR c.user_two_id = ?)""",
            (user["id"], conversation_id, user["id"], user["id"]),
        ).fetchone()
        if conversation is None:
            abort(404)

        connection.execute(
            """UPDATE direct_messages SET read_at = ?
               WHERE conversation_id = ? AND sender_id != ? AND read_at IS NULL""",
            (datetime.now(timezone.utc).isoformat(), conversation_id, user["id"]),
        )
        message_rows = connection.execute(
            """SELECT m.id, m.sender_id, m.body, m.created_at, m.read_at,
                      sender.display_name AS sender_name, sender.username AS sender_username,
                      sender.profile_image_filename AS sender_profile_image
               FROM direct_messages m JOIN users sender ON sender.id = m.sender_id
               WHERE m.conversation_id = ? ORDER BY m.id ASC""",
            (conversation_id,),
        ).fetchall()
        reaction_rows = connection.execute(
            """SELECT mr.message_id, mr.user_id, mr.emoji
               FROM message_reactions mr
               JOIN direct_messages m ON m.id = mr.message_id
               WHERE m.conversation_id = ?""",
            (conversation_id,),
        ).fetchall()

    reactions_by_message = {}
    for reaction in reaction_rows:
        message_reactions = reactions_by_message.setdefault(reaction["message_id"], {})
        summary = message_reactions.setdefault(
            reaction["emoji"], {"emoji": reaction["emoji"], "count": 0, "mine": False}
        )
        summary["count"] += 1
        summary["mine"] = summary["mine"] or reaction["user_id"] == user["id"]

    rendered_messages = []
    for message in message_rows:
        rendered_message = dict(message)
        summaries = reactions_by_message.get(message["id"], {})
        rendered_message["reactions"] = [
            summaries[emoji] for emoji in MESSAGE_REACTION_EMOJIS if emoji in summaries
        ]
        rendered_messages.append(rendered_message)

    return render_template(
        "conversation.html",
        user=user,
        conversation=conversation,
        messages=rendered_messages,
        reaction_emojis=MESSAGE_REACTION_EMOJIS,
    )


@app.route("/messages/<int:conversation_id>/<int:message_id>/reactions", methods=["POST"])
def toggle_message_reaction(conversation_id, message_id):
    user = current_user()
    if user is None:
        return jsonify(error="authentication_required"), 401
    if not valid_csrf():
        return jsonify(error="invalid_csrf_token"), 400

    payload = request.get_json(silent=True) or {}
    emoji = str(payload.get("emoji") or "")
    if emoji not in MESSAGE_REACTION_EMOJIS:
        return jsonify(error="invalid_reaction"), 400

    with get_db() as connection:
        message = connection.execute(
            """SELECT m.id FROM direct_messages m
               JOIN conversations c ON c.id = m.conversation_id
               WHERE m.id = ? AND c.id = ?
                 AND (c.user_one_id = ? OR c.user_two_id = ?)""",
            (message_id, conversation_id, user["id"], user["id"]),
        ).fetchone()
        if message is None:
            abort(404)

        existing = connection.execute(
            "SELECT emoji FROM message_reactions WHERE message_id = ? AND user_id = ?",
            (message_id, user["id"]),
        ).fetchone()
        if existing is not None and existing["emoji"] == emoji:
            connection.execute(
                "DELETE FROM message_reactions WHERE message_id = ? AND user_id = ?",
                (message_id, user["id"]),
            )
        else:
            connection.execute(
                """INSERT INTO message_reactions (message_id, user_id, emoji, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (message_id, user_id) DO UPDATE SET
                     emoji = excluded.emoji,
                     created_at = excluded.created_at""",
                (message_id, user["id"], emoji, datetime.now(timezone.utc).isoformat()),
            )

        reaction_rows = connection.execute(
            """SELECT emoji, COUNT(*) AS reaction_count,
                      SUM(CASE WHEN user_id = ? THEN 1 ELSE 0 END) AS mine
               FROM message_reactions WHERE message_id = ? GROUP BY emoji""",
            (user["id"], message_id),
        ).fetchall()

    reactions = {
        reaction["emoji"]: {
            "emoji": reaction["emoji"],
            "count": reaction["reaction_count"],
            "mine": bool(reaction["mine"]),
        }
        for reaction in reaction_rows
    }
    return jsonify(
        reactions=[reactions[reaction] for reaction in MESSAGE_REACTION_EMOJIS if reaction in reactions]
    )


@app.route("/messages/<int:conversation_id>", methods=["POST"])
def send_message(conversation_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("messages"))

    body = request.form.get("body", "").strip()
    if not body:
        flash("Write a message before you send it.", "error")
        return redirect(url_for("conversation_page", conversation_id=conversation_id))
    if len(body) > 2000:
        flash("Messages can be up to 2,000 characters.", "error")
        return redirect(url_for("conversation_page", conversation_id=conversation_id))

    with get_db() as connection:
        conversation = connection.execute(
            """SELECT c.id, partner.id AS recipient_id, partner.display_name AS recipient_name
               FROM conversations c
               JOIN users partner
                 ON partner.id = CASE WHEN c.user_one_id = ? THEN c.user_two_id ELSE c.user_one_id END
               WHERE c.id = ? AND (c.user_one_id = ? OR c.user_two_id = ?)""",
            (user["id"], conversation_id, user["id"], user["id"]),
        ).fetchone()
        if conversation is None:
            abort(404)

        now = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "INSERT INTO direct_messages (conversation_id, sender_id, body, created_at) VALUES (?, ?, ?, ?)",
            (conversation_id, user["id"], body, now),
        )
        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )
    send_push_notification(
        conversation["recipient_id"],
        f"New message from {user['display_name']}",
        body[:160],
        url_for("conversation_page", conversation_id=conversation_id),
    )
    return redirect(url_for("conversation_page", conversation_id=conversation_id))


@app.route("/users/<int:user_id>/follow", methods=["POST"])
def toggle_follow(user_id):
    viewer = current_user()
    if viewer is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))

    return_to_people = request.form.get("return_to") == "people"
    search_query = request.form.get("search_query", "").strip()[:50]
    push_notification = None

    with get_db() as connection:
        target = connection.execute(
            "SELECT id, username, display_name FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if target is None:
            abort(404)
        if target["id"] == viewer["id"]:
            flash("You are already in your own circle.", "error")
            if return_to_people:
                return redirect(url_for("people_directory", q=search_query))
            return redirect(url_for("profile_page", username=target["username"]))

        relationship = connection.execute(
            "SELECT 1 FROM follows WHERE follower_id = ? AND followed_id = ?",
            (viewer["id"], target["id"]),
        ).fetchone()
        if relationship:
            connection.execute(
                "DELETE FROM follows WHERE follower_id = ? AND followed_id = ?",
                (viewer["id"], target["id"]),
            )
            flash(f"You unfollowed @{target['username']}.", "success")
        else:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO follows (follower_id, followed_id, created_at) VALUES (?, ?, ?)",
                (viewer["id"], target["id"], datetime.now(timezone.utc).isoformat()),
            )
            if cursor.rowcount:
                create_notification(connection, target["id"], viewer["id"], "follow")
                push_notification = (
                    target["id"],
                    f"{viewer['display_name']} started following you",
                    f"@{viewer['username']} is now following you.",
                    url_for("notification_center"),
                )
            flash(f"You are now following @{target['username']}.", "success")

    if push_notification:
        send_push_notification(*push_notification)
    if return_to_people:
        return redirect(url_for("people_directory", q=search_query))
    return redirect(url_for("profile_page", username=target["username"]))


@app.route("/profile/picture", methods=["POST"])
def update_profile_picture():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    upload = request.files.get("avatar")
    if upload is None or not upload.filename:
        flash("Choose a photo to upload.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    extension = Path(upload.filename).suffix.lower()
    if extension not in IMAGE_EXTENSIONS or detect_media_kind(upload, extension) != "image":
        flash("Choose a JPG, PNG, GIF, or WebP photo.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    upload_size = get_upload_size(upload)
    profile_limit = min(8 * 1024 * 1024, MAX_MEDIA_UPLOAD_BYTES)
    if upload_size > profile_limit:
        flash(f"Profile photos must be {profile_limit // (1024 * 1024)} MB or smaller.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    new_filename = f"{uuid.uuid4().hex}{extension}"
    try:
        save_uploaded_file(upload, new_filename)
    except Exception:
        app.logger.exception("Could not store profile photo")
        flash("Photo storage is unavailable. Please try again later.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    old_filename = user["profile_image_filename"]
    try:
        with get_db() as connection:
            connection.execute(
                "UPDATE users SET profile_image_filename = ? WHERE id = ?",
                (new_filename, user["id"]),
            )
    except Exception:
        try:
            delete_uploaded_file(new_filename)
        except Exception:
            app.logger.exception("Could not remove an unreferenced profile photo")
        raise

    if old_filename:
        try:
            delete_uploaded_file(old_filename)
        except Exception:
            app.logger.exception("Could not remove the previous profile photo")
    flash("Your profile photo has been updated.", "success")
    return redirect(url_for("profile_page", username=user["username"]))


@app.route("/profile/picture/remove", methods=["POST"])
def remove_profile_picture():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("profile_page", username=user["username"]))

    old_filename = user["profile_image_filename"]
    with get_db() as connection:
        connection.execute(
            "UPDATE users SET profile_image_filename = NULL WHERE id = ?", (user["id"],)
        )
    if old_filename:
        try:
            delete_uploaded_file(old_filename)
        except Exception:
            app.logger.exception("Could not remove the profile photo")
    flash("Your profile photo has been removed.", "success")
    return redirect(url_for("profile_page", username=user["username"]))


@app.route("/avatar/<filename>")
def serve_avatar(filename):
    if current_user() is None:
        return redirect(url_for("login"))
    with get_db() as connection:
        avatar = connection.execute(
            "SELECT 1 FROM users WHERE profile_image_filename = ? LIMIT 1", (filename,)
        ).fetchone()
    if avatar is None:
        abort(404)
    return send_optimized_uploaded_file(filename)


@app.route("/posts", methods=["POST"])
def create_post():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))

    caption = request.form.get("caption", "").strip()
    upload = request.files.get("media")
    has_upload = upload is not None and bool(upload.filename)

    if len(caption) > 2200:
        flash("Captions can be up to 2,200 characters.", "error")
        return redirect(url_for("home"))
    if not caption and not has_upload:
        flash("Add a caption, a photo, or a video to share a post.", "error")
        return redirect(url_for("home"))

    media_filename = None
    original_name = None
    media_kind = None
    if has_upload:
        extension = Path(upload.filename).suffix.lower()
        if extension not in ALLOWED_MEDIA_EXTENSIONS:
            flash("Choose a JPG, PNG, GIF, WebP, MP4, or WebM file.", "error")
            return redirect(url_for("home"))
        media_kind = detect_media_kind(upload, extension)
        if media_kind is None:
            flash("That file does not look like a supported photo or video.", "error")
            return redirect(url_for("home"))

        if get_upload_size(upload) > MAX_MEDIA_UPLOAD_BYTES:
            limit_mb = MAX_MEDIA_UPLOAD_BYTES // (1024 * 1024)
            flash(f"Uploads must be {limit_mb} MB or smaller on this host.", "error")
            return redirect(url_for("home"))

        original_name = secure_filename(upload.filename) or f"post{extension}"
        media_filename = f"{uuid.uuid4().hex}{extension}"
        try:
            save_uploaded_file(upload, media_filename)
        except Exception:
            app.logger.exception("Could not store post media")
            flash("Media storage is unavailable. Please try again later.", "error")
            return redirect(url_for("home"))

    try:
        with get_db() as connection:
            connection.execute(
                """INSERT INTO posts
                   (user_id, caption, media_filename, media_original_name, media_kind, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    user["id"], caption, media_filename, original_name, media_kind,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
    except Exception:
        if media_filename is not None:
            try:
                delete_uploaded_file(media_filename)
            except Exception:
                app.logger.exception("Could not remove unreferenced post media")
        raise

    flash("Your post is up. ✨", "success")
    return redirect(url_for("home"))


@app.route("/posts/<int:post_id>/edit", methods=["POST"])
def edit_post(post_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))

    caption = request.form.get("caption", "").strip()
    if len(caption) > 2200:
        flash("Captions can be up to 2,200 characters.", "error")
        return redirect(url_for("home"))
    with get_db() as connection:
        post = connection.execute(
            "SELECT id, user_id, media_kind FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if post is None:
            abort(404)
        if post["user_id"] != user["id"]:
            abort(403)
        if not caption and not post["media_kind"]:
            flash("A text post needs a caption.", "error")
            return redirect(url_for("home"))
        connection.execute("UPDATE posts SET caption = ? WHERE id = ?", (caption, post_id))
    flash("Your post was updated.", "success")
    return redirect(f"{url_for('home')}#post-{post_id}")


@app.route("/posts/<int:post_id>/archive", methods=["POST"])
def archive_post(post_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))
    with get_db() as connection:
        post = connection.execute("SELECT user_id FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None:
            abort(404)
        if post["user_id"] != user["id"]:
            abort(403)
        connection.execute(
            "UPDATE posts SET archived_at = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), post_id),
        )
    flash("Your post was moved to Archive.", "success")
    return redirect(url_for("home"))


@app.route("/posts/<int:post_id>/unarchive", methods=["POST"])
def unarchive_post(post_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("archive_page"))
    with get_db() as connection:
        post = connection.execute("SELECT user_id FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None:
            abort(404)
        if post["user_id"] != user["id"]:
            abort(403)
        connection.execute("UPDATE posts SET archived_at = NULL WHERE id = ?", (post_id,))
    flash("Your post is back in your feed.", "success")
    return redirect(url_for("archive_page"))


@app.route("/posts/<int:post_id>/delete", methods=["POST"])
def delete_post(post_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))
    return_to_archive = request.form.get("return_to") == "archive"
    with get_db() as connection:
        post = connection.execute(
            "SELECT user_id, media_filename FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if post is None:
            abort(404)
        if post["user_id"] != user["id"]:
            abort(403)
        connection.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    if post["media_filename"]:
        try:
            delete_uploaded_file(post["media_filename"])
        except Exception:
            app.logger.exception("Could not remove media for deleted post %s", post_id)
    flash("Your post was deleted.", "success")
    return redirect(url_for("archive_page" if return_to_archive else "home"))


@app.route("/posts/<int:post_id>/save", methods=["POST"])
def toggle_saved_post(post_id):
    wants_json = request.accept_mimetypes.best == "application/json" or request.is_json
    user = current_user()
    if user is None:
        return jsonify(error="authentication_required"), 401
    if not valid_csrf():
        return jsonify(error="invalid_csrf_token"), 400
    with get_db() as connection:
        post = connection.execute(
            "SELECT id, archived_at FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
        if post is None or post["archived_at"] is not None:
            abort(404)
        saved = connection.execute(
            "SELECT 1 FROM saved_posts WHERE post_id = ? AND user_id = ?",
            (post_id, user["id"]),
        ).fetchone()
        if saved:
            connection.execute(
                "DELETE FROM saved_posts WHERE post_id = ? AND user_id = ?",
                (post_id, user["id"]),
            )
            is_saved = False
        else:
            connection.execute(
                "INSERT INTO saved_posts (post_id, user_id, created_at) VALUES (?, ?, ?)",
                (post_id, user["id"], datetime.now(timezone.utc).isoformat()),
            )
            is_saved = True
    if wants_json:
        return jsonify(saved=is_saved)
    flash("Post removed from Saved." if not is_saved else "Post saved.", "success")
    return redirect(url_for("saved_posts_page"))


@app.route("/saved")
def saved_posts_page():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    app_settings = get_user_settings(user["id"])
    with get_db() as connection:
        posts = connection.execute(
            """SELECT p.id, p.user_id, p.caption, p.media_filename, p.media_kind, p.created_at,
                      u.display_name, u.username, u.profile_image_filename,
                      (SELECT COUNT(*) FROM post_likes l WHERE l.post_id = p.id) AS like_count,
                      (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) AS comment_count
               FROM saved_posts s JOIN posts p ON p.id = s.post_id
               JOIN users u ON u.id = p.user_id
               WHERE s.user_id = ? AND p.archived_at IS NULL
               ORDER BY s.created_at DESC""",
            (user["id"],),
        ).fetchall()
    return render_template(
        "collections.html", user=user, posts=posts, collection="saved", app_settings=app_settings
    )


@app.route("/archive")
def archive_page():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    app_settings = get_user_settings(user["id"])
    with get_db() as connection:
        posts = connection.execute(
            """SELECT p.id, p.user_id, p.caption, p.media_filename, p.media_kind, p.created_at,
                      u.display_name, u.username, u.profile_image_filename,
                      (SELECT COUNT(*) FROM post_likes l WHERE l.post_id = p.id) AS like_count,
                      (SELECT COUNT(*) FROM comments c WHERE c.post_id = p.id) AS comment_count
               FROM posts p JOIN users u ON u.id = p.user_id
               WHERE p.user_id = ? AND p.archived_at IS NOT NULL
               ORDER BY p.archived_at DESC""",
            (user["id"],),
        ).fetchall()
    return render_template(
        "collections.html", user=user, posts=posts, collection="archive", app_settings=app_settings
    )


@app.route("/stories", methods=["POST"])
def create_story():
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))

    upload = request.files.get("media")
    if upload is None or not upload.filename:
        flash("Choose a photo or video for your story.", "error")
        return redirect(url_for("home"))

    extension = Path(upload.filename).suffix.lower()
    if extension not in ALLOWED_MEDIA_EXTENSIONS:
        flash("Choose a JPG, PNG, GIF, WebP, MP4, or WebM file.", "error")
        return redirect(url_for("home"))
    media_kind = detect_media_kind(upload, extension)
    if media_kind is None:
        flash("That file does not look like a supported photo or video.", "error")
        return redirect(url_for("home"))
    if get_upload_size(upload) > MAX_MEDIA_UPLOAD_BYTES:
        limit_mb = MAX_MEDIA_UPLOAD_BYTES // (1024 * 1024)
        flash(f"Uploads must be {limit_mb} MB or smaller on this host.", "error")
        return redirect(url_for("home"))

    caption = request.form.get("caption", "").strip()
    if len(caption) > 220:
        flash("Story captions can be up to 220 characters.", "error")
        return redirect(url_for("home"))

    media_filename = f"{uuid.uuid4().hex}{extension}"
    try:
        save_uploaded_file(upload, media_filename)
        with get_db() as connection:
            connection.execute(
                """INSERT INTO stories (user_id, media_filename, media_kind, caption, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    user["id"], media_filename, media_kind, caption,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
    except Exception:
        try:
            delete_uploaded_file(media_filename)
        except Exception:
            app.logger.exception("Could not remove unreferenced story media")
        app.logger.exception("Could not save story")
        flash("Your story could not be saved. Please try again.", "error")
        return redirect(url_for("home"))

    flash("Your story is live for 24 hours.", "success")
    return redirect(url_for("home"))


@app.route("/stories/<int:story_id>/view", methods=["POST"])
def record_story_view(story_id):
    viewer = current_user()
    if viewer is None:
        return jsonify(error="authentication_required"), 401
    if not valid_csrf():
        return jsonify(error="invalid_csrf_token"), 400

    story_cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    with get_db() as connection:
        story = connection.execute(
            "SELECT id, user_id FROM stories WHERE id = ? AND created_at >= ?",
            (story_id, story_cutoff),
        ).fetchone()
        if story is None:
            abort(404)

        if story["user_id"] != viewer["id"]:
            connection.execute(
                """INSERT OR IGNORE INTO story_views (story_id, viewer_id, viewed_at)
                   VALUES (?, ?, ?)""",
                (story_id, viewer["id"], datetime.now(timezone.utc).isoformat()),
            )
            return jsonify(recorded=True)

        view_count = connection.execute(
            "SELECT COUNT(*) AS total FROM story_views WHERE story_id = ? AND viewer_id != ?",
            (story_id, story["user_id"]),
        ).fetchone()["total"]
        viewer_rows = connection.execute(
            """SELECT u.id, u.display_name, u.username, u.profile_image_filename, sv.viewed_at
               FROM story_views sv JOIN users u ON u.id = sv.viewer_id
               WHERE sv.story_id = ? AND sv.viewer_id != ?
               ORDER BY sv.viewed_at DESC""",
            (story_id, story["user_id"]),
        ).fetchall()

    viewers = [
        {
            "id": row["id"],
            "display_name": row["display_name"],
            "username": row["username"],
            "avatar_url": (
                url_for("serve_avatar", filename=row["profile_image_filename"])
                if row["profile_image_filename"]
                else None
            ),
            "viewed_at": row["viewed_at"],
        }
        for row in viewer_rows
    ]
    return jsonify(view_count=view_count, viewers=viewers)


@app.route("/posts/<int:post_id>/like", methods=["POST"])
def toggle_like(post_id):
    wants_json = request.accept_mimetypes.best == "application/json"
    user = current_user()
    if user is None:
        if wants_json:
            return jsonify(error="authentication_required"), 401
        return redirect(url_for("login"))
    if not valid_csrf():
        if wants_json:
            return jsonify(error="invalid_csrf_token"), 400
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))

    push_notification = None
    with get_db() as connection:
        post = connection.execute("SELECT id, user_id FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None:
            abort(404)
        like = connection.execute(
            "SELECT 1 FROM post_likes WHERE post_id = ? AND user_id = ?",
            (post_id, user["id"]),
        ).fetchone()
        if like:
            connection.execute(
                "DELETE FROM post_likes WHERE post_id = ? AND user_id = ?",
                (post_id, user["id"]),
            )
            connection.execute(
                """DELETE FROM notifications
                   WHERE recipient_id = ? AND actor_id = ? AND event_type = 'like' AND post_id = ?""",
                (post["user_id"], user["id"], post_id),
            )
        else:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO post_likes (post_id, user_id, created_at) VALUES (?, ?, ?)",
                (post_id, user["id"], datetime.now(timezone.utc).isoformat()),
            )
            if cursor.rowcount:
                create_notification(connection, post["user_id"], user["id"], "like", post_id=post_id)
                if post["user_id"] != user["id"]:
                    push_notification = (
                        post["user_id"],
                        f"{user['display_name']} liked your post",
                        "Tap to see the post.",
                        f"{url_for('home')}#post-{post_id}",
                    )
        liked_by_user = connection.execute(
            "SELECT 1 FROM post_likes WHERE post_id = ? AND user_id = ?",
            (post_id, user["id"]),
        ).fetchone() is not None
        like_count = connection.execute(
            "SELECT COUNT(*) AS total FROM post_likes WHERE post_id = ?",
            (post_id,),
        ).fetchone()["total"]
    if push_notification:
        send_push_notification(*push_notification)
    if wants_json:
        return jsonify(liked=liked_by_user, like_count=like_count)
    return redirect(url_for("home"))


@app.route("/posts/<int:post_id>/comments", methods=["POST"])
def add_comment(post_id):
    user = current_user()
    if user is None:
        return redirect(url_for("login"))
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))

    body = request.form.get("body", "").strip()
    raw_parent_comment_id = request.form.get("parent_comment_id", "").strip()
    parent_comment_id = None
    if raw_parent_comment_id:
        try:
            parent_comment_id = int(raw_parent_comment_id)
        except ValueError:
            abort(400)
    if not body:
        flash("Write a comment before you share it.", "error")
        return redirect(url_for("home"))
    if len(body) > 1000:
        flash("Comments can be up to 1,000 characters.", "error")
        return redirect(url_for("home"))

    push_notification = None
    with get_db() as connection:
        post = connection.execute("SELECT id, user_id FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None:
            abort(404)
        parent_comment = None
        if parent_comment_id is not None:
            parent_comment = connection.execute(
                """SELECT id, user_id FROM comments
                   WHERE id = ? AND post_id = ? AND parent_comment_id IS NULL""",
                (parent_comment_id, post_id),
            ).fetchone()
            if parent_comment is None:
                abort(404)
        comment_id = insert_id(
            connection,
            """INSERT INTO comments (post_id, user_id, parent_comment_id, body, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (post_id, user["id"], parent_comment_id, body, datetime.now(timezone.utc).isoformat()),
        )
        notification_recipients = {post["user_id"]}
        if parent_comment:
            notification_recipients.add(parent_comment["user_id"])
        for recipient_id in notification_recipients:
            create_notification(
                connection,
                recipient_id,
                user["id"],
                "comment",
                post_id=post_id,
                comment_id=comment_id,
            )
        push_recipient_id = parent_comment["user_id"] if parent_comment else post["user_id"]
        push_action = "replied to your comment" if parent_comment else "commented on your post"
        if push_recipient_id == user["id"] and parent_comment:
            push_recipient_id = post["user_id"]
            push_action = "commented on your post"
        if push_recipient_id != user["id"]:
            push_notification = (
                push_recipient_id,
                f"{user['display_name']} {push_action}",
                body[:160],
                f"{url_for('home')}#comments-{post_id}",
            )
    if push_notification:
        send_push_notification(*push_notification)
    return redirect(f"{url_for('home')}#comments-{post_id}")


def send_post_media(filename, as_attachment, optimized=False):
    if current_user() is None:
        return redirect(url_for("login"))
    with get_db() as connection:
        media = connection.execute(
            "SELECT media_filename, media_original_name, media_kind FROM posts WHERE media_filename = ? LIMIT 1",
            (filename,),
        ).fetchone()
        if media is None:
            media = connection.execute(
                """SELECT media_filename, media_filename AS media_original_name, media_kind
                   FROM stories WHERE media_filename = ? AND created_at >= ? LIMIT 1""",
                (filename, (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()),
            ).fetchone()
    if media is None:
        abort(404)

    if optimized and media["media_kind"] == "image" and not as_attachment:
        return send_optimized_uploaded_file(media["media_filename"])
    return send_uploaded_file(media["media_filename"], as_attachment=as_attachment, download_name=media["media_original_name"] or media["media_filename"])


@app.route("/media/<filename>")
def view_media(filename):
    return send_post_media(filename, as_attachment=False, optimized=request.args.get("optimized") == "1")


@app.route("/download/<filename>")
def download_media(filename):
    return send_post_media(filename, as_attachment=True)


@app.route("/logout", methods=["POST"])
def logout():
    if not valid_csrf():
        flash("That form has expired. Please try again.", "error")
        return redirect(url_for("home"))
    session.clear()
    flash("You're signed out. See you again soon.", "success")
    return redirect(url_for("login"))


@app.errorhandler(413)
def upload_too_large(_error):
    flash(
        f"That file is too large. Uploads must be under {MAX_MEDIA_UPLOAD_BYTES // (1024 * 1024)} MB.",
        "error",
    )
    return redirect(url_for("home"))


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"})
