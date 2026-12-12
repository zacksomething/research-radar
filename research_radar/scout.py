"""Prepare host-researched reviews and deterministically render evidence-backed radar.

This module performs no web searches or language-model calls. Its checks establish
data consistency and provenance coverage, not the truth of a cited web page.
"""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile
import unicodedata
import ipaddress
from urllib.parse import urlparse

import yaml


REVIEW_SCHEMA = "research-radar-scout/v2"
LEGACY_REVIEW_SCHEMA = "research-radar-scout/v1"
FACT_LABELS = {
    "verified": "已核实", "ambiguous": "有歧义", "not_found": "未查到",
    "inaccessible": "来源不可访问", "unknown": "待核实", "stale": "已过期",
}
STATUSES = set(FACT_LABELS)
ASSESSMENTS = ("technical", "team", "thesis_fit", "reachability")
EVIDENCE_KINDS = {
    "paper_full_text", "paper_abstract", "code", "independent_evaluation",
    "author_homepage", "organization", "company", "funding_announcement",
    "database", "news", "other",
}
AUTHORSHIP_KINDS = {"paper_full_text", "paper_abstract", "author_homepage", "organization"}
TECHNICAL_KINDS = {"paper_full_text", "code", "independent_evaluation"}
TEAM_KINDS = {"author_homepage", "organization", "company", "database", "news"}
REACHABILITY_KINDS = {"author_homepage", "organization", "company"}
RESERVED_TLDS = {"example", "invalid", "test", "localhost", "local", "internal", "home", "arpa", "lan"}
RESERVED_DOMAINS = {"example.com", "example.net", "example.org"}
SYNTHETIC_BANNER = "SYNTHETIC DEMO：合成数据，不是真实调查"
GENERATED_PROFILE_MARKER = "自动生成；人工笔记请写在 Researchers/ 的其他路径。"


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _number(value, label, lo=0, hi=5):
    _require(isinstance(value, (int, float)) and not isinstance(value, bool)
             and math.isfinite(value) and lo <= value <= hi,
             "{} must be a finite number in [{}, {}]".format(label, lo, hi))
    return float(value)


def _text(value, label):
    _require(isinstance(value, str) and bool(value.strip()), label + " must be nonempty text")
    return value.strip()


def _stable_id(prefix, value):
    return prefix + "-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _today():
    return dt.datetime.now(dt.timezone.utc).date()


def _parse_iso_datetime(value):
    raw = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    return dt.datetime.fromisoformat(raw)


def _parse_date(value):
    parsed = _parse_iso_datetime(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.timezone.utc)
    return parsed.date()


def normalized_name(value):
    """Case, diacritics, width, punctuation and token order do not distinguish one author name."""
    nfkd = unicodedata.normalize("NFKD", str(value or ""))
    without_marks = "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")
    text = unicodedata.normalize("NFKC", without_marks).casefold()
    return " ".join(sorted(re.sub(r"[\W_]+", " ", text).split()))


def reserved_host(host):
    """Documentation, test, local, single-label, non-canonical and private hosts cannot back a real claim."""
    host = (host or "").rstrip(".").lower()
    if not host:
        return True
    bare = host.strip("[]")
    try:
        ip = ipaddress.ip_address(bare)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return not ip.ipv4_mapped.is_global
        return not ip.is_global
    except ValueError:
        pass
    try:
        socket.inet_aton(bare)
        return True
    except OSError:
        pass
    labels = host.split(".")
    if len(labels) < 2 or any(not label for label in labels):
        return True
    if labels[-1] in RESERVED_TLDS:
        return True
    if any(host == d or host.endswith("." + d) for d in RESERVED_DOMAINS):
        return True
    return False


def _read_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream)


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(path.parent),
                                         prefix="." + path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def new_candidate(paper, author_index=None):
    """Public template builder; all facts and assessments start unresolved.

    ``author_index`` pins the candidate to one byline position. Without it the
    host chooses one author and the name must match the paper's author list.
    """
    assessment = {
        name: {"score": None, "reason": "", "evidence_ids": []}
        for name in ASSESSMENTS
    }
    assessment["technical"]["scope"] = "unknown"
    key = paper["id"] if author_index is None else "{}#author-{}".format(paper["id"], author_index)
    listed = None
    if author_index is not None:
        author = paper["authors"][author_index]
        listed = author.get("name") if isinstance(author, dict) else (author if isinstance(author, str) else None)
    return {
        "id": _stable_id("candidate", key),
        "paper_id": paper["id"],
        "author_index": author_index,
        "review_status": "needs_review",
        "triage": {"status": "unknown", "relevant": None, "abstract_score": None, "reason": ""},
        "person": {"id": None, "name": None, "listed_name": listed, "status": "unknown", "role": None,
                   "affiliation": None, "evidence_ids": []},
        "company": {"id": None, "name": None, "status": "unknown", "evidence_ids": []},
        "relationship": {"status": "unknown", "type": None, "person_id": None,
                         "company_id": None, "evidence_ids": []},
        "financing": {"status": "unknown", "stage": "unknown", "confidence": "low",
                      "company_id": None, "evidence_ids": []},
        "assessment": assessment,
        "visibility": {"status": "unknown", "value": "unknown", "evidence_ids": []},
        "notes": [],
        # Must become a list (empty only when nothing remains open) before completion.
        "open_questions": None,
    }


def _index_bundle(bundle):
    """Use the same paper identity and count checks before and after review."""
    _require(isinstance(bundle, dict) and bundle.get("schema_version") == 1,
             "paper_bundle schema_version must be 1")
    run = bundle.get("run")
    _require(isinstance(run, dict), "paper_bundle.run must be an object")
    run_id = _text(run.get("id"), "run.id")
    _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id) is not None,
             "run.id contains unsafe filename characters")
    _require(isinstance(bundle.get("papers"), list), "paper_bundle.papers must be an array")
    papers = {}
    for paper in bundle["papers"]:
        _require(isinstance(paper, dict), "each paper must be an object")
        pid = _text(paper.get("id"), "paper.id")
        _require(pid not in papers, "duplicate paper id: " + pid)
        _require(paper.get("authors") is None or isinstance(paper["authors"], list),
                 "paper.authors must be an array")
        papers[pid] = paper
    _require(run.get("paper_count", len(papers)) == len(papers),
             "run.paper_count does not match paper_bundle.papers")
    return run_id, papers


