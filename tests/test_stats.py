import json
import sqlite3
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from stats.app import create_app
from stats.metrics import DAY, compute
from stats.store import RETENTION_SECONDS, Store


@pytest.fixture(autouse=True)
def offline_catalogue(monkeypatch):
    """Tests never fetch the online catalogue: they say which ids it holds."""
    from stats.vocabulary import SOUND, KnownSounds
    monkeypatch.setattr(KnownSounds, "URL", "")
    SOUND.catalogue = frozenset()


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "stats.sqlite3")


@pytest.fixture
def client(store):
    return TestClient(create_app(store, admin_token="secret"))


def batch(device, *events, **envelope):
    return {"device": device, "app": "1.0 (3)", "os": "17.5", "model": "iPhone12,1", "lang": "fr",
            **envelope, "events": list(events)}


def test_known_events_are_kept_with_only_their_allowed_details(client, store):
    device = str(uuid.uuid4())
    r = client.post("/v1/events", json=batch(device,
        {"name": "ringtone_created", "props": {"best_part": "yes", "enhance": "no", "file": "Mon ex.mp3"}},
        {"name": "paywall_shown", "props": {"reason": "sound"}}), headers={"CF-IPCountry": "FR"})
    assert r.status_code == 204
    rows = store.query("select name, props from events order by id")
    assert rows == [("ringtone_created", '{"best_part": "yes", "enhance": "no"}'),
                    ("paywall_shown", '{"reason": "sound"}')]
    assert store.query("select country, os, model, lang, is_test from devices") == [("FR", "17.5", "iPhone12,1", "fr", 0)]


def test_nothing_typed_or_picked_can_be_stored(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "paywall_shown", "props": {"reason": "Sonnerie de Camille"}},
        {"name": "contact_selected", "props": {"contact": "Camille"}},
        {"name": "search", "props": {"text": "anything"}}), headers={"CF-IPCountry": "XX"})
    stored = " ".join(p for (p,) in store.query("select props from events"))
    assert "Camille" not in stored and "anything" not in stored
    assert store.query("select name, count from dropped") == [("search", 1)]
    assert store.query("select country from devices") == [(None,)]


def test_screens_and_crashes_keep_only_a_known_screen(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "screen_viewed", "props": {"screen": "editor", "seconds": 12}},
        {"name": "screen_viewed", "props": {"screen": "Ma sonnerie"}},
        {"name": "crash_reported", "props": {"screen": "paywall", "stack": "0x1 main"}}))
    assert store.query("select name, props from events order by id") == [
        ("screen_viewed", '{"screen": "editor"}'), ("screen_viewed", "{}"),
        ("crash_reported", '{"screen": "paywall"}')]


def test_malformed_envelope_values_are_nulled_not_stored(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device, app="<script>", os="iOS seventeen", model="Simon's iPhone"))
    assert store.query("select app, os, model from devices") == [(None, None, None)]


def test_bad_batches_are_refused(client):
    assert client.post("/v1/events", json={"device": "not-a-uuid", "events": []}).status_code == 400
    too_many = [{"name": "app_opened"}] * 201
    assert client.post("/v1/events", json=batch(str(uuid.uuid4()), *too_many)).status_code == 400


def test_forgetting_a_device_removes_its_events(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device, {"name": "app_opened", "props": {"cold": "yes"}}))
    assert client.delete(f"/v1/devices/{device}").status_code == 204
    assert store.query("select count(*) from events") == [(0,)]
    assert store.query("select count(*) from devices") == [(0,)]


def test_console_needs_the_token(client):
    assert client.get("/console").status_code == 401
    assert client.get("/console", auth=("x", "wrong")).status_code == 401
    page = client.get("/console", auth=("x", "secret"))
    assert page.status_code == 200 and "Qui revient" in page.text


def test_console_refuses_everyone_without_a_configured_token(store):
    assert TestClient(create_app(store, admin_token="")).get("/console", auth=("x", "")).status_code == 401


def test_retention_only_counts_devices_old_enough(store):
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    # Came 10 days ago, back 8 days later.
    store.record("a", env, [("app_opened", now - 10 * DAY, {}), ("app_opened", now - 2 * DAY, {})], [],
                 now=now - 10 * DAY)
    # Came 10 days ago, never back.
    store.record("b", env, [("app_opened", now - 10 * DAY, {})], [], now=now - 10 * DAY)
    # Came yesterday: not old enough for the 7-day rate.
    store.record("c", env, [("app_opened", now - DAY, {})], [], now=now - DAY)
    m = compute(store, now=now)
    assert m["retention"][7] == (1, 2)
    assert m["retention"][1] == (1, 3)
    assert m["came_back"] == 1


