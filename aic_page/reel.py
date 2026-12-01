"""Japanese-style Reel renderer: pastel backgrounds, die-cut stickers with faces, telop-style captions.

Every frame is drawn, so each scene has its own moving illustration. Each post gets its own random "look"
(palette, background pattern, layouts, transitions) seeded by the post, so no two posts feel the same, and a
rebuild gives a new look.

Design rule: the caption is the only prose on screen. The illustration may carry short diagram labels - a few
words inside a chip or a card, never a sentence and never a repeat of the caption - because a diagram nobody
can read explains nothing. Those labels are checked against the post before they reach here (see
generation.sanitize_visuals). Nothing important sits above y=200, below y=1500 or far right (the Reels
interface covers those areas).
"""
import json
import math
import random
import re
from itertools import combinations
import subprocess
from functools import lru_cache
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .generation import WorkflowError
from .icons import NAMES as ICON_NAMES, icon, pick_icon_sets
from .poster import ROOT, bold_font
from .soundtrack import mix_soundtrack

W, H, FPS = 1080, 1920, 24
CAPTION_Y, CAPTION_H = 1120, 300
# The illustration frame, measured against everything else on screen: the presenter's alpha never reaches
# past x=530, the progress bar ends at y=132, the caption card starts at y=1121, and the Reels interface
# covers y<200 and y>1500. Nothing an illustration draws may leave this box.
ART_LEFT, ART_RIGHT, ART_TOP, ART_BOTTOM = 540, 1036, 240, 1090
HERO_X, HERO_Y = (ART_LEFT + ART_RIGHT) // 2, (ART_TOP + ART_BOTTOM) // 2 - 25
TEACHER_X, TEACHER_FEET, TEACHER_H = 316, 1516, 1046       # presenter stands on the left in a content scene
TEACHER_SOLO_X, TEACHER_SOLO_FEET, TEACHER_SOLO_H = 540, 1560, 1215   # centre stage for hook and call to action
MAX_SECONDS, MIN_SECONDS = 90, 3
TRANSITION = 8  # frames, centred on each scene boundary
CARD_MARGIN, CARD_PAD, CAPTION_LEAD = 48, 44, .08
NAVY, WHITE = "#1E2A3A", "#FFFFFF"
DEFAULT_CTA_VOICE = "Theo dõi trang để xem thêm mẹo dùng AI mỗi ngày. Nhớ lưu video này để dùng khi cần nhé."

# (background top, background bottom, accent, second accent, highlight) - deep studio blues that match the
# presenter artwork, so the character never looks pasted onto a foreign background.
PALETTES = [
    ("#050F2B", "#123A6B", "#42DCF6", "#7C9BFF", "#FFD66B"),
    ("#04162E", "#0B3A5E", "#5AA9FF", "#39E0C8", "#FFD66B"),
    ("#04202E", "#0A4A5C", "#39E0C8", "#42A6F6", "#FFE066"),
    ("#080F33", "#1E2F72", "#7C9BFF", "#42DCF6", "#FFD66B"),
    ("#061633", "#0E3A6B", "#42A6F6", "#8BE8FF", "#FFD66B"),
    ("#0A1330", "#23306E", "#8B9CFF", "#39E0C8", "#FFE066"),
]
PATTERNS = ["grid", "panels", "mixed", "plain"]
# Layouts that explain a specific idea; each needs labels, which the post has to justify.
DIAGRAMS = ["steps", "compare", "list", "meter", "note"]
# Symbol-only layouts, used when the slide is too abstract to diagram or its labels did not survive checking.
LAYOUTS = ["panel", "orbit"]
TRANSITIONS = ["dissolve", "push_up", "push_left", "zoom"]
MUTED = "#E86A7C"                    # the "not this way" half of a comparison
PROBE = ImageDraw.Draw(Image.new("RGB", (8, 8)))


@lru_cache(maxsize=8)
def artwork(name: str, height: int) -> Image.Image:
    """The page's own character art, cut out once and cached per size (resizing it per frame is far too slow)."""
    path = ROOT / "assets/mascot" / f"{name}.png"
    if not path.is_file():
        raise WorkflowError("mascot_missing")
    with Image.open(path) as source:
        art = source.convert("RGBA")
    return art.resize((max(1, round(art.width * height / art.height)), height), Image.Resampling.LANCZOS)


def video_scenes(title: str, slides: list[str], branding: dict, visuals: list[dict] | None = None) -> list[dict]:
    """Hook -> one scene per slide -> call to action. The voice reads exactly what the caption shows.

    `visuals` carries one checked drawing spec per slide; a slide without one keeps the symbol layout.
    """
    cta = branding.get("cta_voice") or DEFAULT_CTA_VOICE
    specs = visuals or []
    points = [{"kind": "point", "voice": text, "visual": specs[i] if i < len(specs) else {}}
              for i, text in enumerate(slides)]
    return [{"kind": "hook", "voice": title}] + points + [{"kind": "cta", "voice": cta}]


