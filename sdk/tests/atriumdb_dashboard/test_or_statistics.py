"""OR-event windows through ``compute_aggregate_statistics``.

A stub SDK stands in for the dataset and an ``InMemoryLabelSource`` for the OR
labels, so these run without AtriumDB data. They check that OR cases become
entries, that windows are clipped to the OR stay before values are read, and
that every non-included admission carries an OR exclusion reason.
"""

import numpy as np
import pytest
from pydantic import ValidationError

from atriumdb_dashboard.or_events import (
    SOURCE_INFERRED_END,
    SOURCE_OBSERVED,
    InMemoryLabelSource,
    ORLabel,
    list_or_events,
)
from atriumdb_dashboard.schemas import (
    AggregateStatisticsRequest,
    ExclusionReason,
    OrWindow,
)
from atriumdb_dashboard.statistics_resolver import compute_aggregate_statistics

MIN = 60 * 10**9
H = 60 * MIN
T0 = 1_757_548_800 * 10**9

OR3 = 41
PAT_A, PAT_B, PAT_C = 1, 2, 3
MRNS = {"A001": PAT_A, "B002": PAT_B, "C003": PAT_C}
# A on OR-3 08:00-12:00, B on OR-3 13:00-17:00, C on OR-3 18:00-20:00.
MAPPINGS = [
    (OR3, PAT_A, T0 + 8 * H, T0 + 12 * H),
    (OR3, PAT_B, T0 + 13 * H, T0 + 17 * H),
    (OR3, PAT_C, T0 + 18 * H, T0 + 20 * H),
]
MEAN_BY_PATIENT = {PAT_A: 70.0, PAT_B: 80.0, PAT_C: 90.0}


class StubSDK:
    """Full data coverage everywhere; each patient's signal is a constant."""

    def __init__(self):
        self.data_windows = []

    def get_measure_id(self, tag, freq=None, units=None, freq_units=None):
        return 7

    def get_patient_id(self, mrn):
        return MRNS.get(mrn)

    def get_device_patient_mapping(self, patient_id_list):
        return [m for m in MAPPINGS if m[1] in patient_id_list]

    def get_interval_array(self, measure_id, patient_id, start, end):
        return np.array([[start, end]])

    def get_data(self, measure_id, patient_id, start_time_n, end_time_n, **kwargs):
        self.data_windows.append((patient_id, start_time_n, end_time_n))
        values = np.full(10, MEAN_BY_PATIENT[patient_id])
        return [], np.arange(10), values

    def get_patient_info(self, patient_id, time=None):
        return {"gender": "F", "dob": T0 - 365 * 24 * H}

    def get_label_name_id(self, name):
        return None


def lab(name, patient, start, end, source=SOURCE_OBSERVED):
    return ORLabel(name, OR3, patient, T0 + start, T0 + end, source)


LABELS = InMemoryLabelSource([
    lab("Surgery", PAT_A, 9 * H, 11 * H),
    lab("Surgery", PAT_B, 14 * H, 17 * H, source=SOURCE_INFERRED_END),
    # C has no OR labels.
])


def request(or_window, observation_window=2 * H):
    def patient(mrn, start, end):
        return {"mrn": mrn, "admissions": [
            {"admission_ns": T0 + start, "discharge_ns": T0 + end, "location": "OR"}
        ]}
    return AggregateStatisticsRequest.model_validate({
        "cohorts": [{"id": 1, "patients": [
            patient("A001", 7 * H, 13 * H),
            patient("B002", 12 * H, 18 * H),
            patient("C003", 17 * H, 21 * H),
        ]}],
        "measure": {"measure_tag": "MDC_PRESS_BLD_ART_ABP_MEAN", "freq": 0.5},
        "observation_window": observation_window,
        "availability_threshold": 0.8,
        "or_window": or_window,
    })


def run(or_window, **kw):
    sdk = StubSDK()
    resp = compute_aggregate_statistics(sdk, request(or_window, **kw), "req-1", LABELS)
    return sdk, resp.cohorts[0]


def test_anchor_on_surgery_start():
    sdk, cohort = run({"anchor_event": "SURG_START"})

    assert [r.mrn for r in cohort.patient_results] == ["A001", "B002"]
    a = cohort.patient_results[0]
    assert a.mean == 70.0
    assert a.location == "OR"
    assert a.or_case.device_id == OR3
    assert (a.or_case.window_start_ns, a.or_case.window_end_ns) == (T0 + 9 * H, T0 + 11 * H)
    assert a.or_case.boundaries_observed == [True]

    assert [(e.mrn, e.reason) for e in cohort.exclusions] == [
        ("C003", ExclusionReason.OR_EVENT_ABSENT),
    ]
    assert (cohort.n_visits, cohort.n_included, cohort.n_excluded) == (3, 2, 1)


def test_long_window_never_reads_the_next_patient():
    # 6h after A's 09:00 start would run to 15:00, into B's stay on OR-3.
    sdk, cohort = run({"anchor_event": "SURG_START"}, observation_window=6 * H)
    a = cohort.patient_results[0]
    assert a.or_case.window_end_ns == T0 + 12 * H
    assert a.or_case.truncated and a.or_case.requested_ns == 6 * H
    assert all(end <= T0 + 12 * H for pid, _, end in sdk.data_windows if pid == PAT_A)


