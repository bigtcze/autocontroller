import { asDict, text, type Dict } from '../../api/readers';

/**
 * Turns of the transcript. A turn starts at a user message (or at the first message, when none is a user message) and
 * holds everything after it until the next user message, in order. Switches are dropped, as the spec says.
 */
export type Turn = {
  key: string;
  user: Dict | null;
  /** Assistant, shell, compaction, idle and other messages of the turn, in order. */
  steps: Dict[];
};

export function turnsOf(items: Dict[]): Turn[] {
  const turns: Turn[] = [];
  let current: Turn | null = null;
  for (const item of items) {
    const kind = text(item.type);
    if (kind === 'agent-switched' || kind === 'model-switched' || kind === 'location-switched') {
      continue;
    }
    if (kind === 'user') {
      current = { key: String(item.id ?? `turn-${turns.length}`), user: item, steps: [] };
      turns.push(current);
      continue;
    }
    if (current === null) {
      current = { key: `turn-${turns.length}`, user: null, steps: [] };
      turns.push(current);
    }
    current.steps.push(item);
  }
  return turns;
}

/** The parts of a message (an empty list when the message has none). */
export function partsOf(message: Dict): Dict[] {
  return Array.isArray(message.content)
    ? message.content.map((part) => asDict(part)).filter((part): part is Dict => part !== null)
    : [];
}