def test_the_first_open_before_the_first_batch_is_not_a_return(store):
    """The first batch reaches the server seconds after the first open: that
    open is not a day earlier, and the device has not come back."""
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("new", env, [("app_opened", now - 3 * DAY - 5, {})], [], now=now - 3 * DAY)
    store.record("back", env, [("app_opened", now - 3 * DAY - 5, {})], [], now=now - 3 * DAY)
    store.record("back", env, [("app_opened", now - DAY, {})], [], now=now - DAY)
    m = compute(store, now=now)
    assert m["came_back"] == 1
    assert m["came_back"] == m["retention"][1][0]


def test_creations_per_device_and_tests_hidden(store):
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("ringtone_created", now, {})] * 3, [], now=now)
    store.record("b", env, [("app_opened", now, {})], [], now=now)
    store.record("t", {**env, "test": 1}, [("ringtone_created", now, {})] * 9, [], now=now)
    m = compute(store, now=now)
    assert dict(m["buckets"]) == {"0": 1, "1": 0, "2": 0, "3–5": 1, "6+": 0}
    assert m["created_total"] == 3 and m["tests_hidden"] == 1
    assert compute(store, include_tests=True, now=now)["created_total"] == 12


def test_data_older_than_thirteen_months_is_deleted(store):
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    old = now - RETENTION_SECONDS - DAY
    store.record("old", env, [("app_opened", old, {})], [], now=old)
    store.db.execute("delete from meta")
    store.record("new", env, [("app_opened", now, {})], [], now=now)
    assert store.query("select id from devices") == [("new",)]


def test_console_json_needs_its_own_token(store):
    client = TestClient(create_app(store, admin_token="secret", console_token="reader"))
    assert client.get("/v1/console.json").status_code == 401
    assert client.get("/v1/console.json", headers={"Authorization": "Bearer secret"}).status_code == 401
    r = client.get("/v1/console.json", headers={"Authorization": "Bearer reader"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"


def test_console_json_refuses_everyone_without_a_configured_token(store):
    client = TestClient(create_app(store, admin_token="secret", console_token=""))
    assert client.get("/v1/console.json", headers={"Authorization": "Bearer "}).status_code == 401


def test_console_json_counts_ads_purchases_and_sources(store):
    client = TestClient(create_app(store, admin_token="secret", console_token="reader"))
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "app_opened", "props": {}},
        {"name": "ringtone_created", "props": {"source": "video"}},
        {"name": "ringtone_created", "props": {"source": "sound"}},
        {"name": "ringtone_created", "props": {"source": "video"}},
        {"name": "ad_watched", "props": {}},
        {"name": "purchase", "props": {"product": "lifetime"}}))
    m = client.get("/v1/console.json", headers={"Authorization": "Bearer reader"}).json()
    assert m["devices"] == 1 and m["active_1"] == 1 and m["created_total"] == 3
    assert m["ads_total"] == 1 and m["ads_7"] == 1 and m["ads_devices_30"] == 1
    assert m["purchases_total"] == 1 and m["purchasers"] == 1
    assert m["by_source"] == [["video", 2], ["sound", 1]]
    assert m["by_product"] == [["lifetime", 1]]
    assert len(m["daily"]) == 395  # 13 months: everything the store keeps
    today = m["daily"][-1]
    assert len(m["hourly"]) == 48
    hour = m["hourly"][-1]
    assert (hour["created"], hour["ads"], hour["purchases"], hour["active"], hour["new"]) == (3, 1, 1, 1, 1)
    assert m["hourly"][-2]["created"] == 0 and hour["at"] - m["hourly"][-2]["at"] == 3600
    assert (today["created"], today["ads"], today["purchases"], today["active"]) == (3, 1, 1, 1)
    assert m["retention"]["1"] == [0, 0]
    assert m["collected"] == {"screen_viewed": True, "crash_reported": True, "welcome_survey": True}


