import csv, json, math, os, re, threading, time, unicodedata
import urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta

# ================= НАСТРОЙКИ (из Secrets GitHub) =================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = int(os.environ.get("CHAT_ID", "0"))
# =================================================================

MSK = timezone(timedelta(hours=3))
POLL_SEC = 60
REFRESH_COOLDOWN = 480

TARGET_EDGE = 0.05
MAX_REM_MIN = 6.0
MIN_REM_MIN_NO_EN = 2.0
MIN_REM_MIN = 0.5
SURGE_SHOTS_MIN = 4.0

EMP_TIME_BASE = {"0_2": 0.238, "2_4": 0.328, "4_6": 0.521}
EMP_EN_PROB = 0.648
EMP_TRIGGER_MULT = {"pp": 0.958, "surge": 0.963, "pp_surge": 1.007}
EMP_GOALS_MULT = {0: 1.095, 1: 1.041, 2: 0.929}

MELBET_FEED_URLS = [
    "https://melbet.com/service-api/LiveFeed/Get1x2_VZip?sports=2&count=100&lng=en&mode=4&getEmpty=true",
    "https://1xbet.com/service-api/LiveFeed/Get1x2_VZip?sports=2&count=100&lng=en&mode=4&getEmpty=true",
]
MELBET_GAMEZIP_URL = (
    "https://melbet.com/service-api/LiveFeed/GetGameZip?id={mid}"
    "&lng=en&isSubGames=true&GroupEvents=true&countevents=250&grMode=4&marketType=1"
)

LOG_FILE = "nhl_v72_melbet_log.csv"

LAST_UPDATE_ID = 0
GAME_MEMORY = {}
PBP_CACHE = {"ts": 0, "gid": None, "data": None}
MELBET_CACHE = {"ts": 0, "events": []}

def tg_api(method, payload):
    if not TELEGRAM_TOKEN: return None
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/{method}"
        data = urllib.parse.urlencode(payload).encode()
        req = urllib.request.Request(url, data=data)
        resp = urllib.request.urlopen(req, timeout=15).read().decode("utf-8")
        return json.loads(resp)
    except Exception as e:
        print(f"Ошибка Telegram ({method}):", e)
        return None

