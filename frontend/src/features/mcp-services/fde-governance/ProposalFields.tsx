const labels: Record<string, string> = {
  acl: '阅读授权', allow_download: '允许下载原件', scope_type: '阅读范围',
  user_grants: '个人授权', department_grants: '部门授权', user_id: '人员编号',
  dept_id: '部门编号', include_children: '包含下级部门', access: '访问权限',
  document_id: '文档编号', attachment_id: '过程附件编号', space_id: '目标知识空间编号',
  filename: '文件名称', space_name: '目标知识空间',
  version: '文档版本', status: '文档有效状态', mapping: '映射配置', enabled_paths: '业务路径',
  bindings: '字段绑定', joins: '关联关系', path_values: '业务路径识别值', object: '业务对象',
  kind: '绑定方式', source: '落仓来源', table_name: '原始表', sheet_name: '工作表',
  fields: '对象字段与原始列', declared_path: '声明的业务路径', batch_id: '落仓批次',
  from_table: '起始表', from_column: '起始字段', to_table: '目标表', to_column: '目标字段',
  path: '业务路径', card: '裁决卡内容', name: '裁决卡名称', metric_code: '指标',
  owner_user_id: '数据所有者编号', mapping_version_id: '映射版本', positions: '部门主张',
  department_id: '部门编号', method: '计算方法', record_id: '合同记录',
  due_date: '到期日', trigger_date: '触发日期', payment_node: '付款节点',
  confirmed_amount: '确认金额', explanation: '情况说明', attachment_ids: '保留的附件',
  base_version: '现有结算依据版本', base_mapping_version_id: '当前映射版本',
  published: '对外发布企业服务',
};

const valuesByField: Record<string, Record<string, string>> = {
  scope_type: { UNSET: '未开放', COMPANY: '全公司', DEPT: '按部门', USER: '指定个人', COMBINED: '组合授权' },
  access: { READ: '可阅读', DISCOVER: '仅可发现', DENY: '禁止访问' },
  status: { ACTIVE: '有效', DRAFT: '草稿', DEPRECATED: '已废止', UNKNOWN: '未知' },
  method: { shipped_quantity: '按发货', signed_quantity: '按签收' },
  metric_code: { delivered_quantity: '交付数量' },
  kind: { main: '主表', detail: '明细表', bridge: '分配桥表' },
};

const paths: Record<string, string> = {
  direct: '直接合同', framework: '框架合同', make_to_order: '按单生产', merged: '合并生产',
};
for (const field of ['path', 'declared_path', 'enabled_paths']) valuesByField[field] = paths;

function Value({ field, value }: { field: string; value: unknown }) {
  if (value == null) return <span className="muted">{field === 'allow_download' ? '保留当前设置' : '未设置'}</span>;
  if (Array.isArray(value)) return value.length ? <ul className="governance-values">
    {value.map((item, index) => <li key={index}><Value field={field} value={item} /></li>)}
  </ul> : <span className="muted">无</span>;
  if (typeof value === 'object') return <ProposalFields values={value as Record<string, unknown>} nested />;
  if (typeof value === 'boolean') return <>{value ? '是' : '否'}</>;
  const translated = Object.hasOwn(valuesByField, field) ? valuesByField[field] : undefined;
  const text = String(value);
  return <>{translated && Object.hasOwn(translated, text) ? translated[text] : text}</>;
}

export function ProposalFields({ values, nested = false }: { values: Record<string, unknown>; nested?: boolean }) {
  return <dl className={nested ? 'governance-fields governance-fields-nested' : 'governance-fields'}>
    {Object.entries(values).map(([field, value]) =>
      <div key={field}><dt>{Object.hasOwn(labels, field) ? labels[field] : field}</dt>
        <dd><Value field={field} value={value} /></dd></div>)}
  </dl>;
}
