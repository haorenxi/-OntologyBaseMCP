"""I7.3: local deployment entry generation and read-only prerequisite checks.
No model calls, DB queries, credential readout, or editor settings writes.
"""
from __future__ import annotations
import argparse
import importlib.metadata as metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parent
SERVICE = "branch-indicator-ontology"
ENTRY = "本体/performance_mcp.py"
PROFILE = Path.home() / ".cline-ontology-review"
WORKSPACE = Path.home() / ".cline-ontology-review-workspace"


def evidence_path(root, value=None):
    # An explicitly chosen existing history is never silently copied or opened here.
    path = Path(value).expanduser() if value else Path("g3_evidence.sqlite3")
    return (root / path).resolve() if not path.is_absolute() else path.resolve()


def cline_entry(root, *, port=3306, database="branch_performance_demo", user="ontology_reader", evidence=None):
    root = Path(root).resolve(strict=True)
    if not (root / ENTRY).is_file():
        raise ValueError("MCP entry missing")
    if not 1 <= port <= 65535 or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", database) or database.lower() in {"mysql","information_schema","performance_schema","sys"} or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", user) or user.lower() == "root":
        raise ValueError("Invalid local MySQL settings")
    # Password deliberately omitted: merge into existing env, never overwrite credentials.
    return {SERVICE: {"command": str(Path(sys.executable).resolve()),
            "args": ["-B", "-X", "utf8", str(root / ENTRY)],
            "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                    "BRANCH_DATA_SOURCE": "MYSQL_LOCAL", "MYSQL_HOST": "127.0.0.1",
                    "MYSQL_PORT": str(port), "MYSQL_DATABASE": database, "MYSQL_USER": user,
                    "G3_EVIDENCE_DB": str(evidence_path(root, evidence))}}}


def load_module(path):
    spec = importlib.util.spec_from_file_location("deployment_layout_checker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(root, *, profile=None, workspace=None, evidence=None):
    root = Path(root).resolve(strict=True)
    layout = load_module(root / "本体/校验工具/check_project_layout.py").check(root)
    packages = {"mcp":"mcp", "jsonschema":"jsonschema", "requests":"requests", "PyMySQL":"pymysql", "cryptography":"cryptography", "pydantic":"pydantic"}
    if sys.platform == "win32": packages["pywin32"] = "pywintypes"
    dependencies = {}
    for distribution, module in packages.items():
        try: version = metadata.version(distribution)
        except metadata.PackageNotFoundError: version = None
        try: available = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError): available = False
        dependencies[distribution] = {"installedVersion":version, "moduleDiscoverable":available}
    versions_ok = all(dependencies[k]["installedVersion"] == v for k,v in {"mcp":"1.28.1", "jsonschema":"4.26.0"}.items())
    review={"status":"NOT_CONFIGURED","providerAndWorkspaceTrustVerified":False}
    if os.environ.get("ONTOLOGY_REVIEW_BACKEND") == "cline":
        profile = Path(profile or PROFILE).resolve()
        workspace = Path(workspace or WORKSPACE).absolute()
        isolated = False
        try:
            actual = workspace.resolve(strict=True)
            isolated = actual == workspace and not workspace.is_symlink() and not getattr(workspace,"is_junction",lambda:False)() and actual.is_dir() and not any(actual.iterdir()) and all(actual != p and not actual.is_relative_to(p) and not p.is_relative_to(actual) for p in (root,profile))
        except OSError: pass
        review={"status":"OPERATOR_SELECTED_CLINE","clineOnPath":bool(shutil.which("cline")),"profileExists":profile.is_dir(),"isolatedEmptyWorkspace":isolated,"providerAndWorkspaceTrustVerified":False}
    ev = evidence_path(root,evidence)
    base_ok = layout["status"] == "READY"
    dep_ok = sys.version_info >= (3,13) and versions_ok and all(v["moduleDiscoverable"] for v in dependencies.values())
    return {"protocolVersion":"I7.3-1.0", "status":"LOCAL_PREREQUISITES_READY" if base_ok and dep_ok else "LOCAL_PREREQUISITES_INCOMPLETE",
            "layoutStatus":layout["status"], "baseFileCount":layout["baseFileCount"], "python":sys.executable,
            "pythonVersion":sys.version.split()[0], "dependencies":dependencies, "requiredVersionsMatch":versions_ok,
            "mysqlPasswordPresentInThisProcess":bool(os.environ.get("MYSQL_PASSWORD")),
            "evidencePath":str(ev), "evidenceFileExists":ev.is_file(), "evidenceParentExists":ev.parent.is_dir(),
            "review":review,
            "mysqlConnected":False,"mcpStarted":False,"modelInvoked":False,"filesModified":False,
            "notice":"This checks this terminal only; Cline server env, evidence contents, reviewer authentication/trust and live connectivity are not verified."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check","stdio-entry","cline-entry"))
    parser.add_argument("--mysql-port",type=int,default=3306)
    parser.add_argument("--mysql-database",default="branch_performance_demo")
    parser.add_argument("--mysql-user",default="ontology_reader")
    parser.add_argument("--evidence-db")
    args = parser.parse_args()
    try:
        if args.mode in {"stdio-entry", "cline-entry"}:
            result = cline_entry(ROOT, port=args.mysql_port,database=args.mysql_database,user=args.mysql_user,evidence=args.evidence_db)
            if args.mode == "stdio-entry":
                result = result[SERVICE]
        else:
            result = check(ROOT,evidence=args.evidence_db)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 2 if result.get("status") == "LOCAL_PREREQUISITES_INCOMPLETE" else 0
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({"status":"DEPLOYMENT_CHECK_FAILED","notice":"Check project files and arguments."}))
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
