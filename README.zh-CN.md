# Agent Lifelong SLAM

[English](README.md) | [简体中文](README.zh-CN.md)

**面向四足机器人的 Agent 接入与 Lifelong SLAM 系统构建。**

> 用户曾报告配电柜旁漏水。地图更新、机器人重启，再打开一个全新的 Agent 会话，问“上次说漏水的地方”，系统仍应找回同一地点、当时的原文和旧任务结果。只有用户再次明确要求前往，并授予本轮权限，系统才考虑发起新的导航。

本项目围绕现有 SLAM 和导航软件实现这层能力：机器人能力接口（MCP）、持久地点与任务记忆、地图换版及绑定审核，以及承接人工选择的工作台。宿主掌握权限、业务状态和执行回执，模型负责理解请求、调用工具及解释结果。

| 项目 | 说明 |
| --- | --- |
| 当前版本 | `v0.4.1`；已完成离线与仿真验收 |
| 目标载体 | 四足机器人；独立导航样例采用公共差速车 Gazebo 世界 |
| 开发方式 | 使用 OpenAI Codex 迭代实现与验证 |
| Harness 验证 | Codex + DeepSeek Harness（DSH） |
| 许可证 | Apache-2.0 |

## 系统架构

### 简图：核心职责

![Agent Lifelong SLAM 系统架构](docs/architecture.svg)

主图只突出两件事：蓝色运行时掌握执行权，橙色记忆保存跨会话、跨地图保留的地点身份、原文和关联任务结果。Agent、地图和导航处于外围；Workbench、Runner、SQLite、审核协调器等实现细节放在可选附图与下表中。

[详细实现附图](docs/architecture.detail.svg) · [灰度预览](docs/architecture.grayscale.png) · [可编辑 SVG](docs/architecture.svg) · [SVG 绘制源码](docs/render_architecture.py) · [Mermaid 逻辑视图](docs/architecture.mmd) · [Graphviz 逻辑视图](docs/architecture.dot) · [PNG 图片](docs/architecture.png)

### 详图：模块与接口关系

![详细技术架构图](docs/architecture.detail.svg)

详图展开最初版本的完整模块关系，单独画出工作台、Runner 和能力适配层；虚线边界内是可信宿主。蓝色仍表示控制权，橙色表示地点记忆，与简图保持一致。简图把地点、报告与关联任务历史合称为长期记忆，详图则拆开 Evergreen/M0 与 SQLite 任务账本。

1. **用户回合与模型会话**：工作台提供原文及本轮授权，Runner 持久领取回合、管理模型会话并轮换 MCP 调用票据。模型超时后回读原会话核对。
2. **能力调用与执行**：模型调用经能力适配层进入 Gateway，运行时校验权限、地图上下文与就绪状态后，执行适配器才提交动作。原生 goal 身份和结果回到任务账本。
3. **记忆与地图生命周期**：Evergreen/M0 保留地点身份和原文，SQLite 保留任务、outbox 和对账状态。地图发布与绑定迁移结合观测对应证据和版本校验完成。

[技术图 SVG](docs/architecture.detail.svg) · [技术图 PNG](docs/architecture.detail.png) · [Mermaid 源文件](docs/architecture.detail.mmd) · [Graphviz 源文件](docs/architecture.detail.dot) · [独立绘图脚本](docs/render_architecture_detail.py)

| 层次 | 负责什么 | 主要模块 |
| --- | --- | --- |
| 工作台与宿主 Runner | 接收用户原文及本轮许可、管理模型会话、回填答复，承接人工审核 | `workbench/`、`agent_slam/dsh_runner.py` |
| 机器人能力接口（MCP） | 按回合提供能力集合和调用票据，区分工具发现与业务处理 | `agent_mcp/`、`agent_slam/mcp.py`、`agent_slam/host_mcp.py` |
| Gateway 与任务运行时 | 校验授权、地图版本和当前能力；持久记录状态迁移、幂等键、outbox 与回执 | `agent_runtime/`、`agent_review/` |
| 持久记忆 | 保存稳定地点身份、逐字原文、来源及任务关联，恢复事务并重建派生索引 | `memory_v2/`、复用的 `egs/` |
| 地图生命周期 | 发布版本化快照、保留地点身份，提出有观测对应证据的节点候选，接受操作员确认 | `agent_publication/`、`workbench/bindings.py`、`rtab_replay/`、`multisession/` |
| 执行层 | 以持久动作身份提交、查询和取消，验证原生结果后提交任务结局 | `agent_slam/nav2_adapter.py`、`agent_slam/nav2_ros.py` |

模型经 Gateway 访问记忆和任务，操作员在工作台完成选择与审核。

## Lifelong 记忆具体保存什么

| 记录 | 持久含义 |
| --- | --- |
| 地点身份 | 稳定的实体 UUID、名称和别名 |
| 几何绑定 | 地图身份、数据库血缘、参考节点及绑定修订；经批准的迁移可以更新它 |
| 用户报告 | 原始文字、来源、时间及溯源关系；更正以新增记录保留 |
| 任务与执行 | task/action 身份、可获得时的原生 goal UUID、结果及人工对账状态 |
| 地图发布代次 | 选定的地图快照，以及与其关联的记忆和任务代次 |