def send_tg(text, reply_markup=None):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        print("⚠️ Не вписаны TELEGRAM_TOKEN или CHAT_ID в Secrets")
        return
    chunks = [text[i:i + 3800] for i in range(0, len(text), 3800)] or [""]
    for chunk in chunks:
        payload = {"chat_id": CHAT_ID, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        tg_api("sendMessage", payload)

def answer_callback(cb_id):
    tg_api("answerCallbackQuery", {"callback_query_id": cb_id})

def get_updates():
    global LAST_UPDATE_ID
    if not TELEGRAM_TOKEN: return []
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates?offset={LAST_UPDATE_ID}&timeout=10"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        res = []
        for upd in data.get("result", []):
            LAST_UPDATE_ID = max(LAST_UPDATE_ID, upd["update_id"] + 1)
            res.append(upd)
        return res
    except Exception as e:
        print("Ошибка getUpdates:", e)
        time.sleep(2)
        return []

def get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def get_nhl_games():
    try:
        data = get_json("https://api-web.nhle.com/v1/schedule/now")
    except Exception as e:
        print("NHL schedule ошибка:", e)
        return []
    games = []
    if "games" in data: games.extend(data["games"])
    for week in data.get("gameWeek", []): games.extend(week.get("games", []))
    uniq = {g["id"]: g for g in games if "id" in g}
    return list(uniq.values())

def team_full_name(team):
    place = (team.get("placeName") or {}).get("default", "")
    common = (team.get("commonName") or {}).get("default", "")
    return f"{place} {common}" if place and common else team.get("abbrev", "?")

def parse_time_to_sec(t):
    try: mm, ss = str(t).split(":"); return int(mm) * 60 + int(ss)
    except: return 0

def get_pbp_cached(game_id, force=False):
    now = time.time()
    if not force and PBP_CACHE["gid"] == game_id and now - PBP_CACHE["ts"] < 25:
        return PBP_CACHE["data"]
    try:
        data = get_json(f"https://api-web.nhle.com/v1/gamecenter/{game_id}/play-by-play")
        PBP_CACHE["gid"] = game_id; PBP_CACHE["ts"] = now; PBP_CACHE["data"] = data
        return data
    except Exception as e:
        print(f"PBP ошибка ({game_id}):", e)
        return PBP_CACHE["data"] if PBP_CACHE["gid"] == game_id else {"plays": []}

def get_remaining_minutes_nhl(clock, last_t):
    if clock and clock.get("secondsRemaining") is not None:
        return max(0.1, clock["secondsRemaining"] / 60.0)
    if clock and clock.get("timeRemaining"):
        try:
            mm, ss = clock["timeRemaining"].split(":")
            return max(0.1, int(mm) + int(ss) / 60.0)
        except: pass
    return max(0.1, 20.0 - parse_time_to_sec(last_t) / 60.0)

def get_game_live_details(game_id, home_team_id, away_team_id, target_period):
    data = get_pbp_cached(game_id)
    period_plays = [p for p in data.get("plays", []) if p.get("periodDescriptor", {}).get("number", 0) == target_period]
    last_t_sec = 0; last_t_str = "00:00"
    for p in period_plays:
        t_sec = parse_time_to_sec(p.get("timeInPeriod", "00:00"))
        if t_sec > last_t_sec: last_t_sec = t_sec; last_t_str = p.get("timeInPeriod", "00:00")
    recent_threshold = max(0, last_t_sec - 240)

    goals_p = shots_p = shots_recent = 0.0
    goals_home_p = goals_away_p = 0
    shots_home = shots_away = 0.0
    latest_sc = latest_penalty = last_goal_time = last_goal_team = None

    for p in period_plays:
        typ = p.get("typeDescKey", ""); t_str = p.get("timeInPeriod", "00:00")
        t_sec = parse_time_to_sec(t_str); details = p.get("details") or {}
        owner = p.get("eventOwnerTeamId") or details.get("eventOwnerTeamId")
        sc = p.get("situationCode") or details.get("situationCode")
        if sc is not None: latest_sc = str(sc)

        if typ == "goal":
            goals_p += 1; last_goal_time = t_str
            if owner == home_team_id: goals_home_p += 1; last_goal_team = "home"
            elif owner == away_team_id: goals_away_p += 1; last_goal_team = "away"
        elif typ == "shot-on-goal":
            shots_p += 1.0
            if owner == home_team_id: shots_home += 1.0
            elif owner == away_team_id: shots_away += 1.0
            if t_sec >= recent_threshold: shots_recent += 1.0
        elif typ == "missed-shot":
            shots_p += 0.5
            if owner == home_team_id: shots_home += 0.5
            elif owner == away_team_id: shots_away += 0.5
            if t_sec >= recent_threshold: shots_recent += 0.5
        elif typ == "blocked-shot":
            shots_p += 0.2
        if typ == "penalty":
            try: dur = int(details.get("duration", 2))
            except: dur = 2
            who = "home" if owner == home_team_id else ("away" if owner == away_team_id else "?")
            latest_penalty = {"event_id": p.get("eventId"), "team": who, "duration": dur,
                              "desc": details.get("descKey") or "penalty", "time": t_str}

    pp_team = None; pp_desc = ""; empty_net = None
    if latest_sc and len(latest_sc) == 4:
        ag, ask, hsk, hg = latest_sc[0], int(latest_sc[1]), int(latest_sc[2]), latest_sc[3]
        if ag == "1" and hg == "1":
            if hsk > ask: pp_team = "home"; pp_desc = f"{hsk} на {ask}"
            elif ask > hsk: pp_team = "away"; pp_desc = f"{ask} на {hsk}"
        if hg == "0": empty_net = "home"
        elif ag == "0": empty_net = "away"

    return {"goals_p": int(goals_p), "goals_home_p": goals_home_p, "goals_away_p": goals_away_p,
            "shots_p": round(shots_p, 1), "shots_home": round(shots_home, 1),
            "shots_away": round(shots_away, 1), "shots_last_4m": round(shots_recent, 1),
            "last_t": last_t_str, "pp_team": pp_team, "pp_desc": pp_desc,
            "empty_net": empty_net, "latest_penalty": latest_penalty,
            "last_goal_time": last_goal_time, "last_goal_team": last_goal_team}

def fetch_melbet_hockey(force=False):
    now = time.time()
    if not force and MELBET_CACHE["events"] and now - MELBET_CACHE["ts"] < 45:
        return MELBET_CACHE["events"]
    for url in MELBET_FEED_URLS:
        try:
            data = get_json(url, timeout=20)
            events = data.get("Value") or []
            MELBET_CACHE["events"] = events
            MELBET_CACHE["ts"] = now
            return events
        except Exception as e:
            print("Melbet fetch ошибка:", e)
    return MELBET_CACHE["events"]

def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()

def team_matches_melbet(odds_name, nhl_team, full_name):
    o, f = norm(odds_name), norm(full_name)
    if not o: return False
    if o == f or f in o or o in f: return True
    place = norm((nhl_team.get("placeName") or {}).get("default", ""))
    common = norm((nhl_team.get("commonName") or {}).get("default", ""))
    if place and common and place in o and common in o: return True
    abbr = norm(nhl_team.get("abbrev", ""))
    return len(abbr) == 3 and abbr in o.split()

def find_melbet_event(nhl_game, melbet_events):
    home = nhl_game.get("homeTeam", {}); away = nhl_game.get("awayTeam", {})
    hf, af = team_full_name(home), team_full_name(away)
    for ev in melbet_events:
        o1 = ev.get("O1") or ""; o2 = ev.get("O2") or ""
        if team_matches_melbet(o1, home, hf) and team_matches_melbet(o2, away, af):
            return ev
    return None

def iter_outcome_dicts(obj):
    if isinstance(obj, dict):
        if "C" in obj and ("T" in obj or "P" in obj):
            yield obj
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from iter_outcome_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                yield from iter_outcome_dicts(v)

def period_matches(pn_str, target_period):
    s = (pn_str or "").lower()
    if target_period == 1: return ("1st" in s) or ("1st period" in s)
    if target_period == 2: return ("2nd" in s) or ("2nd period" in s)
    if target_period == 3: return ("3rd" in s) or ("3rd period" in s)
    return False

def extract_period_total_from_gamezip(val, target_period, target_line):
    sg_list = val.get("SG") or []
    for sg in sg_list:
        pn_sg = sg.get("PN") or sg.get("Name") or ""
        for ge in sg.get("GE") or []:
            pn_ge = ge.get("PN") or pn_sg
            if not period_matches(pn_ge, target_period): continue
            if ge.get("G") != 17: continue
            k_over = k_under = None
            for out in iter_outcome_dicts(ge.get("E")):
                try:
                    p_val = float(out.get("P")) if out.get("P") is not None else None
                    c_val = float(out.get("C")) if out.get("C") is not None else None
                except: continue
                if p_val is None or c_val is None: continue
                if abs(p_val - target_line) > 1e-6: continue
                t = out.get("T")
                if t == 9: k_over = c_val if k_over is None else max(k_over, c_val)
                elif t == 10: k_under = c_val if k_under is None else max(k_under, c_val)
            if k_over is not None: return k_over, k_under
    return None, None

def get_melbet_period_total_odds(melbet_event, target_period, target_line):
    mid = melbet_event.get("I")
    if not mid: return None, None
    try:
        gz = get_json(MELBET_GAMEZIP_URL.format(mid=mid), timeout=20)
        val = gz.get("Value") or {}
        return extract_period_total_from_gamezip(val, target_period, target_line)
    except Exception as e:
        print(f"GetGameZip ошибка (id={mid}):", e)
        return None, None

def empirical_next_goal_prob(rem_min, has_pp, has_surge, has_en, goals_p):
    if has_en:
        p = EMP_EN_PROB
    else:
        if rem_min <= 2.0: base = EMP_TIME_BASE["0_2"]
        elif rem_min <= 4.0: base = EMP_TIME_BASE["2_4"]
        else: base = EMP_TIME_BASE["4_6"]
        if has_pp and has_surge: t_mult = EMP_TRIGGER_MULT["pp_surge"]
        elif has_pp: t_mult = EMP_TRIGGER_MULT["pp"]
        elif has_surge: t_mult = EMP_TRIGGER_MULT["surge"]
        else: t_mult = 1.0
        g_bucket = 0 if goals_p <= 0 else (1 if goals_p == 1 else 2)
        p = base * t_mult * EMP_GOALS_MULT[g_bucket]
    return max(0.08, min(0.82, p))

def required_min_k(p, edge=TARGET_EDGE):
    return (1.0 + edge) / max(0.01, p)

def log_row(row):
    try:
        fieldnames = [
            "ts", "match", "period", "rem_min", "goals_p", "trigger",
            "p_emp", "target_line", "mel_k_over", "mel_k_under",
            "ev_over", "ev_under", "min_k_needed", "verdict", "sent"
        ]
        exists = os.path.exists(LOG_FILE)
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, restval="", extrasaction="ignore")
            if not exists: w.writeheader()
            w.writerow(row)
    except Exception as e:
        print("Лог ошибка:", e)

