import { Alert, Button, Card, DatePicker, Form, Input, InputNumber, Result, Select, Space, Spin, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import type { LoginResult } from '../auth/Login';
import { ApiError, errorMessage, type Api } from '../../lib/api';

export const platforms = { feishu: '飞书', dingtalk: '钉钉', wecom: '企业微信' };
export type Platform = keyof typeof platforms;
export const platformNames = Object.keys(platforms) as Platform[];

export function platformName(value: string): value is Platform {
  return Object.hasOwn(platforms, value);
}

const loginHosts: Record<Platform, string[]> = {
  feishu: ['accounts.feishu.cn', 'open.feishu.cn'], dingtalk: ['login.dingtalk.com'], wecom: ['open.weixin.qq.com'],
};

async function authorize(api: Api, path: string, platform?: Platform) {
  const { authorization_url } = await api<{ authorization_url: string }>(path);
  const address = new URL(authorization_url);
  const hosts = platform ? loginHosts[platform] : Object.values(loginHosts).flat();
  if (address.protocol !== 'https:' || !hosts.includes(address.host) || address.username || address.password) {
    throw new ApiError(400, '办公平台授权地址不可用');
  }
  window.location.assign(address.href);
}

export function ImLogin({ api, search }: { api: Api; search: string }) {
  const initial = new URLSearchParams(search);
  const workspace = Number(initial.get('workspace'));
  const initialPlatform = initial.get('provider') ?? '';
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string>();
  return <details open={workspace > 0 || undefined}>
    <summary>使用办公平台登录</summary>
    <Form layout="vertical" scrollToFirstError initialValues={{ workspace: workspace > 0 ? workspace : undefined,
      platform: platformName(initialPlatform) ? initialPlatform : undefined }}
    onFinish={async (data: { workspace: number; platform: Platform }) => {
      setPending(true);
      setError(undefined);
      try {
        await authorize(api, `/im/oauth/${data.platform}/start?workspace_id=${data.workspace}`, data.platform);
      } catch (failure) {
        setError(errorMessage(failure));
        setPending(false);
      }
    }}>
      <Form.Item name="workspace" label="企业空间编号" rules={[{ required: true }]}>
        <InputNumber min={1} max={2147483647} precision={0} style={{ width: '100%' }} />
      </Form.Item>
      <Form.Item name="platform" label="办公平台" rules={[{ required: true }]}>
        <Select options={platformNames.map((value) => ({ value, label: platforms[value] }))} />
      </Form.Item>
      {error && <Alert showIcon type="error" message={error} />}
      <Button block htmlType="submit" loading={pending}>继续授权</Button>
    </Form>
  </details>;
}

type OAuthReturn = (LoginResult & { detail_path?: string }) | { form_path: string };

export function ImOAuthCallback({ api, platform, search, onLogin }: {
  api: Api; platform: Platform; search: string; onLogin: (value: LoginResult) => void;
}) {
  const navigate = useNavigate();
  const [error, setError] = useState<string>();
  const [params] = useState(() => new URLSearchParams(search));
  const request = useRef<Promise<OAuthReturn> | null>(null);
  useEffect(() => {
    const state = params.get('state');
    const code = params.get('code') ?? params.get('authCode');
    window.history.replaceState(window.history.state, '', window.location.pathname);
    if (!state || !code) {
      setError('办公平台授权未完成，请从原入口重试');
      return;
    }
    request.current ??= api<OAuthReturn>(`/im/oauth/${platform}/callback`, { method: 'POST', body: { state, code } });
    let active = true;
    void request.current.then((result) => {
      if (!active) return;
      if ('form_path' in result) {
        if (!/^\/im\/forms\/[a-f0-9]{32}$/.test(result.form_path)) throw new ApiError(400, '原卡地址无效');
        void navigate(result.form_path, { replace: true });
        return;
      }
      onLogin(result);
      const detail = result.detail_path;
      void navigate(detail && /^\/(knowledge\/contracts|analysis\/commitments)\?/.test(detail) ? detail : '/', { replace: true });
    }).catch((failure: unknown) => { if (active) setError(errorMessage(failure)); });
    return () => { active = false; };
  }, [api, navigate, onLogin, params, platform]);
  return <main className="login-page">{error
    ? <Result status="warning" title="办公平台授权失败" subTitle={error} extra={<Link to="/">返回登录</Link>} />
    : <Spin aria-label="正在验证办公平台授权" />}</main>;
}

type FormAction = 'reject' | 'exception';
type Receipt = { message: string; refresh_status: string };
type CardForm = {
  reference: string;
  provider: Platform;
  actions: FormAction[];
  receipt?: Receipt | null;
  needs_form_code?: boolean;
  can_request_form_code?: boolean;
  detail_path?: string;
};

type CardPageProps = { api: Api; handle: string; detail?: boolean };

export function ImCardPage({ api, handle, detail = false }: CardPageProps) {
  return <ImCardContent key={`${detail ? 'detail' : 'form'}:${handle}`} api={api} handle={handle} detail={detail} />;
}

function ImCardContent({ api, handle, detail }: Required<CardPageProps>) {
  const path = detail ? `/im/cards/${handle}/detail/start` : `/im/forms/${handle}`;
  const [data, setData] = useState<CardForm>();
  const [error, setError] = useState<string>();
  const [pending, setPending] = useState(detail);
  const [needsAuth, setNeedsAuth] = useState(detail);
  const [receipt, setReceipt] = useState<Receipt>();
  const [refresh, setRefresh] = useState(0);
  const [form] = Form.useForm<{ action: FormAction; reason: string; expires_on?: { format: (pattern: string) => string } }>();
  const action = Form.useWatch('action', form);
  const request = useRef<Promise<unknown> | null>(null);

  function begin() {
    return authorize(api, detail ? path : `${path}/start`, data?.provider);
  }
  useEffect(() => {
    let alive = true;
    if (detail) {
      request.current ??= authorize(api, path);
      void request.current.catch((failure: unknown) => {
        if (alive) { setError(errorMessage(failure)); setPending(false); }
      });
    } else {
      const controller = new AbortController();
      void api<CardForm>(path, { signal: controller.signal }).then((view) => {
        if (alive) {
          setData(view);
          setNeedsAuth(false);
          if (view.receipt) setReceipt(view.receipt);
        }
      }).catch((failure: unknown) => {
        if (!alive) return;
        if (failure instanceof ApiError && failure.status === 401) setNeedsAuth(true);
        else setError(errorMessage(failure));
      });
      return () => { alive = false; controller.abort(); };
    }
    return () => { alive = false; };
  }, [api, detail, path, refresh]);

  return <main className="login-page"><Card className="login-card" title={detail ? '查看原单与证据' : '提案处置'}>
    {data && <Typography.Text strong>{data.reference}</Typography.Text>}
    {error && <Alert showIcon type="error" message={error} />}
    {needsAuth && <Button type="primary" loading={pending} block onClick={() => {
      setPending(true);
      setError(undefined);
      void begin().catch((failure: unknown) => { setError(errorMessage(failure)); setPending(false); });
    }}>用办公平台授权</Button>}
    {!needsAuth && !data && !error && <Spin aria-label="正在读取提案" />}
    {receipt && <Alert showIcon type={receipt.refresh_status === 'refreshed' ? 'success' : 'warning'}
      message={receipt.message} description={receipt.refresh_status === 'refreshed'
        ? '原卡已更新，可以返回聊天。' : '处置已提交，原卡刷新待确认。'} />}
    {data?.needs_form_code && data.can_request_form_code && !receipt && <Alert showIcon type="info" message="先在企微原卡点击「开启表单」"
      description="原卡更新后请重新打开表单。原卡未变化时可在此重新检查。"
      action={<Button size="small" onClick={() => { setError(undefined); setRefresh((value) => value + 1); }}>重新检查</Button>} />}
    {data?.needs_form_code && !data.can_request_form_code && !receipt && <Alert showIcon type="warning" message="原卡刷新凭证不可用"
      action={data.detail_path && <Link to={data.detail_path}>查看原单与证据</Link>} />}
    {data && !needsAuth && !data.needs_form_code && !receipt && <Form form={form} layout="vertical" scrollToFirstError
      initialValues={{ action: data.actions[0] }} onFinish={async (values) => {
        setPending(true);
        setError(undefined);
        try {
          setReceipt(await api<Receipt>(path, { method: 'POST', body: {
            action: values.action, reason: values.reason?.trim() || undefined,
            expires_on: values.action === 'exception' ? values.expires_on?.format('YYYY-MM-DD') : undefined,
          } }));
        } catch (failure) {
          if (failure instanceof ApiError && failure.status === 401) setNeedsAuth(true);
          setError(errorMessage(failure));
        }
        finally { setPending(false); }
      }}>
      <Form.Item label="处置动作" name="action" rules={[{ required: true }]}>
        <Select options={data.actions.map((value) => ({ value, label: value === 'reject' ? '驳回重算' : '本单特批' }))} />
      </Form.Item>
      <Form.Item label="理由" name="reason" rules={[{ required: action === 'reject', whitespace: true }]}>
        <Input.TextArea autoSize={{ minRows: 3, maxRows: 6 }} maxLength={500} />
      </Form.Item>
      {action === 'exception' && <Form.Item label="到期日" name="expires_on" rules={[{ required: true }]} preserve={false}>
        <DatePicker style={{ width: '100%' }} />
      </Form.Item>}
      <Space><Button type="primary" htmlType="submit" loading={pending}>提交处置</Button></Space>
    </Form>}
  </Card></main>;
}
