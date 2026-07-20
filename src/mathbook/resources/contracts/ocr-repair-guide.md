# OCR Repair Guide

OCR 后修复层的真源。这里记录 PPOCR 等工具在数学书/PDF 摄取中反复出现的错误类型、例子和修复规则。

用途: OCR raw md 不直接进知识单元库。修复 agent 读取本文件,同时对照原始 PDF,产出 repaired md 供下游使用。
本层只修复 OCR 产生的 Markdown;人工提供或产品仓生成的可信 TeX 不进入 OCR repair,应直接以 `native_tex` 构建 KB units。

原则:

- 原始 PDF 是最终裁判;OCR raw md 是待修材料,不是事实源本身。
- 保留 `<!-- page N -->` 页锚,因为下游 claim ledger 要依赖它做 source anchor。
- 只修 OCR/结构错误,不改写、不摘要、不润色、不补写 PDF 中没有的内容。
- 不确定处保留原文,加 `<!-- FIXME-OCR: ... -->`,不要猜。
- 修复后新增发现的稳定错误类型,回写到本文的“错误类型”或“待沉淀”。

## Agent 输入/输出契约

输入:

- 原始 PDF 路径。
- OCR raw Markdown 路径。
- OCR 图片目录。
- 本文件。

输出:

- `*.repaired.md`:修复后的 Markdown,下游只读这个文件。
- 可选 `*.repair-notes.md` 或 JSON:记录本轮修复的错误类型、数量级、不确定点。

## 可调用工具

当前落地工具是通用 OCR repair agent。最小输入是任意一本书/论文的本地 PDF 和它的 OCR raw Markdown:

```bash
python tools/ocr_repair_agent.py <raw.pdf> <ocr-raw.md> \
  --repair-guide <repair-memory.md>
```

如果 `ocr-raw.md` 内引用了 `imgs/...` 或 `images/...`,工具会自动推断图片目录;否则显式传
`--images-dir <ocr-images-dir>`。默认输出到 `<ocr-raw-md-dir>/<ocr-raw-md-stem>.repair/`。

常用完整形式:

```bash
python tools/ocr_repair_agent.py <raw.pdf> <ocr-raw.md> \
  --images-dir <ocr-images-dir> \
  --repair-guide <repair-memory.md> \
  --out-dir <repaired-output-dir> \
  --name <source-id> \
  --kb-units <repaired-output-dir>/<source-id>.units.jsonl
```

输出目录包含:

- `*.repaired.md`
- `*.repair-notes.md`
- `*.repair-report.json`
- 复制后的图片目录(如 `imgs/`)
- 可选 `*.units.jsonl`

工具模式:

- `--mode local`:确定性修复已沉淀的错误类型,默认模式,可复现。
- `--mode agent`:调用外部命令行 agent。prompt 走 stdin,路径通过 `OCR_REPAIR_*` 环境变量传入。
- `--mode local-then-agent`:先确定性修复,再把 prepass 交给外部 agent 精修。
- `--mode codex`:内置调用 `codex exec`。prompt 走 stdin,路径通过 `OCR_REPAIR_*` 环境变量传入。
- `--mode local-then-codex`:先确定性修复,再调用 `codex exec` 精修。这是推荐的闭环模式。

外部 agent 仍必须遵守本文边界:不改写、不摘要、不补写 PDF 中没有的内容。

Codex 精修通用形式:

```bash
python tools/ocr_repair_agent.py <raw.pdf> <ocr-raw.md> \
  --mode local-then-codex \
  --dangerously-bypass-approvals-and-sandbox \
  --repair-guide <repair-memory.md> \
  --out-dir <repaired-output-dir> \
  --kb-units <repaired-output-dir>/<source-id>.units.jsonl
```

常用 Codex 参数:

- `--codex-model <model>`:指定模型。
- `--codex-profile <profile>`:使用本机 Codex profile。
- `--codex-search`:允许 Codex web search。
- `--codex-add-dir <dir>`:给 Codex 额外写入目录。
- `--context-file <path>`:可选参考材料,只供判断 OCR 修复时对照,不作为被修复对象。
- `--dry-run-agent`:只生成 prompt 和命令,不真正调用 Codex。

