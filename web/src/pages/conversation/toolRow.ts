import { asDict, text, num, type Dict } from '../../api/readers';

/** The label key (an `sessions.tool*` key) and the one-line preview of a tool part, from its name and input. */
export type ToolSummary = { labelKey: string; preview: string | null };

const LABELS: Record<string, string> = {
  bash: 'toolShell', shell: 'toolShell', edit: 'toolEdit', write: 'toolWrite', read: 'toolRead', glob: 'toolGlob',
  grep: 'toolGrep', webfetch: 'toolWebfetch', task: 'toolSubagent', subagent: 'toolSubagent',
};

/** A meaningful preview for the row: the command, path, pattern, url or subagent description. Never the raw JSON. */
export function toolSummary(part: Dict): ToolSummary {
  const name = text(part.name) ?? '';
  const input = asDict(part.input) ?? {};
  const labelKey = LABELS[name.toLowerCase()] ?? 'toolOther';
  const pick = (...keys: string[]) => {
    for (const key of keys) {
      const value = text(input[key]);
      if (value !== null) {
        return value;
      }
    }
    return null;
  };
  const preview = labelKey === 'toolSubagent'
    ? pick('description', 'prompt')
    : pick('command', 'filePath', 'file_path', 'path', 'pattern', 'url', 'query', 'description');
  return { labelKey, preview };
}

/** A failure is visible collapsed: the status is error, or the shell exited non-zero. */
export function toolFailed(part: Dict): boolean {
  const exit = num(part.exit);
  return part.status === 'error' || (exit !== null && exit !== 0);
}

/** The raw tool name when the label is a fallback, so an unknown tool still says what it was. */
export function toolFallbackName(part: Dict): string | null {
  const name = text(part.name);
  return name !== null && LABELS[name.toLowerCase()] === undefined ? name : null;
}
