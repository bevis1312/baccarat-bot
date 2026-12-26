# -*- coding: utf-8 -*-
"""
Bộ công thức soi cầu Baccarat.

Mỗi công thức nhận chuỗi B/P (đã bỏ hòa) và trả về "B", "P" hoặc None (không có tín hiệu).
predict() cho tất cả công thức bỏ phiếu; công thức nào đoán đúng nhiều trong các ván
gần đây thì phiếu nặng hơn.
"""
import re
from functools import lru_cache

WEIGHT_WINDOW = 40      # số ván gần nhất dùng để chấm điểm từng công thức


def other(side):
    return "P" if side == "B" else "B"


def columns(road):
    """Big Road: mỗi cột là một chuỗi cùng cửa."""
    return [m.group() for m in re.finditer(r"B+|P+", road)]


# ================== 3 BẢNG CẦU PHỤ ==================
def derived_road(road, offset):
    """
    Bảng cầu phụ suy ra từ Big Road, "R" (đỏ) hoặc "X" (xanh).
    offset 1 = Big Eye Boy, 2 = Small Road, 3 = Cockroach Road.
    """
    marks = []
    lengths = []
    last = ""
    for side in road:
        if side == last:
            lengths[-1] += 1
        else:
            lengths.append(1)
            last = side
        col, row = len(lengths) - 1, lengths[-1] - 1
        if row == 0:
            if col <= offset:
                continue
            red = lengths[col - 1] == lengths[col - 1 - offset]
        else:
            if col < offset:
                continue
            red = lengths[col - offset] != row
        marks.append("R" if red else "X")
    return "".join(marks)


def expected_color(marks):
    """Màu tiếp theo theo xu hướng của chính bảng phụ: bệt thì theo, đảo thì đảo."""
    if len(marks) < 3:
        return None
    if marks[-1] == marks[-2]:
        return marks[-1]
    if marks[-2] != marks[-3]:
        return "X" if marks[-1] == "R" else "R"
    return None


def ask_road(road, offset):
    """"Hỏi đường": thử thêm B và P, chọn cửa cho ra đúng màu đang chờ."""
    color = expected_color(derived_road(road, offset))
    if not color:
        return None
    now = len(derived_road(road, offset))
    fits = [
        side for side in "BP"
        if len(marks := derived_road(road + side, offset)) > now and marks[-1] == color
    ]
    return fits[0] if len(fits) == 1 else None


def big_eye(road):
    return ask_road(road, 1)


def small_road(road):
    return ask_road(road, 2)


def cockroach(road):
    return ask_road(road, 3)


# ================== CẦU TRÊN BIG ROAD ==================
def cau_bet(road):
    runs = columns(road)
    return road[-1] if runs and len(runs[-1]) >= 3 else None


def cau_be_bet(road):
    """Bệt đã dài từ 5 ván: đánh bẻ."""
    runs = columns(road)
    return other(road[-1]) if runs and len(runs[-1]) >= 5 else None


def cau_nhip(pattern):
    """Cầu theo nhịp lặp độ dài cột, ví dụ (1,) là 1-1, (2,) là 2-2, (1, 2) là 1-2."""
    def formula(road):
        lengths = [len(c) for c in columns(road)]
        if not lengths:
            return None
        done, cur = lengths[:-1], lengths[-1]
        need = max(2 * len(pattern), 3 if len(pattern) == 1 else 2)
        if len(done) < need:
            return None
        for shift in range(len(pattern)):
            cycle = pattern[shift:] + pattern[:shift]
            expected = [cycle[i % len(cycle)] for i in range(need + 1)]
            if done[-need:] == expected[:need] and cur <= expected[need]:
                return road[-1] if cur < expected[need] else other(road[-1])
        return None
    return formula


def cau_lap_cot(road):
    """Cột hiện tại đi giống độ dài cột cách nó 2 cột (cùng cửa)."""
    lengths = [len(c) for c in columns(road)]
    if len(lengths) < 5 or lengths[-3] != lengths[-5]:
        return None
    if lengths[-1] < lengths[-3]:
        return road[-1]
    return other(road[-1]) if lengths[-1] == lengths[-3] else None


