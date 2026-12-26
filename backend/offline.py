import asyncio
import json
import math
import time
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import BufferedInputFile, FSInputFile, InputMediaAudio

from backend import beta, beta_import, external_streams
from backend.display_title import display_title
from backend.database import (
    TOPIC_LEASE_SECONDS, TopicClaimLost, add_topic_track, claim_topic_purges, claim_topics, drop_topic_track,
    finish_topic, finish_topic_purge, get_db, get_topic_sync_snapshot, renew_topic_claim, retry_topic,
    retry_topic_purge, save_topic_moves, set_topic_thread_id,
)
from backend.downloader import extract_telegram_thumbnail

TOPIC_COLORS = [7322096, 16766590, 13338331, 9367192, 16749490, 16478047]


class ChatPacer:
    def __init__(self, interval: float = 1.1):
        self.interval, self._last = interval, {}
        self._locks = defaultdict(asyncio.Lock)

    async def call(self, chat_id: int, make_coro):
        async with self._locks[chat_id]:
            for _ in range(6):
                pause = self._last.get(chat_id, 0) + self.interval - time.monotonic()
                if pause > 0:
                    await asyncio.sleep(pause)
                try:
                    return await make_coro()
                except TelegramRetryAfter as e:
                    retry_after = e.retry_after
                finally:
                    self._last[chat_id] = time.monotonic()
                await asyncio.sleep(retry_after + 1)
            raise RuntimeError("Слишком много RetryAfter")


pacer = ChatPacer()


async def _sync_with_heartbeat(bot, topic_id: int, sync_token: str) -> None:
    async def heartbeat():
        while True:
            await asyncio.sleep(TOPIC_LEASE_SECONDS / 4)
            await renew_topic_claim(topic_id, sync_token)

    sync = asyncio.create_task(sync_topic(bot, topic_id, sync_token))
    lease = asyncio.create_task(heartbeat())
    try:
        done, _ = await asyncio.wait((sync, lease), return_when=asyncio.FIRST_COMPLETED)
        if sync in done:
            sync.result()
        else:
            try:
                lease.result()
            except TopicClaimLost:
                # Дожидаемся ответа на уже начатый запрос. Новые запросы проверяют право на синхронизацию.
                # Если Telegram успел создать тему, sync_topic поставит её в очередь удаления.
                await sync
                raise
    finally:
        for task in (sync, lease):
            task.cancel()
        await asyncio.gather(sync, lease, return_exceptions=True)


async def delete_forum_topic(bot, chat_id: int, thread_id: int) -> None:
    try:
        deleted = await bot.delete_forum_topic(
            chat_id=chat_id, message_thread_id=thread_id, request_timeout=15,
        )
    except TelegramBadRequest as exc:
        if any(message in exc.message.lower() for message in (
            "topic not found", "message thread not found", "topic_id_invalid", "message_thread_not_found",
        )):
            return
        raise
    if not deleted:
        raise RuntimeError(f"Telegram не подтвердил удаление темы {thread_id}")


async def purge_topic(bot, claim: dict) -> None:
    topic_id, sync_token = claim["id"], claim["sync_token"]
    thread_ids = {claim["thread_id"], claim["stale_thread_id"]} - {None}
    try:
        for thread_id in thread_ids:
            await delete_forum_topic(bot, claim["tg_chat_id"], thread_id)
    except Exception as exc:
        delay = math.ceil(exc.retry_after) + 1 if isinstance(exc, TelegramRetryAfter) else 30
        print(f"[Offline Worker] Ошибка удаления темы {topic_id} в чате {claim['tg_chat_id']} "
              f"(thread_id={sorted(thread_ids)}): {exc}", flush=True)
        await retry_topic_purge(topic_id, sync_token, delay, str(exc))
        return
    await finish_topic_purge(topic_id, sync_token)


