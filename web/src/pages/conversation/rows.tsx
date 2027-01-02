import { useContext, useState, type ReactNode } from 'react';
import { Anchor, Button, Text } from '@mantine/core';
import { ChevronDown } from 'lucide-react';
import { Link } from 'react-router';
import type { TFunction } from 'i18next';
import { asDict, num, text, type Dict } from '../../api/readers';
import { CodeBlock } from '../../components/CodeBlock';
import { partsOf } from './turns';
import { ConversationContext, relativePath, useOpen } from './context';
import { toolFailed, toolFallbackName, toolSummary } from './toolRow';
import classes from '../../theme/conversation.module.css';

/** Long blocks show this many lines first, then "Show all" (no nested scroll area). */
export const SHOW_LINES = 24;

/** The first `limit` lines of `text`, and whether more followed. */
export function firstLines(text: string, limit = SHOW_LINES): { shown: string; more: boolean } {
  let index = -1;
  for (let count = 0; count < limit; count += 1) {
    index = text.indexOf('\n', index + 1);
    if (index === -1) {
      return { shown: text, more: false };
    }
  }
  return { shown: text.slice(0, index), more: true };
}

/**
 * One row: a label, a preview, a status, and a chevron. Expansion shows `children`. Collapsed by default. `stateKey` is a
 * stable id (a tool call id, or a message id and part index): the open state lives in the conversation, so it survives
 * the row remounting (for example when an older page adds a turn above it).
 */
function Row({ label, preview, status, failed, running, stateKey, children }: {
  label: ReactNode; preview?: string | null; status?: ReactNode; failed: boolean; running: boolean;
  stateKey: string; children?: ReactNode;
}) {
  const [open, toggle] = useOpen(stateKey);
  const expandable = children !== undefined && children !== null;
  return (
    <div>
      <Button variant="subtle" color="gray" size="compact-sm" className={classes.row} justify="flex-start"
        aria-expanded={expandable ? open : undefined} disabled={!expandable}
        onClick={toggle} fullWidth={false}
        style={{ color: failed ? 'var(--conv-del)' : undefined }}>
        <span className={classes.content}>
          <span className={running ? classes.shimmer : classes.label}>{label}</span>
          {preview ? <span className={classes.preview}>{preview}</span> : null}
          {status ? <span className={failed ? classes.failedBanner : classes.muted}>{status}</span> : null}
          {expandable ? <ChevronDown size={14} aria-hidden="true" style={{ transform: open ? 'rotate(180deg)' : undefined }} /> : null}
        </span>
      </Button>
      {open && expandable ? <div className={classes.detail}>{children}</div> : null}
    </div>
  );
}

/** Shows text; a long block shows its first lines and a "Show all" control, never a nested scroll area. */
function LongText({ text, t }: { text: string; t: TFunction }) {
  const [all, setAll] = useState(false);
  const { shown, more } = firstLines(text);
  return (
    <div>
      <CodeBlock code={all ? text : shown} />
      {more && !all ? <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={() => setAll(true)}>{t('sessions.showAll')}</Button> : null}
    </div>
  );
}

/** Prose (reasoning, a compaction summary): wraps in the text font, no code box; the same first-lines limit applies. */
function ProseText({ text, t }: { text: string; t: TFunction }) {
  const [all, setAll] = useState(false);
  const { shown, more } = firstLines(text);
  return (
    <div>
      <Text size="sm" className={classes.prose}>{all ? text : shown}</Text>
      {more && !all ? <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={() => setAll(true)}>{t('sessions.showAll')}</Button> : null}
    </div>
  );
}

