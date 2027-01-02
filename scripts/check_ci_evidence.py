"""Pure in-memory aggregation of dual-suite CI evidence.

Public entry point: ``aggregate(policy, run, verified_entries)`` returns a
dictionary with exactly ``decision``, ``reasons`` and ``missing``.

The module performs no filesystem access, process execution, network access,
archive extraction, or pipeline integration.  Candidate-supplied payload
bytes are untrusted input: they are decoded strictly as one UTF-8 JSON
document with duplicate-key, constant, float and integer limits enforced.
Only the trusted receipt fields supplied by the caller (policy, run and each
verified entry's receipt metadata) define expected identities and digests.
"""

import hashlib
import json
import re

__all__ = [
    "aggregate",
    "SCHEMA",
    "SUITES",
    "PHASES",
    "TERMINAL_STATE",
    "LIMITS",
]

SCHEMA = "cortex-agent.ci-evidence.v1"
SUITES = ("tests", "evals")
PHASES = ("setup", "call", "teardown")
TERMINAL_STATE = "completed"

LIMITS = {
    "raw_bytes": 4 * 1024 * 1024,
    "json_depth": 16,
    "json_items": 100000,
    "checklist_items": 1000,
    "entries": 64,
    "string_chars": 2048,
    "identifier_chars": 256,
}

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_INT_LIMIT = (1 << 63) - 1

_POLICY_KEYS = frozenset(
    (
        "schema_version",
        "policy_version",
        "repository",
        "workflow",
        "allowed_workflow_versions",
        "allowed_collector_versions",
        "cells",
        "jobs",
        "checklists",
        "source_requirements",
    )
)
_RUN_KEYS = frozenset(
    (
        "repository",
        "workflow",
        "workflow_version",
        "commit",
        "run_id",
        "attempt",
        "policy_version",
        "collector_version",
    )
)
_ENTRY_KEYS = frozenset(
    (
        "cell",
        "suite",
        "job_id",
        "artifact_id",
        "archive_digest",
        "member_name",
        "member_digest",
        "process_instance",
        "exit_code",
        "terminal_state",
        "collector",
        "event_sources",
        "raw_bytes",
    )
)
_PAYLOAD_KEYS = frozenset(
    (
        "schema",
        "identity",
        "cell",
        "suite",
        "job_id",
        "artifact_id",
        "process_instance",
        "collector",
        "collection",
        "events",
        "exit",
    )
)
_IDENTITY_KEYS = _RUN_KEYS
_COLLECTION_KEYS = frozenset(("exit_code", "count", "nodeids"))
_EVENT_KEYS = frozenset(
    (
        "nodeid",
        "phase",
        "outcome",
        "run_id",
        "attempt",
        "process_instance",
        "job_id",
        "collector",
    )
)
_EXIT_KEYS = frozenset(("exit_code", "terminal_state"))
_EVENT_SOURCE_KEYS = frozenset(
    (
        "nodeid",
        "phase",
        "run_id",
        "attempt",
        "process_instance",
        "job_id",
        "collector",
    )
)

