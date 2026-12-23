# Media Data Collector · 媒体数据采集

一个可安装的 Codex Skill，内置 Meltwater（融文）数据下载程序，支持关键词与保存搜索采集、批量事件下载、分页续采、原始 JSON 和标准 51 列 Excel 导出。

## 安装

需要 Python 3.11（推荐）、Git 和可访问的 Meltwater 账号。批量模式另需 Docker Desktop 或 Docker Engine + Compose。直接从 ZIP 解压安装时，无需 Git。

```bash
git clone https://github.com/1226rxl/media-data-collector.git
cd media-data-collector
python install.py --setup
```

`--setup` 会在安装的 `download-service/.venv` 中创建 Python 环境、安装锁定依赖及 Chromium，再检查直接下载命令能否启动。只想安装 Skill 和程序文件时，可先运行 `python install.py`，之后用 `--setup` 补装依赖。Windows 有 Python Launcher 时，可以用 `py -3.11 install.py --setup`。

安装位置为 `$CODEX_HOME/skills/media-data-collector`，未设置 `CODEX_HOME` 时为 `~/.codex/skills/media-data-collector`。安装器会生成两份本机 `.env` 配置，并自动生成本机数据库密码和 API 密钥。重复运行会更新程序和 Skill 文件，保留已有本机配置、数据和断点。若已经具备配置好的兼容 `download-service`，可以用 `python install.py --service-dir /path/to/service` 让 Skill 优先复用它。

## 首次配置

打开安装位置下的 `download-service/.env`，填写本人有权限使用的账号和搜索信息。

| 变量 | 如何取得 |
|---|---|
| `MELTWATER_USERNAME` | Meltwater 登录账号 |
| `MELTWATER_PASSWORD` | Meltwater 登录密码 |
| `MELTWATER_ACCOUNT_ID` | 登录 Explore 后，从本人账号发起的 `.../accounts/<account_id>/msearch` 请求 URL 获取账号 ID，或向账号管理员获取 |
| `MELTWATER_SEARCH_ID` | 在本人账号创建并保存一个 Explore 搜索，从结果链接的 `searchId` 参数获取 ID |

Account ID 和 Search ID 是两个不同的标识。直接下载可以用 `--search-id` 显式指定其他保存搜索；批量关键词采集使用上述默认搜索作为查询模板。首次运行会自动捕获查询模板并缓存在本机。使用包含引号、空格或 `#` 等字符的密码时，应遵循 dotenv 的引号写法。

`.env.example` 和 `.env.standalone.example` 也可以手动复制为对应配置文件。手动配置批量模式时，两份文件的数据库密码需一致，`STANDALONE_DATABASE_URL` 指向独立库 `download_standalone_db`，默认 Postgres 端口 5434、Redis 6380、独立 API 18001。一个本地服务目录及其数据库对应一套配置账号，切换账号时使用独立的服务工作目录和数据库以隔离缓存。

## 使用 Codex

安装后重新打开 Codex 或开启新对话，直接输入以下内容。

> 使用 $media-data-collector，按照我提供的关键词表达式和北京时间日期范围下载数据，并导出标准 51 列 Excel，同时核验实际数量及失败窗口。

也可提交含“事件名称、关键词表达式、时间范围”三列的 Excel，或提供 Explore 保存搜索链接及所需的平台、国家等筛选条件。

## 命令行使用

进入安装目录内的 `download-service`，激活 `.venv`（或使用对应 Python 解释器）。Windows PowerShell 示例：

```powershell
cd "$env:USERPROFILE\.codex\skills\media-data-collector\download-service"
.\.venv\Scripts\python.exe download_only.py --search-id '你的SearchID' --from '2026-11-01 00:00:00' --to '2026-11-07 23:59:59' --format both --resume
```

启动 Docker Desktop 后，可以执行单事件或批量独立下载。

```powershell
.\.venv\Scripts\python.exe -m batch.local run --name '示例事件' --keyword '海洋 AND 合作' --from 2026-11-01 --to 2026-11-07
.\.venv\Scripts\python.exe -m batch.local run --excel '事件清单.xlsx'
```

macOS/Linux 对应解释器为 `.venv/bin/python`。批量 Excel 表头示例：

| 事件名称 | 关键词表达式 | 时间范围 |
|---|---|---|
| 示例事件 | 海洋 AND 合作 | 2026-11-01 至 2026-11-07 |

直接下载输出在服务目录的 `data/`；批量结果在 `out/` 下，包含每个事件的 Excel、`说明.txt` 和提交清单。每天最多 10,000 条，达到上限的日期需在交付时标明可能截断。完整的选项、保存搜索筛选注意事项、续采和结果核验见 [直接下载](references/direct.md) 与 [批量下载](references/batch.md)。

Excel 默认按《字段对比》第二列的 51 个字段及其顺序导出。每份表格只写入表头和数据，跳过渲染和样式调整。

## 离线验证

在服务目录内，用已安装依赖的解释器运行 `python -m pytest tests -q`。测试使用模拟账号及模拟请求，覆盖分页断点、HTTP 传输、批量事件解析、合并导出和可配置的账号 ID，无需连接真实 Meltwater 账户。依赖锁已在 Windows Python 3.11 环境核验；其他系统需要按本机条件安装 Chromium 和依赖。

## 项目结构

```text
media-data-collector/
├── SKILL.md                 Codex Skill 入口
├── agents/openai.yaml       Skill 界面配置
├── references/             下载及结果核验操作说明
├── install.py              安装 Skill、程序和运行环境
└── download-service/       下载程序、依赖及配置模板
    ├── download_only.py     直接采集
    ├── batch/               批量采集与合并导出
    ├── scraper/             认证、分页及断点
    ├── transfer/            51 列 Excel 格式转换
    ├── .env.example         本机配置模板
    └── tests/               离线回归测试
```

本发布包包含程序及空白账号配置模板。请在本人本地配置实际凭据，`.env`、Token 缓存、数据文件和采集结果已加入 Git 忽略规则。