# Syllables that cannot end a caption page, because Vietnamese puts the thing they point at AFTER them. A
# page closing on one of these shows the viewer an unfinished thought and holds it there for a second or
# more - "Khóa học AI Agents Course của" waiting for "Hugging Face".
#
# The list is deliberately short. Vietnamese writes each syllable separately, so a syllable that is a
# preposition on its own is often the second half of an ordinary word: "tại" ends "hiện tại", "ra" ends
# "tạo ra", "được" ends "thu được. Flagging those would move a syllable out of the middle of a word and
# break the caption worse than the problem it set out to fix. A syllable belongs here only when it is
# incomplete in every compound it appears in; leaving one out merely means one awkward page survives.
DANGLING_WORDS = frozenset("""
của và là để cho với theo về trong trên khi nếu thì mà hay hoặc nhưng vì bởi như các những một sẽ đang
phải cần
""".split())


def unhang(chunks: list[list[str]], max_chars: int) -> list[list[str]]:
    """Push a page's last word onto the next page when the page would otherwise end mid-phrase.

    Three things stop it. A word carrying punctuation really does close a clause, so it stays. A page of one
    word has nothing to give. And a next page that would no longer fit the frame is worse than an awkward
    break, so the word stays put - an unreadable caption beats an ungainly one.
    """
    for index in range(len(chunks) - 1):
        page = chunks[index]
        if len(page) < 2 or re.search(r"[.,!?;:…]$", page[-1]):
            continue
        if page[-1].lower() not in DANGLING_WORDS:
            continue
        if len(" ".join([page[-1]] + chunks[index + 1])) > max_chars + ORPHAN_SLACK:
            continue
        chunks[index + 1] = [page.pop()] + chunks[index + 1]
    return [page for page in chunks if page]


def row_width(items: list[tuple], start: int, end: int, space: float) -> float:
    """How wide items[start:end] sit when laid out on one line."""
    return sum(item[2] for item in items[start:end]) + space * (end - start - 1)


def wrap_rows(items: list[tuple], limit: float, space: float) -> list[list[tuple]]:
    """Lay a caption page out on as few lines as it needs, then make those lines as even as possible.

    Greedy filling packed the first line to the edge and dropped whatever was left onto the next. In
    Vietnamese that keeps cutting words in half, because every syllable is written separately and the one
    left over is usually the second half of the word before it: the real Page rendered "nhập bằng tài khoản
    cá" above "nhân", and "Lấy khóa truy cập từ hệ" above "thống". Nineteen percent of the multi-line pages
    across seven finished Reels broke a word that way.

    Balancing cannot know where the words are - that would need a dictionary - but it moves the break to the
    middle of the phrase, where there is simply less of a word to land inside, and it narrows the card at
    the same time. The line count is never allowed to grow: a taller card would cover more of the picture.
    """
    count = len(items)
    if count <= 1 or row_width(items, 0, count, space) <= limit:
        return [list(items)] if items else []
    for rows in range(2, count + 1):
        best, narrowest = None, None
        for cuts in combinations(range(1, count), rows - 1):
            bounds = (0, *cuts, count)
            widths = [row_width(items, a, b, space) for a, b in zip(bounds, bounds[1:])]
            if max(widths) > limit:
                continue
            if narrowest is None or max(widths) < narrowest:
                best = [list(items[a:b]) for a, b in zip(bounds, bounds[1:])]
                narrowest = max(widths)
        if best:
            return best
    # One word is wider than the card on its own. Nothing to balance, so give each its own line rather than
    # looping or dropping it.
    return [[item] for item in items]


# How much text a caption page holds. This has to agree with what the card can actually draw, and for a long
# time it did not: pages were cut at 34 characters while one rendered line of the 70px face holds about 25,
# so nearly every page spilled onto a second line carrying only a few syllables. Each spill is a place a
# Vietnamese word can be cut in half, because every syllable is written separately.
#
# Prefer caption breaks that preserve short phrases.
CAPTION_PAGE_CHARS = 46
# How far a page may run over that size to avoid a worse layout - to pull back a word that would otherwise
# stand alone on its own page, or to leave a dangling word where it is rather than overfill the next page.
ORPHAN_SLACK = 6


