"""One-off Telegram Stars contributions. No subscription or Premium benefits."""
import hashlib
import hmac
import secrets

from backend import database as db
from backend.config import TELEGRAM_BOT_TOKEN

PREFIX = "tide1:"
MAX_AMOUNT = 2**31 - 1


def _sign(body):
    return hmac.new(TELEGRAM_BOT_TOKEN.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]


def invoice(user_id, amount):
    body = f"{PREFIX}{user_id}:{amount}:{secrets.token_hex(8)}"
    return f"{body}:{_sign(body)}"


def valid(payment, user_id):
    payload = payment.invoice_payload
    body, _, signature = payload.rpartition(":")
    amount = payment.total_amount
    return (payment.currency == "XTR" and 1 <= amount <= MAX_AMOUNT
            and body.startswith(f"{PREFIX}{user_id}:{amount}:")
            and signature.isascii() and hmac.compare_digest(signature, _sign(body)))


async def receipt(payment, user_id):
    async with db.get_db() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS tide_support_receipts (
                charge_id TEXT PRIMARY KEY, telegram_id INTEGER NOT NULL,
                stars INTEGER NOT NULL CHECK(stars>0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor = await conn.execute("""
            INSERT INTO tide_support_receipts(charge_id,telegram_id,stars)
            VALUES (?,?,?) ON CONFLICT(charge_id) DO NOTHING
        """, (payment.telegram_payment_charge_id, user_id, payment.total_amount))
        await conn.commit()
        return cursor.rowcount == 1

