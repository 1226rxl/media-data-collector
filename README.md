# Media Data Collector · 媒体数据采集

把 Skill 安装一次，在各个研究项目中分别导出融文（Meltwater）数据。支持保存搜索、布尔表达式、日期及平台筛选、断点续采、原始 JSON 和标准 51 列 Excel。仅使用本人有权访问的账号及搜索。仓库不含账号、查询模板、浏览器或采集结果。

## 1. 安装到本机

建议使用 64 位 Python 3.11。安装器最低要求 3.11，锁定依赖以 Windows Python 3.11 为主要测试环境。完整安装需可访问 Python 包源和 Playwright 浏览器下载源。直接下载无需 Docker。批量任务另需 Docker Engine 和 Compose v2，Windows 可使用已启动的 Docker Desktop。macOS 和 Linux 请先确认系统支持对应的 Chromium 及其运行库。

使用发给你的修复版 ZIP 时，先解压到较短的可写路径，打开包含 `install.py`、`SKILL.md` 的目录。使用 Git 时请确认检出的版本同时包含 `run.py` 和 `examples/`。只有已发布该版本的仓库才包含下述新功能。不要把含个人配置的已安装目录发给别人。

**给 Codex 的安装提示词**

> 请使用我提供的 media-data-collector 源码目录或 ZIP，先检查 README.md、install.py 和 run.py，再使用 Python 3.11 执行 install.py --setup，安装到我的全局 Codex skills 目录。已有账号配置和下载结果请保留。使用新安装的 run.py 验证 direct、batch 和 queue 的帮助命令，说明配置文件位置和缺少的条件。由我在本机填写账号信息，请勿索取或展示密码、Token 和密钥。不要自动发起在线采集。以后从当前项目根目录运行，默认保存到该项目的 outputs 文件夹。

**Windows PowerShell**，在解压后的源码根目录执行

```powershell
py -3.11 install.py --setup
$codexRoot = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME ".codex" }
$skill = Join-Path $codexRoot "skills/media-data-collector"
$runner = Join-Path $skill "run.py"
py -3.11 $runner direct --help
py -3.11 $runner batch run --help
py -3.11 $runner queue submit --help
```

**macOS / Linux**，在源码根目录执行

```bash
python3.11 install.py --setup
skill="${CODEX_HOME:-$HOME/.codex}/skills/media-data-collector"
runner="$skill/run.py"
python3.11 "$runner" direct --help
python3.11 "$runner" batch run --help
python3.11 "$runner" queue submit --help
```

没有 `py` 或 `python3.11` 命令时，可用已核对版本的 Python 可执行文件替换。重开 Codex 或开启新会话，确认可识别 `$media-data-collector`。新终端需重新设置上面的路径变量。

| 选项 | 行为 |
|---|---|
| `python install.py` | 只复制文件并初始化本机配置，不安装依赖。可供已有兼容环境使用。 |
| `--setup` | 创建或修复虚拟环境，安装锁定依赖，执行 pip check，安装 Chromium，检查两种下载入口。 |
| `--skills-dir <目录>` | 指定 skills 父目录。默认使用 `$CODEX_HOME/skills` 或 `~/.codex/skills`。自定义位置应当能被当前 Codex 发现。 |
| `--setup --venv-dir <短路径>` | 使用个人专用的虚拟环境目录。首次请选择空目录，重试使用相同参数。 |
| `--service-dir <已有服务目录>` | 仅用于明确复用自己的兼容服务，生成本机 `service-path.txt`。配置和接口以该服务为准，旧服务可能不支持项目输出。可用 `run.py --bundled direct --help` 临时忽略旧指针。 |

常规虚拟环境位于 `download-service/.venv`。Windows 环境路径超过 95 个字符时，自动改用用户主目录下的 `.mdc/<安装目录摘要>`，避免 ensurepip 解包时路径超长。成功后将解释器位置记录在本机 `python-path.txt`。无需激活环境。更新时从新源码重跑原安装命令，保留现有 `.env`、`.env.standalone`、`config.yaml` 和历史任务。自定义环境请保留原参数。安装目录和源码目录应分开。

## 2. 配置自己的账号

安装后在本机用文本编辑器打开 **安装位置** 的 `download-service/.env`。不要把文件发到聊天、仓库或公共目录。只编辑以下四个键，保留安装器生成的数据库密码和 API 密钥。示例均为合成占位符，不可直接登录。