def caption_chunks(text: str, max_chars: int = CAPTION_PAGE_CHARS) -> list[list[str]]:
    """Caption pages of up to two short lines. Pages end at a clause boundary when they can, so a page reads as
    one phrase and changes less often than the voice moves on (fast speech never flips a page every second)."""
    chunks, current = [], []
    for word in text.split():
        if current and len(" ".join(current + [word])) > max_chars:
            chunks.append(current)
            current = []
        current.append(word)
        # A page may close early on punctuation, but not so early that it flashes past. Kept as a share of
        # the page rather than a number of its own, so changing the page size cannot leave it behind.
        if len(" ".join(current)) >= max_chars // 3 and re.search(r"[.,!?;:…]$", word):
            chunks.append(current)
            current = []
    if current:
        if chunks and len(current) == 1 and len(" ".join(chunks[-1] + current)) <= max_chars + ORPHAN_SLACK:
            chunks[-1] += current  # never leave a single orphan word on its own page
        else:
            chunks.append(current)
    return unhang(chunks, max_chars)


def word_times(text: str, speech: float) -> list[tuple[float, float]]:
    """(start, end) seconds per word, proportional to word length within the speech time."""
    weights = [len(word) + 2 for word in text.split()]
    total, cursor, times = sum(weights), 0.0, []
    for weight in weights:
        times.append((cursor, cursor + speech * weight / total))
        cursor += speech * weight / total
    return times


def ease_out_back(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return 1 + 2.70158 * (x - 1) ** 3 + 1.70158 * (x - 1) ** 2


def ease_pop(x: float) -> float:
    """Same spring as ease_out_back but it peaks at 1.037 instead of 1.10.

    A card that fills its frame is pushed outside it by a 10% overshoot, which is how the illustration ended
    up crossing into the presenter. This keeps the bounce and keeps the card inside the frame.
    """
    x = min(1.0, max(0.0, x))
    return 1 + 2 * (x - 1) ** 3 + (x - 1) ** 2


def ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def rgb(color) -> tuple:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)) if isinstance(color, str) else tuple(color)


def mix(a, b, amount: float) -> tuple:
    return tuple(int(x + (y - x) * amount) for x, y in zip(rgb(a), rgb(b)))


def soft_glow(width: int, height: int, color, strength: float = .45) -> Image.Image:
    """An ellipse of light that really reaches zero at its edge.

    Pillow's radial gradient only bottoms out in the corners, so using it directly leaves a visible square
    patch of colour - which is what made the floor and the illustration look like pasted rectangles.
    """
    mask = Image.radial_gradient("L").resize((width, height)).point(
        lambda v: int(255 * strength * (max(0, 181 - v) / 181) ** 2))
    layer = Image.new("RGBA", (width, height), rgb(color))
    layer.putalpha(mask)
    return layer


@lru_cache(maxsize=4)
def backdrop(width: int = W, height: int = H) -> Image.Image:
    """The page's own background artwork, cropped to the frame asked for (the Reel, or the image post)."""
    path = ROOT / "assets/backdrop.png"
    if not path.is_file():
        raise WorkflowError("backdrop_missing")
    with Image.open(path) as source:
        return ImageOps.fit(source.convert("RGB"), (width, height), method=Image.Resampling.LANCZOS)


class Look:
    """The random face of one post; drawn from a seeded generator so a given build is reproducible."""

    def __init__(self, seed: str, scene_count: int):
        rng = random.Random(seed)
        self.palette = rng.choice(PALETTES)
        self.pattern = rng.choice(PATTERNS)
        self.layouts = []
        for _ in range(scene_count):
            self.layouts.append(rng.choice([x for x in LAYOUTS if not self.layouts or x != self.layouts[-1]]))
        self.transitions = [rng.choice(TRANSITIONS) for _ in range(scene_count)]


