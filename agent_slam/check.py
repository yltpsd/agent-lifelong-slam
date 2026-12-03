"""Run the source-only acceptance suite and retain a new evidence directory."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import sys
import unittest


def individual_tests(suite):
    for test in suite:
        if isinstance(test,unittest.TestSuite):
            yield from individual_tests(test)
        else:
            yield test


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--recorded-fixture',type=Path)
    args=parser.parse_args()
    if args.recorded_fixture:
        if not (args.recorded_fixture/'A.db').is_file() or not (args.recorded_fixture/'snapshots/graph_0.json').is_file():
            parser.error('--recorded-fixture requires A.db and snapshots/graph_0.json')
        os.environ['RTAB_RECORDING_FIXTURE']=str(args.recorded_fixture.resolve())
    args.output.mkdir(parents=True,exist_ok=False)
    root=Path(__file__).resolve().parents[1]
    suite=unittest.defaultTestLoader.discover(str(root/'agent_slam/tests'),top_level_dir=str(root))
    deferred=[]
    for name in ('workbench.test_core','workbench.test_http','agent_runtime.tests.test_runtime',
                 'agent_mcp.test_adapter','gazebo_trial.test_adapter'):
        loaded=unittest.defaultTestLoader.loadTestsFromName(name)
        for test in individual_tests(loaded):
            if test.id().endswith('.test_A20_actual_rtab_snapshot_does_not_claim_live_pose') and not args.recorded_fixture:
                deferred.append(test.id())
            else:
                suite.addTest(test)
    with (args.output/'tests.log').open('w',encoding='utf-8') as log:
        result=unittest.TextTestRunner(stream=log,verbosity=2).run(suite)
    files=('agent_runtime/runtime.py','agent_runtime/agent_api.schema.json','workbench/core.py',
           'workbench/bindings.py','workbench/server.py','workbench/mcp.py',
           'rtab_nav_trial/stack_recovery.py','rtab_nav_trial/unknown_review.py','rtab_nav_trial/workbench.py',
           'agent_slam/mcp.py','agent_slam/nav2_adapter.py','agent_slam/nav2_workbench.py','agent_slam/nav2_ros.py',
           'agent_slam/nav2_demo.py','agent_slam/simulation_gate.py','agent_slam/nav2_acceptance.py',
           'agent_slam/__main__.py','workbench/mcp.py','gazebo_trial/run_sim.py','agent_slam/go2_contract/PROVENANCE.json',
           'agent_slam/go2_contract/gate_contract.py','agent_slam/go2_contract/wire_contract.py')
    files+=('agent_runtime/storage_paths.py','agent_slam/backup.py','agent_slam/growth_acceptance.py',
            'agent_lifecycle/bridge.py','agent_publication/coordinator.py','agent_review/reconcile.py','agent_slam/host_mcp.py')
    files+=('agent_slam/dsh_runner.py','agent_slam/dsh_rpc.py','agent_slam/dsh_profile.py','agent_slam/harness/boundary.mjs')
    metadata={'python':sys.version,'platform':platform.platform(),
              'dependencies':{name:importlib.metadata.version(name) for name in ('jsonschema','PyYAML')},
              'tests':result.testsRun,'failures':len(result.failures),'errors':len(result.errors),
              'skipped':len(result.skipped),'passed':result.wasSuccessful(),
              'scope':'source-and-recorded' if args.recorded_fixture else 'source-only',
              'external_data_tests_deferred':deferred,
              'source_sha256':{name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in files}}
    (args.output/'summary.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({key:metadata[key] for key in ('tests','failures','errors','skipped','passed')}))
    return 0 if result.wasSuccessful() else 1


if __name__=='__main__':
    raise SystemExit(main())
