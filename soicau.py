# -*- coding: utf-8 -*-
"""
Bộ công thức soi cầu Baccarat.

Mỗi công thức nhận chuỗi B/P (đã bỏ hòa) và trả về "B", "P" hoặc None (không có tín hiệu).
predict() cho tất cả công thức bỏ phiếu; công thức nào đoán đúng nhiều trong các ván
gần đây thì phiếu nặng hơn. Không công thức nào đếm cửa nào ra nhiều hơn, và một cửa
không được giữ quá MAX_HOLD ván nếu cầu không bệt.
"""
import re
from functools import lru_cache

WEIGHT_WINDOW = 20      # số ván gần nhất dùng để chấm điểm từng công thức
MAX_HOLD = 3            # số ván liền tối đa giữ một cửa khi không có bệt
PRIOR = 0.02            # điểm đệm: ít công thức có tín hiệu thì độ tự tin nằm gần 50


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


def road_nhip(offset, pattern):
    """Soi nhịp (1-1, 2-2, bệt...) ngay trên màu của bảng cầu phụ rồi hỏi đường."""
    color_formula = cau_nhip(pattern) if pattern else cau_bet

    def formula(road):
        marks = derived_road(road, offset).replace("R", "B").replace("X", "P")
        color = color_formula(marks) if marks else None
        if not color:
            return None
        color = "R" if color == "B" else "X"
        fits = [
            side for side in "BP"
            if len(new := derived_road(road + side, offset)) > len(marks) and new[-1] == color
        ]
        return fits[0] if len(fits) == 1 else None
    return formula


def ba_bang(road):
    """Ba bảng phụ cùng chỉ một cửa (ít nhất 2 bảng, không bảng nào ngược)."""
    picks = [p for p in (big_eye(road), small_road(road), cockroach(road)) if p]
    return picks[0] if len(picks) >= 2 and len(set(picks)) == 1 else None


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


# ================== MẪU LẶP ==================
def mau(size):
    """Lần gần nhất có đoạn `size` ván giống hiện tại, sau đó ra gì thì đánh nấy."""
    def formula(road):
        if len(road) <= size:
            return None
        at = road.rfind(road[-size:], 0, len(road) - 1)
        return road[at + size] if at >= 0 else None
    return formula


def chu_ky(period):
    """Cầu chu kỳ: các ván gần đây lặp lại đúng sau `period` ván (cầu ngang trên bảng hạt)."""
    def formula(road):
        check = max(4, period)
        if len(road) < check + period:
            return None
        if road[-check:] != road[-check - period:-period]:
            return None
        return road[-period]
    return formula


def doi_xung(half):
    """Cầu gương: đoạn mới đang soi ngược lại đoạn ngay trước."""
    def formula(road):
        # đã có `half` ván trước gương và half-1 ván sau gương
        if len(road) < 2 * half - 1:
            return None
        part = road[-(2 * half - 1):]
        before, after = part[:half], part[half:]
        if len(set(before)) == 1 or before[1:][::-1] != after:
            return None
        return before[0]
    return formula


def cau_nghieng_cot(side):
    """Cầu nghiêng: cửa `side` ra cặp/bệt, cửa kia chỉ ra đơn."""
    def formula(road):
        runs = columns(road)
        if len(runs) < 6:
            return None
        done = runs[-6:-1]
        mine = [len(c) for c in done if c[0] == side]
        theirs = [len(c) for c in done if c[0] != side]
        if not (min(mine) >= 2 and max(theirs) == 1):
            return None
        if road[-1] == side:
            return side if len(runs[-1]) < 2 else other(side)
        return side
    return formula


def cau_tang_dan(step):
    """Cầu bậc thang: độ dài cột tăng (+1) hoặc giảm (-1) đều."""
    def formula(road):
        lengths = [len(c) for c in columns(road)]
        if len(lengths) < 4:
            return None
        a, b, c, cur = lengths[-4:]
        target = c + step
        if b - a != step or c - b != step or target < 1 or cur > target:
            return None
        return road[-1] if cur < target else other(road[-1])
    return formula


def lap_cot_cach(gap):
    """Cột hiện tại đi giống cột cách nó `gap` cột."""
    def formula(road):
        lengths = [len(c) for c in columns(road)]
        if len(lengths) < 2 * gap + 1 or lengths[-gap - 1] != lengths[-2 * gap - 1]:
            return None
        cur, target = lengths[-1], lengths[-gap - 1]
        if cur > target:
            return None
        return road[-1] if cur < target else other(road[-1])
    return formula


