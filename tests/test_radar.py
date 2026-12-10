import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from sov_pub_kit.radar import SceneInput, TravelEdge, main, run_radar

ROOT = Path(__file__).resolve().parents[1]


class RadarTests(unittest.TestCase):
    def test_contracts(self):
        app = tomllib.loads((ROOT / "sov-app.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            [app[k] for k in ("schema_version", "app_id", "privacy_tier", "egress")],
            [1, "publishing", "local_only", []],
        )
        sample = json.loads(
            (ROOT / "contracts/v1/radar_report.sample.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            sample,
            run_radar("golden-sample", [SceneInput("sc_01", "I walked down the quiet street.")]),
        )

    def test_detectors(self):
        cases = [
            ("I stood.", {"person": "third"}, {"POV_PERSON_DRIFT"}),
            ('"I am here," he said.', {"person": "third"}, set()),
            ("“I am here,” he said.", {"person": "third"}, set()),
            ("he secretly thought of home.", {}, {"HEAD_HOPPING"}),
            ("She walks.", {}, {"TENSE_DRIFT"}),
            ("I walk.", {}, {"TENSE_DRIFT"}),
            ("They walked.", {"tense": "present"}, {"TENSE_DRIFT"}),
            ("Alice entered.", {"present_characters": ("Bob",)}, {"ABSENT_CHARACTER"}),
            ("I remembered Alice", {"present_characters": ("Bob",)}, set()),
            ('"Hello," Alice said.', {"dead_characters": ("Alice",)}, {"DEAD_CHARACTER_ACTION"}),
        ]
        for text, options, expected in cases:
            with self.subTest(text=text):
                report = run_radar(
                    "b", [SceneInput("s", text, **options)], known_characters=("Alice", "Bob")
                )
                self.assertEqual({f["code"] for f in report["findings"]}, expected)
        scenes = [
            SceneInput("a", "", location_id="home", time_minutes=0, present_characters=("Bob",)),
            SceneInput("b", "", location_id="town", time_minutes=5, present_characters=("Bob",)),
        ]
        edges = [TravelEdge("town", "home", 20), TravelEdge("home", "town", 10)]
        report = run_radar("b", scenes, travel_edges=edges)
        self.assertEqual(
            [(f["code"], f["line_num"]) for f in report["findings"]], [("IMPOSSIBLE_TRAVEL", 1)]
        )
        self.assertTrue(
            all(
                word in report["findings"][0]["message"]
                for word in ("Bob", "home", "town", "5", "10")
            )
        )
        self.assertFalse(report["ok"])
        self.assertEqual(
            run_radar("b", scenes, travel_edges=edges, dismissed={("IMPOSSIBLE_TRAVEL", "b", 1)})[
                "findings"
            ],
            [],
        )

    def test_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.json"
            target = Path(directory) / "reports" / "radar.json"
            for text, expected in (("I walked.", 0), ("Alice entered.", 2)):
                source.write_text(
                    json.dumps(
                        {
                            "book_id": "cli",
                            "scenes": [
                                {"scene_id": "s", "text": text, "dead_characters": ["Alice"]}
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(
                    main(["--input", str(source), "--out-report", str(target)]), expected
                )
                report = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(report["ok"], expected == 0)
                self.assertEqual(report["error_count"], int(expected == 2))
