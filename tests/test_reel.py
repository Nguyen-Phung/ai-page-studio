import math
import struct
import wave
from pathlib import Path

from PIL import Image

from aic_page.icons import NAMES, icon, pick_icon_sets
from aic_page.media import font_path
from aic_page.narration import DEFAULT_VOICE, SAMPLE_RATE, ffmpeg, prepare_narration
from aic_page.reel import (CAPTION_PAGE_CHARS, CAPTION_Y, LAYOUTS, ORPHAN_SLACK, Look,
                           caption_chunks, render_reel, video_scenes, word_times)
from aic_page.storage import Store


def tone(path: Path, seconds: float) -> Path:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(SAMPLE_RATE)
        audio.writeframes(b"".join(struct.pack("<h", int(4000 * math.sin(2 * math.pi * 300 * i / SAMPLE_RATE)))
                                   for i in range(round(seconds * SAMPLE_RATE))))
    return path


def test_every_icon_draws_something():
    for name in NAMES:
        art = icon(name, 120, "#42DCF6")
        assert art.size == (120, 120) and art.getchannel("A").getbbox() is not None, name
    assert icon("bulb", 100, "#42DCF6", sticker=True).size == (124, 124)


def test_icons_follow_meaning_and_never_repeat_back_to_back():
    picked = [names[0] for names in pick_icon_sets(
        ["Lưu ý: giới hạn của công cụ", "Tạo thư mục dự án", "Kiểm tra kết quả từng bước",
         "Gửi câu hỏi cho trợ lý", "Xin chào", "Xin chào"], support=0)]
    assert picked[:2] == ["warning", "folder"] and picked[2] == "check" and picked[3] == "chat"
    assert all(a != b for a, b in zip(picked, picked[1:]))


def test_caption_pages_keep_every_word_in_order_and_timing_fills_speech():
    text = "Tạo tệp CLAUDE.md ở thư mục gốc của dự án, rồi ghi quy ước vào đó."
    pages = caption_chunks(text)
    assert [w for page in pages for w in page] == text.split()
    # Tied to the page size rather than written out: this used to say 40, which silently stopped checking
    # anything the day the page size changed.
    widest = CAPTION_PAGE_CHARS + ORPHAN_SLACK
    assert all(len(" ".join(page)) <= widest for page in pages) and all(len(page) > 1 for page in pages)
    times = word_times(text, 4.0)
    assert times[0][0] == 0 and abs(times[-1][1] - 4.0) < 1e-9
    assert all(a[1] <= b[0] + 1e-9 for a, b in zip(times, times[1:]))


def test_look_is_reproducible_per_seed_and_differs_between_posts():
    """The random look now only picks colours, pattern and transitions: which illustration a slide gets is
    decided by what the slide says, not by a die roll."""
    first, again = Look("post-1-1", 8), Look("post-1-1", 8)
    assert (first.palette, first.pattern, first.layouts, first.transitions) == (again.palette, again.pattern, again.layouts, again.transitions)
    looks = {(Look(f"post-{i}-1", 8).palette, Look(f"post-{i}-1", 8).pattern,
              tuple(Look(f"post-{i}-1", 8).transitions)) for i in range(20)}
    assert len(looks) == 20
    assert all(a != b for a, b in zip(first.layouts, first.layouts[1:])) and set(first.layouts) <= set(LAYOUTS)


def test_reel_scenes_are_hook_points_cta():
    scenes = video_scenes("Hook", ["a", "b"], {})
    assert [s["kind"] for s in scenes] == ["hook", "point", "point", "cta"]
    assert scenes[0]["voice"] == "Hook" and "headline" not in scenes[1]


def test_rendered_reel_moves_and_shows_only_a_caption(tmp_path, monkeypatch):
    clips = {"Hook": tone(tmp_path / "h.wav", 1.6), "Tạo thư mục dự án": tone(tmp_path / "p.wav", 2.4),
             "Theo dõi": tone(tmp_path / "c.wav", 1.2)}
    monkeypatch.setattr("aic_page.narration.synthesize", lambda text, voice, cache: clips[text])
    scenes = [{"kind": "hook", "voice": "Hook"}, {"kind": "point", "voice": "Tạo thư mục dự án"},
              {"kind": "cta", "voice": "Theo dõi"}]
    timing = prepare_narration([s["voice"] for s in scenes], DEFAULT_VOICE, tmp_path, tmp_path / "cache")
    font = font_path(Store(tmp_path / "data"))
    video = render_reel(tmp_path, timing, scenes, font, "Hook")
    shots = []
    for index, stamp in enumerate((timing["slides"][1]["start"] + .9, timing["slides"][1]["start"] + 1.4)):
        frame = tmp_path / f"f{index}.png"
        ffmpeg(["-ss", str(stamp), "-i", str(video), "-frames:v", "1", str(frame)])
        shots.append(Image.open(frame).convert("RGB"))
    assert shots[0].size == (1080, 1920)
    assert shots[0].tobytes() != shots[1].tobytes()  # icon, rings and particles keep moving
    caption = shots[0].crop((0, CAPTION_Y, 1080, CAPTION_Y + 300))
    assert sum(1 for px in caption.getdata() if px[0] > 240 and px[1] > 240 and px[2] > 240) > 500  # white caption text
    audio = tmp_path / "audio.wav"
    ffmpeg(["-i", str(video), "-map", "0:a:0", str(audio)])
    with wave.open(str(audio), "rb") as check:
        assert abs(check.getnframes() / check.getframerate() - timing["duration"]) < .1


