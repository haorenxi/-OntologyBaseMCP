"""G4: reference-driven plans, append-only validation and local operator decisions.

No fact API, calculation execution, SQL generation or ontology changes. SQLite
SQL below is only internal evidence storage. Local operator approval trusts the
OS account/terminal, not an authenticated enterprise identity. Never expose it
as an MCP operation or treat model-reported selections as approval.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from .evidence import EvidenceError, SQLiteDecisionEvidenceStore, _hash, _json
from .models import Contract, Identifier, ReasonText
from .mysql_recipe import FactRecipe, check_recipes


class PlanContext(Contract):
    datasetId: Identifier | None = None
    organizationId: Identifier | None = None
    organizationLevel: Identifier | None = None
    periodType: Identifier | None = None
    periodKey: Identifier | None = None


class PlanTarget(Contract):
    taskId: Identifier
    specificationId: Identifier
    context: PlanContext = Field(default_factory=PlanContext)


class PlanOperation(Contract):
    taskId: Identifier
    operation: Literal['DIFFERENCE', 'PERCENT_CHANGE', 'SHARE']
    # Ordered operands: current minus/divided by baseline, or part / total.
    inputTaskIds: list[Identifier] = Field(min_length=2, max_length=2)
    objective: ReasonText


class KnowledgeTask(Contract):
    taskId: Identifier
    proposalId: Identifier
    taskType: Literal['EXPLAIN_RELATION','REVIEW_RULE','ASSESS_RESOURCE_FEASIBILITY','FORMULATE_HYPOTHESIS']
    objective: ReasonText
    specificationIds: list[Identifier] = Field(default_factory=list,max_length=8)


class PlanContent(Contract):
    analysisId: Identifier
    analysisRevision: int = Field(ge=1)
    selectedProposalIds: list[Identifier] = Field(min_length=1, max_length=20)
    objective: ReasonText
    reportedUserScope: ReasonText
    targets: list[PlanTarget] = Field(default_factory=list, max_length=20)
    operations: list[PlanOperation] = Field(default_factory=list, max_length=20)
    knowledgeTasks: list[KnowledgeTask] = Field(default_factory=list,max_length=20)
    resourceEvidenceIds: list[Identifier] = Field(default_factory=list,max_length=8)
    factRecipes: list[FactRecipe] = Field(default_factory=list,max_length=64)
    analysisMode: Literal["AUTO","KNOWLEDGE_ANALYSIS","FACT_ANALYSIS"] = "AUTO"

    @model_validator(mode='after')
    def valid_tasks(self):
        if self.analysisMode=="KNOWLEDGE_ANALYSIS" and (self.targets or self.operations):
            raise ValueError("Knowledge analysis does not contain numerical targets or operations")
        ids = [t.taskId for t in self.targets] + [o.taskId for o in self.operations] + [k.taskId for k in self.knowledgeTasks]
        if len(set(self.resourceEvidenceIds))!=len(self.resourceEvidenceIds) or any(t.proposalId not in self.selectedProposalIds or len(set(t.specificationIds))!=len(t.specificationIds) for t in self.knowledgeTasks):
            raise ValueError("Invalid knowledge task or resource evidence references")
        if len(ids) != len(set(ids)) or len(set(self.selectedProposalIds)) != len(self.selectedProposalIds):
            raise ValueError('duplicate task or proposal identity')
        roots = {t.taskId for t in self.targets}
        if any(len(set(o.inputTaskIds)) != 2 or not set(o.inputTaskIds) <= roots for o in self.operations):
            raise ValueError('analysis operations require two distinct metric tasks; formula dependencies belong to G2')
        if any(r.taskId not in roots or r.resourceEvidenceId not in self.resourceEvidenceIds for r in self.factRecipes) or len({(r.taskId,r.factId) for r in self.factRecipes})!=len(self.factRecipes):
            raise ValueError("Invalid recipe target, resource evidence or duplicate fact")
        keys = [_json([t.specificationId, t.context.model_dump()]) for t in self.targets]
        if len(keys) != len(set(keys)):
            raise ValueError('duplicate specification/context target')
        return self


class PlanCreateRequest(Contract):
    action: Literal['PLAN_CREATE']
    plan: PlanContent


class PlanRevisionRequest(Contract):
    action: Literal['PLAN_REVISE']
    analysisPlanId: Identifier
    expectedRevision: int = Field(ge=1)
    plan: PlanContent


class PlanValidateRequest(Contract):
    action: Literal['PLAN_VALIDATE']
    analysisPlanId: Identifier
    expectedRevision: int = Field(ge=1)
    checkFactPresence: bool = False


class PlanTraceRequest(Contract):
    action: Literal['PLAN_TRACE']
    analysisPlanId: Identifier
    revision: int | None = Field(default=None, ge=1)
    section: Literal['summary', 'plan', 'history', 'events', 'executionGraph', 'resourceEvidence'] = 'summary'
    taskId: Identifier | None = None
    resourceEvidenceId: Identifier | None = None
    graphSection: Literal['nodes','edges','selectedDependencies','factRequirements','issues','reviewWarnings','knowledgeGaps','plannerOutput'] | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=30)
    detail: Literal['summary', 'full'] = 'summary'


def _now():
    return datetime.now(timezone.utc).isoformat()


def _page(rows, offset, limit):
    if offset > len(rows):
        raise EvidenceError('分页偏移超过实际记录数量')
    end = min(offset + limit, len(rows))
    return {'items': rows[offset:end], 'total': len(rows), 'offset': offset, 'nextOffset': end if end < len(rows) else None}


class PlanStore:
    """Separate append-only tables inside the existing G3 database, no migration of G3 rows."""
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _init(db):
        db.execute('CREATE TABLE IF NOT EXISTS g4_plan_revisions (plan_id TEXT NOT NULL, revision INTEGER NOT NULL, '
                   'payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(plan_id, revision))')
        db.execute('CREATE TABLE IF NOT EXISTS g4_plan_events (plan_id TEXT NOT NULL, revision INTEGER NOT NULL, '
                   'seq INTEGER NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(plan_id, revision, seq), '
                   'FOREIGN KEY(plan_id,revision) REFERENCES g4_plan_revisions(plan_id,revision))')

    def _history(self, db, pid):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='g4_plan_revisions'").fetchone():
            return []
        result, parent = [], None
        for idx, row in enumerate(db.execute('SELECT * FROM g4_plan_revisions WHERE plan_id=? ORDER BY revision', (pid,)), 1):
            data = json.loads(row['payload'])
            if (row['revision'] != idx or data['analysisPlanId'] != pid or data['revision'] != idx
                    or data['previousHash'] != parent or _hash(data) != row['digest']):
                raise EvidenceError('G4 plan history integrity failure')
            PlanContent.model_validate(data['plan'])
            parent = row['digest']
            result.append(dict(data, planHash=parent))
        return result

    def _events(self, db, row):
        pid, rev = row['analysisPlanId'], row['revision']
        result, parent = [], None
        for seq, item in enumerate(db.execute('SELECT * FROM g4_plan_events WHERE plan_id=? AND revision=? ORDER BY seq', (pid,rev)), 1):
            data = json.loads(item['payload'])
            if (item['seq'] != seq or data['seq'] != seq or data['planHash'] != row['planHash']
                    or data['previousHash'] != parent or _hash(data) != item['digest']):
                raise EvidenceError('G4 event integrity failure')
            parent = item['digest']
            result.append(dict(data, eventHash=parent))
        return result

    def read(self, pid, revision=None):
        with self.store._transaction() as db:
            history = self._history(db,pid)
            if not history or (revision is not None and not 1 <= revision <= len(history)):
                raise EvidenceError('分析计划版本不存在')
            row = history[(revision or len(history))-1]
            return row, self._events(db,row), history

    def save(self, pid, expected, content):
        with self.store._transaction(write=True) as db:
            self._init(db)
            history = self._history(db,pid)
            if len(history) != expected:
                raise EvidenceError('计划版本已变化，请先读取最新记录')
            if history and history[0]['plan']['analysisId'] != content.analysisId:
                raise EvidenceError('计划不能更换分析身份；请另建计划')
            if history and any(e['kind']=='CANCELLED' for e in self._events(db,history[-1])):
                raise EvidenceError('已取消的计划不能修订；请另建计划')
            data = {'analysisPlanId':pid, 'revision':expected+1, 'createdAt':_now(),
                    'previousHash':history[-1]['planHash'] if history else None, 'plan':content.model_dump(mode='json')}
            db.execute('INSERT INTO g4_plan_revisions VALUES (?,?,?,?)',(pid,expected+1,_json(data),_hash(data)))
        return self.read(pid,expected+1)

    def append(self, row, previous, kind, payload):
        with self.store._transaction(write=True) as db:
            history = self._history(db,row['analysisPlanId'])
            if not history or history[-1]['planHash'] != row['planHash']:
                raise EvidenceError('旧计划版本不可新增确认或校验事件')
            events = self._events(db,row)
            if (events[-1]['eventHash'] if events else None) != previous:
                raise EvidenceError('计划事件已变化，请重新读取')
            if any(e['kind']=='CANCELLED' for e in events):
                raise EvidenceError('计划已取消')
            data = {'seq':len(events)+1,'planHash':row['planHash'],'previousHash':previous,'createdAt':_now(),
                    'kind':kind,'payload':payload}
            db.execute('INSERT INTO g4_plan_events VALUES (?,?,?,?,?)',(row['analysisPlanId'],row['revision'],data['seq'],_json(data),_hash(data)))


def _last(events, kind):
    return next((e for e in reversed(events) if e['kind']==kind),None)


def _head(events):
    return events[-1]['eventHash'] if events else None


def execution_knowledge_hash(ontology, graph):
    """Task-local evidence: full registered entity payloads plus projected graph/plan.

    Conservative comparison: changes to referenced entity metadata may also require
    revalidation; unrelated entities are not hashed. Old G4 events stay immutable.
    """
    rows = [{'type': n['entityType'], 'id': n['entityId'],
             'entity': ontology.entities[n['entityType']][n['entityId']]}
            for n in graph['nodes']]
    return _hash({'graph': graph, 'entities': rows})


def operation_check(op, targets, checked, *, strict_recipes=False):
    """Knowledge-only eligibility, before reading fact units or values."""
    a, b = [targets[x] for x in op.inputTaskIds]
    left, right = [checked[x] for x in op.inputTaskIds]
    issues = []
    if any(x['status'] not in ('READY','NEEDS_CONFIRMATION') for x in (left,right)):
        issues.append('DEPENDENCY_BLOCKED')
    if op.operation in ('DIFFERENCE','PERCENT_CHANGE'):
        if (a.specificationId != b.specificationId or any(getattr(a.context,k)!=getattr(b.context,k)
                for k in ('datasetId','organizationId','organizationLevel','periodType'))):
            issues.append('COMPARISON_SCOPE_MISMATCH')
        if (not a.context.periodKey or not b.context.periodKey or a.context.periodKey <= b.context.periodKey):
            issues.append('INVALID_COMPARISON_PERIOD_ORDER')
    else:
        # Narrow, deterministic part/total proof: direct unique term of a selected
        # additive total formula, with a distinct, identically scoped part task.
        # Neither names nor mere correlation/graph connectivity proves containment.
        graph = right.get('executionGraph') or {}
        steps = (graph.get('plannerOutput') or {}).get('steps', [])
        root = next((s for s in steps if s['specification_id']==b.specificationId), {})
        tree = root.get('tree') or {}
        terms = tree.get('operands', [])
        proof = (a.specificationId != b.specificationId and a.context == b.context
                 and tree.get('operator') == 'ADD' and all(set(t)=={'spec_ref'} for t in terms)
                 and len({t['spec_ref'] for t in terms})==len(terms)
                 and {'spec_ref':a.specificationId} in terms)
        if not proof:
            issues.append('PART_TOTAL_RELATION_NOT_VERIFIED')
    raw=[x.get('approvedFactRecipes',{}) for x in (left,right)]
    comparison={}
    if strict_recipes and any(raw):
        # For repeated measurements of one metric, evidence IDs and task IDs may differ;
        # the aggregation, scope, fields, predicates, dates and unit must agree.
        def signature(entries):
            return {k:{**{f:v for f,v in e['recipe'].items() if f not in ('taskId','resourceEvidenceId','semanticBasis','filters','marketValues')},
                       'filters':sorted((v['field'],sorted(set(v['values']))) for v in e['recipe'].get('filters',[])),
                       'marketValues':sorted(e['recipe'].get('marketValues') or [])} for k,e in entries.items()}
        if not all(raw):issues.append('MIXED_FACT_ACCESS_MODES')
        elif op.operation in ('DIFFERENCE','PERCENT_CHANGE') and signature(raw[0])!=signature(raw[1]):issues.append('FACT_RECIPE_CALIBER_MISMATCH')
        elif op.operation=='SHARE':
            # Exact part/total semantics need more than a unit and a graph edge.
            issues.append('RAW_PART_TOTAL_RECIPE_EQUIVALENCE_NOT_PROVEN')
        comparison={'recipeComparison':'BLOCKED' if any(x in issues for x in ('MIXED_FACT_ACCESS_MODES','FACT_RECIPE_CALIBER_MISMATCH','RAW_PART_TOTAL_RECIPE_EQUIVALENCE_NOT_PROVEN')) else 'MATCHED'}
    return {'taskId':op.taskId,'operation':op.operation,'inputTaskIds':op.inputTaskIds,
            'status':'BLOCKED' if issues else 'NEEDS_CONFIRMATION', 'issues':issues,
            'runtimeUnitCheckRequired':True,**comparison}


def _state(row, events, history):
    validation = _last(events,'VALIDATED')
    current = row['revision']==len(history)
    cancelled = bool(_last(events,'CANCELLED'))
    confirmation = _last(events,'CONFIRMED')
    valid_confirm = bool(confirmation and validation and confirmation['payload']['validationHash']==validation['eventHash'])
    auth = _last(events,'AUTHORIZED')
    revoke = _last(events,'REVOKED')
    grant = bool(current and not cancelled and valid_confirm and auth and auth['payload']['confirmationHash']==confirmation['eventHash']
                 and auth['payload'].get('validationHash')==validation['eventHash']
                 and (not revoke or revoke['seq']<auth['seq']))
    vp=validation['payload'] if validation else {}
    ks=vp.get('knowledgeAnalysisStatus','NOT_ASSESSED')
    ready=ks in ('READY','PARTIALLY_READY')
    plan_status = 'SUPERSEDED' if not current else 'CANCELLED' if cancelled else 'CONFIRMED' if valid_confirm else 'ANALYSIS_READY' if ready else 'NEEDS_CLARIFICATION' if validation and vp['missingContext'] else 'PENDING_CONFIRMATION' if validation else 'DRAFT' 
    return {'analysisPlanId':row['analysisPlanId'],'revision':row['revision'],'planHash':row['planHash'],
            'analysisId':row['plan']['analysisId'],'analysisRevision':row['plan']['analysisRevision'],
            'planStatus':plan_status,'validationStatus':validation['payload']['status'] if validation else 'NOT_VALIDATED',
            'authorizationStatus':'AUTHORIZED' if grant else 'REVOKED' if revoke and (not auth or revoke['seq']>auth['seq']) else 'INVALIDATED' if auth else 'NOT_AUTHORIZED',
            'authorizedTaskIds':auth['payload']['taskIds'] if grant else [], 'executionAuthorized':grant,
            'factAvailability':'NOT_CHECKED','factExecutionEvidenceStatus':'NOT_CAPTURED_IN_G4',
            'validationHash':validation['eventHash'] if validation else None,
            'analysisMode':row['plan'].get('analysisMode','AUTO'),'knowledgeAnalysisStatus':ks,'factValidationStatus':vp.get('factValidationStatus','NOT_ASSESSED'),
            'analysisContinuationAllowed':ready and current and not cancelled,'knowledgeBasis':'REGISTERED_PROJECT_KNOWLEDGE','businessApprovalInferred':False}


class PlanService:
    def __init__(self, ontology, store, *, resource_schema_loader=None, fact_reader=None):
        self.ontology, self.evidence, self.plans = ontology, store, PlanStore(store)
        self.resource_schema_loader=resource_schema_loader
        self.fact_reader=fact_reader

    def _source(self, content):
        record = self.evidence.load(content.analysisId,content.analysisRevision)
        if record is None:
            raise EvidenceError('G3分析记录版本不存在')
        by_id = {p.proposal.proposalId:p for p in record.proposals}
        if not set(content.selectedProposalIds)<=set(by_id):
            raise EvidenceError('候选方向必须引用指定G3历史版本中的真实proposalId')
        return record,[by_id[x] for x in content.selectedProposalIds]

    def _check_targets(self, content, record, proposals):
        # Only selected proposal targets and registered HAS_SPECIFICATION links
        # in the archived evidence may supply a metric root. Never infer from name.
        selected = {t.key() for p in proposals for t in p.proposal.targets}
        verified = {n.key() for p in proposals for ref in p.verifiedEvidence for n in ref.nodeRefs}
        specs = {i for t,i in selected & verified if t=='IndicatorSpecification'}
        indicators = {i for t,i in selected & verified if t=='IndicatorConcept'}
        gids = {e.analysisSubgraphId for p in proposals for e in p.verifiedEvidence}
        for gid in gids:
            g = self.evidence.load_graph(record.analysisId,record.revision,gid)
            for e in g['edges']:
                if e['relationType']=='HAS_SPECIFICATION' and e['from']['entityType']=='IndicatorConcept' and e['from']['entityId'] in indicators and e['to']['entityType']=='IndicatorSpecification':
                    specs.add(e['to']['entityId'])
        return specs

    def _attachments(self, content, record, proposals):
        from data_discovery_service import load_resource_evidence
        by_id={p.proposal.proposalId:p for p in proposals}
        for task in content.knowledgeTasks:
            p=by_id[task.proposalId]
            if p.evidenceStatus not in ('SUPPORTED','NEEDS_CLARIFICATION') or not p.verifiedEvidence or any(v.status=='FAIL' for v in p.validationChecks):
                raise EvidenceError('Knowledge task requires supported proposal evidence')
            if not set(task.specificationIds)<=self._check_targets(content,record,[p]):
                raise EvidenceError('Knowledge task specification outside selected proposal evidence')
        declared={t.specificationId for t in content.targets}|{sid for t in content.knowledgeTasks for sid in t.specificationIds}
        attachments=[]
        for rid in content.resourceEvidenceIds:
            data=load_resource_evidence(self.evidence,rid); q=data['request']; ref=q['analysisRef']
            if ref['analysisId']!=content.analysisId or ref['analysisRevision']!=content.analysisRevision or ref['proposalId'] not in by_id:
                raise EvidenceError('Resource evidence belongs to another analysis version or direction')
            scope=set(q['specificationIds'])
            if not scope<=declared or not scope<=self._check_targets(content,record,[by_id[ref['proposalId']]]):
                raise EvidenceError('Resource evidence outside declared plan specifications')
            attachments.append((rid,data))
        return attachments

    def _resource_checks(self, attachments):
        from data_discovery_service import DiscoveryRequest, DiscoveryService, discover_for_analysis
        if not attachments:return []
        loader=self.resource_schema_loader or DiscoveryService().schema_loader
        cached=[]
        def once():
            if not cached: cached.append(loader())
            return cached[0]
        results=[]
        for rid,data in attachments:
            req=DiscoveryRequest.model_validate({**data['request'],'retainEvidence':False})
            old=data['result']; now=discover_for_analysis(DiscoveryService(once),req,self.ontology,self.evidence)
            versions=('registryVersion','currentPathVersion','schemaVersionRef','sourceType','database','schemaOrigin')
            changed=[k for k in versions if old.get(k)!=now.get(k)]
            status='REVALIDATION_UNAVAILABLE' if now.get('status')!='ANALYSIS_RESOURCE_CANDIDATES' else 'STALE_RESOURCE_EVIDENCE' if changed else 'CURRENT_CANDIDATE_EVIDENCE'
            results.append({'resourceEvidenceId':rid,'specificationIds':req.specificationIds,'status':status,'changedVersions':changed,'currentDiscoveryStatus':now.get('status'),'schemaConnectionVerified':now.get('connectionVerified',False),'confirmationStatus':'CANDIDATE_ONLY','executionReady':False,'knowledgeGaps':old.get('knowledgeGaps',[])})
        return results

    def _probe_fact_presence(self, attachments, checks):
        from mysql_query import MySQLDataReader
        reader=self.fact_reader or MySQLDataReader(); observed=[]; cache={}
        by_id={x['resourceEvidenceId']:x for x in checks}
        for rid,data in attachments:
            old=data['result']; current=by_id[rid]
            for f in old['factRequirements']:
                entry={'resourceEvidenceId':rid,'rootSpecificationId':f['rootSpecificationId'],'factId':f['factId'],'businessValuesReturned':False,'semanticMappingConfirmed':False,'businessRowsAccessed':False}
                if current['status']!='CURRENT_CANDIDATE_EVIDENCE' or old.get('sourceType')!='MYSQL_LOCAL' or current.get('schemaConnectionVerified') is not True:
                    observed.append({**entry,'status':'LIVE_CURRENT_MYSQL_SCHEMA_REQUIRED'});continue
                candidates=[]
                for c in f['candidates']:
                    if c.get('subjectScopeComparison')=='CONFLICT_WITH_REGISTERED_CANDIDATE_SCOPE':continue
                    matches=[m for m in c.get('fieldMatches',[]) if m['factId']==f['factId']]
                    fields={o['fieldName'] for m in matches for o in m['options'] if o['typeCheck']=='PASS'}
                    if fields:candidates.append((c,fields,any(m.get('optionsTruncated') or m.get('status')=='AMBIGUOUS' for m in matches)))
                registered=[x for x in candidates if x[0].get('registeredCandidate')]
                pool=registered or candidates
                if not pool:
                    observed.append({**entry,'status':'NO_COMPATIBLE_FIELD_IN_RETURNED_CANDIDATES'});continue
                if len(pool)!=1 or len(pool[0][1])!=1 or pool[0][2] or (not registered and f.get('candidatesTruncated')):
                    observed.append({**entry,'status':'AMBIGUOUS_CANDIDATE_FIELDS'});continue
                cand,fields,_=pool[0];table=cand['resourceRef'];field=next(iter(fields));key=(old['database'],table,field)
                if key not in cache:
                    if len(cache)>=24:
                        observed.append({**entry,'status':'PROBE_LIMIT_REACHED'});continue
                    cache[key]=reader.probe_field_presence(table,field,old['database'])
                result=cache[key]
                observed.append({**entry,'table':table,'field':field,'status':result['status'],'businessRowsAccessed':result.get('businessRowsAccessed',False),'sourceDataScope':result.get('dataScope'),'semanticMappingConfirmed':False})
        return observed

    def prepare(self, req):
        if isinstance(req,(PlanCreateRequest,PlanRevisionRequest)):
            record,props=self._source(req.plan)
            self._attachments(req.plan,record,props)
            pid, expected = ('analysis-plan:'+uuid4().hex,0) if isinstance(req,PlanCreateRequest) else (req.analysisPlanId,req.expectedRevision)
            row,events,history=self.plans.save(pid,expected,req.plan)
            return dict(_state(row,events,history), nextAction='PLAN_VALIDATE; reported scope is not verified user consent')
        row,events,history=self.plans.read(req.analysisPlanId)
        if row['revision']!=req.expectedRevision:
            raise EvidenceError('计划版本已变化')
        c=PlanContent.model_validate(row['plan']); record,props=self._source(c)
        specs=self._check_targets(c,record,props)
        attachments=self._attachments(c,record,props)
        resource_checks=self._resource_checks(attachments)
        presence=self._probe_fact_presence(attachments,resource_checks) if req.checkFactPresence else []
        propmap={p.proposal.proposalId:p for p in props}
        knowledge=[]
        for task in c.knowledgeTasks:
            p=propmap[task.proposalId]
            applicable=[r for r in resource_checks if set(r["specificationIds"]) & set(task.specificationIds)]
            ambiguous=any(v.checkType=="TARGET_REFERENCE" and v.status!="PASS" for v in p.validationChecks) or any(v.checkType=="DIRECTION_APPLICABILITY" and "歧义" in v.reason for v in p.validationChecks)
            state="NEEDS_CLARIFICATION" if ambiguous else "KNOWLEDGE_READY" if p.evidenceStatus=="SUPPORTED" else "KNOWLEDGE_PARTIAL"
            if task.taskType=="ASSESS_RESOURCE_FEASIBILITY" and (not applicable or any(r["status"]!="CURRENT_CANDIDATE_EVIDENCE" for r in applicable)): state="NEEDS_RESOURCE_EVIDENCE"
            knowledge.append({**task.model_dump(),"status":state,"resourceEvidenceIds":[r["resourceEvidenceId"] for r in applicable],"executionEligible":False,"conclusionVerified":False,"proposalEvidenceStatus":p.evidenceStatus,"knowledgeBasis":"REGISTERED_PROJECT_KNOWLEDGE"})
        proposal_block=[p.proposal.proposalId for p in props if p.evidenceStatus in ('INVALID','UNSUPPORTED') or any(v.status=='FAIL' for v in p.validationChecks)]
        from spec_calculation import CalculationContext
        from subgraph import ExecutionSubgraphService,ExecutionTarget
        service=ExecutionSubgraphService(self.ontology)
        results,missing=[],[]
        for t in c.targets:
            ctx=t.context.model_dump(); absent=[k for k,v in ctx.items() if v is None]
            state={'taskId':t.taskId,'specificationId':t.specificationId,'status':'BLOCKED','issues':[],'executionGraph':None}
            if proposal_block: state['issues'].append({'code':'SELECTED_PROPOSAL_CHECK_FAILED','proposals':proposal_block})
            if t.specificationId not in specs: state['issues'].append({'code':'TARGET_NOT_SUPPORTED_BY_SELECTED_ARCHIVED_KNOWLEDGE'})
            recipes=[r for r in c.factRecipes if r.taskId==t.taskId]
            if not recipes and c.factRecipes:state['issues'].append({'code':'RAW_PLAN_REQUIRES_FACT_RECIPES','message':'同一MySQL分析计划不得回退旧事实通道'})
            if not recipes and any(t.specificationId in r['specificationIds'] for r in resource_checks): state['issues'].append({'code':'RAW_RESOURCE_ACCESS_PATH_UNAVAILABLE','message':'当前原始表尚无经验证的指标取值适配器；存在性核验不证明统计口径。'})
            if absent:
                missing.append({'taskId':t.taskId,'fields':absent}); state['issues'].append({'code':'MISSING_CONTEXT','fields':absent})
            if not state['issues']:
                batch=service.build_execution_subgraph([ExecutionTarget(t.specificationId,CalculationContext(*ctx.values()))],analysis_plan_ref={'analysisPlanId':row['analysisPlanId'],'revision':row['revision']})
                graph=batch['targets'][0]; state.update(status=graph['calculationPlan'],issues=graph['issues'],executionGraph=graph)
                if state['status'] == 'NEEDS_CONFIRMATION' and not graph['issues']:
                    state['status']='READY'; state['knowledgeBasis']='REGISTERED_PROJECT_KNOWLEDGE'
                if recipes and state['status'] in ('READY','NEEDS_CONFIRMATION'):
                    from mysql_query import MySQLDataReader
                    issues,approved=check_recipes(t,graph,recipes,attachments,resource_checks,self.fact_reader or MySQLDataReader())
                    if issues:state.update(status='BLOCKED',issues=state['issues']+issues)
                    else:state.update(factAccessMode='MYSQL_LOCAL_AGGREGATE',approvedFactRecipes=approved)
                if state['status'] in ('READY','NEEDS_CONFIRMATION'):
                    state['executionKnowledgeHash']=execution_knowledge_hash(self.ontology,graph)
            results.append(state)
        # Cross-target knowledge check only; actual units, values and arithmetic are G5 runtime.
        operations=[]; by={x.taskId:x for x in c.targets}; checked={x['taskId']:x for x in results}
        for op in c.operations:
            operations.append(operation_check(op,by,checked,strict_recipes=True))
        all_tasks=results+operations
        eligible=[x['taskId'] for x in all_tasks if x['status'] in ('READY','NEEDS_CONFIRMATION')]
        status='BLOCKED' if (all_tasks and not eligible) or proposal_block else 'PARTIALLY_READY' if len(eligible)<len(all_tasks) else 'NEEDS_CONFIRMATION' if any(x['status']=='NEEDS_CONFIRMATION' for x in all_tasks) else 'READY'
        usable=[k for k in knowledge if k['status'] in ('KNOWLEDGE_READY','KNOWLEDGE_PARTIAL')]
        ks='NOT_REQUESTED' if not knowledge else 'READY' if all(k['status']=='KNOWLEDGE_READY' for k in knowledge) else 'PARTIALLY_READY' if usable else 'NEEDS_CLARIFICATION'
        fs='NOT_REQUESTED' if not all_tasks else 'BLOCKED' if not eligible else 'PARTIALLY_READY' if len(eligible)<len(all_tasks) else 'READY_FOR_AUTHORIZATION'
        if usable:
            status='READY' if ks=='READY' and fs in ('NOT_REQUESTED','READY_FOR_AUTHORIZATION') else 'PARTIALLY_READY'
        elif knowledge and not all_tasks:status='NEEDS_CONFIRMATION'
        self.plans.append(row,_head(events),'VALIDATED',{'status':status,'knowledgeAnalysisStatus':ks,'factValidationStatus':fs,'factPresenceChecks':presence,'factPresenceRequested':req.checkFactPresence,'knowledgeTasks':knowledge,'resourceChecks':resource_checks,'missingContext':missing,'proposalBlocks':proposal_block,'targets':results,'operations':operations,'eligibleSimulationTaskIds':eligible})
        return self.trace(PlanTraceRequest(action='PLAN_TRACE',analysisPlanId=row['analysisPlanId']))

    def trace(self, req):
        row,events,history=self.plans.read(req.analysisPlanId,req.revision); state=_state(row,events,history); v=_last(events,'VALIDATED')
        def target_summary(x):
            g=x['executionGraph']; return {**{k:y for k,y in x.items() if k not in ('executionGraph','approvedFactRecipes')}, 'factRecipeCount':len(x.get('approvedFactRecipes',{})), 'executionSubgraphId':g['executionSubgraphId'] if g else None,'reviewWarnings':g['reviewWarnings'] if g else [],'factAvailability':'NOT_CHECKED'}
        if req.section=='plan': return dict(state,plan=row['plan'])
        if req.section=='history': return dict(state,history=_page([{k:x[k] for k in ('analysisPlanId','revision','createdAt','planHash','previousHash')} for x in history],req.offset,req.limit))
        if req.section=='events':
            items=[{**{k:y for k,y in e.items() if k!='payload'},'payload':e['payload'] if e['kind']!='VALIDATED' else {**{k:y for k,y in e['payload'].items() if k!='targets'},'targets':[target_summary(x) for x in e['payload']['targets']]}} for e in events]
            return dict(state,events=_page(items,req.offset,req.limit))
        if req.section=='resourceEvidence':
            from data_discovery_service import load_resource_evidence
            if req.resourceEvidenceId not in row['plan'].get('resourceEvidenceIds',[]): raise EvidenceError('Resource evidence is not attached to this plan revision')
            data=load_resource_evidence(self.evidence,req.resourceEvidenceId); result=data['result']
            facts=result['factRequirements']
            # Keep full candidate data behind explicit single fact paging; history remains immutable.
            items=facts if req.detail=='full' else [{k:f[k] for k in ('factId','name','rootSpecificationId','registeredCandidateBindingIds')} for f in facts]
            limit=1 if req.detail=='full' else req.limit
            return dict(state,resourceEvidenceId=req.resourceEvidenceId,evidencePersisted=True,observedAt=data['observedAt'],resourceEvidence={k:x for k,x in result.items() if k not in ('factRequirements','evidencePersisted')},facts=_page(items,req.offset,limit))
        if req.section=='executionGraph':
            if not v or not req.taskId: raise EvidenceError('需要已校验计划及taskId')
            x=next((t for t in v['payload']['targets'] if t['taskId']==req.taskId),None)
            if not x or not x['executionGraph']: raise EvidenceError('目标没有执行子图')
            if req.graphSection:
                data=x['executionGraph'].get(req.graphSection)
                if isinstance(data,list): data=_page(data,req.offset,req.limit)
                elif req.offset: raise EvidenceError('非列表证据不支持分页')
                return dict(state,taskId=req.taskId,executionSubgraphId=x['executionGraph']['executionSubgraphId'],graphSection=req.graphSection,data=data)
            return dict(state,executionGraph=x['executionGraph'] if req.detail=='full' else target_summary(x))
        return dict(state,targets=[target_summary(t) for t in v['payload']['targets']] if v else [],
                    operations=v['payload']['operations'] if v else [],missingContext=v['payload']['missingContext'] if v else [],
                    proposalBlocks=v['payload']['proposalBlocks'] if v else [],
                    knowledgeTasks=v['payload'].get('knowledgeTasks',[]) if v else [],resourceChecks=v['payload'].get('resourceChecks',[]) if v else [],
                    factPresenceChecks=v['payload'].get('factPresenceChecks',[]) if v else [],factPresenceRequested=v['payload'].get('factPresenceRequested',False) if v else False,
                    nextAction='Review plan and validation; local operator confirmation/authorization only. G4 never executes facts.')


def local_decision(plans, pid, revision, action, task_ids=()):
    """Only called by interactive local CLI; no MCP write route to approval."""
    if not sys.stdin.isatty(): raise EvidenceError('需要本地交互终端；不接受管道或模型代填确认')
    row,events,history=plans.read(pid,revision); s=_state(row,events,history); v=_last(events,'VALIDATED')
    if revision!=len(history) or s['planStatus']=='CANCELLED': raise EvidenceError('仅可操作最新未取消版本')
    if action in ('confirm','authorize') and not v: raise EvidenceError('请先PLAN_VALIDATE')
    if action=='confirm' and (v['payload']['proposalBlocks'] or ((row['plan']['targets'] or row['plan']['operations']) and not v['payload']['eligibleSimulationTaskIds'])): raise EvidenceError('无通过结构校验的数值任务或候选方向检查失败')
    payload={'origin':'LOCAL_INTERACTIVE_OPERATOR','identityAssurance':'LOCAL_OS_ACCOUNT_NOT_ENTERPRISE_AUTHENTICATED'}
    if action=='confirm': kind='CONFIRMED'; payload['validationHash']=v['eventHash']
    elif action=='authorize':
        if s['planStatus']!='CONFIRMED' or not task_ids or len(task_ids)!=len(set(task_ids)) or not set(task_ids)<=set(v['payload']['eligibleSimulationTaskIds']): raise EvidenceError('只能授权已确认计划中通过结构校验的指定任务')
        if any(o['taskId'] in task_ids and not set(o['inputTaskIds'])<=set(task_ids)
               for o in v['payload']['operations']):
            raise EvidenceError('分析运算及其输入任务必须共同授权')
        kind='AUTHORIZED'; payload.update(confirmationHash=_last(events,'CONFIRMED')['eventHash'],validationHash=v['eventHash'],taskIds=list(task_ids),scope='SIMULATION_ONLY',pendingReviewAcknowledged=True)
    elif action=='revoke': kind='REVOKED'
    elif action=='cancel': kind='CANCELLED'
    else: raise EvidenceError('unknown local action')
    print(json.dumps({'plan':row['plan'],'state':s,'validation':{**v['payload'],'targets':[{k:y for k,y in t.items() if k!='executionGraph'}|{'reviewWarnings':t['executionGraph']['reviewWarnings'] if t['executionGraph'] else []} for t in v['payload']['targets']]} if v else None,'requestedAction':kind,'scope':payload},ensure_ascii=False,indent=2))
    phrase=f'AUTHORIZE SIMULATION {pid} {revision} '+','.join(task_ids) if action=='authorize' else f'{kind} {pid} {revision}'
    print('Type exactly: '+phrase)
    statement=input('> ')
    if statement!=phrase: raise EvidenceError('未确认；没有写入事件')
    payload['operatorStatement']=statement
    plans.append(row,_head(events),kind,payload)
    print(json.dumps(_state(*plans.read(pid,revision)),ensure_ascii=False,indent=2))


def main():
    p=argparse.ArgumentParser(description='G4 local operator plan decisions (no execution)')
    p.add_argument('action',choices=['confirm','authorize','revoke','cancel']); p.add_argument('plan_id'); p.add_argument('revision',type=int); p.add_argument('--tasks',nargs='*',default=[])
    args=p.parse_args(); path=os.environ.get('G3_EVIDENCE_DB','').strip()
    if not path or not os.path.isfile(path): raise SystemExit('Set G3_EVIDENCE_DB to the existing evidence file')
    local_decision(PlanStore(SQLiteDecisionEvidenceStore(path)),args.plan_id,args.revision,args.action,args.tasks)


if __name__=='__main__':
    main()
