"""Read-only, context-bound TiDB Facts adapter; SIMULATION_ONLY."""
from __future__ import annotations

import os
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

from spec_calculation import CalculationContext, EvaluationError
from tidb_source import get_data_service_json, DataServiceError

SPEC_KEY = ("specification_id",)
INPUT_KEY = ("owner_specification_id", "expression_id", "node_id", "data_input_id")


class FactReadError(EvaluationError):
    """No fallback; compatible with the existing executor's failure handling."""


def _endpoint(url, path):
    try:
        p = urlsplit(url)
        valid = (p.scheme == "https" and p.hostname
                 and p.hostname.endswith(".data.tidbcloud.com")
                 and p.port in (None, 443) and not p.username and not p.password
                 and not p.query and not p.fragment
                 and p.path.endswith("/endpoint/" + path))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise FactReadError("Invalid TiDB HTTPS endpoint: " + path)
    return url


@dataclass(frozen=True)
class TiDBFactsConfig:
    specification_url: str
    data_input_url: str
    public_key: str = field(repr=False)
    private_key: str = field(repr=False)

    def __post_init__(self):
        _endpoint(self.specification_url, "query_specification_facts")
        _endpoint(self.data_input_url, "query_data_input_facts")
        if not all(isinstance(x, str) and x.strip() for x in
                   (self.public_key, self.private_key)):
            raise FactReadError("Missing Data Service API credentials")

    @classmethod
    def from_env(cls):
        names = ("TIDB_SPECIFICATION_FACTS_URL", "TIDB_DATA_INPUT_FACTS_URL",
                 "TIDB_PUBLIC_KEY", "TIDB_PRIVATE_KEY")
        missing = [n for n in names if not os.getenv(n, "").strip()]
        if missing:
            raise FactReadError("Missing environment variables: " + ", ".join(missing))
        return cls(*(os.environ[n].strip() for n in names))


def _get_json(config, url, params):
    # Reuse the same verified HTTPS transport; preserve legacy G5 error contracts.
    try:
        return get_data_service_json(config, url, params)
    except DataServiceError as exc:
        if exc.kind == "DEPENDENCY_UNAVAILABLE":
            message = "Install requests in the project Python environment"
        elif exc.kind == "INVALID_JSON":
            message = "Data Service response is not valid JSON"
        elif exc.http_status is not None:
            message = f"Data Service HTTP {exc.http_status}"
        else:
            message = "Data Service transport failed or timed out"
        raise FactReadError(message) from None


def _rows(payload):
    if not isinstance(payload, dict) or payload.get("type") != "sql_endpoint":
        raise FactReadError("Unexpected endpoint response type")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise FactReadError("Missing response data")
    result, rows = data.get("result"), data.get("rows")
    if not isinstance(result, dict) or result.get("code") != 200:
        raise FactReadError("Data Service SQL execution failed")
    if not isinstance(rows, list) or result.get("row_count") != len(rows):
        raise FactReadError("Invalid or incomplete result rows")
    limit = result.get("limit")
    if limit is not None and (type(limit) is not int or limit <= len(rows)):
        raise FactReadError("Result may be truncated; do not calculate with partial data")
    return rows