def test_presenter_artwork_is_cut_out_cached_and_sized():
    from aic_page.reel import TEACHER_H, artwork
    teacher = artwork("teacher", TEACHER_H)
    assert teacher.height == TEACHER_H and teacher.mode == "RGBA"
    assert artwork("teacher", TEACHER_H) is teacher          # cached: never resized per frame
    alpha = teacher.getchannel("A")
    assert alpha.getbbox() is not None
    corners = [alpha.getpixel(p) for p in ((0, 0), (teacher.width - 1, 0), (0, teacher.height - 1))]
    assert max(corners) == 0                                  # background really was removed
    opaque = sum(1 for v in alpha.getdata() if v > 200) / (teacher.width * teacher.height)
    assert .25 < opaque < .75, opaque                          # a standing figure, not a full rectangle


def test_caption_card_never_blinks_out_between_phrases(tmp_path):
    """A new caption page animates in, but the card must stay on screen in every single frame."""
    import numpy as np
    from aic_page.media import font_path
    from aic_page.reel import CAPTION_H, CAPTION_Y, FPS, Look, Scene
    from aic_page.icons import pick_icon_sets
    from aic_page.storage import Store
    text = "Theo dõi trang để xem thêm mẹo dùng AI mỗi ngày. Nhớ lưu video này để dùng khi cần nhé."
    scene = Scene(1, 4, {"kind": "point", "voice": text}, {"start": 0, "duration": 4.6, "speech_duration": 4.26},
                  pick_icon_sets([text])[0], Look("seed", 4), font_path(Store(tmp_path / "data")), )
    lit = []
    for frame in range(int(4.6 * FPS)):
        band = np.asarray(scene.draw(frame / FPS).crop((0, CAPTION_Y, 1080, CAPTION_Y + CAPTION_H)).convert("L"))
        lit.append(int((band > 230).sum()))
    assert min(lit) > 3000, f"caption vanished for a frame (min lit pixels {min(lit)})"


def test_glow_fades_to_nothing_at_its_edge():
    """The old radial gradient left a visible square of colour; the floor and illustration glows must not."""
    from aic_page.reel import soft_glow
    glow = soft_glow(240, 120, "#42DCF6", .5)
    alpha = glow.getchannel("A")
    assert alpha.getpixel((120, 60)) > 100                     # bright in the middle
    for point in ((0, 0), (239, 0), (0, 119), (239, 119),      # corners
                  (120, 0), (120, 119), (0, 60), (239, 60)):   # and edge midpoints
        assert alpha.getpixel(point) == 0, point


