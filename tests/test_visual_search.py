"""Asistanın görsel araması: benzerlik sıralaması, dosya başına en iyi parça, süzgeçler ve modelle doğrulama."""
import io
import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import visual_index, visual_search
from app.config import settings
from app.models import VECTOR_DIMENSIONS, File, FileVector, User

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def _vector(similarity: float) -> list[float]:
    """Sorgu vektörüne ([1, 0, 0, ...]) benzerliği [similarity] olan birim vektör."""
    v = [0.0] * VECTOR_DIMENSIONS
    v[0] = similarity
    v[1] = math.sqrt(max(0.0, 1.0 - similarity * similarity))
    return v


class FakeEmbedder:
    def __init__(self):
        self.queries: list[str] = []

    def images(self, images):
        raise AssertionError("aramada resim vektörü üretilmemeli")

    def query(self, text):
        self.queries.append(text)
        return _vector(1.0)


def _png(color: str) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (200, 150), color).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture()
def embedder(monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr(settings, "visual_index_enabled", True)
    monkeypatch.setattr(visual_index, "_embedder", fake)
    return fake


@pytest.fixture()
def no_verify(monkeypatch):
    monkeypatch.setattr(settings, "visual_verify_enabled", False)


@pytest.fixture()
def owner(client, login_as, session_factory, storage):
    """Giriş yapmış kullanıcı ve görsel parçalarıyla dosya ekleyen yardımcı."""
    login_as(uid="uid-1", email="ali@example.com")
    client.get("/me")
    with session_factory() as db:
        user_id = db.scalar(select(User.id))

    def add(name, mime="image/png", parts=(), days_ago=0, trashed=False, data=None, scanned=True, user=None,
            created=None):
        key = f"k/{uuid.uuid4()}"
        if data is not None:
            storage.put_object(key, data, mime)
        with session_factory() as db:
            f = File(
                user_id=user or user_id, name=name, size=len(data or b"x"), mime_type=mime, status="ready",
                storage_key=key, created_at=created or NOW - timedelta(days=days_ago),
                deleted_at=NOW if trashed else None,
            )
            db.add(f)
            db.flush()
            for kind, position, similarity in parts:
                db.add(FileVector(file_id=f.id, kind=kind, position=position, embedding=_vector(similarity)))
            if scanned and not parts:
                db.add(FileVector(file_id=f.id, kind="empty", position=None, embedding=None))
            db.commit()
            return f.id

    add.user_id = user_id
    return add


def _search(client, **params):
    r = client.get("/assistant/visual", params={"q": "köpek", **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_disabled_visual_search_is_503(client, owner, monkeypatch):
    monkeypatch.setattr(settings, "visual_index_enabled", False)
    r = client.get("/assistant/visual", params={"q": "köpek"})
    assert r.status_code == 503
    assert r.json()["detail"] == "Görsel arama kapalı."
    r = client.get("/assistant/visual", params={"q": "köpek"}, headers={"Accept-Language": "en"})
    assert r.json()["detail"] == "Visual search is turned off."


def test_model_that_cannot_load_is_503(client, owner, monkeypatch):
    class Broken(FakeEmbedder):
        def query(self, text):
            raise visual_index.EmbedderUnavailable("paket yok")

    monkeypatch.setattr(settings, "visual_index_enabled", True)
    monkeypatch.setattr(visual_index, "_embedder", Broken())
    r = client.get("/assistant/visual", params={"q": "köpek"})
    assert r.status_code == 503
    assert "yüklenemedi" in r.json()["detail"]


def test_ranked_by_similarity_with_best_part_of_each_file(client, owner, embedder, no_verify):
    owner("kedi.jpg", parts=[("image", None, 0.20)])
    owner("kopek.jpg", parts=[("image", None, 0.62)])
    owner("rapor.pdf", "application/pdf", parts=[("page", 2, 0.30), ("page", 5, 0.48)])
    owner("tatil.mp4", "video/mp4", parts=[("frame", 0, 0.10), ("frame", 35, 0.55)])

    r = _search(client)

    assert [(x["file"]["name"], x["match"]["kind"], x["match"]["position"]) for x in r["files"]] == [
        ("kopek.jpg", "image", None),
        ("tatil.mp4", "frame", 35),
        ("rapor.pdf", "page", 5),
        ("kedi.jpg", "image", None),
    ]
    assert r["files"][0]["match"]["score"] == pytest.approx(0.62, abs=1e-3)
    assert r["files"][0]["match"]["verified"] is None
    assert (r["checked"], r["rejected"], r["pending"]) == (0, 0, 0)
    assert embedder.queries == ["köpek"]


def test_limit_and_min_score(client, owner, embedder, no_verify, monkeypatch):
    for i in range(5):
        owner(f"r{i}.jpg", parts=[("image", None, 0.1 * (i + 1))])

    assert [x["file"]["name"] for x in _search(client, limit=2)["files"]] == ["r4.jpg", "r3.jpg"]
    monkeypatch.setattr(settings, "visual_search_min_score", 0.35)
    assert [x["file"]["name"] for x in _search(client)["files"]] == ["r4.jpg", "r3.jpg"]


def test_filters_apply(client, owner, embedder, no_verify):
    owner("foto.jpg", parts=[("image", None, 0.5)], days_ago=0)
    owner("eski.jpg", parts=[("image", None, 0.6)], days_ago=40)
    owner("belge.pdf", "application/pdf", parts=[("page", 1, 0.7)])

    assert [x["file"]["name"] for x in _search(client, kind="image")["files"]] == ["eski.jpg", "foto.jpg"]
    since = (NOW - timedelta(days=7)).isoformat()
    assert [x["file"]["name"] for x in _search(client, kind="image", since=since)["files"]] == ["foto.jpg"]
    assert [x["file"]["name"] for x in _search(client, kind="document")["files"]] == ["belge.pdf"]


def test_hides_trashed_and_others_files(client, owner, embedder, no_verify, login_as, session_factory):
    owner("benim.jpg", parts=[("image", None, 0.4)])
    owner("copte.jpg", parts=[("image", None, 0.9)], trashed=True)
    login_as(uid="uid-2", email="veli@example.com")
    client.get("/me")
    with session_factory() as db:
        other = db.scalar(select(User.id).where(User.id != owner.user_id))
    owner("baskasinin.jpg", parts=[("image", None, 0.95)], user=other)

    assert [x["file"]["name"] for x in _search(client)["files"]] == ["baskasinin.jpg"]
    login_as(uid="uid-1", email="ali@example.com")
    assert [x["file"]["name"] for x in _search(client)["files"]] == ["benim.jpg"]


def test_pending_counts_files_not_scanned_yet(client, owner, embedder, no_verify):
    owner("taranmis.jpg", parts=[("image", None, 0.4)])
    owner("bos.txt", "text/plain")
    owner("yeni1.jpg", scanned=False)
    owner("yeni2.jpg", scanned=False)
    owner("yeni.pdf", "application/pdf", scanned=False)

    assert _search(client)["pending"] == 3
    assert _search(client, kind="image")["pending"] == 2


def test_model_verification_drops_rejected_candidates(client, owner, embedder, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    monkeypatch.setattr(settings, "visual_verify_count", 3)
    asked = []

    def fake_ask(image, label):
        color = image.getpixel((10, 10))
        asked.append((color, label))
        return {(255, 0, 0): True, (0, 0, 255): False}.get(color)

    monkeypatch.setattr(visual_search, "ask_model", fake_ask)
    owner("kirmizi.png", parts=[("image", None, 0.5)], data=_png("red"))
    owner("mavi.png", parts=[("image", None, 0.9)], data=_png("blue"))
    owner("yesil.png", parts=[("image", None, 0.4)], data=_png("lime"))
    owner("sarı.png", parts=[("image", None, 0.3)], data=_png("yellow"))  # 4. sırada: modele sorulmaz

    r = _search(client)

    assert [(x["file"]["name"], x["match"]["verified"]) for x in r["files"]] == [
        ("kirmizi.png", True),
        ("yesil.png", None),
    ]
    assert (r["checked"], r["rejected"]) == (3, 1)
    assert sorted(label for _, label in asked) == ["köpek"] * 3


def test_verification_can_be_turned_off_per_request(client, owner, embedder, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    monkeypatch.setattr(visual_search, "ask_model", lambda image, label: pytest.fail("modele sorulmamalı"))
    owner("a.png", parts=[("image", None, 0.5)], data=_png("red"))

    r = _search(client, verify="false")

    assert r["checked"] == 0
    assert [x["file"]["name"] for x in r["files"]] == ["a.png"]


def test_without_llm_no_verification(client, owner, embedder, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(visual_search, "ask_model", lambda image, label: pytest.fail("modele sorulmamalı"))
    owner("a.png", parts=[("image", None, 0.5)], data=_png("red"))

    assert _search(client)["checked"] == 0


def test_part_image_finds_the_matching_pdf_page():
    import pymupdf

    doc = pymupdf.open()
    doc.new_page(width=200, height=200)  # yalnızca yazı: atlanır
    page = doc.new_page(width=200, height=200)
    page.insert_image(pymupdf.Rect(0, 0, 200, 200), stream=_png("red"))
    data = doc.tobytes()

    image = visual_search.part_image(data, "belge.pdf", "application/pdf", "page", 2)

    assert image is not None
    assert image.getpixel((50, 50))[0] > 200
    assert visual_search.part_image(data, "belge.pdf", "application/pdf", "page", 1) is None
    assert visual_search.part_image(b"bozuk", "belge.pdf", "application/pdf", "page", 1) is None


@pytest.mark.parametrize(
    "answer,verdict",
    [
        ("EVET", True), ("Evet.", True), ("**Evet**", True), ("yes", True), ("Var", True),
        ("HAYIR", False), ("Hayır, görselde kedi var.", False), ("No.", False), ("yok", False),
        ("Emin değilim", None), ("", None),
    ],
)
def test_parse_answer(answer, verdict):
    assert visual_search.parse_answer(answer) == verdict


def test_ask_model_sends_image_and_question(monkeypatch):
    from PIL import Image

    sent = {}

    def fake_chat(system, content, max_tokens=None):
        sent.update(system=system, content=content, max_tokens=max_tokens)
        return "EVET"

    monkeypatch.setattr(visual_search.summarize, "_chat", fake_chat)

    assert visual_search.ask_model(Image.new("RGB", (64, 64), "red"), "köpek") is True
    image, question = sent["content"]
    assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "“köpek”" in question["text"] and "EVET ya da HAYIR" in question["text"]
    assert sent["max_tokens"] == 8


def test_warm_up_loads_the_model_once_at_start(embedder, monkeypatch):
    visual_search.warm_up()
    assert embedder.queries == ["köpek"]

    class Broken(FakeEmbedder):
        def query(self, text):
            raise visual_index.EmbedderUnavailable("paket yok")

    monkeypatch.setattr(visual_index, "_embedder", Broken())
    visual_search.warm_up()  # hata fırlatmaz, yalnızca günlüğe yazar
    monkeypatch.setattr(settings, "visual_index_enabled", False)
    visual_search.warm_up()


# ---- Yeni yüklenen dosyanın hemen taranması ----

class FakeWaker:
    """Tarama döngüsü yerine: uyandırılınca [on_wake] çalışır (döngünün dosyayı taraması gibi)."""

    def __init__(self, on_wake=None):
        self.running = True
        self.woken = 0
        self.on_wake = on_wake

    def wake(self):
        self.woken += 1
        if self.on_wake:
            self.on_wake()


def _scan(session_factory, file_id, similarity):
    with session_factory() as db:
        db.add(FileVector(file_id=file_id, kind="image", position=None, embedding=_vector(similarity)))
        db.commit()


def test_finishing_an_upload_wakes_the_visual_scan(client, storage, login_as, monkeypatch):
    fake = FakeWaker()
    monkeypatch.setattr(visual_index, "waker", fake)
    login_as(uid="u1")
    data = _png("red")
    meta = client.post("/files/init", json={"name": "yeni.png", "size": len(data), "mime_type": "image/png"}).json()
    key = meta["upload_url"].removeprefix("https://fake-storage.test/put/")
    storage.objects[key] = len(data)
    storage.contents[key] = data

    assert client.post(f"/files/{meta['file']['id']}/complete").status_code == 200
    assert fake.woken == 1


def test_search_waits_for_a_just_uploaded_file(client, owner, embedder, no_verify, monkeypatch, session_factory):
    monkeypatch.setattr(visual_search, "WAIT_POLL_SECONDS", 0.01)
    owner("eski.jpg", parts=[("image", None, 0.3)])
    new_id = owner("yeni.jpg", scanned=False, created=datetime.now(timezone.utc))
    fake = FakeWaker(on_wake=lambda: _scan(session_factory, new_id, 0.9))
    monkeypatch.setattr(visual_index, "waker", fake)

    r = _search(client)

    assert fake.woken == 1
    assert [x["file"]["name"] for x in r["files"]] == ["yeni.jpg", "eski.jpg"]
    assert r["pending"] == 0


def test_search_gives_up_waiting_after_the_limit(client, owner, embedder, no_verify, monkeypatch):
    monkeypatch.setattr(visual_search, "WAIT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(settings, "visual_search_wait_seconds", 0.05)
    owner("yeni.jpg", scanned=False, created=datetime.now(timezone.utc))
    fake = FakeWaker()
    monkeypatch.setattr(visual_index, "waker", fake)

    assert _search(client)["pending"] == 1
    assert fake.woken == 1


def test_no_waiting_for_old_or_many_unscanned_files(client, owner, embedder, no_verify, monkeypatch):
    fake = FakeWaker(on_wake=lambda: pytest.fail("beklenmemeli"))
    monkeypatch.setattr(visual_index, "waker", fake)
    owner("eski_taranmamis.jpg", scanned=False, days_ago=3)
    assert _search(client)["pending"] == 1

    for i in range(settings.visual_search_wait_files):
        owner(f"toplu{i}.jpg", scanned=False, created=datetime.now(timezone.utc))
    assert _search(client)["pending"] == 1 + settings.visual_search_wait_files


def test_no_waiting_when_the_scan_loop_is_not_running(client, owner, embedder, no_verify):
    owner("yeni.jpg", scanned=False, created=datetime.now(timezone.utc))
    assert not visual_index.waker.running
    assert _search(client)["pending"] == 1


def test_waker_wakes_the_loop_from_another_thread():
    import asyncio
    import threading

    async def run():
        waker = visual_index.Waker()
        waker.wake()  # bağlı değilken bir şey yapmaz
        assert not waker.running
        waker.attach(asyncio.get_running_loop())
        assert waker.running
        assert await waker.wait(0.01) is False
        threading.Timer(0.05, waker.wake).start()
        assert await waker.wait(5) is True
        assert await waker.wait(0.01) is False  # uyandırma bir kez sayılır
        waker.detach()
        assert not waker.running

    asyncio.run(run())


def test_background_loop_scans_a_new_upload_without_waiting_for_the_interval(
    owner, storage, session_factory, monkeypatch
):
    """Gerçek tarama döngüsü: uyandırılınca VISUAL_INDEX_INTERVAL_SECONDS (120 sn) beklemeden yeni dosyayı tarar."""
    import asyncio
    import threading
    import time as clock

    from app import main

    class ImageEmbedder(FakeEmbedder):
        def images(self, images):
            return [_vector(0.5) for _ in images]

    monkeypatch.setattr(settings, "visual_index_enabled", True)
    monkeypatch.setattr(visual_index, "_embedder", ImageEmbedder())
    monkeypatch.setattr(visual_index, "waker", visual_index.Waker())
    monkeypatch.setattr(main, "SessionLocal", session_factory)
    monkeypatch.setattr(main, "get_optional_storage", lambda: storage)

    async def scenario():
        loop_task = asyncio.create_task(main._visual_loop())
        await asyncio.sleep(0.3)  # ilk tur bitti, döngü 120 sn bekliyor
        file_id = await asyncio.to_thread(owner, "yeni.png", data=_png("red"), scanned=False)
        started = clock.monotonic()
        threading.Thread(target=visual_index.waker.wake).start()  # yükleme isteğinin yaptığı gibi
        try:
            while clock.monotonic() - started < 5:
                with session_factory() as db:
                    if db.scalar(select(FileVector.kind).where(FileVector.file_id == file_id)):
                        return clock.monotonic() - started
                await asyncio.sleep(0.05)
            return None
        finally:
            loop_task.cancel()

    elapsed = asyncio.run(scenario())
    assert elapsed is not None and elapsed < 3
