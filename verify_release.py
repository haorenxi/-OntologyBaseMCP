"""Verify extracted release files before setup. Does not execute them."""
import hashlib,json
from pathlib import Path,PurePosixPath
root=Path(__file__).resolve().parent
m=json.loads((root/"RELEASE_MANIFEST.json").read_text(encoding="utf8")); errors=[]
for name,expected in m["sha256"].items():
    rel=PurePosixPath(name);p=root.joinpath(*rel.parts)
    if rel.is_absolute() or ".." in rel.parts or not p.resolve().is_relative_to(root) or not p.is_file() or any(x.is_symlink() or getattr(x,"is_junction",lambda:False)() for x in (p,*[a for a in p.parents if a!=root and a.is_relative_to(root)])):
        errors.append(name);continue
    if hashlib.sha256(p.read_bytes()).hexdigest()!=expected:errors.append(name)
print(json.dumps({"status":"PASS" if not errors else "FAILED","checked":len(m["sha256"]),"mismatches":errors},ensure_ascii=False));raise SystemExit(bool(errors))
