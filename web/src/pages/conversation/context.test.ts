import { describe, expect, it } from 'vitest';
import { relativePath } from './context';

describe('relativePath', () => {
  it('shows a path inside the session directory relative to it', () => {
    expect(relativePath('/home/example/work/src/a.ts', '/home/example/work')).toBe('src/a.ts');
    expect(relativePath('/home/example/work/src/a.ts', '/home/example/work/')).toBe('src/a.ts');
  });

  it('does not strip a sibling directory that only shares the prefix', () => {
    expect(relativePath('/home/example/work2/a.ts', '/home/example/work')).toBe('/home/example/work2/a.ts');
  });

  it('shows a path outside the directory unchanged, and any path when there is no directory', () => {
    expect(relativePath('/etc/hosts', '/home/example/work')).toBe('/etc/hosts');
    expect(relativePath('src/a.ts', null)).toBe('src/a.ts');
  });

  it('never yields an empty label: a path equal to the directory is shown in full, with or without a trailing slash', () => {
    expect(relativePath('/home/example/work', '/home/example/work')).toBe('/home/example/work');
    expect(relativePath('/home/example/work/', '/home/example/work')).toBe('/home/example/work/');
  });
});
