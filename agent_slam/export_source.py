"""Export an allowlisted source candidate without local runs or credentials."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil


ROOT=Path(__file__).resolve().parents[1]


def write(path,text):
    path.write_text(text,encoding='utf-8',newline='\n')


MODULES={
    'agent_runtime':('__init__.py','__main__.py','common.py','runtime.py','simulation.py','storage_paths.py','agent_api.schema.json','state_extensions.json',
                     'tests/test_runtime.py','tests/crash_worker.py'),
    'agent_mcp':('__init__.py','server.py','test_adapter.py'),
    'agent_lifecycle':('__init__.py','bridge.py'),
    'agent_publication':('__init__.py','coordinator.py','fixtures.py'),
    'agent_review':('__init__.py','reconcile.py','fixtures.py'),
    'multisession':('__init__.py','database.py','snapshot_provider.py','maintenance.py','tools/accept_memory.py'),
    'rtab_replay':('__init__.py','provider.py'),
    'rtab_live':('__init__.py','workbench.py','server.py','backend.py','assets/upstream_gpu_lidar.sdf'),
    'rtab_nav_trial':('__init__.py','workbench.py','automatic.py','stack_recovery.py','unknown_review.py','backend.py',
                      'localizer_switch.py','monitor.py','activation_monitor.py'),
    'gazebo_trial':('__init__.py','adapter.py','acceptance.py','run_sim.py','prepare.py','worker.py','test_adapter.py',
                    'assets/upstream_diff_drive.sdf','assets/upstream_LICENSE','assets/SOURCES.json'),
    'workbench':('__init__.py','core.py','bindings.py','server.py','mcp.py','launch.py','test_core.py','test_http.py',
                 'web/app.js','web/index.html','web/style.css'),
}


def export(destination):
    destination=Path(destination).resolve()
    destination.mkdir(parents=True,exist_ok=False)
    paths=[]
    for package,files in MODULES.items():
        paths.extend((ROOT/package/name,Path(package)/name) for name in files)
    for package in ('memory_v2','agent_slam'):
        code=list((ROOT/package).glob('*.py'))
        if package=='agent_slam':
            code.extend((ROOT/package/'tests').glob('*.py'))
            code.extend((ROOT/package/'go2_contract').glob('*.py'))
            code.extend((ROOT/package/'harness').glob('*.mjs'))
            code.append(ROOT/package/'go2_contract/PROVENANCE.json')
        paths.extend((path,path.relative_to(ROOT)) for path in code)
    vendor=ROOT/'vendor/evergreen'
    upstream_package=vendor/'adapters/agent/egs/egs'
    upstream_manifest=ROOT/'vendor/upstream_manifest.json'
    if not upstream_package.is_dir():
        vendor=ROOT/'third_party/evergreen'
        upstream_package=ROOT/'egs'
        upstream_manifest=vendor/'UPSTREAM.json'
    for path in upstream_package.glob('*.py'):
        paths.append((path,Path('egs')/path.name))
    paths.append((ROOT/'agent_contract/task_states.json',Path('agent_contract/task_states.json')))
    paths.append((ROOT/'agent_contract/examples.json',Path('agent_contract/examples.json')))
    paths.append((ROOT/'agent_slam/README.md',Path('agent_slam/README.md')))
    paths.append((ROOT/'agent_slam/HANDOFF.md',Path('agent_slam/HANDOFF.md')))
    paths.append((ROOT/'agent_slam/MAINTENANCE.md',Path('agent_slam/MAINTENANCE.md')))
    paths.append((ROOT/'agent_slam/DSH_RUNNER_PLAN.md',Path('agent_slam/DSH_RUNNER_PLAN.md')))
    ci=ROOT/'agent_slam/distribution/ci.yml'
    if not ci.is_file():ci=ROOT/'.github/workflows/ci.yml'
    paths.append((ci,Path('.github/workflows/ci.yml')))
    paths.append((ci,Path('agent_slam/distribution/ci.yml')))
    paths.extend((vendor/name,Path('third_party/evergreen')/name) for name in ('LICENSE','NOTICE'))
    for source,relative in paths:
        if source.is_symlink():
            raise ValueError('Refusing linked source '+str(source))
        target=destination/relative
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,target)
    gate_provenance=json.loads((destination/'agent_slam/go2_contract/PROVENANCE.json').read_text(encoding='utf-8'))
    for name,item in gate_provenance['files'].items():
        if hashlib.sha256((destination/'agent_slam/go2_contract'/name).read_bytes()).hexdigest()!=item['sha256']:
            raise ValueError('Localization gate contract differs from its recorded source: '+name)
    pinned=json.loads(upstream_manifest.read_text(encoding='utf-8'))
    upstream=[]
    for item in pinned['files']:
        original=Path(item['path'])
        if item['path'] in ('LICENSE','NOTICE'):
            target=Path('third_party/evergreen')/original.name
        elif original.parts[:4]==('adapters','agent','egs','egs') and original.suffix=='.py':
            target=Path('egs')/original.name
        else:
            continue
        if not (destination/target).is_file():
            continue
        actual=hashlib.sha256((destination/target).read_bytes()).hexdigest()
        if actual!=item['sha256']:
            raise ValueError('Pinned upstream source was modified: '+item['path'])
        upstream.append(dict(item,export_path=target.as_posix()))
    exported={path.relative_to(destination).as_posix() for path in (destination/'egs').glob('*.py')}
    attested={item['export_path'] for item in upstream if item['export_path'].startswith('egs/')}
    if exported!=attested:
        raise ValueError('An Evergreen module lacks pinned provenance')
    provenance=json.dumps({'repository':pinned['repository'],'commit':pinned['commit'],'files':upstream},indent=2)
    write(destination/'third_party/evergreen/UPSTREAM.json',provenance)
    for name in ('LICENSE','NOTICE'):
        shutil.copyfile(vendor/name,destination/'egs'/name)
    write(destination/'egs/UPSTREAM.json',provenance)
    write(destination/'agent_contract/__init__.py','')
    write(destination/'multisession/tools/__init__.py','')
    repository_docs=ROOT/'agent_slam/repository_docs'
    if repository_docs.is_dir():
        readme=(repository_docs/'README.md').read_text(encoding='utf-8')
    elif (ROOT/'README.zh-CN.md').is_file():
        repository_docs=ROOT
        readme=(ROOT/'README.md').read_text(encoding='utf-8')
    else:
        readme=(ROOT/'agent_slam/README.md').read_text(encoding='utf-8')
        readme=readme.replace("export PYTHONPATH=\"$PWD/offline_memory\"",'python3 -m pip install .')
        for name in ('MAINTENANCE.md','HANDOFF.md','DSH_RUNNER_PLAN.md'):
            readme=readme.replace(']('+name+')','](agent_slam/'+name+')')
    write(destination/'README.md',readme)
    if (repository_docs/'README.zh-CN.md').is_file():
        shutil.copyfile(repository_docs/'README.zh-CN.md',destination/'README.zh-CN.md')
        for name in ('architecture.svg','architecture.png','architecture.dot','architecture.mmd'):
            (destination/'docs').mkdir(exist_ok=True)
            shutil.copyfile(repository_docs/'docs'/name,destination/'docs'/name)
        for name in ('architecture.grayscale.svg','architecture.grayscale.png','render_architecture.py',
                     'architecture.detail.svg','architecture.detail.png'):
            if (repository_docs/'docs'/name).is_file():
                shutil.copyfile(repository_docs/'docs'/name,destination/'docs'/name)
        for name in ('architecture.detail.dot','architecture.detail.mmd','render_architecture_detail.py'):
            if (repository_docs/'docs'/name).is_file():
                shutil.copyfile(repository_docs/'docs'/name,destination/'docs'/name)
    write(destination/'.gitignore','.venv/\n__pycache__/\n*.pyc\n*.egg-info/\nbuild/\ndist/\nlocal-state/\n*.sqlite*\n*.db\nconnection.json\nticket.json\n'
          '.env\n.env.*\n!.env.example\n.credentials*\n.codex/\n.agents/\n.codex_tmp/\n.ssh/\n.dsh/\n'
          '*.pem\n*.key\n*.p12\n*.pfx\nid_rsa\nid_ed25519\nhost-ticket.json\nrunner-state.json\n'
          'profile-lease.json\nprofile-cleanup.json\nmodel-steps.jsonl\nmcp-transport.jsonl\nmodel-input.json\n'
          'model-result.json\nsession-transcript.json\nreconciliation-transcript.json\nsession-readiness/\nharness-runner/\nreports/\nruns/\n*.log\n')
    write(destination/'.gitattributes','# Preserve attested source bytes and manifest hashes across platforms.\n* -text\n')
    write(destination/'pyproject.toml','''[build-system]
requires = ["setuptools>=61"]
build-backend = "setuptools.build_meta"

[project]
name = "agent-lifelong-slam"
version = "0.4.1"
description = "Agent tools, persistent place memory, and reviewed map lifecycle"
requires-python = ">=3.10"
license = {file = "LICENSE"}
dependencies = ["jsonschema>=3.2,<5", "PyYAML>=6,<7"]

[project.scripts]
agent-slam = "agent_slam.__main__:main"
agent-slam-mcp = "agent_slam.mcp:main"

[tool.setuptools.packages.find]
where = ["."]
include = ["agent_slam*", "agent_contract*", "agent_runtime*", "agent_mcp*", "agent_lifecycle*", "agent_publication*", "agent_review*", "memory_v2*", "multisession*", "rtab_replay*", "rtab_live*", "rtab_nav_trial*", "gazebo_trial*", "workbench*", "egs*"]

[tool.setuptools.package-data]
agent_contract = ["*.json"]
agent_runtime = ["*.json"]
workbench = ["web/*"]
gazebo_trial = ["assets/*"]
rtab_live = ["assets/*.sdf"]
egs = ["LICENSE", "NOTICE", "UPSTREAM.json"]
"agent_slam.go2_contract" = ["PROVENANCE.json"]
agent_slam = ["distribution/*.yml", "harness/*.mjs"]
''')
    write(destination/'THIRD_PARTY.md','''# Third-party sources

Evergreen's Python egs adapter is copied from the pinned source in this project. Its Apache-2.0 LICENSE and NOTICE are retained under third_party/evergreen. Preserve these notices when redistributing.

Gazebo example worlds retain their upstream license and source records under gazebo_trial/assets. RTAB-Map, Nav2 and Gazebo are external optional runtime dependencies. Consult their own distributions when installing the simulation stack.

The new application code is licensed under Apache-2.0, selected by the repository owner on 2026-12-02. See the root LICENSE. Third-party files retain their own license and attribution. This export is a source candidate for local review and testing; GitHub publication follows owner testing.
''')
    shutil.copyfile(vendor/'LICENSE',destination/'LICENSE')
    write(destination/'NOTICE','''Agent Lifelong SLAM

The application code is distributed under Apache License 2.0.
This distribution includes the EvergreenSLAM Python egs adapter.
Its original LICENSE, NOTICE and pinned provenance are retained under
third_party/evergreen and egs. Gazebo example notices are retained under
gazebo_trial/assets. See THIRD_PARTY.md for dependency boundaries.
''')
    entries={p.relative_to(destination).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
             for p in destination.rglob('*') if p.is_file()}
    forbidden=[name for name in entries if any(part in ('reports','user_data','baseline','run') for part in Path(name).parts)
               or Path(name).name in ('auth.json','connection.json','ticket.json')]
    if forbidden:
        raise ValueError('Unexpected runtime files in source export')
    manifest={'source_files':entries,'runtime_data_included':False,'published_to_github':False,
              'application_license':'Apache-2.0'}
    write(destination/'SOURCE_MANIFEST.json',json.dumps(manifest,ensure_ascii=False,indent=2))
    return destination


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination',type=Path)
    print(export(parser.parse_args().destination))
