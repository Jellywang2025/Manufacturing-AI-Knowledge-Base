import { useQuery } from '@tanstack/react-query';
import { Alert, Button, Input, Modal, Spin, type InputRef } from 'antd';
import { Search } from 'lucide-react';
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from 'react';
import { useNavigate } from 'react-router-dom';
import { ApiError, scopedSignal } from '../../lib/api';
import { useWorkbenchNavigation } from '../../lib/workbench-navigation';
import type { PageContext } from '../../routes/page';
import { canSearchBusiness, searchResults, type SearchReply, type SearchResult } from './results';
import './quick-search.css';

const title = '工作台快搜';
type SearchSession = { id: number; controller: AbortController };
type FocusReturn = {
  element: HTMLElement;
  dialog: HTMLElement | null;
  motionDone: boolean;
  waitingForDecision: boolean;
};

export function QuickSearch({ context, shortcutDisabled }: { context: PageContext; shortcutDisabled?: boolean }) {
  const [session, setSession] = useState<SearchSession | null>(null);
  const activeSession = useRef<SearchSession | null>(null);
  const input = useRef<InputRef>(null);
  const returnFocus = useRef<FocusReturn | null>(null);
  const mounted = useRef(false);
  const intent = useRef(0);
  const navigate = useNavigate();
  const { run, isConfirmingLeave } = useWorkbenchNavigation();
  const { signal } = context;

  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      returnFocus.current = null;
      activeSession.current?.controller.abort();
      activeSession.current = null;
    };
  }, []);

  useLayoutEffect(() => {
    if (shortcutDisabled) returnFocus.current = null;
  }, [shortcutDisabled]);

  const restoreFocus = useCallback((focus: FocusReturn) => {
    if (!focus.motionDone || focus.waitingForDecision) return;
    // 退场回调里弹窗仍可能留在 DOM，等它卸载后再检查焦点归属。
    window.requestAnimationFrame(() => {
      if (returnFocus.current !== focus) return;
      returnFocus.current = null;
      const active = document.activeElement;
      if (mounted.current && !signal.aborted && !isConfirmingLeave() && focus.element.isConnected
        && (active === document.body || focus.dialog?.contains(active))) focus.element.focus();
    });
  }, [isConfirmingLeave, signal]);

  const clearSearch = useCallback(() => {
    if (returnFocus.current) {
      returnFocus.current.dialog = input.current?.nativeElement?.closest<HTMLElement>('[role="dialog"]') ?? null;
    }
    activeSession.current?.controller.abort();
    activeSession.current = null;
    setSession(null);
  }, []);

  const close = useCallback(() => {
    if (!activeSession.current) return;
    intent.current += 1;
    clearSearch();
  }, [clearSearch]);

  const openSearch = useCallback(() => {
    if (signal.aborted || shortcutDisabled || isConfirmingLeave()) return;
    if (activeSession.current) { input.current?.focus(); return; }
    const next = { id: ++intent.current, controller: new AbortController() };
    activeSession.current = next;
    const previous = returnFocus.current;
    const active = document.activeElement;
    const origin = active instanceof HTMLElement && active !== document.body && !previous?.dialog?.contains(active)
      ? active : previous?.element;
    returnFocus.current = origin ? { element: origin, dialog: null, motionDone: false, waitingForDecision: false } : null;
    setSession(next);
  }, [isConfirmingLeave, shortcutDisabled, signal]);

  useEffect(() => {
    function shortcut(event: globalThis.KeyboardEvent) {
      if (shortcutDisabled || signal.aborted || event.isComposing || event.repeat || event.altKey || event.shiftKey
        || event.defaultPrevented || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k') return;
      event.preventDefault();
      openSearch();
    }
    function abort() {
      returnFocus.current = null;
      close();
    }
    window.addEventListener('keydown', shortcut);
    signal.addEventListener('abort', abort);
    return () => {
      window.removeEventListener('keydown', shortcut);
      signal.removeEventListener('abort', abort);
    };
  }, [close, openSearch, shortcutDisabled, signal]);

  function select(result: SearchResult) {
    if (!session || activeSession.current !== session || signal.aborted) return;
    const selection = ++intent.current;
    const focus = returnFocus.current;
    if (focus) focus.waitingForDecision = true;
    clearSearch();
    function resumeFocus() {
      if (!focus || returnFocus.current !== focus) return;
      focus.waitingForDecision = false;
      restoreFocus(focus);
    }
    run((discarded) => {
      if (discarded) {
        if (returnFocus.current === focus) returnFocus.current = null;
      } else resumeFocus();
      if (mounted.current && !signal.aborted && intent.current === selection) void navigate(result.to);
    }, resumeFocus);
  }

  return <>
    <Button aria-label={title} aria-keyshortcuts="Control+K Meta+K" title={title} onClick={openSearch}
      icon={<Search size={16} />} className="quick-search-trigger">
      <span className="quick-search-label">快搜</span>
      <kbd>{/Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K'}</kbd>
    </Button>
    <Modal title={title} open={Boolean(session) && !signal.aborted} footer={null} onCancel={close} destroyOnHidden
      width={560} focusTriggerAfterClose={false} afterOpenChange={(visible) => {
        if (visible && activeSession.current) input.current?.focus();
        const focus = returnFocus.current;
        if (!visible && !activeSession.current && focus) {
          focus.motionDone = true;
          restoreFocus(focus);
        }
      }}>
      {session && !signal.aborted && <SearchPanel key={session.id} context={context} input={input}
        sessionSignal={session.controller.signal} onSelect={select} onClose={close} />}
    </Modal>
  </>;
}

function SearchPanel({ context, input, sessionSignal, onSelect, onClose }: {
  context: PageContext; input: RefObject<InputRef | null>; sessionSignal: AbortSignal;
  onSelect: (result: SearchResult) => void; onClose: () => void;
}) {
  const listId = useId();
  const [text, setText] = useState({ value: '', revision: 0 });
  const [ready, setReady] = useState(-1);
  const [selection, setSelection] = useState<string>();
  const keyword = text.value.trim();
  const { workspace, signal, wrongWorkspace } = context;
  const useBusiness = Boolean(keyword && workspace && !wrongWorkspace && !signal.aborted && canSearchBusiness(context));
  useEffect(() => {
    if (!useBusiness) return;
    const timer = window.setTimeout(() => setReady(text.revision), 180);
    return () => window.clearTimeout(timer);
  }, [text.revision, useBusiness]);

  const request = useQuery({
    queryKey: ['quick-search', listId, text.revision],
    enabled: useBusiness && ready === text.revision,
    queryFn: ({ signal: requestSignal }) => context.api<SearchReply>(
      `/workspaces/${workspace!.id}/quick-search?${new URLSearchParams({ q: keyword })}`,
      { signal: scopedSignal(sessionSignal, requestSignal) },
    ),
    gcTime: 0, retry: false, refetchOnWindowFocus: 'always',
  });
  const pending = useBusiness && (ready !== text.revision || request.isPending || request.isFetching);
  const results = searchResults(context, keyword, useBusiness && !pending && !request.isError ? request.data : undefined);
  const active = Math.max(0, results.findIndex((item) => item.key === selection));
  const activeId = results.length ? `${listId}-${active}` : undefined;
  useEffect(() => {
    if (activeId) document.getElementById(activeId)?.scrollIntoView?.({ block: 'nearest' });
  }, [activeId]);

  function keyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing) {
      if (event.key === 'Escape') event.stopPropagation();
      return;
    }
    if (event.key === 'Escape') {
      event.stopPropagation();
      onClose();
    } else if (results.length && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
      event.preventDefault();
      const step = event.key === 'ArrowDown' ? 1 : -1;
      setSelection(results[(active + step + results.length) % results.length].key);
    } else if (event.key === 'Enter' && results[active] && !event.repeat) {
      event.preventDefault();
      onSelect(results[active]);
    }
  }

  return <div className="quick-search-panel">
    <Input ref={input} autoFocus autoComplete="off" role="combobox" aria-label="搜索订单、合同、资料或页面"
      aria-autocomplete="list" aria-expanded={results.length > 0} aria-controls={listId} aria-activedescendant={activeId}
      placeholder="订单号、合同号、资料标题或页面名称" value={text.value} onKeyDown={keyDown}
      onChange={(event) => { setText({ value: event.target.value, revision: text.revision + 1 }); setSelection(undefined); }} />
    {wrongWorkspace ? <Alert type="warning" message="无法访问链接指定的工作空间" /> : null}
    {pending && <div className="quick-search-status" role="status"><Spin size="small" /> 正在搜索</div>}
    {useBusiness && request.isError && <Alert type="error" showIcon message={
      request.error instanceof ApiError && request.error.status === 403 ? '当前账号无权查询此工作空间' : '搜索失败，请重试'
    } />}
    <div id={listId} role="listbox" aria-label="搜索结果" hidden={!results.length} className="quick-search-options">
      {results.map((result, index) => <button key={result.key} type="button" role="option" tabIndex={-1}
        id={`${listId}-${index}`} aria-selected={index === active} className="quick-search-option"
        onMouseDown={(event) => event.preventDefault()} onClick={() => onSelect(result)}>
        <span>{result.label}</span><span>{result.group}</span>
      </button>)}
    </div>
    {keyword && !wrongWorkspace && !pending && !(useBusiness && request.isError) && !results.length
      && <div className="quick-search-status" role="status">没有找到匹配结果</div>}
  </div>;
}
