import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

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
- 剩余风险与清理清单：待合入后清理
- 关联关闭：
Closes #41
- Closes #45
"""

VALID_TIER_B_BODY = """
## 变更范围与关联

- 关联版本 / 文档 / Issue：治理底座与 `Spec-05` 准备
- 核心变更点：落地 PR 格式门禁脚本与文档同步

## 核验与留档

- 本地实测：`check-governance.sh` 与单元测试全部 `pass`
- 限制边界：未修改任何业务生产代码
"""


class CheckPrFormatTest(unittest.TestCase):
    def test_valid_tier_a_feat_pr_passes(self):
        tier, errors = validate_pr("feat(0.0.5): Ant Design 5 三中心壳层与历史全景", VALID_TIER_A_BODY)
        self.assertEqual(tier, "A")
        self.assertEqual(errors, [])

    def test_valid_tier_b_prs_pass_for_all_non_feat_prefixes(self):
        for title in (
            "fix(0.0.4b): 隔离 SQLite ACL 草案测试后台任务",
            "docs(0.0.4b): 归档验收证据与总账勾销",
            "test(knowledge): 补齐文档防越权边界单测",
            "chore(governance): 落地 PR 格式门禁与防空转卡扣",
            "refactor(analytics): 抽取查询分页投影辅助函数",
        ):
            with self.subTest(title=title):
                tier, errors = validate_pr(title, VALID_TIER_B_BODY)
                self.assertEqual(tier, "B")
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
                tier, errors = validate_pr(title, VALID_TIER_B_BODY)
                self.assertIsNone(tier)
                self.assertTrue(errors)

    def test_tier_a_missing_section_is_rejected(self):
        for heading in ("## 规格与设计期 POC", "## 逐票验收", "## 整体验收与清理确认"):
            with self.subTest(missing=heading):
                broken = VALID_TIER_A_BODY.replace(heading, "## 其他标题")
                tier, errors = validate_pr("feat(0.0.5): 缺少必填章节", broken)
                self.assertEqual(tier, "A")
                self.assertTrue(any(heading in err for err in errors))

    def test_tier_a_altered_table_header_is_rejected(self):
        broken_header = VALID_TIER_A_BODY.replace("OCR 与处置", "代码审查")
        tier, errors = validate_pr("feat(0.0.5): 篡改表头", broken_header)
        self.assertEqual(tier, "A")
        self.assertTrue(any("固定 6 列表头" in err for err in errors))

        missing_col = VALID_TIER_A_BODY.replace(" | `Codex ultra` 独立验收 |", " |")
        _, errors_col = validate_pr("feat(0.0.5): 缺少一列", missing_col)
        self.assertTrue(any("固定 6 列表头" in err for err in errors_col))

    def test_tier_a_missing_or_invalid_closes_is_rejected(self):
        no_closes = VALID_TIER_A_BODY.replace("Closes #41", "关联 #41").replace("- Closes #45", "")
        _, errors = validate_pr("feat(0.0.5): 缺少 Closes", no_closes)
        self.assertTrue(any("Closes #" in err for err in errors))

        placeholder = VALID_TIER_A_BODY.replace("Closes #41", "Closes #编号").replace("- Closes #45", "")
        _, errors_placeholder = validate_pr("feat(0.0.5): 占位符未填", placeholder)
        self.assertTrue(any("Closes #" in err for err in errors_placeholder))

        multi_same_line = VALID_TIER_A_BODY.replace("Closes #41\n- Closes #45", "Closes #41, Closes #45")
        _, errors_multi = validate_pr("feat(0.0.5): 单行多个 Closes", multi_same_line)
        self.assertTrue(any("同一行多个 Closes" in err for err in errors_multi))

    def test_tier_a_with_tier_b_body_is_rejected(self):
        _, errors = validate_pr("feat(0.0.5): 错用 B 档模板", VALID_TIER_B_BODY)
        self.assertGreaterEqual(len(errors), 3)

    def test_tier_b_missing_or_empty_section_is_rejected(self):
        missing_second = "## 变更范围与关联\n\n- 变更点：更新文档\n"
        _, errors = validate_pr("docs(spec): 缺少核验章节", missing_second)
        self.assertTrue(any("## 核验与留档" in err for err in errors))

        empty_second = "## 变更范围与关联\n\n- 变更点：更新文档\n\n## 核验与留档\n\n   \n"
        _, errors_empty = validate_pr("docs(spec): 空核验章节", empty_second)
        self.assertTrue(any("不能为空" in err for err in errors_empty))

        _, errors_wrong_tier = validate_pr("chore(governance): 错用 A 档模板", VALID_TIER_A_BODY)
        self.assertGreaterEqual(len(errors_wrong_tier), 2)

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

    def test_cli_event_path_handles_pr_and_skips_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pr_event = root / "pr.json"
            pr_event.write_text(
                json.dumps(
                    {
                        "pull_request": {
                            "title": "chore(governance): 测试事件模式",
                            "body": VALID_TIER_B_BODY,
                        }
                    }
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--event-path", str(pr_event), "--event-name", "pull_request"])
            self.assertEqual(code, 0)
            self.assertIn("B 档模板", out.getvalue())

            push_event = root / "push.json"
            push_event.write_text(json.dumps({"ref": "refs/heads/main"}), encoding="utf-8")
            out_push = io.StringIO()
            with redirect_stdout(out_push):
                code_push = main(["--event-path", str(push_event), "--event-name", "push"])
            self.assertEqual(code_push, 0)
            self.assertIn("平滑跳过", out_push.getvalue())

            bad_event = root / "bad_pr.json"
            bad_event.write_text(
                json.dumps({"pull_request": {"title": "bad title", "body": ""}}),
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                code_bad = main(["--event-path", str(bad_event), "--event-name", "pull_request"])
            self.assertEqual(code_bad, 1)
            self.assertIn("校验失败", err.getvalue())


if __name__ == "__main__":
    unittest.main()
