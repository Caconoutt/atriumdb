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

"""OR events: turn AtriumDB labels into per-case observation windows.

OR events (anaesthesia, surgery, ...) are stored as AtriumDB labels: one named
start-to-end interval on an OR device, under the ``OR_Event`` parent name. This
module is the source-agnostic core of the OR feature. It does three things:

1. **Read** OR labels for a set of patients (:class:`SdkLabelSource`, or
   :class:`InMemoryLabelSource` for tests and mocks).
2. **Group** them into surgical cases (:func:`build_cases`). A case is one
   ``device_patient`` mapping on the device the labels were recorded on.
3. **Resolve** a cohort's window spec into one window per case
   (:func:`resolve_or_window`). Windows are always clipped to the case's
   mapping, so a long window never reaches the next patient on the same OR
   monitor.

Every boundary carries whether it was observed in the OR feed or inferred at
ingest from the encounter boundary. That status comes from the label source
(:data:`SOURCE_BOUNDARY_STATUS`). By default a window anchored on an inferred
boundary is excluded rather than silently measured from the encounter edge.

**Placeholders.** The OR data has not been delivered to AtriumDB yet, so the
label names in :data:`OR_EVENT_CATALOGUE` and the source names are placeholders
agreed with the AtriumDB team. When the real data dictionary arrives, changing
them is an edit to these two tables only.

Nothing here touches waveform payloads. Value extraction reuses the existing
statistics / time-series pipeline once a window is resolved.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Iterable, Literal, Protocol, Union

if TYPE_CHECKING:
    from atriumdb import AtriumSDK

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Contract with the AtriumDB ingest (placeholders until the OR data arrives)
# ---------------------------------------------------------------------------

#: Parent label name. ``get_labels(name_list=[OR_EVENT_ROOT])`` returns every
#: OR event through ``include_descendants``.
OR_EVENT_ROOT = "OR_Event"

#: Both ends came straight from the OR feed.
SOURCE_OBSERVED = "epc_or"
#: Start closed at ingest from the encounter start; end observed.
SOURCE_INFERRED_START = "epc_or_inferred_start"
#: End closed at ingest from the encounter end; start observed.
SOURCE_INFERRED_END = "epc_or_inferred_end"
#: Hand-made labels for end-to-end tests on a dev dataset. Must never exist in
#: the served dataset; :class:`SdkLabelSource` drops them unless told otherwise.
SOURCE_SYNTHETIC = "synthetic_test"

#: ``label_source`` -> ``(start_observed, end_observed)``.
SOURCE_BOUNDARY_STATUS: dict[str, tuple[bool, bool]] = {
    SOURCE_OBSERVED: (True, True),
    SOURCE_INFERRED_START: (False, True),
    SOURCE_INFERRED_END: (True, False),
    SOURCE_SYNTHETIC: (True, True),
}


class Edge(str, Enum):
    """Which end of a label interval an event key refers to."""

    START = "start"
    END = "end"


@dataclass(frozen=True)
class EventRef:
    """One end of one label: what a dashboard event key resolves to."""

    label_name: str
    edge: Edge


#: Stable dashboard event key -> the label end it reads. The client only ever
#: sees the keys; label names stay server-side. Placeholder names (see module
#: docstring). Events the OR data may add later (intubation, procedure,
#: in-room / out-of-room) are new rows here.
#:
#: Listed in the order the events happen in a case: the query builder orders
#: a two-event span by this list, so "surgery end + surgery start" still
#: means start -> end. Keep new rows in chronological position.
OR_EVENT_CATALOGUE: dict[str, EventRef] = {
    "ANES_START": EventRef("Anaesthesia", Edge.START),
    "SURG_START": EventRef("Surgery", Edge.START),
    "SURG_END": EventRef("Surgery", Edge.END),
    "ANES_END": EventRef("Anaesthesia", Edge.END),
}


#: Display names for the event buttons, keyed like the catalogue.
OR_EVENT_DISPLAY: dict[str, str] = {
    "ANES_START": "Anaesthesia start",
    "ANES_END": "Anaesthesia end",
    "SURG_START": "Surgery start",
    "SURG_END": "Surgery end",
}


def list_or_events(
    sdk: "AtriumSDK | None" = None,
    catalogue: dict[str, EventRef] = OR_EVENT_CATALOGUE,
) -> dict:
    """The event list behind ``GET /cohorts/or-events``.

    ``available`` says whether the dataset has any OR vocabulary at all, so
    the UI can explain an empty OR query instead of showing zero results.
    Label names stay server-side: the client gets keys and display names only.

    :param sdk: AtriumSDK in direct-DB mode; ``None`` skips the dataset check.
    :return: ``{"available": bool | None, "events": [{"key", "label", "edge"}]}``.
    """
    available = None
    if sdk is not None:
        available = sdk.get_label_name_id(OR_EVENT_ROOT) is not None
    return {
        "available": available,
        "events": [
            {
                "key": key,
                "label": OR_EVENT_DISPLAY.get(key, key),
                "edge": ref.edge.value,
            }
            for key, ref in catalogue.items()
        ],
    }


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ORLabel:
    """One OR label row, reduced to the fields the OR pipeline uses.

    :param label_name: The specific event name, e.g. ``"Surgery"``.
    :param device_id: The OR device the label hangs off.
    :param patient_id: Resolved by AtriumDB at read time; ``None`` when the
        label is not fully contained in a ``device_patient`` row.
    :param start_ns: Interval start, epoch nanoseconds.
    :param end_ns: Interval end, epoch nanoseconds. Equal to ``start_ns`` for
        an instant.
    :param source: The ``label_source`` name.
    """

    label_name: str
    device_id: int
    patient_id: int | None
    start_ns: int
    end_ns: int
    source: str

    @classmethod
    def from_sdk_row(cls, row: dict) -> "ORLabel":
        """Build from one dict returned by ``AtriumSDK.get_labels``."""
        patient_id = row.get("patient_id")
        return cls(
            label_name=row["label_name"],
            device_id=int(row["device_id"]),
            patient_id=None if patient_id is None else int(patient_id),
            start_ns=int(row["start_time_n"]),
            end_ns=int(row["end_time_n"]),
            source=row.get("label_source") or "",
        )


@dataclass(frozen=True)
class Boundary:
    """One end of an event: its time and whether the OR feed recorded it."""

    time_ns: int
    observed: bool


@dataclass(frozen=True)
class EventInterval:
    """One event in a case, with the observed/inferred status of each end."""

    label_name: str
    start: Boundary
    end: Boundary
    source: str

    def boundary(self, edge: Edge) -> Boundary:
        return self.start if edge is Edge.START else self.end


@dataclass
class ORCase:
    """One surgical case: a ``device_patient`` mapping holding OR labels.

    :param patient_id: The patient.
    :param device_id: The OR device.
    :param encounter_start_ns: Mapping start; no window starts before it.
    :param encounter_end_ns: Mapping end; no window ends after it. ``None``
        for a mapping that is still open.
    :param events: Label name -> its first occurrence in this case.
    :param repeats: Label name -> how many later occurrences were set aside.
    """

    patient_id: int
    device_id: int
    encounter_start_ns: int
    encounter_end_ns: int | None
    events: dict[str, EventInterval] = field(default_factory=dict)
    repeats: dict[str, int] = field(default_factory=dict)

    @property
    def key(self) -> tuple[int, int, int]:
        """Stable case identifier: ``(patient_id, device_id, encounter_start_ns)``."""
        return self.patient_id, self.device_id, self.encounter_start_ns


class ORExclusionReason(str, Enum):
    """Why a label or a case produced no window."""

    #: The label is not contained in any ``device_patient`` row, so AtriumDB
    #: could not attach a patient to it.
    PATIENT_UNRESOLVED = "patient_unresolved"
    #: The label has a patient but no mapping on its own device contains it.
    NO_ENCOUNTER = "no_encounter"
    #: The case has no occurrence of a requested event.
    EVENT_ABSENT = "event_absent"
    #: A requested boundary was inferred at ingest, and inferred boundaries
    #: were not requested.
    ANCHOR_INFERRED = "anchor_inferred"
    #: A span's ``to`` boundary does not come after its ``from`` boundary.
    SPAN_OUT_OF_ORDER = "span_out_of_order"
    #: Clipping to the encounter left less of the requested window than the
    #: minimum fraction.
    WINDOW_TRUNCATED = "window_truncated"
    #: ``"all_time"`` was requested but the encounter is still open.
    OPEN_ENCOUNTER = "open_encounter"


@dataclass(frozen=True)
class LabelExclusion:
    """A label that could not be placed in a case."""

    label: ORLabel
    reason: ORExclusionReason


@dataclass(frozen=True)
class AnchorWindow:
    """A window of ``duration_ns`` after one event boundary.

    ``duration_ns = "all_time"`` runs from the boundary to the encounter end.
    """

    event: str
    duration_ns: Union[int, Literal["all_time"]]


@dataclass(frozen=True)
class SpanWindow:
    """The span between two event boundaries, e.g. surgery start to end."""

    from_event: str
    to_event: str


WindowSpec = Union[AnchorWindow, SpanWindow]


@dataclass(frozen=True)
class ORWindow:
    """A resolved window for one case.

    :param start_ns: Window start after clipping.
    :param end_ns: Window end after clipping.
    :param requested_ns: Length asked for before clipping, or ``None`` when
        the request had no fixed length (a span, or ``"all_time"``).
    :param truncated: ``True`` when clipping to the encounter shortened it.
    :param boundaries: The boundaries the window was built from, in order, so
        the results table can show each one's observed/inferred status.
    """

    start_ns: int
    end_ns: int
    requested_ns: int | None
    truncated: bool
    boundaries: tuple[Boundary, ...]

    @property
    def covered_ns(self) -> int:
        return self.end_ns - self.start_ns

    @property
    def covered_fraction(self) -> float | None:
        """Share of the requested length the window kept; ``None`` if unfixed."""
        if self.requested_ns is None:
            return None
        return self.covered_ns / self.requested_ns


@dataclass(frozen=True)
class ORWindowExclusion:
    """A case that produced no window, with the reason."""

    reason: ORExclusionReason
    detail: str = ""


# ---------------------------------------------------------------------------
# Reading labels
# ---------------------------------------------------------------------------

class ORLabelSource(Protocol):
    """Anything that can return OR labels for a set of patients."""

    def fetch(
        self, patient_ids: list[int], start_ns: int, end_ns: int
    ) -> list[ORLabel]:
        ...


#: ``get_labels`` errors that mean "no OR events here", not a bad request.
_EMPTY_RESULT_MESSAGES = ("not found in the database", "No labels found")


class SdkLabelSource:
    """Reads OR labels through a local (direct-DB) ``AtriumSDK``.

    Local mode is required: over the REST API, ``label_source_list`` is dropped
    and ``Label.mrn`` is mistyped (see the OR labels design doc). Source
    filtering happens here, on each returned row, so it does not depend on
    the server honouring it.

    :param sdk: AtriumSDK in direct-DB mode.
    :param page_size: Rows per ``get_labels`` call.
    :param exclude_sources: Label sources to drop. Defaults to the synthetic
        test source, so dev-only labels can never reach a result.
    """

    def __init__(
        self,
        sdk: "AtriumSDK",
        page_size: int = 1000,
        exclude_sources: Iterable[str] = (SOURCE_SYNTHETIC,),
    ):
        self.sdk = sdk
        self.page_size = page_size
        self.exclude_sources = frozenset(exclude_sources)

    def fetch(
        self, patient_ids: list[int], start_ns: int, end_ns: int
    ) -> list[ORLabel]:
        """Return the OR labels of these patients overlapping ``[start_ns, end_ns]``.

        Returns ``[]`` when there are no matching labels, including when the
        dataset has no ``OR_Event`` vocabulary at all (no OR data ingested).
        """
        # An empty list would reach the SDK as "no patient filter" and return
        # every OR label in the dataset.
        if not patient_ids:
            return []

        rows: list[dict] = []
        offset = 0
        while True:
            try:
                batch = self.sdk.get_labels(
                    name_list=[OR_EVENT_ROOT],
                    patient_id_list=list(patient_ids),
                    start_time=start_ns,
                    end_time=end_ns,
                    time_units="ns",
                    include_descendants=True,
                    limit=self.page_size,
                    offset=offset,
                )
            except ValueError as exc:
                if any(msg in str(exc) for msg in _EMPTY_RESULT_MESSAGES):
                    _LOGGER.debug("OR labels: none found (%s)", exc)
                    break
                raise
            rows.extend(batch or [])
            if not batch or len(batch) < self.page_size:
                break
            offset += self.page_size

        labels = [ORLabel.from_sdk_row(row) for row in rows]
        return [lab for lab in labels if lab.source not in self.exclude_sources]


class InMemoryLabelSource:
    """A fixed list of labels, filtered the way :class:`SdkLabelSource` filters.

    Used by tests, and as the mock behind the dashboard until real OR labels
    exist.
    """

    def __init__(
        self,
        labels: Iterable[ORLabel],
        exclude_sources: Iterable[str] = (SOURCE_SYNTHETIC,),
    ):
        self.labels = list(labels)
        self.exclude_sources = frozenset(exclude_sources)

    def fetch(
        self, patient_ids: list[int], start_ns: int, end_ns: int
    ) -> list[ORLabel]:
        wanted = set(patient_ids)
        return [
            lab for lab in self.labels
            if lab.patient_id in wanted
            and lab.start_ns <= end_ns
            and lab.end_ns >= start_ns
            and lab.source not in self.exclude_sources
        ]


# ---------------------------------------------------------------------------
# Labels -> cases
# ---------------------------------------------------------------------------

def boundary_status(source: str) -> tuple[bool, bool]:
    """Return ``(start_observed, end_observed)`` for a label source.

    An unknown source is treated as fully inferred: a timestamp of unknown
    provenance is never used as an anchor unless inferred boundaries were
    asked for.
    """
    status = SOURCE_BOUNDARY_STATUS.get(source)
    if status is None:
        _LOGGER.warning(
            "OR label source %r is not in SOURCE_BOUNDARY_STATUS; "
            "treating both boundaries as inferred.", source,
        )
        return False, False
    return status


def _containing_mapping(
    label: ORLabel,
    mappings: list[tuple[int, int, int | None]],
) -> tuple[int, int, int | None] | None:
    """The mapping on the label's device that fully contains it, if any.

    Same containment rule AtriumDB uses to resolve the label's patient.
    """
    for mapping in mappings:
        device_id, start_ns, end_ns = mapping
        if device_id != label.device_id:
            continue
        if label.start_ns < start_ns:
            continue
        if end_ns is not None and label.end_ns > end_ns:
            continue
        return mapping
    return None


def build_cases(
    labels: Iterable[ORLabel],
    mappings: dict[int, list[tuple[int, int, int | None]]],
) -> tuple[list[ORCase], list[LabelExclusion]]:
    """Group OR labels into cases, one per containing ``device_patient`` mapping.

    :param labels: OR labels, in any order.
    :param mappings: Patient ID -> ``(device_id, start_ns, end_ns)`` rows, as
        returned by :func:`atriumdb_dashboard.pipeline.fetch_device_mappings`.
    :return: The cases, sorted by patient then encounter start, and the labels
        that could not be placed. Within a case, a repeated event keeps its
        first occurrence and the others are counted in ``ORCase.repeats``.
    """
    cases: dict[tuple[int, int, int], ORCase] = {}
    excluded: list[LabelExclusion] = []

    for label in sorted(labels, key=lambda lab: (lab.start_ns, lab.end_ns)):
        if label.patient_id is None:
            excluded.append(LabelExclusion(label, ORExclusionReason.PATIENT_UNRESOLVED))
            continue
        mapping = _containing_mapping(label, mappings.get(label.patient_id, []))
        if mapping is None:
            excluded.append(LabelExclusion(label, ORExclusionReason.NO_ENCOUNTER))
            continue

        device_id, enc_start, enc_end = mapping
        key = (label.patient_id, device_id, enc_start)
        case = cases.get(key)
        if case is None:
            case = cases[key] = ORCase(
                patient_id=label.patient_id,
                device_id=device_id,
                encounter_start_ns=enc_start,
                encounter_end_ns=enc_end,
            )

        if label.label_name in case.events:
            case.repeats[label.label_name] = case.repeats.get(label.label_name, 0) + 1
            continue

        start_observed, end_observed = boundary_status(label.source)
        case.events[label.label_name] = EventInterval(
            label_name=label.label_name,
            start=Boundary(label.start_ns, start_observed),
            end=Boundary(label.end_ns, end_observed),
            source=label.source,
        )

    ordered = sorted(cases.values(), key=lambda c: (c.patient_id, c.encounter_start_ns))
    return ordered, excluded


# ---------------------------------------------------------------------------
# Case + spec -> window
# ---------------------------------------------------------------------------

def _lookup(event_key: str, catalogue: dict[str, EventRef]) -> EventRef:
    try:
        return catalogue[event_key]
    except KeyError:
        raise ValueError(
            f"Unknown OR event '{event_key}'. Known events: {sorted(catalogue)}"
        ) from None


def _boundary(
    case: ORCase,
    event_key: str,
    catalogue: dict[str, EventRef],
    include_inferred: bool,
) -> Boundary | ORWindowExclusion:
    ref = _lookup(event_key, catalogue)
    interval = case.events.get(ref.label_name)
    if interval is None:
        return ORWindowExclusion(ORExclusionReason.EVENT_ABSENT, event_key)
    boundary = interval.boundary(ref.edge)
    if not boundary.observed and not include_inferred:
        return ORWindowExclusion(ORExclusionReason.ANCHOR_INFERRED, event_key)
    return boundary


def validate_spec(spec: WindowSpec, catalogue: dict[str, EventRef] = OR_EVENT_CATALOGUE) -> None:
    """Raise ``ValueError`` for an unknown event key or a bad duration.

    Called once per request, before any case is processed, so a client error
    is reported as a 422 rather than as every case being excluded.
    """
    if isinstance(spec, AnchorWindow):
        _lookup(spec.event, catalogue)
        if spec.duration_ns != "all_time" and (
            not isinstance(spec.duration_ns, int) or spec.duration_ns <= 0
        ):
            raise ValueError("duration_ns must be a positive integer or 'all_time'.")
    elif isinstance(spec, SpanWindow):
        _lookup(spec.from_event, catalogue)
        _lookup(spec.to_event, catalogue)
    else:
        raise ValueError(f"Unsupported OR window spec: {spec!r}")


def resolve_or_window(
    case: ORCase,
    spec: WindowSpec,
    *,
    catalogue: dict[str, EventRef] = OR_EVENT_CATALOGUE,
    include_inferred: bool = False,
    min_window_fraction: float | None = None,
) -> ORWindow | ORWindowExclusion:
    """Resolve one case's window, clipped to its encounter.

    :param case: The case, from :func:`build_cases`.
    :param spec: An :class:`AnchorWindow` or a :class:`SpanWindow`.
    :param catalogue: Event key -> label end. Defaults to the module table.
    :param include_inferred: Allow boundaries inferred at ingest as anchors.
    :param min_window_fraction: For a fixed-length anchor window, the least
        share of the requested length that must survive clipping. ``None``
        keeps any non-empty window, still marked ``truncated``.
    :return: The window, or the reason there is none.
    :raises ValueError: For an unknown event key (see :func:`validate_spec`).
    """
    enc_start = case.encounter_start_ns
    enc_end = case.encounter_end_ns

    if isinstance(spec, AnchorWindow):
        anchor = _boundary(case, spec.event, catalogue, include_inferred)
        if isinstance(anchor, ORWindowExclusion):
            return anchor

        start = max(anchor.time_ns, enc_start)
        if spec.duration_ns == "all_time":
            if enc_end is None:
                return ORWindowExclusion(ORExclusionReason.OPEN_ENCOUNTER, spec.event)
            requested = None
            end = enc_end
        else:
            requested = spec.duration_ns
            end = anchor.time_ns + spec.duration_ns
            if enc_end is not None:
                end = min(end, enc_end)

        if end <= start:
            return ORWindowExclusion(ORExclusionReason.WINDOW_TRUNCATED, spec.event)
        truncated = requested is not None and (end - start) < requested
        if (
            truncated
            and min_window_fraction is not None
            and (end - start) / requested < min_window_fraction
        ):
            return ORWindowExclusion(ORExclusionReason.WINDOW_TRUNCATED, spec.event)
        return ORWindow(start, end, requested, truncated, (anchor,))

    if isinstance(spec, SpanWindow):
        frm = _boundary(case, spec.from_event, catalogue, include_inferred)
        if isinstance(frm, ORWindowExclusion):
            return frm
        to = _boundary(case, spec.to_event, catalogue, include_inferred)
        if isinstance(to, ORWindowExclusion):
            return to
        if to.time_ns <= frm.time_ns:
            return ORWindowExclusion(
                ORExclusionReason.SPAN_OUT_OF_ORDER, f"{spec.from_event}->{spec.to_event}"
            )
        start = max(frm.time_ns, enc_start)
        end = to.time_ns if enc_end is None else min(to.time_ns, enc_end)
        if end <= start:
            return ORWindowExclusion(
                ORExclusionReason.WINDOW_TRUNCATED, f"{spec.from_event}->{spec.to_event}"
            )
        truncated = (start, end) != (frm.time_ns, to.time_ns)
        return ORWindow(start, end, None, truncated, (frm, to))

    raise ValueError(f"Unsupported OR window spec: {spec!r}")


def resolve_or_windows(
    source: ORLabelSource,
    mappings: dict[int, list[tuple[int, int, int | None]]],
    patient_ids: list[int],
    date_start_ns: int,
    date_end_ns: int,
    spec: WindowSpec,
    *,
    catalogue: dict[str, EventRef] = OR_EVENT_CATALOGUE,
    include_inferred: bool = False,
    min_window_fraction: float | None = None,
) -> tuple[
    list[tuple[ORCase, ORWindow]],
    list[tuple[ORCase, ORWindowExclusion]],
    list[LabelExclusion],
]:
    """Fetch, group and resolve in one call: the entry point for the resolvers.

    :return: ``(included, excluded_cases, excluded_labels)``. ``included``
        pairs each case with its window, ready for value extraction by
        ``patient_id`` over ``[start_ns, end_ns]``.
    """
    validate_spec(spec, catalogue)
    labels = source.fetch(patient_ids, date_start_ns, date_end_ns)
    cases, label_exclusions = build_cases(labels, mappings)

    included: list[tuple[ORCase, ORWindow]] = []
    excluded: list[tuple[ORCase, ORWindowExclusion]] = []
    for case in cases:
        result = resolve_or_window(
            case,
            spec,
            catalogue=catalogue,
            include_inferred=include_inferred,
            min_window_fraction=min_window_fraction,
        )
        if isinstance(result, ORWindow):
            included.append((case, result))
        else:
            excluded.append((case, result))

    _LOGGER.debug(
        "OR windows: %d labels -> %d cases (%d labels unplaced); "
        "%d windows, %d cases excluded.",
        len(labels), len(cases), len(label_exclusions), len(included), len(excluded),
    )
    return included, excluded, label_exclusions
