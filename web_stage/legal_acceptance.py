"""Versioned legal acknowledgments for a separately approved CLOSED WEB beta.

Disabled by default, including all preview/OIDC flows. No draft legal text or
operator details here. Explicit staging-only schema migration + feature flag
are required; enabling cannot silently create/alter a running database.
"""
from __future__ import annotations

import re
import time

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from web_stage.store import connect

REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PENDING = "web_legal_pending"
ACCEPTED = "web_legal_acceptances"

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS web_legal_pending (
        challenge TEXT PRIMARY KEY, browser TEXT NOT NULL UNIQUE,
        terms_revision TEXT NOT NULL, privacy_revision TEXT NOT NULL,
        terms_accepted_at INTEGER NOT NULL, privacy_read_at INTEGER NOT NULL,
        expires INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS web_legal_acceptances (
        uid INTEGER NOT NULL, telegram_id INTEGER NOT NULL,
        document TEXT NOT NULL CHECK(document IN ('terms_accepted','privacy_read')),
        revision TEXT NOT NULL, acknowledged_at INTEGER NOT NULL,
        bound_at INTEGER NOT NULL, challenge TEXT NOT NULL,
        PRIMARY KEY(uid,document,revision)
    )""",
)
_COLUMNS = {
    PENDING: {
        "challenge", "browser", "terms_revision", "privacy_revision",
        "terms_accepted_at", "privacy_read_at", "expires",
    },
    ACCEPTED: {
        "uid", "telegram_id", "document", "revision",
        "acknowledged_at", "bound_at", "challenge",
    },
}


class EmptyStart(BaseModel):
    # Legacy clients POST {} (and older ones omit the body entirely).
    # No extra fields are accepted by the empty compatibility shape.
    model_config = ConfigDict(extra="forbid", strict=True)


class StartAcknowledgment(BaseModel):
    # This optional body is only legal evidence when enabled; no client
    # supplied timestamps, Telegram IDs, consent, or challenge fields.
    model_config = ConfigDict(extra="forbid", strict=True)
    terms_accepted: bool
    privacy_read: bool
    terms_revision: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    privacy_revision: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_configuration(enabled, terms, privacy, auth_mode):
    if type(enabled) is not bool:
        raise RuntimeError("staging legal flag must be explicit boolean")
    for revision in (terms, privacy):
        if not isinstance(revision, str) or (revision and not REVISION.fullmatch(revision)):
            raise RuntimeError("invalid staging legal revision")
    if enabled and (auth_mode != "bot" or not terms or not privacy):
        raise RuntimeError("legal acknowledgments require approved revisions and bot-only auth")


def public_config(config=None):
    if config is not None and config.legal_enabled:
        return {"enabled": True, "terms_revision": config.terms_revision,
                "privacy_revision": config.privacy_revision}
    # Never advertise draft revision strings while disabled.
    return {"enabled": False, "terms_revision": None, "privacy_revision": None}


def _verify_schema(db):
    for table, expected in _COLUMNS.items():
        rows = db.execute("PRAGMA table_info(" + table + ")").fetchall()
        if {r["name"] for r in rows} != expected:
            raise RuntimeError("explicit verified staging legal schema migration required")


def migrate(config):
    """Separate operator-only, additive migration. Never called by startup."""
    from web_stage.staging import StagingConfig

    if not isinstance(config, StagingConfig) or not config.legal_enabled:
        raise RuntimeError("explicit staging legal activation configuration required")
    path = config.verify_files()
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        for statement in _SCHEMA:
            db.execute(statement)
        _verify_schema(db)


def require_schema(path, config):
    if config.legal_enabled:
        with connect(path) as db:
            _verify_schema(db)


def validate_start(config, body):
    if not config.legal_enabled:
        # A stale form must not appear accepted when its feature is disabled.
        if isinstance(body, StartAcknowledgment):
            raise HTTPException(409, "legal_acceptance_disabled")
        return
    if (not isinstance(body, StartAcknowledgment) or body.terms_accepted is not True or body.privacy_read is not True
            or body.terms_revision != config.terms_revision
            or body.privacy_revision != config.privacy_revision):
        raise HTTPException(428, "legal_acceptance_required")


def cleanup_pending(db, now):
    # The pending table is bounded by the existing challenge limit. A revoked,
    # superseded, or expired browser flow is never retained as accepted evidence.
    db.execute("""DELETE FROM web_legal_pending WHERE expires<=? OR NOT EXISTS(
        SELECT 1 FROM web_bot_login c WHERE c.challenge=web_legal_pending.challenge
        AND c.browser=web_legal_pending.browser AND c.expires=web_legal_pending.expires)""", (now,))


def add_pending(db, config, challenge, browser, now, expires):
    if not config.legal_enabled:
        return
    db.execute("""INSERT INTO web_legal_pending(
        challenge,browser,terms_revision,privacy_revision,terms_accepted_at,privacy_read_at,expires
        ) VALUES(?,?,?,?,?,?,?)""",
        (challenge, browser, config.terms_revision, config.privacy_revision, now, now, expires))


def pending(db, config, challenge, now, browser=None):
    if not config.legal_enabled:
        return None
    row = db.execute("""SELECT p.* FROM web_legal_pending p JOIN web_bot_login c
        ON c.challenge=p.challenge AND c.browser=p.browser AND c.expires=p.expires
        WHERE p.challenge=? AND p.expires>? AND p.terms_revision=? AND p.privacy_revision=?
        AND (? IS NULL OR p.browser=?)""",
        (challenge, now, config.terms_revision, config.privacy_revision, browser, browser)).fetchone()
    return row


def require_pending(db, config, challenge, now, browser):
    row = pending(db, config, challenge, now, browser)
    if config.legal_enabled and row is None:
        raise HTTPException(428, "legal_acceptance_required")
    return row


def record_consumed(db, config, row, telegram_id):
    """Called ONLY in the transaction consuming verified bot proof + issuing session."""
    if not config.legal_enabled:
        return
    if row is None:
        raise HTTPException(428, "legal_acceptance_required")
    account = db.execute("SELECT id FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
    if account is None:
        raise HTTPException(403, "access_denied")
    uid = account["id"]
    now = int(time.time())
    for document, revision, accepted_at in (
        ("terms_accepted", row["terms_revision"], row["terms_accepted_at"]),
        ("privacy_read", row["privacy_revision"], row["privacy_read_at"]),
    ):
        # The first affirmative acknowledgment of each exact document version
        # is durable. Repeated login still requires both boxes but doesn't
        # manufacture a new first timestamp or accumulate repeated records.
        prior = db.execute("""SELECT telegram_id FROM web_legal_acceptances
            WHERE uid=? AND document=? AND revision=?""", (uid, document, revision)).fetchone()
        if prior is not None and prior["telegram_id"] != telegram_id:
            raise HTTPException(409, "legal_identity_conflict")
        db.execute("""INSERT INTO web_legal_acceptances
            (uid,telegram_id,document,revision,acknowledged_at,bound_at,challenge)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(uid,document,revision) DO NOTHING""",
            (uid, telegram_id, document, revision, accepted_at, now, row["challenge"]))
    db.execute("DELETE FROM web_legal_pending WHERE challenge=? AND browser=?",
               (row["challenge"], row["browser"]))