def analyze_nhl_game_auto(g, melbet_events):
    gid = str(g["id"])
    state = g.get("gameState", "")
    mem = GAME_MEMORY.setdefault(gid, {})
    now = time.time()

    if state in ("OFF", "FINAL"):
        if mem.get("was_live") and not mem.get("final_sent"):
            mem["final_sent"] = True
            hg = int(g.get("homeTeam", {}).get("score", 0) or 0)
            ag = int(g.get("awayTeam", {}).get("score", 0) or 0)
            ha = g.get("homeTeam", {}).get("abbrev", "?")
            aa = g.get("awayTeam", {}).get("abbrev", "?")
            match = f"{team_full_name(g.get('awayTeam', {}))} — {team_full_name(g.get('homeTeam', {}))}"
            send_tg(f"🏁 <b>МАТЧ ЗАВЕРШЁН</b>\n🏒 {match}\nИтог: <b>{aa} {ag}:{hg} {ha}</b>")
        return

    if state not in ("LIVE", "CRIT"): return
    mem["was_live"] = True
    cur_p = g.get("periodDescriptor", {}).get("number", 1)
    clock = g.get("clock") or {}
    inter = bool(clock.get("inIntermission"))
    if inter or cur_p not in (1, 2, 3): return

    ha, aa = g.get("homeTeam", {}).get("abbrev", "?"), g.get("awayTeam", {}).get("abbrev", "?")
    home_id, away_id = g.get("homeTeam", {}).get("id"), g.get("awayTeam", {}).get("id")
    match = f"{team_full_name(g.get('awayTeam', {}))} — {team_full_name(g.get('homeTeam', {}))}"

    details = get_game_live_details(gid, home_id, away_id, cur_p)
    rem_min = get_remaining_minutes_nhl(clock, details["last_t"])
    if rem_min < MIN_REM_MIN or rem_min > MAX_REM_MIN: return

    has_pp = bool(details["pp_team"])
    has_en = bool(details["empty_net"])
    has_surge = details["shots_last_4m"] >= SURGE_SHOTS_MIN

    if rem_min <= MIN_REM_MIN_NO_EN and not has_en: return
    if not (has_pp or has_en or has_surge): return

    goals_p = details["goals_p"]
    target_line = goals_p + 0.5
    p_emp = empirical_next_goal_prob(rem_min, has_pp, has_surge, has_en, goals_p)
    min_k_needed = required_min_k(p_emp)

    trigger_parts = []
    if has_en: trigger_parts.append("EN")
    if has_pp: trigger_parts.append("PP")
    if has_surge: trigger_parts.append(f"S{details['shots_last_4m']:.0f}")
    trigger = "+".join(trigger_parts)

    mev = find_melbet_event(g, melbet_events)
    k_over = k_under = None
    if mev:
        k_over, k_under = get_melbet_period_total_odds(mev, cur_p, target_line)

    ev_over = ev_under = None
    verdict = "NO_MELBET_ODDS"
    sent = False

    if k_over is not None:
        ev_over = p_emp * k_over - 1.0
        ev_under = (1.0 - p_emp) * k_under - 1.0 if k_under else None
        if ev_over >= TARGET_EDGE:
            verdict = "BET_TB"
            adv_key = f"auto:{gid}:{cur_p}:{target_line}"
            if now - mem.get(adv_key, 0) >= REFRESH_COOLDOWN:
                mem[adv_key] = now
                sent = True
                send_tg(
                    f"🔥 <b>АВТО-СИГНАЛ МЕЛБЕТ!</b>\n"
                    f"🏒 <b>{match}</b> | {cur_p}-й период\n"
                    f"Счёт в периоде: {goals_p} | Осталось ~{rem_min:.1f} мин\n"
                    f"⚡ Триггер: <b>{trigger}</b>\n\n"
                    f"🎯 Ставка: <b>ТБ {target_line} ({cur_p}-й период)</b>\n"
                    f"💰 Кэф МЕЛБЕТа: <b>{k_over:.2f}</b>\n"
                    f"📈 Вероятность (бэктест): <b>{p_emp*100:.0f}%</b>\n"
                    f"🔥 EV: <b>{ev_over:+.2f} (≥ +5%)</b>\n"
                    f"📍 МЕЛБЕТ: Тотал → {cur_p}-й период → Больше ({target_line})\n"
                    f"18+ | Аналитика БК"
                )
        elif ev_over > 0: verdict = "LOW_EV_WATCH"
        else: verdict = "NO_VALUE"

    log_row({
        "ts": int(now), "match": match, "period": cur_p,
        "rem_min": round(rem_min, 1), "goals_p": goals_p, "trigger": trigger,
        "p_emp": round(p_emp, 3), "target_line": target_line,
        "mel_k_over": k_over or "", "mel_k_under": k_under or "",
        "ev_over": round(ev_over, 3) if ev_over is not None else "",
        "ev_under": round(ev_under, 3) if ev_under is not None else "",
        "min_k_needed": round(min_k_needed, 2), "verdict": verdict, "sent": sent
    })

