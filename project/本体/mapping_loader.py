"""Deterministic, read-only mapping AST loader (G1-Q3.4)."""
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import json
from jsonschema import Draft202012Validator

class MappingError(ValueError):
    pass

_MISSING = object()

def _pointer(path):
    return ''.join('/' + str(x).replace('~','~0').replace('/','~1') for x in path)

def _unique(items):
    return tuple(dict.fromkeys(items))

@dataclass(frozen=True)
class Value:
    value: object
    origins: tuple = ()  # (project-relative file, JSON pointer)
    file: str | None = None
    path: tuple = ()
    children: object = None

    @classmethod
    def source(cls, value, file, path=()):
        return cls(value, ((file, _pointer(path)),), file, path)

    def child(self, key):
        if self.children is not None:
            try:
                return self.children[key]
            except (KeyError, IndexError, TypeError) as e:
                raise MappingError(f'Missing child {key!r}') from e
        if isinstance(self.value, dict):
            if key not in self.value:
                raise KeyError(key)
            item = self.value[key]
        elif isinstance(self.value, list) and isinstance(key, int):
            item = self.value[key]
        else:
            raise MappingError(f'Cannot access {key!r} in {type(self.value).__name__}')
        if self.file is not None:
            return Value.source(item, self.file, self.path + (key,))
        return Value(item, self.origins)

    def array(self):
        if not isinstance(self.value, list):
            raise MappingError('Expansion requires an array; null is not an array')
        return [self.child(i) for i in range(len(self.value))]

class ExpressionEvaluator:
    MAX_DEPTH = 32
    MAX_COLLECTION = 100000

    def evaluate(self, expr, env, depth=0):
        if depth > self.MAX_DEPTH:
            raise MappingError('Expression depth limit exceeded')
        op = expr['op']
        if op == 'VAR':
            if expr['name'] not in env:
                raise MappingError('Unknown scope: ' + expr['name'])
            return env[expr['name']]
        if op == 'FIELD':
            node = self.evaluate({'op':'VAR','name':expr['scope']},env,depth+1)
            for name in expr['path'].split('.'):
                try:
                    node = node.child(name)
                except KeyError:
                    if expr.get('optional', False):
                        return Value(_MISSING, node.origins)
                    raise MappingError('Missing field: ' + expr['path'])
            return node
        if op == 'CONSTANT':
            return Value(expr['value'])
        args = [self.evaluate(a,env,depth+1) for a in expr['args']]
        v = args[0]
        if op == 'ENTRIES':
            if not isinstance(v.value,dict):
                raise MappingError('ENTRIES requires object')
            if len(v.value)>self.MAX_COLLECTION:
                raise MappingError('Collection limit exceeded')
            entries=[]
            for k in v.value:
                child=v.child(k)
                key=Value(k,child.origins)
                entries.append(Value({'key':k,'value':child.value},child.origins,children={'key':key,'value':child}))
            return Value([e.value for e in entries],v.origins,children=entries)
        if op == 'DEFAULT_IF_MISSING':
            return args[1] if v.value is _MISSING else v
        if v.value is _MISSING:
            raise MappingError('Missing value in ' + op)
        if op == 'IS_NULL':
            return Value(v.value is None,v.origins)
        if op == 'NOT':
            if not isinstance(v.value,bool):
                raise MappingError('NOT requires boolean')
            return Value(not v.value,v.origins)
        raise MappingError('Unsupported operator: '+op)

