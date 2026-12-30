"""G5.2 internal plan runner. No MCP registration, SQL generation or new facts.

Only the service constructs this runner and its fact factory. The public request
contains references, not business arguments, permissions or calculation plans.
SQLite evidence uses short transactions; remote calls never hold write locks.
"""
from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal, DecimalException
from uuid import uuid4
from typing import Literal

from pydantic import Field, model_validator

from .models import Contract, Identifier
from .evidence import EvidenceError, _hash, _json
from .plan import (PlanContent, PlanService, PlanStore, _last, _head, _state, _now,
                   execution_knowledge_hash, operation_check)
from spec_calculation import (CalculationContext, CalculationExecutor, CalculationPlanner,
                              CalculationEvidenceError, EvaluationError)
from tidb_calculation import execute, SUCCESS
from subgraph import ExecutionSubgraphService, ExecutionTarget
from .mysql_recipe import MySQLRecipeFacts, MySQLAggregateSession, check_recipes, required_keys, FactRecipe, recipe_sql


class ExecutionRequest(Contract):
    analysisPlanId: Identifier
    expectedRevision: int = Field(ge=1)
    taskIds: list[Identifier] = Field(min_length=1, max_length=40)
    # Explicit refresh of a terminal run. Replaying the same request returns the
    # same successor, not another read. A further refresh references that successor.
    repeatOf: Identifier | None = None

    @model_validator(mode='after')
    def unique_tasks(self):
        if len(set(self.taskIds)) != len(self.taskIds):
            raise ValueError('duplicate task identifiers')
        return self


class ExecutionStopped(EvidenceError):
    """Control-plane stop, not a calculation failure."""


def _safe(x):
    if isinstance(x, Decimal):
        if not x.is_finite():
            raise EvidenceError('non-finite execution evidence')
        return format(x, 'f')
    if isinstance(x, dict):
        return {k: _safe(v) for k,v in x.items()}
    if isinstance(x, (tuple,list)):
        return [_safe(v) for v in x]
    return x


def _authorized(row, events, history, task_ids):
    state = _state(row, events, history)
    v, auth, confirm = [_last(events,k) for k in ('VALIDATED','AUTHORIZED','CONFIRMED')]
    if (not state['executionAuthorized'] or not set(task_ids)<=set(state['authorizedTaskIds'])
            or auth['payload'].get('origin')!='LOCAL_INTERACTIVE_OPERATOR'
            or confirm['payload'].get('origin')!='LOCAL_INTERACTIVE_OPERATOR'
            or auth['payload'].get('scope')!='SIMULATION_ONLY'
            or auth['payload'].get('pendingReviewAcknowledged') is not True
            or not set(task_ids)<=set(v['payload']['eligibleSimulationTaskIds'])):
        raise ExecutionStopped('有效的本地仿真授权或任务范围缺失')
    return v, auth, confirm


class ExecutionStore:
    """Append-only internal run envelopes/events, in the existing evidence file."""
    def __init__(self, store):
        self.store, self.plans = store, PlanStore(store)

    @staticmethod
    def _init(db):
        db.execute('CREATE TABLE IF NOT EXISTS g5_runs (run_id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, '
                   'plan_id TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL, '
                   'FOREIGN KEY(plan_id,revision) REFERENCES g4_plan_revisions(plan_id,revision))')
        db.execute('CREATE TABLE IF NOT EXISTS g5_run_events (run_id TEXT NOT NULL, seq INTEGER NOT NULL, '
                   'payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(run_id,seq), '
                   'FOREIGN KEY(run_id) REFERENCES g5_runs(run_id))')

    @staticmethod
    def _has_tables(db):
        return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='g5_runs'").fetchone())

    def _read(self, db, rid):
        import json
        if not self._has_tables(db):
            raise EvidenceError('执行记录尚不存在')
        r = db.execute('SELECT * FROM g5_runs WHERE run_id=?',(rid,)).fetchone()
        if r is None:
            raise EvidenceError('执行记录不存在')
        run = json.loads(r['payload'])
        if (run['executionId']!=rid or run['requestKey']!=r['request_key']
                or run['analysisPlanId']!=r['plan_id'] or run['revision']!=r['revision'] or _hash(run)!=r['digest']):
            raise EvidenceError('执行记录完整性校验失败')
        events, parent = [], None
        for seq, e in enumerate(db.execute('SELECT * FROM g5_run_events WHERE run_id=? ORDER BY seq',(rid,)),1):
            val=json.loads(e['payload'])
            if (e['seq']!=seq or val['seq']!=seq or val['runHash']!=r['digest']
                    or val['previousHash']!=parent or _hash(val)!=e['digest']
                    or (events and events[-1]['kind']=='FINISHED')):
                raise EvidenceError('执行事件完整性校验失败')
            parent=e['digest']; events.append(dict(val,eventHash=parent))
        return dict(run,runHash=r['digest']),events

    def read(self, rid):
        with self.store._transaction() as db:
            return self._read(db,rid)

    def _check(self, db, run):
        hist=self.plans._history(db,run['analysisPlanId'])
        if not hist or hist[-1]['planHash']!=run['planHash']:
            raise ExecutionStopped('执行期间计划版本已变化')
        ev=self.plans._events(db,hist[-1]); v,a,c=_authorized(hist[-1],ev,hist,run['taskIds'])
        if (v['eventHash']!=run['validationHash'] or a['eventHash']!=run['authorizationHash']
                or c['eventHash']!=run['confirmationHash'] or _head(ev)!=run['planEventHash']):
            raise ExecutionStopped('执行期间确认、校验或授权已变化')

    def guard(self, run):
        with self.store._transaction() as db:
            self._check(db,run)

    def start(self, envelope, repeat_of):
        with self.store._transaction(write=True) as db:
            self._check(db,envelope)
            self._init(db)
            if repeat_of:
                prior, events=self._read(db,repeat_of)
                if (prior['planHash']!=envelope['planHash'] or prior['taskIds']!=envelope['taskIds']
                        or not events or events[-1]['kind']!='FINISHED'):
                    raise EvidenceError('重新执行须引用同一计划版本、任务范围的已结束执行')
            key=_hash({'planHash':envelope['planHash'], 'taskIds':envelope['taskIds'],
                       'authorizationHash':envelope['authorizationHash'], 'repeatOf':repeat_of})
            hit=db.execute('SELECT run_id FROM g5_runs WHERE request_key=?',(key,)).fetchone()
            if hit:
                return self._read(db,hit['run_id'])[0],False
            # A request may be racing with another execution of the same plan.
            # Do not start a second one or take over an interrupted RUNNING run.
            for item in db.execute('SELECT run_id FROM g5_runs WHERE plan_id=?',(envelope['analysisPlanId'],)).fetchall():
                _,events=self._read(db,item['run_id'])
                if not events or events[-1]['kind']!='FINISHED':
                    raise ExecutionStopped('该计划已有执行中或中断未核实的记录，不自动重跑')
            run={**envelope,'executionId':'execution-record:'+uuid4().hex,'requestKey':key,
                 'repeatOf':repeat_of,'createdAt':_now()}
            digest=_hash(run)
            db.execute('INSERT INTO g5_runs VALUES (?,?,?,?,?,?)',(run['executionId'],key,run['analysisPlanId'],run['revision'],_json(run),digest))
            run=dict(run,runHash=digest)
            self._append(db,run,[],'STARTED',{})
            return run,True

    @staticmethod
    def _append(db,run,events,kind,payload):
        if events and events[-1]['kind']=='FINISHED':
            raise EvidenceError('已结束执行不可追加事件')
        val={'seq':len(events)+1,'runHash':run['runHash'],'previousHash':_head(events),
             'createdAt':_now(),'kind':kind,'payload':_safe(payload)}
        db.execute('INSERT INTO g5_run_events VALUES (?,?,?,?)',
                   (run['executionId'],val['seq'],_json(val),_hash(val)))

    def append(self,run,kind,payload,*,guard=False):
        with self.store._transaction(write=True) as db:
            saved,events=self._read(db,run['executionId'])
            if saved!=run:
                raise EvidenceError('执行记录已变化')
            if guard:
                self._check(db,run)
            self._append(db,run,events,kind,payload)

    def summary(self,rid):
        run,events=self.read(rid)
        finish=_last(events,'FINISHED')
        # A result is published only after a durable terminal event; interrupted
        # records retain their evidence, but are not represented as successful.
        terminal=finish['payload'] if finish else {'status':'RUNNING','tasks':[],
                    'notice':'无终态事件，可能仍运行或已中断；未核实前禁止自动重跑'}
        return {**{k:run[k] for k in ('executionId','analysisPlanId','revision','planHash','validationHash',
                'authorizationHash','analysisId','analysisRevision','taskIds','createdAt')},
                **terminal,'executionOutcomeKnown':finish is not None,'scope':'SIMULATION_ONLY','eventCount':len(events),
                'businessRulesExecuted':False,'documentedSqlExecuted':False}