class Scene:
    """Everything expensive for one scene is prepared once; draw(t) only composes cheap layers."""

    def __init__(self, index: int, total: int, data: dict, timing: dict, icon_names, look: Look, font: str):
        self.index, self.total, self.kind = index, total, data["kind"]
        self.duration, self.text, self.font = timing["duration"], data["voice"], font
        top, bottom, accent, second, highlight = look.palette
        self.top, self.bottom, self.highlight = top, bottom, highlight
        self.accent, self.second = (second, accent) if index % 2 else (accent, second)
        self.solo = self.kind in ("hook", "cta")
        self.icons = list(icon_names) if isinstance(icon_names, (list, tuple)) else [icon_names]
        visual = data.get("visual") or {}
        self.labels = [str(x) for x in (visual.get("labels") or [])]
        # A diagram is only drawn when it has something true to say; otherwise the symbol layout stands in.
        wanted = visual.get("kind")
        self.layout = ("solo" if self.solo else wanted if wanted in DIAGRAMS and self.labels
                       else wanted if wanted in LAYOUTS else look.layouts[index])
        if visual.get("icon") in ICON_NAMES:
            self.icons = [visual["icon"]] + [n for n in self.icons if n != visual["icon"]]
        self.stage_x = TEACHER_SOLO_X if self.solo else TEACHER_X
        self.feet = TEACHER_SOLO_FEET if self.solo else TEACHER_FEET
        self.orbit_y = self.feet - 620
        rng = random.Random(f"{index}-{top}-{look.pattern}")
        self.motes = [(rng.uniform(40, W - 40), rng.uniform(0, 1), rng.uniform(.05, .13), rng.uniform(3, 6))
                      for _ in range(12)]
        self.bg = self.build_background(look.pattern)
        self.prepare_hero(rng)
        real = timing.get("words")  # measured word windows from the voice; estimate only when there are none
        self.times = real if real and len(real) == len(self.text.split()) else word_times(self.text, timing["speech_duration"])
        self.pages = caption_chunks(self.text)
        self.page_first = [sum(len(p) for p in self.pages[:n]) for n in range(len(self.pages))]
        self.page_of = [n for n, page in enumerate(self.pages) for _ in page]
        self.cache_key, self.cache_image = None, None

    # -- preparation ----------------------------------------------------------------------------
    def build_background(self, pattern: str) -> Image.Image:
        """The backdrop artwork, tinted a little toward this post's palette so posts still differ from each other."""
        tint = {"grid": .16, "panels": .12, "mixed": .09, "plain": .05}.get(pattern, .12)
        return Image.blend(backdrop(), Image.new("RGB", (W, H), self.bottom), tint)

    def prepare_hero(self, rng: random.Random):
        accent, second, highlight = self.accent, self.second, self.highlight
        self.art = artwork("presenter" if self.solo else "teacher", TEACHER_SOLO_H if self.solo else TEACHER_H)
        self.pool = soft_glow(620, 250, accent, .38)          # light pooled on the floor, not a box
        lead, support = self.icons[0], self.icons[1:3] or [self.icons[0]]
        if self.solo:
            names = ["heart", "bookmark", "bell"] if self.kind == "cta" else self.icons[:3]
            self.badges = [icon(n, 128, (accent, second, highlight)[k % 3], sticker=True) for k, n in enumerate(names)]
            return
        self.glow = soft_glow(490, 700, accent, .34)          # lifts the illustration off the artwork
        self.lead = icon(lead, 268, accent, sticker=True)
        self.support = [icon(n, 104, (second, highlight)[k % 2], sticker=True) for k, n in enumerate(support)]
        if self.layout == "panel":
            self.panel = self.panel_sprite(440, 440)
        if self.layout == "steps":
            self.chip_h, self.chip_gap = 130, 60
            badge = icon(lead, 80, accent, sticker=True)
            self.chips = [self.chip_sprite(text, 450, self.chip_h, (accent, second, highlight)[k % 3],
                                           badge if k == 0 else None) for k, text in enumerate(self.labels)]
        if self.layout == "compare":
            self.chip_h, self.chip_gap = 270, 60
            self.chips = [self.verdict_sprite(text, bool(k)) for k, text in enumerate(self.labels[:2])]
        if self.layout in ("steps", "compare"):
            self.stack_top = HERO_Y - (len(self.chips) * self.chip_h + (len(self.chips) - 1) * self.chip_gap) / 2
        if self.layout == "list":
            self.panel = self.list_sprite()
        if self.layout == "meter":
            self.panel = self.meter_sprite()
        if self.layout == "note":
            self.panel = self.note_sprite()

    def panel_sprite(self, w: int, h: int) -> Image.Image:
        """A glass holo-panel: the illustration reads as something the presenter projected on stage."""
        panel = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(panel)
        d.rounded_rectangle((8, 8, w - 8, h - 8), radius=42, fill=mix(self.top, self.accent, .08) + (96,),
                            outline=rgb(self.accent) + (170,), width=3)
        d.line((36, 68, w - 36, 68), fill=rgb(self.accent) + (110,), width=3)
        for k, colour in enumerate((self.accent, self.second, "#FFFFFF")):
            d.ellipse((34 + 28 * k, 32, 54 + 28 * k, 52), fill=rgb(colour) + (225,))
        d.line((36, h - 52, 36 + (w - 72) * .45, h - 52), fill=rgb(self.highlight) + (150,), width=4)
        return panel

    def fit(self, text: str, width: float, start: int = 50) -> ImageFont.FreeTypeFont:
        """The largest size at which a label still fits its shape. Labels are capped at 16 characters upstream,
        so this only ever shrinks by a step or two."""
        size = start
        face = ImageFont.truetype(bold_font(self.font), size)
        while size > 26 and PROBE.textlength(text, font=face) > width:
            size -= 2
            face = ImageFont.truetype(bold_font(self.font), size)
        return face

    def shell(self, width: int, height: int, radius: int) -> tuple[Image.Image, ImageDraw.ImageDraw]:
        """The white sticker card every diagram shape is built on: drop shadow, dark outline, 12px of slack
        on the left and top so the shadow has room."""
        card = Image.new("RGBA", (width + 24, height + 28), (0, 0, 0, 0))
        d = ImageDraw.Draw(card)
        d.rounded_rectangle((12, 20, 12 + width, 20 + height), radius=radius, fill=(2, 8, 22, 110))
        d.rounded_rectangle((12, 10, 12 + width, 10 + height), radius=radius, fill=WHITE, outline=NAVY, width=6)
        return card, d

    def chip_sprite(self, text: str, width: int, height: int, color, badge=None) -> Image.Image:
        """One step of a sequence: a coloured spine, an optional icon, and the label."""
        chip, d = self.shell(width, height, height // 3)
        d.rounded_rectangle((12, 10, 12 + 44, 10 + height), radius=height // 3, fill=color)
        d.rectangle((12 + 24, 10, 12 + 44, 10 + height), fill=color)
        d.line((12 + 44, 10, 12 + 44, 10 + height), fill=NAVY, width=5)
        left = 12 + 44
        if badge is not None:
            chip.alpha_composite(badge, (left + 6, 10 + (height - badge.height) // 2))
            left += badge.width
        face = self.fit(text, 12 + width - 24 - left, 54)
        d.text(((left + 12 + width - 24) / 2, 10 + height / 2), text, font=face, fill=NAVY, anchor="mm")
        return chip

    def verdict_sprite(self, text: str, ok: bool) -> Image.Image:
        """One half of a comparison: a tick or a cross above the label, so the two read as a pair at a glance."""
        width, height = 440, 270
        color = self.accent if ok else MUTED
        card, d = self.shell(width, height, 48)
        cx, cy, r = 12 + width / 2, 10 + 86, 56
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color, outline=NAVY, width=6)
        if ok:
            d.line((cx - 28, cy + 2, cx - 8, cy + 23, cx + 29, cy - 24), fill=WHITE, width=13, joint="curve")
        else:
            for dx in (-1, 1):
                d.line((cx - 24 * dx, cy - 24, cx + 24 * dx, cy + 24), fill=WHITE, width=13)
        face = self.fit(text, width - 52, 56)
        d.text((cx, 10 + height - 66), text, font=face, fill=NAVY, anchor="mm")
        return card

    def list_sprite(self) -> Image.Image:
        """Things that belong together: a titled card with one icon and one label per row."""
        width, head, row = 450, 96, 116
        height = head + row * len(self.labels) + 26
        card, d = self.shell(width, height, 46)
        d.rounded_rectangle((12, 10, 12 + width, 10 + head), radius=46, fill=self.accent)
        d.rectangle((12, 10 + head - 46, 12 + width, 10 + head), fill=self.accent)
        d.line((12, 10 + head, 12 + width, 10 + head), fill=NAVY, width=6)
        crest = icon(self.icons[0], 72, self.highlight, sticker=True)   # the slide's own symbol titles the card
        card.alpha_composite(crest, (12 + (width - crest.width) // 2, 10 + (head - crest.height) // 2))
        for k, text in enumerate(self.labels):
            top = 10 + head + 13 + k * row
            bullet = icon(self.icons[1 + k % max(1, len(self.icons) - 1)], 76,
                          (self.second, self.highlight)[k % 2], sticker=True)
            card.alpha_composite(bullet, (12 + 20, top + (row - bullet.height) // 2))
            face = self.fit(text, width - 164, 52)
            d.text((12 + 140, top + row / 2), text, font=face, fill=NAVY, anchor="lm")
        return card

    def note_sprite(self) -> Image.Image:
        """One phrase worth remembering, under its own symbol. This is what a slide gets when only a single
        label survived checking - far more use than a bare icon, and still nothing the post did not say."""
        width, height = 440, 356
        card, d = self.shell(width, height, 48)
        d.rounded_rectangle((12, 10, 12 + width, 10 + 18), radius=9, fill=self.accent)
        art = icon(self.icons[0], 158, self.accent, sticker=True)
        card.alpha_composite(art, (12 + (width - art.width) // 2, 10 + 44))
        d.line((12 + 96, 10 + 254, 12 + width - 96, 10 + 254), fill=mix(WHITE, NAVY, .22), width=4)
        d.text((12 + width / 2, 10 + 302), self.labels[0], font=self.fit(self.labels[0], width - 56, 62),
               fill=NAVY, anchor="mm")
        return card

    def hero_note(self, frame, t):
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        self.paste_at(frame, self.panel, HERO_X, HERO_Y + 7 * math.sin(t * 1.7), ease_pop((t - .05) / .5))

    def meter_sprite(self) -> Image.Image:
        """A limit you can see: the label, an empty gauge, and the line the gauge is not allowed to pass.
        The fill itself is animated in hero_meter, so only the fixed parts are baked here."""
        width, height = 450, 326
        card, d = self.shell(width, height, 46)
        badge = icon(self.icons[0], 92, self.highlight, sticker=True)
        card.alpha_composite(badge, (12 + width - 30 - badge.width, 10 + 78 - badge.height // 2))
        d.text((12 + 36, 10 + 78), self.labels[0], font=self.fit(self.labels[0], width - 190, 56),
               fill=NAVY, anchor="lm")
        d.rounded_rectangle((12 + 36, 10 + 158, 12 + width - 36, 10 + 234), radius=26,
                            fill=mix(WHITE, NAVY, .10), outline=NAVY, width=6)
        stop = 12 + 36 + (width - 72) * .78
        d.line((stop, 10 + 136, stop, 10 + 256), fill=self.highlight, width=8)
        if len(self.labels) > 1:
            room = 2 * min(stop - 12, 12 + width - stop) - 28   # centred on the line, still inside the card
            d.text((stop, 10 + 288), self.labels[1], font=self.fit(self.labels[1], room, 50),
                   fill=NAVY, anchor="mm")
        return card

    # -- drawing --------------------------------------------------------------------------------
    def draw(self, t: float) -> Image.Image:
        frame = self.bg.copy()
        draw = ImageDraw.Draw(frame, "RGBA")
        self.draw_sparks(draw, t)
        if not self.solo:
            self.draw_hero(frame, t)
        else:
            self.draw_badges(frame, t, front=False)      # the far half of the orbit, behind the presenter
        self.draw_presenter(frame, t)
        if self.solo:
            self.draw_badges(frame, t, front=True)       # the near half, in front of them
        self.draw_progress(draw, t)
        self.draw_caption(frame, t)
        return frame

    def draw_sparks(self, draw, t):
        """A few slow motes drifting up. The backdrop art carries the rest of the atmosphere."""
        for x, phase, speed, size in self.motes:
            y = 1400 - ((phase + t * speed) % 1) * 1180
            draw.ellipse((x - size, y - size, x + size, y + size), fill=rgb(self.accent) + (120,))

    @staticmethod
    def paste_at(frame, sprite, x, y, scale=1.0, angle=0.0):
        if scale <= .02:
            return
        image = sprite
        if angle:
            image = image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)
        if abs(scale - 1) > .004:
            image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                                 Image.Resampling.BILINEAR)
        frame.paste(image, (int(x - image.width / 2), int(y - image.height / 2)), image)

    def draw_hero(self, frame, t):
        """The slide's illustration, and nothing else - kept separate so a test can measure exactly what it
        covers and check it stays clear of the presenter and the caption."""
        getattr(self, f"hero_{self.layout}")(frame, t)

    def hero_panel(self, frame, t):
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        self.paste_at(frame, self.panel, HERO_X, HERO_Y, ease_pop((t - .04) / .5))
        self.paste_at(frame, self.lead, HERO_X, HERO_Y - 44 - 8 * math.sin(t * 2.4), ease_pop((t - .18) / .5))
        for k, sprite in enumerate(self.support):
            x = HERO_X + (k - (len(self.support) - 1) / 2) * 152
            self.paste_at(frame, sprite, x, HERO_Y + 146, ease_pop((t - .34 - .12 * k) / .45))

    def hero_orbit(self, frame, t):
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        ImageDraw.Draw(frame, "RGBA").ellipse((HERO_X - 170, HERO_Y - 110, HERO_X + 170, HERO_Y + 110),
                                              outline=rgb(self.accent) + (150,), width=4)
        rise = ease_pop((t - .05) / .55)
        ring = []
        for k, sprite in enumerate(self.support):
            a = math.tau * (t / 8 + k / max(1, len(self.support))) + .6
            ring.append((math.sin(a), sprite, HERO_X + 170 * math.cos(a), HERO_Y + 110 * math.sin(a)))
        ring.sort(key=lambda item: item[0])
        for z, sprite, x, y in ring:
            if z < 0:
                self.paste_at(frame, sprite, x, y, (.8 + .12 * z) * rise)
        self.paste_at(frame, self.lead, HERO_X, HERO_Y - 10 * math.sin(t * 2.6), ease_pop((t - .12) / .6))
        for z, sprite, x, y in ring:
            if z >= 0:
                self.paste_at(frame, sprite, x, y, (.95 + .15 * z) * rise)

    def stacked_y(self, k: int) -> float:
        return self.stack_top + k * (self.chip_h + self.chip_gap) + self.chip_h / 2

    def hero_steps(self, frame, t):
        """One action per chip, top to bottom, with the arrow between them drawing itself as you go."""
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        draw = ImageDraw.Draw(frame, "RGBA")
        for k, chip in enumerate(self.chips):
            y = self.stacked_y(k)
            if k:
                grown = ease((t - .16 - .18 * (k - 1)) / .32)
                if grown > .02:
                    top = y - self.chip_h / 2 - self.chip_gap + 6
                    tip = top + (self.chip_gap - 14) * grown
                    draw.line((HERO_X, top, HERO_X, tip), fill=rgb(self.second) + (230,), width=8)
                    if grown > .88:
                        draw.polygon([(HERO_X - 18, tip - 6), (HERO_X + 18, tip - 6), (HERO_X, tip + 16)],
                                     fill=self.second)
            self.paste_at(frame, chip, HERO_X, y + 3 * math.sin(t * 2.0 + k * 1.3),
                          ease_pop((t - .05 - .18 * k) / .5))

    def hero_compare(self, frame, t):
        """The weak way above, the better way below, each with its own mark. They tilt slightly apart."""
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        for k, card in enumerate(self.chips):
            self.paste_at(frame, card, HERO_X, self.stacked_y(k) + 5 * math.sin(t * 1.9 + k * 1.6),
                          ease_pop((t - .06 - .2 * k) / .5), 2.2 if k else -2.2)

    def hero_list(self, frame, t):
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        self.paste_at(frame, self.panel, HERO_X, HERO_Y + 6 * math.sin(t * 1.8), ease_pop((t - .05) / .5))

    def hero_meter(self, frame, t):
        """The gauge fills up to the line and stops there - a limit you can see, with no invented number."""
        self.paste_at(frame, self.glow, HERO_X, HERO_Y, 1.0)
        pop = ease_pop((t - .05) / .5)
        if pop <= .02:
            return
        self.paste_at(frame, self.panel, HERO_X, HERO_Y, pop)
        if pop < .96:
            return
        left, top, span = HERO_X - 189, HERO_Y - 9, 378
        filled = span * .78 * ease((t - .5) / 1.2)
        if filled > 12:
            ImageDraw.Draw(frame, "RGBA").rounded_rectangle(
                (left + 6, top + 6, left + filled, top + 70), radius=20, fill=self.accent)

    def draw_badges(self, frame, t, front: bool):
        """Badges ride a 3D orbit around the presenter.

        The far half of the circle passes behind them and is hidden; the near half comes back in front and a
        little larger. Drawn in two passes - the far one before the presenter, the near one after - so the
        presenter really occludes whatever is behind them.
        """
        for k, sprite in enumerate(self.badges):
            angle = math.tau * (t / 7 + k / len(self.badges)) + .4
            depth = math.sin(angle)                      # -1 farthest behind, +1 nearest the viewer
            if (depth >= 0) != front:
                continue
            grown = (.70 + .34 * (depth + 1) / 2) * ease_out_back((t - .25 - .1 * k) / .5)
            self.paste_at(frame, sprite, self.stage_x + 430 * math.cos(angle), self.orbit_y + 250 * depth, grown)

    def draw_presenter(self, frame, t):
        """Pops in, hops once as the scene opens and breathes while the voice speaks."""
        speaking = any(start <= t < end for start, end in self.times)
        lift = 24 * math.sin(min(1.0, t / .4) * math.pi) + (4 * math.sin(t * 5.2) if speaking else 2 * math.sin(t * 1.7))
        entrance = ease_out_back((t - .05) / .55)
        if entrance <= .02:
            return
        self.paste_at(frame, self.pool, self.stage_x, self.feet - 4, min(1.0, entrance))
        self.paste_at(frame, self.art, self.stage_x, self.feet - self.art.height * .5 - lift, entrance)

    def draw_progress(self, draw, t):
        gap, span = 8, W - 128
        width = (span - gap * (self.total - 1)) / self.total
        for n in range(self.total):
            left = 64 + n * (width + gap)
            draw.rounded_rectangle((left, 118, left + width, 132), radius=7, fill=mix(self.bottom, WHITE, .26))
            filled = width if n < self.index else width * min(1, t / max(self.duration, 1)) if n == self.index else 0
            if filled > 1:
                draw.rounded_rectangle((left, 118, left + filled, 132), radius=7, fill=self.accent)

    def caption(self, word: int) -> Image.Image:
        """A white sticker card with the current phrase: words already read are dark, the word being spoken sits on a
        highlighter pill, words still to come are faded. Cached per (page, word)."""
        key = (self.page_of[word], word)
        if key == self.cache_key:
            return self.cache_image
        page = self.page_of[word]
        face = ImageFont.truetype(bold_font(self.font), 76 if self.kind == "hook" else 70)
        probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
        space, limit = probe.textlength(" ", font=face) + 6, W - 2 * (CARD_MARGIN + CARD_PAD)
        items = [(number, text, probe.textlength(text, font=face))
                 for number, text in enumerate(self.pages[page], self.page_first[page])]
        rows = wrap_rows(items, limit, space)
        line_height = 92
        row_widths = [sum(w for _, _, w in r) + space * (len(r) - 1) for r in rows]
        card_w = int(max(row_widths)) + 2 * CARD_PAD
        card_h = line_height * len(rows) + 2 * 30
        canvas = Image.new("RGBA", (card_w + 24, card_h + 34), (0, 0, 0, 0))
        d = ImageDraw.Draw(canvas)
        d.rounded_rectangle((12, 20, 12 + card_w, 20 + card_h), radius=46, fill=(30, 42, 58, 70))  # soft shadow
        d.rounded_rectangle((12, 10, 12 + card_w, 10 + card_h), radius=46, fill=WHITE, outline=NAVY, width=6)
        d.rounded_rectangle((32, 24, 32 + 70, 24 + 10), radius=5, fill=self.accent)  # little accent tab
        muted = mix(WHITE, NAVY, .38)
        y = 10 + 30
        for r, total in zip(rows, row_widths):
            x = 12 + (card_w - total) / 2
            for number, text, width in r:
                if number == word:
                    d.rounded_rectangle((x - 14, y + 2, x + width + 14, y + line_height - 8), radius=26, fill=self.highlight)
                d.text((x, y + 2), text, font=face, fill=NAVY if number <= word else muted)
                x += width + space
            y += line_height
        self.cache_key, self.cache_image = key, canvas
        return canvas

    def draw_caption(self, frame, t):
        t += CAPTION_LEAD  # the eye needs the word a beat before the ear finishes it
        word = max((n for n, (start, _) in enumerate(self.times) if t >= start), default=0)
        page = self.page_of[word]
        since = t - self.times[self.page_first[page]][0]
        image = self.caption(word)
        # a new phrase pops in, but never from nothing: at scale 0 the card would blink out for a frame
        pop = .82 + .18 * ease_out_back(since / .22) if page and since < .22 else 1.0
        self.paste_at(frame, image, W // 2, CAPTION_Y + CAPTION_H // 2 - 10, pop)


def transition(kind: str, old: Image.Image, new: Image.Image, progress: float) -> Image.Image:
    p = ease(progress)
    if kind in ("push_up", "push_left"):
        canvas = Image.new("RGB", (W, H))
        dx, dy = (int(W * p), 0) if kind == "push_left" else (0, int(H * p))
        canvas.paste(old, (-dx, -dy))
        canvas.paste(new, (W - dx if dx else 0, H - dy if dy else 0))
        return canvas
    if kind == "zoom":
        zoom = 1 + .35 * p
        box_w, box_h = W / zoom, H / zoom
        grown = old.resize((W, H), Image.Resampling.BILINEAR,
                           box=((W - box_w) / 2, (H - box_h) / 2, (W + box_w) / 2, (H + box_h) / 2))
        return Image.blend(grown, new, p)
    return Image.blend(old, new, p)


def load_branding() -> dict:
    return json.loads((ROOT / "config/branding.json").read_text(encoding="utf-8"))


def render_reel(directory: Path, timing: dict, scenes_data: list[dict], font: str, title: str,
                seed: str | None = None) -> Path:
    slides = timing["slides"]
    look = Look(seed or title, len(slides))
    icons = pick_icon_sets([s["voice"] for s in scenes_data])
    scenes = [Scene(i, len(slides), scenes_data[i], slides[i], icons[i], look, font) for i in range(len(slides))]
    total = round(timing["duration"] * FPS)
    starts = [round(s["start"] * FPS) for s in slides]
    half = TRANSITION // 2
    mix_soundtrack(directory / "narration.wav", [s / FPS for s in starts[1:]], directory / "soundtrack.wav")
    log = (directory / "ffmpeg.log").open("wb")
    process = subprocess.Popen(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", "-i", "soundtrack.wav",
         "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
         "-t", f"{timing['duration']:.9f}", "-movflags", "+faststart", "video.mp4"],
        cwd=directory, stdin=subprocess.PIPE, stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        current = 0
        for frame in range(total):
            while current + 1 < len(scenes) and frame >= starts[current + 1]:
                current += 1
            boundary = next((b for b in range(1, len(scenes)) if starts[b] - half <= frame < starts[b] + half), None)
            if boundary is None:
                image = scenes[current].draw((frame - starts[current]) / FPS)
            else:
                old = scenes[boundary - 1].draw((frame - starts[boundary - 1]) / FPS)
                new = scenes[boundary].draw(max(0, (frame - starts[boundary]) / FPS))
                image = transition(look.transitions[boundary], old, new, (frame - (starts[boundary] - half) + .5) / TRANSITION)
            process.stdin.write(image.tobytes())
        process.stdin.close()
        if process.wait(timeout=600) != 0:
            raise WorkflowError("render_failed")
    except (OSError, subprocess.SubprocessError):
        process.kill()
        raise WorkflowError("render_failed") from None
    finally:
        log.close()
    return directory / "video.mp4"
