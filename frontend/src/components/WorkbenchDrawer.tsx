import { DrawerForm } from '@ant-design/pro-components';
import { App, Drawer, Modal } from 'antd';
import { useRef, type ReactNode } from 'react';

const widths = { form: 520, detail: 720, compare: 960 } as const;
type Width = keyof typeof widths;
type Props = { title: ReactNode; children: ReactNode; onDismiss?: () => void; className?: string };

function maxWidth(size: Width) {
  return `min(${widths[size]}px, 100vw)`;
}

export function WorkbenchDrawer({ title, children, onDismiss, className, size = 'detail', inline = false, hideClose = false, autoFocus = true }: Props & {
  size?: Width; inline?: boolean; hideClose?: boolean; autoFocus?: boolean;
}) {
  return <Drawer open autoFocus={autoFocus} title={title} placement="right" width={maxWidth(size)} onClose={onDismiss}
    closable={!hideClose && Boolean(onDismiss)} keyboard={Boolean(onDismiss)} mask={!inline}
    maskClosable={!inline && Boolean(onDismiss)} push={false} className={className}>
    {children}
  </Drawer>;
}

export function FormDrawer({ title, children, onDismiss, className, size = 'form' }: Props & { size?: Width }) {
  const { modal } = App.useApp();
  const dirty = useRef(false);
  const confirming = useRef(false);

  function close() {
    if (!onDismiss || confirming.current) return;
    if (!dirty.current) {
      onDismiss();
      return;
    }
    confirming.current = true;
    modal.confirm({
      title: '舍弃未保存的修改？', okText: '舍弃', cancelText: '继续编辑',
      onOk: onDismiss, afterClose: () => { confirming.current = false; },
    });
  }

  return <DrawerForm open title={title} width={maxWidth(size)} component={false} submitter={false}
    scrollToFirstError drawerProps={{ placement: 'right', onClose: close, className,
      closable: Boolean(onDismiss), keyboard: Boolean(onDismiss), maskClosable: false }}>
    <div onInputCapture={() => { dirty.current = true; }} onChangeCapture={() => { dirty.current = true; }}
      onClickCapture={(event) => {
        if (event.target instanceof Element && event.target.closest('[data-drawer-dismiss]')) {
          event.preventDefault();
          event.stopPropagation();
          close();
        }
      }}
      onInvalidCapture={(event) => {
        if (event.target instanceof HTMLElement && event.target === event.target.closest('form')?.querySelector(':invalid')) {
          event.target.scrollIntoView?.({ block: 'nearest' });
        }
      }}>
      {children}
    </div>
  </DrawerForm>;
}

export function ConfirmDialog({ title, children, onDismiss, className }: Props) {
  return <Modal open transitionName="" maskTransitionName="" title={title} footer={null} onCancel={onDismiss} className={className}
    closable={Boolean(onDismiss)} keyboard={Boolean(onDismiss)} maskClosable={false} width={440}>
    {children}
  </Modal>;
}
