"""Run from the bot directory with python -m unittest discover -s tests."""
from io import BytesIO
import unittest
from unittest.mock import patch

import main


GAME = dict(awayTeamId=1, homeTeamId=2, awayName="Oklahoma State", homeName="Oregon",
            awayScore=28, homeScore=26, gameId="game-2", status="final", homeUserControlled=True)
WEEK = dict(label="Week 2", games=[GAME], records=[dict(teamId="1", record="1-0")])
# Synthetic catch totals. PRCP reproduces the bad values seen on the old card.
PLAYERS = [
    dict(teamId=1, name="Receiver A", stats=dict(PRRT=6, PRCP=75, PRYD=167, PRTD=1)),
    dict(teamId="2", name="Receiver B", stats=dict(PRRT=8, PRCP=100, PRYD=124, PRTD=2)),
    dict(teamId="1", name="Receiver C", stats=dict(PRRT=9, PRCP=100, PRYD=86)),
]


class Cards(unittest.TestCase):
    def setUp(self):
        self.state = {"icons": {}}
        self.enterContext(patch.object(main, "urlopen", side_effect=AssertionError("unexpected network")))
        self.enterContext(patch.object(main, "save", side_effect=AssertionError("unexpected save")))
        self.enterContext(patch.object(main, "telegram", side_effect=AssertionError("unexpected Telegram")))
        self.enterContext(patch.object(main, "dataset", return_value={"season": 2026, "data": {"weeks": [WEEK]}}))
        self.enterContext(patch.object(main, "league_api", return_value={"data": {"players": PLAYERS}}))

    def test_receiving_leader_by_yards_and_catches_from_prrt(self):
        self.assertEqual(main.leaders(PLAYERS, "1")[2], ("Receiver A", "6 rec  ·  167 yds  ·  1 TD"))
        self.assertEqual(main.leaders(PLAYERS, 2)[2], ("Receiver B", "8 rec  ·  124 yds  ·  2 TD"))

    def test_no_guess_when_prrt_absent_or_null(self):
        for stats in (dict(PRCP=75, PRYD=167), dict(PRCP=100, PRRT=None, PRYD=167)):
            rows = main.leaders([dict(teamId=1, name="Receiver", stats=stats)], 1)
            self.assertEqual(rows[2], ("Receiver", "167 yds"))
        self.assertEqual(main.leaders([dict(teamId=1, stats={"PRCP": 100})], 1)[2], ("—", ""))

    def test_text_fallback(self):
        with patch.object(main, "graphics_error", "no Pillow"), patch.object(main, "send") as send:
            main.manual_cards("/recap", ["2"], "test", self.state)
            output = send.call_args.args[0]
            self.assertIn("6 rec", output)
            self.assertIn("8 rec", output)
            self.assertNotIn("100 rec", output)
            self.assertNotIn("75 rec", output)

    def test_preview_data(self):
        with patch.object(main, "graphics_error", "no Pillow"), patch.object(main, "send") as send:
            main.preview_cards("test", self.state, "SMU | Arkansas")
            output = send.call_args_list[0].args[0]
            self.assertIn("6 rec", output)
            self.assertIn("8 rec", output)

    @unittest.skipIf(main.graphics_error, "Pillow unavailable")
    def test_card_and_recap_generate_correct_labels(self):
        for cmd, args in [("/card", ["game-2"]), ("/recap", ["2"])]:
            with self.subTest(cmd=cmd), patch.object(main, "label", wraps=main.label) as draw, \
                    patch.object(main, "publish") as publish:
                main.manual_cards(cmd, args, "test", self.state)
                labels = [item.args[3] for item in draw.call_args_list]
                self.assertIn("6 REC  ·  167 YDS  ·  1 TD", labels)
                self.assertIn("8 REC  ·  124 YDS  ·  2 TD", labels)
                photo, = publish.call_args.args[1]
                with main.Image.open(BytesIO(photo)) as img:
                    self.assertEqual(img.format, "JPEG")
                    self.assertEqual(img.size, (1440, 1030))
                    img.load()

    @unittest.skipIf(main.graphics_error, "Pillow unavailable")
    def test_repeat_auto_recap_does_not_duplicate(self):
        with patch.object(main, "save") as save, patch.object(main, "publish") as publish:
            for _ in range(2):
                main.recap("test", self.state, 2026, WEEK, [GAME], auto=True)
            publish.assert_called_once()
            save.assert_called_once()
            self.assertEqual(self.state["published_cards"], ["2026/game-2"])

    def test_color_and_conference_lookup(self):
        self.assertEqual(set(main.TEAM_COLORS), set(main.SCHOOLS))
        self.assertEqual(main.school_key("Oklahoma St."), "oklahoma state")
        self.assertEqual(main.match_conference(GAME, WEEK), "Big 12")
        self.assertIsNone(main.match_conference(dict(GAME, homeName="Arkansas"), WEEK))
        self.assertIsNone(main.match_conference(GAME, dict(label="National Championship")))

    def test_badge_coverage_and_aliases(self):
        names = {k for k in main.BADGES if not k.startswith("conf:")}
        self.assertEqual(len(names), 138)
        self.assertTrue(set(main.SCHOOLS) <= names)
        self.assertEqual(set(main.BADGES) - names, {"conf:" + c for c in main.CONFERENCES})
        for key in names:
            self.assertEqual(main.school_key(main.BADGES[key]["name"]), key)
        for name, key in [("Pittsburgh", "pitt"), ("Pitt", "pitt"), ("Utah", "utah"),
                          ("Arkansas Razorbacks", "arkansas"), ("Arkansas St.", "arkansas state"),
                          ("Illinois", "illinois"), ("Miami (OH)", "miami oh")]:
            self.assertEqual(main.school_key(name), key)

    @unittest.skipIf(main.graphics_error, "Pillow unavailable")
    def test_all_vector_originals_and_renders(self):
        for key, entry in main.BADGES.items():
            with self.subTest(key=key):
                svg = main.pack_bytes(f'svg/{entry["slug"]}.svg')
                self.assertIn(b"<svg", svg)
                self.assertNotIn(b"<image", svg)
                mark = main.local_badge(key)
                self.assertEqual(mark.mode, "RGBA")
                self.assertEqual(max(mark.size), 768)
                self.assertIsNotNone(mark.getbbox())

    @unittest.skipIf(main.graphics_error, "Pillow unavailable")
    def test_real_logos_in_both_preview_matchups(self):
        self.state["icons"] = {"arkansas": "123", "utah": "456"}
        for query in ("Illinois | Arkansas", "Utah | Pittsburgh"):
            with self.subTest(query=query), patch.object(main, "paste_badge", wraps=main.paste_badge) as paste, \
                    patch.object(main, "publish") as publish:
                main.preview_cards("test", self.state, query)
                publish.assert_called_once()
                self.assertEqual(paste.call_count, 2)
                for call, school in zip(paste.call_args_list, query.split(" | ")):
                    self.assertIs(call.args[1], main.local_badge(main.school_key(school)))
                    self.assertIsNotNone(call.args[1])
