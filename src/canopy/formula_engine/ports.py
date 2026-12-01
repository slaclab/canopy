"""Data-source abstraction for the Formula Engine: the one place its services reach Vole and Mole through.

The Formula Engine's services never import Vole or Mole. They depend on this ``DataSource``
Protocol, the callables declared here, and the archive types the table seed
reads, which this module re-exports from Mole (``ArchiveBlock``, the seed budget
constants and the two archive errors a seed tells apart). Vole's adapter
implements ``DataSource`` and the sample-record port; ``formula_engine_lifespan()`` injects
both into ``FormulaService`` and ``SubscriptionManager``.
"""

from typing import Any, Protocol, NamedTuple, runtime_checkable
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

import numpy as np

from canopy.contracts.sample import Sample, AlarmSeverity
from canopy.contracts.formula import IndexMode, AlignmentMode
from canopy.mole.adapters.base import (  # noqa: F401 -- re-exported for the table seed
    SEED_SAMPLE_BUDGET,
    FIRST_SEED_WINDOW_NS,
    LAST_BEFORE_MAX_TIMESTAMPS,
    ArchiveBlock,
    PVNotFoundInArchiver,
    ArchiverNotConfigured,
)


@dataclass(frozen=True)
class AlignedWindow:
    """Time-aligned arrays returned by ``DataSource.read_aligned``.

    All arrays share the same time index (``ts_ns``). ``arrays`` maps
    variable names to value arrays; ``severities`` maps to ordinal-encoded
    ``AlarmSeverity`` arrays.
    """

    ts_ns: np.ndarray
    arrays: dict[str, np.ndarray]
    severities: dict[str, np.ndarray]


class SampleRecord(NamedTuple):
    """One stored sample as the table evaluator sees it.

    ``value`` is raw (non-numeric → null is the cell fill's job); ``severity``
    lets INVALID → null be decided at the cell; ``in_outage`` says the PV was in
    a recorded outage at the looked-up instant; ``recv_ns`` is the server receive
    time (0 for archive-seeded samples); ``after_connect`` marks the first sample
    after a (re)connect.
    """

    value: Any
    severity: AlarmSeverity
    in_outage: bool
    ts_ns: int
    recv_ns: int
    after_connect: bool


@dataclass(frozen=True)
class RingSlice:
    """One synchronous copy of a ring's samples from a timestamp on, plus its outages.

    ``severities`` are ``SEVERITY_ORDINAL`` codes;
    ``outages`` are ``(start_ns, end_ns)`` on the receive clock, ``end_ns`` None while open.
    """

    ts_ns: np.ndarray  # int64
    values: np.ndarray  # object
    severities: np.ndarray  # int8
    outages: list[tuple[int, int | None]]


# Callables Vole and Mole provide; formula_engine_lifespan gathers them into one
# ``table_store.TablePort`` for the SubscriptionManager.
PinFn = Callable[[list[str], str], None]
UnpinFn = Callable[[str], Awaitable[list[str]]]
WatermarkFn = Callable[[], int]
EnsureCapacityFn = Callable[..., None]
LastAtOrBeforeFn = Callable[[str, int], SampleRecord | None]
SamplesSinceFn = Callable[[str, int], list[SampleRecord]]
RingSliceFn = Callable[[str, int], RingSlice]
FetchWindowBudgetedFn = Callable[..., Awaitable[ArchiveBlock]]  # (pv, t0_ns, t1_ns, *, budget=None, max_samples=None)
FetchLastBeforeFn = Callable[..., Awaitable[list[Sample | None]]]  # (pv, ts_list)
EventFaithfulFn = Callable[..., Awaitable[bool]]


@runtime_checkable
class DataSource(Protocol):
    """Contract the Formula Engine requires from its data provider (Vole, eventually)."""

    async def read_aligned(
        self,
        pvs: list[str],
        t0_ns: int,
        t1_ns: int,
        *,
        align: AlignmentMode,
        index: IndexMode,
        grid_dt_ns: int | None = None,
    ) -> AlignedWindow: ...

    async def read_binned(
        self,
        pvs: list[str],
        t0_ns: int,
        t1_ns: int,
        *,
        target_buckets: int | None = None,
    ) -> AlignedWindow: ...

    async def read_latest(self, pv: str) -> Sample | None: ...

    def in_open_outage(self, name: str) -> bool:
        """True while ``name``'s live connection is down (an outage opened and not yet closed).

        Evaluators ask before ``read_latest`` and raise ``FormulaInputOutage``
        rather than use a stale or archive-refilled sample.
        """
        ...

    async def read_latest_live(self, pv: str) -> Sample | None:
        """The latest sample the live side holds for ``pv``, or None. Never asks the archive.

        For the members of a vector token and for status reads: a formula over
        a thousand channels must not start a thousand archive requests.
        """
        ...

    async def enum_labels(self, pv: str) -> list[str] | None:
        """The enum strings of ``pv``, indexed by its value; None when it has none (or they are not known)."""
        ...


class NullDataSource:
    """Placeholder used until Vole ships. Always signals inputs unavailable."""

    async def read_aligned(
        self,
        pvs: list[str],
        t0_ns: int,
        t1_ns: int,
        *,
        align: AlignmentMode,
        index: IndexMode,
        grid_dt_ns: int | None = None,
    ) -> AlignedWindow:
        from canopy.formula_engine.errors import FormulaInputMissing

        raise FormulaInputMissing(f"Data source not available; PVs requested: {pvs}")

    async def read_binned(
        self,
        pvs: list[str],
        t0_ns: int,
        t1_ns: int,
        *,
        target_buckets: int | None = None,
    ) -> AlignedWindow:
        from canopy.formula_engine.errors import FormulaInputMissing

        raise FormulaInputMissing(f"Data source not available; PVs requested: {pvs}")

    async def read_latest(self, pv: str) -> Sample | None:
        from canopy.formula_engine.errors import FormulaInputMissing

        raise FormulaInputMissing(f"Data source not available; PV requested: {pv}")

    def in_open_outage(self, name: str) -> bool:
        return False

    async def read_latest_live(self, pv: str) -> Sample | None:
        return None

    async def enum_labels(self, pv: str) -> list[str] | None:
        return None
