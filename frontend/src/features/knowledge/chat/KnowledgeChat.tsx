import { FileText } from 'lucide-react';
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { Button, Feedback, Field, Panel, ResourceState } from '../../../components/Controls';
import { ApiError, errorMessage, type Api } from '../../../lib/api';
import { useResource } from '../../../lib/use-resource';
import { InboxItems } from '../../harness/Inbox';
import { inboxPath } from '../../harness/api';
import { spacesPath, type LibraryTransfer, type Space } from '../library/api';
import { questionsPath, type Answer, type Citation, type QuestionSummary } from './api';
import { CitationDrawer, Correction } from './CitationDrawer';
import { GuidePrompts } from './GuidePrompts';
import { Exploration } from './Exploration';
import type { QuestionStream } from './question-stream';
import { streamPresentation } from './stream-presentation';
import './knowledge-chat.css';
import '../review/review.css';

type View = { kind: 'loading'; id?: number; partial?: string } | { kind: 'error'; message: string }
  | { kind: 'answer'; value: Answer; citation?: Citation } | { kind: 'inbox'; question: string; sequence: number };

const historyTime = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' });

const inboxQuestion = /待办|待.{0,2}拍板|高危|风险单|待审批|待激活/;

export function KnowledgeChat({
  api, transfer, stream, hasWorkspace, canRead, canUseInbox = false, canUseGuides = false,
  canExplore = false, canSaveExploration = false, canRegisterGap = false, workspaceId,
}: {
  api: Api; transfer: LibraryTransfer; stream: QuestionStream; hasWorkspace: boolean; canRead: boolean;
  canUseInbox?: boolean; canUseGuides?: boolean;
  canExplore?: boolean; canSaveExploration?: boolean; canRegisterGap?: boolean; workspaceId?: number;
}) {
  const [spaceId, setSpaceId] = useState('');
  const spaces = useResource<Space[]>(api, hasWorkspace && canRead ? spacesPath : null);
  const active = spaces.value?.some((space) => String(space.id) === spaceId);
  return <div className="page-stack">
    <div className="page-heading"><h1>{canExplore ? '智能对话助手' : '知识空间问答'}</h1></div>
    {!hasWorkspace && <section className="panel empty-panel">请先选择企业工作空间。</section>}
    {hasWorkspace && !canExplore && !canRead && !canUseInbox && <Feedback error="当前账号没有知识空间阅读权限。" />}
    {hasWorkspace && !canExplore && canUseInbox && !active && <InboxPrompt api={api} />}
    {hasWorkspace && canRead && <ResourceState state={spaces}>{(items) => items.length ? <>
      <section className="panel knowledge-space">
        <Field label="知识空间"><select value={spaceId} onChange={(event) => setSpaceId(event.target.value)}>
          <option value="">选择知识空间</option>
          {items.map((space) => <option key={space.id} value={space.id}>{space.name}</option>)}
        </select></Field>
      </section>
      {active && !canExplore && <SpaceQuestions key={spaceId} path={questionsPath(Number(spaceId))} api={api}
        transfer={transfer} stream={stream} canUseInbox={canUseInbox} canUseGuides={canUseGuides} />}
      {active && canExplore && <details>
        <summary>知识空间问答历史</summary>
        <SpaceQuestions key={spaceId} path={questionsPath(Number(spaceId))} api={api}
          transfer={transfer} stream={stream} canUseInbox={false} canUseGuides={false} historyOnly />
      </details>}
    </> : <section className="panel empty-panel">暂无可访问的知识空间。</section>}</ResourceState>}
    {hasWorkspace && canExplore && <Exploration key={`${workspaceId ?? 'selected'}/${active ? spaceId : ''}`}
      api={api} transfer={transfer} workspace={workspaceId} space={active ? Number(spaceId) : undefined}
      canUseGuides={canUseGuides} canSave={canSaveExploration} canRegisterGap={canRegisterGap} />}
  </div>;
}

function InboxAnswer({ api, question }: { api: Api; question: string }) {
  const params = new URLSearchParams();
  if (question.includes('高危')) {
    params.set('kind', 'proposal');
    params.set('level', 'high');
  }
  return <Panel title="待我拍板">
    <p className="harness-chat-prompt">{question}</p>
    <InboxItems api={api} path={params.size > 0 ? `${inboxPath}?${params}` : inboxPath} channel="assistant" limit={8} />
  </Panel>;
}

function InboxPrompt({ api }: { api: Api }) {
  const [question, setQuestion] = useState('');
  const [submitted, setSubmitted] = useState<{ question: string; sequence: number }>();
  return <>
    <Panel title="提问">
      <form className="form-stack" onSubmit={(event) => {
        event.preventDefault();
        const text = question.trim();
        if (!text) return;
        setSubmitted({ question: text, sequence: (submitted?.sequence ?? 0) + 1 });
        setQuestion('');
      }}>
        <Field label="待办问题"><textarea value={question} onChange={(event) => setQuestion(event.target.value)}
          placeholder="例如，我有哪些待拍板事项？" rows={2} required /></Field>
        <Button type="submit" variant="primary" disabled={!question.trim()}>查询待办</Button>
      </form>
    </Panel>
    {submitted && <InboxAnswer key={submitted.sequence} api={api} question={submitted.question} />}
  </>;
}

