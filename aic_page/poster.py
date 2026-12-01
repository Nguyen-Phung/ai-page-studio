"""Shared typography and the brand strip, used by the Reel renderer and the image post."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from .generation import WorkflowError

ROOT = Path(__file__).resolve().parents[1]

# Shared tokens; profiles only change the space available in each aspect ratio.
CANVAS_WIDTH = 1080
CANVAS_PADDING = 64
CONTENT_WIDTH = CANVAS_WIDTH - 2 * CANVAS_PADDING
COLORS = {
    "canvas": "#06152D", "title": "#F5F9FF", "body": "#E5F1FF",
    "accent": "#49E4DE", "cyan": "#42DCF6", "muted": "#A9CAE9",
    "panel": "#0A203D", "panel_border": "#245B83", "border": "#537CBC",
    "icon": "#102D53", "icon_border": "#497CC1", "icon_ink": "#B0DFFF",
    "brand": "#081A34", "logo": "#082641", "separator": "#36577C",
}
LINE_HEIGHT = 1.18
# Vietnamese stacks diacritics both ways - "ể" is a hook over a circumflex, "ạ" hangs a dot below - so lines
# set at 1.18 touch or overlap. Any block that can wrap to two lines of Vietnamese uses this instead.
STACKED_LINE_HEIGHT = 1.42
FOOTER_HEIGHT = 132
FOOTER_BOTTOM_SPACE = 112
FOOTER_RADIUS = 32
BRAND_LOGO_SIZE = 76
BRAND_FONT_SIZE = 40
BRAND_SLOGAN_SIZE = 26
BRAND_NAME_X = 184
BRAND_NAME_WIDTH = 392
FOOTER_SEPARATOR_X = 592
BRAND_SLOGAN_X = 608
BRAND_SLOGAN_WIDTH = 320
ARROW_SIZE = 46


def bold_font(regular: str) -> str:
    font = Path(regular)
    # Do not pair an arbitrary custom font with an unrelated Arial bold face.
    names = {"arial.ttf": "arialbd.ttf", "DejaVuSans.ttf": "DejaVuSans-Bold.ttf"}
    for name in (names.get(font.name, font.stem + "-Bold" + font.suffix),):
        candidate = font.parent / name
        if candidate.is_file():
            return str(candidate)
    return regular


def lines_for(draw, text: str, font, width: int, break_long_words=False) -> list[str]:
    lines = []
    for paragraph in text.splitlines():
        current = ""
        words = []
        for word in paragraph.split():
            if text_width(draw, word, font) > width:
                if not break_long_words:
                    raise WorkflowError("media_overflow")
                part = ""
                for char in word:
                    if part and text_width(draw, part + char, font) > width:
                        words.append(part)
                        part = ""
                    part += char
                words.append(part)
            else:
                words.append(word)
        for word in words:
            candidate = (current + " " + word).strip()
            if text_width(draw, candidate, font) > width and current:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
    return lines


def text_width(draw, text, font):
    left, _, right, _ = draw.textbbox((0, 0), text, font=font)
    return max(right - left, draw.textlength(text, font=font))


def measure_text(draw, text, font_path, width, height, size, minimum=28, max_lines=None,
                 line_height=LINE_HEIGHT):
    """Fit real glyph bounds first; only split long tokens after trying smaller fonts.

    `line_height` is worth raising for Vietnamese: "ể" stacks a hook over a circumflex and "ạ" hangs a dot
    below, so two lines that clear each other in English can collide.
    """
    for break_words in (False, True):
        for point in range(size, minimum - 1, -1):
            font = ImageFont.truetype(font_path, point)
            try:
                lines = lines_for(draw, text, font, width, break_words)
            except WorkflowError:
                continue
            if max_lines is not None and len(lines) > max_lines:
                continue
            # Avoid a very short orphan line without changing any words.
            if (not break_words and "\n" not in text and len(lines) > 1
                    and text_width(draw, lines[-1], font) < width * .32):
                previous = lines[-2].split()
                while len(previous) > 1:
                    candidate = previous[-1] + " " + lines[-1]
                    if text_width(draw, candidate, font) > width or text_width(draw, lines[-1], font) >= width * .32:
                        break
                    lines[-1] = candidate
                    previous.pop()
                    lines[-2] = " ".join(previous)
            spacing = round(point * (line_height - 1))
            block = "\n".join(lines)
            bounds = draw.multiline_textbbox((0, 0), block, font=font, spacing=spacing)
            if bounds[2] - bounds[0] <= width and bounds[3] - bounds[1] <= height:
                return {"font": font, "text": block, "bbox": bounds, "spacing": spacing,
                        "size": point, "lines": lines}
    raise WorkflowError("media_overflow")


def fit_text(draw, text, font_path, box, size, color, minimum=28, *, max_lines=None, center=False,
             line_height=LINE_HEIGHT):
    x, y, width, height = box
    layout = measure_text(draw, text, font_path, width, height, size, minimum, max_lines, line_height)
    left, top, right, bottom = layout["bbox"]
    if center:
        y += (height - (bottom - top)) / 2
    draw.multiline_text((x - left, y - top), layout["text"], fill=color,
                        font=layout["font"], spacing=layout["spacing"])
    return y + bottom - top


def check_layout(regions: dict, canvas: tuple[int, int], margin=CANVAS_PADDING):
    """Check the few disjoint content regions; decorative containers are excluded."""
    items = list(regions.items())
    for index, (_, (left, top, right, bottom)) in enumerate(items):
        if not (margin <= left <= right <= canvas[0] - margin
                and margin <= top <= bottom <= canvas[1] - margin):
            raise WorkflowError("media_overflow")
        for _, other in items[index + 1:]:
            if left < other[2] and right > other[0] and top < other[3] and bottom > other[1]:
                raise WorkflowError("media_overflow")


def centered_glyph(draw, text, font, center, color):
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    ink = font.getmask(text).getbbox()
    if ink:
        left, top, right, bottom = left + ink[0], top + ink[1], left + ink[2], top + ink[3]
    draw.text((center[0] - (left + right) / 2, center[1] - (top + bottom) / 2),
              text, font=font, fill=color)


def footer_brand(draw, regular, branding, y, palette=None):
    colors = {**COLORS, **(palette or {})}
    cy = y + FOOTER_HEIGHT / 2
    draw.rounded_rectangle((CANVAS_PADDING, y, CANVAS_WIDTH - CANVAS_PADDING, y + FOOTER_HEIGHT),
                           radius=FOOTER_RADIUS, fill=colors["brand"], outline=colors["border"], width=2)
    logo_x = CANVAS_PADDING + 24
    radius = BRAND_LOGO_SIZE / 2
    draw.ellipse((logo_x, cy - radius, logo_x + BRAND_LOGO_SIZE, cy + radius),
                 fill=colors["logo"], outline=colors["cyan"], width=3)
    centered_glyph(draw, "K", ImageFont.truetype(bold_font(regular), 44), (logo_x + radius, cy), colors["cyan"])
    name_end = fit_text(draw, branding["page_name"], bold_font(regular), (BRAND_NAME_X, cy - 40, BRAND_NAME_WIDTH, 80),
                        BRAND_FONT_SIZE, colors["title"], minimum=32, max_lines=2, center=True,
                        line_height=STACKED_LINE_HEIGHT)
    draw.line((FOOTER_SEPARATOR_X, cy - 34, FOOTER_SEPARATOR_X, cy + 34), fill=colors["separator"], width=2)
    slogan_end = fit_text(draw, branding["tagline"], regular, (BRAND_SLOGAN_X, cy - 42, BRAND_SLOGAN_WIDTH, 84),
                          BRAND_SLOGAN_SIZE, colors["muted"], minimum=24, max_lines=2, center=True,
                          line_height=STACKED_LINE_HEIGHT)
    cx = CANVAS_WIDTH - CANVAS_PADDING - 50
    radius = ARROW_SIZE / 2
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), outline=colors["border"], width=2)
    draw.line((cx - 10, cy, cx + 10, cy, cx, cy - 10), fill=colors["muted"], width=3)
    draw.line((cx + 10, cy, cx, cy + 10), fill=colors["muted"], width=3)
    regions = {
        "logo": (logo_x, cy - BRAND_LOGO_SIZE / 2, logo_x + BRAND_LOGO_SIZE, cy + BRAND_LOGO_SIZE / 2),
        "name": (BRAND_NAME_X, 2 * cy - name_end, BRAND_NAME_X + BRAND_NAME_WIDTH, name_end),
        "separator": (FOOTER_SEPARATOR_X, cy - 34, FOOTER_SEPARATOR_X + 2, cy + 34),
        "slogan": (BRAND_SLOGAN_X, 2 * cy - slogan_end, BRAND_SLOGAN_X + BRAND_SLOGAN_WIDTH, slogan_end),
        "arrow": (cx - radius, cy - radius, cx + radius, cy + radius),
    }
    local_regions = {name: (left - CANVAS_PADDING, top - y, right - CANVAS_PADDING, bottom - y)
                     for name, (left, top, right, bottom) in regions.items()}
    check_layout(local_regions, (CONTENT_WIDTH, FOOTER_HEIGHT), margin=16)
    return regions