class CapturedFacts:
    """Task-level references to adapter-produced, run-level fact evidence."""
    source_name='TIDB_DATA_SERVICE_SIMULATION'

    def __init__(self,factory,ctx,record,guard):
        self.factory,self.ctx,self.record,self.guard=factory,ctx,record,guard
        self.provider=None; self.used={}

    @property
    def diagnostics(self):
        return self.provider.diagnostics if self.provider is not None else ()

    def evidence(self):
        out={}
        for (kind,_),row in self.used.items():
            out.setdefault(kind,[]).append(row)
        return out

    def reference(self, kind, key):
        row = self.used.get((kind, tuple(key)))
        if row is None or not row.get('factEvidenceId') or not row.get('accessId'):
            raise EvidenceError('实际计算步骤缺少精确事实证据引用')
        return {'factEvidenceId':row['factEvidenceId'], 'accessId':row['accessId']}

    def _lookup(self,kind,key,ctx):
        if ctx!=self.ctx:
            raise EvaluationError('Fact context mismatch')
        self.guard()
        ref={'factType':kind,'identity':key,'context':asdict(ctx)}
        self.record('FACT_LOOKUP_STARTED',ref)
        self.guard()
        try:
            if self.provider is None:
                self.provider=self.factory(ctx)
            fn=self.provider.specification if kind=='specification' else self.provider.data_input
            value=fn(*key,ctx)
            row=self.provider.exact_evidence(kind,key)
            if (not row or tuple(row['identity'])!=key or row.get('factType')!=kind
                    or row.get('context')!=asdict(ctx) or row.get('dataScope')!='SIMULATION_ONLY'
                    or row['value']!=value or not row.get('source_ref') or 'unit_code' not in row
                    or not row.get('factEvidenceId') or not row.get('accessId')):
                raise EvaluationError('Exact fact evidence missing or inconsistent')
        except EvaluationError as e:
            batch=self.provider.access_reference(kind) if self.provider is not None else None
            self.record('FACT_LOOKUP_FAILED',{**ref,'accessId':batch,'message':str(e)})
            raise
        self.used[(kind,key)]=row
        self.record('FACT_REFERENCED',{**ref,**self.reference(kind,key)})
        return value

    def specification(self,sid,ctx):
        return self._lookup('specification',(sid,),ctx)

    def data_input(self,sid,eid,node,did,ctx):
        return self._lookup('data_input',(sid,eid,node,did),ctx)


