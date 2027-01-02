import { createContext, useContext } from 'react';

/**
 * Per-session conversation state shared by its rows: which rows are open, keyed by a stable id (a tool call id, or a
 * message id and part index), and the session directory that file paths are shown relative to. The conversation holds
 * this state, not the rows, so an expansion survives a row remounting (an older page or a new turn above it).
 */
export type ConversationState = {
  open: ReadonlySet<string>;
  toggle: (key: string) => void;
  directory: string | null;
};

export const ConversationContext = createContext<ConversationState>({
  open: new Set(),
  toggle: () => undefined,
  directory: null,
});

/** Whether the row with this stable key is open, and a function that toggles it. */
export function useOpen(key: string): [boolean, () => void] {
  const { open, toggle } = useContext(ConversationContext);
  return [open.has(key), () => toggle(key)];
}

/**
 * A path shown relative to the session directory when it lies inside it; any other path is shown unchanged. The
 * directory itself (which leaves an empty relative path) is shown as its full path, so a label never renders empty.
 */
export function relativePath(path: string, directory: string | null): string {
  if (!directory) {
    return path;
  }
  const base = directory.endsWith('/') ? directory : `${directory}/`;
  if (!path.startsWith(base)) {
    return path;
  }
  const relative = path.slice(base.length);
  return relative === '' ? path : relative;
}
