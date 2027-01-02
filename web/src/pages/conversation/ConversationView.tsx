import { useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { ActionIcon, Button, Group, Text } from '@mantine/core';
import { ArrowDown, ChevronDown } from 'lucide-react';
import type { TFunction } from 'i18next';
import { Notice } from '../../components/Notice';
import { Markdown } from '../../components/markdown';
import { asDict, type Dict } from '../../api/readers';
import type { TranscriptSnapshot } from '../../api/transcript';
import { partsOf, turnsOf, type Turn } from './turns';
import { ToolRow, ReasoningRow, ShellRow, CompactionRow, ErrorLine } from './rows';
import { ConversationContext, useOpen } from './context';
import classes from '../../theme/conversation.module.css';

/** Pixels from the bottom that still count as "at the bottom" (the view follows the latest activity there). */
export const FOLLOW_PX = 48;

export function atBottom(el: { scrollHeight: number; clientHeight: number; scrollTop: number }): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= FOLLOW_PX;
}

/** A message's top in the scroll content (its distance from the top of the scrolled area, not the viewport). */
function contentTop(node: HTMLElement, scroller: HTMLElement): number {
  return node.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
}

/** True when the reader asks for less motion: scrolling then jumps instead of animating. */
function reducedMotion(): boolean {
  return typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches === true;
}

type Props = {
  snapshot: TranscriptSnapshot;
  onLoadEarlier: () => void;
  /** The session directory, so file paths inside it are shown relative to it. */
  directory: string | null;
  /** The session is active (busy, not yet idle): only then can an unfinished message be "Thinking…". */
  active: boolean;
  t: TFunction;
};

/**
 * The conversation: one page scroll (no nested scroll area per message), a centred column, turns with a right-aligned
 * prompt and the assistant's steps in order. The view opens at the latest activity and follows it while the reader is
 * at the bottom; when the reader scrolls up, the position is kept and a "Jump to latest" control appears.
 */
export function ConversationView({ snapshot, onLoadEarlier, directory, active, t }: Props) {
  const items = snapshot.items as Dict[];
  const turns = turnsOf(items);
  const scrollRef = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  /** A smooth jump to the latest is running: its intermediate scroll events do not change the follow state. */
  const jumping = useRef(false);
  const jumpFrom = useRef(0);
  const [behind, setBehind] = useState(false);
  const [openRows, setOpenRows] = useState<ReadonlySet<string>>(() => new Set());
  const toggle = (key: string) => setOpenRows((current) => {
    const next = new Set(current);
    if (next.has(key)) {
      next.delete(key);
    } else {
      next.add(key);
    }
    return next;
  });
  const context = { open: openRows, toggle, directory };

  // Keep the bottom in view on new content while following; a reader who scrolled up keeps their place. It runs when the
  // transcript changes only (not on a row toggle or "Show all"), so opening a row never yanks the reader down.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && following.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [snapshot.items]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) {
      return;
    }
    // A smooth jump to the latest passes through positions that are not at the bottom. While it runs, scroll events must
    // not turn following off, so the jump lands at the bottom and stays following.
    if (jumping.current) {
      // The jump ends at the bottom. A reader scrolling up during the jump (scrollTop falls) also ends it.
      const movedUp = el.scrollTop < jumpFrom.current;
      jumpFrom.current = el.scrollTop;
      if (atBottom(el) || movedUp) {
        jumping.current = false;
        following.current = atBottom(el);
        setBehind(!following.current);
      }
      return;
    }
    const bottom = atBottom(el);
    following.current = bottom;
    setBehind(!bottom);
  };

  // The reader takes control during a smooth jump (wheel, touch, pointer or a key): the jump stops, and the view stops
  // following until the reader is at the bottom again. The input is read before the scroll moves, so it is seen even
  // when the position change is small or downward.
  const onReaderInput = () => {
    if (!jumping.current) {
      return;
    }
    jumping.current = false;
    following.current = false;
    // The Jump control shows as soon as the reader has moved away from the bottom (the scroll event that follows
    // recomputes it, and this is not the bottom while the view is still moving).
    const el = scrollRef.current;
    setBehind(el ? !atBottom(el) : true);
  };

  const jump = () => {
    const el = scrollRef.current;
    if (el) {
      following.current = true;
      jumping.current = reducedMotion() ? false : true;
      jumpFrom.current = el.scrollTop;
      setBehind(false);
      el.scrollTo({ top: el.scrollHeight, behavior: reducedMotion() ? 'auto' : 'smooth' });
    }
  };

  // Load earlier keeps the reader's place. The anchor is the first message held at the click, found again by its id
  // after the load (a node is never held: React may reuse or replace it when a turn is rekeyed). Its position in the
  // scroll content is compared before and after, so growth above it moves the scroll, while bottom growth and the
  // reader's own scrolling during the load do not count. The shift is applied in a layout effect, before paint.
  const pendingAnchor = useRef<{ el: HTMLDivElement; id: string; top: number } | null>(null);
  const loadEarlier = () => {
    const el = scrollRef.current;
    // An empty message wrapper is hidden (no gap), so the anchor is the first message that is shown.
    const first = el?.querySelector<HTMLElement>('[data-message-id]:not(:empty)');
    const id = first?.dataset.messageId;
    pendingAnchor.current = el && first && id ? { el, id, top: contentTop(first, el) } : null;
    following.current = false;
    onLoadEarlier();
  };
  useLayoutEffect(() => {
    const anchor = pendingAnchor.current;
    if (!anchor || snapshot.loadingOlder) {
      return;
    }
    pendingAnchor.current = null;
    const node = Array.from(anchor.el.querySelectorAll<HTMLElement>('[data-message-id]:not(:empty)'))
      .find((candidate) => candidate.dataset.messageId === anchor.id);
    if (node) {
      anchor.el.scrollTop += contentTop(node, anchor.el) - anchor.top;
    }
  }, [snapshot.loadingOlder, snapshot.items]);

  return (
    <div className={classes.root} style={{ position: 'relative', flex: 1, minHeight: 0 }}>
      <ConversationContext.Provider value={context}>
      <div ref={scrollRef} onScroll={onScroll} onWheel={onReaderInput} onTouchStart={onReaderInput}
        onPointerDown={onReaderInput} onKeyDown={onReaderInput} role="log" aria-live="polite" aria-relevant="additions"
        style={{ height: '100%', overflowY: 'auto', padding: '16px 0' }}>
        <div className={classes.column}>
          {snapshot.error ? <Notice tone="warn">{t('sessions.refreshFailed')}</Notice> : null}
          {snapshot.olderCursor !== null ? (
            <Group justify="center" py="xs">
              <Button size="xs" variant="default" loading={snapshot.loadingOlder} onClick={loadEarlier}>
                {t('sessions.loadEarlier')}
              </Button>
            </Group>
          ) : null}
          {turns.map((turn) => <TurnView key={turn.key} turn={turn} active={active} t={t} />)}
        </div>
      </div>
      </ConversationContext.Provider>
      {behind ? (
        <ActionIcon radius="xl" variant="default" size="lg" className={classes.jump} aria-label={t('sessions.jumpToLatest')}
          onClick={jump} style={{ position: 'absolute', left: '50%', bottom: 12, transform: 'translateX(-50%)' }}>
          <ArrowDown size={16} aria-hidden="true" />
        </ActionIcon>
      ) : null}
    </div>
  );
}

