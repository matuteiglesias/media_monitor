"""Reconcile a verified NFS archive into the existing GCS canonical namespace.

Defaults to read-only. Apply requires an explicit flag and an unchanged-object CAS.
Exact pre-change mutable objects are backed up before any replacement.
"""
import argparse, collections, concurrent.futures, hashlib, io, json, subprocess, tarfile
from google.cloud import storage
from google.oauth2.credentials import Credentials
from google.api_core.exceptions import NotFound
from apps.media_watch.store import _validate, SCHEMA_DIR
from jsonschema import Draft202012Validator, FormatChecker
from functools import lru_cache

BUCKET="media-monitor-tool-youtube-sidecar"
PREFIX="youtube/v1/"
def canonical(x): return (json.dumps(x, ensure_ascii=False, sort_keys=True, indent=2)+"\n").encode()
def digest(b): return hashlib.sha256(b).hexdigest()
@lru_cache(maxsize=None)
def validator_for(schema_name):
    path=SCHEMA_DIR/(schema_name+".json")
    if not path.exists(): return None
    return Draft202012Validator(json.loads(path.read_text()),format_checker=FormatChecker())

def validate_record(x):
    v=validator_for(x["schema_name"])
    if v: v.validate(x); return
    if x["schema_name"]=="media_source_state.m1.v1":
        required={"source_id","channel_id","channel_title","item_count","last_attempt_at","health"}
        if not required <= x.keys() or not isinstance(x["item_count"],int) or not x["channel_id"]: raise ValueError("invalid source state")
        return
    raise ValueError("unknown schema: "+x["schema_name"])

def read_backup(bucket, name):
    raw=bucket.blob(name).download_as_bytes()
    out={}
    with tarfile.open(fileobj=io.BytesIO(raw),mode="r:gz") as t:
        m=json.load(t.extractfile("MIGRATION_MANIFEST.json"))
        for k,v in m["files"].items():
            data=t.extractfile(k).read()
            assert digest(data)==v["sha256"] and len(data)==v["bytes"], k
            if k.endswith(".json"):
                x=json.loads(data)
                validate_record(x)
                out[k]=data
    return out,digest(raw)

