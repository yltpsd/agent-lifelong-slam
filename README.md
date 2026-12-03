# Agent Lifelong SLAM

[English](README.md) | [简体中文](README.zh-CN.md)

**Agent integration and lifelong spatial memory for quadruped robots.**

An operator reports water near a cabinet. The map is updated, the robot restarts, and a new agent session begins. Asking “the place where I reported a leak last time” should still recover the same place, the original report, and the previous task outcome. Going there again requires a new, explicit request and current authorization.

This project builds that application layer around existing SLAM and navigation software. It exposes a Robot Capability API over MCP, with persistent place and task memory, reviewed map migration, and a workbench for human decisions. The host owns authorization, durable state, and execution; the model interprets requests and uses tools.

| Item | Description |
| --- | --- |
| Version | `v0.4.1`; validated with offline data and simulation |
| Target | Quadruped robots; the standalone navigation demo uses a public differential-drive Gazebo world |
| Development | Implemented and tested iteratively with OpenAI Codex |
| License | Apache-2.0 |

## Architecture

### Overview: core responsibilities

![Agent Lifelong SLAM architecture](docs/architecture.svg)

The overview emphasizes two responsibilities: the blue runtime controls execution, while amber memory retains place identity, original reports and linked task outcomes across changes. Agents, maps and navigation stay at the periphery. Workbench, Runner, SQLite and review-coordinator details are shown in the optional implementation map and the module table below.

[Detailed implementation map](docs/architecture.detail.svg) · [Grayscale preview](docs/architecture.grayscale.png) · [Editable SVG](docs/architecture.svg) · [SVG renderer](docs/render_architecture.py) · [Mermaid logical view](docs/architecture.mmd) · [Graphviz logical view](docs/architecture.dot) · [PNG](docs/architecture.png)

### Detailed technical architecture

![Detailed technical architecture](docs/architecture.detail.svg)

This view expands the original module topology. Workbench, Runner and the capability adapter are separate components; the dashed perimeter marks the trusted host. Blue identifies control authority and amber identifies place memory, matching the overview. The overview groups place/report storage with linked task history; this view separates Evergreen/M0 and the SQLite task ledger.

1. **User turn and model session:** the workbench supplies the original message and current-turn grants. The Runner durably claims the turn, manages its model session and rotates the MCP capability. A model timeout is reconciled by reading the same session.
2. **Tool call and execution:** model calls pass through the capability adapter and Gateway. The runtime checks permissions, map context and readiness before the execution adapter submits an action. Native goal identity and results return to the task ledger.
3. **Memory and map lifecycle:** Evergreen/M0 retains place identity and original reports; SQLite retains task/outbox and reconciliation state. Map publication and evidenced binding migration use version checks. Operator confirmation updates a binding without dispatching navigation.

[Technical SVG](docs/architecture.detail.svg) · [Technical PNG](docs/architecture.detail.png) · [Mermaid source](docs/architecture.detail.mmd) · [Graphviz source](docs/architecture.detail.dot) · [Independent renderer](docs/render_architecture_detail.py)

| Layer | Responsibility | Main modules |
| --- | --- | --- |
| Workbench and host Runner | Accept raw user input, attach permission for this turn, manage model sessions, return answers, expose operator review | `workbench/`, `agent_slam/dsh_runner.py` |
| Robot Capability API (MCP) | Expose the limited tool set; rotate turn-scoped capabilities; keep initialization probes separate from business turns | `agent_mcp/`, `agent_slam/mcp.py`, `agent_slam/host_mcp.py` |
| Gateway and task runtime | Validate authorization, map versions and current readiness; persist task transitions, idempotency keys, outbox and receipts | `agent_runtime/`, `agent_review/` |
| Persistent memory | Keep stable place identities, verbatim reports, provenance and links to tasks; recover transactions and rebuild derived indexes | `memory_v2/`, reused `egs/` |
| Map lifecycle | Publish versioned snapshots, preserve place identity, propose evidenced node correspondences and accept operator confirmation | `agent_publication/`, `workbench/bindings.py`, `rtab_replay/`, `multisession/` |
| Execution | Submit, query and cancel an action by persistent identity; validate native results before committing a task outcome | `agent_slam/nav2_adapter.py`, `agent_slam/nav2_ros.py` |

The model reaches memory and execution through the Gateway. Operator confirmation uses a separate trusted workbench endpoint. A binding confirmation updates the binding; it does not dispatch navigation.

## What persists across sessions

