import { asDict, text, num, type Dict } from '../../api/readers';

/**
 * The label key (an `sessions.tool*` key), the one-line preview of a tool part, and whether the preview is a file path
 * (only a path is shown relative to the session directory; a command, pattern, url or description never is).
 */
export type ToolSummary = { labelKey: string; preview: string | null; pathPreview: boolean; agent: string | null };

/** The input keys that hold a file path. */
const PATH_KEYS = new Set(['filePath', 'file_path', 'path']);

const LABELS: Record<string, string> = {
  bash: 'toolShell', shell: 'toolShell', edit: 'toolEdit', write: 'toolWrite', read: 'toolRead', glob: 'toolGlob',
  grep: 'toolGrep', webfetch: 'toolWebfetch', task: 'toolSubagent', subagent: 'toolSubagent',
};

/** The label of a tool name, or null for a name with no label. Own keys only (a tool named `constructor` is unknown). */
function labelOf(name: string): string | null {
  const key = name.toLowerCase();
  return Object.hasOwn(LABELS, key) ? LABELS[key] : null;
}

/** A meaningful preview for the row: the command, path, pattern, url or subagent description. Never the raw JSON. */
export function toolSummary(part: Dict): ToolSummary {
  const name = text(part.name) ?? '';
  const input = asDict(part.input) ?? {};
  const labelKey = labelOf(name) ?? 'toolOther';
  let key: string | null = null;
  let value: string | null = null;
  for (const candidate of labelKey === 'toolSubagent'
    ? ['description', 'prompt']
    : ['command', 'filePath', 'file_path', 'path', 'pattern', 'url', 'query', 'description']) {
    const found = text(input[candidate]);
    if (found !== null) {
      key = candidate;
      value = found;
      break;
    }
  }
  // A subagent row is titled with the agent's own name (its `agent` input), when the input gives one.
  const agentName = labelKey === 'toolSubagent' ? text(input.agent)?.trim() : undefined;
  const agent = agentName ? agentName.charAt(0).toUpperCase() + agentName.slice(1) : null;
  return { labelKey, preview: value, pathPreview: key !== null && PATH_KEYS.has(key), agent };
}

/** A failure is visible collapsed: the status is error, or the shell exited non-zero. */
export function toolFailed(part: Dict): boolean {
  const exit = num(part.exit);
  return part.status === 'error' || (exit !== null && exit !== 0);
}

/** The raw tool name when the label is a fallback, so an unknown tool still says what it was. */
export function toolFallbackName(part: Dict): string | null {
  const name = text(part.name);
  return name !== null && labelOf(name) === null ? name : null;
}
