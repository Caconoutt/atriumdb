# AtriumDB is a timeseries database software designed to best handle the unique features and
# challenges that arise from clinical waveform data.
#     Copyright (C) 2023  The Hospital for Sick Children
#
#     This program is free software: you can redistribute it and/or modify
#     it under the terms of the GNU General Public License as published by
#     the Free Software Foundation, either version 3 of the License, or
#     (at your option) any later version.
#
#     This program is distributed in the hope that it will be useful,
#     but WITHOUT ANY WARRANTY; without even the implied warranty of
#     MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#     GNU General Public License for more details.
#
#     You should have received a copy of the GNU General Public License
#     along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Per-cohort aggregate statistics computation.

Entry point: :func:`compute_aggregate_statistics`.

Processing pipeline per cohort:
  3a. MRN → patient_id resolution via ``sdk.get_patient_id``
  3b. Window anchor = start of the first device mapping within the admission
      whose first window has data for the measure (``get_device_patient_mapping``
      once per cohort, then ``get_interval_array`` per mapping tried); none →
      ``no_device_data``. Observation window = [anchor, anchor +
      observation_window], or [anchor, discharge_ns] when observation_window is
      "all_time"
  3c. Availability check via ``sdk.get_interval_array``
  3d. Value extraction via ``sdk.get_data`` + NaN removal + per-patient mean

OR-event cohorts (``request.or_window`` set) replace stage 3b: each entry is
one OR case, and its window comes from :mod:`atriumdb_dashboard.or_events`,
clipped to the OR stay. Stages 3c/3d then run unchanged over that window.

Stages 3a, 3b (anchor and window), the value-range resolution and the demographics lookup are shared
with the time-series endpoint and live in :mod:`atriumdb_dashboard.pipeline`.
Stage 3c/3d stay here: the whole-window availability gate is exactly what S3
must not inherit, so it is deliberately not shared.

Every patient excluded at any stage is written to the exclusions logger so
results can be audited without re-running. All log lines are prefixed with
``[request_id]`` for correlation across a single request.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import numpy as np

from atriumdb_dashboard.or_events import (
    AnchorWindow,
    ORCase,
    ORExclusionReason,
    ORLabelSource,
    ORWindow,
    SdkLabelSource,
    SpanWindow,
    WindowSpec,
    resolve_or_windows,
    validate_spec,
)
from atriumdb_dashboard.pipeline import (
    compute_observation_window,
    fetch_demographics,
    fetch_device_mappings,
    resolve_measure_id,
    resolve_patient_ids,
    resolve_value_range,
    resolve_window_anchor,
    usable_mask,
)
from atriumdb_dashboard.schemas import (
    Admission,
    AggregateStatisticsRequest,
    AggregateStatisticsResponse,
    CohortInput,
    CohortStatistics,
    ExclusionReason,
    ExclusionRecord,
    OrCaseInfo,
    OrWindow,
    PatientResult,
    ValueRange,
)

if TYPE_CHECKING:
    from atriumdb import AtriumSDK

_LOGGER = logging.getLogger(__name__)

