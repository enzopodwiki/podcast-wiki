#!/usr/bin/env python3
"""播客知识库检索工具（SQLite FTS5，零依赖）。

为什么需要它：wiki 全文约 76 万字符（≈55 万 tokens），靠"读 index.md（≈12K tokens）+ 读整页"
的检索方式既贵又容易漏。改用倒排索引后，典型 query 只需读命中页的摘要与相关段落。

用法：
    python3 tools/query.py build                      # 建/重建索引
    python3 tools/query.py "视频播客 B站 时长"          # 检索（索引不存在时自动建）
    python3 tools/query.py "品牌播客" --k 5 --budget 4000
    python3 tools/query.py "播客广告" --type trend --market us
    python3 tools/query.py "小宇宙" --json            # 机器可读输出
    python3 tools/query.py "罗永浩" --include-stubs   # 包含 stub 存根页

中文分词：SQLite 默认 unicode61 会把一串中文当成一个 token（查"视频"命中不了"视频播客"），
因此索引与查询都先做 CJK 切分（单字 + 双字 bigram），英文/数字按词切分。

排序：FTS5 bm25，列权重 title 10 / headings 5 / body 1；默认排除 stub 页（可用 --include-stubs）。
预算：--budget 为近似 token 上限（按 字符/1.4 估算），超出后停止追加命中。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lint import HEADING_RE, frontmatter, is_log, page_outline, parse_fm  # 复用已验证的解析逻辑

DEFAULT_VAULT = os.environ.get("VAULT", "/Users/enzo/Documents/文章/播客资料/资料汇总")
DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".quartz-cache", "query.db")

CJK_RUN = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af\U00020000-\U0002a6df]+")
ANY_RUN = re.compile(
    r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af\U00020000-\U0002a6df]+"
    r"|[^\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af\U00020000-\U0002a6df]+"
)
# 不进检索索引的元页面（index 是路由表、选题池是内部文档）
INDEX_SKIP = {"index.md", "选题池.md"}


# ---------- 解析 ----------
MD_LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
MD_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_URL = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def clean_md(text: str) -> str:
    """把片段里的 Markdown 语法压成纯文本，便于阅读并节省 token。"""
    text = MD_LINK.sub(lambda m: m.group(2) or m.group(1).split("/")[-1], text)
    text = MD_IMG.sub("", text)
    text = MD_URL.sub(r"\1", text)
    text = re.sub(r"(?m)^\s*\|?[\s:|-]*\|[\s:|-]*$", " ", text)  # 表格分隔行
    text = text.replace("|", " ")
    text = re.sub(r"[*_`]+", "", text)
    text = re.sub(r"(?m)^\s*#{1,6}\s*", "", text)
    text = re.sub(r"(?m)^\s*[-*>]\s+", "", text)
    text = re.sub(r"(?m)^\s*---\s*$", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_page(path: str, rel: str) -> dict | None:
    text = open(path, encoding="utf-8").read()
    fm_text = frontmatter(text)
    if fm_text is not None:
        end = text.find("\n---", 3)
        if end != -1:
            nl = text.find("\n", end + 1)  # 跳过 frontmatter 的结束 --- 行
            body = text[nl + 1:] if nl != -1 else ""
        else:
            body = text
    else:
        body = text
    title, headings = page_outline(body)
    meta = parse_fm(fm_text)
    return {
        "slug": rel[:-3],
        "path": rel,
        "title": title or os.path.basename(rel)[:-3],
        "headings": [(2, h) for h in headings],
        "body": body,
        "chars": len(body),
        **meta,
    }


def iter_pages(vault: str):
    wiki = os.path.join(vault, "wiki")
    for d, _, fs in os.walk(wiki):
        for f in sorted(fs):
            if not f.endswith(".md"):
                continue
            rel = os.path.relpath(os.path.join(d, f), wiki)
            if is_log(rel) or os.path.basename(rel) in INDEX_SKIP:
                continue
            page = parse_page(os.path.join(d, f), rel)
            if page:
                yield page


# ---------- 分词 ----------
def seg(text: str) -> list[str]:
    toks: list[str] = []
    for m in ANY_RUN.finditer(text):
        run = m.group(0)
        if CJK_RUN.fullmatch(run):
            toks.extend(list(run))
            toks.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            toks.extend(re.findall(r"[a-z0-9]+", run.lower()))
    return toks


def anchor(text: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff\- ]", "", text.strip().lower())
    return re.sub(r"\s+", "-", s.strip())


# ---------- 建索引 ----------
def build(db_path: str, vault: str) -> int:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    if os.path.exists(db_path):
        os.remove(db_path)
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE meta (
          slug TEXT PRIMARY KEY, path TEXT, title TEXT, type TEXT, markets TEXT,
          sources INTEGER, updated TEXT, stub INTEGER, chars INTEGER, description TEXT,
          headings TEXT, body TEXT
        );
        CREATE VIRTUAL TABLE docs USING fts5(title, headings, body, slug UNINDEXED);
        """
    )
    n = 0
    for p in iter_pages(vault):
        con.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                p["slug"], p["path"], p["title"], p["type"], json.dumps(p["markets"], ensure_ascii=False),
                p["sources"], p["updated"], int(p["stub"]), p["chars"], p["description"],
                json.dumps([h[1] for h in p["headings"]], ensure_ascii=False), p["body"],
            ),
        )
        con.execute(
            "INSERT INTO docs (title, headings, body, slug) VALUES (?,?,?,?)",
            (
                " ".join(seg(p["title"])),
                " ".join(seg(" ".join(h[1] for h in p["headings"]))),
                " ".join(seg(p["body"])),
                p["slug"],
            ),
        )
        n += 1
    con.commit()
    con.close()
    return n


