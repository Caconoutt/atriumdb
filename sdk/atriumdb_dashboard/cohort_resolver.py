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

"""Direct-DB cohort resolution logic for Priority 1A and 1B.

This module contains no HTTP awareness — it always assumes the supplied SDK
instance is connected directly to the database (``metadata_connection_type``
of ``"sqlite"``, ``"mysql"``, or ``"mariadb"``). It is called:

- directly, when the SDK caller is in direct-DB mode, and
- by the FastAPI endpoint (``cohort_endpoints.py``), when a remote caller
  sends a ``POST /cohorts`` request to the dashboard server.

The public entry point is :func:`resolve_cohort`, which routes to the remote
API when the SDK is in ``"api"`` mode and otherwise to
:func:`resolve_cohorts_local`. The latter dispatches to either
:func:`_resolve_mrn_cohort` (1A) or :func:`_resolve_demographic_cohort` (1B)
depending on the request type.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from atriumdb_dashboard.locations import validate_location_codes
from atriumdb_dashboard.pipeline import age_months as completed_months
from atriumdb_dashboard.queries import (
    group_encounters_by_admission,
    query_patient_encounters,
)
from atriumdb_dashboard.schemas import (
    Admission,
    AdmissionDateRange,
    CohortDefinitionRequest,
    DemographicCohort,
    MrnCohort,
    MrnCohortResponse,
    PatientAdmission,
    ResolvedCohort,
)

if TYPE_CHECKING:
    from atriumdb import AtriumSDK

_LOGGER = logging.getLogger(__name__)


def _to_admission(record: dict) -> Admission:
    """Build the response ``Admission`` from a grouped encounter record.

    The admission and discharge times and the unit name all fall out of the
    encounter join performed during filtering, so nothing is re-queried here.
    """
    return Admission(
        admission_ns=record["admit_time_ns"],
        discharge_ns=record["discharge_time_ns"],
        location=record["unit_name"],
    )


__all__ = [
    "resolve_cohort",
    "resolve_cohorts_local",
]

# Endpoint path on the AtriumDB API server, relative to ``sdk.api_url``.
_COHORTS_ENDPOINT = "cohorts/"

# Refresh the access token if it expires within this many seconds. Mirrors the
# margin used by ``AtriumSDK._request``.
_TOKEN_REFRESH_MARGIN_S = 30


def _post_cohorts_remote(
    sdk: "AtriumSDK",
    request: CohortDefinitionRequest,
    request_id: str,
) -> MrnCohortResponse:
    """POST a cohort request to the AtriumDB API and parse the response.

    Deliberately does not use ``AtriumSDK._request``: that helper overwrites
    the header dict, so it cannot carry ``X-Request-ID``. Issuing the request
    here keeps the dashboard entirely additive — the ``atriumdb`` package
    needs no modification — at the cost of restating the token-refresh check
    and error handling that ``_request`` performs.

    :param sdk: AtriumSDK instance in ``"api"`` mode.
    :param request: The cohort definition request to send.
    :param request_id: Sent as the ``X-Request-ID`` header.
    :return: The parsed :class:`~atriumdb_dashboard.schemas.MrnCohortResponse`.
    :raises ValueError: If the API responds with a non-200 status code.
    """
    import requests

    url = f"{sdk.api_url.rstrip('/')}/{_COHORTS_ENDPOINT.lstrip('/')}"

    # Refresh the token if it is about to expire, matching ``_request``.
    if sdk.validate_token and time.time() >= sdk.token_expiry - _TOKEN_REFRESH_MARGIN_S:
        sdk._refresh_token()

    response = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {sdk.token}",
            "X-Request-ID": request_id,
        },
        json=request.model_dump(by_alias=True),
    )

    if response.status_code != 200:
        raise ValueError(
            f"API request failed with status code {response.status_code}: "
            f"{response.text} \n url: {url}"
        )

    return MrnCohortResponse.model_validate(response.json())


def resolve_cohort(
    sdk: "AtriumSDK",
    request: CohortDefinitionRequest,
    request_id: str,
) -> MrnCohortResponse:
    """Resolve a cohort definition request into validated patient lists.

    The single entry point for dashboard cohort resolution. Routes to the
    remote API when ``sdk`` is in ``"api"`` mode, and resolves in-process
    against the database otherwise.

    :param sdk: AtriumSDK instance, in either direct-DB or ``"api"`` mode.
    :param request: A
        :class:`~atriumdb_dashboard.schemas.CohortDefinitionRequest` instance
        describing the cohort type, the shared admission date range, and one
        or more cohort definitions.
    :param request_id: Correlation ID supplied by the caller, attached to
        every log message emitted while resolving this request and echoed in
        the response ``requestId`` field. Corresponds to the ``X-Request-ID``
        header in the HTTP API. Required — there is no default, and a blank
        value is rejected before any query runs so that no resolution work is
        ever performed untraceably.
    :type request_id: str
    :return: A :class:`~atriumdb_dashboard.schemas.MrnCohortResponse`
        containing one resolved ``ResolvedCohort`` per input cohort. Every
        patient in the response is confirmed to exist in AtriumDB and to have
        at least one admission record within the requested date range.
    :rtype: MrnCohortResponse
    :raises ValueError: If ``request_id`` is ``None``, empty, or blank.
    """
    if request_id is None or not str(request_id).strip():
        _LOGGER.error(
            "resolve_cohort called with missing or blank request_id — "
            "every dashboard request must supply a non-empty request_id."
        )
        raise ValueError("request_id must be a non-empty string.")

    if sdk.metadata_connection_type == "api":
        return _post_cohorts_remote(sdk, request, request_id)

    return resolve_cohorts_local(sdk, request, request_id)


def resolve_cohorts_local(
    sdk: "AtriumSDK",
    request: CohortDefinitionRequest,
    request_id: str,
) -> MrnCohortResponse:
    """Resolve all cohorts in a request using direct database access.

    Dispatches each cohort to either the MRN-validation path (1A) or the
    demographic-filter path (1B) based on ``request.type``, then assembles
    the results into a :class:`~atriumdb_dashboard.schemas.MrnCohortResponse`.

    Cohorts are processed in order and results preserve that order. A cohort
    that produces zero qualifying patients is still included in the response
    with an empty ``patients`` list.

    :param sdk: AtriumSDK instance in direct-DB mode. Must have a live
        ``sql_handler`` — this function will raise if called with an API-mode
        SDK.
    :param request: Parsed request body containing the cohort definitions and
        the shared ``admissionDateRange``.
    :param request_id: Value of the ``X-Request-ID`` header, echoed back in
        the response and attached to log messages. Caller guarantees this is a
        non-empty string (validated by :func:`resolve_cohort`).
    :return: :class:`~atriumdb_dashboard.schemas.MrnCohortResponse` with one
        resolved cohort per input cohort.
    """
    resolved: list[ResolvedCohort] = []

    if request.type == "mrn":
        for cohort in request.cohorts:
            patients = _resolve_mrn_cohort(
                sdk, cohort, request.admission_date_range, request_id
            )
            resolved.append(ResolvedCohort(id=cohort.id, patients=patients))

    elif request.type == "demographic":
        for cohort in request.cohorts:
            patients = _resolve_demographic_cohort(
                sdk, cohort, request.admission_date_range, request_id
            )
            resolved.append(ResolvedCohort(id=cohort.id, patients=patients))

    return MrnCohortResponse(request_id=request_id, cohorts=resolved)


def _resolve_mrn_cohort(
    sdk: "AtriumSDK",
    cohort: MrnCohort,
    admission_date_range: AdmissionDateRange,
    request_id: str,
) -> list[PatientAdmission]:
    """Validate an explicit MRN list against AtriumDB (Priority 1A).

    The cohort is resolved row by row (:meth:`MrnCohort.resolved_entries`).
    Each row names an MRN and, optionally, its own admission window and units;
    whatever it leaves unset falls back to the cohort's ``location`` and then
    the request's ``admission_date_range``. A request with no ``entries``
    becomes one bare row per MRN, which resolves exactly as before rows
    existed: any admission in the date range, in any unit.

    Checks, logging and dropping failures at each stage:

    1. **Location check** — every unit named anywhere in the cohort must exist
       in the ``unit`` table (:func:`validate_location_codes`). An unknown
       name fails the request rather than silently dropping the rows using it.
    2. **Existence check** — does the MRN exist in the ``patient`` table?
       Uses ``sdk.get_mrn_to_patient_id_map`` which returns only found MRNs.
    3. **Admission check, per row** — the patient's admissions (grouped by
       :func:`group_encounters_by_admission`) that *start* inside the row's
       window and, when the row has a location, are in one of its units.

    Encounters are fetched in one query spanning every row's window and each
    row then picks its own admissions, so a cohort of N rows is one query, not
    N. A patient on several rows (two surgeries, say) keeps the admissions of
    all of them, each once.

    MRNs are normalised by stripping surrounding whitespace (design doc
    Assumption §5); comparison is otherwise an exact string match.

    :param sdk: AtriumSDK instance in direct-DB mode.
    :param cohort: The :class:`~atriumdb_dashboard.schemas.MrnCohort` to
        resolve.
    :param admission_date_range: Inclusive window (epoch nanoseconds) for rows
        that carry no window of their own.
    :param request_id: Attached to log messages to allow correlation across
        log lines for the same request.
    :return: One :class:`~atriumdb_dashboard.schemas.PatientAdmission` per
        patient with at least one matching row, its admissions sorted
        ascending. May be empty.
    :raises UnknownLocationError: If a named unit has no ``unit`` row.
    """
    # Step 0 — normalise each row and fill in its fallbacks
    rows: list[tuple[str, AdmissionDateRange, list[str] | None]] = [
        (
            entry.mrn.strip(),
            entry.admission_window or admission_date_range,
            entry.location if entry.location is not None else cohort.location,
        )
        for entry in cohort.resolved_entries()
    ]

    # Step 1 — every unit the cohort names must exist
    named_units = list(dict.fromkeys(u for _, _, units in rows if units for u in units))
    validate_location_codes(sdk, named_units or None)

    # Step 2 — existence check
    mrn_input = list(dict.fromkeys(mrn for mrn, _, _ in rows))
    mrn_to_pid: dict[str, int] = sdk.get_mrn_to_patient_id_map(mrn_list=mrn_input)

    unrecognised = [m for m in mrn_input if m not in mrn_to_pid]
    if unrecognised:
        _LOGGER.warning(
            "[%s] MRN Cohort Definition — cohort %r: MRNs not found in AtriumDB: %s",
            request_id,
            cohort.id,
            unrecognised,
        )

    known_rows = [row for row in rows if row[0] in mrn_to_pid]
    if not known_rows:
        _LOGGER.debug(
            "[%s] MRN Cohort Definition — cohort %r: included patient_ids=[]; "
            "excluded no_admission_in_range patient_ids=[]; not_found_count=%s",
            request_id,
            cohort.id,
            len(unrecognised),
        )
        return []

    # Step 3 — one query over the span of every row's window; no location
    # filter in SQL, since rows may name different units
    patient_id_to_mrn = {mrn_to_pid[m]: m for m, _, _ in known_rows}
    encounter_rows = query_patient_encounters(
        sdk,
        patient_id_list=list(patient_id_to_mrn),
        admit_start_ns=min(window.start for _, window, _ in known_rows),
        admit_end_ns=max(window.end for _, window, _ in known_rows),
    )
    admissions_by_patient: dict[int, list[tuple[tuple, dict]]] = {}
    for key, record in group_encounters_by_admission(encounter_rows).items():
        admissions_by_patient.setdefault(record["patient_id"], []).append((key, record))

    # Each row picks its own admissions. Keyed by the grouping key so an
    # admission matched by two rows is reported once.
    patient_admissions: dict[int, dict[tuple, Admission]] = {}
    unmatched: list[tuple[str, AdmissionDateRange, list[str] | None]] = []
    for mrn, window, units in known_rows:
        pid = mrn_to_pid[mrn]
        matched = [
            (key, record)
            for key, record in admissions_by_patient.get(pid, [])
            if window.start <= record["admit_time_ns"] <= window.end
            and (units is None or record["unit_name"] in units)
        ]
        if not matched:
            unmatched.append((mrn, window, units))
            continue
        chosen = patient_admissions.setdefault(pid, {})
        for key, record in matched:
            chosen[key] = _to_admission(record)

    if unmatched:
        _LOGGER.warning(
            "[%s] MRN Cohort Definition — cohort %r: %d row(s) matched no "
            "admission (mrn, window, units): %s",
            request_id,
            cohort.id,
            len(unmatched),
            [(m, w.start, w.end, u) for m, w, u in unmatched],
        )

    # Logged by patient_id so the trace can be matched against the
    # time-series debug lines without exposing MRNs. Unrecognised MRNs have no
    # patient row, hence no patient_id, so only their count is recorded.
    if _LOGGER.isEnabledFor(logging.DEBUG):
        unmatched_pids = {mrn_to_pid[m] for m, _, _ in unmatched} - set(patient_admissions)
        _LOGGER.debug(
            "[%s] MRN Cohort Definition — cohort %r: included patient_ids=%s; "
            "excluded no_admission_in_range patient_ids=%s; not_found_count=%s",
            request_id,
            cohort.id,
            sorted(patient_admissions),
            sorted(unmatched_pids),
            len(unrecognised),
        )

    return [
        PatientAdmission(
            mrn=patient_id_to_mrn[pid],
            admissions=sorted(chosen.values(), key=lambda a: a.admission_ns),
        )
        for pid, chosen in patient_admissions.items()
    ]


def _resolve_demographic_cohort(
    sdk: "AtriumSDK",
    cohort: DemographicCohort,
    admission_date_range: AdmissionDateRange,
    request_id: str,
) -> list[PatientAdmission]:
    """Resolve a demographic cohort filter to a validated patient list (Priority 1B).

    Applies three stages:

    **Stage 1 — Location + date filter (SQL)**
        Validates ``location`` against the ``unit`` table via
        :func:`~atriumdb_dashboard.locations.validate_location_codes`, then
        calls :func:`~atriumdb_dashboard.queries.query_patient_encounters`
        with ``locations`` and ``admissionDateRange``. Collapses rows to
        per-admission records via
        :func:`~atriumdb_dashboard.queries.group_encounters_by_admission`.
        All qualifying admissions per patient are retained — not just the earliest.

    **Stage 2 — Demographics fetch (SQL)**
        Calls ``sdk.sql_handler.select_all_patients_in_list`` with the
        candidate patient IDs from Stage 1. Returns ``(id, mrn, gender, dob,
        ...)`` tuples (column order from ``maria_handler.py:703``).

    **Stage 3 — Age and sex filters (Python)**
        Sex is a patient-level filter applied once per patient. Age is
        evaluated per visit at each visit's ``admit_time_ns`` (not the current
        date), in completed calendar months (:func:`~atriumdb_dashboard.pipeline.age_months`,
        the same calculation that reports ``age_months``), and
        must fall in ``[band.start_months, band.end_months)`` for some band.

        Only visits where the age filter passes are included in the patient's
        ``admissions`` list. Patients with ``dob = None`` are excluded from
        all visits when an age filter is supplied. Sex accepts only ``"M"``
        and ``"F"``, so a patient whose ``patient.gender`` is NULL, empty, or
        ``'U'`` is excluded whenever a sex filter is present.

    All active filters are AND-ed; within each filter the individual values
    are OR-ed (e.g. ``sex=["F","U"]`` keeps female *or* unknown patients).

    :param sdk: AtriumSDK instance in direct-DB mode.
    :param cohort: The :class:`~atriumdb_dashboard.schemas.DemographicCohort`
        containing ``age``, ``sex``, and ``location`` filters.
    :param admission_date_range: Inclusive window (epoch nanoseconds) used
        both to scope the encounter candidate pool and to anchor each
        visit's age-at-admission calculation.
    :param request_id: Attached to log messages to allow correlation across
        log lines for the same request.
    :return: List of :class:`~atriumdb_dashboard.schemas.PatientAdmission` for
        patients that passed all active filters. Each entry contains all
        qualifying visit admission timestamps (sorted ascending). May be empty
        if no patients matched.
    :raises UnknownLocationError: If a requested location has no matching
        ``unit.name`` row.
    """
    # Stage 1 — location + date filter. Locations are checked against the
    # unit table first: an unknown name would otherwise match no rows and
    # silently return a wider cohort than the caller asked for.
    validate_location_codes(sdk, cohort.location)

    encounter_rows = query_patient_encounters(
        sdk,
        locations=cohort.location,
        admit_start_ns=admission_date_range.start,
        admit_end_ns=admission_date_range.end,
    )

    admission_records = group_encounters_by_admission(encounter_rows)

    # Collect all admissions per patient — each (visit, unit) is a distinct admission
    patient_visits: dict[int, list[dict]] = {}
    for record in admission_records.values():
        patient_visits.setdefault(record["patient_id"], []).append(record)

    if not patient_visits:
        _LOGGER.debug(
            "[%s] Demographic Cohort Definition — cohort %r: included "
            "patient_ids=[]",
            request_id,
            cohort.id,
        )
        return []

    # Stage 2 — fetch demographics for the candidate patient set
    patient_rows = sdk.sql_handler.select_all_patients_in_list(
        patient_id_list=list(patient_visits.keys())
    )
    # Column order from maria_handler.py:703:
    # id, mrn, gender, dob, first_name, middle_name, last_name,
    # first_seen, last_updated, source_id, weight, height
    demographics: dict[int, dict] = {
        row[0]: {"mrn": row[1], "gender": row[2], "dob_ns": row[3]}
        for row in patient_rows
    }

    # Stage 3 — sex filter at patient level; age filter per visit
    # A patient is included if they pass sex and have at least one visit that
    # passes the age filter. All qualifying visit admissions are returned.
    surviving_patients: list[PatientAdmission] = []
    patients_without_mrn: list[int] = []
    # Collected only for the DEBUG trace below.
    included_ids: list[int] = []

    for pid, visit_list in patient_visits.items():
        demo = demographics.get(pid, {})
        mrn = demo.get("mrn")
        dob_ns = demo.get("dob_ns")

        if mrn is None:
            # Admitted in range but unusable downstream — the response is keyed
            # by MRN. Indicates incomplete patient data, so log rather than drop
            # silently.
            patients_without_mrn.append(pid)
            continue

        # Sex filter: patient-level, not visit-level. Only "M" and "F" are
        # requestable, so a patient whose gender is NULL, empty, or the "U"
        # unknown marker normalises to a value matching neither and is dropped.
        # cohort.sex is already upper-cased by DemographicCohort's validator.
        sex_ok = True
        if cohort.sex:
            gender = (demo.get("gender") or "").strip().upper()
            sex_ok = gender in set(cohort.sex)

        if not sex_ok:
            continue

        # Age filter: evaluated per admission at each admit_time_ns
        qualifying_admissions: list[Admission] = []
        for visit in visit_list:
            admit_time_ns = visit["admit_time_ns"]
            age_ok = True
            if cohort.age:
                if dob_ns is None:
                    age_ok = False  # unknown dob — cannot verify age
                else:
                    age_months = completed_months(dob_ns, admit_time_ns)
                    # Half-open [start, end): a patient on the birthday that
                    # reaches end_months has aged out of the band. None is a
                    # dob after the admission — an inconsistent record.
                    age_ok = age_months is not None and any(
                        band.start_months <= age_months < band.end_months
                        for band in cohort.age
                    )
            if age_ok:
                qualifying_admissions.append(_to_admission(visit))

        if qualifying_admissions:
            included_ids.append(pid)
            surviving_patients.append(
                PatientAdmission(
                    mrn=str(mrn),
                    admissions=sorted(qualifying_admissions, key=lambda a: a.admission_ns),
                )
            )

    if patients_without_mrn:
        _LOGGER.warning(
            "[%s] Demographic Cohort Definition — cohort %r: patient_ids "
            "admitted in range but with no MRN on record, excluded: %s",
            request_id,
            cohort.id,
            patients_without_mrn,
        )

    # Logged by patient_id rather than MRN, matching the MRN-cohort trace.
    if _LOGGER.isEnabledFor(logging.DEBUG):
        _LOGGER.debug(
            "[%s] Demographic Cohort Definition — cohort %r: included "
            "patient_ids=%s",
            request_id,
            cohort.id,
            sorted(included_ids),
        )

    return surviving_patients
