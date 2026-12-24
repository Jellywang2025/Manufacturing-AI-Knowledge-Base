"""Validate GitHub PR title and body against repository Tier A/B templates."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

TITLE_REGEX = r"^(feat|fix|docs|test|chore|refactor)\([^)]+\): .+"
TITLE_PATTERN = re.compile(r"^(feat|fix|docs|test|chore|refactor)\(([^)]+)\): (.+)$")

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
    "变更范围与关联",
    "核验与留档",
)

HTML_COMMENT_PATTERN = re.compile(r"<!--[\s\S]*?-->")
FENCE_PATTERN = re.compile(r"^\s*(`{3,}|~{3,})")
CLOSES_LINE_PATTERN = re.compile(r"^\s*(?:[-*]\s*)?Closes\s+#[1-9]\d*(?:\s.*)?$")
CLOSES_TOKEN_PATTERN = re.compile(r"\bCloses\s+#[1-9]\d*\b")
TABLE_SEPARATOR_CELL_PATTERN = re.compile(r"^:?-{3,}:?$")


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
    cells = [cell.strip() for cell in stripped[1:-1].split("|")]
    return cells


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


def validate_pr(title: str, body: str) -> tuple[str | None, list[str]]:
    """Validate PR title and body. Returns (tier, errors)."""
    errors: list[str] = []
    clean_title = title.strip() if isinstance(title, str) else ""

    if not clean_title or "\n" in clean_title or "\r" in clean_title:
        errors.append(f"PR 标题不能为空且不得换行，须匹配正则 `{TITLE_REGEX}`。")
        return None, errors

    match = TITLE_PATTERN.match(clean_title)
    if not match:
        errors.append(
            f"PR 标题不合规：`{clean_title}`；须匹配正则 `{TITLE_REGEX}`"
            "（如 `feat(0.0.5): ...` 或 `chore(governance): ...`）。"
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

    if pr_type == "feat":
        tier = "A"
        for heading in TIER_A_SECTIONS:
            if heading not in sections:
                errors.append(f"A 档（`feat(...)`）PR 缺少必填章节：`## {heading}`。")
            elif not any(line.strip() for line in sections[heading]):
                errors.append(f"A 档（`feat(...)`）PR 章节 `## {heading}` 正文不能为空。")

        if "逐票验收" in sections and not _has_exact_tier_a_table(sections["逐票验收"]):
            errors.append(
                "A 档 PR「## 逐票验收」缺少固定 6 列表头或分隔行，必须严格使用：\n"
                f"  {TIER_A_TABLE_HEADER_TEXT}"
            )

        if "整体验收与清理确认" in sections:
            errors.extend(_validate_closes_lines(sections["整体验收与清理确认"]))
    else:
        tier = "B"
        for heading in TIER_B_SECTIONS:
            if heading not in sections:
                errors.append(f"B 档（`{pr_type}(...)`）PR 缺少必填章节：`## {heading}`。")
            elif not any(line.strip() for line in sections[heading]):
                errors.append(f"B 档（`{pr_type}(...)`）PR 章节 `## {heading}` 正文不能为空。")

    return tier, errors


def _load_from_event(event_path: Path, event_name: str) -> tuple[bool, str, str]:
    if event_name and event_name != "pull_request":
        return False, "", ""
    payload = json.loads(event_path.read_text(encoding="utf-8"))
    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        return False, "", ""
    return True, str(pr.get("title") or ""), str(pr.get("body") or "")


def _append_summary(text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 GitHub PR 标题与正文格式（A/B 两档硬门禁）")
    parser.add_argument("--event-path", type=Path, help="GitHub Actions GITHUB_EVENT_PATH JSON 文件")
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""), help="GitHub 事件名")
    parser.add_argument("--title", help="直接传入 PR 标题")
    parser.add_argument("--body", help="直接传入 PR 正文")
    parser.add_argument("--body-file", type=Path, help="从文件读取 PR 正文")
    parser.add_argument("--write-summary", action="store_true", help="将通过结果写入 GITHUB_STEP_SUMMARY")
    args = parser.parse_args(argv)

    if args.title is not None:
        title = args.title
        if args.body_file is not None:
            body = args.body_file.read_text(encoding="utf-8")
        else:
            body = args.body if args.body is not None else os.environ.get("PR_BODY", "")
    elif args.event_path is not None:
        is_pr, title, body = _load_from_event(args.event_path, args.event_name)
        if not is_pr:
            print(f"非 pull_request 事件（{args.event_name or 'unknown'}），平滑跳过 PR 格式校验。")
            return 0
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

    tier, errors = validate_pr(title, body)
    if errors:
        print("PR 标题或正文格式校验失败：", file=sys.stderr)
        for item in errors:
            print(f"  - {item}", file=sys.stderr)
        print(
            "\n请参考 .github/pull_request_template.md 与 docs/agents/issue-tracker.md 修正后重试。",
            file=sys.stderr,
        )
        return 1

    message = f"PR 格式校验通过（{tier} 档模板）：{title.strip()}"
    print(message)
    if args.write_summary:
        _append_summary(f"- {message}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
