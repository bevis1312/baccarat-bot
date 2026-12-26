# -*- coding: utf-8 -*-
import re
import asyncio
import logging
from collections import Counter, defaultdict

import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, ContextTypes,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("baccarat-bot")

TOKEN = "9040090666:AAFkDtaDoSVO_g-jNQgpQNdImcIe7ML5UJ8"
JINA = "https://r.jina.ai/"

# Slug thử theo thứ tự: ioscout -> trackrounds
HTML_SOURCES = [
    ("ioscout.io",      "https://ioscout.io/{slug}/"),
    ("trackrounds.com", "https://trackrounds.com/{slug}/"),
]

TABLES = {
    "speed-baccarat-a":       "Speed Baccarat A",
    "lightning-baccarat":     "Lightning Baccarat",
    "no-commission-baccarat": "No Commission Baccarat",
    "bac-bo":                 "Bac Bo",
    "dragon-tiger":           "Dragon Tiger",
}

USER_TABLES: dict[int, str] = {}
BUSY_USERS: set[int] = set()      # chống bấm trùng
SEEN_UPDATES: set[int] = set()    # chống xử lý lặp update_id

RESULTS = ["B", "P", "T"]
EXPECTED = {"B": 0.4586, "P": 0.4462, "T": 0.0952}


# ================== LẤY DỮ LIỆU ==================
async def jina_get_rgrid(target_url: str) -> str:
    """
    Gọi Jina Reader ở chế độ HTML, không cache, chỉ lấy khối .rgrid
    (Last 100 rounds / bead plate của đúng bàn).
    """
    headers = {
        "Accept": "*/*",
        "X-User-Agent": "bot",
        "X-Return-Format": "html",
        "X-No-Cache": "true",
        "X-Target-Selector": ".rgrid",
        "X-Wait-For-Selector": ".rgrid",
        "X-Timeout": "25",
    }
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(JINA + target_url, headers=headers) as r:
            r.raise_for_status()
            return await r.text()


def parse_rgrid_html(html: str):
    """
    Trích xuất chuỗi B/P/T CHỈ từ khối .rgrid.
    Yêu cầu thấy đúng các thẻ alt="Player|Banker|Tie".
    """
    mapping = {"Banker": "B", "Player": "P", "Tie": "T"}

    # Tìm khối rgrid (có thể Jina trả về div rgrid hoặc chỉ nội dung bên trong)
    m = re.search(r'<div[^>]*class="[^"]*rgrid[^"]*"[^>]*>(.*?)</div>', html, re.S)
    block = m.group(1) if m else html

    raw = re.findall(r'alt="(Player|Banker|Tie)"', block)
    if not raw:
        # Thử thuộc tính khác nếu trang đổi cấu trúc
        raw = re.findall(r'"(Player|Banker|Tie)"', block)

    if len(raw) < 10:
        raise ValueError(
            f"Không tìm thấy đủ kết quả trong .rgrid (chỉ thấy {len(raw)} kết quả)."
        )

    # Phần tử đầu tiên trong rgrid = ván mới nhất -> đảo lại cho mới nhất ở cuối
    seq = [mapping[x] for x in raw][::-1]
    latest = seq[-1]
    return seq, latest


async def get_table_history(slug: str):
    errors = []
    for name, tmpl in HTML_SOURCES:
        url = tmpl.format(slug=slug)
        try:
            html = await jina_get_rgrid(url)
            seq, latest = parse_rgrid_html(html)
            if seq:
                return seq, latest, name
        except Exception as e:
            errors.append(f"{name}: {e}")
    raise RuntimeError("Không lấy được dữ liệu: " + " | ".join(errors))


