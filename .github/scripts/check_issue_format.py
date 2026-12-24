"""Validate GitHub Issue title format (4 templates) and required labels."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

SLICE_TITLE_REGEX = r"^\[[^\]]+\]\[S\d+/AC-\d+\] .+"
GENERAL_TITLE_REGEX = r"^\[(Bug|Feat|Chore)\]\[[^\]]+\] .+"

SLICE_TITLE_PATTERN = re.compile(r"^\[([^\]]+)\]\[S(\d+)/AC-(\d+)\] (.+)$")
GENERAL_TITLE_PATTERN = re.compile(r"^\[(Bug|Feat|Chore)\]\[([^\]]+)\] (.+)$")

VALID_TYPE_LABELS = frozenset(
    {"bug", "enhancement", "perf", "documentation", "spec", "chore", "ci"}
)
VALID_TRIAGE_LABELS = frozenset(
    {
        "needs-triage",
        "needs-info",
        "ready-for-agent",
        "ready-for-human",
        "accepted-pending-merge",
        "wontfix",
    }
)
VALID_ISSUE_LABELS = VALID_TYPE_LABELS | VALID_TRIAGE_LABELS


def normalize_labels(raw_labels: Iterable[Any]) -> list[str]:
    """Normalize a sequence of label names or GitHub label dicts."""
    names: list[str] = []
    for item in raw_labels:
        if isinstance(item, str):
            value = item.strip()
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            value = item["name"].strip()
        else:
            continue
        if value:
            names.append(value)
    return names


def parse_labels_json(raw_json: str) -> list[str]:
    """Parse a JSON array of label strings or GitHub label objects."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"标签 JSON 格式非法：{exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError("标签 JSON 必须是数组（如 `[\"bug\", \"needs-triage\"]`）。")
    return normalize_labels(parsed)


def validate_issue(
    title: str,
    labels: Iterable[Any] | None = None,
    *,
    require_labels: bool = True,
) -> tuple[str | None, list[str]]:
    """Validate Issue title against 4 template formats and check required valid labels."""
    errors: list[str] = []
    clean_title = title.strip() if isinstance(title, str) else ""
    kind: str | None = None

    if not clean_title or "\n" in clean_title or "\r" in clean_title:
        errors.append(
            "Issue 标题不能为空且不得换行，必须符合以下格式之一："
            "`[<版本号>][S<序号>/AC-<序号>] <中文简述>`、"
            "`[Bug][<模块或版本>] <中文简述>`、`[Feat][<业务域>] <中文简述>` 或 `[Chore][<范围>] <中文简述>`。"
        )
    else:
        slice_match = SLICE_TITLE_PATTERN.match(clean_title)
        general_match = GENERAL_TITLE_PATTERN.match(clean_title)
        if slice_match:
            version, summary = slice_match.group(1), slice_match.group(4)
            kind = "slice"
            if not version.strip():
                errors.append(f"切片 Issue 标题中的版本号不能为空：`{clean_title}`。")
            if not summary.strip():
                errors.append(f"切片 Issue 标题的中文简述不能为空：`{clean_title}`。")
        elif general_match:
            prefix, scope, summary = (
                general_match.group(1),
                general_match.group(2),
                general_match.group(3),
            )
            kind = prefix.lower()
            if not scope.strip():
                errors.append(f"{prefix} Issue 标题中的范围/模块不能为空：`{clean_title}`。")
            if not summary.strip():
                errors.append(f"{prefix} Issue 标题的中文简述不能为空：`{clean_title}`。")
        else:
            errors.append(
                f"Issue 标题不合规：`{clean_title}`；须匹配 `{SLICE_TITLE_REGEX}` "
                f"或 `{GENERAL_TITLE_REGEX}`。"
            )

    if require_labels or labels is not None:
        normalized_labels = normalize_labels(labels or ())
        matched = [name for name in normalized_labels if name in VALID_ISSUE_LABELS]
        if not matched:
            allowed_preview = ", ".join(sorted(VALID_ISSUE_LABELS))
            if not normalized_labels:
                errors.append(
                    f"Issue 缺少必填标签，必须至少附带 1 个合法仓库类型/分诊标签（允许：{allowed_preview}）。"
                )
            else:
                errors.append(
                    f"Issue 当前标签 {normalized_labels} 中无合法仓库类型/分诊标签"
                    f"（至少需要 1 个：{allowed_preview}）。"
                )

    return kind, errors


def _load_from_event(event_path: Path, event_name: str) -> tuple[bool, str, list[str]]:
    if event_name and event_name != "issues":
        return False, "", []
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    issue = payload.get("issue")
    if not isinstance(issue, dict):
        return False, "", []
    labels = normalize_labels(issue.get("labels") or ())
    return True, str(issue.get("title") or ""), labels


def _append_summary(text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 GitHub Issue 标题格式与必填标签")
    parser.add_argument("--event-path", type=Path, help="GitHub Actions GITHUB_EVENT_PATH JSON 文件")
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""), help="GitHub 事件名")
    parser.add_argument("--title", help="直接传入 Issue 标题")
    parser.add_argument("--labels-json", help="Issue 标签 JSON 数组（字符串或含 name 字段的对象数组）")
    parser.add_argument("--label", action="append", default=[], help="附加单个 Issue 标签（可重复传入）")
    parser.add_argument("--write-summary", action="store_true", help="将通过结果写入 GITHUB_STEP_SUMMARY")
    args = parser.parse_args(argv)

    labels: list[str] = []

    if args.title is not None:
        title = args.title
    elif args.event_path is not None:
        is_issue, title, event_labels = _load_from_event(args.event_path, args.event_name)
        if not is_issue:
            print(f"非 issues 事件（{args.event_name or 'unknown'}），平滑跳过 Issue 格式校验。")
            return 0
        labels = event_labels
    elif "ISSUE_TITLE" in os.environ:
        title = os.environ["ISSUE_TITLE"]
    else:
        print("用法错误：请提供 --event-path、--title 或环境变量 ISSUE_TITLE。", file=sys.stderr)
        return 2

    labels_json_source = args.labels_json
    if labels_json_source is None and "ISSUE_LABELS_JSON" in os.environ:
        labels_json_source = os.environ["ISSUE_LABELS_JSON"]

    if labels_json_source is not None:
        try:
            labels = parse_labels_json(labels_json_source)
        except ValueError as exc:
            print(f"Issue 标签参数解析失败：{exc}", file=sys.stderr)
            return 2

    if args.label:
        labels = [*labels, *normalize_labels(args.label)]

    kind, errors = validate_issue(title, labels=labels, require_labels=True)
    if errors:
        print("Issue 标题或标签格式校验失败：", file=sys.stderr)
        for item in errors:
            print(f"  - {item}", file=sys.stderr)
        print(
            "\n请使用 .github/ISSUE_TEMPLATE/ 下四套模板，并参考 docs/agents/issue-tracker.md 与 docs/agents/triage-labels.md 修正。",
            file=sys.stderr,
        )
        return 1

    message = f"Issue 格式校验通过（{kind}，标签：{', '.join(labels)}）：{title.strip()}"
    print(message)
    if args.write_summary:
        _append_summary(f"- {message}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
