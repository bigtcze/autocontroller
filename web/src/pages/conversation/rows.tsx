import { useContext, type ReactNode } from 'react';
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

/**
 * "Show all" for a long block: its open state is per session (the conversation's store), keyed by `showKey`, so a turn
 * that remounts keeps it open.
 */
function useShowAll(showKey: string): [boolean, () => void] {
  const { open, toggle } = useContext(ConversationContext);
  const key = `${showKey}:all`;
  return [open.has(key), () => toggle(key)];
}

/** Shows text; a long block shows its first lines and a "Show all" control, never a nested scroll area. */
function LongText({ text, showKey, t }: { text: string; showKey: string; t: TFunction }) {
  const [all, toggleAll] = useShowAll(showKey);
  const { shown, more } = firstLines(text);
  return (
    <div>
      <CodeBlock code={all ? text : shown} />
      {more && !all ? <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={toggleAll}>{t('sessions.showAll')}</Button> : null}
    </div>
  );
}

/** Prose (reasoning, a compaction summary): wraps in the text font, no code box; the same first-lines limit applies. */
function ProseText({ text, showKey, t }: { text: string; showKey: string; t: TFunction }) {
  const [all, toggleAll] = useShowAll(showKey);
  const { shown, more } = firstLines(text);
  return (
    <div>
      <Text size="sm" className={classes.prose}>{all ? text : shown}</Text>
      {more && !all ? <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={toggleAll}>{t('sessions.showAll')}</Button> : null}
    </div>
  );
}

/** The marker for a part the runtime shortened: one orange line, the same wording everywhere. */
function Shortened({ t }: { t: TFunction }) {
  return <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text>;
}

