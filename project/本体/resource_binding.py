"""R3-R5: registered candidate links, scoped metadata verification, G3 provenance.
No free SQL, row access, confirmation or execution authorization.
"""
from __future__ import annotations

import hashlib
from collections import Counter
import json
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from data_discovery import load_profiles, TYPE_GROUPS
from data_source import discover_live, schema_digest, configuration_status, SourceDiagnosticError
from tidb_source import SourceDiagnosticError as LegacySourceDiagnosticError

VERSION = 'R7-1.0'
REGISTRY_PATH = Path(__file__).resolve().parent.parent/'指标'/'数据源映射'/'data_source_bindings.json'
CATALOG_SCHEMA = REGISTRY_PATH.parent.parent/'Schema定义'/'data_source_bindings.schema.json'
RESOURCE_RELATIONS = {'BOUND_TO':('CalculationDataInput','FACT_INPUT'),'HAS_INDICATOR_RESOURCE_CONTEXT':('IndicatorConcept','CONTEXT_SUPPORT'),'HAS_DOMAIN_RESOURCE_CONTEXT':('BusinessDomain','CONTEXT_SUPPORT'),'HAS_SPECIFICATION_RESOURCE_CANDIDATE':('IndicatorSpecification','SPECIFICATION_FACT_CANDIDATE')}
ENTITY_TYPES = Literal['BusinessDomain','IndicatorConcept','IndicatorSpecification','CalculationDataInput']
Role = Literal['SUBJECT_ID','DISPLAY_NAME','PARENT_ID','DIMENSION','RECORD_ID','TIME','OBJECT_ID','QUALIFIER','MEASURE','UNIT','PROVENANCE_ID']

class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)

class EntityRef(Strict):
    entityType: ENTITY_TYPES
    entityId: str = Field(min_length=1,max_length=128)
    def key(self): return self.entityType,self.entityId

class FieldRole(Strict):
    fieldName: str = Field(min_length=1,max_length=128)
    role: Role
    expectedType: Literal['NUMERIC','TEMPORAL','TEXT']
    @model_validator(mode='after')
    def check_role(self):
        if self.expectedType != {'MEASURE':'NUMERIC','TIME':'TEMPORAL'}.get(self.role,'TEXT'):
            raise ValueError('Field role/type mismatch')
        return self

class Resource(Strict):
    dataSourceId: str
    resourceRef: str
    sourceType: str
    database: str | None
    table: str | None
    subjectScope: Literal['BRANCH','MARKET']
    profileVersion: str
    fieldRoles: list[FieldRole] = Field(min_length=1,max_length=100)

class Scope(Strict):
    subjectScope: Literal['BRANCH','MARKET']
    recordGrain: str
    dataScope: Literal['SIMULATION_ONLY']
    timeScope: str

class Binding(Strict):
    resourceBindingId: str
    ontologyEntityRef: EntityRef
    resourceRef: str
    dataSourceId: str
    bindingPurpose: Literal['FACT_INPUT','CONTEXT_SUPPORT','SPECIFICATION_FACT_CANDIDATE']
    fieldMappings: list[str] = Field(min_length=1,max_length=100)
    applicableScope: Scope
    semanticConstraints: list[str] = Field(min_length=1,max_length=20)
    confirmationStatus: Literal['CANDIDATE_ONLY']
    evidenceRefs: list[str] = Field(min_length=1,max_length=10)
    version: str

class Registry(Strict):
    schemaVersion: Literal['3.2.0']
    resources: list[Resource] = Field(min_length=1,max_length=100)
    bindings: list[Binding] = Field(min_length=1,max_length=500)

class AnalysisRef(Strict):
    analysisId: str = Field(min_length=1,max_length=128)
    analysisRevision: int = Field(ge=1)
    proposalId: str = Field(min_length=1,max_length=128)

class ResourceRequest(Strict):
    entityRefs: list[EntityRef] = Field(default_factory=list,max_length=8)
    analysisRef: AnalysisRef | None = None
    @model_validator(mode='after')
    def exactly_one(self):
        if bool(self.entityRefs)==bool(self.analysisRef):
            raise ValueError('Provide entityRefs OR analysisRef')
        if len({x.key() for x in self.entityRefs})!=len(self.entityRefs):
            raise ValueError('Duplicate entityRefs')
        return self


