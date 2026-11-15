"""Recorder reads for the bootstrap: state history (replayed through the sampler) and hourly LTS."""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any, Literal

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util


class HistoryLoader:
    """Database reads on the recorder's executor; empty results when the recorder is not loaded."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @property
    def available(self) -> bool:
        return "recorder" in self.hass.config.components

    async def async_states(
        self, entity_ids: list[str], start: int, end: int, attributes: bool
    ) -> dict[str, list[tuple[int, Any, Mapping | None]]]:
        """Every state change in [start, end] per entity as (ts, state, attributes | None), oldest first.

        The first row is the state at `start`, stamped with its own (earlier) update time. Entities are read
        one at a time to bound memory.
        """
        if not self.available:
            return {}
        # the recorder's bounds are exclusive: widen by 1 s so states at exactly start/end are included
        start_dt, end_dt = dt_util.utc_from_timestamp(start - 1), dt_util.utc_from_timestamp(end + 1)
        out: dict[str, list[tuple[int, Any, Mapping | None]]] = {}
        for eid in entity_ids:
            job = partial(
                get_significant_states,
                self.hass,
                start_dt,
                end_dt,
                [eid],
                None,  # filters
                True,  # include_start_time_state
                False,  # significant_changes_only
                not attributes,  # minimal_response
                not attributes,  # no_attributes
                True,  # compressed_state_format: {"s", "lu"[, "a"]}
            )
            rows = (await get_instance(self.hass).async_add_executor_job(job)).get(eid, [])
            out[eid] = [(int(r["lu"]), r["s"], r.get("a") if attributes else None) for r in rows]
        return out

    async def async_stats(
        self,
        entity_ids: list[str],
        start: int,
        end: int,
        period: Literal["5minute", "hour"],
        types: set[str],
        units: dict[str, str] | None = None,
    ) -> dict[str, list[dict]]:
        """Long-term statistics rows {"start": epoch, <type>: value}; `units` maps unit class -> unit."""
        if not self.available or not entity_ids:
            return {}
        job = partial(
            statistics_during_period,
            self.hass,
            dt_util.utc_from_timestamp(start),
            dt_util.utc_from_timestamp(end),
            set(entity_ids),
            period,
            units,
            types,
        )
        stats = await get_instance(self.hass).async_add_executor_job(job)
        return {
            eid: [{"start": int(r["start"]), **{k: r.get(k) for k in types}} for r in rows]
            for eid, rows in stats.items()
        }
