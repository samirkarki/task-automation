import json
import tempfile
import unittest
from pathlib import Path

from common.stock_media import extract_concise_keywords
from common.tts_engine import infer_kokoro_lang_code
from podcast.db import (
    create_episode,
    get_series,
    init_db,
    list_guests,
    list_series,
)
from podcast.ingest import compute_rpm_score, extract_fact_sheet
from podcast.pipeline import run_episode_pipeline
from podcast.script_gen import (
    choose_anti_template_variants,
    detect_banned_advice,
    find_ungrounded_numbers,
    requires_manual_review,
)


class PodcastPipelineTests(unittest.TestCase):
    def test_kokoro_lang_code_inference(self):
        self.assertEqual(infer_kokoro_lang_code("af_heart"), "a")
        self.assertEqual(infer_kokoro_lang_code("am_michael"), "a")
        self.assertEqual(infer_kokoro_lang_code("bf_emma"), "b")
        self.assertEqual(infer_kokoro_lang_code("bm_george"), "b")

    def test_extract_concise_keywords(self):
        kws = extract_concise_keywords(
            "dramatic modern shot showing cloud servers data center",
            fallback_terms=["economics", "finance"],
        )
        self.assertTrue(len(kws) >= 3)
        self.assertIn("cloud servers", kws[0])
        self.assertIn("economics", kws)

    def test_db_init_and_idempotent_seeding(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "podcast.db"
            init_db(db_path)
            init_db(db_path)  # idempotent
            guests = {g["id"] for g in list_guests(db_path)}
            self.assertEqual(guests, {"daniel", "claire", "rohan"})
            series_slugs = {s["slug"] for s in list_series(db_path)}
            self.assertEqual(
                series_slugs,
                {"ai-cloud-economics", "household-costs-rates", "trade-energy-supply"},
            )

    def test_anti_template_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "podcast.db"
            init_db(db_path)
            s = get_series("ai-cloud-economics", db_path=db_path)
            h1, l1 = choose_anti_template_variants(s["id"], db_path=db_path)
            ep = create_episode(s["id"], s["guest_id"], 1, db_path=db_path)
            # Simulate saving previous hook & layout
            from podcast.db import update_episode
            update_episode(ep["id"], db_path=db_path, hook_style=h1, layout_preset=l1)
            h2, l2 = choose_anti_template_variants(s["id"], db_path=db_path)
            self.assertNotEqual(h1, h2)
            self.assertNotEqual(l1, l2)

    def test_fact_sheet_and_number_grounding(self):
        fs = extract_fact_sheet(
            headline="Cloud spending climbs 28%",
            body="On March 18, 2025, capital expenditure rose 28% while inference bills grew 14%.",
            source_url="https://example.com/report",
            source_name="Gartner",
        )
        self.assertIn("28%", fs["percentages"])
        self.assertIn("14%", fs["percentages"])
        self.assertEqual(fs["derived"]["percentage_spread"], "14.0%")
        self.assertEqual(find_ungrounded_numbers("Spending rose 28% while bills rose 14%.", fs), [])
        self.assertIn("99%", find_ungrounded_numbers("Spending rose 99% overnight.", fs))

    def test_rpm_score_and_safety_filters(self):
        self.assertGreater(compute_rpm_score("Cloud GPU capex lifts margins and salaries"), 50.0)
        self.assertTrue(detect_banned_advice("You should definitely buy now for guaranteed returns!"))
        self.assertFalse(detect_banned_advice("Companies face higher cloud margins next quarter."))
        self.assertTrue(requires_manual_review("The new antitrust lawsuit could reshape platform fees."))
        self.assertFalse(requires_manual_review("Enterprise cloud pricing shifted slightly this quarter."))

    def test_dry_run_pipeline_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "podcast.db"
            res = run_episode_pipeline(
                series_identifier="ai-cloud-economics",
                target_mode="standard_5m",
                dry_run=True,
                db_path=db_path,
            )
            self.assertTrue(res["dry_run"])
            manifest_path = Path(res["manifest_path"])
            self.assertTrue(manifest_path.exists())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertTrue(manifest["containsSyntheticMedia"])
            self.assertEqual(len(manifest["shorts"]), 3)
            self.assertIn("Disclosure & Disclaimer:", manifest["description"])


if __name__ == "__main__":
    unittest.main()