# Structured exclusion records go to a child logger so callers can route them
# to a dedicated file handler without mixing with general debug output.
_EXCLUSION_LOGGER = logging.getLogger(__name__ + ".exclusions")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def compute_aggregate_statistics(
    sdk: "AtriumSDK",
    request: AggregateStatisticsRequest,
    request_id: str,
    or_label_source: ORLabelSource | None = None,
) -> AggregateStatisticsResponse:
    """Compute per-cohort per-patient mean signal values.

    The single entry point for S2. Resolves the requested measure once, then
    iterates through each cohort, applying patient-ID resolution, availability
    filtering, and per-patient mean computation in sequence.

    Exclusions are written to the
    ``atriumdb_dashboard.statistics_resolver.exclusions`` logger. To capture
    them in a file, attach a ``FileHandler`` to that logger before calling this
    function.

    :param sdk: AtriumSDK instance in direct-DB mode.
    :param request: Parsed :class:`~atriumdb_dashboard.schemas.AggregateStatisticsRequest`.
    :param request_id: Correlation ID prepended to every log and exclusion record
        for this request.
    :param or_label_source: Where OR labels come from when ``request.or_window``
        is set. Defaults to :class:`~atriumdb_dashboard.or_events.SdkLabelSource`
        over ``sdk``; tests pass an ``InMemoryLabelSource``.
    :return: :class:`~atriumdb_dashboard.schemas.AggregateStatisticsResponse`
        with one :class:`~atriumdb_dashboard.schemas.CohortStatistics` per input cohort.
    :raises ValueError: If ``request_id`` is missing or empty, if the requested
        measure does not exist in the dataset, or if ``or_window`` names an
        unknown OR event.
    """
    if not request_id:
        _LOGGER.error(
            "compute_aggregate_statistics called with missing or empty "
            "request_id — every request must supply a non-empty request_id."
        )
        raise ValueError("request_id must be a non-empty string.")

    measure_id = resolve_measure_id(sdk, request.measure, request_id)

    # A cohort's own or_window wins over the request's. Every spec is
    # validated up front so an unknown event key is a 422, not every case
    # excluded.
    or_windows = [cohort.or_window or request.or_window for cohort in request.cohorts]
    or_specs = [
        None if ow is None else _or_window_spec(ow, request.observation_window)
        for ow in or_windows
    ]
    for spec in or_specs:
        if spec is not None:
            validate_spec(spec)
    if or_label_source is None and any(or_specs):
        or_label_source = SdkLabelSource(sdk)

    cohort_results: list[CohortStatistics] = [
        _process_cohort(
            sdk, cohort, measure_id, request, request_id,
            or_window, or_spec, or_label_source,
        )
        for cohort, or_window, or_spec in zip(request.cohorts, or_windows, or_specs)
    ]

    _LOGGER.debug(
        "[%s] compute_aggregate_statistics complete: %d cohorts processed.",
        request_id, len(cohort_results),
    )
    return AggregateStatisticsResponse(cohorts=cohort_results)


# ---------------------------------------------------------------------------
# Step 3 — Per-cohort processing
# ---------------------------------------------------------------------------

