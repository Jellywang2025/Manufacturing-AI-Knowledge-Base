import { Alert, Button as AntButton, Card, Form, Spin } from 'antd';
import { cloneElement, useId, type ComponentProps, type ReactElement, type ReactNode } from 'react';

export function Button({ variant = 'default', className = '', type = 'button', ...props }:
Omit<ComponentProps<'button'>, 'color'> & { variant?: 'default' | 'primary' | 'danger' }) {
  return <AntButton autoInsertSpace={false} htmlType={type} type={variant === 'default' ? 'default' : 'primary'} danger={variant === 'danger'}
    className={`button button-${variant} ${className}`} {...props} />;
}

export function Field({ label, hint, children }: {
  label: string; hint?: string; children: ReactElement<{ id?: string; 'aria-describedby'?: string }>;
}) {
  const id = useId();
  const controlId = children.props.id ?? id;
  const hintId = hint ? `${id}-hint` : undefined;
  const description = [children.props['aria-describedby'], hintId].filter(Boolean).join(' ') || undefined;
  return <Form.Item className="field" label={label} htmlFor={controlId} colon={false}
    extra={hint && <small id={hintId}>{hint}</small>}>
    {cloneElement(children, { id: controlId, 'aria-describedby': description })}
  </Form.Item>;
}

export function Panel({ title, children }: { title: string; children: ReactNode }) {
  const id = useId();
  return <section aria-labelledby={id}>
    <Card className="panel" size="small" title={<h2 id={id}>{title}</h2>}
      classNames={{ header: 'panel-heading', body: 'panel-body' }}>{children}</Card>
  </section>;
}

export function Feedback({ error, message }: { error?: string; message?: string }) {
  if (error) return <Alert className="feedback" type="error" message={error} />;
  if (message) return <Alert className="feedback" type="success" message={message} role="status" />;
  return null;
}

export function ResourceState<T>({ state, children }: {
  state: { value?: T; error?: string }; children: (value: T) => ReactNode;
}) {
  if (state.error) return <Feedback error={state.error} />;
  if (state.value === undefined) return <span role="status"><Spin size="small" /> 正在加载…</span>;
  return children(state.value);
}
