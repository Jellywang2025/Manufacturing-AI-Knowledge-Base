# 工单分诊标签

| 标签 | 触发条件 |
| --- | --- |
| `needs-triage` | 等待维护者判断范围和处理方式 |
| `needs-info` | 缺少规格、场景或可复现步骤 |
| `ready-for-agent` | 规格及必要前置已明确，可交给执行者 |
| `ready-for-human` | 需要老板或维护者作决定或完成保留给人的操作 |
| `wontfix` | 已决定暂不处理，Issue 中记录原因 |

标签沿用 [Matt Pocock 技能的默认分诊角色](../../.agents/skills/setup-matt-pocock-skills/triage-labels.md)。Antigravity 父会话维护处理进度，并按项目授权同步 GitHub 工单状态。

工单已独立验收且整份 Spec 尚待合入时，记录 `accepted-pending-merge`。
