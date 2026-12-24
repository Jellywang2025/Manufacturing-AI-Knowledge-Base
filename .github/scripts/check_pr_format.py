"""Validate GitHub PR title, Tier A/B/C body sections, and required labels."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

TITLE_REGEX = r"^(feat|fix|perf|refactor|test|docs|chore|ci|revert)\([^)]+\): .+"
TITLE_PATTERN = re.compile(
    r"^(feat|fix|perf|refactor|test|docs|chore|ci|revert)\(([^)]+)\): (.+)$"
)

TIER_A_PREFIXES = frozenset({"feat"})
TIER_B_PREFIXES = frozenset({"fix", "revert"})
TIER_C_PREFIXES = frozenset({"perf", "refactor", "test", "docs", "chore", "ci"})

TIER_A_SECTIONS = (
    "规格与设计期 POC",
    "逐票验收",
    "整体验收与清理确认",
)

TIER_A_TABLE_HEADER = (
    "子工单",
    "红灯交接 SHA",
    "编码 SHA",
    "自测（pass/fail/skip/not-run）",
    "OCR 与处置",
    "`Codex ultra` 独立验收",
)

TIER_A_TABLE_HEADER_TEXT = "| " + " | ".join(TIER_A_TABLE_HEADER) + " |"

TIER_B_SECTIONS = (
    "问题与根因",
    "修复方案与影响边界",
    "复现与回归验证",
)

TIER_C_SECTIONS = (
    "变更范围与关联",
    "核验与留档",
)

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
VALID_PR_LABELS = VALID_TYPE_LABELS | VALID_TRIAGE_LABELS

HTML_COMMENT_PATTERN = re.compile(r"<!--[\s\S]*?-->")
FENCE_PATTERN = re.compile(r"^\s*(`{3,}|~{3,})")
CLOSES_LINE_PATTERN = re.compile(r"^\s*(?:[-*]\s*)?Closes\s+#[1-9]\d*(?:\s.*)?$")
CLOSES_TOKEN_PATTERN = re.compile(r"\bCloses\s+#[1-9]\d*\b")
TABLE_SEPARATOR_CELL_PATTERN = re.compile(r"^:?-{3,}:?$")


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
        raise ValueError("标签 JSON 必须是数组（如 `[\"chore\", \"ci\"]`）。")
    return normalize_labels(parsed)


def parse_h2_sections(body: str) -> dict[str, list[str]]:
    """Extract top-level H2 markdown sections outside HTML comments and code fences."""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = HTML_COMMENT_PATTERN.sub("", normalized)

    sections: dict[str, list[str]] = {}
    current_heading: str | None = None
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in cleaned.split("\n"):
        fence_match = FENCE_PATTERN.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                fence_char = ""
                fence_len = 0
            if current_heading is not None:
                sections[current_heading].append(line)
            continue

        if not in_fence and line.startswith("## ") and not line.startswith("###"):
            heading = line[3:].strip()
            current_heading = heading
            sections.setdefault(heading, [])
            continue

        if current_heading is not None:
            sections[current_heading].append(line)

    return sections


def _parse_pipe_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        return None
    return [cell.strip() for cell in stripped[1:-1].split("|")]


def _has_exact_tier_a_table(lines: list[str]) -> bool:
    for idx, line in enumerate(lines):
        cells = _parse_pipe_row(line)
        if cells is None or tuple(cells) != TIER_A_TABLE_HEADER:
            continue
        if idx + 1 >= len(lines):
            continue
        sep_cells = _parse_pipe_row(lines[idx + 1])
        if sep_cells is None or len(sep_cells) != len(TIER_A_TABLE_HEADER):
            continue
        if all(TABLE_SEPARATOR_CELL_PATTERN.match(cell) for cell in sep_cells):
            return True
    return False


def _validate_closes_lines(lines: list[str]) -> list[str]:
    errors: list[str] = []
    valid_closes = 0
    for line in lines:
        tokens = CLOSES_TOKEN_PATTERN.findall(line)
        if len(tokens) > 1:
            errors.append(
                f"「## 整体验收与清理确认」中存在同一行多个 Closes 标记（要求每行一条 `Closes #<编号>`）：{line.strip()}"
            )
            continue
        if CLOSES_LINE_PATTERN.match(line):
            valid_closes += 1
    if valid_closes == 0:
        errors.append(
            "「## 整体验收与清理确认」缺少有效的关联关闭行，必须包含至少一行单独的 `Closes #<编号>`（如 `Closes #42`）。"
        )
    return errors


def _validate_required_sections(
    sections: dict[str, list[str]],
    required: tuple[str, ...],
    tier_label: str,
) -> list[str]:
    errors: list[str] = []
    for heading in required:
        if heading not in sections:
            errors.append(f"{tier_label} PR 缺少必填章节：`## {heading}`。")
        elif not any(line.strip() for line in sections[heading]):
            errors.append(f"{tier_label} PR 章节 `## {heading}` 正文不能为空。")
    return errors


def validate_pr(
    title: str,
    body: str,
    labels: Iterable[Any] | None = None,
    *,
    require_labels: bool = False,
) -> tuple[str | None, list[str]]:
    """Validate PR title, tier-specific body sections, and optional/required labels."""
    errors: list[str] = []
    clean_title = title.strip() if isinstance(title, str) else ""

    if not clean_title or "\n" in clean_title or "\r" in clean_title:
        errors.append(f"PR 标题不能为空且不得换行，须匹配正则 `{TITLE_REGEX}`。")
        return None, errors

    match = TITLE_PATTERN.match(clean_title)
    if not match:
        errors.append(
            f"PR 标题不合规：`{clean_title}`；须匹配正则 `{TITLE_REGEX}`"
            "（如 `feat(0.0.5): ...`、`fix(knowledge): ...` 或 `chore(governance): ...`）。"
        )
        return None, errors

    pr_type, scope, summary = match.group(1), match.group(2), match.group(3)
    if not scope.strip():
        errors.append(f"PR 标题括号内的作用域不能为空：`{clean_title}`。")
    if not summary.strip():
        errors.append(f"PR 标题冒号后的中文简述不能为空：`{clean_title}`。")
    if errors:
        return None, errors

    clean_body = body if isinstance(body, str) else ""
    sections = parse_h2_sections(clean_body)

    if pr_type in TIER_A_PREFIXES:
        tier = "A"
        errors.extend(_validate_required_sections(sections, TIER_A_SECTIONS, "A 档（`feat(...)`）"))
        if "逐票验收" in sections and not _has_exact_tier_a_table(sections["逐票验收"]):
            errors.append(
                "A 档 PR「## 逐票验收」缺少固定 6 列表头或分隔行，必须严格使用：\n"
                f"  {TIER_A_TABLE_HEADER_TEXT}"
            )
        if "整体验收与清理确认" in sections:
            errors.extend(_validate_closes_lines(sections["整体验收与清理确认"]))
    elif pr_type in TIER_B_PREFIXES:
        tier = "B"
        errors.extend(
            _validate_required_sections(sections, TIER_B_SECTIONS, f"B 档（`{pr_type}(...)`）")
        )
    else:
        tier = "C"
        errors.extend(
            _validate_required_sections(sections, TIER_C_SECTIONS, f"C 档（`{pr_type}(...)`）")
        )

    if require_labels or labels is not None:
        normalized_labels = normalize_labels(labels or ())
        matched_labels = [name for name in normalized_labels if name in VALID_PR_LABELS]
        if not matched_labels:
            allowed_preview = ", ".join(sorted(VALID_PR_LABELS))
            if not normalized_labels:
                errors.append(
                    f"PR 缺少必填标签，必须至少附带 1 个仓库合法类型/分诊标签（允许：{allowed_preview}）。"
                )
            else:
                errors.append(
                    f"PR 当前标签 {normalized_labels} 中无仓库合法类型/分诊标签"
                    f"（至少需要 1 个：{allowed_preview}）。"
                )

    return tier, errors


def _load_from_event(event_path: Path, event_name: str) -> tuple[bool, str, str, list[str]]:
    if event_name and event_name != "pull_request":
        return False, "", "", []
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        return False, "", "", []
    labels = normalize_labels(pr.get("labels") or ())
    return True, str(pr.get("title") or ""), str(pr.get("body") or ""), labels


def _append_summary(text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 GitHub PR 标题、三档正文与必填标签")
    parser.add_argument("--event-path", type=Path, help="GitHub Actions GITHUB_EVENT_PATH JSON 文件")
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""), help="GitHub 事件名")
    parser.add_argument("--title", help="直接传入 PR 标题")
    parser.add_argument("--body", help="直接传入 PR 正文")
    parser.add_argument("--body-file", type=Path, help="从文件读取 PR 正文")
    parser.add_argument("--labels-json", help="PR 标签 JSON 数组（字符串或含 name 字段的对象数组）")
    parser.add_argument("--label", action="append", default=[], help="附加单个 PR 标签（可重复传入）")
    parser.add_argument("--require-labels", action="store_true", help="强制要求至少存在 1 个合法标签")
    parser.add_argument("--write-summary", action="store_true", help="将通过结果写入 GITHUB_STEP_SUMMARY")
    args = parser.parse_args(argv)

    labels: list[str] | None = None
    require_labels = bool(args.require_labels)

    if args.title is not None:
        title = args.title
        if args.body_file is not None:
            body = args.body_file.read_text(encoding="utf-8")
        else:
            body = args.body if args.body is not None else os.environ.get("PR_BODY", "")
    elif args.event_path is not None:
        is_pr, title, body, event_labels = _load_from_event(args.event_path, args.event_name)
        if not is_pr:
            print(f"非 pull_request 事件（{args.event_name or 'unknown'}），平滑跳过 PR 格式校验。")
            return 0
        labels = event_labels
        require_labels = True
    elif "PR_TITLE" in os.environ:
        title = os.environ["PR_TITLE"]
        body = (
            args.body_file.read_text(encoding="utf-8")
            if args.body_file is not None
            else os.environ.get("PR_BODY", "")
        )
    else:
        print("用法错误：请提供 --event-path、--title 或环境变量 PR_TITLE。", file=sys.stderr)
        return 2

    labels_json_source = args.labels_json
    if labels_json_source is None and "PR_LABELS_JSON" in os.environ:
        labels_json_source = os.environ["PR_LABELS_JSON"]

    if labels_json_source is not None:
        try:
            labels = parse_labels_json(labels_json_source)
        except ValueError as exc:
            print(f"PR 标签参数解析失败：{exc}", file=sys.stderr)
            return 2
        require_labels = True

    if args.label:
        labels = [*(labels or ()), *normalize_labels(args.label)]
        require_labels = True

    tier, errors = validate_pr(title, body, labels=labels, require_labels=require_labels)
    if errors:
        print("PR 标题、正文或标签格式校验失败：", file=sys.stderr)
        for item in errors:
            print(f"  - {item}", file=sys.stderr)
        print(
            "\n请参考 .github/pull_request_template.md、docs/agents/issue-tracker.md 与 docs/agents/triage-labels.md 修正后重试。",
            file=sys.stderr,
        )
        return 1

    label_note = f"（标签：{', '.join(labels)}）" if labels else "（本地离线模式，未传标签）"
    message = f"PR 格式校验通过（{tier} 档模板）{label_note}：{title.strip()}"
    print(message)
    if args.write_summary:
        _append_summary(f"- {message}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