class CalculationEvidenceLinks:
    """Validate references to the pinned G2 graph, not recalculate a formula.

    Only durably completed steps enter the closure. The run/task-scoped IDs
    cannot accidentally resolve to a previous run or another task's result.
    """
    def __init__(self, rid, task_id, graph, facts):
        self.rid,self.task_id,self.graph,self.facts=rid,task_id,graph,facts
        self.plan=graph['plannerOutput']; self.completed={}; self.fact_refs=set()

    @staticmethod
    def require(condition, code):
        if not condition:
            raise CalculationEvidenceError(code)

    def _fact(self, kind, key, value, requirement):
        row=self.facts.used.get((kind,tuple(key)))
        self.require(row is not None and row.get('value')==value and row.get('factEvidenceId')
                     and row.get('accessId') and row.get('context')==self.plan['context'], 'FACT_EVIDENCE_VALUE_MISMATCH')
        self.require(requirement.get('context')==self.plan['context'], 'FACT_REQUIREMENT_CONTEXT_MISMATCH')
        ref=self.facts.reference(kind,key)
        # Registered document/source edges are knowledge references, not evidence
        # that a document or upstream business database was physically read.
        return {'referenceType':'FACT_EVIDENCE', **ref,
                'sourceBindingEdgeIds':requirement.get('sourceBindingEdgeIds',[]),
                'requirementEvidenceEdgeIds':requirement.get('requirementEvidenceEdgeIds',[])}

    def link_step(self, payload):
        steps=self.plan['steps']; i=len(self.completed)
        self.require(i<len(steps), 'UNEXPECTED_COMPLETED_STEP')
        step=steps[i]; sid=payload['specification_id']; eid=payload['expression_id']
        self.require(sid==step['specification_id'] and sid not in self.completed
                     and eid==step['expression_id'] and payload['kind']==step['kind'], 'STEP_PLAN_MISMATCH')
        step_ref='calculation-step:'+_hash([self.rid,self.task_id,sid]); refs=[]
        operands=payload['operands']; requirements=self.graph['factRequirements']
        if step['kind']=='SPECIFICATION_FACT':
            r=[x for x in requirements if x['kind']=='SPECIFICATION_FACT' and x['specificationId']==sid]
            self.require(len(r)==1 and not operands, 'DIRECT_FACT_REQUIREMENT_MISMATCH')
            refs.append(self._fact('specification',(sid,),payload['value'],r[0]))
        else:
            self.require(step['kind']=='FORMULA' and eid is not None, 'FORMULA_STEP_MISMATCH')
            main=[e for e in self.graph['edges'] if e['relationType']=='USES_EXPRESSION'
                  and e['from']['entityId']==sid and e['to']['entityId']==eid
                  and e['attributes'].get('role')=='MAIN']
            self.require(len(main)==1, 'MAIN_EXPRESSION_EVIDENCE_MISSING')
            deps=iter(step['dependencies']); inputs={(x['node_id'],x['data_input_id']) for x in step['data_inputs']}
            seen_inputs=set(); paths=[]; seen_nodes=set()
            for operand in operands:
                path=operand.get('operand_path'); node_id=operand.get('node_id')
                self.require(isinstance(path,list) and all(type(x) is int and x>=0 for x in path)
                             and node_id and node_id not in seen_nodes, 'INVALID_OPERAND_OCCURRENCE')
                seen_nodes.add(node_id); paths.append(tuple(path))
                node=step['tree']
                for idx in path:
                    children=node.get('operands',[])
                    self.require(idx<len(children), 'OPERAND_PATH_MISMATCH')
                    node=children[idx]
                base={'nodeId':node_id,'operandPath':path}
                if 'specification_id' in operand:
                    target=operand['specification_id']; dep=next(deps,None)
                    self.require(dep=={'specification_id':target,'node_id':node_id}
                                 and node.get('spec_ref')==target, 'DEPENDENCY_BINDING_OCCURRENCE_MISMATCH')
                    binding=[d for d in self.graph['selectedDependencies'] if d['ownerSpecificationId']==sid
                             and d['expressionId']==eid and d['nodeId']==node_id and d['targetSpecificationId']==target]
                    self.require(len(binding)==1 and bool(binding[0].get('bindingId')), 'SELECTED_BINDING_MISSING')
                    prior=self.completed.get(target)
                    self.require(prior is not None and prior['payload']['value']==operand['value'], 'DEPENDENCY_STEP_VALUE_MISMATCH')
                    refs.append({**base,'referenceType':'CALCULATION_STEP','bindingId':binding[0]['bindingId'],
                                 'bindingEdgeIds':binding[0]['edgeIds'],'targetSpecificationId':target,
                                 'calculationStepRef':prior['ref']})
                else:
                    did=operand.get('data_input_id'); identity=(node_id,did)
                    self.require(identity in inputs and identity not in seen_inputs and node.get('input_ref')==did
                                 and node.get('node_id')==node_id, 'DATA_INPUT_OCCURRENCE_MISMATCH')
                    seen_inputs.add(identity)
                    r=[x for x in requirements if x['kind']=='DATA_INPUT_FACT' and x['ownerSpecificationId']==sid
                       and x['expressionId']==eid and x['nodeId']==node_id and x['dataInputId']==did]
                    self.require(len(r)==1,'DATA_INPUT_REQUIREMENT_MISSING')
                    refs.append({**base,'dataInputId':did,**self._fact('data_input',(sid,eid,node_id,did),operand['value'],r[0])})
            self.require(next(deps,None) is None and seen_inputs==inputs and paths==sorted(set(paths)), 'OPERAND_CLOSURE_INCOMPLETE')
        return step_ref, refs

    def accept(self,payload,step_ref,refs):
        # Called only after the calculation step and fact-use events are durable.
        self.completed[payload['specification_id']]={'payload':payload,'ref':step_ref}
        self.fact_refs.update((r['factEvidenceId'],r['accessId']) for r in refs if r['referenceType']=='FACT_EVIDENCE')

    def verify_result(self,result):
        self.require(result['plan']==self.plan and list(self.completed)==[s['specification_id'] for s in self.plan['steps']]
                     and [s['payload'] for s in self.completed.values()]==result['execution_trace'], 'CALCULATION_STEP_CLOSURE_INCOMPLETE')
        root=self.completed.get(self.plan['root_specification_id'])
        self.require(root is not None and root['payload']['value']==result['value'], 'ROOT_STEP_VALUE_MISMATCH')
        self.require(self.fact_refs=={(r['factEvidenceId'],r['accessId']) for r in result['fact_evidence']}, 'FACT_REFERENCE_CLOSURE_INCOMPLETE')
        return root['ref']


def reported_unit(result):
    """Prove a raw simulation unit only for exact facts or additive/subtractive trees.

    Do not invent output units for multiplication, division or missing metadata.
    This is not business-unit confirmation.
    """
    facts={(r['fact_type'],tuple(r['identity'])):r.get('unit_code') for r in result['fact_evidence']}
    units={}
    def tree_unit(tree,sid,eid):
        if 'spec_ref' in tree:
            return units.get(tree['spec_ref'])
        if 'input_ref' in tree:
            return facts.get(('data_input',(sid,eid,tree['node_id'],tree['input_ref'])))
        if tree.get('operator') not in ('ADD','SUBTRACT'):
            return None
        children=[tree_unit(x,sid,eid) for x in tree['operands']]
        return children[0] if children and children[0] and len(set(children))==1 else None
    for step in result['plan']['steps']:
        sid=step['specification_id']
        units[sid]=(facts.get(('specification',(sid,))) if step['kind']=='SPECIFICATION_FACT'
                    else tree_unit(step['tree'],sid,step['expression_id']))
    return units.get(result['plan']['root_specification_id'])


def run_operation(op, left, right):
    """Execute only already eligible operations with comparable raw fact units."""
    if not left.get('unitCode') or left['unitCode']!=right.get('unitCode'):
        raise EvaluationError('COMPARABLE_REPORTED_UNIT_NOT_VERIFIED')
    a,b=Decimal(left['value']),Decimal(right['value'])
    if not a.is_finite() or not b.is_finite():
        raise EvaluationError('INVALID_OPERATION_VALUE')
    if op.operation!='DIFFERENCE' and b<=0:
        raise EvaluationError('NON_POSITIVE_BASELINE_OR_TOTAL')
    if op.operation=='SHARE' and not 0<=a<=b:
        raise EvaluationError('PART_OUTSIDE_NONNEGATIVE_TOTAL')
    try:
        if op.operation=='DIFFERENCE': value=a-b; unit=left['unitCode']; formula='left - right'
        elif op.operation=='PERCENT_CHANGE': value=(a-b)/b*100; unit='PERCENT'; formula='(left-right)/right*100'
        else: value=a/b*100; unit='PERCENT'; formula='left/right*100'
    except DecimalException:
        raise EvaluationError('ANALYSIS_ARITHMETIC_ERROR') from None
    if not value.is_finite():
        raise EvaluationError('ANALYSIS_ARITHMETIC_ERROR')
    return {'status':'SUCCEEDED','value':format(value,'f'),'unitCode':unit,
            'inputTaskIds':op.inputTaskIds,'inputValues':[left['value'],right['value']],
            'inputUnitCode':left['unitCode'],'formula':formula,'operation':op.operation,
            'businessUnitStatus':'UNCONFIRMED'}


