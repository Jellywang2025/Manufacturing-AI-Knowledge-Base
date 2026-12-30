export const root = '/transfer-pack';
export const sections = {
  industry: '行业包与连接器字段', ontology: '本体对象', metrics: '指标口径', rules: '业务规则',
  guides: '场景指导书', milestones: '实施里程碑', roles: '岗位模板',
};
export type Section = keyof typeof sections;
export const statuses = { exported: '已导出', preview: '待应用', applied: '已应用', unchanged: '配置一致' };
export type Status = keyof typeof statuses;
export type Receipt = { id: number; version: number; status: Status };
export type Change = { section: Section; code: string; action: 'add' | 'conflict'; needs_local_review?: boolean };
export type Preview = Omit<Receipt, 'status'> & { status: Status | 'expired'; changes: Change[]; conflicts: Change[] };
export type History = Receipt & {
  kind: 'export' | 'preview'; sections: Section[]; actor_id: number; created_at: string; updated_at: string;
};
export type Detail = History & Preview & { diff: (Change & { before: unknown; after: unknown })[] };