def test_orbiting_badges_are_hidden_behind_the_presenter(tmp_path):
    """A badge on the far half of the orbit must be covered by the presenter; one on the near half must show."""
    import numpy as np
    from aic_page.media import font_path
    from aic_page.reel import Look, Scene
    from aic_page.icons import pick_icon_sets
    from aic_page.storage import Store
    text = "Theo dõi trang để xem thêm mẹo dùng AI mỗi ngày."
    scene = Scene(7, 8, {"kind": "cta", "voice": text}, {"start": 0, "duration": 8, "speech_duration": 7.5},
                  pick_icon_sets([text])[0], Look("seed", 8), font_path(Store(tmp_path / "data")))
    art_alpha = np.asarray(scene.art.getchannel("A"))
    left, top = scene.stage_x - scene.art.width // 2, int(scene.feet - scene.art.height)

    def on_solid_body(x, y, pad=30):
        """True only where the presenter artwork is fully opaque, so a gap between arm and body never counts."""
        ax, ay = int(x - left), int(y - top)
        if not (pad <= ax < scene.art.width - pad and pad <= ay < scene.art.height - pad):
            return False
        return art_alpha[ay - pad:ay + pad, ax - pad:ax + pad].min() > 240

    def without_badges(t):
        keep, scene.badges = scene.badges, []
        try:
            return np.asarray(scene.draw(t).convert("RGB")).astype(int)
        finally:
            scene.badges = keep

    behind = front = None
    for step in range(24, 8 * 24):            # skip the first second, while the badges are still appearing
        t = step / 24
        for k in range(len(scene.badges)):
            angle = math.tau * (t / 7 + k / len(scene.badges)) + .4
            depth = math.sin(angle)
            x, y = scene.stage_x + 430 * math.cos(angle), scene.orbit_y + 250 * depth
            if behind is None and depth < -.5 and on_solid_body(x, y):
                behind = (t, int(x), int(y))
            if front is None and depth > .1 and y < 1080 and abs(x - scene.stage_x) > 250:
                front = (t, int(x), int(y))    # near side, clear of the caption card
    assert behind and front, "the orbit never produced both a hidden and a visible badge"

    for label, (t, x, y), expect_change in (("behind", behind, False), ("front", front, True)):
        patch = slice(y - 20, y + 20), slice(x - 20, x + 20)
        changed = np.abs(np.asarray(scene.draw(t).convert("RGB")).astype(int)[patch] - without_badges(t)[patch]).max()
        if expect_change:
            assert changed > 30, "a badge on the near side of the orbit was not drawn"
        else:
            # a real overwrite scores in the hundreds; a couple of levels is another badge's soft shadow grazing
            assert changed <= 5, f"a badge behind the presenter was painted over them ({changed})"


VISUAL_CASES = [
    ("meter", "warning", ["hạn mức", "cạn"], "Khi hạn mức miễn phí cạn, yêu cầu tiếp theo bị từ chối."),
    ("steps", "search", ["mở trang khóa", "xem hạn mức", "chạy lại"], "Mở trang quản lý khóa để xem hạn mức."),
    ("steps", "gear", ["mở cấu hình", "thêm bối cảnh", "lưu lại", "chạy thử"], "Thêm bối cảnh rồi chạy thử."),
    ("compare", "target", ["hỏi mơ hồ", "hỏi rõ ràng"], "Viết một câu hỏi rõ ràng thay vì hỏi lại nhiều lần."),
    ("list", "check", ["bối cảnh", "ví dụ", "giới hạn"], "Một câu hỏi tốt cần bối cảnh, ví dụ và giới hạn."),
    ("list", "book", ["một", "hai", "ba", "bốn"], "Bốn thứ cần nhớ khi viết câu hỏi cho trợ lý."),
    ("note", "bulb", ["Ảnh chất lượng"], "Điều cần nhớ là bạn phải cung cấp ảnh chất lượng."),
    ("panel", "bulb", [], "AI chỉ đoán theo những gì bạn đưa vào."),
    ("orbit", "globe", [], "AI chỉ đoán theo những gì bạn đưa vào."),
]


def build_scene(tmp_path, index, kind, icon_name, labels, text):
    from aic_page.reel import Look, Scene
    from aic_page.icons import pick_icon_sets
    data = {"kind": "point", "voice": text, "visual": {"kind": kind, "icon": icon_name, "labels": labels}}
    return Scene(index, 8, data, {"start": 0, "duration": 5, "speech_duration": 4.4},
                 pick_icon_sets([text])[0], Look("look", 8), font_path(Store(tmp_path / "data")))


def test_every_illustration_stays_inside_its_safe_area(tmp_path):
    """The illustration may never reach the presenter, the caption card or the Reels interface. Drawn on its
    own so the measurement is of the illustration alone, at several moments of its entrance."""
    import numpy as np
    from aic_page.reel import ART_BOTTOM, ART_LEFT, ART_RIGHT, ART_TOP, H, W
    for index, (kind, icon_name, labels, text) in enumerate(VISUAL_CASES):
        scene = build_scene(tmp_path, index, kind, icon_name, labels, text)
        assert scene.layout == kind, f"{kind} spec was not used"
        for t in (0.4, 1.2, 2.6, 4.8):
            canvas = Image.new("RGB", (W, H), (0, 0, 0))
            scene.draw_hero(canvas, t)
            lit = np.asarray(canvas.convert("L")) > 8      # the glow fades to nothing, so ignore its tail
            rows, columns = np.where(lit.any(axis=1))[0], np.where(lit.any(axis=0))[0]
            if not len(rows):
                continue
            box = (columns.min(), rows.min(), columns.max(), rows.max())
            assert ART_LEFT <= box[0] and box[2] <= ART_RIGHT, f"{kind} at t={t} spills sideways: {box}"
            assert ART_TOP <= box[1] and box[3] <= ART_BOTTOM, f"{kind} at t={t} spills vertically: {box}"


