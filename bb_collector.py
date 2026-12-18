#!/usr/bin/env python3
"""
bb_collector.py — Bettors Bureau live line / split / steam collector.

Every run (GitHub Actions, every 15 min):
  1. Pulls the Action Network pro report for NFL, NCAAF, NBA, NCAAB, NHL, MLB
     (today + tomorrow).
  2. Upserts game info / status / scores into live_games.
  3. Writes a row to live_odds for every line, price or split % that changed
     since the last run (per book, market, side).
  4. Writes a row to live_signals for every sharp/steam/RLM signal that changed.

Env (GitHub repo secrets, or .env locally):
  SUPABASE_URL, SUPABASE_KEY      required
  AN_TOKEN                        optional — Action Network Pro token. Unlocks the
                                  pro report (steam / sharp signals) on every game.
  AN_AUTH_HEADER                  optional — header name for the token
                                  (default "Authorization", sent as "Bearer <token>").
                                  Set AN_AUTH_SCHEME="" to send the raw token.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

SPORTS = ["nfl", "ncaaf", "nba", "ncaab", "nhl", "mlb", "wnba", "ncaaw"]
# College basketball returns nothing unless division=D1 is sent; tournament=0 picks up some
# neutral-site/tournament dates the plain D1 call misses, so both variants are merged.
SPORT_VARIANTS = {
    "ncaab": [{"division": "D1"}, {"division": "D1", "tournament": "0"}],
    "ncaaw": [{"division": "D1"}, {"division": "D1", "tournament": "0"}],
}
BOOKS = "15,30,12,1071,1073,1074,3,21"
MARKETS = {"spread", "total", "moneyline"}
AN = "https://api.actionnetwork.com/web/v2/scoreboard/proreport/{sport}"


def load_env():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(p):
        for line in open(p):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))


load_env()
SB_URL = (os.environ.get("SUPABASE_URL") or "https://qkvkupbekkozhmqqvxqh.supabase.co").rstrip("/")
SB_KEY = os.environ.get("SUPABASE_KEY")
AN_TOKEN = os.environ.get("AN_TOKEN", "")
AN_HEADER = os.environ.get("AN_AUTH_HEADER") or "Authorization"
AN_SCHEME = os.environ.get("AN_AUTH_SCHEME", "Bearer")
KEEP_DAYS = 4

SB = {"apikey": SB_KEY or "", "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"}
AN_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
AN_PARAMS = {}


def detect_an_auth():
    """Try common ways of sending the Pro token; keep the one that unlocks date-based history."""
    if not AN_TOKEN:
        print("AN auth: no AN_TOKEN set (public feed only)")
        RUN_FLAGS.update(auth_mode="no_token", auth_degraded=True)
        return
    base = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    tries = [
        ("Authorization: Bearer", {**base, "Authorization": f"Bearer {AN_TOKEN}"}, {}),
        ("Authorization: raw", {**base, "Authorization": AN_TOKEN}, {}),
        ("Cookie AN_SESSION_TOKEN_V1", {**base, "Cookie": f"AN_SESSION_TOKEN_V1={AN_TOKEN}"}, {}),
        ("X-Auth-Token", {**base, "X-Auth-Token": AN_TOKEN}, {}),
        ("x-api-key", {**base, "x-api-key": AN_TOKEN}, {}),
        ("query token", base, {"token": AN_TOKEN}),
        ("query access_token", base, {"access_token": AN_TOKEN}),
    ]
    if AN_HEADER and AN_HEADER != "Authorization":
        tries.insert(0, (f"{AN_HEADER} (custom)", {**base, AN_HEADER: f"{AN_SCHEME} {AN_TOKEN}".strip()}, {}))
    test = {"bookIds": BOOKS, "periods": "event", "date": "20260317", "division": "D1", "tournament": "0"}

    def pro_count(hdr, qp, label):
        rec, r = _attempt(_req("ncaab", "auth_probe", test, label), 1), None
        try:
            r = requests.get(AN.format(sport="ncaab"), headers=hdr, timeout=30, params={**test, **qp})
            if r.status_code == 200:
                body = r.json()
                _finish(rec, r, *_games_shape(body))
                g = body.get("games", [])
            else:
                _finish(rec, r)
                g = []
            return sum(1 for x in g if x.get("pro_report"))
        except Exception as e:
            if "outcome" not in rec:
                _finish(rec, r, "parse_error" if isinstance(e, ValueError) else "network_error", exc=e)
            return -1

    anon = pro_count(base, {}, "anonymous")
    print(f"AN auth: public feed shows pro report on {anon} test games")
    for i, (name, hdr, qp) in enumerate(tries):
        n = pro_count(hdr, qp, f"method_{i + 1}")
        if n > anon:
            AN_HEADERS.clear(); AN_HEADERS.update(hdr); AN_PARAMS.update(qp)
            print(f"AN auth: token accepted via {name} (pro report on {n} test games)")
            RUN_FLAGS.update(auth_mode=f"token_accepted_method_{i + 1}", auth_degraded=False)
            return
    print("AN auth: token NOT accepted by any method (public feed only)")
    RUN_FLAGS.update(auth_mode="token_not_accepted", auth_degraded=True)


NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------- telemetry (observability only)
# One row per Action Network request attempt, one row per run. It never changes what is fetched,
# parsed or written, or live_odds.captured_at. Telemetry writes are time-bounded and never raise.
import uuid

RUN_ID = str(uuid.uuid4())
CODE_VERSION = "gh-" + (os.environ.get("GITHUB_SHA") or "local")[:12] + "+attemptlog-v2"
ATTEMPTS, SPORT_STATS = [], {}
RUN_FLAGS = {"auth_mode": None, "auth_degraded": None}
VARIANT_KEYS = ("division", "tournament")   # allowlist: the only request params stored
TL_BUDGET_S = 12                            # total time telemetry writes may take per run
TL_TIMEOUT = (3, 5)                         # connect / read seconds per telemetry request
OK_OUTCOMES = ("ok", "ok_empty")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _req(sport, kind, params, label=None):
    """Identity of one logical request; shared by all of its retry attempts."""
    d = params.get("date")
    variant = "&".join(f"{k}={params[k]}" for k in VARIANT_KEYS if k in params)
    return {"request_id": str(uuid.uuid4()), "sport": sport, "request_kind": kind,
            "req_date": f"{d[:4]}-{d[4:6]}-{d[6:8]}" if d and len(d) == 8 else None,
            "variant": "&".join(x for x in (variant, label) if x) or None}


def _attempt(req, n):
    return {"collector": "gh_loop", "run_id": RUN_ID, "code_version": CODE_VERSION,
            "run_started_at": NOW.isoformat(), **req, "attempt_no": n, "requested_at": _now()}


def _games_shape(body):
    """Valid only when the body is an object with a games list. Anything else is invalid_shape,
    never a legitimate empty schedule."""
    if isinstance(body, dict) and isinstance(body.get("games"), list):
        return ("ok" if body["games"] else "ok_empty"), len(body["games"])
    return "invalid_shape", None


def _finish(rec, r=None, outcome=None, games=None, exc=None):
    if r is not None:
        rec["http_status"] = r.status_code
        rec["headers_at"] = (datetime.fromisoformat(rec["requested_at"]) + r.elapsed).isoformat()  # headers arrived
    rec["completed_at"] = _now()                                                                      # body read + parsed
    rec["outcome"] = outcome or ("http_error" if r is not None and r.status_code != 200 else "ok")
    rec["games_returned"] = games
    rec["error"] = type(exc).__name__ if exc is not None else None
    ATTEMPTS.append(rec)


def _err_code(e):
    """Sanitized error code: never the exception message (it can hold URLs, params or response text)."""
    if isinstance(e, SbWriteError):
        return f"sb:{e.table}:{e.status}"
    return type(e).__name__


# ---------------------------------------------------------------- fetch
def fetch_sport(sport):
    games = {}
    # NOW is UTC; US evening games are still on yesterday's date after 00:00 UTC, so include yesterday
    for day in (NOW - timedelta(days=1), NOW, NOW + timedelta(days=1)):
        for variant in SPORT_VARIANTS.get(sport, [{}]):
            params = {"bookIds": BOOKS, "periods": "event", "date": day.strftime("%Y%m%d"), **variant, **AN_PARAMS}
            req = _req(sport, "main", params)
            for attempt in range(3):
                rec, r = _attempt(req, attempt + 1), None
                try:
                    r = requests.get(AN.format(sport=sport), params=params, headers=AN_HEADERS, timeout=30)
                    if r.status_code == 200:
                        try:
                            body = r.json()
                        except ValueError as e:
                            _finish(rec, r, "parse_error", exc=e)
                            raise
                        _finish(rec, r, *_games_shape(body))
                        for g in body.get("games", []):
                            games[g["id"]] = g
                        break
                    _finish(rec, r)
                except requests.RequestException as e:
                    if "outcome" not in rec:
                        _finish(rec, r, "network_error", exc=e)
                time.sleep(2 * (attempt + 1))
            # 1st-half / 1st-quarter lines (for the derivative-pricing study); never breaks the main pull
            rec, r = _attempt(_req(sport, "derivative", params), 1), None
            try:
                pp = dict(params, periods="firsthalf,firstquarter")
                r = requests.get(AN.format(sport=sport), params=pp, headers=AN_HEADERS, timeout=30)
                if r.status_code != 200:
                    _finish(rec, r)
                if r.status_code == 200:
                    body = r.json()
                    _finish(rec, r, *_games_shape(body))
                    for g in body.get("games", []):
                        if g["id"] not in games:
                            continue
                        base = games[g["id"]].setdefault("markets", {}) or {}
                        for bk, mk in (g.get("markets") or {}).items():
                            for per in ("firsthalf", "firstquarter"):
                                if (mk or {}).get(per):
                                    base.setdefault(bk, {})[per] = mk[per]
            except Exception as e:
                if "outcome" not in rec:
                    _finish(rec, r, "parse_error" if isinstance(e, ValueError) else "network_error", exc=e)
    return list(games.values())


# ---------------------------------------------------------------- parse
def mins_to_start(g):
    try:
        st = datetime.fromisoformat(g["start_time"].replace("Z", "+00:00"))
        return int((st - NOW).total_seconds() // 60)
    except Exception:
        return None


def parse_game(sport, g):
    teams = {t["id"]: t.get("full_name") for t in g.get("teams", [])}
    box = g.get("boxscore") or {}
    game = {
        "sport": sport, "game_id": g["id"], "start_time": g.get("start_time"),
        "season": g.get("season"), "week": g.get("week"),
        "home_team_id": g.get("home_team_id"), "away_team_id": g.get("away_team_id"),
        "home_team": teams.get(g.get("home_team_id")), "away_team": teams.get(g.get("away_team_id")),
        "status": g.get("status"),
        "home_score": box.get("total_home_points"), "away_score": box.get("total_away_points"),
        "updated_at": NOW.isoformat(),
    }
    mts = mins_to_start(g)
    home_id = g.get("home_team_id")

    odds = []
    for book_id, mk in (g.get("markets") or {}).items():
      for per, pre in (("event", ""), ("firsthalf", "1h_"), ("firstquarter", "1q_")):
        for market, outcomes in ((mk or {}).get(per) or {}).items():
            if market not in MARKETS:
                continue
            if pre and sport not in ("nba", "ncaab", "nfl", "ncaaf"):
                continue
            for o in outcomes or []:
                if o.get("is_alt_market"):
                    continue
                side = o.get("side")
                if market in ("spread", "moneyline") and side not in ("home", "away"):
                    side = "home" if o.get("team_id") == home_id else "away"
                bi = o.get("bet_info") or {}
                odds.append({
                    "sport": sport, "game_id": g["id"], "book_id": int(book_id), "market": pre + market,
                    "side": side, "value": o.get("value"), "odds": o.get("odds"),
                    "tickets_pct": (bi.get("tickets") or {}).get("percent"),
                    "money_pct": (bi.get("money") or {}).get("percent"),
                    "is_live": bool(o.get("is_live")), "mins_to_start": mts,
                })

    signals = []
    for market, sides in (g.get("pro_report") or {}).items():
        if not isinstance(sides, dict):
            continue
        for side, sigs in sides.items():
            for s in sigs or []:
                meta = s.get("meta") or {}
                signals.append({
                    "sport": sport, "game_id": g["id"], "market": market, "side": side,
                    "signal_type": s.get("signal_type"), "strength": s.get("strength"),
                    "steam_moves": meta.get("steam_moves"),
                    "reverse_line_moves": meta.get("reverse_line_moves"),
                    "explanation": s.get("explanation"), "mins_to_start": mts,
                })
    score = None
    if (g.get("real_status") or g.get("status")) in ("inprogress", "halftime"):
        ev = (((g.get("markets") or {}).get("15") or {}).get("event") or {})
        lo = {}
        for o in (ev.get("spread") or []) + (ev.get("total") or []) + (ev.get("moneyline") or []):
            if not o.get("is_live"):
                continue
            if o.get("type") == "spread" and o.get("side") == "home":
                lo["spread_home"] = o.get("value")
            elif o.get("type") == "total" and o.get("side") == "over":
                lo["total"] = o.get("value")
            elif o.get("type") == "moneyline" and o.get("side") in ("home", "away"):
                lo["ml_" + o["side"]] = o.get("odds")
        score = {"sport": sport, "game_id": g["id"], "status": g.get("real_status") or g.get("status"),
                 "period": box.get("period"), "clock": box.get("clock"),
                 "home_score": box.get("total_home_points"), "away_score": box.get("total_away_points"),
                 "live_spread_home": lo.get("spread_home"), "live_total": lo.get("total"),
                 "live_ml_home": lo.get("ml_home"), "live_ml_away": lo.get("ml_away"), "mins_to_start": mts}
    return game, odds, signals, score


def odds_key(o):
    return f"o|{o['sport']}|{o['game_id']}|{o['book_id']}|{o['market']}|{o['side']}|{int(o['is_live'])}"


def odds_hash(o):
    return f"{o['value']}|{o['odds']}|{o['tickets_pct']}|{o['money_pct']}"


def sig_key(s):
    return f"s|{s['sport']}|{s['game_id']}|{s['market']}|{s['side']}|{s['signal_type']}"


def sig_hash(s):
    return f"{s['strength']}|{s['steam_moves']}|{s['reverse_line_moves']}"


def changed_only(rows, keyf, hashf, latest):
    out, new_latest = [], {}
    for r in rows:
        k, h = keyf(r), hashf(r)
        if latest.get(k) != h:
            out.append(r)
            new_latest[k] = h
    return out, new_latest


# ---------------------------------------------------------------- supabase
def sb_get_latest(prefixes):
    latest = {}
    for pref in prefixes:
        offset = 0
        while True:
            r = requests.get(f"{SB_URL}/rest/v1/live_latest",
                             params={"select": "k,h", "k": f"like.{pref}*"},
                             headers={**SB, "Range": f"{offset}-{offset + 999}"}, timeout=60)
            r.raise_for_status()
            rows = r.json()
            latest.update({x["k"]: x["h"] for x in rows})
            if len(rows) < 1000:
                break
            offset += 1000
    return latest


class SbWriteError(RuntimeError):
    """Same message as the RuntimeError raised before; table and status kept for sanitized telemetry."""
    def __init__(self, table, status, text):
        super().__init__(f"{table}: {status} {text[:300]}")
        self.table, self.status = table, status


def sb_post(table, rows, upsert_on=None, track=None, key=None):
    if not rows:
        return
    url = f"{SB_URL}/rest/v1/{table}"
    hdr = dict(SB)
    if upsert_on:
        url += f"?on_conflict={upsert_on}"
        hdr["Prefer"] = "resolution=merge-duplicates,return=minimal"
    else:
        hdr["Prefer"] = "return=minimal"
    for i in range(0, len(rows), 500):
        r = requests.post(url, headers=hdr, data=json.dumps(rows[i:i + 500]), timeout=120)
        if r.status_code >= 300:
            raise SbWriteError(table, r.status_code, r.text)
        if track is not None:   # rows confirmed written (by 500-row chunk); a mid-table failure keeps the partial count
            track[key or table] = track.get(key or table, 0) + len(rows[i:i + 500])


# ---------------------------------------------------------------- main
def run(dry=False):
    detect_an_auth()
    tot = {"games": 0, "odds_seen": 0, "odds_written": 0, "sig_seen": 0, "sig_written": 0}
    for sport in SPORTS:
        games_raw = fetch_sport(sport)
        games, odds, sigs, scores = [], [], [], []
        for g in games_raw:
            gm, o, s, sc = parse_game(sport, g)
            games.append(gm); odds += o; sigs += s
            if sc: scores.append(sc)
        st = SPORT_STATS[sport] = {"games": len(games), "odds_seen": len(odds), "signals_seen": len(sigs),
                                   "confirmed": {}, "write_complete": False}
        if not games:
            print(f"{sport}: no games")
            st["write_complete"] = True   # nothing to write
            continue
        try:
            latest = {} if dry else sb_get_latest([f"o|{sport}|", f"s|{sport}|"])
            o_new, o_lat = changed_only(odds, odds_key, odds_hash, latest)
            s_new, s_lat = changed_only(sigs, sig_key, sig_hash, latest)
            st.update(odds_changed=len(o_new), signals_changed=len(s_new))
            cap = NOW.isoformat()
            for r in o_new + s_new:
                r["captured_at"] = cap
            if not dry:
                ok = st["confirmed"]
                sb_post("live_games", games, upsert_on="sport,game_id", track=ok)
                o_main = [r for r in o_new if not r["market"].startswith(("1h_", "1q_"))]
                o_der = [r for r in o_new if r["market"].startswith(("1h_", "1q_"))]
                st["odds_derivative_changed"] = len(o_der)
                sb_post("live_odds", o_main, track=ok)
                try:
                    sb_post("live_odds", o_der, track=ok, key="live_odds_derivative")
                    if o_der: print(f"{sport}: 1H/1Q lines written {len(o_der)}")
                except Exception as e:
                    st["derivative_write_error"] = _err_code(e)
                    print(f"{sport}: 1H/1Q write skipped: {str(e)[:200]}")
                sb_post("live_signals", s_new, track=ok)
                for r in scores:
                    r["captured_at"] = cap
                try:
                    sb_post("live_scores", scores, track=ok)
                except Exception as e:
                    st["scores_write_error"] = _err_code(e)
                    print("live_scores skipped:", e)
                sb_post("live_latest", [{"k": k, "h": h, "updated_at": cap} for k, h in {**o_lat, **s_lat}.items()],
                        upsert_on="k", track=ok)
            st["write_complete"] = not dry
        except BaseException as e:
            st["write_error"] = _err_code(e)
            raise
        print(f"{sport}: {len(games)} games | odds {len(odds)} seen, {len(o_new)} changed | "
              f"signals {len(sigs)} seen, {len(s_new)} changed")
        tot["games"] += len(games); tot["odds_seen"] += len(odds); tot["odds_written"] += len(o_new)
        tot["sig_seen"] += len(sigs); tot["sig_written"] += len(s_new)
    if not dry:
        cutoff = (NOW - timedelta(days=KEEP_DAYS)).isoformat()
        requests.delete(f"{SB_URL}/rest/v1/live_latest", params={"updated_at": f"lt.{cutoff}"}, headers=SB, timeout=60)
    print("TOTAL", tot)
    return tot


# ---------------------------------------------------------------- telemetry write
def _summary():
    reqs = {}
    for a in ATTEMPTS:
        reqs.setdefault(a["request_id"], []).append(a)
    failed = {"main": 0, "derivative": 0, "auth_probe": 0}
    for v in reqs.values():
        if not any(x["outcome"] in OK_OUTCOMES for x in v):
            failed[v[0]["request_kind"]] += 1
    return len(reqs), failed


def _tl_post(table, rows, deadline):
    hdr = {**SB, "Prefer": "return=minimal"}
    for i in range(0, len(rows), 500):
        if time.monotonic() > deadline:
            raise TimeoutError("telemetry budget")
        r = requests.post(f"{SB_URL}/rest/v1/{table}", headers=hdr, data=json.dumps(rows[i:i + 500]), timeout=TL_TIMEOUT)
        if r.status_code >= 300:
            raise SbWriteError(table, r.status_code, "")


def log_run(status, error=None):
    """Run row first (so missing attempt rows are detectable), then attempt rows. Never raises."""
    if not SB_KEY:
        return
    try:
        n_req, failed = _summary()
        writes_ok = all(v.get("write_complete") for v in SPORT_STATS.values())
        if status is None:
            if failed["main"] or not writes_ok:
                status = "partial"
            elif failed["derivative"] or RUN_FLAGS["auth_degraded"] or any(
                    "derivative_write_error" in v or "scores_write_error" in v for v in SPORT_STATS.values()):
                status = "degraded"
            else:
                status = "ok"
        deadline = time.monotonic() + TL_BUDGET_S
        _tl_post("collector_runs", [{
            "run_id": RUN_ID, "collector": "gh_loop", "code_version": CODE_VERSION,
            "run_started_at": NOW.isoformat(), "finished_at": _now(), "status": status, "error_code": error,
            "auth_mode": RUN_FLAGS["auth_mode"], "auth_degraded": RUN_FLAGS["auth_degraded"],
            "request_count": n_req, "attempt_count": len(ATTEMPTS),
            "main_failed": failed["main"], "derivative_failed": failed["derivative"],
            "auth_probe_failed": failed["auth_probe"], "sports": SPORT_STATS}], deadline)
        _tl_post("collector_attempts", ATTEMPTS, deadline)
    except Exception as e:
        print("telemetry write failed:", _err_code(e))


def kick_engine():
    """Start the NBA engine on time from this reliable 5-minute loop (GitHub skips the engine's own schedules).
    Needs secret ENGINE_PAT (fine-grained token: repo bettors-bureau-nba-engine, Actions read & write) passed as env."""
    import os, datetime as _dt, base64
    tok=os.environ.get("ENGINE_PAT")
    if not tok: return
    from zoneinfo import ZoneInfo
    now=_dt.datetime.now(ZoneInfo("America/New_York")); day=now.strftime("%Y-%m-%d")
    api="https://api.github.com/repos/thebettorsbureau/bettors-bureau-nba-engine"
    h={"Authorization":f"Bearer {tok}","Accept":"application/vnd.github+json"}
    def gj(url,params=None,what=""):
        """GET JSON with one retry. Returns None if still unavailable (logged with a coded reason)."""
        err=None
        for i in range(2):
            try:
                r=requests.get(url,params=params,headers=h,timeout=20)
                if r.status_code==200: return r.json()
                err=f"http_{r.status_code}"
            except Exception as e: err=type(e).__name__
            if i==0: time.sleep(3)
        print(f"kick_engine: {what} check unavailable ({err})"); return None
    # Dec 9: every check is tri-state: True / False = confirmed, None = unknown. Nothing is dispatched on an unknown status
    # (before, an error read as "full not done" -> extra FULL run, or as "running" -> silent skip). Windows are unchanged.
    def done_in(path,mode,what):
        r=gj(f"{api}/contents/{path}",what=what)
        try: return f"{day} {mode}" in base64.b64decode(r["content"]).decode()
        except Exception: return None
    def running_wf(wf,what):
        n=0
        for st in ("in_progress","queued"):
            r=gj(f"{api}/actions/workflows/{wf}/runs",{"status":st,"per_page":1},f"{what}_{st}")
            if not isinstance(r,dict) or "total_count" not in r: return None
            n+=r["total_count"]
        return n>0
    def fire(wf,inputs=None):
        r=requests.post(f"{api}/actions/workflows/{wf}/dispatches",headers=h,json={"ref":"main",**({"inputs":inputs} if inputs else {})},timeout=20)
        print("engine dispatched",wf,inputs or "","" if r.status_code==204 else f"(dispatch http_{r.status_code})")
    def skip(what,**st): print(f"kick_engine: {what} skipped ({', '.join(f'{k}={v}' for k,v in st.items())})")
    # Dec 18 2026 (approved): bounded retries. The engine records failures in <dir>/retry_state.json; after 3 persistent
    # (or 6 transient) failures of the same mode with the same code version, stop dispatching that mode for the ET day.
    # A code change in <dir>/ (fingerprint of top-level *.py + run.sh blob SHAs) re-opens attempts. Unknown -> dispatch
    # (the engine's own guard is authoritative and applies the same rule to its backup crons).
    def code_fp(d):
        import hashlib
        r=gj(f"{api}/contents/{d}",what=f"{d}_code_fp")
        if not isinstance(r,list): return None
        it=sorted(f"{e['name']} {e['sha']}" for e in r if e.get('type')=='file' and (e['name'].endswith('.py') or e['name']=='run.sh'))
        return hashlib.sha256("\n".join(it).encode()).hexdigest()[:16]
    def retry_blocked(d,mode):
        try:
            r=requests.get(f"{api}/contents/{d}/retry_state.json",headers=h,timeout=20)
            if r.status_code!=200: return None
            st=json.loads(base64.b64decode(r.json()["content"]).decode())
        except Exception: return None
        if st.get("day")!=day: return None
        m_=(st.get("modes") or {}).get(mode) or {}
        if m_.get("persistent",0)<3 and m_.get("transient",0)<6: return None
        fp=code_fp(d)
        return f"{m_.get('persistent',0)} persistent/{m_.get('transient',0)} transient failures, code unchanged ({m_.get('last_sig','')[:80]})" if fp and fp==m_.get("code_fp") else None
    m=now.hour*60+now.minute
    nba_done=None
    if 12*60+40<=m<15*60+30 or (11*60<=m<22*60+30 and now.minute%30<5):
        nba_done=done_in("runs_done.txt","full","nba_runs_done")
    if 12*60+40<=m<15*60+30:
        if nba_done is False:
            run_=running_wf("nightly.yml","nba")
            if run_ is False: fire("nightly.yml",{"mode":"full"})
            elif run_ is None: skip("NBA full", full_done=nba_done, running=run_)
        elif nba_done is None: skip("NBA full", full_done=None)
    if 11*60<=m<22*60+30 and now.minute%30<5:   # Nov 25: every 30 min 11:00-10:30 ET, so early tips and late West games get reads right up to their lock
        run_=running_wf("nightly.yml","nba") if nba_done else None
        if nba_done and run_ is False: fire("nightly.yml",{"mode":"pretip"})
        else: skip("NBA pretip slot", full_done=nba_done, running=run_)
    snap_nba=10<=now.hour<=20 and 5<=now.minute<10   # Dec 2026: NBA + NHL snapshots now one merged job (snapshots.yml), fired once below
    # ---- NHL (added Nov 18): GitHub skips/delays the NHL schedules too, so this loop starts them on time
    weekend=now.weekday()>=5
    nhl_start=(10*60+40) if weekend else (12*60+40)
    if nhl_start<=m<16*60:
        nd=done_in("nhl/runs_done.txt","full","nhl_runs_done")
        if nd is False:
            nr=running_wf("nhl_nightly.yml","nhl"); rb=retry_blocked("nhl","full")
            if rb: skip("NHL full", retry_limit=rb)
            elif nr is False: fire("nhl_nightly.yml",{"mode":"full"})       # publish + lock
            elif nr is None: skip("NHL full", full_done=nd, running=nr)
        elif nd is None: skip("NHL full", full_done=None)
    if 16*60+15<=m<22*60 and now.minute%30<5:
        nr=running_wf("nhl_nightly.yml","nhl")
        # a pretip slot runs as FULL when today's card is not published yet, so it respects the full-mode retry limit then
        eff="pretip" if done_in("nhl/runs_done.txt","full","nhl_runs_done") else "full"; rb=retry_blocked("nhl",eff)
        if rb: skip("NHL pretip slot", mode=eff, retry_limit=rb)
        elif nr is False: fire("nhl_nightly.yml",{"mode":"pretip"})     # goalie / news updates every 30 min
        else: skip("NHL pretip slot", running=nr)
    # ---- NFL (Dec 18 2026, approved interim; replaced later by central scheduling). GitHub runs the NFL crons hours late
    # or not at all, so dispatch the SAME slots here, in US Eastern time (ZoneInfo handles DST). Dedup: the run title
    # carries the slot id; skip if that slot is queued/running/succeeded; at most 2 attempts per slot. The engine also
    # refuses a duplicate slot and its cron backups skip themselves (nfl.yml guard). Kickoff freezes stay in the engine.
    NFL_SLOTS={3:[(16,7,"thu-tnf")],5:[(10,17,"sat-preview")],6:[(10,7,"sun-lock"),(11,23,"sun-1pm-inactives"),(14,47,"sun-4pm-inactives"),(18,43,"sun-snf-inactives")],
               0:[(17,41,"mon-mnf")],1:[(8,13,"tue-grade")]}
    for hh,mm,lab in NFL_SLOTS.get(now.weekday(),[]):
        due=now.replace(hour=hh,minute=mm,second=0,microsecond=0)
        if not (due<=now<due+_dt.timedelta(minutes=40)): continue
        slot=f"{day}-{lab}"; due_u=due.astimezone(_dt.timezone.utc)
        r=gj(f"{api}/actions/workflows/nfl.yml/runs",{"created":">="+(due_u-_dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),"per_page":50},"nfl_runs")
        if not isinstance(r,dict) or "workflow_runs" not in r: skip("NFL slot",slot=slot,runs="unknown"); continue
        mine=[x for x in r["workflow_runs"] if slot in (x.get("display_title") or "")]
        if any(x["status"]!="completed" or x.get("conclusion")=="success" for x in mine): skip("NFL slot",slot=slot,state="already dispatched"); continue
        if len(mine)>=2: skip("NFL slot",slot=slot,attempts=len(mine)); continue
        fire("nfl.yml",{"slot":slot,"intended_utc":due_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "dispatched_utc":_dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    snap_nhl=10<=now.hour<=22 and 5<=now.minute<10                                                              # hourly lines for CLV
    if snap_nba or snap_nhl: fire("snapshots.yml",{"nba":str(snap_nba).lower(),"nhl":str(snap_nhl).lower()})   # same hours/windows as before

if __name__ == "__main__":
    if not SB_KEY and "--dry" not in sys.argv:
        sys.exit("SUPABASE_KEY not set")
    _status, _err = None, None
    try:
        run(dry="--dry" in sys.argv)
    except BaseException as e:
        _status, _err = "failed", _err_code(e)
        raise
    finally:
        if "--dry" not in sys.argv:
            log_run(_status, _err)
        try: kick_engine()
        except Exception as e: print("kick_engine failed", e)

