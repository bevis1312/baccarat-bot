# -*- coding: utf-8 -*-
"""
Bot theo dõi Speed Baccarat A và Lightning Baccarat.
- Nguồn chính: API JSON của CasinoScores (kết quả có sau ~1s, không cần parse HTML).
- Dự phòng (chỉ Speed A): API JSON của ioscout.io (chậm hơn, chỉ dùng khi nguồn chính lỗi liên tục).
- /toolv2: quản lý vốn theo phiên (xem toolv2.py).
- Nhận diện ván bằng thời điểm kết thúc ván nên không gửi trùng, và gửi bù ván bị lỡ.
- Đối chiếu dự đoán trước (ĐÚNG/SAI/HÒA), tỉ lệ thắng thực tế, soi cầu cho ván tiếp.
"""
import os
import json
import time
import asyncio
import logging
from datetime import datetime, timezone

import aiohttp
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters,
)

import soicau
import toolv2

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx ghi cả URL có chứa token Telegram vào log
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("baccarat-bot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or "9040090666:AAFkDtaDoSVO_g-jNQgpQNdImcIe7ML5UJ8"
PRIMARY_URL = (
    "https://api.casinoscores.com/svc-evolution-game-events/api/{game}"
    "?page=0&size=30&sort=data.settledAt,desc"
)
FALLBACK_URL = "https://ioscout.io/api/live.php?game=speed-baccarat-a"

# bet_window: kết quả còn mới trong chừng này giây thì vẫn kịp đặt cho ván tiếp.
# levels: [đúng, tổng] theo mức tự tin khi chạy lại soicau.predict trên ván thật
# (Speed A: 8880 ván 25-28/12/2026; Lightning: 6222 ván 29/12/2026-01/01/2027).
# Đổi công thức thì phải tính lại.
TABLES = {
    "speed": {
        "name": "Speed Baccarat A", "game": "speedbaccarata", "bet_window": 12,
        "pace": "~27 giây/ván",
        "levels": {"THẤP": [1173, 2339], "VỪA": [1545, 3075], "CAO": [1295, 2555]},
    },
    "lightning": {
        "name": "Lightning Baccarat", "game": "lightningbaccarat", "bet_window": 15,
        "pace": "~35 giây/ván, phí 20%",
        "levels": {"THẤP": [956, 1914], "VỪA": [1183, 2392], "CAO": [922, 1916]},
    },
}

POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "2"))
FETCH_TIMEOUT = 4          # giây
CATCHUP_WINDOW = 600       # chỉ gửi bù các ván trong 10 phút gần nhất
STATE_DIR = os.getenv("STATE_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "."
STATE_FILE = os.path.join(STATE_DIR, "state.json")

def new_table():
    return {
        "seen": [],                # thời điểm (epoch giây) các ván đã xử lý
        "history": [],             # "B"/"P"/"T", cũ -> mới
        "history_ts": 0,           # thời điểm ván cuối trong history
        "round_no": 0,             # số thứ tự ván do bot đếm
        "round_code": "",          # mã ván cuối (đuôi ID của CasinoScores)
        "wins": 0,
        "losses": 0,
        "always_b": [0, 0],        # [đúng, tổng] nếu cứ đánh B ở đúng các ván đó
        "recent": [],              # 20 lần dự đoán gần nhất: 1 đúng, 0 sai
        "last_result": None,
        "last_prediction": None,
        "last_reason": "",
        "last_conf": None,         # độ tự tin (0-100) của dự đoán gần nhất
        "levels": {},              # đúng/tổng theo mức tự tin, tính từ lúc bot chạy
        "picks": [],               # các dự đoán đã gửi gần đây, cũ -> mới
        "last_source": None,
    }


TABLE_KEYS = tuple(new_table())
# Bàn Speed A nằm ở cấp ngoài cùng để đọc được state.json cũ
_state = {
    **new_table(),
    "lightning": new_table(),
    "subscribers": set(),
    "table_of": {},            # chat_id -> bàn đã chọn (mặc định speed)
    "sessions": {},            # chat_id -> phiên /toolv2
    "poll_count": 0,
    "total_bytes": 0,
}
SAVED_KEYS = TABLE_KEYS + ("lightning", "subscribers", "table_of", "sessions")
HISTORY_LIMIT = 500


def table_state(table):
    return _state if table == "speed" else _state[table]


def table_of(chat_id):
    return _state["table_of"].get(chat_id, "speed")


# ================== STATE ==================
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for key in SAVED_KEYS:
            if key in data:
                _state[key] = data[key]
        _state["subscribers"] = set(_state["subscribers"])
        _state["lightning"] = {**new_table(), **_state["lightning"]}
        for key in ("table_of", "sessions"):     # JSON đổi chat_id thành chuỗi
            _state[key] = {int(k): v for k, v in _state[key].items()}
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
            # Lightning: hệ số của lá sét trúng vào tay thắng (bàn thường không có)
            multiplier = d["result"].get("maxMultiplierBaseGame") or 1
            rounds.append((int(ts.timestamp()), code, round_code, multiplier))
    return sorted(rounds)


def parse_fallback(data):
    rounds = []
    for item in data["rounds"]:
        code = CODES.get(item.get("sector"))
        if code:
            ts = datetime.strptime(item["settled_at"], "%Y-%m-%d %H:%M:%S")
            rounds.append((int(ts.replace(tzinfo=timezone.utc).timestamp()), code, "", 1))
    return sorted(rounds)


async def fetch(session, source, table="speed"):
    url, parse = {
        "casinoscores": (PRIMARY_URL.format(game=TABLES[table]["game"]), parse_primary),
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
    log.info(f"fetch table={table} source={source} time={took:.2f}s size={len(body)}B rounds={len(rounds)}")
    return rounds


def new_session():
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT),
        headers={"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"},
    )