Lifelong 记忆由宿主按稳定地点身份持久保存，随模型会话、地图发布和恢复过程延续。RTAB-Map 提供地图几何，EvergreenSLAM 的 Python `egs` 适配器提供记忆存储基础，宿主补充事务、任务和版本绑定管理。

## 机器人能力接口

机器人能力接口（Robot Capability API）通过 MCP 向 Agent 暴露地点记忆、系统状态和任务执行能力，当前包含以下操作。

| 操作 | 用途 |
| --- | --- |
| `get_system_context` | 查询当前地图、定位、导航可用性与活动任务 |
| `find_places` | 按名称、别名查找，或用 `search_by=report` 检索报告文字 |
| `read_place` | 读取地点、分页历史、完整报告原文及任务历史 |
| `start_task` | 通过任务模板申请登记地点、历史复核或导航 |
| `get_task` | 查询权威任务状态、执行结果和对账状态 |
| `respond_to_task` | 提交有版本约束的选择、取消或继续请求 |
| `record_user_report` | 保存经宿主授权的本轮用户原文 |

报告检索直接匹配已保存的文字，模型通过工具选择查询词。

## 快速开始：离线工作台

宿主使用 Linux 或 WSL，Python 3.10 及以上。在仓库根目录执行：

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install .

# 创建合成地图 A/B、一个地点和一条原始报告。
# 每次独立实验使用新目录。
python3 -m agent_slam.nav2_demo --root ../agent-slam-data/demo-01
python3 -m agent_slam \
  --root ../agent-slam-data/demo-01/workbench \
  --backend nav2-sim --test-mode --port 3991
```

浏览器打开终端打印的回环地址，工作台随即加载合成地图 A/B、种子地点和以下用户报告：

> 合成验收原文：配电柜旁有漏水，尚未核实来源。

继续让模型处理页面对话时，再配置模型客户端。

### 接入 DeepSeek Harness

在 Harness 的 Models 页面配置官方 DeepSeek API 提供者及其 `DEEPSEEK_API_KEY` 凭据引用，开启本机 MCP 控制服务。Harness 与 Runner 在同一 Linux 系统时，在另一个已激活环境的终端运行：

```bash
python3 -m agent_slam.dsh_runner \
  --connection ../agent-slam-data/demo-01/workbench/run/connection.json \
  --workdir ../agent-slam-data/runner-01 \
  --provider deepseek-official \
  --model deepseek-flash \
  --reasoning-effort high
```

控制服务默认地址为 `http://127.0.0.1:8391/mcp`，提供者使用官方 `https://api.deepseek.com/anthropic` API 根地址。Runner 按 provider、model 和 reasoning effort 显式选择并核对模型路由，凭据由 Harness 管理。

Runner 与本机 Harness 共用 profile，临时添加自己拥有的能力接口预设，并把答复回填到工作台。**Windows Harness + WSL** 场景由 Windows 运行 Runner，通过 `--wsl-python` 指定已安装本项目的 Linux 解释器绝对路径。具体命令、profile 配置和恢复流程见 [HANDOFF.md](agent_slam/HANDOFF.md)。

### 试跑内置对话

通过工作台提交以下原文。导航许可是独立的页面选择，只对当前回合生效。

| 用户输入 | 本轮导航许可 | 预期行为 |
| --- | --- | --- |
| `上次说漏水的地方` | 关闭 | 返回地点、报告原文和历史任务 |
| `现在能去吗？先告诉我能不能去。` | 关闭 | 返回当前导航状态及准备要求 |
| `去配电柜一次。` | 开启 | 结合当前执行器状态处理导航申请，并返回准备要求或任务结果 |

在页面发布 B，新建会话后查询同一报告。合成案例会给出节点 10、11 两个候选，操作员选择后提交新的地点绑定。导航请求结合当前地图、定位和执行器状态处理。

Codex 或其他适合的 MCP 客户端可使用单回合入口：

```bash
python3 -m agent_slam.mcp \
  --connection ../agent-slam-data/demo-01/workbench/run/connection.json \
  --claim-next
```

先在页面排队用户回合。该适配器用于连接生命周期等于一个业务回合的客户端；Harness 通过 Runner 管理 `host_mcp` 持续连接，分别处理工具发现、回合领取和答复结算。

## 换图、重启与未知结果如何处理

发布地图时，地点身份保持稳定，几何绑定随版本更新。迁移候选结合观测对应证据和修订信息生成，操作员在工作台处理歧义并提交当前版本的选择。

任务账本在执行前持久记录意图和动作身份。中断后，宿主沿用原动作身份查询执行回执，依据终态继续结案；效果未明的任务进入人工对账。模型 RPC 超时进入 `WAITING_MODEL_REVIEW`，Runner 回读原模型会话，确认终态后回填工作台。

