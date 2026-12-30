"""I4.1: plan-scoped, ontology-derived aggregate recipes; no permanent mappings."""
from __future__ import annotations
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import uuid4
import re
from pydantic import Field, model_validator
from .models import Contract, Identifier, ReasonText
from spec_calculation import EvaluationError
from mysql_query import MySQLDataReader, ALLOWED_TABLES, DATA_SCOPE, COLUMNS_SQL


class FactFilter(Contract):
    field: Identifier
    values: list[str] = Field(min_length=1,max_length=20)


class FactRecipe(Contract):
    taskId: Identifier
    factId: Identifier
    resourceEvidenceId: Identifier
    table: Identifier
    aggregation: Literal['COUNT_DISTINCT','SUM']
    measureField: Identifier
    organizationField: Identifier
    marketValues: list[str] | None = Field(default=None,min_length=1,max_length=20)
    dateField: Identifier
    dateMode: Literal['OPENING_SNAPSHOT','CLOSING_SNAPSHOT','YEAR_RANGE']
    filters: list[FactFilter] = Field(default_factory=list,max_length=12)
    unitCode: Identifier
    semanticBasis: ReasonText

    @model_validator(mode='after')
    def shape(self):
        names=[self.measureField,self.organizationField,self.dateField]+[x.field for x in self.filters]
        if self.table not in ALLOWED_TABLES or not all(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}',x) for x in names):
            raise ValueError('Table/field outside supported identifier scope')
        if self.measureField in (self.organizationField,self.dateField) or self.organizationField==self.dateField:
            raise ValueError('Measure, organization and date fields must be distinct')
        if len({x.field for x in self.filters})!=len(self.filters) or any(x.field in (self.organizationField,self.dateField) for x in self.filters):
            raise ValueError('Do not override context predicates')
        if any(len(s)>128 for f in self.filters for s in f.values):raise ValueError('Filter value too long')
        if self.marketValues is not None and (len(set(self.marketValues))!=len(self.marketValues) or any(not v.strip() or len(v)>128 for v in self.marketValues)):
            raise ValueError('Invalid explicit market scope')
        if self.aggregation=='COUNT_DISTINCT' and self.unitCode!='COUNT':raise ValueError('Count unit must be COUNT')
        return self


def required_keys(graph):
    out={}
    for r in graph['factRequirements']:
        if r['kind']=='DATA_INPUT_FACT':
            key=('data_input',(r['ownerSpecificationId'],r['expressionId'],r['nodeId'],r['dataInputId']))
            fid=r['dataInputId']
        else:
            key=('specification',(r['specificationId'],));fid=r['specificationId']
        out[key]=fid
    return out


def recipe_sql(recipe,ctx):
    ctx.validate()
    if ctx.organization_level!='BRANCH' or len(ctx.period_key)!=4:raise EvaluationError('I4.2 supports annual branch analysis only')
    year=int(ctx.period_key)
    if year<2 or year>9998:raise EvaluationError('Invalid annual range')
    if recipe.dateMode=='OPENING_SNAPSHOT': dates=(date(year-1,12,31),); period=f'`{recipe.dateField}` = %s'
    elif recipe.dateMode=='CLOSING_SNAPSHOT': dates=(date(year,12,31),); period=f'`{recipe.dateField}` = %s'
    else: dates=(date(year,1,1),date(year+1,1,1)); period=f'`{recipe.dateField}` >= %s AND `{recipe.dateField}` < %s'
    field=f'`{recipe.measureField}`'; agg=f'COUNT(DISTINCT {field})' if recipe.aggregation=='COUNT_DISTINCT' else f'SUM({field})'
    # A market leaf belongs to a market, never the evaluated branch.
    if recipe.marketValues is not None:
        subject=f'`{recipe.organizationField}` IN ('+','.join(['%s']*len(recipe.marketValues))+')';params=[*recipe.marketValues,*dates]
    else:
        subject=f'`{recipe.organizationField}` = %s';params=[ctx.organization_id,*dates]
    coverage=f', COUNT(DISTINCT `{recipe.organizationField}`)' if recipe.marketValues is not None else ''
    sql=f'SELECT {agg}, COUNT(*), COUNT({field}){coverage} FROM `{recipe.table}` WHERE {subject} AND {period}'
    for f in recipe.filters:
        sql+=f' AND `{f.field}` IN ('+','.join(['%s']*len(f.values))+')';params.extend(f.values)
    return sql,tuple(params)