def test_survey_counts_each_devices_last_answer(store):
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("welcome_survey", now - 60, {"heard": "youtube"}),
                            ("welcome_survey", now, {"heard": "tiktok", "age": "18_24"})], [])
    store.record("b", env, [("welcome_survey", now, {"heard": "tiktok"})], [])
    store.record("t", {**env, "test": 1}, [("welcome_survey", now, {"heard": "friend", "age": "15_17"})], [])
    m = compute(store)
    assert m["heard"] == [("tiktok", 2)] and m["age"] == [("18_24", 1)]
    assert dict(compute(store, include_tests=True)["heard"]) == {"tiktok": 2, "friend": 1}


def test_effects_are_shares_of_the_ringtones_made_in_30_days(store):
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [
        ("ringtone_created", now, {"source": "video", "speed": "sped_up", "loop": "yes"}),
        ("ringtone_created", now, {"source": "video", "speed": "normal", "loop": "no"}),
        ("ringtone_created", now, {"source": "sound", "speed": "normal", "loop": "no"}),
        ("ringtone_created", now - 40 * DAY, {"source": "audio", "speed": "slowed", "loop": "yes"}),
    ], [], now=now)
    store.record("t", {**env, "test": 1}, [("ringtone_created", now, {"source": "audio"})] * 5, [], now=now)
    effects = compute(store, now=now)["effects"]
    assert effects["creations"] == 3
    rows = {(r["detail"], r["value"]): (r["count"], r["share"]) for r in effects["rows"]}
    assert rows[("source", "video")] == (2, 0.6667)
    assert rows[("speed", "sped_up")] == (1, 0.3333)
    assert ("source", "audio") not in rows  # older than 30 days, or from a test phone


def test_console_shows_the_effects_table(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "ringtone_created", "props": {"source": "video", "speed": "sped_up"}}))
    page = client.get("/console", auth=("x", "secret")).text
    assert "Effets utilisés, 30 jours" in page and "accélérée" in page and "100 %" in page


def test_every_setting_of_a_ringtone_is_kept_numbers_as_numbers(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device, {"name": "ringtone_created", "props": {
        "fade_in": "0", "fade_out": "3", "volume": "150", "bass": "light", "optimized": "yes",
        "sound": "ukulele", "duration": "28", "source": "sound",
        "volume_note": "loud", "fade_out_extra": "99999999"}}))
    (props,) = store.query("select props from events where name = 'ringtone_created'")[0]
    import json
    assert json.loads(props) == {"fade_in": 0, "fade_out": 3, "volume": 150, "bass": "light",
                                 "optimized": "yes", "sound": "ukulele", "duration": 28,
                                 "source": "sound"}


def test_a_number_out_of_range_or_not_a_number_is_dropped(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device, {"name": "ringtone_created", "props": {
        "volume": "-5", "duration": "1e3", "fade_in": "123456", "sound": "My Song.mp3"}}))
    (props,) = store.query("select props from events where name = 'ringtone_created'")[0]
    assert props == "{}"


def test_the_way_to_a_purchase_is_kept(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "paywall_plan_selected", "props": {"plan": "weekly"}},
        {"name": "purchase_started", "props": {"plan": "yearly", "trial": "yes"}},
        {"name": "purchase_ended", "props": {"plan": "yearly", "result": "cancelled"}},
        {"name": "paywall_dismissed", "props": {"how": "free"}},
        {"name": "purchase", "props": {"product": "yearly", "trial": "yes"}},
        {"name": "purchase", "props": {"product": "daily"}}))
    rows = store.query("select name, props from events order by rowid")
    import json
    assert [(n, json.loads(p)) for n, p in rows] == [
        ("paywall_plan_selected", {"plan": "weekly"}),
        ("purchase_started", {"plan": "yearly", "trial": "yes"}),
        ("purchase_ended", {"plan": "yearly", "result": "cancelled"}),
        ("paywall_dismissed", {"how": "free"}),
        ("purchase", {"product": "yearly", "trial": "yes"}),
        ("purchase", {}),
    ]


def test_series_count_each_event_in_its_own_bucket(store):
    """Days and hours are counted in one pass: an event lands in the bucket of
    its own time, and one older than the window is left out."""
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("ringtone_created", now - 3 * DAY, {}), ("ringtone_created", now - 2 * 3600, {}),
                            ("ringtone_created", now - 400 * DAY, {})], [], now=now - 3 * DAY)
    m = compute(store, now=now, days=10)
    assert [d["created"] for d in m["daily"]][-4] == 1
    assert sum(d["created"] for d in m["daily"]) == 2
    assert sum(h["created"] for h in m["hourly"]) == 1
    from stats.metrics import paris_midnights
    assert m["daily"][-1]["day"] == paris_midnights(now, 1)[0]


