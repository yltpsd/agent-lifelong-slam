# Agent 智能体接入与 Lifelong SLAM

面向四足机器人的地点记忆、任务和地图生命周期运行时。机器人能力接口（MCP）供 Codex、DeepSeek Harness 或其他 MCP 客户端调用。业务状态保存在宿主 SQLite 与 Evergreen/M0 中，模型通过工具读取与申请操作。正常工作台支持离线记忆、录制地图、RTAB/Nav2 仿真，以及消费既有定位门控的通用 Nav2 仿真后端。

## 本地启动

服务端运行环境为 Linux 或 Windows 的 WSL，Python 3.10 及以上。当前源码树使用以下命令。终端工作目录为项目根目录。

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install 'setuptools>=61' wheel 'jsonschema>=3.2,<5' 'PyYAML>=6,<7'
export PYTHONPATH="$PWD/offline_memory"
export PYTHONDONTWRITEBYTECODE=1
python3 -m agent_slam --root ./local-state/workbench --backend offline --port 3991
```

浏览器打开终端打印的回环地址。可直接登记地点、保存原文和查看历史，也可将自然语言请求放入 Agent 队列。每个用户回合独立授权报告写入和仿真导航。

## 可复现的地图候选示例

以下数据为程序构造的合成 SQLite 地图和传感器指纹，用于接口与事务测试。A 的一个参考节点在 B 中对应两个候选位置。

```bash
python3 -m agent_slam.fixture --root ./local-state/map-demo
python3 -m agent_slam --root ./local-state/map-demo/workbench --backend recorded --test-mode --port 3991
```

在页面发布地图 B，绑定审核区会显示候选节点 10 和 11 及位置。选择并填写核对说明后确认，只更新绑定。再次换图后，旧审核表单会过期。重复同一个确认请求会返回原回执。既有报告仍可按“漏水”检索并读取原文。

RTAB/Nav2 仿真使用 `--backend rtab-nav`。该模式需要事先准备同一实验目录下的 `catalog`、`memory_seed`、仿真执行器和定位证据。`catalog` 的每份 manifest 指向数据库、图、帧指纹索引及各自哈希，`memory_seed` 是已关闭的运行时副本，`sim` 保存执行回执和健康状态。现有仿真主管还写入 `stack_boot.json`、`localization.json` 和地图换库任务记录。该后端用于接入已经准备的 ROS/Gazebo 环境，独立源码候选中的合成案例可直接验证记忆、地图发布和人工审核接口。

## 独立 Gazebo/Nav2 样例

可选仿真依赖为 Ubuntu 22.04、ROS2 Humble、Nav2、Gazebo Fortress 及 ros_gz_bridge，ROS Python 需与 Humble 的 Python 3.10 环境一致。已有 ROS 环境中可使用下列步骤，不依赖历史 RTAB 实验目录或私有地图。

```bash
python3 -m agent_slam.nav2_demo --root ./local-state/nav2-demo
```

在仿真终端激活安装本项目的环境并加载 ROS。源码树使用时，先设置 `PYTHONPATH` 再 source ROS，保留 ROS 自身的 Python 路径。

```bash
export PYTHONPATH="$PWD/offline_memory"
source /opt/ros/humble/setup.bash
python3 -m gazebo_trial.run_sim --root ./local-state/nav2-demo --cpu-count 4 --backend agent_slam.nav2_demo
```

在另一个终端运行正常工作台：

```bash
python3 -m agent_slam --root ./local-state/nav2-demo/workbench --backend nav2-sim --test-mode --port 3991
```

本例使用已标记的合成地图、Gazebo 里程计和已知 map/odom 变换生成门控，用于协议、记忆与导航回执验收。仿真执行器消费门控和 Nav2，不发布 TF。实际 RTAB 定位仍由 `rtab-nav` 路径单独验证。示例固定使用 ROS domain 137 和仅本机发现，应与其他 ROS 任务隔离。

就绪后可在第三个终端运行 `python3 -m agent_slam.nav2_acceptance --root ./local-state/nav2-demo`。这是自动协议集成测试，覆盖查询不派发、原生取消、执行器重启后按原 UUID 查询和新会话原文读取；生成 `nav2_acceptance.json`。它不执行模型推理。运行前使用新样例目录，失败与旧运行目录保留。

## DeepSeek Harness 接手

使用自动宿主 Runner 连续接收页面输入，无需手工改 JSON 或逐轮重连。先启动 Harness 的本地 MCP 控制服务，再启动正常工作台，最后在同一 Linux 环境运行：

```bash
python3 -m agent_slam.dsh_runner \
  --connection ./local-state/map-demo/workbench/run/connection.json \
  --workdir ./local-state/harness-runner \
  --provider deepseek-official --model deepseek-flash --reasoning-effort high