_HINTS = {
    "policy_invalid": "Supply the exact trusted policy shape and field types required by the contract.",
    "run_invalid": "Supply the exact trusted run identity shape and field types required by the contract.",
    "run_policy_mismatch": "Make the trusted run identity agree with the trusted policy versions and selectors.",
    "entries_invalid": "Pass verified_entries as a list of trusted receipt dictionaries.",
    "entries_limit_exceeded": "Submit at most the documented number of receipt entries.",
    "entry_invalid": "Submit each receipt as a dictionary with valid cell and suite selectors.",
    "entry_unknown_axis": "Use only cell and suite selectors declared by the trusted policy.",
    "duplicate_entry": "Provide exactly one receipt per cell and suite pair; remove duplicate deliveries.",
    "entry_extra_field": "Remove undeclared receipt fields; self-declared trust markers are not accepted.",
    "entry_field_missing": "Add the required field to the trusted receipt and resubmit the entry.",
    "entry_field_invalid": "Use the exact documented type and format for this trusted receipt field.",
    "raw_bytes_invalid": "Pass the untrusted member content as raw bytes only.",
    "exit_code_nonzero": "Capture and submit only a suite run whose integer exit code is zero.",
    "terminal_state_not_completed": "Capture and submit only a suite run whose terminal state is completed.",
    "entry_job_mismatch": "Bind the receipt to the policy job mapped to this cell.",
    "entry_source_not_allowed": "Use a collector allowed by the policy source_requirements for this suite.",
    "duplicate_process_instance": "Give each of the 18 cell and suite executions its own distinct process instance identity.",
    "duplicate_artifact_id": "Give each of the 18 cell and suite suites its own unique artifact identity.",
    "duplicate_archive_digest": "Give each of the 18 cell and suite artifacts its own unique archive digest.",
    "member_digest_mismatch": "Recompute the member digest over the exact raw member bytes and resubmit matching trusted bytes.",
    "payload_too_large": "Reduce the raw member document below the documented byte limit.",
    "payload_not_utf8": "Encode the member document as strict UTF-8 without BOM or invalid byte sequences.",
    "payload_not_json": "Submit exactly one syntactically valid JSON document as the member content.",
    "payload_trailing_data": "Remove all trailing content after the single JSON document.",
    "payload_duplicate_key": "Remove duplicate object keys at every nesting level, including keys equal after unescaping.",
    "payload_disallowed_number": "Replace floats and non-finite numeric constants with exact integers allowed by the schema.",
    "payload_int_out_of_range": "Use integers within the documented signed 64-bit range only.",
    "payload_depth_exceeded": "Flatten the JSON document to stay within the documented nesting depth limit.",
    "payload_items_limit": "Reduce the number of JSON values to stay within the documented item limit.",
    "payload_schema_invalid": "Use the exact schema identifier required for this evidence version.",
    "payload_field_missing": "Add every required field of the candidate evidence document before resubmission.",
    "payload_field_invalid": "Use the exact documented type and enum values for this candidate field.",
    "payload_extra_field": "Remove undeclared fields; self-declared trust flags in candidate content are rejected.",
    "payload_entry_mismatch": "Bind the candidate document to its receipt identity, artifact and process instance.",
    "payload_run_mismatch": "Capture the candidate document under the exact trusted run identity and retry attempt.",
    "payload_job_mismatch": "Bind the candidate document job id to the trusted job mapping for this cell.",
    "payload_source_not_allowed": "Produce the candidate document with a collector allowed for this suite.",
    "collection_exit_nonzero": "Collect the suite checklist successfully with integer exit code zero.",
    "collection_count_mismatch": "Make the raw collection count equal the raw nodeid list length and the trusted checklist size.",
    "collection_duplicate_node": "Remove duplicate collected nodeids; a duplicate report is not accepted.",
    "collection_missing_node": "Collect and report every trusted checklist nodeid for this cell and suite.",
    "collection_unexpected_node": "Remove nodeids that are not in the trusted checklist for this cell and suite.",
    "events_count_mismatch": "Report exactly one setup, call and teardown event for every checklist node.",
    "events_limit_exceeded": "Reduce the number of event rows to stay within the documented limit.",
    "event_field_missing": "Add every required field to each phase event before resubmission.",
    "event_field_invalid": "Use the exact documented type and enum value for this event field.",
    "event_field_extra": "Remove undeclared fields from each phase event.",
    "event_unexpected_node": "Emit phase events only for nodeids in the trusted checklist for this cell and suite.",
    "event_phase_invalid": "Use only setup, call and teardown as event phase values.",
    "event_skipped": "Rerun the node so that it actually passes instead of being skipped.",
    "event_xfail": "Rerun the node as a normal passing test without xfail or xpass markings.",
    "event_failed": "Fix the failing node or its setup or teardown and recapture all three phases as passed.",
    "event_outcome_invalid": "Record only passed outcomes for all three phases of every node.",
    "event_duplicate": "Remove duplicate phase deliveries or retry executions; each node phase must appear once.",
    "event_missing_phase": "Capture the missing setup, call or teardown event for this node.",
    "event_phase_order_invalid": "Record each node's events in setup, call, teardown order.",
    "event_run_mismatch": "Bind every event to the trusted repository, workflow, commit, run and attempt identity.",
    "event_process_mismatch": "Bind every event to the single process instance assigned to this cell and suite receipt.",
    "event_job_mismatch": "Bind every event job id to the trusted job mapping for this cell.",
    "event_collector_mismatch": "Bind every event collector to the allowed source and receipt collector for this suite.",
    "exit_code_mismatch": "Make the candidate exit code equal the trusted receipt exit code.",
    "terminal_state_mismatch": "Make the candidate terminal state equal the trusted receipt terminal state.",
    "event_source_invalid": "Supply each trusted per-event source binding with the exact documented fields and types.",
    "event_source_duplicate": "Provide exactly one trusted source binding for each node and phase event.",
    "event_source_unexpected": "Remove trusted event source bindings that do not match a checklist node and valid phase.",
    "event_source_run_mismatch": "Bind each trusted event source to the trusted run identity and attempt.",
    "event_source_process_mismatch": "Bind each trusted event source to the receipt process instance.",
    "event_source_job_mismatch": "Bind each trusted event source job id to the policy job for this cell.",
    "event_source_collector_mismatch": "Bind each trusted event source collector to the allowed source and receipt collector.",
    "aggregation_input_error": "Supply plain dictionaries, lists and byte values matching the documented input contract.",
}

_MISS_HINTS = {
    "entry_not_provided": "Provide the missing verified receipt for this cell and suite pair.",
    "entry_field_missing": "Add the missing required receipt field and resubmit the entry.",
    "payload_field_missing": "Add the missing required candidate field and resubmit the member bytes.",
    "event_source_evidence_missing": "Provide independent trusted per-event source evidence from the external verifier.",
    "event_source_binding_missing": "Provide the trusted per-event source binding for this node and phase.",
    "collection_node_missing": "Collect the missing checklist nodeid and report it in the collection list.",
    "completion_phase_missing": "Capture and report the missing phase event for this checklist node.",
}


class _PayloadProblem(Exception):
    def __init__(self, code):
        Exception.__init__(self, code)
        self.code = code


