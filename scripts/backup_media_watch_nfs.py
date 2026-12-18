"""Run in a one-off Cloud Run job with a read-only NFS mount."""
import pathlib,os,io,tarfile,hashlib,json,datetime
from google.cloud import storage
root=pathlib.Path('/mnt/media-watch')
bucket=storage.Client(project='media-monitor-tool').bucket('media-monitor-tool-youtube-sidecar')
prefix='migration-backup/20261218/'
archive=io.BytesIO(); manifest={}; t0=datetime.datetime.now(datetime.timezone.utc).isoformat()
def err(e): raise e
with tarfile.open(fileobj=archive,mode='w:gz') as tar:
    for dirname,dirs,files in os.walk(root,onerror=err):
        dirs[:]=[d for d in dirs if not (pathlib.Path(dirname)==root and d=='lost+found')]
        for fn in sorted(files):
            p=pathlib.Path(dirname)/fn
            if not p.is_file() or p.is_symlink(): continue
            k=p.relative_to(root).as_posix()
            before=p.stat(); data=p.read_bytes(); after=p.stat()
            if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns): raise RuntimeError('file changed during backup: '+k)
            manifest[k]={'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}
            info=tarfile.TarInfo(k);info.size=len(data);info.mtime=int(before.st_mtime);info.mode=0o640
            tar.addfile(info,io.BytesIO(data))
    m=json.dumps({'started_at':t0,'completed_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'files':manifest,'consistency':'read-only traversal; quiescence verified externally'},sort_keys=True).encode()
    info=tarfile.TarInfo('MIGRATION_MANIFEST.json');info.size=len(m);tar.addfile(info,io.BytesIO(m))
data=archive.getvalue()
with tarfile.open(fileobj=io.BytesIO(data),mode='r:gz') as t:
    for k,meta in manifest.items(): assert hashlib.sha256(t.extractfile(k).read()).hexdigest()==meta['sha256']
sha=hashlib.sha256(data).hexdigest(); name=prefix+'nfs-final-'+sha[:16]+'.tar.gz'
b=bucket.blob(name);b.metadata={'sha256':sha,'source':'media-watch-nfs-dev'}
b.upload_from_string(data,content_type='application/gzip',if_generation_match=0)
assert hashlib.sha256(b.download_as_bytes()).hexdigest()==sha
print(json.dumps({'backup_uri':'gs://'+bucket.name+'/'+name,'sha256':sha,'files':len(manifest),'archive_bytes':len(data),'verified_download':True}),flush=True)