def prepare(papers_path, output_path, limit=None, overwrite=False, per_author=False, paper_ids=None, cluster=None):
    """Keep the complete source bundle; explicit limit, cluster or paper_ids mark omitted papers.

    ``per_author`` creates one candidate per byline author so a team can be mapped.
    ``paper_ids`` and ``cluster`` filter selected papers while recording every other paper as omitted.
    """
    source, destination = Path(papers_path), Path(output_path)
    same_file = source.resolve() == destination.resolve()
    if source.exists() and destination.exists():
        same_file = same_file or os.path.samefile(source, destination)
    _require(not same_file, "Review output must differ from the input papers file, including symlinks and hard links.")
    _require(overwrite or not (destination.exists() or destination.is_symlink()),
             "Review output already exists; choose a new --out or use --overwrite to explicitly reset it.")
    if limit is not None:
        _require(isinstance(limit, int) and not isinstance(limit, bool) and limit > 0,
                 "limit must be a positive integer")
    if paper_ids is not None:
        _require(isinstance(paper_ids, (list, tuple)) and bool(paper_ids),
                 "paper_ids must be a nonempty list of paper identifiers")
    if cluster is not None:
        cluster = _text(cluster, "cluster")
    bundle = _read_json(papers_path)
    _, papers_by_id = _index_bundle(bundle)
    papers = bundle["papers"]
    for paper in papers:
        _text(paper.get("title"), "paper.title")
    requested_ids = None
    if paper_ids is not None:
        requested_ids = list(dict.fromkeys(_text(raw_id, "paper_id") for raw_id in paper_ids))
        for pid in requested_ids:
            _require(pid in papers_by_id, "unknown paper_id: " + pid)
        pool = [papers_by_id[pid] for pid in requested_ids]
    else:
        pool = list(papers)
    if cluster is not None and cluster != "all":
        if cluster == "Unclassified":
            pool = [p for p in pool if not (p.get("clusters") or [])]
        else:
            pool = [p for p in pool if isinstance(p.get("clusters"), list) and cluster in p["clusters"]]
        _require(bool(pool), "no papers in bundle match cluster: " + cluster)
    selected = pool if limit is None else pool[:limit]
    if requested_ids is not None or (cluster is not None and cluster != "all"):
        parts = []
        if requested_ids is not None:
            parts.append("explicit_paper_ids")
        if cluster is not None and cluster != "all":
            parts.append("cluster=" + cluster)
        if limit is not None:
            parts.append("limit applied")
        parts.append("omitted papers remain unreviewed")
        method = "; ".join(parts)
    else:
        method = "input_order; explicit limit inherits upstream ordering (which may be prior-ranked); omitted papers remain unreviewed"
    selected_ids = {p["id"] for p in selected}
    candidates = []
    for paper in selected:
        authors = paper.get("authors")
        if per_author and authors:
            candidates.extend(new_candidate(paper, index) for index in range(len(authors)))
        else:
            candidates.append(new_candidate(paper))
    today = _today().isoformat()
    selection = {
        "limit": limit, "total": len(papers), "selected": len(selected),
        "mode": "per_author" if per_author else "paper", "candidates": len(candidates),
        "omitted_paper_ids": [p["id"] for p in papers if p["id"] not in selected_ids],
        "method": method,
    }
    if requested_ids is not None:
        selection["paper_ids"] = requested_ids
    if cluster is not None and cluster != "all":
        selection["cluster"] = cluster
    review = {
        "schema_version": 1,
        "review_schema": REVIEW_SCHEMA,
        "prepared_at": today,
        # Research cutoff. Advance it with `scout refresh` when research continues later.
        "as_of": today,
        "paper_bundle": bundle,
        "selection": selection,
        "evidence": [],
        "candidates": candidates,
    }
    if _is_synthetic_run(bundle["run"]):
        review["synthetic_demo"] = True
    _write_json(output_path, review)
    return review


def _load_review_for_update(review_path, schema):
    review = _read_json(review_path)
    _require(isinstance(review, dict) and review.get("schema_version") == 1 and review.get("review_schema") == schema,
             "expected review_schema " + schema)
    return review


def refresh(review_path, as_of=None):
    """Advance the research cutoff in place; existing evidence and dates stay untouched."""
    review = _load_review_for_update(review_path, REVIEW_SCHEMA)
    _date(review.get("as_of"), "review.as_of")
    current = _parse_date(review["as_of"])
    if as_of is None:
        target = _today()
    else:
        _date(as_of, "as_of")
        target = _parse_date(as_of.strip())
    _require(current <= target <= _today(), "new as_of must be between the current cutoff {} and today".format(current))
    if target != current:
        review.setdefault("as_of_history", []).append(current.isoformat())
        review["as_of"] = target.isoformat()
        _write_json(review_path, review)
    return {"review": str(review_path), "previous_as_of": current.isoformat(), "as_of": review["as_of"]}


def migrate(review_path):
    """Upgrade a v1 packet in place, keeping a byte-for-byte backup of the original."""
    path = Path(review_path)
    _require(not path.is_symlink(), "Refusing to migrate a symlink review: " + str(path))
    raw = path.read_bytes()
    review = json.loads(raw.decode("utf-8"))
    _require(isinstance(review, dict) and review.get("schema_version") == 1 and review.get("review_schema") == LEGACY_REVIEW_SCHEMA,
             "expected review_schema " + LEGACY_REVIEW_SCHEMA)
    backup = path.with_name(path.name + ".v1-backup")
    _require(not backup.exists() and not backup.is_symlink(), "Backup already exists: {}; move it before migrating".format(backup))
    as_of = review.get("as_of") or review.get("paper_bundle", {}).get("run", {}).get("created_at")
    _date(as_of, "review.as_of (or paper_bundle.run.created_at)")
    as_of = _parse_date(as_of).isoformat()
    candidates = review.get("candidates", [])
    _require(isinstance(candidates, list) and all(isinstance(c, dict) for c in candidates),
             "candidates must be an array of objects")
    review.update(review_schema=REVIEW_SCHEMA, as_of=as_of, prepared_at=review.get("prepared_at", as_of))
    selection = review.setdefault("selection", {})
    _require(isinstance(selection, dict), "selection must be an object")
    selection.setdefault("mode", "paper")
    selection.setdefault("candidates", len(candidates))
    reopened = []
    for candidate in candidates:
        candidate.setdefault("author_index", None)
        if isinstance(candidate.get("person"), dict):
            candidate["person"].setdefault("listed_name", None)
        candidate.setdefault("open_questions", None)
        notes = candidate.setdefault("notes", [])
        _require(isinstance(notes, list) and all(isinstance(n, str) for n in notes),
                 "candidate.notes must be a list of strings")
        if candidate.get("review_status") == "complete" and candidate["open_questions"] is None:
            # v1 never asked for remaining uncertainty; completion must be re-confirmed.
            candidate["review_status"] = "needs_review"
            notes.append(
                "Migrated from v1: record open_questions, check v2 evidence rules, then mark complete again.")
            reopened.append(candidate.get("id"))
    with backup.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    _write_json(path, review)
    return {"review": str(path), "backup": str(backup), "reopened_candidates": reopened}


