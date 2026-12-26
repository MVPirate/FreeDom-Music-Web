"""Explicit code comparison + Telegram private bot confirmation for staging.

No polling of Telegram, no client-chosen identity, and no short-code endpoint.
A verified webhook can confirm a live request, but only its browser can consume
it. Telegram is never called except in response to a valid explicit interaction.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from web_stage.login import PREFIX, digest, random
from web_stage.store import connect
from web_stage import legal_acceptance as legal

BOT_PREFIX = PREFIX + "/bot"
WEBHOOK = BOT_PREFIX + "/webhook"
TTL = 300
OPAQUE = re.compile(r"[A-Za-z0-9_-]{32}")
BROWSER = re.compile(r"[A-Za-z0-9_-]{43}")
CALLBACK = "fd:"
MAX_UPDATE_BYTES = 32768


def valid_webhook(request, secret):
    values=request.headers.getlist("x-telegram-bot-api-secret-token")
    return (request.method=="POST" and request.url.path==WEBHOOK and
            not request.url.query and request.headers.get("origin") is None
            and len(values)==1 and values[0].isascii() and
            secrets.compare_digest(values[0],secret))


class Poll(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")


class BotClient:
    """Only these fixed methods may be called; no provider payload logging."""
    def __init__(self, token):
        self._token=token
        # The Bot API includes the secret in the HTTPS URL. Suppress library
        # request logging for this isolated process, including debug logging.
        for logger in ("httpx","httpcore"):
            logging.getLogger(logger).setLevel(logging.CRITICAL+1)

    def call(self, method, data):
        if method not in ("sendMessage","answerCallbackQuery"):
            raise ValueError("unsupported bot method")
        try:
            with httpx.Client(timeout=6,trust_env=False,follow_redirects=False) as client:
                response=client.post("https://api.telegram.org/bot"+self._token+"/"+method,json=data)
                if not response.is_success or len(response.content)>131072 or response.json().get("ok") is not True:
                    return False
                return True
        except (httpx.HTTPError,ValueError,TypeError,AttributeError):
            return False

    def prompt(self, tid, code, challenge, origin):
        return self.call("sendMessage",{
            "chat_id":tid,
            "text":"Вход в FreeDom Music\n"+origin+"\n\nКод сравнения: "+code+
                "\n\nНажмите «Подтвердить вход» только если вы сами начали вход и этот код совпадает с кодом в вашем браузере. Если вы не начинали вход, не нажимайте. Никому не пересылайте запрос. Код не нужно вводить в чат. Запрос действует пять минут.",
            "link_preview_options":{"is_disabled":True},
            "reply_markup":{"inline_keyboard":[[{"text":"Подтвердить вход","callback_data":CALLBACK+challenge}]]},
        })

    def answer(self, callback_id, text):
        return self.call("answerCallbackQuery",{"callback_query_id":callback_id,"text":text})

    def confirmation(self,tid):
        return self.call("sendMessage",{"chat_id":tid,
            "text":"Вход подтверждён. Можно вернуться в браузер FreeDom Music."})


def _private_sender(update, config, *, callback=False):
    if not isinstance(update,dict):
        return None
    sender=update.get("from")
    msg=update.get("message") if callback else update
    if not isinstance(sender,dict) or not isinstance(msg,dict):
        return None
    chat=msg.get("chat")
    if not isinstance(chat,dict):
        return None
    tid=sender.get("id")
    if (type(tid) is not int or tid not in config.allowed_ids or sender.get("is_bot") is not False
            or chat.get("type")!="private" or type(chat.get("id")) is not int or chat["id"]!=tid):
        return None
    if callback:
        # A callback must come from the dedicated bot's own private message.
        bot=msg.get("from")
        bot_id=int(config.bot_token.split(":",1)[0])
        if not isinstance(bot,dict) or bot.get("is_bot") is not True or type(bot.get("id")) is not int or bot["id"]!=bot_id:
            return None
    return sender


def _display_name(sender):
    value=sender.get("first_name") or sender.get("username") or ""
    return "".join(c for c in value if c.isprintable()).strip()[:100] if isinstance(value,str) else ""


def _admitted(db, tid, config):
    if tid not in config.allowed_ids:
        return False
    row=db.execute("""SELECT a.blocked,b.admitted_at FROM users u
                     LEFT JOIN web_access a ON a.uid=u.id
                     LEFT JOIN beta_admission b ON b.telegram_id=u.telegram_id
                     WHERE u.telegram_id=?""",(tid,)).fetchone()
    return row is None or (row["blocked"]==0 and row["admitted_at"] is not None)


def install(app,path,config,session_cookie,opts,issue_session,counters):
    config.verify_files()
    legal.require_schema(path,config)
    with connect(path) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS web_bot_login(
                challenge TEXT PRIMARY KEY, browser TEXT NOT NULL UNIQUE,
                code TEXT NOT NULL, expires INTEGER NOT NULL,
                telegram_id INTEGER, prompted INTEGER NOT NULL DEFAULT 0,
                confirmed INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS web_bot_login_expiry ON web_bot_login(expires);
        """)
    cookie=session_cookie+"_bot"
    client=BotClient(config.bot_token)

    @app.post(BOT_PREFIX+"/start")
    def start(request:Request,body:legal.StartAcknowledgment|legal.EmptyStart|None=None):
        # Legal mode applies only to newly requested challenges, not active sessions.
        legal.validate_start(config,body)
        # Exact Origin/Host are additionally required by the app middleware.
        now=int(time.time())
        opaque=secrets.token_urlsafe(24)
        browser=random()
        code=f"{secrets.randbelow(1000000):06d}"
        prior=request.cookies.get(cookie,"")
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM web_bot_login WHERE expires<=?",(now,))
            if BROWSER.fullmatch(prior):
                db.execute("DELETE FROM web_bot_login WHERE browser=?",(digest(prior),))
            if config.legal_enabled:
                legal.cleanup_pending(db,now)
            if db.execute("SELECT count(*) FROM web_bot_login").fetchone()[0]>=1000:
                raise HTTPException(429,"too_many_requests")
            db.execute("INSERT INTO web_bot_login(challenge,browser,code,expires) VALUES(?,?,?,?)",
                       (digest(opaque),digest(browser),code,now+TTL))
            legal.add_pending(db,config,digest(opaque),digest(browser),now,now+TTL)
        response=JSONResponse({"challenge":opaque,"code":code,
                               "telegram_url":"https://t.me/"+config.bot_username+"?start="+opaque,
                               "expires_in":TTL})
        response.set_cookie(cookie,browser,max_age=TTL,**opts)
        return response

    @app.post(BOT_PREFIX+"/poll")
    def poll(request:Request,body:Poll):
        browser=request.cookies.get(cookie,"")
        if not BROWSER.fullmatch(browser):
            raise HTTPException(410,"challenge_expired")
        pair=(digest(body.challenge),digest(browser),int(time.time()))
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("""SELECT confirmed,telegram_id FROM web_bot_login
                              WHERE challenge=? AND browser=? AND expires>?""",pair).fetchone()
            if row is None:
                raise HTTPException(410,"challenge_expired")
            acknowledgment=legal.require_pending(db,config,pair[0],pair[2],pair[1])
            if not row["confirmed"]:
                return {"status":"pending"}
            # Consume and create the normal server session in the same DB
            # transaction, after rechecking the live allowlist/account policy.
            consumed=db.execute("""DELETE FROM web_bot_login WHERE challenge=? AND browser=?
                                  AND expires>? AND confirmed=1 RETURNING telegram_id,name""",pair).fetchone()
            if consumed is None:
                raise HTTPException(410,"challenge_expired")
            raw,ttl=issue_session(db,request,consumed["telegram_id"],name=consumed["name"])
            legal.record_consumed(db,config,acknowledgment,consumed["telegram_id"])
        return approved_response(raw,ttl)

    def approved_response(raw,ttl):
        response=JSONResponse({"status":"approved"})
        response.delete_cookie(cookie,**opts)
        response.set_cookie(session_cookie,raw,max_age=ttl,**opts)
        return response

    @app.post(BOT_PREFIX+"/resume")
    def resume(request:Request):
        # The opaque 256-bit HttpOnly browser cookie is unique to this
        # browser's challenge. Reloading the page must not require recovering
        # the raw deeplink challenge from storage or from another user.
        browser=request.cookies.get(cookie,"")
        if not BROWSER.fullmatch(browser):
            raise HTTPException(410,"challenge_expired")
        pair=(digest(browser),int(time.time()))
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            # A different tab may already have completed login. Never rotate
            # or replace an existing valid authenticated account on resume.
            existing=request.cookies.get(session_cookie,"")
            if existing:
                session=db.execute("""SELECT u.telegram_id FROM web_sessions s
                    JOIN users u ON u.id=s.uid WHERE s.hash=? AND s.expires>?""",
                    (digest(existing),pair[1])).fetchone()
                if session is not None and _admitted(db,session["telegram_id"],config):
                    return {"status":"authenticated"}
            row=db.execute("""SELECT challenge,confirmed FROM web_bot_login
                              WHERE browser=? AND expires>?""",pair).fetchone()
            if row is None:
                raise HTTPException(410,"challenge_expired")
            acknowledgment=legal.require_pending(db,config,row["challenge"],pair[1],pair[0])
            if not row["confirmed"]:
                return {"status":"pending"}
            consumed=db.execute("""DELETE FROM web_bot_login WHERE browser=?
                                  AND expires>? AND confirmed=1 RETURNING telegram_id,name""",pair).fetchone()
            if consumed is None:
                raise HTTPException(410,"challenge_expired")
            raw,ttl=issue_session(db,request,consumed["telegram_id"],name=consumed["name"])
            legal.record_consumed(db,config,acknowledgment,consumed["telegram_id"])
        return approved_response(raw,ttl)

    @app.post(WEBHOOK)
    async def webhook(request:Request):
        # Verify the exact dedicated webhook credential *before* reading its body.
        if not valid_webhook(request,config.webhook_secret):
            raise HTTPException(403,"access_denied")
        length=request.headers.get("content-length")
        if length is not None and (not length.isascii() or not length.isdecimal() or len(length)>8 or int(length)>MAX_UPDATE_BYTES):
            raise HTTPException(413,"update_too_large")
        buf=bytearray()
        async for part in request.stream():
            if len(buf)+len(part)>MAX_UPDATE_BYTES:
                raise HTTPException(413,"update_too_large")
            buf.extend(part)
        try:
            data=json.loads(buf)
        except (ValueError,UnicodeDecodeError):
            raise HTTPException(400,"invalid_update") from None
        if not isinstance(data,dict) or type(data.get("update_id")) is not int:
            return {"ok":True}

        # Bot API blocking requests are dispatched off the event loop.
        from starlette.concurrency import run_in_threadpool
        msg=data.get("message")
        if isinstance(msg,dict) and "callback_query" not in data:
            sender=_private_sender(msg,config)
            text=msg.get("text")
            if sender is None or not isinstance(text,str):
                return {"ok":True}
            match=re.fullmatch(r"/start ([A-Za-z0-9_-]{32})",text)
            if not match:
                return {"ok":True}
            opaque=match[1]
            tid=sender["id"]
            code=None
            with connect(path) as db:
                db.execute("BEGIN IMMEDIATE")
                if (_admitted(db,tid,config) and (not config.legal_enabled
                        or legal.pending(db,config,digest(opaque),int(time.time())) is not None)):
                    row=db.execute("""UPDATE web_bot_login SET telegram_id=?,prompted=1
                                      WHERE challenge=? AND expires>? AND confirmed=0 AND prompted=0
                                      AND (telegram_id IS NULL OR telegram_id=?) RETURNING code""",
                                   (tid,digest(opaque),int(time.time()),tid)).fetchone()
                    if row is not None:
                        code=row["code"]
            if code is not None:
                if not await run_in_threadpool(client.prompt,tid,code,opaque,config.origin):
                    # Retry-safe: do not leave a request waiting for a prompt
                    # that Telegram did not receive. No different user can claim it.
                    with connect(path) as db:
                        db.execute("UPDATE web_bot_login SET prompted=0 WHERE challenge=? AND telegram_id=? AND confirmed=0",
                                   (digest(opaque),tid))
                    counters["auth.bot_prompt_errors"]+=1
                    raise HTTPException(503,"temporary_bot_error")
            return {"ok":True}

        callback=data.get("callback_query")
        if isinstance(callback,dict) and "message" not in data:
            sender=_private_sender(callback,config,callback=True)
            value=callback.get("data")
            callback_id=callback.get("id")
            if (sender is None or not isinstance(value,str) or not value.startswith(CALLBACK)
                    or not OPAQUE.fullmatch(value[len(CALLBACK):])
                    or not isinstance(callback_id,str) or not 1<=len(callback_id)<=128):
                return {"ok":True}
            opaque=value[len(CALLBACK):]
            tid=sender["id"]
            with connect(path) as db:
                db.execute("BEGIN IMMEDIATE")
                row=None
                if (_admitted(db,tid,config) and (not config.legal_enabled
                        or legal.pending(db,config,digest(opaque),int(time.time())) is not None)):
                    row=db.execute("""UPDATE web_bot_login SET confirmed=1,name=?
                                      WHERE challenge=? AND telegram_id=? AND expires>?
                                      AND prompted=1 AND confirmed=0 RETURNING challenge""",
                                   (_display_name(sender),digest(opaque),tid,int(time.time()))).fetchone()
            if row:
                # The atomic confirmed transition above permits exactly one
                # notification attempt; callback retries cannot duplicate it.
                answered,notified=await asyncio.gather(
                    run_in_threadpool(client.answer,callback_id,"Вход подтверждён. Вернитесь в браузер."),
                    run_in_threadpool(client.confirmation,tid))
                if not answered:
                    counters["auth.bot_answer_errors"]+=1
                if not notified:
                    counters["auth.bot_confirmation_errors"]+=1
        return {"ok":True}
