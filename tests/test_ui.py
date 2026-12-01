import json

from pathlib import Path
from streamlit.testing.v1 import AppTest
from aic_page.storage import Store
from aic_page.media import build_media
from test_workflow import add_post


def open_app(tmp_path, monkeypatch, name):
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(tmp_path / name))
    store = Store(tmp_path / name)
    return store, AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20)


def labels(app):
    return [expander.label for expander in app.expander]


def second_post(store, kind, title):
    """Another post beside the one add_post made, with a title of its own.

    add_post cannot simply be called twice: it seeds a source whose URL is unique, and it gives every post
    the same title, so two of them could not be told apart on screen. This clones the first post's document
    and names the new one, which is what these tests are about - telling two posts apart at a glance.
    """
    base = store.rows("SELECT * FROM posts ORDER BY id LIMIT 1")[0]
    return store.execute("""INSERT INTO posts(document_id,title,body,slides,evidence,topic,kind,scheduled,created)
      VALUES (?,?,?,?,?,?,?,datetime(?,'+1 day'),?)""",
                         (base["document_id"], title, base["body"], base["slides"], base["evidence"],
                          title, kind, base["scheduled"], base["created"]))


VI = json.loads((Path(__file__).resolve().parents[1] / "locales" / "vi.json").read_text(encoding="utf-8"))


def test_all_screens_and_languages(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(tmp_path / "ui"))
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20)
    app.run()
    assert not app.exception
    for lang in ("vi", "en", "ja"):
        app.sidebar.selectbox[0].set_value(lang).run()
        for screen in ("overview", "create", "sources", "review", "calendar", "history", "reports"):
            app.sidebar.radio[0].set_value(screen).run()
            assert not app.exception, (lang, screen, app.exception)


def test_populated_review_and_approval(tmp_path, monkeypatch):
    location = tmp_path / "populated"
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(location))
    store = Store(location)
    pid = add_post(store)
    build_media(store, pid)
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("review").run()
    assert not app.exception
    app.checkbox(key=f"checked{pid}r1").check().run()
    app.button(key=f"approve{pid}").click().run()
    assert not app.exception
    assert store.post(pid)["status"] == "approved"
    for lang in ("en", "ja"):
        app.sidebar.selectbox[0].set_value(lang).run()
        assert not app.exception
    app.sidebar.radio[0].set_value("calendar").run()
    assert not app.exception


def test_reject_button_revives_to_pending_on_edit(tmp_path, monkeypatch):
    location = tmp_path / "rejectable"
    monkeypatch.setenv("AUTOMATIONFACE_DATA_DIR", str(location))
    store = Store(location)
    pid = add_post(store)
    build_media(store, pid)
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=20).run()
    app.sidebar.radio[0].set_value("review").run()
    app.checkbox(key=f"checked{pid}r1").check().run()
    app.text_input(key=f"reason{pid}r1").set_value("thiếu ví dụ").run()
    app.button(key=f"reject{pid}").click().run()
    assert not app.exception
    assert store.post(pid)["status"] == "rejected"
    for lang in ("en", "ja"):
        app.sidebar.selectbox[0].set_value(lang).run()
        assert not app.exception
    app.sidebar.selectbox[0].set_value("vi").run()
    app.sidebar.radio[0].set_value("calendar").run()
    assert not app.exception
    titles = [expander.label for expander in app.expander]
    assert not any(post["title"] in label for label in titles for post in [store.post(pid)])


def test_review_says_which_posts_are_video_which_are_image_and_which_lack_media(tmp_path, monkeypatch):
    """The reason this screen gets read after drafting: which posts still need a video or a picture made.

    A title and a status alone could not answer that, so a week that came out half-built looked finished
    and the missing media was only noticed at the point of approving it.
    """
    store, app = open_app(tmp_path, monkeypatch, "marks")
    ready = add_post(store, "image")
    build_media(store, ready)
    second_post(store, "video", "Bài video chưa dựng")
    app.run()
    app.sidebar.radio[0].set_value("review").run()
    assert not app.exception

    built = [label for label in labels(app) if store.post(ready)["title"] in label]
    missing = [label for label in labels(app) if "Bài video chưa dựng" in label]
    assert len(built) == 1 and len(missing) == 1, labels(app)

    assert VI["image"] in built[0] and "🖼️" in built[0]
    assert VI["video"] in missing[0] and "🎬" in missing[0]
    assert VI["media_missing"] in missing[0], "a post with no video was not flagged"
    assert VI["media_missing"] not in built[0], "a post whose media exists was flagged as missing"
    assert any(VI["media_missing"] in warning.value for warning in app.warning), \
        "the screen never said how many posts are still waiting for media"


def test_editing_a_post_puts_it_back_on_the_list_of_things_needing_media(tmp_path, monkeypatch):
    """Editing drops the old picture, because it still showed the old wording. The screen has to say so.

    Without the mark, a post edited after its image was made looks exactly like one that is ready, and the
    edit would go out with no image at all.
    """
    from aic_page.workflow import edit

    store, app = open_app(tmp_path, monkeypatch, "stale")
    pid = add_post(store, "image")
    build_media(store, pid)
    app.run()
    app.sidebar.radio[0].set_value("review").run()
    fresh = [label for label in labels(app) if store.post(pid)["title"] in label]
    assert fresh and VI["media_missing"] not in fresh[0], "a post with an image was flagged as missing one"

    post = store.post(pid)
    edit(store, pid, {"title": post["title"], "body": post["body"] + " Một câu bổ sung.",
                      "slides": json.loads(post["slides"]), "evidence": json.loads(post["evidence"]),
                      "topic": post["topic"]}, post["scheduled"])
    assert store.post(pid)["asset"] is None, "the edit kept an image made for the old wording"
    app.run()
    app.sidebar.radio[0].set_value("review").run()
    assert not app.exception
    stale = [label for label in labels(app) if store.post(pid)["title"] in label]
    assert stale and VI["media_missing"] in stale[0], "the post lost its image and the screen did not say so"


def test_published_posts_move_off_the_calendar_and_into_history(tmp_path, monkeypatch):
    """Posts that have landed need nothing; leaving them on the Calendar buried the ones that do need work."""
    store, app = open_app(tmp_path, monkeypatch, "split")
    landed = add_post(store, "image")
    store.execute("UPDATE posts SET status='published',remote_id='123_800' WHERE id=?", (landed,))
    waiting = second_post(store, "video", "Bài đang chờ đối soát")
    store.execute("UPDATE posts SET status='scheduled',remote_id='701' WHERE id=?", (waiting,))
    app.run()

    app.sidebar.radio[0].set_value("calendar").run()
    assert not app.exception
    on_calendar = labels(app)
    assert any("Bài đang chờ đối soát" in label for label in on_calendar), "the post still needing work is gone"
    assert not any(store.post(landed)["title"] in label for label in on_calendar), \
        "a published post is still cluttering the Calendar"

    app.sidebar.radio[0].set_value("history").run()
    assert not app.exception
    in_history = labels(app)
    assert any(store.post(landed)["title"] in label for label in in_history), "the published post is nowhere"
    assert not any("Bài đang chờ đối soát" in label for label in in_history), \
        "a post that has not been published yet turned up in History"
