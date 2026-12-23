"""Account snapshots: a frozen, offline copy of the parts of a Klaviyo account we simulate.

A snapshot stores flows and segments in exactly the JSON shape the Klaviyo API returns
(``GET /api/flows/{id}?additional-fields[flow]=definition``), so a snapshot pulled from a
live account and a hand-written fixture travel through the same code path.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

SNAPSHOT_FORMAT_VERSION = 1


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class MetricRef(_Model):
    id: str
    name: str


class ListRef(_Model):
    id: str
    name: str


class SegmentRef(_Model):
    id: str
    name: str
    # Raw Klaviyo SegmentDefinition: {"condition_groups": [...]}. None if not readable.
    definition: dict[str, Any] | None = None


class FlowRef(_Model):
    id: str
    name: str
    status: str
    # Raw Klaviyo FlowDefinition, preserved verbatim for lossless write-back.
    definition: dict[str, Any]


class AccountSnapshot(_Model):
    format_version: int = SNAPSHOT_FORMAT_VERSION
    account_name: str = "Unnamed account"
    timezone: str = "America/New_York"
    api_revision: str | None = None
    metrics: list[MetricRef] = Field(default_factory=list)
    lists: list[ListRef] = Field(default_factory=list)
    segments: list[SegmentRef] = Field(default_factory=list)
    flows: list[FlowRef] = Field(default_factory=list)

    def metric_name(self, metric_id: str) -> str:
        for metric in self.metrics:
            if metric.id == metric_id:
                return metric.name
        return metric_id

    def metric_id(self, name: str) -> str | None:
        for metric in self.metrics:
            if metric.name == name:
                return metric.id
        return None

    def list_name(self, list_id: str) -> str:
        return next((lst.name for lst in self.lists if lst.id == list_id), list_id)

    def segment_name(self, segment_id: str) -> str:
        return next((seg.name for seg in self.segments if seg.id == segment_id), segment_id)


def load_snapshot(path: str | Path) -> AccountSnapshot:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return AccountSnapshot.model_validate(data)


def save_snapshot(snapshot: AccountSnapshot, path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(snapshot.model_dump(mode="json"), indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
