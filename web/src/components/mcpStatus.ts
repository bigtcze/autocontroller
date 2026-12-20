/** The servers a fresh install ships with (managed_runtime.DEFAULT_MCP_SERVERS). They get the Default badge. */
export const DEFAULT_SERVERS: ReadonlySet<string> = new Set(['exa', 'context7', 'gh_grep']);

/** The runtime's status value of one server, or 'unknown' when the status object has no string value. */
export function statusValue(status: Record<string, unknown> | null | undefined): string {
  return typeof status?.status === 'string' ? status.status : 'unknown';
}
