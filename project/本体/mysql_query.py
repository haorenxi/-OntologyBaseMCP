"""Read-only MySQL data query adapter: returns actual rows for ontology Q&A.

Only whitelisted simulation tables in the configured database are readable.
Single SELECT statements only, executed inside a READ ONLY transaction.
No TiDB, no ontology mutation, no write access, no credentials in responses.
"""
from __future__ import annotations

import datetime
import json
import os
import re
from decimal import Decimal
from pathlib import Path

from mysql_source import _config, _connect, _failure, config_checks

SOURCE_TYPE = "MYSQL_LOCAL"
DATA_SCOPE = "SIMULATION_ONLY"
ALLOWED_TABLES = (
    "sim_asset_snapshot",
    "sim_branch_directory",
    "sim_brokerage_trade",
    "sim_customer_event",
    "sim_customer_snapshot",
    "sim_financial_posting",
    "sim_market_turnover",
    "sim_product_sale",
)
DEFAULT_MAX_ROWS = 50
MAX_ROWS = 200

_TABLE_RE = re.compile(r"\b(?:from|join)\s+([A-Za-z0-9_`.]+)", re.I)
_FORBIDDEN_RE = re.compile(
    r"\b(insert|update|delete|replace|drop|alter|create|truncate|grant|revoke|load|"
    r"outfile|infile|call|lock|unlock|set|use|sleep|benchmark|into|prepare|execute|"
    r"deallocate|handler|information_schema|performance_schema|mysql|sys)\b", re.I)
_SQL_ERROR_MESSAGES = {
    "SQL_REQUIRED": "必须提供单条只读 SELECT 语句。",
    "MULTIPLE_STATEMENTS_REJECTED": "只允许单条语句，禁止分号分隔的多条语句。",
    "ONLY_SELECT_ALLOWED": "只允许 SELECT（或 WITH ... SELECT）查询。",
    "FORBIDDEN_SQL_TOKEN": "SQL 包含不允许的关键字（写操作、系统schema、锁或调用等）。",
    "TABLE_REFERENCE_REQUIRED": "查询必须引用白名单内的 sim_* 表。",
    "CROSS_SCHEMA_REFERENCE_REJECTED": "禁止跨库或带库名的表引用，只能查询当前配置库的白名单表。",
}
COLUMNS_SQL = """
SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_COMMENT
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
ORDER BY ORDINAL_POSITION
""".strip()


def _sql_message(code: str) -> str:
    if code.startswith("TABLE_NOT_ALLOWED:"):
        return "表不在白名单内：" + code.split(":", 1)[1]
    return _SQL_ERROR_MESSAGES.get(code, code)


def _validate_sql(sql) -> str:
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL_REQUIRED")
    text = sql.strip()
    if ";" in text:
        raise ValueError("MULTIPLE_STATEMENTS_REJECTED")
    if not re.match(r"(?is)^(select|with)\b", text):
        raise ValueError("ONLY_SELECT_ALLOWED")
    if _FORBIDDEN_RE.search(text):
        raise ValueError("FORBIDDEN_SQL_TOKEN")
    tables = []
    for raw in _TABLE_RE.findall(text):
        cleaned = raw.replace("`", "")
        if "." in cleaned:
            raise ValueError("CROSS_SCHEMA_REFERENCE_REJECTED")
        name = cleaned.lower()
        if name not in ALLOWED_TABLES:
            raise ValueError("TABLE_NOT_ALLOWED:" + name)
        tables.append(name)
    if not tables:
        raise ValueError("TABLE_REFERENCE_REQUIRED")
    return text


def _json_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


