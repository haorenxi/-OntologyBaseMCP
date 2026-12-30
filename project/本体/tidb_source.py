"""D4.2.3 HTTPS-only metadata discovery, using an operator-configured endpoint.

No client-generated SQL, no MySQL driver, no business record reads or fallback.
The endpoint SQL must be the approved information_schema projection.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import urlsplit

DIAGNOSTIC_VERSION = "D4.2.3"
ENV_NAMES = ("TIDB_SCHEMA_API_URL", "TIDB_DATABASE", "TIDB_PUBLIC_KEY", "TIDB_PRIVATE_KEY")
STAGES = ("CONFIG", "HTTPS", "SCHEMA")
MAX_SCHEMA_ROWS = 1000
ROW_FIELDS = frozenset(("database_name", "table_name", "table_type", "table_comment",
    "column_name", "ordinal_position", "data_type", "column_type", "is_nullable",
    "column_key", "column_comment"))


class SourceDiagnosticError(RuntimeError):
    def __init__(self, diagnostics):
        super().__init__("TiDB source diagnostic failed")
        self.diagnostics = diagnostics


class DataServiceError(RuntimeError):
    """Fixed labels and numeric status only; never raw server or transport text."""
    def __init__(self, kind, http_status=None, endpoint_code=None):
        super().__init__(kind)
        self.kind, self.http_status, self.endpoint_code = kind, http_status, endpoint_code


@dataclass(frozen=True)
class SchemaConfig:
    url: str = field(repr=False)
    database: str
    public_key: str = field(repr=False)
    private_key: str = field(repr=False)


def _valid_url(url):
    try:
        p = urlsplit(url)
        return bool(p.scheme == "https" and p.hostname
            and p.hostname.endswith(".data.tidbcloud.com")
            and p.port in (None, 443) and not p.username and not p.password
            and not p.query and not p.fragment
            and re.fullmatch(r"/api/v1beta/app/[A-Za-z0-9_-]+/endpoint/metadata/discover_schema", p.path)
            and url == url.strip())
    except (ValueError, TypeError, AttributeError):
        return False


def configuration_checks(environ):
    missing = [k for k in ENV_NAMES if not isinstance(environ.get(k), str) or not environ[k].strip()]
    db = environ.get("TIDB_DATABASE", "")
    return {"missingEnvironmentVariables": missing,
            "endpointFormatValid": _valid_url(environ.get("TIDB_SCHEMA_API_URL", "")),
            "databaseFormatValid": isinstance(db, str) and bool(db.strip()) and db == db.strip()
                and len(db) <= 64 and not any(ord(c) < 32 for c in db)}


def configuration_status():
    checks = configuration_checks(os.environ)
    return {"configured": not checks["missingEnvironmentVariables"] and
            checks["endpointFormatValid"] and checks["databaseFormatValid"],
            "missingEnvironmentVariables": checks["missingEnvironmentVariables"]}


def get_data_service_json(config, url, params):
    """Shared verified HTTPS/Digest transport for metadata and legacy facts."""
    try:
        import requests
        from requests.auth import HTTPDigestAuth
    except ImportError:
        raise DataServiceError("DEPENDENCY_UNAVAILABLE") from None
    try:
        with requests.get(url, params=params,
                auth=HTTPDigestAuth(config.public_key, config.private_key),
                timeout=(5, 20), allow_redirects=False, verify=True,
                headers={"Accept": "application/json"}) as response:
            status = response.status_code
            if status != 200:
                kind = {401:"AUTHENTICATION_DENIED",403:"PERMISSION_DENIED",
                    404:"ENDPOINT_NOT_FOUND",408:"TIMEOUT",429:"RATE_LIMITED"}.get(status,"HTTP_ERROR")
                raise DataServiceError(kind, http_status=status)
            try:
                return response.json(parse_float=Decimal)
            except ValueError:
                raise DataServiceError("INVALID_JSON", http_status=status) from None
    except requests.exceptions.SSLError:
        raise DataServiceError("TLS_ERROR") from None
    except requests.exceptions.Timeout:
        raise DataServiceError("TIMEOUT") from None
    except requests.RequestException:
        raise DataServiceError("TRANSPORT_FAILED") from None


def schema_digest(snapshot):
    return hashlib.sha256(json.dumps({"database":snapshot["database"],"tables":snapshot["tables"]},
        ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def read_schema(payload, database):
    """Validate full bounded Data Service projection then normalize to D4 snapshot."""
    if not isinstance(payload, dict) or payload.get("type") != "sql_endpoint":
        raise DataServiceError("INVALID_RESPONSE_TYPE", 200)
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), dict):
        raise DataServiceError("INVALID_RESPONSE", 200)
    result, rows = data["result"], data.get("rows")
    code = result.get("code")
    if type(code) is not int or code != 200:
        raise DataServiceError("ENDPOINT_EXECUTION_FAILED", 200, code if type(code) is int else None)
    if not isinstance(rows, list) or type(result.get("row_count")) is not int or result["row_count"] != len(rows):
        raise DataServiceError("INVALID_ROW_COUNT", 200)
    limit = result.get("limit")
    # No partial inventory: the first release deliberately rejects a full/capped response.
    if type(limit) is not int or limit <= len(rows) or len(rows) >= MAX_SCHEMA_ROWS:
        raise DataServiceError("POSSIBLE_TRUNCATION", 200)
    if not rows:
        raise DataServiceError("EMPTY_SCHEMA_UNVERIFIED", 200)

    tables = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != ROW_FIELDS:
            raise DataServiceError("INVALID_METADATA_FIELDS", 200)
        if row["database_name"] != database or row["table_type"] != "BASE TABLE":
            raise DataServiceError("RESOURCE_SCOPE_MISMATCH", 200)
        for key in ("table_name", "column_name", "data_type", "column_type"):
            if not isinstance(row[key], str) or not row[key].strip():
                raise DataServiceError("INVALID_METADATA_ROW", 200)
        for key in ("table_comment", "column_comment", "column_key"):
            if row[key] is not None and not isinstance(row[key], str):
                raise DataServiceError("INVALID_METADATA_ROW", 200)
        if row["is_nullable"] not in ("YES", "NO"):
            raise DataServiceError("INVALID_METADATA_ROW", 200)
        ordinal = row["ordinal_position"]
        if isinstance(ordinal, str) and re.fullmatch(r"[1-9][0-9]{0,5}", ordinal):
            ordinal = int(ordinal)
        if type(ordinal) is not int or not 1 <= ordinal <= MAX_SCHEMA_ROWS:
            raise DataServiceError("INVALID_METADATA_ROW", 200)

        name, comment = row["table_name"], row["table_comment"] or ""
        t = tables.setdefault(name, {"comment":comment, "fields":{}, "names":set()})
        if t["comment"] != comment or ordinal in t["fields"] or row["column_name"] in t["names"]:
            raise DataServiceError("DUPLICATE_OR_INCONSISTENT_METADATA", 200)
        t["names"].add(row["column_name"])
        t["fields"][ordinal] = dict(name=row["column_name"],dataType=row["data_type"],
            columnType=row["column_type"],nullable=row["is_nullable"]=="YES",
            key=row["column_key"] or "",comment=row["column_comment"] or "")

    normalized = []
    for name,t in sorted(tables.items()):
        if sorted(t["fields"]) != list(range(1, len(t["fields"])+1)):
            raise DataServiceError("INCOMPLETE_COLUMN_ORDINALS", 200)
        normalized.append(dict(tableName=name,comment=t["comment"],
            fields=[t["fields"][i] for i in sorted(t["fields"])]))
    snapshot = {"database":database,"tables":normalized,"origin":"LIVE_METADATA"}
    snapshot["schemaVersionRef"] = schema_digest(snapshot)
    return snapshot


def discover_live(*, _environ=None, _transport=None):
    """Private test hooks only. No caller-supplied SQL or URL through MCP."""
    env = os.environ if _environ is None else _environ
    checks = configuration_checks(env)
    d = {"protocolVersion":DIAGNOSTIC_VERSION,"transport":"HTTPS_DATA_SERVICE",
         "stageStatus":{s:"NOT_RUN" for s in STAGES},"stageElapsedMs":{},
         "failedStage":None,"tlsCertificateAndHostnameVerification":True,
         "configurationChecks":checks}
    def run(stage, operation):
        start=time.monotonic()
        try:
            value=operation()
        except Exception as exc:
            d["stageStatus"][stage]="FAIL"
            d["failedStage"]=stage
            d["errorType"]=type(exc).__name__
            d["errorKind"]=exc.kind if isinstance(exc,DataServiceError) else "UNCLASSIFIED_FAILURE"
            d["httpStatus"]=exc.http_status if isinstance(exc,DataServiceError) else None
            d["endpointCode"]=exc.endpoint_code if isinstance(exc,DataServiceError) else None
            d["driverErrorCode"]=None
            raise SourceDiagnosticError(d) from None
        else:
            d["stageStatus"][stage]="PASS"
            return value
        finally:
            d["stageElapsedMs"][stage]=round((time.monotonic()-start)*1000)
    def config():
        if checks["missingEnvironmentVariables"] or not checks["endpointFormatValid"] or not checks["databaseFormatValid"]:
            raise DataServiceError("CONFIGURATION_INVALID")
        return SchemaConfig(env["TIDB_SCHEMA_API_URL"],env["TIDB_DATABASE"],
            env["TIDB_PUBLIC_KEY"].strip(),env["TIDB_PRIVATE_KEY"].strip())
    cfg=run("CONFIG",config)
    transport=get_data_service_json if _transport is None else _transport
    payload=run("HTTPS",lambda:transport(cfg,cfg.url,{}))
    d["httpStatus"]=200
    snapshot=run("SCHEMA",lambda:read_schema(payload,cfg.database))
    d["endpointCode"]=200
    d["metadataRowCount"]=sum(len(t["fields"]) for t in snapshot["tables"])
    snapshot["connectionDiagnostics"]=d
    return snapshot


if __name__ == "__main__":
    try:
        print(json.dumps(discover_live(),ensure_ascii=False,indent=2))
    except SourceDiagnosticError as exc:
        print(json.dumps(exc.diagnostics,ensure_ascii=False,indent=2))
        raise SystemExit(1)
