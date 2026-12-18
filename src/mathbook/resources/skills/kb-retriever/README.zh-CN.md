# MathBook KB Retriever

MathBook 本地知识库检索与溯源技能。它帮助规划、写作和审校流程从项目来源单元中找到可核验的证据，并保留稳定引用。

## 使用的数据

索引文件位于 `sources/kb/*.units.jsonl`，每行包含一个来源单元。主要字段包括 `id`、`source_file`、`source_stage`、`page`、`heading`、`text` 和 `anchors.line_start/line_end`。单元 ID 应原样引用。

有效正文来源包括修复后的 Markdown、canonical Markdown，以及 native Markdown/TeX。PDF 需要先走 MathBook OCR 与修复流程。raw OCR、原始 PDF 和网页摘要不能直接作为正文引用。

## 检索原则

1. 按项目配置、来源计划和当前章节蓝图限定范围。
2. 先核对蓝图或 claim ledger 中明确指定的单元 ID。
3. 再按章节目标、标题和术语检索相关单元。
4. 对照单元正文核实每条结论，并保留文件、页码或行号锚点。
5. 证据不足时说明缺口，不把未命中写成来源中不存在。

本技能不支持 Excel。它也不会默认联网扩展本地来源。更多约束见 [SKILL.md](./SKILL.md)。

## 文件

- `SKILL.md` — agent 执行契约
- `references/pdf_reading.md` — MathBook 的 PDF 来源与核验边界
- `scripts/convert_pdf_to_images.py` — PDF 页面图像转换辅助脚本

本目录基于 [garden-skills 的 kb-retriever](https://github.com/ConardLi/garden-skills/tree/main/skills/kb-retriever) 适配。上游项目采用 MIT License。
