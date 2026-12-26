# -*- coding: utf-8 -*-
"""
Bot theo dõi Speed Baccarat A.
- Nguồn chính: API JSON của CasinoScores (kết quả có sau ~1s, không cần parse HTML).
- Dự phòng: API JSON của ioscout.io (chậm hơn, chỉ dùng khi nguồn chính lỗi liên tục).
- Nhận diện ván bằng thời điểm kết thúc ván nên không gửi trùng, và gửi bù ván bị lỡ.
- Đối chiếu dự đoán trước (ĐÚNG/SAI/HÒA), tỉ lệ thắng thực tế, soi cầu cho ván tiếp.
"""
import os
import json
import re
import time
import asyncio
import logging
from datetime import datetime, timezone

import aiohttp
from telegram import Update
from telegram.error import Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx ghi cả URL có chứa token Telegram vào log
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("baccarat-bot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or "9040090666:AAFkDtaDoSVO_g-jNQgpQNdImcIe7ML5UJ8"
TABLE_NAME = "Speed Baccarat A"
PRIMARY_URL = (
    "https://api.casinoscores.com/svc-evolution-game-events/api/speedbaccarata"
    "?page=0&size=30&sort=data.settledAt,desc"
)
FALLBACK_URL = "https://ioscout.io/api/live.php?game=speed-baccarat-a"

POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "2"))
FETCH_TIMEOUT = 4          # giây
CATCHUP_WINDOW = 600       # chỉ gửi bù các ván trong 10 phút gần nhất
STATE_DIR = os.getenv("STATE_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "."
STATE_FILE = os.path.join(STATE_DIR, "state.json")

_state = {
    "seen": [],                # thời điểm (epoch giây) các ván đã xử lý
    "history": [],             # "B"/"P"/"T", cũ -> mới
    "history_ts": 0,           # thời điểm ván cuối trong history
    "round_no": 0,             # số thứ tự ván do bot đếm
    "round_code": "",          # mã ván cuối (đuôi ID của CasinoScores)
    "wins": 0,
    "losses": 0,
    "recent": [],              # 20 lần dự đoán gần nhất: 1 đúng, 0 sai
    "last_result": None,
    "last_prediction": None,
    "last_source": None,
    "subscribers": set(),
    "poll_count": 0,
    "total_bytes": 0,
}
SAVED_KEYS = (
    "seen", "last_result", "last_prediction", "subscribers",
    "history", "history_ts", "round_no", "round_code", "wins", "losses", "recent",
)
HISTORY_LIMIT = 500
# Xác suất thật của Baccarat (8 bộ bài), không đổi theo cầu
ODDS = {"B": 45.9, "P": 44.6}


# ================== STATE ==================
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for key in SAVED_KEYS:
            if key in data:
                _state[key] = data[key]
        _state["subscribers"] = set(_state["subscribers"])
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning(f"Không đọc được {STATE_FILE}: {e}")
    # Người nhận cố định, không mất khi deploy lại
    for chat_id in os.getenv("TELEGRAM_CHAT_ID", "").split(","):
        if chat_id.strip().lstrip("-").isdigit():
            _state["subscribers"].add(int(chat_id))


def save_state():
    try:
        data = {key: _state[key] for key in SAVED_KEYS}
        data["subscribers"] = list(data["subscribers"])
        with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)
    except Exception as e:
        log.warning(f"Không ghi được {STATE_FILE}: {e}")


# ================== FETCH + PARSE ==================
CODES = {"Banker": "B", "Player": "P", "Tie": "T"}


def parse_primary(data):
    rounds = []
    for item in data:
        d = item.get("data") or {}
        code = CODES.get((d.get("result") or {}).get("outcome"))
        if code and d.get("settledAt"):
            ts = datetime.fromisoformat(d["settledAt"].replace("Z", "+00:00"))
            round_code = str(d.get("id") or "")[-6:].upper()
            rounds.append((int(ts.timestamp()), code, round_code))
    return sorted(rounds)