# ================== MESSAGE ==================
def add_history(st, ts, code):
    if ts - st["history_ts"] > CATCHUP_WINDOW:
        st["history"] = []      # đứt quãng lâu: cầu cũ không còn liên quan
    st["history"] = (st["history"] + [code])[-HISTORY_LIMIT:]
    st["history_ts"] = ts


def level_line(table, conf):
    name = soicau.level(conf)
    live = table_state(table)["levels"].get(name, [0, 0])
    hit, total = (a + b for a, b in zip(TABLES[table]["levels"][name], live))
    filled = round(conf / 10)
    return (
        f"🔥 <b>Độ tự tin: {conf}% ({name})</b> {'▰' * filled}{'▱' * (10 - filled)}\n"
        f"📈 Thực tế mức {name}: đúng <b>{hit / total * 100:.1f}%</b> ({hit}/{total} ván)"
    )


def rate_line(st):
    total = st["wins"] + st["losses"]
    if not total:
        return "🏆 Thành tích: chưa có ván nào để tính"
    recent = st["recent"]
    banker, n = st["always_b"]
    return (
        f"🏆 Thành tích: đúng {st['wins']}/{total} "
        f"({st['wins'] / total * 100:.1f}%, không tính hòa)\n"
        + (f"So sánh: luôn đánh B đúng {banker / n * 100:.1f}% ({n} ván)\n" if n else "")
        + f"{len(recent)} ván gần nhất: đúng {sum(recent)}/{len(recent)}"
    )


def build_message(table, source, check_line=""):
    st = table_state(table)
    seq = st["history"]
    pred, reason, conf = st["last_prediction"], st["last_reason"], st["last_conf"]
    if not pred or not reason or conf is None:
        pred, reason, conf = soicau.predict(seq, st["picks"])
    code = f" ({st['round_code']})" if st["round_code"] else ""
    return (
        f"🎰 <b>{TABLES[table]['name']}</b>  <i>({source})</i>\n"
        f"Kết quả mới: <b>{seq[-1]}</b> - MÃ VÁN HIỆN TẠI: <b>#{st['round_no']}</b>{code}\n"
        f"20 ván: <code>{''.join(seq[-20:])}</code>\n\n"
        f"{check_line}"
        f"🎯 <b>Dự đoán ván tới: {pred}</b> - MÃ VÁN TIẾP THEO: "
        f"<b>#{st['round_no'] + 1}</b>\n"
        f"{level_line(table, conf)}\n"
        f"Lý do: {reason}\n\n"
        f"{rate_line(st)}\n"
        f"⚠️ Độ tự tin là mức các công thức đồng ý với nhau, không phải xác suất thắng."
    )


