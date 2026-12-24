import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from check_pr_format import TIER_A_TABLE_HEADER_TEXT, main, validate_pr

VALID_TIER_A_BODY = f"""
<!-- 模板提示注释，校验时应被忽略 -->

## 规格与设计期 POC

- 仓库内 Spec 路径、版本、确认提交、候选提交及各票依赖：`spec/implement/05-frontend-antd-history-panorama-and-demo-sandbox.md`（`0.0.5`）
- 设计期有界 POC 结论与未合入说明：React 19.2 + Ant Design 5 兼容验证通过，POC 分支未合入。

## 逐票验收

{TIER_A_TABLE_HEADER_TEXT}
| --- | --- | --- | --- | --- | --- |
| #41 | 跳过（常规切片） | `abc1234` | `pass`（Vitest 全绿） | 无阻塞项 | 归入版本终审 |
| #45 | `def5678` | `999aaaa` | `pass` | 已处置 1 条建议 | `PASS` |

## 整体验收与清理确认

- `Codex ultra` 最终跨模块整体意图终审结论与候选 SHA：`PASS`（`999aaaa`）
- 本地全量测试与 GitHub Actions 链接：已通过
- 发布及回滚影响核对：无数据库迁移，支持按 commit 回滚
- 剩余风险与清理清单：待合入后清理
- 关联关闭：
Closes #41
- Closes #45
"""

VALID_TIER_B_BODY = """
## 问题与根因

- 关联工单 / CI 失败链接：Fixes #42
- 故障现象与触发条件：SQLite 测试并发写锁冲突
- 真实根因：直连草案用例未隔离后台异步索引任务
- 同类隐患全仓排查结论：已全仓扫描并一次性清零同类夹具

## 修复方案与影响边界

- 核心改动点：隔离后台索引任务启停边界
- 数据 / 配置 / 兼容性影响：无生产数据结构与对外接口变化
- 回滚方案：直接回退本提交即可

## 复现与回归验证

- 修前复现失败证据：原用例偶发 `database is locked`
- 修后回归测试通过证据：`uv run pytest` 连续 5 次全绿（`pass`）
- 剩余未测边界：无
"""

VALID_TIER_C_BODY = """
## 变更范围与关联

- 关联版本 / 文档 / Issue：治理底座与 `Spec-05` 准备
- 核心改动点：升级 PR 三档门禁、补齐 4 套 Issue 模板与双端校验
- 影响范围与回滚边界：零业务生产代码改动，双向门可随时回滚

## 核验与留档

- 本地实测：`check-governance.sh` 与单元测试全部 `pass`
- 限制边界与留档说明：未修改任何业务生产代码
"""


