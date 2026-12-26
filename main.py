# -*- coding: utf-8 -*-
"""
Bot theo dõi Speed Baccarat A.
- Fetch trực tiếp ioscout.io qua curl_cffi (vượt Cloudflare), fallback Jina.
- Poll 5s/lần, phát hiện ván mới, gửi thông báo ngay.
- Đối chiếu dự đoán trước (ĐÚNG/SAI) + dự đoán ván tiếp.
"""
import os
import re
import asyncio
import logging

import aiohttp
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    HAS_CURL = True
except ImportError:
    HAS_CURL = False
    CurlAsyncSession = None

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("baccarat-bot")

TOKEN = "9040090666:AAFkDtaDoSVO_g-jNQgpQNdImcIe7ML5UJ8"
JINA = "https://r.jina.ai/"
TARGET_URL = "https://ioscout.io/speed-baccarat-a/"
TABLE_NAME = "Speed Baccarat A"

POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "5"))

_state = {
    "last_sig": None,          # signature 20 ván cuối để phát hiện ván mới
    "last_result": None,
    "last_prediction": None,
    "last_source": None,
    "subscribers": set(),
    "poll_count": 0,
    "total_bytes": 0,
}

_curl_session = None


# ================== FETCH ==================
async def _get_curl_session():
    global _curl_session
    if _curl_session is None and HAS_CURL:
        _curl_session = CurlAsyncSession(impersonate="chrome110")
    return _curl_session


async def fetch_direct(url: str):
    """Gọi trực tiếp ioscout.io qua curl_cffi."""
    if not HAS_CURL:
        raise RuntimeError("curl_cffi chưa cài")
    s = await _get_curl_session()
    r = await s.get(url, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    html = r.text
    size = len(html.encode("utf-8", errors="ignore"))
    return html, size


async def fetch_jina(url: str):
    """Fallback qua Jina Reader."""
    headers = {
        "Accept": "*/*",
        "X-User-Agent": "bot",
        "X-Return-Format": "text",
        "X-No-Cache": "true",
    }
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(JINA + url, headers=headers) as r:
            r.raise_for_status()
            text = await r.text()
            return text, len(text)


# ================== PARSE ==================
def parse_bead_plate(text: str):
    """
    Parse chuỗi B/P/T từ HTML ioscout hoặc text Jina.
    Ưu tiên khối .rgrid nếu có.
    """
    alt_map = {"Banker": "B", "Player": "P", "Tie": "T"}
    cls_map = {"banker": "B", "player": "P", "tie": "T"}

    # 1. Ưu tiên khối rgrid (chỉ lấy kết quả trong bảng bead plate)
    m = re.search(r'<div[^>]*class="[^"]*rgrid[^"]*"[^>]*>(.*?)</div>', text, re.S)
    if m:
        block = m.group(1)
        raw = re.findall(r'alt="(Player|Banker|Tie)"', block)
        if len(raw) >= 10:
            return [alt_map[x] for x in raw][::-1]
        raw = re.findall(r'class="[^"]*?\b(player|banker|tie)\b[^"]*"', block, re.I)
        if len(raw) >= 10:
            return [cls_map[x.lower()] for x in raw][::-1]

    # 2. alt= toàn trang (alt thường chỉ dùng cho kết quả)
    raw = re.findall(r'alt="(Player|Banker|Tie)"', text)
    if len(raw) >= 10:
        return [alt_map[x] for x in raw][::-1]

    # 3. Chuỗi B/P/T liền mạch (Jina text)
    m2 = re.search(r"([BPT]{20,})", text)
    if m2:
        return list(m2.group(1))[::-1]

    raise ValueError(f"Không parse được (len={len(text)}, has_rgrid={bool(m)})")


async def fetch_and_parse():
    errors = []
    try:
        html, size = await fetch_direct(TARGET_URL)
        seq = parse_bead_plate(html)
        return seq, "direct", size
    except Exception as e:
        errors.append(f"direct: {e}")

    try:
        text, size = await fetch_jina(TARGET_URL)
        seq = parse_bead_plate(text)
        return seq, "jina", size
    except Exception as e:
        errors.append(f"jina: {e}")

    raise RuntimeError(" | ".join(errors))


# ================== PREDICT ==================
def predict_next(seq):
    if not seq:
        return "B", 0.4586, "Mặc định"
    last = seq[-1]
    streak = 1
    for r in reversed(seq[:-1]):
        if r == last:
            streak += 1
        else:
            break
    if streak >= 3:
        conf = min(0.70, 0.45 + 0.05 * streak)
        return last, conf, f"Tiếp tục chuỗi {last} (độ dài {streak})"
    return "B", 0.4586, "Xác suất cơ bản"


# ================== BROADCAST ==================
async def broadcast(app, text):
    for chat_id in list(_state["subscribers"]):
        try:
            await app.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")
        except Exception as e:
            log.warning(f"Gửi lỗi {chat_id}: {e}")


# ================== MONITOR LOOP ==================
async def monitor_loop(app):
    await asyncio.sleep(3)
    log.info(f"Monitor bắt đầu (interval={POLL_INTERVAL}s)")
    consecutive_errors = 0

    while True:
        try:
            seq, source, size = await fetch_and_parse()
            consecutive_errors = 0
            _state["poll_count"] += 1
            _state["total_bytes"] += size

            if len(seq) < 20:
                log.warning(f"seq ngắn: {len(seq)}")
                await asyncio.sleep(POLL_INTERVAL)
                continue

            sig = "".join(seq[-20:])
            latest = seq[-1]

            if sig != _state["last_sig"]:
                _state["last_sig"] = sig
                _state["last_result"] = latest
                _state["last_source"] = source

                last_pred = _state["last_prediction"]
                check_line = ""
                if last_pred:
                    correct = (last_pred == latest)
                    check_line = (
                        f"📊 Dự đoán trước: <b>{last_pred}</b> → "
                        f"Kết quả: <b>{latest}</b> → "
                        f"{'✅ ĐÚNG' if correct else '❌ SAI'}\n\n"
                    )

                pred, conf, reason = predict_next(seq)
                _state["last_prediction"] = pred

                last20 = "".join(seq[-20:])
                msg = (
                    f"🎰 <b>{TABLE_NAME}</b>  <i>({source})</i>\n"
                    f"Kết quả mới: <b>{latest}</b>\n"
                    f"20 ván: <code>{last20}</code>\n\n"
                    f"{check_line}"
                    f"🎯 <b>Dự đoán ván tới: {pred}</b> ({conf * 100:.1f}%)\n"
                    f"Lý do: {reason}\n\n"
                    f"⚠️ Chỉ là xác suất."
                )
                log.info(f"Ván mới: {latest} (source={source}, size={size}B)")
                await broadcast(app, msg)

        except Exception as e:
            consecutive_errors += 1
            log.error(f"monitor error ({consecutive_errors}): {e}")
            if consecutive_errors > 5:
                log.warning("Tạm dừng 15s do lỗi liên tục")
                await asyncio.sleep(15)
                continue

        await asyncio.sleep(POLL_INTERVAL)


# ================== HANDLERS ==================
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"🎰 <b>Bot theo dõi {TABLE_NAME}</b>\n\n"
        "/subscribe — Bật thông báo tự động\n"
        "/unsubscribe — Tắt thông báo\n"
        "/predict — Dự đoán thủ công\n"
        "/status — Xem trạng thái\n"
        "/debug — Xem cấu trúc HTML",
        parse_mode="HTML",
    )


