"""ALCA Telegram bot. Python 3.11+, standard library."""
import json
import os
import time
from html import escape
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

STATE = Path(__file__).with_name("alca-state.json")
BASE = "https://dynastyrewired.com/api/developer/v1/leagues/cfb27-5385379/seasons/current/"
cache = {}


class ServiceError(RuntimeError):
    pass


def diagnostic(exc):
    return str(exc) if isinstance(exc, ServiceError) else type(exc).__name__


def request(url, body=None, headers=None, *, source):
    req = Request(url, headers=headers or {})
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "ALCA-League-Bot/1.1")
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(body).encode()
    try:
        with urlopen(req, timeout=45) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            raw = exc.read(8192)
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeError):
            obj = {}
        detail = "Сервер вернул ответ без описания ошибки JSON"
        if isinstance(obj, dict):
            err = obj.get("error")
            fields = err if isinstance(err, dict) else obj
            parts = [fields.get("code"), fields.get("message"), obj.get("description"),
                     err if isinstance(err, str) else None, obj.get("requestId")]
            detail = " · ".join(str(p) for p in parts if p) or detail
        for key in ("BOT_TOKEN", "DR_API_TOKEN"):
            if os.getenv(key):
                detail = detail.replace(os.environ[key], "[скрыто]")
        raise ServiceError(f"{source} HTTP {exc.code} — {' '.join(detail.split())[:400]}") from None


def telegram(method, **params):
    result = request("https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/" + method, params,
                     source="Telegram /" + method)
    return result["result"]


def dataset(name):
    now = time.monotonic()
    if name not in cache or now - cache[name][0] >= 60:
        value = request(BASE + name, headers={"Authorization": "Bearer " + os.environ["DR_API_TOKEN"]},
                        source="Dynasty Rewired /" + name)
        cache[name] = now, value
    return cache[name][1]


def save(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE)


def team(name, state):
    icon = state["icons"].get(name.lower())
    badge = f'<tg-emoji emoji-id="{escape(str(icon))}">🏈</tg-emoji>' if icon else "🏈"
    return badge + " " + escape(name)


def week_for(data, label=""):
    for week in data["weeks"]:
        if label and week["label"].lower() in (label.lower(), "week " + label.lower()):
            return week
        if not label and week["id"] == data.get("currentWeekId"):
            return week


def schedule(week, state, remaining=False):
    lines = []
    for g in week["games"]:
        if not (g.get("homeUserControlled") or g.get("awayUserControlled")):
            continue
        final = g["status"] == "final"
        if remaining and final:
            continue
        line = team(g["awayName"], state) + " @ " + team(g["homeName"], state)
        if final and None not in (g.get("awayScore"), g.get("homeScore")):
            line += f'  <b>{g["awayScore"]}–{g["homeScore"]}</b>'
        lines.append(line)
    title = "Осталось сыграть" if remaining else "Гости @ хозяева"
    return f'<b>ALCA · {escape(week["label"])}</b>\n{title}\n\n' + ("\n".join(lines) or "Матчей участников нет.")


def send(text):
    page = ""
    for line in text.split("\n"):
        if page and len(page) + len(line) > 3800:
            telegram("sendMessage", chat_id=os.environ["ALCA_CHAT_ID"], text=page, parse_mode="HTML")
            page = ""
        page += line + "\n"
    telegram("sendMessage", chat_id=os.environ["ALCA_CHAT_ID"], text=page, parse_mode="HTML")


def advance(state):
    report = dataset("schedule")
    data = report["data"]
    week = week_for(data)
    if not week or data.get("reviewRequired") or data["state"] != "available":
        return
    key = f'{report["season"]}/{week["id"]}'
    if state.get("week") != key:
        if state.get("week"):
            send("📣 <b>Адванс!</b>\n" + schedule(week, state))
        state["week"] = key
        save(state)


def handle(message, username, state):
    text = message.get("text", "")
    if str(message.get("chat", {}).get("id")) != os.environ["ALCA_CHAT_ID"] or not text.startswith("/"):
        return
    word, *args = text.split()
    cmd, _, target = word.lower().partition("@")
    if target and target != username:
        return
    if cmd in ("/week", "/schedule", "/remaining"):
        week = week_for(dataset("schedule")["data"], " ".join(args))
        send(schedule(week, state, cmd == "/remaining") if week else "Этой недели пока нет в расписании.")
    elif cmd == "/setemoji":
        if str(message.get("from", {}).get("id")) != os.getenv("ALCA_ADMIN_ID"):
            return
        entity = next((e for e in message.get("entities", []) if e["type"] == "custom_emoji"), None)
        if entity:
            prefix = text.encode("utf-16-le")[:2 * entity["offset"]].decode("utf-16-le")
            name = prefix[len(word):].strip()
            if name:
                state["icons"][name.lower()] = entity["custom_emoji_id"]
                save(state)
                send("Сохранено: " + team(name, state))
                return
        send("Введи /setemoji Oregon и добавь кастомный эмоджи после названия команды.")
    elif cmd == "/top25":
        polls = (p for w in dataset("rankings")["data"]["weeks"] for p in w["polls"]
                 if p["poll"] == "media" and p["state"] == "available" and p.get("rows"))
        poll = max(polls, key=lambda p: p.get("capturedAt") or 0, default=None)
        if poll:
            rows = [f'{r["rank"]}. {team(r["school"], state)} {escape(r.get("record") or "")}'
                    for r in poll["rows"][:25]]
            send("<b>ALCA · Media Top 25</b>\n" + "\n".join(rows))
        else:
            send("Рейтинг пока не опубликован.")
    elif cmd in ("/start", "/help"):
        send("/week — текущая неделя\n/schedule 3 — третья неделя\n/remaining — осталось сыграть\n/top25 — медиарейтинг")


def main():
    missing = [k for k in ("BOT_TOKEN", "DR_API_TOKEN", "ALCA_CHAT_ID") if not os.getenv(k)]
    if missing:
        raise SystemExit("Заполни переменные: " + ", ".join(missing))
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"icons": {}, "offset": 0}
    username = telegram("getMe")["username"].lower()
    print("ALCA запущен: @" + username, flush=True)
    next_check = 0
    while True:
        if time.monotonic() >= next_check:
            next_check = time.monotonic() + 180
            try:
                advance(state)
            except Exception as exc:
                print("Расписание:", diagnostic(exc), flush=True)
        try:
            updates = telegram("getUpdates", offset=state["offset"], timeout=25, allowed_updates=["message"])
            for update in updates:
                try:
                    handle(update.get("message", {}), username, state)
                except Exception as exc:
                    print("Команда:", diagnostic(exc), flush=True)
                    if not diagnostic(exc).startswith("Telegram /sendMessage"):
                        send("Не удалось получить данные. Попробуй позже.")
                state["offset"] = update["update_id"] + 1
                save(state)
        except Exception as exc:
            print("Получение сообщений:", diagnostic(exc), flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()