export function ToolRow({ part, stateKey, t }: { part: Dict; stateKey: string; t: TFunction }) {
  const summary = toolSummary(part);
  const failed = toolFailed(part);
  const running = part.status === 'streaming' || part.status === 'running';
  const fallback = toolFallbackName(part);
  const label = fallback ?? t(`sessions.${summary.labelKey}` as 'sessions.toolOther');
  const status = running ? t('sessions.toolRunning') : failed ? (typeof part.exit === 'number' ? t('sessions.exitCode', { code: part.exit }) : t('sessions.toolFailed')) : null;
  const input = part.input === null || part.input === undefined ? null : JSON.stringify(part.input, null, 2);
  const output = typeof part.output === 'string' && part.output !== '' ? part.output : null;
  const error = typeof part.error === 'string' && part.error !== '' ? part.error : null;
  const diffs = Array.isArray(part.diffs) ? part.diffs.filter((diff): diff is Dict => typeof diff === 'object' && diff !== null) : [];
  const hasDetail = input !== null || output !== null || error !== null || diffs.length > 0 || part.output_truncated === true
    || part.input_truncated === true;

  const child = typeof part.child_session_id === 'string' && part.child_session_id !== '' ? part.child_session_id : null;
  return (
    <>
      <Row label={label} preview={summary.preview} status={status} failed={failed} running={running} stateKey={stateKey}>
        {hasDetail ? (
        <>
          {input !== null && summary.labelKey !== 'toolShell' ? <><Text size="xs" className={classes.blockLabel}>{t('sessions.toolInput')}</Text><LongText text={input} t={t} /></> : null}
          {output !== null ? <><Text size="xs" className={classes.blockLabel}>{t('sessions.toolOutput')}</Text><LongText text={output} t={t} /></> : null}
          {part.input_truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
          {part.output_truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
          {error !== null ? <><Text size="xs" c="red">{t('sessions.toolError')}</Text><LongText text={error} t={t} /></> : null}
          {diffs.map((diff, index) => <DiffView key={index} diff={diff} t={t} />)}
          {part.diffs_truncated === true ? <Text size="xs" c="orange">{t('sessions.diffTruncated')}</Text> : null}
          {part.error_truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
        </>
      ) : undefined}
      </Row>
      {child !== null ? (
        <Anchor component={Link} to={`/sessions/${encodeURIComponent(child)}`} size="xs" className={classes.childLink}>
          {t('sessions.openChild')}
        </Anchor>
      ) : null}
    </>
  );
}

function DiffView({ diff, t }: { diff: Dict; t: TFunction }) {
  const { directory } = useContext(ConversationContext);
  const patch = typeof diff.patch === 'string' ? diff.patch : '';
  const file = typeof diff.file === 'string' ? relativePath(diff.file, directory) : t('sessions.notReported');
  const lines = patch.split('\n');
  const [all, setAll] = useState(false);
  const shownLines = all ? lines : lines.slice(0, SHOW_LINES * 2);
  return (
    <div>
      <Text size="xs" ff="monospace">{file} <span className={classes.added}>{t('sessions.additions', { count: Number(diff.additions ?? 0) })}</span>{' '}
        <span className={classes.removed}>{t('sessions.deletions', { count: Number(diff.deletions ?? 0) })}</span></Text>
      {shownLines.map((line, index) => (
        <div key={index} className={`${classes.diffLine} ${line.startsWith('+') ? classes.diffAdd : line.startsWith('-') ? classes.diffDel : ''}`}>{line || ' '}</div>
      ))}
      {!all && lines.length > SHOW_LINES * 2 ? (
        <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={() => setAll(true)}>{t('sessions.showAll')}</Button>
      ) : null}
    </div>
  );
}

/** A structured runtime error (message, status), shown in red. Absent errors render nothing. */
export function ErrorLine({ error, t }: { error: unknown; t: TFunction }) {
  const view = asDict(error);
  if (view === null) {
    return null;
  }
  const message = text(view.message);
  const status = num(view.status);
  if (message === null && status === null) {
    return null;
  }
  return (
    <Text size="sm" c="red" fw={600}>
      {t('sessions.errorLine')}{status !== null ? ` (${status})` : ''}{message !== null ? `: ${message}` : ''}
    </Text>
  );
}

/** The text of a message's parts, joined in order and trimmed. */
function bodyOf(step: Dict): string {
  return partsOf(step).map((part) => String(part.text ?? '')).join('\n').trim();
}

/** A shell command: its command is the preview, its output the collapsed body, and a non-zero exit shows in red. */
export function ShellRow({ step, stateKey, t }: { step: Dict; stateKey: string; t: TFunction }) {
  const command = text(step.command);
  const exit = num(step.exit);
  const failed = exit !== null && exit !== 0;
  const status = exit === null ? null : t('sessions.exitCode', { code: exit });
  const output = bodyOf(step);
  return (
    <Row label={t('sessions.toolShell')} preview={command} status={status} failed={failed} running={false} stateKey={stateKey}>
      {output !== '' ? <LongText text={output} t={t} /> : undefined}
    </Row>
  );
}

/** A compaction: its status is the preview, its summary the collapsed body, and an error shows in red. */
export function CompactionRow({ step, stateKey, t }: { step: Dict; stateKey: string; t: TFunction }) {
  const failed = asDict(step.error) !== null;
  const summary = bodyOf(step);
  return (
    <>
      <Row label={t('sessions.compaction')} preview={text(step.status)} failed={failed} running={false} stateKey={stateKey}>
        {summary !== '' ? <ProseText text={summary} t={t} /> : undefined}
      </Row>
      <ErrorLine error={step.error} t={t} />
    </>
  );
}

export function ReasoningRow({ part, stateKey, t }: { part: Dict; stateKey: string; t: TFunction }) {
  const completed = part.completed === true;
  const body = typeof part.text === 'string' ? part.text : '';
  if (!completed) {
    return <Text size="sm" className={classes.shimmer}>{t('sessions.thinking')}</Text>;
  }
  return (
    <Row label={t('sessions.thought')} failed={false} running={false} stateKey={stateKey}>
      {body !== '' ? <ProseText text={body} t={t} /> : undefined}
      {part.truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
    </Row>
  );
}
