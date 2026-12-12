# 播客知识库

- **网站地址**：https://enzopodwiki.github.io/podcast-wiki/
- 只发布 `wiki/` 内容；`raw/` 原始文章（第三方版权）**不发布**。

## 发布流程

```
./publish.sh
  ⓪ python3 tools/lint.py     预检：frontmatter / 断链 / raw 链接 / index 覆盖 /
                              引用数 / markets / log 条数（ERROR 阻断，不产生任何改动）
  ① node sync.mjs             从 vault 同步 wiki/ → content/，转换链接，叠加 overrides/
  ② git commit                仅在内容有变化时提交
  ③ git push                  GitHub Actions 构建 → GitHub Pages（约 1-2 分钟生效）
```

- vault 根目录默认 `/Users/enzo/Documents/文章/播客资料/资料汇总`，可用环境变量覆盖：
  `VAULT_ROOT=/path/to/资料汇总 ./publish.sh`
- 单独体检（不发布）：`python3 tools/lint.py --vault /path/to/资料汇总`
- 不发布的页面：`sources/source-inventory.md`、`选题池.md`（操作日志在 vault 根的 `logs/`，已不在 `wiki/` 内）；
  `overrides/` 下的同名文件会覆盖自动同步结果（用于"删改后才公开"的页面）。
- 链接转换规则集中在 `sync.mjs`：`[[wiki/X]]`→`[[X]]`、指向 `raw/` 与附件的链接转纯文字。
- 站点为 noindex（`meta robots: noindex, nofollow`），不生成 sitemap。
- 搜索索引精简：CI 在 `npx quartz build` 之后运行 `node tools/trim-index.mjs public/static/contentIndex.json --max-content 6000`，
  去掉页面末尾的「引用来源」清单、压缩空白、截断超长正文（实测 1.048 MB → 0.857 MB，gzip 439 → 373 KB）。
  只改 `content` 字段；`slug / filePath / title / links / tags` 保持原样（graph 与 explorer 依赖）。
  本地验证：`node tools/trim-index.mjs public/static/contentIndex.json --dry-run`。

## 检索工具（本地，不参与发布）

```
python3 tools/query.py build                       # 建/重建索引（约 0.3 秒，238 页，DB ≈6 MB）
python3 tools/query.py "视频播客 B站 时长" --k 4 --budget 4000
python3 tools/query.py "播客广告" --type trend --market us
python3 tools/query.py "小宇宙 变现" --json        # 机器可读
python3 tools/query.py "陈临风" --include-stubs    # 包含 stub 存根页（默认排除，无结果时自动纳入）
```

- 索引：SQLite FTS5（零依赖），默认落在 `.quartz-cache/query.db`（已 gitignore）。
- 中文：索引与查询都先做 CJK 切分（单字 + 双字 bigram），避免 unicode61 把整串中文当一个 token。
- 排序：bm25，列权重 title 10 / headings 5 / body 1；输出含所属小节与页内锚点。
- 预算：`--budget` 为近似 token 上限（字符/1.4），超出即停止追加命中。
- 与 lint 共用解析逻辑（`tools/lint.py` 的 `frontmatter` / `parse_fm` / `page_outline`）。

## manifest

`python3 tools/lint.py` 会顺带生成 `<vault>/manifest.json`（约 140 KB）：每页的
`slug / type / markets / sources / updated / stub / title / description / aliases / chars / headings / inbound / raw_cites`，
供检索路由与过滤使用。该文件是派生产物，已在 vault 的 `.gitignore` 中排除。