async def cmd_subscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _state["subscribers"].add(update.effective_chat.id)
    await update.message.reply_text(
        "✅ Đã bật thông báo tự động.\n"
        f"Bot kiểm tra mỗi {POLL_INTERVAL:.0f}s, sẽ gửi ngay khi có ván mới."
    )


async def cmd_unsubscribe(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    _state["subscribers"].discard(update.effective_chat.id)
    await update.message.reply_text("🔕 Đã tắt thông báo.")


async def cmd_predict(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        seq, source, size = await fetch_and_parse()
        if not seq:
            await update.message.reply_text("Không có dữ liệu.")
            return
        latest = seq[-1]
        pred, conf, reason = predict_next(seq)
        last20 = "".join(seq[-20:])
        await update.message.reply_text(
            f"🎰 <b>{TABLE_NAME}</b>  <i>({source})</i>\n"
            f"Kết quả mới: <b>{latest}</b>\n"
            f"20 ván: <code>{last20}</code>\n\n"
            f"🎯 <b>Dự đoán: {pred}</b> ({conf * 100:.1f}%)\n"
            f"Lý do: {reason}",
            parse_mode="HTML",
        )
    except Exception as e:
        safe = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await update.message.reply_text(f"❌ {safe}")


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    sub = "Bật" if chat_id in _state["subscribers"] else "Tắt"
    avg_kb = (_state["total_bytes"] / max(1, _state["poll_count"])) / 1024
    await update.message.reply_text(
        f"📊 Trạng thái:\n"
        f"Kết quả cuối: <b>{_state['last_result'] or '—'}</b>\n"
        f"Dự đoán trước: <b>{_state['last_prediction'] or '—'}</b>\n"
        f"Nguồn: <b>{_state['last_source'] or '—'}</b>\n"
        f"Thông báo: <b>{sub}</b>\n"
        f"Subscribers: <b>{len(_state['subscribers'])}</b>\n"
        f"Poll: <b>{_state['poll_count']}</b> lần\n"
        f"Kích thước TB: <b>{avg_kb:.1f} KB</b>\n"
        f"Tổng tải: <b>{_state['total_bytes'] / 1024 / 1024:.2f} MB</b>",
        parse_mode="HTML",
    )


async def cmd_debug(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        html, size = await fetch_direct(TARGET_URL)
        info = (
            f"direct OK: {size}B\n"
            f"has_rgrid: {'rgrid' in html}\n"
            f'has_alt_Banker: {"alt=\"Banker\"" in html}\n'
            f"has_Bead: {'bead plate' in html.lower()}\n"
            f"curl_cffi: {HAS_CURL}\n"
        )
        preview = html[:1200].replace("<", "&lt;").replace(">", "&gt;")
        await update.message.reply_text(
            f"<b>Debug direct:</b>\n<pre>{info}</pre>\n"
            f"<b>Preview:</b>\n<pre>{preview}</pre>",
            parse_mode="HTML",
        )
    except Exception as e:
        safe = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await update.message.reply_text(f"❌ direct: {safe}")


# ================== MAIN ==================
def main():
    log.info(f"curl_cffi available: {HAS_CURL}")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(CommandHandler("predict", cmd_predict))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("debug", cmd_debug))

    loop = asyncio.get_event_loop()
    loop.create_task(monitor_loop(app))

    log.info(f"Bot chạy (poll {POLL_INTERVAL}s)...")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