def load_profile(path=None):
    profile_path = Path(path) if path else Path(__file__).parent / "resources" / "scout_rubric.yml"
    with profile_path.open(encoding="utf-8") as stream:
        profile = yaml.safe_load(stream)
    _require(isinstance(profile, dict) and profile.get("schema_version") == 1,
             "profile schema_version must be 1")
    _text(profile.get("version"), "profile.version")
    weights = profile.get("weights", {})
    _require(isinstance(weights, dict), "profile.weights must be an object")
    _require(set(weights) == set(ASSESSMENTS), "profile.weights must define exactly " + ", ".join(ASSESSMENTS))
    for name, value in weights.items():
        _number(value, "weight " + name, 0, 1)
    _require(abs(sum(weights.values()) - 1) < 1e-9, "profile weights must sum to 1")
    stages = profile.get("stage_multipliers", {})
    _require(isinstance(stages, dict) and "unknown" in stages, "stage_multipliers needs unknown")
    for stage, value in stages.items():
        _text(stage, "stage key")
        _number(value, "stage multiplier " + stage, 0, 1)
    floor = stages["unknown"]
    drops = profile.get("hard_drop_stages")
    _require(isinstance(drops, list) and all(stage in stages and stage != "unknown" for stage in drops),
             "hard_drop_stages must reference known, non-unknown stages")
    # Otherwise skipping a financing check would outrank researching it.
    low = sorted(stage for stage, value in stages.items() if stage not in drops and value < floor)
    _require(not low, "stage multipliers below unknown ({}) reward skipped research: {}".format(floor, ", ".join(low)))
    bonuses = profile.get("visibility_bonus", {})
    _require(isinstance(bonuses, dict), "visibility_bonus must be an object")
    _require(set(bonuses) == {"unknown", "low", "medium", "high"}, "visibility_bonus needs unknown/low/medium/high")
    for key, value in bonuses.items():
        _number(value, "visibility bonus " + key, 0, 1)
    _require(bonuses["unknown"] == 0, "unknown visibility must have zero bonus")
    age = profile.setdefault("financing_max_age_days", 365)
    _require(isinstance(age, int) and not isinstance(age, bool) and 1 <= age <= 3650,
             "financing_max_age_days must be an integer in [1, 3650]")
    return profile


def _date(value, label, nullable=False):
    if nullable and value is None:
        return
    text = _text(value, label)
    try:
        _parse_iso_datetime(text)
    except ValueError:
        raise ValueError(label + " must be an ISO date or timestamp")


def _evidence_index(review, as_of, synthetic=False):
    items = review.get("evidence")
    _require(isinstance(items, list), "evidence must be an array")
    index = {}
    for item in items:
        _require(isinstance(item, dict), "evidence item must be an object")
        eid = _text(item.get("id"), "evidence.id")
        _require(eid not in index, "duplicate evidence id: " + eid)
        raw_url = _text(item.get("url"), "evidence.url")
        _require(not any(ch.isspace() or ord(ch) < 32 for ch in raw_url),
                 "evidence.url must not contain whitespace or control characters")
        url = urlparse(raw_url)
        try:
            _ = url.port
        except ValueError:
            raise ValueError("evidence.url has an invalid port")
        _require(url.scheme in {"http", "https"} and bool(url.hostname) and not url.username and not url.password,
                 "evidence.url must be a public HTTP(S) URL without credentials")
        _require(synthetic or not reserved_host(url.hostname),
                 "Evidence {} uses a reserved, local or private host ({}); replace placeholder URLs with the source actually checked.".format(eid, url.hostname))
        _date(item.get("checked_at"), "evidence.checked_at")
        _require("source_date" in item, "evidence.source_date is required (null allowed)")
        _date(item["source_date"], "evidence.source_date", nullable=True)
        checked_date = _parse_date(item["checked_at"])
        _require(checked_date <= as_of,
                 "Evidence {} checked_at is after review.as_of {}; if research continued later, run `research-radar scout refresh --review ...` to advance the cutoff. Never backdate checked_at.".format(eid, as_of.isoformat()))
        if item["source_date"] is not None:
            source_date = _parse_date(item["source_date"])
            _require(source_date <= checked_date,
                     "Evidence {} source_date is after checked_at; verify both dates before rendering.".format(eid))
        _require(item.get("kind") in EVIDENCE_KINDS, "unsupported evidence.kind: " + str(item.get("kind")))
        _require(isinstance(item.get("entity_ids"), list)
                 and all(isinstance(v, str) and v.strip() for v in item["entity_ids"]),
                 "evidence.entity_ids must be an array of identifiers")
        _text(item.get("note"), "evidence.note")
        index[eid] = item
    return index


def _refs(obj, label, evidence, required=False, entity=None, kinds=None):
    ids = obj.get("evidence_ids")
    _require(isinstance(ids, list) and all(isinstance(v, str) for v in ids), label + ".evidence_ids must be an array")
    _require(len(ids) == len(set(ids)), label + " has duplicate evidence ids")
    _require(all(eid in evidence for eid in ids), label + " references missing evidence")
    if required:
        _require(bool(ids), label + " requires evidence")
    selected = [evidence[eid] for eid in ids]
    if required and entity:
        _require(any(entity in item["entity_ids"] for item in selected),
                 label + " requires evidence bound to entity " + entity)
    if required and kinds:
        _require(any(item["kind"] in kinds and (not entity or entity in item["entity_ids"]) for item in selected),
                 label + " requires an appropriate source kind for its entity")
    return selected


def _fact(candidate, field, evidence):
    value = candidate.get(field)
    _require(isinstance(value, dict), field + " must be an object")
    _require(value.get("status") in STATUSES, field + ".status is invalid")
    _refs(value, field, evidence, required=value["status"] == "verified")
    if value["status"] in {"not_found", "inaccessible", "ambiguous", "stale"}:
        _text(value.get("reason"), field + ".reason")
        _refs(value, field, evidence, required=True)
    return value


