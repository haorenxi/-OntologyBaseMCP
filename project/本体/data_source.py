"""D4-M3: transport-neutral, metadata-only source boundary.

No business row query or execution authority. Source selection is operator configuration,
not an MCP argument. The legacy TiDB adapter is retained and never used as a fallback.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
from typing import Protocol

SOURCE_ENV = "BRANCH_DATA_SOURCE"
DEFAULT_SOURCE = "MYSQL_LOCAL"
PROTOCOL_VERSION = "D4-M3.1"
MAX_SCHEMA_ROWS = 1000
ROW_FIELDS = ("database_name", "table_name", "table_type", "table_comment",
              "column_name", "ordinal_position", "data_type", "column_type",
              "is_nullable", "column_key", "column_comment")


class SourceDiagnosticError(RuntimeError):
    def __init__(self, diagnostics: dict):
        super().__init__("Data source diagnostic failed")
        self.diagnostics = diagnostics


class MetadataError(RuntimeError):
    """A fixed safe classification; never raw server text."""
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class MetadataSource(Protocol):
    def configuration_status(self) -> dict: ...
    def discover_schema(self) -> dict: ...


def schema_digest(snapshot: dict) -> str:
    # Identical digest contract to D4.2.3.
    content = {"database": snapshot["database"], "tables": snapshot["tables"]}
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def normalize_metadata(rows: list[dict], database: str) -> dict:
    """Validate a bounded metadata projection and produce the existing D4 snapshot."""
    if not isinstance(rows, list):
        raise MetadataError("INVALID_METADATA_ROWS")
    if not rows:
        raise MetadataError("EMPTY_SCHEMA_UNVERIFIED")
    # Refuse to assert completeness when the query reaches its cap.
    if len(rows) >= MAX_SCHEMA_ROWS:
        raise MetadataError("POSSIBLE_TRUNCATION")
    tables = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(ROW_FIELDS):
            raise MetadataError("INVALID_METADATA_FIELDS")
        if row["database_name"] != database or row["table_type"] != "BASE TABLE":
            raise MetadataError("RESOURCE_SCOPE_MISMATCH")
        for key in ("table_name", "column_name", "data_type", "column_type"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise MetadataError("INVALID_METADATA_ROW")
        for key in ("table_comment", "column_comment", "column_key"):
            if row[key] is not None and not isinstance(row[key], str):
                raise MetadataError("INVALID_METADATA_ROW")
        if row["is_nullable"] not in ("YES", "NO"):
            raise MetadataError("INVALID_METADATA_ROW")
        ordinal = row["ordinal_position"]
        if isinstance(ordinal, str) and re.fullmatch(r"[1-9][0-9]{0,5}", ordinal):
            ordinal = int(ordinal)
        if type(ordinal) is not int or not 1 <= ordinal <= MAX_SCHEMA_ROWS:
            raise MetadataError("INVALID_METADATA_ROW")
        name, comment = row["table_name"], row["table_comment"] or ""
        table = tables.setdefault(name, {"comment": comment, "fields": {}, "names": set()})
        if (table["comment"] != comment or ordinal in table["fields"]
                or row["column_name"] in table["names"]):
            raise MetadataError("DUPLICATE_OR_INCONSISTENT_METADATA")
        table["names"].add(row["column_name"])
        table["fields"][ordinal] = dict(
            name=row["column_name"], dataType=row["data_type"],
            columnType=row["column_type"], nullable=row["is_nullable"] == "YES",
            key=row["column_key"] or "", comment=row["column_comment"] or "")
    normalized = []
    for name, table in sorted(tables.items()):
        ordinals = sorted(table["fields"])
        if ordinals != list(range(1, len(ordinals) + 1)):
            raise MetadataError("INCOMPLETE_COLUMN_ORDINALS")
        normalized.append({"tableName": name, "comment": table["comment"],
                           "fields": [table["fields"][i] for i in ordinals]})
    snapshot = {"database": database, "tables": normalized, "origin": "LIVE_METADATA"}
    snapshot["schemaVersionRef"] = schema_digest(snapshot)
    return snapshot


class LegacyTiDBSource:
    """Retain D4.2.3 without changing the existing transport or legacy G5 facts."""
    def configuration_status(self):
        try:
            from tidb_source import configuration_status
        except ImportError:
            return {"configured": False, "sourceType": "TIDB_HTTPS",
                    "missingEnvironmentVariables": [], "errorKind": "DEPENDENCY_UNAVAILABLE"}
        return {**configuration_status(), "sourceType": "TIDB_HTTPS"}

    def discover_schema(self):
        try:
            from tidb_source import discover_live, SourceDiagnosticError as LegacyError
        except ImportError:
            raise SourceDiagnosticError({"protocolVersion": PROTOCOL_VERSION,
                                        "sourceType": "TIDB_HTTPS", "failedStage": "CONFIG",
                                        "errorKind": "DEPENDENCY_UNAVAILABLE",
                                        "configurationChecks": {"missingEnvironmentVariables": []}}) from None
        try:
            snapshot = discover_live()
        except LegacyError as exc:
            raise SourceDiagnosticError({**exc.diagnostics, "sourceType": "TIDB_HTTPS"}) from None
        if snapshot.get("schemaVersionRef") != schema_digest(snapshot):
            raise SourceDiagnosticError({"sourceType": "TIDB_HTTPS",
                                        "failedStage": "SCHEMA",
                                        "errorKind": "INVALID_SCHEMA_SNAPSHOT"})
        return {**snapshot, "sourceType": "TIDB_HTTPS"}


def selected_source_name() -> str:
    name = os.environ.get(SOURCE_ENV, DEFAULT_SOURCE)
    if name not in (DEFAULT_SOURCE, "TIDB_HTTPS"):
        raise SourceDiagnosticError({"protocolVersion": PROTOCOL_VERSION,
                                     "sourceType": "UNKNOWN", "failedStage": "CONFIG",
                                     "errorKind": "UNSUPPORTED_SOURCE",
                                     "configurationChecks": {"missingEnvironmentVariables": []}})
    return name


def get_source() -> MetadataSource:
    name = selected_source_name()
    if name == DEFAULT_SOURCE:
        from mysql_source import MySQLMetadataSource
        return MySQLMetadataSource()
    return LegacyTiDBSource()


def configuration_status() -> dict:
    try:
        return get_source().configuration_status()
    except SourceDiagnosticError as exc:
        return {"configured": False, "sourceType": "UNKNOWN",
                "missingEnvironmentVariables": [],
                "errorKind": exc.diagnostics["errorKind"]}


def discover_live() -> dict:
    # Exactly one configured adapter. No automatic fallback.
    return get_source().discover_schema()


def main():
    parser = argparse.ArgumentParser(description="D4-M3 read-only metadata diagnostic")
    parser.add_argument("--prompt-password", action="store_true")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    try:
        if args.prompt_password:
            if selected_source_name() != DEFAULT_SOURCE:
                parser.error("--prompt-password is for MYSQL_LOCAL only")
            os.environ["MYSQL_PASSWORD"] = getpass.getpass("MySQL password: ")
        snapshot = discover_live()
        if args.summary:
            snapshot = {**snapshot, "tableCount": len(snapshot["tables"]),
                        "fieldCount": sum(len(t["fields"]) for t in snapshot["tables"]),
                        "tables": [{"tableName": t["tableName"],
                                    "fieldCount": len(t["fields"])} for t in snapshot["tables"]]}
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    except SourceDiagnosticError as exc:
        print(json.dumps(exc.diagnostics, ensure_ascii=False, indent=2))
        raise SystemExit(1) from None


if __name__ == "__main__":
    # mysql_source imports the canonical module; use its matching exception class.
    from data_source import main as canonical_main
    canonical_main()
