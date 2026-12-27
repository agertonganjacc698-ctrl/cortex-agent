"""Synthetic regression tests for scripts/check_ci_evidence.py.

Runs offline with: python3 -I -B -S tests/test_ci_evidence.py -v
All fixtures are constructed in memory; no host repository, network, archive,
or subprocess is used.
"""

import copy
import hashlib
import importlib.util
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_MODULE_PATH = ROOT / "scripts" / "check_ci_evidence.py"
_SPEC = importlib.util.spec_from_file_location("check_ci_evidence", str(_MODULE_PATH))
ce = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ce)

CELLS = tuple("grid-%d" % i for i in range(9))
SUITES = ("tests", "evals")
PHASES = ("setup", "call", "teardown")
COMMIT = "0123456789abcdef0123456789abcdef01234567"
POLICY_VERSION = "ci-policy-2026-12-27"
RUN_ID = 90125
ATTEMPT = 1
COLLECTOR = "pytest-evidence"


def make_policy():
    checklists = {}
    for index, cell in enumerate(CELLS):
        checklists[cell] = {
            "tests": [
                "tests/%s/test_core.py::test_alpha" % cell,
                "tests/%s/test_core.py::test_param[case-%d]" % (cell, index),
            ],
            "evals": [
                "cortex_agent/evals/%s/test_eval.py::test_eval_ok[suite-%d]" % (cell, index)
            ],
        }
    return {
        "schema_version": 1,
        "policy_version": POLICY_VERSION,
        "repository": "cortex-agent/cortex-agent",
        "workflow": "ci",
        "allowed_workflow_versions": ["workflow-v1"],
        "allowed_collector_versions": ["collector-v1"],
        "cells": list(CELLS),
        "jobs": dict((cell, "job-" + cell) for cell in CELLS),
        "checklists": checklists,
        "source_requirements": {"tests": [COLLECTOR], "evals": [COLLECTOR]},
    }


def make_run(policy):
    return {
        "repository": policy["repository"],
        "workflow": policy["workflow"],
        "workflow_version": policy["allowed_workflow_versions"][0],
        "commit": COMMIT,
        "run_id": RUN_ID,
        "attempt": ATTEMPT,
        "policy_version": POLICY_VERSION,
        "collector_version": policy["allowed_collector_versions"][0],
    }


def dump_payload(payload):
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def make_payload(policy, run, cell, suite):
    nodes = list(policy["checklists"][cell][suite])
    job = policy["jobs"][cell]
    proc = "proc-%s-%s-instance" % (cell, suite)
    payload = {
        "schema": ce.SCHEMA,
        "identity": dict(run),
        "cell": cell,
        "suite": suite,
        "job_id": job,
        "artifact_id": "artifact-%s-%s" % (cell, suite),
        "process_instance": proc,
        "collector": COLLECTOR,
        "collection": {"exit_code": 0, "count": len(nodes), "nodeids": list(nodes)},
        "events": [],
        "exit": {"exit_code": 0, "terminal_state": ce.TERMINAL_STATE},
    }
    for node in nodes:
        for phase in PHASES:
            payload["events"].append(
                {
                    "nodeid": node,
                    "phase": phase,
                    "outcome": "passed",
                    "run_id": run["run_id"],
                    "attempt": run["attempt"],
                    "process_instance": proc,
                    "job_id": job,
                    "collector": COLLECTOR,
                }
            )
    return payload


def make_entry(policy, run, cell, suite):
    payload = make_payload(policy, run, cell, suite)
    raw = dump_payload(payload)
    job = policy["jobs"][cell]
    proc = "proc-%s-%s-instance" % (cell, suite)
    event_sources = [
        {
            "nodeid": event["nodeid"],
            "phase": event["phase"],
            "run_id": run["run_id"],
            "attempt": run["attempt"],
            "process_instance": proc,
            "job_id": job,
            "collector": COLLECTOR,
        }
        for event in payload["events"]
    ]
    return {
        "cell": cell,
        "suite": suite,
        "job_id": job,
        "artifact_id": "artifact-%s-%s" % (cell, suite),
        "archive_digest": "sha256:"
        + hashlib.sha256(("archive:%s:%s" % (cell, suite)).encode("utf-8")).hexdigest(),
        "member_name": "%s-%s.json" % (cell, suite),
        "member_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "process_instance": proc,
        "exit_code": 0,
        "terminal_state": ce.TERMINAL_STATE,
        "collector": COLLECTOR,
        "event_sources": event_sources,
        "raw_bytes": raw,
    }


def refresh_digest(entry):
    entry["member_digest"] = "sha256:" + hashlib.sha256(entry["raw_bytes"]).hexdigest()


def set_payload(entry, payload):
    entry["raw_bytes"] = dump_payload(payload)
    refresh_digest(entry)


