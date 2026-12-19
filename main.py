"""ALCA Telegram bot. Python 3.11+ with optional Pillow scorecards."""
from functools import lru_cache
from io import BytesIO

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont
    graphics_error = None
except (ImportError, OSError) as exc:
    graphics_error = str(exc)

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
from zipfile import BadZipFile, ZipFile

STATE = Path(__file__).with_name("alca-state.json")
BASE = "https://dynastyrewired.com/api/developer/v1/leagues/cfb27-5385379/seasons/current/"
cache = {}


class ServiceError(RuntimeError):
    pass


def diagnostic(exc):
    if isinstance(exc, ModuleNotFoundError):
        return f"ModuleNotFoundError: {exc.name}"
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


# Player stats, not team totals. See https://dynastyrewired.com/developer/data
# PRRT counts catches. PRCP is unlabeled and must never be used as a fallback.
CATEGORIES = [
    ("ПАС", "PASS", "PSPY", [("PSPA", "att"), ("PSPY", "yds"), ("PSPT", "TD"), ("PSPI", "INT")]),
    ("ВЫНОС", "RUSH", "PSRY", [("PSRA", "car"), ("PSRY", "yds"), ("PSRT", "TD")]),
    ("ПРИЁМ", "REC", "PRYD", [("PRRT", "rec"), ("PRYD", "yds"), ("PRTD", "TD")]),
    ("ЗАЩИТА", "DEF", "PSTT", [("PSTT", "TKL"), ("PSDS", "SCK"), ("PDIT", "INT"),
                              ("PDFF", "FF"), ("PDDT", "TD")]),
]


def leaders(players, team_id):
    rows = []
    for _, _, metric, fields in CATEGORIES:
        options = []
        for player in players:
            if team_id is None or str(player.get("teamId")) != str(team_id):
                continue
            stats = player.get("stats") or {}
            if not any(stats.get(k) for k, _ in fields):
                continue
            score = stats.get(metric)
            if metric == "PSTT":
                score = sum((stats.get(k) or 0) * weight for k, weight in
                            [("PSTT", 1), ("PSDS", 3), ("PDIT", 4), ("PDFF", 2), ("PDDT", 6)])
            if score is not None:
                options.append((score, player))
        if not options:
            rows.append(("—", ""))
            continue
        player = max(options, key=lambda pair: pair[0])[1]
        stats = player["stats"]
        parts = []
        for key, unit in fields:
            value = stats.get(key)
            if value is None:
                continue
            if key == "PSPA" and stats.get("PSPC") is not None:
                parts.append(f'{stats["PSPC"]}/{value}')
            elif value or key == metric or unit in ("rec", "car", "att"):
                parts.append(f"{value} {unit}")
        rows.append((player.get("name") or "—", "  ·  ".join(parts)))
    return rows


# The pack contains SVG originals and transparent 768px renders of the same
# artwork. Pillow reads the renders directly, with no network or native SVG dependency.
BADGE_PACK = Path(__file__).with_name("alca-hd.zip")


def pack_bytes(member):
    with ZipFile(BADGE_PACK) as archive:
        return archive.read(member)


def load_catalog():
    try:
        return json.loads(pack_bytes("catalog.json"))
    except (OSError, KeyError, ValueError, BadZipFile) as exc:
        print("ALCA: проверь файл alca-hd.zip рядом с main.py.", type(exc).__name__, flush=True)
        return {}


BADGES = load_catalog()