注意: `--dangerously-bypass-approvals-and-sandbox` 会直接传给 `codex exec`,只应在本机可信环境里使用。

## 错误类型

### OCR-MATH-001: 数学算子/罗马体被拆成空格字母

Evidence:

```text
\operatorname{S p e c}
\operatorname{d i m}_{\mathbb{C}}
\mathbf{M a p}
```

Repair:

```text
\operatorname{Spec}
\operatorname{dim}_{\mathbb{C}}
\mathbf{Map}
```

Rule:

- 在数学公式中,算子、缩写和罗马体单词不得被逐字母空格拆开。
- 先按数学上下文和 PDF 对照修复;不要对普通英文正文做全局无脑去空格。

### OCR-MATH-002: 罗马体短语被拆成空格字母

Evidence:

```text
\mathrm{~f o r~a n y~}
\mathrm{f o r~a l l~}
\mathrm{a n d}
\mathrm{o r}
\mathrm{o t h e r w i s e}
```

Repair:

```text
\mathrm{~for any~}
\mathrm{for all~}
\mathrm{and}
\mathrm{or}
\mathrm{otherwise}
```

Rule:

- `\mathrm{...}` 内的英文短语若被逐字母拆开,按 PDF 恢复为正常词。
- 保留原有空格语义,但修掉字母间的误空格。
- 对 `and/or/for all/for any` 这类连接词,需要保留数学文本中的词边界,可用 `~` 防止粘连。

### OCR-TEXT-001: dash/重音字符 mojibake

Rule:

- 只修经过原始 PDF 确认的 mojibake 模式。
- 专有名词映射属于当前项目的 repair memory,不得写入通用工具代码。
- 不确定的人名、书名、外文重音不猜;保留并写入 repair notes。

### OCR-STRUCT-001: 标题层级误判

Evidence:

```text
## Proof
```

出现在定理/引理之后时,通常不是二级标题,而是证明段落的标签。

Repair:

```text
Proof.
```

或按原 PDF 排版恢复为普通段落。

Rule:

- `Proof`, `Summary`, `Remark`, `Example`, `Theorem`, `Lemma`, `Proposition` 的标题层级必须对照 PDF 判断。
- 不要因为 OCR 给了 `##`/`####` 就信任层级。

### OCR-ASSET-001: 图片目录名与预期不一致

Evidence:

```text
DESIGN 早期写 images/
PPOCR 实测输出 imgs/
Markdown 引用: <img src="imgs/...jpg">
```

Repair:

- 若 Markdown 引用和实际目录一致,不必为了命名统一强行改动。
- 若进入产品仓需要统一目录,同时改目录名和 Markdown 引用,并在 repair notes 中记录。

Rule:

- repaired md 内部图片链接必须可解析。
- 下游若要求统一目录名,在修复层完成,不要把不一致传给知识单元库。

### OCR-ASSET-002: 抽取了未被 Markdown 引用的图片

Evidence:

```text
imgs/img_in_header_image_box_706_123_773_187.jpg
```

某次实测中存在于图片目录,但未被 Markdown 正文引用。

Repair:

- 对照 PDF 判断是否为页眉、装饰、重复图或 OCR 漏插图。
- 若是页眉/装饰,可保留在 raw 目录但不进入 repaired 正文。
- 若是正文图漏插,补入正确页锚附近,并记录 `source page`。

Rule:

- 不要仅凭文件存在就插图;PDF 位置是裁判。

## 修复检查清单

- 页锚数量和顺序未丢失。
- 章节/节标题与 PDF 目录结构一致。
- 常见数学算子未被拆字母。
- `\mathrm{...}` 中的英文短语未被拆字母。
- 图片引用路径全部存在。
- 未引用图片已判断:装饰/页眉/漏插。
- 不确定处有 `FIXME-OCR`,而不是被猜测修掉。

## 待沉淀

-
