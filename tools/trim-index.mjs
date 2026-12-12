#!/usr/bin/env node
// 精简 Quartz 生成的 static/contentIndex.json（搜索索引）。
//
// 背景（2026-12 实测，236 页）：
//   - content 字段占索引体积 93.6%（965 KB / 1.05 MB）
//   - 页面末尾的「引用来源」清单（raw 文件名列表）占 content 的 7.5%，对检索几乎无价值
//   - 少数聚合页极长（markets/china-mainland 2.05 万字符、markets/us 1.85 万字符）
//
// 做法：① 去掉「引用来源」及其后内容；② 压缩连续空白；③ 按 --max-content 截断超长正文。
// 保留：slug / filePath / title / links / tags —— graph 与 explorer 组件依赖这些字段，
//       只有 content 是搜索专用的，可安全精简。
//
// 用法：
//   node tools/trim-index.mjs public/static/contentIndex.json
//   node tools/trim-index.mjs public/static/contentIndex.json --max-content 4000
//   node tools/trim-index.mjs public/static/contentIndex.json --dry-run
//
// 退出码：0 成功（含 dry-run）；1 文件不存在或 JSON 非法。

import { promises as fs } from "node:fs"
import { gzipSync } from "node:zlib"

const args = process.argv.slice(2)
const file = args.find((a) => !a.startsWith("--"))
if (!file) {
  console.error("用法：node tools/trim-index.mjs <contentIndex.json> [--max-content N] [--no-strip-citations] [--dry-run]")
  process.exit(1)
}
const flag = (name, fallback) => {
  const i = args.indexOf(name)
  return i === -1 ? fallback : args[i + 1]
}
const maxContent = Number(flag("--max-content", 6000))
const stripCitations = !args.includes("--no-strip-citations")
const dryRun = args.includes("--dry-run")

const raw = await fs.readFile(file, "utf8")
let index
try {
  index = JSON.parse(raw)
} catch (e) {
  console.error(`❌ JSON 解析失败：${file}`)
  process.exit(1)
}

const before = Buffer.byteLength(raw)
const stats = { pages: 0, stripped: 0, truncated: 0, charsBefore: 0, charsAfter: 0 }

for (const [slug, entry] of Object.entries(index)) {
  stats.pages += 1
  let content = typeof entry.content === "string" ? entry.content : ""
  stats.charsBefore += content.length

  if (stripCitations) {
    // 「引用来源」只出现一次且位于页面末尾；取最后一次出现位置截断
    const at = content.lastIndexOf("引用来源")
    if (at !== -1) {
      content = content.slice(0, at)
      stats.stripped += 1
    }
  }

  content = content
    .replace(/[ \t]{2,}/g, " ")
    .replace(/\n{2,}/g, "\n")
    .trim()

  if (content.length > maxContent) {
    content = content.slice(0, maxContent).trimEnd()
    stats.truncated += 1
  }

  stats.charsAfter += content.length
  entry.content = content
}

const out = JSON.stringify(index)
const after = Buffer.byteLength(out)

console.log(`索引：${file}`)
console.log(`页面 ${stats.pages}｜去掉引用来源 ${stats.stripped} 页｜截断 ${stats.truncated} 页（上限 ${maxContent} 字符）`)
console.log(
  `content 字符：${stats.charsBefore.toLocaleString()} → ${stats.charsAfter.toLocaleString()}（-${((1 - stats.charsAfter / stats.charsBefore) * 100).toFixed(1)}%）`,
)
console.log(
  `体积：${(before / 1e6).toFixed(3)} MB → ${(after / 1e6).toFixed(3)} MB（-${((1 - after / before) * 100).toFixed(1)}%）`,
)
console.log(`gzip：${(gzipSync(raw).length / 1024).toFixed(0)} KB → ${(gzipSync(out).length / 1024).toFixed(0)} KB`)

if (dryRun) {
  console.log("（dry-run，未写入）")
} else {
  await fs.writeFile(file, out, "utf8")
  console.log("✅ 已写入")
}