def parse_fallback(data):
    rounds = []
    for item in data["rounds"]:
        code = CODES.get(item.get("sector"))
        if code:
            ts = datetime.strptime(item["settled_at"], "%Y-%m-%d %H:%M:%S")
            rounds.append((int(ts.replace(tzinfo=timezone.utc).timestamp()), code, ""))
    return sorted(rounds)


async def fetch(session, source):
    url, parse = {
        "casinoscores": (PRIMARY_URL, parse_primary),
        "ioscout": (FALLBACK_URL, parse_fallback),
    }[source]
    started = time.monotonic()
    async with session.get(url) as r:
        r.raise_for_status()
        body = await r.read()
    rounds = parse(json.loads(body))
    if not rounds:
        raise ValueError("Không có ván nào trong dữ liệu")
    took = time.monotonic() - started
    _state["poll_count"] += 1
    _state["total_bytes"] += len(body)
    log.info(f"fetch source={source} time={took:.2f}s size={len(body)}B rounds={len(rounds)}")
    return rounds


def new_session():
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT),
        headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"},
    )


# ================== PREDICT ==================
def predict_next(seq):
    """Soi cầu trên các ván B/P (bỏ qua hòa). Trả về (cửa dự đoán, lý do)."""
    road = "".join(r for r in seq if r != "T")
    if not road:
        return "B", "Chưa có dữ liệu, chọn cửa Banker"
    last = road[-1]
    other = "P" if last == "B" else "B"
    runs = [len(m.group()) for m in re.finditer(r"B+|P+", road)]
    cur = runs[-1]
    prev = runs[-2] if len(runs) > 1 else 0

    if prev == 3 and cur <= 3 and runs[-3:-2] == [3]:
        if cur < 3:
            return last, f"Cầu 3-3: nhịp {last} mới {cur}/3, đánh tiếp {last}"
        return other, f"Cầu 3-3: {last} đủ 3, đổi sang {other}"
    if cur >= 3:
        return last, f"Cầu bệt: {last} ra {cur} ván liền, theo bệt"
    if len(runs) >= 4 and runs[-4:] == [1, 1, 1, 1]:
        return other, f"Cầu 1-1: B/P đang đảo liên tục, đánh {other}"
    if len(runs) >= 3 and prev == 2 and runs[-3] == 2:
        if cur == 1:
            return last, f"Cầu 2-2: {last} mới 1/2, đánh tiếp {last}"
        return other, f"Cầu 2-2: {last} đủ 2, đổi sang {other}"

    # Thống kê mẫu: trong lịch sử, sau đoạn giống hiện tại thì ra gì
    for size in (3, 2, 1):
        if len(road) <= size:
            continue
        tail = road[-size:]
        after = [road[i + size] for i in range(len(road) - size) if road[i:i + size] == tail]
        b, p = after.count("B"), after.count("P")
        if len(after) >= 4 and b != p:
            pick = "B" if b > p else "P"
            return pick, f"Thống kê: sau mẫu {tail} đã ra B {b} lần, P {p} lần"

    window = road[-20:]
    b, p = window.count("B"), window.count("P")
    if b != p:
        pick = "B" if b > p else "P"
        return pick, f"Nghiêng cầu: {len(window)} ván gần đây B {b}, P {p}"
    return other, f"Cầu cân bằng, đánh đảo sang {other}"


# ================== MESSAGE ==================
def add_history(ts, code):
    if ts - _state["history_ts"] > CATCHUP_WINDOW:
        _state["history"] = []      # đứt quãng lâu: cầu cũ không còn liên quan
    _state["history"] = (_state["history"] + [code])[-HISTORY_LIMIT:]
    _state["history_ts"] = ts


def rate_line():
    total = _state["wins"] + _state["losses"]
    if not total:
        return "🏆 TỈ LỆ THẮNG: chưa có ván nào để tính"
    recent = _state["recent"]
    return (
        f"🏆 TỈ LỆ THẮNG: <b>{_state['wins'] / total * 100:.1f}%</b> "
        f"(đúng {_state['wins']}/{total}, không tính hòa)\n"
        f"{len(recent)} ván gần nhất: đúng {sum(recent)}/{len(recent)}"
    )