/** The attachment names of a user message (strings only; the backend sends the names, never the file content). */
function attachmentNames(message: Dict): string[] {
  return Array.isArray(message.attachments)
    ? message.attachments.filter((name): name is string => typeof name === 'string' && name !== '')
    : [];
}

/** A message's box: it carries the id the load-earlier anchor finds again. Its spacing is the same as its parts'. */
function Message({ id, children }: { id: string; children: ReactNode }) {
  return <div className={classes.message} data-message-id={id || undefined}>{children}</div>;
}

function TurnView({ turn, active, t }: { turn: Turn; active: boolean; t: TFunction }) {
  return (
    <section className={classes.turn} aria-label={t('sessions.turn')}>
      {turn.user ? (
        <Message id={String(turn.user.id ?? '')}>
          <div className={classes.promptRow}>
            <div className={classes.prompt}>{partsOf(turn.user).map((part, index) => (
              <span key={index}>{String(part.text ?? '')}</span>
            ))}</div>
            {partsOf(turn.user).some((part) => part.truncated === true) ? (
              <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text>
            ) : null}
            {attachmentNames(turn.user).length > 0 ? (
              <div className={classes.attachments} aria-label={t('sessions.attachments')}>
                {attachmentNames(turn.user).map((name, index) => (
                  <span key={index} className={classes.attachment}>{name}</span>
                ))}
              </div>
            ) : null}
          </div>
        </Message>
      ) : null}
      <div className={classes.assistant}>
        {turn.steps.map((step, index) => <StepView key={String(step.id ?? index)} step={step} active={active} t={t} />)}
      </div>
      <TurnDetails steps={turn.steps} t={t} />
    </section>
  );
}

/** The finish codes of a turn's assistant messages, in a disclosure (not on the first screen). Absent when none reported. */
function TurnDetails({ steps, t }: { steps: Dict[]; t: TFunction }) {
  const finishes = steps.filter((step) => step.type === 'assistant' && typeof step.finish === 'string' && step.finish !== '');
  if (finishes.length === 0) {
    return null;
  }
  return (
    <details>
      <summary><Text component="span" size="xs" c="dimmed">{t('sessions.details')}</Text></summary>
      <Text size="xs" c="dimmed">
        {finishes.map((step) => t('sessions.finish', { value: String(step.finish) })).join(' · ')}
      </Text>
    </details>
  );
}