class PlanExecutionService:
    """Internal G5.2–3 service. MCP integration remains G5.6."""
    def __init__(self,ontology,store,fact_factory,*,resource_schema_loader=None,fact_reader=None):
        self.ontology,self.plans,self.runs,self.fact_factory=ontology,PlanService(ontology,store,resource_schema_loader=resource_schema_loader,fact_reader=fact_reader),ExecutionStore(store),fact_factory
        self.fact_reader=fact_reader

    def execute(self, request):
        req=ExecutionRequest.model_validate(request)
        row,events,history=self.plans.plans.read(req.analysisPlanId,req.expectedRevision)
        ids=sorted(req.taskIds)
        validate,auth,confirm=_authorized(row,events,history,ids)
        c=PlanContent.model_validate(row['plan'])
        record,proposals=self.plans._source(c)
        allowed=self.plans._check_targets(c,record,proposals)
        if any(p.evidenceStatus in ('INVALID','UNSUPPORTED') or any(v.status=='FAIL' for v in p.validationChecks) for p in proposals):
            raise ExecutionStopped('候选分析方向未通过校验')
        by={t.taskId:t for t in c.targets}; ops={o.taskId:o for o in c.operations}
        if not set(ids)<=(set(by)|set(ops)) or any(not set(ops[k].inputTaskIds)<=set(ids) for k in ids if k in ops):
            raise ExecutionStopped('未知任务或未同时请求必要输入任务')
        archived={x['taskId']:x for x in validate['payload']['targets']}
        archived_ops={x['taskId']:x for x in validate['payload']['operations']}
        current={}; service=ExecutionSubgraphService(self.ontology)
        raw_targets={r.taskId for r in c.factRecipes}&set(ids)
        if c.factRecipes and set(ids)&set(by)!=raw_targets:raise ExecutionStopped("MYSQL_PLAN_NO_LEGACY_FALLBACK")
        attachments=self.plans._attachments(c,record,proposals) if raw_targets else []
        checks=self.plans._resource_checks(attachments) if raw_targets else []
        for k in ids:
            if k not in by: continue
            t=by[k]; old=archived[k]
            if t.specificationId not in allowed or not old.get('executionKnowledgeHash'):
                raise ExecutionStopped('目标缺少G5知识校验凭据；请重新校验并确认授权')
            ctx=CalculationContext(*t.context.model_dump().values())
            graph=service.build_execution_subgraph([ExecutionTarget(t.specificationId,ctx)],analysis_plan_ref={
                'analysisPlanId':row['analysisPlanId'],'revision':row['revision']})['targets'][0]
            digest=execution_knowledge_hash(self.ontology,graph)
            if (graph['calculationPlan'] not in ('READY','NEEDS_CONFIRMATION')
                    or digest!=old['executionKnowledgeHash']):
                raise ExecutionStopped('当前任务执行知识已变化或受阻；须重新校验')
            current[k]={'status':graph['calculationPlan'],'executionGraph':graph,'executionKnowledgeHash':digest}
            if k in raw_targets:
                from mysql_query import MySQLDataReader
                issues,approved=check_recipes(t,graph,[r for r in c.factRecipes if r.taskId==k],attachments,checks,self.fact_reader or MySQLDataReader())
                if issues or approved!=old.get('approvedFactRecipes'):
                    raise ExecutionStopped('MYSQL_RECIPE_OR_RESOURCE_CHANGED; validate again')
                current[k]['approvedFactRecipes']=approved
        for k in ids:
            if k in ops:
                now=operation_check(ops[k],by,current,strict_recipes="recipeComparison" in archived_ops.get(k,{}))
                if now['status']=='BLOCKED' or now!=archived_ops.get(k):
                    raise ExecutionStopped('分析运算知识未通过或已变化')
        envelope={'analysisPlanId':row['analysisPlanId'],'revision':row['revision'],'planHash':row['planHash'],
                  'analysisId':c.analysisId,'analysisRevision':c.analysisRevision,'taskIds':ids,
                  'validationHash':validate['eventHash'],'authorizationHash':auth['eventHash'],
                  'confirmationHash':confirm['eventHash'],'planEventHash':_head(events),
                  'knowledgeHashes':{k:v['executionKnowledgeHash'] for k,v in current.items()},'scope':'SIMULATION_ONLY'}
        if raw_targets:envelope['mysqlSnapshotRef']='mysql-snapshot:'+uuid4().hex
        run,created=self.runs.start(envelope,req.repeatOf)
        rid=run['executionId']
        if not created:
            return dict(self.runs.summary(rid),reusedExecution=True)
        results={}; metric_outcomes={}; providers={}; raw_providers=[]
        from mysql_query import MySQLDataReader
        raw_session=MySQLAggregateSession(self.fact_reader or MySQLDataReader(),run.get("mysqlSnapshotRef")) if raw_targets else None
        # Context-identical tasks share one lazy provider/cache in this run only.
        # Separate periods/organizations never share facts; a refresh starts fresh.
        def contextual_factory(ctx):
            if ctx not in providers:
                provider=self.fact_factory(ctx)
                # Fail closed: a controlled run must collect the actual batch
                # and exact row evidence, not infer provenance afterwards.
                if not all(callable(getattr(provider, name, None)) for name in
                           ('attach_evidence_sink','exact_evidence','access_reference')):
                    raise EvaluationError('Fact provider does not support controlled access evidence')
                provider.attach_evidence_sink(save,guard)
                providers[ctx]=provider
            return providers[ctx]
        def guard(): self.runs.guard(run)
        def save(kind,payload): self.runs.append(run,kind,payload)
        try:
            for t in c.targets:
                k=t.taskId
                if k not in ids: continue
                guard(); graph=current[k]['executionGraph']; ctx=CalculationContext(*t.context.model_dump().values())
                def capture(kind,payload): save(kind,{'taskId':k,**payload})
                self.runs.append(run,'TASK_STARTED',{'taskId':k,'executionSubgraphId':graph['executionSubgraphId'],
                    'executionKnowledgeHash':current[k]['executionKnowledgeHash']},guard=True)
                if k in raw_targets:
                    provider=MySQLRecipeFacts(ctx,graph,current[k]['approvedFactRecipes'],self.fact_reader,session=raw_session)
                    raw_providers.append(provider);provider.attach_evidence_sink(save,guard)
                    facts=CapturedFacts(lambda ctx:provider,ctx,capture,guard);facts.source_name=provider.source_name
                else:
                    facts=CapturedFacts(contextual_factory,ctx,capture,guard)
                links=CalculationEvidenceLinks(rid,k,graph,facts)
                def checkpoint(kind,payload):
                    if kind=='BEFORE_CALCULATION_STEP': guard()
                    else:
                        sid=payload['specification_id']; eid=payload['expression_id']
                        try:
                            step_ref, refs=links.link_step(payload)
                        except CalculationEvidenceError as exc:
                            capture('CALCULATION_EVIDENCE_INCOMPLETE',{'reason':str(exc),'computedStep':payload})
                            raise
                        capture(kind,{**payload,'calculationStepRef':step_ref,'inputEvidenceRefs':refs,
                                      'executionSubgraphId':graph['executionSubgraphId']})
                        for ref in refs:
                            if ref['referenceType']=='FACT_EVIDENCE':
                                capture('FACT_USED', {'factEvidenceId':ref['factEvidenceId'],'accessId':ref['accessId'],
                                    'usageEvidenceId':'fact-usage:'+uuid4().hex,
                                    'calculationStepRef':step_ref,'specificationId':sid,'expressionId':eid,
                                    'nodeId':ref.get('nodeId'),
                                    'usageType':'DIRECT_FACT' if payload['kind']=='SPECIFICATION_FACT' else 'FORMULA_INPUT'})
                        links.accept(payload,step_ref,refs)
                result=execute(CalculationExecutor(CalculationPlanner(self.ontology)),facts,t.specificationId,ctx,
                               simulate_pending=True,validated_plan=graph['plannerOutput'],checkpoint=checkpoint)
                root_ref=None
                if result['status'] in SUCCESS:
                    try: root_ref=links.verify_result(result)
                    except CalculationEvidenceError as exc:
                        capture('CALCULATION_EVIDENCE_INCOMPLETE',{'reason':str(exc),'computedValue':result['value']})
                        result.update(status='CALCULATION_EVIDENCE_INCOMPLETE',value=None,message=str(exc))
                # Save all outcome data, even if control is revoked during an in-flight read.
                # Exact fact payloads live in FACT_CAPTURED exactly once; the
                # outcome references them rather than persisting duplicate rows.
                archived_result={**result,'fact_evidence':[
                    {'factEvidenceId':r['factEvidenceId'],'accessId':r['accessId'],
                     'fact_type':r['fact_type'],'identity':r['identity']} for r in result['fact_evidence']]}
                capture('METRIC_OUTCOME',{'result':archived_result,'rootCalculationStepRef':root_ref,
                                          'calculationEvidenceStatus':'COMPLETE' if root_ref else 'INCOMPLETE'})
                guard()
                metric_outcomes[k]=result
                results[k]=({'status':'SUCCEEDED','value':_safe(result['value']),'unitCode':reported_unit(result),
                             'businessUnitStatus':'UNCONFIRMED','rootCalculationStepRef':root_ref,
                             'calculationEvidenceStatus':'COMPLETE'} if result['status'] in SUCCESS and root_ref else
                            {'status':'FAILED','reason':result['status']})
                save('TASK_FINISHED',{'taskId':k,**results[k]})
                if k in raw_targets:provider.close()
            for op in c.operations:
                k=op.taskId
                if k not in ids: continue
                guard()
                inputs=[results[x] for x in op.inputTaskIds]
                if any(x['status']!='SUCCEEDED' for x in inputs):
                    results[k]={'status':'SKIPPED','reason':'DEPENDENCY_FAILED','inputTaskIds':op.inputTaskIds}
                else:
                    self.runs.append(run,'TASK_STARTED',{'taskId':k,'operation':op.operation},guard=True)
                    try:
                        if op.operation=='SHARE':
                            part_id,total_id=op.inputTaskIds
                            total=metric_outcomes[total_id]
                            root=total['execution_trace'][-1]
                            matched=[e['value'] for e in root['operands'] if e.get('specification_id')==by[part_id].specificationId]
                            if len(matched)!=1 or Decimal(inputs[0]['value'])!=matched[0]:
                                raise EvaluationError('ACTUAL_PART_AND_TOTAL_INPUT_MISMATCH')
                        if any(x.get('calculationEvidenceStatus')!='COMPLETE' or not x.get('rootCalculationStepRef') for x in inputs):
                            raise EvaluationError('OPERATION_INPUT_EVIDENCE_INCOMPLETE')
                        results[k]=run_operation(op,*inputs)
                        results[k].update(operationEvidenceRef='analysis-operation:'+_hash([rid,k]),
                            inputEvidenceRefs=[{'taskId':task_id,'calculationStepRef':value['rootCalculationStepRef']}
                                               for task_id,value in zip(op.inputTaskIds,inputs)],
                            calculationEvidenceStatus='COMPLETE')
                    except EvaluationError as exc:
                        results[k]={'status':'FAILED','reason':str(exc),'inputTaskIds':op.inputTaskIds}
                save('TASK_FINISHED',{'taskId':k,**results[k]})
            count=sum(x['status']=='SUCCEEDED' for x in results.values())
            status='SUCCEEDED' if count==len(ids) else 'PARTIAL' if count else 'FAILED'
            self.runs.append(run,'FINISHED',{'status':status,'tasks':[{'taskId':k,**results[k]} for k in ids]},guard=True)
        except ExecutionStopped as exc:
            save('FINISHED',{'status':'ABORTED','reason':str(exc),'tasks':[
                {'taskId':k,'status':'ABORTED' if k not in results else results[k]['status']} for k in ids]})
        finally:
            for provider in raw_providers:
                provider.close()
            if raw_session is not None:raw_session.close()
        # Other infrastructure errors deliberately leave an interrupted RUNNING
        # record; no successful value is returned or automatically retried.
        return dict(self.runs.summary(rid),reusedExecution=False)

