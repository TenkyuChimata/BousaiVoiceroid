# -*- coding: utf-8 -*-

import asyncio
import datetime
import json
from collections import OrderedDict, deque

import requests
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

# ============================================================
# Configuration
# ============================================================

VR_URL = "http://127.0.0.1:4532/talk"
WS_URL = "wss://ws-api.wolfx.jp/jma_eew"
# /all_eew に接続する場合も、読み上げ対象のメッセージ種別を指定する。
WS_MESSAGE_TYPE = "jma_eew"

USER_AGENT = "jma2vr/2.2"

# WebSocket 切断後、再接続までの待機時間（秒）
RECONNECT_DELAY = 3

# SimpleVoiceroid2Proxy への送信に失敗した際の再試行間隔（秒）
VOICE_RETRY_DELAY = 3

# 重複判定のために記録する報文の最大件数
SEEN_REPORT_LIMIT = 2048

# 読み上げ文を保持する地震イベント数の上限
EVENT_TEXT_CACHE_LIMIT = 256


# ============================================================
# Runtime state
# ============================================================

voice_queue = asyncio.Queue()

# SimpleVoiceroid2Proxy への HTTP 接続を再利用する。
http_session = requests.Session()

# 処理済みの (EventID, Serial) を記録し、上限を超えた分は古い順に削除する。
seen_reports = set()
seen_report_order = deque()

# イベントごとに読み上げ文を記録し、内容が同じ後続報の読み上げを省く。
last_text_by_event = OrderedDict()

initialized = False


# ============================================================
# Utilities
# ============================================================


def log(message):
    print(f"{datetime.datetime.now().strftime('[%Y-%m-%d %H:%M:%S]')} " f"{message}")


def mark_report_seen(event_id, serial):
    """照会結果とプッシュ配信の重複を EventID と Serial の組で判定する。"""

    report_id = (event_id, serial)

    if report_id in seen_reports:
        return False

    seen_reports.add(report_id)
    seen_report_order.append(report_id)

    while len(seen_report_order) > SEEN_REPORT_LIMIT:
        old_report = seen_report_order.popleft()
        seen_reports.discard(old_report)

    return True


def get_last_event_text(event_id):
    """イベントの読み上げ文を取得し、キャッシュの参照順を更新する。"""

    text = last_text_by_event.get(event_id)

    if text is not None:
        last_text_by_event.move_to_end(event_id)

    return text


def set_last_event_text(event_id, text):
    """イベントの読み上げ文を保存し、上限を超えた分は最も長く使われていない項目から削除する。"""

    last_text_by_event[event_id] = text
    last_text_by_event.move_to_end(event_id)

    while len(last_text_by_event) > EVENT_TEXT_CACHE_LIMIT:
        last_text_by_event.popitem(last=False)


# ============================================================
# Voice text
# ============================================================


def build_voice_text(data):
    """報番号が変わっても、読み上げる内容が同じなら同じ文を返す。"""

    if data.get("isCancel"):
        return "緊急地震速報は取り消されました。"

    hypocenter = data.get("Hypocenter", "不明")
    magnitude = data.get("Magnitude", "不明")
    max_intensity = data.get("MaxIntensity", "不明")

    return (
        f"{hypocenter}で地震。\n"
        f"マグニチュード{magnitude}。\n"
        f"推定された最大震度は、{max_intensity}です。"
    )


# ============================================================
# SimpleVoiceroid2Proxy
# ============================================================


def post_talk(text):
    """読み上げ文の先頭に <interrupt_disable> を付けて同期 POST する。

    プロキシは割り込みを無効にし、タグを取り除いた読み上げ文をキューに入れる。
    毎回タグを付けることで、プロキシの再起動後も読み上げの割り込みを防ぐ。
    """

    response = http_session.post(
        VR_URL, json={"text": "<interrupt_disable>" + text}, timeout=3
    )

    response.raise_for_status()


