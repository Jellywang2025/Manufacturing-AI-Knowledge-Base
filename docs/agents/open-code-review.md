# Open Code Review（Codex 额度驱动 · 零 DeepSeek 消耗）

Codex 编码子会话在每票自测通过后、提交给父会话集成与 `Codex ultra` 独立验收前，须在干净候选工作树上检查从红灯交接提交（或任务基线提交）到候选提交的差异。确认基线提交是候选的祖先。

为避免外部 API Token 消耗，默认使用 **本机 OCR CLI（已验证 v1.14.7）无 LLM 规则委托 + 独立只读 `codex exec`（已验证 codex-cli 0.173.0）** 完成跨上下文代码审查，100% 走现有 Codex CLI 额度，DeepSeek 消耗归零。

## 方式 A（默认首选 · 零额外登录，100% 走 Codex CLI 额度）

1. **预览可审文件范围（零 LLM 消耗）**：
   ```powershell
   ocr delegate preview --from <红灯交接SHA> --to <候选SHA>
   ```
2. **导出当前变更文件对应的语言级精确审查规则（零 LLM 消耗）**：
   ```powershell
   ocr delegate rule --from <红灯交接SHA> --to <候选SHA> <可审文件路径1> <可审文件路径2> > .tmp/ocr-rules.md
   ```
3. **启动独立只读 Codex 进程按规则审查 diff（注意：`codex review` 带 `--commit`/`--base` 时不可同时传自定义 `[PROMPT]`，故用独立只读 `codex exec`）**：
   ```powershell
   @"
   你是独立只读代码审查官。请只审查 git diff <红灯交接SHA>..<候选SHA> 中的可审代码文件，严格对照 .tmp/ocr-rules.md 中的规则逐项核查：
   1. 优先保证准确率（高置信度真缺陷），明确区分阻断级（安全/正确性/越权/数据损坏）与非阻断建议；
   2. 在报告顶部列明：OCR CLI 版本、Codex 模型与档位、基线 SHA、候选 SHA、已审文件列表与排除范围；
   3. 逐条给出文件路径、行号、缺陷说明与最小修复建议；无阻断问题时明确写明「PASS（0 阻断）」。
   "@ | codex exec -m gpt-6.2-sol -c model_reasoning_effort="high" --sandbox read-only --ephemeral -o <本机报告路径> -
   ```
   > 若无须加载自定义规则做轻量复核，也可直接运行 `codex review --base <红灯交接SHA> -c model="gpt-6.2-sol" -c model_reasoning_effort="high"`（不附加自定义 prompt 参数）。

## 方式 B（可选 · OCR 原生结构化 JSON 模式，走 ChatGPT/Codex 订阅 OAuth）

若本机已通过一次性 `ocr auth login --provider chatgpt` 完成授权且 `ocr llm models` 列出可用模型，可直接运行 OCR 原生模式获取 JSON/SARIF 报告：

```powershell
ocr review --from <红灯交接SHA> --to <候选SHA> --preview --format json
ocr review --provider chatgpt --model <账号可用模型> --from <红灯交接SHA> --to <候选SHA> --effort low --format json --output <本机报告路径>
```

> 严禁在未获老板明确授权时默认切回 DeepSeek 计费 API。

## 覆盖检查、处置与留档要求

- 原始审查报告包含源码片段与明细，**一律保留在仓库外（如系统临时目录或 `.tmp/`），严禁提交进仓库**；仅在 `worker_done` 与 PR 中记录脱敏摘要（工具版本、实际模型与档位、基线 SHA、候选 SHA、规则与文件覆盖、阻断发现数量及处置结论）。
- 命令失败、超时、范围不完整或漏审核心文件时必须标明阻塞，严禁把未完成审查当作通过。
- 确认的阻断发现修复后须重跑受影响测试，并针对新增差异复扫后再回报父会话进入 `Codex ultra` 独立验收。最终候选与已审内容、基线和规则一致时可复用回执；返修、合并或范围变化时须复扫实际差异。[OCR CLI 文档](https://github.com/alibaba/open-code-review/blob/main/pages/src/content/docs/zh/cli-reference.md)
