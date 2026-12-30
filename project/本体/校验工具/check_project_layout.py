"""I7.2: inspect explicit project distribution layout, without loading MCP or credentials."""
from __future__ import annotations
import argparse
import json
from pathlib import Path,PurePosixPath
import os

ROOT=Path(__file__).resolve().parents[2]
KNOWN_DISTRIBUTIONS={"BASE","DEVELOPMENT","RETAIN_ONLY"}
LAYOUT="deployment_layout.json"

def redirect(path):
    return path.is_symlink() or getattr(path,"is_junction",lambda:False)()

def checked_path(root,rel):
    if not isinstance(rel,str) or not rel or chr(92) in rel or ":" in rel:
        raise ValueError("Invalid layout path")
    pure=PurePosixPath(rel)
    if pure.is_absolute() or pure.as_posix()!=rel or any(x in (".","..") for x in pure.parts):
        raise ValueError("Unsafe layout path")
    dest=root.joinpath(*pure.parts)
    if not dest.resolve().is_relative_to(root):raise ValueError("Layout path escapes project")
    for parent in (dest,*dest.parents):
        if parent==root:break
        if redirect(parent):raise ValueError("Redirect in layout path")
    return dest

def load_layout(root):
    root=Path(root).resolve(strict=True)
    layout=json.loads(checked_path(root,LAYOUT).read_text(encoding="utf-8-sig"))
    if layout.get("layoutVersion")!="I7.2-1.0" or layout.get("project")!="branch-indicator-ontology":
        raise ValueError("Unsupported project layout")
    return layout

def check(root):
    root=Path(root).resolve(strict=True)
    data=load_layout(root)
    groups=data["groups"]
    listed={}; group_names=set(); counts={}
    missing_base=[]; missing_optional=[]
    local=data["excludedLocal"]; state=data["localState"]
    local_dirs=set(local["directories"]); state_dirs=set(state["directories"])
    state_paths=set(state["paths"])
    def local_kind(path):
        q=PurePosixPath(path)
        if path in state_paths or (q.parts and q.parts[0] in state_dirs):return "state"
        if set(q.parts[:-1]) & local_dirs or any(q.name.startswith(x) for x in local["filenamePrefixes"]) or q.suffix in local["extensions"]:
            return "excluded"
        return None
    for group in groups:
        name=group["name"]; dist=group["distribution"]
        if name in group_names or dist not in KNOWN_DISTRIBUTIONS:
            raise ValueError("Invalid layout group")
        group_names.add(name); counts[name]={"distribution":dist,"listed":len(group["paths"]),"present":0}
        for path in group["paths"]:
            p=checked_path(root,path)
            if path in listed:raise ValueError("Duplicate layout path")
            if local_kind(path):raise ValueError("Local-only file listed for distribution")
            listed[path]=dist
            if p.is_file():counts[name]["present"]+=1
            elif dist=="BASE":missing_base.append(path)
            else:missing_optional.append(path)
    if listed.get(data["entryPoint"])!="BASE" or listed.get(LAYOUT)!="BASE":
        raise ValueError("Entry and layout must be BASE")
    unknown=[]; local_counts={"state":0,"excluded":0}
    # Avoid reading or recursively following local/redirected directories; report presence only.
    for cur,dirs,files in os.walk(root,followlinks=False):
        current=Path(cur)
        for folder in list(dirs):
            p=current/folder; rel=p.relative_to(root).as_posix()
            if folder in local_dirs or rel in state_dirs or redirect(p):
                dirs.remove(folder)
                if rel in state_dirs:local_counts["state"]+=1
                elif folder in local_dirs:local_counts["excluded"]+=1
                else:unknown.append(rel+"/")
        for file in files:
            p=current/file; rel=p.relative_to(root).as_posix()
            if rel in listed:continue
            kind=local_kind(rel)
            if kind:local_counts[kind]+=1
            else:unknown.append(rel)
    return {"layoutVersion":data["layoutVersion"],"status":"MISSING_REQUIRED" if missing_base else "UNCLASSIFIED_FILES" if unknown else "READY",
            "entryPoint":data["entryPoint"],"groups":counts,"baseFileCount":sum(v=="BASE" for v in listed.values()),
            "missingRequired":missing_base,"missingOptional":missing_optional,
            "unclassified":sorted(unknown),"localExcludedEntryCounts":local_counts,
            "mysqlConnected":False,"modelInvoked":False,"filesModified":False,
            "notice":"Only explicit BASE paths are the deployment inventory; DEVELOPMENT is optional. State and unknown paths are not exported. Layout readiness is not runtime connectivity or portability verification."}

def main():
    parser=argparse.ArgumentParser(description="Check branch-indicator-ontology project deployment inventory")
    parser.add_argument("--project-root",type=Path,default=ROOT)
    args=parser.parse_args()
    try:
        result=check(args.project_root)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result["status"]=="READY" else 2
    except (OSError,ValueError,TypeError,KeyError) as exc:
        print(json.dumps({"status":"INVALID_LAYOUT","reason":str(exc) if isinstance(exc,ValueError) else "LAYOUT_READ_FAILED"},ensure_ascii=False))
        return 2
if __name__=="__main__":
    raise SystemExit(main())