def _financing_freshness(financing, company, evidence, profile, as_of):
    """A dated funding snapshot is usable only within the declared review window."""
    max_age = profile["financing_max_age_days"]
    dated = []
    for eid in financing["evidence_ids"]:
        item = evidence[eid]
        if (item["kind"] not in {"funding_announcement", "company", "database", "news"}
                or company.get("id") not in item["entity_ids"]):
            continue
        if item["source_date"] is None:
            continue
        source_date, checked_date = _parse_date(item["source_date"]), _parse_date(item["checked_at"])
        if (source_date <= checked_date <= as_of
                and 0 <= (as_of - source_date).days <= max_age
                and 0 <= (as_of - checked_date).days <= max_age):
            dated.append(eid)
    return {"usable": bool(dated), "as_of": as_of.isoformat(), "max_age_days": max_age,
            "eligible_evidence_ids": dated,
            "reason": ("Dated financing evidence is within the review window" if dated else
                       "Financing evidence has no usable source date, is stale, or falls after the review snapshot")}


def assess_candidate(candidate, papers, evidence, profile, as_of=None):
    """Validate one candidate. Missing work stays pending; invalid claims fail closed."""
    _require(isinstance(candidate, dict), "candidate must be an object")
    cid = _text(candidate.get("id"), "candidate.id")
    paper_id = _text(candidate.get("paper_id"), "candidate.paper_id")
    try:
        return _assess_candidate_inner(cid, paper_id, candidate, papers, evidence, profile, as_of=as_of)
    except ValueError as exc:
        prefix = "[candidate {} / {}] ".format(cid, paper_id)
        if str(exc).startswith(prefix):
            raise
        raise ValueError(prefix + str(exc)) from exc


def _assess_candidate_inner(cid, paper_id, candidate, papers, evidence, profile, as_of=None):
    _require(paper_id in papers, "candidate references an unknown paper: " + paper_id)
    authors = papers[paper_id].get("authors") if isinstance(papers[paper_id].get("authors"), list) else []
    author_index = candidate.get("author_index")
    _require(author_index is None or (isinstance(author_index, int) and not isinstance(author_index, bool)
                                      and 0 <= author_index < len(authors)),
             "candidate.author_index must be null or a position in the paper's author list")
    review_status = candidate.get("review_status")
    _require(review_status in {"needs_review", "complete"}, "invalid review_status")
    notes = candidate.get("notes", [])
    _require(isinstance(notes, list) and all(isinstance(n, str) for n in notes),
             "candidate.notes must be a list of strings")
    triage = candidate.get("triage")
    _require(isinstance(triage, dict) and triage.get("status") in {"unknown", "reviewed"}, "invalid triage.status")
    if triage["status"] == "reviewed":
        _require(isinstance(triage.get("relevant"), bool), "reviewed triage requires boolean relevant")
        _number(triage.get("abstract_score"), "triage.abstract_score")
        _text(triage.get("reason"), "triage.reason")
    person = _fact(candidate, "person", evidence)
    company = _fact(candidate, "company", evidence)
    relation = _fact(candidate, "relationship", evidence)
    financing = _fact(candidate, "financing", evidence)
    visibility = _fact(candidate, "visibility", evidence)
    listed_raw = person.get("listed_name")
    _require(listed_raw is None or (isinstance(listed_raw, str) and bool(listed_raw.strip())),
             "person.listed_name must be null or nonempty text")
    for field, value in (("person", person), ("company", company)):
        if value["status"] == "verified":
            entity_id = _text(value.get("id"), field + ".id")
            _require(entity_id == value["id"] and entity_id not in papers,
                     field + ".id must be trimmed and distinct from paper IDs")
            _text(value.get("name"), field + ".name")
            _refs(value, field, evidence, required=True, entity=entity_id)
    if person["status"] == "verified" and company["status"] == "verified":
        _require(person["id"] != company["id"], "person.id and company.id must be distinct")
    if person["status"] == "verified":
        _text(person.get("role"), "person.role")
        person_norm = normalized_name(person["name"])
        _require(bool(person_norm), "person.name must contain letters or digits")
        listed_norm = normalized_name(listed_raw) if listed_raw is not None else ""
        authorship = _refs(person, "person", evidence, required=True)
        _require(any(e["kind"] in AUTHORSHIP_KINDS and person["id"] in e["entity_ids"]
                     and paper_id in e["entity_ids"] for e in authorship),
                 "Verified person requires authorship evidence in person.evidence_ids binding both person.id and candidate.paper_id; use paper full text/abstract, an author homepage, or an organization page.")
        # IDs are chosen by the reviewer; the byline in the collected record is not.
        if author_index is not None:
            author_entry = authors[author_index]
            listed = normalized_name(author_entry.get("name") if isinstance(author_entry, dict) else author_entry)
            _require(bool(listed) and (person_norm == listed or (bool(listed_norm) and listed_norm == listed)),
                     "person.name or person.listed_name must match author #{} of paper {}".format(author_index, paper_id))
        else:
            valid_names = {
                n for n in (
                    normalized_name(a.get("name") if isinstance(a, dict) else a)
                    for a in authors if isinstance(a, (dict, str))
                ) if n
            }
            _require(person_norm in valid_names or (bool(listed_norm) and listed_norm in valid_names),
                     "Verified person {} is not in the author list of paper {}; set person.listed_name to the byline spelling when the names differ.".format(person["name"], paper_id))
    if relation["status"] == "verified":
        _require(person["status"] == "verified" and company["status"] == "verified",
                 "verified relationship requires verified person and company")
        _require(relation.get("person_id") == person["id"] and relation.get("company_id") == company["id"],
                 "relationship person/company identifiers do not match")
        _require(relation.get("type") in {"founder", "cofounder", "employee", "advisor", "research_collaborator"},
                 "relationship.type must explicitly describe the evidenced relationship")
        refs = _refs(relation, "relationship", evidence, required=True)
        _require(any(person["id"] in e["entity_ids"] and company["id"] in e["entity_ids"] for e in refs),
                 "relationship evidence must bind both person and company")
    stage = financing.get("stage")
    _require(stage in profile["stage_multipliers"], "invalid financing.stage: " + str(stage))
    confidence = financing.get("confidence")
    _require(confidence in {"low", "medium", "high"}, "financing.confidence must be low/medium/high")
    if financing["status"] in {"verified", "stale"} and stage != "unknown":
        _require(company["status"] == "verified" and financing.get("company_id") == company["id"],
                 "financing company identifier does not match verified company")
        _refs(financing, "financing", evidence, required=True, entity=company["id"],
              kinds={"funding_announcement", "company", "database", "news"})
    else:
        _require(financing["status"] != "verified", "verified financing cannot have unknown stage")
        _require(stage == "unknown", "unverified financing must use stage unknown")
    _require(visibility.get("value") in {"unknown", "low", "medium", "high"}, "invalid visibility.value")
    if visibility["status"] == "verified":
        _require(visibility["value"] != "unknown", "verified visibility requires a value")
        _text(visibility.get("reason"), "visibility.reason")
        vis_entity = (company.get("id") if company["status"] == "verified"
                      else (person.get("id") if person["status"] == "verified" else None))
        _require(vis_entity is not None, "verified visibility requires a verified person or company")
        _refs(visibility, "visibility", evidence, required=True, entity=vis_entity)
    else:
        _require(visibility["value"] == "unknown", "unverified visibility must use value unknown")
    assessment = candidate.get("assessment")
    _require(isinstance(assessment, dict), "assessment must be an object")
    missing = []
    scores = {}
    for name in ASSESSMENTS:
        item = assessment.get(name)
        _require(isinstance(item, dict), "assessment." + name + " must be an object")
        refs = _refs(item, "assessment." + name, evidence)
        if item.get("score") is None:
            missing.append("assessment." + name)
            continue
        scores[name] = _number(item["score"], "assessment." + name + ".score")
        _text(item.get("reason"), "assessment." + name + ".reason")
        _require(bool(refs), "assessment." + name + " requires evidence")
        if name == "technical":
            _require(item.get("scope") == "full_text", "technical score requires full_text scope; abstract triage is separate")
            _require(any(e["kind"] in TECHNICAL_KINDS and paper_id in e["entity_ids"] for e in refs),
                     "technical score requires substantive evidence bound to the paper")
        elif name in {"team", "reachability"}:
            # The paper itself shows authorship, not track record or a contact route.
            kinds = TEAM_KINDS if name == "team" else REACHABILITY_KINDS
            _require(person["status"] == "verified" and any(person["id"] in e["entity_ids"] and e["kind"] in kinds for e in refs),
                     "{} score requires {} evidence for the verified person; paper text alone is not enough".format(
                         name, "/".join(sorted(kinds))))
        elif name == "thesis_fit":
            _require(any(paper_id in e["entity_ids"]
                         or (company["status"] == "verified" and company["id"] in e["entity_ids"])
                         for e in refs),
                     "thesis_fit score requires paper or company evidence")
    if triage["status"] != "reviewed":
        missing.append("triage")
    if person["status"] != "verified":
        missing.append("person")
    open_questions = candidate.get("open_questions")
    _require(open_questions is None or (isinstance(open_questions, list)
                                        and all(isinstance(q, str) and q.strip() for q in open_questions)),
             "open_questions must be null or a list of nonempty text")
    if review_status == "complete":
        _require(isinstance(open_questions, list),
                 "complete candidates must record open_questions explicitly (use [] only when nothing remains uncertain)")
    else:
        missing.append("host_review_completion")
    result = {"candidate_id": cid, "paper_id": paper_id, "status": "needs_review", "score": None,
              "missing": missing, "reasons": [], "components": {}, "candidate": candidate}
    freshness = _financing_freshness(financing, company, evidence, profile,
                                    as_of or dt.datetime.now(dt.timezone.utc).date())
    result["financing_freshness"] = freshness
    if triage["status"] == "reviewed" and not triage["relevant"]:
        result.update(status="out_of_scope", reasons=[triage["reason"]])
        return result
    # A funding event can be real without being applicable to this particular person.
    attributable_relationship = (relation["status"] == "verified"
                                 and relation.get("type") in {"founder", "cofounder"})
    stage_usable = (financing["status"] == "verified" and confidence in {"medium", "high"}
                    and attributable_relationship and freshness["usable"])
    result["effective_stage"] = stage if stage_usable else "unknown"
    if stage_usable and stage in profile["hard_drop_stages"]:
        result.update(status="excluded_stage", reasons=["Verified company relationship and evidenced " + stage + " stage"])
        return result
    if missing:
        result["reasons"] = ["Research is incomplete; no score was manufactured"]
        return result
    effective_stage = stage if stage_usable else "unknown"
    multiplier = profile["stage_multipliers"][effective_stage]
    # An unknown financing stage never receives a low-visibility / underwater bonus.
    bonus = (profile["visibility_bonus"][visibility["value"]]
             if stage_usable and visibility["status"] == "verified" else 0.0)
    base = sum(scores[name] / 5 * profile["weights"][name] for name in ASSESSMENTS)
    score = round(min(10.0, max(0.0, 10 * base * multiplier * (1 + bonus))), 2)
    result.update(status="scored", score=score, components={
        "scores_0_to_5": scores, "weights": profile["weights"], "base_0_to_1": round(base, 8),
        "effective_stage": effective_stage, "stage_multiplier": multiplier,
        "visibility_bonus": bonus, "formula": "round(min(10, 10 * sum(weight_i * score_i / 5) * stage_multiplier * (1 + visibility_bonus)), 2)",
    })
    if not stage_usable:
        result["reasons"].append("Stage unknown or not attributable with sufficient confidence; uncertainty multiplier and no visibility bonus applied")
        if relation["status"] == "verified" and not attributable_relationship:
            result["reasons"].append("An employer, advisory or collaboration relationship does not transfer company financing to a founder candidate")
        if financing["status"] in {"verified", "stale"} and not freshness["usable"]:
            result["reasons"].append(freshness["reason"])
        if financing["status"] == "stale":
            result["reasons"].append("Financing was explicitly marked stale")
    return result