def digest(obj):
    return hashlib.sha256(json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')).hexdigest()


def load_registry(ontology, path=REGISTRY_PATH, profile_path=None):
    """Build a validated runtime view exclusively from the mapped graph and profiles.

    The canonical file is used for structural/cross-reference validation, never a
    second independently maintained binding catalog. Graph edges carry exact provenance.
    """
    from jsonschema import Draft202012Validator
    catalog=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    Draft202012Validator(json.loads(CATALOG_SCHEMA.read_text(encoding='utf-8-sig'))).validate(catalog)
    profiles=load_profiles(profile_path) if profile_path is not None else load_profiles()
    sources={r['dataSourceId']:r for r in catalog['dataSources']}
    if len(sources)!=len(catalog['dataSources']) or sources!=ontology.entities['DataSource']:
        raise ValueError('Canonical data source / graph mismatch')
    resources={}
    for sid,r in sources.items():
        ref=r.get('semanticProfileRef')
        if ref not in profiles:raise ValueError('Unknown source semantic profile')
        p=profiles[ref]
        resource=Resource(dataSourceId=sid,resourceRef=ref,sourceType=r.get('connectionRef','UNSUPPORTED'),database=r.get('database'),table=r.get('table'),subjectScope=p['subjectScope'],profileVersion=p['version'],fieldRoles=[FieldRole.model_validate(f) for f in p['fieldRoles']])
        fields={f.fieldName:f for f in resource.fieldRoles}
        if len(fields)!=len(resource.fieldRoles) or set(fields)!=set(p['fieldAnnotations']):raise ValueError('Profile role/field mismatch')
        if resource.subjectScope=='MARKET' and ({'branch_code','parent_branch_code'} & set(fields)):
            raise ValueError('Market resource with branch identity')
        resources[sid]=resource
    expected={}
    def record(rel,eid,b):
        attrs={k:v for k,v in b.items() if k!='dataSourceId'}
        key=(rel,eid,b['dataSourceId'],json.dumps(attrs,ensure_ascii=False,sort_keys=True,separators=(',',':')))
        if key in expected:raise ValueError('Duplicate binding')
        expected[key]=b
    if set(catalog['bindings'])!=set(ontology.entities['CalculationDataInput']):raise ValueError('Input catalog coverage mismatch')
    for eid,v in catalog['bindings'].items():
        if v['dataInputName']!=ontology.entities['CalculationDataInput'][eid]['dataInputName']:raise ValueError('Input identity mismatch')
        if v['bindingStatus']!=('CANDIDATE_MAPPED' if v['sourceBindings'] else 'NOT_MAPPED'):raise ValueError('Input binding state mismatch')
        for b in v['sourceBindings']:record('BOUND_TO',eid,b)
    for rel,k in [('HAS_INDICATOR_RESOURCE_CONTEXT','indicatorResourceBindings'),('HAS_DOMAIN_RESOURCE_CONTEXT','domainResourceBindings'),('HAS_SPECIFICATION_RESOURCE_CANDIDATE','specificationResourceBindings')]:
        for eid,bindings in catalog[k].items():
            if rel=='HAS_SPECIFICATION_RESOURCE_CANDIDATE' and ontology.entities['IndicatorSpecification'][eid]['valueMethod'] not in ('DOCUMENTED_QUERY','QUERY_AGGREGATION'):raise ValueError('Only direct statistical specifications may use specification resource candidates')
            for b in bindings:record(rel,eid,b)
    actual={};bindings=[];seen=set();pairs=set()
    for (rel,eid),entries in ontology.forward.items():
        if rel not in RESOURCE_RELATIONS:continue
        typ,purpose=RESOURCE_RELATIONS[rel]
        for sid,attrs in entries:
            edge=(rel,eid,sid,json.dumps(attrs,ensure_ascii=False,sort_keys=True,separators=(',',':')))
            if edge in actual or edge not in expected:raise ValueError('Unregistered resource graph edge')
            actual[edge]=True; r=resources[sid]; p=profiles[r.resourceRef]
            b=Binding(resourceBindingId=attrs['resourceBindingId'],ontologyEntityRef=EntityRef(entityType=typ,entityId=eid),resourceRef=r.resourceRef,dataSourceId=sid,bindingPurpose=purpose,fieldMappings=attrs['fieldMappings'],applicableScope=Scope(subjectScope=r.subjectScope,recordGrain=p['recordGrain'],dataScope=attrs['dataScope'],timeScope=attrs['timeScope']),semanticConstraints=attrs['semanticConstraints'],confirmationStatus=attrs['confirmationStatus'],evidenceRefs=['data_semantic_profiles.json#'+r.resourceRef,typ+':'+eid],version=attrs['version'])
            pair=(rel,eid,sid)
            if b.resourceBindingId in seen or pair in pairs or not set(b.fieldMappings)<={f.fieldName for f in r.fieldRoles} or len(set(b.fieldMappings))!=len(b.fieldMappings):raise ValueError('Invalid binding identity/fields')
            if not all(x.strip() for x in b.semanticConstraints):raise ValueError('Empty binding constraint')
            seen.add(b.resourceBindingId);pairs.add(pair);bindings.append(b)
    if set(actual)!=set(expected):raise ValueError('Missing mapped resource relations')
    registry=Registry(schemaVersion='3.2.0',resources=list(resources.values()),bindings=bindings)
    return registry,profiles,resources,digest({'registry':registry.model_dump(),'profiles':profiles})


def expand(ontology, targets):
    """Follow only declared main-expression / unique operand links; never infer a statistical spec."""
    paths={}; gaps=[]; visited=set(); limit=500
    def add(key,path):
        if key not in paths: paths[key]=path
    def step(key,path,seen):
        if len(visited)>=limit:
            raise ValueError('Ontology expansion limit exceeded')
        if key in seen:
            gaps.append({'entityType':key[0],'entityId':key[1],'code':'CYCLE_BLOCKED'}); return
        add(key,path)
        if key in visited:return
        visited.add(key); seen=seen|{key}
        typ,i=key
        def follow(relation,next_type,child,attr):
            edge={'relationType':relation,'fromEntity':{'entityType':typ,'entityId':i},'toEntity':{'entityType':next_type,'entityId':child},'attributes':attr}
            step((next_type,child),path+[edge],seen)
        if typ=='BusinessDomain':
            # Domain scope expands primary memberships only; secondary affiliations are not automatic scope.
            for k,a in ontology.reverse.get(('BELONGS_TO',i),[]):
                if a.get('role')=='primary':
                    step(('IndicatorConcept',k),path+[{'relationType':'BELONGS_TO','fromEntity':{'entityType':'IndicatorConcept','entityId':k},'toEntity':{'entityType':typ,'entityId':i},'attributes':a,'direction':'REVERSE'}],seen)
        elif typ=='IndicatorConcept':
            # Enumerating existing specs is candidate exploration, not selection.
            for k,a in ontology.forward.get(('HAS_SPECIFICATION',i),[]):follow('HAS_SPECIFICATION','IndicatorSpecification',k,a)
        elif typ=='IndicatorSpecification':
            # Parent's context-only binding is useful, but do not follow back to siblings.
            for k,a in ontology.reverse.get(('HAS_SPECIFICATION',i),[]):
                add(('IndicatorConcept',k),path+[{'relationType':'HAS_SPECIFICATION','fromEntity':{'entityType':'IndicatorConcept','entityId':k},'toEntity':{'entityType':typ,'entityId':i},'attributes':a,'direction':'REVERSE_CONTEXT_ONLY'}])
            mains={k for k,a in ontology.forward.get(('USES_EXPRESSION',i),[]) if a.get('role')=='MAIN'}
            method=ontology.entities[typ][i]['valueMethod']
            if method=='EXPRESSION' and not mains:
                gaps.append({'entityType':typ,'entityId':i,'code':'MISSING_REQUIRED_MAIN_EXPRESSION','valueMethod':method})
            elif method=='EXPRESSION' and len(mains)>1:
                gaps.append({'entityType':typ,'entityId':i,'code':'MULTIPLE_MAIN_EXPRESSION_CANDIDATES','valueMethod':method,'expressionIds':sorted(mains)})
            elif method in ('DOCUMENTED_QUERY','QUERY_AGGREGATION'):
                if mains:raise ValueError('Direct statistical method has a main formula')
                if not ontology.forward.get(('HAS_SPECIFICATION_RESOURCE_CANDIDATE',i)):
                    docs=[k for k,_ in ontology.forward.get(('HAS_SOURCE_BINDING',i),[])]
                    gaps.append({'entityType':typ,'entityId':i,'code':'DIRECT_STATISTICAL_RESOURCE_NOT_MAPPED','valueMethod':method,'documentaryBindingIds':docs,'documentaryBindingStatus':'DOCUMENTED_NOT_CONNECTED' if docs else 'NOT_DOCUMENTED'})
            else:
                if method!='EXPRESSION':raise ValueError('Unknown specification method')
            for k,a in ontology.forward.get(('USES_EXPRESSION',i),[]):
                if k in mains:follow('USES_EXPRESSION','CalculationExpression',k,a)
            for k,a in ontology.forward.get(('HAS_OPERAND_BINDING',i),[]):
                b=ontology.entities['OperandSpecificationBinding'][k]
                if b['expressionId'] in mains:
                    if b['matchStatus']=='UNIQUE_DIMENSION_MATCH':follow('HAS_OPERAND_BINDING','OperandSpecificationBinding',k,a)
                    else:gaps.append({'entityType':'OperandSpecificationBinding','entityId':k,'code':'UNRESOLVED_OPERAND_SPECIFICATION'})
        elif typ=='CalculationExpression':
            for ur in ontology.entities[typ][i].get('unresolvedRefs',[]):
                gaps.append({'entityType':typ,'entityId':i,'code':'UNRESOLVED_EXPRESSION_REFERENCE','nodeId':ur['nodeId'],'unresolvedReferenceId':ur['unresolvedReferenceId']})
            for k,a in ontology.forward.get(('USES_INPUT',i),[]):follow('USES_INPUT','CalculationDataInput',k,a)
        elif typ=='OperandSpecificationBinding':
            for k,a in ontology.forward.get(('TARGETS_SPECIFICATION',i),[]):follow('TARGETS_SPECIFICATION','IndicatorSpecification',k,a)
    for target in targets:step(target.key(),[],set())
    return paths,gaps


class ResourceBindingService:
    def __init__(self, ontology, schema_loader=discover_live, source_status=configuration_status, record_loader=None, registry_path=REGISTRY_PATH, profile_path=None):
        self.ontology=ontology; self.schema_loader=schema_loader; self.source_status=source_status
        self.record_loader=record_loader; self.registry_path=registry_path; self.profile_path=profile_path

    def locate(self, request):
        base={'protocolVersion':VERSION,'executionAuthorized':False,'businessRowsAccessed':False,'dataScope':'SIMULATION_ONLY','evidencePersisted':False,'confirmationStatus':'CANDIDATE_ONLY','caliberCheck':'NOT_CHECKED','grainCheck':'NOT_CHECKED','rawBusinessFactExecutionSupported':False}
        try:
            req=ResourceRequest.model_validate(request.model_dump() if isinstance(request,ResourceRequest) else request)
        except (ValueError,TypeError):return {**base,'status':'INVALID_REQUEST'}
        targets=req.entityRefs; origin={'kind':'EXPLICIT_ONTOLOGY_REFERENCES','analysisEvidenceVerified':False}
        if req.analysisRef:
            ref=req.analysisRef
            try:
                rec=self.record_loader(ref.analysisId,ref.analysisRevision) if self.record_loader else None
                if rec is None or rec.analysisId!=ref.analysisId or rec.revision!=ref.analysisRevision:raise ValueError()
                proposal=next(p for p in rec.proposals if p.proposal.proposalId==ref.proposalId)
                if proposal.evidenceStatus not in ('SUPPORTED','NEEDS_CLARIFICATION'):raise ValueError()
                verified={n.key() for e in proposal.verifiedEvidence for n in e.nodeRefs}
                actual=[t for t in proposal.proposal.targets if t.key() in verified and t.entityType in ('BusinessDomain','IndicatorConcept','IndicatorSpecification','CalculationDataInput')]
                if not actual:raise ValueError()
                targets=[EntityRef(entityType=t.entityType,entityId=t.entityId) for t in actual]
                if len(targets)>8:raise ValueError()
                origin={'kind':'SAVED_G3_PROPOSAL_VERIFIED_TARGETS','analysisEvidenceVerified':True,**ref.model_dump(),'proposalEvidenceStatus':proposal.evidenceStatus,'graphIds':sorted({e.analysisSubgraphId for e in proposal.verifiedEvidence}),'omittedTargetCount':len(proposal.proposal.targets)-len(targets)}
            except Exception:return {**base,'status':'ANALYSIS_TARGET_EVIDENCE_UNAVAILABLE','message':'指定历史版本无可核验目标，不能用自由文本或伪造证据替代。'}
        if any(t.entityId not in self.ontology.entities.get(t.entityType,{}) for t in targets):
            return {**base,'status':'UNKNOWN_ONTOLOGY_ENTITY'}
        try:
            registry,profiles,resources,registry_hash=load_registry(self.ontology,self.registry_path,self.profile_path)
            paths,gaps=expand(self.ontology,targets)
        except Exception:return {**base,'status':'REGISTRY_OR_ONTOLOGY_INVALID'}
        selected=[b for b in registry.bindings if b.ontologyEntityRef.key() in paths]
        bound={b.ontologyEntityRef.key() for b in selected}
        gaps += [{'entityType':k[0],'entityId':k[1],'code':'NO_REGISTERED_RESOURCE_BINDING'} for k in paths if k[0]=='CalculationDataInput' and k not in bound]
        for t in targets:
            if t.entityType=='BusinessDomain':
                domain_paths,_=expand(self.ontology,[t])
                if not any(b.ontologyEntityRef.key() in domain_paths for b in registry.bindings):gaps.append({'entityType':t.entityType,'entityId':t.entityId,'code':'NO_REGISTERED_RESOURCE_BINDING'})
        specificationCoverage=[]
        for typ,sid in paths:
            if typ!='IndicatorSpecification':continue
            method=self.ontology.entities[typ][sid]['valueMethod']
            direct=method in ('DOCUMENTED_QUERY','QUERY_AGGREGATION')
            docs=[k for k,_ in self.ontology.forward.get(('HAS_SOURCE_BINDING',sid),[])]
            specificationCoverage.append({'specificationId':sid,'valueMethod':method,'mainExpressionRequired':not direct,'mainExpressionIds':[k for k,a in self.ontology.forward.get(('USES_EXPRESSION',sid),[]) if a.get('role')=='MAIN'],'documentaryBindingIds':docs,'documentarySqlRegisteredCount':sum(bool(self.ontology.entities['SpecificationSourceBinding'][k].get('technicalQuery')) for k in docs),'documentaryBindingStatus':'DOCUMENTED_NOT_CONNECTED' if docs else 'NOT_DOCUMENTED','directResourceStatus':('CANDIDATE_MAPPED' if (typ,sid) in bound else 'NOT_MAPPED') if direct else 'NOT_APPLICABLE'})
        result={**base,'specificationCoverage':specificationCoverage,'origin':origin,'targets':[t.model_dump() for t in targets],'registryVersionRef':registry_hash,'bindingCount':len(selected),'gaps':gaps,'metadataVerified':False,'schemaVersionRef':None,'candidateBindings':[],'note':'只定位登记的候选资源；不等于选择统计规格、确认口径、验证事实或授权执行。历史G3目标经核验；资源关系路径按照当前本体展开。'}
        if not selected:return {**result,'status':'NO_REGISTERED_BINDINGS'}
        snapshot=None; metadata_error=None
        # Never route a registered MySQL resource to a different configured source.
        try:
            configured=self.source_status()
            if configured.get('sourceType')!='MYSQL_LOCAL':metadata_error='SOURCE_SCOPE_MISMATCH'
            else:
                candidate=self.schema_loader()
                if candidate.get('schemaVersionRef')!=schema_digest(candidate):metadata_error='INVALID_SCHEMA_SNAPSHOT'
                elif candidate.get('sourceType')!='MYSQL_LOCAL' or not any(resources[b.dataSourceId].sourceType=='MYSQL_LOCAL' and resources[b.dataSourceId].database==candidate.get('database') for b in selected):metadata_error='SOURCE_SCOPE_MISMATCH'
                else:snapshot=candidate
        except (SourceDiagnosticError,LegacySourceDiagnosticError) as exc:
            d=exc.diagnostics; metadata_error='SCHEMA_DISCOVERY_FAILED'
            result['connectionDiagnostics']={k:d[k] for k in ('failedStage','errorKind','driverErrorCode','configurationChecks') if k in d}
        except Exception:metadata_error='SCHEMA_DISCOVERY_FAILED'
        tables={t['tableName']:t for t in snapshot['tables']} if snapshot else {}
        live=bool(snapshot and snapshot.get('origin')=='LIVE_METADATA')
        result.update(metadataVerified=live,schemaVersionRef=snapshot['schemaVersionRef'] if snapshot else None,schemaOrigin=snapshot.get('origin') if snapshot else None,metadataError=metadata_error)
        for b in selected:
            r=resources[b.dataSourceId]; p=profiles[b.resourceRef]
            scope_ok=bool(snapshot and r.sourceType==snapshot.get('sourceType') and r.database==snapshot.get('database') and r.table)
            table=tables.get(r.table) if scope_ok else None
            fields={c['name']:c for c in table['fields']} if table else {}
            checks=[]
            for f in r.fieldRoles:
                if f.fieldName not in b.fieldMappings:continue
                col=fields.get(f.fieldName)
                status=('NOT_CHECKED' if not scope_ok else 'MISSING' if col is None else 'PASS' if col['dataType'].lower() in TYPE_GROUPS[f.expectedType] else 'TYPE_MISMATCH')
                checks.append({**f.model_dump(),'businessTerms':p['fieldAnnotations'][f.fieldName],'metadataCheck':status,'observedDataType':col['dataType'] if col else None})
            check='NOT_CHECKED' if snapshot is None else 'SOURCE_SCOPE_MISMATCH' if not scope_ok else 'TABLE_MISSING' if table is None else 'FIELDS_MATCH' if all(c['metadataCheck']=='PASS' for c in checks) else 'FIELD_GAPS'
            rel=next(k for k,(t,purpose) in RESOURCE_RELATIONS.items() if t==b.ontologyEntityRef.entityType and purpose==b.bindingPurpose)
            edge_attrs=next(a for k,a in self.ontology.forward[(rel,b.ontologyEntityRef.entityId)] if k==b.dataSourceId and a['resourceBindingId']==b.resourceBindingId)
            signature=(rel,b.ontologyEntityRef.entityId,b.dataSourceId,json.dumps(edge_attrs,ensure_ascii=False,sort_keys=True,separators=(',',':')))
            terminal={'relationType':rel,'fromEntity':b.ontologyEntityRef.model_dump(),'toEntity':{'entityType':'DataSource','entityId':b.dataSourceId},'attributes':edge_attrs,'mappingEvidence':self.ontology.relation_sources[signature]}
            result['candidateBindings'].append({**b.model_dump(),'sourceType':r.sourceType,'database':r.database,'businessName':p['businessName'],'profileConstraints':p['dataConstraints'],'currentOntologyPath':paths[b.ontologyEntityRef.key()]+[terminal],'fieldChecks':checks,'metadataCheck':check,'liveSchemaVerified':live and check=='FIELDS_MATCH','executionReady':False})
        result['status']='REGISTERED_CANDIDATES_LOCATED' if live and all(x['metadataCheck']=='FIELDS_MATCH' for x in result['candidateBindings']) else 'REGISTERED_CANDIDATES_METADATA_UNVERIFIED_OR_INCOMPLETE'
        return result

def resource_business_view(result):
    """Project the already-verified result without additional data access.

    Keep candidate/authorization, scope, diagnostics and gap counts. Large
    specification/gap lists are summarized explicitly; TECHNICAL retains all.
    """
    out={k:v for k,v in result.items()
         if k not in ('specificationCoverage','gaps','candidateBindings')}
    out['view']='BUSINESS'
    if 'candidateBindings' not in result:
        return out
    coverage=result['specificationCoverage']
    gaps=result['gaps']
    bindings=result['candidateBindings']
    out['specificationCoverageCount']=len(coverage)
    out['valueMethodCounts']=dict(Counter(x['valueMethod'] for x in coverage))
    out['documentarySqlRegisteredCount']=sum(x['documentarySqlRegisteredCount'] for x in coverage)
    out['documentarySqlTextReturned']=False
    # Small questions expose every specification/gap; broad audits expose
    # complete counts and a clearly bounded sample, without hidden truncation.
    coverage_sample=coverage if len(coverage)<=8 else []
    gap_counts=Counter(x['code'] for x in gaps)
    if len(gaps)<=12:
        gap_sample=gaps
    else:
        seen=Counter()
        gap_sample=[]
        for gap in gaps:
            if seen[gap['code']]<2:
                gap_sample.append(gap)
                seen[gap['code']]+=1
    out.update(specificationCoverage=coverage_sample,
               specificationCoverageOmittedCount=len(coverage)-len(coverage_sample),
               gapCount=len(gaps),gapCounts=dict(gap_counts),
               gaps=gap_sample,gapDetailsOmittedCount=len(gaps)-len(gap_sample),
               candidateBindings=[])
    for b in bindings:
        checks=b['fieldChecks']
        terminal=b['currentOntologyPath'][-1]
        # One relation path, no duplicate attributes or file-level JSON pointers.
        path=[]
        for edge in b['currentOntologyPath']:
            link={'from':edge['fromEntity']['entityId'],'relation':edge['relationType'],
                  'to':edge['toEntity']['entityId']}
            if edge.get('direction'):link['direction']=edge['direction']
            for k in ('nodeId','role'):
                if k in edge.get('attributes',{}):link[k]=edge['attributes'][k]
            path.append(link)
        item={k:b[k] for k in ('resourceBindingId','ontologyEntityRef','resourceRef',
              'dataSourceId','bindingPurpose','businessName','sourceType','database',
              'applicableScope','confirmationStatus','metadataCheck','liveSchemaVerified',
              'executionReady')}
        item.update(ontologyPath=path,
                    mappingIds=[m['mappingId'] for m in terminal['mappingEvidence']],
                    semanticConstraints=list(dict.fromkeys(b['semanticConstraints']+b['profileConstraints'])),
                    fieldCheckCounts=dict(Counter(x['metadataCheck'] for x in checks)),
                    failedFieldChecks=[{k:x[k] for k in ('fieldName','metadataCheck','expectedType','observedDataType')}
                                       for x in checks if x['metadataCheck']!='PASS'])
        if len(bindings)<=3:
            item['fields']=[{'name':x['fieldName'],'businessName':x['businessTerms'][0],
                             'role':x['role']} for x in checks]
        else:
            item['measureFields']=[x['fieldName'] for x in checks if x['role']=='MEASURE']
            item['fieldDetailsOmittedCount']=len(checks)
        out['candidateBindings'].append(item)
    # The complete result remains available by explicitly selecting TECHNICAL.
    return out

# R7: a scoped review is not a global BOUND_TO confirmation, a source query,
# or a G5 authorization. Review records share the canonical catalog.
def review_catalog(path):
    from jsonschema import Draft202012Validator
    catalog=json.loads(Path(path).read_text(encoding='utf-8-sig'))
    Draft202012Validator(json.loads(CATALOG_SCHEMA.read_text(encoding='utf-8-sig'))).validate(catalog)
    records=catalog['resourceReviewRecords']
    if len({r['reviewId'] for r in records})!=len(records):raise ValueError('Duplicate review identity')
    return catalog


def build_resource_review(locator, specification_id, organization_level=None):
    """Read-only review packet tied to an exact current specification and scope."""
    o=locator.ontology
    base={'protocolVersion':'R7-1.0','specificationId':specification_id,
          'organizationLevel':organization_level,'dataScope':'SIMULATION_ONLY',
          'executionAuthorized':False,'businessRowsAccessed':False,
          'candidateBindingConfirmedGlobally':False,'reviewRecordPersisted':False}
    if specification_id not in o.entities['IndicatorSpecification'] or organization_level not in (None,'BRANCH','BUSINESS_DEPARTMENT'):
        return {**base,'status':'INVALID_REVIEW_TARGET','reviewReady':False}
    try:catalog=review_catalog(locator.registry_path)
    except Exception:return {**base,'status':'REVIEW_CATALOG_INVALID','reviewReady':False}
    r=locator.locate({'entityRefs':[{'entityType':'IndicatorSpecification','entityId':specification_id}]})
    if 'candidateBindings' not in r:return {**base,'status':r['status'],'reviewReady':False}
    spec=o.entities['IndicatorSpecification'][specification_id]
    checks=[];blockers=[]
    def add_check(cid,kind,question,**refs):
        if any(c['checkId']==cid for c in checks):raise ValueError('Duplicate check')
        checks.append({'checkId':cid,'kind':kind,'question':question,**refs})
    def block(code,**refs):blockers.append({'code':code,**refs})
    if organization_level is None:block('ORGANIZATION_LEVEL_NOT_SELECTED')
    elif organization_level not in spec['organizationScope']['levels']:block('ORGANIZATION_LEVEL_OUTSIDE_SPECIFICATION')
    # Existing resources only describe branch or market scope, not department.
    elif organization_level=='BUSINESS_DEPARTMENT':block('DEPARTMENT_GRAIN_NOT_VERIFIED')
    for g in r['gaps']:block('ONTOLOGY_OR_RESOURCE_GAP',gap=g)
    facts=[b for b in r['candidateBindings'] if b['bindingPurpose'] in ('FACT_INPUT','SPECIFICATION_FACT_CANDIDATE')]
    if not facts:block('NO_FACT_RESOURCE_CANDIDATE')
    if not r.get('metadataVerified'):block('LIVE_SCHEMA_NOT_VERIFIED',metadataError=r.get('metadataError'))
    choices=Counter((b['ontologyEntityRef']['entityType'],b['ontologyEntityRef']['entityId']) for b in facts)
    for (typ,eid),count in choices.items():
        if count>1:block('MULTIPLE_RESOURCE_CANDIDATES',entityType=typ,entityId=eid,count=count)
    rule_refs={};formula_refs={}
    for cov in r['specificationCoverage']:
        sid=cov['specificationId'];child=o.entities['IndicatorSpecification'][sid]
        for target in (sid,child['indicatorId']):
            for rid,_ in o.reverse.get(('APPLIES_TO',target),[]):
                rule_refs[rid]=o.entities['BusinessRule'][rid]
        for eid in cov['mainExpressionIds']:
            formula_refs[eid]=o.entities['CalculationExpression'][eid]
    for rid,rule in sorted(rule_refs.items()):
        add_check('RULE:'+rid,'BUSINESS_RULE',rule['ruleContent'],ruleId=rid,ruleStatus=rule['ruleStatus'])
        if rule['ruleStatus']!='CONFIRMED':block('BUSINESS_RULE_NOT_CONFIRMED',ruleId=rid,ruleStatus=rule['ruleStatus'])
    for eid,expression in sorted(formula_refs.items()):
        add_check('FORMULA:'+eid,'FORMULA_CALIBER','确认主公式的正式适用口径、操作数含义及处理方式。',expressionId=eid,expression=expression['sourceExpression'])
    selected_ids={b['resourceBindingId'] for b in r['candidateBindings']}
    for b in r['candidateBindings']:
        bid=b['resourceBindingId']
        if not b['liveSchemaVerified']:block('BINDING_SCHEMA_NOT_VERIFIED',bindingId=bid,metadataCheck=b['metadataCheck'])
        add_check('BINDING:'+bid,'RESOURCE_CALIBER_AND_GRAIN',
                  '核验字段的实际业务含义、粒度、主体、期间、单位、筛选/聚合及适用范围；提供真实证据，不以字段名匹配代替。',
                  bindingId=bid,bindingPurpose=b['bindingPurpose'],resourceRef=b['resourceRef'],
                  applicableScope=b['applicableScope'],
                  constraints=list(dict.fromkeys(b['semanticConstraints']+b['profileConstraints'])))
    add_check('SCOPE','STATISTICAL_SCOPE','确认所选机构层级、统计期间、数据范围和必要的归集/去重方式。')
    for cov in r['specificationCoverage']:
        if cov['documentaryBindingIds']:
            add_check('DOCUMENTARY:'+cov['specificationId'],'DOCUMENTARY_EQUIVALENCE',
                      '核验候选原始事实的汇总口径与既有文档取数定义是否等价。',documentaryBindingIds=cov['documentaryBindingIds'])
    try:
        # Supplemental questions are configured by exact specification, including
        # dependency specifications; references must resolve to actual scoped facts.
        for cov in r['specificationCoverage']:
            sid=cov['specificationId']
            for q in catalog['resourceReviewRequirements'].get(sid,[]):
                if not set(q['bindingIds'])<=selected_ids or not set(q['ruleIds'])<=set(rule_refs):
                    raise ValueError('Review requirement contains an ungrounded reference')
                cid='EXTRA:'+sid+':'+q['checkId']
                add_check(cid,'CROSS_RESOURCE_REQUIREMENT',q['question'],bindingIds=q['bindingIds'],ruleIds=q['ruleIds'])
                if q['knownLimitation']:block('KNOWN_RESOURCE_LIMITATION',checkId=cid,question=q['question'])
    except ValueError:return {**base,'status':'REVIEW_REQUIREMENT_REFERENCE_INVALID','reviewReady':False}
    # Include dependency specification methods, full business rules/formulas,
    # and canonical registry/profile/schema hashes. No review record in digest.
    snapshot=digest({'scope':base,'specifications':[o.entities['IndicatorSpecification'][x['specificationId']] for x in r['specificationCoverage']],
                     'coverage':r['specificationCoverage'],'rules':rule_refs,'formulas':formula_refs,
                     'registryVersionRef':r['registryVersionRef'],'schemaVersionRef':r['schemaVersionRef'],
                     'checks':checks,'blockers':blockers})
    records=[x for x in catalog['resourceReviewRecords'] if x['specificationId']==specification_id and x['organizationLevel']==organization_level]
    latest=records[-1] if records else None
    review_state='NOT_REVIEWED'
    if latest:
        if latest['snapshotRef']!=snapshot:review_state='STALE_REVIEW'
        elif latest['decision']=='APPROVED_MAPPING':
            ids=[x['checkId'] for x in latest['checkEvidence']]
            review_state='MAPPING_REVIEW_APPROVED' if not blockers and len(ids)==len(set(ids)) and set(ids)=={x['checkId'] for x in checks} else 'INVALID_APPROVAL'
        else:review_state=latest['decision']
    return {**base,'status':'REVIEW_BLOCKED' if blockers else 'READY_FOR_HUMAN_REVIEW',
            'reviewReady':not blockers,'reviewState':review_state,'reviewSnapshotRef':snapshot,
            'periodType':spec['periodType'],'valueMethod':spec['valueMethod'],
            'registryVersionRef':r['registryVersionRef'],'schemaVersionRef':r['schemaVersionRef'],
            'metadataVerified':r['metadataVerified'],'bindingCount':r['bindingCount'],
            'blockerCount':len(blockers),'blockers':blockers,'reviewChecks':checks,
            'latestReview':latest,'note':'审核结论限当前规格、机构层级和知识/Schema快照；不会修改规则、候选关系或授予执行权限。业务证据由审核人提供，非本工具读取业务行。'}


def append_resource_review(locator, packet, *, decision, reviewer, reason, check_evidence):
    """Local explicit review command only. Recheck the current snapshot before append."""
    import datetime, os, tempfile, uuid
    from jsonschema import Draft202012Validator
    if decision not in ('APPROVED_MAPPING','DEFERRED','REJECTED') or not isinstance(reviewer,str) or not reviewer.strip() or not isinstance(reason,str) or not reason.strip():
        raise ValueError('Explicit reviewer, decision and reason required')
    sid=packet['specificationId'];level=packet['organizationLevel']
    if level not in ('BRANCH','BUSINESS_DEPARTMENT'):raise ValueError('Explicit organization level required')
    path=Path(locator.registry_path)
    before=path.read_bytes()
    current=build_resource_review(locator,sid,level)
    if not current.get('reviewSnapshotRef') or current['reviewSnapshotRef']!=packet.get('reviewSnapshotRef'):
        raise ValueError('Review snapshot changed; repeat review')
    if decision=='APPROVED_MAPPING':
        if not current['reviewReady']:raise ValueError('Unresolved machine blockers; approval prohibited')
        ids=[x['checkId'] for x in check_evidence]
        if len(ids)!=len(set(ids)) or set(ids)!={x['checkId'] for x in current['reviewChecks']}:
            raise ValueError('Evidence required for every review check')
    elif check_evidence:raise ValueError('Deferred/rejected review uses reason, not invented check evidence')
    if any(not x.get('evidenceRef','').strip() or not x.get('conclusion','').strip() for x in check_evidence):raise ValueError('Nonempty explicit evidence and conclusion required')
    catalog=json.loads(before.decode('utf-8-sig'))
    record={'reviewId':'RR-'+uuid.uuid4().hex,'specificationId':sid,'organizationLevel':level,
            'snapshotRef':current['reviewSnapshotRef'],'decision':decision,'reviewer':reviewer.strip(),
            'reason':reason.strip(),'recordedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'checkEvidence':check_evidence}
    catalog['resourceReviewRecords'].append(record)
    Draft202012Validator(json.loads(CATALOG_SCHEMA.read_text(encoding='utf-8-sig'))).validate(catalog)
    # Local single-writer command: preserve canonical file, refuse stale content,
    # create a recoverable backup and atomically replace from the same directory.
    if path.read_bytes()!=before:raise ValueError('Registry changed during review')
    backup=Path(tempfile.gettempdir())/('ontology-r7-review-backup-'+uuid.uuid4().hex+'.json')
    with backup.open('xb') as f:f.write(before)
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,delete=False) as f:
            temp=Path(f.name);json.dump(catalog,f,ensure_ascii=False,indent=2);f.write('\n')
        if path.read_bytes()!=before:raise ValueError('Registry changed during review')
        os.replace(temp,path)
    finally:
        if temp is not None and temp.exists():temp.unlink()
    return {'reviewId':record['reviewId'],'decision':decision,'backupFile':str(backup),
            'executionAuthorized':False,'candidateBindingConfirmedGlobally':False}


if __name__=='__main__':
    import argparse
    from ontology_mcp import Ontology
    parser=argparse.ArgumentParser(description='R7 local scoped resource review; read-only unless --record explicitly requested.')
    parser.add_argument('--specification-id',required=True)
    parser.add_argument('--organization-level',required=True,choices=['BRANCH','BUSINESS_DEPARTMENT'])
    parser.add_argument('--record',action='store_true')
    args=parser.parse_args()
    locator=ResourceBindingService(Ontology())
    packet=build_resource_review(locator,args.specification_id,args.organization_level)
    print(json.dumps(packet,ensure_ascii=False,indent=2))
    if args.record:
        if not packet.get('reviewSnapshotRef'):raise SystemExit('No valid review packet')
        decision=input('Decision (APPROVED_MAPPING/DEFERRED/REJECTED): ').strip()
        if decision=='APPROVED_MAPPING' and not packet['reviewReady']:raise SystemExit('Unresolved blockers; approval prohibited.')
        reviewer=input('Actual reviewer name: ').strip()
        reason=input('Actual review conclusion/reason: ').strip()
        evidence=[]
        if decision=='APPROVED_MAPPING':
            for check in packet['reviewChecks']:
                print(check['checkId'],check['question'])
                evidence.append({'checkId':check['checkId'],'evidenceRef':input('Evidence reference: ').strip(),'conclusion':input('Confirmed conclusion: ').strip()})
        if input('Type RECORD to persist the review: ').strip()!='RECORD':raise SystemExit('Cancelled; no review saved.')
        print(json.dumps(append_resource_review(ResourceBindingService(Ontology()),packet,decision=decision,reviewer=reviewer,reason=reason,check_evidence=evidence),ensure_ascii=False,indent=2))