def test_the_welcome_is_measured(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "onboarding_step", "props": {"step": "locks"}},
        {"name": "onboarding_effect", "props": {"effect": "bass"}},
        {"name": "paywall_shown", "props": {"reason": "onboarding"}}))
    import json
    rows = [json.loads(p) for (p,) in store.query("select props from events order by rowid")]
    assert rows == [{"step": "locks"}, {"effect": "bass"}, {"reason": "onboarding"}]


def test_the_welcome_questions_keep_only_closed_answers(client, store):
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "onboarding_step", "props": {"step": "survey"}},
        {"name": "welcome_survey", "props": {"heard": "tiktok", "age": "15_17"}},
        {"name": "welcome_survey", "props": {"heard": "my cousin Léa", "age": "12"}}))
    import json
    rows = [json.loads(p) for (p,) in store.query("select props from events order by rowid")]
    assert rows == [{"step": "survey"}, {"heard": "tiktok", "age": "15_17"}, {}]



def test_sound_plays_are_counted_per_sound(client, store):
    """A listen of 3 s or more counts per sound, next to its stars and the
    ringtones made from it; a name the server does not know never gets in."""
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    client.post("/v1/events", json=batch(a,
        {"name": "sound_played", "props": {"sound": "ukulele", "from": "home"}},
        {"name": "sound_played", "props": {"sound": "ukulele", "from": "gallery"}},
        {"name": "sound_played", "props": {"sound": "Mon son.mp3", "from": "home"}},
        {"name": "sound_favorited", "props": {"sound": "ukulele", "on": "yes"}},
        {"name": "ringtone_created", "props": {"source": "sound", "sound": "ukulele"}}))
    client.post("/v1/events", json=batch(b, {"name": "sound_played", "props": {"sound": "menu", "from": "home"}}))
    assert "Mon son" not in " ".join(p for (p,) in store.query("select props from events"))
    sounds = compute(store)["sounds"]
    assert sounds[0] == ["ukulele", 2, 2, 1, 1, 1]
    assert sounds[1] == ["menu", 1, 1, 1, 0, 0]


def test_catalogue_sounds_are_known_by_id_only(client, store):
    """A sound of the online catalogue is accepted by its id, as listed by the
    catalogue; anything else in its place is dropped."""
    from stats.vocabulary import SOUND
    SOUND.load(["monkeys-spinning-monkeys", "Not A Slug.mp3"])
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "sound_played", "props": {"sound": "monkeys-spinning-monkeys", "from": "home"}},
        {"name": "sound_played", "props": {"sound": "Not A Slug.mp3", "from": "home"}},
        {"name": "ringtone_created", "props": {"source": "sound", "sound": "unknown-sound"}}))
    assert store.query("select props from events order by id") == [
        ('{"from": "home", "sound": "monkeys-spinning-monkeys"}',), ('{"from": "home"}',), ('{"source": "sound"}',)]


def test_the_events_of_1_4_are_kept(client, store):
    """No ad, the TikTok band, the weekly notification and the offer-code sheet
    are kept with their closed details; anything else in them is dropped."""
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "ad_unavailable", "props": {"why": "no_fill"}},
        {"name": "ad_unavailable", "props": {"why": "because"}},
        {"name": "tiktok_opened", "props": {"from": "doors"}},
        {"name": "notification_offered", "props": {"answer": "yes"}},
        {"name": "notification_permission", "props": {"granted": "no"}},
        {"name": "notification_opened", "props": {}},
        {"name": "notification_switched", "props": {"on": "no"}},
        {"name": "offer_code_opened", "props": {}},
        {"name": "sound_played", "props": {"sound": "ukulele", "from": "popular"}}))
    assert store.query("select name, props from events order by id") == [
        ("ad_unavailable", '{"why": "no_fill"}'), ("ad_unavailable", "{}"), ("tiktok_opened", '{"from": "doors"}'),
        ("notification_offered", '{"answer": "yes"}'), ("notification_permission", '{"granted": "no"}'),
        ("notification_opened", "{}"), ("notification_switched", '{"on": "no"}'), ("offer_code_opened", "{}"),
        ("sound_played", '{"from": "popular", "sound": "ukulele"}')]


