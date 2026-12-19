const GITHUB_PREFIX = 'https://github.com/';

/**
 * A server-supplied URL, safe to use as an `href`: returned only when it is an https link on github.com, else
 * undefined. Callers render plain text when it is undefined, so a `javascript:` or foreign URL never becomes a link.
 */
export function githubUrl(value: unknown): string | undefined {
  return typeof value === 'string' && value.startsWith(GITHUB_PREFIX) ? value : undefined;
}
