import type { ReactNode } from 'react';
import { Alert } from '@mantine/core';

export type NoticeTone = 'ok' | 'info' | 'warn' | 'error';

const COLOR: Record<NoticeTone, string> = { ok: 'green', info: 'blue', warn: 'orange', error: 'red' };

/**
 * One alert style for every provider outcome. Confirmations are announced as status, problems as alert. The text is
 * always shown, so no outcome depends on colour alone.
 */
export function Notice({ tone, children }: { tone: NoticeTone; children: ReactNode }) {
  const role = tone === 'ok' || tone === 'info' ? 'status' : 'alert';
  return <Alert color={COLOR[tone]} variant="light" role={role}>{children}</Alert>;
}