def test_illustration_follows_the_slide_and_falls_back_when_the_spec_is_unusable(tmp_path):
    """Two slides that mean different things must not get the same picture; a broken spec must still render."""
    import numpy as np
    from aic_page.reel import DIAGRAMS
    frames = []
    for index, (kind, icon_name, labels, text) in enumerate(VISUAL_CASES[:5]):
        scene = build_scene(tmp_path, index, kind, icon_name, labels, text)
        frames.append(np.asarray(scene.draw(2.6).convert("RGB")).astype(int))
    for a in range(len(frames)):
        for b in range(a + 1, len(frames)):
            differing = (np.abs(frames[a] - frames[b]).max(axis=2) > 24).mean()
            assert differing > .02, f"slides {a} and {b} drew nearly the same thing ({differing:.3%})"
    from aic_page.reel import Look, Scene
    from aic_page.icons import pick_icon_sets
    text = "Một câu hỏi tốt cần bối cảnh, ví dụ và giới hạn."
    for broken in ({"kind": "hologram", "labels": ["bối cảnh"]}, {"kind": "steps", "labels": []},
                   {"kind": "compare", "icon": "no-such-icon"}, {}, None):
        scene = Scene(1, 8, {"kind": "point", "voice": text, "visual": broken},
                      {"start": 0, "duration": 5, "speech_duration": 4.4},
                      pick_icon_sets([text])[0], Look("look", 8), font_path(Store(tmp_path / "data")))
        assert scene.layout not in DIAGRAMS, f"{broken} should not have produced a diagram"
        assert scene.draw(2.6).size == (1080, 1920)


def test_a_caption_page_does_not_end_on_a_word_that_needs_the_next_one():
    """Pages used to break purely on width, which left 19% of them ending mid-phrase on the real Page.

    "Khóa học AI Agents Course của" sat on screen for a second and a half before "Hugging Face" arrived.
    Vietnamese puts the qualifier after the word that needs it, so a page ending on "của", "để" or "cho"
    reads as an unfinished thought - and a viewer scrolling Reels reads the page, not the sentence.
    """
    from aic_page.reel import DANGLING_WORDS, caption_chunks

    cases = ["Khóa học AI Agents Course của Hugging Face gom toàn bộ lý thuyết",
             "Bạn muốn tự tạo một AI Agent cho riêng mình nhưng không biết bắt đầu",
             "Xóa toàn bộ bối cảnh hiện tại để làm trống bộ nhớ giữa các công việc",
             "Việc thực thi mã lệnh hoàn toàn là trách nhiệm của bạn"]
    for text in cases:
        pages = caption_chunks(text)
        for page in pages[:-1]:
            last = page[-1].strip(".,!?;:…").lower()
            assert last not in DANGLING_WORDS, f"{text!r} -> page ends on {last!r}: {pages}"


def test_fixing_a_dangling_page_never_loses_or_reorders_a_word():
    """The caption is what the voice reads, so moving a word between pages must not change the sentence."""
    from aic_page.reel import caption_chunks

    for text in ["Khóa học AI Agents Course của Hugging Face gom toàn bộ lý thuyết",
                 "Mỗi công cụ được thiết kế cho một môi trường chạy và cách lưu trữ khác nhau",
                 "nếu hệ thống bên ngoài bị lỗi thì mô hình cũng không thể hoàn thành",
                 "Ngắn.", "của", "một hai ba"]:
        assert [w for page in caption_chunks(text) for w in page] == text.split(), text


def test_a_page_is_left_alone_when_moving_the_word_would_overfill_the_next_one():
    """A page that will not fit is worse than a page that ends awkwardly, so the fix knows when to stop."""
    from aic_page.reel import caption_chunks

    text = "Bạn cần chuẩn bị thật kỹ phần của chuyển đổi âm thanh sang văn bản chính xác"
    pages = caption_chunks(text, max_chars=34)
    for page in pages:
        assert len(" ".join(page)) <= 34 + 6, f"a page grew past what the frame can show: {page}"


def words_of(text, width_per_char=10.0):
    """Caption items the way the renderer builds them: (word number, text, measured width)."""
    return [(n, w, width_per_char * len(w)) for n, w in enumerate(text.split())]


def shapes(rows):
    return [" ".join(text for _, text, _ in row) for row in rows]