# ================== BROADCAST ==================
async def send_one(app, chat_id, text, markup=None):
    for attempt in range(1, 4):
        try:
            await app.bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup
            )
            return
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TimedOut as e:
            # Tin có thể đã đến Telegram, gửi lại sẽ bị trùng
            log.warning(f"Gửi quá hạn {chat_id}: {e}")
            return
        except Forbidden:
            _state["subscribers"].discard(chat_id)
            _state["sessions"].pop(chat_id, None)
            save_state()
            return
        except NetworkError as e:
            log.warning(f"Gửi lỗi {chat_id} (lần {attempt}): {e}")
            await asyncio.sleep(attempt)
        except Exception as e:
            log.warning(f"Gửi lỗi {chat_id}: {e}")
            return
    log.error(f"Bỏ tin cho {chat_id} sau 3 lần thử")


# ================== PHIÊN /toolv2 ==================
def skip_button(round_no):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⏭ Tôi không đặt ván này", callback_data=f"skip:{round_no}")]]
    )


def settle_sessions(table, result, multiplier, lost_track):
    """Chốt các cược đang chờ của bàn này. Trả về {chat_id: dòng kết quả}."""
    round_no = table_state(table)["round_no"]
    lines = {}
    for chat_id, session in _state["sessions"].items():
        bet = session["pending"]
        if not bet or bet["table"] != table:
            continue
        if lost_track or bet["round_no"] != round_no:
            session["pending"] = None
            lines[chat_id] = (
                "⚠️ Bot bị lỡ ván nên cược vừa rồi không được tính. "
                "Nếu số dư thật khác, dùng /doitien."
            )
        else:
            lines[chat_id] = toolv2.settle(session, result, multiplier)
    return lines


def session_messages(table, settled, bettable):
    """
    {chat_id: (tin, nút)} cho các phiên: gợi ý ván tiếp (nếu còn kịp đặt), kết quả
    ván trước, số dư. Phiên chạm chốt lời/dừng lỗ thì kết thúc luôn.
    """
    next_round = table_state(table)["round_no"] + 1
    messages = {}
    for chat_id, session in list(_state["sessions"].items()):
        result = settled.get(chat_id)
        done = toolv2.finished(session) if result else None
        if done:
            del _state["sessions"][chat_id]
            messages[chat_id] = (f"{result}\n{done}\n{toolv2.summary(session)}", None)
            continue
        parts, markup = [], None
        if bettable and session["table"] == table:
            parts.append(toolv2.offer(session, next_round))
            markup = skip_button(next_round)
        if result:
            parts.append(result)
        if parts:
            parts.append(toolv2.balance_line(session))
            messages[chat_id] = ("\n\n".join(parts), markup)
    return messages


# ================== MONITOR ==================
def is_seen(st, ts):
    # Hai nguồn có thể lệch nhau 1-2s; hai ván thật cách nhau >= 20s
    return any(abs(ts - seen) <= 3 for seen in st["seen"])


async def process_rounds(app, rounds, source, table="speed"):
    st = table_state(table)
    st["last_source"] = source

    first_run = not st["seen"]
    if first_run:
        # Lần chạy đầu: coi các ván cũ là đã xử lý, chỉ gửi ván mới nhất
        st["seen"] = [ts for ts, *_ in rounds[:-1]]
        st["last_prediction"] = None
    if not st["history"]:
        for ts, code, *_ in rounds:
            if is_seen(st, ts):
                add_history(st, ts, code)
    cutoff = time.time() - CATCHUP_WINDOW

    for ts, latest, round_code, multiplier in rounds:
        if is_seen(st, ts):
            continue
        lost_track = ts - st["history_ts"] > CATCHUP_WINDOW
        st["seen"] = sorted(st["seen"] + [ts])[-200:]
        add_history(st, ts, latest)
        st["round_no"] += 1
        st["round_code"] = round_code
        settled = settle_sessions(table, latest, multiplier, lost_track)
        # Chỉ gợi ý cược khi đây là ván mới nhất và người chơi còn kịp đặt
        bettable = ts == rounds[-1][0] and time.time() - ts <= TABLES[table]["bet_window"]
        # Người đang có phiên /toolv2 không nhận thêm tin thông báo thường
        in_session = set(_state["sessions"])
        tips = session_messages(table, settled, bettable)
        if ts < cutoff and not first_run:
            # Quá cũ để gửi bù; dự đoán đã lưu không còn khớp ván kế tiếp
            st["last_prediction"] = None
            if tips:
                save_state()
                await asyncio.gather(*(send_one(app, c, *tip) for c, tip in tips.items()))
            continue

        check_line = ""
        last_pred = st["last_prediction"]
        if last_pred:
            if latest == "T":
                verdict = "🟰 HÒA (không tính)"
            else:
                won = last_pred == latest
                st["wins" if won else "losses"] += 1
                st["recent"] = (st["recent"] + [int(won)])[-20:]
                banker, n = st["always_b"]
                st["always_b"] = [banker + (latest == "B"), n + 1]
                if st["last_conf"] is not None:
                    name = soicau.level(st["last_conf"])
                    hit, total = st["levels"].get(name, [0, 0])
                    st["levels"][name] = [hit + won, total + 1]
                verdict = "✅ ĐÚNG" if won else "❌ SAI"
            check_line = (
                f"📊 Dự đoán trước: <b>{last_pred}</b> → "
                f"Kết quả: <b>{latest}</b> → {verdict}\n\n"
            )
        pred, reason, conf = soicau.predict(st["history"], st["picks"])
        st["last_prediction"], st["last_reason"], st["last_conf"] = pred, reason, conf
        st["picks"] = (st["picks"] + [pred])[-10:]
        st["last_result"] = latest
        msg = build_message(table, source, check_line)
        save_state()   # ghi trước khi gửi để khởi động lại không gửi trùng

        log.info(f"Ván mới: {latest} (table={table}, source={source}, trễ={time.time() - ts:.1f}s)")
        await asyncio.gather(
            *(send_one(app, c, *tip) for c, tip in tips.items()),
            *(
                send_one(app, c, msg) for c in list(_state["subscribers"])
                if table_of(c) == table and c not in in_session
            ),
        )


