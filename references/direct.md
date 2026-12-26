# 直接下载及保存搜索

## 常用命令

在目标项目根目录执行。以下 `$runner` 为 README.md 配置的 `run.py` 绝对路径。

```powershell
python $runner direct --search-id '实际ID' --mw-operators '海洋 AND 教育' --from 2026-11-01 --to 2026-11-07 --format excel --resume
python $runner direct --search-id '实际ID' --preserve-search --from 2026-11-01 --to 2026-11-07 --format excel --resume
python $runner direct --mw-operators '"海洋" AND ("合作" OR "治理")' --from '2026-11-01 00:00:00' --to '2026-11-07 23:59:59' --sources 'twitter,news' --countries 'jp,us' --sort relevance --format json --resume
```

`实际ID` 需替换为用户提供的真实值，融文 Explore 链接中可从 `searchId` 参数提取。发布版从 `.env` 的 `MELTWATER_ACCOUNT_ID` 选择账号，并从 `MELTWATER_SEARCH_ID` 读取默认 Search ID。用户也可以直接提供 `--search-id` 覆盖默认值。已有服务按其 `config.yaml` 配置运行。全部检索表达式作为一个参数传入。

| 参数 | 用途 |
|---|---|
| `--search-id` | 数字 ID 或含唯一 searchId 的融文 Explore 结果链接，复用对应的查询模板 |
| `--preserve-search` | 仅用于用户明确要求保留保存搜索。必须提供 ID 或链接，不可同时传入检索词、来源、语言或国家。按指定日期、排序和分页运行 |
| `--preflight-only` | 仅在线统计各日命中量，不打开采集断点，不导出数据。正常下载命令本身已包含预检 |
| `--accept-daily-cap` | 用户明确接受每日上限后，传入此次超限报告中的预检编号。按原条件重新预检，不修改每日上限 |
| `--keywords` | 宽松布尔语法，运算符大小写不敏感，逗号等于 OR |
| `--mw-operators` | 严格语法，仅大写 `AND/OR/NOT` 为运算符，逗号忽略；与 `--keywords` 互斥 |
| `--from` / `--to` | 北京时间，单写日期分别按 00:00:00 和 23:59:59 处理。显式零点保持零点。旧版外部服务请显式给出结束时刻 |
| `--sources` / `--countries` | 逗号分隔的平台键和国家 ISO 代码，例如 `twitter,youtube`、`cn,jp` |
| `--languages` | 一个或多个语言，例如 `zh-Hans,zh-Hant,en`，接受中文（简体）、中文（繁体）、英语。语言集合参与续采断点识别 |
| `--format` | `json`、`excel`、`both`，默认 `both` |
| `--sort` | 默认 `relevance`，每天按相关性降序取数。可指定 `date`、`reach`、`engagement`、`social_echo`、`views`、`sentiment`。续采旧任务时显式传入原排序 |
| `--resume` | 使用 SQLite 分页断点，重试时保持输出根目录、账号、ID、日期范围、表达式、筛选、排序、拆窗方式、查询模板一致 |
| `--auto-intercept` | 强制重新拦截模板，模板不存在时本来就会自动拦截 |
| `--page-size` / `--day-concurrency` | 页大小可用 100、125、250、400；跨日并发 1–4，通常沿用配置 |
| `--split-dense` | 日期排序下，对高密度且未超上限的查询窗拆分，子窗共享原日预算 |

关键词表达式由 `MeltwaterAPIClient._inject_keywords` 编译为查询结构。可使用括号、短语、`site:`、`handle:`/`from:`、`author:`、`mention:`/`to:`、`hashtag:`、`channelid:` 和 `NEAR[/n]`。应保留用户给出的表达式与布尔结构，使用现有编译器。

## 标题、新闻与多语言组合

下面是可离线验证的示例。标题含 DeepSeek 或深度求索，同时常规检索范围命中四种版本写法中的一种。新闻来源和三种语言同时生效。完整表达式作为一个参数传递，避免旧版 PowerShell 吞掉双引号。

```text
(title:"DeepSeek" OR title:"深度求索") AND ("DeepSeek-V3.2" OR "DeepSeek V3.2" OR "深度求索-V3.2" OR "深度求索 V3.2")
```

实际采集时，使用用户的 Explore 链接或 ID，另传 `--from 2025-12-01 --to 2025-12-14 --sources news --languages zh-Hans,zh-Hant,en --format excel --resume`。仅验证示例时，在服务根目录执行 `python -m pytest -q tests/test_news_title.py`，使用合成 ID 和本地模拟响应。用测试环境的离线配置，勿替换为真实登录信息。

确认每个日窗均保留以下字段。标题限定只使用 `body.title.text`。新闻要求 `metaData.source.informationType` 和 `metaData.mediaType` 均为 `news`。三种语言在同一个 `enrichments.languageCode` 的 `terms` 中。检查是否残留其他平台或国家。交付时核对原始响应中的来源、语言及标题，无法从标准 Excel 判断的条件请说明核验依据。

## 保存搜索与特殊筛选

