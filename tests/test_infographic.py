"""The image post has one glance to work with, so the card has to carry the whole post."""
import pytest
from PIL import Image, ImageDraw

from aic_page.generation import WorkflowError
from aic_page.infographic import H, PAD, W, render_infographic, rows_layout
from aic_page.media import font_path
from aic_page.reel import load_branding
from aic_page.storage import Store

SLIDES = ["Bạn có bao giờ muốn biết nhanh nội dung một bức ảnh mà không cần tự mình mô tả không?",
          "Các mô hình ngôn ngữ gần đây đã có khả năng nhìn và phân tích hình ảnh.",
          "Đầu tiên, bạn cần chọn một mô hình có khả năng phân tích hình ảnh.",
          "Tiếp theo, cung cấp hình ảnh đó cho mô hình qua đường link hoặc mã Base64.",
          "Sau đó, đặt câu hỏi cụ thể về những gì bạn muốn biết trong ảnh.",
          "Điều cần nhớ là bạn cần cung cấp ảnh chất lượng và đúng cách."]
VISUALS = [{"kind": "panel", "labels": []}, {"kind": "list", "icon": "chart", "labels": ["a", "b"]},
           {"kind": "note", "icon": "gear", "labels": ["c"]}, {"kind": "steps", "icon": "image", "labels": ["d", "e"]},
           {"kind": "note", "icon": "chat", "labels": ["f"]}, {"kind": "note", "icon": "check", "labels": ["g"]}]


def render(tmp_path, title="Làm sao để AI nhìn và hiểu nội dung bức ảnh?", slides=None, visuals=None):
    path = tmp_path / "card.png"
    render_infographic(path, font_path(Store(tmp_path / "data")), title, slides or SLIDES,
                       visuals if visuals is not None else VISUALS, load_branding(),
                       "Nguồn: developers.openai.com • kiểm tra 24/09/2026", seed="7")
    return path


def test_card_is_feed_sized_and_shows_every_line(tmp_path):
    with Image.open(render(tmp_path)) as card:
        assert card.size == (W, H) == (1080, 1350)
    font = font_path(Store(tmp_path / "data"))
    from PIL import ImageDraw
    draw = ImageDraw.Draw(Image.new("RGB", (W, H)))
    rows, size = rows_layout(draw, SLIDES, font, 400, 1050)
    assert len(rows) == len(SLIDES) and size >= 24
    for row, text in zip(rows, SLIDES):
        # every word of every line survives the wrapping: nothing is cut and nothing is summarised
        assert row["layout"]["text"].split() == text.split()
    assert all(a["top"] + a["height"] <= b["top"] for a, b in zip(rows, rows[1:]))


def test_card_uses_the_icon_the_video_chose_for_that_slide(tmp_path):
    """A card and a Reel from the same post should show the same symbol for the same line."""
    import numpy as np
    chosen = np.asarray(Image.open(render(tmp_path)).convert("RGB")).astype(int)
    blank = np.asarray(Image.open(render(tmp_path, visuals=[])).convert("RGB")).astype(int)
    assert np.abs(chosen - blank).max() > 40, "the stored spec made no difference to the drawing"


def test_a_line_too_long_for_the_card_is_refused_rather_than_trimmed(tmp_path):
    with pytest.raises(WorkflowError, match="media_overflow"):
        render(tmp_path, slides=["Một câu rất dài. " * 40] * 6)


def test_nothing_is_drawn_outside_the_margins(tmp_path):
    import numpy as np
    page = np.asarray(Image.open(render(tmp_path)).convert("L")).astype(int)
    background = np.asarray(Image.open(render(tmp_path, title="A", slides=["B"] * 6)).convert("L")).astype(int)
    ink = np.abs(page - background) > 40
    rows, columns = np.where(ink.any(axis=1))[0], np.where(ink.any(axis=0))[0]
    assert PAD <= columns.min() and columns.max() <= W - PAD
    assert PAD <= rows.min() and rows.max() <= H - PAD


# Worst-case Vietnamese: every one of these stacks a mark above AND hangs one below on the same line, which
# is what made the title overlap. "ể" is a hook over a circumflex; "ạ ụ ợ" hang a dot underneath.
STACKED = [
    "Tại sao AI không hiểu ý bạn và cách khắc phục?",
    "Điều cần nhớ khi dựng video: đặt mục tiêu trước, rồi mới chọn mô hình phù hợp",
    "Bạn đã thử hỏi lại chưa? Cụ thể hơn một chút là đủ để kết quả khác hẳn",
    "Ghi âm cuộc họp rồi để AI tóm tắt: cách mình làm để tiết kiệm thời gian mỗi tuần",
]


