"""Standard MCP stdio smoke test; optional live metadata only, never a business query."""
import argparse, asyncio, getpass, json, os, sys, tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent/"project"

def obj(result):
    if result.isError:raise RuntimeError("MCP_TOOL_ERROR")
    value=result.structuredContent
    if value is None:
        values=[]
        for c in result.content:
            if c.type=="text":
                try:values.append(json.loads(c.text))
                except ValueError:values.append(c.text)
        value=values[0] if len(values)==1 else values
    if isinstance(value,dict) and set(value)=={"result"}:return value["result"]
    return value

async def check_directions(call, ctx, gid, member):
    from copy import deepcopy
    revision=ctx['revision']
    base={"proposalId":"direction-test","title":"领域评价维度","objective":"解释成员指标","targets":[{"entityType":"BusinessDomain","entityId":"D03"}],"proposedReason":"按归档关系解释业务维度","directionType":"DOMAIN_EXPLORATION","edgeClaims":[{"claimId":"membership","analysisSubgraphId":gid,"edgeId":member['edgeId'],"expectedAttributes":{"role":member['attributes']['role']}}]}
    async def submit(d,rev):
        return await call('prepare_business_analysis',{'request':{'action':'VALIDATE_DIRECTIONS','analysisId':ctx['analysisId'],'expectedRevision':rev,'directions':[d]}})
    a=await submit(base,revision)
    p=a['proposalDecisions'][0]
    assert p['businessDirectionStatus']=='KNOWLEDGE_READY' and p['recommendationEligible'] and not p['freeTextVerified'] and not a['executionAuthorized']
    h=deepcopy(base);h['hypotheses']=[{'claimId':'hyp','kind':'BUSINESS_HYPOTHESIS','hypothesis':'销售增长可能伴随保有增长'}]
    b=await submit(h,a['revision']);p=b['proposalDecisions'][0]
    assert p['businessDirectionStatus']=='HYPOTHESIS_WITH_KNOWLEDGE_BASIS' and not p['recommendationEligible'] and p['hypotheses'][0]['status']=='HYPOTHESIS' and not b['executionAuthorized']
    bad=deepcopy(base);bad['edgeClaims'][0]['expectedAttributes']={'role':'WRONG_ROLE'}
    c=await submit(bad,b['revision']);p=c['proposalDecisions'][0]
    assert p['businessDirectionStatus']=='CONTRADICTED' and not p['recommendationEligible']
    unknown=deepcopy(base);unknown['edgeClaims'][0]['edgeId']='edge:'+'0'*64
    try: await submit(unknown,c['revision'])
    except Exception: pass
    else: raise RuntimeError('UNKNOWN_EDGE_ACCEPTED')
    only=deepcopy(h);only['edgeClaims']=[]
    d=await submit(only,c['revision']);p=d['proposalDecisions'][0]
    assert p['businessDirectionStatus']=='INSUFFICIENT_EVIDENCE' and not p['recommendationEligible']
    legacy=deepcopy(base);legacy.pop('edgeClaims');legacy['knowledgeClaims']=[{'claimId':'membership','kind':'RELATION_PRESENT','analysisSubgraphId':gid,'edgeId':member['edgeId'],'relationType':member['relationType'],'fromEntity':{k:member['from'][k] for k in ('entityId','entityType')},'toEntity':{k:member['to'][k] for k in ('entityId','entityType')},'expectedAttributes':{'role':member['attributes']['role']}}]
    e=await call('prepare_business_analysis',{'request':{'action':'VALIDATE_PROPOSALS','analysisId':ctx['analysisId'],'expectedRevision':d['revision'],'proposals':[legacy]}})
    assert e['proposalDecisions'][0]['recommendationEligible']
    return True

