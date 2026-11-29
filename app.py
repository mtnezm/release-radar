import hmac
import html
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from datetime import timedelta
from email.message import EmailMessage

import requests
from flask import Flask, jsonify, redirect, request, send_file, session
from werkzeug.security import check_password_hash, generate_password_hash

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(os.environ.get("DATA_DIR", "/data"), "radar.db")
UA = {"User-Agent": "release-radar/2.0 (self-hosted homelab)"}
LIVE = ("subscription", "free")  # what counts as "watchable now" (not rent/buy/channel add-ons)
SA_HOST = "streaming-availability.p.rapidapi.com"
# The same API is sold two ways, each with its own server and header.
SA_ROUTES = {
    "rapidapi": lambda k: (f"https://{SA_HOST}", {"X-RapidAPI-Key": k, "X-RapidAPI-Host": SA_HOST}),
    "direct": lambda k: ("https://api.movieofthenight.com/v4", {"X-API-Key": k}),
}
REGIONS = [("US", "United States"), ("GB", "United Kingdom"), ("CA", "Canada"), ("AU", "Australia"),
           ("DE", "Germany"), ("FR", "France"), ("ES", "Spain"), ("IT", "Italy"), ("NL", "Netherlands"),
           ("SE", "Sweden"), ("BR", "Brazil"), ("MX", "Mexico"), ("JP", "Japan"), ("IN", "India")]
# Shown only until the real per-country service list can be fetched.
FALLBACK = [{"id": i, "name": n, "color": "", "logo": ""} for i, n in [
    ("netflix", "Netflix"), ("prime", "Prime Video"), ("disney", "Disney+"), ("hbo", "HBO Max"),
    ("hulu", "Hulu"), ("apple", "Apple TV+"), ("paramount", "Paramount+"), ("peacock", "Peacock"),
    ("crunchyroll", "Crunchyroll"), ("mubi", "MUBI")]]
NKEYS = ("ntfy_url", "ntfy_topic", "ntfy_token", "tg_token", "tg_chat",
         "smtp_host", "smtp_port", "smtp_user", "smtp_password", "smtp_from", "smtp_to")
SECRETS = {"ntfy_token", "tg_token", "smtp_password", "api_key"}
MASK = "••••••••"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("radar")
app = Flask(__name__)
run_lock, wake, login_lock = threading.Lock(), threading.Event(), threading.Lock()
REF = re.compile(r"[A-Za-z0-9_-]{1,64}")  # IDs from the streaming API and MusicBrainz


# ---------- storage ----------
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c


def get_setting(k, default=None):
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def set_setting(k, v):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, json.dumps(v)))


def settings():
    return get_setting("region", "US"), set(get_setting("platforms", []))


