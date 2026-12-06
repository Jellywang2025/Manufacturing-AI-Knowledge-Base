import type { Api } from '../../lib/api';

export const publishPermission = 'mcp:publish';
export const readinessPath = '/services/mcp/readiness';
export const auditPath = '/system/audit-logs?category=enterprise_mcp_calls&limit=200';
export const enterpriseSsePath = '/mcp/enterprise/sse';

export type Light = 'red' | 'yellow' | 'green';
export type Finding = { code: string; message: string };
export type GapWarning = Finding & { limitation: string };
export type Readiness = {
  status: Light;
  published: boolean;
  enabled?: boolean;
  blockers: Finding[];
  warnings: GapWarning[];
  tools: { name: string; label: string; status: Light }[];
  warning_revision?: string | null;
  gap_basis?: { id: number; title: string; affected_scope: string; degradation_strategy: string }[];
};

export type AuditEvent = {
  id: number;
  created_at: string;
  user_id: number | null;
  mcp_token_id: number | null;
  action: string;
};

export function setPublication(api: Api, published: boolean, warningRevision?: string) {
  return api<void>('/services/mcp/publication', {
    method: 'PUT',
    body: warningRevision === undefined ? { published } : {
      published,
      confirm_warnings: true,
      warning_revision: warningRevision,
    },
  });
}
