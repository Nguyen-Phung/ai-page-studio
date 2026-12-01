"""Flat vector-style icons drawn with Pillow, chosen from the meaning of a scene's sentence."""
import math
import re
import unicodedata

from PIL import Image, ImageDraw, ImageFilter

YELLOW, WHITE, DARK = "#FFD66B", "#F4F8FF", "#0B1D3A"

# name -> keywords (accent-free, lowercase). More keyword hits win.
KEYWORDS = {
    "chat": ["prompt", "hoi", "cau hoi", "tro chuyen", "chat", "tra loi", "yeu cau", "hoi thoai", "nhac"],
    "code": ["code", "ma nguon", "lap trinh", "ham", "claude.md", "repo", "developer", "coding"],
    "terminal": ["lenh", "terminal", "dong lenh", "cli", "chay", "cai dat"],
    "document": ["tai lieu", "van ban", "noi dung", "tep", "file", "viet", "ghi", "huong dan", "bao cao"],
    "image": ["anh", "hinh", "hinh anh", "image", "thiet ke", "ve"],
    "video": ["video", "phim", "clip", "quay"],
    "bulb": ["y tuong", "meo", "goi y", "nho", "ghi nho", "hieu", "vi du", "sang tao"],
    "check": ["kiem tra", "buoc", "xac nhan", "duyet", "danh sach", "hoan thanh", "dung"],
    "gear": ["cau hinh", "thiet lap", "tuy chinh", "quy uoc", "quy tac", "cai", "moi truong", "cong cu"],
    "search": ["tim", "nguon", "tra cuu", "nghien cuu", "tham khao", "tim kiem"],
    "lock": ["bao mat", "rieng tu", "quyen", "an toan", "khoa", "mat khau"],
    "rocket": ["nhanh", "tang", "hieu qua", "bat dau", "tu dong", "nang cao", "nang suat"],
    "clock": ["thoi gian", "phut", "gio", "moi ngay", "tiet kiem", "lich"],
    "folder": ["thu muc", "du an", "luu", "tep tin", "kho"],
    "warning": ["luu y", "gioi han", "can than", "loi", "sai", "rui ro", "khong nen", "tranh"],
    "target": ["muc tieu", "ro rang", "cu the", "tap trung", "chinh xac"],
    "sparkle": ["ai", "thong minh", "moi", "tinh nang", "tao"],
    "book": ["hoc", "huong dan", "kien thuc", "bai hoc", "doc", "sach", "ghi chu"],
    "chart": ["ket qua", "so lieu", "tang truong", "hieu suat", "do luong", "phan tich", "thong ke"],
    "globe": ["web", "trang web", "internet", "mang", "truc tuyen", "ngon ngu", "dich", "toan cau"],
    "question": ["tai sao", "lam sao", "la gi", "cach nao", "the nao", "sao"],
    "heart": ["thich", "yeu", "theo doi", "cam on", "chia se"],
    "bookmark": ["luu lai", "danh dau", "nho luu"],
    "bell": ["thong bao", "nhac nho", "canh bao som"],
}
NAMES = list(KEYWORDS)


def plain(text: str) -> str:
    text = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return "".join(c for c in text if not unicodedata.combining(c))


def rank_icons(text: str, index: int = 0) -> list[tuple[str, int]]:
    """Every icon ordered by how well it matches this sentence, with its keyword score."""
    words = " " + re.sub(r"[^a-z0-9. ]", " ", plain(text)) + " "
    scores = {name: sum(f" {key} " in words or (len(key) > 3 and key in words) for key in keys)
              for name, keys in KEYWORDS.items()}
    ranked = sorted(NAMES, key=lambda n: (-scores[n], (NAMES.index(n) - index * 5) % len(NAMES)))
    return [(name, scores[name]) for name in ranked]


def pick_icon_sets(texts: list[str], support: int = 2) -> list[list[str]]:
    """For each sentence: the icon that matches it best, plus a couple of related ones so the illustration can
    show the idea instead of a single symbol. The lead icon never repeats two scenes in a row."""
    sets, previous = [], None
    for index, text in enumerate(texts):
        ranked = rank_icons(text, index)
        lead = next(name for name, _ in ranked if name != previous)
        rest = [name for name, _ in ranked if name != lead][:support]
        sets.append([lead] + rest)
        previous = lead
    return sets