# ================== ANALYZER ==================
class BaccaratAnalyzer:
    def __init__(self, history):
        self.history = [r for r in history if r in RESULTS]

    def stats(self, window=100):
        h = self.history[-window:]
        c = Counter(h)
        n = len(h) or 1
        return {
            "total": len(h),
            "B": c["B"], "P": c["P"], "T": c["T"],
            "B_pct": c["B"] / n, "P_pct": c["P"] / n, "T_pct": c["T"] / n,
        }

    def current_streak(self):
        if not self.history:
            return None, 0
        last = self.history[-1]
        s = 1
        for r in reversed(self.history[:-1]):
            if r == last:
                s += 1
            else:
                break
        return last, s

    def markov(self, order=1, window=300):
        h = self.history[-window:]
        if len(h) <= order:
            return {r: 1 / 3 for r in RESULTS}
        trans = defaultdict(Counter)
        for i in range(order, len(h)):
            trans[tuple(h[i - order:i])][h[i]] += 1
        c = trans.get(tuple(h[-order:]), Counter())
        total = sum(c.values())
        return ({r: c[r] / total for r in RESULTS} if total
                else {r: 1 / 3 for r in RESULTS})

    def pattern_match(self, k=4, window=500):
        h = self.history[-window:]
        if len(h) <= k:
            return {}
        pattern = tuple(h[-k:])
        nxt = Counter()
        for i in range(len(h) - k):
            if tuple(h[i:i + k]) == pattern:
                nxt[h[i + k]] += 1
        total = sum(nxt.values())
        return {r: nxt[r] / total for r in RESULTS} if total else {}

    def detect_trend(self, window=30):
        h = self.history[-window:]
        if len(h) < 4:
            return "unknown"
        last, streak = self.current_streak()
        if streak >= 4:
            return f"bệt_{last} ({streak})"
        if all(h[i] != h[i + 1] for i in range(len(h) - 1)):
            return "cầu 1-1"
        if len(h) >= 4:
            pairs = [h[i:i + 2] for i in range(0, len(h) - 1, 2)]
            if all(len(p) == 2 and p[0] == p[1] for p in pairs):
                if all(pairs[i][0] != pairs[i + 1][0]
                       for i in range(len(pairs) - 1)):
                    return "cầu 2-2"
        if len(h) >= 6:
            triples = [h[i:i + 3] for i in range(0, len(h) - 2, 3)]
            if all(len(t) == 3 and t[0] == t[1] == t[2] for t in triples):
                if all(triples[i][0] != triples[i + 1][0]
                       for i in range(len(triples) - 1)):
                    return "cầu 3-3"
        return "khác"

    def predict(self, window=300):
        m1 = self.markov(1, window)
        m2 = self.markov(2, window)
        m3 = self.markov(3, window)
        pat = self.pattern_match(4, window)
        st_last, st_len = self.current_streak()
        st = self.stats(window)

        streak_scores = {r: 0.0 for r in RESULTS}
        if st_last and st_len >= 3:
            streak_scores[st_last] = min(0.70, 0.45 + 0.05 * st_len)

        dev = {r: EXPECTED[r] - st[f"{r}_pct"] for r in RESULTS}
        pos_total = sum(max(0, d) for d in dev.values()) or 1
        mr_scores = {r: max(0, dev[r]) / pos_total for r in RESULTS}
        freq_scores = {r: st[f"{r}_pct"] for r in RESULTS}

        weights = {
            "markov1": 0.20, "markov2": 0.15, "markov3": 0.10,
            "pattern": 0.25, "streak": 0.10, "mean_rev": 0.10, "freq": 0.10,
        }

        scores = {r: 0.0 for r in RESULTS}
        for r in RESULTS:
            scores[r] += weights["markov1"] * m1.get(r, 1 / 3)
            scores[r] += weights["markov2"] * m2.get(r, 1 / 3)
            scores[r] += weights["markov3"] * m3.get(r, 1 / 3)
            scores[r] += weights["pattern"] * (pat.get(r, 1 / 3) if pat else 1 / 3)
            scores[r] += weights["streak"] * streak_scores[r]
            scores[r] += weights["mean_rev"] * mr_scores[r]
            scores[r] += weights["freq"] * freq_scores[r]

        total = sum(scores.values()) or 1
        probs = {r: scores[r] / total for r in RESULTS}
        best = max(probs, key=probs.get)

        return {
            "prediction": best,
            "confidence": probs[best],
            "probabilities": probs,
            "details": {
                "streak": {"result": st_last, "length": st_len},
                "trend": self.detect_trend(),
            },
        }


def format_prediction(slug, seq, latest, p, source):
    name = TABLES.get(slug, slug)
    pr = p["probabilities"]
    last20 = "".join(seq[-20:])
    trend = p["details"]["trend"]
    streak = p["details"]["streak"]
    return (
        f"🎰 <b>{name}</b>  <i>(nguồn: {source})</i>\n"
        f"Tổng số ván lấy được: <b>{len(seq)}</b>\n"
        f"Kết quả mới nhất: <b>{latest}</b>\n"
        f"20 ván gần nhất: <code>{last20}</code>\n\n"
        f"🎯 <b>Dự đoán ván tới: {p['prediction']}</b>\n"
        f"Độ tin cậy: <b>{p['confidence'] * 100:.1f}%</b>\n\n"
        f"Xác suất:\n"
        f"• Banker (B): {pr['B'] * 100:.1f}%\n"
        f"• Player (P): {pr['P'] * 100:.1f}%\n"
        f"• Tie   (T): {pr['T'] * 100:.1f}%\n\n"
        f"📈 Cầu: {trend}\n"
        f"🔥 Chuỗi: {streak['result']} × {streak['length']}\n\n"
        f"⚠️ Chỉ là xác suất thống kê."
    )


