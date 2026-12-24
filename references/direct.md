# 直接下载及保存搜索

## 常用命令

在目标项目根目录执行。以下 `$runner` 为 README.md 配置的 `run.py` 绝对路径。

```powershell
python $runner direct --search-id '实际ID' --from '2026-11-01 00:00:00' --to '2026-11-07 23:59:59' --format both --resume
python $runner direct --mw-operators '"海洋" AND ("合作" OR "治理")' --from '2026-11-01 00:00:00' --to '2026-11-07 23:59:59' --sources 'twitter,news' --countries 'jp,us' --sort relevance --format json --resume
```

`实际ID` 需替换为用户提供的真实值，融文 Explore 链接中可从 `searchId` 参数提取。发布版从 `.env` 的 `MELTWATER_ACCOUNT_ID` 选择账号，并从 `MELTWATER_SEARCH_ID` 读取默认 Search ID。用户也可以直接提供 `--search-id` 覆盖默认值。已有服务按其 `config.yaml` 配置运行。全部检索表达式作为一个参数传入。

| 参数 | 用途 |
|---|---|
| `--search-id` | 保存搜索 ID，复用 `data/<账号摘要>/intercepted_msearch_<id>.json` |
| `--keywords` | 宽松布尔语法，运算符大小写不敏感，逗号等于 OR |
| `--mw-operators` | 严格语法，仅大写 `AND/OR/NOT` 为运算符，逗号忽略；与 `--keywords` 互斥 |
| `--from` / `--to` | 北京时间，日期字符串单独解析为当天 00:00:00，故完整结束日需要显式时间 |
| `--sources` / `--countries` | 逗号分隔的平台键和国家 ISO 代码，例如 `twitter,youtube`、`cn,jp` |
| `--format` | `json`、`excel`、`both`，默认 `both` |
| `--sort` | `date`、`relevance`、`reach`、`engagement`、`social_echo`、`views`、`sentiment`。当前 CLI 代码实际默认 `date` |
| `--resume` | 使用 SQLite 分页断点，重试时保持输出根目录、账号、ID、日期范围、表达式、筛选、排序、拆窗方式、查询模板一致 |
| `--auto-intercept` | 强制重新拦截模板，模板不存在时本来就会自动拦截 |
| `--page-size` / `--day-concurrency` | 页大小可用 100、125、250、400；跨日并发 1–4，通常沿用配置 |
| `--split-dense` | 日期排序下，对高密度且未超上限的查询窗拆分，子窗共享原日预算 |

关键词表达式由 `MeltwaterAPIClient._inject_keywords` 编译为查询结构。可使用括号、短语、`site:`、`handle:`/`from:`、`author:`、`mention:`/`to:`、`hashtag:`、`channelid:` 和 `NEAR[/n]`。应保留用户给出的表达式与布尔结构，使用现有编译器。

## 保存搜索与特殊筛选

- `download_only.intercept_search_query` 自动打开 Explore 页面捕获 msearch POST 请求。当前显式等待 300 秒，期间没有新日志也可能正常。使用 `utils.helpers.pick_replayable_msearch_body` 选择 `operation=None` 的结果查询。只有 `ai-analysis` 的模板需要重新获取或诊断，否则回放可能为零结果。
- `download_only.py` 会通过 `scraper.api_client` 的 `_materialize_day_query` 和 `_strip_template_scope_filters` 清理未显式指定的国家、平台，以及站点和应用标签等模板限制。即使只传 Search ID，实际查询也可能与 Explore UI 保存的条件不同。如果用户要求与 UI 完全一致，先检查可回放查询、语言、会话类型等筛选及实际日窗查询，确认过滤未丢失。
- 当前版本离线回归 `tests/test_query_scope.py::test_keeps_user_site_filter` 失败，用户表达式中的 `site:people.com.cn` 在模板清理后丢失。涉及 `site:` 的检索需在执行前核对最终查询中目标域名及 `metaData.analyzedUrl` 对应条件是否存在，且仍满足原布尔结构。如果条件丢失，先诊断并确保能按要求筛选，再执行正式采集；可用少量样本确认域名与排除条件。
- CLI 当前缺少独立的语言与原帖参数。用户指定“仅原帖”等条件时，优先复用明确包含所需过滤的可回放模板，检查其实际物化后的请求及样本。例如历史结果原帖使用 `discussion_type=og`，仍需结合当次响应确认。不同平台的互动类型可能不同。语言和国家是两个独立维度。
- 如果 CLI 无法忠实表达条件，可在本次任务工作目录使用小型 Python 驱动，复用 `scraper.browser.BrowserSession`、`scraper.runtime.open_api_client`、`utils.helpers`、`MeltwaterAPIClient` 现有查询/请求接口和 `storage`/`transfer`，保持当前服务限流和每日预算。`msearch(..., prepared_query=...)` 接受已物化查询，仅调整分页，在需保留特殊条件时可使用。每个日窗须正确设置日期、排序及分页，验证响应中的 `total`、记录与游标。通过受支持的分页和错误处理复用客户端，必要时保留 SQLite 断点。历史 `work/` 脚本可能依赖旧版导入、旧接口或不同并发策略，先与当前源码对照。
- 如果只能对已下载结果做本地筛选，报告筛选后的实际记录数和受每日采集上限影响的覆盖范围。完整复现保存搜索应对照用户所见的同一时区、同一查询条件和同一统计对象。

## 监控、续采与输出

登录由 `BrowserSession` 完成。短时 Token 通过 `ensure_token()` 验证刷新。当前默认每任务最多 4 个在途 HTTP 请求、起始间隔 0.5 秒，403/429 等限流触发共享至少 30 秒冷却。保持既有策略，避免连续重复登录。

`--resume` 以查询身份 SHA-256 为键，在 `data/<账号摘要>/resume_<hash>.sqlite` 保存每页与游标，同时使用 `.lock.sqlite` 防止同条件重复运行。断点路径和状态应从日志或库中确认。成功完成导出后清空采集断点，因此完整结果文件须保留。该模式开启严格分页完整性检查，失败应继续原任务而非重新选择条件。

默认输出到调用项目的 `outputs/<时间>-direct/`。可用 `--out` 指定其他结果根目录。`--format json` 强制按 JSON 写出，Excel 写入 `meltwater_feed_<时间戳>.xlsx`，按《字段对比》B1:B51 输出纯数据，跳过渲染和样式设置。`storage.writer.save_excel(items, transform_name=事件名)` 可指定 Input Name。用户明确需要原始字段时传 `auto_transform=False`。下列命令在服务目录内执行，用于手动转换历史原始表，输入输出应替换为本项目的实际路径。

```powershell
python -m transfer.transform 'data/实际原始文件.xlsx' --name '实际事件名' -o 'data/transfer/实际事件名.xlsx'
```

大规模或长时间采集要考虑直接 CLI 在内存中合并全部数据，单工作表 Excel 最大 1,048,576 行（含表头）。普通全平台事件任务宜用批量流式 51 列导出。特殊查询可在相同日预算内分阶段保存并核实去重后分表。检查日志实际下载数量和保存文件路径，即使退出码为 0 也要确认文件存在，零结果可能直接返回。交付原始 JSON、原始 Excel 或 51 列 Excel 应与用户要求一致。