def test_the_effects_pack_and_the_purchase_reason_are_kept(client, store):
    """1.4: nightcore and slowed + reverb in a ringtone and in a sample, and what
    opened the offer that sold; unknown values are dropped."""
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "ringtone_created", "props": {"speed": "nightcore", "reverb": "medium"}},
        {"name": "ringtone_created", "props": {"reverb": "huge"}},
        {"name": "speed_sampled", "props": {"speed": "reverb_strong"}},
        {"name": "speed_sampled", "props": {"speed": "reverb_medium", "from": "bubble"}},
        {"name": "speed_sampled", "props": {"speed": "nightcore", "from": "toast"}},
        {"name": "paywall_shown", "props": {"reason": "reverb"}},
        {"name": "purchase_started", "props": {"plan": "lifetime", "reason": "reverb"}},
        {"name": "purchase", "props": {"product": "lifetime", "reason": "speed"}},
        {"name": "purchase", "props": {"product": "lifetime", "reason": "tiktok"}},
        {"name": "onboarding_effect", "props": {"effect": "slowed_reverb"}},
        {"name": "ad_gate_left", "props": {"at": "no_fill", "how": "closed"}},
        {"name": "ad_watched", "props": {"preloaded": "yes"}},
        {"name": "paywall_shown", "props": {"reason": "welcomeSkipped"}},
        {"name": "invite_ended", "props": {"from": "ad_gate", "result": "sent", "reward": "yes", "who": "Léa"}},
        {"name": "ringtone_sent", "props": {"app": "whatsapp", "completed": "yes"}},
        {"name": "story_shared", "props": {"look": "call", "app": "tiktok", "completed": "yes"}},
        {"name": "sound_sent", "props": {"sound": "menu", "app": "net.whatsapp.ShareExtension", "completed": "yes"}}))
    assert store.query("select name, props from events order by id") == [
        ("ringtone_created", '{"reverb": "medium", "speed": "nightcore"}'), ("ringtone_created", "{}"),
        ("speed_sampled", '{"speed": "reverb_strong"}'),
        ("speed_sampled", '{"from": "bubble", "speed": "reverb_medium"}'), ("speed_sampled", '{"speed": "nightcore"}'),
        ("paywall_shown", '{"reason": "reverb"}'),
        ("purchase_started", '{"plan": "lifetime", "reason": "reverb"}'),
        ("purchase", '{"product": "lifetime", "reason": "speed"}'), ("purchase", '{"product": "lifetime"}'),
        ("onboarding_effect", '{"effect": "slowed_reverb"}'),
        ("ad_gate_left", '{"at": "no_fill", "how": "closed"}'), ("ad_watched", '{"preloaded": "yes"}'),
        ("paywall_shown", '{"reason": "welcomeSkipped"}'),
        ("invite_ended", '{"from": "ad_gate", "result": "sent", "reward": "yes"}'),
        ("ringtone_sent", '{"app": "whatsapp", "completed": "yes"}'),
        ("story_shared", '{"app": "tiktok", "completed": "yes", "look": "call"}'),
        ("sound_sent", '{"completed": "yes", "sound": "menu"}')]


def test_the_week_s_popular_sounds_are_the_most_made_then_the_most_heard(store):
    """popular_7: ringtones made from a sound in the last 7 days first, then
    listens; older ones do not count."""
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [
        ("ringtone_created", now - DAY, {"sound": "menu"}),
        ("ringtone_created", now - 2 * DAY, {"sound": "menu"}),
        ("ringtone_created", now - 20 * DAY, {"sound": "ukulele"}),
        ("ringtone_created", now - 3 * DAY, {"sound": "bells"}),
        ("sound_played", now - DAY, {"sound": "dawn"}),
        ("sound_played", now - DAY, {"sound": "dawn"}),
        ("sound_played", now - DAY, {"sound": "bells"})], [], now=now - 30 * DAY)
    m = compute(store, now=now)
    assert m["popular_7"] == [["menu", 2, 0], ["bells", 1, 1], ["dawn", 0, 2]]


def test_the_hours_can_go_back_in_windows_of_48(client, store):
    """The console's ‹ under « Heure »: each step is 48 hours earlier."""
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("ringtone_created", now - 50 * 3600, {})], [], now=now - 50 * 3600)
    m = compute(store, now=now)
    assert m["hours_back"] == 0 and sum(h["created"] for h in m["hourly"]) == 0
    m = compute(store, now=now, hours_back=1)
    assert m["hours_back"] == 1 and sum(h["created"] for h in m["hourly"]) == 1
    assert m["hourly"][-1]["at"] == (now - 48 * 3600) // 3600 * 3600


