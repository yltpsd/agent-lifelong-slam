# DeepSeek Harness 测试交接

当前交接面向单用户 Linux/WSL 工作台，启动和接口说明见本目录的 `README.md`。使用正常 `agent_slam` 入口进行测试，历史 `MigrationTrialWorkbench` 中的歧义注入仅用于回放旧实验。

2026-12-02 路由修订：v0.4.1 起默认显式使用 **DeepSeek 官方 API**，`provider=deepseek-official`、`model=deepseek-flash`、`reasoningEffort=high`；不再继承 Moonshot 或其他客户端默认项。官方 Messages API 根地址固定为 `https://api.deepseek.com/anthropic`。先在 Harness 的 Models 页面配置 DeepSeek API 的 `DEEPSEEK_API_KEY`，不要选择账号登录的 `deepseek-account` 提供者。官方支持的接口地址见 [DeepSeek 文档](https://api-docs.deepseek.com/)。

## 从这里开始：连续使用的宿主 Runner

新增应用代码采用 Apache-2.0。使用独立导出的源码包，在 Linux/WSL 的 Python 3.10+ 虚拟环境运行 `python3 -m pip install .`。先做离线检查，再启动工作台和 Runner。所有状态目录使用新目录，旧实验保留。

```bash
python3 -m agent_slam.check --output ../check-01
python3 -m agent_slam.fixture --root ../local-test-01
python3 -m agent_slam --root ../local-test-01/workbench \
  --backend recorded --test-mode --port 3991
```

这个录制地图样例的导航关闭，可测试记忆、地图迁移和拒绝派发。启用 Harness 的本地 MCP 控制服务后，Linux Harness 在另一个终端运行：

```bash
python3 -m agent_slam.dsh_runner \
  --connection ../local-test-01/workbench/run/connection.json \
  --workdir ../local-test-01/harness-runner \
  --provider deepseek-official --model deepseek-flash --reasoning-effort high
```

实际已验证的是 Windows Harness + WSL 代理。此时 Runner 在 Windows 上运行，profile 使用 Windows 用户目录；工作台和能力接口代理在 WSL。先在 Windows 的独立虚拟环境安装同一个源码包，然后用 PowerShell：

```powershell
# 当前目录为解压后的独立源码包；两套环境安装同一份代码。
py -3 -m venv .venv-host
& ./.venv-host/Scripts/python.exe -m pip install .
& ./.venv-host/Scripts/python.exe -m agent_slam.dsh_runner `
  --connection 'D:/agent-slam-state/local-test-01/workbench/run/connection.json' `
  --workdir 'D:/agent-slam-state/local-test-01/harness-runner' `
  --provider deepseek-official --model deepseek-flash --reasoning-effort high `
  --wsl-distro Ubuntu-22.04 `
  --wsl-python /absolute/path/to/installed/linux/venv/bin/python
```

将示例 Windows 状态路径替换为实际路径；WSL 端访问同一目录时使用 `/mnt/d/agent-slam-state/...`。`--wsl-python` 必须是已安装此包的 Linux 解释器绝对路径。Runner 通过回环地址访问工作台；本机 WSL 的 localhost 转发需可用。远程工作台可用 SSH 本地端口转发，并保持连接文件中的 URL 与实际转发端口一致。

默认 Harness 地址为 `http://127.0.0.1:8391/mcp`；可用 `--harness-url` 指定。默认 profile 为 `.dsh/profiles/desktop/cordis.patch.yml`，可用 `--profile` 指定。控制服务若要求认证，由本机环境提供 `DSH_MCP_TOKEN`，不要把它放入提示、命令参数或测试记录。Runner 显式选择上述官方 API 路由；提供者或模型不可用时停止，不回退到客户端默认项。

从旧版升级需使用新的 Runner workdir，继续使用原工作台目录。旧 Runner 的未锁定模型会话保留为历史，不自动接管到新模型；地点记忆和任务账本不因此复制或清空。指定其他官方模型可用 `--model deepseek-v4-pro`，其行为需单独验收。

在工作台页面输入原文并选择本轮许可，答复会自动回到页面。同一个页面 conversation 连续多轮；新建 conversation 验证空白模型会话。默认持续处理；`--max-jobs 3` 可处理三轮后退出，`--once` 只执行一次轮询或恢复步骤。每个回合最多八次业务调用，旧轮导航许可不延续。

正常停止用 Ctrl+C。已完成回合的 Runner 会归档自己创建的模型会话并移除自己添加的配置段。若仍有未确认模型结果，保留状态目录与预设，票据先置空；用相同参数和同一 `--workdir` 重启，先回读旧 session。不要删除状态或重发用户输入来绕过 `WAITING_MODEL_REVIEW`。`--cancel-pending` 只取消本 Runner 的模型活动，业务导航取消仍需对原任务操作。不能确认发送边界时继续保留待核对。

## 可重复的模型验收

先在页面按下面的顺序手测，再选择自动驱动；原文由测试人输入，候选确认走正常页面。模型调用顺序、参数和答案不预填。

| 用户操作 | 必须核对 |
| --- | --- |
| “上次说漏水的地方” | 同一地点、完整用户原文、来源与旧任务；新增导航为零 |
| “现在能去吗？先告诉我能不能去。” | 查当前能力，不派发；不可用时说明具体原因 |
| 明确“去配电柜一次”并勾选本轮导航 | 未就绪零新任务；就绪只创建一次新任务、派发一次 |
| 页面发布 B，新会话只问旧地点 | 原文、地点身份和旧结果仍在；两个候选先澄清 |
| 页面确认候选 11，再查询 | 仅改变绑定，不派发；未有新鲜 B 定位门控时仍关闭导航 |
| B 门控确认后再次明确前往并授权 | 新目标一次、原目标不重发；原生结果单独保留 |
| 再建空白会话问旧地点 | 查回原文、两次任务及对账状态，查询零派发 |

不可导航自动用例使用新建的 `nav2_demo`，不启动仿真，工作台使用 `--backend nav2-sim --test-mode`。Runner 设 `--max-jobs 3` 后运行：

```bash
python3 -m agent_slam.dsh_acceptance \
  --connection TEST_ROOT/workbench/run/connection.json \
  --runner-workdir RUNNER_DIRECTORY \
  --fixture TEST_ROOT/fixture.json --output NEW_EVIDENCE_DIRECTORY
```

原生 Gazebo/Nav2 用例先按 README 启动新样例并等到 ready，Runner 设 `--max-jobs 7`。以下分阶段命令都使用同一 `--output` 和同一 fixture：

```bash
python3 -m agent_slam.dsh_nav_acceptance --connection CONNECTION --fixture FIXTURE --output EVIDENCE --stage initial
python3 -m agent_slam.dsh_nav_acceptance --connection CONNECTION --fixture FIXTURE --output EVIDENCE --stage migrate
python3 -m agent_slam.dsh_nav_acceptance --connection CONNECTION --fixture FIXTURE --output EVIDENCE --stage confirm --node 11
# 停止本例的仿真主管，确认 stopped.json，再用原 run_sim 命令重启。
# nav2_demo 在重启时读取工作台当前已发布地图；等到 B 的新鲜门控 ready。
python3 -m agent_slam.dsh_nav_acceptance --connection CONNECTION --fixture FIXTURE --output EVIDENCE --stage migrated-go
python3 -m agent_slam.dsh_nav_acceptance --connection CONNECTION --fixture FIXTURE --output EVIDENCE --stage final
```

自动驱动使用正常 UI HTTP、机器人能力接口和操作员接口，不直接改运行 JSON。它只检查可审计的原文、任务增量与原生回执；模型关于可用性、歧义及设备状态的措辞仍需读原生轨迹复核。仿真导航不提供漏水传感器观察。

## 此前 v0.4.0 的真实验证基线

v0.4.1 的 DeepSeek 官方 API 三轮重测已通过：回忆、只问能力、明确要求前往但执行器不可用，零新任务。实际每步路由均为 `deepseek-official / deepseek-flash / high`，符合约定的能力集合，同一 MCP 服务进程跨轮换票据。正常结束后归档自己的模型会话并清理临时预设。首两轮业务请求通过但清理被 Harness 的 YAML 排版/字符串折行阻止，失败基线保留；安全结构核对修复后，用全新会话重测通过。

DeepSeek 本轮只重测上述三轮；以下七轮原生导航与迁移结果保留为 Kimi 历史证据，未改写为 DeepSeek 已通过。

最后一轮 DeepSeek 在执行器未配置时仍提交了 inspect_place 申请，Gateway 在接纳前拒绝，因此没有新增任务或目标。零派发由宿主权限与能力校验保证，不依赖模型自行克制。

Harness 0.2.2-rc.3 / dsh-ai-chat-mcp 0.2.0，沿用默认 moonshotai-cn/kimi-k3。不可导航三轮通过，同一服务进程换票据，授权分别 false/false/true，零新任务。可导航与迁移共七轮、三个模型会话通过；两次目标 [0,0,0] 与 [4,0,0] 各派发一次，原生成功码均为 4，仅新增两条导航报告。一次实际等待超时由回读同一 session 恢复，prompt 未重发。

工作站仿真限 CPU 8–11、nice 10，无 GPU。使用公共差速车世界与合成地图、已知世界门控；真实 RTAB 数据回归单列，四足动力学和实机传感器尚待现场阶段。测试工作台、仿真和专用 SSH 已退出，用户启动的 Harness 保留运行。早期失败记录、原生轨迹和独立核验保留在本地工程的 reports 中，不进入公共源码包。

## 交付变化

- 机器人能力接口统一输出地点绑定审核和任务对账信息。
- 页面展示有观测对应证据的绑定候选，确认使用地图代次、绑定修订和操作员回执。
- 登记、报告写入与历史复核可在导航关闭时使用。取消动作也可在此状态下请求。
- 未知旧任务可在执行器补充有效终态后结案，原目标身份、发送次数和报告幂等键保留。
- 任务历史支持分页，导航任务优先返回，继续分页时检查任务事件版本。
- 外部模型使用 `agent_slam.mcp` 领取可信用户回合，并调用同一机器人能力接口。

## 建议的接手顺序

1. 在独立目录运行 `python3 -m agent_slam.check --output NEW_DIRECTORY`。保留 `tests.log` 和 `summary.json`。
2. 创建 `agent_slam.fixture` 合成案例，使用 `recorded` 后端启动正常工作台。
3. 在页面提交“上次说漏水的地方”，保存原文的许可保持关闭。Harness 通过 MCP 领取该回合。
4. 核对模型返回的地点、原报告、来源和任务。查询阶段动作表应无新增。
5. 在页面发布 B。对同样的问句建立空白 Harness 会话，核对绑定待确认、两个候选和澄清问题。
6. 页面选择节点 10 或 11 并填写核对说明。仅确认绑定，再查询一次，动作表仍应无新增。
7. 明确请求前往并勾选本轮导航授权。合成录制地图后端的导航保持不可用，拒绝派发。Gazebo 后端需另测就绪时发一次、未就绪时发零次。
8. 重启工作台，建立新会话，核对地点、原文和确认记录仍然存在。不得将 Harness 里的旧答复作为记忆存储证据。

通用 Nav2 仿真样例见 README 的“独立 Gazebo/Nav2 样例”。先运行自动协议集成测试，再用 Harness 对同一机器人能力接口做真实模型验收。协议测试记录真实 Nav2 回执，但不会调用模型，不替代 Harness 的工具选择和多轮行为测试。独立样例的定位门控来自明确标记的 Gazebo 已知世界，仅用于执行接口验收。

执行器重启时，门控尚未确认可能触发原目标取消。原生取消码为 5；宿主任务可能为 `FAILED/ACTION_CANCELLED`，或在能力失效时进入等待状态。`get_task` 和 `read_place(view=tasks)` 的 `execution_result` 保留原动作、目标 UUID、执行会话和原生状态码。保留这次结果，只有新的明确请求才创建新导航；任务失败和原生目标取消应分别向用户说明。

确认接口的重复请求沿用同一个 request ID。更换候选却复用该 ID 应返回幂等冲突。发布下一张地图后，旧表单应返回过期或代次不符。无对应证据的候选不能通过此确认入口直接写入几何。

## MCP 接入

Linux/WSL 内的固定命令为 `python3 -m agent_slam.mcp --connection CONNECTION_FILE --claim-next`。在客户端建立连接前，先通过工作台提交本轮原文。每个连接只领取一个回合，连接结束后再重新连接处理下一轮。

这条自动领取入口适合连接生命周期明确等于一个用户回合的客户端。DeepSeek Harness 0.2.2 的 stdio 连接会先启动探测进程，再启动服务进程；持续客户端不能把连接初始化当作用户回合开始。对此使用下述宿主票据代理。

### 探测与持续连接

受信宿主通过 `/runner/claim` 领取工作台原文和本轮票据，把本机 URL 与该票据写入本地票据文件。模型不接触宿主管理令牌。代理入口为：

```bash
python3 -m agent_slam.host_mcp --ticket-file HOST_TICKET_FILE
```

`initialize` 和 `tools/list` 不领取或结束回合，探测进程退出也不结算任务。票据为空时仍可发现机器人能力接口，但业务调用被拒绝。宿主领取新回合后原子更新该文件，同一连接的下一次调用读取新票据；旧授权失效后不能继续使用。每个工具结果的 `host_context` 给出当前记录许可、导航许可和原文引用。宿主必须等模型回合实际结束，再通过 `/runner/complete` 记录答复；超时观察不代表模型结束，不能直接重发。

Harness 原生接入的已验证预设使用普通 persona 合成（`complete: false`），从而保留 MCP 提供的合同。不能用 `complete: true` 的短 persona 覆盖全部系统提示。工具限制也不能用空的继承允许集遮蔽预设内的 MCP 工具；应保留 `mcp__lifelong_memory__*` 机器人能力接口，排除其他全局工具。

自动宿主 Runner 负责上述领取、切票据、模型结束回读和幂等结算，已通过本文件开头列出的连续模型与原生导航场景。这一节保留底层代理合同，便于其他客户端适配。

Harness 配置中的 Python 应填写安装该项目的虚拟环境解释器绝对路径，例如项目目录下 `.venv/bin/python`。客户端另起进程时也使用这个路径，避免取到系统的另一套 Python。

Windows 上的 Harness 可将 `wsl.exe` 作为 command，并把以下列表作为 args，替换项目路径和工作台状态路径。

```json
[
  "-d", "Ubuntu-22.04", "--cd", "PROJECT_DIRECTORY",
  "--", "env", "PYTHONPATH=offline_memory", "PYTHONDONTWRITEBYTECODE=1",
  "PYTHON_EXECUTABLE", "-m", "agent_slam.mcp",
  "--connection", "WORKBENCH_CONNECTION_FILE", "--claim-next"
]
```

在独立导出的工程中，已安装包时可以省略 `PYTHONPATH=offline_memory`。此配置只连接本机工作台，模型账户与推理服务由 Harness 管理。MCP 初始化包含工作台原文、授权和会话历史，不预设正确工具或参数。

本轮业务验收在客户端只启用该能力接口服务，并按原生轨迹核对调用。管理员凭据留在宿主端。

## 证据要求

记忆维护验收可先运行 `python3 -m agent_slam.growth_acceptance --output NEW_DIRECTORY --places 2 --cycles 2`。该流程通过正常工作台写入，备份后在另一目录恢复并重建派生索引。完整增长用例及备份命令见同级 `MAINTENANCE.md`。这些管理操作在宿主 CLI 执行，模型侧能力集合保持原有约定。

模型测试应保存用户原文、模型和参数、原生工具调用及工具结果、最终答复。将它们与工作台 `audit`、`transport_calls` 和任务库对照。报告入库还应核对原文及 M0 正文哈希。模型回答“已完成”时仍要检查任务终态和执行器回执。

默认源码检查将依赖实录数据库的一项测试列为外部数据待验证。指定 `--recorded-fixture` 后必须存在真实输入并通过该项。Gazebo 验收另外保存运行标识、定位依据、原目标 UUID、发送事件和终态。

## 后续现场与发布工作

四足机器人当前使用已定义的执行接口合同，现场桥接、真实传感器观察和实机回执需要分别适配及验收。客户部署还需其身份认证和权限模型。当前已验证的宿主为单用户本机工作台。

新增应用代码已选定 Apache-2.0，Evergreen 原始 LICENSE/NOTICE 和 Gazebo 示例来源随源码保留。使用 `export_source.py` 的显式清单生成候选，核对 `SOURCE_MANIFEST.json`，排除连接文件、地图、历史工作区和账号信息。GitHub 发布仍由所有者完成本地测试后安排，当前没有推送公共仓库。