export function ToolRow({ part, stateKey, t }: { part: Dict; stateKey: string; t: TFunction }) {
  const { directory } = useContext(ConversationContext);
  const summary = toolSummary(part);
  const failed = toolFailed(part);
  const running = part.status === 'streaming' || part.status === 'running';
  const fallback = toolFallbackName(part);
  const label = fallback ?? summary.agent ?? t(`sessions.${summary.labelKey}` as 'sessions.toolOther');
  const status = running ? t('sessions.toolRunning') : failed ? (typeof part.exit === 'number' ? t('sessions.exitCode', { code: part.exit }) : t('sessions.toolFailed')) : null;
  const input = part.input === null || part.input === undefined ? null : JSON.stringify(part.input, null, 2);
  const output = typeof part.output === 'string' && part.output !== '' ? part.output : null;
  const error = typeof part.error === 'string' && part.error !== '' ? part.error : null;
  const diffs = Array.isArray(part.diffs) ? part.diffs.filter((diff): diff is Dict => typeof diff === 'object' && diff !== null) : [];
  const hasDetail = input !== null || output !== null || error !== null || diffs.length > 0 || part.output_truncated === true
    || part.input_truncated === true || part.error_truncated === true || part.diffs_truncated === true;
  // Only a file path is shown relative to the session directory (as the Changes drawer shows it); a command, pattern,
  // url or description is shown as it was given.
  const preview = summary.preview === null ? null : summary.pathPreview ? relativePath(summary.preview, directory) : summary.preview;

  const child = typeof part.child_session_id === 'string' && part.child_session_id !== '' ? part.child_session_id : null;
  return (
    <>
      <Row label={label} preview={preview} status={status} failed={failed} running={running} stateKey={stateKey}>
        {hasDetail ? (
        <>
          {summary.labelKey === 'toolShell' ? (
            <ShellBody command={text(asDict(part.input)?.command)} commandTruncated={part.input_truncated === true}
              output={{ text: output ?? '', shortened: part.output_truncated === true }} stateKey={stateKey} t={t} />
          ) : (
            <>
              {input !== null ? <><Text size="xs" className={classes.blockLabel}>{t('sessions.toolInput')}</Text><LongText text={input} showKey={`${stateKey}:input`} t={t} /></> : null}
              {part.input_truncated === true ? <Shortened t={t} /> : null}
              {output !== null ? <><Text size="xs" className={classes.blockLabel}>{t('sessions.toolOutput')}</Text><LongText text={output} showKey={`${stateKey}:output`} t={t} /></> : null}
              {part.output_truncated === true ? <Shortened t={t} /> : null}
            </>
          )}
          {error !== null ? <><Text size="xs" c="red">{t('sessions.toolError')}</Text><LongText text={error} showKey={`${stateKey}:error`} t={t} /></> : null}
          {part.error_truncated === true ? <Shortened t={t} /> : null}
          {diffs.map((diff, index) => <DiffView key={index} diff={diff} showKey={`${stateKey}:diff${index}`} t={t} />)}
          {part.diffs_truncated === true ? <Text size="xs" c="orange">{t('sessions.diffTruncated')}</Text> : null}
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

/** One changed file of a tool call: its path, counts, and coloured lines (48 at first, then "Show all"). */
function DiffView({ diff, showKey, t }: { diff: Dict; showKey: string; t: TFunction }) {
  const { directory } = useContext(ConversationContext);
  const [all, toggleAll] = useShowAll(showKey);
  const patch = typeof diff.patch === 'string' ? diff.patch : '';
  const file = typeof diff.file === 'string' ? relativePath(diff.file, directory) : t('sessions.notReported');
  const lines = patch.split('\n');
  const shownLines = all ? lines : lines.slice(0, SHOW_LINES * 2);
  // A count the runtime did not report is "Not reported", never 0.
  const additions = num(diff.additions);
  const deletions = num(diff.deletions);
  return (
    <div>
      <Text size="xs" ff="monospace">{file} <span className={classes.added}>{additions !== null
        ? t('sessions.additions', { count: additions }) : t('sessions.notReported')}</span>{' '}
        <span className={classes.removed}>{deletions !== null
          ? t('sessions.deletions', { count: deletions }) : t('sessions.notReported')}</span></Text>
      {shownLines.map((line, index) => (
        <div key={index} className={`${classes.diffLine} ${line.startsWith('+') ? classes.diffAdd : line.startsWith('-') ? classes.diffDel : ''}`}>{line || ' '}</div>
      ))}
      {!all && lines.length > SHOW_LINES * 2 ? (
        <Button size="compact-xs" variant="subtle" className={classes.showAll} onClick={toggleAll}>{t('sessions.showAll')}</Button>
      ) : null}
      {diff.patch_truncated === true ? <Shortened t={t} /> : null}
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
    <>
      <Text size="sm" c="red" fw={600}>
        {t('sessions.errorLine')}{status !== null ? ` (${status})` : ''}{message !== null ? `: ${message}` : ''}
      </Text>
      {view.message_truncated === true ? <Shortened t={t} /> : null}
    </>
  );
}

/** The text of a message's parts, joined in order and trimmed; true when any of those parts was shortened. */
function bodyOf(step: Dict): { text: string; shortened: boolean } {
  const parts = partsOf(step);
  return {
    text: parts.map((part) => String(part.text ?? '')).join('\n').trim(),
    shortened: parts.some((part) => part.truncated === true),
  };
}

/**
 * A shell command's body: the full command first (multi-line, wrapped, copyable, with its shortened marker), then the
 * output. Both a tool call and a shell message open to this.
 */
export function ShellBody({ command, commandTruncated, output, stateKey, t }: {
  command: string | null; commandTruncated: boolean; output: { text: string; shortened: boolean }; stateKey: string; t: TFunction;
}) {
  return (
    <>
      {command !== null ? <><Text size="xs" className={classes.blockLabel}>{t('sessions.command')}</Text>
        <CodeBlock code={command} wrap /></> : null}
      {commandTruncated ? <Shortened t={t} /> : null}
      {output.text !== '' ? <><Text size="xs" className={classes.blockLabel}>{t('sessions.toolOutput')}</Text>
        <LongText text={output.text} showKey={`${stateKey}:output`} t={t} /></> : null}
      {output.shortened ? <Shortened t={t} /> : null}
    </>
  );
}

/**
 * A shell command: its command is the preview. It opens to the full command and its output; a non-zero exit shows in
 * red. A command with neither output nor a shortened marker is still openable (the command itself is the detail).
 */
export function ShellRow({ step, stateKey, t }: { step: Dict; stateKey: string; t: TFunction }) {
  const command = text(step.command);
  const exit = num(step.exit);
  const failed = exit !== null && exit !== 0;
  const status = exit === null ? null : t('sessions.exitCode', { code: exit });
  const output = bodyOf(step);
  return (
    <>
      <Row label={t('sessions.toolShell')} preview={command} status={status} failed={failed} running={false} stateKey={stateKey}>
        {command !== null || output.text !== '' || output.shortened || step.command_truncated === true ? (
          <ShellBody command={command} commandTruncated={step.command_truncated === true} output={output} stateKey={stateKey} t={t} />
        ) : undefined}
      </Row>
    </>
  );
}

/** A compaction: its status is the preview, its summary the collapsed body, and an error shows in red. */
export function CompactionRow({ step, stateKey, t }: { step: Dict; stateKey: string; t: TFunction }) {
  const failed = asDict(step.error) !== null;
  const summary = bodyOf(step);
  return (
    <>
      <Row label={t('sessions.compaction')} preview={text(step.status)} failed={failed} running={false} stateKey={stateKey}>
        {summary.text !== '' ? <ProseText text={summary.text} showKey={`${stateKey}:summary`} t={t} /> : undefined}
        {summary.shortened ? <Shortened t={t} /> : null}
      </Row>
      <ErrorLine error={step.error} t={t} />
    </>
  );
}

/**
 * Reasoning. While the message is still streaming and this part is its last content, the part is "Thinking…" (the
 * runtime may not close reasoning until the response ends). Once text follows it, or the message has finished, it is a
 * normal "Thought" row; with no text it shows nothing.
 */
export function ReasoningRow({ part, stateKey, t, live }: { part: Dict; stateKey: string; t: TFunction; live: boolean }) {
  const body = typeof part.text === 'string' ? part.text : '';
  if (live) {
    return <Text size="sm" className={classes.shimmer}>{t('sessions.thinking')}</Text>;
  }
  if (body === '' && part.truncated !== true) {
    return null;
  }
  return (
    <Row label={t('sessions.thought')} failed={false} running={false} stateKey={stateKey}>
      {body !== '' ? <ProseText text={body} showKey={`${stateKey}:text`} t={t} /> : undefined}
      {part.truncated === true ? <Shortened t={t} /> : null}
    </Row>
  );
}