def test_a_caption_line_does_not_strand_one_syllable_of_a_word_on_its_own():
    """Greedy filling packed line one to the edge and dropped the remainder onto line two.

    In Vietnamese that regularly cuts a word in half, because each syllable is written separately: the real
    Page rendered "nhập bằng tài khoản cá" above "nhân", and "Lấy khóa truy cập từ hệ" above "thống". Of the
    multi-line caption pages on seven finished Reels, 19% broke a word this way.
    """
    from aic_page.reel import wrap_rows

    space, limit = 10.0, 230.0
    for text in ["nhập bằng tài khoản cá nhân",
                 "Lấy khóa truy cập từ hệ thống",
                 "nhưng ngại viết lại mã nguồn",
                 "Khóa học AI Agents Course"]:
        rows = wrap_rows(words_of(text), limit, space)
        assert len(rows) > 1, f"the test case no longer wraps: {text}"
        assert len(rows[-1]) > 1, f"{text!r} stranded one word: {shapes(rows)}"


def test_balancing_never_adds_a_line_loses_a_word_or_overflows_the_card():
    """The card grows taller with every line and the caption must still read as the sentence it came from."""
    from aic_page.reel import row_width, wrap_rows

    space, limit = 10.0, 230.0
    for text in ["nhập bằng tài khoản cá nhân", "một", "một hai", "Ngắn gọn thôi",
                 "Bạn muốn tự tạo một AI Agent cho riêng mình nhưng không biết bắt đầu từ đâu cả",
                 "giữa ngôn ngữ tự nhiên và các hành động"]:
        items = words_of(text)
        rows = wrap_rows(items, limit, space)
        assert [t for row in rows for _, t, _ in row] == text.split(), text
        for row in rows:
            assert row_width(row, 0, len(row), space) <= limit or len(row) == 1, shapes(rows)
        # a greedy fill is the fewest lines any left-to-right layout can use; balancing must match it
        greedy, used = 1, 0.0
        for _, _, width in items:
            if used and used + width > limit:
                greedy += 1
                used = 0.0
            used += width + space
        assert len(rows) == greedy, f"{text!r} became taller: {shapes(rows)}"


def test_a_page_that_fits_on_one_line_is_left_on_one_line():
    from aic_page.reel import wrap_rows

    rows = wrap_rows(words_of("vừa đủ một dòng"), 230.0, 10.0)
    assert len(rows) == 1 and shapes(rows) == ["vừa đủ một dòng"]


def test_a_single_word_wider_than_the_card_still_gets_a_line():
    """Nothing can be done about it, but it must not vanish or send the layout into a loop."""
    from aic_page.reel import wrap_rows

    rows = wrap_rows(words_of("phản-hồi-rất-dài-không-cắt-được vừa"), 120.0, 10.0)
    assert [t for row in rows for _, t, _ in row] == ["phản-hồi-rất-dài-không-cắt-được", "vừa"]


def test_a_caption_page_is_sized_to_what_the_card_can_actually_draw(tmp_path):
    """The page size and the rendered line width are one measurement, and nothing used to connect them.

    Pages were cut at 34 characters while a line of the real font holds about 25, so almost every page
    spilled a few syllables onto a second line - and in Vietnamese a spill of a few syllables is usually the
    back half of a word. If the font, the card width or the page size is ever changed, this fails rather
    than quietly going back to splitting words.
    """
    from PIL import Image, ImageDraw, ImageFont

    from aic_page.media import font_path
    from aic_page.poster import bold_font
    from aic_page.reel import CAPTION_PAGE_CHARS, CARD_MARGIN, CARD_PAD, W
    from aic_page.storage import Store

    store = Store(tmp_path / "data")
    face = ImageFont.truetype(bold_font(font_path(store)), 70)
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    limit = W - 2 * (CARD_MARGIN + CARD_PAD)

    sample = "Lấy khóa truy cập từ hệ thống của DeepSeek rồi lưu lại cấu hình cho ứng dụng"
    per_line = max(n for n in range(1, len(sample) + 1) if probe.textlength(sample[:n], font=face) <= limit)

    # A page is meant to fill two lines. Below one and a half it spills only a few syllables onto the second
    # line - which is how words were being cut in half - and above two it needs a third line and covers more
    # of the picture. The old value of 34 against a 26-character line sat squarely in the bad range.
    assert 1.5 * per_line <= CAPTION_PAGE_CHARS <= 2 * per_line, (
        f"a page holds {CAPTION_PAGE_CHARS} characters but a line draws {per_line}: "
        f"it should sit between {1.5 * per_line:.0f} and {2 * per_line} so a page fills two lines")
