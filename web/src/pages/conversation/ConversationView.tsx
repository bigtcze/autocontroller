import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ActionIcon, Button, Group, Text } from '@mantine/core';
import { ArrowDown, ChevronDown } from 'lucide-react';
import type { TFunction } from 'i18next';
import { Notice } from '../../components/Notice';
import { Markdown } from '../../components/markdown';
import type { Dict } from '../../api/readers';
import type { TranscriptSnapshot } from '../../api/transcript';
import { partsOf, turnsOf, type Turn } from './turns';
import { ToolRow, ReasoningRow } from './rows';
import classes from '../../theme/conversation.module.css';

/** Pixels from the bottom that still count as "at the bottom" (the view follows the latest activity there). */
export const FOLLOW_PX = 48;

export function atBottom(el: { scrollHeight: number; clientHeight: number; scrollTop: number }): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= FOLLOW_PX;
}

type Props = {
  snapshot: TranscriptSnapshot;
  onLoadEarlier: () => void;
  t: TFunction;
};

/**
 * The conversation: one page scroll (no nested scroll area per message), a centred column, turns with a right-aligned
 * prompt and the assistant's steps in order. The view opens at the latest activity and follows it while the reader is
 * at the bottom; when the reader scrolls up, the position is kept and a "Jump to latest" control appears.
 */
export function ConversationView({ snapshot, onLoadEarlier, t }: Props) {
  const items = snapshot.items as Dict[];
  const turns = turnsOf(items);
  const scrollRef = useRef<HTMLDivElement>(null);
  const following = useRef(true);
  const [behind, setBehind] = useState(false);

  // Keep the bottom in view on new content while following; a reader who scrolled up keeps their place.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && following.current) {
      el.scrollTop = el.scrollHeight;
    }
  });

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) {
      return;
    }
    const bottom = atBottom(el);
    following.current = bottom;
    setBehind(!bottom);
  };

  const jump = () => {
    const el = scrollRef.current;
    if (el) {
      following.current = true;
      setBehind(false);
      el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
    }
  };

  // Load earlier keeps the reader's place: the height added above is the scroll shift.
  const loadEarlier = () => {
    const el = scrollRef.current;
    const before = el ? el.scrollHeight : 0;
    following.current = false;
    onLoadEarlier();
    pendingAnchor.current = { el, before };
  };
  const pendingAnchor = useRef<{ el: HTMLDivElement | null; before: number } | null>(null);
  useEffect(() => {
    const anchor = pendingAnchor.current;
    if (anchor?.el && !snapshot.loadingOlder) {
      anchor.el.scrollTop += anchor.el.scrollHeight - anchor.before;
      pendingAnchor.current = null;
    }
  }, [snapshot.loadingOlder, snapshot.items]);

  return (
    <div className={classes.root} style={{ position: 'relative', flex: 1, minHeight: 0 }}>
      <div ref={scrollRef} onScroll={onScroll} role="log" aria-live="polite" aria-relevant="additions"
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
          {turns.map((turn) => <TurnView key={turn.key} turn={turn} t={t} />)}
        </div>
      </div>
      {behind ? (
        <ActionIcon radius="xl" variant="default" size="lg" className={classes.jump} aria-label={t('sessions.jumpToLatest')}
          onClick={jump} style={{ position: 'absolute', left: '50%', bottom: 12, transform: 'translateX(-50%)' }}>
          <ArrowDown size={16} aria-hidden="true" />
        </ActionIcon>
      ) : null}
    </div>
  );
}

function TurnView({ turn, t }: { turn: Turn; t: TFunction }) {
  return (
    <section className={classes.turn} aria-label={t('sessions.turn')}>
      {turn.user ? (
        <div className={classes.promptRow}>
          <div className={classes.prompt}>{partsOf(turn.user).map((part, index) => (
            <span key={index}>{String(part.text ?? '')}</span>
          ))}</div>
        </div>
      ) : null}
      <div className={classes.assistant}>
        {turn.steps.map((step, index) => <StepView key={String(step.id ?? index)} step={step} t={t} />)}
      </div>
    </section>
  );
}

function StepView({ step, t }: { step: Dict; t: TFunction }) {
  const kind = typeof step.type === 'string' ? step.type : null;
  if (kind === 'assistant') {
    return <>{partsOf(step).map((part, index) => <PartView key={`${String(step.id)}-${index}`} part={part} t={t} />)}</>;
  }
  if (kind === 'user') {
    return null;
  }
  return <OtherMessage step={step} t={t} />;
}

function PartView({ part, t }: { part: Dict; t: TFunction }) {
  if (part.type === 'text') {
    return (
      <div>
        <Markdown source={String(part.text ?? '')} />
        {part.truncated === true ? <Text size="xs" c="orange">{t('sessions.partTruncated')}</Text> : null}
      </div>
    );
  }
  if (part.type === 'reasoning') {
    return <ReasoningRow part={part} t={t} />;
  }
  if (part.type === 'tool') {
    return <ToolRow part={part} t={t} />;
  }
  return null;
}

/** A labelled row that hides its body until pressed: background results and system notes are collapsed by default. */
function CollapsedNote({ label, body }: { label: string; body: string }) {
  const [open, setOpen] = useState(false);
  if (body === '') {
    return <Text size="xs" c="dimmed">{label}</Text>;
  }
  return (
    <div>
      <Button variant="subtle" color="gray" size="compact-sm" justify="flex-start" aria-expanded={open}
        onClick={() => setOpen((value) => !value)} fullWidth={false}>
        <Text component="span" size="xs" c="dimmed">{label}</Text>
        <ChevronDown size={14} aria-hidden="true" style={{ transform: open ? 'rotate(180deg)' : undefined }} />
      </Button>
      {open ? <Markdown source={body} /> : null}
    </div>
  );
}

/** A compact row for a non-conversation message: shell, compaction, idle outcome and unknown types. */
function OtherMessage({ step, t }: { step: Dict; t: TFunction }) {
  const kind = step.type;
  if (kind === 'idle') {
    const outcome = typeof step.outcome === 'string' ? step.outcome : '';
    const failed = outcome === 'failed' || outcome === 'interrupted' || (step.error !== null && step.error !== undefined);
    const label = outcome === 'failed' ? t('sessions.outcomeFailed')
      : outcome === 'interrupted' ? t('sessions.outcomeInterrupted') : t('sessions.outcomeCompleted');
    return (
      <Text size="sm" c={failed ? 'red' : 'dimmed'} fw={failed ? 600 : 400}>
        {label}
      </Text>
    );
  }
  if (kind === 'synthetic' || kind === 'system' || kind === 'skill') {
    const body = partsOf(step).map((part) => String(part.text ?? '')).join('\n').trim();
    const label = kind === 'synthetic' ? t('sessions.kindSynthetic') : kind === 'system' ? t('sessions.kindSystem') : t('sessions.kindSkill');
    return <CollapsedNote label={label} body={body} />;
  }
  return <Text size="xs" c="dimmed">{t('sessions.messageUnknown')}</Text>;
}