def build_message(source, check_line=""):
    seq = _state["history"]
    pred, reason = predict_next(seq)
    code = f" ({_state['round_code']})" if _state["round_code"] else ""
    return (
        f"🎰 <b>{TABLE_NAME}</b>  <i>({source})</i>\n"
        f"Kết quả mới: <b>{seq[-1]}</b> - MÃ VÁN HIỆN TẠI: <b>#{_state['round_no']}</b>{code}\n"
        f"20 ván: <code>{''.join(seq[-20:])}</code>\n\n"
        f"{check_line}"
        f"{rate_line()}\n\n"
        f"🎯 <b>Dự đoán ván tới: {pred} ({ODDS[pred]}%)</b> - MÃ VÁN TIẾP THEO: "
        f"<b>#{_state['round_no'] + 1}</b>\n"
        f"Lý do: {reason}\n\n"
        f"⚠️ % là xác suất thật của cửa đó; soi cầu không làm tăng được."
    )


# ================== BROADCAST ==================
async def send_one(app, chat_id, text):
    for attempt in range(1, 4):
        try:
            await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
            return
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TimedOut as e:
            # Tin có thể đã đến Telegram, gửi lại sẽ bị trùng
            log.warning(f"Gửi quá hạn {chat_id}: {e}")
            return
        except Forbidden:
            _state["subscribers"].discard(chat_id)
            save_state()
            return
        except NetworkError as e:
            log.warning(f"Gửi lỗi {chat_id} (lần {attempt}): {e}")
            await asyncio.sleep(attempt)
        except Exception as e:
            log.warning(f"Gửi lỗi {chat_id}: {e}")
            return
    log.error(f"Bỏ tin cho {chat_id} sau 3 lần thử")


async def broadcast(app, text):
    await asyncio.gather(*(send_one(app, c, text) for c in list(_state["subscribers"])))


# ================== MONITOR ==================
def is_seen(ts):
    # Hai nguồn có thể lệch nhau 1-2s; hai ván thật cách nhau >= 20s
    return any(abs(ts - seen) <= 3 for seen in _state["seen"])


async def process_rounds(app, rounds, source):
    _state["last_source"] = source

    first_run = not _state["seen"]
    if first_run:
        # Lần chạy đầu: coi các ván cũ là đã xử lý, chỉ gửi ván mới nhất
        _state["seen"] = [ts for ts, _, _ in rounds[:-1]]
        _state["last_prediction"] = None
    if not _state["history"]:
        for ts, code, _ in rounds:
            if is_seen(ts):
                add_history(ts, code)
    cutoff = time.time() - CATCHUP_WINDOW

    for ts, latest, round_code in rounds:
        if is_seen(ts):
            continue
        _state["seen"] = sorted(_state["seen"] + [ts])[-200:]
        add_history(ts, latest)
        _state["round_no"] += 1
        _state["round_code"] = round_code
        if ts < cutoff and not first_run:
            # Quá cũ để gửi bù; dự đoán đã lưu không còn khớp ván kế tiếp
            _state["last_prediction"] = None
            continue

        check_line = ""
        last_pred = _state["last_prediction"]
        if last_pred:
            if latest == "T":
                verdict = "🟰 HÒA (không tính)"
            else:
                won = last_pred == latest
                _state["wins" if won else "losses"] += 1
                _state["recent"] = (_state["recent"] + [int(won)])[-20:]
                verdict = "✅ ĐÚNG" if won else "❌ SAI"
            check_line = (
                f"📊 Dự đoán trước: <b>{last_pred}</b> → "
                f"Kết quả: <b>{latest}</b> → {verdict}\n"
            )
        _state["last_prediction"] = predict_next(_state["history"])[0]
        _state["last_result"] = latest
        msg = build_message(source, check_line)
        save_state()   # ghi trước khi gửi để khởi động lại không gửi trùng

        log.info(f"Ván mới: {latest} (source={source}, trễ={time.time() - ts:.1f}s)")
        await broadcast(app, msg)


