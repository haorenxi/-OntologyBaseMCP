"""Read-only adapters for the raw evaluation-input contract (not Specification facts)."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from .scoring import EvaluationError


@dataclass(frozen=True)
class EvaluationInput:
    dataset_id: str
    evaluation_year: int
    branch_id: str
    branch_name: str
    item_id: str
    actual: object
    target: object
    opening: object
    closing: object


class DataProvider(Protocol):
    source_name: str

    def get_branch_inputs(self, dataset_id: str, evaluation_year: int,
                          branch_id: str) -> list[EvaluationInput]: ...


class CSVProvider:
    source_name = "CSV"

    def __init__(self, path: str | Path, source_dataset_id: str):
        self.path = Path(path)
        self.source_dataset_id = source_dataset_id

    def get_branch_inputs(self, dataset_id, evaluation_year, branch_id):
        if dataset_id != self.source_dataset_id:
            raise EvaluationError("CSV 不属于所请求的数据集")
        rows = []
        with self.path.open(encoding="utf-8-sig", newline="") as file:
            for r in csv.DictReader(file):
                if r["period"] == str(evaluation_year) and r["branch_id"] == branch_id:
                    rows.append(EvaluationInput(
                        dataset_id, evaluation_year, r["branch_id"],
                        r["branch_name"], r["item_id"], r["actual"] or None,
                        r["target"] or None, r["opening"] or None, r["closing"] or None
                    ))
        return rows


def _api_nullable_number(value):
    # TiDB Data Service was observed to serialize SQL NULL as an empty string
    # for DECIMAL columns. Only normalize that sentinel; keep numeric zero and
    # all other values for the engine's existing validation.
    return None if value == "" else value


class TiDBAPIProvider:
    source_name = "TIDB_DATA_SERVICE"

    def __init__(self, url, public_key, private_key, *, session=None, timeout=30):
        import requests
        from requests.auth import HTTPDigestAuth
        parsed = urlparse(url)
        if (parsed.scheme != "https" or not parsed.hostname
                or not parsed.hostname.endswith(".data.tidbcloud.com")
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or "/endpoint/" not in parsed.path):
            raise EvaluationError("请使用 TiDB 官方区域 HTTPS Endpoint URL（不含查询参数）")
        if not public_key or not private_key:
            raise EvaluationError("TiDB API 凭证未配置")
        self.url = url
        self.auth = HTTPDigestAuth(public_key, private_key)
        self.session = session if session is not None else requests.Session()
        self.timeout = timeout

    def get_branch_inputs(self, dataset_id, evaluation_year, branch_id):
        import requests
        try:
            response = self.session.get(
                self.url, params={"dataset_id": dataset_id,
                    "evaluation_year": evaluation_year, "branch_id": branch_id},
                auth=self.auth, timeout=self.timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise EvaluationError("TiDB API 网络请求失败: " + type(exc).__name__) from None
        if response.status_code != 200:
            raise EvaluationError(f"TiDB API HTTP {response.status_code}")
        try:
            data = response.json(parse_float=Decimal)["data"]
            if data["result"]["code"] != 200:
                raise EvaluationError("TiDB SQL 执行失败，状态码: " + str(data["result"]["code"]))
            rows = data["rows"]
            if not isinstance(rows, list) or int(data["result"]["row_count"]) != len(rows):
                raise ValueError("invalid row count")
            result = []
            for r in rows:
                if isinstance(r["evaluation_year"], bool) or str(r["evaluation_year"]) != str(evaluation_year):
                    raise EvaluationError("TiDB 返回的年度不匹配")
                result.append(EvaluationInput(
                    r["dataset_id"], evaluation_year, r["branch_id"], r["branch_name"],
                    r["item_id"], _api_nullable_number(r["actual_value"]),
                    _api_nullable_number(r["target_value"]),
                    _api_nullable_number(r["opening_value"]),
                    _api_nullable_number(r["closing_value"])))
            if any(r.dataset_id != dataset_id or r.branch_id != branch_id for r in result):
                raise EvaluationError("TiDB 返回的数据集或机构不匹配")
            return result
        except EvaluationError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError):
            raise EvaluationError("TiDB API 响应结构异常") from None