# ALCA S14 uses custom conferences. Each group follows the league's team sheet.
CONFERENCES = {
    "ACC": ("5242413613796336144", {
        "Tulane": "5240082404332317170", "North Carolina": "5240266825933041071",
        "Pitt": "5242730165770961222", "Virginia Tech": "5242237713410728752",
        "Wake Forest": "5240098261351577928", "Virginia": "5242516194795237361",
        "West Virginia": "5240470540526859250", "NC State": "5240500171506236115",
    }),
    "SEC": ("5255881304091696526", {
        "Arkansas": "5239943608169181909", "SMU": "5239964318501485641",
        "Mississippi State": "5375254847727638138", "Maryland": "5242273666581963153",
        "South Carolina": "5400010429336429927", "Ole Miss": "5253588233937262567",
        "Clemson": "5240265219615270693", "LSU": "5253669314329879481",
    }),
    "Big Ten": ("5253669584912821528", {
        "Colorado": "5240218352932138090", "Wisconsin": "5240216029354830549",
        "Missouri": "5240332830990446580", "Northwestern": "5240234849901525926",
        "Kansas": "5240257952530613737", "Minnesota": "5242641405976815968",
        "Iowa": "5242508631357827085", "Illinois": "5242551868793593681",
    }),
    "Big 12": ("5242685510995978212", {
        "UTSA": "5240320706297767353", "California": "5375273045504071850",
        "Houston": "5242584858437396049", "Oklahoma State": "5240221191905521201",
        "Oregon State": "5242372498074410546", "Oklahoma": "5256203508243278219",
        "Stanford": "5240227050240912536", "Oregon": "5253827622529443919",
    }),
}
SCHOOLS = {name.casefold(): (conference, icon)
           for conference, (_, schools) in CONFERENCES.items() for name, icon in schools.items()}
ALIASES = {
    "cal": "california", "pittsburgh": "pitt", "unc": "north carolina", "vt": "virginia tech",
    "miss state": "mississippi state", "ok state": "oklahoma state",
    "north carolina state": "nc state", "wvu": "west virginia",
    "southern methodist": "smu", "texas san antonio": "utsa", "mizzou": "missouri",
    "s carolina": "south carolina", "va tech": "virginia tech", "mississippi": "ole miss",
    "ark": "arkansas", "pitt panthers": "pitt",
    "connecticut": "uconn", "massachusetts": "umass",
    "miami": "miami fl", "miami florida": "miami fl", "miami ohio": "miami oh",
    "florida international": "fiu", "ul lafayette": "louisiana", "louisiana lafayette": "louisiana",
    "ul monroe": "ulm", "louisiana monroe": "ulm", "la tech": "louisiana tech",
    "southern mississippi": "southern miss", "fau": "florida atlantic", "usf": "south florida",
    "ecu": "east carolina", "niu": "northern illinois", "jmu": "james madison", "wku": "western kentucky",
    "app state": "appalachian state", "sam houston state": "sam houston", "sac state": "sacramento state",
    "middle tennessee state": "middle tennessee",
    "ndsu": "north dakota state", "san josé state": "san jose state", "texas a & m": "texas a&m",
    "central florida": "ucf", "southern california": "usc",
}
# Also recognize full program names, e.g. "Arkansas Razorbacks".
ALIASES.update({v["slug"].replace("-", " "): k for k, v in BADGES.items() if not k.startswith("conf:")})


def school_key(name):
    key = re.sub(r"[.'’ʻ]", "", name.casefold())
    key = " ".join(re.sub(r"[-()]", " ", key).split())
    if key.endswith(" st"):
        key = key[:-3] + " state"
    return ALIASES.get(key, key)


def school(name):
    return SCHOOLS.get(school_key(name), (None, None))


def match_conference(game, week):
    if game.get("conferenceGame") is False:
        return None
    if any(word in week["label"].casefold() for word in ("bowl", "playoff", "national championship", "semifinal", "quarterfinal")):
        return None
    away = school(game["awayName"])[0]
    home = school(game["homeName"])[0]
    return away if away == home else None


@lru_cache(maxsize=8)
def local_badge(key):
    entry = BADGES.get(key)
    if entry is None:
        return None
    try:
        raw = pack_bytes(f'png/{entry["slug"]}.png')
        with Image.open(BytesIO(raw)) as src:
            return src.convert("RGBA")
    except (OSError, KeyError, ValueError, BadZipFile) as exc:
        print("ALCA: ошибка эмблемы", key, type(exc).__name__, flush=True)
        return None


