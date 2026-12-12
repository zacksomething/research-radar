import copy
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research_radar import scout


def bundle_fixture():
    return {
        "schema_version": 1,
        "run": {"id": "test-run-20260919", "status": "complete",
                "window": {"start": "2026-09-18", "end": "2026-09-19"}, "sources": []},
        "papers": [
            {"id": "arxiv:synthetic-001", "title": "Synthetic paper, not a real finding",
             "abstract": "Synthetic fixture only", "authors": [{"name": "Synthetic Researcher", "affiliations": []},
                         {"name": "Second Author", "affiliations": []}],
             "url": "https://fixture-host.net/paper", "pdf_url": "https://fixture-host.net/paper.pdf",
             "published": "2026-09-18", "updated": "2026-09-18", "sources": ["fixture"],
             "hf_upvotes": 0, "clusters": ["Test"], "primary_cluster": "Test", "prior": -2.0,
             "prior_signals": [], "change": "new"},
        ],
    }


def complete_candidate(review, known_company=False, stage="seed", confidence="high"):
    candidate = review["candidates"][0]
    paper_id, person_id, company_id = candidate["paper_id"], "synthetic:person:001", "synthetic:company:001"
    candidate["review_status"] = "complete"
    candidate["open_questions"] = ["Synthetic fixture: no real uncertainty was investigated"]
    candidate["triage"] = {"status": "reviewed", "relevant": True, "abstract_score": 3,
                            "reason": "Synthetic relevance assessment"}
    candidate["person"] = {"id": person_id, "name": "Synthetic Researcher", "status": "verified",
                            "role": "co-first author", "affiliation": "Synthetic Lab", "evidence_ids": ["person"]}
    review["evidence"] = [
        {"id": "paper", "url": "https://fixture-host.net/paper.pdf", "checked_at": "2026-09-19T08:00:00Z",
         "source_date": None, "kind": "paper_full_text", "entity_ids": [paper_id],
         "note": "Synthetic full text fixture; not a real evaluation"},
        {"id": "person", "url": "https://fixture-host.net/researcher", "checked_at": "2026-09-19",
         "source_date": "2026-09-18", "kind": "author_homepage", "entity_ids": [person_id, paper_id],
         "note": "Synthetic identity and professional location fixture"},
    ]
    for name, assessment in candidate["assessment"].items():
        assessment.update(score=4, reason="Synthetic scored assessment",
                          evidence_ids=["person" if name in {"team", "reachability"} else "paper"])
    candidate["assessment"]["technical"]["scope"] = "full_text"
    if known_company:
        candidate["company"].update(id=company_id, name="Synthetic Company", status="verified", evidence_ids=["company"])
        candidate["relationship"].update(status="verified", type="founder", person_id=person_id,
                                         company_id=company_id, evidence_ids=["company"])
        candidate["financing"].update(status="verified", stage=stage, confidence=confidence,
                                      company_id=company_id, evidence_ids=["funding"])
        review["evidence"].extend([
            {"id": "company", "url": "https://fixture-host.net/company", "checked_at": "2026-09-19",
             "source_date": None, "kind": "company", "entity_ids": [person_id, company_id],
             "note": "Synthetic company-founder link"},
            {"id": "funding", "url": "https://fixture-host.net/funding", "checked_at": "2026-09-19",
             "source_date": "2026-09-17", "kind": "funding_announcement", "entity_ids": [company_id],
             "note": "Synthetic financing event"},
        ])
    return candidate


class ScoutTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.papers = self.root / "papers.json"
        self.review_path = self.root / "review.json"
        self.bundle = bundle_fixture()
        self.save(self.papers, self.bundle)

    def save(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def prepared(self, limit=None):
        review = scout.prepare(self.papers, self.review_path, limit, overwrite=True)
        review["as_of"] = review["prepared_at"] = "2026-09-19"
        return review

    def rendered(self, review):
        self.save(self.review_path, review)
        result = scout.render(self.review_path, self.root / "data")
        audit = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))
        return result, audit

    def test_prepare_preserves_complete_bundle_and_does_not_prior_filter(self):
        other = copy.deepcopy(self.bundle["papers"][0])
        other.update(id="arxiv:synthetic-002", prior=100)
        self.bundle["papers"].append(other)
        self.save(self.papers, self.bundle)
        review = self.prepared()
        self.assertEqual(review["paper_bundle"], self.bundle)
        self.assertEqual([c["paper_id"] for c in review["candidates"]], [p["id"] for p in self.bundle["papers"]])
        limited = self.prepared(limit=1)
        self.assertEqual(limited["selection"]["omitted_paper_ids"], [other["id"]])
        self.assertEqual(limited["paper_bundle"], self.bundle)

    def test_unfilled_review_stays_needs_review_without_scores_or_profiles(self):
        result, audit = self.rendered(self.prepared())
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["profiles"], [])
        self.assertIsNone(audit["results"][0]["score"])
        self.assertIn("needs_review", Path(result["report"]).read_text(encoding="utf-8"))

    def test_unknown_stage_scores_with_uncertainty_and_no_bonus(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["visibility"].update(status="verified", value="low", reason="Synthetic positive visibility review", evidence_ids=["person"])
        result, audit = self.rendered(review)
        evaluated = audit["results"][0]
        self.assertEqual(result["status"], "complete")
        self.assertEqual(evaluated["score"], 6.0)
        self.assertEqual(evaluated["components"]["visibility_bonus"], 0)
        self.assertEqual(evaluated["components"]["effective_stage"], "unknown")

    def test_confirmed_early_company_is_deterministic(self):
        review = self.prepared()
        candidate = complete_candidate(review, known_company=True)
        candidate["visibility"].update(status="verified", value="low", reason="Synthetic bounded review", evidence_ids=["company"])
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["score"], 9.6)

    def test_verified_fact_without_evidence_fails(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["person"]["evidence_ids"] = []
        with self.assertRaisesRegex(ValueError, "requires evidence"):
            self.rendered(review)

    def test_wrong_company_financing_fails_instead_of_dropping(self):
        review = self.prepared()
        candidate = complete_candidate(review, known_company=True, stage="c_plus")
        candidate["financing"]["company_id"] = "synthetic:wrong-company"
        with self.assertRaisesRegex(ValueError, "company identifier"):
            self.rendered(review)

    def test_stage_hard_drop_requires_link_and_medium_or_high_confidence(self):
        review = self.prepared()
        candidate = complete_candidate(review, known_company=True, stage="c_plus")
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "excluded_stage")
        candidate["financing"]["confidence"] = "low"
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")
        self.assertEqual(audit["results"][0]["score"], 6)
        candidate["financing"]["confidence"] = "high"
        candidate["relationship"].update(status="unknown", evidence_ids=[], person_id=None, company_id=None, type=None)
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")
        self.assertEqual(audit["results"][0]["components"]["effective_stage"], "unknown")

    def test_undated_or_old_financing_never_hard_drops(self):
        for date in (None, "2020-01-01"):
            with self.subTest(date=date):
                review = self.prepared()
                complete_candidate(review, known_company=True, stage="c_plus")
                review["evidence"][-1]["source_date"] = date
                _, audit = self.rendered(review)
                result = audit["results"][0]
                self.assertEqual(result["status"], "scored")
                self.assertEqual(result["components"]["effective_stage"], "unknown")
                self.assertFalse(result["financing_freshness"]["usable"])

    def test_explicitly_stale_financing_retains_history_but_does_not_drop(self):
        review = self.prepared()
        candidate = complete_candidate(review, known_company=True, stage="c_plus")
        candidate["financing"].update(status="stale", reason="Funding record requires a fresh check")
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")
        self.assertEqual(audit["results"][0]["candidate"]["financing"]["stage"], "c_plus")
        self.assertEqual(audit["results"][0]["components"]["effective_stage"], "unknown")

    def test_employer_or_collaborator_financing_is_not_the_candidates_stage(self):
        for relation in ("employee", "advisor", "research_collaborator"):
            for stage in ("seed", "c_plus", "public"):
                with self.subTest(relation=relation, stage=stage):
                    review = self.prepared()
                    candidate = complete_candidate(review, known_company=True, stage=stage)
                    candidate["relationship"]["type"] = relation
                    candidate["visibility"].update(status="verified", value="low", reason="Synthetic bounded review", evidence_ids=["company"])
                    _, audit = self.rendered(review)
                    result = audit["results"][0]
                    self.assertEqual(result["status"], "scored")
                    self.assertEqual(result["components"]["effective_stage"], "unknown")
                    self.assertEqual(result["components"]["visibility_bonus"], 0)
                    self.assertEqual(result["score"], 6)
                    self.assertNotIn("Financing was explicitly marked stale", result["reasons"])

    def test_old_checked_date_cannot_be_refreshed_by_only_changing_source_date(self):
        review = self.prepared()
        complete_candidate(review, known_company=True, stage="c_plus")
        review["evidence"][-1]["checked_at"] = "2020-01-01"
        with self.assertRaisesRegex(ValueError, "source_date is after checked_at"):
            self.rendered(review)

    def test_financing_snapshot_is_stable_and_as_of_is_required(self):
        review = self.prepared()
        complete_candidate(review, known_company=True, stage="c_plus")
        _, audit = self.rendered(review)
        self.assertEqual(audit["as_of"], "2026-09-19")
        self.assertEqual(audit["results"][0]["status"], "excluded_stage")
        del review["as_of"]
        with self.assertRaisesRegex(ValueError, "review.as_of"):
            self.rendered(review)

    def test_missing_work_cannot_be_completed_by_flag_alone(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["assessment"]["team"]["score"] = None
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "needs_review")
        self.assertIsNone(audit["results"][0]["score"])

    def test_abstract_only_cannot_stand_in_for_technical_review(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["assessment"]["technical"]["scope"] = "abstract_only"
        with self.assertRaisesRegex(ValueError, "full_text scope"):
            self.rendered(review)

    def test_evidence_kind_and_entity_binding_are_checked(self):
        review = self.prepared()
        complete_candidate(review, known_company=True)
        review["evidence"][-1]["entity_ids"] = ["wrong-company"]
        with self.assertRaisesRegex(ValueError, "bound to entity"):
            self.rendered(review)

    def test_missing_checked_at_is_rejected(self):
        review = self.prepared()
        complete_candidate(review)
        del review["evidence"][0]["checked_at"]
        with self.assertRaisesRegex(ValueError, "checked_at"):
            self.rendered(review)

    def test_unverified_stage_cannot_claim_unfunded_or_mature(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["financing"]["stage"] = "c_plus"
        with self.assertRaisesRegex(ValueError, "unverified financing"):
            self.rendered(review)

    def test_failed_lookup_needs_a_record_of_the_source_attempt(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["company"].update(status="inaccessible", reason="Login required")
        with self.assertRaisesRegex(ValueError, "requires evidence"):
            self.rendered(review)
        review["evidence"].append({"id": "attempt", "url": "https://fixture-host.net/directory",
                                   "checked_at": "2026-09-19", "source_date": None,
                                   "kind": "database", "entity_ids": [], "note": "Synthetic login wall"})
        candidate["company"]["evidence_ids"] = ["attempt"]
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["components"]["effective_stage"], "unknown")

    def test_repeat_run_does_not_touch_manual_notes(self):
        review = self.prepared()
        complete_candidate(review)
        notes = self.root / "data" / "Researchers" / "Synthetic Researcher.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("Manually authored notes", encoding="utf-8")
        first, _ = self.rendered(review)
        before = Path(first["report"]).read_bytes()
        second, _ = self.rendered(review)
        self.assertEqual(first, second)
        self.assertEqual(before, Path(second["report"]).read_bytes())
        self.assertEqual(notes.read_text(encoding="utf-8"), "Manually authored notes")
        self.assertTrue(all("/generated/" in path for path in second["profiles"]))

    def test_prepare_preserves_existing_completed_review_unless_overwrite_is_explicit(self):
        review = self.prepared()
        complete_candidate(review)
        review["candidates"][0]["notes"] = ["Manual research must survive accidental preparation"]
        self.save(self.review_path, review)
        previous = self.review_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "already exists.*--overwrite"):
            scout.prepare(self.papers, self.review_path)
        self.assertEqual(self.review_path.read_bytes(), previous)
        reset = scout.prepare(self.papers, self.review_path, overwrite=True)
        self.assertEqual(reset["evidence"], [])
        self.assertEqual(reset["candidates"][0]["review_status"], "needs_review")

    def test_prepare_never_overwrites_input_or_its_links(self):
        before = self.papers.read_bytes()
        aliases = [self.papers, self.root / "hardlink.json", self.root / "symlink.json"]
        os.link(self.papers, aliases[1])
        aliases[2].symlink_to(self.papers)
        for alias in aliases:
            with self.subTest(path=alias), self.assertRaisesRegex(ValueError, "must differ from the input"):
                scout.prepare(self.papers, alias, overwrite=True)
            self.assertEqual(self.papers.read_bytes(), before)

    def test_prepare_preserves_source_named_like_the_old_temporary_file(self):
        source = self.review_path.with_name(self.review_path.name + ".tmp")
        self.save(source, self.bundle)
        before = source.read_bytes()
        review = scout.prepare(source, self.review_path)
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(review["paper_bundle"], self.bundle)
        self.assertEqual(json.loads(self.review_path.read_text())["paper_bundle"], self.bundle)

    def test_prepare_preserves_existing_user_tmp_file_and_cleans_its_own_on_failure(self):
        user_tmp = self.review_path.with_name(self.review_path.name + ".tmp")
        user_tmp.write_text("User content unrelated to preparation", encoding="utf-8")
        before = user_tmp.read_bytes()
        scout.prepare(self.papers, self.review_path)
        previous_review = self.review_path.read_bytes()
        self.assertEqual(user_tmp.read_bytes(), before)
        with patch.object(scout.os, "replace", side_effect=OSError("Injected prepare publication failure")):
            with self.assertRaisesRegex(OSError, "Injected prepare publication failure"):
                scout.prepare(self.papers, self.review_path, overwrite=True)
        self.assertEqual(user_tmp.read_bytes(), before)
        self.assertEqual(self.review_path.read_bytes(), previous_review)
        self.assertEqual(list(self.root.glob(".review.json.*.tmp")), [])

    def test_prepare_cli_overwrite_is_explicit(self):
        self.prepared()
        args = ["prepare", "--papers", str(self.papers), "--out", str(self.review_path)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(scout.main(args), 2)
            self.assertEqual(scout.main(args + ["--overwrite"]), 0)

    def test_person_evidence_must_bind_the_candidate_to_the_paper(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        review["evidence"][1]["entity_ids"] = [candidate["person"]["id"]]
        with self.assertRaisesRegex(ValueError, "authorship evidence.*person.id.*candidate.paper_id"):
            self.rendered(review)
        review["evidence"][1]["entity_ids"].append(candidate["paper_id"])
        review["evidence"][1]["kind"] = "funding_announcement"
        with self.assertRaisesRegex(ValueError, "authorship evidence"):
            self.rendered(review)
        review["evidence"][1]["kind"] = "author_homepage"
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")

    def test_nonfinancing_evidence_dates_respect_review_snapshot(self):
        for eid in ("paper", "person"):
            review = self.prepared()
            complete_candidate(review)
            evidence = next(e for e in review["evidence"] if e["id"] == eid)
            evidence["checked_at"] = "2027-01-02"
            with self.subTest(evidence=eid), self.assertRaisesRegex(ValueError, "checked_at is after review.as_of"):
                self.rendered(review)
            evidence["checked_at"] = "2026-09-19"
            evidence["source_date"] = "2026-09-20"
            with self.subTest(evidence=eid), self.assertRaisesRegex(ValueError, "source_date is after checked_at"):
                self.rendered(review)
            evidence["source_date"] = None
            _, audit = self.rendered(review)
            self.assertEqual(audit["results"][0]["status"], "scored")

    def test_rerender_removes_only_obsolete_tool_profiles_from_this_run(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        first, _ = self.rendered(review)
        old_profile = Path(first["profiles"][0])
        manual = old_profile.parent / "person-ffffffffffffffff.md"
        manual.write_text("Manual file even though it resembles a generated profile\n" + scout.GENERATED_PROFILE_MARKER)
        other_run = old_profile.parent.parent / "another-run" / old_profile.name
        other_run.parent.mkdir()
        other_run.write_bytes(old_profile.read_bytes())
        symlink = old_profile.parent / "person-aaaaaaaaaaaaaaaa.md"
        symlink.symlink_to(other_run)
        candidate["triage"].update(relevant=False, reason="Reviewed as out of scope")
        second, audit = self.rendered(review)
        self.assertEqual(second["profiles"], [])
        self.assertEqual(audit["generated_profiles"], [])
        self.assertFalse(old_profile.exists())
        self.assertTrue(manual.exists())
        self.assertTrue(other_run.exists())
        self.assertTrue(symlink.is_symlink())

    def test_failed_render_commit_restores_previous_report_audit_and_profiles(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        first, _ = self.rendered(review)
        paths = [Path(first["report"]), Path(first["evidence"])] + [Path(p) for p in first["profiles"]]
        previous = {path: path.read_bytes() for path in paths}
        candidate["triage"].update(relevant=False, reason="Reviewed as out of scope")
        self.save(self.review_path, review)
        replace = scout.os.replace
        def fail_audit_once(source, destination):
            if Path(destination) == Path(first["evidence"]) and Path(source).name.startswith("new-"):
                raise OSError("Injected audit publication failure")
            return replace(source, destination)
        with patch.object(scout.os, "replace", side_effect=fail_audit_once):
            with self.assertRaisesRegex(OSError, "Injected audit publication failure"):
                scout.render(self.review_path, self.root / "data")
        for path in paths:
            self.assertEqual(path.read_bytes(), previous[path])
        self.assertEqual(list((self.root / "data").glob(".scout-render-*")), [])

    def test_staging_cleanup_failure_does_not_turn_published_output_into_failure(self):
        review = self.prepared()
        complete_candidate(review)
        with patch.object(scout.shutil, "rmtree", side_effect=OSError("Injected cleanup failure")), contextlib.redirect_stderr(io.StringIO()) as warning:
            result, audit = self.rendered(review)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(audit["status"], "complete")
        self.assertTrue(Path(result["profiles"][0]).exists())
        self.assertIn("staging cleanup failed", warning.getvalue())

    def test_keyboard_interrupt_after_real_replace_restores_every_old_output(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        first, _ = self.rendered(review)
        paths = [Path(first["report"]), Path(first["evidence"])] + [Path(p) for p in first["profiles"]]
        previous = {path: path.read_bytes() for path in paths}
        candidate["assessment"]["technical"]["score"] = 1
        self.save(self.review_path, review)
        replace = scout.os.replace
        for interrupted_path in paths:
            with self.subTest(replaced_output=interrupted_path.name):
                def interrupt_after_replace(source, destination):
                    replace(source, destination)
                    if Path(source).name.startswith("new-") and Path(destination) == interrupted_path:
                        raise KeyboardInterrupt("Injected after completed replacement")
                with patch.object(scout.os, "replace", side_effect=interrupt_after_replace):
                    with self.assertRaises(KeyboardInterrupt):
                        scout.render(self.review_path, self.root / "data")
                for path in paths:
                    self.assertEqual(path.read_bytes(), previous[path])
                self.assertEqual(list((self.root / "data").glob(".scout-render-*")), [])

    def test_interrupt_during_rollback_keeps_remaining_recovery_files(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        first, _ = self.rendered(review)
        old_report = Path(first["report"]).read_bytes()
        old_profile = Path(first["profiles"][0]).read_bytes()
        candidate["assessment"]["technical"]["score"] = 1
        self.save(self.review_path, review)
        replace = scout.os.replace
        def interrupt_during_recovery(source, destination):
            replace(source, destination)
            if Path(destination) == Path(first["evidence"]):
                if Path(source).name.startswith("new-"):
                    raise OSError("Injected publication failure after replacement")
                raise KeyboardInterrupt("Injected interruption during rollback")
        with patch.object(scout.os, "replace", side_effect=interrupt_during_recovery):
            with self.assertRaises(KeyboardInterrupt):
                scout.render(self.review_path, self.root / "data")
        recovery_dirs = list((self.root / "data").glob(".scout-render-*"))
        self.assertEqual(len(recovery_dirs), 1)
        recovery_contents = [p.read_bytes() for p in recovery_dirs[0].glob("old-*")]
        self.assertIn(old_report, recovery_contents)
        self.assertIn(old_profile, recovery_contents)

    def test_omitted_candidates_remain_unreviewed(self):
        second = copy.deepcopy(self.bundle["papers"][0])
        second["id"] = "arxiv:synthetic-002"
        self.bundle["papers"].append(second)
        self.save(self.papers, self.bundle)
        review = self.prepared(limit=1)
        complete_candidate(review)
        result, audit = self.rendered(review)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(audit["counts"]["omitted_unreviewed"], 1)

    def test_partial_source_run_is_not_reported_complete(self):
        review = self.prepared()
        complete_candidate(review)
        review["paper_bundle"]["run"]["status"] = "partial"
        result, _ = self.rendered(review)
        self.assertEqual(result["status"], "partial_source")

    def test_upstream_gaps_remain_visible_in_validation_and_reporting(self):
        for gap in ({"sources": [{"name": "arxiv", "truncated": True}]},
                    {"input_run": {"input_run": {"status": "failed"}}}):
            review = self.prepared()
            complete_candidate(review)
            review["paper_bundle"]["run"].update(gap)
            result, audit = self.rendered(review)
            with self.subTest(gap=gap):
                self.assertEqual(scout.validate(self.review_path)["status"], "partial_source")
                self.assertEqual(audit["source_status"], "partial")
                self.assertEqual(audit["run"]["status"], "complete")
                self.assertIn("来源状态: `partial`", Path(result["report"]).read_text())

    def test_review_with_a_missing_paper_is_rejected(self):
        review = self.prepared()
        review["paper_bundle"]["run"]["paper_count"] = 2
        with self.assertRaisesRegex(ValueError, "paper_count"):
            self.rendered(review)

    def test_prepare_rejects_non_array_byline_before_writing(self):
        self.bundle["papers"][0]["authors"] = "One Author"
        self.save(self.papers, self.bundle)
        with self.assertRaisesRegex(ValueError, "authors"):
            scout.prepare(self.papers, self.review_path, per_author=True)
        self.assertFalse(self.review_path.exists())

    def test_per_author_requires_every_selected_byline_slot(self):
        review = scout.prepare(self.papers, self.review_path, per_author=True)
        complete_candidate(review)
        second = review["candidates"].pop()
        for count in (2, 1):
            review["selection"]["candidates"] = count
            self.save(self.review_path, review)
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "candidates|author_index"):
                scout.validate(self.review_path)
        review["candidates"].append(second)
        review["selection"]["candidates"] = 2
        second["author_index"] = None
        with self.assertRaisesRegex(ValueError, "author_index"):
            self.rendered(review)
        self.assertFalse((self.root / "data").exists())

    def test_authorless_and_legacy_packets_can_still_be_reviewed(self):
        self.bundle["papers"][0]["authors"] = []
        self.save(self.papers, self.bundle)
        review = scout.prepare(self.papers, self.review_path, per_author=True)
        self.assertEqual(scout.validate(self.review_path)["counts"]["pending_candidates"], 1)
        del review["selection"]["mode"], review["selection"]["candidates"]
        self.save(self.review_path, review)
        self.assertEqual(scout.validate(self.review_path)["status"], "needs_review")

    def test_verified_entities_have_separate_ids(self):
        for collision in ("paper", "person"):
            review = self.prepared()
            candidate = complete_candidate(review, known_company=True, stage="c_plus")
            duplicate_id = candidate["person"]["id"] if collision == "person" else candidate["paper_id"]
            old_id = candidate["company"]["id"]
            candidate["company"]["id"] = duplicate_id
            candidate["relationship"]["company_id"] = duplicate_id
            candidate["financing"]["company_id"] = duplicate_id
            for item in review["evidence"]:
                item["entity_ids"] = [duplicate_id if key == old_id else key for key in item["entity_ids"]]
            with self.subTest(collision=collision), self.assertRaisesRegex(ValueError, "distinct"):
                self.rendered(review)

    def test_unconfirmed_role_does_not_appear_as_fact(self):
        review = self.prepared()
        candidate = complete_candidate(review, known_company=True)
        candidate["relationship"].update(status="ambiguous", reason="Conflicting roles")
        result, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["effective_stage"], "unknown")
        self.assertEqual(audit["results"][0]["candidate"]["relationship"]["type"], "founder")
        for file in (result["report"], *result["profiles"]):
            content = Path(file).read_text(encoding="utf-8")
            self.assertIn(" / 关系有歧义", content)
            self.assertNotIn(" / founder", content)

    def test_prepare_carries_synthetic_status_from_an_imported_run(self):
        self.bundle["run"]["input_run"] = {"synthetic_demo": True}
        self.save(self.papers, self.bundle)
        scout.prepare(self.papers, self.review_path)
        self.assertTrue(scout.validate(self.review_path)["synthetic_demo"])
        result = scout.render(self.review_path, self.root / "data")
        self.assertIn(scout.SYNTHETIC_BANNER, Path(result["report"]).read_text(encoding="utf-8"))

    def test_rerendering_a_subset_preserves_full_report_and_profiles(self):
        second = copy.deepcopy(self.bundle["papers"][0])
        second["id"] = "arxiv:synthetic-002"
        self.bundle["papers"].append(second)
        self.save(self.papers, self.bundle)
        full = self.prepared()
        complete_candidate(full)
        first, _ = self.rendered(full)
        original = {Path(p): Path(p).read_bytes() for p in
                    (first["report"], first["evidence"], *first["profiles"])}
        subset = self.prepared(limit=1)
        other, _ = self.rendered(subset)
        self.assertNotEqual(first["report"], other["report"])
        self.assertEqual(self.rendered(subset)[0], other)
        for path, content in original.items():
            self.assertEqual(path.read_bytes(), content)

    def test_full_render_preserves_legacy_unscoped_subset(self):
        review = self.prepared()
        complete_candidate(review)
        run = review["paper_bundle"]["run"]
        folder = self.root / "data" / "Research"
        folder.mkdir(parents=True)
        legacy_base = folder / ("团队雷达_" + run["id"])
        legacy_report = legacy_base.with_suffix(".md")
        legacy_audit = legacy_base.with_suffix(".evidence.json")
        legacy_report.write_text("Old filtered report")
        self.save(legacy_audit, {"run": run, "results": [], "selection": {"mode": "per_author"}})
        before = legacy_audit.read_bytes()
        result, _ = self.rendered(review)
        self.assertEqual(result, self.rendered(review)[0])
        self.assertEqual(legacy_report.read_text(), "Old filtered report")
        self.assertEqual(legacy_audit.read_bytes(), before)

    def test_invalid_profile_and_parameters_are_rejected(self):
        profile = scout.load_profile()
        profile["weights"]["technical"] = 0.99
        path = self.root / "bad.yml"
        path.write_text(json.dumps(profile), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "sum to 1"):
            scout.load_profile(path)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            self.prepared(limit=0)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            scout.render(self.review_path, self.root, top=0)

    # --- v0.2.0 adversarial regressions ---

    def test_verified_person_must_appear_in_the_paper_byline(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["person"]["name"] = "Totally Different Person"
        with self.assertRaisesRegex(ValueError, "not in the author list"):
            self.rendered(review)
        candidate["person"]["listed_name"] = "researcher, SYNTHETIC"
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")

    def test_author_index_pins_the_byline_slot(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["author_index"] = 1
        with self.assertRaisesRegex(ValueError, "author #1"):
            self.rendered(review)
        candidate["author_index"] = 5
        with self.assertRaisesRegex(ValueError, "author_index"):
            self.rendered(review)

    def test_single_paper_source_cannot_back_team_and_reachability(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        review["evidence"][0]["entity_ids"].append(candidate["person"]["id"])
        for name in ("team", "reachability"):
            candidate["assessment"][name]["evidence_ids"] = ["paper"]
            with self.subTest(dimension=name), self.assertRaisesRegex(ValueError, name + " score requires"):
                self.rendered(review)
            candidate["assessment"][name]["evidence_ids"] = ["person"]

    def test_placeholder_and_private_hosts_are_rejected_outside_demo(self):
        for url in ("https://example.org/x", "https://foo.example/x", "https://site.invalid/x",
                    "http://localhost/x", "http://127.0.0.1/x", "http://10.0.0.2/x"):
            review = self.prepared()
            complete_candidate(review)
            review["evidence"][0]["url"] = url
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "reserved, local or private host"):
                self.rendered(review)

    def test_synthetic_bundle_cannot_be_rendered_as_real_review(self):
        review = self.prepared()
        complete_candidate(review)
        review["paper_bundle"]["run"]["synthetic_demo"] = True
        with self.assertRaisesRegex(ValueError, "synthetic"):
            self.rendered(review)

    def test_complete_requires_explicit_open_questions(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["open_questions"] = None
        with self.assertRaisesRegex(ValueError, "open_questions"):
            self.rendered(review)
        candidate["open_questions"] = []
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")

    def test_per_author_prepare_maps_the_whole_team(self):
        review = scout.prepare(self.papers, self.review_path, per_author=True, overwrite=True)
        self.assertEqual([c["author_index"] for c in review["candidates"]], [0, 1])
        self.assertEqual(review["candidates"][1]["person"]["listed_name"], "Second Author")
        self.assertEqual(len({c["id"] for c in review["candidates"]}), 2)
        review["as_of"] = "2026-09-19"
        first = complete_candidate(review)
        second = review["candidates"][1]
        second["person"]["id"] = "synthetic:person:002"
        result, audit = self.rendered(review)
        self.assertEqual(audit["selection"]["selected"], 1)
        self.assertEqual([r["status"] for r in audit["results"]], ["scored", "needs_review"])
        report = Path(result["report"]).read_text(encoding="utf-8")
        self.assertIn("Second Author（待核实）", report)
        self.assertIn(Path(result["evidence"]).name, report)
        second["person"]["id"] = first["person"]["id"]
        with self.assertRaisesRegex(ValueError, "same paper and person.id"):
            self.rendered(review)

    def test_refresh_advances_cutoff_for_multi_day_research(self):
        review = self.prepared()
        complete_candidate(review)
        review["evidence"][0]["checked_at"] = "2026-09-21"
        with self.assertRaisesRegex(ValueError, "scout refresh"):
            self.rendered(review)
        self.save(self.review_path, review)
        with self.assertRaisesRegex(ValueError, "between"):
            scout.refresh(self.review_path, "2026-09-01")
        with patch.object(scout, "_today", return_value=scout.dt.date(2026, 9, 22)):
            with self.assertRaisesRegex(ValueError, "between"):
                scout.refresh(self.review_path, "2026-09-23")
            changed = scout.refresh(self.review_path, "2026-09-21")
            self.assertEqual(changed["previous_as_of"], "2026-09-19")
            result = scout.render(self.review_path, self.root / "data")
        saved = json.loads(self.review_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["as_of_history"], ["2026-09-19"])
        self.assertEqual(saved["prepared_at"], "2026-09-19")
        self.assertEqual(result["status"], "complete")

    def test_future_as_of_is_rejected(self):
        review = self.prepared()
        complete_candidate(review)
        review["as_of"] = "2999-01-01"
        with self.assertRaisesRegex(ValueError, "future"):
            self.rendered(review)

    def test_researching_financing_never_scores_below_skipping_it(self):
        review = self.prepared()
        complete_candidate(review)
        _, audit = self.rendered(review)
        unknown_score = audit["results"][0]["score"]
        for stage in ("b", "seed", "a"):
            review = self.prepared()
            complete_candidate(review, known_company=True, stage=stage)
            _, audit = self.rendered(review)
            with self.subTest(stage=stage):
                self.assertGreaterEqual(audit["results"][0]["score"], unknown_score)
        profile = scout.load_profile()
        profile["stage_multipliers"]["b"] = 0.5
        path = self.root / "punishing.yml"
        path.write_text(json.dumps(profile), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "below unknown"):
            scout.load_profile(path)

    def test_v1_review_is_refused_then_migrated_with_backup(self):
        review = self.prepared()
        complete_candidate(review)
        review["review_schema"] = scout.LEGACY_REVIEW_SCHEMA
        for key in ("prepared_at",):
            review.pop(key)
        for candidate in review["candidates"]:
            for key in ("author_index", "open_questions"):
                candidate.pop(key)
        self.save(self.review_path, review)
        original = self.review_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "scout migrate"):
            scout.render(self.review_path, self.root / "data")
        outcome = scout.migrate(self.review_path)
        self.assertEqual(Path(outcome["backup"]).read_bytes(), original)
        self.assertEqual(outcome["reopened_candidates"], [review["candidates"][0]["id"]])
        result = scout.render(self.review_path, self.root / "data")
        self.assertEqual(result["status"], "needs_review")
        with self.assertRaisesRegex(ValueError, "expected review_schema"):
            scout.migrate(self.review_path)

    def test_cli_exposes_per_author_refresh_and_migrate(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(scout.main(["prepare", "--papers", str(self.papers), "--out", str(self.review_path), "--per-author"]), 0)
        self.assertEqual(json.loads(output.getvalue())["candidates"], 2)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scout.main(["refresh", "--review", str(self.review_path)]), 0)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(scout.main(["migrate", "--review", str(self.review_path)]), 2)

    def test_demo_report_is_labeled_synthetic(self):
        root = Path(__file__).resolve().parents[1]
        result = scout.render(root / "examples" / "synthetic_review.json", self.root / "demo")
        self.assertIn(scout.SYNTHETIC_BANNER, Path(result["report"]).read_text(encoding="utf-8"))

    def test_main_returns_nonzero_for_missing_review(self):
        self.assertEqual(scout.main(["render", "--review", str(self.root / "missing.json")]), 2)

    def test_reserved_host_rejects_empty_single_label_and_noncanonical_ips(self):
        for url in (
            "http://:80/x",
            "http://intranet/doc",
            "http://metadata.internal/x",
            "http://127.1/x",
            "http://2130706433/x",
            "http://0x7f000001/x",
            "http://0177.0.0.1/x",
            "http://[::ffff:127.0.0.1]/x",
            "https://arxiv.org/abs/2609.00001 bad",
            "https://arxiv.org:99999/abs/2609.00001",
        ):
            review = self.prepared()
            complete_candidate(review)
            review["evidence"][0]["url"] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.rendered(review)

    def test_diacritics_match_and_empty_byline_cannot_bypass_name_check(self):
        self.bundle["papers"][0]["authors"] = [{"name": "José García", "affiliations": []}, {"name": "---", "affiliations": []}]
        self.save(self.papers, self.bundle)
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["person"]["name"] = "Jose Garcia"
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")

        candidate["person"]["name"] = "Arbitrary Outsider"
        candidate["person"]["listed_name"] = None
        with self.assertRaisesRegex(ValueError, "not in the author list"):
            self.rendered(review)

    def test_listed_name_mismatch_is_surfaced_in_report_and_dossier(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["person"]["name"] = "Public Alias Name"
        candidate["person"]["listed_name"] = "Synthetic Researcher"
        result, _ = self.rendered(review)
        report_text = Path(result["report"]).read_text(encoding="utf-8")
        dossier_text = Path(result["profiles"][0]).read_text(encoding="utf-8")
        self.assertIn("Public Alias Name (署名: Synthetic Researcher)", report_text)
        self.assertIn("论文署名: Synthetic Researcher", dossier_text)
        self.assertIn("研究截止日: `2026-09-19`", dossier_text)

    def test_timezone_aware_checked_at_normalizes_to_utc(self):
        review = self.prepared()
        complete_candidate(review)
        review["evidence"][0]["checked_at"] = "2026-09-20T01:00:00+08:00"
        _, audit = self.rendered(review)
        self.assertEqual(audit["results"][0]["status"], "scored")
        review["evidence"][0]["checked_at"] = "2026-09-20T09:00:00+08:00"
        with self.assertRaisesRegex(ValueError, "checked_at is after review.as_of"):
            self.rendered(review)

    def test_verified_visibility_unverified_thesis_company_and_notes_validation(self):
        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["person"].update(status="unknown", id=None, name=None, role=None, evidence_ids=[])
        candidate["assessment"]["team"]["score"] = None
        candidate["assessment"]["reachability"]["score"] = None
        candidate["visibility"].update(status="verified", value="low", reason="Checked", evidence_ids=["paper"])
        with self.assertRaisesRegex(ValueError, "verified person or company"):
            self.rendered(review)

        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["company"]["id"] = "unverified:co"
        review["evidence"].append({
            "id": "co-only", "url": "https://fixture-host.net/co", "checked_at": "2026-09-19",
            "source_date": None, "kind": "company", "entity_ids": ["unverified:co"], "note": "Unverified company page",
        })
        candidate["assessment"]["thesis_fit"]["evidence_ids"] = ["co-only"]
        with self.assertRaisesRegex(ValueError, "thesis_fit score requires"):
            self.rendered(review)

        review = self.prepared()
        candidate = complete_candidate(review)
        candidate["notes"] = "not-a-list"
        with self.assertRaisesRegex(ValueError, "candidate.notes"):
            self.rendered(review)

    def test_nested_synthetic_input_run_is_rejected_without_synthetic_flag(self):
        review = self.prepared()
        complete_candidate(review)
        review["paper_bundle"]["run"]["input_run"] = {"id": "upstream-synth", "synthetic_demo": True}
        with self.assertRaisesRegex(ValueError, "synthetic"):
            self.rendered(review)

    def test_duplicate_person_across_papers_does_not_overwrite_dossier_or_duplicate_profiles(self):
        second_paper = copy.deepcopy(self.bundle["papers"][0])
        second_paper["id"] = "arxiv:synthetic-002"
        self.bundle["papers"].append(second_paper)
        self.save(self.papers, self.bundle)
        review = self.prepared()
        first = complete_candidate(review, known_company=True, stage="seed")
        second = review["candidates"][1]
        second["review_status"] = "complete"
        second["open_questions"] = []
        second["triage"] = {"status": "reviewed", "relevant": True, "abstract_score": 3, "reason": "Relevant"}
        second["person"] = {"id": first["person"]["id"], "name": "Synthetic Researcher", "status": "verified",
                            "role": "author", "affiliation": "Synthetic Lab", "evidence_ids": ["person-2"]}
        review["evidence"].extend([
            {"id": "paper-2", "url": "https://fixture-host.net/paper2.pdf", "checked_at": "2026-09-19",
             "source_date": None, "kind": "paper_full_text", "entity_ids": [second["paper_id"]], "note": "Paper 2"},
            {"id": "person-2", "url": "https://fixture-host.net/researcher", "checked_at": "2026-09-19",
             "source_date": "2026-09-18", "kind": "author_homepage", "entity_ids": [first["person"]["id"], second["paper_id"]],
             "note": "Authorship 2"},
        ])
        for name, item in second["assessment"].items():
            item.update(score=4, reason="Scored", evidence_ids=["person-2" if name in {"team", "reachability"} else "paper-2"])
        second["assessment"]["technical"]["scope"] = "full_text"
        result, audit = self.rendered(review)
        self.assertEqual(result["scored"], 1)
        self.assertEqual(len(result["profiles"]), 1)
        self.assertEqual(audit["counts"]["duplicate_entities"], 1)

    def test_validate_dry_run_and_candidate_error_prefix_and_prepare_paper_id(self):
        second_paper = copy.deepcopy(self.bundle["papers"][0])
        second_paper["id"] = "arxiv:synthetic-002"
        second_paper["authors"] = [{"name": "Alice", "affiliations": []}, {"name": "Bob", "affiliations": []}, {"name": "Carol", "affiliations": []}]
        self.bundle["papers"].append(second_paper)
        self.save(self.papers, self.bundle)

        with self.assertRaisesRegex(ValueError, "unknown paper_id"):
            scout.prepare(self.papers, self.review_path, paper_ids=["arxiv:missing"], overwrite=True)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = scout.main(["prepare", "--papers", str(self.papers), "--out", str(self.review_path),
                               "--paper-id", "arxiv:synthetic-002", "--per-author", "--overwrite"])
        self.assertEqual(code, 0)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["selected"], 1)
        self.assertEqual(summary["candidates"], 3)
        self.assertEqual(summary["unreviewed_omitted"], 1)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = scout.main(["validate", "--review", str(self.review_path)])
        self.assertEqual(code, 0)
        validated = json.loads(out.getvalue())
        self.assertTrue(validated["valid"])
        self.assertEqual(validated["counts"]["pending_candidates"], 3)
        self.assertEqual(validated["counts"]["omitted_unreviewed"], 1)
        self.assertFalse((self.root / "data").exists())

        review = json.loads(self.review_path.read_text(encoding="utf-8"))
        review["candidates"][1]["review_status"] = "complete"
        self.save(self.review_path, review)
        with self.assertRaisesRegex(ValueError, r"\[candidate candidate-[a-f0-9]+ / arxiv:synthetic-002\].*open_questions"):
            scout.validate(self.review_path)

    def test_synthetic_dossiers_carry_synthetic_banner(self):
        root = Path(__file__).resolve().parents[1]
        result = scout.render(root / "examples" / "synthetic_review.json", self.root / "demo")
        for profile_path in result["profiles"]:
            self.assertIn(scout.SYNTHETIC_BANNER, Path(profile_path).read_text(encoding="utf-8"))

    def test_prepare_cluster_filter_and_rubric_flag_alias(self):
        unclassified = copy.deepcopy(self.bundle["papers"][0])
        unclassified["id"] = "arxiv:synthetic-unclassified"
        unclassified["clusters"] = []
        unclassified["primary_cluster"] = None
        self.bundle["papers"].append(unclassified)
        self.save(self.papers, self.bundle)

        with self.assertRaisesRegex(ValueError, "no papers in bundle match cluster"):
            scout.prepare(self.papers, self.review_path, cluster="Nonexistent", overwrite=True)

        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = scout.main(["prepare", "--papers", str(self.papers), "--out", str(self.review_path),
                               "--cluster", "Unclassified", "--overwrite"])
        self.assertEqual(code, 0)
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["selected"], 1)
        self.assertEqual(summary["unreviewed_omitted"], 1)
        review = json.loads(self.review_path.read_text(encoding="utf-8"))
        self.assertEqual(review["selection"]["cluster"], "Unclassified")
        self.assertEqual(review["candidates"][0]["paper_id"], "arxiv:synthetic-unclassified")

        root = Path(__file__).resolve().parents[1]
        rubric = str(root / "research-radar" / "resources" / "scout_rubric.yml")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(scout.main(["validate", "--review", str(self.review_path), "--rubric", rubric]), 0)
        self.assertTrue(json.loads(out.getvalue())["valid"])


if __name__ == "__main__":
    unittest.main()
