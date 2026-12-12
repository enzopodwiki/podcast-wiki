#!/usr/bin/env python3
"""播客知识库机械体检（preflight）。

用法：
    python3 tools/lint.py                      # 默认 vault（可用 VAULT 环境变量覆盖）
    python3 tools/lint.py --vault /path/to/资料汇总

检查项（ERROR 会阻断发布，WARN 仅提示）：
  E1 非 log 页面缺 frontmatter（type / sources / updated）
  E2 wiki 内部链接指向不存在的页面
  E3 raw/ 链接或附件链接失效
  E4 页面未在 index.md 注册
  E5 index.md 的「引用 N」与实际 raw 引用数不符
  E6 frontmatter sources 与实际 raw 引用数不符
  E7 markets 取值不在允许集合内或顺序不规范
  E8 logs/log.md 条目数超过 schema 上限（50）
  E9 正文中的 #话题 会被 Obsidian/Quartz 解析成标签（生成空标签页）
  W1 孤儿页（无入链）
  W2 raw 文件名含 shell 危险字符（$ 等）
  W3 页面缺 language / aliases
  W4 raw 文章缺 YAML frontmatter（仅统计，不阻断）
  W5 同一数值出现在 ≥3 个非 sources 页面（应改为链接 sources/，避免整表复制）
  W6 stub 标记与页面体量不符（该标未标 / 标了但已写厚）
  W7 缺 frontmatter description（影响检索摘要与 OG 描述）
  W8 wiki/ 内出现 log*.md（日志应放在 vault 根的 logs/）

退出码：0 = 通过（可含 WARN），1 = 存在 ERROR。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from collections import Counter, defaultdict

MARKETS_ORDER = ["us", "china-mainland", "taiwan", "southeast-asia", "uk"]
LOG_LIMIT = 50

# 这些页面的 sources 字段语义不是「页面内 raw 引用数」，不参与 E5/E6 校验
SOURCES_EXEMPT = {"overview.md", "sources/source-inventory.md", "index.md", "选题池.md"}
# 不要求在 index 注册的页面
INDEX_EXEMPT_BASENAMES = {"index.md", "log.md", "选题池.md"}
# 数值+单位，用于 W5 跨页复制检测
NUM_RE = re.compile(r"\d[\d,.]*\s*(?:亿|万|%|％|分钟|小时|美元|美金|元|次|集|档|家|人|条|篇|期)")
SUMMARY_RE = re.compile(r"(?m)^> |速览|一句话|摘要|身份卡片|核心定位")
# 与 Quartz 的 tagRegex 等价：# 后跟字母/数字/下划线/连字符/中文，可含 / 分段
TAG_RE = re.compile(r"#(?:[-_\w\u4e00-\u9fff])+(?:/[-_\w\u4e00-\u9fff]+)*")


def parse_fm(fm: str | None) -> dict:
    """把 frontmatter 文本解析成常用字段（query.py 与 manifest 共用）。"""
    out = {"type": "", "markets": [], "sources": 0, "updated": "", "stub": False,
           "aliases": [], "description": ""}
    if not fm:
        return out
    m = re.search(r"^type:\s*(.+)$", fm, re.M)
    if m:
        out["type"] = m.group(1).strip().strip("\"'")
    m = re.search(r"^markets:\s*\[([^\]]*)\]", fm, re.M)
    if m:
        out["markets"] = [v.strip() for v in m.group(1).split(",") if v.strip()]
    m = re.search(r"^sources:\s*(\d+)", fm, re.M)
    if m:
        out["sources"] = int(m.group(1))
    m = re.search(r"^updated:\s*(\S+)", fm, re.M)
    if m:
        out["updated"] = m.group(1).strip()
    out["stub"] = bool(re.search(r"^stub:\s*true", fm, re.M))
    m = re.search(r"^aliases:\s*\[([^\]]*)\]", fm, re.M)
    if m:
        out["aliases"] = [v.strip().strip("\"'") for v in m.group(1).split(",") if v.strip()]
    m = re.search(r"^description:\s*(.+)$", fm, re.M)
    if m:
        out["description"] = m.group(1).strip().strip("\"'")
    return out


HEADING_RE = re.compile(r"(?m)^(#{1,3}) (.+?)\s*$")


def page_outline(body: str) -> tuple[str, list[str]]:
    """返回 (H1 标题, [H2/H3 小节标题])。"""
    heads = [(len(m.group(1)), m.group(2).strip()) for m in HEADING_RE.finditer(body)]
    title = next((t for lvl, t in heads if lvl == 1), "")
    return title, [t for lvl, t in heads if lvl >= 2]


def is_specific(tok: str, num: str, val: float) -> bool:
    """只保留"可识别的具体数值"，过滤巧合与圆整噪声。

    保留：带小数（62.34%、1.6 亿）、带亿/万且 ≥3 位并不以 00 结尾（259 亿、2130 万）。
    过滤：整数百分比（51%/33%/17% 这类跨页撞值不代表同一事实）、10 万/1 亿/2 万等圆整值。
    """
    if "%" in tok or "％" in tok:
        return "." in num  # 整数百分比撞值太多，只报带小数的
    if "." in num:
        return True
    if re.search(r"亿|万", tok):
        return len(num) >= 3 and not num.endswith("00")  # 400 万 / 1000 万这类圆整值多为巧合
    if val >= 100:
        return not num.endswith("00")
    return False


def is_log(rel: str) -> bool:
    base = os.path.basename(rel)
    return base == "log.md" or base.startswith("log-archive-")


def read(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def wikilinks(text: str):
    """产出 (target, display) —— 兼容表格内 \\| 转义。"""
    for m in re.finditer(r"\[\[([^\]]+)\]\]", text):
        inner = m.group(1)
        pipe = inner.find("|")
        target = inner if pipe == -1 else inner[:pipe]
        if target.endswith("\\"):
            target = target[:-1]
        # Obsidian 容忍 target 两侧空白，Quartz 也会自动 trim；此处统一去空白避免误报
        yield target.strip().replace("../", "").replace("wiki/", "")


def is_raw_ref(target: str) -> bool:
    return target.startswith("raw/") or bool(re.search(r"\.(pdf|png|jpe?g)$", target, re.I))


def raw_cites(text: str) -> set[str]:
    return {t for t in wikilinks(text) if is_raw_ref(t)}


def frontmatter(text: str) -> str | None:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    return text[4:end] if end != -1 else None


def main() -> int:
    ap = argparse.ArgumentParser(description="播客知识库机械体检")
    ap.add_argument(
        "--vault",
        default=os.environ.get("VAULT", "/Users/enzo/Documents/文章/播客资料/资料汇总"),
        help="vault 根目录（含 wiki/ 与 raw/）",
    )
    ap.add_argument("--quiet", action="store_true", help="只输出 ERROR 与汇总")
    ap.add_argument("--manifest", help="manifest 输出路径（默认 <vault>/manifest.json）")
    ap.add_argument("--no-manifest", action="store_true", help="不写 manifest")
    args = ap.parse_args()

    wiki = os.path.join(args.vault, "wiki")
    raw = os.path.join(args.vault, "raw")
    if not os.path.isdir(wiki):
        print(f"❌ 找不到 wiki 目录：{wiki}")
        return 1

    errors: dict[str, list[str]] = defaultdict(list)
    warns: dict[str, list[str]] = defaultdict(list)

    pages = sorted(
        os.path.relpath(os.path.join(d, f), wiki)
        for d, _, fs in os.walk(wiki)
        for f in fs
        if f.endswith(".md")
    )
    page_set = {p[:-3] for p in pages}
    base_set = {os.path.basename(p)[:-3] for p in pages}

    raw_files = set()
    raw_basenames = set()
    if os.path.isdir(raw):
        for d, _, fs in os.walk(raw):
            for f in fs:
                if f.startswith("."):  # 跳过 .DS_Store 等隐藏文件
                    continue
                rel = os.path.relpath(os.path.join(d, f), args.vault)
                raw_files.add(rel)
                raw_basenames.add(f)
                raw_basenames.add(os.path.splitext(f)[0])

    actual_cites: dict[str, int] = {}
    inbound: Counter = Counter()
    page_info: dict[str, dict] = {}

    for rel in pages:
        text = read(os.path.join(wiki, rel))
        key = rel[:-3]
        fm = frontmatter(text)
        if fm is not None:
            end_idx = text.find("\n---", 3)
            body = text[end_idx:] if end_idx != -1 else text
        else:
            body = text
        page_info[rel] = {"fm": fm, "body": body, "text": text}

        # E1 frontmatter
        if not is_log(rel):
            if fm is None:
                errors["E1 frontmatter"].append(f"{rel}: 无 frontmatter")
            else:
                # meta 页（index / 选题池）不承载 raw 引用，不要求 sources
                required = ("type", "updated") if rel in SOURCES_EXEMPT else ("type", "sources", "updated")
                for field in required:
                    if not re.search(rf"^{field}:", fm, re.M):
                        errors["E1 frontmatter"].append(f"{rel}: 缺 {field}")

        # E2 / E3 链接
        for target in wikilinks(text):
            if is_raw_ref(target):
                if target.startswith("raw/"):
                    ok = target in raw_files or target + ".md" in raw_files
                else:
                    ok = os.path.basename(target) in raw_basenames
                if not ok and not is_log(rel):
                    errors["E3 raw 链接"].append(f"{rel} → [[{target}]]")
                continue
            if is_log(rel):
                continue
            cands = {target, os.path.normpath(os.path.join(os.path.dirname(rel), target))}
            if not (cands & page_set) and target not in base_set:
                errors["E2 内部断链"].append(f"{rel} → [[{target}]]")
            inbound[target] += 1

        # 实际 raw 引用数
        if not is_log(rel) and rel not in SOURCES_EXEMPT:
            actual_cites[key] = len(raw_cites(text))

        # E6 frontmatter sources
        if fm is not None and rel not in SOURCES_EXEMPT and not is_log(rel):
            m = re.search(r"^sources:\s*(\d+)", fm, re.M)
            if m and key in actual_cites and int(m.group(1)) != actual_cites[key]:
                errors["E6 sources 计数"].append(
                    f"{rel}: 声明 {m.group(1)} / 实际 {actual_cites[key]}"
                )

        # E7 markets
        if fm is not None:
            m = re.search(r"^markets:\s*\[([^\]]*)\]", fm, re.M)
            if m:
                vals = [v.strip() for v in m.group(1).split(",") if v.strip()]
                unknown = [v for v in vals if v not in MARKETS_ORDER]
                if unknown:
                    errors["E7 markets"].append(f"{rel}: 未知取值 {unknown}")
                elif vals and vals != [v for v in MARKETS_ORDER if v in vals]:
                    errors["E7 markets"].append(f"{rel}: 顺序不规范 {vals}（应为 {[v for v in MARKETS_ORDER if v in vals]}）")

        # W3 language+aliases（W1 孤儿页需在全部页面扫描后判定）
        if fm is not None and not is_log(rel) and rel not in SOURCES_EXEMPT:
            missing = [f for f in ("language", "aliases") if not re.search(rf"^{f}:", fm, re.M)]
            if missing:
                warns["W3 frontmatter 缺 language/aliases"].append(f"{rel}: 缺 {'/'.join(missing)}")

    # W1 孤儿页（全部页面扫描完成后判定）
    for rel in pages:
        if is_log(rel) or os.path.basename(rel) in ("index.md", "overview.md", "选题池.md"):
            continue
        key = rel[:-3]
        if inbound.get(key, 0) == 0 and inbound.get(os.path.basename(key), 0) == 0:
            warns["W1 孤儿页"].append(rel)

    # E4 index 覆盖 + E5 引用数
    index_path = os.path.join(wiki, "index.md")
    if os.path.exists(index_path):
        index_text = read(index_path)
        # 收集 index 里出现过的链接目标（兼容 [[path]] 与 [[path|显示名]] 两种写法）
        indexed = {t.replace("wiki/", "") for t in re.findall(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", index_text)}
        for rel in pages:
            base = os.path.basename(rel)
            if is_log(rel) or base in INDEX_EXEMPT_BASENAMES:
                continue
            key = rel[:-3]
            if key not in indexed and base[:-3] not in indexed:
                errors["E4 index 未注册"].append(rel)

        for i, line in enumerate(index_text.split("\n"), start=1):
            links = [(m.start(), m.group(1)) for m in re.finditer(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]", line)]
            nums = [(m.start(1), int(m.group(1))) for m in re.finditer(r"引用\s*(\d+)", line)]
            for j, (pos, rel_target) in enumerate(links):
                nxt = links[j + 1][0] if j + 1 < len(links) else len(line)
                key = rel_target.replace("wiki/", "")
                if key not in actual_cites:
                    continue
                cand = [v for p, v in nums if pos < p < nxt]
                if cand and cand[0] != actual_cites[key]:
                    errors["E5 index 引用数"].append(
                        f"index.md:{i} {key}: 标 {cand[0]} / 实际 {actual_cites[key]}"
                    )
    else:
        errors["E4 index 未注册"].append("wiki/index.md 不存在")

    # E9 正文中的 #话题（Obsidian 与 Quartz 都会解析成标签，生成只有几处提及的空标签页）
    tag_hits = []
    for rel, info in page_info.items():
        if is_log(rel):
            continue
        body = re.sub(r"```.*?```", "", info["body"], flags=re.S)   # 围栏代码
        body = re.sub(r"`[^`\n]+`", "", body)                        # 行内代码
        for i, line in enumerate(body.split("\n"), 1):
            if re.match(r"^\s*#{1,6}\s", line):
                continue  # 标题
            for m in TAG_RE.finditer(line):
                if m.start() > 0 and line[m.start() - 1] not in " \t":
                    continue  # Quartz 只认行首或空格后的 #
                if line[:m.start()].endswith("("):
                    continue  # 链接锚点
                if not re.search(r"[^\d/]", m.group(0)[1:]):
                    continue  # 纯数字（#1、#104）不算标签——Obsidian 与 Quartz 都要求至少一个非数字字符
                tag_hits.append(f"{rel}:{i} {m.group(0)} — {line.strip()[:60]}")
    for h in tag_hits:
        errors["E9 误标签"].append(h)

    # E8 log 条目数（logs/log.md）
    log_path = os.path.join(args.vault, "logs", "log.md")
    if os.path.exists(log_path):
        n = len(re.findall(r"(?m)^## \[", read(log_path)))
        if n > LOG_LIMIT:
            errors["E8 log 超限"].append(f"logs/log.md {n} 条 > {LOG_LIMIT}，需按 schema 归档（只留最新 20 条）")
    else:
        warns["W8 日志位置"].append("未找到 logs/log.md（schema 规定日志放在 vault 根的 logs/）")

    # W8 wiki 内不应再有日志
    for rel in pages:
        if is_log(rel):
            warns["W8 日志位置"].append(f"{rel} 应移出 wiki/（放到 logs/），否则会污染检索")

    # W5 同一数值跨页复制（排除 sources/，那里是数据单点）
    # 权重：结构性页面（市场/趋势/来源摘要）> 实体页 > 存根页，避免"出现次数多"被误读为"重要"
    TYPE_WEIGHT = {"market": 3, "trend": 3, "source-summary": 3, "platform": 2, "label": 2,
                   "org": 2, "show": 2, "niche": 1, "creator": 1}
    token_pages: dict[str, set] = defaultdict(set)
    token_sentence: dict[str, str] = {}
    for rel, info in page_info.items():
        if rel in SOURCES_EXEMPT or rel.startswith("sources/") or is_log(rel):
            continue
        body = info["body"]
        fm_parsed = parse_fm(info["fm"])
        weight = TYPE_WEIGHT.get(fm_parsed["type"], 1)
        for m in NUM_RE.finditer(body):
            tok = re.sub(r"\s+", "", m.group(0))
            num = re.match(r"[\d,.]+", tok).group(0).replace(",", "")
            try:
                val = float(num)
            except ValueError:
                continue
            if 1900 <= val <= 2100 and not re.search(r"亿|万|%", tok):
                continue  # 年份
            if not is_specific(tok, num, val):
                continue  # 圆整数字（10 万 / 70% / 50%）噪声太大，只报具体数值
            token_pages[tok].add((rel, weight))
            if tok not in token_sentence:
                # 取包含该数值的完整句子，避免掐头去尾
                s0 = max(body.rfind("。", 0, m.start()), body.rfind("\n", 0, m.start())) + 1
                s1 = body.find("。", m.end())
                sent = body[s0: s1 + 1 if s1 != -1 else m.end() + 80]
                token_sentence[tok] = re.sub(r"\s+", " ", sent).strip()[:180]
    dup = []
    for tok, pairs in token_pages.items():
        pages = sorted({p for p, _ in pairs})
        if len(pages) < 3:
            continue
        score = sum(w for _, w in pairs)
        dup.append((score, len(pages), tok, pages))
    dup.sort(reverse=True)
    warns["W5 数值跨页复制"].append("提示：重复次数不代表重要性；仅用于改动数值时排查漏改位置")
    for score, n, tok, ps in dup[:12]:
        warns["W5 数值跨页复制"].append(f"{tok}（{n} 页，权重 {score}）→ {token_sentence.get(tok, '')}")
    if len(dup) > 12:
        warns["W5 数值跨页复制"].append(f"… 另有 {len(dup) - 12} 个数值出现在 ≥3 页")

    # W2 raw 文件名 / W4 raw frontmatter
    if os.path.isdir(raw):
        for rel in sorted(raw_files):
            base = os.path.basename(rel)
            if re.search(r"[\$`]", base):
                warns["W2 raw 文件名含 shell 危险字符"].append(rel)
        md = [r for r in raw_files if r.endswith(".md")]
        nofm = [r for r in md if not read(os.path.join(args.vault, r)).startswith("---\n")]
        warns["W4 raw 缺 YAML frontmatter"].append(f"{len(nofm)}/{len(md)} 篇（仅统计，不阻断）")

    # manifest：机器可读的页面清单（供检索工具 / AI 路由使用）
    if not args.no_manifest:
        manifest_path = args.manifest or os.path.join(args.vault, "manifest.json")
        pages_out = []
        for rel in pages:
            info = page_info.get(rel)
            if info is None:
                continue
            fm = parse_fm(info["fm"])
            title, headings = page_outline(info["body"])
            key = rel[:-3]
            pages_out.append({
                "slug": key,
                "type": fm["type"],
                "markets": fm["markets"],
                "sources": fm["sources"],
                "updated": fm["updated"],
                "stub": fm["stub"],
                "title": title or os.path.basename(key),
                "description": fm["description"] or None,
                "aliases": fm["aliases"],
                "chars": len(info["body"]),
                "headings": headings,
                "inbound": inbound.get(key, 0) + inbound.get(os.path.basename(key), 0),
                "raw_cites": len(raw_cites(info["text"])),
            })
        manifest = {
            "generated": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "vault": os.path.abspath(args.vault),
            "counts": {
                "pages": len(pages_out),
                "stubs": sum(1 for x in pages_out if x["stub"]),
                "chars": sum(x["chars"] for x in pages_out),
            },
            "pages": pages_out,
        }
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)
        print(f"manifest: {manifest_path}（{len(pages_out)} 页，{os.path.getsize(manifest_path) / 1024:.0f} KB）")

    # 输出
    print(f"vault: {args.vault}")
    print(f"页面 {len(pages)}｜参与引用数校验 {len(actual_cites)}｜raw 文件 {len(raw_files)}")
    for group in (errors, warns):
        for name, items in group.items():
            if not items:
                continue
            is_err = name.startswith("E")
            if args.quiet and not is_err:
                continue
            print(f"\n{'❌' if is_err else '⚠️ '} {name}（{len(items)}）")
            for it in items[:20]:
                print(f"    {it}")
            if len(items) > 20:
                print(f"    … 另有 {len(items) - 20} 条")

    n_err = sum(len(v) for v in errors.values())
    n_warn = sum(len(v) for v in warns.values())
    print(f"\n汇总：ERROR {n_err}｜WARN {n_warn}")
    if n_err:
        print("❌ 预检未通过")
        return 1
    print("✅ 预检通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