# ================== THỐNG KÊ ==================
def mau(size):
    """Sau đoạn `size` ván giống hiện tại, trong lịch sử cửa nào ra nhiều hơn."""
    def formula(road):
        if len(road) <= size:
            return None
        tail = road[-size:]
        after = [road[i + size] for i in range(len(road) - size) if road[i:i + size] == tail]
        b, p = after.count("B"), after.count("P")
        if len(after) < 3 or b == p:
            return None
        return "B" if b > p else "P"
    return formula


def nghieng(window):
    def formula(road):
        part = road[-window:]
        b, p = part.count("B"), part.count("P")
        if len(part) < window or b == p:
            return None
        return "B" if b > p else "P"
    return formula


FORMULAS = [
    ("Big Eye Boy", big_eye),
    ("Small Road", small_road),
    ("Cockroach Road", cockroach),
    ("Cầu bệt", cau_bet),
    ("Bẻ bệt", cau_be_bet),
    ("Cầu 1-1", cau_nhip((1,))),
    ("Cầu 2-2", cau_nhip((2,))),
    ("Cầu 3-3", cau_nhip((3,))),
    ("Cầu 1-2", cau_nhip((1, 2))),
    ("Cầu 1-3", cau_nhip((1, 3))),
    ("Cầu 2-3", cau_nhip((2, 3))),
    ("Cầu lặp cột", cau_lap_cot),
    ("Mẫu 2 ván", mau(2)),
    ("Mẫu 3 ván", mau(3)),
    ("Mẫu 4 ván", mau(4)),
    ("Mẫu 5 ván", mau(5)),
    ("Nghiêng 10 ván", nghieng(10)),
    ("Nghiêng 30 ván", nghieng(30)),
]


# ================== BỎ PHIẾU ==================
@lru_cache(maxsize=4096)
def signals(road):
    return tuple(formula(road) for _, formula in FORMULAS)


def scores(road):
    """[đúng, số lần có tín hiệu] của từng công thức trong WEIGHT_WINDOW ván gần nhất."""
    result = [[0, 0] for _ in FORMULAS]
    for i in range(max(1, len(road) - WEIGHT_WINDOW), len(road)):
        for score, pick in zip(result, signals(road[:i])):
            if pick:
                score[0] += pick == road[i]
                score[1] += 1
    return result


def analyse(seq):
    """Phiếu của từng công thức cho ván tiếp: (tên, cửa, đúng, tổng)."""
    road = "".join(r for r in seq if r != "T")
    if not road:
        return []
    return [
        (name, pick, hit, total)
        for (name, _), pick, (hit, total) in zip(FORMULAS, signals(road), scores(road))
    ]


def predict(seq):
    """Trả về (cửa dự đoán, lý do)."""
    votes = [v for v in analyse(seq) if v[1]]
    if not votes:
        return "B", "Chưa đủ dữ liệu soi cầu, chọn cửa Banker"
    power = {"B": 0.0, "P": 0.0}
    backers = {"B": [], "P": []}
    for name, pick, hit, total in votes:
        rate = (hit + 2) / (total + 4)             # ít dữ liệu thì kéo về 50%
        weight = max(rate - 0.4, 0.02) ** 2        # công thức đang đúng nặng phiếu hơn hẳn
        power[pick] += weight
        backers[pick].append((weight, name, hit, total))
    pick = "B" if power["B"] >= power["P"] else "P"
    best = ", ".join(
        f"{name} (đúng {hit}/{total})" if total else name
        for _, name, hit, total in sorted(backers[pick], reverse=True)[:3]
    )
    share = power[pick] / (power["B"] + power["P"]) * 100
    return pick, (
        f"{len(backers['B'])} công thức chọn B, {len(backers['P'])} chọn P; "
        f"phe {pick} chiếm {share:.0f}% điểm. Mạnh nhất: {best}"
    )