async def voice_worker():
    """受信順に読み上げ文を送信し、失敗した場合は同じ項目を再試行する。

    プロキシ側の FIFO キューへの登録が済み次第、次の項目の送信に進む。
    """

    while True:
        event_id, serial, text = await voice_queue.get()

        try:
            while True:
                try:
                    await asyncio.to_thread(post_talk, text)

                    log(f"Voice queued: " f"EventID={event_id}, Serial={serial}")

                    print("EEW情報更新:")
                    print(text)
                    print()

                    break

                except Exception as e:
                    log(f"VOICEROID Error: {e} " f"(retry in {VOICE_RETRY_DELAY}s)")

                    await asyncio.sleep(VOICE_RETRY_DELAY)

        finally:
            voice_queue.task_done()


# ============================================================
# EEW processing
# ============================================================


async def process_eew(data):
    global initialized

    event_id = data.get("EventID")
    serial = data.get("Serial")

    if event_id is None:
        log("Invalid EEW: EventID missing")
        return

    if serial is None:
        log(f"Invalid EEW: Serial missing (EventID={event_id})")
        return

    if not mark_report_seen(event_id, serial):
        log(f"Duplicate report ignored: EventID={event_id}, Serial={serial}")
        return

    text = build_voice_text(data)

    # 最初の有効な報文は初期化にだけ使い、再接続後も状態を引き継ぐ。
    if not initialized:
        initialized = True
        set_last_event_text(event_id, text)
        log(f"Initial EEW skipped: EventID={event_id}, Serial={serial}")
        return

    if get_last_event_text(event_id) == text:
        log(f"EEW skipped (same voice text): EventID={event_id}, Serial={serial}")
        return

    set_last_event_text(event_id, text)

    if data.get("isCancel"):
        log(f"EEW cancellation received: EventID={event_id}, Serial={serial}")
    else:
        log(
            "EEW received: "
            f"EventID={event_id}, "
            f"Serial={serial}, "
            f"Hypocenter={data.get('Hypocenter')}, "
            f"M={data.get('Magnitude')}, "
            f"MaxIntensity={data.get('MaxIntensity')}"
        )

    await voice_queue.put((event_id, serial, text))


# ============================================================
# WebSocket
# ============================================================


async def websocket_client():
    while True:
        try:
            async with connect(
                WS_URL,
                user_agent_header=USER_AGENT,
                # WebSocket プロトコル層の Ping/Pong
                ping_interval=30,
                ping_timeout=10,
                open_timeout=10,
                close_timeout=10,
                max_size=1024 * 1024,
            ) as websocket:
                log("WebSocket connected")
                # 接続のたびに最新報を照会し、初期化や切断中に取りこぼした更新の取得に使う。
                await websocket.send(f"query_{WS_MESSAGE_TYPE}")

                async for message in websocket:
                    try:
                        data = json.loads(message)
                    except (json.JSONDecodeError, UnicodeDecodeError) as e:
                        log(f"Invalid WebSocket JSON: {e}")
                        continue

                    if not isinstance(data, dict):
                        continue

                    message_type = data.get("type")
                    if message_type == "heartbeat":
                        await websocket.send("ping")
                    elif message_type == WS_MESSAGE_TYPE:
                        await process_eew(data)

        except ConnectionClosed as e:
            log(f"WebSocket disconnected: {e}")

        except Exception as e:
            log(f"WebSocket Error: {type(e).__name__}: {e}")

        log(f"Reconnect in {RECONNECT_DELAY}s...")

        await asyncio.sleep(RECONNECT_DELAY)


# ============================================================
# Main
# ============================================================


async def main():
    log("jma2vr starting")

    voice_task = asyncio.create_task(voice_worker())

    try:
        await websocket_client()

    finally:
        voice_task.cancel()

        try:
            await voice_task

        except asyncio.CancelledError:
            pass

        http_session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        print()
        log("Stopped")