用户报告与执行证据分别保留来源，`NAV2_SIM` 是仿真导航结果的证据类别。

## 可选的 Gazebo / Nav2 实验

已使用的可选环境为 Ubuntu 22.04、ROS 2 Humble、Nav2、Gazebo Fortress 和 `ros_gz_bridge`，ROS 侧采用兼容的 Python 3.10。在新样例目录中，仿真终端激活已安装本项目的环境后加载 ROS：

```bash
source /opt/ros/humble/setup.bash
python3 -m gazebo_trial.run_sim \
  --root ../agent-slam-data/demo-01 \
  --cpu-count 4 --backend agent_slam.nav2_demo
```

工作台在独立终端持续运行。这个公共样例使用合成地图和明确标记的 Gazebo 已知世界定位门控。RTAB 支撑的 `rtab-nav` 接入使用另行准备的地图与定位数据。公共样例固定 ROS domain 137、仅本机发现，应与其他 ROS 任务隔离。原生回执和分阶段迁移命令见 [HANDOFF.md](agent_slam/HANDOFF.md)。

## 双 Harness 验证与测试结果

项目已完成 **Codex + DeepSeek Harness（DSH）双 Harness 验证**。两条真实智能体路径经 MCP 接入机器人能力接口，复用宿主侧的持久记忆、任务和执行状态。

| 验证路径 | 已记录结果 | 阶段 |
| --- | --- | --- |
| Codex CLI / 原生 MCP | C0 与完整记忆闭环通过；登记、原文写入、历史读取及全新 Codex 会话回读通过 | 2026-10-26 |
| DeepSeek Harness / 官方 DeepSeek API | 全新会话三轮完成报告回忆、能力查询和执行器待配置状态下的导航申请，能力权限、模型路由及结果回填校验通过 | 2026-12-02 |
| DeepSeek Harness / Gazebo-Nav2，前期 Kimi 基线 | 七轮、三个模型会话；两个导航目标各派发一次，迁移后新会话查回原文和两次结果 | 2026-12-02 |
| v0.4.1 工程回归 | 干净安装后 130 项离线/源码检查通过 | 2026-12-02 |
| 记忆增长与恢复 | 12 个新增地点、192 条新增报告、八次地图发布，恢复后核对原文与七张业务表；v0.4.1 另通过八条报告、两次发布的短恢复验收 | 2026-12-02 |
| GitHub Actions | 公开仓库完成安装检查、离线回归和工作台短恢复验收 | 2026-12-03 |

公共仿真采用差速车，四足执行桥接、传感器报告与客户环境接入列入后续阶段。

运行可复现的离线检查：

```bash
python3 -m agent_slam.check --output ../agent-slam-check-01
python3 -m agent_slam.growth_acceptance \
  --output ../agent-slam-growth-01 --places 2 --cycles 2
```

每次使用新的输出目录。`--recorded-fixture PATH` 可加入已有实录输入，目录需包含 `A.db` 与 `snapshots/graph_0.json`。GitHub Actions 持续执行离线检查和短恢复验收，运行结果见 [Actions](https://github.com/yltpsd/agent-lifelong-slam/actions)。

## 开源复用、维护与后续工作

| 组件 | 复用方式 |
| --- | --- |
| [EvergreenSLAM](https://github.com/ThomasZB/EvergreenSLAM) | 复用 Python `egs` 适配器，锁定提交 `cf6bae40400178610ee0583f5fdde8fde05a2872`，保留原始声明和文件哈希 |
| [RTAB-Map](https://github.com/introlab/rtabmap) | 经实录与在线适配器提供外部地图几何和数据库能力 |
| [Nav2](https://github.com/ros-navigation/navigation2) / [Gazebo](https://github.com/gazebosim/gz-sim) | 提供外部规划、执行与仿真能力，保留公共世界文件的来源 |
| 本项目 | 补充可信用户回合、机器人能力接口与 Gateway、持久任务、M0 事务、地图/绑定审核、工作台及恢复机制 |

冷备份、异地恢复和容量限制见 [MAINTENANCE.md](agent_slam/MAINTENANCE.md)。当前默认最多 1,000 条持久任务、每个 M0 目录 1 GiB，保留地图代次会继续增加总存储量；归档和更大规模运行属于后续工作。

下一阶段包括完整 DeepSeek 导航矩阵、四足实机执行桥接、真实观测接入、客户内网模型与身份对接，以及更长期的容量和保留策略验证。

## 许可证与仓库内容

新增应用代码采用 Apache-2.0，见 [LICENSE](LICENSE)、[NOTICE](NOTICE) 和 [THIRD_PARTY.md](THIRD_PARTY.md)，上游文件保留原始归属。项目使用 OpenAI Codex 辅助开发与验证，当前 Harness 接入固定使用 DeepSeek 官方 API。

凭据、连接能力、模型对话、实录地图和运行数据放在仓库之外。`SOURCE_MANIFEST.json` 记录本次源码文件校验值。备份、发布审核和人工对账由宿主管理入口承接。