async def smoke(args,password,evidence_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    env={k:v for k,v in os.environ.items() if k.upper() in {"PATH","PATHEXT","SYSTEMROOT","WINDIR","COMSPEC","TEMP","TMP","USERPROFILE","HOME","APPDATA","LOCALAPPDATA","HOMEDRIVE","HOMEPATH","PROGRAMFILES","PROGRAMFILES(X86)","PROGRAMDATA","SYSTEMDRIVE","USERNAME","USER","LANG"}}
    env.update(PYTHONUTF8="1",PYTHONIOENCODING="utf-8",BRANCH_DATA_SOURCE="MYSQL_LOCAL",MYSQL_HOST="127.0.0.1",MYSQL_PORT=str(args.port),MYSQL_DATABASE=args.database,MYSQL_USER=args.user)
    env['G3_EVIDENCE_DB']=str(evidence_path)
    if password:env["MYSQL_PASSWORD"]=password
    p=StdioServerParameters(command=sys.executable,args=["-B","-X","utf8",str(ROOT/"本体/performance_mcp.py")],env=env)
    async with stdio_client(p) as (reader,writer):
        async with ClientSession(reader,writer,read_timeout_seconds=__import__('datetime').timedelta(seconds=45)) as s:
            await s.initialize()
            tools=await s.list_tools()
            if len(tools.tools)!=21:raise RuntimeError("UNEXPECTED_TOOL_COUNT")
            async def call(name,args=None):return obj(await s.call_tool(name,args or {}))
            info=await call("get_service_info")
            if info.get("serviceVersion")!="3.9.15-i823-dynamic-directions":raise RuntimeError("UNEXPECTED_SERVICE_VERSION")
            result=await call("find_indicators",{"keyword":"股基市场份额"})
            if "IND_050" not in str(result):raise RuntimeError("INDICATOR_NOT_FOUND")
            graph=await call("retrieve_analysis_subgraph",{"request":{"seedNodes":[{"entityType":"IndicatorConcept","entityId":"IND_050"}],"profiles":["DISCOVERY","SEMANTIC"]}})
            if "IND_050" not in str(graph) or "HAS_SPECIFICATION" not in str(graph):raise RuntimeError("SUBGRAPH_NOT_FOUND")
            validation=await call("validate_business_analysis",{"request":{"action":"CATALOG"}})
            if validation.get("ontology")!="BusinessAnalysisValidationOntology" or validation.get("individualCounts",{}).get("ValidationTargetType")!=5:raise RuntimeError("VALIDATION_CATALOG_NOT_FOUND")
            async def prepare(question,mentions):
                intent={"originalQuestion":question,"intentTypes":["BUSINESS_ANALYSIS"],
                        "semanticMentions":[{"mentionId":f"m{i}","text":word,"origin":"EXPLICIT",
                          "sourceText":word,"expectedEntityTypes":types} for i,(word,types) in enumerate(mentions)],
                        "knowledgeNeeds":[{"text":"业务含义","origin":"INFERRED","needType":"BUSINESS_MEANING"}]}
                return await call("prepare_business_analysis",{"request":{"action":"PREPARE_CONTEXT","intent":intent}})
            cases=[("山东分公司财富管理业务发展质量如何评价？",[("财富管理业务",["BusinessDomain"])]),
                   ("营业收入与利润总额有什么关系？",[("营业收入",["IndicatorConcept"]),("利润总额",["IndicatorConcept"])]),
                   ("新增客户数如何分析？",[("新增客户数",["IndicatorConcept"])])]
            results=[]
            for question,mentions in cases:
                ctx=await prepare(question,mentions)
                if ctx.get("revision")!=2 or ctx.get("completedStages")!=["DISCOVER","RETRIEVE"] or len(ctx.get("newGraphs",[]))!=1 or ctx.get("directionValidated") is not False or ctx.get("businessRowsAccessed") is not False or ctx.get("executionAuthorized") is not False:
                    raise RuntimeError("PREPARE_CONTEXT_FAILED")
                history=await call("trace_analysis_evidence",{"request":{"action":"HISTORY","analysisId":ctx["analysisId"],"revision":2}})
                if history["history"]["total"]!=2:raise RuntimeError("CONTEXT_HISTORY_FAILED")
                trace=await call("trace_analysis_evidence",{"request":{"action":"GRAPH_PAGE","analysisId":ctx["analysisId"],"revision":2,"graphId":ctx["newGraphs"][0]["analysisSubgraphId"],"section":"nodes","limit":1}})
                if trace.get("snapshotStatus")!="HISTORICAL_SNAPSHOT":raise RuntimeError("CONTEXT_GRAPH_TRACE_FAILED")
                bc=ctx["businessContext"]
                gid=ctx["newGraphs"][0]["analysisSubgraphId"]
                if bc["analysisSubgraphId"]!=gid or sum(g["total"] for g in bc["groups"].values())!=bc["edgeCount"] or bc["executionAuthorized"]:
                    raise RuntimeError("BUSINESS_CONTEXT_FAILED")
                archived=await call("trace_analysis_evidence",{"request":{"action":"GRAPH_PAGE","analysisId":ctx["analysisId"],"revision":2,"graphId":gid,"section":"edges","limit":50,"detail":"full"}})
                archived_edges={e["edgeId"]:e for e in archived["data"]["items"]}
                if archived["data"]["nextOffset"] is not None:
                    rest=await call("trace_analysis_evidence",{"request":{"action":"GRAPH_PAGE","analysisId":ctx["analysisId"],"revision":2,"graphId":gid,"section":"edges","limit":50,"offset":archived["data"]["nextOffset"],"detail":"full"}})
                    archived_edges.update({e["edgeId"]:e for e in rest["data"]["items"]})
                for group in bc["groups"].values():
                    for row in group["items"]:
                        edge=archived_edges[row["edgeId"]]
                        if row["relationType"]!=edge["relationType"] or any(row[k]["entityId"]!=edge[k]["entityId"] or row[k]["entityType"]!=edge[k]["entityType"] for k in ("from","to")) or any(v!=edge["attributes"][k] for k,v in row["attributes"].items()):
                            raise RuntimeError("CONTEXT_EVIDENCE_MISMATCH")
                page=await call("trace_analysis_evidence",{"request":{"action":"BUSINESS_CONTEXT","analysisId":ctx["analysisId"],"revision":2,"graphId":gid,"group":"membership","limit":1}})
                if page["groups"]["membership"]["total"]!=bc["groups"]["membership"]["total"] or page["revision"]!=2 or len(page["groups"]["membership"]["items"])>1:
                    raise RuntimeError("CONTEXT_PAGINATION_FAILED")
                if question==cases[0][0]:
                    members=[row for row in bc["groups"]["membership"]["items"] if row["to"]["entityId"]=="D03"]
                    if len(members)!=16 or sum(row["attributes"]["role"]=="primary" for row in members)!=11:
                        raise RuntimeError("DOMAIN_MEMBERSHIP_MISSING")
                    await check_directions(call,ctx,gid,members[0])
                results.append({"contextStatus":ctx["contextStatus"],"graphCount":len(ctx["newGraphs"]),"revision":ctx["revision"]})
            ambiguous=await prepare("股基市场份额怎样分析？",[("股基市场份额",["IndicatorConcept","IndicatorSpecification"])])
            if ambiguous.get("contextStatus")!="NEEDS_SEMANTIC_REVIEW" or ambiguous.get("executionAuthorized") is not False:raise RuntimeError("AMBIGUITY_GUARD_FAILED")
            focus=await prepare("股基市场份额怎样计算？",[("股基市场份额",["IndicatorConcept"])])
            focused=await call("prepare_business_analysis",{"request":{"action":"RETRIEVE","analysisId":focus["analysisId"],"expectedRevision":focus["revision"],"retrievalStage":"FOCUSED","focusSeeds":[{"entityType":"IndicatorConcept","entityId":"IND_050"}],"focusNeeds":["CALCULATION_LOGIC","DATA_PROVENANCE","BUSINESS_MEANING"],"scopeReason":"展开股基交易量公式、业务规则及来源","traversalLimits":{"maxDepth":5,"maxNodes":80,"maxEdges":150}}})
            fg=await call("trace_analysis_evidence",{"request":{"action":"BUSINESS_CONTEXT","analysisId":focused["analysisId"],"revision":focused["revision"],"graphId":focused["newGraphs"][0]["analysisSubgraphId"]}})
            if not all(fg["groups"][k]["total"] for k in ("calculation","rules","resources")) or not any(row["attributes"].get("confirmationStatus")=="CANDIDATE_ONLY" for row in fg["groups"]["resources"]["items"]):
                raise RuntimeError("FOCUSED_CONTEXT_FAILED")
            unknown=await prepare("不存在的测试实体甲乙丙",[("不存在的测试实体甲乙丙",["IndicatorConcept"])])
            if unknown.get("contextStatus")!="NEEDS_SEMANTIC_REVIEW" or unknown.get("newGraphs"):raise RuntimeError("UNKNOWN_ENTITY_GUARD_FAILED")
            empty=await prepare("应该如何分析？",[])
            if empty.get("contextStatus")!="NEEDS_MENTION_CLARIFICATION" or empty.get("revision")!=1:raise RuntimeError("EMPTY_MENTION_GUARD_FAILED")
            result={"status":"PASS","analysisEntry":True,"businessContext":True,"dynamicDirections":True,"contextEvidenceVerified":True,"contextPagination":True,"focusedBusinessContext":True,"analysisEntryCases":results,"ambiguityGuard":True,"unknownEntityGuard":True,"emptyMentionGuard":True,"historicalGraphTrace":True,"toolCount":len(tools.tools),"serviceVersion":info["serviceVersion"],"knowledgeQuery":True,"subgraphQuery":True,"validationCatalog":True,"mysqlMetadata":"NOT_REQUESTED","businessRowsAccessed":False,"executionAuthorized":False,"modelInvoked":False}
            if args.mysql:
                v=await call("discover_data_resources")
                if v.get("status")!="SCHEMA_DISCOVERED" or not v.get("connectionVerified") or v.get("businessRowsAccessed") or v.get("executionAuthorized"):
                    raise RuntimeError("MYSQL_METADATA_NOT_VERIFIED")
                result.update(mysqlMetadata="VERIFIED",tableCount=v.get("tableCount"),fieldCount=v.get("fieldCount"),demoSchemaMatches=(v.get("tableCount"),v.get("fieldCount"))==(8,62))
            return result

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--mysql",action="store_true");ap.add_argument("--port",type=int,default=3306);ap.add_argument("--database",default="branch_performance_demo");ap.add_argument("--user",default="ontology_reader");a=ap.parse_args()
    try:
        password=getpass.getpass("Local read-only MySQL password: ") if a.mysql else None
        if a.mysql and not password:raise RuntimeError("MYSQL_PASSWORD_REQUIRED")
        with tempfile.TemporaryDirectory(prefix='ontology_smoke_') as td:
            result=asyncio.run(asyncio.wait_for(smoke(a,password,Path(td)/'evidence.sqlite3'),timeout=90))
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    except ModuleNotFoundError as e:
        print(json.dumps({"status":"BLOCKED","reason":"DEPENDENCY_MISSING","module":e.name}));return 2
    except (Exception,KeyboardInterrupt) as e:
        print(json.dumps({"status":"FAILED","reason":str(e) if isinstance(e,RuntimeError) and str(e).isupper() else type(e).__name__}));return 2
if __name__=="__main__":raise SystemExit(main())

