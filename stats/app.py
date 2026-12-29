"""HTTP side: the app posts batches, the console shows the numbers.

POST   /v1/events            a batch from one device (closed vocabulary, see vocabulary.py)
DELETE /v1/devices/{id}      "Effacer mes statistiques" in the app's settings
GET    /console              the dashboard, behind ADMIN_TOKEN (HTTP Basic, any user name);
                             ?platform=ios or android for one of the two apps, both without it
GET    /v1/console.json      the same numbers as JSON (?platform= too), for the shared console on api.getsaute.com,
                             behind CONSOLE_TOKEN (Bearer)
GET    /health               for the container
"""

import json
import os
import re
import secrets
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from . import console, metrics
from .store import PLATFORMS, RETENTION_SECONDS, Store
from .vocabulary import EVENTS, MAX_EVENTS_PER_BATCH, clean

UUID = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")
# Envelope fields: short, shaped values only. Anything else is stored as null.
SHAPES = {
    "app": re.compile(r"^\d{1,3}(\.\d{1,3}){0,2} \(\d{1,6}\)$"),   # "1.0 (3)"
    "os": re.compile(r"^\d{1,2}(\.\d{1,2}){0,2}$"),               # "17.5"
    "model": re.compile(r"^(iPhone|iPad|iPod)\d{1,2},\d{1,2}$|^arm64$|^x86_64$"),
    "lang": re.compile(r"^[a-z]{2}$"),
}
# An Android phone's own name for its hardware: "samsung SM-S948B", "Google Pixel 9 Pro".
# Set by the maker, not by the person.
ANDROID_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.()+/-]{0,47}$")
MAX_CLOCK_SKEW = 7 * 86400
# The app sends 200 events at most, about 40 KB.
MAX_BODY_BYTES = 256 * 1024
RETENTION_DAYS = RETENTION_SECONDS // 86400
# Events the shared console has a place for. Until one is declared in vocabulary.py
# the console says "pas encore collecté" rather than drawing a zero. Both are
# declared since the app's 1.3: they count from the first device running it.
AWAITED = ("screen_viewed", "crash_reported", "welcome_survey")


def create_app(store: Store | None = None, admin_token: str | None = None,
               console_token: str | None = None) -> FastAPI:
    store = store or Store(Path(os.environ.get("DATA_DIR", "/data")) / "stats.sqlite3")
    token = admin_token if admin_token is not None else os.environ.get("ADMIN_TOKEN", "")
    # Its own secret, not a share of ADMIN_TOKEN: another server holds it, and a
    # token shared between two readers cannot be rotated for one of them. Empty
    # means the route answers 401 to everybody.
    reader = console_token if console_token is not None else os.environ.get("CONSOLE_TOKEN", "")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    basic = HTTPBasic()

    def admin(credentials: HTTPBasicCredentials = Depends(basic)) -> None:
        if not token or not secrets.compare_digest(credentials.password.encode(), token.encode()):
            raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.post("/v1/events", status_code=204)
    async def events(request: Request) -> Response:
        # A bounded body: the whole of it was read and parsed before the
        # 200-event check, and Cloudflare lets 100 MB through.
        if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
            raise HTTPException(413)
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_BODY_BYTES:
                raise HTTPException(413)
        try:
            body = json.loads(data)
        except (ValueError, RecursionError):
            raise HTTPException(400) from None
        # The rest blocks (SQLite, the hourly catalogue fetch): off the event
        # loop, so /health and other batches never wait on it.
        await run_in_threadpool(ingest, body, request.headers.get("cf-ipcountry", ""))
        return Response(status_code=204)

    def ingest(body, country: str) -> None:
        if not isinstance(body, dict) or not isinstance(body.get("device"), str) or not UUID.match(body["device"]):
            raise HTTPException(400)
        raw = body.get("events")
        if not isinstance(raw, list) or len(raw) > MAX_EVENTS_PER_BATCH:
            raise HTTPException(400)
        envelope = {k: (v if isinstance(v := body.get(k), str) and rule.match(v) else None)
                    for k, rule in SHAPES.items()}
        # The iPhone app says nothing: absent (or unknown) is an iPhone, so the apps already
        # on sale need no update.
        envelope["platform"] = "android" if body.get("platform") == "android" else "ios"
        if envelope["platform"] == "android" and isinstance(model := body.get("model"), str):
            envelope["model"] = model if ANDROID_MODEL.match(model) else None
        envelope["test"] = 1 if body.get("test") is True else 0
        country = country.upper()
        # XX and T1 are Cloudflare's placeholders (unknown, Tor), not countries.
        envelope["country"] = country if re.fullmatch(r"[A-Z]{2}", country) and country not in ("XX", "T1") else None
        now = int(time.time())
        kept, dropped = [], []
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            props = clean(item["name"], item.get("props"))
            if props is None:
                dropped.append(item["name"])
                continue
            at = item.get("at")
            # The phone's clock, unless it is absurd: then the arrival time.
            at = int(at) if isinstance(at, (int, float)) and abs(at - now) <= MAX_CLOCK_SKEW else now
            kept.append((item["name"], at, props))
        store.record(body["device"].lower(), envelope, kept, dropped, now=now)

    @app.delete("/v1/devices/{device}", status_code=204)
    def forget(device: str) -> Response:
        if not UUID.match(device):
            raise HTTPException(400)
        store.forget(device.lower())
        return Response(status_code=204)

    @app.get("/console", response_class=HTMLResponse, dependencies=[Depends(admin)])
    def dashboard(tests: int = 0, platform: str = "") -> str:
        platform = platform if platform in PLATFORMS else ""
        numbers = metrics.compute(store, include_tests=bool(tests), platform=platform)
        return console.render(numbers, include_tests=bool(tests), platform=platform)

    @app.get("/v1/console.json")
    def console_json(tests: int = 0, hours_back: int = 0, platform: str = "",
                     authorization: str = Header(default="")) -> JSONResponse:
        given = authorization.removeprefix("Bearer ").strip()
        if not reader or not secrets.compare_digest(given.encode(), reader.encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        # 13 months of days: everything the store keeps, so the console can
        # zoom out to months and years.
        # `hours_back`: the console's ‹ under « Heure », 48 hours per step,
        # no further back than the store keeps.
        platform = platform if platform in PLATFORMS else ""
        numbers = metrics.compute(store, include_tests=bool(tests), days=RETENTION_DAYS, platform=platform,
                                  hours_back=max(0, min(hours_back, RETENTION_DAYS // 2)))
        numbers["platform"] = platform
        numbers["retention"] = {str(n): list(pair) for n, pair in numbers["retention"].items()}
        numbers["collected"] = {name: name in EVENTS for name in AWAITED}
        numbers["vocabulary"] = sorted(EVENTS)
        numbers["include_tests"] = bool(tests)
        return JSONResponse(numbers, headers={"Cache-Control": "no-store"})

    return app