function StepView({ step, active, t }: { step: Dict; active: boolean; t: TFunction }) {
  const kind = typeof step.type === 'string' ? step.type : null;
  const id = String(step.id ?? '');
  if (kind === 'assistant') {
    const parts = partsOf(step);
    // "Thinking…" needs three things: the session is active, the message is unfinished (no time.completed, the backend's
    // live rule), and the reasoning part is the message's last part. An aborted message keeps no time.completed, so it
    // must not think forever on a finished session. Otherwise reasoning is a normal Thought row.
    const unfinished = asDict(step.time)?.completed === null || asDict(step.time)?.completed === undefined;
    return (
      <Message id={id}>
        {parts.map((part, index) => <PartView key={`${id}-${index}`} part={part}
          stateKey={`${id}#${index}`} live={active && unfinished && index === parts.length - 1} t={t} />)}
        <ErrorLine error={step.error} t={t} />
        {asDict(step.retry) !== null ? <ErrorLine error={asDict(step.retry)?.error} t={t} /> : null}
      </Message>
    );
  }
  if (kind === 'user') {
    return null;
  }
  return <Message id={id}><OtherMessage step={step} stateKey={`${id}#0`} t={t} /></Message>;
}

/**
 * One part. A tool row keys on its call id (stable across pages); text, reasoning and others key on message and index.
 * `live` is true for the message's last part while the message is unfinished (see StepView).
 */
function PartView({ part, stateKey, live, t }: { part: Dict; stateKey: string; live: boolean; t: TFunction }) {
  if (part.type === 'text') {
    return (
      <div>
        <Markdown source={String(part.text ?? '')} />
        {part.truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
      </div>
    );
  }
  if (part.type === 'reasoning') {
    return <ReasoningRow part={part} stateKey={stateKey} live={live} t={t} />;
  }
  if (part.type === 'tool') {
    const callId = typeof part.id === 'string' && part.id !== '' ? part.id : stateKey;
    return <ToolRow part={part} stateKey={`tool:${callId}`} t={t} />;
  }
  return null;
}

/** A labelled row that hides its body until pressed: background results and system notes are collapsed by default. */
function CollapsedNote({ label, body, shortened, stateKey, t }: {
  label: string; body: string; shortened: boolean; stateKey: string; t: TFunction;
}) {
  const [open, toggle] = useOpen(stateKey);
  if (body === '') {
    return <Text size="xs" c="dimmed">{label}</Text>;
  }
  return (
    <div>
      <Button variant="subtle" color="gray" size="compact-sm" className={classes.row} justify="flex-start"
        aria-expanded={open} onClick={toggle} fullWidth={false}>
        <span className={classes.content}>
          <Text component="span" size="xs" c="dimmed">{label}</Text>
          <ChevronDown size={14} aria-hidden="true" style={{ transform: open ? 'rotate(180deg)' : undefined }} />
        </span>
      </Button>
      {open ? <Markdown source={body} /> : null}
      {shortened ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
    </div>
  );
}

/** A compact row for a non-conversation message: shell, compaction, idle outcome, notes and unknown types. */
function OtherMessage({ step, stateKey, t }: { step: Dict; stateKey: string; t: TFunction }) {
  const kind = step.type;
  if (kind === 'idle') {
    return <IdleLine step={step} t={t} />;
  }
  if (kind === 'synthetic' || kind === 'system' || kind === 'skill') {
    const body = partsOf(step).map((part) => String(part.text ?? '')).join('\n').trim();
    const shortened = partsOf(step).some((part) => part.truncated === true);
    const label = kind === 'synthetic' ? t('sessions.kindSynthetic') : kind === 'system' ? t('sessions.kindSystem') : t('sessions.kindSkill');
    return <CollapsedNote label={label} body={body} shortened={shortened} stateKey={stateKey} t={t} />;
  }
  if (kind === 'shell') {
    return <ShellRow step={step} stateKey={stateKey} t={t} />;
  }
  if (kind === 'compaction') {
    return <CompactionRow step={step} stateKey={stateKey} t={t} />;
  }
  return <Text size="xs" c="dimmed">{t('sessions.messageUnknown')}</Text>;
}

/** The outcome of a finished turn. A failure or interruption is prominent; a runtime error message is shown under it. */
function IdleLine({ step, t }: { step: Dict; t: TFunction }) {
  const outcome = typeof step.outcome === 'string' ? step.outcome : '';
  const failed = outcome === 'failed' || outcome === 'interrupted' || asDict(step.error) !== null;
  // The same words as the session header (StatusBadge's session table). Only a reported outcome is named: an unknown or
  // missing one is "Not reported", never "Succeeded".
  const label = outcome === 'failed' ? t('sessions.outcomeFailed')
    : outcome === 'interrupted' ? t('sessions.outcomeInterrupted')
      : outcome === 'succeeded' ? t('sessions.outcomeSucceeded') : t('sessions.notReported');
  return (
    <div>
      <Text size="sm" c={failed ? 'red' : 'dimmed'} fw={failed ? 600 : 400}>{label}</Text>
      <ErrorLine error={step.error} t={t} />
    </div>
  );
}