class _Diag(object):
    def __init__(self):
        self._reasons = {}
        self._missing = {}

    def fail(self, code, cell=None, suite=None, node=None, phase=None, field=None):
        hint = _HINTS.get(code, "Correct the reported evidence problem before resubmitting.")
        key = (code, cell, suite, node, phase, field, hint)
        self._reasons[key] = None

    def miss(self, kind, cell=None, suite=None, node=None, phase=None, field=None):
        hint = _MISS_HINTS.get(kind, "Provide the missing evidence item and rerun the offline aggregator.")
        key = (kind, cell, suite, node, phase, field, hint)
        self._missing[key] = None

    @staticmethod
    def _sort_key(item):
        return (
            item[1] or "",
            item[2] or "",
            item[3] or "",
            item[4] or "",
            item[5] or "",
            item[0],
        )

    def result(self):
        reasons = [
            {
                "code": key[0],
                "cell": key[1],
                "suite": key[2],
                "node": key[3],
                "phase": key[4],
                "field": key[5],
                "hint": key[6],
            }
            for key in sorted(self._reasons, key=self._sort_key)
        ]
        missing = [
            {
                "kind": key[0],
                "cell": key[1],
                "suite": key[2],
                "node": key[3],
                "phase": key[4],
                "field": key[5],
                "hint": key[6],
            }
            for key in sorted(self._missing, key=self._sort_key)
        ]
        if reasons:
            decision = "FAIL"
        elif missing:
            decision = "HOLD"
        else:
            decision = "PASS"
        return {"decision": decision, "reasons": reasons, "missing": missing}


def _is_text(value, max_len):
    return (
        type(value) is str
        and 0 < len(value) <= max_len
        and value.strip() != ""
    )


def _is_unique_text_list(value, max_items, max_len):
    if not isinstance(value, list) or len(value) == 0 or len(value) > max_items:
        return False
    seen = set()
    for item in value:
        if not _is_text(item, max_len):
            return False
        if item in seen:
            return False
        seen.add(item)
    return True


def _validate_policy(policy, diag):
    if not isinstance(policy, dict):
        diag.fail("policy_invalid")
        return False
    if set(policy.keys()) != _POLICY_KEYS:
        diag.fail("policy_invalid")
        return False

    ok = True
    if type(policy["schema_version"]) is not int or policy["schema_version"] != 1:
        diag.fail("policy_invalid", field="schema_version")
        ok = False
    for field in ("policy_version", "repository", "workflow"):
        if not _is_text(policy[field], LIMITS["identifier_chars"]):
            diag.fail("policy_invalid", field=field)
            ok = False
    if not _is_unique_text_list(
        policy["allowed_workflow_versions"], LIMITS["checklist_items"], LIMITS["identifier_chars"]
    ):
        diag.fail("policy_invalid", field="allowed_workflow_versions")
        ok = False
    if not _is_unique_text_list(
        policy["allowed_collector_versions"], LIMITS["checklist_items"], LIMITS["identifier_chars"]
    ):
        diag.fail("policy_invalid", field="allowed_collector_versions")
        ok = False

    cells = policy["cells"]
    cells_ok = _is_unique_text_list(cells, 9, LIMITS["identifier_chars"])
    if not cells_ok or len(cells) != 9:
        diag.fail("policy_invalid", field="cells")
        ok = False
        cells_ok = False
        cells = []

    jobs = policy["jobs"]
    if not isinstance(jobs, dict):
        diag.fail("policy_invalid", field="jobs")
        ok = False
    elif cells_ok:
        if set(jobs.keys()) != set(cells):
            diag.fail("policy_invalid", field="jobs")
            ok = False
        else:
            seen_jobs = set()
            for cell in cells:
                job = jobs[cell]
                if not _is_text(job, LIMITS["identifier_chars"]) or job in seen_jobs:
                    diag.fail("policy_invalid", field="jobs")
                    ok = False
                    break
                seen_jobs.add(job)

    checklists = policy["checklists"]
    if not isinstance(checklists, dict):
        diag.fail("policy_invalid", field="checklists")
        ok = False
    elif cells_ok:
        if set(checklists.keys()) != set(cells):
            diag.fail("policy_invalid", field="checklists")
            ok = False
        else:
            for cell in cells:
                suites = checklists[cell]
                if not isinstance(suites, dict) or set(suites.keys()) != set(SUITES):
                    diag.fail("policy_invalid", field="checklists")
                    ok = False
                    break
                for suite in SUITES:
                    if not _is_unique_text_list(
                        suites[suite], LIMITS["checklist_items"], LIMITS["string_chars"]
                    ):
                        diag.fail("policy_invalid", field="checklists")
                        ok = False
                        break
                if not ok:
                    break

    sources = policy["source_requirements"]
    if not isinstance(sources, dict) or set(sources.keys()) != set(SUITES):
        diag.fail("policy_invalid", field="source_requirements")
        ok = False
    else:
        for suite in SUITES:
            if not _is_unique_text_list(
                sources[suite], LIMITS["checklist_items"], LIMITS["identifier_chars"]
            ):
                diag.fail("policy_invalid", field="source_requirements")
                ok = False
                break
    return ok


def _validate_run(run, policy, diag):
    if not isinstance(run, dict) or set(run.keys()) != _RUN_KEYS:
        diag.fail("run_invalid")
        return False
    ok = True
    for field in ("repository", "workflow", "workflow_version", "policy_version", "collector_version"):
        if not _is_text(run[field], LIMITS["identifier_chars"]):
            diag.fail("run_invalid", field=field)
            ok = False
    commit = run["commit"]
    if type(commit) is not str or _COMMIT_RE.fullmatch(commit) is None:
        diag.fail("run_invalid", field="commit")
        ok = False
    for field in ("run_id", "attempt"):
        value = run[field]
        if type(value) is not int or value <= 0 or value > _INT_LIMIT:
            diag.fail("run_invalid", field=field)
            ok = False
    if not ok:
        return False

    if run["repository"] != policy["repository"]:
        diag.fail("run_policy_mismatch", field="repository")
    if run["workflow"] != policy["workflow"]:
        diag.fail("run_policy_mismatch", field="workflow")
    if run["workflow_version"] not in policy["allowed_workflow_versions"]:
        diag.fail("run_policy_mismatch", field="workflow_version")
    if run["policy_version"] != policy["policy_version"]:
        diag.fail("run_policy_mismatch", field="policy_version")
    if run["collector_version"] not in policy["allowed_collector_versions"]:
        diag.fail("run_policy_mismatch", field="collector_version")
    return True