class TiDBFacts:
    """One instance per calculation context; lazy fetch once per fact type."""
    source_name = "TIDB_DATA_SERVICE_SIMULATION"

    def __init__(self, config: TiDBFactsConfig, context: CalculationContext, *, transport=_get_json):
        context.validate()
        self._context = context
        self._config = config
        self._transport = transport
        self._cache = {}
        self._failures = {}
        self._diagnostics = []
        self._evidence_sink = None
        self._access_guard = None
        self._accesses = {}
        self._captured = {}

    def attach_evidence_sink(self, sink, guard):
        """Internal G5 handoff. Attach before any access; never adopt an old cache."""
        if self._evidence_sink is not None or self._cache or self._failures or self._accesses:
            raise FactReadError('Cannot attach evidence to a previously used fact provider')
        if not callable(sink) or not callable(guard):
            raise FactReadError('Evidence sink and access guard are required')
        self._evidence_sink, self._access_guard = sink, guard

    def _emit(self, event, payload):
        if self._evidence_sink is not None:
            self._evidence_sink(event, payload)

    def access_reference(self, kind):
        return self._accesses.get(kind)

    def exact_evidence(self, kind, key):
        """Only a successfully selected and recorded fact; never enumerate the batch."""
        return dict(self._captured[(kind, tuple(key))]) if (kind, tuple(key)) in self._captured else None

    @staticmethod
    def _at():
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _projection_digest(index):
        # Hash the validated API fact fields, not the raw HTTP body. No extra
        # returned fields, unrelated values or raw response are persisted.
        rows = [{'identity': list(key), 'value': format(value, 'f'),
                 'unit_code': unit, 'source_ref': source}
                for key, (value, unit, source) in sorted(index.items())]
        data = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        return sha256(data.encode('utf-8')).hexdigest()

    @staticmethod
    def _access_error(exc):
        # Only known adapter errors are exposed, never arbitrary transport text.
        msg = str(exc)
        mapping = {
            'Install requests in the project Python environment':'DEPENDENCY_UNAVAILABLE',
            'Data Service transport failed or timed out':'TRANSPORT_OR_TIMEOUT',
            'Data Service response is not valid JSON':'INVALID_JSON',
            'Unexpected endpoint response type':'INVALID_RESPONSE_TYPE',
            'Missing response data':'MISSING_RESPONSE_DATA',
            'Data Service SQL execution failed':'ENDPOINT_EXECUTION_FAILED',
            'Invalid or incomplete result rows':'INVALID_ROW_COUNT',
            'Result may be truncated; do not calculate with partial data':'POSSIBLE_TRUNCATION',
            'Returned fact context mismatch':'CONTEXT_MISMATCH',
            'Non-simulation fact rejected':'DATA_SCOPE_REJECTED',
            'Invalid or duplicate fact identity':'INVALID_OR_DUPLICATE_IDENTITY',
            'Invalid or missing fact value':'INVALID_FACT_VALUE',
            'Invalid decimal fact value':'INVALID_DECIMAL',
            'Non-finite fact value':'NON_FINITE_VALUE',
            'Missing fact provenance':'MISSING_PROVENANCE',
            'Invalid unit metadata':'INVALID_UNIT_METADATA',
        }
        if msg in mapping:
            return mapping[msg], msg
        if re.fullmatch(r'Data Service HTTP [1-5][0-9]{2}', msg):
            return 'HTTP_ERROR', msg
        return 'FACT_ACCESS_REJECTED', 'Fact access rejected by adapter'

    @property
    def diagnostics(self):
        return tuple(self._diagnostics)

    def _index(self, kind, ctx):
        if ctx != self._context:
            raise FactReadError("Fact context mismatch")
        if kind in self._failures:
            raise FactReadError(self._failures[kind])
        if kind not in self._cache:
            keys, url = ((SPEC_KEY, self._config.specification_url) if kind == "specification"
                         else (INPUT_KEY, self._config.data_input_url))
            params = asdict(ctx)
            access = None
            observed = None
            phase = 'TRANSPORT_OR_RESPONSE_DECODING'
            if self._evidence_sink is not None:
                self._access_guard()
                access = {'accessId': 'data-access:' + uuid4().hex,
                          'provider': self.source_name, 'factType': kind,
                          'endpoint': urlsplit(url).path.rsplit('/', 1)[-1],
                          'endpointFingerprint': sha256(url.encode('utf-8')).hexdigest(),
                          'context': params, 'dataScope': 'SIMULATION_ONLY',
                          'startedAt': self._at(), 'readScope': 'CONTEXT_BATCH'}
                self._emit('DATA_ACCESS_STARTED', access)
                self._accesses[kind] = access['accessId']
                # Do not start transport if the start event could not be stored
                # or authorization was revoked while writing it.
                self._access_guard()
            try:
                payload = self._transport(self._config, url, params)
                phase = 'RESPONSE_VALIDATION'
                if isinstance(payload, dict) and isinstance(payload.get('data'), dict) and isinstance(payload['data'].get('rows'), list):
                    observed = len(payload['data']['rows'])
                rows = _rows(payload)
                result = {}
                for row in rows:
                    if not isinstance(row, dict) or any(row.get(k) != v for k, v in params.items()):
                        raise FactReadError("Returned fact context mismatch")
                    if row.get("data_scope") != "SIMULATION_ONLY":
                        raise FactReadError("Non-simulation fact rejected")
                    key = tuple(row.get(k) for k in keys)
                    if any(not isinstance(k, str) or not k.strip() for k in key) or key in result:
                        raise FactReadError("Invalid or duplicate fact identity")
                    raw = row.get("value")
                    if not isinstance(raw, (str, int, Decimal)) or isinstance(raw, bool):
                        raise FactReadError("Invalid or missing fact value")
                    try:
                        val = Decimal(str(raw))
                    except (ValueError, ArithmeticError):
                        raise FactReadError("Invalid decimal fact value") from None
                    if not val.is_finite():
                        raise FactReadError("Non-finite fact value")
                    if "unit_code" not in row or not isinstance(row.get("source_ref"), str) or not row["source_ref"].strip():
                        raise FactReadError("Missing fact provenance")
                    unit = row["unit_code"]
                    if unit is not None and (not isinstance(unit, str) or not unit.strip()):
                        raise FactReadError("Invalid unit metadata")
                    result[key] = (val, unit, row["source_ref"])
                if access is not None:
                    self._emit('DATA_ACCESS_SUCCEEDED', {
                        'accessId': access['accessId'], 'completedAt': self._at(),
                        'status': 'VALIDATED', 'returnedRowCount': len(rows),
                        'responseDigest': self._projection_digest(result),
                        'digestScope': 'VALIDATED_FACT_PROJECTION_V1'})
                self._cache[kind] = result
            except FactReadError as exc:
                if access is not None:
                    code, message = self._access_error(exc)
                    self._emit('DATA_ACCESS_FAILED', {
                        'accessId': access['accessId'], 'completedAt': self._at(),
                        'status': 'FAILED', 'errorPhase': phase,
                        'errorCode': code, 'message': message, 'observedRowCount': observed})
                    self._failures[kind] = message
                    self._diagnostics.append((kind, message))
                    raise FactReadError(message) from None
                self._failures[kind] = str(exc)
                self._diagnostics.append((kind, str(exc)))
                raise
        return self._cache[kind]

    def _lookup(self, kind, key, ctx):
        index = self._index(kind, ctx)
        if key not in index:
            self._diagnostics.append((kind, "Missing exact fact: " + repr(key)))
            raise FactReadError("Missing exact fact: " + repr(key))
        if self._evidence_sink is not None and (kind, key) not in self._captured:
            value, unit, source = index[key]
            fact = {'factEvidenceId': 'fact-evidence:' + uuid4().hex,
                    'accessId': self._accesses[kind], 'factType': kind,
                    'identity': key, 'context': asdict(ctx), 'dataScope': 'SIMULATION_ONLY',
                    'value': value, 'unit_code': unit, 'source_ref': source}
            self._emit('FACT_CAPTURED', fact)
            self._captured[(kind, key)] = fact
        return index[key]

    def specification(self, sid, ctx):
        return self._lookup("specification", (sid,), ctx)[0]

    def data_input(self, sid, eid, node, did, ctx):
        return self._lookup("data_input", (sid, eid, node, did), ctx)[0]

    def evidence(self):
        """Only fetched row metadata; not proof of business unit validity."""
        return {kind: [{"identity": key, "value": val, "unit_code": unit,
                        "source_ref": source} for key, (val, unit, source) in rows.items()]
                for kind, rows in self._cache.items()}
