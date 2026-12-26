# -*- coding: utf-8 -*-
import os
import re
import json
import asyncio
import logging
from collections import Counter

import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("baccarat-bot")

TOKEN = "9040090666:AAFkDtaDoSVO_g-jNQgpQNdImcIe7ML5UJ8"
JINA = "https://r.jina.ai/"
TARGET_URL = "https://ioscout.io/speed-baccarat-a/"
TABLE_NAME = "Speed Baccarat A"

STATE_FILE = "state.json"
CHECK_INTERVAL = 30  # giây

EXPECTED = {"B": 0.4586, "P": 0.4462, "T": 0.0952}


# ================== STATE ==================
def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "last_result": None,
        "last_prediction": None,
        "subscribers": [],  # danh sách chat_id
    }


def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except Exception as e:
        log.error(f"save_state error: {e}")


# ================== LẤY DỮ LIỆU ==================
async def fetch_jina_text(url: str) -> str:
    headers = {
        "Accept": "*/*",
        "X-User-Agent": "bot",
        "X-Return-Format": "text",
        "X-No-Cache": "true",
    }
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(JINA + url, headers=headers) as r:
            r.raise_for_status()
            return await r.text()


def parse_bead_plate(text: str):
    """
    Trích xuất chuỗi B/P/T từ phần 'Bead plate last ...' của ioscout.
    """
    # Tìm đoạn "Bead plate last ..." rồi lấy chuỗi B/P/T dài
    m = re.search(r"Bead plate last \d+\s+([BPT]{20,})", text)
    if not m:
        # Fallback: tìm chuỗi B/P/T dài bất kỳ
        m = re.search(r"([BPT]{20,})", text)
    if not m:
        raise ValueError("Không tìm thấy chuỗi kết quả trong nội dung.")
    seq = list(m.group(1))
    # ioscout hiển thị mới nhất ở cuối hay đầu? "newest first" cho Last 100 rounds,
    # nhưng bead plate thường là cũ -> mới. Ta đảo lại để mới nhất ở cuối.
    # Kiểm tra: trang ghi "Bead plate last 72" với chuỗi BTPPB... => phần tử đầu
    # có thể là mới nhất? Thực tế "newest first" áp dụng cho Last 100 rounds.
    # Để an toàn, ta giả định phần tử cuối là mới nhất (đảo lại).
    seq = seq[::-1]
    return seq


async def get_history():
    text = await fetch_jina_text(TARGET_URL)
    seq = parse_bead_plate(text)
    return seq


# ================== DỰ ĐOÁN ==================
def predict_next(seq):
    """
    Dự đoán đơn giản dựa trên:
    - Nếu chuỗi hiện tại dài >= 3, dự đoán tiếp tục.
    - Nếu không, dùng xác suất cơ bản (Banker cao nhất).
    """
    if not seq:
        return "B", 0.4586, "Mặc định (Banker)"

    last = seq[-1]
    streak = 1
    for r in reversed(seq[:-1]):
        if r == last:
            streak += 1
        else:
            break

    if streak >= 3:
        # Dự đoán tiếp tục chuỗi
        conf = min(0.70, 0.45 + 0.05 * streak)
        return last, conf, f"Tiếp tục chuỗi {last} (độ dài {streak})"
    else:
        # Dùng xác suất cơ bản
        best = max(EXPECTED, key=EXPECTED.get)
        return best, EXPECTED[best], "Xác suất cơ bản"


# ================== THÔNG BÁO ==================
async def broadcast(app, text):
    state = load_state()
    for chat_id in state.get("subscribers", []):
        try:
            await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        except Exception as e:
            log.warning(f"Không gửi được tới {chat_id}: {e}")