def _parse_payload_bytes(raw):
    if len(raw) > LIMITS["raw_bytes"]:
        return None, "payload_too_large"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "payload_not_utf8"

    def pairs_hook(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise _PayloadProblem("payload_duplicate_key")
            out[key] = value
        return out

    def reject_number(_text):
        raise _PayloadProblem("payload_disallowed_number")

    def bounded_int(text_value):
        body = text_value[1:] if text_value.startswith("-") else text_value
        if len(body) > 19:
            raise _PayloadProblem("payload_int_out_of_range")
        value = int(text_value)
        if value < -_INT_LIMIT or value > _INT_LIMIT:
            raise _PayloadProblem("payload_int_out_of_range")
        return value

    try:
        obj = json.loads(
            text,
            object_pairs_hook=pairs_hook,
            parse_constant=reject_number,
            parse_float=reject_number,
            parse_int=bounded_int,
        )
    except _PayloadProblem as exc:
        return None, exc.code
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data":
            return None, "payload_trailing_data"
        return None, "payload_not_json"
    except RecursionError:
        return None, "payload_depth_exceeded"
    except ValueError:
        return None, "payload_not_json"

    stack = [(obj, 1)]
    items = 0
    while stack:
        current, depth = stack.pop()
        if depth > LIMITS["json_depth"]:
            return None, "payload_depth_exceeded"
        items += 1
        if items > LIMITS["json_items"]:
            return None, "payload_items_limit"
        if isinstance(current, dict):
            for value in current.values():
                stack.append((value, depth + 1))
        elif isinstance(current, list):
            for value in current:
                stack.append((value, depth + 1))
    return obj, None


def _check_object_keys(obj, allowed, path, missing_code, extra_code, diag, cell, suite):
    missing = []
    for key in sorted(allowed):
        if key not in obj:
            missing.append(key)
            field = key if path == "$" else path + "." + key
            diag.fail(missing_code, cell=cell, suite=suite, field=field)
            diag.miss("payload_field_missing", cell=cell, suite=suite, field=field)
    for key in obj:
        if key not in allowed:
            diag.fail(extra_code, cell=cell, suite=suite, field=path)
            break
    return missing


def _check_payload(payload, cell, suite, policy, run, safe_entry, diag):
    if not isinstance(payload, dict):
        diag.fail("payload_field_invalid", cell=cell, suite=suite, field="$")
        return

    _check_object_keys(
        payload, _PAYLOAD_KEYS, "$", "payload_field_missing", "payload_extra_field", diag, cell, suite
    )

    if "schema" in payload:
        value = payload["schema"]
        if type(value) is not str or value != SCHEMA:
            diag.fail("payload_schema_invalid", cell=cell, suite=suite, field="schema")

    for field, expected in (("cell", cell), ("suite", suite)):
        if field in payload:
            value = payload[field]
            if type(value) is not str:
                diag.fail("payload_field_invalid", cell=cell, suite=suite, field=field)
            elif value != expected:
                diag.fail("payload_entry_mismatch", cell=cell, suite=suite, field=field)

    if "identity" in payload:
        identity = payload["identity"]
        if not isinstance(identity, dict):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="identity")
        else:
            _check_object_keys(
                identity,
                _IDENTITY_KEYS,
                "identity",
                "payload_field_missing",
                "payload_extra_field",
                diag,
                cell,
                suite,
            )
            for field in sorted(_IDENTITY_KEYS):
                if field not in identity:
                    continue
                value = identity[field]
                if field in ("run_id", "attempt"):
                    if type(value) is not int:
                        diag.fail(
                            "payload_field_invalid",
                            cell=cell,
                            suite=suite,
                            field="identity." + field,
                        )
                    elif value != run[field]:
                        diag.fail(
                            "payload_run_mismatch",
                            cell=cell,
                            suite=suite,
                            field="identity." + field,
                        )
                else:
                    if type(value) is not str:
                        diag.fail(
                            "payload_field_invalid",
                            cell=cell,
                            suite=suite,
                            field="identity." + field,
                        )
                    elif value != run[field]:
                        diag.fail(
                            "payload_run_mismatch",
                            cell=cell,
                            suite=suite,
                            field="identity." + field,
                        )

    if "job_id" in payload:
        value = payload["job_id"]
        if not _is_text(value, LIMITS["identifier_chars"]):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="job_id")
        else:
            expected_job = policy["jobs"][cell]
            receipt_job = safe_entry.get("job_id")
            if value != expected_job or (receipt_job is not None and value != receipt_job):
                diag.fail("payload_job_mismatch", cell=cell, suite=suite, field="job_id")

    if "artifact_id" in payload:
        value = payload["artifact_id"]
        if not _is_text(value, LIMITS["identifier_chars"]):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="artifact_id")
        elif "artifact_id" in safe_entry and value != safe_entry["artifact_id"]:
            diag.fail("payload_entry_mismatch", cell=cell, suite=suite, field="artifact_id")

    if "process_instance" in payload:
        value = payload["process_instance"]
        if not _is_text(value, LIMITS["identifier_chars"]):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="process_instance")
        elif "process_instance" in safe_entry and value != safe_entry["process_instance"]:
            diag.fail("payload_entry_mismatch", cell=cell, suite=suite, field="process_instance")

    if "collector" in payload:
        value = payload["collector"]
        if not _is_text(value, LIMITS["identifier_chars"]):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="collector")
        else:
            if value not in policy["source_requirements"][suite]:
                diag.fail("payload_source_not_allowed", cell=cell, suite=suite, field="collector")
            if "collector" in safe_entry and value != safe_entry["collector"]:
                diag.fail("payload_entry_mismatch", cell=cell, suite=suite, field="collector")

    expected_nodes = policy["checklists"][cell][suite]
    expected_set = set(expected_nodes)

    if "collection" in payload:
        collection = payload["collection"]
        if not isinstance(collection, dict):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="collection")
        else:
            _check_object_keys(
                collection,
                _COLLECTION_KEYS,
                "collection",
                "payload_field_missing",
                "payload_extra_field",
                diag,
                cell,
                suite,
            )
            count_value = None
            if "exit_code" in collection:
                value = collection["exit_code"]
                if type(value) is not int:
                    diag.fail(
                        "payload_field_invalid", cell=cell, suite=suite, field="collection.exit_code"
                    )
                elif value != 0:
                    diag.fail(
                        "collection_exit_nonzero", cell=cell, suite=suite, field="collection.exit_code"
                    )
            if "count" in collection:
                value = collection["count"]
                if type(value) is not int:
                    diag.fail(
                        "payload_field_invalid", cell=cell, suite=suite, field="collection.count"
                    )
                else:
                    count_value = value
                    if count_value != len(expected_nodes):
                        diag.fail(
                            "collection_count_mismatch",
                            cell=cell,
                            suite=suite,
                            field="collection.count",
                        )
            if "nodeids" in collection:
                nodeids = collection["nodeids"]
                if not isinstance(nodeids, list):
                    diag.fail(
                        "payload_field_invalid", cell=cell, suite=suite, field="collection.nodeids"
                    )
                elif len(nodeids) > 2 * LIMITS["checklist_items"]:
                    diag.fail(
                        "payload_items_limit", cell=cell, suite=suite, field="collection.nodeids"
                    )
                else:
                    all_text = True
                    for item in nodeids:
                        if not _is_text(item, LIMITS["string_chars"]):
                            all_text = False
                            diag.fail(
                                "payload_field_invalid",
                                cell=cell,
                                suite=suite,
                                field="collection.nodeids",
                            )
                            break
                    if all_text:
                        if count_value is not None and count_value != len(nodeids):
                            diag.fail(
                                "collection_count_mismatch",
                                cell=cell,
                                suite=suite,
                                field="collection.count",
                            )
                        counts = {}
                        for item in nodeids:
                            counts[item] = counts.get(item, 0) + 1
                        for item, amount in counts.items():
                            if amount > 1:
                                diag.fail(
                                    "collection_duplicate_node",
                                    cell=cell,
                                    suite=suite,
                                    node=item if item in expected_set else None,
                                    field="collection.nodeids",
                                )
                        for node in expected_nodes:
                            if node not in counts:
                                diag.fail(
                                    "collection_missing_node", cell=cell, suite=suite, node=node
                                )
                                diag.miss(
                                    "collection_node_missing", cell=cell, suite=suite, node=node
                                )
                        for item in counts:
                            if item not in expected_set:
                                diag.fail(
                                    "collection_unexpected_node",
                                    cell=cell,
                                    suite=suite,
                                    field="collection.nodeids",
                                )

    if "exit" in payload:
        exit_obj = payload["exit"]
        if not isinstance(exit_obj, dict):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="exit")
        else:
            _check_object_keys(
                exit_obj, _EXIT_KEYS, "exit", "payload_field_missing", "payload_extra_field", diag, cell, suite
            )
            if "exit_code" in exit_obj:
                value = exit_obj["exit_code"]
                if type(value) is not int:
                    diag.fail(
                        "payload_field_invalid", cell=cell, suite=suite, field="exit.exit_code"
                    )
                else:
                    if value != 0:
                        diag.fail(
                            "exit_code_nonzero", cell=cell, suite=suite, field="exit.exit_code"
                        )
                    if "exit_code" in safe_entry and value != safe_entry["exit_code"]:
                        diag.fail(
                            "exit_code_mismatch", cell=cell, suite=suite, field="exit.exit_code"
                        )
            if "terminal_state" in exit_obj:
                value = exit_obj["terminal_state"]
                if not _is_text(value, LIMITS["identifier_chars"]):
                    diag.fail(
                        "payload_field_invalid",
                        cell=cell,
                        suite=suite,
                        field="exit.terminal_state",
                    )
                else:
                    if value != TERMINAL_STATE:
                        diag.fail(
                            "terminal_state_not_completed",
                            cell=cell,
                            suite=suite,
                            field="exit.terminal_state",
                        )
                    if "terminal_state" in safe_entry and value != safe_entry["terminal_state"]:
                        diag.fail(
                            "terminal_state_mismatch",
                            cell=cell,
                            suite=suite,
                            field="exit.terminal_state",
                        )

    if "events" in payload:
        events = payload["events"]
        if not isinstance(events, list):
            diag.fail("payload_field_invalid", cell=cell, suite=suite, field="events")
        elif len(events) > 3 * LIMITS["checklist_items"]:
            diag.fail("events_limit_exceeded", cell=cell, suite=suite, field="events")
        else:
            if len(events) != 3 * len(expected_nodes):
                diag.fail("events_count_mismatch", cell=cell, suite=suite, field="events")
            seen_pairs = set()
            node_phases = {}
            for event in events:
                if not isinstance(event, dict):
                    diag.fail("event_field_invalid", cell=cell, suite=suite, field="events[]")
                    continue
                raw_node = event.get("nodeid")
                raw_phase = event.get("phase")
                node_diag = (
                    raw_node
                    if type(raw_node) is str and raw_node in expected_set
                    else None
                )
                phase_diag = (
                    raw_phase
                    if type(raw_phase) is str and raw_phase in PHASES
                    else None
                )

                for key in sorted(_EVENT_KEYS):
                    if key not in event:
                        diag.fail(
                            "event_field_missing",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[]." + key,
                        )
                        diag.miss(
                            "payload_field_missing",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[]." + key,
                        )
                for key in event:
                    if key not in _EVENT_KEYS:
                        diag.fail(
                            "event_field_extra",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[]",
                        )
                        break

                if "nodeid" in event:
                    value = event["nodeid"]
                    if not _is_text(value, LIMITS["string_chars"]):
                        diag.fail(
                            "event_field_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].nodeid",
                        )
                    elif value not in expected_set:
                        diag.fail(
                            "event_unexpected_node",
                            cell=cell,
                            suite=suite,
                            phase=phase_diag,
                            field="events[].nodeid",
                        )

                if "phase" in event:
                    value = event["phase"]
                    if type(value) is not str or value not in PHASES:
                        diag.fail(
                            "event_phase_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            field="events[].phase",
                        )

                if "outcome" in event:
                    value = event["outcome"]
                    if type(value) is not str:
                        diag.fail(
                            "event_field_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].outcome",
                        )
                    elif value != "passed":
                        if value == "skipped":
                            code = "event_skipped"
                        elif value in ("xfail", "xfailed", "xpass", "xpassed"):
                            code = "event_xfail"
                        elif value in ("failed", "error"):
                            code = "event_failed"
                        else:
                            code = "event_outcome_invalid"
                        diag.fail(
                            code,
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].outcome",
                        )

                for field in ("run_id", "attempt"):
                    if field not in event:
                        continue
                    value = event[field]
                    if type(value) is not int:
                        diag.fail(
                            "event_field_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[]." + field,
                        )
                    elif value != run[field]:
                        diag.fail(
                            "event_run_mismatch",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[]." + field,
                        )

                if "process_instance" in event:
                    value = event["process_instance"]
                    if not _is_text(value, LIMITS["identifier_chars"]):
                        diag.fail(
                            "event_field_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].process_instance",
                        )
                    elif (
                        "process_instance" in safe_entry
                        and value != safe_entry["process_instance"]
                    ):
                        diag.fail(
                            "event_process_mismatch",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].process_instance",
                        )

                if "job_id" in event:
                    value = event["job_id"]
                    if not _is_text(value, LIMITS["identifier_chars"]):
                        diag.fail(
                            "event_field_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].job_id",
                        )
                    elif value != policy["jobs"][cell] or (
                        "job_id" in safe_entry and value != safe_entry["job_id"]
                    ):
                        diag.fail(
                            "event_job_mismatch",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].job_id",
                        )

                if "collector" in event:
                    value = event["collector"]
                    if not _is_text(value, LIMITS["identifier_chars"]):
                        diag.fail(
                            "event_field_invalid",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].collector",
                        )
                    elif (
                        value not in policy["source_requirements"][suite]
                        or ("collector" in safe_entry and value != safe_entry["collector"])
                    ):
                        diag.fail(
                            "event_collector_mismatch",
                            cell=cell,
                            suite=suite,
                            node=node_diag,
                            phase=phase_diag,
                            field="events[].collector",
                        )

                if (
                    type(raw_node) is str
                    and raw_node in expected_set
                    and type(raw_phase) is str
                    and raw_phase in PHASES
                ):
                    key = (raw_node, raw_phase)
                    if key in seen_pairs:
                        diag.fail(
                            "event_duplicate",
                            cell=cell,
                            suite=suite,
                            node=raw_node,
                            phase=raw_phase,
                            field="events[]",
                        )
                    else:
                        seen_pairs.add(key)
                        node_phases.setdefault(raw_node, []).append(raw_phase)

            for node in expected_nodes:
                phases = node_phases.get(node, [])
                for phase in PHASES:
                    if phase not in phases:
                        diag.fail(
                            "event_missing_phase", cell=cell, suite=suite, node=node, phase=phase
                        )
                        diag.miss(
                            "completion_phase_missing",
                            cell=cell,
                            suite=suite,
                            node=node,
                            phase=phase,
                        )
                last_index = -1
                order_bad = False
                for phase in phases:
                    index = PHASES.index(phase)
                    if index <= last_index:
                        order_bad = True
                        break
                    last_index = index
                if order_bad:
                    diag.fail("event_phase_order_invalid", cell=cell, suite=suite, node=node)