FORMULAS = [
    ("Big Eye Boy", big_eye),
    ("Small Road", small_road),
    ("Cockroach Road", cockroach),
    ("3 bảng phụ đồng thuận", ba_bang),
    *[
        (f"{board} nhịp {label}", road_nhip(offset, pattern))
        for offset, board in ((1, "Big Eye"), (2, "Small"), (3, "Cockroach"))
        for label, pattern in (("bệt", None), ("1-1", (1,)), ("2-2", (2,)), ("1-2", (1, 2)))
    ],
    ("Cầu bệt", cau_bet),
    ("Bẻ bệt", cau_be_bet),
    *[
        ("Cầu " + "-".join(map(str, p * 2 if len(p) == 1 else p)), cau_nhip(p))
        for p in ((1,), (2,), (3,), (4,), (1, 2), (1, 3), (1, 4), (2, 3), (2, 4), (3, 4),
                  (1, 1, 2), (1, 2, 2), (1, 1, 3), (1, 3, 3), (1, 2, 3), (2, 2, 3))
    ],
    ("Cầu nghiêng B", cau_nghieng_cot("B")),
    ("Cầu nghiêng P", cau_nghieng_cot("P")),
    ("Bậc thang tăng", cau_tang_dan(1)),
    ("Bậc thang giảm", cau_tang_dan(-1)),
    ("Cầu lặp cột", cau_lap_cot),
    *[(f"Lặp cột cách {g}", lap_cot_cach(g)) for g in (3, 4)],
    *[(f"Gương {h}", doi_xung(h)) for h in (3, 4, 5)],
    *[(f"Chu kỳ {p}", chu_ky(p)) for p in range(2, 13)],
    *[(f"Mẫu {n} ván", mau(n)) for n in range(2, 8)],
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


def should_switch(road, pick, picks):
    """Lý do phải bỏ `pick`, hoặc None. `picks` là các dự đoán đã gửi, cũ -> mới."""
    if len(columns(road)[-1]) >= 3 and road[-1] == pick:
        return None                       # đang bệt đúng cửa này thì được theo
    if picks[-MAX_HOLD:] == [pick] * MAX_HOLD:
        return f"đã giữ {pick} {MAX_HOLD} ván mà cầu không bệt"
    if picks[-2:] == [pick] * 2 and road.endswith(other(pick) * 2):
        return f"giữ {pick} 2 ván nhưng {other(pick)} đang ra"
    return None


def level(confidence):
    return "CAO" if confidence >= 80 else "VỪA" if confidence >= 60 else "THẤP"


def predict(seq, picks=()):
    """
    Trả về (cửa dự đoán, lý do, độ tự tin 0-100).
    Độ tự tin là phần điểm phiếu đứng về cửa được chọn, KHÔNG phải xác suất thắng.
    """
    road = "".join(r for r in seq if r != "T")
    votes = [v for v in analyse(seq) if v[1]]
    if not votes:
        pick = other(road[-1]) if road else "B"
        return pick, "Chưa đủ dữ liệu soi cầu", 50
    power = {"B": 0.0, "P": 0.0}
    backers = {"B": [], "P": []}
    for name, pick, hit, total in votes:
        rate = (hit + 2) / (total + 4)             # ít dữ liệu thì kéo về 50%
        weight = max(rate - 0.4, 0.02) ** 2        # công thức đang đúng nặng phiếu hơn hẳn
        power[pick] += weight
        backers[pick].append((weight, name, hit, total))
    if power["B"] == power["P"]:
        pick = other(road[-1])
    else:
        pick = "B" if power["B"] > power["P"] else "P"
    switch = should_switch(road, pick, list(picks))
    if switch:
        pick = other(pick)
    confidence = round((power[pick] + PRIOR) / (power["B"] + power["P"] + 2 * PRIOR) * 100)
    best = ", ".join(
        f"{name} (đúng {hit}/{total})" if total else name
        for _, name, hit, total in sorted(backers[pick], reverse=True)[:3]
    )
    reason = f"{len(backers['B'])} công thức chọn B, {len(backers['P'])} chọn P"
    if switch:
        reason = f"Đổi sang {pick} vì {switch}. {reason}"
    return pick, reason + (f". Mạnh nhất phe {pick}: {best}" if best else ""), confidence