```dotenv
MELTWATER_USERNAME='researcher@example.invalid'
MELTWATER_PASSWORD='<请在本机填写>'
MELTWATER_ACCOUNT_ID='<本人账号ID>'
MELTWATER_SEARCH_ID='<本人保存搜索ID>'
```

- 账号和密码使用本人获准使用的融文登录信息。包含空格、双引号或 # 时请按 dotenv 语法加引号。企业单点登录、多因素认证或账号权限可能要求人工完成验证，请遵循组织规定。
- Account ID 可向本机构融文管理员确认。Search ID 可从本人 Explore 保存搜索链接的 `searchId` 参数取得。两者用途不同。直接下载可用 `--search-id` 临时覆盖默认搜索，批量模式需要默认搜索作为模板。
- 若已设置同名系统环境变量，请检查是否与预期服务配置冲突。不要把其他项目的 `.env` 复制到本服务。
- 首次安装生成 `.env` 和 `.env.standalone`。批量模式下两份配置中 PostgreSQL 连接密码需要一致，独立库为 `download_standalone_db`。默认端口为 Postgres 5434、Redis 6380、本机独立 API 18001。初次启动需要能获取 Compose 指定的数据库镜像。

## 3. 在不同项目中调用

在 Codex 中打开目标项目，用自然语言说明范围。Skill 会先展示采集参数，等待你明确确认后才登录或下载。你可以直接修改清单，核对更新后的参数再确认。批量任务整批确认一次。手动运行下方命令行示例会直接执行，不经过 Codex 的对话确认。

确认后自动预检每日命中量。每个事件每天不超过 10,000 条时继续，恰好 10,000 条会标记触顶。任一日超限时整批暂停，报告超限日期和预计缺口，等你选择按上限采集、调整条件或取消。预检每个事件日请求最多一条记录以获取总数，样本不计入交付。统计为当时的快照，实际下载可能变化。

命令行同样默认预检。加 `--preflight-only` 可只统计。退出码 3 表示超限暂停，决定接受缺口后才在原命令中加入 `--accept-daily-cap <预检编号>`，重新检查并继续。退出码 4 表示未能可靠统计，先排查问题。两者都不会启动本次正式下载或提交队列。

> 使用 $media-data-collector，采集「海洋 AND 教育」，北京时间 2025 年 1 月 1 日至 2 日，全平台，每个事件导出一份标准 51 列 Excel，核验条数和日期覆盖。

同时提供检索式和融文链接时，以本次检索式和明确筛选为准。比如链接只查美国新闻，本次只要求英语，则按英语检索，国家和来源均不受原链接限制。要沿用保存搜索的检索词和全部筛选，请明确说明“完全按链接设置下载”，并给出采集日期。命令行用 `--preserve-search` 配合 `--search-id`。

也可以在**目标项目根目录**执行下列命令。以下下载命令会访问真实服务，请在本人配置完成并确认采集范围后运行。示例为 PowerShell，其他系统将 `py -3.11 $runner` 换成 `python3.11 "$runner"`。

```powershell
# 默认搜索，完整结束日，导出 Excel 和 JSON
py -3.11 $runner direct --from '2025-01-01 00:00:00' --to '2025-01-02 23:59:59' --format both --resume

# 自定义目录，严格布尔表达式，默认按相关性降序采集
py -3.11 $runner direct --mw-operators '海洋 AND 教育' --from 2025-01-01 --to '2025-01-02 23:59:59' --format excel --out './results'

# 批量模式，可提交单事件或事件清单
py -3.11 $runner batch run --name '示例甲' --keyword '海洋 AND 教育' --from 2025-01-01 --to 2025-01-02
py -3.11 $runner batch run --excel './events.xlsx'
py -3.11 $runner queue list
```

新任务默认每天按相关性从高到低取数。多日结果按日采集和合并，不保证整份表按跨日相关性排列。直接下载可用 `--sort date` 改为每天最新优先。恢复旧任务时请沿用原排序，以便找到对应断点。

可以在命令类型之前指定 `--project-dir <已存在的项目目录>`。例如从其他目录执行 `py -3.11 $runner --project-dir '../项目甲' batch run --excel 'events.xlsx'`。相对输入文件与相对 `--out` 均以选定项目为基准，绝对 `--out` 直接生效。

