"""Ежедневное расписание футбольных трансляций (время МСК, UTC+3).

Берёт матчи из football-data.org (API v4), оценивает популярность, выбирает набор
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
API = "https://api.football-data.org/v4"

# ---------------- НАСТРОЙКИ (можно крутить) ----------------
SLOT = timedelta(minutes=110)  # матч занимает ~2 ч; следующий можно ставить через 1ч50
DAY_START_HOUR = 9  # с какого часа по Москве искать начало игрового дня
MIN_GAP_H = 2.5  # пауза без матчей от этого размера может закончить игровой день
MIN_DAY_H = 12  # но не раньше, чем через столько часов после первого матча
MAX_DAY_H = 24  # жёсткий потолок длины игрового дня
MIN_RATING = 5  # матчи ниже этого балла не ставим

# Баллы турниров по коду football-data.org (12 бесплатных турниров + запасной вес 12).
LEAGUE_W = {
    "WC": 100,   # Чемпионат мира
    "EC": 100,   # Чемпионат Европы
    "CL": 100,   # Лига чемпионов УЕФА
    "PL": 80,    # АПЛ
    "PD": 78,    # Ла Лига
    "SA": 70,    # Серия А
    "BL1": 70,   # Бундеслига
    "FL1": 60,   # Лига 1
    "BSA": 45,   # Серия А (Бразилия)
    "DED": 40,   # Эредивизие
    "PPL": 40,   # Примейра-лига (Португалия)
    "ELC": 30,   # Чемпионшип (Англия)
}

# Команды, дающие бонус к баллу (подстрока в названии, в нижнем регистре)
ELITE_SUB = (
    "real madrid", "barcelona", "manchester city", "manchester united", "liverpool", "arsenal",
    "chelsea", "tottenham", "bayern", "borussia dortmund", "paris saint", "juventus",
    "ac milan", "napoli", "atletico madrid", "atlético de madrid", "bayer leverkusen", "benfica", "porto",
)
ELITE_EXACT = ("inter", "fc internazionale milano")
NATIONAL = (
    "brazil", "argentina", "france", "england", "germany", "spain", "portugal",
    "italy", "netherlands", "russia", "croatia", "belgium", "uruguay",
)


class ApiError(RuntimeError):
    """Ошибка, возвращённая football-data.org."""


def api_token():
    token = (os.environ.get("FOOTBALL_DATA_TOKEN") or os.environ.get("API_FOOTBALL_KEY") or "").strip()
    if not token:
        raise ApiError("Не задан токен FOOTBALL_DATA_TOKEN (или API_FOOTBALL_KEY).")
    return token


# ---------------- API ----------------
def api(path, params):
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Auth-Token": api_token()})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(body).get("message") or body
        except json.JSONDecodeError:
            detail = body or str(err)
        raise ApiError(f"HTTP {err.code}: {detail}") from err


def team_bonus(name, area_name):
    name = (name or "").lower()
    if name in ELITE_EXACT or any(k in name for k in ELITE_SUB):
        return 12
    if area_name == "world" and name in NATIONAL:
        return 12
    return 0


def rating(m):
    """Балл популярности матча."""
    comp = m.get("competition") or {}
    area_name = ((m.get("area") or {}).get("name") or "").lower()
    w = LEAGUE_W.get(comp.get("code"), 12)
    for side in ("homeTeam", "awayTeam"):
        team = m.get(side) or {}
        w += team_bonus(team.get("name") or team.get("shortName"), area_name)
    return w


def odds_bonus(m):
    """До +8 баллов за равный по силам матч (если коэффициенты пришли в ответе). Нет данных -> 0."""
    try:
        o = m.get("odds") or {}
        ph, pd, pa = 1 / float(o["homeWin"]), 1 / float(o["draw"]), 1 / float(o["awayWin"])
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
    date_from = (start.date() - timedelta(days=1)).isoformat()
    date_to = (start.date() + timedelta(days=2)).isoformat()

    try:
        data = api("/matches", {"dateFrom": date_from, "dateTo": date_to})
    except (ApiError, urllib.error.URLError, json.JSONDecodeError) as err:
        msg = f"⚠️ Ошибка football-data.org: {err}"
        print(msg)
        tg("sendMessage", chat_id=chat_id(), text=msg)
        raise SystemExit(1)

    skip = {"POSTPONED", "CANCELLED", "SUSPENDED", "AWARDED"}
    items = []
    for m in data.get("matches", []):
        if m.get("status") in skip:
            continue
        ko = datetime.fromisoformat(m["utcDate"]).astimezone(TZ)
        if not (start <= ko < start + timedelta(hours=MAX_DAY_H + 6)):
            continue
        home = (m.get("homeTeam") or {}).get("shortName") or (m.get("homeTeam") or {}).get("name") or "?"
        away = (m.get("awayTeam") or {}).get("shortName") or (m.get("awayTeam") or {}).get("name") or "?"
        comp = (m.get("competition") or {}).get("name") or ""
        items.append({
            "id": m["id"],
            "start": ko,
            "rating": rating(m) + odds_bonus(m),
            "title": f"{home} — {away}",
            "league": comp,
        })

    day = cut_game_day(items)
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