def _process_cohort(
    sdk: "AtriumSDK",
    cohort: CohortInput,
    measure_id: int,
    request: AggregateStatisticsRequest,
    request_id: str,
    or_window: OrWindow | None = None,
    or_spec: WindowSpec | None = None,
    or_label_source: ORLabelSource | None = None,
) -> CohortStatistics:
    """Process one cohort through the full pipeline and return its statistics."""
    cohort_id = cohort.id
    patient_results: list[PatientResult] = []
    exclusions: list[ExclusionRecord] = []

    value_range = resolve_value_range(
        cohort, request.measure.measure_tag, request.value_range, request_id
    )

    # Step 3a — resolve MRN → patient_id
    mrn_to_pid = _resolve_patient_ids(sdk, cohort, request_id, exclusions)
    n_patients = len(mrn_to_pid)
    # One mapping lookup for the whole cohort; step 3b anchors from it.
    device_mappings = fetch_device_mappings(sdk, list(mrn_to_pid.values()))

    if or_spec is not None:
        return _process_or_cohort(
            sdk=sdk,
            cohort=cohort,
            measure_id=measure_id,
            request=request,
            request_id=request_id,
            mrn_to_pid=mrn_to_pid,
            device_mappings=device_mappings,
            value_range=value_range,
            exclusions=exclusions,
            or_window=or_window,
            spec=or_spec,
            label_source=or_label_source,
        )

    # Each (patient, admission) pair is one entry in the pipeline.
    n_visits = sum(
        len(p.admissions) for p in cohort.patients if p.mrn in mrn_to_pid
    )

    _LOGGER.debug(
        "[%s] Cohort %s: %d/%d MRNs resolved → %d admission entries to process.",
        request_id, cohort_id, n_patients, len(cohort.patients), n_visits,
    )

    for patient in cohort.patients:
        mrn = patient.mrn
        patient_id = mrn_to_pid.get(mrn)
        if patient_id is None:
            continue

        if len(patient.admissions) > 1:
            _LOGGER.debug(
                "[%s] Cohort %s: mrn=%s has %d admissions — each processed as a distinct entry.",
                request_id, cohort_id, mrn, len(patient.admissions),
            )

        for admission in patient.admissions:
            admission_ns = admission.admission_ns

            # Step 3b — anchor the window at the first device mapping in this
            # admission with data for the measure, then bound it
            anchor = resolve_window_anchor(
                sdk=sdk,
                measure_id=measure_id,
                patient_id=patient_id,
                admission=admission,
                mappings=device_mappings.get(patient_id, []),
                observation_window=request.observation_window,
            )
            if anchor is None:
                _LOGGER.debug(
                    "[%s] Statistics — cohort %s: patient_id=%s admission_ns=%s "
                    "no device mapping in the admission with data",
                    request_id, cohort_id, patient_id, admission_ns,
                )
                exclusions.append(_make_exclusion(
                    request_id=request_id,
                    cohort_id=cohort_id,
                    mrn=mrn,
                    patient_id=patient_id,
                    reason=ExclusionReason.NO_DEVICE_DATA,
                    admission_ns=admission_ns,
                ))
                continue
            anchor_ns, anchor_device_id = anchor
            _LOGGER.debug(
                "[%s] Statistics — cohort %s: patient_id=%s admission_ns=%s "
                "anchor_ns=%s device_id=%s",
                request_id, cohort_id, patient_id, admission_ns, anchor_ns,
                anchor_device_id,
            )

            window = compute_observation_window(
                anchor_ns, admission, request.observation_window
            )
            if window is None:
                exclusions.append(_make_exclusion(
                    request_id=request_id,
                    cohort_id=cohort_id,
                    mrn=mrn,
                    patient_id=patient_id,
                    reason=ExclusionReason.MISSING_DISCHARGE_TIME,
                    admission_ns=admission_ns,
                ))
                continue
            window_start_ns, window_end_ns = window

            # Step 3c — availability check
            interval_arr = sdk.get_interval_array(
                measure_id=measure_id,
                patient_id=patient_id,
                start=window_start_ns,
                end=window_end_ns,
            )

            if interval_arr is None or len(interval_arr) == 0:
                covered_ns = 0
            else:
                covered_ns = int(np.sum(interval_arr[:, 1] - interval_arr[:, 0]))

            observation_window_ns = window_end_ns - window_start_ns
            availability = covered_ns / observation_window_ns

            # Logged for every entry, pass or fail: an entry with no data stops
            # here, before get_data is ever called.
            _LOGGER.debug(
                "[%s] Statistics get_interval_array measure_id=%s patient_id=%s "
                "window=[%s, %s] n_intervals=%s covered_ns=%s availability=%.4f",
                request_id, measure_id, patient_id, window_start_ns, window_end_ns,
                "None" if interval_arr is None else len(interval_arr),
                covered_ns, availability,
            )

            if availability < request.availability_threshold:
                exclusions.append(_make_exclusion(
                    request_id=request_id,
                    cohort_id=cohort_id,
                    mrn=mrn,
                    patient_id=patient_id,
                    reason=ExclusionReason.BELOW_AVAILABILITY_THRESHOLD,
                    admission_ns=admission_ns,
                    window=(window_start_ns, window_end_ns),
                    availability=availability,
                ))
                continue

            # Step 3d — value extraction, value-range filtering, and per-entry mean
            mean, reason, post_filter_availability = _extract_patient_mean(
                sdk=sdk,
                measure_id=measure_id,
                patient_id=patient_id,
                window_start_ns=window_start_ns,
                window_end_ns=window_end_ns,
                value_range=value_range,
                availability_threshold=request.availability_threshold,
            )
            if reason is not None:
                exclusions.append(_make_exclusion(
                    request_id=request_id,
                    cohort_id=cohort_id,
                    mrn=mrn,
                    patient_id=patient_id,
                    reason=reason,
                    admission_ns=admission_ns,
                    window=(window_start_ns, window_end_ns),
                    availability=post_filter_availability,
                ))
                continue

            # Demographics are only worth fetching for entries that survived the
            # filters, since they exist purely to populate the results table.
            sex, age_months = fetch_demographics(
                sdk=sdk,
                patient_id=patient_id,
                mrn=mrn,
                admission_ns=admission_ns,
                request_id=request_id,
            )

            patient_results.append(
                PatientResult(
                    mrn=mrn,
                    admission_ns=admission_ns,
                    mean=mean,
                    sex=sex,
                    age_months=age_months,
                    # Carried through from the resolver rather than re-queried:
                    # the encounter → unit join already happened upstream.
                    location=admission.location,
                )
            )
            _LOGGER.debug(
                "[%s] Statistics — cohort %s: patient_id=%s admission_ns=%s "
                "INCLUDED mean=%.4f",
                request_id, cohort_id, patient_id, admission_ns, mean,
            )

    n_excluded = len(exclusions)
    _LOGGER.debug(
        "[%s] Cohort %s: %d included, %d excluded of %d entries (%d distinct patients).",
        request_id, cohort_id, len(patient_results), n_excluded, n_visits, n_patients,
    )

    return CohortStatistics(
        cohort_id=cohort_id,
        n_patients=n_patients,
        n_visits=n_visits,
        n_included=len(patient_results),
        n_excluded=n_excluded,
        patient_results=patient_results,
        exclusions=exclusions,
    )


