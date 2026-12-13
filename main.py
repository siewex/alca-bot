"""ALCA Telegram bot. Python 3.11+, standard library."""
import gzip
import re
import uuid
from urllib.parse import quote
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


def send(text, chat=None):
    chat = chat or os.environ['ALCA_CHAT_ID']
    page = ""
    for line in text.split("\n"):
        if page and len(page) + len(line) > 3800:
            telegram("sendMessage", chat_id=chat, text=page, parse_mode="HTML")
            page = ""
        page += line + "\n"
    telegram("sendMessage", chat_id=chat, text=page, parse_mode="HTML")


def finals(week):
    return [g for g in week["games"] if g["status"] == "final"
            and (g.get("homeUserControlled") or g.get("awayUserControlled"))
            and None not in (g.get("awayScore"), g.get("homeScore"))]


def recap(chat, state, season, week, games, auto=False):
    from cards import publish, render
    delivered = state.setdefault("published_cards", []) if auto else []
    waiting = []
    ready = {}
    for game in games:
        key = f'{season}/{game["gameId"]}'
        if key in delivered:
            continue
        try:
            path = f'/seasons/{season}/box-scores/' + quote(str(game["gameId"]), safe="")
            box = league_api(path)["data"]
        except ServiceError as exc:
            if " HTTP 404 " not in str(exc):
                raise
            box = {}
        if not box.get("players"):
            waiting.append(game)
            continue
        ready[key] = render(game, box, week, season, state, telegram)
    caption = f'ALCA · {season} · {week["label"]}'
    keys = list(ready)
    for start in range(0, len(keys), 10):
        batch = keys[start:start+10]
        publish(chat, [ready[k] for k in batch], caption)
        if auto:
            delivered.extend(batch)
            save(state)
    if waiting and not auto:
        scores = [f'{escape(g["awayName"])} {g["awayScore"]}–{g["homeScore"]} {escape(g["homeName"])}'
                  for g in waiting]
        send("Ждём статистику игроков\n" + "\n".join(scores), chat)
    return bool(waiting)


def manual_cards(cmd, args, chat, state):
    snapshot = dataset("schedule")
    data = snapshot["data"]
    if data.get("reviewRequired"):
        return send("Лига проверяет результаты. Повтори запрос позже.", chat)
    query = " ".join(args)
    if cmd == "/card":
        for week in data["weeks"]:
            for game in week["games"]:
                if str(game["gameId"]) == query and game["status"] == "final" and None not in (
                        game.get("awayScore"), game.get("homeScore")):
                    return recap(chat, state, snapshot["season"], week, [game])
        return send("Укажи ID завершённой игры из /games.", chat)
    if query:
        week = week_for(data, query)
    else:
        current = week_for(data)
        weeks = data["weeks"]
        before = weeks[:weeks.index(current)] if current else weeks
        week = next((w for w in reversed(before) if finals(w)), None)
    if not week or not finals(week):
        return send("Завершённых матчей участников пока нет. Пример запроса /recap 3", chat)
    recap(chat, state, snapshot["season"], week, finals(week))


def advance(state):
    report = dataset("schedule")
    data = report["data"]
    if data.get("reviewRequired") or data["state"] != "available":
        return
    week = week_for(data)
    season = report["season"]
    previous = state.get("week")
    key = f'{season}/{week["id"]}' if week else None
    now = time.time()
    if key and previous != key:
        if previous:
            send("📣 <b>Адванс!</b>\n" + schedule(week, state))
            state.setdefault("recaps", {})[previous] = {"created": now, "next": now}
        state["week"] = key
        save(state)
    for old_key, job in list(state.get("recaps", {}).items()):
        if now < job["next"]:
            continue
        old_year, old_id = old_key.split("/",1)
        job["next"] = now + min(3600, 300 * 2 ** min(job.get("attempt", 0), 4))
        job["attempt"] = job.get("attempt", 0) + 1
        save(state)
        if now - job["created"] > 86400:
            print("Истекло ожидание бокс-скоров", old_key, flush=True)
            del state["recaps"][old_key]
            save(state)
            continue
        source = data if old_year == str(season) else league_api(f"/seasons/{old_year}/schedule")["data"]
        if source.get("reviewRequired") or source.get("state") != "available":
            continue
        old = next((w for w in source["weeks"] if str(w["id"]) == old_id), None)
        if not old:
            continue
        pending = recap(os.environ["ALCA_CHAT_ID"], state, old_year, old, finals(old), auto=True)
        unfinished = any((g.get("homeUserControlled") or g.get("awayUserControlled"))
                         and g["status"] != "final" for g in old["games"])
        if not pending and not unfinished and job["attempt"] >= 2:
            del state["recaps"][old_key]
            save(state)



