"""File-authoritative redo journal. Upstream egs remains unmodified.

Only PREPARED transactions may repair torn tails. A committed mismatch fails closed.
Windows file fsync is exercised; directory flush/power-loss guarantees require P5.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import threading
from egs.store import norm
from .errors import MemoryErrorV2, require


def encoded(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1024*1024), b''): h.update(b)
    return h.hexdigest()


def sync_dir(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)


def atomic(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.pending')
    with tmp.open('wb') as f:
        f.write(data); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path); sync_dir(path.parent)


class Journal:
    def __init__(self, root, fault=None):
        self.root = Path(root).absolute()
        require(not self.root.is_symlink(), 'SCHEMA_CONFLICT', 'symlink root')
        self.root.mkdir(parents=True, exist_ok=True)
        self.fault = fault or (lambda stage: None)
        self.mutex = threading.RLock()
        self.path('.state').mkdir(exist_ok=True)
        self.lock = open(self.path('.state/writer.lock'), 'a+b')
        self.lock.seek(0); self.lock.write(b'0'); self.lock.flush(); self.lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close(); raise MemoryErrorV2('WRITER_BUSY')
        self.results, self.integrity, self.revision = {}, {}, 0
        try: self.recover()
        except BaseException:
            self.close(); raise

    def close(self):
        if not self.lock.closed:
            if os.name == 'nt':
                import msvcrt
                self.lock.seek(0); msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
            self.lock.close()

    def path(self, rel):
        try: rel = norm(rel)
        except Exception as e: raise MemoryErrorV2('SCHEMA_CONFLICT', str(e)) from e
        require(':' not in rel and '\\' not in rel, 'SCHEMA_CONFLICT', 'invalid path')
        p = self.root / rel
        require(p.absolute().is_relative_to(self.root), 'SCHEMA_CONFLICT', 'path escape')
        for parent in [p, *p.parents]:
            require(not parent.is_symlink() and not (hasattr(parent,'is_junction') and parent.is_junction()),
                    'SCHEMA_CONFLICT', 'symlink/junction refused')
            if parent == self.root: break
        return p

    def _record(self, row):
        with self.path('.state/operations.jsonl').open('ab') as f:
            f.write(encoded(row)+b'\n'); f.flush(); os.fsync(f.fileno())
        sync_dir(self.path('.state'))

    def _apply(self, plan):
        for src, dst in plan.get('moves', []):
            old, new = self.path(src), self.path(dst)
            if old.exists():
                require(not new.exists(), 'RECOVERY_REQUIRED', 'move destination conflict')
                new.parent.mkdir(parents=True, exist_ok=True); os.replace(old, new)
                sync_dir(old.parent); sync_dir(new.parent)
            else: require(new.is_dir(), 'RECOVERY_REQUIRED', 'missing move endpoints')
        for rel, item in plan.get('writes', {}).items():
            p = self.path(rel); data = base64.b64decode(item['data'], validate=True)
            require(sha(data) == item['after'], 'RECOVERY_REQUIRED', 'journal payload hash')
            current = file_sha(p) if p.exists() else None
            if current == item['after']: continue
            require(current == item['before'], 'RECOVERY_REQUIRED', 'unexpected file edit: '+rel)
            atomic(p, data)
            if '/attachments/' in rel: self.fault('attachment_installed')
            if rel == '.state/anchors.json': self.fault('binding_installed')
        for rel, item in plan.get('appends', {}).items():
            p = self.path(rel); data = base64.b64decode(item['data'], validate=True)
            p.parent.mkdir(parents=True, exist_ok=True)
            size = p.stat().st_size if p.exists() else 0
            require(size >= item['before_size'], 'RECOVERY_REQUIRED', 'committed prefix truncated')
            h = hashlib.sha256()
            if p.exists():
                with p.open('rb') as f:
                    remaining = item['before_size']
                    while remaining:
                        b=f.read(min(1024*1024,remaining)); h.update(b); remaining-=len(b)
                    tail=f.read()
                require(h.hexdigest() == item['before'], 'RECOVERY_REQUIRED', 'committed prefix damaged')
                require(data.startswith(tail) or tail == data, 'RECOVERY_REQUIRED', 'unexpected tail')
                if tail == data: continue
            with p.open('r+b' if p.exists() else 'w+b') as f:
                f.truncate(item['before_size']); f.seek(item['before_size'])
                half = max(1, len(data)//2); f.write(data[:half]); f.flush(); os.fsync(f.fileno())
                self.fault('log_half')
                f.write(data[half:]); f.flush(); os.fsync(f.fileno())
            sync_dir(p.parent)
        self.fault('files_installed')

    def _accept(self, plan):
        for src, dst in plan.get('moves', []):
            for rel in list(self.integrity):
                if rel == src or rel.startswith(src+'/'):
                    self.integrity[dst+rel[len(src):]] = self.integrity.pop(rel)
        for rel, item in plan.get('writes', {}).items(): self.integrity[rel] = item['after']
        for rel, item in plan.get('appends', {}).items(): self.integrity[rel] = item['after']
        self.revision = plan['revision']
        self.results[plan['request_id']] = {'hash':plan['request_hash'], 'result':plan['result']}

    def recover(self):
        log = self.path('.state/operations.jsonl'); pending = None
        if log.exists():
            with log.open('rb') as f:
                while line := f.readline():
                    try: row = json.loads(line)
                    except (ValueError, UnicodeDecodeError) as e:
                        raise MemoryErrorV2('RECOVERY_REQUIRED','operation journal damaged') from e
                    if row.get('phase') == 'PREPARED':
                        require(pending is None, 'RECOVERY_REQUIRED', 'overlapping operations')
                        pending = row['plan']
                        require(pending['revision'] == self.revision+1, 'RECOVERY_REQUIRED','revision gap')
                    elif row.get('phase') == 'COMMITTED':
                        require(pending and row['request_id'] == pending['request_id']
                                and row['plan_hash'] == sha(encoded(pending)), 'RECOVERY_REQUIRED','commit mismatch')
                        self._accept(pending); pending = None
                    else: raise MemoryErrorV2('RECOVERY_REQUIRED','unknown journal phase')
        if pending:
            self._apply(pending)
            self._record({'phase':'COMMITTED','request_id':pending['request_id'],'plan_hash':sha(encoded(pending))})
            self._accept(pending)
        head = self.path('.state/head.json')
        if head.exists():
            require(json.loads(head.read_text())['revision'] <= self.revision, 'RECOVERY_REQUIRED','journal truncated')
        for rel, expected in self.integrity.items():
            if rel in ('.state/entity_index.json','index.tsv'): continue
            p = self.path(rel)
            require(p.is_file() and file_sha(p) == expected, 'RECOVERY_REQUIRED','committed file damaged: '+rel)
        atomic(head, encoded({'revision':self.revision}))

    def commit(self, request_id, request_hash, result, writes=None, appends=None, moves=None):
        moves = moves or []
        def original(rel):
            for src,dst in moves:
                if rel == dst or rel.startswith(dst+'/'): return src+rel[len(dst):]
            return rel
        plan={'revision':self.revision+1,'request_id':request_id,'request_hash':request_hash,
              'result':result,'moves':moves,'writes':{},'appends':{}}
        for rel, data in (writes or {}).items():
            p=self.path(original(rel))
            if original(rel) in self.integrity and original(rel) not in ('.state/entity_index.json','index.tsv'):
                require(p.is_file() and file_sha(p)==self.integrity[original(rel)], 'RECOVERY_REQUIRED','external edit: '+rel)
            plan['writes'][rel]={'before':file_sha(p) if p.exists() else None,
                                'after':sha(data),'data':base64.b64encode(data).decode()}
        for rel,data in (appends or {}).items():
            p=self.path(original(rel)); h=hashlib.sha256(); n=0
            if p.exists():
                with p.open('rb') as f:
                    for b in iter(lambda:f.read(1024*1024),b''): h.update(b); n+=len(b)
            before=h.hexdigest()
            if original(rel) in self.integrity:
                require(before==self.integrity[original(rel)],'RECOVERY_REQUIRED','external log edit: '+rel)
            h.update(data)
            plan['appends'][rel]={'before_size':n,'before':before,'after':h.hexdigest(),
                                 'data':base64.b64encode(data).decode()}
        self.fault('before_prepared')
        self._record({'phase':'PREPARED','plan':plan}); self.fault('prepared')
        self._apply(plan)
        self._record({'phase':'COMMITTED','request_id':request_id,'plan_hash':sha(encoded(plan))})
        self.fault('committed')
        self._accept(plan)
        atomic(self.path('.state/head.json'),encoded({'revision':self.revision}))
        self.fault('head_written')
        return result
