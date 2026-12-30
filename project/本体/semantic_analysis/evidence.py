"""G3-E6: append-only decision evidence and historical G2 snapshots.

Internal trusted-server boundary, NOT an MCP input endpoint. No ontology or
business-fact writes, no graph replay, no database created at import time.
Hashes check integrity, not authenticity against a privileged store operator.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .models import AnalysisRecord, DecisionEvidenceStore, RetrievedKnowledge


class EvidenceError(ValueError):
    """Evidence is inaccessible, inconsistent or conflicts with history."""


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _hash(value):
    return sha256(_json(value).encode('utf-8')).hexdigest()


def new_analysis_id():
    return 'analysis-record:' + uuid4().hex


def _node_key(node):
    return node['entityType'], node['entityId']


def _check_graph(graph, graph_id):
    try:
        if graph['analysisSubgraphId'] != graph_id or graph['subgraphType'] != 'ANALYSIS_CANDIDATE':
            raise EvidenceError('Incorrect snapshot identity or type')
        if 'analysis:' + _hash({k: v for k, v in graph.items() if k != 'analysisSubgraphId'}) != graph_id:
            raise EvidenceError('G2 snapshot fingerprint mismatch')
        nodes = {_node_key(n): n for n in graph['nodes']}
        edges = {e['edgeId']: e for e in graph['edges']}
        if len(nodes) != len(graph['nodes']) or len(edges) != len(graph['edges']):
            raise EvidenceError('Duplicate graph evidence identity')
        if any(_node_key(e['from']) not in nodes or _node_key(e['to']) not in nodes for e in edges.values()):
            raise EvidenceError('Disconnected snapshot edge')
        return nodes, edges
    except (KeyError, TypeError) as exc:
        raise EvidenceError('Malformed G2 snapshot') from exc


def _check_decision(decision, graph):
    # Verify the original request binding, not a second traversal policy.
    RetrievedKnowledge(decision=decision, subgraph=graph)
    req = decision.request
    try:
        if (sorted(map(_node_key, req['seedNodes'])) != sorted(map(_node_key, graph['seedNodes']))
                or sorted(req['profiles']) != sorted(graph['profiles'])
                or req['analysisIntent'] != graph['analysisIntent']
                or req['traversalLimits'] != graph['traversalLimits']
                or req['detail'] != 'full'):
            raise EvidenceError('Snapshot does not match recorded retrieval request')
        scope, archived = req['domainScope'], graph['domainScope']
        for key in ('primaryDomainIds', 'secondaryDomainIds'):
            if sorted(scope[key]) != sorted(archived[key]):
                raise EvidenceError('Snapshot domain scope mismatch')
        for key in ('allowCrossDomain', 'includeSecondaryMemberships'):
            if scope[key] != archived[key]:
                raise EvidenceError('Snapshot domain scope mismatch')
    except (KeyError, TypeError) as exc:
        raise EvidenceError('Malformed recorded retrieval request') from exc


def _graph_ids(record):
    return sorted({r.analysisSubgraphId for r in record.retrievals if r.analysisSubgraphId is not None})


def _check_record(record, graphs):
    if set(graphs) != set(_graph_ids(record)):
        raise EvidenceError('Record / snapshot membership mismatch')
    indexes = {gid: _check_graph(graph, gid) for gid, graph in graphs.items()}
    for decision in record.retrievals:
        if decision.analysisSubgraphId is not None:
            _check_decision(decision, graphs[decision.analysisSubgraphId])
    for proposal in record.proposals:
        refs = list(proposal.verifiedEvidence)
        refs.extend(e for c in proposal.claimVerifications for e in c.evidence)
        for ref in refs:
            nodes, edges = indexes[ref.analysisSubgraphId]
            if any(n.key() not in nodes for n in ref.nodeRefs) or any(e not in edges for e in ref.edgeIds):
                raise EvidenceError('Verified evidence references absent historical object')
        # E5 owns semantic validation; preserve its statuses and exact evidence.
        # Untrusted original hints/claims may legitimately refer to missing objects.


def _envelope(analysis_id, revision, created, parent, record_sha, graph_ids):
    return {'analysisId': analysis_id, 'revision': revision, 'createdAt': created,
            'previousRevisionHash': parent, 'recordHash': record_sha, 'graphIds': graph_ids}


class SQLiteDecisionEvidenceStore:
    """Explicitly configured single-file adapter. No default path or auto-enable."""
    def __init__(self, path):
        self.path = Path(path).expanduser().absolute()
        if not self.path.parent.is_dir() or self.path.is_dir():
            raise EvidenceError('Evidence path must be a file in an existing directory')
        with self._transaction(write=True) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone():
                    raise EvidenceError('Refusing to initialize an unrelated SQLite database')
                for sql in (
                    'CREATE TABLE revisions (analysis_id TEXT NOT NULL, revision INTEGER NOT NULL, '
                    'created TEXT NOT NULL, parent_sha TEXT, record_json TEXT NOT NULL, record_sha TEXT NOT NULL, '
                    'revision_sha TEXT NOT NULL, PRIMARY KEY (analysis_id, revision))',
                    'CREATE TABLE snapshots (graph_id TEXT PRIMARY KEY, graph_json TEXT NOT NULL, graph_sha TEXT NOT NULL)',
                    'CREATE TABLE revision_graphs (analysis_id TEXT NOT NULL, revision INTEGER NOT NULL, graph_id TEXT NOT NULL, '
                    'PRIMARY KEY (analysis_id, revision, graph_id), FOREIGN KEY (analysis_id, revision) '
                    'REFERENCES revisions(analysis_id, revision), FOREIGN KEY (graph_id) REFERENCES snapshots(graph_id))',
                    'PRAGMA user_version=1',
                ):
                    db.execute(sql)
            elif version != 1:
                raise EvidenceError('Unsupported evidence schema version')

    @contextmanager
    def _transaction(self, *, write=False):
        # Read operations use SQLite read-only URI mode; never recreate a lost store.
        db = sqlite3.connect(str(self.path) if write else self.path.as_uri() + '?mode=ro',
                             uri=not write, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _snapshot(self, db, gid):
        row = db.execute('SELECT graph_json, graph_sha FROM snapshots WHERE graph_id=?', (gid,)).fetchone()
        if row is None:
            raise EvidenceError('Missing stored snapshot')
        graph = json.loads(row['graph_json'])
        if _hash(graph) != row['graph_sha']:
            raise EvidenceError('Stored snapshot checksum mismatch')
        _check_graph(graph, gid)
        return graph

    def _read_history(self, db, analysis_id):
        rows = db.execute('SELECT * FROM revisions WHERE analysis_id=? ORDER BY revision', (analysis_id,)).fetchall()
        history, parent = [], None
        for number, row in enumerate(rows, 1):
            # Hash the original serialized payload so newly introduced optional
            # runtime fields do not invalidate historical E6 revision checksums.
            value = json.loads(row['record_json'])
            record = AnalysisRecord.model_validate(value)
            gids = [r[0] for r in db.execute('SELECT graph_id FROM revision_graphs WHERE analysis_id=? AND revision=? ORDER BY graph_id',
                                           (analysis_id, number))]
            envelope = _envelope(analysis_id, number, row['created'], parent, _hash(value), gids)
            if (row['revision'] != number or record.analysisId != analysis_id or record.revision != number
                    or row['parent_sha'] != parent or row['record_sha'] != envelope['recordHash']
                    or row['revision_sha'] != _hash(envelope) or gids != _graph_ids(record)):
                raise EvidenceError('Revision integrity / chain mismatch')
            parent = row['revision_sha']
            history.append((dict(envelope, revisionHash=parent), record))
        return history

    def save(self, record: AnalysisRecord, snapshots: list[RetrievedKnowledge] | None = None) -> None:
        record = AnalysisRecord.model_validate(record.model_dump(mode='json'))
        decisions = {r.retrievalId: r for r in record.retrievals}
        supplied = {}
        for item in snapshots or []:
            item = RetrievedKnowledge.model_validate(item.model_dump(mode='json'))
            if decisions.get(item.decision.retrievalId) != item.decision:
                raise EvidenceError('Snapshot is not bound to a recorded retrieval decision')
            gid = item.decision.analysisSubgraphId
            _check_graph(item.subgraph, gid)
            if gid in supplied and supplied[gid] != item.subgraph:
                raise EvidenceError('Conflicting snapshot payload')
            supplied[gid] = item.subgraph
        with self._transaction(write=True) as db:
            history = self._read_history(db, record.analysisId)
            prior_ids = {gid for meta, _ in history for gid in meta['graphIds']}
            graphs = {}
            for gid in _graph_ids(record):
                if gid in prior_ids:
                    graphs[gid] = self._snapshot(db, gid)
                    if gid in supplied and supplied[gid] != graphs[gid]:
                        raise EvidenceError('Snapshot conflicts with historical evidence')
                elif gid in supplied:
                    graphs[gid] = supplied[gid]
                else:
                    raise EvidenceError('Missing trusted snapshot for revision')
            _check_record(record, graphs)
            if record.revision <= len(history):
                if history[record.revision - 1][1] == record:
                    return  # Idempotent retry, never overwrite.
                raise EvidenceError('Existing revision cannot be changed')
            if record.revision != len(history) + 1:
                raise EvidenceError('Revision must follow the latest historical revision')
            if history and history[0][1].intent.originalQuestion != record.intent.originalQuestion:
                raise EvidenceError('Original question belongs to the immutable analysis identity')
            parent = history[-1][0]['revisionHash'] if history else None
            created = datetime.now(timezone.utc).isoformat()
            value = record.model_dump(mode='json')
            envelope = _envelope(record.analysisId, record.revision, created, parent, _hash(value), sorted(graphs))
            db.execute('INSERT INTO revisions VALUES (?,?,?,?,?,?,?)', (record.analysisId, record.revision, created,
                       parent, _json(value), envelope['recordHash'], _hash(envelope)))
            for gid, graph in graphs.items():
                if db.execute('SELECT 1 FROM snapshots WHERE graph_id=?', (gid,)).fetchone():
                    if self._snapshot(db, gid) != graph:
                        raise EvidenceError('Content-addressed snapshot already differs')
                else:
                    db.execute('INSERT INTO snapshots VALUES (?,?,?)', (gid, _json(graph), _hash(graph)))
                db.execute('INSERT INTO revision_graphs VALUES (?,?,?)', (record.analysisId, record.revision, gid))

    def _read_revision(self, db, analysis_id, revision):
        history = self._read_history(db, analysis_id)
        if not history:
            return None
        if revision is None:
            revision = len(history)
        if type(revision) is not int or not 1 <= revision <= len(history):
            return None
        meta, record = history[revision - 1]
        graphs = {gid: self._snapshot(db, gid) for gid in meta['graphIds']}
        _check_record(record, graphs)
        return meta, record, graphs

    def load(self, analysis_id, revision=None):
        with self._transaction() as db:
            result = self._read_revision(db, analysis_id, revision)
            return result[1] if result else None

    def history(self, analysis_id):
        with self._transaction() as db:
            return [meta for meta, _ in self._read_history(db, analysis_id)]

    def load_graph(self, analysis_id, revision, graph_id):
        with self._transaction() as db:
            result = self._read_revision(db, analysis_id, revision)
            if not result or graph_id not in result[2]:
                raise EvidenceError('Snapshot not associated with selected analysis revision')
            return result[2][graph_id]


class DecisionTraceService:
    """Read historical evidence, without ontology traversal or execution."""
    def __init__(self, store: DecisionEvidenceStore):
        self.store = store

    def trace(self, analysis_id, revision=None, *, proposal_id=None, graph_id=None):
        record = self.store.load(analysis_id, revision)
        if record is None:
            raise EvidenceError('Analysis revision not found')
        proposals = [p for p in record.proposals if proposal_id is None or p.proposal.proposalId == proposal_id]
        if proposal_id is not None and not proposals:
            raise EvidenceError('Proposal not found in analysis revision')
        gids = _graph_ids(record)
        if graph_id is not None and graph_id not in gids:
            raise EvidenceError('Snapshot not associated with selected analysis revision')
        summaries = []
        for gid in gids:
            graph = self.store.load_graph(analysis_id, record.revision, gid)
            summaries.append({'analysisSubgraphId': gid, 'nodeCount': len(graph['nodes']), 'edgeCount': len(graph['edges']),
                              'coverage': graph['coverage'], 'knowledgeIntegrity': graph['knowledgeIntegrity'],
                              'snapshotStatus': 'HISTORICAL_SNAPSHOT'})
        value = record.model_dump(mode='json')
        value['proposals'] = [p.model_dump(mode='json') for p in proposals]
        return {'record': value, 'revisionMetadata': next(m for m in self.store.history(analysis_id) if m['revision'] == record.revision),
                'snapshots': summaries, 'snapshot': self.store.load_graph(analysis_id, record.revision, graph_id) if graph_id else None,
                'traceScope': 'ANALYSIS_DECISION_AND_ONTOLOGY_KNOWLEDGE', 'executionAuthorized': False,
                'factExecutionEvidenceStatus': 'NOT_CAPTURED_IN_G3', 'conclusionEvidenceStatus': 'NOT_CAPTURED_IN_G3'}

    def trace_object(self, analysis_id, revision, graph_id, *, entity=None, edge_id=None):
        if (entity is None) == (edge_id is None):
            raise EvidenceError('Select exactly one node or edge')
        record = self.store.load(analysis_id, revision)
        if record is None:
            raise EvidenceError('Analysis revision not found')
        graph = self.store.load_graph(analysis_id, record.revision, graph_id)
        nodes, edges = _check_graph(graph, graph_id)
        key = _node_key(entity) if entity is not None else edge_id
        obj = (nodes if entity is not None else edges).get(key)
        if obj is None:
            raise EvidenceError('Evidence object not found')
        def contains(ref):
            return ref.analysisSubgraphId == graph_id and (key in [n.key() for n in ref.nodeRefs] if entity is not None else key in ref.edgeIds)
        return {'analysisId': analysis_id, 'revision': record.revision, 'analysisSubgraphId': graph_id,
                'object': obj, 'retrievalIds': [d.retrievalId for d in record.retrievals if d.analysisSubgraphId == graph_id],
                'proposalIds': [p.proposal.proposalId for p in record.proposals if any(contains(r) for r in p.verifiedEvidence)],
                'claimRefs': [{'proposalId': p.proposal.proposalId, 'claimId': c.claim.claimId, 'status': c.status}
                              for p in record.proposals for c in p.claimVerifications if any(contains(r) for r in c.evidence)],
                'snapshotStatus': 'HISTORICAL_SNAPSHOT'}
