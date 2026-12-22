# 独立批量下载

适用于全平台关键词采集和事件清单 Excel。复用仓库 `batch.local`、`batch.cli`、`batch.jobs`、`batch.export`，以及 `README.md` 的独立下载说明。

## 本机任务

服务根目录下使用现有 Python 3.11 环境。若环境缺失，再按 `environment.yml` 或 `requirements.lock.txt` 配置，并安装 Playwright Chromium。批量模式要求 Docker Desktop、Postgres、Redis，以及已有的 `.env` 和 `.env.standalone`。后者应指向 `download_standalone_db`、`STANDALONE_MODE=1`、`REDIS_KEY_PREFIX=standalone` 和默认本机 API `127.0.0.1:18001`。

```powershell
conda activate meltwater-download
python -m batch.local run --name '示例事件' --keyword '("海洋" OR "海事") AND "合作"' --from 2026-11-01 --to 2026-11-07
python -m batch.local run --excel 'D:\data\事件清单.xlsx' --out 'D:\data\results'
```

`--out` 是结果根目录，`--poll` 轮询间隔默认 20 秒，`--label` 可指定 Excel 批次名称。用户提供的检索表达式应完整作为一个参数传入。旧版 PowerShell 的原生命令引号若造成歧义，改用 Python 参数列表调用或生成临时事件清单。

Excel 输入由 `batch.jobs.load_events` 解析，可含多个工作表，每个有有效表头的工作表均会处理。输入格式如下。

| 事件名称 | 关键词表达式 | 时间范围 |
|---|---|---|
| 示例事件 | （实际用户表达式） | 2026-11-01 至 2026-11-07 |

事件名称也接受 `舆情事件名称`。时间范围分隔符支持 `至`、`到`、`~`、`—`、`–`。`最多条数` 是已废弃列。空行自动跳过，字段缺失或日期无效会报错。提交前可直接调用 `batch.jobs.load_events(Path(...))` 校验并统计有效事件。

批量使用宽松关键词语法，运算符大小写不敏感。如果用户要求使用融文严格 UI 语法或指定平台、国家、保存搜索 ID，转用直接下载路径。每个事件按 30 个包含首尾日的日期窗入队，按日采集，默认按相关性排序。`batch.local` 会准备本机依赖及独立数据库，启动/复用独立 API，启动 Worker、提交并轮询，退出时停止本次启动的进程。Docker 数据库和 Redis 继续运行。日志位于 `data/local_run/api.log` 和 `data/local_run/worker.log`。

## 结果与补采

每次提交产生 `out/<时间>-<批次名>/submission.json`、`说明.txt` 和每个有成功数据的事件的 51 列 XLSX。同名事件输出文件名可能带 `-2` 等后缀。`batch.export.write_merged_excel` 按文档 ID 跨窗口去重，超出工作表容量时自动分表，并通过临时文件写出结果。

`python -m batch.cli status --submission <目录>` 检查指定提交，同时同步任务状态及导出。该操作依赖对应独立 API 及数据库可用。

状态终结后仍需核对每个窗口。`event_rollup` 对混合成功及失败的窗口可能显示“已完成”且附错误详情。它只为 `completed` 且有数据的窗口导出，`partial` 窗口的已提交数据可能被遗漏。既有 `submission.json` 主要保存提交时的任务 ID 和参数，实时状态应从 API 或新生成的 `说明.txt` 核实。

Worker 中断后任务没有自动续跑机制。重试时先核对真实的任务状态和已有输出。有失败窗口时针对原条件补采，合并时按 `document_id` 去重；保留旧结果并核验合并后的覆盖和数量。零命中事件通常只有说明，无空 XLSX；需要结合错误字段区分服务异常。

## spider1 远程执行

当用户选择在配置好的 spider1 执行时使用。需要已有 SSH 连接且服务器独立 API 和 Worker 正常运行。这些命令会把用户的任务文件或检索参数提交到服务器。

```powershell
.\scripts\standalone.ps1 submit -Excel 'D:\data\事件清单.xlsx'
.\scripts\standalone.ps1 status -Submission 'out/<提交目录名>'
.\scripts\standalone.ps1 pull -Submission 'out/<提交目录名>' -ToDir '.\out'
```

提交会立即返回。保存本次 `SUBMISSION` 路径，定期查询该路径直至终结，再拉取并核验文件。还可用 `list` 查提交列表。脚本默认使用 `%USERPROFILE%\.meltwater-standalone-last.txt` 作为上次任务回执，显式指定本次提交路径可避免混淆。

A11 是现网九平台业务路径，使用独立于本任务的端口 18000、数据库 `download_db`、队列和服务。其接口参见 `API.md` 和 `app/main.py`，按用户明确的 A11 请求使用对应路径。
