"""An explicitly fictional offline exercise of the collection and review pipeline."""

import contextlib
import hashlib
import io
import json
import sys
import tempfile
from pathlib import Path


DISCLAIMER = (
    "SYNTHETIC OFFLINE DEMO: all papers, people, institutions, evidence and scores "
    "are fictional test data. No websites, LLM APIs or financing databases were queried."
)
SYNTHETIC_IDS = {"synthetic:world-model-demo", "synthetic:robot-demo"}


def fill_synthetic_review(review):
    """Populate only the bundled, allow-listed fictional fixture, never real papers."""
    papers = {paper["id"]: paper for paper in review["paper_bundle"]["papers"]}
    if set(papers) != SYNTHETIC_IDS or any("SYNTHETIC DEMO" not in paper["title"] for paper in papers.values()):
        raise ValueError("Synthetic review helper only accepts the two bundled fictional papers")
    review["synthetic_demo"] = True
    review["as_of"] = "2026-01-01"
    review["prepared_at"] = "2026-01-01"
    review["disclaimer"] = DISCLAIMER
    review["paper_bundle"]["run"]["synthetic_demo"] = True
    review["paper_bundle"]["run"]["disclaimer"] = DISCLAIMER
    review["evidence"] = []
    for candidate in review["candidates"]:
        paper = papers[candidate["paper_id"]]
        suffix = "a" if paper["id"] == "synthetic:world-model-demo" else "b"
        person_id = "synthetic-person-" + suffix
        paper_evidence = "synthetic-full-text-" + suffix
        person_evidence = "synthetic-person-evidence-" + suffix
        review["evidence"].extend([
            {
                "id": paper_evidence,
                "url": paper["pdf_url"],
                "checked_at": "2026-01-01T00:00:00Z",
                "source_date": "2026-01-01",
                "kind": "paper_full_text",
                "entity_ids": [paper["id"], person_id],
                "note": "SYNTHETIC fixture standing in for a full-text review. No real paper exists and no URL was fetched.",
            },
            {
                "id": person_evidence,
                "url": "https://example.invalid/synthetic/researcher-" + suffix,
                "checked_at": "2026-01-01T00:00:00Z",
                "source_date": "2026-01-01",
                "kind": "author_homepage",
                "entity_ids": [person_id, paper["id"]],
                "note": "SYNTHETIC fixture for a fictional researcher and professional contact. No real identity or contact is asserted.",
            },
        ])
        candidate["review_status"] = "complete"
        candidate["triage"] = {
            "status": "reviewed", "relevant": True, "abstract_score": 3,
            "reason": "Synthetic topic match supplied to test the offline review workflow.",
        }
        candidate["person"].update({
            "id": person_id, "name": "Synthetic Researcher " + suffix.upper(),
            "listed_name": None,
            "status": "verified", "role": "Fictional demo researcher",
            "affiliation": "Synthetic Lab " + suffix.upper(),
            "evidence_ids": [person_evidence, paper_evidence],
        })
        for dimension in ("technical", "team", "thesis_fit", "reachability"):
            item = candidate["assessment"][dimension]
            item["score"] = 4 if suffix == "a" and dimension in {"technical", "thesis_fit"} else 3
            item["reason"] = "Synthetic demonstration value; this is not a judgment about real research or people."
            item["evidence_ids"] = [person_evidence if dimension in {"team", "reachability"} else paper_evidence]
            if dimension == "technical":
                item["scope"] = "full_text"
        # Company, relationship, financing and visibility remain explicitly unknown.
        candidate["notes"] = [DISCLAIMER, "Unknown financing is not treated as unfunded or early-stage."]
        candidate["open_questions"] = ["SYNTHETIC: company, relationship and financing were not researched."]
    return review


