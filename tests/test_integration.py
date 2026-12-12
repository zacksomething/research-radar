"""Offline integration checks for the installed CLI contract."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from research_radar import __version__
from research_radar.__main__ import main
from research_radar.demo import fill_synthetic_review


class CommandLineTests(unittest.TestCase):
    def test_top_level_help(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([]), 0)
        for command in ("sweep", "scout", "doctor", "demo"):
            self.assertIn(command, output.getvalue())

    def test_module_entry_point(self):
        result = subprocess.run(
            [sys.executable, "-m", "research_radar", "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), __version__)

    def test_doctor_checks_bundled_configs_offline(self):
        output = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("doctor must not use the network")):
            with contextlib.redirect_stdout(output):
                status = main(["doctor", "--json"])
        report = json.loads(output.getvalue())
        self.assertEqual(status, 0, report)
        self.assertEqual(report["status"], "ok")
        names = {check["name"] for check in report["checks"]}
        self.assertTrue({"python", "pyyaml", "clusters", "rubric", "collection", "scout", "demo"} <= names)

    def test_doctor_rejects_invalid_config(self):
        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / "broken.yml"
            broken.write_text("clusters: []\nsources: {}\n", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(["doctor", "--config", str(broken), "--json"])
            report = json.loads(output.getvalue())
            self.assertEqual(status, 1)
            self.assertTrue(any(item["name"] == "clusters" and item["status"] == "error" for item in report["checks"]))

    def test_doctor_accepts_collector_defaults_and_null_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "minimal.yml"
            config.write_text("clusters:\n  Topic:\n    include: [world model]\n    exclude: null\n", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(["doctor", "--config", str(config), "--json"])
            self.assertEqual(status, 0, output.getvalue())

    def test_doctor_reports_missing_rubric(self):
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(["doctor", "--rubric", str(Path(directory) / "missing.yml"), "--json"])
            self.assertEqual(status, 1)
            report = json.loads(output.getvalue())
            self.assertTrue(any(item["name"] == "rubric" and item["status"] == "error" for item in report["checks"]))

    def test_doctor_rejects_semantically_invalid_rubric(self):
        with tempfile.TemporaryDirectory() as directory:
            rubric = Path(directory) / "invalid-rubric.yml"
            rubric.write_text("not_a_rubric: true\n", encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = main(["doctor", "--rubric", str(rubric), "--json"])
            self.assertEqual(status, 1)
            report = json.loads(output.getvalue())
            self.assertTrue(any(item["name"] == "rubric" and item["status"] == "error" for item in report["checks"]))

    def test_demo_is_offline_complete_and_safe_to_repeat(self):
        with tempfile.TemporaryDirectory() as directory:
            for attempt in range(2):
                output = io.StringIO()
                with mock.patch("urllib.request.urlopen", side_effect=AssertionError("offline demo attempted a network request")):
                    with contextlib.redirect_stdout(output):
                        status = main(["demo", "--data-dir", directory])
                self.assertEqual(status, 0, output.getvalue())
                self.assertIn("SYNTHETIC OFFLINE DEMO", output.getvalue())
                manifest = json.loads((Path(directory) / "demo-manifest.json").read_text(encoding="utf-8"))
                self.assertTrue(manifest["offline"])
                self.assertTrue(manifest["synthetic_demo"])
                self.assertEqual(manifest["status"], "complete")
                papers = json.loads(Path(manifest["papers"]).read_text(encoding="utf-8"))
                self.assertEqual(len(papers["papers"]), 2)
                self.assertEqual(len({paper["id"] for paper in papers["papers"]}), 2)
                if attempt == 1:
                    self.assertEqual({paper["change"] for paper in papers["papers"]}, {"seen"})
                evidence = json.loads(Path(manifest["evidence"]).read_text(encoding="utf-8"))
                self.assertEqual(evidence["counts"]["scored_candidates"], 2)
                self.assertEqual(evidence["counts"]["pending_candidates"], 0)
                self.assertTrue(all(item["components"]["effective_stage"] == "unknown" for item in evidence["results"]))
                report = Path(manifest["report"]).read_text(encoding="utf-8")
                self.assertEqual(report.count("SYNTHETIC DEMO:"), 2)
                self.assertNotIn("needs_review", report)
                self.assertEqual(len(manifest["profiles"]), 2)
                for profile_path in manifest["profiles"]:
                    self.assertIn("Synthetic Researcher", Path(profile_path).read_text(encoding="utf-8"))

    def test_synthetic_helper_rejects_real_input(self):
        with self.assertRaises(ValueError):
            fill_synthetic_review({"paper_bundle": {"papers": [{"id": "arxiv:2601.00001", "title": "A real-looking paper"}]}})

    def test_demo_refuses_to_mix_with_non_demo_collection_state(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            source = root / "papers.json"
            source.write_text('[{"id":"external:test","title":"Example paper"}]', encoding="utf-8")
            self.assertEqual(main(["sweep", "--source", "file", "--input", str(source), "--data-dir", directory]), 0)
            state = root / "state" / "papers.json"
            original = state.read_bytes()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["demo", "--data-dir", directory]), 2)
            self.assertEqual(state.read_bytes(), original)
            self.assertFalse((root / "synthetic-input.json").exists())

    def test_demo_publication_failure_preserves_previous_review_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory).resolve()
            manifest = root / "demo-manifest.json"
            review = root / "synthetic-review.json"
            self.assertEqual(main(["demo", "--data-dir", directory]), 0)
            original = (review.read_bytes(), manifest.read_bytes())
            replace = os.replace
            interrupted = False

            def fail_manifest(source, destination):
                nonlocal interrupted
                if Path(destination) == manifest and not interrupted:
                    interrupted = True
                    raise OSError("simulated manifest failure")
                return replace(source, destination)

            with mock.patch("os.replace", side_effect=fail_manifest), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["demo", "--data-dir", directory]), 2)
            self.assertTrue(interrupted)
            self.assertEqual((review.read_bytes(), manifest.read_bytes()), original)
            self.assertEqual(main(["demo", "--data-dir", directory]), 0)

    def test_demo_refuses_unowned_review_without_touching_other_data(self):
        with tempfile.TemporaryDirectory() as directory:
            review = Path(directory) / "synthetic-review.json"
            review.write_text('{"candidates": [{"person": {"name": "Real researcher"}}]}', encoding="utf-8")
            original = review.read_bytes()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["demo", "--data-dir", directory]), 2)
            self.assertEqual(review.read_bytes(), original)
            self.assertFalse((Path(directory) / "synthetic-input.json").exists())
            self.assertFalse((Path(directory) / "state").exists())

    def test_demo_preserves_user_edits_to_previously_generated_review(self):
        with tempfile.TemporaryDirectory() as directory:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["demo", "--data-dir", directory]), 0)
            review = Path(directory) / "synthetic-review.json"
            data = json.loads(review.read_text(encoding="utf-8"))
            data["candidates"][0]["person"]["name"] = "Real researcher added by user"
            review.write_text(json.dumps(data), encoding="utf-8")
            original = review.read_bytes()
            state = (Path(directory) / "state" / "papers.json").read_bytes()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["demo", "--data-dir", directory]), 2)
            self.assertEqual(review.read_bytes(), original)
            self.assertEqual((Path(directory) / "state" / "papers.json").read_bytes(), state)

    def test_legacy_demo_without_ownership_hash_requests_fresh_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["demo", "--data-dir", directory]), 0)
            manifest = Path(directory) / "demo-manifest.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            del data["review_sha256"]
            manifest.write_text(json.dumps(data), encoding="utf-8")
            review = Path(directory) / "synthetic-review.json"
            original = review.read_bytes()
            errors = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
                self.assertEqual(main(["demo", "--data-dir", directory]), 2)
            self.assertIn("fresh demo directory", errors.getvalue())
            self.assertEqual(review.read_bytes(), original)

    def test_public_synthetic_example_matches_packaged_fixture(self):
        root = Path(__file__).resolve().parents[1]
        example = root / "examples" / "synthetic_papers.json"
        bundled = root / "research_radar" / "resources" / "synthetic_papers.json"
        self.assertEqual(json.loads(example.read_text(encoding="utf-8")), json.loads(bundled.read_text(encoding="utf-8")))

    def test_skill_config_copies_match_packaged_defaults(self):
        root = Path(__file__).resolve().parents[1]
        for copy, bundled in (("research-radar/resources/clusters.yml", "clusters.yml"),
                              ("research-radar/resources/scout_rubric.yml", "scout_rubric.yml")):
            with self.subTest(copy=copy):
                self.assertEqual((root / copy).read_bytes(),
                                 (root / "research_radar" / "resources" / bundled).read_bytes())

    def test_public_review_example_renders_offline(self):
        review = Path(__file__).resolve().parents[1] / "examples" / "synthetic_review.json"
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("render must not browse")):
                with contextlib.redirect_stdout(output):
                    status = main(["scout", "render", "--review", str(review), "--data-dir", directory, "--top", "2"])
            self.assertEqual(status, 0, output.getvalue())
            self.assertEqual(json.loads(output.getvalue())["scored"], 2)

    def test_doctor_profile_alias_version_and_subcommand_help_prog(self):
        root = Path(__file__).resolve().parents[1]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(["doctor", "--profile", str(root / "research-radar" / "resources" / "scout_rubric.yml"), "--json"])
        report = json.loads(output.getvalue())
        self.assertEqual(status, 0, report)
        self.assertEqual(report["version"], __version__)
        for subcommand in ("sweep", "scout"):
            result = subprocess.run(
                [sys.executable, "-m", "research_radar", subcommand, "--help"],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("research-radar " + subcommand, result.stdout)

    def test_unified_skill_frontmatter_and_legacy_dirs_removed(self):
        import yaml
        root = Path(__file__).resolve().parents[1]
        self.assertFalse((root / "paper-sweep").exists())
        self.assertFalse((root / "talent-scout").exists())
        skill_md = root / "research-radar" / "SKILL.md"
        self.assertTrue(skill_md.is_file())
        parts = skill_md.read_text(encoding="utf-8").split("---", 2)
        self.assertEqual(len(parts), 3)
        meta = yaml.safe_load(parts[1])
        self.assertEqual(meta["name"], "research-radar")
        self.assertTrue((root / "research-radar" / "references" / "research-protocol.md").is_file())


if __name__ == "__main__":
    unittest.main()