def test_active_devices_have_their_previous_window(store):
    """The console's « + % » beside 24 h / 7 j / 30 j compares each window with the one before it."""
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("app_opened", now - 3600, {})], [], now=now - 3600)
    store.record("b", env, [("app_opened", now - DAY - 3600, {})], [], now=now - DAY - 3600)
    store.record("c", env, [("app_opened", now - 10 * DAY, {})], [], now=now - 10 * DAY)
    m = compute(store, now=now)
    assert (m["active_1"], m["active_1_prev"]) == (1, 1)
    assert (m["active_7"], m["active_7_prev"]) == (2, 1)
    assert m["active_30_prev"] == 0


def test_a_day_starts_at_midnight_in_paris(store):
    """27 Oct 2026: the days ended at 1 a.m. - they were UTC days."""
    from datetime import datetime, timedelta
    from datetime import time as clock

    from stats.metrics import PARIS
    now = int(time.time())
    today = datetime.fromtimestamp(now, PARIS).date()
    five_past = int(datetime.combine(today, clock(0, 5), PARIS).timestamp())
    before = int(datetime.combine(today - timedelta(days=1), clock(23, 55), PARIS).timestamp())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("ringtone_created", five_past, {}), ("ringtone_created", before, {})], [],
                 now=min(now, five_past))
    m = compute(store, now=max(now, five_past + 1), days=3)
    assert [d["created"] for d in m["daily"]] == [0, 1, 1]
    assert m["daily"][-1]["day"] == int(datetime.combine(today, clock(), PARIS).timestamp())


def test_live_devices_are_those_seen_minutes_ago(store):
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("app_opened", now - 60, {})], [], now=now - 60)
    store.record("b", env, [("app_opened", now - 900, {})], [], now=now - 900)
    m = compute(store, now=now)
    assert (m["live_5"], m["live_30"]) == (1, 2)


def test_weekly_cohorts_judge_each_device_on_its_own_weeks():
    from datetime import datetime

    from stats.metrics import PARIS, weekly_cohorts

    def at(*when):
        return int(datetime(*when, tzinfo=PARIS).timestamp())

    now = at(2026, 10, 28, 12)  # a Wednesday
    first = {
        "a": at(2026, 10, 12, 10),  # Monday: its week 1 is over
        "b": at(2026, 10, 18, 20),  # Sunday, same arrival week: its week 1 is not
        "c": at(2026, 10, 5, 9),
        "d": at(2026, 10, 27, 8),  # this week
        "old": at(2026, 1, 1, 12),  # before the twelve weeks
    }
    opens = {
        "a": [first["a"] + 8 * DAY, first["a"] + 15 * DAY],
        # The next calendar Monday is still b's own first week: not a return.
        "b": [first["b"] + DAY],
        "c": [first["c"] + 8 * DAY],
    }
    cohorts = weekly_cohorts(first, opens, now)
    assert len(cohorts) == 12
    by_week = {c["week"]: c for c in cohorts}
    # a's week 2 has not ended yet, b's week 1 neither: neither is counted.
    assert by_week[at(2026, 10, 12)] == {"week": at(2026, 10, 12), "size": 2, "weeks": [[1, 1]]}
    assert by_week[at(2026, 10, 5)]["weeks"] == [[1, 1], [0, 1]]
    assert by_week[at(2026, 10, 26)] == {"week": at(2026, 10, 26), "size": 1, "weeks": []}
    assert sum(c["size"] for c in cohorts) == 4


def test_console_json_sends_the_cohorts(store):
    client = TestClient(create_app(store, admin_token="secret", console_token="reader"))
    now = int(time.time())
    env = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record("a", env, [("app_opened", now - 9 * DAY, {}), ("app_opened", now - DAY, {})], [],
                 now=now - 9 * DAY)
    body = client.get("/v1/console.json", headers={"Authorization": "Bearer reader"}).json()
    assert len(body["cohorts"]) == 12
    assert sum(c["size"] for c in body["cohorts"]) == 1