function SpaceQuestions({ path, api, transfer, stream, canUseInbox, canUseGuides, historyOnly = false }: {
  path: string; api: Api; transfer: LibraryTransfer; stream: QuestionStream; canUseInbox: boolean; canUseGuides: boolean;
  historyOnly?: boolean;
}) {
  const [revision, setRevision] = useState(0);
  const refreshHistory = useCallback(() => setRevision((value) => value + 1), []);
  const history = useResource<QuestionSummary[]>(api, path, revision);
  if ([401, 403, 404].includes(history.errorStatus ?? 0)) {
    return <Panel title="提问历史">
      <Feedback error={history.error} />
      <Button onClick={refreshHistory}>重试加载历史</Button>
    </Panel>;
  }
  return <QuestionThread path={path} api={api} transfer={transfer} stream={stream}
    history={history} refreshHistory={refreshHistory} canUseInbox={canUseInbox} canUseGuides={canUseGuides}
    historyOnly={historyOnly} />;
}

function QuestionThread({ path, api, transfer, stream, history, refreshHistory, canUseInbox, canUseGuides, historyOnly }: {
  path: string; api: Api; transfer: LibraryTransfer; stream: QuestionStream;
  history: { value?: QuestionSummary[]; error?: string }; refreshHistory: () => void;
  canUseInbox: boolean; canUseGuides: boolean;
  historyOnly: boolean;
}) {
  const [question, setQuestion] = useState('');
  const [parent, setParent] = useState<number>();
  const [view, setView] = useState<View>();
  const [originalReady, setOriginalReady] = useState(false);
  const request = useRef<AbortController>(null);
  const returnFocus = useRef<number>(null);
  const historyHeading = useRef<HTMLDivElement>(null);
  const answer = view?.kind === 'answer' ? view.value : undefined;
  const citation = view?.kind === 'answer' ? view.citation : undefined;
  const currentId = answer?.id ?? (view?.kind === 'loading' ? view.id : undefined);

  useLayoutEffect(() => () => request.current?.abort(), []);

  const accessLost = useCallback((message: string) => {
    request.current?.abort();
    setView({ kind: 'error', message });
    setParent(undefined);
    refreshHistory();
    historyHeading.current?.focus();
  }, [refreshHistory]);

  const run = useCallback(async (load: (signal: AbortSignal, onDelta: (delta: string) => void) => Promise<{
    value: Answer; citation?: Citation;
  }>, id?: number, retainDrawer = false) => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setOriginalReady(false);
    if (!retainDrawer) setView({ kind: 'loading', id });
    const presentation = streamPresentation(controller.signal, (partial) => {
      setView((current) => !controller.signal.aborted && current?.kind === 'loading'
        ? { ...current, partial } : current);
    });
    try {
      const result = await load(controller.signal, presentation.append);
      if (controller.signal.aborted) return;
      presentation.settle(() => {
        setView({ kind: 'answer', ...result });
        setParent(result.value.id);
        if (retainDrawer) setOriginalReady(true);
      });
    } catch (error) {
      presentation.dispose();
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) accessLost(error.message);
      else {
        const message = errorMessage(error);
        setView({
          kind: 'error',
          message: id === undefined ? `${message} 问题已保留。可稍后再次点击「提问」，也可以先修改问题。` : message,
        });
      }
    }
  }, [accessLost]);

  const openHistory = useCallback((id: number) => {
    void run(async (signal) => ({ value: await api<Answer>(`${path}/${id}`, { signal }) }), id);
  }, [api, path, run]);

  useEffect(() => {
    function recheck() {
      if (document.visibilityState === 'hidden') return;
      refreshHistory();
      if (currentId !== undefined) openHistory(currentId);
    }
    window.addEventListener('focus', recheck);
    document.addEventListener('visibilitychange', recheck);
    return () => {
      window.removeEventListener('focus', recheck);
      document.removeEventListener('visibilitychange', recheck);
    };
  }, [currentId, openHistory, refreshHistory]);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = question.trim();
    if (!text || view?.kind === 'loading') return;
    if (canUseInbox && inboxQuestion.test(text)) {
      request.current?.abort();
      setView({ kind: 'inbox', question: text, sequence: view?.kind === 'inbox' ? view.sequence + 1 : 1 });
      setQuestion('');
      return;
    }
    void run(async (signal, onDelta) => {
      const value = await stream(path, { question: text, ...(parent !== undefined ? { parent_question_id: parent } : {}) },
        onDelta, signal);
      if (!signal.aborted) {
        setQuestion((previous) => previous.trim() === text ? '' : previous);
        refreshHistory();
      }
      return { value };
    });
  }

  const readCitation = useCallback(async (id: number, citationId: number, signal: AbortSignal) => {
    const answerPath = `${path}/${id}`;
    const value = await api<Answer>(answerPath, { signal });
    signal.throwIfAborted();
    const source = await api<Citation>(`${answerPath}/citations/${citationId}`, { signal });
    if (source.id !== citationId || !value.citations.some((item) =>
      item.id === citationId && item.document_id === source.document_id)) {
      throw new ApiError(404, '资料不存在或无权访问');
    }
    return {
      value: { ...value, citations: value.citations.map((item) => item.id === citationId ? source : item) },
      citation: source,
    };
  }, [api, path]);

  function openCitation(id: number, citationId: number) {
    returnFocus.current = citationId;
    void run((signal) => readCitation(id, citationId, signal), id);
  }

  const citationId = citation?.id;
  const sourceReady = useCallback(() => {
    if (currentId === undefined || citationId === undefined) return;
    void run((signal) => readCitation(currentId, citationId, signal), currentId, true);
  }, [citationId, currentId, readCitation, run]);
  const sourceLoading = useCallback(() => {
    request.current?.abort();
    setOriginalReady(false);
  }, []);

  return <div className={citation ? 'knowledge-questions with-citation' : 'knowledge-questions'}>
    <div className="knowledge-thread">
      {!historyOnly && <Panel title="提问">
        {canUseGuides && <GuidePrompts api={api} insert={(text) => setQuestion((draft) => draft ? draft + '\n' + text : text)} />}
        <form className="form-stack" onSubmit={submit}>
          <Field label="问题"><textarea value={question} onChange={(event) => setQuestion(event.target.value)}
            placeholder="输入要核对的业务问题" rows={3} required /></Field>
          <div className="knowledge-actions">
            <Button type="submit" variant="primary" disabled={!question.trim() || view?.kind === 'loading'}>提问</Button>
            {parent !== undefined && <Button disabled={view?.kind === 'loading'} onClick={() => {
              request.current?.abort();
              setParent(undefined);
              setView(undefined);
            }}>开始新对话</Button>}
          </div>
        </form>
      </Panel>}
      {view?.kind === 'loading' && <p role="status" className="muted">
        {currentId === undefined
          ? '正在检索资料并准备回答。如果资料索引尚未就绪，可能需要等待片刻。'
          : '正在核验并读取记录…'}
      </p>}
      {view?.kind === 'loading' && view.partial && <Panel title="正在回答">
        <p className="knowledge-answer tabular" aria-live="polite">{view.partial}</p>
      </Panel>}
      {view?.kind === 'error' && <Feedback error={view.message} />}
      {canUseInbox && view?.kind === 'inbox' && <InboxAnswer key={view.sequence} api={api} question={view.question} />}
      {answer && (!citation || originalReady) && <Panel title="回答">
        <div className="knowledge-answer" aria-live="polite">
          <h3>{answer.question}</h3>
          {answer.answer && <p className="tabular">{answer.answer}</p>}
          {!answer.citations.length && <p className="muted">没有可展示的引用依据。</p>}
          {!!answer.citations.length && <ul className="knowledge-citations" aria-label="回答引用">
            {answer.citations.map((source) => <li key={source.id}>
              <Button className="knowledge-citation" aria-expanded={citation?.id === source.id}
                ref={(element) => {
                  if (element && !citation && returnFocus.current === source.id) {
                    returnFocus.current = null;
                    element.focus();
                  }
                }} onClick={() => openCitation(answer.id, source.id)}>
                <FileText size={15} aria-hidden="true" /><span>{source.filename}</span><Correction citation={source} />
              </Button>
            </li>)}
          </ul>}
        </div>
      </Panel>}
      <Panel title="提问历史">
        <div className="knowledge-history" ref={historyHeading} tabIndex={-1}>
          <ResourceState state={history}>{(items) => items.length ? <ul>
            {items.map((item) => {
              const time = item.created_at ? Date.parse(item.created_at) : NaN;
              const duplicate = items.some((other) => other.id !== item.id && other.question === item.question);
              return <li key={item.id}><Button aria-pressed={currentId === item.id}
                onClick={() => { returnFocus.current = null; openHistory(item.id); }}>
                <span>{item.question}</span>
                {(Number.isFinite(time) || duplicate) && <span>
                  {Number.isFinite(time) && <time className="muted tabular" dateTime={item.created_at}>{historyTime.format(time)}</time>}
                  {duplicate && <small className="muted tabular"> · 记录 {item.id}</small>}
                </span>}
              </Button></li>;
            })}
          </ul> : <p className="muted">此空间暂无提问记录。</p>}</ResourceState>
          {history.error && <Button onClick={refreshHistory}>重试加载历史</Button>}
        </div>
      </Panel>
    </div>
    {answer && citation && <CitationDrawer key={`${answer.id}/${citation.id}`} api={api} citation={citation} transfer={transfer}
      ready={originalReady}
      onClose={() => {
        if (originalReady) setView({ kind: 'answer', value: answer });
        else openHistory(answer.id);
      }} onLoading={sourceLoading} onLoaded={sourceReady} onAccessLost={accessLost} />}
  </div>;
}
