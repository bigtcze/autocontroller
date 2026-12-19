import type { QueryClient } from '@tanstack/react-query';
import type { TFunction } from 'i18next';
import { ApiError } from './client';
import { errorText } from './errors';
import { queryKeys } from './queries';

/**
 * The notice for a failed settings write. A 409 means the configuration changed elsewhere: the settings are reloaded
 * and the user reviews them again (the change is never replayed). Any other failure shows its mapped message.
 */
export function failureNotice(failure: unknown, queryClient: QueryClient, conflictText: string, t: TFunction): { tone: 'warn' | 'error'; text: string } {
  if (failure instanceof ApiError && failure.status === 409) {
    void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
    return { tone: 'warn', text: conflictText };
  }
  return { tone: 'error', text: errorText(failure, t) };
}