def _check_event_sources(entry, safe_entry, cell, suite, policy, run, diag):
    if "event_sources" not in entry:
        return
    event_sources = entry["event_sources"]
    if not isinstance(event_sources, list) or len(event_sources) == 0:
        return
    if len(event_sources) > 3 * LIMITS["checklist_items"]:
        return

    expected_nodes = policy["checklists"][cell][suite]
    expected_set = set(expected_nodes)
    bindings = {}

    for item in event_sources:
        if not isinstance(item, dict):
            diag.fail("event_source_invalid", cell=cell, suite=suite, field="event_sources[]")
            continue
        raw_node = item.get("nodeid")
        raw_phase = item.get("phase")
        node_diag = raw_node if type(raw_node) is str and raw_node in expected_set else None
        phase_diag = raw_phase if type(raw_phase) is str and raw_phase in PHASES else None

        if set(item.keys()) != _EVENT_SOURCE_KEYS:
            diag.fail(
                "event_source_invalid",
                cell=cell,
                suite=suite,
                node=node_diag,
                phase=phase_diag,
                field="event_sources[]",
            )
            continue

        valid = True
        if not _is_text(raw_node, LIMITS["string_chars"]):
            valid = False
        if type(raw_phase) is not str or raw_phase not in PHASES:
            valid = False
        if type(item.get("run_id")) is not int or type(item.get("attempt")) is not int:
            valid = False
        for text_field in ("process_instance", "job_id", "collector"):
            if not _is_text(item.get(text_field), LIMITS["identifier_chars"]):
                valid = False
        if not valid:
            diag.fail(
                "event_source_invalid",
                cell=cell,
                suite=suite,
                node=node_diag,
                phase=phase_diag,
                field="event_sources[]",
            )
            continue
        if raw_node not in expected_set:
            diag.fail(
                "event_source_unexpected",
                cell=cell,
                suite=suite,
                phase=raw_phase,
                field="event_sources[].nodeid",
            )
            continue
        key = (raw_node, raw_phase)
        if key in bindings:
            diag.fail(
                "event_source_duplicate",
                cell=cell,
                suite=suite,
                node=raw_node,
                phase=raw_phase,
                field="event_sources[]",
            )
            continue
        bindings[key] = item

    for node in expected_nodes:
        for phase in PHASES:
            binding = bindings.get((node, phase))
            if binding is None:
                diag.miss(
                    "event_source_binding_missing", cell=cell, suite=suite, node=node, phase=phase
                )
                continue
            if binding["run_id"] != run["run_id"] or binding["attempt"] != run["attempt"]:
                field = (
                    "event_sources[].run_id"
                    if binding["run_id"] != run["run_id"]
                    else "event_sources[].attempt"
                )
                diag.fail(
                    "event_source_run_mismatch",
                    cell=cell,
                    suite=suite,
                    node=node,
                    phase=phase,
                    field=field,
                )
            if (
                "process_instance" in safe_entry
                and binding["process_instance"] != safe_entry["process_instance"]
            ):
                diag.fail(
                    "event_source_process_mismatch",
                    cell=cell,
                    suite=suite,
                    node=node,
                    phase=phase,
                    field="event_sources[].process_instance",
                )
            if binding["job_id"] != policy["jobs"][cell] or (
                "job_id" in safe_entry and binding["job_id"] != safe_entry["job_id"]
            ):
                diag.fail(
                    "event_source_job_mismatch",
                    cell=cell,
                    suite=suite,
                    node=node,
                    phase=phase,
                    field="event_sources[].job_id",
                )
            if binding["collector"] not in policy["source_requirements"][suite] or (
                "collector" in safe_entry and binding["collector"] != safe_entry["collector"]
            ):
                diag.fail(
                    "event_source_collector_mismatch",
                    cell=cell,
                    suite=suite,
                    node=node,
                    phase=phase,
                    field="event_sources[].collector",
                )


