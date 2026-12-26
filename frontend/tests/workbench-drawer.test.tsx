import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, test, vi } from 'vitest';
import { FormDrawer } from '../src/components/WorkbenchDrawer';
import { WorkbenchTheme } from '../src/theme/WorkbenchTheme';

test('无效事件只读取控件状态，并只滚动到表单的首个无效控件', async () => {
  const submitted = vi.fn();
  const user = userEvent.setup();
  render(<WorkbenchTheme>
    <FormDrawer title="原生表单校验">
      <form onSubmit={(event) => { event.preventDefault(); submitted(); }}>
        <input aria-label="停用字段" name="disabled" disabled required />
        <input aria-label="首个字段" name="first" required defaultValue="已填写" />
        <input aria-label="末尾字段" name="second" required defaultValue="已填写" />
        <button type="submit">保存表单</button>
      </form>
    </FormDrawer>
  </WorkbenchTheme>);

  const first = screen.getByLabelText<HTMLInputElement>('首个字段');
  const second = screen.getByLabelText<HTMLInputElement>('末尾字段');
  const form = first.form!;
  const firstScroll = vi.fn();
  const secondScroll = vi.fn();
  Object.defineProperty(first, 'scrollIntoView', { value: firstScroll });
  Object.defineProperty(second, 'scrollIntoView', { value: secondScroll });
  const formSelector = vi.spyOn(form, 'querySelector');
  const checkValidity = vi.spyOn(first, 'checkValidity');

  // 先用有效控件检查事件回调本身，保留原生无效提交作为独立断言。
  fireEvent.invalid(first);
  expect(formSelector).not.toHaveBeenCalledWith(':invalid');
  expect(checkValidity).not.toHaveBeenCalled();
  expect(firstScroll).not.toHaveBeenCalled();

  const validityEvents: string[] = [];
  const nativeDefaults: boolean[] = [];
  form.addEventListener('invalid', (event) => {
    if (event.target instanceof HTMLInputElement) validityEvents.push(event.target.name);
    nativeDefaults.push(event.defaultPrevented);
  }, true);
  await user.clear(first);
  await user.clear(second);
  await user.click(screen.getByRole('button', { name: '保存表单' }));
  expect(validityEvents).toEqual(['first', 'second']);
  expect(nativeDefaults).toEqual([false, false]);
  expect(firstScroll).toHaveBeenCalledExactlyOnceWith({ block: 'nearest' });
  expect(secondScroll).not.toHaveBeenCalled();
  expect(submitted).not.toHaveBeenCalled();

  await user.type(first, '首项');
  await user.type(second, '末项');
  await user.click(screen.getByRole('button', { name: '保存表单' }));
  expect(submitted).toHaveBeenCalledTimes(1);
  expect(validityEvents).toEqual(['first', 'second']);
});