# Where a cute face sits on the icons that have a natural body for it (x, y in the 100-unit grid).
FACES = {"bulb": (50, 42), "folder": (50, 64), "heart": (50, 42), "bell": (50, 52), "bookmark": (50, 36),
         "globe": (50, 50), "chat": (50, 41)}


def _draw(name: str, accent: str, k: float, face: bool = True) -> Image.Image:
    """Draw on a 100-unit grid scaled by k with 2x supersampling; returns RGBA of size 100*k."""
    s = 2
    size = int(100 * k * s)
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(image)
    u = k * s

    def p(*points):
        return [(x * u, y * u) for x, y in points]

    def box(x0, y0, x1, y1):
        return (x0 * u, y0 * u, x1 * u, y1 * u)

    def line(points, width, color):
        pts = p(*points)
        d.line(pts, fill=color, width=int(width * u), joint="curve")
        for x, y in pts:
            r = width * u / 2
            d.ellipse((x - r, y - r, x + r, y + r), fill=color)

    if name == "chat":
        d.rounded_rectangle(box(10, 14, 90, 68), radius=16 * u, fill=accent)
        d.polygon(p((28, 64), (28, 88), (54, 64)), fill=accent)
        if not face:
            for x in (32, 50, 68):
                d.ellipse(box(x - 5.5, 35.5, x + 5.5, 46.5), fill=WHITE)
    elif name == "code":
        line([(36, 26), (12, 50), (36, 74)], 10, WHITE)
        line([(64, 26), (88, 50), (64, 74)], 10, WHITE)
        line([(57, 20), (43, 80)], 9, accent)
    elif name == "document":
        d.rounded_rectangle(box(20, 8, 80, 92), radius=9 * u, fill=WHITE)
        for y, end in ((30, 66), (46, 66), (62, 66), (78, 50)):
            line([(32, y), (end, y)], 6, accent)
    elif name == "image":
        d.rounded_rectangle(box(8, 18, 92, 82), radius=12 * u, fill=WHITE)
        d.ellipse(box(60, 28, 78, 46), fill=YELLOW)
        d.polygon(p((14, 76), (38, 46), (54, 64), (64, 54), (86, 76)), fill=accent)
    elif name == "video":
        d.rounded_rectangle(box(8, 20, 92, 80), radius=16 * u, fill=accent)
        d.polygon(p((42, 36), (42, 64), (68, 50)), fill=WHITE)
    elif name == "bulb":
        for angle in range(-60, 61, 30):
            a = math.radians(angle - 90)
            line([(50 + 36 * math.cos(a), 40 + 36 * math.sin(a)), (50 + 46 * math.cos(a), 40 + 46 * math.sin(a))], 5, YELLOW)
        d.ellipse(box(24, 16, 76, 68), fill=YELLOW)
        d.rounded_rectangle(box(38, 68, 62, 80), radius=5 * u, fill=WHITE)
        d.rounded_rectangle(box(42, 82, 58, 91), radius=4 * u, fill=WHITE)
    elif name == "check":
        d.rounded_rectangle(box(14, 10, 86, 90), radius=11 * u, fill=WHITE)
        for y in (30, 50, 70):
            d.ellipse(box(24, y - 7, 38, y + 7), fill=accent)
            line([(45, y), (74, y)], 6, "#A9C4E8")
    elif name == "gear":
        points = []
        for tooth in range(8):
            base = math.radians(tooth * 45)
            for offset, radius in ((-13, 30), (-9, 44), (9, 44), (13, 30)):
                a = base + math.radians(offset)
                points.append((50 + radius * math.cos(a), 50 + radius * math.sin(a)))
        d.polygon(p(*points), fill=accent)
        d.ellipse(box(22, 22, 78, 78), fill=accent)
        d.ellipse(box(38, 38, 62, 62), fill=(0, 0, 0, 0))
    elif name == "search":
        d.ellipse(box(12, 12, 66, 66), fill=(255, 255, 255, 60), outline=WHITE, width=int(9 * u))
        line([(58, 58), (88, 88)], 13, accent)
    elif name == "lock":
        d.arc(box(30, 10, 70, 58), 180, 360, fill=WHITE, width=int(9 * u))
        line([(34.5, 34), (34.5, 48)], 9, WHITE)
        line([(65.5, 34), (65.5, 48)], 9, WHITE)
        d.rounded_rectangle(box(20, 42, 80, 90), radius=10 * u, fill=accent)
        d.ellipse(box(43, 56, 57, 70), fill=WHITE)
        d.rectangle(box(47, 66, 53, 80), fill=WHITE)
    elif name == "rocket":
        d.polygon(p((42, 68), (50, 96), (58, 68)), fill=YELLOW)
        d.polygon(p((36, 50), (18, 74), (38, 66)), fill=accent)
        d.polygon(p((64, 50), (82, 74), (62, 66)), fill=accent)
        d.polygon(p((50, 4), (66, 28), (66, 70), (34, 70), (34, 28)), fill=WHITE)
        d.ellipse(box(42, 30, 58, 46), fill=accent)
    elif name == "clock":
        d.ellipse(box(10, 10, 90, 90), fill=WHITE, outline=accent, width=int(7 * u))
        line([(50, 50), (50, 26)], 7, DARK)
        line([(50, 50), (68, 60)], 7, accent)
    elif name == "folder":
        d.rounded_rectangle(box(8, 18, 44, 40), radius=7 * u, fill=accent)
        d.rounded_rectangle(box(8, 30, 92, 84), radius=9 * u, fill=accent)
        d.rounded_rectangle(box(8, 42, 92, 84), radius=9 * u, fill="#EAF3FF")
    elif name == "terminal":
        d.rounded_rectangle(box(8, 16, 92, 84), radius=11 * u, fill=DARK, outline=WHITE, width=int(5 * u))
        line([(24, 36), (40, 50), (24, 64)], 7, accent)
        line([(48, 66), (70, 66)], 7, WHITE)
    elif name == "warning":
        d.polygon(p((50, 10), (94, 86), (6, 86)), fill=YELLOW)
        line([(50, 38), (50, 60)], 8, DARK)
        d.ellipse(box(44.5, 68, 55.5, 79), fill=DARK)
    elif name == "target":
        for radius, color in ((40, WHITE), (28, accent), (16, WHITE), (7, accent)):
            d.ellipse(box(50 - radius, 50 - radius, 50 + radius, 50 + radius), fill=color)
        line([(50, 50), (84, 16)], 6, YELLOW)
        d.polygon(p((88, 8), (86, 26), (72, 14)), fill=YELLOW)
    elif name == "heart":
        d.ellipse(box(14, 18, 54, 58), fill="#FF7AA8")
        d.ellipse(box(46, 18, 86, 58), fill="#FF7AA8")
        d.polygon(p((17, 47), (83, 47), (50, 88)), fill="#FF7AA8")
        d.ellipse(box(24, 26, 34, 36), fill="#FFC2D6")
    elif name == "bookmark":
        d.polygon(p((26, 8), (74, 8), (74, 92), (50, 72), (26, 92)), fill=accent)
        d.rectangle(box(26, 8, 74, 16), fill=WHITE)
    elif name == "bell":
        d.pieslice(box(24, 14, 76, 66), 180, 360, fill=YELLOW)
        d.rectangle(box(24, 40, 76, 72), fill=YELLOW)
        d.polygon(p((14, 80), (86, 80), (76, 68), (24, 68)), fill=YELLOW)
        d.ellipse(box(42, 78, 58, 94), fill=accent)
        d.ellipse(box(44, 6, 56, 18), fill=YELLOW)
    elif name == "question":
        d.ellipse(box(8, 8, 92, 92), fill=accent)
        d.arc(box(33, 22, 67, 54), 180, 360, fill=WHITE, width=int(9 * u))
        d.arc(box(33, 22, 67, 54), 0, 80, fill=WHITE, width=int(9 * u))
        line([(56, 50), (50, 60)], 9, WHITE)
        d.ellipse(box(44, 68, 56, 80), fill=WHITE)
    elif name == "book":
        d.polygon(p((8, 22), (48, 30), (48, 88), (8, 80)), fill=WHITE)
        d.polygon(p((92, 22), (52, 30), (52, 88), (92, 80)), fill=accent)
        for y in (42, 54, 66):
            line([(16, y), (40, y + 3)], 4, accent)
            line([(60, y + 3), (84, y)], 4, WHITE)
    elif name == "chart":
        d.rounded_rectangle(box(12, 54, 32, 88), radius=4 * u, fill=accent)
        d.rounded_rectangle(box(40, 36, 60, 88), radius=4 * u, fill=YELLOW)
        d.rounded_rectangle(box(68, 14, 88, 88), radius=4 * u, fill="#FF9DB8")
        line([(8, 92), (92, 92)], 5, WHITE)
    elif name == "globe":
        d.ellipse(box(10, 10, 90, 90), fill="#7CC4FF")
        d.ellipse(box(32, 10, 68, 90), outline=WHITE, width=int(4 * u))
        line([(10, 50), (90, 50)], 4, WHITE)
        line([(18, 30), (82, 30)], 3.5, WHITE)
        line([(18, 70), (82, 70)], 3.5, WHITE)
    else:  # sparkle
        d.polygon(p((50, 4), (60, 40), (96, 50), (60, 60), (50, 96), (40, 60), (4, 50), (40, 40)), fill=YELLOW)
        d.polygon(p((80, 6), (84, 18), (96, 22), (84, 26), (80, 38), (76, 26), (64, 22), (76, 18)), fill=WHITE)
    if face and name in FACES:
        fx, fy = FACES[name]
        for dx in (-9, 9):
            d.ellipse(box(fx + dx - 3.2, fy - 3.2, fx + dx + 3.2, fy + 3.2), fill=DARK)
        d.arc(box(fx - 5.5, fy - 1, fx + 5.5, fy + 9), 20, 160, fill=DARK, width=max(1, int(2.2 * u)))
        for dx in (-17, 17):
            d.ellipse(box(fx + dx - 4.5, fy + 3, fx + dx + 4.5, fy + 8), fill=(255, 140, 170, 200))
    return image.resize((int(100 * k), int(100 * k)), Image.Resampling.LANCZOS)