class CheckPrFormatTest(unittest.TestCase):
    def test_valid_tier_a_feat_pr_passes(self):
        tier, errors = validate_pr(
            "feat(0.0.5): Ant Design 5 三中心壳层与历史全景",
            VALID_TIER_A_BODY,
            labels=["enhancement"],
            require_labels=True,
        )
        self.assertEqual(tier, "A")
        self.assertEqual(errors, [])

    def test_valid_tier_b_fix_and_revert_prs_pass(self):
        for title, labels in (
            ("fix(0.0.4b): 隔离 SQLite ACL 草案测试后台任务", ["bug"]),
            ("revert(0.0.5): 回滚异常列表缓存改动", ["bug", "chore"]),
        ):
            with self.subTest(title=title):
                tier, errors = validate_pr(title, VALID_TIER_B_BODY, labels=labels, require_labels=True)
                self.assertEqual(tier, "B")
                self.assertEqual(errors, [])

    def test_valid_tier_c_prs_pass_for_all_six_prefixes(self):
        for title, labels in (
            ("perf(history): 优化十万行分页排序键", ["perf"]),
            ("refactor(analytics): 抽取查询分页投影辅助函数", ["chore"]),
            ("test(knowledge): 补齐文档防越权边界单测", ["ci"]),
            ("docs(0.0.4b): 归档验收证据与总账勾销", ["documentation", "spec"]),
            ("chore(governance): 落地 PR 与 Issue 双端门禁", ["chore"]),
            ("ci(governance): 纯治理路径跳过重型慢检", ["ci"]),
        ):
            with self.subTest(title=title):
                tier, errors = validate_pr(title, VALID_TIER_C_BODY, labels=labels, require_labels=True)
                self.assertEqual(tier, "C")
                self.assertEqual(errors, [])

    def test_invalid_titles_are_rejected(self):
        for title in (
            "",
            "随便写个标题",
            "feat: 缺少括号作用域",
            "feat(): 空作用域",
            "feat(   ): 空白作用域",
            "feat(0.0.5):缺少空格",
            "feat(0.0.5):    ",
            "update(0.0.5): 非白名单前缀",
            "FEAT(0.0.5): 大写前缀不合规",
            "chore(governance): 含换行\n标题",
        ):
            with self.subTest(title=title):
                tier, errors = validate_pr(title, VALID_TIER_C_BODY)
                self.assertIsNone(tier)
                self.assertTrue(errors)

    def test_tier_a_missing_section_altered_header_and_missing_closes_rejected(self):
        for heading in ("## 规格与设计期 POC", "## 逐票验收", "## 整体验收与清理确认"):
            with self.subTest(missing=heading):
                broken = VALID_TIER_A_BODY.replace(heading, "## 其他标题")
                tier, errors = validate_pr("feat(0.0.5): 缺少必填章节", broken)
                self.assertEqual(tier, "A")
                self.assertTrue(any(heading in err for err in errors))

        broken_header = VALID_TIER_A_BODY.replace("OCR 与处置", "代码审查")
        _, errors_header = validate_pr("feat(0.0.5): 篡改表头", broken_header)
        self.assertTrue(any("固定 6 列表头" in err for err in errors_header))

        no_closes = VALID_TIER_A_BODY.replace("Closes #41", "关联 #41").replace("- Closes #45", "")
        _, errors_closes = validate_pr("feat(0.0.5): 缺少 Closes", no_closes)
        self.assertTrue(any("Closes #" in err for err in errors_closes))

        multi_closes = VALID_TIER_A_BODY.replace("Closes #41\n- Closes #45", "Closes #41, Closes #45")
        _, errors_multi = validate_pr("feat(0.0.5): 同行多 Closes", multi_closes)
        self.assertTrue(any("同一行多个 Closes" in err for err in errors_multi))

    def test_tier_b_missing_section_or_wrong_tier_rejected(self):
        for heading in ("## 问题与根因", "## 修复方案与影响边界", "## 复现与回归验证"):
            with self.subTest(missing=heading):
                broken = VALID_TIER_B_BODY.replace(heading, "## 变更范围与关联")
                tier, errors = validate_pr("fix(knowledge): 缺根因节", broken)
                self.assertEqual(tier, "B")
                self.assertTrue(any(heading in err for err in errors))

        _, errors_tier_c_body = validate_pr("fix(knowledge): 错用 C 档模板", VALID_TIER_C_BODY)
        self.assertGreaterEqual(len(errors_tier_c_body), 3)

        _, errors_revert = validate_pr("revert(knowledge): 错用 C 档模板", VALID_TIER_C_BODY)
        self.assertGreaterEqual(len(errors_revert), 3)

    def test_tier_c_missing_or_empty_section_and_wrong_tier_rejected(self):
        missing_second = "## 变更范围与关联\n\n- 变更点：更新文档\n"
        _, errors = validate_pr("docs(spec): 缺少核验章节", missing_second)
        self.assertTrue(any("## 核验与留档" in err for err in errors))

        empty_second = "## 变更范围与关联\n\n- 变更点：更新文档\n\n## 核验与留档\n\n   \n"
        _, errors_empty = validate_pr("ci(governance): 空核验章节", empty_second)
        self.assertTrue(any("不能为空" in err for err in errors_empty))

        _, errors_wrong = validate_pr("chore(governance): 错用 B 档模板", VALID_TIER_B_BODY)
        self.assertGreaterEqual(len(errors_wrong), 2)

    def test_label_validation_enforced_when_required(self):
        _, errors_empty = validate_pr(
            "chore(governance): 无标签", VALID_TIER_C_BODY, labels=[], require_labels=True
        )
        self.assertTrue(any("缺少必填标签" in err for err in errors_empty))

        _, errors_unknown = validate_pr(
            "chore(governance): 非法标签",
            VALID_TIER_C_BODY,
            labels=["random-untracked-label"],
            require_labels=True,
        )
        self.assertTrue(any("无仓库合法类型/分诊标签" in err for err in errors_unknown))

        _, errors_dict_labels = validate_pr(
            "ci(governance): GitHub 对象格式标签",
            VALID_TIER_C_BODY,
            labels=[{"name": "ci"}, {"name": "chore"}],
            require_labels=True,
        )
        self.assertEqual(errors_dict_labels, [])

    def test_headings_in_comments_or_code_fences_do_not_count(self):
        faked = """
<!--
## 变更范围与关联
- 注释里不算
-->

```markdown
## 核验与留档
- 代码块里不算
```
"""
        _, errors = validate_pr("chore(governance): 假章节测试", faked)
        self.assertEqual(len(errors), 2)

    def test_cli_event_path_enforces_labels_and_skips_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pr_event = root / "pr.json"
            pr_event.write_text(
                json.dumps(
                    {
                        "pull_request": {
                            "title": "chore(governance): 测试事件模式",
                            "body": VALID_TIER_C_BODY,
                            "labels": [{"name": "chore"}, {"name": "ci"}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--event-path", str(pr_event), "--event-name", "pull_request"])
            self.assertEqual(code, 0)
            self.assertIn("C 档模板", out.getvalue())

            pr_no_labels = root / "pr_no_labels.json"
            pr_no_labels.write_text(
                json.dumps(
                    {
                        "pull_request": {
                            "title": "chore(governance): 事件模式缺标签必须拦截",
                            "body": VALID_TIER_C_BODY,
                            "labels": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                code_no_labels = main(
                    ["--event-path", str(pr_no_labels), "--event-name", "pull_request"]
                )
            self.assertEqual(code_no_labels, 1)
            self.assertIn("缺少必填标签", err.getvalue())

            push_event = root / "push.json"
            push_event.write_text(json.dumps({"ref": "refs/heads/main"}), encoding="utf-8")
            out_push = io.StringIO()
            with redirect_stdout(out_push):
                code_push = main(["--event-path", str(push_event), "--event-name", "push"])
            self.assertEqual(code_push, 0)
            self.assertIn("平滑跳过", out_push.getvalue())

    def test_cli_supports_labels_json_and_env(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(
                [
                    "--title",
                    "perf(history): 基准提速",
                    "--body",
                    VALID_TIER_C_BODY,
                    "--labels-json",
                    '["perf"]',
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("perf", out.getvalue())

        err = io.StringIO()
        with patch.dict(os.environ, {"PR_LABELS_JSON": "[]"}), redirect_stderr(err):
            code_env = main(["--title", "docs(spec): 空标签环境变量", "--body", VALID_TIER_C_BODY])
        self.assertEqual(code_env, 1)
        self.assertIn("缺少必填标签", err.getvalue())


if __name__ == "__main__":
    unittest.main()
