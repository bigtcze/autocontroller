import { describe, expect, it } from 'vitest';
import { draftFromEntry, draftProblems, entryFromDraft, toggledEntry, stripToolPrefix, type McpDraft } from './mcpForm';

const REMOTE: McpDraft = {
  name: 'context7', type: 'remote', commandText: '', environment: [], url: 'https://mcp.context7.com/mcp',
  headers: [], useOauth: false, timeoutText: '', codemode: true, disabled: false, keyAction: 'keep', apiKey: '',
};

describe('context7 key header', () => {
  it('writes Authorization: Bearer <key> and keeps the other stored keys', () => {
    const draft: McpDraft = { ...REMOTE, keyAction: 'set', apiKey: ' c7-key ', headers: [{ key: 'X-Team', value: 'a' }] };
    const entry = entryFromDraft('context7', draft, { type: 'remote', url: REMOTE.url, protocol: 'auto' });
    expect(entry.headers).toEqual({ 'X-Team': 'a', Authorization: 'Bearer c7-key' });
    expect(entry.protocol).toBe('auto');
  });

  it('removes the header on remove, and keeps the stored placeholder when nothing was typed', () => {
    const stored = { type: 'remote', url: REMOTE.url, headers: { Authorization: '********' } };
    expect(entryFromDraft('context7', { ...REMOTE, keyAction: 'keep' }, stored).headers).toEqual({ Authorization: '********' });
    expect(entryFromDraft('context7', { ...REMOTE, keyAction: 'remove' }, stored).headers).toBeUndefined();
  });
});

describe('entry from the form', () => {
  it('keeps unknown keys, and turns off codemode and OAuth only when the form says so', () => {
    const stored = { type: 'remote', url: REMOTE.url, pool: true, oauth: { client_id: 'id' }, codemode: true };
    const entry = entryFromDraft('context7', { ...REMOTE, codemode: false, useOauth: true }, stored);
    expect(entry).toMatchObject({ pool: true, oauth: { client_id: 'id' }, codemode: false });
  });
});

describe('OAuth switch', () => {
  const stored = { type: 'remote', url: 'https://example.test/mcp' };

  it('starts on for a stored remote entry with no oauth key, and off only for oauth false', () => {
    expect(draftFromEntry('docs', stored).useOauth).toBe(true);
    expect(draftFromEntry('docs', { ...stored, oauth: false }).useOauth).toBe(false);
    expect(draftFromEntry('docs', { ...stored, oauth: { client_id: 'id' } }).useOauth).toBe(true);
    expect(draftFromEntry('docs', null).useOauth).toBe(true);
  });

  it('writes no oauth key when on and the stored entry has none, or stored false (runtime auto-detects)', () => {
    expect(entryFromDraft('docs', { ...REMOTE, useOauth: true }, stored)).not.toHaveProperty('oauth');
    expect(entryFromDraft('docs', { ...REMOTE, useOauth: true }, { ...stored, oauth: false })).not.toHaveProperty('oauth');
  });

  it('keeps a stored OAuth object when on, and writes false when off', () => {
    const object = { client_id: 'id' };
    expect(entryFromDraft('docs', { ...REMOTE, useOauth: true }, { ...stored, oauth: object }).oauth).toEqual(object);
    expect(entryFromDraft('docs', { ...REMOTE, useOauth: false }, { ...stored, oauth: object }).oauth).toBe(false);
    expect(entryFromDraft('docs', { ...REMOTE, useOauth: false }, stored).oauth).toBe(false);
  });
});

describe('new server name', () => {
  it('accepts an underscore name (gh_grep), refuses the reserved names and a leading underscore', () => {
    const named = (name: string) => draftProblems({ ...REMOTE, name, type: 'local', commandText: 'node' }, true);
    expect(named('gh_grep')).toEqual([]);
    expect(named('task')).toEqual(['task']);
    expect(named('ast_grep')).toEqual(['task']);
    expect(named('_leading')).toEqual(['name']);
  });
});

describe('toggle and tool names', () => {
  it('flips only disabled and leaves placeholders in place', () => {
    const shown = { type: 'remote', url: '********', headers: { 'x-api-key': '********' } };
    expect(toggledEntry(shown, true)).toEqual({ ...shown, disabled: true });
    expect(toggledEntry({ ...shown, disabled: true }, false)).toEqual(shown);
  });

  it('strips the runtime prefix, with non-name characters replaced as the runtime does', () => {
    expect(stripToolPrefix('exa_web_search', 'exa')).toBe('web_search');
    expect(stripToolPrefix('my_srv_list', 'my.srv')).toBe('list');
    expect(stripToolPrefix('other', 'exa')).toBe('other');
  });
});
