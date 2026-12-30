"""I6.4.3 application-level review closure. No new model call or MCP/SQL execution.
The analyst supplies the exact final answer and its dispositions; receipts are not
a semantic verifier, authorization, signature, or proof of answer delivery."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import re
from typing import Annotated, Literal
from pydantic import Field, model_validator
from review_handoff import ROOT, Strict, Draft, Review, HandoffError, prepare, validate_review, canonical, VERSION as REVIEW_VERSION, MAX_INPUT
from review_knowledge import Request

VERSION="I6.4.3-1.0"
RECORDS=ROOT/"review_receipts"
MAX_FILE=512*1024
Ref=Annotated[str,Field(min_length=1,max_length=300)]
class Decision(Strict):
    findingIndex: int=Field(ge=1,le=6)
    action: Literal["APPLIED","REMOVED","QUALIFIED","RETAINED"]
    reason: Annotated[str,Field(min_length=1,max_length=1800)]
    finalExcerpt: Annotated[str,Field(max_length=1800)]=""
    evidenceRefs: list[Ref]=Field(default_factory=list,max_length=6)
    @model_validator(mode="after")
    def check(self):
        if not self.reason.strip():raise ValueError("Decision reason required")
        if self.action=="REMOVED":
            if self.finalExcerpt:raise ValueError("Removed claim has no final excerpt")
        elif not self.finalExcerpt.strip():raise ValueError("Final excerpt required")
        return self

class Final(Strict):
    finalAnswer: Annotated[str,Field(min_length=1,max_length=40000)]
    decisions: list[Decision]=Field(default_factory=list,max_length=6)

def digest(obj):
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()

def read_json(path,limit=MAX_FILE):
    with Path(path).open("rb") as f:
        data=f.read(limit+1)
    if len(data)>limit:raise HandoffError("INPUT_LIMIT_EXCEEDED")
    return json.loads(data.decode("utf-8-sig"))

def check_report(packet,report):
    if not isinstance(report,dict) or report.get("status")!="REVIEW_RETURNED":
        raise HandoffError("Only a completed review can be finalized")
    if report.get("protocolVersion")!=REVIEW_VERSION or report.get("draftHash")!=packet["draftHash"]:
        raise HandoffError("Review protocol or draft mismatch")
    if report.get("validationKnowledgeHash")!=packet["validationKnowledgeHash"]:
        raise HandoffError("Validation knowledge changed after review")
    for flag in ("independentEvidenceVerified","finalAnswerVerified","executionAuthorized","businessRowsAccessed"):
        if report.get(flag) is not False:raise HandoffError("Invalid review boundary")
    extra=report.get("targetedKnowledge",[])
    if not isinstance(extra,list) or len(extra)>4:raise HandoffError("Invalid targeted evidence")
    seen=set()
    for item in extra:
        if not isinstance(item,dict) or set(item)!={"reference","request","status","entries","truncated","scope"}:
            raise HandoffError("Invalid targeted evidence shape")
        ref=item["reference"]
        data={k:v for k,v in item.items() if k!="reference"}
        if ref!="review-knowledge:"+digest(data) or ref in seen:
            raise HandoffError("Targeted evidence hash mismatch")
        if item["status"] not in ("FOUND","INSUFFICIENT_EVIDENCE") or item["scope"]!="CURRENT_REGISTERED_ONTOLOGY_ONLY":
            raise HandoffError("Invalid evidence scope")
        if not isinstance(item["entries"],list) or not isinstance(item["truncated"],bool):
            raise HandoffError("Invalid targeted evidence fields")
        req=Request.model_validate(item["request"])
        if req.excerpt not in packet["draft"]["draft"]:raise HandoffError("Targeted evidence from another draft")
        seen.add(ref)
    if report.get("targetedKnowledgeRead") is not any(x["status"]=="FOUND" for x in extra):
        raise HandoffError("Inconsistent targeted knowledge flag")
    scope="DRAFT_AND_TARGETED_REGISTERED_KNOWLEDGE" if extra else "DRAFT_AND_PROVIDED_SUMMARIES_ONLY"
    if report.get("reviewScope")!=scope:raise HandoffError("Inconsistent review scope")
    checked=dict(packet,targetedKnowledge=extra)
    return validate_review(checked,report["review"])

def close(draft,report,final,*,catalog=None):
    packet=prepare(draft,catalog)
    report=check_report(packet,report)
    draft=Draft.model_validate(draft)
    final=Final.model_validate(final)
    review=Review.model_validate(report["review"])
    if not final.finalAnswer.strip():raise HandoffError("Empty final answer")
    if review.verdict=="PASS" and final.finalAnswer!=draft.draft:
        raise HandoffError("PASS uses the reviewed draft unchanged")
    by_index={d.findingIndex:d for d in final.decisions}
    if len(by_index)!=len(final.decisions) or set(by_index)!=set(range(1,len(review.findings)+1)):
        raise HandoffError("Every finding needs exactly one disposition")
    all_refs={x.reference for x in draft.evidence}|{x["reference"] for x in report["targetedKnowledge"]}
    used=set()
    decisions=[]
    for i,f in enumerate(review.findings,1):
        d=by_index[i]
        if not set(d.evidenceRefs)<=all_refs:raise HandoffError("Unknown disposition evidence")
        if d.action=="REMOVED":
            if not f.excerpt or f.excerpt in final.finalAnswer:raise HandoffError("Removal not reflected in final answer")
        elif d.finalExcerpt not in final.finalAnswer:raise HandoffError("Final excerpt absent from answer")
        if d.action in ("APPLIED","QUALIFIED") and final.finalAnswer==draft.draft:
            raise HandoffError("Claimed revision did not change answer")
        if f.severity=="HIGH" and f.assessment=="CONTRADICTION":
            if d.action=="RETAINED":raise HandoffError("High contradiction must be resolved or qualified")
            if d.action=="APPLIED" and f.excerpt and f.excerpt in final.finalAnswer:
                raise HandoffError("Contradictory excerpt still in final answer")
        used.update(d.evidenceRefs);used.update(f.evidenceRefs)
        decisions.append({"findingIndex":i,"finding":f.model_dump(mode="json"),"disposition":d.model_dump(mode="json")})
    # Store only relevant review evidence and changes, not a second answer or entire G3 archive.
    body={"protocolVersion":VERSION,"status":"CLOSURE_RECORDED","draftHash":packet["draftHash"],
          "reviewHash":digest(report),"finalAnswerHash":hashlib.sha256(final.finalAnswer.encode("utf-8")).hexdigest(),
          "analysisId":draft.analysisId,"analysisRevision":draft.analysisRevision,
          "validationKnowledgeHash":report["validationKnowledgeHash"],"reviewVerdict":review.verdict,
          "reviewScope":report["reviewScope"],"dispositions":decisions,"reviewLimitations":review.limitations,
          "citedSummaries":[x.model_dump(mode="json") for x in draft.evidence if x.reference in used],
          "citedTargetedKnowledge":[x for x in report["targetedKnowledge"] if x["reference"] in used],
          "semanticRevisionVerified":False,"finalAnswerVerified":False,"answerDeliveredVerified":False,
          "executionAuthorized":False}
    return {"reviewId":"review-closure:"+digest(body),**body}

def record_path(review_id,records):
    if not isinstance(review_id,str) or not re.fullmatch(r"review-closure:[a-f0-9]{64}",review_id):
        raise HandoffError("Exact review closure ID required")
    return Path(records)/(review_id.split(":")[1]+".json")

def trace(review_id,records=RECORDS):
    path=record_path(review_id,records)
    if path.is_symlink():raise HandoffError("Invalid receipt path")
    data=read_json(path)
    if not isinstance(data,dict) or data.get("reviewId")!=review_id or review_id!="review-closure:"+digest({k:v for k,v in data.items() if k!="reviewId"}):
        raise HandoffError("Receipt integrity mismatch")
    if data.get("protocolVersion")!=VERSION:raise HandoffError("Unsupported receipt version")
    return data

def save(receipt,records=RECORDS):
    path=record_path(receipt["reviewId"],records)
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.parent.is_symlink() or getattr(path.parent,"is_junction",lambda:False)():
        raise HandoffError("Receipt directory cannot be a redirect")
    # Exclusive creation; same exact receipt is idempotent.
    raw=json.dumps(receipt,ensure_ascii=False,indent=2)
    if len(raw.encode("utf8"))>MAX_FILE:raise HandoffError("Receipt exceeds budget")
    try:
        with path.open("x",encoding="utf-8",newline="\n") as f:f.write(raw)
    except FileExistsError:
        if trace(receipt["reviewId"],records)!=receipt:raise HandoffError("Existing receipt mismatch")
    return path

def find_analysis(analysis_id,revision,records=RECORDS):
    if not analysis_id.strip() or revision<1:raise HandoffError("Exact analysis ID and revision required")
    matches=[]
    for path in sorted(Path(records).glob("*.json")):
        if not re.fullmatch(r"[a-f0-9]{64}",path.stem):continue
        row=trace("review-closure:"+path.stem,records)
        if (row["analysisId"],row["analysisRevision"])==(analysis_id,revision):
            matches.append({k:row[k] for k in ("reviewId","reviewVerdict","finalAnswerHash")})
            if len(matches)==21:break
    return {"matches":matches[:20],"truncated":len(matches)>20,"selectionRequired":len(matches)>1}

def main():
    parser=argparse.ArgumentParser(description="Record analyst's applied corrections or trace exact historical review")
    modes=parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--draft",type=Path)
    modes.add_argument("--trace")
    modes.add_argument("--find-analysis")
    parser.add_argument("--review",type=Path)
    parser.add_argument("--final",type=Path)
    parser.add_argument("--revision",type=int)
    args=parser.parse_args()
    try:
        if args.draft:
            if not args.review or not args.final or args.revision is not None:raise HandoffError("Draft, review and final JSON required")
            rec=close(read_json(args.draft,MAX_INPUT),read_json(args.review),read_json(args.final))
            save(rec)
            result={k:rec[k] for k in ("protocolVersion","status","reviewId","reviewVerdict","finalAnswerHash","semanticRevisionVerified","finalAnswerVerified","executionAuthorized")}
        elif args.trace:
            if args.review or args.final or args.revision is not None:raise HandoffError("Trace accepts exact review ID only")
            result=trace(args.trace)
        else:
            if args.review or args.final or args.revision is None:raise HandoffError("Find requires exact analysis revision")
            result=find_analysis(args.find_analysis,args.revision)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except (OSError,ValueError,TypeError,KeyError) as exc:
        print(json.dumps({"protocolVersion":VERSION,"status":"CLOSURE_UNAVAILABLE","reason":str(exc) if isinstance(exc,HandoffError) else "INVALID_INPUT_OR_RECORD","finalAnswerVerified":False,"executionAuthorized":False},ensure_ascii=False))
        return 2
if __name__=="__main__":
    raise SystemExit(main())
