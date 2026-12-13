"""ALCA match graphics and Telegram delivery."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import json
import os
import uuid
from urllib.request import Request, urlopen

from PIL import Image, ImageDraw, ImageFont

GOLD = "#ffca48"
WHITE = "#fafbff"
MUTED = "#bbc2cf"
CATEGORIES = [
    ("ПАС", "PASS", "PSPY", [("PSPA", "att"), ("PSPY", "yds"), ("PSPT", "TD"), ("PSPI", "INT")]),
    ("ВЫНОС", "RUSH", "PSRY", [("PSRA", "car"), ("PSRY", "yds"), ("PSRT", "TD")]),
    ("ПРИЁМ", "REC", "PRYD", [("PRCP", "rec"), ("PRYD", "yds"), ("PRTD", "TD")]),
    ("ЗАЩИТА", "DEF", "PSTT", [("PSTT", "TKL"), ("PSDS", "SCK"), ("PDIT", "INT"),
                              ("PDFF", "FF"), ("PDDT", "TD")]),
]


@lru_cache(maxsize=64)
def font(size, bold=True):
    names = ("DejaVuSans-Bold.ttf", "arialbd.ttf", "LiberationSans-Bold.ttf") if bold else (
        "DejaVuSans.ttf", "arial.ttf", "LiberationSans-Regular.ttf")
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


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


@lru_cache(maxsize=150)
def logo(icon, telegram):
    if not icon:
        return None
    sticker = telegram("getCustomEmojiStickers", custom_emoji_ids=[str(icon)])[0]
    if sticker.get("is_animated") or sticker.get("is_video"):
        sticker = sticker["thumbnail"]
    path = telegram("getFile", file_id=sticker["file_id"])["file_path"]
    with urlopen("https://api.telegram.org/file/bot" + os.environ["BOT_TOKEN"] + "/" + path, timeout=8) as r:
        image = Image.open(BytesIO(r.read())).convert("RGBA")
    image.thumbnail((104, 104), Image.Resampling.LANCZOS)
    return image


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
    "mississippi st": "mississippi state", "miss state": "mississippi state", "miss st": "mississippi state",
    "oregon st": "oregon state", "oklahoma st": "oklahoma state", "ok state": "oklahoma state",
    "nc st": "nc state", "north carolina state": "nc state", "wvu": "west virginia",
    "southern methodist": "smu", "texas san antonio": "utsa", "mizzou": "missouri",
    "s carolina": "south carolina", "va tech": "virginia tech", "mississippi": "ole miss",
}


def school(name):
    key = " ".join(name.casefold().replace(".", "").replace("-", " ").split())
    return SCHOOLS.get(ALIASES.get(key, key), (None, None))


def match_conference(game, week):
    if game.get("conferenceGame") is False:
        return None
    if any(word in week["label"].casefold() for word in ("bowl", "playoff", "national championship", "semifinal", "quarterfinal")):
        return None
    away = school(game["awayName"])[0]
    home = school(game["homeName"])[0]
    return away if away == home else None


def cached_badge(icon, telegram):
    if not icon or not str(icon).isdigit():
        return None
    path = Path(__file__).with_name("alca-logos") / f"{icon}.png"
    try:
        with Image.open(path) as src:
            return src.convert("RGBA")
    except OSError:
        pass
    try:
        badge = logo(icon, telegram)
    except (OSError, KeyError, ValueError, IndexError, RuntimeError) as exc:
        print("ALCA logo", icon, type(exc).__name__, flush=True)
        return None
    try:
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_suffix(".tmp")
        badge.save(tmp, format="PNG")
        tmp.replace(path)
    except OSError:
        pass
    return badge


def render(game, box, week, season, state, telegram):
    image = Image.new("RGB", (1320, 790), "#090e18")
    draw = ImageDraw.Draw(image)
    russian = font(22).getname()[0] != "Aileron"

    def label(x, y, value, size, width, color=WHITE, anchor="mm", bold=True):
        text = str(value)
        while size > 13 and draw.textlength(text, font=font(size, bold)) > width:
            size -= 1
        draw.text((x, y), text, font=font(size, bold), fill=color, anchor=anchor)

    draw.rounded_rectangle((36, 34, 1284, 755), 30, "#111925", "#344154", 2)
    label(74, 84, "ALCA", 34, 110, GOLD, "lm")
    title = week["label"]
    if russian and title.startswith("Week "):
        title = title.replace("Week ", "Неделя ", 1)
    label(198, 85, f"{season}   /   {title}", 26, 760, WHITE, "lm")
    draw.rounded_rectangle((1105, 59, 1244, 107), 24, GOLD)
    label(1174, 84, "FINAL", 24, 115, "#161922")
    conference = match_conference(game, week)
    if conference:
        badge = cached_badge(CONFERENCES[conference][0], telegram)
        draw.rounded_rectangle((966, 51, 1084, 115), 18, "#f2f4f7")
        if badge:
            mark = badge.crop(badge.getbbox())
            mark.thumbnail((96, 54), Image.Resampling.LANCZOS)
            image.paste(mark, (1025-mark.width//2, 83-mark.height//2), mark)
        else:
            label(1025, 83, conference.upper(), 23, 104, "#132138")
    records = {str(r["teamId"]): r.get("record") for r in week.get("records", [])}
    for side, other, left in [("away", "home", True), ("home", "away", False)]:
        x = 38 if left else 661
        score = game[side+"Score"]
        winner = score > game[other+"Score"]
        draw.rectangle((x, 130, x+620, 334), "#30271b" if winner else "#182334")
        draw.rectangle((x, 330, x+620, 335), GOLD if winner else "#617995")
        name = game[side+"Name"]
        team_id = game.get(side+"TeamId")
        center = 134 if left else 1186
        icon = school(name)[1] or state.get("icons", {}).get(name.lower())
        badge = cached_badge(icon, telegram)
        draw.ellipse((center-64, 165, center+64, 293), "#f2f4f7")
        if badge:
            image.paste(badge, (center-badge.width//2, 229-badge.height//2), badge)
        else:
            initials = "".join(w[0] for w in name.split())
            label(center, 229, (initials if len(initials)>1 else name[:3]).upper(), 39, 105, "#132138")
        pos, anchor = (222, "lm") if left else (1098, "rm")
        record = records.get(str(team_id))
        label(pos, 210 if record else 229, name.upper(), 38, 243, WHITE, anchor)
        if record:
            label(pos, 257, record, 25, 230, MUTED, anchor, False)
        label(558 if left else 762, 224, score, 113, 165, GOLD if winner else WHITE)
        rows = leaders(box["players"], team_id)
        for i, (player, stats) in enumerate(rows):
            y = 389 + 100*i
            label(548 if left else 772, y-15, player, 29, 473, WHITE, "rm" if left else "lm")
            label(548 if left else 772, y+21, stats, 23, 473, MUTED, "rm" if left else "lm", False)
    for i, category in enumerate(CATEGORIES):
        y = 389 + 100*i
        if i:
            draw.line((75, y-50, 1245, y-50), "#334052", 2)
        draw.rounded_rectangle((578, y-22, 742, y+22), 22, "#233246")
        label(660, y, category[0 if russian else 1], 21, 148, GOLD)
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