COMMANDS = {
    "recap": "Карточки прошлой недели или /recap 3",
    "card": "Карточка матча · /card ID из /games",
    "help": "Справка и примеры команд", "week": "Матчи участников текущей недели",
    "schedule": "Расписание · /schedule 3", "remaining": "Осталось сыграть",
    "top25": "Рейтинг · media, coaches или playoff", "league": "Сезон и состояние лиги",
    "standings": "Таблица · можно указать конференцию", "team": "Карточка школы · /team Oregon",
    "games": "Матчи с бокс-скорами · ID для /box", "box": "Статистика матча · /box ID",
    "roster": "Состав команды · /roster Oregon", "recruits": "Лучшие рекруты",
    "classes": "Рейтинг классов рекрутинга", "portal": "Трансферный портал",
    "player": "Рейтинги и абилки · /player Oregon | фамилия",
    "coaches": "Тренеры · retired для архива", "awards": "Награды сезона",
    "pow": "Игроки недели · /pow 3", "playoff": "Сетка плей-офф и чемпионы",
}
DATASETS = {"schedule", "rankings", "postseason", "recruiting", "coaches", "awards", "rosters", "box-scores"}
ADMIN = {"setemoji": "Логотип · /setemoji Oregon", "export": "Полные данные API · /export",
         "webhook": "Статус вебхука · test для тестовой доставки"}


def menu(chat, commands):
    telegram("setMyCommands", scope={"type": "chat", "chat_id": chat},
             commands=[{"command": k, "description": v} for k, v in commands.items()])


def league_api(path="", body=None):
    return request(BASE.split("/seasons/")[0] + path, body,
                   {"Authorization": "Bearer " + os.environ["DR_API_TOKEN"]}, source="Dynasty Rewired " + path)