def handle_text(text):
    if text.startswith("/start"):
        send_tg("🏒 <b>NHL Monitor (GitHub Cloud)</b>\nРаботает автономно 24/7.\n18+")
        return
    if text.startswith("/live"):
        games = get_nhl_games()
        live = [g for g in games if g.get("gameState") in ("LIVE", "CRIT")]
        melbet_events = fetch_melbet_hockey(force=True)
        for g in live:
            analyze_nhl_game_auto(g, melbet_events)
        send_tg(f"Live НХЛ: {len(live)}")
        return

def handle_callback(cb):
    answer_callback(cb["id"])

def telegram_worker():
    while True:
        for upd in get_updates():
            if "callback_query" in upd: handle_callback(upd["callback_query"])
            elif "message" in upd:
                text = (upd["message"].get("text") or "").strip()
                if text: handle_text(text)
        time.sleep(2)

def main():
    send_tg("✅ <b>NHL Monitor запущен в GitHub Actions!</b>\n18+")
    threading.Thread(target=telegram_worker, daemon=True).start()
    while True:
        try:
            games = get_nhl_games()
            live = [g for g in games if g.get("gameState") in ("LIVE", "CRIT")]
            print(f"[{datetime.now(MSK).strftime('%H:%M')}] NHL live: {len(live)}")
            if live:
                melbet_events = fetch_melbet_hockey(force=False)
                print(f"  Melbet hockey events: {len(melbet_events)}")
                for g in live:
                    analyze_nhl_game_auto(g, melbet_events)
        except Exception as e:
            print("Ошибка цикла:", e)
        time.sleep(POLL_SEC)

if __name__ == "__main__":
    main()
