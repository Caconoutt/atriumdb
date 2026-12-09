"""Unit tests for ``atriumdb_dashboard.or_events``.

No dataset is needed: labels come from ``InMemoryLabelSource`` or a stub SDK,
and device mappings are plain tuples, in the shape ``fetch_device_mappings``
returns. The fixtures cover the cases the OR plan calls out: an observed pair,
an inferred start, an inferred end, a label that overruns its encounter, an
orphan device, an empty window, and back-to-back patients on one OR device.
"""

import pytest

from atriumdb_dashboard.or_events import (
    SOURCE_INFERRED_END,
    SOURCE_INFERRED_START,
    SOURCE_OBSERVED,
    SOURCE_SYNTHETIC,
    AnchorWindow,
    InMemoryLabelSource,
    ORExclusionReason,
    ORLabel,
    ORWindow,
    ORWindowExclusion,
    SdkLabelSource,
    SpanWindow,
    build_cases,
    resolve_or_window,
    resolve_or_windows,
    validate_spec,
)

MIN = 60 * 10**9
H = 60 * MIN
T0 = 1_757_548_800 * 10**9  # an arbitrary midnight

OR3 = 41
OR4 = 42
PAT_A = 1
PAT_B = 2


def label(name, start, end, source=SOURCE_OBSERVED, patient=PAT_A, device=OR3):
    return ORLabel(name, device, patient, T0 + start, T0 + end, source)


# Patient A on OR-3 from 08:00 to 12:00; patient B on OR-3 from 13:00 to 17:00.
MAPPINGS = {
    PAT_A: [(OR3, T0 + 8 * H, T0 + 12 * H)],
    PAT_B: [(OR3, T0 + 13 * H, T0 + 17 * H)],
}


def one_case(*labels):
    cases, excluded = build_cases(labels, MAPPINGS)
    assert not excluded
    assert len(cases) == 1
    return cases[0]


# ---------------------------------------------------------------------------
# build_cases
# ---------------------------------------------------------------------------

def test_labels_in_one_mapping_form_one_case():
    case = one_case(
        label("Anaesthesia", 8 * H + 30 * MIN, 11 * H + 30 * MIN),
        label("Surgery", 9 * H, 11 * H),
    )
    assert case.key == (PAT_A, OR3, T0 + 8 * H)
    assert set(case.events) == {"Anaesthesia", "Surgery"}
    assert case.encounter_end_ns == T0 + 12 * H


def test_back_to_back_patients_on_one_device_are_separate_cases():
    cases, _ = build_cases(
        [label("Surgery", 9 * H, 11 * H),
         label("Surgery", 14 * H, 16 * H, patient=PAT_B)],
        MAPPINGS,
    )
    assert [c.patient_id for c in cases] == [PAT_A, PAT_B]


def test_label_without_patient_is_excluded_as_unresolved():
    _, excluded = build_cases([label("Surgery", 9 * H, 11 * H, patient=None)], MAPPINGS)
    assert [e.reason for e in excluded] == [ORExclusionReason.PATIENT_UNRESOLVED]


def test_label_overrunning_its_encounter_has_no_encounter():
    # Ends one nanosecond after patient A's mapping closes.
    overrun = ORLabel("Surgery", OR3, PAT_A, T0 + 9 * H, T0 + 12 * H + 1, SOURCE_OBSERVED)
    _, excluded = build_cases([overrun], MAPPINGS)
    assert [e.reason for e in excluded] == [ORExclusionReason.NO_ENCOUNTER]


def test_label_on_another_device_has_no_encounter():
    _, excluded = build_cases([label("Surgery", 9 * H, 11 * H, device=OR4)], MAPPINGS)
    assert [e.reason for e in excluded] == [ORExclusionReason.NO_ENCOUNTER]


def test_repeated_event_keeps_first_occurrence():
    case = one_case(
        label("Surgery", 10 * H, 11 * H),
        label("Surgery", 9 * H, 9 * H + 30 * MIN),
    )
    assert case.events["Surgery"].start.time_ns == T0 + 9 * H
    assert case.repeats == {"Surgery": 1}


def test_source_sets_observed_status_per_boundary():
    case = one_case(
        label("Anaesthesia", 8 * H, 11 * H, source=SOURCE_INFERRED_START),
        label("Surgery", 9 * H, 12 * H, source=SOURCE_INFERRED_END),
    )
    anes, surg = case.events["Anaesthesia"], case.events["Surgery"]
    assert (anes.start.observed, anes.end.observed) == (False, True)
    assert (surg.start.observed, surg.end.observed) == (True, False)