def table(title, rows, fields, page):
    total = max(1, (len(rows) + 14) // 15)
    if not 1 <= page <= total:
        return f"Страница вне диапазона 1–{total}."
    lines = [" · ".join(escape(str(row[k])) for k in fields if row.get(k) is not None)
             for row in rows[(page-1)*15:page*15]]
    footer = f"\nСтраница {page}/{total}. Для следующей добавь p={page+1}." if page < total else ""
    return "<b>" + escape(title) + "</b>\n" + ("\n".join(lines) or "Данных пока нет.") + footer


def pick_school(query):
    schools = dataset("schedule")["data"].get("teams", [])
    return next((s for s in schools if query.casefold() in
                 (s["name"].casefold(), str(s["teamId"]).casefold())), None)


def report(cmd, args):
    page = 1
    if args and args[-1].startswith("p="):
        value = args.pop()[2:]
        if not value.isascii() or not value.isdigit() or len(value)>6:
            return "Пример страницы: p=2"
        page = int(value)
    query = " ".join(args)
    if cmd == "league":
        obj = league_api()
        d = obj.get("data", obj)
        return table("Лига · сезоны · трекинг", [d], ["name","currentSeason","seasons","trackingState"], page)
    if cmd == "standings":
        rows = dataset("schedule")["data"]["teams"]
        rows = sorted((r for r in rows if query.casefold() in (r.get("conference") or "").casefold()),
                      key=lambda r: (r.get("conference") or "", r.get("standing") or 999))
        return table("Конференция · место · команда · баланс", rows, ["conference","standing","name","record"], page)
    if cmd in ("team","roster","player"):
        school_name, _, player_query = query.partition("|")
        school = pick_school(school_name.strip())
        if not school:
            return "Укажи название школы как в /standings или её ID."
        if cmd == "team":
            return table("Команда · конференция · баланс · OVR/OFF/DEF", [school],
                         ["name","conference","record","overall","offense","defense"], page)
        d = dataset("rosters/" + quote(str(school["teamId"]), safe=""))["data"]
        if cmd == "player":
            needle = player_query.strip().casefold()
            if not needle:
                return "Пример: /player Oregon | фамилия или ID игрока"
            matches = [p for p in d["players"] if needle in p["name"].casefold() or str(p["playerId"])==needle]
            if len(matches) != 1:
                return table("Совпадения · уточни ID", matches, ["playerId","name","position"],page)
            p = matches[0]
            lines = [escape(str(p.get(k) if p.get(k) is not None else "—")) for k in ("name","position","year","overall")]
            abilities = [str(a.get("name") or "") for a in d.get("abilities",[]) if a.get("playerId")==p["playerId"]]
            ratings = ", ".join(f"{k} {v}" for k,v in (p.get("ratings") or {}).items() if v is not None)
            return " · ".join(lines)+"\nРейтинги: "+escape(ratings or "—")+"\nАбилки: "+escape(", ".join(abilities) or "—")
        players = sorted(d["players"], key=lambda p: (
            -(p["overall"] if p.get("overall") is not None else -1), p["name"].casefold()
        ))
        return table(school["name"] + " · позиция · игрок · курс · OVR", players,
                     ["position","name","year","overall"], page)
    if cmd == "games":
        if args and not valid_id(query):
            return "Для следующей порции укажи курсор после /games."
        d = dataset("box-scores" + ("?after="+quote(query,safe="") if query else ""))["data"]
        rows = [dict(g.get("game") or {}, gameId=g["gameId"]) for g in d["games"]]
        result = table("ID · гости · хозяева", rows, ["gameId","awayName","homeName"], page)
        return result + ("\nСледующая порция: /games "+escape(str(d["next"])) if d.get("next") else "")
    if cmd == "box":
        if not valid_id(query):
            return "Выбери ID матча из /games и введи /box ID."
        d = dataset("box-scores/"+query)["data"]
        g = d.get("game") or {}
        title = f'{g.get("awayName","?")} {g.get("awayScore","—")} – {g.get("homeScore","—")} {g.get("homeName","?")}'
        rows = [{"stat": k, "away": (d.get("away") or {}).get(k), "home": (d.get("home") or {}).get(k)}
                for k in sorted(set(d.get("away") or {}) | set(d.get("home") or {}))]
        return table(title+" · стата гостей / хозяев", rows, ["stat","away","home"], page)
    if cmd in ("classes","recruits","portal"):
        kind, field, cols = {
            "classes": ("top_classes","classes",["rank","school","commits","points"]),
            "recruits": ("all_recruits","recruits",["rank","name","position","stars"]),
            "portal": ("transfer_portal","portal",["rank","name","playerId","stars","status"])
        }[cmd]
        captures = dataset("recruiting")["data"]["captures"]
        cap = max((c for c in captures if c.get("dataset")==kind), key=lambda c:c.get("capturedAt") or 0, default={})
        return table(COMMANDS[cmd], cap.get(field) or [], cols, page)
    if cmd == "coaches":
        rows = dataset("coaches")["data"]["retired" if query=="retired" else "active"]
        return table("Тренер · школа · роль · победы / поражения", rows, ["name","school","role","wins","losses"],page)
    if cmd in ("pow","awards"):
        d = dataset("awards")["data"]
        if cmd=="awards":
            return table("Награды", d["winners"], ["award","winner","school"], page)
        weeks = [w for w in d["weekly"] if not query or str(w["week"])==query]
        w = weeks[-1] if weeks else {}
        return table("Игроки недели "+str(w.get("label","")),w.get("awards",[]),["award","conference","name","school"],page)
    d = dataset("postseason")["data"]
    rows = [s.get("game") or {"awayName":s.get("bowl") or s.get("slot")} for s in d["slots"]]
    return table("Плей-офф", rows+d["championships"], ["awayName","awayScore","homeScore","homeName","year","champion","runnerUp"],page)


def valid_id(value):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value))


def export_file(chat, args):
    usage = ("Примеры: /export recruiting, /export schedule 2026, /export rosters/ID 2026 run=ID, "
             "/export box-scores/ID, /export box-scores current after=ID, /export league, /export leagues.\n"
             "Разделы: " + ", ".join(sorted(DATASETS)))
    if not args:
        return send(usage, chat)
    path, *options = args
    season = options[0] if options else "current"
    parts = path.split("/")
    if path == "league":
        doc = league_api()
    elif path == "leagues":
        doc = request(BASE.split("/cfb27-")[0], headers={"Authorization":"Bearer "+os.environ["DR_API_TOKEN"]},source="Dynasty Rewired /leagues")
    else:
        if (parts[0] not in DATASETS or len(parts)>2 or
            (len(parts)==2 and (parts[0] not in ("rosters","box-scores") or not valid_id(parts[1]))) or
            not re.fullmatch(r"current|[0-9]{4}",season) or len(options)>2):
            return send(usage,chat)
        suffix = ""
        if len(options)==2:
            key, _, val = options[1].partition("=")
            if not valid_id(val) or not ((key=="run" and len(parts)==2 and parts[0]=="rosters") or
                                         (key=="after" and path=="box-scores")):
                return send(usage,chat)
            suffix = "?"+key+"="+val
        doc = league_api("/seasons/"+season+"/"+path+suffix)
    boundary = uuid.uuid4().hex
    filename = path.replace("/","-")+".json.gz"
    data = gzip.compress(json.dumps(doc,ensure_ascii=False).encode())
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
            'Content-Type: application/gzip\r\n\r\n').encode()+data+f"\r\n--{boundary}--\r\n".encode()
    req = Request("https://api.telegram.org/bot"+os.environ["BOT_TOKEN"]+"/sendDocument",data=body,
                  headers={"Content-Type":"multipart/form-data; boundary="+boundary})
    with urlopen(req,timeout=90) as response:
        json.load(response)


