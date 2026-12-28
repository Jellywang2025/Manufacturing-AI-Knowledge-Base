import { DrawerForm } from '@ant-design/pro-components';
import { App, Drawer, Modal } from 'antd';
import { useCallback, useEffect, useId, useRef, type ReactNode } from 'react';

const widths = { form: 520, detail: 720, compare: 960 } as const;
type Width = keyof typeof widths;
type Props = { title: ReactNode; children: ReactNode; onDismiss?: () => void; className?: string };

function maxWidth(size: Width) {
  return `min(${widths[size]}px, 100vw)`;
}

export function WorkbenchDrawer({ title, children, onDismiss, className, size = 'detail', inline = false, hideClose = false,
  autoFocus = true, afterOpenChange }: Props & {
  size?: Width; inline?: boolean; hideClose?: boolean; autoFocus?: boolean; afterOpenChange?: (open: boolean) => void;
}) {
  const titleId = useId();
  return <Drawer open autoFocus={autoFocus} title={<span id={titleId}>{title}</span>} aria-labelledby={titleId}
    placement="right" width={maxWidth(size)} onClose={onDismiss} afterOpenChange={afterOpenChange}
    closable={!hideClose && Boolean(onDismiss)} keyboard={Boolean(onDismiss)} mask={!inline}
    maskClosable={!inline && Boolean(onDismiss)} push={false} className={className}>
    {children}
  </Drawer>;
}

export function useDiscardChanges() {
  const { modal } = App.useApp();
  const confirming = useRef<{ destroy: () => void; stay?: () => void } | null>(null);
  useEffect(() => () => {
    const previous = confirming.current;
    confirming.current = null;
    previous?.destroy();
    previous?.stay?.();
  }, []);

  return (dirty: boolean, onDismiss: () => void, onStay?: () => void) => {
    if (confirming.current) {
      onStay?.();
      return;
    }
    if (!dirty) {
      onDismiss();
      return;
    }
    const { destroy } = modal.confirm({
      title: '舍弃未保存的修改？', okText: '舍弃', cancelText: '继续编辑',
      onOk: () => {
        if (confirming.current?.destroy !== destroy) return;
        confirming.current.stay = undefined;
        onDismiss();
      },
      onCancel: () => {
        if (confirming.current?.destroy !== destroy) return;
        confirming.current.stay = undefined;
        onStay?.();
      },
      afterClose: () => {
        if (confirming.current?.destroy === destroy) confirming.current = null;
      },
    });
    confirming.current = { destroy, stay: onStay };
  };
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

  return <DrawerForm open title={<span id={titleId}>{title}</span>} width={maxWidth(size)} component={false} submitter={false}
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