def _check_existing_outputs(data_dir, fixture_text):
    """Only reset a review whose exact bytes were saved by this demo."""
    input_path = data_dir / "synthetic-input.json"
    review_path = data_dir / "synthetic-review.json"
    manifest_path = data_dir / "demo-manifest.json"
    state_path = data_dir / "state" / "papers.json"
    if state_path.parent.is_symlink():
        raise ValueError("Refusing a linked demo state directory; use a fresh demo directory")
    for path in (input_path, review_path, manifest_path, state_path):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError("Refusing to overwrite a linked or non-file demo output: " + str(path))
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        papers = state.get("papers") if isinstance(state, dict) else None
        if not isinstance(papers, dict) or not SYNTHETIC_IDS.issuperset(papers):
            raise ValueError("Existing collection state contains non-demo data; use a fresh demo directory")
    if input_path.exists() and input_path.read_text(encoding="utf-8") != fixture_text:
        raise ValueError("Existing synthetic-input.json differs from the bundled fixture; use a fresh demo directory")
    if not review_path.exists():
        if manifest_path.exists():
            raise ValueError("Existing demo manifest has no matching review; use a fresh demo directory")
        return
    if not manifest_path.exists():
        raise ValueError("Existing review has no demo ownership record; use a fresh demo directory")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw = review_path.read_bytes()
    review = json.loads(raw)
    owned = (isinstance(manifest, dict) and manifest.get("synthetic_demo") is True
             and manifest.get("offline") is True and manifest.get("review") == str(review_path)
             and manifest.get("review_sha256") == hashlib.sha256(raw).hexdigest()
             and isinstance(review, dict) and review.get("synthetic_demo") is True
             and review.get("disclaimer") == DISCLAIMER)
    if not owned:
        raise ValueError("Existing review was changed or is not owned by this demo version; use a fresh demo directory")


def run_demo(data_dir):
    from . import collection, scout

    data_dir = Path(data_dir).resolve()
    source_path = Path(__file__).resolve().parent / "resources" / "synthetic_papers.json"
    input_path = data_dir / "synthetic-input.json"
    review_path = data_dir / "synthetic-review.json"
    manifest_path = data_dir / "demo-manifest.json"
    print(DISCLAIMER)
    try:
        fixture_text = source_path.read_text(encoding="utf-8")
        _check_existing_outputs(data_dir, fixture_text)
        data_dir.mkdir(parents=True, exist_ok=True)
        collection.atomic_text(input_path, fixture_text)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = collection.main([
                "--source", "file", "--input", str(input_path),
                "--data-dir", str(data_dir), "--date", "2026-01-01", "--all",
            ])
        if status != 0:
            raise ValueError("Offline collection failed with exit code {}: {}".format(status, output.getvalue().strip()))
        collected = json.loads(output.getvalue())
        if collected.get("status") not in {"complete", "success"}:
            raise ValueError("Offline collection did not complete: " + str(collected.get("status")))
        papers_path = Path(collected["paths"]["papers"])
        # A failed render must leave the last review and its ownership hash usable.
        with tempfile.TemporaryDirectory(dir=data_dir, prefix=".demo-") as staging:
            staged_review = Path(staging) / review_path.name
            review = scout.prepare(papers_path, staged_review)
            fill_synthetic_review(review)
            scout._write_json(staged_review, review)
            rendered = scout.render(staged_review, data_dir, top=2)
            review_text = staged_review.read_text(encoding="utf-8")
            review_hash = hashlib.sha256(staged_review.read_bytes()).hexdigest()
        if rendered["status"] != "complete" or rendered["scored"] != 2:
            raise ValueError("Synthetic review did not produce two complete fictional candidates")
        manifest = {
            "schema_version": 1,
            "synthetic_demo": True,
            "offline": True,
            "disclaimer": DISCLAIMER,
            "status": "complete",
            "input": str(input_path),
            "papers": str(papers_path),
            "review": str(review_path),
            "review_sha256": review_hash,
            "report": rendered["report"],
            "evidence": rendered["evidence"],
            "profiles": rendered["profiles"],
        }
        _check_existing_outputs(data_dir, fixture_text)
        scout._commit_render({
            review_path: review_text,
            manifest_path: json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        }, [], data_dir)
        print(json.dumps({"status": "complete", "synthetic_demo": True, "manifest": str(manifest_path), "report": rendered["report"]}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print("demo: " + str(exc), file=sys.stderr)
        return 2
