"""Shared CLI constants."""

from __future__ import annotations

from enum import StrEnum


class OutputMode(StrEnum):
    TABLE = "table"
    JSON = "json"
    JSONL = "jsonl"
    YAML = "yaml"
    XML = "xml"
    CSV = "csv"
    RAW = "raw"
    HUMAN = "human"
    PLAIN = "plain"


MACHINE_OUTPUTS: set[OutputMode] = {
    OutputMode.JSON,
    OutputMode.JSONL,
    OutputMode.YAML,
    OutputMode.XML,
    OutputMode.CSV,
    OutputMode.RAW,
    OutputMode.PLAIN,
}
