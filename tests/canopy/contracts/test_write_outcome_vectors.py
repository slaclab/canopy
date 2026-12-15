"""The write-outcome vectors: ``canopy/contracts/write_outcome_vectors.json``.

The file is the table a client maps an answer to a PV write (or the lack of
one) from: one row per outcome, with its status, code and toast text, plus the
cases that define how a long write detail is cut. canopy-sdk-js vendors a byte
copy and tests its own mapping against it, so these tests pin the file: the
row ids, the shape of each row and of each cut case, and the texts.
"""

from importlib import resources

import pytest

from canopy.contracts import WRITE_OUTCOME_VECTORS_FILE, load_write_outcome_vectors
from canopy.core.errors import (
    InvalidAPIKey,
    InsufficientWriteAccess,
    InsufficientModuleAccess,
)

ROW_IDS = {
    "connector-refused",
    "connector-refused-read-only",
    "connector-limits",
    "connector-target-changed",
    "connector-switch-in-progress",
    "confirmed",
    "mismatch",
    "unconfirmed",
    "connector-unknown",
    "access-refused-401",
    "access-refused-403-write",
    "access-refused-403-module",
    "writes-not-enabled",
    "front-refused-401",
    "front-refused-403",
    "front-refused-404",
    "front-refused-413",
    "client-unknown",
    "target-changed",
    "write-state-changed",
    "coalesced",
}

ROW_FIELDS = {"source", "outcome", "status", "code", "audit", "detail", "toast", "dynamic", "default"}
TOP_LEVEL_KEYS = {"contract", "about", "detail_max_chars", "detail_cut_cases", "rows"}
CUT_CASE_FIELDS = {"case", "text", "limit", "expected"}
SOURCES = {"connector", "access", "front", "client"}
OUTCOMES = {"refused", "target_changed", "switch_in_progress", "confirmed", "mismatch", "unconfirmed", "unknown"}

GENERIC_REFUSAL = "the write was refused; nothing written"
UNKNOWN_TEXT = "outcome unknown — check the readback"
FRONT_TEXT = "the panel server refused this write; nothing written"
KEY_TEXT = "the API key was not accepted; nothing written"
NO_WRITE_TEXT = "the API key may not write; nothing written"
NO_MODULE_TEXT = "the API key may not reach Hare; nothing written"
TARGET_CHANGED_TEXT = "the control target or its write state changed; nothing written"
WRITE_STATE_TEXT = "the write state of <label> changed; nothing written"
WRITE_STATE_DEFAULT = "the write state of this target changed; nothing written"

CUT_CASES = load_write_outcome_vectors()["detail_cut_cases"]


@pytest.fixture(scope="module")
def rows() -> dict:
    return load_write_outcome_vectors()["rows"]


def test_vector_file_is_package_data():
    ref = resources.files("canopy.contracts") / WRITE_OUTCOME_VECTORS_FILE
    assert ref.is_file()
    assert WRITE_OUTCOME_VECTORS_FILE == "write_outcome_vectors.json"


def test_vector_top_level_keys_are_exactly_these():
    assert set(load_write_outcome_vectors()) == TOP_LEVEL_KEYS


def test_vector_key_set_is_exactly_these_row_ids(rows):
    assert set(rows) == ROW_IDS


def test_every_row_has_the_same_fields(rows):
    for row_id, row in rows.items():
        assert set(row) == ROW_FIELDS, row_id
        assert set(row["audit"]) == {"decision", "reason"}, row_id
        assert isinstance(row["dynamic"], bool), row_id
        assert row["source"] in SOURCES, row_id


def test_every_cut_case_has_the_same_fields():
    for case in CUT_CASES:
        assert set(case) == CUT_CASE_FIELDS, case
        assert isinstance(case["case"], str) and case["case"], case
        assert isinstance(case["text"], str), case["case"]
        assert isinstance(case["expected"], str), case["case"]
        assert isinstance(case["limit"], int) and not isinstance(case["limit"], bool), case["case"]
        assert case["limit"] > 0, case["case"]
    names = [case["case"] for case in CUT_CASES]
    assert len(names) == len(set(names))