def check_recipes(target, graph, recipes, attachments, checks, reader):
    """No business rows. Explicit hypotheses must cover every G2 leaf, no fallback."""
    expected=required_keys(graph); chosen={r.factId:r for r in recipes}; problems=[]
    def issue(code,**kw):problems.append({'code':code,**kw})
    if not expected or set(chosen)!=set(expected.values()) or len(chosen)!=len(recipes):
        issue('RECIPE_FACT_COVERAGE_MISMATCH',missing=sorted(set(expected.values())-set(chosen)),extra=sorted(set(chosen)-set(expected.values())))
    ctx=target.context; archived=dict(attachments); current={x['resourceEvidenceId']:x for x in checks}; schemas={}; approved={}
    for r in recipes:
        evidence=archived.get(r.resourceEvidenceId,{}).get('result',{}); check=current.get(r.resourceEvidenceId,{})
        if check.get('status')!='CURRENT_CANDIDATE_EVIDENCE' or check.get('schemaConnectionVerified') is not True or evidence.get('sourceType')!='MYSQL_LOCAL':
            issue('RECIPE_REQUIRES_CURRENT_MYSQL_EVIDENCE',factId=r.factId);continue
        if ctx.datasetId!=evidence.get('database') or ctx.organizationLevel!='BRANCH' or not re.fullmatch(r'\d{4}',ctx.periodKey or ''):
            issue('RECIPE_CONTEXT_UNSUPPORTED',factId=r.factId);continue
        facts=[f for f in evidence['factRequirements'] if f['rootSpecificationId']==target.specificationId and f['factId']==r.factId]
        scope='MARKET' if r.marketValues is not None else 'BRANCH'
        candidates=[c for f in facts for c in f['candidates'] if c['resourceRef']==r.table and c.get('candidateSubjectScope')==scope and c.get('subjectScopeComparison')!='CONFLICT_WITH_REGISTERED_CANDIDATE_SCOPE']
        if not candidates:issue('RECIPE_TABLE_NOT_IN_COMPATIBLE_DISCOVERY',factId=r.factId);continue
        if r.table not in schemas:schemas[r.table]=reader.describe_table(r.table)
        schema=schemas[r.table]; cols={x['name']:x['columnType'].lower() for x in schema.get('columns',[])}
        required={r.measureField,r.organizationField,r.dateField,*[f.field for f in r.filters]}
        if schema.get('status')!='OK' or schema.get('database')!=ctx.datasetId or not required<=cols.keys():
            issue('RECIPE_SCHEMA_MISMATCH',factId=r.factId);continue
        if (cols[r.dateField]!='date' if r.dateMode!='YEAR_RANGE' else not cols[r.dateField].startswith('date')) or (r.aggregation=='SUM' and not re.match(r'^(decimal|numeric|tinyint|smallint|mediumint|int|bigint)',cols[r.measureField])):
            issue('RECIPE_FIELD_TYPE_MISMATCH',factId=r.factId);continue
        profiles=MySQLDataReader()._profiles_by_table();roles={f['fieldName']:f['role'] for f in profiles.get(r.table,{}).get('fieldRoles',[])}
        if roles.get(r.organizationField)!='SUBJECT_ID' or roles.get(r.dateField)!='TIME' or roles.get(r.measureField) not in ({'OBJECT_ID','RECORD_ID'} if r.aggregation=='COUNT_DISTINCT' else {'MEASURE'}):
            issue('RECIPE_FIELD_ROLE_MISMATCH',factId=r.factId);continue
        if r.aggregation=='SUM' and any(not any(f.field==k and len(f.values)==1 for f in r.filters) for k,v in roles.items() if v=='UNIT'):
            issue('RECIPE_REQUIRES_SINGLE_UNIT_FILTER',factId=r.factId);continue
        approved[r.factId]={'recipe':r.model_dump(exclude_none=True),'schemaVersionRef':evidence['schemaVersionRef'],'database':ctx.datasetId,'columnTypes':{k:cols[k] for k in sorted(required)}}
    # On a branch/market ratio the two leaf amounts must have comparable unit,
    # time window and market coverage. The recipe is still a working hypothesis,
    # not proof that the original business classification or counting basis agrees.
    for step in (graph.get('plannerOutput') or {}).get('steps',[]):
        tree=step.get('tree') or {}; operands=tree.get('operands',[])
        if tree.get('operator')!='DIVIDE' or len(operands)!=2 or not all('input_ref' in x for x in operands):continue
        pair=[chosen.get(x['input_ref']) for x in operands]
        if not all(pair) or not any(r.marketValues is not None for r in pair):continue
        branch,market=pair
        if branch.marketValues is not None or market.marketValues is None:
            issue('BRANCH_MARKET_RATIO_SCOPE_MISMATCH');continue
        bf={f.field:set(f.values) for f in branch.filters};mf={f.field:set(f.values) for f in market.filters}
        if (branch.aggregation!='SUM' or market.aggregation!='SUM' or branch.unitCode!=market.unitCode or branch.dateMode!=market.dateMode
                or bf.get(market.organizationField)!=set(market.marketValues) or any(bf[k]!=mf[k] for k in bf.keys()&mf.keys())):
            issue('BRANCH_MARKET_RATIO_CALIBER_MISMATCH')
    return problems,approved


