# 记忆维护、备份与恢复合同

管理命令在 Linux/WSL 本地运行，不属于机器人能力接口（MCP）。执行前停止同一数据目录的工作台、仿真主管和执行器。备份命令获取它们使用的所有者锁；仍有写入者时返回 `BACKUP_SOURCE_BUSY`。

## 保留哪些记录

地点 UUID、报告原文、来源、任务身份、请求幂等记录、地图发布历史、绑定确认和人工对账均持久保存。后续更正使用一条新报告，原报告保留其原文和时间。机器人能力接口可以按报告找地点，分别读取原文与任务记录。

Evergreen/M0 的实体、Markdown 正文及事务日志是记忆依据；运行时 SQLite 保存任务、回执和报告来源。`index.tsv` 与 `.state/entity_index.json` 是派生索引，启动 M0 时可从实体记录重建。删除派生索引的验收只在已恢复的测试副本中进行。

当前没有自动删除旧报告或任务的策略。M0 的地点停用与其他人工维护能力继续遵循其原有权限，模型接口未开放删除或归档权限。原文与更正说明可同时被检索，模型应根据来源和时间说明它们，设备状态需要实际观测证据。

## 创建与核对备份

`--source` 指向包含 `workbench` 的数据目录，例如 README 的 `local-state/nav2-demo`。目标目录必须是新的目录并位于源目录之外。

```bash
python3 -m agent_slam.backup create \
  --source ./local-state/nav2-demo \
  --destination ./local-state/backups/demo-01
python3 -m agent_slam.backup verify --source ./local-state/backups/demo-01
```

备份保留工作台、各发布代次的记忆和任务库、审核数据库、已持久化的执行回执、记忆种子和地图目录。被地图 manifest 引用的数据库、图和指纹索引即使位于数据目录之外，也会复制并按原 manifest 哈希核对。原始采集目录不默认复制；记忆里的附件属于备份范围。

这是停止写入者后的冷备份。SQLite 主文件与已提交 WAL 一起复制，SHM 可重建；复制后核对数据库完整性。工作台连接文件、进程锁、执行器心跳、导航栅格和旧仿真进程身份不进入恢复集。备份先写独立暂存目录，所有数据和清单落盘后才发布目标目录。失败的 `.pending-*` 目录保留供诊断。

默认备份上限为 5 GiB，可由本地管理员通过 `--max-bytes` 调整。备份未压缩，并保留已有发布代次，应为快照预留独立空间。`BACKUP.json` 的哈希用于检测文件变化，备份的访问权限仍由宿主文件系统管理。

## 在新目录恢复

```bash
python3 -m agent_slam.backup restore \
  --source ./local-state/backups/demo-01 \
  --destination ./local-state/restored-demo
python3 -m agent_slam --root ./local-state/restored-demo/workbench \
  --backend nav2-sim --test-mode --port 3991
```

恢复目标必须不存在，损坏或缺失的文件在创建目标前被拒绝。恢复写入新目录，原数据目录和备份保留。普通离线工作台使用其原来的 `offline` 或 `recorded` 后端；`--test-mode` 与原工作台一致，当前恢复保持原有用户身份。

恢复目录的 `.agent_slam_restore.json` 只映射存储位置。原文、任务载荷、审核计划、已确认请求和它们的哈希保持原样。恢复后的地图读取只使用恢复集内的资产，不回退到原始目录。可以再次备份并恢复到第三个位置，路径映射会组合保留。

恢复不会启动模型或 Nav2。工作台启动会中断旧工具回合、发放新的连接能力；旧票据与旧页面会话不能继续调用。执行器没有可复用的健康心跳，导航初始关闭。旧 `HELD` 和 `WAITING_REVIEW` 状态保留，后续执行仍遵循原目标身份、真实回执、人工对账及新鲜定位条件。

恢复后的同一确认或结案请求沿用原 request ID，命中原回执。改变选择而复用该 ID 仍会被拒绝。未知目标保留原 UUID 和发送次数；恢复本身不把未知结果改成成功。

## 增长与恢复验收

```bash
python3 -m agent_slam.growth_acceptance \
  --output ../agent-slam-growth-01 --places 12 --cycles 8
```

该命令通过正常 HTTP 工作台输入、机器人能力接口查询和管理入口，生成 12 个地点、8 轮独立会话、192 条报告及 8 次地图发布。它关闭源工作台后备份，把源目录改名使原路径不可用，在新目录恢复，删除测试副本的派生索引，再启动工作台逐条读取原文并核对旧任务。输出 `summary.json`、工作台日志和可再次启动的数据目录。原输入和备份都保留。

这是脚本协议验收，没有模型推理或导航动作。每个阶段记录报告数量、一次历史报告查找耗时及存储用量。默认最多使用四个 CPU 核心、降低进程优先级，不调用 GPU。可用 `--places 2 --cycles 2` 进行短验收。

当前资源限制为：运行时默认最多 1,000 条持久任务；单个 M0 记忆目录默认 1 GiB，附件总额 256 MiB、单附件 8 MiB、单份笔记 64 KiB。地图发布保留完整旧代次，数据目录总体大小可能超过单个 M0 目录的限额。任务计数不会因重启或换图清零；达到限额时拒绝新的任务写入，既有查询和取消流程仍可使用。生产环境的归档、容量扩展与长期性能需在其数据规模下另行验收。

## 发布检查

独立源码导出包含 `.github/workflows/ci.yml`，在安装包后运行离线检查和短增长恢复验收，只上传日志和摘要。工作流文件准备好后，实际 GitHub Actions 结果由发布后的仓库运行产生。动作版本按 [checkout](https://github.com/actions/checkout)、[setup-python](https://github.com/actions/setup-python) 和 [upload-artifact](https://github.com/actions/upload-artifact) 的官方用法核对。

新增应用代码采用仓库所有者已选定的 Apache-2.0，上游许可与来源保留。备份、原始地图、实验数据、连接能力和模型凭据不进入源码候选。GitHub Actions 文件已在本地核对，实际托管运行结果需在仓库发布后查看。