def test_word_of_mouth_counts_sends_that_went_through_on_its_own_base():
    from stats.metrics import SHARING_SINCE, version, word_of_mouth

    after = SHARING_SINCE + DAY
    apps = {"a": "1.4 (25)", "b": "1.4.1 (27)", "old": "1.3 (20)", "c": "1.4 (25)"}
    created = [
        ("a", "ringtone_created", after, "{}"),
        ("b", "ringtone_created", after, "{}"),
        # On 1.3: it never had the buttons, it is not in the base.
        ("old", "ringtone_created", after, "{}"),
        # Before 1.4: not in the base either.
        ("c", "ringtone_created", SHARING_SINCE - DAY, "{}"),
    ]
    shared = [
        ("a", "invite_started", after, '{"from": "ad_gate"}'),
        ("a", "invite_started", after, '{"from": "ad_gate"}'),
        ("a", "invite_ended", after, '{"from": "ad_gate", "result": "cancelled"}'),
        ("a", "invite_ended", after, '{"from": "ad_gate", "result": "sent"}'),
        ("b", "invite_started", after, '{"from": "settings"}'),
        ("b", "invite_ended", after, '{"from": "settings", "result": "same_friend"}'),
        ("a", "ringtone_sent", after, '{"completed": "no"}'),
        ("b", "ringtone_sent", after, '{"completed": "yes"}'),
        ("b", "story_shared", after, '{"completed": "yes"}'),
        ("c", "sound_sent", after, '{"completed": "yes"}'),
        # A device left out (a test phone) counts nowhere.
        ("ghost", "sound_sent", after, '{"completed": "yes"}'),
    ]
    out = word_of_mouth(apps, created, shared)
    assert out["base"] == 2
    assert out["channels"]["invite"] == {"devices": 1, "sent": 1, "tried": 3}
    assert out["channels"]["ringtone"] == {"devices": 1, "sent": 1, "tried": 2}
    assert out["channels"]["story"] == {"devices": 1, "sent": 1, "tried": 1}
    assert out["channels"]["sound"] == {"devices": 1, "sent": 1, "tried": 1}
    assert out["invites_from"] == {"ad_gate": [1, 2], "home": [0, 0], "settings": [0, 1]}
    assert version("1.4 (25)") == (1, 4) and version("1.10") > version("1.9") and version(None) == (0,)


def test_console_json_sends_word_of_mouth_without_test_devices(store):
    from stats.metrics import SHARING_SINCE

    client = TestClient(create_app(store, admin_token="secret", console_token="reader"))
    now = max(int(time.time()), SHARING_SINCE + 2 * DAY)
    env = {"app": "1.4 (25)", "os": None, "model": None, "lang": None, "country": None, "test": 0}
    at = now - DAY
    store.record("a", env, [("ringtone_created", at, {}), ("invite_started", at, {"from": "home"}),
                            ("invite_ended", at, {"from": "home", "result": "sent"})], [], now=at)
    store.record("t", {**env, "test": 1}, [("ringtone_created", at, {}),
                                           ("sound_sent", at, {"completed": "yes"})], [], now=at)
    body = client.get("/v1/console.json", headers={"Authorization": "Bearer reader"}).json()
    sharing = body["sharing"]
    assert sharing["base"] == 1
    assert sharing["channels"]["invite"] == {"devices": 1, "sent": 1, "tried": 1}
    assert sharing["channels"]["sound"]["devices"] == 0
    assert sharing["invites_from"]["home"] == [1, 1]


def test_the_tracking_answer_of_1_4_3_is_kept(client, store):
    """1.4.3: the answer to Apple's tracking prompt, from a closed list."""
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "tracking_answered", "props": {"status": "authorized"}},
        {"name": "tracking_answered", "props": {"status": "maybe"}}))
    assert store.query("select name, props from events order by id") == [
        ("tracking_answered", '{"status": "authorized"}'), ("tracking_answered", "{}")]


# Audit of 16 Nov 2026.

def test_a_failed_batch_leaves_no_transaction_open(client, store, monkeypatch):
    """A batch that failed mid-transaction left the connection inside it: every
    later batch got a 500, and "Effacer mes statistiques" was rolled back."""
    device = str(uuid.uuid4())
    original = store.db
    class Flaky:
        def __getattr__(self, name):
            return getattr(original, name)
        def executemany(self, *args):
            raise sqlite3.OperationalError("database or disk is full")
    store.db = Flaky()
    with pytest.raises(sqlite3.OperationalError):
        store.record(device, {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0},
                     [("app_opened", int(time.time()), {})], [])
    store.db = original
    assert not store.db.in_transaction
    r = client.post("/v1/events", json=batch(device, {"name": "app_opened"}))
    assert r.status_code == 204
    assert store.query("select count(*) from events")[0][0] == 1