class MySQLAggregateSession:
    """One read-only repeatable-read transaction for all raw tasks in a run."""
    def __init__(self,reader,snapshot_ref):
        self.reader=reader;self.snapshot_ref=snapshot_ref;self.conn=None;self.database=None;self.failed=False
    def connection(self,database):
        if self.failed:raise EvaluationError('MYSQL_SNAPSHOT_UNAVAILABLE')
        if self.conn is not None:
            if self.database!=database:raise EvaluationError('MYSQL_SOURCE_SCOPE_MISMATCH')
            return self.conn
        cfg,error=self.reader._config_or_error()
        if error or cfg.database!=database:raise EvaluationError('MYSQL_SOURCE_SCOPE_MISMATCH')
        self.database=database
        try:
            self.conn=self.reader._connector(cfg)
            with self.conn.cursor() as c:
                c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ');c.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
        except Exception:
            self.failed=True;raise
        return self.conn
    def close(self):
        if self.conn is not None:
            try:self.conn.close()
            finally:self.conn=None


class MySQLRecipeFacts:
    source_name='MYSQL_LOCAL_AGGREGATE'
    diagnostics=()
    def __init__(self,ctx,graph,approved,reader=None,session=None):
        self.ctx=ctx;self.keys=required_keys(graph);self.approved=approved;self.reader=reader or MySQLDataReader();self.rows={};self.accesses={}
        self._own_session=session is None;self.session=session or MySQLAggregateSession(self.reader,'mysql-snapshot:'+uuid4().hex)
    def attach_evidence_sink(self,sink,guard):self.sink=sink;self.guard=guard
    def exact_evidence(self,kind,key):return self.rows.get((kind,tuple(key)))
    def access_reference(self,kind):return self.accesses.get(kind)
    def close(self):
        if self._own_session:self.session.close()
    def _value(self,kind,key,ctx):
        if ctx!=self.ctx or (kind,key) not in self.keys:raise EvaluationError('Fact outside approved recipe closure')
        if (kind,key) in self.rows:return self.rows[(kind,key)]['value']
        entry=self.approved[self.keys[(kind,key)]];r=FactRecipe.model_validate(entry['recipe']);sql,params=recipe_sql(r,ctx)
        aid='data-access:'+uuid4().hex;self.accesses[kind]=aid
        self.guard();self.sink('DATA_ACCESS_STARTED',{'accessId':aid,'provider':self.source_name,'factType':kind,'context':asdict(ctx),'dataScope':DATA_SCOPE,'readScope':'AGGREGATE_ONLY','snapshotRef':self.session.snapshot_ref,'database':entry['database'],'recipe':entry,'sqlTemplate':sql,'parameters':[str(x) for x in params]})
        try:
            conn=self.session.connection(entry['database'])
            with conn.cursor() as c:
                c.execute(COLUMNS_SQL,(entry['database'],r.table));current={x[0]:x[1].lower() for x in c.fetchall()}
                if any(current.get(k)!=v for k,v in entry['columnTypes'].items()):raise EvaluationError('RECIPE_SCHEMA_CHANGED')
                self.guard();c.execute(sql,params);row=c.fetchone();value,n,nonnull=row[:3]
                market_count=row[3] if r.marketValues is not None else None
            if not n or n!=nonnull or value is None:raise EvaluationError('MISSING_OR_NULL_AGGREGATE_INPUT')
            if r.marketValues is not None and market_count!=len(r.marketValues):raise EvaluationError('INCOMPLETE_REQUESTED_MARKET_COVERAGE')
            value=Decimal(str(value))
            if not value.is_finite():raise EvaluationError('INVALID_AGGREGATE_VALUE')
        except Exception as e:
            if not isinstance(e,EvaluationError):self.session.failed=True
            self.sink('DATA_ACCESS_FAILED',{'accessId':aid,'status':'FAILED','errorCode':str(e) if isinstance(e,EvaluationError) else 'MYSQL_AGGREGATE_READ_FAILED'})
            raise EvaluationError(str(e) if isinstance(e,EvaluationError) else 'MYSQL_AGGREGATE_READ_FAILED') from None
        self.sink('DATA_ACCESS_SUCCEEDED',{'accessId':aid,'status':'VALIDATED','returnedRowCount':1,'matchedRowCount':n,'nonNullRowCount':nonnull,**({'matchedMarketCount':market_count} if market_count is not None else {})})
        fact={'factEvidenceId':'fact-evidence:'+uuid4().hex,'accessId':aid,'factType':kind,'identity':key,'context':asdict(ctx),'dataScope':DATA_SCOPE,'value':value,'unit_code':r.unitCode,'source_ref':f"mysql:{entry['database']}.{r.table}:{aid}", 'resourceEvidenceId':r.resourceEvidenceId,'semanticBasis':r.semanticBasis}
        self.sink('FACT_CAPTURED',fact);self.rows[(kind,key)]=fact;return value
    def specification(self,sid,ctx):return self._value('specification',(sid,),ctx)
    def data_input(self,sid,eid,node,did,ctx):return self._value('data_input',(sid,eid,node,did),ctx)

