"""Ежедневное расписание футбольных трансляций (время МСК, UTC+3).

Берёт матчи из API-Football, оценивает популярность, выбирает набор
непересекающихся матчей с максимальной суммой баллов и шлёт в Телеграм.
Только стандартная библиотека Python, ничего устанавливать не нужно.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Moscow")
API = "https://v3.football.api-sports.io"

# ---------------- НАСТРОЙКИ (можно крутить) ----------------
SLOT = timedelta(minutes=110)  # матч занимает ~2 ч; следующий можно ставить через 1ч50
DAY_START_HOUR = 9  # с какого часа по Москве искать начало игрового дня
MIN_GAP_H = 2.5  # пауза без матчей от этого размера может закончить игровой день
MIN_DAY_H = 12  # но не раньше, чем через столько часов после первого матча
MAX_DAY_H = 24  # жёсткий потолок длины игрового дня
ODDS_LOOKUPS = 20  # для скольких топ-матчей запрашивать коэффициенты (лимит 100 запросов/сутки)
MIN_RATING = 5  # матчи ниже этого балла не ставим

# Бонусы российских матчей (добавляются к баллу лиги)
RU_BONUS = {235: 35, 237: 25, 236: 12}  # РПЛ, Кубок России, ФНЛ (id лиг в API-Football)
RU_SUPERCUP_BONUS = 25
RU_OTHER_BONUS = 6  # ПФЛ и прочие российские турниры

# Баллы лиг по id API-Football. Незнакомая лига из твоего списка стран получает 12.
LEAGUE_W = {
    2: 100, 1: 100, 4: 100, 9: 90, 15: 80,  # ЛЧ, ЧМ, Евро, Копа Америка, КЧМ
    3: 70, 848: 55, 531: 70, 5: 55,  # ЛЕ, ЛК, Суперкубок УЕФА, Лига наций
    6: 70, 7: 70, 10: 25,  # Кубок африканских наций, Кубок Азии, товарищеские
    13: 60, 11: 35, 17: 40,  # Либертадорес, Судамерикана, ЛЧ АФК
    39: 80, 140: 78, 135: 70, 78: 70, 61: 60,  # АПЛ, Ла Лига, Серия А, Бундеслига, Лига 1
    94: 40, 88: 40, 71: 45, 128: 40, 253: 35,  # Португалия, Эредивизие, Бразилия, Аргентина, МЛС
    307: 40, 262: 35, 98: 20, 292: 20, 169: 15,  # Саудовская, Мексика, Япония, Корея, Китай
    45: 50, 48: 35, 143: 45, 137: 40, 81: 40, 66: 35,  # кубки Англии, Испании, Италии, Германии, Франции
    40: 30, 136: 22, 141: 22, 79: 25, 62: 20,  # вторые дивизионы топ-стран
    235: 40, 236: 15, 237: 20,  # РПЛ, ФНЛ, Кубок России
}

# Слова в названии лиги, которые исключаем (женский, молодёжный футбол)
EXCLUDE = ("women", "u17", "u18", "u19", "u20", "u21", "u23", "youth", "reserve", "futsal")

# Команды, дающие бонус к баллу (подстрока в названии, в нижнем регистре)
ELITE_SUB = (
    "real madrid", "barcelona", "manchester city", "manchester united", "liverpool", "arsenal",
    "chelsea", "tottenham", "bayern", "borussia dortmund", "paris saint", "juventus",
    "ac milan", "napoli", "atletico madrid", "bayer leverkusen", "benfica", "porto",
)
ELITE_EXACT = ("inter",)
RU_TOP = ("zenit", "spartak moscow", "cska moscow", "dynamo moscow", "krasnodar", "lokomotiv moscow")
NATIONAL = (
    "brazil", "argentina", "france", "england", "germany", "spain", "portugal",
    "italy", "netherlands", "russia", "croatia", "belgium", "uruguay",
)

# Страны из твоего списка (как их называет API-Football), плюс международные турниры (World)
COUNTRIES_RAW = """
World Russia Australia Austria Azerbaijan Albania Algeria England Belgium Bulgaria Bolivia
Bosnia-and-Herzegovina Brazil Hungary Venezuela Vietnam Ghana Guatemala Germany Honduras Greece
Georgia Denmark Egypt Israel India Indonesia Iraq Iran Ireland Iceland Spain Italy Kazakhstan
Canada Qatar Cyprus China Colombia Costa-Rica Kuwait Latvia Lithuania Luxembourg Malaysia Morocco
Mexico Moldova Nigeria Netherlands New-Zealand Norway United-Arab-Emirates Panama Paraguay Peru
Poland Portugal Romania El-Salvador Saudi-Arabia Northern-Ireland North-Macedonia Serbia Singapore
Slovakia Slovenia USA Thailand Tanzania Tunisia Turkey Uzbekistan Ukraine Uruguay Wales
Faroe-Islands Finland France Croatia Montenegro Czech-Republic Chile Switzerland Sweden Scotland
Ecuador Estonia South-Africa South-Korea Japan
"""


def norm(s):
    return s.lower().replace("-", "").replace(" ", "")


COUNTRIES = {norm(c) for c in COUNTRIES_RAW.split()}


class ApiError(RuntimeError):
    """Ошибка, возвращённая API-Football."""


# ---------------- API ----------------
def api(path, params):
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"x-apisports-key": os.environ["API_FOOTBALL_KEY"]})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    errors = data.get("errors")
    if errors:
        if isinstance(errors, dict):
            msg = "; ".join(f"{k}: {v}" for k, v in errors.items())
        elif isinstance(errors, list):
            msg = "; ".join(str(e) for e in errors)
        else:
            msg = str(errors)
        raise ApiError(msg)
    return data.get("response", [])


def team_bonus(name, country):
    name = name.lower()
    if name in ELITE_EXACT or any(k in name for k in ELITE_SUB):
        return 12
    if any(k in name for k in RU_TOP):
        return 8
    if country == "world" and name in NATIONAL:
        return 12
    return 0


def rating(f):
    """Балл популярности матча или None, если матч не из нашего списка."""
    lg = f["league"]
    name = (lg["name"] or "").lower()
    country = norm(lg["country"] or "")
    if country not in COUNTRIES or any(w in name for w in EXCLUDE):
        return None
    w = LEAGUE_W.get(lg["id"])
    if w is None:
        w = 8 if "friendlies" in name else (25 if country == "world" else 12)
    if country == "russia":
        if lg["id"] in RU_BONUS:
            w += RU_BONUS[lg["id"]]
        elif "super cup" in name:
            w += RU_SUPERCUP_BONUS
        else:
            w += RU_OTHER_BONUS
    for side in ("home", "away"):
        w += team_bonus(f["teams"][side]["name"], country)
    return w


def odds_bonus(fixture_id):
    """До +8 баллов за равный по силам матч (по коэффициентам Bet365). Нет данных -> 0."""
    try:
        r = api("/odds", {"fixture": fixture_id, "bookmaker": 8})
        bets = r[0]["bookmakers"][0]["bets"]
        values = next(b for b in bets if b["id"] == 1)["values"]
        o = {v["value"]: float(v["odd"]) for v in values}
        ph, pd, pa = 1 / o["Home"], 1 / o["Draw"], 1 / o["Away"]
        return 8 * (1 - abs(ph - pa) / (ph + pd + pa))
    except Exception:
        return 0.0


# ---------------- Логика выбора ----------------
def cut_game_day(items):
    """Игровой день: от первого матча до самой ранней достаточно длинной паузы."""
    items = sorted(items, key=lambda x: x["start"])
    if not items:
        return []
    first = items[0]["start"]
    max_end = first + SLOT
    for it in items[1:]:
        since = (it["start"] - first).total_seconds() / 3600
        gap = (it["start"] - max_end).total_seconds() / 3600
        if since >= MAX_DAY_H or (since >= MIN_DAY_H and gap >= MIN_GAP_H):
            return [x for x in items if x["start"] < it["start"]]
        max_end = max(max_end, it["start"] + SLOT)
    return items


def pick(items):
    """Набор непересекающихся матчей с максимальной суммой баллов."""
    items = sorted(items, key=lambda x: x["start"])
    starts = [x["start"] for x in items]
    prev = [bisect_right(starts, s - SLOT) for s in starts]
    dp = [0.0] * (len(items) + 1)
    for i, it in enumerate(items):
        dp[i + 1] = max(dp[i], dp[prev[i]] + it["rating"])
    res, i = [], len(items)
    while i > 0:
        if dp[i] == dp[i - 1]:
            i -= 1
        else:
            res.append(items[i - 1])
            i = prev[i - 1]
    return res[::-1]


# ---------------- Телеграм ----------------
def tg(method, **params):
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{method}"
    with urllib.request.urlopen(url, urllib.parse.urlencode(params).encode(), timeout=30) as r:
        return json.load(r)


def chat_id():
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if cid:
        return cid
    updates = tg("getUpdates").get("result", [])
    ids = [u["message"]["chat"]["id"] for u in updates if "message" in u]
    if not ids:
        raise SystemExit("Нет TELEGRAM_CHAT_ID: напиши боту /start и задай секрет.")
    return str(ids[-1])


def main():
    now = datetime.now(TZ)
    start = now.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    raw = []
    try:
        for d in (start.date(), start.date() + timedelta(days=1)):
            raw += api("/fixtures", {"date": d.isoformat(), "timezone": "Europe/Moscow"})
    except (ApiError, urllib.error.URLError, json.JSONDecodeError) as err:
        msg = f"⚠️ Ошибка API-Football: {err}"
        print(msg)
        tg("sendMessage", chat_id=chat_id(), text=msg)
        raise SystemExit(1)

    skip = {"PST", "CANC", "ABD", "AWD", "WO", "SUSP"}
    items = []
    for f in raw:
        ko = datetime.fromisoformat(f["fixture"]["date"]).astimezone(TZ)
        r = rating(f)
        if r is None or f["fixture"]["status"]["short"] in skip:
            continue
        if not (start <= ko < start + timedelta(hours=MAX_DAY_H + 6)):
            continue
        items.append({
            "id": f["fixture"]["id"],
            "start": ko,
            "rating": r,
            "title": f"{f['teams']['home']['name']} — {f['teams']['away']['name']}",
            "league": f["league"]["name"],
        })

    day = cut_game_day(items)
    for it in sorted(day, key=lambda x: -x["rating"])[:ODDS_LOOKUPS]:
        it["rating"] += odds_bonus(it["id"])
    chosen = pick([x for x in day if x["rating"] >= MIN_RATING])

    if chosen:
        lines = [f"{c['start']:%H:%M} {c['title']} ({c['league']})" for c in chosen]
        head = f"Футбол на игровой день, МСК ({chosen[0]['start']:%d.%m}):\n"
        text = head + "\n".join(lines)
    else:
        text = "На ближайший игровой день подходящих матчей не нашлось."
    print(text)
    tg("sendMessage", chat_id=chat_id(), text=text)


if __name__ == "__main__":
    main()
