# 工单分诊标签

| 标签 | 触发条件 |
| --- | --- |
| `needs-triage` | 等待维护者判断范围和处理方式 |
| `needs-info` | 缺少规格、场景或可复现步骤 |
| `ready-for-agent` | 规格及必要前置已明确，可交给执行者（切片 Issue 默认必带） |
| `ready-for-human` | 需要老板或维护者作决定或完成保留给人的操作 |
| `accepted-pending-merge` | 工单已独立验收且整份 Spec 尚待合入 |
| `wontfix` | 已决定暂不处理，Issue 中记录原因 |

## 使用约定

- **切片 Issue 必填分诊标签**：所有按 [GitHub 工单与 PR 规范](issue-tracker.md) 创建的切片 Issue（标题 `[<版本号>][S<序号>/AC-<序号>] <中文简述>`，正文按 `.github/ISSUE_TEMPLATE/slice.md` 经 `--body-file` 生成）必须携带至少一个分诊标签，常规可开工切片默认打 `ready-for-agent`。
- **仓库已有辅助标签核对**：为 Issue 或 PR 附加辅助分类标签（如 `documentation`、`bug`、`enhancement`）前，必须先执行 `gh label list` 确认目标标签在仓库中真实存在，严禁传入不存在的标签名导致创建失败。
- **状态同步**：标签沿用 [Matt Pocock 技能的默认分诊角色](../../.agents/skills/setup-matt-pocock-skills/triage-labels.md)。统筹父会话按项目授权同步 GitHub 工单状态，并在切片验收通过后标记 `accepted-pending-merge` 直至单一集成 PR 合入关闭。
