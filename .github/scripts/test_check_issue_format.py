import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from check_issue_format import main, validate_issue


class CheckIssueFormatTest(unittest.TestCase):
    def test_valid_four_issue_templates_pass(self):
        cases = (
            ("[0.0.5][S1/AC-01] ProLayout 三中心壳层与多标签页工作台", ["ready-for-agent"], "slice"),
            ("[Bug][knowledge] 合同预览水印中文姓名未显示", ["bug", "needs-triage"], "bug"),
            ("[Feat][驾驶舱] 新增按客户维度筛查逾期回款", ["enhancement", "needs-triage"], "feat"),
            ("[Chore][governance] 升级 PR 与 Issue 双端门禁", ["chore", "needs-triage"], "chore"),
        )
        for title, labels, expected_kind in cases:
            with self.subTest(title=title):
                kind, errors = validate_issue(title, labels=labels)
                self.assertEqual(kind, expected_kind)
                self.assertEqual(errors, [])

    def test_invalid_issue_titles_are_rejected(self):
        for title in (
            "",
            "裸写的 Issue 标题",
            "[0.0.5] 缺少切片与 AC 编号",
            "[0.0.5][S1/AC-01]缺少空格",
            "[0.0.5][S1/AC-xx] 非数字 AC",
            "[Task][governance] 非白名单前缀",
            "[bug][knowledge] 小写前缀不合规",
            "[Bug][] 空范围",
            "[Bug][   ] 空白范围",
            "[Feat][驾驶舱]    ",
            "[Chore][governance] 含换行\n标题",
        ):
            with self.subTest(title=title):
                _, errors = validate_issue(title, labels=["needs-triage"])
                self.assertTrue(errors)

    def test_missing_or_invalid_issue_labels_are_rejected(self):
        _, errors_empty = validate_issue(
            "[0.0.5][S1/AC-01] 缺标签的切片", labels=[], require_labels=True
        )
        self.assertTrue(any("缺少必填标签" in err for err in errors_empty))

        _, errors_unknown = validate_issue(
            "[Bug][ocr] 只有无效标签", labels=["custom-untracked"], require_labels=True
        )
        self.assertTrue(any("无合法仓库类型/分诊标签" in err for err in errors_unknown))

    def test_cli_event_mode_handles_issues_and_skips_non_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_event = root / "issue_ok.json"
            ok_event.write_text(
                json.dumps(
                    {
                        "issue": {
                            "title": "[Bug][analytics] 逾期金额统计重复计入",
                            "labels": [{"name": "bug"}, {"name": "needs-triage"}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--event-path", str(ok_event), "--event-name", "issues"])
            self.assertEqual(code, 0)
            self.assertIn("bug", out.getvalue())

            bad_event = root / "issue_bad.json"
            bad_event.write_text(
                json.dumps(
                    {
                        "issue": {
                            "title": "随便提一个 Issue",
                            "labels": [],
                        }
                    }
                ),
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                code_bad = main(["--event-path", str(bad_event), "--event-name", "issues"])
            self.assertEqual(code_bad, 1)
            self.assertIn("标题不合规", err.getvalue())
            self.assertIn("缺少必填标签", err.getvalue())

            push_event = root / "push.json"
            push_event.write_text(json.dumps({"ref": "refs/heads/main"}), encoding="utf-8")
            out_push = io.StringIO()
            with redirect_stdout(out_push):
                code_push = main(["--event-path", str(push_event), "--event-name", "push"])
            self.assertEqual(code_push, 0)
            self.assertIn("平滑跳过", out_push.getvalue())


if __name__ == "__main__":
    unittest.main()