class MappingCompiler:
    def __init__(self, schema):
        Draft202012Validator.check_schema(schema)
        self.validator=Draft202012Validator(schema)

    def compile(self, spec, types, relations):
        self.validator.validate(spec)
        ids=set()
        for group in ('entityMappings','attributeMappings','relationMappings'):
            for rule in spec[group]:
                mid=rule['mappingId']
                if mid in ids: raise MappingError('Duplicate mappingId: '+mid)
                ids.add(mid)
                if 'entityType' in rule and rule['entityType'] not in types: raise MappingError('Unknown entity type: '+mid)
                if 'relationType' in rule and rule['relationType'] not in relations: raise MappingError('Unknown relation type: '+mid)
                def check(expr, scopes, depth=0):
                    if depth>ExpressionEvaluator.MAX_DEPTH: raise MappingError('Expression depth: '+mid)
                    if expr['op']=='FIELD' and expr['scope'] not in scopes: raise MappingError('Unknown field scope: '+mid)
                    if expr['op']=='VAR' and expr['name'] not in scopes: raise MappingError('Unknown variable: '+mid)
                    for arg in expr.get('args',[]): check(arg,scopes,depth+1)
                check(rule['source']['records'],{'root'})
                row=rule['source']['as']
                if row=='root': raise MappingError('Reserved scope root: '+mid)
                scopes={'root',row}
                if 'expand' in rule:
                    check(rule['expand'],scopes)
                    if rule['expandAs'] in scopes: raise MappingError('Duplicate scope: '+mid)
                    scopes.add(rule['expandAs'])
                for name in ('value','identity','from','to','condition'):
                    if name in rule: check(rule[name],scopes)
                for expr in rule.get('attributes',{}).values(): check(expr,scopes)
        return spec

def _model_schema(props):
    def convert(x):
        d={k:v for k,v in x.items() if k!='required'}
        if 'properties' in d:
            children=d['properties']; d['properties']={k:convert(v) for k,v in children.items()}
            d['required']=[k for k,v in children.items() if v.get('required') is True]
        return d
    return {'type':'object','properties':{k:convert(v) for k,v in props.items()},'required':[k for k,v in props.items() if v.get('required') is True]}

class OntologyBuilder:
    def __init__(self,types,relations):
        self.types=types; self.relations=relations
        self.entities={t:{} for t in types}; self.forward=defaultdict(list); self.reverse=defaultdict(list)
        self.entity_sources=defaultdict(list); self.relation_sources=defaultdict(list)
        self.validators={t:Draft202012Validator(_model_schema(v['properties'])) for t,v in types.items()}
        self.relvalidators={t:Draft202012Validator(_model_schema(v.get('properties',{}))) for t,v in relations.items()}

    @staticmethod
    def evidence(rule, *values):
        return {'mappingId':rule['mappingId'],'origins':[{'sourceFile':f,'sourcePath':p} for f,p in _unique(o for v in values for o in v.origins)]}

    def add_entity(self,rule,value):
        t=rule['entityType']; row=value.value
        if not isinstance(row,dict): raise MappingError('Entity must be object')
        self.validators[t].validate(row)
        key=row[self.types[t]['identityField']]
        if not isinstance(key,str) or not key: raise MappingError('Invalid entity identity')
        if key in self.entities[t]:
            if rule.get('duplicatePolicy')!='IDENTICAL' or self.entities[t][key]!=row:
                raise MappingError(f'Duplicate entity: {t}/{key}')
        else: self.entities[t][key]=dict(row)
        self.entity_sources[t,key].append(self.evidence(rule,value))

    def add_attributes(self,rule,identity,attrs):
        t=rule['entityType']; key=identity.value
        if key not in self.entities[t]: raise MappingError(f'Unknown attribute target: {t}/{key}')
        row=self.entities[t][key]
        for k,v in attrs.items():
            if k==self.types[t]['identityField']: raise MappingError('Identity cannot be overwritten')
            if v.value is _MISSING: continue
            if k in row and row[k]!=v.value: raise MappingError(f'Attribute conflict {t}/{key}/{k}')
            row[k]=v.value
        self.validators[t].validate(row)
        self.entity_sources[t,key].append(self.evidence(rule,identity,*attrs.values()))

    def add_relation(self,rule,start,end,attrs):
        t=rule['relationType']; r=self.relations[t]; a,b=start.value,end.value
        if not isinstance(a,str) or not isinstance(b,str) or a not in self.entities[r['fromType']] or b not in self.entities[r['toType']]:
            raise MappingError(f'Invalid relation reference: {t} {a!r} -> {b!r}')
        data={k:v.value for k,v in attrs.items() if v.value is not _MISSING}
        unknown=set(data)-set(r.get('properties',{}))
        if unknown: raise MappingError(f'Undeclared relation attributes: {t} {sorted(unknown)}')
        self.relvalidators[t].validate(data)
        # Identity is edge type, endpoints and exact semantic attributes, not source location.
        signature=(t,a,b,json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':')))
        if signature in self.relation_sources: raise MappingError('Duplicate relation: '+repr(signature))
        self.forward[t,a].append((b,data)); self.reverse[t,b].append((a,data))
        self.relation_sources[signature].append(self.evidence(rule,start,end,*attrs.values()))

