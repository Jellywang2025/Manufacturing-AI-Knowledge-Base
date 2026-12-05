import { Factory } from 'lucide-react';
import { cloneElement, useEffect, useId, useRef, type ComponentProps, type ReactElement, type ReactNode } from 'react';

export function Brand() {
  return <div className="brand"><span className="brand-mark"><Factory size={17} aria-hidden="true" /></span><span>制造业 AI 知识中心</span></div>;
}

export function Button({ variant = 'default', className = '', type = 'button', ...props }:
ComponentProps<'button'> & { variant?: 'default' | 'primary' | 'danger' }) {
  return <button type={type} className={`button button-${variant} ${className}`} {...props} />;
}

export function Field({ label, hint, children }: {
  label: string; hint?: string; children: ReactElement<{ id?: string; 'aria-describedby'?: string }>;
}) {
  const id = useId();
  const controlId = children.props.id ?? id;
  const hintId = hint ? `${id}-hint` : undefined;
  const description = [children.props['aria-describedby'], hintId].filter(Boolean).join(' ') || undefined;
  return <div className="field">
    <label htmlFor={controlId}>{label}</label>
    {cloneElement(children, { id: controlId, 'aria-describedby': description })}
    {hint && <small id={hintId}>{hint}</small>}
  </div>;
}

export function Panel({ title, children }: { title: string; children: ReactNode }) {
  const headingId = useId();
  return <section className="panel" aria-labelledby={headingId}>
    <div className="panel-heading"><h2 id={headingId}>{title}</h2></div>
    <div className="panel-body">{children}</div>
  </section>;
}

export function Feedback({ error, message }: { error?: string; message?: string }) {
  if (error) return <p className="feedback feedback-error" role="alert">{error}</p>;
  if (message) return <p className="feedback feedback-ok" role="status">{message}</p>;
  return null;
}

export function ResourceState<T>({ state, children }: {
  state: { value?: T; error?: string }; children: (value: T) => ReactNode;
}) {
  if (state.error) return <Feedback error={state.error} />;
  if (state.value === undefined) return <p className="muted" role="status">正在加载…</p>;
  return children(state.value);
}

export function Modal({ title, children, onDismiss, className }: {
  title: string; children: ReactNode; onDismiss?: () => void; className?: string;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const headingId = useId();
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => { if (dialog?.open) dialog.close(); };
  }, []);
  return <dialog ref={ref} className={className} aria-labelledby={headingId} onCancel={(event) => { event.preventDefault(); onDismiss?.(); }}>
    <h2 id={headingId}>{title}</h2>{children}
  </dialog>;
}
