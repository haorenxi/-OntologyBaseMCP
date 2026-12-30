"""D4-M3 local MySQL metadata adapter; fixed read-only queries only."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

from data_source import (MAX_SCHEMA_ROWS, ROW_FIELDS, PROTOCOL_VERSION,
                         MetadataError, SourceDiagnosticError, normalize_metadata)

SOURCE_TYPE = "MYSQL_LOCAL"
STAGES = ("CONFIG", "CONNECT", "READ_ONLY", "PING", "SCHEMA")
# Only the 11 approved metadata fields and a bounded, base-table-only inventory.
# The database name is a bound value, never interpolated into SQL.
SCHEMA_SQL = """
SELECT t.TABLE_SCHEMA AS database_name, t.TABLE_NAME AS table_name,
       t.TABLE_TYPE AS table_type, t.TABLE_COMMENT AS table_comment,
       c.COLUMN_NAME AS column_name, c.ORDINAL_POSITION AS ordinal_position,
       c.DATA_TYPE AS data_type, c.COLUMN_TYPE AS column_type,
       c.IS_NULLABLE AS is_nullable, c.COLUMN_KEY AS column_key,
       c.COLUMN_COMMENT AS column_comment
FROM information_schema.TABLES AS t
JOIN information_schema.COLUMNS AS c
  ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
