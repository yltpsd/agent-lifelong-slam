"""Resolve restored storage paths without rewriting business or audit records."""
import json
from pathlib import Path, PurePosixPath

from .common import require


MARKER='.agent_slam_restore.json'


def relative(value):
    require(isinstance(value,str) and bool(value) and '\\' not in value and ':' not in value,'INVALID_ARGUMENT')
    path=PurePosixPath(value)
    require(not path.is_absolute() and '..' not in path.parts,'INVALID_ARGUMENT')
    return path


class StoragePaths:
    def __init__(self,location=None):
        self.root=None
        self.roots={}
        self.assets={}
        if location is None:return
        location=Path(location).absolute()
        for parent in (location,*location.parents):
            marker=parent/MARKER
            if not marker.is_file():continue
            require(not marker.is_symlink(),'INVALID_ARGUMENT')
            value=json.loads(marker.read_text(encoding='utf-8'))
            require(value.get('schema')=='agent-slam-restored-storage-v1','RECOVERY_REQUIRED')
            self.root=parent.resolve()
            for key in ('roots','assets'):
                entries=value.get(key)
                require(isinstance(entries,dict),'RECOVERY_REQUIRED')
                for source,target in entries.items():
                    require(isinstance(source,str) and Path(source).is_absolute(),'RECOVERY_REQUIRED')
                    relative(target)
                setattr(self,key,entries)
            break

    def local(self,name):
        path=self.root/str(relative(name))
        require(path.resolve().is_relative_to(self.root),'RECOVERY_REQUIRED')
        return path

    def resolve(self,value,relative_to=None):
        path=Path(value)
        if not path.is_absolute():path=Path(relative_to or Path.cwd())/path
        path=path.absolute()
        if self.root is None:return path.resolve()
        if path.is_relative_to(self.root):
            require(path.resolve().is_relative_to(self.root),'RECOVERY_REQUIRED')
            return path
        if str(path) in self.assets:return self.local(self.assets[str(path)])
        for source,target in sorted(self.roots.items(),key=lambda item:len(item[0]),reverse=True):
            if path.is_relative_to(Path(source)):
                return self.local(str(relative(target)/path.relative_to(source)))
        require(False,'RESTORE_ASSET_UNAVAILABLE','restored storage must not read an untracked original path')