def _process_entry(
    entry, cell, suite, policy, run, diag, seen_process, seen_artifact, seen_archive
):
    for key in entry:
        if key not in _ENTRY_KEYS:
            diag.fail("entry_extra_field", cell=cell, suite=suite)
            break

    for field in sorted(_ENTRY_KEYS):
        if field not in entry:
            if field == "event_sources":
                diag.miss("event_source_evidence_missing", cell=cell, suite=suite)
            else:
                diag.fail("entry_field_missing", cell=cell, suite=suite, field=field)
                diag.miss("entry_field_missing", cell=cell, suite=suite, field=field)

    safe = {}

    for field in ("job_id", "artifact_id", "process_instance"):
        if field in entry:
            value = entry[field]
            if _is_text(value, LIMITS["identifier_chars"]):
                safe[field] = value
            else:
                diag.fail("entry_field_invalid", cell=cell, suite=suite, field=field)

    if "member_name" in entry:
        if _is_text(entry["member_name"], LIMITS["string_chars"]):
            safe["member_name"] = entry["member_name"]
        else:
            diag.fail("entry_field_invalid", cell=cell, suite=suite, field="member_name")

    if "collector" in entry:
        if _is_text(entry["collector"], LIMITS["identifier_chars"]):
            safe["collector"] = entry["collector"]
        else:
            diag.fail("entry_field_invalid", cell=cell, suite=suite, field="collector")

    for field in ("archive_digest", "member_digest"):
        if field in entry:
            value = entry[field]
            if type(value) is str and _DIGEST_RE.fullmatch(value) is not None:
                safe[field] = value
            else:
                diag.fail("entry_field_invalid", cell=cell, suite=suite, field=field)

    if "exit_code" in entry:
        value = entry["exit_code"]
        if type(value) is int:
            safe["exit_code"] = value
            if value != 0:
                diag.fail("exit_code_nonzero", cell=cell, suite=suite, field="exit_code")
        else:
            diag.fail("entry_field_invalid", cell=cell, suite=suite, field="exit_code")

    if "terminal_state" in entry:
        value = entry["terminal_state"]
        if _is_text(value, LIMITS["identifier_chars"]):
            safe["terminal_state"] = value
            if value != TERMINAL_STATE:
                diag.fail(
                    "terminal_state_not_completed", cell=cell, suite=suite, field="terminal_state"
                )
        else:
            diag.fail("entry_field_invalid", cell=cell, suite=suite, field="terminal_state")

    if "raw_bytes" in entry:
        value = entry["raw_bytes"]
        if type(value) is bytes:
            safe["raw_bytes"] = value
        else:
            diag.fail("raw_bytes_invalid", cell=cell, suite=suite, field="raw_bytes")

    if "event_sources" in entry:
        event_sources = entry["event_sources"]
        if not isinstance(event_sources, list):
            diag.fail("event_source_invalid", cell=cell, suite=suite, field="event_sources")
        elif len(event_sources) == 0:
            diag.miss("event_source_evidence_missing", cell=cell, suite=suite)
        elif len(event_sources) > 3 * LIMITS["checklist_items"]:
            diag.fail("events_limit_exceeded", cell=cell, suite=suite, field="event_sources")
        else:
            safe["event_sources"] = event_sources

    if "job_id" in safe and safe["job_id"] != policy["jobs"][cell]:
        diag.fail("entry_job_mismatch", cell=cell, suite=suite, field="job_id")
    if "collector" in safe and safe["collector"] not in policy["source_requirements"][suite]:
        diag.fail("entry_source_not_allowed", cell=cell, suite=suite, field="collector")

    if "process_instance" in safe:
        coords = seen_process.setdefault(safe["process_instance"], [])
        if coords:
            for prior_cell, prior_suite in coords:
                diag.fail(
                    "duplicate_process_instance",
                    cell=prior_cell,
                    suite=prior_suite,
                    field="process_instance",
                )
            diag.fail("duplicate_process_instance", cell=cell, suite=suite, field="process_instance")
        coords.append((cell, suite))
    if "artifact_id" in safe:
        coords = seen_artifact.setdefault(safe["artifact_id"], [])
        if coords:
            for prior_cell, prior_suite in coords:
                diag.fail(
                    "duplicate_artifact_id",
                    cell=prior_cell,
                    suite=prior_suite,
                    field="artifact_id",
                )
            diag.fail("duplicate_artifact_id", cell=cell, suite=suite, field="artifact_id")
        coords.append((cell, suite))
    if "archive_digest" in safe:
        coords = seen_archive.setdefault(safe["archive_digest"], [])
        if coords:
            for prior_cell, prior_suite in coords:
                diag.fail(
                    "duplicate_archive_digest",
                    cell=prior_cell,
                    suite=prior_suite,
                    field="archive_digest",
                )
            diag.fail("duplicate_archive_digest", cell=cell, suite=suite, field="archive_digest")
        coords.append((cell, suite))

    raw = safe.get("raw_bytes")
    if raw is not None and len(raw) > LIMITS["raw_bytes"]:
        diag.fail("payload_too_large", cell=cell, suite=suite, field="raw_bytes")
        raw = None
    if raw is not None and "member_digest" in safe:
        actual = "sha256:" + hashlib.sha256(raw).hexdigest()
        if actual != safe["member_digest"]:
            diag.fail("member_digest_mismatch", cell=cell, suite=suite, field="member_digest")

    if raw is not None:
        payload_obj, problem = _parse_payload_bytes(raw)
        if problem is not None:
            diag.fail(problem, cell=cell, suite=suite)
        else:
            _check_payload(payload_obj, cell, suite, policy, run, safe, diag)

    _check_event_sources(entry, safe, cell, suite, policy, run, diag)