def _grow(mask: Image.Image, radius: float) -> Image.Image:
    """Cheap morphological dilation: blur, then threshold low so the shape expands by roughly `radius` px."""
    return mask.filter(ImageFilter.GaussianBlur(radius / 2.4)).point(lambda v: 255 if v > 6 else 0)


def icon(name: str, size: int, accent: str, sticker: bool = False, face: bool = True) -> Image.Image:
    """RGBA icon of size x size. With sticker=True it gets a dark outline, a white border and a soft shadow
    (the canvas grows by 12% per side to hold them), like the die-cut stickers of Japanese stationery."""
    art = _draw(name, accent, size / 100, face)
    if not sticker:
        return art
    pad = round(size * .12)
    canvas = Image.new("RGBA", (size + 2 * pad, size + 2 * pad), (0, 0, 0, 0))
    mask = Image.new("L", canvas.size, 0)
    mask.paste(art.getchannel("A"), (pad, pad))
    outline, border = max(3, size // 45), max(5, size // 22)
    shadow = Image.new("RGBA", canvas.size, (30, 42, 58, 0))
    shadow.putalpha(_grow(mask, outline + border).filter(ImageFilter.GaussianBlur(size / 30)).point(lambda v: v // 4))
    canvas.alpha_composite(shadow, (0, size // 40))
    for radius, color in ((outline + border, WHITE), (outline, DARK)):
        layer = Image.new("RGBA", canvas.size, color)
        layer.putalpha(_grow(mask, radius))
        canvas.alpha_composite(layer)
    canvas.alpha_composite(art, (pad, pad))
    return canvas