def line_boxes(font, spacing, lines):
    """The ink bounds of each rendered line, measured at its real position in the block.

    Drawing the block with every other line blanked keeps the layout identical, so each line's ink is
    isolated without re-deriving Pillow's multiline maths.
    """
    import numpy as np
    boxes = []
    for index in range(len(lines)):
        canvas = Image.new("L", (1400, 900), 0)
        ImageDraw.Draw(canvas).multiline_text(
            (40, 80), "\n".join(text if n == index else "" for n, text in enumerate(lines)),
            fill=255, font=font, spacing=spacing)
        rows = np.where((np.asarray(canvas) > 60).any(axis=1))[0]
        assert len(rows), f"line {index} drew nothing"
        boxes.append((int(rows.min()), int(rows.max())))
    return boxes


def clearances(text, font_path, width, height, size, minimum, max_lines, line_height):
    from aic_page.poster import measure_text
    probe = ImageDraw.Draw(Image.new("L", (8, 8)))
    layout = measure_text(probe, text, font_path, width, height, size, minimum, max_lines, line_height)
    boxes = line_boxes(layout["font"], layout["spacing"], layout["lines"])
    return [b[0] - a[1] - 1 for a, b in zip(boxes, boxes[1:])]


@pytest.mark.parametrize("text", STACKED)
def test_title_lines_never_touch(tmp_path, text):
    from aic_page.infographic import LINE_HEIGHT, TITLE_H, TITLE_Y
    from aic_page.poster import bold_font
    font = bold_font(font_path(Store(tmp_path / "data")))
    gaps = clearances(text, font, W - 2 * PAD, TITLE_H, 74, 44, 3, LINE_HEIGHT)
    assert gaps, "this sample should wrap to more than one line"
    assert min(gaps) >= 6, f"title lines are {min(gaps)}px apart: {text}"


@pytest.mark.parametrize("text", STACKED)
def test_row_lines_never_touch(tmp_path, text):
    from aic_page.infographic import INSET, LINE_HEIGHT, ROW_X
    font = font_path(Store(tmp_path / "data"))
    gaps = clearances(text, font, W - ROW_X - PAD - INSET, 400, 40, 24, 3, LINE_HEIGHT)
    assert gaps and min(gaps) >= 6, f"row lines are {min(gaps)}px apart: {text}"


def test_brand_strip_lines_never_touch(tmp_path):
    """The footer tagline wraps to two lines of Vietnamese and had exactly zero pixels between them."""
    from aic_page.poster import (BRAND_FONT_SIZE, BRAND_NAME_WIDTH, BRAND_SLOGAN_SIZE, BRAND_SLOGAN_WIDTH,
                                 STACKED_LINE_HEIGHT, bold_font)
    font = font_path(Store(tmp_path / "data"))
    branding = load_branding()
    gaps = clearances(branding["tagline"], font, BRAND_SLOGAN_WIDTH, 84, BRAND_SLOGAN_SIZE, 24, 2,
                      STACKED_LINE_HEIGHT)
    assert gaps and min(gaps) >= 6, f"tagline lines are {min(gaps)}px apart"
    name = clearances(branding["page_name"], bold_font(font), BRAND_NAME_WIDTH, 80, BRAND_FONT_SIZE, 32, 2,
                      STACKED_LINE_HEIGHT)
    assert all(gap >= 6 for gap in name), f"page name lines are {name}px apart"


def test_a_battery_of_real_titles_and_slides_all_render(tmp_path):
    """Small layout faults only show on particular strings, so sweep a set that stresses every dimension."""
    long_line = "Ghi âm cuộc họp rồi để AI tóm tắt lại thành biên bản ngắn gọn mà vẫn đủ ý chính cho cả nhóm."
    cases = [
        ("Một chữ", ["Ngắn."] * 6),                                  # far too little text
        (STACKED[1], [long_line] * 6),                               # the most text that still has to fit
        (STACKED[0], STACKED + STACKED[:2]),                         # every stacked-diacritic sample
        ("AI", ["Bạn có thể dùng AI để làm gì?"] * 6),
        ("Dùng AI mỗi ngày: 7 việc nhỏ tiết kiệm được vài giờ mỗi tuần cho bạn", [long_line, "Ngắn."] * 3),
    ]
    for index, (title, slides) in enumerate(cases):
        path = tmp_path / f"card{index}.png"
        render_infographic(path, font_path(Store(tmp_path / "data")), title, slides, [], load_branding(),
                           "Nguồn: ai.google.dev", seed=str(index))
        with Image.open(path) as card:
            assert card.size == (W, H)