def load_payload(entry):
    return json.loads(entry["raw_bytes"].decode("utf-8"))


def find_entry(entries, cell, suite):
    for entry in entries:
        if entry["cell"] == cell and entry["suite"] == suite:
            return entry
    raise AssertionError("entry not found")


def codes(result):
    return [reason["code"] for reason in result["reasons"]]


def kinds(result):
    return [item["kind"] for item in result["missing"]]


class CiEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.policy = make_policy()
        self.run = make_run(self.policy)
        self.entries = [
            make_entry(self.policy, self.run, cell, suite)
            for cell in CELLS
            for suite in SUITES
        ]

    def test_pass_normal_control(self):
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(set(result.keys()), {"decision", "reasons", "missing"})
        self.assertEqual(result["decision"], "PASS")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["missing"], [])
        self.assertIn("[case-", json.dumps(self.policy["checklists"]["grid-0"]["tests"]))
        self.assertIn("[suite-", json.dumps(self.policy["checklists"]["grid-0"]["evals"]))

    def test_missing_whole_entry_is_hold(self):
        self.entries = [
            entry
            for entry in self.entries
            if not (entry["cell"] == "grid-4" and entry["suite"] == "evals")
        ]
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "HOLD")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(len(result["missing"]), 1)
        item = result["missing"][0]
        self.assertEqual(item["kind"], "entry_not_provided")
        self.assertEqual(item["cell"], "grid-4")
        self.assertEqual(item["suite"], "evals")

    def test_duplicate_supplied_entry_does_not_cover_missing_cell(self):
        self.entries = [
            entry
            for entry in self.entries
            if not (entry["cell"] == "grid-8" and entry["suite"] == "evals")
        ]
        duplicate = copy.deepcopy(find_entry(self.entries, "grid-0", "evals"))
        self.entries.append(duplicate)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("duplicate_entry", codes(result))
        missing = result["missing"]
        self.assertTrue(
            any(
                item["kind"] == "entry_not_provided"
                and item["cell"] == "grid-8"
                and item["suite"] == "evals"
                for item in missing
            )
        )

    def test_missing_receipt_field_is_fail_and_marked_missing(self):
        entry = find_entry(self.entries, "grid-2", "tests")
        entry.pop("artifact_id")
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(
            any(
                reason["code"] == "entry_field_missing"
                and reason["field"] == "artifact_id"
                and reason["cell"] == "grid-2"
                and reason["suite"] == "tests"
                for reason in result["reasons"]
            )
        )
        self.assertTrue(
            any(
                item["kind"] == "entry_field_missing"
                and item["field"] == "artifact_id"
                for item in result["missing"]
            )
        )

    def test_missing_payload_field_is_fail(self):
        entry = find_entry(self.entries, "grid-2", "tests")
        payload = load_payload(entry)
        payload.pop("exit")
        set_payload(entry, payload)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(
            any(
                reason["code"] == "payload_field_missing" and reason["field"] == "exit"
                for reason in result["reasons"]
            )
        )
        self.assertTrue(any(item["kind"] == "payload_field_missing" for item in result["missing"]))

    def test_self_trusted_extra_fields_rejected_without_echo(self):
        entry = find_entry(self.entries, "grid-1", "evals")
        payload = load_payload(entry)
        payload["trusted"] = True
        payload["verified"] = True
        payload["candidate_secret"] = "SECRET-DO-NOT-ECHO"
        set_payload(entry, payload)
        entry["trusted"] = True
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_extra_field", codes(result))
        self.assertIn("entry_extra_field", codes(result))
        rendered = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("SECRET-DO-NOT-ECHO", rendered)
        self.assertNotIn("candidate_secret", rendered)

    def test_duplicate_key_after_unicode_escape_rejected(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        text = entry["raw_bytes"].decode("utf-8")
        needle = '"schema":"cortex-agent.ci-evidence.v1"'
        self.assertIn(needle, text)
        replacement = needle + ',"\\u0073chema":"cortex-agent.ci-evidence.v1"'
        entry["raw_bytes"] = text.replace(needle, replacement, 1).encode("utf-8")
        refresh_digest(entry)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_duplicate_key", codes(result))

    def test_invalid_utf8_rejected(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        entry["raw_bytes"] = b"\xff\xfe" + entry["raw_bytes"]
        refresh_digest(entry)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_not_utf8", codes(result))

    def test_trailing_data_rejected(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        entry["raw_bytes"] = entry["raw_bytes"] + b" {}"
        refresh_digest(entry)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_trailing_data", codes(result))

    def test_float_and_constant_rejected(self):
        base = copy.deepcopy(self.entries)
        for label, replacement in (
            ("float", '"run_id":90125.0'),
            ("nan", '"run_id":NaN'),
        ):
            with self.subTest(label=label):
                entries = copy.deepcopy(base)
                entry = find_entry(entries, "grid-0", "tests")
                text = entry["raw_bytes"].decode("utf-8")
                needle = '"run_id":90125'
                self.assertIn(needle, text)
                entry["raw_bytes"] = text.replace(needle, replacement, 1).encode("utf-8")
                refresh_digest(entry)
                result = ce.aggregate(self.policy, self.run, entries)
                self.assertEqual(result["decision"], "FAIL")
                self.assertIn("payload_disallowed_number", codes(result))

    def test_int_out_of_range_rejected(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        text = entry["raw_bytes"].decode("utf-8")
        needle = '"run_id":90125'
        self.assertIn(needle, text)
        replacement = '"run_id":' + "9" * 30
        entry["raw_bytes"] = text.replace(needle, replacement, 1).encode("utf-8")
        refresh_digest(entry)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_int_out_of_range", codes(result))

    def test_payload_too_large_rejected(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        limit = ce.LIMITS["raw_bytes"]
        entry["raw_bytes"] = entry["raw_bytes"] + b" " * (limit + 1 - len(entry["raw_bytes"]))
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_too_large", codes(result))

    def test_depth_limit_rejected(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        entry["raw_bytes"] = b'{"x":' * 20 + b"0" + b"}" * 20
        refresh_digest(entry)
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("payload_depth_exceeded", codes(result))

    def test_wrong_attempt_detected(self):
        with self.subTest(case="payload_identity_attempt"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["identity"]["attempt"] = ATTEMPT + 1
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(
                any(
                    reason["code"] == "payload_run_mismatch"
                    and reason["field"] == "identity.attempt"
                    for reason in result["reasons"]
                )
            )
        with self.subTest(case="all_event_and_source_attempts"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["identity"]["attempt"] = ATTEMPT + 1
            for event in payload["events"]:
                event["attempt"] = ATTEMPT + 1
            for binding in entry["event_sources"]:
                binding["attempt"] = ATTEMPT + 1
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            found = codes(result)
            self.assertIn("payload_run_mismatch", found)
            self.assertIn("event_run_mismatch", found)
            self.assertIn("event_source_run_mismatch", found)

    def test_single_event_run_swap_detected(self):
        with self.subTest(case="payload_event"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["events"][1]["run_id"] = RUN_ID + 1
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(
                any(
                    reason["code"] == "event_run_mismatch"
                    and reason["phase"] == "call"
                    and reason["node"] == payload["events"][1]["nodeid"]
                    for reason in result["reasons"]
                )
            )
        with self.subTest(case="receipt_event_source"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            entry["event_sources"][1]["run_id"] = RUN_ID + 1
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_source_run_mismatch", codes(result))

    def test_single_event_process_swap_detected(self):
        with self.subTest(case="payload_event"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["events"][2]["process_instance"] = "proc-grid-0-evals-instance"
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(
                any(
                    reason["code"] == "event_process_mismatch"
                    and reason["phase"] == "teardown"
                    for reason in result["reasons"]
                )
            )
        with self.subTest(case="receipt_event_source"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            entry["event_sources"][2]["process_instance"] = "proc-grid-0-evals-instance"
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_source_process_mismatch", codes(result))

    def test_event_source_evidence_absent_partial_or_empty_is_hold(self):
        with self.subTest(case="key_absent"):
            entries = copy.deepcopy(self.entries)
            find_entry(entries, "grid-0", "tests").pop("event_sources")
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "HOLD")
            self.assertEqual(result["reasons"], [])
            self.assertIn("event_source_evidence_missing", kinds(result))
        with self.subTest(case="empty_list"):
            entries = copy.deepcopy(self.entries)
            find_entry(entries, "grid-0", "tests")["event_sources"] = []
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "HOLD")
            self.assertEqual(result["reasons"], [])
            self.assertIn("event_source_evidence_missing", kinds(result))
        with self.subTest(case="partial_binding"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            removed = entry["event_sources"].pop()
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "HOLD")
            self.assertEqual(result["reasons"], [])
            self.assertTrue(
                any(
                    item["kind"] == "event_source_binding_missing"
                    and item["node"] == removed["nodeid"]
                    and item["phase"] == removed["phase"]
                    for item in result["missing"]
                )
            )

    def test_event_source_mismatch_duplicate_and_unknown_collector_fail(self):
        with self.subTest(case="job_mismatch"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "evals")
            entry["event_sources"][0]["job_id"] = "job-other"
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_source_job_mismatch", codes(result))
        with self.subTest(case="duplicate_binding"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "evals")
            entry["event_sources"].append(copy.deepcopy(entry["event_sources"][0]))
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_source_duplicate", codes(result))
        with self.subTest(case="collector_mismatch"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "evals")
            entry["event_sources"][0]["collector"] = "other-collector"
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_source_collector_mismatch", codes(result))

    def test_member_digest_mismatch_fail(self):
        entry = find_entry(self.entries, "grid-0", "tests")
        entry["raw_bytes"] = entry["raw_bytes"] + b" "
        result = ce.aggregate(self.policy, self.run, self.entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("member_digest_mismatch", codes(result))

    def test_cross_cell_and_suite_splice_detected(self):
        with self.subTest(case="cross_cell"):
            entries = copy.deepcopy(self.entries)
            target = find_entry(entries, "grid-0", "tests")
            other = find_entry(entries, "grid-1", "tests")
            target["raw_bytes"] = other["raw_bytes"]
            target["member_digest"] = other["member_digest"]
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(
                any(
                    reason["code"] == "payload_entry_mismatch" and reason["field"] == "cell"
                    for reason in result["reasons"]
                )
            )
        with self.subTest(case="cross_suite"):
            entries = copy.deepcopy(self.entries)
            target = find_entry(entries, "grid-2", "tests")
            other = find_entry(entries, "grid-2", "evals")
            target["raw_bytes"] = other["raw_bytes"]
            target["member_digest"] = other["member_digest"]
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(
                any(
                    reason["code"] == "payload_entry_mismatch" and reason["field"] == "suite"
                    for reason in result["reasons"]
                )
            )

    def test_duplicate_process_and_artifact_rejected(self):
        with self.subTest(case="process_instance"):
            entries = copy.deepcopy(self.entries)
            source = find_entry(entries, "grid-0", "tests")
            target = find_entry(entries, "grid-1", "tests")
            payload = load_payload(target)
            payload["process_instance"] = source["process_instance"]
            for event in payload["events"]:
                event["process_instance"] = source["process_instance"]
            target["process_instance"] = source["process_instance"]
            for binding in target["event_sources"]:
                binding["process_instance"] = source["process_instance"]
            set_payload(target, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("duplicate_process_instance", codes(result))
        with self.subTest(case="artifact_id"):
            entries = copy.deepcopy(self.entries)
            source = find_entry(entries, "grid-0", "tests")
            target = find_entry(entries, "grid-1", "tests")
            payload = load_payload(target)
            payload["artifact_id"] = source["artifact_id"]
            target["artifact_id"] = source["artifact_id"]
            set_payload(target, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("duplicate_artifact_id", codes(result))
        with self.subTest(case="archive_digest"):
            entries = copy.deepcopy(self.entries)
            source = find_entry(entries, "grid-0", "tests")
            target = find_entry(entries, "grid-1", "tests")
            target["archive_digest"] = source["archive_digest"]
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("duplicate_archive_digest", codes(result))

    def test_collection_failures(self):
        base = copy.deepcopy(self.entries)
        with self.subTest(case="exit_code"):
            entries = copy.deepcopy(base)
            entry = find_entry(entries, "grid-2", "tests")
            payload = load_payload(entry)
            payload["collection"]["exit_code"] = 1
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("collection_exit_nonzero", codes(result))
        with self.subTest(case="empty"):
            entries = copy.deepcopy(base)
            entry = find_entry(entries, "grid-2", "tests")
            payload = load_payload(entry)
            payload["collection"]["nodeids"] = []
            payload["collection"]["count"] = 0
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("collection_missing_node", codes(result))
            self.assertIn("collection_node_missing", kinds(result))
        with self.subTest(case="duplicate_node"):
            entries = copy.deepcopy(base)
            entry = find_entry(entries, "grid-2", "tests")
            payload = load_payload(entry)
            payload["collection"]["nodeids"].append(payload["collection"]["nodeids"][0])
            payload["collection"]["count"] = len(payload["collection"]["nodeids"])
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("collection_duplicate_node", codes(result))
        with self.subTest(case="missing_node"):
            entries = copy.deepcopy(base)
            entry = find_entry(entries, "grid-2", "tests")
            payload = load_payload(entry)
            removed = payload["collection"]["nodeids"].pop()
            payload["collection"]["count"] = len(payload["collection"]["nodeids"])
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("collection_missing_node", codes(result))
            self.assertTrue(
                any(
                    item["kind"] == "collection_node_missing" and item["node"] == removed
                    for item in result["missing"]
                )
            )
        with self.subTest(case="unexpected_node_no_echo"):
            entries = copy.deepcopy(base)
            entry = find_entry(entries, "grid-2", "tests")
            payload = load_payload(entry)
            payload["collection"]["nodeids"].append("tests/unknown.py::test_SECRET-NODE")
            payload["collection"]["count"] = len(payload["collection"]["nodeids"])
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("collection_unexpected_node", codes(result))
            self.assertNotIn("SECRET-NODE", json.dumps(result, ensure_ascii=False))

    def test_event_stage_faults(self):
        with self.subTest(case="missing_teardown"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            removed = payload["events"].pop()
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_missing_phase", codes(result))
            self.assertIn("events_count_mismatch", codes(result))
            self.assertTrue(
                any(
                    item["kind"] == "completion_phase_missing"
                    and item["node"] == removed["nodeid"]
                    and item["phase"] == "teardown"
                    for item in result["missing"]
                )
            )
        with self.subTest(case="duplicate_event_same_total_count"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            payload["events"][-1] = copy.deepcopy(payload["events"][-2])
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_duplicate", codes(result))
            self.assertIn("event_missing_phase", codes(result))
        with self.subTest(case="phase_order"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            payload["events"][1], payload["events"][2] = (
                payload["events"][2],
                payload["events"][1],
            )
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_phase_order_invalid", codes(result))
        with self.subTest(case="unexpected_node_no_echo"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            payload["events"][0]["nodeid"] = "tests/unknown.py::test_SECRET-EVENT"
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_unexpected_node", codes(result))
            self.assertNotIn("SECRET-EVENT", json.dumps(result, ensure_ascii=False))
        with self.subTest(case="extra_event_field"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            payload["events"][0]["trusted"] = True
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_field_extra", codes(result))

    def test_outcomes_rejected(self):
        base = copy.deepcopy(self.entries)
        cases = (
            ("skipped", "event_skipped"),
            ("xfailed", "event_xfail"),
            ("xpassed", "event_xfail"),
            ("failed", "event_failed"),
            ("error", "event_failed"),
            ("bogus", "event_outcome_invalid"),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                entries = copy.deepcopy(base)
                entry = find_entry(entries, "grid-3", "tests")
                payload = load_payload(entry)
                payload["events"][0]["outcome"] = outcome
                set_payload(entry, payload)
                result = ce.aggregate(self.policy, self.run, entries)
                self.assertEqual(result["decision"], "FAIL")
                self.assertIn(expected, codes(result))

    def test_nonzero_exit_and_terminal_state_fail(self):
        with self.subTest(case="payload_exit_nonzero"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            payload["exit"]["exit_code"] = 2
            entry["exit_code"] = 2
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("exit_code_nonzero", codes(result))
        with self.subTest(case="receipt_exit_nonzero"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            entry["exit_code"] = 1
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("exit_code_nonzero", codes(result))
            self.assertIn("exit_code_mismatch", codes(result))
        with self.subTest(case="terminal_state_failed"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-3", "tests")
            payload = load_payload(entry)
            payload["exit"]["terminal_state"] = "failed"
            entry["terminal_state"] = "failed"
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("terminal_state_not_completed", codes(result))

    def test_fail_and_missing_evidence_both_preserved(self):
        entries = copy.deepcopy(self.entries)
        entry = find_entry(entries, "grid-0", "tests")
        entry["exit_code"] = 1
        entries = [
            item
            for item in entries
            if not (item["cell"] == "grid-6" and item["suite"] == "evals")
        ]
        result = ce.aggregate(self.policy, self.run, entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertIn("exit_code_nonzero", codes(result))
        self.assertTrue(
            any(
                item["kind"] == "entry_not_provided"
                and item["cell"] == "grid-6"
                and item["suite"] == "evals"
                for item in result["missing"]
            )
        )

    def test_boolean_as_integer_rejected(self):
        with self.subTest(case="identity_attempt_true"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["identity"]["attempt"] = True
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(any(reason["field"] == "identity.attempt" for reason in result["reasons"]))
        with self.subTest(case="collection_count_true"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["collection"]["count"] = True
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(result["reasons"])
        with self.subTest(case="payload_exit_false_and_receipt_false"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["exit"]["exit_code"] = False
            entry["exit_code"] = False
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            found = codes(result)
            self.assertIn("payload_field_invalid", found)
            self.assertIn("entry_field_invalid", found)
        with self.subTest(case="event_attempt_true"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            payload = load_payload(entry)
            payload["events"][0]["attempt"] = True
            set_payload(entry, payload)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertTrue(result["reasons"])
        with self.subTest(case="event_source_attempt_true"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            entry["event_sources"][0]["attempt"] = True
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("event_source_invalid", codes(result))
        with self.subTest(case="receipt_exit_false"):
            entries = copy.deepcopy(self.entries)
            entry = find_entry(entries, "grid-0", "tests")
            entry["exit_code"] = False
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("entry_field_invalid", codes(result))

    def test_unknown_axis_and_invalid_inputs(self):
        with self.subTest(case="unknown_axis"):
            entries = copy.deepcopy(self.entries)
            extra = copy.deepcopy(find_entry(entries, "grid-0", "tests"))
            extra["cell"] = "grid-unknown"
            entries.append(extra)
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("entry_unknown_axis", codes(result))
        with self.subTest(case="invalid_policy"):
            policy = copy.deepcopy(self.policy)
            policy["checklists"]["grid-0"]["tests"] = []
            result = ce.aggregate(policy, self.run, self.entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("policy_invalid", codes(result))
        with self.subTest(case="invalid_run"):
            run = copy.deepcopy(self.run)
            run["commit"] = "abc"
            result = ce.aggregate(self.policy, run, self.entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("run_invalid", codes(result))
        with self.subTest(case="entries_not_list"):
            result = ce.aggregate(self.policy, self.run, {})
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("entries_invalid", codes(result))
        with self.subTest(case="raw_bytes_not_bytes"):
            entries = copy.deepcopy(self.entries)
            find_entry(entries, "grid-0", "tests")["raw_bytes"] = "not-bytes"
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("raw_bytes_invalid", codes(result))
        with self.subTest(case="collector_not_allowed"):
            entries = copy.deepcopy(self.entries)
            find_entry(entries, "grid-0", "tests")["collector"] = "other-collector"
            result = ce.aggregate(self.policy, self.run, entries)
            self.assertEqual(result["decision"], "FAIL")
            self.assertIn("entry_source_not_allowed", codes(result))

    def test_order_independent_and_inputs_not_mutated(self):
        policy_snapshot = copy.deepcopy(self.policy)
        run_snapshot = copy.deepcopy(self.run)
        entries_snapshot = copy.deepcopy(self.entries)
        first = ce.aggregate(self.policy, self.run, self.entries)
        reversed_entries = list(reversed(copy.deepcopy(self.entries)))
        second = ce.aggregate(self.policy, self.run, reversed_entries)
        self.assertEqual(first["decision"], "PASS")
        self.assertEqual(first, second)
        self.assertEqual(self.policy, policy_snapshot)
        self.assertEqual(self.run, run_snapshot)
        self.assertEqual(self.entries, entries_snapshot)

    def test_archive_digest_trailing_lf_on_second_entry_is_rejected(self):
        entries = copy.deepcopy(self.entries)
        first = find_entry(entries, "grid-0", "tests")
        second = find_entry(entries, "grid-1", "tests")
        second["archive_digest"] = first["archive_digest"] + "\n"
        result = ce.aggregate(self.policy, self.run, entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(
            any(
                reason["code"] == "entry_field_invalid"
                and reason["field"] == "archive_digest"
                and reason["cell"] == "grid-1"
                and reason["suite"] == "tests"
                for reason in result["reasons"]
            )
        )

    def test_archive_digest_trailing_lf_on_unique_entry_is_rejected(self):
        entries = copy.deepcopy(self.entries)
        entry = find_entry(entries, "grid-5", "evals")
        entry["archive_digest"] = entry["archive_digest"] + "\n"
        result = ce.aggregate(self.policy, self.run, entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(
            any(
                reason["code"] == "entry_field_invalid"
                and reason["field"] == "archive_digest"
                and reason["cell"] == "grid-5"
                and reason["suite"] == "evals"
                for reason in result["reasons"]
            )
        )

    def test_run_and_payload_commit_trailing_lf_is_rejected(self):
        run = copy.deepcopy(self.run)
        run["commit"] = run["commit"] + "\n"
        entries = copy.deepcopy(self.entries)
        for entry in entries:
            payload = load_payload(entry)
            payload["identity"]["commit"] = run["commit"]
            set_payload(entry, payload)
        result = ce.aggregate(self.policy, run, entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(
            any(
                reason["code"] == "run_invalid" and reason["field"] == "commit"
                for reason in result["reasons"]
            )
        )

    def test_member_digest_trailing_lf_is_format_invalid(self):
        entries = copy.deepcopy(self.entries)
        entry = find_entry(entries, "grid-2", "tests")
        entry["member_digest"] = entry["member_digest"] + "\n"
        result = ce.aggregate(self.policy, self.run, entries)
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(
            any(
                reason["code"] == "entry_field_invalid"
                and reason["field"] == "member_digest"
                and reason["cell"] == "grid-2"
                and reason["suite"] == "tests"
                for reason in result["reasons"]
            )
        )

    def test_duplicate_conflicting_entry_both_orders_raw_exit_zero(self):
        duplicate_index = next(
            index
            for index, entry in enumerate(self.entries)
            if entry["cell"] == "grid-4" and entry["suite"] == "evals"
        )
        before = copy.deepcopy(self.entries)
        original = find_entry(before, "grid-4", "evals")
        duplicate = copy.deepcopy(original)
        duplicate["exit_code"] = 1
        duplicate.pop("event_sources")
        before.insert(duplicate_index, duplicate)
        after = copy.deepcopy(self.entries)
        after.append(copy.deepcopy(duplicate))
        before_snapshot = copy.deepcopy(before)
        after_snapshot = copy.deepcopy(after)
        result_before = ce.aggregate(self.policy, self.run, before)
        result_after = ce.aggregate(self.policy, self.run, after)
        for result in (result_before, result_after):
            self.assertEqual(result["decision"], "FAIL")
            found = codes(result)
            self.assertIn("duplicate_entry", found)
            self.assertIn("exit_code_nonzero", found)
            self.assertIn("exit_code_mismatch", found)
            self.assertIn("duplicate_process_instance", found)
            self.assertIn("duplicate_artifact_id", found)
            self.assertIn("duplicate_archive_digest", found)
            self.assertIn("event_source_evidence_missing", kinds(result))
            self.assertNotIn("entry_not_provided", kinds(result))
        self.assertEqual(result_before, result_after)
        self.assertEqual(before, before_snapshot)
        self.assertEqual(after, after_snapshot)

    def test_duplicate_conflicting_entry_both_orders_raw_exit_one(self):
        duplicate_index = next(
            index
            for index, entry in enumerate(self.entries)
            if entry["cell"] == "grid-4" and entry["suite"] == "evals"
        )
        before = copy.deepcopy(self.entries)
        original = find_entry(before, "grid-4", "evals")
        duplicate = copy.deepcopy(original)
        payload = load_payload(duplicate)
        payload["exit"]["exit_code"] = 1
        set_payload(duplicate, payload)
        duplicate["exit_code"] = 1
        duplicate.pop("event_sources")
        before.insert(duplicate_index, duplicate)
        after = copy.deepcopy(self.entries)
        after.append(copy.deepcopy(duplicate))
        before_snapshot = copy.deepcopy(before)
        after_snapshot = copy.deepcopy(after)
        result_before = ce.aggregate(self.policy, self.run, before)
        result_after = ce.aggregate(self.policy, self.run, after)
        for result in (result_before, result_after):
            self.assertEqual(result["decision"], "FAIL")
            found = codes(result)
            self.assertIn("duplicate_entry", found)
            self.assertIn("exit_code_nonzero", found)
            self.assertIn("duplicate_process_instance", found)
            self.assertIn("duplicate_artifact_id", found)
            self.assertIn("duplicate_archive_digest", found)
            self.assertNotIn("exit_code_mismatch", found)
            self.assertIn("event_source_evidence_missing", kinds(result))
            self.assertNotIn("entry_not_provided", kinds(result))
        self.assertEqual(result_before, result_after)
        self.assertEqual(before, before_snapshot)
        self.assertEqual(after, after_snapshot)

    def test_cross_cell_process_instance_conflict_reports_both_coordinates(self):
        entries = copy.deepcopy(self.entries)
        source = find_entry(entries, "grid-1", "tests")
        target = find_entry(entries, "grid-2", "tests")
        shared = source["process_instance"]
        target["process_instance"] = shared
        payload = load_payload(target)
        payload["process_instance"] = shared
        for event in payload["events"]:
            event["process_instance"] = shared
        for binding in target["event_sources"]:
            binding["process_instance"] = shared
        set_payload(target, payload)
        forward_snapshot = copy.deepcopy(entries)
        forward_result = ce.aggregate(self.policy, self.run, entries)
        reverse_entries = list(reversed(copy.deepcopy(entries)))
        reverse_snapshot = copy.deepcopy(reverse_entries)
        reverse_result = ce.aggregate(self.policy, self.run, reverse_entries)
        expected_coords = [("grid-1", "tests"), ("grid-2", "tests")]
        for result in (forward_result, reverse_result):
            self.assertEqual(result["decision"], "FAIL")
            self.assertEqual(result["missing"], [])
            self.assertEqual(len(result["reasons"]), 2)
            self.assertEqual(
                [(reason["cell"], reason["suite"]) for reason in result["reasons"]],
                expected_coords,
            )
            self.assertTrue(
                all(
                    reason["code"] == "duplicate_process_instance"
                    and reason["field"] == "process_instance"
                    for reason in result["reasons"]
                )
            )
        self.assertEqual(forward_result, reverse_result)
        self.assertEqual(entries, forward_snapshot)
        self.assertEqual(reverse_entries, reverse_snapshot)

    def test_cross_cell_artifact_id_conflict_reports_both_coordinates(self):
        entries = copy.deepcopy(self.entries)
        source = find_entry(entries, "grid-1", "tests")
        target = find_entry(entries, "grid-2", "tests")
        shared = source["artifact_id"]
        target["artifact_id"] = shared
        payload = load_payload(target)
        payload["artifact_id"] = shared
        set_payload(target, payload)
        forward_snapshot = copy.deepcopy(entries)
        forward_result = ce.aggregate(self.policy, self.run, entries)
        reverse_entries = list(reversed(copy.deepcopy(entries)))
        reverse_snapshot = copy.deepcopy(reverse_entries)
        reverse_result = ce.aggregate(self.policy, self.run, reverse_entries)
        expected_coords = [("grid-1", "tests"), ("grid-2", "tests")]
        for result in (forward_result, reverse_result):
            self.assertEqual(result["decision"], "FAIL")
            self.assertEqual(result["missing"], [])
            self.assertEqual(len(result["reasons"]), 2)
            self.assertEqual(
                [(reason["cell"], reason["suite"]) for reason in result["reasons"]],
                expected_coords,
            )
            self.assertTrue(
                all(
                    reason["code"] == "duplicate_artifact_id"
                    and reason["field"] == "artifact_id"
                    for reason in result["reasons"]
                )
            )
        self.assertEqual(forward_result, reverse_result)
        self.assertEqual(entries, forward_snapshot)
        self.assertEqual(reverse_entries, reverse_snapshot)

    def test_cross_cell_archive_digest_conflict_reports_both_coordinates(self):
        entries = copy.deepcopy(self.entries)
        source = find_entry(entries, "grid-1", "tests")
        target = find_entry(entries, "grid-2", "tests")
        target["archive_digest"] = source["archive_digest"]
        forward_snapshot = copy.deepcopy(entries)
        forward_result = ce.aggregate(self.policy, self.run, entries)
        reverse_entries = list(reversed(copy.deepcopy(entries)))
        reverse_snapshot = copy.deepcopy(reverse_entries)
        reverse_result = ce.aggregate(self.policy, self.run, reverse_entries)
        expected_coords = [("grid-1", "tests"), ("grid-2", "tests")]
        for result in (forward_result, reverse_result):
            self.assertEqual(result["decision"], "FAIL")
            self.assertEqual(result["missing"], [])
            self.assertEqual(len(result["reasons"]), 2)
            self.assertEqual(
                [(reason["cell"], reason["suite"]) for reason in result["reasons"]],
                expected_coords,
            )
            self.assertTrue(
                all(
                    reason["code"] == "duplicate_archive_digest"
                    and reason["field"] == "archive_digest"
                    for reason in result["reasons"]
                )
            )
        self.assertEqual(forward_result, reverse_result)
        self.assertEqual(entries, forward_snapshot)
        self.assertEqual(reverse_entries, reverse_snapshot)

    def test_three_way_conflict_reports_each_coordinate_once(self):
        field_codes = (
            ("process_instance", "duplicate_process_instance"),
            ("artifact_id", "duplicate_artifact_id"),
            ("archive_digest", "duplicate_archive_digest"),
        )
        expected_coords = [
            ("grid-1", "tests"),
            ("grid-2", "tests"),
            ("grid-3", "tests"),
        ]
        for field, code in field_codes:
            with self.subTest(field=field):
                entries = copy.deepcopy(self.entries)
                source = find_entry(entries, "grid-1", "tests")
                shared = source[field]
                for cell in ("grid-2", "grid-3"):
                    target = find_entry(entries, cell, "tests")
                    target[field] = shared
                    if field == "process_instance":
                        payload = load_payload(target)
                        payload["process_instance"] = shared
                        for event in payload["events"]:
                            event["process_instance"] = shared
                        for binding in target["event_sources"]:
                            binding["process_instance"] = shared
                        set_payload(target, payload)
                    elif field == "artifact_id":
                        payload = load_payload(target)
                        payload["artifact_id"] = shared
                        set_payload(target, payload)
                forward_snapshot = copy.deepcopy(entries)
                forward_result = ce.aggregate(self.policy, self.run, entries)
                reverse_entries = list(reversed(copy.deepcopy(entries)))
                reverse_snapshot = copy.deepcopy(reverse_entries)
                reverse_result = ce.aggregate(self.policy, self.run, reverse_entries)
                for result in (forward_result, reverse_result):
                    self.assertEqual(result["decision"], "FAIL")
                    self.assertEqual(result["missing"], [])
                    self.assertEqual(len(result["reasons"]), 3)
                    coords = [
                        (reason["cell"], reason["suite"])
                        for reason in result["reasons"]
                    ]
                    self.assertEqual(coords, expected_coords)
                    self.assertEqual(coords.count(("grid-1", "tests")), 1)
                    self.assertTrue(
                        all(
                            reason["code"] == code and reason["field"] == field
                            for reason in result["reasons"]
                        )
                    )
                self.assertEqual(forward_result, reverse_result)
                self.assertEqual(entries, forward_snapshot)
                self.assertEqual(reverse_entries, reverse_snapshot)


if __name__ == "__main__":
    unittest.main(verbosity=2)