def _md(value):
    return str(value if value is not None else "—").replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").replace("\r", " ").replace("<", "&lt;").replace(">", "&gt;")


def _link(title, url):
    if not isinstance(url, str) or urlparse(url).scheme not in {"http", "https"}:
        return _md(title)
    safe = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29").replace("\n", "").replace("\r", "")
    return "[{}]({})".format(_md(title).replace("[", "\\[").replace("]", "\\]"), safe)


def _commit_render(artifacts, obsolete, data_dir):
    """Stage every output and roll back file changes if publication fails."""
    staging = Path(tempfile.mkdtemp(prefix=".scout-render-", dir=str(data_dir)))
    previous, staged, changed = {}, {}, []
    preserve_backups = False
    try:
        for index, (path, content) in enumerate(artifacts.items()):
            staged[path] = staging / ("new-" + str(index))
            staged[path].write_text(content, encoding="utf-8")
        for index, path in enumerate(list(artifacts) + obsolete):
            _require(not path.is_symlink(), "Refusing to replace a symlink output: " + str(path))
            previous[path] = None
            if path.exists():
                backup = staging / ("old-" + str(index))
                shutil.copyfile(path, backup)
                previous[path] = backup
        for path, temporary in staged.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            # A replacement may finish and then be interrupted before returning.
            changed.append(path)
            os.replace(temporary, path)
        for path in obsolete:
            changed.append(path)
            path.unlink()
    except BaseException:
        # Keep recovery files if rollback itself is interrupted. Cleanup becomes
        # safe only after every old output has been restored successfully.
        preserve_backups = True
        rollback_errors = []
        for path in reversed(changed):
            try:
                if previous[path] is None:
                    if path.exists():
                        path.unlink()
                else:
                    os.replace(previous[path], path)
            except OSError as exc:
                rollback_errors.append(str(exc))
        if rollback_errors:
            raise OSError("Render publication and rollback failed; recovery files kept at {}: {}".format(staging, "; ".join(rollback_errors)))
        preserve_backups = False
        raise
    finally:
        if not preserve_backups:
            try:
                shutil.rmtree(staging)
            except OSError as exc:
                print("scout: output publication status is unchanged; staging cleanup failed at {}: {}".format(staging, exc), file=sys.stderr)