def test_cut_cases_stay_within_their_limit():
    for case in CUT_CASES:
        assert len(case["expected"]) <= case["limit"], case["case"]
        if len(case["text"]) <= case["limit"]:
            assert case["expected"] == case["text"], case["case"]


def test_cut_cases_cover_the_cap_and_a_whole_text():
    cap = load_write_outcome_vectors()["detail_max_chars"]
    assert cap == 512
    assert any(case["limit"] == cap and len(case["text"]) > cap for case in CUT_CASES)
    assert any(case["expected"] == case["text"] for case in CUT_CASES)


def test_outcomes_are_the_closed_set(rows):
    for row_id, row in rows.items():
        if row_id == "coalesced":
            assert row["outcome"] is None  # the winner's outcome
        else:
            assert row["outcome"] in OUTCOMES, row_id


def test_every_row_but_coalesced_has_its_detail_as_the_toast(rows):
    for row_id, row in rows.items():
        if row_id == "coalesced":
            continue
        assert row["detail"] == row["toast"], row_id
        assert row["detail"], row_id


def test_only_the_connector_message_mismatch_and_write_state_rows_are_dynamic(rows):
    dynamic = {row_id for row_id, row in rows.items() if row["dynamic"]}
    assert dynamic == {"connector-refused", "connector-limits", "mismatch", "write-state-changed"}


def test_dynamic_rows_carry_a_placeholder_and_a_default(rows):
    for row_id in ("connector-refused", "connector-limits"):
        assert rows[row_id]["detail"].startswith("<") and rows[row_id]["detail"].endswith(">")
        assert rows[row_id]["default"] == GENERIC_REFUSAL
    assert rows["mismatch"]["detail"] == "written; the channel holds <observed>"
    assert rows["mismatch"]["default"].startswith("written; the channel holds ")
    assert rows["write-state-changed"]["detail"] == WRITE_STATE_TEXT
    assert rows["write-state-changed"]["default"] == WRITE_STATE_DEFAULT


def test_static_rows_default_is_their_detail(rows):
    for row_id, row in rows.items():
        if not row["dynamic"] and row_id != "coalesced":
            assert row["default"] == row["detail"], row_id