```

默认控制地址为 `http://127.0.0.1:8391/mcp`，profile 为当前用户的 `.dsh/profiles/desktop/cordis.patch.yml`，均可通过参数指定。Runner 需要与 Harness 所在系统共享该 profile。Windows Harness 配合 WSL 工作台的具体命令、停止与恢复流程见 [HANDOFF.md](HANDOFF.md)。

在页面输入“上次说漏水的地方”，保持报告保存和导航许可关闭。模型通过机器人能力接口查回地点、原文和旧任务，答复自动回到工作台。同一页面会话持续多轮；新建会话时创建空白模型会话。只有当前原文明确要求前往并勾选本轮导航许可，且执行条件就绪，才允许新任务。许可不跨轮保留。

Runner 默认显式选择 DeepSeek 官方 API 的 `deepseek-official / deepseek-flash / high`，地址固定为 `https://api.deepseek.com/anthropic`，不继承客户端的其他默认模型，也不自动回退。先在 Harness 的 Models 页面为 DeepSeek API 配置 `DEEPSEEK_API_KEY`；账号登录提供者 `deepseek-account` 与此不同。官方地址见 [DeepSeek API 文档](https://api-docs.deepseek.com/)。

Runner 临时增加独立的能力接口 preset，每次推理前核对实际 provider、model、reasoning effort 和能力集合。正常停止时移除自己的配置段并归档自己的会话，原生轨迹保留。Harness 重排 YAML 后，仅在段内配置含义完全相同时清理，实际修改仍拒绝覆盖。等待超时先回读原 session，不重发 prompt；业务未知结果继续走人工对账。完整合同见 [DSH_RUNNER_PLAN.md](DSH_RUNNER_PLAN.md)。

模型选择写入 Runner 状态。切换模型或从未锁定模型的旧 Runner 升级时，使用新的 `--workdir`，保留原工作台数据目录；地点、原文和任务仍从同一持久存储查询。

生命周期明确等于一个用户回合的其他客户端仍可使用 `python3 -m agent_slam.mcp --connection PATH --claim-next`，或指定 `--turn-id USER_TURN_ID`。Harness 的探测与持续连接使用 Runner 管理的 `host_mcp` 代理，初始化不领取或结束回合。

工作台连接文件含本地 runner 权限，保持在用户自己的状态目录。运行数据、Runner 状态和测试日志应保存在 Git 仓库以外。模型凭据由 Harness 管理。

## 接口

| 工具 | 用途 |
| --- | --- |
| `get_system_context` | 地图、定位、导航能力和活动任务 |
| `find_places` | 名称或别名查找，`search_by=report` 按报告关键词查找 |
| `read_place` | `history` 分页历史，`report` 完整原文，`tasks` 导航优先的任务分页 |
| `start_task` | 登记、历史复核、申请导航 |
| `get_task` | 权威任务状态、结果和对账状态 |
| `respond_to_task` | 有版本约束的选择、取消或恢复请求 |
| `record_user_report` | 保存宿主授权的本轮用户原文 |

绑定审核通过可信页面 `POST /api/review` 的 `confirm_binding` 操作完成。请求包含页面发放的 `form`、候选 `option_id`、唯一 `request_id` 和核对说明 `note`。候选必须具有相同观测帧的对应证据，确认同时校验地图代次和绑定修订。机器人能力接口只读取候选。

整栈重启后的未知任务可通过 `hold_unknown` 暂挂。执行器后来提供原 action、goal UUID 和旧运行会话的有效终态后，操作员使用 `resolve_unknown` 核对结案。请求只有 `action_id`、`request_id` 和说明 `note`，终态证据从执行器读取。无有效证据时保留暂挂。成功回执沿原任务提交报告，取消和失败保留对应终态。

## 验收

```bash
python3 -m agent_slam.check --output ../agent-slam-check-01
python3 -m unittest discover -s offline_memory/agent_slam/tests -t offline_memory -v
python3 -m unittest workbench.test_core workbench.test_http agent_mcp.test_adapter
```

`agent_slam.check` 保存新的日志目录和源码哈希。重复运行请换新的输出目录。在独立导出的工程中，将 discover 命令改为 `python3 -m unittest discover -s agent_slam/tests -t . -v`。

默认检查范围为源码和合成验收。真实数据库测试在报告的 `external_data_tests_deferred` 中列出。准备包含 `A.db` 和 `snapshots/graph_0.json` 的既有录制数据目录后，使用 `--recorded-fixture PATH` 同时运行该项。该参数校验数据存在后才开始，数据缺失会直接报错。

Harness 业务验收顺序为“只问漏水地点—读原文与旧任务—查看歧义—页面确认—再次查询—明确要求前往”。查询与确认新增导航应为零，明确请求还需检查当前定位、绑定和本轮授权。合成录制地图示例的导航能力始终关闭，实际到达验证需要 Gazebo/Nav2 后端。

## 四足机器人适配合同

执行器应提供 `available`、`submit(action_id,payload)`、`query(action_id)`、`cancel(action_id)` 和 `close()`。`action_id` 是持久幂等键。`query` 返回原动作身份、执行状态与终态证据。连接恢复后查询原动作。目标载荷携带地点身份、目标位姿、地图代次和执行模式。当前 Gazebo 适配器验证这一合同，真实四足机器人接入及内网模型的行为测试需在各自环境验收。

通用后端使用 `agent_slam.nav2_ros` 和 `--backend nav2-sim`，当前执行模式固定为 SIMULATION，回执类别为 `NAV2_SIM`。执行器读取 `sim/executor.json` 中批准的机器人会话、地图标识、地图 manifest 哈希、`robot_alignment_epoch` 和应用地图上下文。`executor_session` 标识同一 Nav2 栈的生命周期；只有确认原 Nav2 栈已结束后才能换成新会话。仅重启执行器时保持此值，以查询原目标。

地图上下文包含 `map_uuid`、`db_lineage`、`published_revision`、`alignment_epoch`、`graph_revision`。配置、定位门控和工作台发布地图必须对应，新版本未获确认时导航关闭。先前未决效果进入人工对账；新会话未完成暂挂或结案前阻止新导航。既有门控代码副本及哈希来源保存在 `agent_slam/go2_contract/PROVENANCE.json`。

## 开源准备

记忆的备份、异地恢复、索引重建、增长验收和资源边界见 [MAINTENANCE.md](MAINTENANCE.md)。管理命令不增加模型工具权限。

`agent_slam/export_source.py` 以显式文件清单导出独立源码候选，排除原始地图、现场记录、账户凭据和历史实验。新增应用代码采用 Apache-2.0；导出目录包含根 LICENSE、NOTICE 和 THIRD_PARTY.md，并保留 Evergreen 原始 LICENSE、NOTICE 与逐文件来源。GitHub 发布安排在仓库所有者本地测试之后。

冻结的 Evergreen 提交为 `cf6bae40400178610ee0583f5fdde8fde05a2872`，导出时逐文件核对上游哈希，并保存 `third_party/evergreen/UPSTREAM.json`。状态机加载 `agent_contract/task_states.json` 的历史冻结合同及 `agent_runtime/state_extensions.json`，合同中的设计阶段标记保留用于兼容既有工作区。