# ================== HANDLERS ==================
HELP = (
    "🎰 <b>Bot dự đoán Baccarat</b>\n\n"
    "/chonban — Chọn bàn\n"
    "/du_doan — Dự đoán bàn đang chọn\n"
    "/ketqua — Xem kết quả gần nhất\n"
    "/ban — Xem bàn đang chọn"
)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP, parse_mode="HTML")


async def cmd_choose(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buttons = [
        [InlineKeyboardButton(name, callback_data=f"table:{slug}")]
        for slug, name in TABLES.items()
    ]
    await update.message.reply_text(
        "Chọn bàn:", reply_markup=InlineKeyboardMarkup(buttons)
    )


async def do_predict(chat_id, ctx: ContextTypes.DEFAULT_TYPE, slug: str):
    try:
        seq, latest, source = await get_table_history(slug)
        analyzer = BaccaratAnalyzer(seq)
        pred = analyzer.predict(window=min(300, len(seq)))
        await ctx.bot.send_message(
            chat_id,
            format_prediction(slug, seq, latest, pred, source),
            parse_mode="HTML",
        )
    except Exception as e:
        log.exception("do_predict error")
        safe = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await ctx.bot.send_message(
            chat_id,
            f"❌ Không lấy được dữ liệu bàn <b>{TABLES.get(slug, slug)}</b>.\n"
            f"Chi tiết: <code>{safe}</code>",
            parse_mode="HTML",
        )


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user_id = q.from_user.id
    data = q.data or ""

    if user_id in BUSY_USERS:
        await q.answer("⏳ Đang xử lý bàn trước, vui lòng đợi...", show_alert=False)
        return

    await q.answer()

    if not data.startswith("table:"):
        return
    slug = data.split(":", 1)[1]
    if slug not in TABLES:
        return

    USER_TABLES[user_id] = slug
    BUSY_USERS.add(user_id)
    try:
        await q.edit_message_text(
            f"⏳ Đang lấy dữ liệu mới nhất của bàn <b>{TABLES[slug]}</b>...",
            parse_mode="HTML",
        )
        await do_predict(q.message.chat_id, ctx, slug)
    finally:
        BUSY_USERS.discard(user_id)


async def cmd_predict(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id in BUSY_USERS:
        await update.message.reply_text("⏳ Đang xử lý, vui lòng đợi...")
        return
    slug = USER_TABLES.get(user_id)
    if not slug:
        await update.message.reply_text("Chưa chọn bàn. Dùng /chonban.")
        return
    BUSY_USERS.add(user_id)
    try:
        await do_predict(update.effective_chat.id, ctx, slug)
    finally:
        BUSY_USERS.discard(user_id)


async def cmd_result(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    slug = USER_TABLES.get(update.effective_user.id)
    if not slug:
        await update.message.reply_text("Chưa chọn bàn. Dùng /chonban.")
        return
    try:
        seq, latest, source = await get_table_history(slug)
        last20 = "".join(seq[-20:])
        await update.message.reply_text(
            f"🎰 <b>{TABLES[slug]}</b> ({source})\n"
            f"Tổng số ván: <b>{len(seq)}</b>\n"
            f"Mới nhất: <b>{latest}</b>\n"
            f"20 ván: <code>{last20}</code>",
            parse_mode="HTML",
        )
    except Exception as e:
        safe = str(e).replace("<", "&lt;").replace(">", "&gt;")
        await update.message.reply_text(f"❌ Lỗi: <code>{safe}</code>", parse_mode="HTML")


async def cmd_table(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    slug = USER_TABLES.get(update.effective_user.id)
    if slug:
        await update.message.reply_text(
            f"Bàn đang chọn: <b>{TABLES[slug]}</b>", parse_mode="HTML"
        )
    else:
        await update.message.reply_text("Chưa chọn bàn.")


# ================== MAIN ==================
def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("chonban", cmd_choose))
    app.add_handler(CommandHandler("du_doan", cmd_predict))
    app.add_handler(CommandHandler("ketqua", cmd_result))
    app.add_handler(CommandHandler("ban", cmd_table))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^table:"))

    log.info("Bot đang chạy trên Railway (đã bỏ qua tin nhắn cũ)...")
    # drop_pending_updates=True: xóa sạch hàng đợi tin nhắn cũ
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