def test_odd_unknown_names_are_counted_without_being_kept(client, store):
    device = str(uuid.uuid4())
    r = client.post("/v1/events", content='{"device": "%s", "events": [{"name": "\\ud800"}, {"name": "<b>x</b>"}, {"name": "made_up"}]}' % device,
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 204
    assert dict(store.query("select name, count from dropped")) == {"(invalid)": 2, "made_up": 1}
    assert client.post("/v1/events", json=batch(device, {"name": "app_opened"})).status_code == 204


def test_the_dropped_table_stays_small(store):
    from stats.store import MAX_DROPPED_NAMES
    envelope = {"app": None, "os": None, "model": None, "lang": None, "country": None, "test": 0}
    store.record(str(uuid.uuid4()), envelope, [], [f"name_{i}" for i in range(MAX_DROPPED_NAMES + 20)])
    assert store.query("select count(*) from dropped")[0][0] == MAX_DROPPED_NAMES + 1
    assert store.query("select count from dropped where name = '(other)'")[0][0] == 20


def test_a_huge_or_too_deep_body_is_refused(client):
    device = str(uuid.uuid4())
    huge = '{"device": "%s", "events": [], "pad": "%s"}' % (device, "x" * 300_000)
    assert client.post("/v1/events", content=huge, headers={"Content-Type": "application/json"}).status_code == 413
    deep = "[" * 100_000 + "]" * 100_000
    assert client.post("/v1/events", content=deep, headers={"Content-Type": "application/json"}).status_code in (400, 413)
    deep = "[" * 50_000 + "]" * 50_000
    assert client.post("/v1/events", content=deep, headers={"Content-Type": "application/json"}).status_code == 400


def test_numbers_are_ascii_digits_only(client, store):
    device = str(uuid.uuid4())
    r = client.post("/v1/events", json=batch(device, {"name": "ringtone_created", "props": {"volume": "²", "duration": "١٥"}}))
    assert r.status_code == 204
    props = json.loads(store.query("select props from events")[0][0])
    assert "volume" not in props and "duration" not in props


def test_a_failed_catalogue_fetch_is_retried_within_minutes(monkeypatch):
    from stats.vocabulary import KnownSounds
    sounds = KnownSounds(frozenset())
    monkeypatch.setattr(KnownSounds, "URL", "https://example.invalid/catalogue.json")
    def refuse(*args, **kwargs):
        raise OSError("offline")
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    sounds._refresh()
    assert time.time() - sounds.fetched > 3600 - 120


def test_the_share_extension_of_1_5_is_kept(client, store):
    """1.5: how a visit to the share extension ended, and a ringtone made from
    it; unknown values are dropped."""
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "share_extension", "props": {"outcome": "created", "source": "video", "premium": "yes"}},
        {"name": "share_extension", "props": {"outcome": "deleted", "source": "photo"}},
        {"name": "ringtone_created", "props": {"share": "yes", "source": "audio"}},
        {"name": "ringtone_created", "props": {"share": "maybe"}}))
    assert store.query("select name, props from events order by id") == [
        ("share_extension", '{"outcome": "created", "premium": "yes", "source": "video"}'),
        ("share_extension", "{}"),
        ("ringtone_created", '{"share": "yes", "source": "audio"}'),
        ("ringtone_created", "{}")]


def test_why_an_ad_did_not_come(client, store):
    """1.5.1: the real reason and the ad network, both from closed lists."""
    device = str(uuid.uuid4())
    client.post("/v1/events", json=batch(device,
        {"name": "ad_unavailable", "props": {"why": "consent"}},
        {"name": "ad_unavailable", "props": {"why": "interrupted", "network": "unity"}},
        {"name": "ad_unavailable", "props": {"why": "not_shown", "network": "someone"}},
        {"name": "ad_gate_left", "props": {"at": "unreachable", "how": "closed"}},
        {"name": "ad_watched", "props": {"preloaded": "no", "network": "liftoff", "late": "yes"}}))
    assert store.query("select name, props from events order by id") == [
        ("ad_unavailable", '{"why": "consent"}'),
        ("ad_unavailable", '{"network": "unity", "why": "interrupted"}'),
        ("ad_unavailable", '{"why": "not_shown"}'),
        ("ad_gate_left", '{"at": "unreachable", "how": "closed"}'),
        ("ad_watched", '{"late": "yes", "network": "liftoff", "preloaded": "no"}')]
