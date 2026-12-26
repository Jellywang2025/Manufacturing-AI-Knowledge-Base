import type { Evidence, Snapshot } from './api';

export type AnalysisTarget = { kind: 'order' | 'contract'; number: string };

const orderCategories = new Set(['销售订单', '已确认延期', '临期未发齐', '发收有差异', '缺签收凭据']);

export function matchingFacts(result: Snapshot, target: AnalysisTarget) {
  return result.rows.flatMap((row, index) => {
    if (row.number !== target.number) return [];
    if (target.kind === 'order' && !row.category.split(' · ').every((category) => orderCategories.has(category))) return [];
    return [{ row, index }];
  });
}

export function relatedFactEvidence(result: Snapshot, target: AnalysisTarget, index: number, unique: boolean): Evidence[] {
  return result.evidence.filter((item) => {
    if (item.kind === 'raw') return item.fact_row_index === index;
    // 原文及人工补录只公开合同号，存在同号事实时不能按号码分配依据。
    return target.kind === 'contract' && unique && item.contract_no === target.number;
  });
}
