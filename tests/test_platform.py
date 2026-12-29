"""The iPhone app and the Android one, on the same server."""

import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient

from stats.app import create_app
from stats.metrics import compute
from stats.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "stats.sqlite3")


@pytest.fixture
def client(store):
    return TestClient(create_app(store, admin_token="secret"))


def batch(device, *events, **envelope):
    return {"device": device, "app": "1.0 (3)", "os": "17.5", "model": "iPhone12,1", "lang": "fr",
            **envelope, "events": list(events)}


def test_the_two_apps_are_told_apart(client, store):
    """An app that says nothing is an iPhone: those on sale send no platform."""
    iphone, android, odd = (str(uuid.uuid4()) for _ in range(3))
    opened = {"name": "app_opened"}
    made = {"name": "ringtone_created", "props": {"source": "video"}}
    client.post("/v1/events", json=batch(iphone, opened, made, os="17.5"))
    client.post("/v1/events", json=batch(android, opened, made, made, platform="android", os="17", app="1.0 (3)",
                                         model="samsung SM-S948B"))
    client.post("/v1/events", json=batch(odd, opened, platform="windows"))
    assert dict(store.query("select id, platform from devices")) == {iphone: "ios", android: "android", odd: "ios"}
    both, ios, droid = (compute(store, platform=p) for p in ("", "ios", "android"))
    assert (both["devices"], ios["devices"], droid["devices"]) == (3, 2, 1)
    assert (both["created_total"], ios["created_total"], droid["created_total"]) == (3, 1, 2)
    assert dict(both["platforms"]) == {"ios": 2, "android": 1}
    # The same numbers mean two systems and two apps: Android's are named.
    assert dict(both["os"]) == {"17": 2, "Android 17": 1}
    assert dict(both["app"]) == {"1.0 (3)": 2, "Android 1.0 (3)": 1}
    assert droid["model"] == [("samsung SM-S948B", 1)]


def test_an_android_model_is_the_maker_s_name_and_nothing_else(client, store):
    ids = [str(uuid.uuid4()) for _ in range(4)]
    models = ["Google Pixel 9 Pro", "Téléphone de Camille", "a" * 60, "<script>"]
    for device, model in zip(ids, models, strict=True):
        client.post("/v1/events", json=batch(device, platform="android", model=model))
    # The iPhone's rule has not moved: an Android name is no iPhone.
    client.post("/v1/events", json=batch(str(uuid.uuid4()), model="Google Pixel 9 Pro"))
    assert [m for m, in store.query("select model from devices order by rowid")] == [models[0], None, None, None, None]


def test_a_database_from_before_android_is_all_iphones(tmp_path):
    path = tmp_path / "old.sqlite3"
    old = sqlite3.connect(path)
    old.executescript("""
        create table devices (id text primary key, first_seen integer not null, last_seen integer not null,
            app text, os text, model text, lang text, country text, is_test integer not null default 0);
        insert into devices (id, first_seen, last_seen, os) values ('a', 1, 1, '18.6');""")
    old.close()
    for _ in range(2):  # and opening it again changes nothing
        store = Store(path)
        assert store.query("select id, os, platform from devices") == [("a", "18.6", "ios")]
        store.db.close()


def test_the_console_filters_by_app(store):
    client = TestClient(create_app(store, admin_token="secret", console_token="reader"))
    client.post("/v1/events", json=batch(str(uuid.uuid4()), {"name": "app_opened"}))
    client.post("/v1/events", json=batch(str(uuid.uuid4()), {"name": "app_opened"}, platform="android", test=True))
    def devices(query):
        return client.get(f"/v1/console.json?{query}", headers={"Authorization": "Bearer reader"}).json()["devices"]
    assert [devices(q) for q in ("", "platform=ios", "platform=android", "platform=android&tests=1", "platform=x' or 1")] \
        == [1, 1, 0, 1, 1]
    page = client.get("/console?platform=android", auth=("x", "secret")).text
    assert "<b>Android</b>" in page and "(1 masqués)" in page and "tests=1&amp;platform=android" in page
    assert "(0 masqués)" in client.get("/console?platform=ios", auth=("x", "secret")).text


def test_the_play_store_is_an_answer_of_the_welcome(client, store):
    client.post("/v1/events", json=batch(str(uuid.uuid4()), {"name": "welcome_survey", "props": {"heard": "play_store"}},
                                         platform="android"))
    assert store.query("select props from events") == [('{"heard": "play_store"}',)]
