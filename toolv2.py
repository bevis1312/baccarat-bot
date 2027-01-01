# -*- coding: utf-8 -*-
"""
/toolv2: quản lý vốn theo phiên.

Không công thức nào đoán trước được ván bài, nên công cụ này không cố đoán: nó luôn
đặt cửa mất ít nhất, cược một mức cố định và tự dừng khi chốt lời hoặc dừng lỗ.
Không gấp thếp, không all in.
"""
import re

MIN_CAPITAL = 20
STAKE_SHARE = 0.05       # mỗi ván cược 5% vốn ban đầu
TAKE_PROFIT = 0.20       # lãi 20% thì dừng
STOP_LOSS = 0.30         # lỗ 30% thì dừng

SIDE_NAMES = {"B": "Banker", "P": "Player"}
# Xác suất của bài Baccarat 8 bộ (%)
ODDS = {"B": 45.86, "P": 44.62, "T": 9.52}
TABLE_RULES = {
    # side: cửa mất ít nhất; fee: phí thêm trên mỗi cược;
    # loss: số kr mất trung bình cho mỗi 100 kr bỏ ra
    "speed": {"side": "B", "fee": 0.0, "loss": 1.06},
    # Lightning Baccarat: phí 20%, RTP công bố Player 98.76% > Banker 98.59%
    "lightning": {"side": "P", "fee": 0.2, "loss": 1.24},
}


def parse_amount(text):
    """"100", "100kr", "1.000", "99,5" -> số; None nếu không hợp lệ."""
    t = text.strip().lower().replace("kr", "").replace(" ", "")
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", t):
        t = re.sub(r"[.,]", "", t)      # dấu phân cách hàng nghìn
    if not re.fullmatch(r"\d+([.,]\d{1,2})?", t):
        return None
    value = float(t.replace(",", "."))
    return value if MIN_CAPITAL <= value <= 10_000_000 else None


def money(value):
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def signed(value):
    return ("+" if value > 0 else "") + money(value)


def new_session(capital, table):
    return {
        "start": capital, "balance": capital, "table": table,
        "stake": max(1, int(capital * STAKE_SHARE)),
        "pending": None,        # cược đang chờ kết quả
        "wins": 0, "losses": 0, "ties": 0,
    }


def limits(session):
    """(mức chốt lời, mức dừng lỗ) theo số dư."""
    start = session["start"]
    return round(start * (1 + TAKE_PROFIT), 2), round(start * (1 - STOP_LOSS), 2)


def payout(table, side, stake, result, multiplier=1):
    """Tiền lãi (+) hoặc lỗ (-) của một cược, đã trừ phí."""
    rules = TABLE_RULES[table]
    fee = stake * rules["fee"]
    if result == "T":
        return round(-fee, 2)                   # hòa trả lại tiền cược; giả định phí không được trả
    if result != side:
        return round(-stake - fee, 2)
    pays = 0.95 if side == "B" else 1          # Banker chỉ được gợi ý ở bàn speed
    return round(stake * pays * multiplier - fee, 2)


def settle(session, result, multiplier=1):
    """Chốt cược đang chờ. Trả về dòng mô tả kết quả."""
    bet, session["pending"] = session["pending"], None
    change = payout(bet["table"], bet["side"], session["stake"], result, multiplier)
    session["balance"] = round(session["balance"] + change, 2)
    if result == "T":
        session["ties"] += 1
        verdict = "🟰 HÒA"
    elif result == bet["side"]:
        session["wins"] += 1
        verdict = "✅ THẮNG" + (f" x{multiplier}" if multiplier > 1 else "")
    else:
        session["losses"] += 1
        verdict = "❌ THUA"
    return f"Ván #{bet['round_no']}: đặt {bet['side']}, ra {result} → {verdict} {signed(change)} kr"


def finished(session):
    """Thông báo kết thúc nếu đã chạm chốt lời hoặc dừng lỗ, ngược lại None."""
    take, stop = limits(session)
    if session["balance"] >= take:
        return "🎉 <b>Đạt mục tiêu chốt lời, kết thúc phiên.</b> Rút tiền và nghỉ."
    if session["balance"] <= stop:
        return "🛑 <b>Chạm mức dừng lỗ, kết thúc phiên.</b> Đừng cố gỡ."
    return None


def offer(session, round_no):
    """Đặt cược cho ván `round_no` và trả về lời gợi ý."""
    table = session["table"]
    rules = TABLE_RULES[table]
    side = rules["side"]
    other = "P" if side == "B" else "B"
    session["pending"] = {"table": table, "round_no": round_no, "side": side}
    fee = session["stake"] * rules["fee"]
    extra = f" + phí {money(fee)} kr" if fee else ""
    tie = "mất phí" if fee else "trả lại tiền"
    return (
        f"👉 <b>ĐẶT {money(session['stake'])} kr vào {side} ({SIDE_NAMES[side]})</b>{extra} — ván #{round_no}\n"
        f"Thắng {ODDS[side]:.1f}% · Thua {ODDS[other]:.1f}% · Hòa {ODDS['T']:.1f}% ({tie})"
    )


def balance_line(session):
    take, stop = limits(session)
    return (
        f"💰 Vốn <b>{money(session['balance'])} kr</b> "
        f"({signed(session['balance'] - session['start'])}) · dừng ở {money(take)} hoặc {money(stop)}"
    )


def summary(session):
    return (
        f"📒 {money(session['start'])} → {money(session['balance'])} kr "
        f"({signed(session['balance'] - session['start'])}) · thắng {session['wins']}, "
        f"thua {session['losses']}, hòa {session['ties']}"
    )


def intro(session, table_name):
    table = session["table"]
    rules = TABLE_RULES[table]
    side, stake = rules["side"], session["stake"]
    take, stop = limits(session)
    fee_line = ""
    if rules["fee"]:
        paid = stake * (1 + rules["fee"])
        fee_line = (
            f"• Bàn này thu phí 20%: mỗi ván bỏ ra {money(paid)} kr. Thắng không trúng lá sét chỉ lãi "
            f"{money(payout(table, side, stake, side))} kr, thua mất {money(paid)} kr.\n"
        )
    return (
        f"✅ <b>Toolv2 — vốn {money(session['start'])} kr</b> · {table_name}\n"
        f"• Mỗi ván đặt cố định <b>{money(stake)} kr</b> vào <b>{side}</b> ({SIDE_NAMES[side]}). "
        "Không gấp thếp, không all in.\n"
        f"• Tự dừng khi vốn lên <b>{money(take)} kr</b> (chốt lời) hoặc xuống "
        f"<b>{money(stop)} kr</b> (dừng lỗ).\n"
        f"{fee_line}"
        "⚠️ Không công thức nào đoán trước được ván bài nên không thể chắc lãi. "
        f"{side} chỉ là cửa mất ít nhất: đường dài mất khoảng {rules['loss']} kr cho mỗi 100 kr bỏ ra.\n\n"
        "Gợi ý đầu tiên đến khi ván đang chơi kết thúc.\n"
        "/von xem vốn · /doitien đổi vốn · /dung dừng · /ban đổi bàn"
    )


def status(session, table_name):
    return (
        f"{balance_line(session)}\n"
        f"{table_name} · {money(session['stake'])} kr/ván\n"
        f"Thắng {session['wins']} · thua {session['losses']} · hòa {session['ties']}\n"
        "/doitien đổi vốn · /dung dừng"
    )