# ---------------------------------------------------------------------------
# OR-event cohorts
# ---------------------------------------------------------------------------

#: Case-level OR exclusions -> the response's exclusion reasons.
_OR_REASONS: dict[ORExclusionReason, ExclusionReason] = {
    ORExclusionReason.EVENT_ABSENT: ExclusionReason.OR_EVENT_ABSENT,
    ORExclusionReason.ANCHOR_INFERRED: ExclusionReason.OR_ANCHOR_INFERRED,
    ORExclusionReason.SPAN_OUT_OF_ORDER: ExclusionReason.OR_SPAN_OUT_OF_ORDER,
    ORExclusionReason.WINDOW_TRUNCATED: ExclusionReason.OR_WINDOW_TRUNCATED,
    ORExclusionReason.OPEN_ENCOUNTER: ExclusionReason.OR_OPEN_ENCOUNTER,
}


def _or_window_spec(
    or_window: OrWindow, observation_window: int | str
) -> WindowSpec:
    """Translate an ``or_window`` into an ``or_events`` spec."""
    if or_window.anchor_event is not None:
        return AnchorWindow(or_window.anchor_event, observation_window)
    return SpanWindow(or_window.from_event, or_window.to_event)


def _admission_for_case(case: ORCase, admissions: list[Admission]) -> Admission | None:
    """The cohort admission whose stay overlaps this OR case, if any.

    A case outside every admission falls outside the cohort's date range or
    location filter and is not an entry of this cohort.
    """
    for admission in admissions:
        if case.encounter_end_ns is not None and case.encounter_end_ns <= admission.admission_ns:
            continue
        if admission.discharge_ns is not None and case.encounter_start_ns >= admission.discharge_ns:
            continue
        return admission
    return None