def handle(message, username, state):
    text = message.get("text", "")
    chat = str(message.get("chat", {}).get("id"))
    admin = str(message.get("from", {}).get("id")) == os.getenv("ALCA_ADMIN_ID")
    private = admin and message.get("chat", {}).get("type") == "private"
    if chat != os.environ["ALCA_CHAT_ID"] and not private:
        return
    def reply(content):
        send(content, chat)
    pending = state.get("pending_school") if private else None
    if not text.startswith("/") and not pending:
        return
    if text.startswith("/"):
        word, *args = text.split()
        cmd, _, target = word.lower().partition("@")
        if target and target != username:
            return
        if private and state.pop("pending_school", None):
            save(state)
        pending = None
    else:
        cmd, word, args = "/setemoji", "", []
    if cmd in ("/recap", "/card"):
        manual_cards(cmd, args, chat, state)
    elif cmd in ("/week", "/schedule", "/remaining"):
        week = week_for(dataset("schedule")["data"], " ".join(args))
        reply(schedule(week, state, cmd == "/remaining") if week else "Этой недели пока нет в расписании.")
    elif cmd == "/setemoji":
        if str(message.get("from", {}).get("id")) != os.getenv("ALCA_ADMIN_ID"):
            return
        entity = next((e for e in message.get("entities", []) if e["type"] == "custom_emoji"), None)
        if pending and message.get("sticker", {}).get("custom_emoji_id"):
            entity = {"offset":0, "custom_emoji_id":message["sticker"]["custom_emoji_id"]}
        if entity:
            prefix = text.encode("utf-16-le")[:2 * entity["offset"]].decode("utf-16-le")
            name = pending or prefix[len(word):].strip()
            if name:
                state.pop("pending_school", None)
                state["icons"][name.lower()] = entity["custom_emoji_id"]
                save(state)
                reply("Сохранено: " + team(name, state))
                return
        if private and args:
            state["pending_school"] = " ".join(args)
            save(state)
            return reply("Теперь отправь кастомный эмоджи команды отдельным сообщением.")
        reply("Введи /setemoji Oregon и добавь кастомный эмоджи после названия команды.")
    elif cmd == "/top25":
        kind = args[0].lower() if args else "media"
        if kind not in ("media","coaches","playoff"):
            return reply("/top25 media | coaches | playoff")
        polls = (p for w in dataset("rankings")["data"]["weeks"] for p in w["polls"]
                 if p["poll"] == kind and p["state"] == "available" and p.get("rows"))
        poll = max(polls, key=lambda p: p.get("capturedAt") or 0, default=None)
        if poll:
            rows = [f'{r["rank"]}. {team(r["school"], state)} {escape(r.get("record") or "")}'
                    for r in poll["rows"][:25]]
            reply(f"<b>ALCA · {kind.title()} Top 25</b>\n" + "\n".join(rows))
        else:
            reply("Рейтинг пока не опубликован.")
    elif cmd in ("/start", "/help"):
        if private and cmd == "/start":
            menu(chat, COMMANDS | ADMIN)
        commands = COMMANDS | (ADMIN if private else {})
        reply("\n".join("/"+k+" — "+v for k,v in commands.items()))
    elif cmd == "/export" and private:
        export_file(chat,args)
    elif cmd == "/webhook" and private:
        result = league_api("/webhook/test", {}) if args == ["test"] else league_api("/webhook")
        reply(escape(json.dumps(result,ensure_ascii=False,indent=2)))
    elif cmd[1:] in COMMANDS:
        reply(report(cmd[1:],args))


def main():
    missing = [k for k in ("BOT_TOKEN", "DR_API_TOKEN", "ALCA_CHAT_ID") if not os.getenv(k)]
    if missing:
        raise SystemExit("Заполни переменные: " + ", ".join(missing))
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"icons": {}, "offset": 0}
    username = telegram("getMe")["username"].lower()
    print("ALCA запущен: @" + username, flush=True)
    for chat_id, commands in [(os.environ["ALCA_CHAT_ID"], COMMANDS), (os.getenv("ALCA_ADMIN_ID"), COMMANDS | ADMIN)]:
        if chat_id:
            try:
                menu(chat_id, commands)
            except Exception as exc:
                print("Меню:", diagnostic(exc), flush=True)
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
                        send("Не удалось получить данные. Попробуй позже.", update["message"]["chat"]["id"])
                state["offset"] = update["update_id"] + 1
                save(state)
        except Exception as exc:
            print("Получение сообщений:", diagnostic(exc), flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()

