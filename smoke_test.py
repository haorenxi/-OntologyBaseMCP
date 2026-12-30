"""Standard MCP stdio smoke test; optional live metadata only, never a business query."""
import argparse, asyncio, getpass, json, os, sys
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

async def smoke(args,password):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    env={k:v for k,v in os.environ.items() if k.upper() in {"PATH","PATHEXT","SYSTEMROOT","WINDIR","COMSPEC","TEMP","TMP","USERPROFILE","HOME","APPDATA","LOCALAPPDATA","HOMEDRIVE","HOMEPATH","PROGRAMFILES","PROGRAMFILES(X86)","PROGRAMDATA","SYSTEMDRIVE","USERNAME","USER","LANG"}}
    env.update(PYTHONUTF8="1",PYTHONIOENCODING="utf-8",BRANCH_DATA_SOURCE="MYSQL_LOCAL",MYSQL_HOST="127.0.0.1",MYSQL_PORT=str(args.port),MYSQL_DATABASE=args.database,MYSQL_USER=args.user)
    if password:env["MYSQL_PASSWORD"]=password
    p=StdioServerParameters(command=sys.executable,args=["-B","-X","utf8",str(ROOT/"本体/performance_mcp.py")],env=env)
    async with stdio_client(p) as (reader,writer):
        async with ClientSession(reader,writer,read_timeout_seconds=__import__('datetime').timedelta(seconds=45)) as s:
            await s.initialize()
            tools=await s.list_tools()
            if len(tools.tools)!=21:raise RuntimeError("UNEXPECTED_TOOL_COUNT")
            async def call(name,args=None):return obj(await s.call_tool(name,args or {}))
            info=await call("get_service_info")
            if info.get("serviceVersion")!="3.9.12-i632-validation-knowledge":raise RuntimeError("UNEXPECTED_SERVICE_VERSION")
            result=await call("find_indicators",{"keyword":"股基市场份额"})
            if "IND_050" not in str(result):raise RuntimeError("INDICATOR_NOT_FOUND")
            graph=await call("retrieve_analysis_subgraph",{"request":{"seedNodes":[{"entityType":"IndicatorConcept","entityId":"IND_050"}],"profiles":["DISCOVERY","SEMANTIC"]}})
            if "IND_050" not in str(graph) or "HAS_SPECIFICATION" not in str(graph):raise RuntimeError("SUBGRAPH_NOT_FOUND")
            validation=await call("validate_business_analysis",{"request":{"action":"CATALOG"}})
            if validation.get("ontology")!="BusinessAnalysisValidationOntology" or validation.get("individualCounts",{}).get("ValidationTargetType")!=5:raise RuntimeError("VALIDATION_CATALOG_NOT_FOUND")
            result={"status":"PASS","toolCount":len(tools.tools),"serviceVersion":info["serviceVersion"],"knowledgeQuery":True,"subgraphQuery":True,"validationCatalog":True,"mysqlMetadata":"NOT_REQUESTED","businessRowsAccessed":False,"executionAuthorized":False,"modelInvoked":False}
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
        result=asyncio.run(asyncio.wait_for(smoke(a,password),timeout=90));print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    except ModuleNotFoundError as e:
        print(json.dumps({"status":"BLOCKED","reason":"DEPENDENCY_MISSING","module":e.name}));return 2
    except (Exception,KeyboardInterrupt) as e:
        print(json.dumps({"status":"FAILED","reason":str(e) if isinstance(e,RuntimeError) and str(e).isupper() else type(e).__name__}));return 2
if __name__=="__main__":raise SystemExit(main())