def _process_or_cohort(
    sdk: "AtriumSDK",
    cohort: CohortInput,
    measure_id: int,
    request: AggregateStatisticsRequest,
    request_id: str,
    mrn_to_pid: dict[str, int],
    device_mappings: dict[int, list[tuple[int, int, int | None]]],
    value_range: ValueRange | None,
    exclusions: list[ExclusionRecord],
    or_window: OrWindow,
    spec: WindowSpec,
    label_source: ORLabelSource,
) -> CohortStatistics:
    """Statistics for a cohort whose windows are anchored on OR events.

    Each entry is one OR case — a ``device_patient`` stay on an OR device
    holding OR labels — attached to the cohort admission it overlaps. An
    admission with no OR case is one entry, excluded as ``or_event_absent``.
    Windows come from :func:`~atriumdb_dashboard.or_events.resolve_or_windows`
    (clipped to the stay), then pass through the same availability gate and
    value extraction as admission-anchored entries.
    """
    cohort_id = cohort.id
    patient_results: list[PatientResult] = []

    patients = {
        mrn_to_pid[p.mrn]: p for p in cohort.patients if p.mrn in mrn_to_pid
    }
    all_admissions = [a for p in patients.values() for a in p.admissions]

    if all_admissions:
        now_ns = time.time_ns()
        fetch_start = min(a.admission_ns for a in all_admissions)
        fetch_end = max(
            a.discharge_ns if a.discharge_ns is not None else now_ns
            for a in all_admissions
        )
        included, excluded_cases, unplaced = resolve_or_windows(
            label_source,
            device_mappings,
            list(patients),
            fetch_start,
            fetch_end,
            spec,
            include_inferred=or_window.include_inferred,
            min_window_fraction=or_window.min_window_fraction,
        )
    else:
        included, excluded_cases, unplaced = [], [], []

    for lab in unplaced:
        # No MRN-level entry to attach these to; logged for audit only.
        _EXCLUSION_LOGGER.warning(
            "[%s] [OR LABEL UNPLACED] cohort_id=%s label=%s device_id=%s "
            "patient_id=%s start_ns=%s reason=%s",
            request_id, cohort_id, lab.label.label_name, lab.label.device_id,
            lab.label.patient_id, lab.label.start_ns, lab.reason.value,
        )

    outcomes: list[tuple[ORCase, ORWindow | ExclusionReason]] = [
        (case, window) for case, window in included
    ] + [
        (case, _OR_REASONS[result.reason]) for case, result in excluded_cases
    ]
    outcomes.sort(key=lambda item: item[0].key)

    n_visits = 0
    admissions_with_case: set[tuple[int, int]] = set()

    for case, outcome in outcomes:
        patient = patients[case.patient_id]
        admission = _admission_for_case(case, patient.admissions)
        if admission is None:
            continue
        n_visits += 1
        admissions_with_case.add((case.patient_id, admission.admission_ns))
        mrn = patient.mrn
        patient_id = case.patient_id

        if isinstance(outcome, ExclusionReason):
            exclusions.append(_make_exclusion(
                request_id=request_id,
                cohort_id=cohort_id,
                mrn=mrn,
                patient_id=patient_id,
                reason=outcome,
                admission_ns=admission.admission_ns,
            ))
            continue

        window = outcome
        mean, reason, availability = _measure_window(
            sdk, measure_id, patient_id, window.start_ns, window.end_ns,
            value_range, request.availability_threshold, request_id,
        )
        if reason is not None:
            exclusions.append(_make_exclusion(
                request_id=request_id,
                cohort_id=cohort_id,
                mrn=mrn,
                patient_id=patient_id,
                reason=reason,
                admission_ns=admission.admission_ns,
                window=(window.start_ns, window.end_ns),
                availability=availability,
            ))
            continue

        sex, age_months = fetch_demographics(
            sdk=sdk,
            patient_id=patient_id,
            mrn=mrn,
            admission_ns=admission.admission_ns,
            request_id=request_id,
        )
        patient_results.append(PatientResult(
            mrn=mrn,
            admission_ns=admission.admission_ns,
            mean=mean,
            sex=sex,
            age_months=age_months,
            location=admission.location,
            or_case=OrCaseInfo(
                device_id=case.device_id,
                encounter_start_ns=case.encounter_start_ns,
                window_start_ns=window.start_ns,
                window_end_ns=window.end_ns,
                requested_ns=window.requested_ns,
                truncated=window.truncated,
                boundaries_observed=[b.observed for b in window.boundaries],
            ),
        ))

    for patient_id, patient in patients.items():
        for admission in patient.admissions:
            if (patient_id, admission.admission_ns) in admissions_with_case:
                continue
            n_visits += 1
            exclusions.append(_make_exclusion(
                request_id=request_id,
                cohort_id=cohort_id,
                mrn=patient.mrn,
                patient_id=patient_id,
                reason=ExclusionReason.OR_EVENT_ABSENT,
                admission_ns=admission.admission_ns,
            ))

    _LOGGER.debug(
        "[%s] Cohort %s (OR): %d included, %d excluded of %d entries (%d distinct patients).",
        request_id, cohort_id, len(patient_results), len(exclusions), n_visits,
        len(mrn_to_pid),
    )
    return CohortStatistics(
        cohort_id=cohort_id,
        n_patients=len(mrn_to_pid),
        n_visits=n_visits,
        n_included=len(patient_results),
        n_excluded=len(exclusions),
        patient_results=patient_results,
        exclusions=exclusions,
    )