async def monitor_loop(app):
    log.info(f"Monitor bắt đầu (interval={POLL_INTERVAL}s, state={STATE_FILE})")
    errors = 0
    async with new_session() as session:
        while True:
            started = time.monotonic()
            try:
                try:
                    rounds, source = await fetch(session, "casinoscores"), "casinoscores"
                    errors = 0
                except Exception as e:
                    errors += 1
                    log.warning(f"fetch source=casinoscores lỗi ({errors}): {type(e).__name__} {e}")
                    if errors < 3:
                        raise
                    rounds, source = await fetch(session, "ioscout"), "ioscout"
                await process_rounds(app, rounds, source)
            except Exception as e:
                log.error(f"monitor: {type(e).__name__} {e}")
            # Backoff tối đa 10s; ván lỡ trong lúc lỗi được gửi bù
            delay = min(POLL_INTERVAL * max(1, errors), 10)
            await asyncio.sleep(max(0.2, delay - (time.monotonic() - started)))


# ================== HANDLERS ==================
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"🎰 <b>Bot theo dõi {TABLE_NAME}</b>\n\n"
        "/subscribe — Bật thông báo tự động\n"
        "/unsubscribe — Tắt thông báo\n"
        "/predict — Dự đoán thủ công\n"
        "/status — Xem trạng thái\n"
        "/debug — Kiểm tra nguồn dữ liệu\n\n"
        f"Chat ID: <code>{update.effective_chat.id}</code>",
        parse_mode="HTML",
    )


async def cmd_subscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _state["subscribers"].add(update.effective_chat.id)
    save_state()
    await update.message.reply_text(
        "✅ Đã bật thông báo tự động.\n"
        f"Bot kiểm tra mỗi {POLL_INTERVAL:.0f}s, sẽ gửi ngay khi có ván mới."
    )


async def cmd_unsubscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _state["subscribers"].discard(update.effective_chat.id)
    save_state()
    await update.message.reply_text("🔕 Đã tắt thông báo.")


async def cmd_predict(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _state["history"]:
        await update.message.reply_text("Không có dữ liệu.")
        return
    await update.message.reply_text(build_message(_state["last_source"]), parse_mode="HTML")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    sub = "Bật" if chat_id in _state["subscribers"] else "Tắt"
    avg_kb = (_state["total_bytes"] / max(1, _state["poll_count"])) / 1024
    await update.message.reply_text(
        f"📊 Trạng thái:\n"
        f"Kết quả cuối: <b>{_state['last_result'] or '—'}</b>\n"
        f"Dự đoán trước: <b>{_state['last_prediction'] or '—'}</b>\n"
        f"{rate_line()}\n"
        f"Nguồn: <b>{_state['last_source'] or '—'}</b>\n"
        f"Thông báo: <b>{sub}</b>\n"
        f"Subscribers: <b>{len(_state['subscribers'])}</b>\n"
        f"Poll: <b>{_state['poll_count']}</b> lần\n"
        f"Kích thước TB: <b>{avg_kb:.1f} KB</b>\n"
        f"Tổng tải: <b>{_state['total_bytes'] / 1024 / 1024:.2f} MB</b>",
        parse_mode="HTML",
    )


async def cmd_debug(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    lines = []
    async with new_session() as session:
        for source in ("casinoscores", "ioscout"):
            started = time.monotonic()
            try:
                rounds = await fetch(session, source)
                lines.append(
                    f"{source}: OK {time.monotonic() - started:.2f}s, "
                    f"ván cuối cách đây {time.time() - rounds[-1][0]:.0f}s"
                )
            except Exception as e:
                lines.append(f"{source}: lỗi {type(e).__name__} {e}")
    await update.message.reply_text("\n".join(lines))


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error(f"telegram: {type(ctx.error).__name__} {ctx.error}")


# ================== MAIN ==================
async def start_monitor(app):
    app.bot_data["monitor"] = asyncio.create_task(monitor_loop(app))


async def stop_monitor(app):
    app.bot_data["monitor"].cancel()


def main():
    load_state()
    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(start_monitor)
        .post_stop(stop_monitor)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(CommandHandler("predict", cmd_predict))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("debug", cmd_debug))
    app.add_error_handler(on_error)

    log.info(f"Bot chạy (poll {POLL_INTERVAL}s)...")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