| Record | Persistent meaning |
| --- | --- |
| Place identity | A stable entity UUID, name and aliases |
| Geometric binding | Map identity, database lineage, reference node and binding revision; changes when an approved migration is committed |
| User report | Exact original text, source, timestamps and provenance; corrections are additional records |
| Task and execution | Task/action identity, native goal UUID where available, result and reconciliation state |
| Published map generation | The selected map snapshot and its associated memory/task generation |

“Lifelong” here means retaining and retrieving this application memory through model-session changes, map publication and recovery. Map geometry comes from the SLAM backend. The current implementation uses RTAB-Map adapters and reuses EvergreenSLAM’s Python `egs` memory adapter; it does not embed Evergreen’s entire C++ mapping stack.

## Robot Capability API

The following operations expose place memory, system state and task execution to the agent through MCP.

| Operation | Purpose |
| --- | --- |
| `get_system_context` | Read current map, localization, navigation availability and active tasks |
| `find_places` | Find by name/alias or stored report text with `search_by=report` |
| `read_place` | Read place details, paginated history, a complete original report, or task history |
| `start_task` | Request place registration, history review, or navigation through a task template |
| `get_task` | Read authoritative task state, execution result and reconciliation status |
| `respond_to_task` | Provide a versioned choice, cancellation or continuation request |
| `record_user_report` | Store the host-authorized original message from the current turn |

Report lookup currently searches stored text. The model can select search terms through tool use; no embedding service is required for the bundled example.

## Quick start: memory without a robot

Run the host on Linux or WSL with Python 3.10+. From this repository root:

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install .

# Creates synthetic maps A/B, one place and an original report.
# Use a new directory for each independent trial.
python3 -m agent_slam.nav2_demo --root ../agent-slam-data/demo-01
python3 -m agent_slam \
  --root ../agent-slam-data/demo-01/workbench \
  --backend nav2-sim --test-mode --port 3991
```

Open the loopback URL printed by the server. These commands start the synthetic workbench with navigation unavailable; ROS, Gazebo, a GPU and a model account are not needed for this step. The seeded report is Chinese synthetic test data:

> 合成验收原文：配电柜旁有漏水，尚未核实来源。

It means: “Synthetic acceptance text: water was reported near the electrical cabinet; the source has not been verified.” Starting an agent additionally requires a configured model client.

### DeepSeek Harness

In Harness, configure the official DeepSeek API provider and its `DEEPSEEK_API_KEY` credential reference. Enable the local MCP control service. With Harness and Runner on the same Linux system, use another activated terminal:

```bash
python3 -m agent_slam.dsh_runner \
  --connection ../agent-slam-data/demo-01/workbench/run/connection.json \
  --workdir ../agent-slam-data/runner-01 \
  --provider deepseek-official \
  --model deepseek-flash \
  --reasoning-effort high
```

The default control endpoint is `http://127.0.0.1:8391/mcp`. The provider uses the official `https://api.deepseek.com/anthropic` API root. Model selection is explicit and checked before inference; there is no automatic fallback to another provider. Configure credentials in Harness, not in chat or repository files.

The Runner shares the Harness profile with the local application, temporarily adds a preset limited to the Robot Capability API, and returns answers to the workbench. For **Windows Harness + WSL**, run the Runner on Windows and use `--wsl-python` with the absolute path of the installed Linux interpreter. Detailed commands, profile options and recovery steps are in [HANDOFF.md](agent_slam/HANDOFF.md) (Chinese).

### Try the bundled conversation

Submit the following through the workbench. Navigation authorization is a separate, per-turn UI choice.

| User input | Navigation permission | Expected behavior |
| --- | --- | --- |
| `上次说漏水的地方` — find the previously reported leak location | Off | Retrieve the place, verbatim report and old tasks; no navigation |
| `现在能去吗？先告诉我能不能去。` — ask whether it is reachable now | Off | Read current capability and explain the blocker; no task dispatch |
| `去配电柜一次。` — go to the cabinet once | On, for this turn only | With the executor unavailable, reject admission without creating a navigation task |

Publish map B in the workbench, open a new conversation, and ask about the same report. The synthetic fixture offers candidate nodes 10 and 11. Confirming a candidate only changes the binding. A later navigation request also needs a matching active map, fresh localization and a ready executor.

Codex and other suitable MCP clients can use the one-turn entry point:

```bash
python3 -m agent_slam.mcp \
  --connection ../agent-slam-data/demo-01/workbench/run/connection.json \
  --claim-next
```

Queue the user turn first. This adapter is for clients whose connection lifetime corresponds to one turn. Harness uses the Runner-managed, probe-safe `host_mcp` connection instead.

## Map changes, restart and uncertain outcomes

Map publication keeps a stable place identity while versioning its geometric binding. Candidate migration uses recorded observation correspondence and revision checks. Ambiguity is exposed to the operator; a stale confirmation is rejected.

