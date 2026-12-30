"""G2.2/G2.3: deterministic graph traversal and controlled analysis recall.

Read-only; no LLM/MCP exposure, fact access, calculation planning or authorization.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, field, asdict
from hashlib import sha256
import json
from typing import Literal

from jsonschema import Draft202012Validator
from mapping_loader import _model_schema


class TraversalError(ValueError):
    """An invalid seed, policy or graph; never silently substituted."""


Direction = Literal['FORWARD', 'REVERSE', 'BOTH', 'DISABLED']
NodeKey = tuple[str, str]
EdgeKey = tuple[str, str, str, str]


@dataclass(frozen=True, order=True)
class SeedNode:
    entity_type: str
    entity_id: str

    @property
    def key(self) -> NodeKey:
        return (self.entity_type, self.entity_id)


@dataclass(frozen=True)
class RelationTraversal:
    relation_type: str
    direction: Direction
    # Exact allowed values per declared relation property; properties combine AND.
    attribute_values: dict[str, tuple] = field(default_factory=dict)


@dataclass(frozen=True)
class TraversalPolicy:
    relations: tuple[RelationTraversal, ...]
    max_depth: int = 3
    max_nodes: int = 50
    max_edges: int = 100


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


def _node(key):
    return {'entityType': key[0], 'entityId': key[1]}


def _id(key):
    return 'edge:' + sha256(_json(key).encode('utf-8')).hexdigest()


def _sources(value, identity):
    if not isinstance(value, list) or not value:
        raise TraversalError(f'Missing mapping provenance: {identity!r}')
    for item in value:
        if (not isinstance(item, dict) or not item.get('mappingId')
                or not isinstance(item.get('origins'), list) or not item['origins']):
            raise TraversalError(f'Invalid mapping provenance: {identity!r}')
        for origin in item['origins']:
            if (not isinstance(origin, dict) or not isinstance(origin.get('sourceFile'), str)
                    or not origin['sourceFile'] or not isinstance(origin.get('sourcePath'), str)):
                raise TraversalError(f'Invalid origin: {identity!r}')
    return deepcopy(value)


class GraphTraversal:
    """Immutable topology snapshot; reads G1 indexes without mutating them."""

    HARD_MAX_DEPTH = 32
    HARD_MAX_NODES = 2000
    HARD_MAX_EDGES = 10000
    MAX_FRONTIER_DETAILS = 100

    def __init__(self, ontology):
        self._relations = deepcopy(ontology.relations)
        self._nodes = {}
        self._edges = {}
        self._adj = defaultdict(list)
        for entity_type, rows in ontology.entities.items():
            for entity_id in rows:
                key = (entity_type, entity_id)
                self._nodes[key] = _sources(ontology.entity_sources.get(key), key)
        if set(ontology.entity_sources) != set(self._nodes):
            raise TraversalError('Entity provenance and topology differ')

        validators = {}
        for name, definition in self._relations.items():
            if (definition['fromType'] not in ontology.entities
                    or definition['toType'] not in ontology.entities):
                raise TraversalError(f'Invalid Domain/Range: {name}')
            validators[name] = Draft202012Validator(_model_schema(definition.get('properties', {})))

        def edge_key(name, start, end, attrs):
            definition = self._relations.get(name)
            if definition is None:
                raise TraversalError(f'Unknown relation in graph: {name}')
            a, b = (definition['fromType'], start), (definition['toType'], end)
            if a not in self._nodes or b not in self._nodes:
                raise TraversalError(f'Invalid relation endpoints: {name} {a!r} -> {b!r}')
            if (not isinstance(attrs, dict)
                    or set(attrs) - set(definition.get('properties', {}))
                    or not validators[name].is_valid(attrs)):
                raise TraversalError(f'Invalid relation attributes: {name} {start} -> {end}')
            return (name, start, end, _json(attrs)), a, b

        for (name, start), entries in ontology.forward.items():
            for end, attrs in entries:
                key, a, b = edge_key(name, start, end, attrs)
                if key in self._edges:
                    raise TraversalError(f'Duplicate graph edge: {key!r}')
                self._edges[key] = {
                    'edgeId': _id(key), 'relationType': name, 'from': _node(a), 'to': _node(b),
                    'attributes': deepcopy(attrs),
                    'sources': _sources(ontology.relation_sources.get(key), key),
                }
                self._adj[a].append((key, 'FORWARD', b))
                self._adj[b].append((key, 'REVERSE', a))
        reverse = Counter()
        for (name, end), entries in ontology.reverse.items():
            for start, attrs in entries:
                key, _, _ = edge_key(name, start, end, attrs)
                reverse[key] += 1
        if reverse != Counter({key: 1 for key in self._edges}):
            raise TraversalError('Forward and reverse indexes disagree')
        if set(ontology.relation_sources) != set(self._edges):
            raise TraversalError('Relation provenance and topology differ')
        for edges in self._adj.values():
            edges.sort(key=lambda item: (item[0], item[1], item[2]))

    def _compile(self, policy):
        if not isinstance(policy, TraversalPolicy):
            raise TraversalError('Expected TraversalPolicy')
        for name, lower, upper in (('max_depth', 0, self.HARD_MAX_DEPTH),
                                   ('max_nodes', 1, self.HARD_MAX_NODES),
                                   ('max_edges', 0, self.HARD_MAX_EDGES)):
            value = getattr(policy, name)
            if type(value) is not int or not lower <= value <= upper:
                raise TraversalError(f'{name} must be an integer in [{lower}, {upper}]')
        if not isinstance(policy.relations, (tuple, list)):
            raise TraversalError('relations must be a sequence')
        compiled = {}
        for rule in policy.relations:
            if not isinstance(rule, RelationTraversal) or not isinstance(rule.relation_type, str):
                raise TraversalError('Invalid relation policy')
            name, direction = rule.relation_type, rule.direction
            if name not in self._relations or name in compiled:
                raise TraversalError(f'Unknown or duplicate relation policy: {name}')
            if direction not in ('FORWARD', 'REVERSE', 'BOTH', 'DISABLED'):
                raise TraversalError(f'Invalid traversal direction: {direction}')
            props = self._relations[name].get('properties', {})
            if not isinstance(rule.attribute_values, dict):
                raise TraversalError(f'Invalid attribute filter: {name}')
            filters = {}
            for attr, values in rule.attribute_values.items():
                if attr not in props or not isinstance(values, (tuple, list)) or not values:
                    raise TraversalError(f'Invalid attribute filter: {name}.{attr}')
                validator = Draft202012Validator(_model_schema({attr: props[attr]}))
                for value in values:
                    if not validator.is_valid({attr: value}):
                        raise TraversalError(f'Invalid filter value: {name}.{attr}={value!r}')
                filters[attr] = frozenset(_json(value) for value in values)
            compiled[name] = (direction, filters)
        return compiled

    def traverse(self, seeds, policy: TraversalPolicy, *, edge_gate=None, edge_priority=None):
        """Multi-source BFS; keeps a deterministic shortest witness, not all paths.

        Coverage refers only to the explicitly permitted topology. A frontier records
        eligible but omitted canonical edges. No inference about knowledge quality,
        availability of facts, or readiness of calculation is made here.
        """
        compiled = self._compile(policy)
        if not isinstance(seeds, (tuple, list)) or not seeds:
            raise TraversalError('At least one typed seed is required')
        node_keys = set()
        for seed in seeds:
            if (not isinstance(seed, SeedNode) or not isinstance(seed.entity_type, str)
                    or not isinstance(seed.entity_id, str) or seed.key not in self._nodes):
                raise TraversalError(f'Unknown or invalid typed seed: {seed!r}')
            node_keys.add(seed.key)
        if len(node_keys) > policy.max_nodes:
            raise TraversalError('Node budget smaller than distinct seed count')
        ordered_seeds = sorted(node_keys)
        discovered = {key: (0, key, None) for key in ordered_seeds}
        queue = deque(ordered_seeds)
        accepted = {}
        frontier = defaultdict(set)
        excluded = Counter()
        while queue:
            depth = discovered[queue[0]][0]
            level = []
            while queue and discovered[queue[0]][0] == depth:
                level.append(queue.popleft())
            candidates = []
            for current in level:
                for key, direction, neighbor in self._adj.get(current, ()):
                    candidates.append((current, key, direction, neighbor))
            # The trusted analysis service can prioritize within a BFS level;
            # the default G2.2 ordering and shortest-path invariant are preserved.
            if edge_priority is not None:
                candidates.sort(key=lambda c: edge_priority(c[0], c[1][0], c[2], c[3], self._edges[c[1]]['attributes']))
            for current, key, direction, neighbor in candidates:
                _, seed, _ = discovered[current]
                config = compiled.get(key[0])
                if config is None or config[0] not in (direction, 'BOTH'):
                    continue
                attrs = self._edges[key]['attributes']
                if any(attr not in attrs or _json(attrs[attr]) not in values
                       for attr, values in config[1].items()):
                    continue
                if edge_gate is not None:
                    reason = edge_gate(current, key[0], direction, neighbor, attrs)
                    if reason is not None:
                        excluded[reason] += 1
                        continue
                if key in accepted:
                    # Direction was eligible from an admitted node, but not expanded
                    # past the depth boundary. Only actual admitted traversals count.
                    if depth < policy.max_depth:
                        accepted[key].add(direction)
                    continue
                reasons = set()
                if depth >= policy.max_depth:
                    reasons.add('DEPTH_LIMIT')
                if len(accepted) >= policy.max_edges:
                    reasons.add('EDGE_LIMIT')
                if neighbor not in discovered and len(discovered) >= policy.max_nodes:
                    reasons.add('NODE_LIMIT')
                if reasons:
                    frontier[(key, current, direction, neighbor)].update(reasons)
                    continue
                accepted[key] = {direction}
                if neighbor not in discovered:
                    discovered[neighbor] = (depth + 1, seed, (current, key, direction))
                    queue.append(neighbor)

        nodes, evidence = [], []
        for node in sorted(discovered):
            depth, seed, via = discovered[node]
            nodes.append({**_node(node), 'depth': depth, 'isSeed': node in node_keys,
                          'sources': deepcopy(self._nodes[node])})
            path = []
            cursor = node
            while discovered[cursor][2] is not None:
                previous, key, direction = discovered[cursor][2]
                path.append({'edgeId': _id(key), 'traversalDirection': direction,
                             'from': _node(previous), 'to': _node(cursor)})
                cursor = previous
            evidence.append({'node': _node(node), 'seed': _node(seed),
                             'path': list(reversed(path))})
        edges = [{**deepcopy(self._edges[key]), 'traversalDirections': sorted(accepted[key])}
                 for key in sorted(accepted)]
        cuts = []
        for (key, current, direction, neighbor), reasons in sorted(frontier.items()):
            if key not in accepted:
                cuts.append({'edgeId': _id(key), 'relationType': key[0],
                             'from': _node(current), 'to': _node(neighbor),
                             'traversalDirection': direction, 'reasons': sorted(reasons)})
        reasons = sorted({reason for item in cuts for reason in item['reasons']})
        shown = cuts[:self.MAX_FRONTIER_DETAILS]
        return {
            'seedNodes': [_node(key) for key in ordered_seeds],
            'nodes': nodes, 'edges': edges, 'recallEvidence': evidence,
            'coverage': {'retrievalCoverage': 'TRUNCATED' if cuts else 'COMPLETE',
                         'scope': 'PERMITTED_TOPOLOGY_ONLY', 'nodeCount': len(nodes),
                         'edgeCount': len(edges), 'frontierCount': len(cuts),
                         'limitReasons': reasons, 'frontier': shown,
                         'frontierOmittedCount': len(cuts) - len(shown),
                         'policyExcludedTraversalCounts': dict(sorted(excluded.items()))},
            'calculationPlan': 'NOT_VALIDATED', 'factAvailability': 'NOT_CHECKED',
        }


# G2.3: trusted, composable profiles. Relationship names refer to the current
# ontology Schema, never to particular indicator IDs or hard-coded business paths.
PROFILES = ('DISCOVERY', 'SEMANTIC', 'COMPUTATION', 'PROVENANCE')
ANALYSIS_SEED_TYPES = frozenset(('BusinessDomain', 'IndicatorConcept',
                                'IndicatorSpecification', 'BusinessRule'))


@dataclass(frozen=True)
class DomainScope:
    primary_domain_ids: tuple[str, ...] = ()
    secondary_domain_ids: tuple[str, ...] = ()
    include_secondary_memberships: bool = True
    allow_cross_domain: bool = True


class AnalysisSubgraphService:
    """Build candidate knowledge, not an execution-ready dependency closure.

    Domain roots can fan out only when explicitly selected. Other domains are
    contextual endpoints. Cross-domain candidates require a real registered
    expression/operand link. Precise seeds are never replaced with other IDs.
    """

    # Business-facing projection; deliberately excludes SQL, connection refs,
    # arbitrary internal metadata and entire formula trees.
    SUMMARY_FIELDS = {
        'BusinessDomain': ('domainName', 'domainDefinition', 'status'),
        'IndicatorConcept': ('indicatorName', 'indicatorType', 'lifecycleStatus'),
        'IndicatorSpecification': ('indicatorId', 'specificationType', 'businessScenario',
                                   'organizationScope', 'timeGranularity', 'periodType', 'updateFrequency'),
        'BusinessRule': ('indicatorId', 'indicatorName', 'ruleCategory', 'ruleContent', 'ruleStatus'),
        'CalculationExpression': ('indicatorId', 'sourceExpression', 'purpose', 'structureStatus'),
        'CalculationDataInput': ('dataInputName', 'dataInputType', 'semanticDefinition', 'definitionStatus'),
        'DataSource': ('sourceSystem', 'storageType'),
        'SpecificationSourceBinding': ('bindingStatus', 'organizationLevel', 'source'),
        'OperandSpecificationBinding': ('ownerSpecificationId', 'expressionId', 'nodeId',
                                        'targetIndicatorId', 'targetSpecificationId', 'matchStatus',
                                        'confirmationStatus'),
    }

    def __init__(self, ontology):
        self.graph = GraphTraversal(ontology)
        self.entities = deepcopy(ontology.entities)
        self.methods = deepcopy(ontology.methods)
        self.unresolved = deepcopy(ontology.unresolved)
        self.members = defaultdict(dict)
        for (relation, iid), entries in ontology.forward.items():
            if relation == 'BELONGS_TO':
                self.members[iid] = {did: attrs['role'] for did, attrs in entries}
        self.main_expressions = {eid for method in self.methods.values() for eid in method['expressionIds']}
        self.candidate_inputs = {did for (rel,did),entries in ontology.forward.items() if rel=='BOUND_TO' and any(a.get('confirmationStatus')=='CANDIDATE_ONLY' for _,a in entries)}
        self.connected_inputs = {did for (rel, did), entries in ontology.forward.items()
                                 if rel == 'BOUND_TO' and any(a.get('confirmationStatus')=='CONFIRMED' for _,a in entries)}

    def _owner(self, key):
        kind, identity = key
        row = self.entities[kind][identity]
        if kind == 'IndicatorConcept':
            return identity
        if kind in ('IndicatorSpecification', 'BusinessRule', 'CalculationExpression'):
            return row.get('indicatorId')
        if kind == 'OperandSpecificationBinding':
            return self.entities['IndicatorSpecification'][row['ownerSpecificationId']]['indicatorId']
        return None

    def _profiles(self, profiles):
        if (not isinstance(profiles, (list, tuple)) or not profiles
                or any(not isinstance(p, str) or p not in PROFILES for p in profiles)):
            raise TraversalError('Unknown or empty analysis profiles')
        selected = frozenset(profiles)
        # Shared semantic anchors alone do not turn a domain into an unrestricted hub.
        rules = [RelationTraversal('BELONGS_TO', 'BOTH'),
                 RelationTraversal('HAS_SPECIFICATION', 'BOTH')]
        if 'SEMANTIC' in selected:
            rules += [RelationTraversal('APPLIES_TO', 'BOTH'), RelationTraversal('FORMALIZED_BY', 'FORWARD')]
        if selected & {'SEMANTIC', 'COMPUTATION', 'PROVENANCE'}:
            roles = ('MAIN', 'SUPPORTING') if selected & {'SEMANTIC', 'PROVENANCE'} else ('MAIN',)
            rules.append(RelationTraversal('USES_EXPRESSION', 'FORWARD', {'role': roles}))
        if 'COMPUTATION' in selected:
            rules += [RelationTraversal(name, 'FORWARD') for name in
                      ('USES_INDICATOR', 'HAS_OPERAND_BINDING', 'BINDS_OPERAND_OF', 'TARGETS_SPECIFICATION')]
        if selected & {'COMPUTATION', 'PROVENANCE'}:
            rules.append(RelationTraversal('USES_INPUT', 'FORWARD'))
        if 'PROVENANCE' in selected:
            rules += [RelationTraversal('BOUND_TO', 'FORWARD'), RelationTraversal('HAS_SOURCE_BINDING', 'FORWARD'), RelationTraversal('HAS_INDICATOR_RESOURCE_CONTEXT','FORWARD'), RelationTraversal('HAS_DOMAIN_RESOURCE_CONTEXT','FORWARD'), RelationTraversal('HAS_SPECIFICATION_RESOURCE_CANDIDATE','FORWARD')]
        return tuple(p for p in PROFILES if p in selected), tuple(rules)

    def retrieve_analysis_subgraph(self, seeds, *, profiles=('DISCOVERY', 'SEMANTIC'),
                                   domain_scope=None, analysis_intent='DISCOVERY',
                                   max_depth=3, max_nodes=50, max_edges=100):
        if not isinstance(seeds, (tuple, list)) or not seeds:
            raise TraversalError('At least one analysis seed is required')
        original = set()
        for seed in seeds:
            if (not isinstance(seed, SeedNode) or not isinstance(seed.entity_type, str)
                    or not isinstance(seed.entity_id, str) or seed.entity_type not in ANALYSIS_SEED_TYPES
                    or seed.entity_id not in self.entities[seed.entity_type]):
                raise TraversalError(f'Unsupported or unknown analysis seed: {seed!r}')
            original.add(seed.key)
        if not isinstance(analysis_intent, str) or not analysis_intent.strip() or len(analysis_intent) > 256:
            raise TraversalError('Invalid analysis intent')
        scope = DomainScope() if domain_scope is None else domain_scope
        if (not isinstance(scope, DomainScope) or type(scope.allow_cross_domain) is not bool
                or type(scope.include_secondary_memberships) is not bool):
            raise TraversalError('Invalid domain scope')

        def domains(values):
            if (not isinstance(values, (tuple, list)) or any(not isinstance(d, str)
                    or d not in self.entities['BusinessDomain'] for d in values)):
                raise TraversalError('Unknown or invalid domain scope')
            return set(values)

        primary, secondary = domains(scope.primary_domain_ids), domains(scope.secondary_domain_ids)
        if primary & secondary:
            raise TraversalError('A request domain cannot be both primary and secondary')
        # A domain seed is explicitly selected; if not assigned a priority, it is primary.
        primary |= {i for t, i in original if t == 'BusinessDomain' and i not in secondary}
        explicit_domains = primary | secondary
        # For a precise seed we infer context from membership, not permission to fan out.
        implicit = set()
        if not explicit_domains:
            for key in original:
                implicit.update(d for d, role in self.members.get(self._owner(key), {}).items() if role == 'primary')
        effective = explicit_domains | implicit
        roots = original | {('BusinessDomain', d) for d in explicit_domains}
        context_roots = roots - original
        profile_names, rules = self._profiles(profiles)
        enabled = set(profile_names)
        policy = TraversalPolicy(rules, max_depth, max_nodes, max_edges)

        def membership_tier(iid, domain):
            role = self.members.get(iid, {}).get(domain)
            if role is None or (role == 'secondary' and not scope.include_secondary_memberships):
                return None
            return 1 if domain in primary and role == 'primary' else 2

        scoped_indicators = {iid for iid in self.members if any(
            membership_tier(iid, d) is not None for d in explicit_domains)}
        expandable_indicators = scoped_indicators | {i for t, i in original if t == 'IndicatorConcept'}

        def in_scope(key):
            iid = self._owner(key)
            return any(d in effective and (role == 'primary' or scope.include_secondary_memberships)
                       for d, role in self.members.get(iid, {}).items())

        scope_warnings = [
            {'code': 'EXPLICIT_SEED_OUTSIDE_SELECTED_DOMAIN_SCOPE', 'node': _node(key)}
            for key in sorted(original) if explicit_domains and key[0] != 'BusinessDomain' and not in_scope(key)
        ]

        def gate(current, relation, direction, neighbor, attrs):
            if relation == 'BELONGS_TO' and direction == 'REVERSE':
                if current[1] not in explicit_domains:
                    return 'DOMAIN_CONTEXT_NO_FANOUT'
                if membership_tier(neighbor[1], current[1]) is None:
                    return 'SECONDARY_MEMBERSHIP_DISABLED'
            if relation == 'HAS_SPECIFICATION' and direction == 'FORWARD':
                if current[1] not in expandable_indicators and neighbor not in original:
                    return 'CONTEXT_INDICATOR_NO_SIBLING_SPEC_FANOUT'
            if relation == 'APPLIES_TO' and direction == 'FORWARD' and current not in original:
                return 'CONTEXT_RULE_NO_SIBLING_SPEC_FANOUT'
            if relation in ('USES_INDICATOR', 'USES_INPUT'):
                if current[1] not in self.main_expressions and not (relation == 'USES_INPUT' and 'PROVENANCE' in enabled):
                    return 'NON_MAIN_EXPRESSION_NOT_COMPUTATION'
            if relation == 'HAS_OPERAND_BINDING':
                row = self.entities['OperandSpecificationBinding'][neighbor[1]]
                if row['expressionId'] not in self.methods[current[1]]['expressionIds']:
                    return 'NON_MAIN_OPERAND_NOT_COMPUTATION'
            if relation in ('USES_INDICATOR', 'TARGETS_SPECIFICATION') and not in_scope(neighbor):
                if not scope.allow_cross_domain and neighbor not in original:
                    return 'CROSS_DOMAIN_DISABLED'
            return None

        def tier(key):
            if key in original:
                return 0
            if key[0] == 'BusinessDomain':
                return 1 if key[1] in primary or key[1] in implicit else (2 if key[1] in secondary else 3)
            memberships = self.members.get(self._owner(key), {})
            if any(memberships.get(d) == 'primary' for d in primary | implicit):
                return 1
            if in_scope(key):
                return 2
            return 3 if memberships else 4  # auxiliary nodes inherit path, not a fictional domain

        def priority(current, relation, direction, neighbor, _attrs):
            if current in original and current[0] != 'BusinessDomain':
                return (0,)
            if relation == 'BELONGS_TO' and direction == 'REVERSE' and current[1] in explicit_domains:
                value = membership_tier(neighbor[1], current[1])
                return (value if value is not None else 5,)
            return (tier(neighbor),)

        graph = self.graph.traverse([SeedNode(*key) for key in sorted(roots)], policy,
                                    edge_gate=gate, edge_priority=priority)
        graph['seedNodes'] = [_node(key) for key in sorted(original)]
        graph['contextRoots'] = [_node(key) for key in sorted(context_roots)]
        witnesses = {(e['node']['entityType'], e['node']['entityId']): e for e in graph['recallEvidence']}
        edge_map = {e['edgeId']: e for e in graph['edges']}
        cross_refs = []
        for edge in graph['edges']:
            relation = edge['relationType']
            target = (edge['to']['entityType'], edge['to']['entityId'])
            if relation in ('USES_INDICATOR', 'TARGETS_SPECIFICATION') and not in_scope(target):
                cross_refs.append({'edgeId': edge['edgeId'], 'relationType': relation,
                                   'target': edge['to'], 'reason': 'REGISTERED_COMPUTATION_REFERENCE_OUTSIDE_REQUEST_SCOPE'})
        for witness in graph['recallEvidence']:
            root = (witness['seed']['entityType'], witness['seed']['entityId'])
            witness['rootKind'] = 'EXPLICIT_SEED' if root in original else 'DOMAIN_SCOPE_ROOT'
        for node in graph['nodes']:
            key = (node['entityType'], node['entityId'])
            row = self.entities[key[0]][key[1]]
            node['isSeed'] = key in original
            node['nodeRole'] = ('SEED' if key in original else 'CONTEXT_ROOT' if key in context_roots
                                else 'DOMAIN_CONTEXT' if key[0] == 'BusinessDomain'
                                else 'CANDIDATE_KNOWLEDGE')
            node['summary'] = {field: deepcopy(row[field]) for field in self.SUMMARY_FIELDS[key[0]] if field in row}
            owner_memberships = self.members.get(self._owner(key), {})
            node['domainMemberships'] = [{'domainId': d, 'role': r} for d, r in sorted(owner_memberships.items())]
            # Derive the recall layer from the actual witness, not just membership.
            witness = witnesses[key]
            if node['nodeRole'] == 'CANDIDATE_KNOWLEDGE' and witness['path']:
                last = witness['path'][-1]
                relation = edge_map[last['edgeId']]['relationType']
                if key[0] == 'IndicatorConcept':
                    node['nodeRole'] = ('DOMAIN_CANDIDATE' if relation == 'BELONGS_TO'
                                        else 'REFERENCE_INDICATOR' if relation == 'USES_INDICATOR'
                                        else 'INDICATOR_CONTEXT')
                elif key[0] == 'IndicatorSpecification':
                    node['nodeRole'] = ('DEPENDENCY_SPECIFICATION' if relation == 'TARGETS_SPECIFICATION'
                                        else 'SPECIFICATION_CANDIDATE')
                elif key[0] in ('SpecificationSourceBinding', 'DataSource'):
                    node['nodeRole'] = 'PROVENANCE_CONTEXT'
                elif key[0] in ('CalculationExpression', 'CalculationDataInput', 'OperandSpecificationBinding'):
                    node['nodeRole'] = 'COMPUTATION_OR_RULE_CONTEXT'
                elif key[0] == 'BusinessRule':
                    node['nodeRole'] = 'SEMANTIC_CONTEXT'
            layer = tier(key)
            if key not in roots and witness['path']:
                for hop in witness['path']:
                    edge = edge_map[hop['edgeId']]
                    if edge['relationType'] == 'BELONGS_TO' and hop['traversalDirection'] == 'REVERSE':
                        layer = max(layer if layer != 4 else 0,
                                    membership_tier(hop['to']['entityId'], hop['from']['entityId']) or 2)
                    if edge['relationType'] in ('USES_INDICATOR', 'TARGETS_SPECIFICATION'):
                        target = (hop['to']['entityType'], hop['to']['entityId'])
                        if not in_scope(target):
                            layer = 3
                            break
            node['recallLayer'] = 'AUXILIARY' if layer == 4 else f'L{layer}'
        gaps, warnings = self._assess_recalled(graph['nodes'])
        graph.update({'subgraphType': 'ANALYSIS_CANDIDATE', 'analysisIntent': analysis_intent,
                      'profiles': list(profile_names), 'knowledgeIntegrity': 'HAS_GAPS' if gaps else 'COMPLETE',
                      'knowledgeIntegrityScope': 'RECALLED_REGISTERED_KNOWLEDGE_CHECKS_ONLY',
                      'knowledgeGaps': gaps, 'reviewWarnings': warnings, 'crossDomainReferences': cross_refs,
                      'scopeWarnings': scope_warnings,
                      'domainScope': {'primaryDomainIds': sorted(primary), 'secondaryDomainIds': sorted(secondary),
                                      'implicitContextDomainIds': sorted(implicit),
                                      'includeSecondaryMemberships': scope.include_secondary_memberships,
                                      'allowCrossDomain': scope.allow_cross_domain},
                      'traversalLimits': {'maxDepth': max_depth, 'maxNodes': max_nodes, 'maxEdges': max_edges}})
        graph['analysisSubgraphId'] = 'analysis:' + sha256(_json(graph).encode('utf-8')).hexdigest()
        return graph

    def _assess_recalled(self, nodes):
        gaps, warnings = [], []
        for node in nodes:
            kind, identity = node['entityType'], node['entityId']
            row = self.entities[kind][identity]
            anchor = _node((kind, identity))
            def gap(code, **details):
                gaps.append({'code': code, 'node': anchor, **details})
            def warning(code, status, **details):
                warnings.append({'code': code, 'node': anchor, 'status': status, **details})
            if kind == 'IndicatorSpecification':
                method = self.methods[identity]
                candidates = method['expressionIds']
                if len(candidates) > 1:
                    gap('MULTIPLE_MAIN_FORMULAS', expressionIds=list(candidates))
                elif not candidates and method['method'] == 'EXPRESSION':
                    gap('NO_MAIN_FORMULA')
            elif kind == 'OperandSpecificationBinding':
                if row['matchStatus'] != 'UNIQUE_DIMENSION_MATCH' or not row['targetSpecificationId']:
                    gap(row['matchStatus'], targetIndicatorId=row['targetIndicatorId'])
                if row.get('confirmationStatus') == 'PENDING_BUSINESS_CONFIRMATION':
                    warning('OPERAND_BINDING_REVIEW', row['confirmationStatus'])
            elif kind == 'CalculationExpression':
                if row.get('unresolvedRefs'):
                    gap('UNRESOLVED_EXPRESSION_REFERENCE', unresolvedRefs=deepcopy(row['unresolvedRefs']))
                status = row.get('source', {}).get('reviewStatus')
                if status:
                    warning('EXPRESSION_REVIEW_STATUS', status)
            elif kind == 'CalculationDataInput' and identity not in self.connected_inputs:
                gap('INPUT_NO_REGISTERED_SOURCE_MAPPING', candidateSourceStatus='CANDIDATE_ONLY' if identity in self.candidate_inputs else 'NONE')
            elif kind == 'SpecificationSourceBinding' and row.get('bindingStatus') == 'DOCUMENTED_NOT_CONNECTED':
                gap('DOCUMENTARY_BINDING_NOT_CONNECTED')
            elif kind == 'BusinessRule' and row.get('ruleStatus') == 'PENDING_BUSINESS_CONFIRMATION':
                warning('BUSINESS_RULE_REVIEW', row['ruleStatus'])
        return gaps, warnings


@dataclass(frozen=True)
class ExecutionTarget:
    specification_id: str
    # CalculationContext from the existing spec_calculation module.
    context: object


class ExecutionSubgraphService:
    """Project the existing CalculationPlanner's result onto registered G1 edges.

    Never run a formula, query facts, execute a business rule or grant authorization.
    Candidate analysis graph depth/size limits do not constrain this projection.
    Different targets/contexts remain independent, including when one is blocked.
    """

    MAX_TARGETS = 20  # Reject oversized requests; never silently drop targets.

    def __init__(self, ontology):
        from spec_calculation import CalculationPlanner
        self.graph = GraphTraversal(ontology)
        self.entities = deepcopy(ontology.entities)
        self.methods = deepcopy(ontology.methods)
        self.unresolved = deepcopy(ontology.unresolved)
        self.planner = CalculationPlanner(ontology)
        self._out = defaultdict(list)
        for key in sorted(self.graph._edges):
            self._out[key[0], key[1]].append(key)
        self._bindings = {(b['ownerSpecificationId'], b['expressionId'], b['nodeId']): bid
                          for bid, b in self.entities['OperandSpecificationBinding'].items()}

    @staticmethod
    def _ref(specification_id, context):
        return {'specificationId': specification_id, 'context': asdict(context)}

    def build_execution_subgraph(self, targets, *, analysis_plan_ref=None):
        """analysis_plan_ref is optional, unverified correlation metadata (G4 pending)."""
        from spec_calculation import CalculationContext, EvaluationError
        if not isinstance(targets, (tuple, list)) or not 1 <= len(targets) <= self.MAX_TARGETS:
            raise TraversalError(f'Provide 1 to {self.MAX_TARGETS} execution targets')
        if analysis_plan_ref is not None:
            if (not isinstance(analysis_plan_ref, dict) or set(analysis_plan_ref) != {'analysisPlanId', 'revision'}
                    or not isinstance(analysis_plan_ref['analysisPlanId'], str)
                    or not analysis_plan_ref['analysisPlanId'].strip() or len(analysis_plan_ref['analysisPlanId']) > 256
                    or type(analysis_plan_ref['revision']) is not int or analysis_plan_ref['revision'] < 1):
                raise TraversalError('Invalid analysis plan reference; confirmation is not accepted here')
        results, seen = [], set()
        for target in targets:
            if not isinstance(target, ExecutionTarget) or not isinstance(target.specification_id, str):
                raise TraversalError('Expected execution target with an exact specification ID')
            if not isinstance(target.context, CalculationContext):
                raise TraversalError('Expected existing CalculationContext for each target')
            sid, ctx = target.specification_id, target.context
            ref = self._ref(sid, ctx)
            if _json(ref) in seen:
                raise TraversalError('Duplicate specification/context target')
            seen.add(_json(ref))
            try:
                ctx.validate()
            except EvaluationError as exc:
                item = self._blocked(ref, 'INVALID_CALCULATION_CONTEXT', str(exc))
            else:
                if sid not in self.entities['IndicatorSpecification']:
                    item = self._blocked(ref, 'UNKNOWN_TARGET_SPECIFICATION', 'No automatic specification substitution')
                else:
                    # Authoritative selection, dimension checks and recursive closure.
                    plan = self.planner.plan(sid, ctx)
                    try:
                        item = self._project(ref, plan)
                    except TraversalError as exc:
                        item = self._blocked(ref, 'GRAPH_PLAN_MISMATCH', str(exc))
                        item['plannerOutput'] = deepcopy(plan)
            item['analysisPlanReference'] = deepcopy(analysis_plan_ref)
            item['executionSubgraphId'] = 'execution:' + sha256(_json(item).encode('utf-8')).hexdigest()
            results.append(item)
        counts = Counter(item['calculationPlan'] for item in results)
        return {'subgraphType': 'EXECUTION_BATCH', 'analysisPlanReference': deepcopy(analysis_plan_ref),
                'confirmationStatus': 'NOT_VERIFIED_G4_PENDING', 'executionAuthorized': False,
                'targetCount': len(results), 'targetStatusCounts': dict(sorted(counts.items())),
                'targets': results, 'factAvailability': 'NOT_CHECKED'}

    @staticmethod
    def _blocked(ref, code, message):
        return {'subgraphType': 'EXECUTION_SUBGRAPH', 'target': ref, 'nodes': [], 'edges': [],
                'factRequirements': [], 'plannerOutput': None, 'selectedDependencies': [],
                'factRequirementsStatus': 'NOT_BUILT',
                'issues': [{'code': code, 'message': message}], 'reviewWarnings': [],
                'knowledgeGaps': [{'code': code, 'message': message}], 'knowledgeIntegrity': 'HAS_GAPS',
                'coverage': {'retrievalCoverage': 'NOT_BUILT', 'closureStatus': 'BLOCKED',
                             'nodeCount': 0, 'edgeCount': 0, 'limitReasons': []},
                'calculationPlan': 'BLOCKED', 'factAvailability': 'NOT_CHECKED',
                'confirmationStatus': 'NOT_VERIFIED_G4_PENDING', 'executionAuthorized': False,
                'businessRulesExecuted': False, 'documentedSqlExecuted': False}

    def _project(self, ref, plan):
        root = ref['specificationId']
        context = ref['context']
        if (plan['root_specification_id'] != root or plan['context'] != context
                or plan['scope'] != 'SIMULATION_ONLY' or plan['business_rules_executed'] is not False):
            raise TraversalError('Planner result does not match target/context or read-only scope')
        nodes, edges = {}, {}
        planned = {s['specification_id']: s for s in plan['steps']}
        if len(planned) != len(plan['steps']) or root not in planned:
            raise TraversalError('Planner returned duplicate steps or omitted its root')
        gaps = [deepcopy(issue) for issue in plan['issues']]
        warnings = [deepcopy(warning) for warning in plan['warnings']]
        facts, dependencies = [], []

        def node(kind, identity, role):
            key = (kind, identity)
            if key not in self.graph._nodes:
                raise TraversalError(f'Missing registered execution evidence node: {key!r}')
            if key not in nodes:
                row = self.entities[kind][identity]
                summary = {k: deepcopy(row[k]) for k in AnalysisSubgraphService.SUMMARY_FIELDS[kind] if k in row}
                nodes[key] = {**_node(key), 'summary': summary,
                              'sources': deepcopy(self.graph._nodes[key]), 'roles': set()}
            nodes[key]['roles'].add(role)

        def edge(relation, start, end, role, *, filters=None, usage=None, required=True):
            keys = [key for key in self._out.get((relation, start), ()) if key[2] == end
                    and all(self.graph._edges[key]['attributes'].get(k) == v for k, v in (filters or {}).items())]
            if required and not keys:
                raise TraversalError(f'Missing registered execution evidence edge: {relation} {start} -> {end}')
            for key in keys:
                value = self.graph._edges[key]
                a, b = value['from'], value['to']
                node(a['entityType'], a['entityId'], role)
                node(b['entityType'], b['entityId'], role)
                if key not in edges:
                    edges[key] = {**deepcopy(value), 'roles': set(), 'uses': {}}
                edges[key]['roles'].add(role)
                if usage is not None:
                    edges[key]['uses'][_json(usage)] = deepcopy(usage)
            return [_id(key) for key in keys]

        def spec(sid, role):
            node('IndicatorSpecification', sid, role)
            iid = self.entities['IndicatorSpecification'][sid]['indicatorId']
            edge('HAS_SPECIFICATION', iid, sid, 'INDICATOR_CONTEXT')

        def input_requirement(sid, eid, inp):
            did, nid = inp['data_input_id'], inp['node_id']
            usage = {'ownerSpecificationId': sid, 'expressionId': eid, 'nodeId': nid}
            ids = edge('USES_INPUT', eid, did, 'REQUIRED_DATA_INPUT', filters={'nodeId': nid}, usage=usage)
            registered = []
            for key in self._out.get(('BOUND_TO', did), ()):
                if self.graph._edges[key]['attributes'].get('confirmationStatus')=='CONFIRMED':
                    registered += edge('BOUND_TO', did, key[2], 'REGISTERED_SOURCE_CONTEXT', filters={'confirmationStatus':'CONFIRMED'}, usage=usage)
            if not registered:
                gaps.append({'code': 'INPUT_NO_REGISTERED_SOURCE_MAPPING', **usage, 'dataInputId': did})
            facts.append({'kind': 'DATA_INPUT_FACT', **usage, 'dataInputId': did, 'context': deepcopy(context),
                          'requirementEvidenceEdgeIds': ids, 'sourceBindingEdgeIds': registered,
                          'sourceMappingStatus': 'REGISTERED' if registered else 'NOT_MAPPED',
                          'candidateSourceBindingIds': sorted({self.graph._edges[key]['attributes']['resourceBindingId'] for key in self._out.get(('BOUND_TO',did),()) if self.graph._edges[key]['attributes'].get('confirmationStatus')=='CANDIDATE_ONLY'}),
                          'factAvailability': 'NOT_CHECKED'})

        def documentary_context(sid, required_fact):
            docs, doc_edges = [], []
            for key in self._out.get(('HAS_SOURCE_BINDING', sid), ()):
                bid = key[2]
                row = self.entities['SpecificationSourceBinding'][bid]
                if row.get('organizationLevel') != context['organization_level']:
                    continue
                ids = edge('HAS_SOURCE_BINDING', sid, bid, 'DOCUMENTARY_SOURCE_CONTEXT' if required_fact
                           else 'DOCUMENTARY_REFERENCE_NOT_FACT_REQUIREMENT')
                doc_edges += ids
                docs.append({'bindingId': bid, 'bindingStatus': row['bindingStatus'], 'edgeIds': ids})
                if required_fact and row['bindingStatus'] == 'DOCUMENTED_NOT_CONNECTED':
                    gaps.append({'code': 'DOCUMENTARY_BINDING_NOT_CONNECTED', 'specificationId': sid, 'bindingId': bid})
            if required_fact and not docs:
                gaps.append({'code': 'NO_REGISTERED_DOCUMENTARY_BINDING_FOR_ORGANIZATION', 'specificationId': sid,
                             'organizationLevel': context['organization_level']})
            if required_fact:
                facts.append({'kind': 'SPECIFICATION_FACT', 'specificationId': sid, 'context': deepcopy(context),
                              'documentaryBindings': docs, 'sourceBindingEdgeIds': doc_edges,
                              'factAvailability': 'NOT_CHECKED'})

        def binding_evidence(sid, eid, nid, bid, accepted):
            row = self.entities['OperandSpecificationBinding'][bid]
            usage = {'ownerSpecificationId': sid, 'expressionId': eid, 'nodeId': nid}
            role = 'SELECTED_OPERAND_BINDING' if accepted else 'BLOCKED_OPERAND_BINDING_CONTEXT'
            ids = edge('HAS_OPERAND_BINDING', sid, bid, role, usage=usage)
            ids += edge('BINDS_OPERAND_OF', bid, eid, role, usage=usage)
            # The concept-level reference is contextual; the exact node identity
            # is provided by the binding, not inferred from a relationship path.
            edge('USES_INDICATOR', eid, row['targetIndicatorId'], 'INDICATOR_REFERENCE_CONTEXT', required=False)
            target = row['targetSpecificationId']
            if target is not None:
                ids += edge('TARGETS_SPECIFICATION', bid, target,
                            'REQUIRED_DEPENDENCY' if accepted else 'REJECTED_BINDING_TARGET_CONTEXT', usage=usage)
                if accepted:
                    spec(target, 'PLANNED_SPECIFICATION' if target in planned else 'REQUIRED_UNEXPANDED_SPECIFICATION')
            return ids

        spec(root, 'ROOT_SPECIFICATION')
        for step in plan['steps']:
            sid, eid = step['specification_id'], step['expression_id']
            spec(sid, 'PLANNED_SPECIFICATION')
            if step['method'] is not None:
                method = self.methods[sid]
                # Selection is never performed here; preserve ambiguous candidates.
                for candidate in method['expressionIds']:
                    role = 'SELECTED_MAIN_EXPRESSION' if candidate == eid and step.get('kind') == 'FORMULA' else 'UNSELECTED_MAIN_CANDIDATE_CONTEXT'
                    edge('USES_EXPRESSION', sid, candidate, role, filters={'role': 'MAIN'})
                for supporting in method['supportingExpressionIds']:
                    edge('USES_EXPRESSION', sid, supporting, 'SUPPORTING_EXPRESSION_CONTEXT', filters={'role': 'SUPPORTING'})
            for rid in step['rule_ids']:
                edge('APPLIES_TO', rid, sid, 'BUSINESS_RULE_CONTEXT')
                rule = self.entities['BusinessRule'][rid]
                if rule.get('ruleStatus') != 'CONFIRMED':
                    warnings.append({'code': 'BUSINESS_RULE_REVIEW_STATUS', 'specification_id': sid,
                                     'rule_id': rid, 'status': rule.get('ruleStatus')})
                for formalized in rule.get('formalizationRefs', []):
                    edge('FORMALIZED_BY', rid, formalized, 'RULE_FORMALIZATION_CONTEXT')
            if step['method'] is not None:
                documentary_context(sid, step.get('kind') == 'SPECIFICATION_FACT')
            accepted_nodes = set()
            for dependency in step['dependencies']:
                target, nid = dependency['specification_id'], dependency['node_id']
                bid = self._bindings.get((sid, eid, nid))
                if bid is None or self.entities['OperandSpecificationBinding'][bid]['targetSpecificationId'] != target:
                    raise TraversalError(f'Planner dependency does not match registered binding: {sid}/{eid}/{nid}')
                ids = binding_evidence(sid, eid, nid, bid, True)
                accepted_nodes.add(nid)
                dependencies.append({'ownerSpecificationId': sid, 'expressionId': eid, 'nodeId': nid,
                                     'bindingId': bid, 'targetSpecificationId': target, 'edgeIds': ids})
            for inp in step['data_inputs']:
                input_requirement(sid, eid, inp)
            for issue in plan['issues']:
                if issue.get('specification_id') != sid:
                    continue
                nid = issue.get('node_id')
                if eid and nid and nid not in accepted_nodes:
                    bid = self._bindings.get((sid, eid, nid))
                    if bid is not None:
                        binding_evidence(sid, eid, nid, bid, False)
                if issue.get('unresolved_reference_id') in self.unresolved:
                    # This catalogue entry is evidence, not a new ontology entity.
                    for gap in gaps:
                        if gap == issue:
                            gap['unresolvedReference'] = deepcopy(self.unresolved[issue['unresolved_reference_id']])
                            break
        missing_steps = sorted({d['targetSpecificationId'] for d in dependencies} - set(planned))
        limits = sorted({issue['code'] for issue in plan['issues'] if issue['code'] in
                         ('PLAN_LIMIT_REACHED', 'EXPRESSION_LIMIT_REACHED')})
        if missing_steps and not plan['issues']:
            raise TraversalError('Planner dependency closure omitted a required specification without reporting an issue')
        raw_status = plan['status']
        if raw_status not in ('BLOCKED', 'REQUIRES_FACTS') or (raw_status == 'BLOCKED') != bool(plan['issues']):
            raise TraversalError('Planner status and issues disagree')
        pending = [w for w in warnings if w.get('status') not in ('CONFIRMED', 'APPROVED', '已确认')]
        status = 'BLOCKED' if plan['issues'] else 'NEEDS_CONFIRMATION' if pending else 'READY'
        node_list = [{**value, 'roles': sorted(value['roles'])} for _, value in sorted(nodes.items())]
        edge_list = [{**value, 'roles': sorted(value['roles']), 'uses': [value['uses'][k] for k in sorted(value['uses'])]}
                     for _, value in sorted(edges.items())]
        return {'subgraphType': 'EXECUTION_SUBGRAPH', 'target': ref, 'nodes': node_list, 'edges': edge_list,
                'plannerOutput': deepcopy(plan), 'selectedDependencies': dependencies,
                'factRequirements': facts, 'factRequirementsStatus': 'PARTIAL_BLOCKED' if plan['issues'] else 'PLANNED_NOT_QUERIED',
                'issues': deepcopy(plan['issues']), 'reviewWarnings': warnings,
                'knowledgeGaps': gaps, 'knowledgeIntegrity': 'HAS_GAPS' if gaps else 'COMPLETE',
                'knowledgeIntegrityScope': 'PLANNER_CLOSURE_AND_REGISTERED_SOURCE_CHECKS_ONLY',
                'coverage': {'retrievalCoverage': 'TRUNCATED' if limits else 'COMPLETE',
                             'closureStatus': 'BLOCKED_BY_LIMIT' if limits else 'BLOCKED' if plan['issues'] else 'COMPLETE',
                             'nodeCount': len(node_list), 'edgeCount': len(edge_list), 'limitReasons': limits,
                             'unexpandedRequiredSpecificationIds': missing_steps,
                             'scope': 'PLANNER_REPORTED_CLOSURE_NO_ANALYSIS_LIMITS'},
                'calculationPlan': status, 'factAvailability': 'NOT_CHECKED', 'executionScope': plan['scope'],
                'confirmationStatus': 'NOT_VERIFIED_G4_PENDING', 'executionAuthorized': False,
                'businessRulesExecuted': False, 'documentedSqlExecuted': False}