def test_unknown_source_is_treated_as_inferred():
    case = one_case(label("Surgery", 9 * H, 11 * H, source="someone_else"))
    surg = case.events["Surgery"]
    assert (surg.start.observed, surg.end.observed) == (False, False)


# ---------------------------------------------------------------------------
# resolve_or_window — anchors
# ---------------------------------------------------------------------------

def test_anchor_window_inside_encounter_is_untouched():
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, AnchorWindow("SURG_START", 2 * H))
    assert isinstance(w, ORWindow)
    assert (w.start_ns, w.end_ns) == (T0 + 9 * H, T0 + 11 * H)
    assert not w.truncated
    assert w.covered_fraction == 1.0


def test_long_window_is_clipped_at_encounter_end():
    # 6h after a 09:00 start would run into patient B; it stops at 12:00.
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, AnchorWindow("SURG_START", 6 * H))
    assert w.end_ns == T0 + 12 * H
    assert w.truncated
    assert w.requested_ns == 6 * H
    assert w.covered_fraction == pytest.approx(0.5)


def test_min_window_fraction_excludes_short_windows():
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, AnchorWindow("SURG_START", 6 * H), min_window_fraction=0.6)
    assert w == ORWindowExclusion(ORExclusionReason.WINDOW_TRUNCATED, "SURG_START")


def test_anchor_on_end_edge():
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, AnchorWindow("SURG_END", 30 * MIN))
    assert (w.start_ns, w.end_ns) == (T0 + 11 * H, T0 + 11 * H + 30 * MIN)


def test_inferred_anchor_is_excluded_by_default():
    case = one_case(label("Surgery", 9 * H, 12 * H, source=SOURCE_INFERRED_END))
    w = resolve_or_window(case, AnchorWindow("SURG_END", 1 * H))
    assert w == ORWindowExclusion(ORExclusionReason.ANCHOR_INFERRED, "SURG_END")


def test_inferred_end_does_not_block_an_observed_start_anchor():
    case = one_case(label("Surgery", 9 * H, 12 * H, source=SOURCE_INFERRED_END))
    w = resolve_or_window(case, AnchorWindow("SURG_START", 1 * H))
    assert isinstance(w, ORWindow)
    assert w.boundaries[0].observed


def test_inferred_anchor_allowed_when_requested():
    case = one_case(label("Surgery", 8 * H, 11 * H, source=SOURCE_INFERRED_START))
    w = resolve_or_window(case, AnchorWindow("SURG_START", 1 * H), include_inferred=True)
    assert isinstance(w, ORWindow)
    assert not w.boundaries[0].observed


def test_missing_event_is_event_absent():
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, AnchorWindow("ANES_START", 1 * H))
    assert w.reason is ORExclusionReason.EVENT_ABSENT


def test_all_time_runs_to_encounter_end():
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, AnchorWindow("SURG_START", "all_time"))
    assert (w.start_ns, w.end_ns) == (T0 + 9 * H, T0 + 12 * H)
    assert w.requested_ns is None and not w.truncated


def test_all_time_on_open_encounter_is_excluded():
    cases, _ = build_cases(
        [label("Surgery", 9 * H, 11 * H)], {PAT_A: [(OR3, T0 + 8 * H, None)]}
    )
    w = resolve_or_window(cases[0], AnchorWindow("SURG_START", "all_time"))
    assert w.reason is ORExclusionReason.OPEN_ENCOUNTER


# ---------------------------------------------------------------------------
# resolve_or_window — spans
# ---------------------------------------------------------------------------

def test_span_between_two_events():
    case = one_case(
        label("Anaesthesia", 8 * H + 30 * MIN, 11 * H + 30 * MIN),
        label("Surgery", 9 * H, 11 * H),
    )
    w = resolve_or_window(case, SpanWindow("ANES_START", "SURG_START"))
    assert (w.start_ns, w.end_ns) == (T0 + 8 * H + 30 * MIN, T0 + 9 * H)
    assert w.requested_ns is None and not w.truncated
    assert len(w.boundaries) == 2


def test_span_out_of_order_is_excluded():
    case = one_case(label("Surgery", 9 * H, 11 * H))
    w = resolve_or_window(case, SpanWindow("SURG_END", "SURG_START"))
    assert w.reason is ORExclusionReason.SPAN_OUT_OF_ORDER


def test_span_with_inferred_end_is_excluded_by_default():
    case = one_case(label("Surgery", 9 * H, 12 * H, source=SOURCE_INFERRED_END))
    w = resolve_or_window(case, SpanWindow("SURG_START", "SURG_END"))
    assert w.reason is ORExclusionReason.ANCHOR_INFERRED


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------