def _run_history(run):
    """Walk the original collection and intermediate imports recorded in a JSON bundle."""
    while isinstance(run, dict):
        yield run
        run = run.get("input_run")


def _is_synthetic_run(run):
    return any(item.get("synthetic_demo") is True for item in _run_history(run))


def _source_status(run):
    # Legacy bundles can list source names without individual diagnostics.
    status = run.get("status", "unknown")
    if status not in ("complete", "success", "ok"):
        return status
    for item in _run_history(run):
        if item.get("status") in ("failed", "partial") or item.get("truncated"):
            return "partial"
        sources = item.get("sources", [])
        _require(isinstance(sources, list), "run.sources must be an array")
        for source in sources:
            if isinstance(source, str):
                continue
            _require(isinstance(source, dict), "run.sources entries must be objects or names")
            if source.get("truncated") or source.get("status") in ("failed", "partial"):
                return "partial"
    return status


def _format_labels(result):
    candidate = result["candidate"]
    person, company, relation, financing = [candidate[k] for k in ("person", "company", "relationship", "financing")]
    if financing["stage"] == "unknown":
        stage_label = FACT_LABELS[financing["status"]]
    elif result.get("effective_stage") == "unknown":
        stage_label = "{}（{}，未用于评分）".format(financing["stage"], FACT_LABELS[financing["status"]])
    else:
        stage_label = "{} ({})".format(financing["stage"], financing["confidence"])
    company_label = FACT_LABELS[company["status"]]
    if company.get("name"):
        company_label = "{}（{}）".format(company["name"], company_label)
    if relation["status"] == "verified":
        company_label += " / " + relation["type"]
    elif relation["status"] != "unknown" or company.get("name"):
        company_label += " / 关系" + FACT_LABELS[relation["status"]]
    person_name = person.get("name")
    listed_name = person.get("listed_name")
    if person["status"] != "verified":
        person_label = FACT_LABELS[person["status"]]
        if listed_name or person_name:
            person_label = "{}（{}）".format(listed_name or person_name, person_label)
    elif listed_name and normalized_name(listed_name) != normalized_name(person_name):
        person_label = "{} (署名: {})".format(person_name, listed_name)
    else:
        person_label = person_name
    return person_label, company_label, stage_label


def _validate_selection(selection, papers, candidates):
    slots = {}
    for candidate in candidates:
        pid = candidate["paper_id"].strip()
        slots.setdefault(pid, []).append(candidate.get("author_index"))
    omitted = sorted(set(papers) - set(slots))
    _require(isinstance(selection, dict) and isinstance(selection.get("omitted_paper_ids"), list)
             and all(isinstance(value, str) for value in selection["omitted_paper_ids"])
             and sorted(selection["omitted_paper_ids"]) == omitted,
             "selection.omitted_paper_ids must account for every paper without a candidate")
    _require(selection.get("total") == len(papers) and selection.get("selected") == len(slots),
             "selection counts do not match bundle")
    # Older packets may predate the explicit mode and candidate count.
    mode = selection.get("mode", "paper")
    _require(mode in ("paper", "per_author"), "invalid selection.mode")
    _require(selection.get("candidates", len(candidates)) == len(candidates),
             "selection.candidates does not match the number of candidates")
    for pid, indices in slots.items():
        pinned = [index for index in indices if index is not None]
        _require(len(pinned) == len(set(pinned)), "duplicate candidate for the same paper author_index")
        if mode == "per_author":
            authors = papers[pid].get("authors")
            expected = set(range(len(authors))) if authors else {None}
            _require(len(indices) == len(expected) and set(indices) == expected,
                     "per_author selection requires one candidate for every author_index of " + pid)
    return omitted


def _evaluate_review(review_path, profile_path=None):
    review = _read_json(review_path)
    _require(not (isinstance(review, dict) and review.get("review_schema") == LEGACY_REVIEW_SCHEMA),
             "This is a v1 review; run `research-radar scout migrate --review {}` first.".format(review_path))
    _require(isinstance(review, dict) and review.get("schema_version") == 1 and review.get("review_schema") == REVIEW_SCHEMA,
             "unsupported review schema")
    synthetic = review.get("synthetic_demo") is True
    profile = load_profile(profile_path)
    bundle = review.get("paper_bundle")
    run_id, papers = _index_bundle(bundle)
    _date(review.get("as_of"), "review.as_of")
    as_of = _parse_date(review["as_of"])
    _require(as_of <= _today(), "review.as_of is in the future")
    _require(synthetic or not _is_synthetic_run(bundle["run"]),
             "paper bundle is synthetic but the review is not marked synthetic_demo")
    evidence = _evidence_index(review, as_of, synthetic=synthetic)
    candidates = review.get("candidates")
    _require(isinstance(candidates, list), "candidates must be an array")
    results = [assess_candidate(c, papers, evidence, profile, as_of=as_of) for c in candidates]
    _require(len({r["candidate_id"] for r in results}) == len(results), "duplicate candidate id")
    # Several authors of one paper may be candidates; the same byline slot or person may not repeat.
    people = [(c["paper_id"].strip(), c["person"]["id"]) for c in candidates if c["person"].get("id")]
    _require(len(set(people)) == len(people), "duplicate candidate for the same paper and person.id")
    person_ids = {c["person"]["id"] for c in candidates if c["person"]["status"] == "verified"}
    company_ids = {c["company"]["id"] for c in candidates if c["company"]["status"] == "verified"}
    _require(person_ids.isdisjoint(company_ids), "person and company IDs must be distinct across candidates")
    selection = review.get("selection")
    omitted = _validate_selection(selection, papers, candidates)
    ranked = sorted((r for r in results if r["status"] == "scored"), key=lambda r: (-r["score"], r["candidate_id"]))
    # Multiple papers about the same company or person yield one outreach suggestion
    # and prevent duplicate researcher dossiers from colliding on person.id.
    unique, seen_companies, seen_people = [], set(), set()
    for result in ranked:
        candidate = result["candidate"]
        person_id = candidate["person"]["id"]
        founder_link = (candidate["relationship"]["status"] == "verified"
                        and candidate["relationship"].get("type") in {"founder", "cofounder"})
        company_id = candidate["company"]["id"] if founder_link else None
        if person_id in seen_people or (company_id is not None and company_id in seen_companies):
            result["duplicate_entity"] = True
            continue
        seen_people.add(person_id)
        if company_id is not None:
            seen_companies.add(company_id)
        unique.append(result)
    pending = [r for r in results if r["status"] == "needs_review"]
    out_of_scope = [r for r in results if r["status"] == "out_of_scope"]
    excluded_stage = [r for r in results if r["status"] == "excluded_stage"]
    overall_status = "needs_review" if pending or omitted else "complete"
    source_status = _source_status(bundle["run"])
    if source_status not in ("complete", "success", "ok"):
        overall_status = "partial_source" if overall_status == "complete" else "needs_review_partial_source"
    return {
        "review": review, "synthetic": synthetic, "profile": profile, "bundle": bundle,
        "run_id": run_id, "as_of": as_of, "papers": papers, "selection": selection,
        "results": results, "ranked": ranked, "unique": unique, "pending": pending,
        "omitted": omitted, "out_of_scope": out_of_scope, "excluded_stage": excluded_stage,
        "overall_status": overall_status, "source_status": source_status,
    }


