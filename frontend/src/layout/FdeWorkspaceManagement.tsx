import { useMutation } from '@tanstack/react-query';
import { Alert, Button, Drawer, Space } from 'antd';
import { Settings2 } from 'lucide-react';
import { useLayoutEffect, useRef } from 'react';
import type { Workspace } from '../features/system/types';
import { ApiError, errorMessage } from '../lib/api';
import type { PageContext } from '../routes/page';

const title = '工作空间管理';

function workspaceCode() {
  const bytes = crypto.getRandomValues(new Uint8Array(12));
  return `huaxing-${Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')}`;
}

export function FdeWorkspaceManagement({ context, open, onOpenChange }: {
  context: PageContext; open: boolean; onOpenChange: (visible: boolean) => void;
}) {
  const code = useRef<string | undefined>(undefined);
  const submitting = useRef(false);
  const mounted = useRef(false);
  const { api, signal } = context;
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const creation = useMutation({
    mutationFn: async (workspaceCode: string) => {
      const { workspace: { id, code, name } } = await api<{ workspace: Workspace }>('/workspaces/sandbox/otc', {
        method: 'POST', body: { code: workspaceCode }, signal,
      });
      return { id, code, name };
    },
    gcTime: 0, retry: false,
    onSuccess: (workspace) => {
      if (!mounted.current || signal.aborted) return;
      code.current = undefined;
      onOpenChange(false);
      context.onWorkspaceCreated(workspace);
    },
    onSettled: () => { submitting.current = false; },
  });
  const conflict = creation.error instanceof ApiError && creation.error.status === 409;

  function create() {
    if (submitting.current || signal.aborted || conflict || !context.profile.is_fde_admin) return;
    submitting.current = true;
    code.current ??= workspaceCode();
    creation.mutate(code.current);
  }

  function close() {
    if (submitting.current) return;
    if (conflict) code.current = undefined;
    creation.reset();
    onOpenChange(false);
  }

  return <>
    <Button icon={<Settings2 size={16} />} type="text" aria-label={title} title={title}
      onClick={() => onOpenChange(true)} />
    <Drawer title={title} open={open && !signal.aborted} onClose={close} width="min(520px, 100vw)"
      closable={!creation.isPending} maskClosable={!creation.isPending} keyboard={!creation.isPending} destroyOnHidden>
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <span>创建后自动切换到华兴精密机械有限公司。</span>
        <Button type="primary" onClick={create} loading={creation.isPending} disabled={conflict}>
          创建 OTC 实景演示工作空间
        </Button>
        {creation.isError && <Alert type="error" showIcon message={conflict
          ? '工作空间编码已存在。关闭管理后可用新编码创建。' : errorMessage(creation.error)} />}
      </Space>
    </Drawer>
  </>;
}