def aggregate(policy, run, verified_entries):
    """Aggregate trusted policy, run identity and verified receipts in memory.

    Returns ``{"decision": "PASS"|"FAIL"|"HOLD", "reasons": [...], "missing":
    [...]}``.  FAIL has priority over HOLD; PASS requires complete, unique
    evidence for every policy cell and both suites with all checks passing.
    """
    diag = _Diag()
    try:
        if not _validate_policy(policy, diag):
            return diag.result()
        if not _validate_run(run, policy, diag):
            return diag.result()
        if not isinstance(verified_entries, list):
            diag.fail("entries_invalid")
            return diag.result()
        if len(verified_entries) > LIMITS["entries"]:
            diag.fail("entries_limit_exceeded")
            return diag.result()

        cells = policy["cells"]
        seen_pairs = set()
        seen_process = {}
        seen_artifact = {}
        seen_archive = {}

        for entry in verified_entries:
            if not isinstance(entry, dict):
                diag.fail("entry_invalid")
                continue
            cell = entry.get("cell")
            suite = entry.get("suite")
            if not _is_text(cell, LIMITS["identifier_chars"]) or not _is_text(
                suite, LIMITS["identifier_chars"]
            ):
                diag.fail("entry_invalid")
                continue
            if cell not in cells or suite not in SUITES:
                diag.fail("entry_unknown_axis")
                continue
            pair = (cell, suite)
            if pair in seen_pairs:
                diag.fail("duplicate_entry", cell=cell, suite=suite)
            else:
                seen_pairs.add(pair)
            _process_entry(
                entry,
                cell,
                suite,
                policy,
                run,
                diag,
                seen_process,
                seen_artifact,
                seen_archive,
            )

        for cell in cells:
            for suite in SUITES:
                if (cell, suite) not in seen_pairs:
                    diag.miss("entry_not_provided", cell=cell, suite=suite)
        return diag.result()
    except Exception:
        diag.fail("aggregation_input_error")
        return diag.result()