def _measure_window(
    sdk: "AtriumSDK",
    measure_id: int,
    patient_id: int,
    window_start_ns: int,
    window_end_ns: int,
    value_range: ValueRange | None,
    availability_threshold: float,
    request_id: str,
) -> tuple[float | None, ExclusionReason | None, float | None]:
    """Stages 3c + 3d over one already-resolved window.

    Same availability gate and value extraction the admission path applies
    inline; returns ``(mean, None, None)`` or ``(None, reason, availability)``.
    """
    interval_arr = sdk.get_interval_array(
        measure_id=measure_id,
        patient_id=patient_id,
        start=window_start_ns,
        end=window_end_ns,
    )
    if interval_arr is None or len(interval_arr) == 0:
        covered_ns = 0
    else:
        covered_ns = int(np.sum(interval_arr[:, 1] - interval_arr[:, 0]))
    availability = covered_ns / (window_end_ns - window_start_ns)
    _LOGGER.debug(
        "[%s] Statistics (OR) get_interval_array measure_id=%s patient_id=%s "
        "window=[%s, %s] covered_ns=%s availability=%.4f",
        request_id, measure_id, patient_id, window_start_ns, window_end_ns,
        covered_ns, availability,
    )
    if availability < availability_threshold:
        return None, ExclusionReason.BELOW_AVAILABILITY_THRESHOLD, availability

    return _extract_patient_mean(
        sdk=sdk,
        measure_id=measure_id,
        patient_id=patient_id,
        window_start_ns=window_start_ns,
        window_end_ns=window_end_ns,
        value_range=value_range,
        availability_threshold=availability_threshold,
    )


# ---------------------------------------------------------------------------
# Step 3a helper — patient ID resolution
# ---------------------------------------------------------------------------

def _resolve_patient_ids(
    sdk: "AtriumSDK",
    cohort: CohortInput,
    request_id: str,
    exclusions: list[ExclusionRecord],
) -> dict[str, int]:
    """Return {mrn: patient_id} for MRNs that resolve; append exclusions for the rest.

    The SDK loop itself is shared with the time-series endpoint
    (:func:`~atriumdb_dashboard.pipeline.resolve_patient_ids`); only the
    exclusion record it produces is S2-specific, which is why that half stays
    here. One record is appended per unresolved *patient entry*, in request
    order, so a duplicated bad MRN is reported once per occurrence.
    """
    resolved = resolve_patient_ids(sdk, cohort)
    for patient in cohort.patients:
        if patient.mrn not in resolved:
            exclusions.append(_make_exclusion(
                request_id=request_id,
                cohort_id=cohort.id,
                mrn=patient.mrn,
                reason=ExclusionReason.MRN_NOT_FOUND,
            ))
    return resolved


# ---------------------------------------------------------------------------
# Step 3d helper — value extraction
# ---------------------------------------------------------------------------

