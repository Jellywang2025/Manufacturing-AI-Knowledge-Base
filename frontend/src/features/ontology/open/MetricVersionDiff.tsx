import { ChangeDiff } from '../../../components/diff/ChangeDiff';
import type { MetricVersion } from './metricTypes';

export type MetricVersionDifference = Pick<MetricVersion,
  'candidate' | 'definition' | 'expression' | 'previous_candidate' | 'old_definition' | 'previous_expression'>;

function format(code: string | null, label: string | null, expression: string | null) {
  return code === null ? '' : [code, label, expression].join('\n');
}

export function MetricVersionDiff({ version }: { version: MetricVersionDifference }) {
  return <ChangeDiff before={format(version.previous_candidate, version.old_definition, version.previous_expression)}
    after={format(version.candidate, version.definition, version.expression)} />;
}