def validate(review_path, profile_path=None):
    """Dry-run validation of a review packet without writing any report files."""
    state = _evaluate_review(review_path, profile_path=profile_path)
    return {
        "valid": True,
        "review": str(review_path),
        "run_id": state["run_id"],
        "as_of": state["as_of"].isoformat(),
        "synthetic_demo": state["synthetic"],
        "status": state["overall_status"],
        "source_status": state["source_status"],
        "counts": {
            "scored_candidates": len(state["ranked"]),
            "unique_entities": len(state["unique"]),
            "pending_candidates": len(state["pending"]),
            "omitted_unreviewed": len(state["omitted"]),
            "out_of_scope": len(state["out_of_scope"]),
            "excluded_stage": len(state["excluded_stage"]),
            "duplicate_entities": len(state["ranked"]) - len(state["unique"]),
        },
    }


def render(review_path, data_dir, profile_path=None, top=10):
    _require(isinstance(top, int) and not isinstance(top, bool) and top > 0, "top must be a positive integer")
    state = _evaluate_review(review_path, profile_path=profile_path)
    review, synthetic, profile, bundle = state["review"], state["synthetic"], state["profile"], state["bundle"]
    run_id, as_of, papers, selection = state["run_id"], state["as_of"], state["papers"], state["selection"]
    results, ranked, unique, pending, omitted = state["results"], state["ranked"], state["unique"], state["pending"], state["omitted"]
    out_of_scope, excluded_stage, overall_status = state["out_of_scope"], state["excluded_stage"], state["overall_status"]
    duplicate_entities = len(ranked) - len(unique)
    selected = unique[:top]
    displayed = selected + pending[:max(0, top - len(selected))]
    target = Path(data_dir) / "Research"
    target.mkdir(parents=True, exist_ok=True)
    # Older versions also put filtered reports at the unscoped run path.
    output_id = run_id
    mode = selection.get("mode", "paper")
    previous_audit = None
    legacy_path = target / ("团队雷达_" + run_id + ".evidence.json")
    if not omitted and mode == "paper" and legacy_path.exists():
        previous_audit = _read_json(legacy_path)
        _require(isinstance(previous_audit, dict), "Existing audit must be an object")
    previous_selection = (previous_audit or {}).get("selection", {})
    _require(isinstance(previous_selection, dict), "Invalid selection in existing audit")
    if (omitted or mode == "per_author" or previous_selection.get("omitted_paper_ids")
            or previous_selection.get("mode") == "per_author"):
        scope = json.dumps([mode, sorted(set(papers) - set(omitted))], ensure_ascii=False)
        output_id += "_" + _stable_id("scope", scope)
        previous_audit = None
    stem = "团队雷达_" + output_id
    report_path = target / (stem + ".md")
    audit_path = target / (stem + ".evidence.json")
    rows = ["# 团队雷达 {} · {}\n".format(run_id, overall_status)]
    if synthetic:
        rows.append("> " + SYNTHETIC_BANNER + "\n")
    rows.append("- {}评审 · 选中论文 {}/{} · 未选论文 {} · 待审候选 {}".format(
        "逐作者" if mode == "per_author" else "逐篇", selection["selected"], len(papers), len(omitted), len(pending)))
    rows.append("- 已评分候选 {} · 去重后 {} · 本表展示 {} · [查看证据与评分]({})".format(
        len(ranked), len(unique), len(displayed), audit_path.name))
    rows.append("- 研究截止日: `{}` · 来源状态: `{}` · 阶段排除: {} · 范围外: {} · 重复实体合并: {}\n".format(
        as_of.isoformat(), _md(state["source_status"]),
        len(excluded_stage), len(out_of_scope), duplicate_entities))
    rows.extend([
        "| # | 论文 | 研究者 | 机构 | 公司/关系 | 阶段(置信) | 推送分 | 状态 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for index, result in enumerate(displayed, 1):
        candidate, paper = result["candidate"], papers[result["paper_id"]]
        person = candidate["person"]
        person_label, company_label, stage_label = _format_labels(result)
        rows.append("| {} | {} | {} | {} | {} | {} | {} | {} |".format(
            index, _link(paper.get("title", result["paper_id"]), paper.get("url")),
            _md(person_label), _md(person.get("affiliation")), _md(company_label),
            _md(stage_label), "—" if result["score"] is None else "{:.2f}".format(result["score"]), result["status"]))
    if not displayed:
        rows.append("| — | 无可展示候选 | — | — | — | — | — | {} |".format(overall_status))
    audit = {"schema_version": 1, "review_schema": REVIEW_SCHEMA, "run": bundle["run"],
             "as_of": as_of.isoformat(), "prepared_at": review.get("prepared_at"),
             "as_of_history": review.get("as_of_history", []), "synthetic_demo": synthetic,
             "status": overall_status, "source_status": state["source_status"], "profile": profile, "selection": selection,
             "counts": {"scored_candidates": len(ranked), "unique_entities": len(unique),
                        "pending_candidates": len(pending), "omitted_unreviewed": len(omitted),
                        "out_of_scope": len(out_of_scope), "excluded_stage": len(excluded_stage),
                        "duplicate_entities": duplicate_entities, "displayed_scored": len(selected)},
             "evidence": review["evidence"], "results": results,
             "limitations": "Validation checks references and entity consistency, not whether cited pages substantiate human/model claims."}
    profile_paths = []
    generated = Path(data_dir) / "Researchers" / "generated" / output_id
    _require(not generated.is_symlink(), "Generated run directory must not be a symlink: " + str(generated))
    artifacts = {report_path: "\n".join(rows) + "\n"}
    for result in selected[:3]:
        person = result["candidate"]["person"]
        _, company_label, stage_label = _format_labels(result)
        comp = result["components"]
        dims = comp["scores_0_to_5"]
        path = generated / (_stable_id("person", person["id"]) + ".md")
        lines = ["# {}".format(_md(person["name"])), ""]
        if synthetic:
            lines.extend(["> " + SYNTHETIC_BANNER, ""])
        lines.extend([GENERATED_PROFILE_MARKER, ""])
        lines.append("- Stable ID: {}".format(_md(person["id"])))
        if person.get("listed_name") and normalized_name(person["listed_name"]) != normalized_name(person["name"]):
            lines.append("- 论文署名: {}".format(_md(person["listed_name"])))
        lines.extend([
            "- 角色: {}".format(_md(person["role"])),
            "- 机构: {}".format(_md(person.get("affiliation"))),
            "- 公司/关系: {}".format(_md(company_label)),
            "- 融资阶段: {}".format(_md(stage_label)),
            "- 研究截止日: `{}`".format(as_of.isoformat()),
            "- 推送分: {:.2f}（技术 {:g} / 团队 {:g} / 策略匹配 {:g} / 联系可达性 {:g}；阶段系数 {:g}；可见度加成 {:+.0%}）".format(
                result["score"], dims["technical"], dims["team"], dims["thesis_fit"], dims["reachability"],
                comp["stage_multiplier"], comp["visibility_bonus"]),
            "- 证据与分项: [审核记录](../../../Research/{})".format(audit_path.name),
            "- 来源论文: {}".format(_link(papers[result["paper_id"]].get("title"), papers[result["paper_id"]].get("url"))),
            "- 未决问题: {}".format("；".join(_md(q) for q in result["candidate"]["open_questions"]) or "已记录为无"),
        ])
        artifacts[path] = "\n".join(lines) + "\n"
        profile_paths.append(str(path))
    obsolete = []
    previous_person_files = set()
    if audit_path.exists():
        if previous_audit is None:
            previous_audit = _read_json(audit_path)
        previous_run = previous_audit.get("run") if isinstance(previous_audit, dict) else None
        _require(isinstance(previous_run, dict) and previous_run.get("id") == run_id,
                 "Existing audit does not match this run; preserve it and choose another data directory.")
        previous_results = previous_audit.get("results")
        _require(isinstance(previous_results, list) and all(isinstance(r, dict) for r in previous_results),
                 "Existing audit results are invalid; preserve it and choose another data directory.")
        for previous_result in previous_results:
            candidate = previous_result.get("candidate")
            person = candidate.get("person") if isinstance(candidate, dict) else None
            person_id = person.get("id") if isinstance(person, dict) else None
            if isinstance(person_id, str):
                previous_person_files.add(_stable_id("person", person_id) + ".md")
    if generated.exists():
        for path in generated.iterdir():
            if (path.name in previous_person_files and path not in artifacts and not path.is_symlink() and path.is_file()
                    and re.fullmatch(r"person-[a-f0-9]{16}\.md", path.name)
                    and GENERATED_PROFILE_MARKER in path.read_text(encoding="utf-8")):
                obsolete.append(path)
    audit["generated_profiles"] = profile_paths
    artifacts[audit_path] = json.dumps(audit, ensure_ascii=False, indent=2) + "\n"
    _commit_render(artifacts, obsolete, Path(data_dir))
    return {"status": overall_status, "report": str(report_path), "evidence": str(audit_path), "profiles": profile_paths,
            "scored": len(unique), "needs_review": len(pending) + len(omitted),
            "pending_candidates": len(pending), "omitted_papers": len(omitted)}


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare", help="Create an unfilled review package for host research")
    prepare_parser.add_argument("--papers", required=True)
    prepare_parser.add_argument("--out", required=True)
    prepare_parser.add_argument("--limit", type=int)
    prepare_parser.add_argument("--overwrite", action="store_true", help="Explicitly reset an existing review output")
    prepare_parser.add_argument("--per-author", action="store_true", help="One candidate per byline author instead of per paper")
    prepare_parser.add_argument("--paper-id", action="append", dest="paper_ids",
                                help="Select specific paper ID(s) to prepare (repeatable); unselected papers are listed in selection.omitted_paper_ids")
    prepare_parser.add_argument("--cluster", help="Select papers matching a topic cluster (or Unclassified); unselected papers are listed in selection.omitted_paper_ids")
    refresh_parser = commands.add_parser("refresh", help="Advance a review's research cutoff (as_of) before adding newer evidence")
    refresh_parser.add_argument("--review", required=True)
    refresh_parser.add_argument("--as-of", help="YYYY-MM-DD; default today (UTC)")
    migrate_parser = commands.add_parser("migrate", help="Upgrade a v1 review in place and keep a .v1-backup copy")
    migrate_parser.add_argument("--review", required=True)
    validate_parser = commands.add_parser("validate", help="Dry-run validate a review package without writing report files")
    validate_parser.add_argument("--review", required=True)
    validate_parser.add_argument("--profile", "--rubric", dest="profile")
    render_parser = commands.add_parser("render", help="Validate and render a host-researched review package")
    render_parser.add_argument("--review", required=True)
    render_parser.add_argument("--data-dir", default="data")
    render_parser.add_argument("--profile", "--rubric", dest="profile")
    render_parser.add_argument("--top", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            review = prepare(args.papers, args.out, args.limit, overwrite=args.overwrite,
                             per_author=args.per_author, paper_ids=args.paper_ids, cluster=args.cluster)
            print(json.dumps({"review": str(args.out), "selected": review["selection"]["selected"],
                              "candidates": len(review["candidates"]),
                              "unreviewed_omitted": len(review["selection"]["omitted_paper_ids"])}, ensure_ascii=False))
        elif args.command == "refresh":
            print(json.dumps(refresh(args.review, args.as_of), ensure_ascii=False))
        elif args.command == "migrate":
            print(json.dumps(migrate(args.review), ensure_ascii=False))
        elif args.command == "validate":
            print(json.dumps(validate(args.review, args.profile), ensure_ascii=False))
        else:
            print(json.dumps(render(args.review, args.data_dir, args.profile, args.top), ensure_ascii=False))
        return 0
    except (ValueError, OSError, KeyError, TypeError, yaml.YAMLError) as exc:
        print("scout: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