WHERE t.TABLE_SCHEMA = %s AND t.TABLE_TYPE = 'BASE TABLE'
ORDER BY t.TABLE_NAME, c.ORDINAL_POSITION
LIMIT %s
""".strip()


@dataclass(frozen=True)
class MySQLConfig:
    host: str
    port: int
    database: str
    user: str = field(repr=False)
    password: str = field(repr=False)


def config_checks(env):
    host = env.get("MYSQL_HOST", "127.0.0.1")
    port = env.get("MYSQL_PORT", "3306")
    database = env.get("MYSQL_DATABASE", "branch_performance_demo")
    user = env.get("MYSQL_USER", "ontology_reader")
    password = env.get("MYSQL_PASSWORD")
    # M3 supports IPv4 loopback only; never send credentials to a remote server.
    valid = {
        "hostIsLoopback": host == "127.0.0.1",
        "portFormatValid": isinstance(port, str) and bool(re.fullmatch(r"[0-9]{1,5}", port))
                            and 1 <= int(port) <= 65535,
        "databaseFormatValid": isinstance(database, str)
            and bool(re.fullmatch(r"[A-Za-z0-9_]{1,64}", database))
            and database.lower() not in ("mysql", "information_schema", "performance_schema", "sys"),
        "userFormatValid": isinstance(user, str) and bool(re.fullmatch(r"[A-Za-z0-9_]{1,32}", user))
            and user.lower() != "root",
        "passwordProvided": isinstance(password, str) and bool(password),
    }
    return {**valid, "missingEnvironmentVariables":
            [] if valid["passwordProvided"] else ["MYSQL_PASSWORD"]}


def _configured(checks):
    return all(value is True for key, value in checks.items()
               if key != "missingEnvironmentVariables")


def _config(env, checks):
    if not _configured(checks):
        raise MetadataError("CONFIGURATION_INVALID")
    return MySQLConfig(env.get("MYSQL_HOST", "127.0.0.1"), int(env.get("MYSQL_PORT", "3306")),
                       env.get("MYSQL_DATABASE", "branch_performance_demo"),
                       env.get("MYSQL_USER", "ontology_reader"), env["MYSQL_PASSWORD"])


def _connect(config):
    try:
        import pymysql
    except ImportError:
        raise MetadataError("DEPENDENCY_UNAVAILABLE") from None
    return pymysql.connect(host=config.host, port=config.port, database=config.database,
                           user=config.user, password=config.password, charset="utf8mb4",
                           connect_timeout=5, read_timeout=15, write_timeout=15,
                           autocommit=False, local_infile=False)


def _failure(exc, stage):
    args = getattr(exc, "args", ())
    code = args[0] if args and type(args[0]) is int else None
    if isinstance(exc, MetadataError):
        return exc.kind, None
    if code in (1044, 1045, 1142, 1227):
        return "AUTHENTICATION_OR_PERMISSION_DENIED", code
    if code == 1049:
        return "UNKNOWN_DATABASE", code
    if code in (2002, 2003):
        return "CONNECTION_UNAVAILABLE", code
    if code in (2006, 2013):
        return "CONNECTION_LOST", code
    if isinstance(exc, TimeoutError):
        return "TIMEOUT", code
    return {"CONFIG": "CONFIGURATION_INVALID", "CONNECT": "CONNECT_FAILED",
            "READ_ONLY": "READ_ONLY_TRANSACTION_FAILED", "PING": "HEALTH_CHECK_FAILED",
            "SCHEMA": "METADATA_QUERY_FAILED"}.get(stage, "UNCLASSIFIED_FAILURE"), code


class MySQLMetadataSource:
    def __init__(self, *, _environ=None, _connector=None):
        # Internal offline test seams, not exposed to an Agent.
        self._env = os.environ if _environ is None else _environ
        self._connector = _connect if _connector is None else _connector

    def configuration_status(self):
        checks = config_checks(self._env)
        return {"sourceType": SOURCE_TYPE, "configured": _configured(checks),
                "missingEnvironmentVariables": checks["missingEnvironmentVariables"],
                "configurationChecks": checks}

    def discover_schema(self):
        checks = config_checks(self._env)
        diagnostic = {"protocolVersion": PROTOCOL_VERSION, "sourceType": SOURCE_TYPE,
                      "transport": "MYSQL_PROTOCOL_IPV4_LOOPBACK",
                      "stageStatus": {s: "NOT_RUN" for s in STAGES},
                      "stageElapsedMs": {}, "failedStage": None,
                      "configurationChecks": checks, "readOnlyTransaction": False,
                      "businessRowsAccessed": False, "executionAuthorized": False,
                      "httpStatus": None, "endpointCode": None, "driverErrorCode": None}

        def run(stage, operation):
            started = time.monotonic()
            try:
                value = operation()
            except Exception as exc:
                diagnostic["stageStatus"][stage] = "FAIL"
                diagnostic["failedStage"] = stage
                diagnostic["errorKind"], diagnostic["driverErrorCode"] = _failure(exc, stage)
                raise SourceDiagnosticError(diagnostic) from None
            else:
                diagnostic["stageStatus"][stage] = "PASS"
                return value
            finally:
                diagnostic["stageElapsedMs"][stage] = round((time.monotonic()-started)*1000)

        cfg = run("CONFIG", lambda: _config(self._env, checks))
        connection = run("CONNECT", lambda: self._connector(cfg))
        try:
            def begin_read_only():
                with connection.cursor() as cursor:
                    cursor.execute("START TRANSACTION READ ONLY")
            run("READ_ONLY", begin_read_only)
            diagnostic["readOnlyTransaction"] = True

            def health():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    if cursor.fetchone() != (1,):
                        raise MetadataError("UNEXPECTED_HEALTH_RESPONSE")
            run("PING", health)

            def schema():
                with connection.cursor() as cursor:
                    cursor.execute(SCHEMA_SQL, (cfg.database, MAX_SCHEMA_ROWS))
                    if tuple(c[0] for c in cursor.description or ()) != ROW_FIELDS:
                        raise MetadataError("INVALID_METADATA_FIELDS")
                    result = cursor.fetchall()
                    if not isinstance(result, (tuple, list)):
                        raise MetadataError("INVALID_METADATA_ROWS")
                    rows = []
                    for row in result:
                        if not isinstance(row, (tuple, list)) or len(row) != len(ROW_FIELDS):
                            raise MetadataError("INVALID_METADATA_ROW")
                        rows.append(dict(zip(ROW_FIELDS, row)))
                return normalize_metadata(rows, cfg.database)

            snapshot = run("SCHEMA", schema)
            diagnostic["metadataRowCount"] = sum(len(t["fields"]) for t in snapshot["tables"])
            diagnostic["inventoryScope"] = "VISIBLE_BASE_TABLE_METADATA"
            return {**snapshot, "sourceType": SOURCE_TYPE,
                    "connectionDiagnostics": diagnostic}
        finally:
            # No commit or write. Close also ends the read-only transaction.
            try:
                connection.close()
            except Exception:
                pass