| 位置 | 保存内容 |
|---|---|
| 项目甲/outputs/时间-direct/ | 直接下载的 JSON、Excel，取决于 `--format` |
| 项目乙/outputs/时间-批次名/ | 事件 Excel、说明.txt、submission.json |
| 服务/data/账号摘要/ | 查询模板、必要的本机缓存与续采断点，断点同时区分结果根目录 |
| 服务/data/local_run/ | 本机 API、Worker 运行日志 |
| 本机独立数据库及 Redis | 批量任务、文档、运行状态与缓存 |

同名任务目录自动加序号。未传项目路径时以进程的当前目录为准，命令行无法推断另一个编辑器窗口中的项目。配置中的 `output.dir` 仍供其他程序接口使用。CLI 交付目录由项目和 `--out` 决定。REST 服务和原有第三方服务有各自的输出规则。请将项目的 `outputs/` 和自定义结果目录加入项目自身的忽略清单。

**项目分目录只隔离交付文件。** 同一服务的批量任务共用数据库和工作进程。不同用户或不同账号应使用独立服务、系统用户和数据库。共用主机时请另外区分 Compose 项目名、数据卷及端口。不要在同一套运行中的服务里轮换多人的登录信息。

## 4. 离线样例与验收

[合成清单](examples/events.csv) 展示「事件名称、关键词表达式、时间范围」三列。批量入口读取 XLSX。可用装好依赖的解释器在目标项目中生成样例，无需登录。脚本拒绝覆盖同名文件。

```powershell
$python = (Get-Content -LiteralPath (Join-Path $skill "python-path.txt") -Raw -Encoding utf8).Trim()
& $python (Join-Path $skill "examples/make_events.py")
```

macOS / Linux 可使用 `"$(cat "$skill/python-path.txt")" "$skill/examples/make_events.py"`。也可将 CSV 在表格软件中另存为 XLSX。使用含测试依赖的解释器在**干净的源码副本**运行 `python -m pytest -q tests download-service/tests`。离线测试覆盖模拟采集、配置、分页、续采、跨项目输出、导出和安装重试。通过并不代表账号权限已验证。

首次在线验收建议使用属于自己的小范围保存搜索，先取一天，核对文件可读性、Date 至 Document ID 的 51 列、文档 ID、日期和条数。每个北京时间自然日最多 10,000 条，触顶须标记可能截断。零命中可能不生成表格，批量任务请查看说明和窗口状态。详细参数见[直接下载](references/direct.md)和[批量下载](references/batch.md)。

## 5. 常见问题

| 现象 | 处理 |
|---|---|
| 找不到 Skill | 检查安装位置、CODEX_HOME 和 SKILL.md，开启新会话。确认使用的是带 run.py 的版本。 |
| Windows 报路径过长或 ensurepip 失败 | 缩短源码和安装路径。可用 `py -3.11 install.py --setup --venv-dir "$HOME/.mdc/env1"`。无需修改系统安全或长路径设置。 |
| 安装中断、pip 不存在或依赖不完整 | 重跑相同的 `--setup` 命令，安装器检查解释器及 pip 后再补齐依赖。若原环境损坏，另选空目录，不要删除已有数据。 |
| 找不到依赖包或 Chromium | 确认 Python 版本、网络、包源和组织代理配置。安装与运行应使用同一系统用户及相同的 PLAYWRIGHT_BROWSERS_PATH。不要停用证书校验。 |
| 登录失败或保存搜索不可用 | 本机确认四项配置、账号权限及搜索归属。登录受阻请联系管理员，避免重复尝试。切换搜索模板时可用 `--auto-intercept`。 |
| 批量模式连接失败 | 确认 Docker、Compose、端口、数据库连接串和密码。若仅恢复了一份配置，手工对齐两份文件的数据库密码。旧数据卷沿用原密码。调整端口时同步修改 URL 与端口变量。 |
| 文件出现在意外位置 | 核对启动目录、`--project-dir`、`--out` 和启动日志中的 OUTPUT / SUBMISSION。检查有无旧的 service-path.txt 指向其他服务。 |
| 续采没有命中 | 确保账号、查询、日期、模板和输出根目录一致。新版隔离缓存后不自动复用旧版未分账号的断点。升级前先完成历史任务或保留旧环境。 |
| 要重新分发 | 使用干净源码包。不要打包已安装目录、个人配置、python-path.txt、service-path.txt、缓存、日志、数据或数据库卷。 |
