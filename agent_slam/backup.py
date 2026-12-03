"""Cold backup and portable restore of a stopped Agent SLAM data directory."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

from agent_runtime.common import require, RuntimeErrorA1
from agent_runtime.storage_paths import MARKER, StoragePaths, relative
from memory_v2.persistence import atomic, encoded, file_sha, sync_dir


SCHEMA='agent-slam-cold-backup-v1'
EXTRA=('trial.json','activation_state.json','stack_recovery.json')


@contextmanager
def stopped(root):
    """Hold the same ownership locks as the workbench, publisher and writers."""
    with ExitStack() as stack:
        locks=[root/'workbench/workbench.lock',root/'sim.lock']
        if (root/'sim').is_dir():locks.append(root/'sim/executor.lock')
        for folder in (root/'workbench/spaces').glob('*/publication'):
            locks.extend(folder/name for name in ('owner.lock','gate.lock'))
        locks.extend(root.rglob('.state/writer.lock'))
        for path in locks:
            require(path.parent.is_dir() and not path.is_symlink(),'INVALID_ARGUMENT')
            stream=stack.enter_context(path.open('a+b'))
            try:fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise RuntimeErrorA1('BACKUP_SOURCE_BUSY','stop the workbench and executor before backup')
        yield


def safe_tree(root):
    require(root.is_dir() and not root.is_symlink(),'INVALID_ARGUMENT')
    for path in root.rglob('*'):
        require(not path.is_symlink() and (path.is_file() or path.is_dir()),'INVALID_ARGUMENT','linked or special source')


def selected(path,root):
    rel=path.relative_to(root)
    if rel.parts[:2]==('workbench','run'):return False
    if path.name=='workbench.lock' and rel.parent==Path('workbench'):return False
    if path.name in ('owner.lock','gate.lock') and path.parent.name=='publication':return False
    if path.name=='writer.lock' and path.parent.name=='.state':return False
    if path.name.endswith('-shm') and path.with_name(path.name[:-4]).is_file():return False
    return True


def database_integrity(path):
    with path.open('rb') as source:header=source.read(16)
    if header!=b'SQLite format 3\0':return
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        require(db.execute('PRAGMA integrity_check').fetchone()[0]=='ok','RECOVERY_REQUIRED','database integrity')


def sources(root):
    storage=StoragePaths(root)
    roots={**storage.roots,str(root):'.'}
    assets={}
    files={}
    directories=set()
    for name in ('workbench','memory_seed','catalog'):
        folder=root/name
        if not folder.is_dir():continue
        for path in (folder,*folder.rglob('*')):
            if not selected(path,root):continue
            rel=path.relative_to(root).as_posix()
            if path.is_dir():directories.add(rel)
            else:files[rel]=path
    for name in (*EXTRA,'sim/effects.sqlite','sim/effects.sqlite-wal','sim/executor.json'):
        path=root/name
        if path.is_file():files[name]=path

    def include(value,relative_to=None):
        actual=storage.resolve(value,relative_to)
        require(actual.is_file() and not actual.is_symlink(),'BACKUP_ASSET_UNAVAILABLE')
        if actual.is_relative_to(root):name=actual.relative_to(root).as_posix()
        else:name='assets/'+hashlib.sha256(str(actual.parent).encode()).hexdigest()+'/'+actual.name
        relative(name)
        files[name]=actual
        original=Path(value)
        if original.is_absolute():assets[str(original)]=name
        return actual

    for old in storage.assets:include(old)
    manifests={str(path) for path in (root/'catalog').glob('*_manifest.json')}
    descriptions=list((root/'workbench/spaces').glob('*/publication/CURRENT.json'))
    descriptions.extend((root/'workbench/spaces').glob('*/publication/generations/*/bundle.json'))
    for path in descriptions:
        spec=json.loads(path.read_text(encoding='utf-8')).get('map',{})
        if spec.get('kind')=='recorded':manifests.add(spec['manifest'])
    for value in manifests:
        filename=include(value)
        manifest=json.loads(filename.read_text(encoding='utf-8'))
        for key in ('database','index','graph'):
            path=include(manifest[key],filename.parent)
            expected=manifest['database_sha256' if key=='database' else key+'_sha256']
            require(file_sha(path)==expected,'MAP_VERSION_MISMATCH','map asset differs from its manifest')
    return roots,assets,files,directories,sorted(manifests)


def validate_maps(payload,roots,assets,manifests):
    from agent_lifecycle.bridge import load_provider
    storage=StoragePaths()
    storage.root=payload.resolve();storage.roots=roots;storage.assets=assets
    for filename in manifests:load_provider(filename,storage)


def stage_for(destination):
    destination=Path(destination).absolute()
    require(not destination.exists() and not destination.is_symlink(),'NAME_CONFLICT')
    destination.parent.mkdir(parents=True,exist_ok=True)
    stage=destination.with_name(destination.name+'.pending-'+uuid.uuid4().hex)
    stage.mkdir(mode=0o700)
    return destination,stage


def create(root,destination,max_bytes=5*1024**3):
    root=Path(root).absolute()
    destination=Path(destination).absolute()
    require(not root.is_symlink() and (root/'workbench/workbench.sqlite').is_file(),'INVALID_ARGUMENT')
    require(not destination.resolve().is_relative_to(root.resolve()),'INVALID_ARGUMENT','backup must be outside source')
    safe_tree(root)
    root=root.resolve()
    with stopped(root):
        roots,assets,files,directories,manifests=sources(root)
        require(sum(path.stat().st_size for path in files.values())<=max_bytes,'QUOTA_EXCEEDED')
        destination,stage=stage_for(destination)
        try:
            payload=stage/'data';payload.mkdir(mode=0o700)
            for name in sorted(directories):(payload/name).mkdir(parents=True,exist_ok=True)
            records={}
            for name,source in sorted(files.items()):
                target=payload/name;target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source,target);target.chmod(0o600)
                with target.open('rb') as stream:os.fsync(stream.fileno())
                records[name]={'bytes':target.stat().st_size,'sha256':file_sha(target)}
            for name in records:
                if name.endswith('.sqlite'):database_integrity(payload/name)
            validate_maps(payload,roots,assets,manifests)
            manifest={'schema':SCHEMA,'backup_id':str(uuid.uuid4()),'created_ns':str(time.time_ns()),
                'source_root':str(root),'roots':roots,'assets':assets,'map_manifests':manifests,
                'directories':sorted(directories),'files':records,
                'capture_mode':'COLD_COPY_WITH_WRITER_LOCKS_AND_WAL','navigation_health_included':False}
            atomic(stage/'BACKUP.json',encoded(manifest))
            for folder in sorted((p for p in payload.rglob('*') if p.is_dir()),key=lambda p:len(p.parts),reverse=True):sync_dir(folder)
            sync_dir(payload);sync_dir(stage)
            require(not destination.exists(),'NAME_CONFLICT')
            os.rename(stage,destination);sync_dir(destination.parent)
            return {'backup_id':manifest['backup_id'],'files':len(records),'bytes':sum(v['bytes'] for v in records.values())}
        except BaseException:
            # Retain the incomplete copy for diagnosis; it has no published destination.
            raise


def verify(source,max_bytes=5*1024**3):
    source=Path(source).absolute()
    require(not source.is_symlink(),'INVALID_ARGUMENT')
    safe_tree(source)
    manifest=json.loads((source/'BACKUP.json').read_text(encoding='utf-8'))
    require(manifest.get('schema')==SCHEMA and isinstance(manifest.get('files'),dict),'RECOVERY_REQUIRED')
    payload=source/'data'
    total=0
    for name,row in manifest['files'].items():
        path=payload/str(relative(name))
        require(path.is_file() and path.resolve().is_relative_to(payload.resolve()),'RECOVERY_REQUIRED')
        total+=path.stat().st_size
        require(total<=max_bytes,'QUOTA_EXCEEDED')
        require(path.stat().st_size==row['bytes'] and file_sha(path)==row['sha256'],'RECOVERY_REQUIRED','backup hash mismatch')
    for name in manifest['directories']:relative(name)
    for key in ('roots','assets'):
        require(isinstance(manifest.get(key),dict),'RECOVERY_REQUIRED')
        for original,name in manifest[key].items():
            require(isinstance(original,str) and Path(original).is_absolute(),'RECOVERY_REQUIRED')
            relative(name)
            if key=='assets':require(name in manifest['files'],'RECOVERY_REQUIRED')
    validate_maps(payload,manifest['roots'],manifest['assets'],manifest['map_manifests'])
    return manifest


def restore(source,destination,max_bytes=5*1024**3):
    source=Path(source).resolve();destination=Path(destination).absolute()
    require(not destination.resolve().is_relative_to(source),'INVALID_ARGUMENT')
    manifest=verify(source,max_bytes)
    destination,stage=stage_for(destination)
    for name in manifest['directories']:(stage/name).mkdir(parents=True,exist_ok=True)
    for name in manifest['files']:
        target=stage/name;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source/'data'/name,target);target.chmod(0o600)
        with target.open('rb') as stream:os.fsync(stream.fileno())
    metadata={'schema':'agent-slam-restored-storage-v1','backup_id':manifest['backup_id'],
              'roots':manifest['roots'],'assets':manifest['assets']}
    atomic(stage/MARKER,encoded(metadata))
    # No captured heartbeat, grid or connection capability is restored.
    # Normal startup owns recovery and invalidates the old user-turn capabilities.
    for name in manifest['files']:
        if name.endswith('.sqlite'):database_integrity(stage/name)
    for folder in sorted((p for p in stage.rglob('*') if p.is_dir()),key=lambda p:len(p.parts),reverse=True):sync_dir(folder)
    sync_dir(stage)
    require(not destination.exists(),'NAME_CONFLICT')
    os.rename(stage,destination);sync_dir(destination.parent)
    return {'backup_id':manifest['backup_id'],'destination':str(destination),'navigation_ready':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='operation',required=True)
    for name in ('create','restore'):
        command=commands.add_parser(name)
        command.add_argument('--source',type=Path,required=True)
        command.add_argument('--destination',type=Path,required=True)
        command.add_argument('--max-bytes',type=int,default=5*1024**3)
    command=commands.add_parser('verify');command.add_argument('--source',type=Path,required=True)
    args=parser.parse_args()
    try:
        if args.operation=='verify':
            value=verify(args.source);result={'backup_id':value['backup_id'],'files':len(value['files']),'verified':True}
        else:result=globals()[args.operation](args.source,args.destination,args.max_bytes)
        print(json.dumps(result,ensure_ascii=False))
    except (RuntimeErrorA1,OSError,ValueError,KeyError) as error:
        parser.exit(1,json.dumps({'error':getattr(error,'code',type(error).__name__),'message':str(error)},ensure_ascii=False)+'\n')


if __name__=='__main__':main()
