import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { Box, Button, Group, Stack } from '@mantine/core';
import { useIsMutating, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { errorText } from '../api/errors';
import {
  adoptRunningApply, applyView, clearCoveredSave, engramObservation, establishCover, latchSettled, recordKey,
  restartRelevant, settleApply, settledRecordKey, startupView, useApplyIntent,
} from '../api/applyState';
import { LIVE_POLL_MS, POLL_MS, useApply, useEngram, useSession, useStatus } from '../api/queries';
import { Notice, type NoticeTone } from './Notice';

const CoverContext = createContext<(covered: boolean) => void>(() => undefined);

/**
 * Hosts the layout's one Apply bar. While a full-screen surface covers the layout (see useApplyCover), the bar is not
 * rendered here, so the surface's own ApplyBar is the only Apply control on screen.
 */
export function ApplyBarHost({ children }: { children: ReactNode }) {
  const [covered, setCovered] = useState(false);
  return (
    <CoverContext.Provider value={setCovered}>
      {covered ? null : <ApplyBar />}
      {children}
    </CoverContext.Provider>
  );
}

/** Reports that this component's full-screen surface is open, so the layout bar steps aside for it. */
export function useApplyCover(covered: boolean) {
  const setCovered = useContext(CoverContext);
  useEffect(() => {
    setCovered(covered);
    return () => setCovered(false);
  }, [covered, setCovered]);
}

type Action = 'apply' | 'reread' | null;
type Shown = { tone: NoticeTone; text: string; action: Action; label?: string };

/**
 * The one Apply action for the whole console. It applies ALL pending changes (config, roles, providers) by stopping the
 * controller at once, with no drain, and shows progress and the actual outcome from the status snapshot. Nothing about success is latched from
 * an earlier read: a missing or failed status read is never success.
 */
export function ApplyBar({ stickyTop = 52 }: { stickyTop?: number }) {
  // The layout bar sticks under the 52 px app header. A surface with its own scrolling body (the narrow drawer) passes
  // 0, so the bar sticks at the top of its body, directly under the drawer's header.
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const csrfToken = useSession().data?.csrf_token ?? null;
  const intent = useApplyIntent();
  // The pending state is shared through the mutation cache, so a surface that mounts during an apply shows it too. Poll
  // cadence follows it (not the launch flag), so a failed or no-outcome apply does not fast-poll forever.
  const launching = useIsMutating({ mutationKey: ['apply'] }) > 0;
  const status = useStatus({
    refetchInterval: (data) => (restartRelevant(data, launching, intent.settled) ? LIVE_POLL_MS : POLL_MS),
  });
  // Engram is read only while a restart is relevant (see restartRelevant), so an idle page does not read it from here.
  const engram = useEngram({ enabled: restartRelevant(status.data, launching, intent.settled) });
  const apply = useApply(csrfToken);
  const resetApply = apply.reset;
  const [outcome, setOutcome] = useState<{ tone: NoticeTone; text: string } | null>(null);

  const snapshot = status.isError ? undefined : status.data;
  const view = applyView(snapshot, intent);
  // Engram is judged only from a current answer. A read that has not answered, or that failed (its retained data is not
  // current), is unknown: `isSuccess` is false in both cases.
  const engramState = engramObservation(engram);
  const doneMessage = view.kind === 'done' ? view.message : null;

  // An apply this session did not launch (a reload, the CLI, or another tab) is in progress: adopt it, so its outcome
  // is shown and its data refreshed when it finishes. It reads as running while the unit runs, or as interrupted when
  // the record says applying and the unit is inactive (a CLI run). Only the `applying` record is adopted (see
  // adoptRunningApply).
  const adoptable = (view.kind === 'running' || view.kind === 'interrupted') && !intent.launched && snapshot !== undefined;
  useEffect(() => {
    if (adoptable && snapshot !== undefined) {
      adoptRunningApply(queryClient, snapshot);
    }
  }, [adoptable, snapshot, queryClient]);

  // The save cover is taken only from a snapshot whose read started after the latest save, while no apply runs.
  useEffect(() => {
    if (snapshot !== undefined) {
      establishCover(queryClient, snapshot, launching);
    }
  }, [snapshot, queryClient, intent, launching]);

  // A finished apply that began after the save clears the prompt, whether this tab launched it or not.
  useEffect(() => {
    if (snapshot !== undefined) {
      clearCoveredSave(queryClient, snapshot);
    }
  }, [snapshot, queryClient, intent]);

  // A refused launch's error is stale once the status shows nothing to apply, an apply in progress, or a finished one.
  // Other views, including an interrupted one (a CLI apply reads that way), keep it beside their own line.
  const refusalStale = view.kind === 'idle' || view.kind === 'running' || view.kind === 'done';
  useEffect(() => {
    if (refusalStale && apply.isError) {
      resetApply();
    }
  }, [refusalStale, apply.isError, resetApply]);

  // A finished apply: refresh every query it can change, then stop comparing against its baseline.
  useEffect(() => {
    if (doneMessage !== null) {
      settleApply(queryClient);
      setOutcome({ tone: 'ok', text: `${t('apply.done')} ${doneMessage}` });
      void queryClient.invalidateQueries();
    }
  }, [doneMessage, queryClient, t]);

  // Services that were not ready after an Apply are ready now, or the wait ended (a recovery, or the record aged out):
  // refresh every query, so the views that were waiting load by themselves, without a Retry or a reload.
  const startup = startupView(snapshot, engramState, intent.settled);
  const waiting = startup.kind === 'starting';
  const wasWaiting = useRef(false);
  useEffect(() => {
    if (waiting) {
      wasWaiting.current = true;
    } else if (wasWaiting.current) {
      wasWaiting.current = false;
      void queryClient.invalidateQueries();
    }
  }, [waiting, queryClient]);
  // The applied record whose services are all ready is latched for this session: it never waits or polls again.
  const settledKey = settledRecordKey(snapshot, engramState);
  useEffect(() => {
    if (settledKey !== null && settledKey !== intent.settled) {
      latchSettled(queryClient, settledKey);
    }
  }, [settledKey, intent.settled, queryClient]);

  // A "done" line is for the apply just finished. Once another prompt or problem is shown it is cleared, so it cannot
  // come back later. `idle` keeps it: the settled view after a success is idle by design.
  useEffect(() => {
    if (outcome !== null && view.kind !== 'done' && view.kind !== 'idle') {
      setOutcome(null);
    }
  }, [view.kind, outcome]);

  if (status.isPending) {
    return null;
  }

  const busy = launching || view.kind === 'running';
  // The baseline is the snapshot the operator acted on. Without one (a failed read), Apply is not offered.
  const launch = () => {
    if (snapshot === undefined || busy) {
      return;
    }
    setOutcome(null);
    // The hook records the baseline and the save sequence this click was made under, and keeps the mutation pending
    // until a fresh status snapshot is in.
    apply.mutate({ baseline: recordKey(snapshot), seq: intent.seq });
  };

  const names = startup.kind === 'starting' || startup.kind === 'notReady' || startup.kind === 'failed'
    ? startup.notReady.map((service) => t(`apply.service.${service}`)).join(', ') : '';
  // The one line, in priority order: an unreadable status, the restart phases (a failed service, services still
  // starting, services not ready once the wait ended), then this tab's own apply state, then the saved-change prompt.
  let shown: Shown | null = null;
  if (status.isError) {
    shown = { tone: 'warn', text: t('apply.unknown'), action: 'reread' };
  } else if (startup.kind === 'failed') {
    shown = { tone: 'error', text: t('apply.startFailed', { services: names, detail: startup.detail }), action: 'apply', label: t('apply.retry') };
  } else if (startup.kind === 'starting') {
    shown = { tone: 'info', text: t('apply.starting', { services: names }), action: null };
  } else if (startup.kind === 'notReady' && view.kind !== 'needed') {
    // Neutral: it does not say the Apply caused the problem. A saved change still offers Apply (below).
    shown = { tone: 'warn', text: t('apply.notReady', { services: names }), action: 'reread' };
  } else if (busy) {
    shown = { tone: 'info', text: t('apply.running'), action: null };
  } else if (view.kind === 'needed') {
    shown = { tone: 'warn', text: t('apply.needed'), action: 'apply', label: t('apply.button') };
  } else if (view.kind === 'failed') {
    shown = { tone: 'error', text: t('apply.failed', { detail: view.message }), action: 'apply', label: t('apply.retry') };
  } else if (view.kind === 'noOutcome') {
    shown = { tone: 'warn', text: t('apply.noOutcome'), action: 'apply', label: t('apply.retry') };
  } else if (view.kind === 'interrupted') {
    shown = { tone: 'warn', text: t('apply.interrupted'), action: 'apply', label: t('apply.button') };
  } else if (view.kind === 'unknown') {
    shown = { tone: 'warn', text: t('apply.unknown'), action: 'reread' };
  }

  if (shown === null && outcome === null && !apply.isError) {
    return null;
  }

  return (
    <Box pos="sticky" top={stickyTop} bg="var(--mantine-color-body)" style={{ zIndex: 20 }}>
      <Stack gap="xs" pb="sm">
        {outcome !== null && shown === null ? <Notice tone={outcome.tone}>{outcome.text}</Notice> : null}
        {shown !== null ? <Notice tone={shown.tone}>{shown.text}</Notice> : null}
        {apply.isError ? <Notice tone="error">{errorText(apply.error, t)}</Notice> : null}
        {shown?.action === 'apply' || (apply.isError && shown === null) ? (
          <Group>
            <Button size="xs" disabled={snapshot === undefined} onClick={launch}>
              {shown?.label ?? t('apply.retry')}
            </Button>
          </Group>
        ) : null}
        {shown?.action === 'reread' ? (
          <Group>
            <Button size="xs" variant="default" onClick={() => void Promise.all([status.refetch(), engram.refetch()])}>{t('apply.reread')}</Button>
          </Group>
        ) : null}
      </Stack>
    </Box>
  );
}