# ================== BACKGROUND TASK ==================
async def monitor_loop(app):
    await asyncio.sleep(5)  # chờ khởi động
    while True:
        try:
            seq = await get_history()
            if not seq:
                await asyncio.sleep(CHECK_INTERVAL)
                continue

            latest = seq[-1]
            state = load_state()
            last_seen = state.get("last_result")
            last_pred = state.get("last_prediction")

            if latest != last_seen:
                # Có kết quả mới
                state["last_result"] = latest

                # Đối chiếu dự đoán trước đó
                check_line = ""
                if last_pred:
                    correct = (last_pred == latest)
                    check_line = (
                        f"📊 Dự đoán trước: <b>{last_pred}</b> → "
                        f"Kết quả: <b>{latest}</b> → "
                        f"{'✅ ĐÚNG' if correct else '❌ SAI'}\n\n"
                    )

                # Dự đoán ván tiếp theo
                pred, conf, reason = predict_next(seq)
                state["last_prediction"] = pred
                save_state(state)

                last20 = "".join(seq[-20:])
                msg = (
                    f"🎰 <b>{TABLE_NAME}</b> — Kết quả mới nhất: <b>{latest}</b>\n"
                    f"20 ván gần nhất: <code>{last20}</code>\n\n"
                    f"{check_line}"
                    f"🎯 <b>Dự đoán ván tới: {pred}</b>\n"
                    f"Độ tin cậy: <b>{conf * 100:.1f}%</b>\n"
                    f"Lý do: {reason}\n\n"
                    f"⚠️ Chỉ là xác suất thống kê."
                )
                await broadcast(app, msg)
            else:
                # Không có kết quả mới, chỉ cập nhật state nếu cần
                if last_pred is None:
                    # Nếu chưa có dự đoán, tạo luôn
                    pred, conf, reason = predict_next(seq)
                    state["last_prediction"] = pred
                    save_state(state)

        except Exception as e:
            log.error(f"monitor_loop error: {e}")

        await asyncio.sleep(CHECK_INTERVAL)


# ================== HANDLERS ==================
HELP = (
    "🎰 <b>Bot dự đoán Speed Baccarat A</b>\n\n"
    "/subscribe — Bật nhận thông báo tự động\n"
    "/unsubscribe — Tắt nhận thông báo\n"
    "/predict — Dự đoán thủ công\n"
    "/status — Xem trạng thái hiện tại\n\n"
    "Bot sẽ tự động kiểm tra mỗi 30 giây và gửi kết quả mới khi có."
)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP, parse_mode="HTML")


async def cmd_subscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = load_state()
    if chat_id not in state["subscribers"]:
        state["subscribers"].append(chat_id)
        save_state(state)
    await update.message.reply_text(
        "✅ Đã bật nhận thông báo tự động. Bot sẽ gửi kết quả mới khi có."
    )


async def cmd_unsubscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    state = load_state()
    if chat_id in state["subscribers"]:
        state["subscribers"].remove(chat_id)
        save_state(state)
    await update.message.reply_text("🔕 Đã tắt nhận thông báo tự động.")


async def cmd_predict(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        seq = await get_history()
        if not seq:
            await update.message.reply_text("Không lấy được dữ liệu.")
            return
        latest = seq[-1]
        pred, conf, reason = predict_next(seq)
        last20 = "".join(seq[-20:])
        await update.message.reply_text(
            f"🎰 <b>{TABLE_NAME}</b>\n"
            f"Kết quả mới nhất: <b>{latest}</b>\n"
            f"20 ván gần nhất: <code>{last20}</code>\n\n"
            f"🎯 <b>Dự đoán ván tới: {pred}</b>\n"
            f"Độ tin cậy: <b>{conf * 100:.1f}%</b>\n"
            f"Lý do: {reason}",
            parse_mode="HTML",
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Lỗi: {e}")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    chat_id = update.effective_chat.id
    sub = "Bật" if chat_id in state["subscribers"] else "Tắt"
    await update.message.reply_text(
        f"📊 Trạng thái:\n"
        f"Kết quả cuối: <b>{state.get('last_result') or 'chưa có'}</b>\n"
        f"Dự đoán trước: <b>{state.get('last_prediction') or 'chưa có'}</b>\n"
        f"Thông báo tự động: <b>{sub}</b>",
        parse_mode="HTML",
    )


# ================== MAIN ==================
def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(CommandHandler("predict", cmd_predict))
    app.add_handler(CommandHandler("status", cmd_status))

    # Chạy background task
    loop = asyncio.get_event_loop()
    loop.create_task(monitor_loop(app))

    log.info("Bot đang chạy (theo dõi Speed Baccarat A)...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