# G5.5: historical evidence association; no fact provider or executor is used.


class ExecutionTraceRequest(Contract):
    action: Literal['EXECUTION_TRACE']
    executionId: Identifier | None = None
    analysisPlanId: Identifier | None = None
    revision: int | None = Field(default=None, ge=1)
    section: Literal['summary','tasks','calculation','facts','access','events','history'] = 'summary'
    taskId: Identifier | None = None
    evidenceId: Identifier | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=30)

    @model_validator(mode='after')
    def selection(self):
        if self.section=='history':
            if not self.analysisPlanId or self.revision is None or self.executionId or self.taskId or self.evidenceId:
                raise ValueError('history requires exact analysisPlanId and revision')
        elif not self.executionId or self.analysisPlanId or self.revision is not None:
            raise ValueError('trace requires exact executionId')
        if self.section=='summary' and (self.offset or self.taskId or self.evidenceId):
            raise ValueError('summary does not accept filters or offset')
        if self.evidenceId and self.section not in ('calculation','facts','access'):
            raise ValueError('evidenceId requires calculation, facts or access')
        return self


def _trace_require(condition, code):
    if not condition:
        raise EvidenceError('G5 evidence association: '+code)


class ExecutionTraceService:
    """Reads archived records only. Integrity is local consistency, not a signature."""
    def __init__(self, store):
        self.store, self.runs = store, ExecutionStore(store)
        self.plans = PlanService(None,store)

    def _source(self, run):
        row, events, history = self.plans.plans.read(run['analysisPlanId'],run['revision'])
        c = PlanContent.model_validate(row['plan'])
        _trace_require(row['planHash']==run['planHash'] and c.analysisId==run['analysisId']
                       and c.analysisRevision==run['analysisRevision'] and run['scope']=='SIMULATION_ONLY',
                       'PLAN_REFERENCE_MISMATCH')
        prefix = next((events[:i+1] for i,e in enumerate(events) if e['eventHash']==run['planEventHash']),None)
        _trace_require(prefix is not None,'PLAN_EVENT_NOT_FOUND')
        v,a,confirm = _authorized(row,prefix,history[:run['revision']],run['taskIds'])
        _trace_require((v['eventHash'],a['eventHash'],confirm['eventHash'])==
                       (run['validationHash'],run['authorizationHash'],run['confirmationHash']),
                       'HISTORICAL_AUTHORIZATION_MISMATCH')
        record, proposals = self.plans._source(c)
        allowed = self.plans._check_targets(c,record,proposals)
        _trace_require(not any(p.evidenceStatus in ('INVALID','UNSUPPORTED') or any(x.status=='FAIL' for x in p.validationChecks) for p in proposals),'PROPOSAL_NOT_SUPPORTED')
        targets={t.taskId:t for t in c.targets if t.taskId in run['taskIds']}
        ops={o.taskId:o for o in c.operations if o.taskId in run['taskIds']}
        _trace_require(set(targets)|set(ops)==set(run['taskIds']) and len(set(run['taskIds']))==len(run['taskIds'])
                       and set(run['knowledgeHashes'])==set(targets),'TASK_SCOPE_MISMATCH')
        checked={t['taskId']:t for t in v['payload']['targets']}
        graphs={};self._approved_recipes={}
        for k,t in targets.items():
            saved=checked[k]; g=saved['executionGraph']
            _trace_require(t.specificationId in allowed and saved['specificationId']==t.specificationId
                           and saved['executionKnowledgeHash']==run['knowledgeHashes'][k]
                           and g['executionSubgraphId']=='execution:'+_hash({x:y for x,y in g.items() if x!='executionSubgraphId'})
                           and g['analysisPlanReference']=={'analysisPlanId':row['analysisPlanId'],'revision':row['revision']}
                           and g['plannerOutput']['root_specification_id']==t.specificationId
                           and g['plannerOutput']['context']==asdict(CalculationContext(*t.context.model_dump().values())),
                           'ARCHIVED_GRAPH_MISMATCH')
            graphs[k]=g
            if saved.get('approvedFactRecipes'):
                self._approved_recipes[k]=saved['approvedFactRecipes']
                _trace_require({f:r['recipe'] for f,r in saved['approvedFactRecipes'].items()}=={r.factId:r.model_dump(exclude_none=True) for r in c.factRecipes if r.taskId==k},'ARCHIVED_RECIPE_MISMATCH')
        opchecks={o['taskId']:o for o in v['payload']['operations']}
        for k,o in ops.items():
            _trace_require(set(o.inputTaskIds)<=set(targets) and operation_check(o,targets,checked,strict_recipes='recipeComparison' in opchecks[k])==opchecks[k]
                           and opchecks[k]['status']!='BLOCKED','OPERATION_SCOPE_MISMATCH')
        return c,graphs,ops

    def _verify(self, run, events, graphs, ops):
        rid=run['executionId']; ids=set(run['taskIds'])
        _trace_require(bool(events) and events[0]['kind']=='STARTED' and sum(e['kind']=='STARTED' for e in events)==1,'RUN_START_MISMATCH')
        # Pre-G5.4 records lack step references. Do not label them complete.
        legacy=any(e['kind']=='TASK_FINISHED' and e['payload'].get('status')=='SUCCEEDED'
                   and e['payload'].get('calculationEvidenceStatus') is None for e in events)
        if legacy:
            return 'NOT_CAPTURED',[],{},{}
        facts={}; accesses={}; identities=set(); started=set(); pending={}; outcomes={}; done={}; used={}; usage_ids=set(); incomplete=set()
        readers={k:CapturedFacts(None,None,None,None) for k in graphs}
        links={k:CalculationEvidenceLinks(rid,k,g,readers[k]) for k,g in graphs.items()}
        active=None
        for e in events[1:]:
            kind,p=e['kind'],e['payload']; k=p.get('taskId')
            if k is not None:
                _trace_require(k in ids and k not in done,'UNKNOWN_OR_FINISHED_TASK')
            if kind=='TASK_STARTED':
                _trace_require(k not in started and active is None,'TASK_START_ORDER')
                started.add(k); active=k
                if k in graphs:
                    _trace_require(p['executionSubgraphId']==graphs[k]['executionSubgraphId']
                                   and p['executionKnowledgeHash']==run['knowledgeHashes'][k],'TASK_GRAPH_MISMATCH')
                else:
                    _trace_require(k in ops and p['operation']==ops[k].operation,'TASK_OPERATION_MISMATCH')
            elif kind=='DATA_ACCESS_STARTED':
                aid=p['accessId']
                _trace_require(active in graphs and aid not in accesses and p['dataScope']=='SIMULATION_ONLY'
                               and p['context']==graphs[active]['plannerOutput']['context']
                               and p['factType'] in ('specification','data_input'),'ACCESS_START_MISMATCH')
                approved=getattr(self,'_approved_recipes',{}).get(active)
                if approved is not None:
                    entry=p.get('recipe',{}); rec=FactRecipe.model_validate(entry.get('recipe',{})); context=CalculationContext(**p['context']); sql,params=recipe_sql(rec,context)
                    _trace_require(p.get('provider')=='MYSQL_LOCAL_AGGREGATE' and entry==approved.get(rec.factId) and p.get('sqlTemplate')==sql and p.get('parameters')==[str(x) for x in params],'MYSQL_RECIPE_ACCESS_MISMATCH')
                if run.get('mysqlSnapshotRef'):
                    _trace_require(p.get('provider')=='MYSQL_LOCAL_AGGREGATE' and p.get('snapshotRef')==run['mysqlSnapshotRef'],'MYSQL_RUN_SNAPSHOT_MISMATCH')
                accesses[aid]={'start':p,'terminal':None,'taskIds':set(),'initiatingTaskId':active}
            elif kind in ('DATA_ACCESS_SUCCEEDED','DATA_ACCESS_FAILED'):
                a=accesses[p['accessId']]
                _trace_require(a['terminal'] is None and active==a['initiatingTaskId'] and p['status']==('VALIDATED' if kind.endswith('SUCCEEDED') else 'FAILED'),'ACCESS_TERMINAL_MISMATCH')
                a['terminal']=p
            elif kind=='FACT_CAPTURED':
                f=p['factEvidenceId']; aid=p['accessId']; a=accesses[aid]
                identity=(aid,tuple(p['identity']))
                _trace_require(f not in facts and identity not in identities and a['terminal'] is not None
                               and active in graphs and a['terminal']['status']=='VALIDATED' and p['context']==a['start']['context']
                               and p['factType']==a['start']['factType'] and p['dataScope']=='SIMULATION_ONLY'
                               and len(p['identity'])==(1 if p['factType']=='specification' else 4)
                               and bool(p['source_ref']) and 'unit_code' in p and Decimal(p['value']).is_finite(),'FACT_CAPTURE_MISMATCH')
                if a['start'].get('provider')=='MYSQL_LOCAL_AGGREGATE':
                    recipe=a['start']['recipe']['recipe']; key=(p['factType'],tuple(p['identity']))
                    _trace_require(required_keys(graphs[active]).get(key)==recipe['factId'] and p.get('resourceEvidenceId')==recipe['resourceEvidenceId'] and p['unit_code']==recipe['unitCode'] and p.get('semanticBasis')==recipe['semanticBasis'] and a['terminal']['matchedRowCount']>0 and a['terminal']['matchedRowCount']==a['terminal']['nonNullRowCount'],'MYSQL_RECIPE_FACT_MISMATCH')
                if a['start'].get('provider')=='MYSQL_LOCAL_AGGREGATE' and a['start']['recipe']['recipe'].get('marketValues'):
                    _trace_require(a['terminal'].get('matchedMarketCount')==len(a['start']['recipe']['recipe']['marketValues']),'MYSQL_MARKET_COVERAGE_MISMATCH')
                identities.add(identity); facts[f]=p
            elif kind in ('FACT_LOOKUP_STARTED','FACT_LOOKUP_FAILED','FACT_REFERENCED'):
                _trace_require(active==k and k in graphs and p['context']==graphs[k]['plannerOutput']['context'],'FACT_LOOKUP_CONTEXT')
                key=(p['factType'],tuple(p['identity']))
                if kind=='FACT_LOOKUP_STARTED':
                    _trace_require(k not in pending,'OVERLAPPING_LOOKUP'); pending[k]=key
                else:
                    _trace_require(pending.pop(k,None)==key,'LOOKUP_ORDER')
                    if kind=='FACT_REFERENCED':
                        f=facts[p['factEvidenceId']]
                        _trace_require((f['factType'],tuple(f['identity']))==key and f['context']==p['context']
                                       and f['accessId']==p['accessId'],'FACT_REFERENCE_MISMATCH')
                        readers[k].used[key]=f; accesses[f['accessId']]['taskIds'].add(k)
                    elif p.get('accessId') is not None:
                        a=accesses[p['accessId']]
                        _trace_require(a['start']['context']==p['context'] and a['start']['factType']==p['factType'],'FAILED_LOOKUP_ACCESS_MISMATCH')
                        a['taskIds'].add(k)
            elif kind=='CALCULATION_STEP':
                _trace_require(active==k and k in graphs and k not in outcomes,'STEP_TASK_MISMATCH')
                payload={x:y for x,y in p.items() if x not in ('taskId','calculationStepRef','inputEvidenceRefs','executionSubgraphId')}
                ref,refs=links[k].link_step(payload)
                _trace_require(p['calculationStepRef']==ref and p['inputEvidenceRefs']==refs
                               and p['executionSubgraphId']==graphs[k]['executionSubgraphId'],'STEP_REFERENCE_MISMATCH')
                links[k].accept(payload,ref,refs)
                used[ref]={'taskId':k,'expected':[(r['factEvidenceId'],r['accessId'],r.get('nodeId'),payload['specification_id'],payload['expression_id'],
                      'DIRECT_FACT' if payload['kind']=='SPECIFICATION_FACT' else 'FORMULA_INPUT') for r in refs if r['referenceType']=='FACT_EVIDENCE'],'seen':[]}
            elif kind=='FACT_USED':
                use=used[p['calculationStepRef']]
                item=(p['factEvidenceId'],p['accessId'],p['nodeId'],p['specificationId'],p['expressionId'],p['usageType'])
                _trace_require(active==k==use['taskId'] and item in use['expected'] and item not in use['seen']
                               and p['usageEvidenceId'] not in usage_ids,'FACT_USAGE_MISMATCH')
                use['seen'].append(item); usage_ids.add(p['usageEvidenceId'])
            elif kind=='METRIC_OUTCOME':
                _trace_require(active==k and k in graphs and k not in outcomes,'OUTCOME_TASK_MISMATCH')
                result=p['result']
                for r in result['fact_evidence']:
                    f=facts[r['factEvidenceId']]
                    _trace_require(f['accessId']==r['accessId'] and f['factType']==r['fact_type'] and f['identity']==r['identity']
                                   and readers[k].used.get((f['factType'],tuple(f['identity'])))==f,'OUTCOME_FACT_MISMATCH')
                if p['calculationEvidenceStatus']=='COMPLETE':
                    ref=links[k].verify_result(result)
                    _trace_require(result['status'] in SUCCESS and ref==p['rootCalculationStepRef']
                                   and all(u['seen']==u['expected'] for u in used.values() if u['taskId']==k)
                                   and k not in pending and k not in incomplete,'METRIC_CLOSURE_MISMATCH')
                else:
                    _trace_require(p['calculationEvidenceStatus']=='INCOMPLETE' and p['rootCalculationStepRef'] is None,'OUTCOME_STATUS_MISMATCH')
                outcomes[k]=p
            elif kind=='CALCULATION_EVIDENCE_INCOMPLETE':
                _trace_require(active==k and k in graphs,'INCOMPLETE_TASK_MISMATCH'); incomplete.add(k)
            elif kind=='TASK_FINISHED':
                status=p['status']
                _trace_require(status in ('SUCCEEDED','FAILED','SKIPPED') and
                               (active==k or (status=='SKIPPED' and k in ops and active is None)),'TASK_TERMINAL_MISMATCH')
                if status=='SUCCEEDED':
                    _trace_require(p['calculationEvidenceStatus']=='COMPLETE','TASK_EVIDENCE_MISSING')
                    if k in graphs:
                        o=outcomes[k]; result=o['result']
                        exact=[{**facts[r['factEvidenceId']],'fact_type':r['fact_type']} for r in result['fact_evidence']]
                        _trace_require(o['calculationEvidenceStatus']=='COMPLETE' and p['rootCalculationStepRef']==o['rootCalculationStepRef']
                                       and p['value']==result['value'] and p['unitCode']==reported_unit({**result,'fact_evidence':exact}),'METRIC_RESULT_MISMATCH')
                    else:
                        op=ops[k]; inputs=[done[x] for x in op.inputTaskIds]
                        _trace_require(all(x['status']=='SUCCEEDED' for x in inputs) and p['operation']==op.operation
                                       and p['inputTaskIds']==op.inputTaskIds and p['inputValues']==[x['value'] for x in inputs]
                                       and p['inputEvidenceRefs']==[{'taskId':i,'calculationStepRef':x['rootCalculationStepRef']} for i,x in zip(op.inputTaskIds,inputs)]
                                       and p['operationEvidenceRef']=='analysis-operation:'+_hash([rid,k])
                                       and p['inputUnitCode']==inputs[0]['unitCode']==inputs[1]['unitCode']
                                       and bool(p['inputUnitCode']) and p['unitCode']==(p['inputUnitCode'] if op.operation=='DIFFERENCE' else 'PERCENT')
                                       and p['formula']=={'DIFFERENCE':'left - right','PERCENT_CHANGE':'(left-right)/right*100','SHARE':'left/right*100'}[op.operation]
                                       and Decimal(p['value']).is_finite(),'OPERATION_REFERENCE_MISMATCH')
                else:
                    _trace_require('value' not in p,'FAILED_TASK_PUBLISHED_VALUE')
                    if status=='SKIPPED':
                        _trace_require(p['inputTaskIds']==ops[k].inputTaskIds and any(done[x]['status']!='SUCCEEDED' for x in ops[k].inputTaskIds),'SKIP_DEPENDENCY_MISMATCH')
                done[k]=p; active=None
            elif kind=='FINISHED':
                _trace_require([x['taskId'] for x in p['tasks']]==run['taskIds'],'TERMINAL_TASK_SCOPE')
                if p['status']=='ABORTED':
                    _trace_require(all(x=={'taskId':x['taskId'],'status':done.get(x['taskId'],{}).get('status','ABORTED')} for x in p['tasks']),'ABORTED_TASK_MISMATCH')
                else:
                    n=sum(x['status']=='SUCCEEDED' for x in done.values())
                    _trace_require(active is None and set(done)==ids and p['tasks']==[done[x] for x in run['taskIds']]
                                   and p['status']==('SUCCEEDED' if n==len(ids) else 'PARTIAL' if n else 'FAILED'),'FINISHED_RESULT_MISMATCH')
            else:
                raise EvidenceError('G5 evidence association: UNKNOWN_EVENT_KIND')
        finish=_last(events,'FINISHED')
        counts={}
        for f in facts.values(): counts[f['accessId']]=counts.get(f['accessId'],0)+1
        _trace_require(all(n<=accesses[aid]['terminal']['returnedRowCount'] for aid,n in counts.items()),'CAPTURE_COUNT_MISMATCH')
        status='COMPLETE' if finish and finish['payload']['status']=='SUCCEEDED' else 'INCOMPLETE'
        tasks=[{'taskId':k,'status':done.get(k,{}).get('status','ABORTED' if finish else 'RUNNING_OR_INTERRUPTED'),
                'evidenceStatus':'COMPLETE' if done.get(k,{}).get('status')=='SUCCEEDED' else 'INCOMPLETE'}
               for k in run['taskIds']]
        return status,tasks,facts,accesses

    @staticmethod
    def _page(items,req):
        if req.offset>len(items): raise EvidenceError('分页偏移超过实际记录数量')
        end=min(req.offset+req.limit,len(items))
        return {'items':items[req.offset:end],'total':len(items),'offset':req.offset,'nextOffset':end if end<len(items) else None}

    def trace(self, request):
        req=ExecutionTraceRequest.model_validate(request)
        base={'traceScope':'HISTORICAL_EXECUTION_EVIDENCE','executionAuthorized':False,'dataAccessPerformed':False,
              'calculationPerformed':False,'conclusionEvidenceStatus':'NOT_CAPTURED_IN_G5',
              'integrityScope':'LOCAL_HASH_CHAIN_AND_ARCHIVED_REFERENCE_CONSISTENCY'}
        if req.section=='history':
            self.plans.plans.read(req.analysisPlanId,req.revision)
            with self.store._transaction() as db:
                rows=db.execute('SELECT run_id FROM g5_runs WHERE plan_id=? AND revision=? ORDER BY rowid',
                                (req.analysisPlanId,req.revision)).fetchall() if self.runs._has_tables(db) else []
                items=[]
                for r in rows:
                    run,ev=self.runs._read(db,r['run_id']); end=_last(ev,'FINISHED')
                    items.append({'executionId':run['executionId'],'createdAt':run['createdAt'],'status':end['payload']['status'] if end else 'RUNNING_OR_INTERRUPTED',
                                  'repeatOf':run['repeatOf'],'taskCount':len(run['taskIds'])})
            return dict(base,analysisPlanId=req.analysisPlanId,revision=req.revision,section=req.section,
                        evidenceStatus='NOT_EXECUTED' if not items else 'HISTORY_INDEX_ONLY',data=self._page(items,req))
        context={'executionId':req.executionId,**base}
        try:
            run,events=self.runs.read(req.executionId)
            c,graphs,ops=self._source(run)
            status,tasks,facts,accesses=self._verify(run,events,graphs,ops)
        except (EvidenceError, CalculationEvidenceError, KeyError, TypeError, ValueError, DecimalException) as exc:
            # Do not return a value or evidence payload from an inconsistent chain.
            if isinstance(exc,EvidenceError) and str(exc)=='执行记录不存在': raise
            if isinstance(exc,EvidenceError) and str(exc)=='执行记录尚不存在': raise
            return dict(context,evidenceStatus='INCONSISTENT',reason=str(exc) if isinstance(exc,(EvidenceError,CalculationEvidenceError)) else 'ARCHIVED_EVIDENCE_CONTRACT_MISMATCH')
        finish=_last(events,'FINISHED')
        context.update(analysisPlanId=run['analysisPlanId'],revision=run['revision'],analysisId=run['analysisId'],
                       analysisRevision=run['analysisRevision'],selectedProposalIds=c.selectedProposalIds,objective=c.objective,section=req.section,
                       historicalPlanEvidence={k:run[k] for k in ('planHash','validationHash','confirmationHash','authorizationHash','planEventHash')},
                       status=finish['payload']['status'] if finish else 'RUNNING_OR_INTERRUPTED',evidenceStatus=status,
                       historicalAuthorizationVerified=True,scope=run['scope'],eventCount=len(events),
                       sourceLimit='Archived actual MySQL aggregate or legacy API access; runtime recipe semantics are analysis assumptions, not official source mappings.',
                       knowledgeLimit='Archived graph and stored knowledge hash; no current ontology revalidation.',
                       resultPublicationStatus='TERMINAL_RESULTS_ONLY' if finish and finish['payload']['status']!='ABORTED' else 'NO_PUBLISHED_RESULT; details are observed historical evidence.')
        if req.taskId and req.taskId not in run['taskIds']: raise EvidenceError('任务不属于该执行')
        if status=='NOT_CAPTURED': return dict(context,notice='历史执行缺少G5.4步骤关联；不返回已验证的结果')
        if req.section=='summary':
            return dict(context,taskCount=len(tasks),taskStatusCounts={s:sum(x['status']==s for x in tasks) for s in sorted({x['status'] for x in tasks})},
                        factCount=len(facts),accessCount=len(accesses),calculationStepCount=sum(e['kind']=='CALCULATION_STEP' for e in events))
        if req.section=='tasks':
            terminals={e['payload']['taskId']:e['payload'] for e in events if e['kind']=='TASK_FINISHED'}
            target={t.taskId:t for t in c.targets}
            items=[{**t,**({'specificationId':target[t['taskId']].specificationId,'context':target[t['taskId']].context.model_dump()} if t['taskId'] in target else {'operation':ops[t['taskId']].operation}),
                    **(terminals.get(t['taskId'],{}) if finish and finish['payload']['status']!='ABORTED' else {})} for t in tasks if not req.taskId or t['taskId']==req.taskId]
        elif req.section=='facts':
            captured_by={}; referenced_by={}; used_by={}; active=None
            for e in events:
                p=e['payload']
                if e['kind']=='TASK_STARTED': active=p['taskId']
                elif e['kind']=='TASK_FINISHED': active=None
                elif e['kind']=='FACT_CAPTURED': captured_by[p['factEvidenceId']]=active
                elif e['kind']=='FACT_REFERENCED': referenced_by.setdefault(p['factEvidenceId'],set()).add(p['taskId'])
                elif e['kind']=='FACT_USED': used_by.setdefault(p['factEvidenceId'],[]).append(p)
            items=[{**f,'captureTaskId':captured_by[fid],'referencedTaskIds':sorted(referenced_by.get(fid,set())),
                    'usedTaskIds':sorted({u['taskId'] for u in used_by.get(fid,[])}),
                    'usageCount':len(used_by.get(fid,[])), 'usageStatus':'USED_IN_COMPLETED_STEP' if used_by.get(fid) else 'CAPTURED_NOT_USED'}
                   for fid,f in facts.items()
                   if (not req.taskId or req.taskId==captured_by[fid] or req.taskId in referenced_by.get(fid,set()))
                   and (not req.evidenceId or fid==req.evidenceId)]
        elif req.section=='access':
            items=[{**a['start'],'outcome':a['terminal'],'initiatingTaskId':a['initiatingTaskId'],'referencingTaskIds':sorted(a['taskIds'])} for aid,a in accesses.items()
                   if (not req.taskId or req.taskId in a['taskIds'] or req.taskId==a['initiatingTaskId']) and (not req.evidenceId or req.evidenceId==aid)]
        elif req.section=='calculation':
            items=[e['payload'] for e in events if (e['kind']=='CALCULATION_STEP' or (e['kind']=='TASK_FINISHED' and e['payload'].get('operationEvidenceRef')))
                   and (not req.taskId or e['payload']['taskId']==req.taskId)
                   and (not req.evidenceId or req.evidenceId in (e['payload'].get('calculationStepRef'),e['payload'].get('operationEvidenceRef')))]
        else:
            items=[{**{k:v for k,v in e.items() if k!='payload'},'taskId':e['payload'].get('taskId'),
                    'reference':{k:v for k,v in e['payload'].items() if k in ('accessId','factEvidenceId','calculationStepRef','operationEvidenceRef','status','reason','usageEvidenceId')}}
                   for e in events if not req.taskId or e['payload'].get('taskId')==req.taskId]
        return dict(context,data=self._page(items,req))
