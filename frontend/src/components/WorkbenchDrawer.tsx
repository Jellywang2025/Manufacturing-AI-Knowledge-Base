import { DrawerForm, type DrawerFormProps } from '@ant-design/pro-components';
import { App, Drawer, Modal } from 'antd';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { useWorkbenchNavigation } from '../lib/workbench-navigation';

const widths = { form: 520, detail: 720, compare: 960 } as const;
type Width = keyof typeof widths;
type Props = { title: ReactNode; children: ReactNode; onDismiss?: () => void; className?: string };

export function workbenchDrawerWidth(size: Width) {
  return `min(${widths[size]}px, 100vw)`;
}

export function WorkbenchDrawer({ title, children, onDismiss, className, size = 'detail', inline = false, hideClose = false,
  autoFocus = true, afterOpenChange }: Props & {
  size?: Width; inline?: boolean; hideClose?: boolean; autoFocus?: boolean; afterOpenChange?: (open: boolean) => void;
}) {
  const titleId = useId();
  const { isManagingLeaveFocus } = useWorkbenchNavigation();
  const openingFocus = useRef<Element | null>(null);
  useLayoutEffect(() => { openingFocus.current = document.activeElement; }, []);

  function afterMotion(open: boolean) {
    const active = document.activeElement;
    // 自行回焦的抽屉只在开场焦点仍有效时移动焦点。
    if (open && !autoFocus && (isManagingLeaveFocus() || (active !== openingFocus.current && active !== document.body))) return;
    afterOpenChange?.(open);
  }

  return <Drawer open autoFocus={autoFocus} title={<span id={titleId}>{title}</span>} aria-labelledby={titleId}
    placement="right" width={workbenchDrawerWidth(size)} onClose={onDismiss} afterOpenChange={afterOpenChange && afterMotion}
    closable={!hideClose && Boolean(onDismiss)} keyboard={Boolean(onDismiss)} mask={!inline}
    maskClosable={!inline && Boolean(onDismiss)} push={false} className={className}>
    {children}
  </Drawer>;
}

export function useDiscardChanges() {
  const { modal } = App.useApp();
  const { isManagingLeaveFocus } = useWorkbenchNavigation();
  const confirming = useRef<{ destroy: () => void; stay?: () => void; finishCancel?: () => void } | null>(null);
  useEffect(() => () => {
    const previous = confirming.current;
    confirming.current = null;
    previous?.destroy();
    previous?.stay?.();
    previous?.finishCancel?.();
  }, []);

  return (dirty: boolean, onDismiss: () => void, onStay?: (dialogClosed?: Promise<void>) => void) => {
    if (confirming.current) {
      onStay?.();
      return;
    }
    if (!dirty) {
      onDismiss();
      return;
    }
    const managedFocus = isManagingLeaveFocus();
    const { destroy } = modal.confirm({
      title: '舍弃未保存的修改？', okText: '舍弃', cancelText: '继续编辑', focusTriggerAfterClose: !managedFocus,
      onOk: () => {
        if (confirming.current?.destroy !== destroy) return;
        confirming.current.stay = undefined;
        onDismiss();
      },
      onCancel: () => {
        const current = confirming.current;
        if (current?.destroy !== destroy) return;
        current.stay = undefined;
        if (onStay && managedFocus) onStay(new Promise<void>((resolve) => { current.finishCancel = resolve; }));
        else onStay?.();
      },
      afterClose: () => {
        const current = confirming.current;
        if (current?.destroy !== destroy) return;
        confirming.current = null;
        current.finishCancel?.();
      },
    });
    confirming.current = { destroy, stay: onStay };
  };
}

type GuardedFormProps<Values> = Pick<DrawerFormProps<Values>, 'title' | 'children' | 'form' | 'initialValues' | 'submitter'> & {
  size?: Width;
  onClosed: () => void;
  onFinish: (values: Values) => Promise<boolean>;
};

export function GuardedDrawerForm<Values extends object = Record<string, unknown>>({
  size = 'form', onClosed, onFinish, title, ...props
}: GuardedFormProps<Values>) {
  const titleId = useId();
  const [open, setOpen] = useState(true);
  const changed = useRef(false);
  const saving = useRef(false);
  const discard = useDiscardChanges();

  async function submit(values: Values) {
    if (!open || saving.current) return false;
    saving.current = true;
    try {
      const saved = await onFinish(values);
      if (saved) setOpen(false);
      return saved;
    } finally {
      saving.current = false;
    }
  }

  return <DrawerForm<Values> {...props} title={<span id={titleId}>{title}</span>} open={open}
    width={workbenchDrawerWidth(size)} scrollToFirstError onFinish={submit}
    onValuesChange={() => { changed.current = true; }}
    drawerProps={{
      'aria-labelledby': titleId,
      onClose: () => { if (open && !saving.current) discard(changed.current, () => setOpen(false)); },
      // 保留抽屉到关闭动画结束，让框架把焦点交还给发起按钮。
      afterOpenChange: (visible) => { if (!visible) onClosed(); },
    }} />;
}

export function FormDrawer({ title, children, onDismiss, className, dirty, size = 'form' }: Props & {
  size?: Width; dirty?: boolean;
}) {
  const titleId = useId();
  const changed = useRef(false);
  const discard = useDiscardChanges();
  function close() {
    if (onDismiss) discard(dirty ?? changed.current, onDismiss);
  }

  return <DrawerForm open title={<span id={titleId}>{title}</span>} width={workbenchDrawerWidth(size)} component={false} submitter={false}
    scrollToFirstError drawerProps={{ placement: 'right', onClose: close, className, 'aria-labelledby': titleId,
      closable: Boolean(onDismiss), keyboard: Boolean(onDismiss), maskClosable: false }}>
    <div onInputCapture={() => { changed.current = true; }} onChangeCapture={() => { changed.current = true; }}
      onClickCapture={(event) => {
        if (event.target instanceof Element && event.target.closest('[data-drawer-dismiss]')) {
          event.preventDefault();
          event.stopPropagation();
          close();
        }
      }}
      onInvalidCapture={(event) => {
        if (!(event.target instanceof HTMLElement)) return;
        const form = event.target.closest('form');
        // 只读取校验状态，避免查找控件时再次触发 invalid。
        const firstInvalid = form && Array.from(form.elements).find((control) =>
          'willValidate' in control && control.willValidate === true
          && 'validity' in control && control.validity instanceof ValidityState && !control.validity.valid);
        if (event.target === firstInvalid) event.target.scrollIntoView?.({ block: 'nearest' });
      }}>
      {children}
    </div>
  </DrawerForm>;
}

export function ConfirmDialog({ title, children, onDismiss, className }: Props) {
  const titleId = useId();
  const labelDialog = useCallback((label: HTMLSpanElement | null) => {
    label?.closest('[role="dialog"]')?.setAttribute('aria-labelledby', titleId);
  }, [titleId]);
  return <Modal open transitionName="" maskTransitionName="" title={<span id={titleId} ref={labelDialog}>{title}</span>}
    footer={null} onCancel={onDismiss} className={className}
    closable={Boolean(onDismiss)} keyboard={Boolean(onDismiss)} maskClosable={false} width={440}>
    {children}
  </Modal>;
}