# Curated accents stay legible on a dark background, even for very dark team logos.
TEAM_COLORS = {
    "tulane": "#39c4aa", "north carolina": "#7bb6ea", "pitt": "#3678ed",
    "virginia tech": "#ec6525", "wake forest": "#ccae71", "virginia": "#ff792c",
    "west virginia": "#ffbd25", "nc state": "#ef344a", "arkansas": "#d62947",
    "smu": "#3473f2", "mississippi state": "#b83a5f", "maryland": "#ec2649",
    "south carolina": "#be3254", "ole miss": "#69abe5", "clemson": "#ff692e",
    "lsu": "#9365ee", "colorado": "#cfb880", "wisconsin": "#ea243e",
    "missouri": "#ffbf27", "northwestern": "#9c66ed", "kansas": "#337cff",
    "minnesota": "#bc344f", "iowa": "#ffcc29", "illinois": "#ff672c",
    "utsa": "#ff802e", "california": "#3274cf", "houston": "#eb254c",
    "oklahoma state": "#ff671b", "oregon state": "#ff6525", "oklahoma": "#da2447",
    "stanford": "#db3046", "oregon": "#0ac070",
}
GOLD, WHITE, MUTED = "#ffce46", "#f7f9ff", "#b9c3d2"
FONTS = {
    "score": "Anton-Regular.ttf",
    "wordmark": "Barlow-BlackItalic.ttf",
    "display": "BarlowCondensed-Bold.ttf",
    "name": "Barlow-Bold.ttf",
    "stats": "Barlow-SemiBold.ttf",
}


@lru_cache(maxsize=96)
def font(size, style):
    # Load from memory so repeated renders don't keep font files open on Windows.
    try:
        data = (Path(__file__).with_name("fonts") / FONTS[style]).read_bytes()
        return ImageFont.truetype(BytesIO(data), size)
    except OSError:
        for fallback in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf"):
            try:
                return ImageFont.truetype(fallback, size)
            except OSError:
                continue
        return ImageFont.load_default(size=size)