def init():
    try:
        os.makedirs(os.path.dirname(DB), exist_ok=True)
        open(DB, "a").close()
    except OSError as ex:
        log.error("Cannot write to %s (%s). Make the folder writable for the container user, "
                  "e.g. `chown -R 1000:1000 ./data`.", os.path.dirname(DB), ex)
        raise SystemExit(1) from None
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS watch(kind TEXT, ref TEXT, name TEXT, state TEXT DEFAULT '',"
                  " poster TEXT DEFAULT '', PRIMARY KEY(kind, ref))")
        c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        try:
            c.execute("ALTER TABLE watch ADD COLUMN poster TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
    if get_setting("schema") != 2:  # v2 changed data source: old TMDB-based shows/movies can't be reused
        with db() as c:
            c.execute("DELETE FROM watch WHERE kind IN ('tv','movie')")
        set_setting("platforms", [])
        set_setting("schema", 2)
    if not get_setting("secret"):
        set_setting("secret", secrets.token_hex(32))
    app.secret_key = get_setting("secret")
    app.permanent_session_lifetime = timedelta(days=30)
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SECURE_COOKIES", "").lower() in ("1", "true", "yes")


# ---------- notifications (configured in the UI) ----------
def ncfg():
    saved = get_setting("notify", {})
    return {k: saved.get(k, "") for k in NKEYS}


def _err(ex, secret=""):
    r = getattr(ex, "response", None)
    if r is None:
        return str(ex).replace(secret, "***")[:160] if secret else str(ex)[:160]
    try:
        body = r.json()
        msg = body.get("message") or body.get("description") or ""
    except Exception:
        msg = ""
    hint = {400: "bad request, check IDs and topic", 401: "unauthorized, check the token/key",
            403: "forbidden, check permissions or your subscription", 404: "not found, check the URL or topic",
            429: "request limit reached"}.get(r.status_code)
    return f"HTTP {r.status_code}: " + (msg.replace(secret, "***")[:200] if msg else (hint or "request failed"))


def notify(title, msg, url=""):
    """Send to every configured channel; returns {channel: 'ok' | error}."""
    n, out = ncfg(), {}
    if n["ntfy_url"] and n["ntfy_topic"]:
        tok = n["ntfy_token"]
        try:
            # JSON publishing keeps UTF-8 titles (emoji) intact, unlike raw HTTP headers.
            body = {"topic": n["ntfy_topic"].strip("/"), "title": title, "message": msg}
            if url:
                body["click"] = url
            auth = None
            if ":" in tok and not tok.startswith("tk_"):
                auth = tuple(tok.split(":", 1))  # username:password
            h = {"Authorization": f"Bearer {tok}"} if tok and not auth else {}
            r = requests.post(n["ntfy_url"].strip().rstrip("/") + "/", json=body, headers=h, auth=auth,
                              timeout=15, allow_redirects=False)
            if r.is_redirect:
                # Following it would turn the POST into a GET (silently "succeeding") or drop the credentials.
                raise ValueError(f"server redirects to {r.headers.get('Location', '?')}; "
                                 "use that address as the Server URL")
            r.raise_for_status()
            try:
                ok = bool(r.json().get("id"))
            except ValueError:
                ok = False
            if not ok:
                raise ValueError("the server answered, but not like ntfy; check the Server URL")
            out["ntfy"] = "ok"
        except Exception as ex:
            out["ntfy"] = _err(ex, tok)
    if n["tg_token"] and n["tg_chat"]:
        try:
            text = f"{title}\n{msg}" + (f"\n{url}" if url else "")
            requests.post(f"https://api.telegram.org/bot{n['tg_token']}/sendMessage",
                          json={"chat_id": n["tg_chat"], "text": text}, timeout=15).raise_for_status()
            out["telegram"] = "ok"
        except Exception as ex:
            out["telegram"] = _err(ex, n["tg_token"])
    if n["smtp_host"] and n["smtp_to"]:
        try:
            m = EmailMessage()
            m["Subject"], m["To"] = title, n["smtp_to"]
            m["From"] = n["smtp_from"] or n["smtp_user"] or "radar@localhost"
            m.set_content(msg + (f"\n\n{url}" if url else ""))
            port = int(n["smtp_port"] or 587)
            if port == 465:
                srv = smtplib.SMTP_SSL(n["smtp_host"], port, timeout=20)
            else:
                srv = smtplib.SMTP(n["smtp_host"], port, timeout=20)
                srv.starttls()
            if n["smtp_user"]:
                srv.login(n["smtp_user"], n["smtp_password"])
            srv.send_message(m)
            srv.quit()
            out["email"] = "ok"
        except Exception as ex:
            out["email"] = str(ex)[:160]
    for k, v in out.items():
        log.info("notify %s: %s", k, v)
    return out or {"error": "No notification channel is set up yet. Fill in ntfy, Telegram or Email."}


# ---------- sources ----------
def sa(path, **p):
    """Streaming Availability API (Movie of the Night) via RapidAPI."""
    key = get_setting("api_key", "")
    if not key:
        raise RuntimeError("Add your Streaming Availability API key in Settings first.")
    known = get_setting("api_route")
    first = None
    for name in ([known] if known in SA_ROUTES else ["rapidapi", "direct"]):
        base, headers = SA_ROUTES[name](key)
        r = requests.get(base + path, params=p, headers=headers, timeout=30)
        if r.status_code in (401, 403) and not known:
            first = first or r  # wrong kind of key for this server: try the other one
            continue
        r.raise_for_status()
        if not known:
            set_setting("api_route", name)
            log.info("API key works with the %s endpoint", name)
        return r.json()
    first.raise_for_status()


def fetch_services(cc):
    d = sa(f"/countries/{cc.lower()}")
    v = [{"id": s["id"], "name": s["name"], "color": s.get("themeColorCode", ""),
          "logo": (s.get("imageSet") or {}).get("whiteImage", "")} for s in d["services"]]
    set_setting("svc:" + cc.upper(), {"t": time.time(), "v": v})
    return v


def services(cc):
    cache = get_setting("svc:" + cc.upper())
    if cache and time.time() - cache["t"] < 30 * 86400:
        return cache["v"]
    try:
        return fetch_services(cc)
    except Exception as ex:
        log.info("service list unavailable (%s), using fallback", ex)
        return cache["v"] if cache else FALLBACK


def mb(path, **p):
    time.sleep(1.1)  # MusicBrainz: max 1 request/second
    r = requests.get(f"https://musicbrainz.org/ws/2{path}", params={"fmt": "json", **p}, headers=UA, timeout=30)
    r.raise_for_status()
    return r.json()


def search(kind, q):
    if kind == "artist":
        return [{"ref": x["id"], "name": x["name"], "poster": "",
                 "label": x["name"] + (f" – {x['disambiguation']}" if x.get("disambiguation") else "")}
                for x in mb("/artist", query=q, limit=8)["artists"]]
    region, _ = settings()
    res = sa("/shows/search/title", title=q, country=region.lower(), series_granularity="show",
             show_type="series" if kind == "tv" else "movie")
    out = []
    for x in res[:8]:
        year = x.get("releaseYear") or x.get("firstAirYear") or "?"
        poster = ((x.get("imageSet") or {}).get("verticalPoster") or {}).get("w360", "")
        out.append({"ref": x["id"], "name": x["title"], "label": f"{x['title']} ({year})", "poster": poster})
    return out


def season_options(d, cc):
    """{'Season 9|netflix': {...}} for every watchable (season, service) pair, with episode counts."""
    out = {}
    seasons = d.get("seasons") or [{"title": "Series", "streamingOptions": d.get("streamingOptions", {})}]
    for i, s in enumerate(seasons):
        t = s.get("title") or f"Season {i + 1}"
        num = _snum(t) or (1 if t == "Series" else 0)  # 0 = specials/unnumbered
        eps = [e.get("streamingOptions", {}).get(cc, []) for e in s.get("episodes") or []]
        for o in s.get("streamingOptions", {}).get(cc, []):
            sv = o["service"]["id"]
            if o["type"] in LIVE:
                n = sum(any(x["service"]["id"] == sv and x["type"] in LIVE for x in e) for e in eps)
                out[f"{t}|{sv}"] = {"t": t, "sv": sv, "name": o["service"]["name"], "n": n,
                                    "link": o.get("link", ""), "s": num}
    return out


def _snum(t):
    m = re.search(r"\d+", t or "")
    return int(m.group()) if m else 0


def check_tv(w):
    region, subs = settings()
    cc = region.lower()
    now = season_options(sa(f"/shows/{w['ref']}", country=cc, series_granularity="episode"), cc)
    st = json.loads(w["state"]) if w["state"] else None  # first check = silent baseline
    old = st["items"] if st else {}
    seen = set(st.get("seen", old)) if st else set(now)
    top = st.get("top", max((v.get("s") or _snum(v["t"]) for v in old.values()), default=0)) if st else 0
    for k, v in (now.items() if st else []):
        # Only the newest season matters: back-catalogue seasons appearing, reappearing after a
        # flaky API response, or moving between services are not news.
        if v["s"] < top or (subs and v["sv"] not in subs):
            continue
        if k not in seen:
            more = f" ({v['n']} episodes so far)" if v["n"] else ""
            notify(f"📺 {w['name']}: {v['t']} is on {v['name']}",
                   f"{v['t']} just became available on {v['name']}{more}.", v["link"])
        elif k in old and v["n"] > old[k]["n"]:
            d = v["n"] - old[k]["n"]
            notify(f"📺 {w['name']}: {d} new episode{'s' if d > 1 else ''} on {v['name']}",
                   f"{v['t']} now has {v['n']} episodes available.", v["link"])
    top = max([top] + [v["s"] for v in now.values()])
    return json.dumps({"items": now, "seen": sorted(seen | set(now)), "top": top})


def check_movie(w):
    region, subs = settings()
    cc = region.lower()
    d = sa(f"/shows/{w['ref']}", country=cc)
    mine = [o for o in d.get("streamingOptions", {}).get(cc, [])
            if o["type"] in LIVE and (not subs or o["service"]["id"] in subs)]
    done = json.loads(w["state"])["done"] if w["state"] else bool(mine)
    if mine and not done:
        names = ", ".join(sorted({o["service"]["name"] for o in mine}))
        notify(f"🎬 {w['name']} is streaming", f"Watch on {names}.", mine[0].get("link", ""))
        done = True
    return json.dumps({"done": done})


def check_artist(w):
    groups = mb("/release-group", artist=w["ref"], limit=100)["release-groups"]
    if w["state"]:
        seen = set(json.loads(w["state"]))
        for g in groups:
            if g["id"] not in seen:
                notify(f"🎵 {w['name']}: new {(g.get('primary-type') or 'release').lower()}",
                       f"\"{g['title']}\" ({g.get('first-release-date') or 'date TBA'})",
                       f"https://musicbrainz.org/release-group/{g['id']}")
    return json.dumps([g["id"] for g in groups])


KIND_CHECKS = {"tv": check_tv, "movie": check_movie, "artist": check_artist}


def check(w):
    """Check one item. The first check only records a baseline (no notification)."""
    try:
        state = KIND_CHECKS[w["kind"]](w)
        with db() as c:
            c.execute("UPDATE watch SET state=? WHERE kind=? AND ref=?", (state, w["kind"], w["ref"]))
    except Exception as ex:
        log.warning("check failed for %s: %s", w["name"], _err(ex, get_setting("api_key", "")))


def check_all():
    with run_lock:
        with db() as c:
            items = [dict(r) for r in c.execute("SELECT * FROM watch")]
        log.info("checking %d items", len(items))
        for w in items:
            check(w)
        set_setting("last_run", time.time())
        wake.set()  # lets the scheduler recompute its next run


def loop():
    """schedule_days: 1 daily, 7 weekly, 14 bi-weekly, 30 monthly, 0 = only on demand."""
    while True:
        days = get_setting("schedule_days", 1)
        wait = max(0, get_setting("last_run", 0) + days * 86400 - time.time()) if days else None
        if wake.wait(wait):  # settings changed or a check just ran: re-evaluate
            wake.clear()
            continue
        check_all()


def status(r, subs):
    st = json.loads(r["state"]) if r["state"] else None
    if st is None:
        return {"text": "Syncing", "wait": False}
    if r["kind"] == "tv":
        mine = [v for v in st["items"].values() if not subs or v["sv"] in subs]
        if not mine:
            return {"text": "Not on your platforms yet", "wait": True}
        last = max(mine, key=lambda v: v.get("s") or _snum(v["t"]))["t"]
        names = sorted({v["name"] for v in mine if v["t"] == last})
        return {"text": [last, *names], "wait": False}  # season chip, then one chip per platform
    if r["kind"] == "movie":
        return {"text": "Streaming" if st["done"] else "Not streaming yet", "wait": not st["done"]}
    return {"text": f"{len(st)} releases tracked", "wait": False}


# ---------- web ----------
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' https: data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")


@app.after_request
def headers(r):
    r.headers.setdefault("Content-Security-Policy", CSP)
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("X-Frame-Options", "DENY")
    r.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/api/"):
        r.headers.setdefault("Cache-Control", "no-store")
    return r


@app.before_request
def guard():
    if request.path in ("/login", "/favicon.ico") or request.path.startswith("/static/") or session.get("u"):
        return None
    if request.path.startswith("/api/"):
        return jsonify(error="Sign in required"), 401
    return redirect("/login")


def login_page(err="", code=200):
    setup = not get_setting("auth")
    t = open(os.path.join(HERE, "login.html"), encoding="utf-8").read()
    for k, v in {"intro": "Create the admin account for this instance." if setup else "Sign in to continue.",
                 "button": "Create account" if setup else "Sign in",
                 "ac": "new-password" if setup else "current-password",
                 "error": f'<p class="err" role="alert">{html.escape(err)}</p>' if err else ""}.items():
        t = t.replace("{{" + k + "}}", v)
    return t, code


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        auth = get_setting("auth")
        u, p = request.form.get("user", "").strip(), request.form.get("password", "")
        if not auth:
            if not u or len(p) < 8:
                return login_page("Choose a username and a password of at least 8 characters.", 400)
            set_setting("auth", {"user": u, "hash": generate_password_hash(p)})
        else:
            with login_lock:  # one attempt at a time, so parallel requests can't speed up guessing
                ok = hmac.compare_digest(u.encode(), auth["user"].encode()) and check_password_hash(auth["hash"], p)
                if not ok:
                    log.warning("failed sign-in for %r from %s", u[:64], request.remote_addr)
                    time.sleep(1)
            if not ok:
                return login_page("Wrong username or password.", 401)
        session.clear()
        session.permanent = True
        session["u"] = u
        return redirect("/")
    return login_page()


@app.post("/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/favicon.ico")
def favicon():
    return send_file(os.path.join(HERE, "static", "favicon.ico"), max_age=86400)


@app.get("/")
def index():
    return send_file(os.path.join(HERE, "index.html"))


@app.get("/api/search")
def api_search():
    if request.args.get("kind") not in KIND_CHECKS or not request.args.get("q", "").strip():
        return jsonify(error="Invalid search"), 400
    try:
        return jsonify(search(request.args["kind"], request.args["q"][:200]))
    except Exception as ex:
        msg = str(ex) if isinstance(ex, RuntimeError) else _err(ex, get_setting("api_key", ""))
        return jsonify(error=msg), 500


@app.get("/api/watch")
def api_list():
    _, subs = settings()
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM watch ORDER BY name")]
    for r in rows:
        r["status"] = status(r, subs)
        r.pop("state")
    return jsonify(rows)


@app.post("/api/watch")
def api_add():
    b = request.get_json(silent=True) or {}
    kind, ref, name = b.get("kind"), str(b.get("ref", "")), str(b.get("name", "")).strip()
    if kind not in KIND_CHECKS or not REF.fullmatch(ref) or not name:
        return jsonify(error="Invalid item"), 400
    b = {"kind": kind, "ref": ref, "name": name[:200], "poster": str(b.get("poster") or "")[:500]}
    with db() as c:
        c.execute("INSERT OR IGNORE INTO watch(kind, ref, name, poster) VALUES(?,?,?,?)",
                  (b["kind"], str(b["ref"]), b["name"], b.get("poster", "")))
    threading.Thread(target=lambda: check({**b, "state": ""}), daemon=True).start()
    return jsonify(ok=True)


@app.delete("/api/watch/<kind>/<path:ref>")
def api_del(kind, ref):
    with db() as c:
        c.execute("DELETE FROM watch WHERE kind=? AND ref=?", (kind, ref))
    return jsonify(ok=True)


@app.post("/api/check")
def api_check():
    threading.Thread(target=check_all, daemon=True).start()
    return jsonify(started=True)


@app.get("/api/services")
def api_services():
    region = request.args.get("region", "US").upper()
    if region not in dict(REGIONS):
        return jsonify(error="Unknown region"), 400
    return jsonify(services(region))


@app.get("/api/settings")
def api_settings():
    region, subs = settings()
    return jsonify(region=region, platforms=sorted(subs), regions=REGIONS, services=services(region))


@app.post("/api/settings")
def api_save_settings():
    b = request.get_json(silent=True) or {}
    region, platforms = str(b.get("region", "")).upper(), b.get("platforms")
    if region not in dict(REGIONS) or not isinstance(platforms, list) \
            or not all(isinstance(x, str) and REF.fullmatch(x) for x in platforms):
        return jsonify(error="Invalid settings"), 400
    set_setting("region", region)
    set_setting("platforms", platforms)
    return jsonify(ok=True)


@app.get("/api/general")
def api_general_get():
    return jsonify(api_key=MASK if get_setting("api_key") else "", schedule_days=get_setting("schedule_days", 1))


@app.post("/api/general")
def api_general_set():
    b = request.get_json(silent=True) or {}
    key = str(b.get("api_key") or "").strip()
    if key != MASK:
        set_setting("api_key", key)
        set_setting("api_route", None)  # re-detect which server this key belongs to
    try:
        days = int(b.get("schedule_days") or 0)
    except (TypeError, ValueError):
        days = 1
    set_setting("schedule_days", days if days in (0, 1, 7, 14, 30) else 1)
    wake.set()
    if not get_setting("api_key"):
        return jsonify(ok=True)
    try:
        fetch_services(settings()[0])  # validates the key and fills the platform list
    except Exception as ex:
        return jsonify(ok=False, error="The API rejected the key (" + _err(ex, get_setting("api_key")) + "). "
                       "If it's a RapidAPI key, make sure you've subscribed to the Streaming Availability API "
                       "(the free Basic plan) on its RapidAPI page, not just created an account.")
    return jsonify(ok=True)


@app.get("/api/notify")
def api_notify_get():
    return jsonify({k: (MASK if v and k in SECRETS else v) for k, v in ncfg().items()})


@app.post("/api/notify")
def api_notify_set():
    b, old = request.get_json(silent=True) or {}, ncfg()
    new = {k: str(b.get(k) or "").strip() for k in NKEYS}
    set_setting("notify", {k: old[k] if v == MASK else v for k, v in new.items()})
    return jsonify(ok=True)


@app.post("/api/test")
def api_test():
    return jsonify(notify("Release Radar", "Test notification – it works!"))


if __name__ == "__main__":
    init()
    threading.Thread(target=loop, daemon=True).start()
    from waitress import serve
    log.info("listening on port %s", os.environ.get("PORT", "8080"))
    serve(app, host="0.0.0.0",  # noqa: S104 - runs in a container; publish the port to limit exposure
          port=int(os.environ.get("PORT", "8080")), threads=8)