def _extract_patient_mean(
    sdk: "AtriumSDK",
    measure_id: int,
    patient_id: int,
    window_start_ns: int,
    window_end_ns: int,
    value_range: ValueRange | None,
    availability_threshold: float,
) -> tuple[float | None, ExclusionReason | None, float | None]:
    """Fetch window values, drop out-of-range samples, and return the per-entry mean.

    :return: ``(mean, None, None)`` when the entry is included, otherwise
        ``(None, reason, availability)``. ``availability`` is the recomputed
        post-filter coverage, and is set only when that recount is what dropped
        the entry.
    """
    if value_range is None:
        _, _, values = sdk.get_data(
            measure_id=measure_id,
            patient_id=patient_id,
            start_time_n=window_start_ns,
            end_time_n=window_end_ns,
        )
        if values is None:
            values = np.array([])
        values = values[usable_mask(values, None)]
        if len(values) == 0:
            return None, ExclusionReason.NO_USABLE_VALUES, None
        return float(np.mean(values)), None, None

    # Bounds are in force. Fetch the window NaN-filled so that every sample slot
    # the measure's frequency implies is represented: gaps arrive as NaN, and
    # out-of-range samples are marked absent alongside them. The usable fraction
    # of that array is the post-filter availability, which is why the check has
    # to be redone here — get_interval_array is value-blind and can only gate on
    # how much data exists, not on how much of it falls inside the bounds.
    _, values = sdk.get_data(
        measure_id=measure_id,
        patient_id=patient_id,
        start_time_n=window_start_ns,
        end_time_n=window_end_ns,
        return_nan_filled=True,
    )
    if values is None or len(values) == 0:
        return None, ExclusionReason.NO_USABLE_VALUES, None

    usable = usable_mask(values, value_range)

    availability = float(np.count_nonzero(usable)) / len(values)
    if availability < availability_threshold:
        return None, ExclusionReason.BELOW_AVAILABILITY_THRESHOLD, availability

    in_range = values[usable]
    if in_range.size == 0:
        return None, ExclusionReason.NO_USABLE_VALUES, None

    return float(np.mean(in_range)), None, None


# ---------------------------------------------------------------------------
# Exclusion record construction + logging
# ---------------------------------------------------------------------------

def _make_exclusion(
    request_id: str,
    cohort_id: int,
    mrn: str,
    reason: ExclusionReason,
    admission_ns: int | None = None,
    window: tuple[int, int] | None = None,
    availability: float | None = None,
    patient_id: int | None = None,
) -> ExclusionRecord:
    """Build an ExclusionRecord, write it to the exclusions logger, and return it.

    ``patient_id`` feeds only the DEBUG trace; it is ``None`` for
    ``mrn_not_found``, where the MRN never mapped to a patient.
    """
    record = ExclusionRecord(
        mrn=mrn,
        admission_ns=admission_ns,
        reason=reason,
        window_start_ns=window[0] if window else None,
        window_end_ns=window[1] if window else None,
        availability=availability,
    )
    parts = [
        f"[{request_id}]",
        f"[EXCLUDED] cohort_id={cohort_id}",
        f"mrn={mrn}",
        f"reason={reason.value}",
    ]
    if admission_ns is not None:
        parts.append(f"admission_ns={admission_ns}")
    if window is not None:
        parts.append(f"window=[{window[0]}, {window[1]}]")
    if availability is not None:
        parts.append(f"availability={availability:.4f}")
    _EXCLUSION_LOGGER.warning("  ".join(parts))
    # Per-entry trace by patient_id, mirroring the INCLUDED line in
    # _process_cohort, so one grep shows every entry's outcome.
    _LOGGER.debug(
        "[%s] Statistics — cohort %s: patient_id=%s admission_ns=%s "
        "EXCLUDED reason=%s availability=%s",
        request_id, cohort_id, patient_id, admission_ns, reason.value,
        "None" if availability is None else f"{availability:.4f}",
    )
    return record