async def delete_pending_topics(bot, limit: int):
    async with get_db() as conn:
        async with conn.execute("""
            SELECT chat_id, thread_id FROM telegram_topic_deletions
            WHERE run_after <= CURRENT_TIMESTAMP ORDER BY run_after LIMIT ?
        """, (limit,)) as cursor:
            pending = await cursor.fetchall()
    for chat_id, thread_id in pending:
        try:
            await delete_forum_topic(bot, chat_id, thread_id)
        except Exception as exc:
            print(f"[Offline Worker] Ошибка удаления темы {thread_id}: {exc}", flush=True)
            delay = math.ceil(exc.retry_after) + 1 if isinstance(exc, TelegramRetryAfter) else 30
            async with get_db() as conn:
                await conn.execute("""
                    UPDATE telegram_topic_deletions SET run_after = datetime('now', ?)
                    WHERE chat_id = ? AND thread_id = ?
                """, (f"+{delay} seconds", chat_id, thread_id))
                await conn.commit()
            continue
        async with get_db() as conn:
            await conn.execute("DELETE FROM telegram_topic_deletions WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id))
            await conn.commit()


async def offline_purge_worker(bot, max_parallel: int = 3):
    while True:
        try:
            await delete_pending_topics(bot, max_parallel)
            claims = await claim_topic_purges(max_parallel)
            if claims:
                await asyncio.gather(*(purge_topic(bot, claim) for claim in claims))
                continue
            await asyncio.sleep(1)
        except Exception as exc:
            print(f"[Offline Worker] Ошибка очереди удаления тем: {exc}", flush=True)
            await asyncio.sleep(1)


async def offline_worker(bot, max_parallel: int = 3):
    print("[Offline Worker] Запущен", flush=True)

    async def run(claim):
        topic_id, sync_token = claim["id"], claim["sync_token"]
        if claim["state"] == "syncing":
            print(f"[Offline Worker] Тема {topic_id}: возобновление синхронизации", flush=True)
        try:
            await _sync_with_heartbeat(bot, topic_id, sync_token)
        except TopicClaimLost:
            print(f"[Offline Worker] Тема {topic_id}: задача уже передана другому воркеру", flush=True)
        except Exception as e:
            print(f"[Offline Worker] Ошибка темы {topic_id}: {e}", flush=True)
            await retry_topic(topic_id, sync_token, str(e))

    while True:
        try:
            batch = await claim_topics(limit=max_parallel)
            if not batch:
                await asyncio.sleep(5)
                continue
            await asyncio.gather(*(run(t) for t in batch))
        except Exception as e:
            print(f"[Offline Worker] Критическая ошибка: {e}", flush=True)
            await asyncio.sleep(10)

async def create_topic(bot, chat_id: int, title: str, seed: int, check_claim) -> int:
    async def create():
        await check_claim()
        return await bot.create_forum_topic(
            chat_id=chat_id, name=title[:128], icon_color=TOPIC_COLORS[seed % len(TOPIC_COLORS)],
            request_timeout=15,
        )

    t = await pacer.call(chat_id, create)
    return t.message_thread_id

async def send_track(bot, chat_id: int, thread_id: int, track: dict, check_claim) -> tuple[int, str | None]:
    if not track["file_id"] and not track["file_path"]:
        from contextlib import AsyncExitStack

        async with AsyncExitStack() as stack:
            try:
                path = await stack.enter_async_context(external_streams.delivery_file(track))
            except Exception as exc:
                raise ValueError(f"Не удалось получить аудио трека {track['id']}") from exc
            if not path:
                raise ValueError(f"У трека {track['id']} нет файла для отправки")
            return await _send_track(bot, chat_id, thread_id, {**track, "file_path": path}, check_claim)
    return await _send_track(bot, chat_id, thread_id, track, check_claim)


async def _send_track(bot, chat_id, thread_id, track, check_claim):
    audio = track["file_id"]
    thumbnail = None
    if not audio:
        if not track["file_path"]:
            raise ValueError(f"У трека {track['id']} нет файла для отправки")
        cover = await asyncio.to_thread(extract_telegram_thumbnail, track["file_path"])
        if cover:
            thumbnail = BufferedInputFile(cover, filename="cover.jpg")
        audio = FSInputFile(track["file_path"])

    async def send():
        await check_claim()
        return await bot.send_audio(
            chat_id=chat_id, message_thread_id=thread_id, audio=audio, thumbnail=thumbnail,
            title=display_title(track["title"]), performer=track["artist"], disable_notification=True,
            duration=int(track["duration"] or 0),
        )

    message = await pacer.call(chat_id, send)
    file_id = message.audio.file_id if message.audio and not track["file_id"] else None
    return message.message_id, file_id


def _tracks_in_previous_order(wanted: list[dict], mapped: dict[int, dict]) -> set[int]:
    existing = [track["id"] for track in wanted if track["id"] in mapped and mapped[track["id"]]["position"] is not None]
    previous_order = sorted(existing, key=lambda track_id: (mapped[track_id]["position"], -mapped[track_id]["message_id"]))
    previous_indices = {track_id: index for index, track_id in enumerate(previous_order)}

    # Наибольшая подпоследовательность в прежнем порядке отделяет перемещение
    # одного трека вниз от сдвига всех треков, через которые он прошёл.
    tails = []
    predecessor = {}
    for track_id in existing:
        index = previous_indices[track_id]
        length = bisect_left(tails, index)
        predecessor[index] = tails[length - 1] if length else None
        if length == len(tails):
            tails.append(index)
        else:
            tails[length] = index

    kept = set()
    index = tails[-1] if tails else None
    while index is not None:
        kept.add(previous_order[index])
        index = predecessor[index]
    return kept


def _tracks_to_move(wanted: list[dict], mapped: dict[int, dict]) -> set[int]:
    kept = _tracks_in_previous_order(wanted, mapped)
    moves = set()
    newer_message_id = 0
    first_track_id = wanted[0]["id"] if wanted else None
    for track in reversed(wanted):
        track_id = track["id"]
        message = mapped.get(track_id)
        if message is None:
            continue
        previous = message["position"]
        if previous is None:
            # Для старых незавершённых тем известен только порядок уже отправленных сообщений.
            moved_up = track_id == first_track_id and track["position"] == 0
        else:
            moved_up = track_id not in kept and track["position"] < previous
        # Сдвиг индексов при вставке или удалении не требует переотправки.
        if moved_up and message["message_id"] < newer_message_id:
            moves.add(track_id)
        newer_message_id = max(newer_message_id, message["message_id"])
    return moves


async def sync_topic(bot, topic_id: int, sync_token: str) -> None:
    topic, wanted, messages = await get_topic_sync_snapshot(topic_id, sync_token)
    chat_id, thread_id = topic["tg_chat_id"], topic["thread_id"]

    async def check_claim():
        await renew_topic_claim(topic_id, sync_token)

    if topic["playlist_id"] is not None and thread_id is None:
        thread_id = await create_topic(bot, chat_id, topic["title"], topic_id, check_claim)
        try:
            await set_topic_thread_id(topic_id, sync_token, thread_id)
        except TopicClaimLost:
            async with get_db() as conn:
                await conn.execute("INSERT OR IGNORE INTO telegram_topic_deletions (chat_id, thread_id) VALUES (?, ?)", (chat_id, thread_id))
                await conn.commit()
            raise

    if beta.enabled():
        await sync_beta_topic(bot, topic, wanted, messages, thread_id, sync_token, check_claim)
        return

    next_positions = {track["id"]: track["position"] for track in wanted}
    mapped = {message["track_id"]: message for message in messages}
    updated_audio = {
        track["id"] for track in wanted if track["id"] in mapped
        and track["media_revision"] != mapped[track["id"]]["media_revision"]
    }
    move_plan = json.loads(topic["move_plan"]) if topic["move_plan"] else {}
    if move_plan.get("rev") == topic["rev"]:
        moves = next_positions.keys() & move_plan["tracks"]
    else:
        moves = _tracks_to_move(wanted, mapped)
        await save_topic_moves(topic_id, sync_token, topic["rev"], moves)

    deleted = sent = moved = 0
    blocked = []

    async def delete_synced_message(message_id: int) -> bool:
        await check_claim()
        return await bot.delete_message(chat_id, message_id)

    for track_id in (mapped.keys() - next_positions.keys()) | (mapped.keys() & moves) | updated_audio:
        message_id = mapped[track_id]["message_id"]
        if track_id not in updated_audio and track_id in moves and mapped[track_id]["position"] == next_positions[track_id]:
            continue
        try:
            if not await pacer.call(chat_id, lambda: delete_synced_message(message_id)):
                raise RuntimeError(f"Telegram не подтвердил удаление сообщения {message_id}")
            deleted += 1
        except TelegramBadRequest as e:
            detail = e.message.lower()
            if "message can't be deleted" in detail:
                blocked.append(message_id)
                print(f"[Offline Worker] Пропущено удаление сообщения (лимит 48ч) для трека {track_id}", flush=True)
                continue
            if "message to delete not found" not in detail:
                raise
            # Удаление успело выполниться в Telegram до сохранения результата в SQLite.
        await drop_topic_track(topic_id, sync_token, track_id, message_id)
        del mapped[track_id]

    positions = []
    # Отправляем от конца списка, чтобы первые треки были среди самых свежих сообщений.
    for track in reversed(wanted):
        track_id, position = track["id"], track["position"]
        if track_id in mapped:
            if mapped[track_id]["position"] != position:
                positions.append((track_id, position))
            if track_id not in updated_audio:
                continue
        message_id, file_id = await send_track(bot, chat_id, thread_id, track, check_claim)
        await add_topic_track(topic_id, sync_token, track_id, message_id, position, file_id, track["media_revision"])
        sent += 1
        moved += track_id in moves

    counts = f"удалено {deleted}, отправлено {sent}, перемещено {moved}"
    warning = f"Telegram не удалил старые сообщения (лимит 48ч): {blocked}" if blocked else None
    await finish_topic(topic_id, sync_token, topic["rev"], positions, warning=warning)
    print(f"[Offline Worker] Тема {topic_id}, rev {topic['rev']}: {counts}", flush=True)


async def offline_usage(conn, topic_id):
    owner = await beta_import.one(conn, """
        SELECT c.user_id FROM telegram_topics t JOIN telegram_chats c ON c.id=t.chat_id WHERE t.id=?
    """, (topic_id,))
    if owner is None:
        raise TopicClaimLost(topic_id)
    user_id = owner[0]
    today, total = await offline_remaining(conn, user_id)
    return user_id, total, today


async def offline_remaining(conn, user_id):
    day = datetime.now(beta_import.TIMEZONE).date().isoformat()
    await conn.execute("""
        INSERT OR IGNORE INTO beta_offline_quota(user_id, track_id, day)
        SELECT c.user_id, m.track_id, ''
        FROM telegram_topic_tracks m JOIN telegram_topics t ON t.id=m.topic_id
        JOIN telegram_chats c ON c.id=t.chat_id WHERE c.user_id=?
    """, (user_id,))
    usage = await beta_import.one(conn, """
        SELECT COUNT(*), COALESCE(SUM(day=?), 0) FROM beta_offline_quota WHERE user_id=?
    """, (day, user_id))
    pending = (await beta_import.one(conn, """
        SELECT COUNT(DISTINCT p.track_id)
        FROM beta_offline_pending p JOIN telegram_topics t ON t.id=p.topic_id
        JOIN telegram_chats c ON c.id=t.chat_id
        WHERE c.user_id=? AND NOT EXISTS (
            SELECT 1 FROM beta_offline_quota q WHERE q.user_id=c.user_id AND q.track_id=p.track_id)
    """, (user_id,)))[0]
    return max(0, beta.OFFLINE_DAY_LIMIT - usage[1] - pending), max(0, beta.OFFLINE_BETA_LIMIT - usage[0] - pending)


async def offline_capacity(topic_id):
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        _, total, today = await offline_usage(conn, topic_id)
        await conn.commit()
        return min(total, today)


async def reserve_offline_send(topic_id, track_id):
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        user_id, total, today = await offline_usage(conn, topic_id)
        charged = await beta_import.one(conn, """
            SELECT 1 FROM beta_offline_quota WHERE user_id=? AND track_id=?
        """, (user_id, track_id))
        if not charged and min(total, today) == 0:
            return None
        cursor = await conn.execute("""
            INSERT OR IGNORE INTO beta_offline_sends(topic_id, track_id)
            SELECT ?, ? WHERE NOT EXISTS (
                SELECT 1 FROM telegram_topic_tracks WHERE topic_id=? AND track_id=?
            )
        """, (topic_id, track_id, topic_id, track_id))
        if not cursor.rowcount:
            return None
        await conn.execute("INSERT INTO beta_offline_pending VALUES (?, ?)", (topic_id, track_id))
        await conn.commit()
        return True


async def refund_offline_send(topic_id, track_id):
    async with get_db() as conn:
        await conn.execute("DELETE FROM beta_offline_sends WHERE topic_id=? AND track_id=?", (topic_id, track_id))
        await conn.commit()


async def schedule_offline_rollover(topic_id):
    from datetime import timedelta, timezone

    next_day = datetime.now(beta_import.TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    run_after = next_day.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        _, total, today = await offline_usage(conn, topic_id)
        if total and not today:
            await conn.execute("""
                UPDATE telegram_topics SET rev=rev+1, run_after=? WHERE id=? AND state='ready' AND rev=synced_rev
            """, (run_after, topic_id))
        await conn.commit()


async def sync_beta_topic(bot, topic, wanted, messages, thread_id, sync_token, check_claim):
    topic_id, chat_id = topic["id"], topic["tg_chat_id"]
    mapped = {message["track_id"]: message for message in messages}
    async with get_db() as conn:
        async with conn.execute(
            "SELECT track_id FROM beta_offline_sends WHERE topic_id=?", (topic_id,),
        ) as cursor:
            uncertain = {row[0] for row in await cursor.fetchall()}
    newest = sorted(wanted, key=lambda track: (track["added_at"] or "", track["playlist_row_id"]), reverse=True)
    new_tracks = [track for track in newest if track["id"] not in mapped and track["id"] not in uncertain]

    async def edit(track, message):
        await check_claim()
        audio = track["file_id"] or FSInputFile(track["file_path"])
        await bot.edit_message_media(
            chat_id=chat_id, message_id=message["message_id"],
            media=InputMediaAudio(media=audio, title=display_title(track["title"]),
                                  performer=track["artist"], duration=int(track["duration"] or 0)),
        )

    blocked = False
    for track in wanted:
        message = mapped.get(track["id"])
        if not message or message["media_revision"] == track["media_revision"]:
            continue
        try:
            await pacer.call(chat_id, lambda: edit(track, message))
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message.lower():
                blocked = True
                continue
        await add_topic_track(topic_id, sync_token, track["id"], message["message_id"],
                              track["position"], None, track["media_revision"])

    async with get_db() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        user_id, total, today = await offline_usage(conn, topic_id)
        charged = {row[0] for row in await beta_import.rows(conn, """
            SELECT track_id FROM beta_offline_quota WHERE user_id=?
        """, (user_id,))}
        await conn.commit()
    slots = min(total, today)
    uncharged = [track["id"] for track in new_tracks if track["id"] not in charged]
    selected = charged | set(uncharged[:slots])
    skipped = False
    for track in reversed(new_tracks):
        if track["id"] not in selected:
            continue
        await check_claim()
        reserved = await reserve_offline_send(topic_id, track["id"])
        if reserved is None:
            skipped = True
            continue
        try:
            message_id, file_id = await send_track(bot, chat_id, thread_id, track, check_claim)
        except (TelegramNetworkError, TelegramServerError):
            raise
        except (TelegramAPIError, TopicClaimLost, ValueError):
            await refund_offline_send(topic_id, track["id"])
            raise
        await add_topic_track(topic_id, sync_token, track["id"], message_id, track["position"],
                              file_id, track["media_revision"],
                              offline_day=datetime.now(beta_import.TIMEZONE).date().isoformat())
    warning = "Есть отправки без подтверждения Telegram." if uncertain else None
    if blocked:
        warning = "Telegram не подтвердил замену аудио в одном или нескольких сообщениях."
    capacity = await offline_capacity(topic_id)
    if (len(uncharged) > slots or skipped) and capacity == 0:
        warning = warning or "Достигнут лимит офлайн-темы."
    await finish_topic(topic_id, sync_token, topic["rev"], [], warning=warning)
    if (len(uncharged) > slots or skipped) and capacity == 0:
        await schedule_offline_rollover(topic_id)