@pytest.mark.parametrize(
    ("row_id", "source", "status", "code", "outcome", "decision", "reason", "text"),
    [
        (
            "connector-refused",
            "connector",
            403,
            "pv_write_refused",
            "refused",
            "refused",
            "channel_write_blocked",
            "<error_message>",
        ),
        (
            "connector-refused-read-only",
            "connector",
            403,
            "pv_write_refused",
            "refused",
            "refused",
            "channel_write_blocked",
            "the whole deployment is running read-only; nothing written",
        ),
        (
            "connector-limits",
            "connector",
            403,
            "pv_write_refused",
            "refused",
            "refused",
            "channel_limits_violation",
            "<violation_reason>",
        ),
        (
            "connector-target-changed",
            "connector",
            409,
            "pv_target_changed",
            "target_changed",
            "refused",
            "control_target_changed",
            "the control target changed; nothing written",
        ),
        (
            "connector-switch-in-progress",
            "connector",
            409,
            "pv_switch_in_progress",
            "switch_in_progress",
            "refused",
            "switch_in_progress",
            "a target switch is in progress; nothing written",
        ),
        ("confirmed", "connector", 200, None, "confirmed", "allowed", "write_landed", "written"),
        (
            "mismatch",
            "connector",
            409,
            "pv_write_mismatch",
            "mismatch",
            "allowed",
            "write_unconfirmed",
            "written; the channel holds <observed>",
        ),
        (
            "unconfirmed",
            "connector",
            502,
            "pv_write_unconfirmed",
            "unconfirmed",
            "allowed",
            "write_unconfirmed",
            "sent, not verified",
        ),
        (
            "connector-unknown",
            "connector",
            502,
            "pv_write_unknown",
            "unknown",
            "allowed",
            "write_unconfirmed",
            UNKNOWN_TEXT,
        ),
        ("access-refused-401", "access", 401, "invalid_api_key", "refused", None, None, KEY_TEXT),
        ("access-refused-403-write", "access", 403, "insufficient_write_access", "refused", None, None, NO_WRITE_TEXT),
        (
            "access-refused-403-module",
            "access",
            403,
            "insufficient_module_access",
            "refused",
            None,
            None,
            NO_MODULE_TEXT,
        ),
        ("writes-not-enabled", "client", 405, None, "refused", None, None, "writes are not enabled on this server"),
        ("front-refused-401", "front", 401, "invalid_access_credential", "refused", None, None, FRONT_TEXT),
        ("front-refused-403", "front", 403, "pv_write_refused", "refused", None, None, FRONT_TEXT),
        ("front-refused-404", "front", 404, "pv_write_refused", "refused", None, None, FRONT_TEXT),
        ("front-refused-413", "front", 413, "pv_write_refused", "refused", None, None, FRONT_TEXT),
        ("client-unknown", "client", None, None, "unknown", None, None, UNKNOWN_TEXT),
        ("target-changed", "client", None, None, "target_changed", None, None, TARGET_CHANGED_TEXT),
        ("write-state-changed", "client", None, None, "target_changed", None, None, WRITE_STATE_TEXT),
    ],
)
def test_row(rows, row_id, source, status, code, outcome, decision, reason, text):
    row = rows[row_id]
    assert row["source"] == source
    assert row["status"] == status
    assert row["code"] == code
    assert row["outcome"] == outcome
    assert row["audit"] == {"decision": decision, "reason": reason}
    assert row["detail"] == text
    assert row["toast"] == text


@pytest.mark.parametrize(
    ("row_id", "error"),
    [
        ("access-refused-401", InvalidAPIKey),
        ("access-refused-403-write", InsufficientWriteAccess),
        ("access-refused-403-module", InsufficientModuleAccess),
    ],
)
def test_access_rows_carry_the_status_and_code_the_key_check_answers_with(rows, row_id, error):
    # The Hare PUT is guarded by require_write_access (and the module gate), so a
    # key it refuses never reaches the connector: nothing is written.
    assert rows[row_id]["status"] == error.status_code
    assert rows[row_id]["code"] == error.error_code.value
    assert rows[row_id]["outcome"] == "refused"


def test_every_refusal_code_of_the_key_check_has_one_row(rows):
    codes = [row["code"] for row in rows.values() if row["source"] == "access"]
    assert sorted(codes) == ["insufficient_module_access", "insufficient_write_access", "invalid_api_key"]


def test_write_state_row_is_a_client_row_with_the_label_token(rows):
    row = rows["write-state-changed"]
    assert row["status"] is None and row["code"] is None
    assert row["detail"].count("<label>") == 1


def test_coalesced_row(rows):
    row = rows["coalesced"]
    assert row["source"] == "client"
    assert row["status"] is None and row["code"] is None and row["detail"] is None
    assert row["toast"] == "a newer value replaced this one; nothing more sent"
    assert row["audit"] == {"decision": None, "reason": None}


def test_static_texts_are_under_the_cap(rows):
    cap = load_write_outcome_vectors()["detail_max_chars"]
    for row_id, row in rows.items():
        for key in ("detail", "toast", "default"):
            if row[key] is not None:
                assert len(row[key]) <= cap, (row_id, key)


def test_vector_about_states_the_word_boundary_cut():
    about = load_write_outcome_vectors()["about"]
    assert "cut at the last whitespace before that limit" in about
