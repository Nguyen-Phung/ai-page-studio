"""The image post: one card that carries the whole post, not just its opening line.

A Reel unfolds over half a minute, so it can spend a scene on each point. A photo in the feed gets one
glance, so it has to show the whole argument at once: the title, then every spoken line as its own row with
the symbol that scene would have used, joined by a rail so the rows read as a sequence rather than a list.
It shares the Reel's backdrop, palette and sticker icons, so a video and a card from the same week look like
they came from the same page.
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .generation import WorkflowError
from .icons import icon, pick_icon_sets
from .poster import (CANVAS_PADDING, COLORS, FOOTER_BOTTOM_SPACE, FOOTER_HEIGHT, bold_font,
                     STACKED_LINE_HEIGHT as LINE_HEIGHT, centered_glyph, check_layout, fit_text,
                     measure_text)
from .reel import PALETTES, backdrop, mix, rgb, soft_glow

W, H = 1080, 1350                    # 4:5, the tallest a photo may be in the Facebook feed
PAD = CANVAS_PADDING
EYEBROW_Y, TITLE_Y, TITLE_H = PAD, 116, 250
BADGE, STICKER = 54, 64              # the step number, and the symbol beside it
INSET = 20                           # breathing room between the card edge and its rows
ROW_X = PAD + INSET + BADGE + 18 + STICKER + 22
ROW_GAP, ROW_PAD = 16, 12
NAVY, WHITE = "#101E33", "#FFFFFF"


def palette_for(seed: str) -> tuple:
    """The same six palettes the Reel draws from, chosen the same way, so a week looks consistent."""
    return PALETTES[sum(map(ord, seed)) % len(PALETTES)]


def rows_layout(draw, slides: list[str], font: str, top: int, bottom: int) -> tuple[list[dict], int]:
    """Fit every line on the card, shrinking the type until all of them do.

    The text is never cut and never summarised: an image post that drops half the post would be worse than
    the single sentence it replaces. If even the smallest size overflows, the caller gets media_overflow and
    the post stays without an image rather than shipping a broken one.
    """
    for size in range(40, 23, -1):
        rows, y = [], top
        try:
            for text in slides:
                layout = measure_text(draw, text, font, W - ROW_X - PAD - INSET, bottom - top, size, size,
                                      max_lines=3, line_height=LINE_HEIGHT)
                block = layout["bbox"][3] - layout["bbox"][1]
                rows.append({"layout": layout, "top": y, "height": max(BADGE, STICKER, block + 2 * ROW_PAD)})
                y += rows[-1]["height"] + ROW_GAP
        except WorkflowError:
            continue                      # this line needs more than three rows of this size; try smaller type
        if y - ROW_GAP <= bottom:
            return rows, size
    raise WorkflowError("media_overflow")


def render_infographic(path: Path, font: str, title: str, slides: list[str], visuals: list[dict],
                       branding: dict, footer: str = "", seed: str = "") -> dict:
    top_color, bottom_color, accent, second, highlight = palette_for(seed or title)
    image = Image.blend(backdrop(W, H), Image.new("RGB", (W, H), bottom_color), .12)
    draw = ImageDraw.Draw(image, "RGBA")

    footer_y = H - 100 - FOOTER_HEIGHT
    eyebrow_end = fit_text(draw, branding["eyebrow"], font, (PAD, EYEBROW_Y, 800, 38), 24,
                           COLORS["muted"], minimum=22, max_lines=1)
    draw.line((880, EYEBROW_Y + 12, W - PAD, EYEBROW_Y + 12), fill=accent, width=2)
    title_end = fit_text(draw, title, bold_font(font), (PAD, TITLE_Y, W - 2 * PAD, TITLE_H), 74,
                         COLORS["title"], minimum=44, max_lines=3, line_height=LINE_HEIGHT)
    draw.rounded_rectangle((PAD, title_end + 22, PAD + 168, title_end + 28), radius=3, fill=accent)

    source_y = footer_y - 48                  # the source credit sits between the card and the brand strip
    body_top, body_bottom = title_end + 44, source_y - 8
    picked = pick_icon_sets(slides, support=0)
    rows, _ = rows_layout(draw, slides, font, body_top + ROW_PAD, body_bottom - ROW_PAD)
    # One dark sheet behind every row, so the text stays readable wherever the artwork happens to be bright.
    draw.rounded_rectangle((PAD, body_top, W - PAD, body_bottom), radius=36,
                           fill=mix(top_color, "#000000", .25) + (214,), outline=rgb(accent) + (90,), width=2)
    first, last = rows[0], rows[-1]
    rail_x = PAD + INSET + BADGE / 2
    draw.line((rail_x, first["top"] + BADGE / 2, rail_x, last["top"] + last["height"] - BADGE / 2),
              fill=rgb(second) + (110,), width=4)

    number_font = ImageFont.truetype(bold_font(font), 30)
    regions = {"eyebrow": (PAD, EYEBROW_Y, 864, eyebrow_end),
               "title": (PAD, TITLE_Y, W - PAD, title_end + 28),
               "footer": (PAD, footer_y, W - PAD, footer_y + FOOTER_HEIGHT)}
    for index, row in enumerate(rows):
        colour = (accent, second, highlight)[index % 3]
        centre = row["top"] + row["height"] / 2
        badge_x = PAD + INSET
        draw.ellipse((badge_x, centre - BADGE / 2, badge_x + BADGE, centre + BADGE / 2), fill=colour)
        centered_glyph(draw, str(index + 1), number_font, (badge_x + BADGE / 2, centre), NAVY)
        name = (visuals[index] or {}).get("icon") if index < len(visuals) else None
        sticker = icon(name or picked[index][0], STICKER, colour, sticker=True)
        image.paste(sticker, (badge_x + BADGE + 18, int(centre - sticker.height / 2)), sticker)
        layout = row["layout"]
        block = layout["bbox"][3] - layout["bbox"][1]
        text_y = centre - block / 2
        draw.multiline_text((ROW_X - layout["bbox"][0], text_y - layout["bbox"][1]), layout["text"],
                            fill=COLORS["body"], font=layout["font"], spacing=layout["spacing"])
        regions[f"row{index}"] = (badge_x, row["top"], W - PAD - INSET, row["top"] + row["height"])

    if footer:
        source_end = fit_text(draw, footer, font, (PAD, source_y, W - 2 * PAD, 34), 26, COLORS["muted"],
                              minimum=22, max_lines=1)
        regions["source"] = (PAD, source_y, W - PAD, source_end)
    footer_brand_regions = _footer(draw, font, branding, footer_y, accent)
    community_y = H - PAD - 30
    community_end = fit_text(draw, branding["community"], font, (PAD, community_y, W - 2 * PAD, 30), 24,
                             COLORS["muted"], minimum=22, max_lines=1)
    regions["community"] = (PAD, community_y, W - PAD, community_end)
    check_layout(regions, (W, H))
    image.convert("RGB").save(path)
    return {"regions": regions, "branding": footer_brand_regions}


def _footer(draw, font, branding, y, accent):
    from .poster import footer_brand
    return footer_brand(draw, font, branding, y, {"cyan": accent, "border": accent})