# ---------- 检索 ----------
def make_match(query: str, any_mode: bool) -> tuple[str, list[str]]:
    terms = [t for t in query.split() if t.strip()]
    groups, raw_terms = [], []
    for t in terms:
        toks = seg(t)
        if not toks:
            continue
        raw_terms.append(t)
        groups.append("(" + " AND ".join(f'"{x}"' for x in toks) + ")")
    if not groups:
        return "", []
    return (" OR " if any_mode else " AND ").join(groups), raw_terms


def best_snippet(body: str, terms: list[str], width: int = 420, skip_until: int = 0) -> tuple[str, int]:
    """取命中词最密集的窗口；优先跳过开头导语（description 已覆盖），避免摘要与片段重复。"""
    hits: list[tuple[int, str]] = []
    for t in terms:
        for m in re.finditer(re.escape(t), body, re.I):
            hits.append((m.start(), t))
    if not hits:
        return "", 0
    later = [h for h in hits if h[0] >= skip_until]
    if later:
        hits = later
    hits.sort()
    best, best_score = (0, width), -1
    for i, (pos, _) in enumerate(hits):
        start = max(skip_until if later else 0, pos - width // 3)
        end = start + width
        score = len({t for p, t in hits if start <= p < end})
        if score > best_score:
            best, best_score = (start, end), score
    s, e = best
    snip = clean_md(body[s:e])
    if s > 0:
        snip = "…" + snip
    if e < len(body):
        snip = snip + "…"
    return snip, best[0]


def heading_for(page_headings: list[tuple[int, str, int]], pos: int) -> tuple[str, str]:
    cur = ""
    for lvl, txt, off in page_headings:
        if lvl >= 2 and off <= pos:
            cur = txt
        elif off > pos:
            break
    return cur, anchor(cur) if cur else ""


def search(db_path: str, query: str, k: int, budget: int, filters: dict, any_mode: bool) -> list[dict]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    match, terms = make_match(query, any_mode)
    if not match:
        con.close()
        return []
    where = ["docs MATCH ?"]
    params: list = [match]
    if filters.get("type"):
        where.append("m.type = ?")
        params.append(filters["type"])
    if filters.get("market"):
        where.append("m.markets LIKE ?")
        params.append(f'%"{filters["market"]}"%')
    if not filters.get("include_stubs"):
        where.append("m.stub = 0")
    sql = f"""
        SELECT m.slug, m.path, m.title, m.type, m.markets, m.sources, m.updated, m.stub, m.chars,
               m.description, m.headings, m.body, bm25(docs, 10.0, 5.0, 1.0) AS score
        FROM docs JOIN meta m ON m.slug = docs.slug
        WHERE {' AND '.join(where)}
        ORDER BY score
        LIMIT ?
    """
    params.append(k * 3)  # 多取一些，便于按预算裁剪
    rows = con.execute(sql, params).fetchall()
    con.close()

    results, used = [], 0
    for r in rows:
        if len(results) >= k:
            break
        h2 = re.search(r"(?m)^## ", r["body"])
        lead_end = h2.start() if h2 else 0
        snip, pos = best_snippet(r["body"], terms, skip_until=lead_end)
        headings = json.loads(r["headings"])
        # 用正文偏移定位所属小节：重新解析一次标题偏移（body 存在 meta 里）
        offs = [(len(m.group(1)), m.group(2).strip(), m.start()) for m in HEADING_RE.finditer(r["body"])]
        sec, anc = heading_for(offs, pos)
        item = {
            "slug": r["slug"], "title": r["title"], "type": r["type"],
            "markets": json.loads(r["markets"]), "sources": r["sources"],
            "updated": r["updated"], "stub": bool(r["stub"]), "chars": r["chars"],
            "description": r["description"] or "",
            "score": round(-r["score"], 3),
            "section": sec, "anchor": anc, "snippet": snip,
        }
        cost = int((len(snip) + len(sec) + len(item["description"]) + 160) / 1.4)
        if results and used + cost > budget:
            break
        used += cost
        results.append(item)
    return results


# ---------- CLI ----------
def main() -> int:
    ap = argparse.ArgumentParser(description="播客知识库检索（FTS5）")
    ap.add_argument("args", nargs="*", help="build 或查询词")
    ap.add_argument("--vault", default=DEFAULT_VAULT)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("-k", "--k", type=int, default=8, help="最多返回条数")
    ap.add_argument("--budget", type=int, default=6000, help="近似 token 上限（字符/1.4）")
    ap.add_argument("--type")
    ap.add_argument("--market")
    ap.add_argument("--any", action="store_true", help="查询词之间用 OR（默认 AND）")
    ap.add_argument("--include-stubs", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    db = os.path.abspath(a.db)
    if a.args and a.args[0] == "build":
        n = build(db, a.vault)
        print(f"✅ 索引已重建：{n} 页 → {db}")
        return 0

    if not a.args:
        ap.print_help()
        return 1
    query = " ".join(a.args)
    if not os.path.exists(db):
        n = build(db, a.vault)
        print(f"（首次运行，已建索引 {n} 页）", file=sys.stderr)

    filters = {"type": a.type, "market": a.market, "include_stubs": a.include_stubs}
    res = search(db, query, a.k, a.budget, filters, a.any)
    note = ""
    if not res and not a.include_stubs:
        filters["include_stubs"] = True
        res = search(db, query, a.k, a.budget, filters, a.any)
        note = "（已自动纳入 stub 存根页）"

    if a.json:
        print(json.dumps({"query": query, "hits": res}, ensure_ascii=False, indent=2))
        return 0

    if not res:
        print(f"查询「{query}」无结果。可尝试 --any（OR）或 --include-stubs。")
        return 0
    approx = sum(int((len(r["snippet"]) + len(r["section"]) + len(r["description"]) + 160) / 1.4) for r in res)
    print(f"查询「{query}」｜展示 {len(res)} 条｜约 {approx:,} tokens（预算 {a.budget:,}）{note}\n")
    for i, r in enumerate(res, 1):
        mk = ", ".join(r["markets"]) or "-"
        stub = "  · stub" if r["stub"] else ""
        print(f"[{i}] {r['slug']}  ·  {r['type'] or '-'}  ·  markets: {mk}  ·  sources {r['sources']}"
              f"  ·  updated {r['updated'] or '-'}{stub}")
        print(f"    标题：{r['title']}")
        if r["description"]:
            print(f"    摘要：{r['description']}")
        if r["section"]:
            print(f"    § {r['section']}   →  #{r['anchor']}")
        if r["snippet"]:
            print(f"    {r['snippet']}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
