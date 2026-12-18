# MathBook PDF 来源边界

PDF 的导入、OCR、修复和单元索引由 MathBook 工作流负责。本参考用于明确来源边界，不是独立的 PDF 文本抽取流程。

## 可作为正文证据的状态

1. 项目来源计划登记 PDF。
2. MathBook OCR 流程生成带页锚的 raw capture。
3. OCR repair 流程产出通过质量检查的 repaired/canonical Markdown。
4. `kb_build_units.py` 为该 Markdown 生成单元索引，来源阶段标为 `repaired` 或 `canonical`。

检索正文结论时使用第 3、4 步产物。raw OCR、临时文本抽取和网页摘要都不能直接作为正文引用。

## 需要核对原 PDF 时

- 只打开能核实当前问题的页码或区域。
- 将 PDF 仅用于确认图表、公式、版面或 OCR 疑点。
- 发现 OCR 错误时，回到修复流程更正 canonical 文本，再更新对应索引。
- 引用仍指向修复后的正文单元及其页码、行号。可另注明原 PDF 用于视觉核验。

不要绕过项目配置直接运行通用抽取脚本来建立正文来源。需要重新摄取或修复时，将任务交回 MathBook 的 OCR 与 repair 阶段。
