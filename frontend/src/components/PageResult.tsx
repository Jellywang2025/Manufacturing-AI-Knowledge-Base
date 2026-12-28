import { Component, type ReactNode } from 'react';
import { Button, Result } from 'antd';
import { Link } from 'react-router-dom';

const descriptions = {
  403: '当前账号无权访问此页面',
  404: '页面不存在',
  500: '服务暂时无法使用',
} as const;

export function PageResult({ status, home, retry, description }: {
  status: keyof typeof descriptions; home: string; retry?: () => void; description?: string;
}) {
  return <Result status={String(status) as '403' | '404' | '500'} title={status} subTitle={description ?? descriptions[status]}
    extra={retry ? <Button type="primary" onClick={retry}>重新加载</Button> : home !== '/' && <Link to={home}>返回首页</Link>} />;
}

export class PageBoundary extends Component<{ children: ReactNode; home: string; retry: () => void }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? <PageResult status={500} home={this.props.home} retry={this.props.retry} /> : this.props.children;
  }
}