The task ledger records intent and persistent action identities before execution. After interruption, the host queries the original action. Uncertain effects remain held for human reconciliation; restart alone does not create a replacement goal or a success report. A model RPC timeout enters `WAITING_MODEL_REVIEW`: the Runner reads the same model session before considering the turn settled, without automatically resending its prompt.

User reports and execution evidence have separate provenance. `NAV2_SIM` records a simulated navigation outcome. It does not establish whether a leak was observed or repaired.

## Optional Gazebo / Nav2 trial

The tested optional stack is Ubuntu 22.04, ROS 2 Humble, Nav2, Gazebo Fortress and `ros_gz_bridge`, using ROS-compatible Python 3.10. In a new demo, source ROS in the simulation terminal after activating the installed project environment:

```bash
source /opt/ros/humble/setup.bash
python3 -m gazebo_trial.run_sim \
  --root ../agent-slam-data/demo-01 \
  --cpu-count 4 --backend agent_slam.nav2_demo
```

Keep the workbench running in its own terminal. This public example uses synthetic maps and a labeled Gazebo known-world localization gate. The RTAB-backed `rtab-nav` integration uses separately prepared map/localization data. The public example uses ROS domain 137 and local-only discovery; run it separately from other ROS workloads. Native receipt checks and staged migration commands are documented in [HANDOFF.md](agent_slam/HANDOFF.md).

## Validation and current scope

Results below were recorded on **2026-12-02**. They are separate runs and versions, not one combined benchmark. Private run directories and model transcripts are excluded from this source distribution.

| Scope | Recorded result |
| --- | --- |
| v0.4.1 clean installation | 130 offline/source checks passed; one real-RTAB-input test is explicitly deferred unless input is supplied |
| DeepSeek official API | Three fresh-session turns passed: recall, readiness question, and an explicit request while navigation was unavailable; zero new tasks/goals, correct capability and model boundaries, preset cleanup |
| Earlier native Gazebo/Nav2 + Kimi baseline | Seven turns across three model sessions; two navigation goals each dispatched once; map migration and a fresh session retained the original report and both results |
| Memory growth and restore baseline | 12 added places, 192 added reports and eight map publications; exact report retention and seven business tables checked after restore |
| v0.4.1 short restore check | Eight added reports, two publications, backup/restore and derived-index recovery passed |

The full navigation/migration matrix has not yet been rerun with DeepSeek. The public simulator is a differential-drive example; physical quadruped execution, real sensor reports, customer identity/permissions and long-duration production operation require their own acceptance.

Run reproducible offline checks without a model account:

```bash
python3 -m agent_slam.check --output ../agent-slam-check-01
python3 -m agent_slam.growth_acceptance \
  --output ../agent-slam-growth-01 --places 2 --cycles 2
```

Use new output directories. Real recorded input can be added with `--recorded-fixture PATH`; it must contain `A.db` and `snapshots/graph_0.json`. CI is configured for offline checks and short restore acceptance; hosted CI results become available when this repository is published and run.

## Reuse, maintenance and next work

| Component | Reuse |
| --- | --- |
| [EvergreenSLAM](https://github.com/ThomasZB/EvergreenSLAM) | Vendored Python `egs` adapter, pinned to `cf6bae40400178610ee0583f5fdde8fde05a2872`; original notices and file hashes retained |
| [RTAB-Map](https://github.com/introlab/rtabmap) | External geometry/database backend through recorded and online adapters |
| [Nav2](https://github.com/ros-navigation/navigation2) / [Gazebo](https://github.com/gazebosim/gz-sim) | External planning, execution and simulation; public world sources retained |
| This application | Adds trusted turns, the Robot Capability API and Gateway, durable task handling, M0 transactions, map/binding review, workbench and recovery |

Cold backup, restore and capacity limits are described in [MAINTENANCE.md](agent_slam/MAINTENANCE.md) (Chinese). Current defaults include 1,000 persistent tasks and 1 GiB per M0 memory directory; retained map generations add storage. Archival and larger-scale operation remain follow-up work.

Next milestones are the full DeepSeek navigation matrix, a physical quadruped execution bridge, real observation ingestion, customer-network model/identity integration, and longer-term capacity/retention testing.

## License and repository contents

New application code is Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and [THIRD_PARTY.md](THIRD_PARTY.md); upstream files retain their original attribution. Development used OpenAI Codex, while the current Harness integration is pinned to the official DeepSeek API.

Keep credentials, connection capabilities, model transcripts, recorded maps and run data outside the repository. `SOURCE_MANIFEST.json` records the source-file checksums for this distribution. Operator backup/review functions stay outside the model-facing capability set.