class MySQLDataReader:
    """Read-only business-row reader; test seams are keyword-only and not exposed to MCP."""

    def __init__(self, *, _environ=None, _connector=None):
        self._env = os.environ if _environ is None else _environ
        self._connector = _connect if _connector is None else _connector
        self._profiles = None

    @staticmethod
    def _base():
        return {"sourceType": SOURCE_TYPE, "dataScope": DATA_SCOPE,
                "readOnly": True, "allowedTables": list(ALLOWED_TABLES)}

    def _config_or_error(self):
        checks = config_checks(self._env)
        if not all(value is True for key, value in checks.items()
                   if key != "missingEnvironmentVariables"):
            return None, {"status": "CONFIGURATION_INVALID", "configured": False,
                          "missingEnvironmentVariables": checks["missingEnvironmentVariables"],
                          "message": "MySQL 只读连接配置无效或不完整；检查 MYSQL_* 环境变量。"}
        return _config(self._env, checks), None

    def _profiles_by_table(self):
        if self._profiles is None:
            try:
                data = json.loads((Path(__file__).with_name("data_semantic_profiles.json"))
                                  .read_text(encoding="utf-8"))
                self._profiles = {p["resourceRef"]: p for p in data.get("profiles", [])
                                  if isinstance(p, dict) and "resourceRef" in p}
            except Exception:
                self._profiles = {}
        return self._profiles

    def describe_table(self, table_name: str) -> dict:
        base = {**self._base(), "businessRowsAccessed": False}
        name = table_name.strip().lower() if isinstance(table_name, str) else ""
        if name not in ALLOWED_TABLES:
            return {**base, "status": "REJECTED", "errorCode": "TABLE_NOT_ALLOWED",
                    "message": "table_name 必须是白名单内的表名之一。"}
        cfg, error = self._config_or_error()
        if error:
            return {**base, **error}
        connection = None
        try:
            connection = self._connector(cfg)
            with connection.cursor() as cursor:
                cursor.execute("START TRANSACTION READ ONLY")
                cursor.execute(COLUMNS_SQL, (cfg.database, name))
                rows = cursor.fetchall()
            columns = [{"name": row[0], "columnType": row[1], "nullable": row[2] == "YES",
                        "key": row[3] or "", "comment": row[4] or ""} for row in rows]
            if not columns:
                return {**base, "status": "TABLE_NOT_FOUND", "tableName": name,
                        "message": "表不存在或当前账号不可见。"}
            profile = self._profiles_by_table().get(name, {})
            semantics = {key: profile[key] for key in
                         ("businessName", "businessMeaning", "recordGrain", "semanticTerms",
                          "fieldAnnotations", "dataConstraints", "fieldRoles") if key in profile}
            return {**base, "status": "OK", "tableName": name, "database": cfg.database,
                    "columns": columns, "semanticProfile": semantics,
                    "notice": "字段结构来自实时只读元数据；semanticProfile 是候选语义注解，不是已确认映射。"}
        except Exception as exc:
            kind, code = _failure(exc, "SCHEMA")
            return {**base, "status": "DESCRIBE_FAILED", "errorKind": kind,
                    "driverErrorCode": code,
                    "message": "读取表结构失败；请检查 MySQL 配置、连接与只读账号权限。"}
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass

    def probe_field_presence(self, table_name, field_name, expected_database):
        """Bounded read-only non-null existence probe, no business field values returned."""
        base={"sourceType":SOURCE_TYPE,"dataScope":DATA_SCOPE,"businessRowsAccessed":False,"businessValuesReturned":False,"readOnly":True}
        if table_name not in ALLOWED_TABLES or not isinstance(field_name,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}",field_name):
            return {**base,"status":"REJECTED_IDENTIFIER"}
        cfg,error=self._config_or_error()
        if error:return {**base,"status":"CONFIGURATION_INVALID"}
        if cfg.database!=expected_database:return {**base,"status":"SOURCE_SCOPE_MISMATCH"}
        conn=None
        try:
            conn=self._connector(cfg)
            with conn.cursor() as cursor:
                cursor.execute("START TRANSACTION READ ONLY")
                base["businessRowsAccessed"]=True
                cursor.execute(f"SELECT 1 AS fact_present FROM `{table_name}` WHERE `{field_name}` IS NOT NULL LIMIT 1")
                present=cursor.fetchone() is not None
            return {**base,"status":"NON_NULL_ROW_PRESENT" if present else "NO_NON_NULL_ROW","database":cfg.database}
        except Exception as exc:
            kind,code=_failure(exc,"QUERY")
            return {**base,"status":"PROBE_FAILED","errorKind":kind,"driverErrorCode":code}
        finally:
            if conn is not None:
                try:conn.close()
                except Exception:pass

    def query(self, sql: str, max_rows: int = DEFAULT_MAX_ROWS) -> dict:
        base = {**self._base(), "businessRowsAccessed": True}
        try:
            text = _validate_sql(sql)
        except ValueError as exc:
            code = str(exc)
            return {**base, "status": "REJECTED", "errorCode": code.split(":", 1)[0],
                    "message": _sql_message(code)}
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) or not 1 <= max_rows <= MAX_ROWS:
            return {**base, "status": "REJECTED", "errorCode": "MAX_ROWS_INVALID",
                    "message": f"max_rows 必须是 1 到 {MAX_ROWS} 的整数。"}
        cfg, error = self._config_or_error()
        if error:
            return {**base, **error}
        connection = None
        try:
            connection = self._connector(cfg)
            with connection.cursor() as cursor:
                cursor.execute("START TRANSACTION READ ONLY")
                wrapped = "SELECT * FROM (" + text + ") AS _ontology_query LIMIT %s"
                cursor.execute(wrapped, (max_rows + 1,))
                columns = [d[0] for d in (cursor.description or ())]
                fetched = cursor.fetchmany(max_rows + 1)
            truncated = len(fetched) > max_rows
            rows = [[_json_value(v) for v in row] for row in fetched[:max_rows]]
            return {**base, "status": "OK", "database": cfg.database, "columns": columns,
                    "rows": rows, "rowCount": len(rows), "truncated": truncated,
                    "notice": "本地仿真MySQL只读数据；候选语义映射未确认，不能替代口径核验或G5证据链。"}
        except Exception as exc:
            kind, code = _failure(exc, "QUERY")
            return {**base, "status": "QUERY_FAILED", "errorKind": kind,
                    "driverErrorCode": code,
                    "message": "查询失败；请检查 SQL、表/字段名与只读账号权限。"}
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