def test_unknown_event_key_is_a_client_error():
    with pytest.raises(ValueError, match="Unknown OR event"):
        validate_spec(AnchorWindow("AIRWAY", H))


@pytest.mark.parametrize("duration", [0, -5, 1.5])
def test_bad_duration_is_a_client_error(duration):
    with pytest.raises(ValueError):
        validate_spec(AnchorWindow("SURG_START", duration))


# ---------------------------------------------------------------------------
# label sources
# ---------------------------------------------------------------------------

def test_in_memory_source_drops_synthetic_labels_by_default():
    labels = [label("Surgery", 9 * H, 11 * H, source=SOURCE_SYNTHETIC)]
    assert InMemoryLabelSource(labels).fetch([PAT_A], T0, T0 + 24 * H) == []
    assert len(InMemoryLabelSource(labels, exclude_sources=()).fetch([PAT_A], T0, T0 + 24 * H)) == 1


class StubSDK:
    """Answers ``get_labels`` from a list of row dicts, honouring limit/offset."""

    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error
        self.calls = []

    def get_labels(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        off, lim = kwargs["offset"], kwargs["limit"]
        return self.rows[off:off + lim]


def row(i, source=SOURCE_OBSERVED):
    return {
        "label_name": "Surgery", "device_id": OR3, "patient_id": PAT_A,
        "start_time_n": T0 + i * MIN, "end_time_n": T0 + i * MIN + 1,
        "label_source": source,
    }


def test_sdk_source_pages_through_results():
    sdk = StubSDK([row(i) for i in range(5)])
    labels = SdkLabelSource(sdk, page_size=2).fetch([PAT_A], T0, T0 + H)
    assert len(labels) == 5
    assert [c["offset"] for c in sdk.calls] == [0, 2, 4]
    assert sdk.calls[0]["name_list"] == ["OR_Event"]
    assert sdk.calls[0]["time_units"] == "ns"


def test_sdk_source_treats_no_or_vocabulary_as_empty():
    sdk = StubSDK(error=ValueError("Label name 'OR_Event' not found in the database."))
    assert SdkLabelSource(sdk).fetch([PAT_A], T0, T0 + H) == []


def test_sdk_source_treats_no_labels_as_empty():
    sdk = StubSDK(error=ValueError("No labels found for current search params."))
    assert SdkLabelSource(sdk).fetch([PAT_A], T0, T0 + H) == []


def test_sdk_source_reraises_other_errors():
    sdk = StubSDK(error=ValueError("Only one of device_list or patient_id_list should be provided."))
    with pytest.raises(ValueError):
        SdkLabelSource(sdk).fetch([PAT_A], T0, T0 + H)


def test_sdk_source_never_queries_without_patients():
    sdk = StubSDK([row(0)])
    assert SdkLabelSource(sdk).fetch([], T0, T0 + H) == []
    assert sdk.calls == []


def test_sdk_source_drops_synthetic_rows():
    sdk = StubSDK([row(0), row(1, source=SOURCE_SYNTHETIC)])
    assert len(SdkLabelSource(sdk).fetch([PAT_A], T0, T0 + H)) == 1


# ---------------------------------------------------------------------------
# end to end
# ---------------------------------------------------------------------------

def test_resolve_or_windows_end_to_end():
    source = InMemoryLabelSource([
        label("Surgery", 9 * H, 11 * H),                                     # A: included
        label("Surgery", 14 * H, 17 * H, source=SOURCE_INFERRED_END, patient=PAT_B),  # B: start observed
        label("Surgery", 9 * H, 11 * H, patient=None),                       # unresolved
    ])
    # patient=None labels are not returned for a patient filter, matching the
    # SDK, so the unresolved one never reaches build_cases here.
    included, excluded, unplaced = resolve_or_windows(
        source, MAPPINGS, [PAT_A, PAT_B], T0, T0 + 24 * H,
        AnchorWindow("SURG_START", 2 * H),
    )
    assert [(c.patient_id, w.start_ns) for c, w in included] == [
        (PAT_A, T0 + 9 * H), (PAT_B, T0 + 14 * H),
    ]
    assert excluded == [] and unplaced == []


def test_resolve_or_windows_with_no_or_data_is_empty():
    included, excluded, unplaced = resolve_or_windows(
        InMemoryLabelSource([]), MAPPINGS, [PAT_A], T0, T0 + 24 * H,
        SpanWindow("SURG_START", "SURG_END"),
    )
    assert (included, excluded, unplaced) == ([], [], [])