def test_min_window_fraction_excludes_truncated_windows():
    _, cohort = run(
        {"anchor_event": "SURG_START", "min_window_fraction": 0.9},
        observation_window=6 * H,
    )
    reasons = {e.mrn: e.reason for e in cohort.exclusions}
    assert reasons["A001"] is ExclusionReason.OR_WINDOW_TRUNCATED


def test_inferred_anchor_is_excluded_by_default():
    _, cohort = run({"anchor_event": "SURG_END"}, observation_window=1 * H)
    reasons = {e.mrn: e.reason for e in cohort.exclusions}
    assert reasons["B002"] is ExclusionReason.OR_ANCHOR_INFERRED
    assert reasons["C003"] is ExclusionReason.OR_EVENT_ABSENT
    assert [r.mrn for r in cohort.patient_results] == ["A001"]


def test_inferred_boundary_included_on_request():
    # B's surgery end was inferred from the end of its OR stay (17:00).
    _, cohort = run(
        {"from_event": "SURG_START", "to_event": "SURG_END", "include_inferred": True}
    )
    b = next(r for r in cohort.patient_results if r.mrn == "B002")
    assert b.or_case.boundaries_observed == [True, False]
    assert (b.or_case.window_start_ns, b.or_case.window_end_ns) == (T0 + 14 * H, T0 + 17 * H)


def test_anchor_after_an_inferred_stay_end_has_no_window():
    # An inferred end sits on the stay's end, so nothing follows it in this stay.
    _, cohort = run(
        {"anchor_event": "SURG_END", "include_inferred": True}, observation_window=1 * H
    )
    reasons = {e.mrn: e.reason for e in cohort.exclusions}
    assert reasons["B002"] is ExclusionReason.OR_WINDOW_TRUNCATED


def test_span_ignores_observation_window():
    _, cohort = run({"from_event": "SURG_START", "to_event": "SURG_END"})
    a = cohort.patient_results[0]
    assert (a.or_case.window_start_ns, a.or_case.window_end_ns) == (T0 + 9 * H, T0 + 11 * H)
    assert a.or_case.requested_ns is None


def test_cohort_or_window_overrides_request():
    req = request({"anchor_event": "SURG_START"})
    second = req.cohorts[0].model_copy(update={
        "id": 2,
        "or_window": OrWindow(from_event="SURG_START", to_event="SURG_END"),
    })
    req = req.model_copy(update={"cohorts": [req.cohorts[0], second]})
    resp = compute_aggregate_statistics(StubSDK(), req, "req-3", LABELS)
    anchor, span = resp.cohorts
    assert anchor.patient_results[0].or_case.requested_ns == 2 * H
    assert span.patient_results[0].or_case.requested_ns is None


def test_cohort_without_or_window_stays_admission_anchored():
    req = request(None)
    second = req.cohorts[0].model_copy(update={
        "id": 2, "or_window": OrWindow(anchor_event="SURG_START"),
    })
    req = req.model_copy(update={"cohorts": [req.cohorts[0], second]})
    resp = compute_aggregate_statistics(StubSDK(), req, "req-4", LABELS)
    icu, orc = resp.cohorts
    assert all(r.or_case is None for r in icu.patient_results)
    assert all(r.or_case is not None for r in orc.patient_results)


def test_unknown_event_is_a_value_error():
    with pytest.raises(ValueError, match="Unknown OR event"):
        run({"anchor_event": "AIRWAY"})


def test_no_or_data_excludes_every_admission():
    sdk = StubSDK()
    resp = compute_aggregate_statistics(
        sdk, request({"anchor_event": "SURG_START"}), "req-2", InMemoryLabelSource([])
    )
    cohort = resp.cohorts[0]
    assert cohort.n_included == 0
    assert {e.reason for e in cohort.exclusions} == {ExclusionReason.OR_EVENT_ABSENT}


@pytest.mark.parametrize("bad", [
    {},
    {"anchor_event": "SURG_START", "from_event": "SURG_START", "to_event": "SURG_END"},
    {"from_event": "SURG_START"},
    {"anchor_event": "SURG_START", "min_window_fraction": 1.5},
])
def test_or_window_shape_is_validated(bad):
    with pytest.raises(ValidationError):
        OrWindow.model_validate(bad)


def test_or_window_accepts_camel_case():
    ow = OrWindow.model_validate({"anchorEvent": "SURG_START", "includeInferred": True})
    assert ow.anchor_event == "SURG_START" and ow.include_inferred


def test_list_or_events_reports_no_vocabulary():
    listing = list_or_events(StubSDK())
    assert listing["available"] is False
    assert {e["key"] for e in listing["events"]} == {
        "ANES_START", "ANES_END", "SURG_START", "SURG_END",
    }
    assert all("Anaesthesia" not in e["key"] for e in listing["events"])