def label(draw, x, y, value, size, width, style="name", color=WHITE, align="center", spacing=0):
    """Keep long labels inside their column. Use a common baseline for player names."""
    text = str(value).strip().replace("\n", " ")[:100]
    if not text:
        return
    spacing = min(spacing, width // (2 * len(text)))
    while True:
        face = font(size, style)
        left, top, right, bottom = face.getbbox(text)
        length = right - left
        if spacing:
            length = sum(face.getlength(c) for c in text) + spacing * (len(text) - 1)
        if length <= width or len(text) <= 1:
            break
        if size > 17:
            size = max(17, min(size - 1, int(size * width / length)))
        else:
            text = text[:-2].rstrip() + "…"
    if align == "right":
        x -= length
    elif align == "center":
        x -= length / 2
    if style == "name" and text != "—":
        _, top, _, bottom = face.getbbox("H")
    x, y = round(x - left), round(y - (top + bottom) / 2)
    if spacing:
        for char in text:
            draw.text((round(x), y), char, font=face, fill=color)
            x += face.getlength(char) + spacing
    else:
        draw.text((x, y), text, font=face, fill=color)


def fit_badge(badge, width, height):
    if badge is None:
        return None
    bounds = badge.getbbox()
    if not bounds:
        return None
    mark = badge.crop(bounds)
    scale = min(width / mark.width, height / mark.height)
    return mark.resize((max(1, round(mark.width * scale)), max(1, round(mark.height * scale))),
                       Image.Resampling.LANCZOS)


def paste_badge(image, badge, x, y, width, height, outline):
    """Keep the original colors visible against each team's background."""
    mark = fit_badge(badge, width, height)
    if mark is None:
        return False
    alpha = Image.new("L", (mark.width + 48, mark.height + 48))
    alpha.paste(mark.getchannel("A"), (24, 24))
    border = alpha.filter(ImageFilter.MaxFilter(2 * outline + 1)).filter(ImageFilter.GaussianBlur(0.65))
    left, top = x - alpha.width // 2, y - alpha.height // 2
    image.paste("#060914", (left, top + 6), border.filter(ImageFilter.GaussianBlur(9)))
    image.paste(WHITE, (left, top), border)
    image.paste(mark, (left + 24, top + 24), mark)
    return True


def team_panel(color, badge, home):
    """One side of the scoreboard, fading to the same neutral center."""
    w, h = 720, 418
    base = "#0c1019"
    # Small one-dimensional masks keep the gradients fast and Pillow-only.
    across = Image.new("L", (w, 1))
    across.putdata([round(205 * max(0, 1 - x / 635) ** 1.65) for x in range(w)])
    vertical = Image.new("L", (1, h))
    vertical.putdata([round(255 * (1 - 0.72 * ((y - 187) / 231) ** 2)) for y in range(h)])
    tint = ImageChops.multiply(across.resize((w, h)), vertical.resize((w, h)))
    panel = Image.new("RGB", (w, h), base)
    panel.paste(color, (0, 0), tint)
    ink = ImageDraw.Draw(panel, "RGBA")
    for start, width, opacity in ((-53, 146, 34), (111, 12, 34), (406, 74, 16), (496, 3, 35)):
        end = start - 166
        ink.polygon([(start, 0), (start + width, 0), (end + width, h), (end, h)], (0, 0, 0, opacity))
    for y in range(5, h, 11):
        for x in range(4 + (y // 11 % 2) * 5, 270, 11):
            ink.ellipse((x, y, x + 2, y + 2), (255, 255, 255, round(52 * (1 - x / 270))))
    if home:
        panel = panel.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    # Mirror the light, never the logo itself.
    mark = fit_badge(badge, 670, 515)
    if mark is not None:
        cx = w - 102 if home else 102
        shadow = mark.getchannel("A").point(lambda a: a * 0.17)
        panel.paste("#080b15", (cx - mark.width // 2, 184 - mark.height // 2), shadow)
    panel.paste(color, (0, h - 5, w, h))
    return panel


@lru_cache(maxsize=4)
def category_icon(code):
    # Draw once at high resolution to keep thin strokes smooth in Telegram.
    icon = Image.new("RGBA", (192, 192))
    pen = ImageDraw.Draw(icon)

    def line(*points):
        pen.line([(x * 4, y * 4) for x, y in points], GOLD, width=12, joint="curve")

    if code == "PASS":
        pen.ellipse((4, 43, 188, 149), outline=GOLD, width=12)
        line((12, 14), (12, 34))
        line((36, 14), (36, 34))
        line((18, 24), (30, 24))
        for x in (20, 24, 28):
            line((x, 21), (x, 27))
        icon = icon.rotate(36, resample=Image.Resampling.BICUBIC)
    elif code == "RUSH":
        line((17, 7), (28, 24), (11, 41))
        line((32, 7), (43, 24), (26, 41))
        line((5, 18), (15, 18))
        line((1, 26), (14, 26))
    elif code == "REC":
        pen.ellipse((27, 27, 165, 165), outline=GOLD, width=12)
        pen.ellipse((76, 76, 116, 116), fill=GOLD)
        line((24, 1), (24, 13))
        line((24, 35), (24, 47))
        line((1, 24), (13, 24))
        line((35, 24), (47, 24))
    else:
        line((24, 3), (42, 10), (40, 26), (35, 35), (24, 44),
             (13, 35), (8, 26), (6, 10), (24, 3), (26, 4))
        line((24, 12), (24, 34))
    return icon.resize((42, 42), Image.Resampling.LANCZOS)


def gold_shape(image, points):
    """Smooth the slanted edges of the small scoreboard accents."""
    xs, ys = zip(*points)
    left, top = min(xs) - 1, min(ys) - 1
    w, h = max(xs) - left + 2, max(ys) - top + 2
    alpha = Image.new("L", (4 * w, 4 * h))
    ImageDraw.Draw(alpha).polygon([((x - left) * 4, (y - top) * 4) for x, y in points], 255)
    image.paste(GOLD, (left, top), alpha.resize((w, h), Image.Resampling.LANCZOS))


def draw_scoreboard(image, game, week, season):
    draw = ImageDraw.Draw(image)
    records = {str(r["teamId"]): r.get("record") for r in week.get("records", [])}
    for side, home in (("away", False), ("home", True)):
        name = game[side + "Name"]
        key = school_key(name)
        badge = local_badge(key)
        accent = BADGES.get(key, {}).get("color") or ("#5882c4" if home else "#cc596c")
        color = TEAM_COLORS.get(key, accent)
        image.paste(team_panel(color, badge, home), (720 if home else 0, 0))
        cx = 1200 if home else 240
        if not paste_badge(image, badge, cx, 191, 245, 144, 4):
            initials = "".join(w[0] for w in name.split())
            label(draw, cx, 188, (initials if len(initials) > 1 else name[:3]).upper(),
                  106, 250, "wordmark")
        label(draw, cx, 311, name.upper(), 53, 420, "display")
        record = records.get(str(game.get(side + "TeamId")))
        venue = side.upper()
        if record:
            venue += "  •  " + str(record).replace("-", "–")
        label(draw, cx, 365, venue, 26, 380, "name", "#e7ebf3", spacing=2)

    # League wordmark, week and (for in-conference games) the conference badge.
    for x in (53, 68, 83):
        gold_shape(image, [(x, 72), (x + 11, 72), (x + 25, 38), (x + 14, 38)])
    label(draw, 109, 55, "ALCA", 49, 155, "wordmark", align="left")
    label(draw, 720, 55, f'{season}  /  {week["label"].upper()}', 29, 780, spacing=3)
    conference = match_conference(game, week)
    if conference:
        badge = local_badge("conf:" + conference)
        if not paste_badge(image, badge, 1330, 55, 102, 57, 2):
            label(draw, 1330, 55, conference.upper(), 34, 160, "display")
    # Keep both numbers at the same scale, including three-digit results.
    away, home = game["awayScore"], game["homeScore"]
    size = 219 if max(len(str(away)), len(str(home))) <= 2 else 148
    for cx, score, other in [(559, away, home), (881, home, away)]:
        label(draw, cx, 202, score, size, 239, "score", WHITE if score >= other else "#c5cdd9")
    draw.rectangle((696, 191, 744, 208), "#777f8f")
    if away != home:
        x, dx = (405, 20) if away > home else (1035, -20)
        gold_shape(image, [(x, 184), (x, 218), (x + dx, 201)])
    gold_shape(image, [(650, 330), (804, 330), (790, 379), (636, 379)])
    label(draw, 720, 354, "FINAL", 30, 137, "name", "#10141c", spacing=3)


def render(game, box, week, season, state=None, telegram=None):
    image = Image.new("RGB", (1440, 1030), "#10141c")
    draw_scoreboard(image, game, week, season)
    draw = ImageDraw.Draw(image)
    for start, end in [(64, 551), (889, 1376)]:
        draw.line((start, 474, end, 474), "#353d49", 2)
    label(draw, 720, 474, "GAME LEADERS", 28, 306, "name", MUTED, spacing=4)

    sides = [leaders(box["players"], game.get(side + "TeamId")) for side in ("away", "home")]
    for i, (_, code, _, _) in enumerate(CATEGORIES):
        y = 566 + i * 128
        if i:
            draw.line((64, y - 64, 1376, y - 64), "#29313d", 2)
        icon = category_icon(code)
        image.paste(icon, (699, y - 41), icon)
        label(draw, 720, y + 26, code, 31, 130, "display", GOLD, spacing=2)
        for column, x, align in ((0, 589, "right"), (1, 851, "left")):
            player, stats = sides[column][i]
            label(draw, x, y - 24 if stats else y, player, 43, 535, "name", WHITE, align)
            label(draw, x, y + 27, stats.upper(), 32, 535, "stats", MUTED, align)

    result = BytesIO()
    image.save(result, "JPEG", quality=94, subsampling=0)
    return result.getvalue()


def publish(chat, photos, caption):
    boundary = uuid.uuid4().hex
    body = BytesIO()

    def field(name, value, photo=False):
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'.encode())
        if photo:
            body.write(b'; filename="match.jpg"\r\nContent-Type: image/jpeg')
        body.write(b"\r\n\r\n")
        body.write(value if photo else str(value).encode())
        body.write(b"\r\n")

    field("chat_id", chat)
    if len(photos) == 1:
        method = "sendPhoto"
        field("caption", caption)
        field("photo", photos[0], True)
    else:
        method = "sendMediaGroup"
        media = [{"type":"photo", "media":f"attach://pic{i}"} for i in range(len(photos))]
        media[0]["caption"] = caption
        field("media", json.dumps(media))
        for i, photo in enumerate(photos):
            field(f"pic{i}", photo, True)
    body.write(f"--{boundary}--\r\n".encode())
    req = Request("https://api.telegram.org/bot"+os.environ["BOT_TOKEN"]+"/"+method,
                  data=body.getvalue(), headers={"Content-Type":"multipart/form-data; boundary="+boundary})
    with urlopen(req, timeout=65) as response:
        if not json.load(response).get("ok"):
            raise RuntimeError("Telegram rejected the album")



def text_box(game, box, week, season, state):
    conference = match_conference(game, week)
    header = f'ALCA · {season} · {week["label"]}'
    if conference:
        header += " · " + conference
    lines = ["<b>" + escape(header) + "</b>"]
    for side in ("away", "home"):
        name = game[side+"Name"]
        lines.append(f'{team(name, state)} <b>{game[side+"Score"]}</b>')
        for category, (player, stats) in zip(CATEGORIES, leaders(box["players"], game.get(side+"TeamId"))):
            if stats:
                lines.append(f'{category[0]} · {escape(player)} · {escape(stats)}')
        lines.append("")
    return "\n".join(lines)


def finals(week):
    return [g for g in week["games"] if g["status"] == "final"
            and (g.get("homeUserControlled") or g.get("awayUserControlled"))
            and None not in (g.get("awayScore"), g.get("homeScore"))]


def recap(chat, state, season, week, games, auto=False):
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
        if graphics_error:
            send(text_box(game, box, week, season, state), chat)
            if auto:
                delivered.append(key)
                save(state)
        else:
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
ADMIN = {"preview": "Тест карточек · /preview SMU | Arkansas",
         "setemoji": "Эмодзи в тексте · /setemoji Oregon", "export": "Полные данные API · /export",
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


def preview_cards(chat, state, query):

    games = [("SMU", "Arkansas"), ("SMU", "Oregon")]
    if query:
        names = {school_key(name): name for _, teams in CONFERENCES.values() for name in teams}
        names.update({k: v["name"] for k, v in BADGES.items() if not k.startswith("conf:")})
        selected = [names.get(school_key(part)) for part in query.split("|")]
        if len(selected) != 2 or not all(selected) or selected[0] == selected[1]:
            return send("Укажи две разные команды. Пример /preview Illinois | Arkansas", chat)
        games = [selected]
    week = {"label": "DEMO", "records": [{"teamId": "1", "record": "2-1"},
                                         {"teamId": "2", "record": "3-0"}]}
    players = []
    for side, names, yards in [
        ("1", ["J. Reed", "M. Davis", "K. Hill", "A. Green"], 241),
        ("2", ["T. Brown", "D. Jones", "L. Carter", "R. Hall"], 304),
    ]:
        stats = [
            {"PSPC": 21, "PSPA": 32, "PSPY": yards, "PSPT": 2, "PSPI": 1},
            {"PSRA": 17, "PSRY": 93, "PSRT": int(side)},
            {"PRRT": 6 if side == "1" else 8, "PRYD": 112, "PRTD": 1},
            {"PSTT": 8, "PSDS": int(side), "PDIT": 1},
        ]
        players.extend({"teamId": side, "name": name, "stats": line}
                       for name, line in zip(names, stats))
    photos = []
    for away, home in games:
        game = {"awayName": away, "homeName": home, "awayTeamId": "1", "homeTeamId": "2",
                "awayScore": 24, "homeScore": 31}
        if graphics_error:
            send(text_box(game, {"players": players}, week, "S14", state), chat)
        else:
            photos.append(render(game, {"players": players}, week, "S14", state, telegram))
    if graphics_error:
        return send("Демо со статистикой. Для картинок установи Pillow из requirements.txt и перезапусти бота.", chat)
    publish(chat, photos, "ALCA · Тестовые матчи. Счёт, игроки и статистика вымышлены.")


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
    elif cmd == "/preview" and private:
        preview_cards(chat, state, " ".join(args))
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
    if graphics_error:
        print("Бокс-скоры в текстовом режиме. Проверь установку Pillow:", graphics_error, flush=True)
    else:
        print("Бокс-скоры: Pillow загружен", flush=True)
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