class MappingLoader:
    MAX_ROWS=100000
    def __init__(self,project_root):
        self.root=Path(project_root).resolve(); self.cache={}; self.eval=ExpressionEvaluator()

    def read(self,relative):
        rel=Path(relative)
        if rel.is_absolute() or '..' in rel.parts: raise MappingError('Unsafe source path: '+relative)
        path=(self.root/rel).resolve()
        if not path.is_relative_to(self.root) or path.suffix.lower()!='.json': raise MappingError('Unsafe source path: '+relative)
        if path not in self.cache: self.cache[path]=json.loads(path.read_text(encoding='utf-8-sig'))
        return self.cache[path]

    def contexts(self,rule):
        src=rule['source']; file=src['file']; root=Value.source(self.read(file),file)
        base={'root':root}; rows=self.eval.evaluate(src['records'],base).array()
        if len(rows)>self.MAX_ROWS: raise MappingError('Row limit exceeded')
        count=0
        for row in rows:
            env={**base,src['as']:row}
            if 'expand' in rule:
                items=self.eval.evaluate(rule['expand'],env).array()
                for item in items:
                    count+=1
                    if count>self.MAX_ROWS: raise MappingError('Expansion limit exceeded')
                    yield {**env,rule['expandAs']:item}
            else: yield env

    def load(self,config='指标/知识图谱映射/kg_mapping_spec.json',schema='指标/Schema定义/kg_mapping_spec.schema.json'):
        spec=self.read(config); s=self.read(schema)
        compiler=MappingCompiler(s); compiler.validator.validate(spec)
        refs=spec['modelReferences']; types=self.read(refs['entityTypes'])['entityTypes']; rs=self.read(refs['relationTypes'])['relations']; relations={r['name']:r for r in rs}
        if len(rs)!=len(relations): raise MappingError('Duplicate relation definition')
        for r in rs:
            if r['fromType'] not in types or r['toType'] not in types: raise MappingError('Invalid relationship type declaration')
        compiled=compiler.compile(spec,types,relations); builder=OntologyBuilder(types,relations)
        for group in ('entityMappings','attributeMappings','relationMappings'):
            for rule in compiled[group]:
                try:
                    for env in self.contexts(rule):
                        def evaluate(k): return self.eval.evaluate(rule[k],env)
                        if 'condition' in rule:
                            cond=evaluate('condition').value
                            if not isinstance(cond,bool): raise MappingError('Condition must be boolean')
                            if not cond: continue
                        attrs={k:self.eval.evaluate(v,env) for k,v in rule.get('attributes',{}).items()}
                        if group=='entityMappings': builder.add_entity(rule,evaluate('value'))
                        elif group=='attributeMappings': builder.add_attributes(rule,evaluate('identity'),attrs)
                        else: builder.add_relation(rule,evaluate('from'),evaluate('to'),attrs)
                except Exception as e:
                    raise MappingError(f"{rule['mappingId']}: {e}") from e
        return builder
