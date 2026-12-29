import { Alert, Tabs } from 'antd';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import type { PageContext } from '../../routes/page';
import { claimRead, claimWrite, deliveryRead, deliveryWrite } from './api';
import { DeliveryLedger } from './DeliveryLedger';
import { ReceiptLedger } from './ReceiptLedger';
import './otc.css';

export function CommitmentsPage({ context }: { context: PageContext }) {
  const [section, select] = useState('delivery');
  const delivery = context.allows(deliveryRead);
  const receipts = context.allows(claimRead);
  if (!context.workspace || context.wrongWorkspace) {
    return <Alert showIcon type="warning" message="请选择当前账号可访问的企业工作空间" />;
  }
  if (!delivery && !receipts) return <Alert showIcon type="warning" message="当前账号没有承诺或认领查看权限" />;
  const items = [
    delivery && {
      key: 'delivery', label: '对外交付承诺',
      children: <DeliveryLedger api={context.api} write={context.allows(deliveryWrite)} />,
    },
    receipts && {
      key: 'receipts', label: '第三方代付认领',
      children: <ReceiptLedger api={context.api} write={context.allows(claimWrite)} />,
    },
  ].filter((item) => item !== false);
  const active = items.some((item) => item.key === section) ? section : items[0]?.key;
  const authority = [
    context.workspace.id, context.profile.user_id, context.profile.data_scope,
    context.profile.dept_id, ...context.profile.role_ids, ...context.profile.permissions,
  ].join('|');
  return <div className="page-stack otc-page">
    <div className="page-heading">
      <h1>对外交付承诺与代付认领</h1>
      <Link to={`/history?workspace=${context.workspace.id}&history.category=business&history.kind=${active === 'delivery'
        ? 'otc_commitment_reschedule' : 'otc_bank_claim'}`}>查看业务历史</Link>
    </div>
    <Tabs key={authority} activeKey={active} items={items} onChange={select} destroyOnHidden />
  </div>;
}