async def monitor_loop(app, table="speed"):
    log.info(f"Monitor {table} bắt đầu (interval={POLL_INTERVAL}s, state={STATE_FILE})")
    errors = 0
    async with new_session() as session:
        while True:
            started = time.monotonic()
            try:
                try:
                    rounds, source = await fetch(session, "casinoscores", table), "casinoscores"
                    errors = 0
                except Exception as e:
                    errors += 1
                    log.warning(f"fetch table={table} source=casinoscores lỗi ({errors}): {type(e).__name__} {e}")
                    if errors < 3 or table != "speed":
                        raise
                    rounds, source = await fetch(session, "ioscout"), "ioscout"
                await process_rounds(app, rounds, source, table)
            except Exception as e:
                log.error(f"monitor {table}: {type(e).__name__} {e}")
            # Backoff tối đa 10s; ván lỡ trong lúc lỗi được gửi bù
            delay = min(POLL_INTERVAL * max(1, errors), 10)
            await asyncio.sleep(max(0.2, delay - (time.monotonic() - started)))


# ================== HANDLERS ==================
async def cmd_ai(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return
    key = os.getenv("OPENAI_API_KEY", "").strip()
    owner = os.getenv("AI_USER_ID", "").strip()
    if not key or not owner:
        await msg.reply_text("AI chưa được cấu hình.")
        return
    if msg.chat.type != "private" or str(update.effective_user.id) != owner:
        await msg.reply_text("Chỉ chủ bot được dùng /ai trong chat riêng.")
        return
    question = " ".join(ctx.args or []).strip()
    if not question or len(question) > 1500:
        await msg.reply_text("Dùng /ai kèm câu hỏi tối đa 1500 ký tự. Câu hỏi sẽ được gửi tới OpenAI.")
        return
    now = time.monotonic()
    if now < ctx.user_data.get("ai_next", 0):
        await msg.reply_text("Vui lòng đợi 15 giây giữa hai câu hỏi.")
        return
    ctx.user_data["ai_next"] = now + 15
    payload = {
        "model": os.getenv("OPENAI_MODEL") or "gpt-4.1-mini",
        "instructions": "Trả lời ngắn gọn bằng tiếng Việt. Bạn không có dữ liệu trực tiếp của bot. Không bịa kết quả hoặc khẳng định có thể dự đoán chắc chắn ván bài.",
        "input": question, "store": False, "max_output_tokens": 500,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
            async with session.post(
                "https://api.openai.com/v1/responses", json=payload,
                headers={"Authorization": f"Bearer {key}"}, allow_redirects=False,
            ) as response:
                response.raise_for_status()
                data = await response.json()
        answer = "\n".join(
            part["text"] for item in data.get("output", [])
            for part in item.get("content", []) if part.get("type") == "output_text"
        ).strip()
    except aiohttp.ClientResponseError as error:
        answer = f"OpenAI trả về lỗi {error.status}. Kiểm tra khóa API, mô hình và hạn mức."
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        answer = "Không nhận được phản hồi từ OpenAI. Vui lòng thử lại sau."
    await msg.reply_text(answer[:2000] or "AI chưa có câu trả lời.", disable_web_page_preview=True)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎰 <b>Bot theo dõi Baccarat</b> (Speed A, Lightning)\n\n"
        "/toolv2 — Phiên có quản lý vốn: gợi ý cược, chốt lời, dừng lỗ\n"
        "/doitien — Đổi số vốn\n"
        "/von — Xem vốn của phiên\n"
        "/dung — Dừng phiên\n"
        "/ban — Chọn bàn\n"
        "/subscribe — Bật thông báo tự động\n"
        "/unsubscribe — Tắt thông báo\n"
        "/predict — Dự đoán thủ công\n"
        "/congthuc — Xem phiếu từng công thức soi cầu\n"
        "/status — Xem trạng thái\n"
        "/debug — Kiểm tra nguồn dữ liệu\n"
        "/ai câu hỏi — Gửi tới OpenAI (chủ bot, chat riêng)\n\n"
        f"Chat ID: <code>{update.effective_chat.id}</code>",
        parse_mode="HTML",
    )


async def cmd_subscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    _state["subscribers"].add(chat_id)
    save_state()
    await update.message.reply_text(
        f"✅ Đã bật thông báo tự động bàn {TABLES[table_of(chat_id)]['name']}.\n"
        f"Bot kiểm tra mỗi {POLL_INTERVAL:.0f}s, sẽ gửi ngay khi có ván mới. Đổi bàn: /ban"
    )


async def cmd_unsubscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _state["subscribers"].discard(update.effective_chat.id)
    save_state()
    await update.message.reply_text("🔕 Đã tắt thông báo.")


async def cmd_predict(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    table = table_of(update.effective_chat.id)
    st = table_state(table)
    if not st["history"]:
        await update.message.reply_text("Không có dữ liệu.")
        return
    await update.message.reply_text(build_message(table, st["last_source"]), parse_mode="HTML")


async def cmd_formulas(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    table = table_of(update.effective_chat.id)
    st = table_state(table)
    votes = soicau.analyse(st["history"])
    if not votes:
        await update.message.reply_text("Không có dữ liệu.")
        return
    lines = [
        f"{name}: <b>{pick or '—'}</b>"
        + (f"  (đúng {hit}/{total} = {hit / total * 100:.0f}%)" if total else "")
        for name, pick, hit, total in votes
    ]
    await update.message.reply_text(
        f"🧮 <b>Công thức soi cầu {TABLES[table]['name']}, ván #{st['round_no'] + 1}</b>\n"
        + "\n".join(lines)
        + f"\n\n— là chưa có tín hiệu. Điểm tính trên {soicau.WEIGHT_WINDOW} ván gần nhất.",
        parse_mode="HTML",
    )


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    table = table_of(chat_id)
    st = table_state(table)
    sub = "Bật" if chat_id in _state["subscribers"] else "Tắt"
    avg_kb = (_state["total_bytes"] / max(1, _state["poll_count"])) / 1024
    await update.message.reply_text(
        f"📊 Trạng thái:\n"
        f"Bàn: <b>{TABLES[table]['name']}</b>\n"
        f"Kết quả cuối: <b>{st['last_result'] or '—'}</b>\n"
        f"Dự đoán trước: <b>{st['last_prediction'] or '—'}</b>\n"
        f"{rate_line(st)}\n"
        f"Nguồn: <b>{st['last_source'] or '—'}</b>\n"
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
        for source, table in (("casinoscores", "speed"), ("casinoscores", "lightning"), ("ioscout", "speed")):
            started = time.monotonic()
            try:
                rounds = await fetch(session, source, table)
                lines.append(
                    f"{source} {table}: OK {time.monotonic() - started:.2f}s, "
                    f"ván cuối cách đây {time.time() - rounds[-1][0]:.0f}s"
                )
            except Exception as e:
                lines.append(f"{source} {table}: lỗi {type(e).__name__} {e}")
    await update.message.reply_text("\n".join(lines))


# ---------- /toolv2 ----------
async def ask_capital(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.chat_data["ask_capital"] = True
    await update.message.reply_text(
        "💵 Bạn có bao nhiêu vốn (kr)? Ví dụ: 100", reply_markup=ForceReply(selective=True)
    )


async def start_round(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text):
    """Bắt đầu phiên mới với số vốn trong `text`."""
    amount = toolv2.parse_amount(text)
    if amount is None:
        ctx.chat_data["ask_capital"] = True
        await update.message.reply_text(
            f"Nhập một số từ {toolv2.MIN_CAPITAL} trở lên, ví dụ: 100",
            reply_markup=ForceReply(selective=True),
        )
        return
    ctx.chat_data.pop("ask_capital", None)
    chat_id = update.effective_chat.id
    table = table_of(chat_id)
    _state["sessions"][chat_id] = session = toolv2.new_session(amount, table)
    save_state()
    await update.message.reply_text(
        toolv2.intro(session, TABLES[table]["name"]), parse_mode="HTML"
    )


async def cmd_toolv2(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.args:
        await start_round(update, ctx, "".join(ctx.args))
    elif update.effective_chat.id in _state["sessions"]:
        await cmd_von(update, ctx)
    else:
        await ask_capital(update, ctx)


async def cmd_doitien(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.args:
        await start_round(update, ctx, "".join(ctx.args))
    else:
        await ask_capital(update, ctx)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.message and ctx.chat_data.get("ask_capital"):
        await start_round(update, ctx, update.message.text)


async def cmd_von(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    session = _state["sessions"].get(update.effective_chat.id)
    if not session:
        await update.message.reply_text("Chưa có phiên nào. Gõ /toolv2 để bắt đầu.")
        return
    await update.message.reply_text(
        toolv2.status(session, TABLES[session["table"]]["name"]), parse_mode="HTML"
    )


async def cmd_dung(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.chat_data.pop("ask_capital", None)
    session = _state["sessions"].pop(update.effective_chat.id, None)
    if not session:
        await update.message.reply_text("Không có phiên nào đang chạy.")
        return
    save_state()
    await update.message.reply_text(f"⏹ Đã dừng phiên.\n{toolv2.summary(session)}")


def table_buttons(current):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"{'✅ ' if key == current else ''}{cfg['name']} ({cfg['pace']})",
            callback_data=f"ban:{key}",
        )]
        for key, cfg in TABLES.items()
    ])


async def cmd_ban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Chọn bàn cho /subscribe, /predict và /toolv2:",
        reply_markup=table_buttons(table_of(update.effective_chat.id)),
    )


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat_id = update.effective_chat.id
    action, _, value = query.data.partition(":")
    session = _state["sessions"].get(chat_id)
    if action == "ban" and value in TABLES:
        _state["table_of"][chat_id] = value
        if session:
            session["table"] = value     # cược đang chờ vẫn chốt ở bàn cũ
        save_state()
        text = f"Đã chọn {TABLES[value]['name']}."
        if session:
            side = toolv2.TABLE_RULES[value]["side"]
            text += f" Phiên /toolv2 từ giờ đặt {side} ở bàn này."
            if toolv2.TABLE_RULES[value]["fee"]:
                text += " Bàn này thu phí 20% mỗi cược."
        await query.answer()
        await query.edit_message_text(text)
    elif action == "skip":
        bet = session and session["pending"]
        if bet and str(bet["round_no"]) == value:
            session["pending"] = None
            save_state()
            await query.answer("Đã bỏ ván này, vốn giữ nguyên.")
            await query.edit_message_reply_markup(None)
        else:
            await query.answer(
                "Ván này đã chốt. Nếu số dư thật khác, dùng /doitien.", show_alert=True
            )
    else:
        await query.answer()


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error(f"telegram: {type(ctx.error).__name__} {ctx.error}")


# ================== MAIN ==================
async def start_monitor(app):
    app.bot_data["monitors"] = [asyncio.create_task(monitor_loop(app, t)) for t in TABLES]


async def stop_monitor(app):
    for task in app.bot_data["monitors"]:
        task.cancel()


def add_handlers(app):
    for name, handler in (
        ("start", cmd_start), ("subscribe", cmd_subscribe), ("unsubscribe", cmd_unsubscribe),
        ("predict", cmd_predict), ("congthuc", cmd_formulas), ("status", cmd_status),
        ("debug", cmd_debug), ("toolv2", cmd_toolv2), ("doitien", cmd_doitien),
        ("von", cmd_von), ("dung", cmd_dung), ("ban", cmd_ban),
    ):
        app.add_handler(CommandHandler(name, handler))
    app.add_handler(CommandHandler("ai", cmd_ai, block=False))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)


def main():
    load_state()
    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(start_monitor)
        .post_stop(stop_monitor)
        .build()
    )
    add_handlers(app)

    log.info(f"Bot chạy (poll {POLL_INTERVAL}s)...")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