def choose(key, n, g, source_channels):
    if n==g: return g,"identical"
    x=json.loads(n); y=json.loads(g)
    if x==y: return g,"equivalent_json"
    if key.startswith("snapshots/"):
        if {k:v for k,v in x.items() if k!="observed_at"}=={k:v for k,v in y.items() if k!="observed_at"}:
            return g,"same_snapshot_earlier_observation_preserved_in_backup"
        raise ValueError("immutable snapshot conflict")
    if key.startswith("items/"):
        if x["item_uid"]!=y["item_uid"]: raise ValueError("item identity conflict")
        a,b=source_channels.get(x["source_id"]),source_channels.get(y["source_id"])
        if not a or not b or a!=b: raise ValueError("source channel mismatch")
        newer=x if x["last_seen"]>y["last_seen"] else y
        out=dict(newer)
        out["source_id"]=y["source_id"]  # retain existing governed source on overlapping channel
        out["first_seen"]=min(x["first_seen"],y["first_seen"])
        out["last_seen"]=max(x["last_seen"],y["last_seen"])
        validate_record(out)
        return (g if out==y else canonical(out)),"merge_item"
    if key.startswith("sources/"):
        if x["source_id"]!=y["source_id"] or x["channel_id"]!=y["channel_id"]:
            raise ValueError("source identity conflict")
        out=dict(x if x["last_attempt_at"]>y["last_attempt_at"] else y)
        for field in ("last_success_at","latest_published_at"):
            vals=[z.get(field) for z in (x,y) if z.get(field)]
            out[field]=max(vals) if vals else None
        validate_record(out)
        return (g if out==y else canonical(out)),"merge_source"
    raise ValueError("unresolved conflict")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--backup", required=True)
    p.add_argument("--apply",action="store_true")
    p.add_argument("--baseline",help="Previously fully migrated NFS backup; only assess changed records")
    p.add_argument("--stage",action="store_true")
    args=p.parse_args()
    token=subprocess.check_output(["gcloud","auth","print-access-token"],text=True).strip()
    client=storage.Client(project="media-monitor-tool",credentials=Credentials(token))
    bucket=client.bucket(BUCKET)
    nfs,sha=read_backup(bucket,args.backup)
    if args.stage:
        # Small isolated corpus: all NFS summaries, their items/snapshots, and source records.
        item_uids={json.loads(v)["item_uid"] for k,v in nfs.items() if k.startswith("summaries/")}
        selected={k:v for k,v in nfs.items() if k.startswith("sources/") or json.loads(v).get("item_uid") in item_uids}
        prefix="migration-staging/20261218/"
        from google.api_core.exceptions import PreconditionFailed
        for k,v in selected.items():
            b=bucket.blob(prefix+k)
            try: b.upload_from_string(v,content_type="application/json",if_generation_match=0)
            except PreconditionFailed:
                if b.download_as_bytes()!=v: raise
        print(json.dumps({"stage_count":len(selected),"summary_items":sorted(item_uids),"prefix":prefix}));return
    source_channels={json.loads(v)["source_id"]:json.loads(v)["channel_id"] for k,v in nfs.items() if k.startswith("sources/")}
    for b in client.list_blobs(bucket,prefix=PREFIX+"sources/"):
        x=json.loads(b.download_as_bytes()); source_channels[x["source_id"]]=x["channel_id"]
    if args.baseline:
        baseline,baseline_sha=read_backup(bucket,args.baseline)
        removed=set(baseline)-set(nfs)
        if removed: print("Retaining deleted-from-NFS historical records:",len(removed),flush=True)
        changed={k:v for k,v in nfs.items() if baseline.get(k)!=v}
        print(json.dumps({"baseline_sha256":baseline_sha,"delta_records":len(changed),"retained_records":len(nfs)-len(changed)}),flush=True)
        nfs=changed
    def assess(kv):
        k,n=kv
        b=bucket.get_blob(PREFIX+k)
        if b is None: return k,"create",n,0,None
        gen=int(b.generation)
        if b.md5_hash:
            import base64
            if base64.b64encode(hashlib.md5(n).digest()).decode()==b.md5_hash:
                return k,"identical",None,gen,None
        g=b.download_as_bytes(if_generation_match=gen)
        result,why=choose(k,n,g,source_channels)
        if result==g: return k,why,None,gen,None
        return k,why,result,gen,g
    plan=[];errors=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        future={pool.submit(assess,kv):kv[0] for kv in nfs.items()}
        for f in concurrent.futures.as_completed(future):
            try: plan.append(f.result())
            except Exception as exc: errors.append((future[f],type(exc).__name__,str(exc)))
    print(json.dumps({"backup_sha256":sha,"nfs_json":len(nfs),"dispositions":dict(collections.Counter(x[1] for x in plan)),"writes":sum(x[2] is not None for x in plan),"errors":len(errors),"error_examples":errors[:12]}),flush=True)
    if errors: raise SystemExit(2)
    if not args.apply: return
    replacements=[x for x in plan if x[4] is not None]
    receipt={"source_backup":args.backup,"source_sha256":sha,"changes":[{"key":x[0],"generation":x[3],"action":x[1],"new_sha256":digest(x[2]),"prior_json":json.loads(x[4]) if x[4] else None} for x in plan if x[2] is not None]}
    encoded=canonical(receipt); receipt_name="migration-backup/20261218/merge-plan-"+digest(encoded)[:16]+".json"
    bucket.blob(receipt_name).upload_from_string(encoded,content_type="application/json",if_generation_match=0)
    print("pre-change receipt",receipt_name,flush=True)
    def write(row):
        k,why,new,gen,old=row
        if new is None: return
        b=bucket.blob(PREFIX+k)
        b.upload_from_string(new,content_type="application/json",if_generation_match=gen)
        if b.download_as_bytes()!=new: raise RuntimeError("write parity failure")
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(write,[x for x in plan if x[2] is not None]))
    print(json.dumps({"verified_writes":sum(x[2] is not None for x in plan),"replacements":len(replacements),"receipt":receipt_name}),flush=True)

if __name__=="__main__": main()
