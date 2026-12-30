"""I4.3: retain answer claims with historical references; trace only on request.
No database/business access, calculation, ontology mutation, or LLM-inference validation.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal
import json
from pydantic import Field, model_validator
from .models import Contract, Identifier, ReasonText
from .evidence import EvidenceError, _hash, _json
from .execution import ExecutionTraceService
from .plan import PlanStore, PlanService


class KnowledgeRef(Contract):
    proposalId: Identifier
    claimId: Identifier


class KnowledgeConclusion(Contract):
    kind: Literal['KNOWLEDGE']
    claimId: Identifier
    statement: ReasonText
    knowledgeRefs: list[KnowledgeRef] = Field(min_length=1,max_length=8)


class MeasuredConclusion(Contract):
    kind: Literal['MEASURED']
    claimId: Identifier
    taskId: Identifier


class JudgmentConclusion(Contract):
    kind: Literal['INTERPRETATION','HYPOTHESIS','LIMITATION']
    claimId: Identifier
    statement: ReasonText
    knowledgeRefs: list[KnowledgeRef] = Field(default_factory=list,max_length=8)
    taskIds: list[Identifier] = Field(default_factory=list,max_length=8)
    @model_validator(mode='after')
    def basis(self):
        if not (self.knowledgeRefs or self.taskIds):raise ValueError('Conclusion judgment must reference evidence')
        return self


ConclusionClaim=Annotated[KnowledgeConclusion|MeasuredConclusion|JudgmentConclusion,Field(discriminator='kind')]


class ConclusionRecordRequest(Contract):
    action: Literal['CONCLUSION_RECORD']
    analysisId: Identifier
    analysisRevision: int = Field(ge=1)
    analysisPlanId: Identifier | None = None
    planRevision: int | None = Field(default=None,ge=1)
    executionId: Identifier | None = None
    claims: list[ConclusionClaim] = Field(min_length=1,max_length=24)
    @model_validator(mode='after')
    def selection(self):
        if (self.analysisPlanId is None)!=(self.planRevision is None):raise ValueError('Plan requires exact id and revision')
        if self.executionId and not self.analysisPlanId:raise ValueError('Execution requires exact plan reference')
        if len({c.claimId for c in self.claims})!=len(self.claims):raise ValueError('Duplicate conclusion claim id')
        if any(isinstance(c,MeasuredConclusion) or getattr(c,'taskIds',[]) for c in self.claims) and not self.executionId:raise ValueError('Measured result requires actual execution evidence')
        for c in self.claims:
            refs=getattr(c,'knowledgeRefs',[]); tasks=getattr(c,'taskIds',[])
            if len({(r.proposalId,r.claimId) for r in refs})!=len(refs) or len(set(tasks))!=len(tasks):raise ValueError('Duplicate evidence reference')
        return self


class ConclusionTraceRequest(Contract):
    action: Literal['CONCLUSION_TRACE']
    conclusionId: Identifier
    section: Literal['summary','decision','semantic','calculation','data','conclusion'] = 'summary'
    claimId: Identifier | None = None
    taskId: Identifier | None = None
    dataSection: Literal['facts','access'] = 'facts'
    offset: int = Field(default=0,ge=0)
    limit: int = Field(default=5,ge=1,le=20)
    @model_validator(mode='after')
    def selection(self):
        if self.taskId and self.section not in ('calculation','data'):raise ValueError('taskId only valid for calculation/data')
        if self.dataSection!='facts' and self.section!='data':raise ValueError('dataSection only valid for data')
        return self


class ConclusionFindRequest(Contract):
    action: Literal['CONCLUSION_FIND']
    analysisId: Identifier | None = None
    questionContains: Annotated[str,Field(min_length=2,max_length=256)] | None = None
    limit: int = Field(default=5,ge=1,le=10)
    @model_validator(mode='after')
    def selection(self):
        if (self.analysisId is None)==(self.questionContains is None):raise ValueError('Provide explicit analysisId or question text, never global latest')
        if self.questionContains is not None and not self.questionContains.strip():raise ValueError('Question text cannot be blank')
        return self


def _page(items,offset,limit):
    if offset>len(items):raise EvidenceError('分页偏移超出结论记录')
    end=min(offset+limit,len(items));return {'items':items[offset:end],'total':len(items),'offset':offset,'nextOffset':end if end<len(items) else None}


def _exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='i43_conclusions'").fetchone() is not None


class ConclusionService:
    def __init__(self,store):self.store=store

    def _resolve(self,req):
        record=self.store.load(req.analysisId,req.analysisRevision)
        if record is None:raise EvidenceError('Conclusion requires existing analysis revision')
        revision_hash=next(h['revisionHash'] for h in self.store.history(req.analysisId) if h['revision']==req.analysisRevision)
        selected=None;plan_hash=None
        if req.analysisPlanId:
            row,_,_=PlanStore(self.store).read(req.analysisPlanId,req.planRevision)
            if row['plan']['analysisId']!=req.analysisId or row['plan']['analysisRevision']!=req.analysisRevision:raise EvidenceError('Conclusion plan belongs to another analysis revision')
            selected=set(row['plan']['selectedProposalIds']);plan_hash=row['planHash']
        proposals={p.proposal.proposalId:p for p in record.proposals if selected is None or p.proposal.proposalId in selected}
        tasks={};execution_basis=None
        proposal_scopes={k:PlanService(None,self.store)._check_targets(None,record,[p]) for k,p in proposals.items()} if req.executionId else {}
        if req.executionId:
            trace=ExecutionTraceService(self.store)
            result=trace.trace({'action':'EXECUTION_TRACE','executionId':req.executionId,'section':'tasks','limit':30})
            if (result.get('analysisPlanId')!=req.analysisPlanId or result.get('revision')!=req.planRevision or result.get('analysisId')!=req.analysisId or result.get('analysisRevision')!=req.analysisRevision
                    or result.get('historicalPlanEvidence',{}).get('planHash')!=plan_hash or result.get('historicalAuthorizationVerified') is not True
                    or result.get('status') not in ('SUCCEEDED','PARTIAL') or result.get('evidenceStatus') not in ('COMPLETE','INCOMPLETE') or result.get('resultPublicationStatus')!='TERMINAL_RESULTS_ONLY'):
                raise EvidenceError('Conclusion requires verified terminal execution in the same plan revision')
            execution_basis={'executionId':req.executionId,'eventCount':result['eventCount'],'historicalPlanEvidence':result['historicalPlanEvidence'],'scope':result['scope'],'status':result['status']}
            data=result['data'];all_tasks=list(data['items'])
            while data['nextOffset'] is not None:
                more=trace.trace({'action':'EXECUTION_TRACE','executionId':req.executionId,'section':'tasks','limit':30,'offset':data['nextOffset']})
                if more.get('eventCount')!=execution_basis['eventCount']:raise EvidenceError('Execution changed while reading historical evidence')
                data=more['data'];all_tasks.extend(data['items'])
            for t in all_tasks:
                if t.get('status')=='SUCCEEDED' and t.get('evidenceStatus')=='COMPLETE' and t.get('calculationEvidenceStatus')=='COMPLETE' and 'value' in t:
                    target_specs={x['specificationId'] for x in row['plan']['targets'] if x['taskId'] in ([t['taskId']] if 'specificationId' in t else t.get('inputTaskIds',[]))}
                    tasks[t['taskId']]={**{k:t[k] for k in ('taskId','specificationId','context','operation','inputTaskIds','value','unitCode','businessUnitStatus','rootCalculationStepRef','operationEvidenceRef') if k in t},'proposalIds':sorted(k for k,scope in proposal_scopes.items() if scope & target_specs)}
        resolved=[]
        for c in req.claims:
            knowledge=[];observations=[]
            for r in getattr(c,'knowledgeRefs',[]):
                p=proposals.get(r.proposalId)
                match=next((x for x in p.claimVerifications if x.claim.claimId==r.claimId and x.status=='VERIFIED'),None) if p else None
                if p is None or p.evidenceStatus not in ('SUPPORTED','NEEDS_CLARIFICATION') or any(x.status=='FAIL' for x in p.validationChecks) or match is None:
                    raise EvidenceError('Conclusion knowledge reference is not an archived verified claim')
                knowledge.append({'proposalId':r.proposalId,'claimId':r.claimId,'verificationHash':_hash(match.model_dump(mode='json'))})
            for task in ([c.taskId] if isinstance(c,MeasuredConclusion) else getattr(c,'taskIds',[])):
                if task not in tasks:raise EvidenceError('Conclusion result is not a successful evidence-complete task')
                observations.append(tasks[task])
            label='EXACT_ARCHIVED_TASK_RESULT' if isinstance(c,MeasuredConclusion) else 'ARCHIVED_REFERENCE_CHECKED_TEXT_NOT_VERIFIED' if isinstance(c,KnowledgeConclusion) else 'MODEL_JUDGMENT_NOT_ESTABLISHED_FACT'
            resolved.append({'claimId':c.claimId,'kind':c.kind,'basisStatus':label,'knowledgeRefs':knowledge,'taskResults':observations,**({'statement':c.statement} if not isinstance(c,MeasuredConclusion) else {})})
        return {'request':req.model_dump(mode='json'),'question':record.intent.originalQuestion,'analysisRevisionHash':revision_hash,'planHash':plan_hash,'executionBasis':execution_basis,'claims':resolved},record,proposals

    @staticmethod
    def _decode(row):
        value=json.loads(row['payload']);cid='conclusion:'+_hash(value)
        if cid!=row['conclusion_id'] or value['question']!=row['question'] or value['request']['analysisId']!=row['analysis_id']:raise EvidenceError('Conclusion archive checksum/index mismatch')
        return value

    def _load(self,cid):
        with self.store._transaction() as db:
            row=db.execute('SELECT * FROM i43_conclusions WHERE conclusion_id=?',(cid,)).fetchone() if _exists(db) else None
            if row is None:raise EvidenceError('Historical conclusion not found; do not reconstruct it')
            return self._decode(row)

    def record(self,req):
        value,_,_=self._resolve(req);cid='conclusion:'+_hash(value)
        with self.store._transaction(write=True) as db:
            db.execute('CREATE TABLE IF NOT EXISTS i43_conclusions(conclusion_id TEXT PRIMARY KEY,analysis_id TEXT NOT NULL,question TEXT NOT NULL,created_at TEXT NOT NULL,payload TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS i43_conclusions_analysis_idx ON i43_conclusions(analysis_id,created_at)')
            row=db.execute('SELECT * FROM i43_conclusions WHERE conclusion_id=?',(cid,)).fetchone()
            if row is not None:
                if self._decode(row)!=value:raise EvidenceError('Conflicting conclusion archive')
            else:db.execute('INSERT INTO i43_conclusions VALUES(?,?,?,?,?)',(cid,req.analysisId,value['question'],datetime.now(timezone.utc).isoformat(),_json(value)))
        return self._summary(cid,value)

    @staticmethod
    def _summary(cid,value):
        req=value['request'];return {'conclusionId':cid,'analysisId':req['analysisId'],'analysisRevision':req['analysisRevision'],'question':value['question'],'conclusionEvidenceStatus':'REFERENCE_LINKED','executionId':req['executionId'],'dataScope':(value['executionBasis'] or {}).get('scope'),'claims':[{'claimId':c['claimId'],'kind':c['kind'],'basisStatus':c['basisStatus'],**({'statement':c['statement']} if 'statement' in c else {'taskResult':c['taskResults'][0]})} for c in value['claims']], 'businessRowsAccessed':False,'executionAuthorized':False,'calculationPerformed':False,'notice':'References and archived task results checked; model statements are not automatically true, causal, or enterprise-approved.'}

    def find(self,req):
        with self.store._transaction() as db:
            if not _exists(db):rows=[]
            elif req.analysisId:rows=db.execute('SELECT * FROM i43_conclusions WHERE analysis_id=? ORDER BY created_at DESC,conclusion_id LIMIT ?',(req.analysisId,req.limit+1)).fetchall()
            else:rows=db.execute('SELECT * FROM i43_conclusions WHERE instr(question,?)>0 ORDER BY created_at DESC,conclusion_id LIMIT ?',(req.questionContains,req.limit+1)).fetchall()
            items=[]
            for row in rows[:req.limit]:
                v=self._decode(row);q=v['request'];items.append({'conclusionId':row['conclusion_id'],'question':v['question'],'analysisId':q['analysisId'],'analysisRevision':q['analysisRevision'],'executionId':q['executionId'],'createdAt':row['created_at']})
        return {'status':'NOT_FOUND' if not items else 'AMBIGUOUS' if len(rows)>1 else 'FOUND','items':items,'truncated':len(rows)>req.limit,'businessRowsAccessed':False,'notice':'Explicit historical match only; clarify multiple records, never choose latest globally.'}

    def trace(self,req):
        value=self._load(req.conclusionId);source=ConclusionRecordRequest.model_validate(value['request']);resolved,record,proposals=self._resolve(source)
        if resolved!=value:raise EvidenceError('Conclusion evidence association changed or is inconsistent')
        base={'conclusionId':req.conclusionId,'question':value['question'],'section':req.section,'traceScope':'ARCHIVED_CONCLUSION_EVIDENCE','businessRowsAccessed':False,'calculationPerformed':False,'executionAuthorized':False}
        claims=[c for c in value['claims'] if req.claimId is None or c['claimId']==req.claimId]
        if not claims:raise EvidenceError('Claim not part of this conclusion')
        if req.section=='summary':
            summary=self._summary(req.conclusionId,{**value,'claims':claims});return {**base,**summary}
        if req.section=='conclusion':return {**base,'data':_page(claims,req.offset,req.limit)}
        krefs=sorted({(r['proposalId'],r['claimId']) for c in claims for r in c['knowledgeRefs']})
        task_proposals={p for c in claims for t in c['taskResults'] for p in t['proposalIds']}
        if req.section=='decision':
            # Include the selected archived proposals that grounded the analysis;
            # no fabricated decision rationale inferred from a numeric value.
            used=sorted({p for p,_ in krefs}|task_proposals)
            items=[{'proposalId':p,'title':proposals[p].proposal.title,'objective':proposals[p].proposal.objective,'targets':[x.model_dump(mode='json') for x in proposals[p].proposal.targets],'evidenceStatus':proposals[p].evidenceStatus,'decisionReason':proposals[p].decisionReason} for p in used]
            return {**base,'data':_page(items,req.offset,req.limit),'analysisId':record.analysisId,'analysisRevision':record.revision}
        if req.section=='semantic':
            items=[]
            context_refs={(p,v.claim.claimId) for p in task_proposals for v in proposals[p].claimVerifications if v.status=='VERIFIED'}
            for p,k in sorted(set(krefs)|context_refs):
                v=next(x for x in proposals[p].claimVerifications if x.claim.claimId==k)
                items.append({'proposalId':p,'claimId':k,'relationToConclusion':'EXPLICIT_REFERENCE' if (p,k) in krefs else 'EXECUTION_PROPOSAL_CONTEXT','claim':v.claim.model_dump(mode='json'),'observedValue':v.observedValue,'reason':v.reason,'evidence':[x.model_dump(mode='json') for x in v.evidence]})
            return {**base,'data':_page(items,req.offset,req.limit),'status':'NO_EXPLICIT_KNOWLEDGE_CLAIM' if not items else 'VERIFIED_ARCHIVED_RELATIONS'}
        tasks=sorted({t['taskId'] for c in claims for t in c['taskResults']})
        if req.taskId and req.taskId not in tasks:raise EvidenceError('Task not associated with selected conclusion claim')
        if not tasks:return {**base,'status':'NOT_CAPTURED','notice':'Selected conclusion has no executed factual basis.'}
        if not req.taskId and len(tasks)>1:return {**base,'status':'SELECT_TASK','taskIds':tasks}
        task=req.taskId or tasks[0];section='calculation' if req.section=='calculation' else req.dataSection
        result=ExecutionTraceService(self.store).trace({'action':'EXECUTION_TRACE','executionId':source.executionId,'section':section,'taskId':task,'offset':req.offset,'limit':req.limit})
        if result.get('evidenceStatus') not in ('COMPLETE','INCOMPLETE'):raise EvidenceError('Historical execution trace inconsistent')
        return {**base,'taskId':task,'executionId':source.executionId,'executionEvidenceStatus':result['evidenceStatus'],'data':result['data']}