- `download_only.intercept_search_query` 自动打开 Explore 页面捕获 msearch POST 请求。当前显式等待 300 秒，期间没有新日志也可能正常。使用 `utils.helpers.pick_replayable_msearch_body` 选择 `operation=None` 的结果查询。只有 `ai-analysis` 的模板需要重新获取或诊断，否则回放可能为零结果。
- 同时有检索式和链接时，`_user_query_template` 用新的关键词条件构造日窗请求，只加入本次明确提供的筛选。旧模板中即使只选美国新闻，本次没有限定国家或来源也应按全国家、全来源检索。留意用户检索式内的 `title:`、`site:` 和排除条件仍须生效。
- 明确复现时用 `--preserve-search`。只传 ID 的旧用法可能清理部分条件，不能用于复现。先核实保存搜索的日期、排序和缓存是否仍有效，必要时加 `--auto-intercept`。用明确的起止时间和排序执行，不能将 CLI 的默认当日范围视为链接日期。模板不可回放时停止。复现与重新检索使用不同的续采断点。
- `教育 site:example.org` 等价于 `教育 AND site:example.org`。排除站点写作 `教育 NOT site:example.org`。复杂的 OR 组合请显式加括号。核对日窗查询里的 `metaData.analyzedUrl` 位于正确的包含或排除分支，指定国家时核对 `metaData.source.location.countryCode`。模板无法应用筛选时先检查模板，必要时重新获取，保留原条件。
- CLI 的 `--languages` 独立于国家筛选。只有旧服务不支持该参数时才需另行验证语言过滤。用户指定“仅原帖”等条件时，优先复用明确包含所需过滤的可回放模板，检查其实际物化后的请求及样本。例如历史结果原帖使用 `discussion_type=og`，仍需结合当次响应确认。
- 如果 CLI 无法忠实表达条件，可在本次任务工作目录使用小型 Python 驱动，复用 `scraper.browser.BrowserSession`、`scraper.runtime.open_api_client`、`utils.helpers`、`MeltwaterAPIClient` 现有查询/请求接口和 `storage`/`transfer`，保持当前服务限流和每日预算。`msearch(..., prepared_query=...)` 接受已物化查询，仅调整分页，在需保留特殊条件时可使用。每个日窗须正确设置日期、排序及分页，验证响应中的 `total`、记录与游标。通过受支持的分页和错误处理复用客户端，必要时保留 SQLite 断点。历史 `work/` 脚本可能依赖旧版导入、旧接口或不同并发策略，先与当前源码对照。
- 如果只能对已下载结果做本地筛选，报告筛选后的实际记录数和受每日采集上限影响的覆盖范围。完整复现保存搜索应对照用户所见的同一时区、同一查询条件和同一统计对象。

## 监控、续采与输出

先按 [Skill 采集确认与预检规则](../SKILL.md) 等待确认。程序在创建下载断点前输出逐日的 `DAILY_TOTAL`。退出码 3 表示已暂停等待用户决定，4 表示每日统计未完成，均不应当作普通下载中断自动重新提交。超限暂停期间原有断点不变。用户只要求统计时即使未超限也不下载。

登录由 `BrowserSession` 完成。短时 Token 通过 `ensure_token()` 验证刷新。当前默认每任务最多 4 个在途 HTTP 请求、起始间隔 0.5 秒，403/429 等限流触发共享至少 30 秒冷却。保持既有策略，避免连续重复登录。

直接下载默认检查分页连续性。`--resume` 另将分页及游标保存在内置服务 `data/<账号摘要>/resume_<hash>.sqlite`，用 `.lock.sqlite` 防止同条件重复运行。外部服务路径以其实际配置为准。成功导出后清空断点，保留完整结果。升级前的关键词、平台或国家筛选断点可能包含旧查询范围，新版另建断点，不能将旧数据直接拼入。

默认输出到调用项目的 `outputs/<时间>-direct/`。可用 `--out` 指定其他结果根目录。`--format json` 强制按 JSON 写出，Excel 写入 `meltwater_feed_<时间戳>.xlsx`，按《字段对比》B1:B51 输出纯数据，跳过渲染和样式设置。`storage.writer.save_excel(items, transform_name=事件名)` 可指定 Input Name。用户明确需要原始字段时传 `auto_transform=False`。下列命令在服务目录内执行，用于手动转换历史原始表，输入输出应替换为本项目的实际路径。

```powershell
python -m transfer.transform 'data/实际原始文件.xlsx' --name '实际事件名' -o 'data/transfer/实际事件名.xlsx'
```

大规模或长时间采集要考虑直接 CLI 在内存中合并全部数据，单工作表 Excel 最大 1,048,576 行（含表头）。普通全平台事件任务宜用批量流式 51 列导出。特殊查询可在相同日预算内分阶段保存并核实去重后分表。检查日志实际下载数量和保存文件路径，即使退出码为 0 也要确认文件存在，零结果可能直接返回。交付原始 JSON、原始 Excel 或 51 列 Excel 应与用户要求一致。
