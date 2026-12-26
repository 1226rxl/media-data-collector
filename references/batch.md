# 独立批量下载

适用于全平台关键词采集和事件清单 Excel。每个事件以本行检索式及日期为准，不继承默认搜索中的旧来源、国家、语言或站点筛选。需要限定来源、国家、语言或复现保存搜索时，逐事件使用[直接下载](direct.md)。复用服务中的 `batch.local`、`batch.cli`、`batch.jobs`、`batch.export`，并参考 Skill 根目录 `README.md` 的安装说明。

## 本机任务

先按 [Skill 采集确认与预检规则](../SKILL.md) 等待确认。批量任务在启动本次 Worker 和提交前逐事件检查每天的命中量。任何事件超限都将暂停整批，保留各日统计输出。仅统计时加 `--preflight-only`。用户明确接受缺口后，使用原清单和 `--accept-daily-cap <预检编号>` 重新运行。程序会复查超限情况。远程任务在与 Worker 使用相同账号及配置的服务器运行预检。

在目标项目根目录执行。以下 `$runner` 为 README.md 配置的 `run.py` 绝对路径。浏览器模式需 Windows、Docker Desktop（或 Docker Engine/Compose）、Postgres 和 Redis。可传 `--search-id <结果链接或数字ID>`，没有链接时用最近搜索或登录后选择。预检完成后将搜索 ID 与当前会话绑定，Worker 无法恢复该会话时停止。先重新登录并核验任务进度，再补采。安装器自动生成 `.env` 和 `.env.standalone`。后者的数据库应指向 `download_standalone_db`、`STANDALONE_MODE=1`、`REDIS_KEY_PREFIX=standalone` 和默认本机 API `127.0.0.1:18001`。

```powershell
python $runner batch run --name '示例事件' --keyword '("海洋" OR "海事") AND "合作"' --from 2026-11-01 --to 2026-11-07
python $runner batch run --excel './events.xlsx' --out './results'
```

默认输出到调用项目的 `outputs/`。`--out` 指定其他结果根目录，`--poll` 轮询间隔默认 20 秒，`--label` 可指定 Excel 批次名称。用户提供的检索表达式应完整作为一个参数传入。旧版 PowerShell 的原生命令引号若造成歧义，改用 Python 参数列表调用或生成临时事件清单。

Excel 输入由 `batch.jobs.load_events` 解析，可含多个工作表，每个有有效表头的工作表均会处理。输入格式如下。

| 事件名称 | 关键词表达式 | 时间范围 |
|---|---|---|
| 示例事件 | （实际用户表达式） | 2026-11-01 至 2026-11-07 |

事件名称也接受 `舆情事件名称`。时间范围分隔符支持 `至`、`到`、`~`、`—`、`–`。`最多条数` 是已废弃列。空行自动跳过，字段缺失或日期无效会报错。提交前可直接调用 `batch.jobs.load_events(Path(...))` 校验并统计有效事件。

批量使用宽松关键词语法，运算符大小写不敏感。如果用户要求使用融文严格 UI 语法或指定平台、国家、保存搜索 ID，转用直接下载路径。每个事件按 30 个包含首尾日的日期窗入队，按日采集，默认按相关性排序。`batch.local` 会准备本机依赖及独立数据库，启动/复用独立 API，启动 Worker、提交并轮询，退出时停止本次启动的进程。Docker 数据库和 Redis 继续运行。日志位于 `data/local_run/api.log` 和 `data/local_run/worker.log`。

## 结果与补采

每次提交产生 `outputs/<时间>-<批次名>/submission.json`、`说明.txt` 和每个有成功数据的事件的 51 列 XLSX。同名事件输出文件名可能带 `-2` 等后缀。`batch.export.write_merged_excel` 按文档 ID 跨窗口去重，超出工作表容量时自动分表，并通过临时文件写出结果。

`python $runner queue status --submission <目录>` 检查指定提交，同时同步任务状态及导出。该操作依赖对应独立 API 及数据库可用。

状态终结后逐窗口核验。新版独立 Worker 将无异常且无数据的窗口记为 `completed` 且数量为零，有异常时按是否已有数据记为 `partial` 或 `failed`。有数据的 `completed` 和 `partial` 窗口合并去重并导出。出现缺口时，本地 `batch run` 返回非零，保留已写出的文件并检查 `说明.txt` 的失败时段、窗口入库合计及实际导出条数。`queue status` 成功只表示状态查询执行完毕。

`submission.json` 记录提交时的任务 ID 和参数，实时状态从 API 或更新后的 `说明.txt` 核实。旧版服务可能把部分失败误标为完成，也可能把空结果记为失败。历史 XLSX 不自动覆盖，核实其是否已包含部分成功窗口，再决定补采或重新导出。

新提交使用独立任务标识。不要通过反复提交查询旧任务，应使用原来的提交目录。Worker 中断后任务没有自动续跑机制。重试时先核对真实的任务状态和已有输出。有失败窗口时针对原条件补采，合并时按 `document_id` 去重；保留旧结果并核验合并后的覆盖和数量。零命中事件通常只有说明，无空 XLSX；需要结合错误字段区分服务异常。

## 远程执行

当用户选择在自己配置好的服务器执行时使用。需要现有 SSH 连接且服务器独立 API 和 Worker 正常运行。将事件表上传到服务器后，在远端服务目录运行以下命令。

```bash
python -m batch.cli submit --excel /path/to/events.xlsx
python -m batch.cli status --submission 'outputs/实际提交目录名'
python -m batch.cli list
```

预检通过后提交并返回。保存本次 `SUBMISSION` 路径，定期查询该路径直至终结，再通过已配置的 SSH/SCP 拉取并核验文件。若使用其他远程脚本，先确保执行了同等预检，并明确指定本次提交路径。

A11 是原服务的九平台业务路径，使用独立于本任务的端口 18000、数据库 `download_db`、队列和服务。已有服务的相应接口说明及 `app/main.py` 可作为参考，按用户明确的 A11 请求使用对应路径。
