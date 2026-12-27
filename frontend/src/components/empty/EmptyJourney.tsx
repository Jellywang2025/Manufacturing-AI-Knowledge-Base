import { Empty } from 'antd';
import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';

export type NextStep = { to: string; label: string };

export function NextStepLink({ action }: { action: NextStep }) {
  return <Link to={action.to}>{action.label}</Link>;
}

export function EmptyJourney({ description, action }: { description: ReactNode; action?: NextStep }) {
  return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={description}>
    {action && <NextStepLink action={action} />}
  </Empty>;
}
