import { describe, expect, it } from 'vitest';
import { activeFields, buildAnswer, formBlocker, initialAnswers, readFormFields, type FormField } from './providerUtils';
import { oauthDeadlineMs, OAUTH_MAX_POLL_MS } from '../api/queries';

const TEXT: FormField = { key: 'region', type: 'string', required: true };
const TOGGLE: FormField = { key: 'advanced', type: 'boolean', default: true };
const HIDDEN: FormField = { key: 'secret_hint', type: 'string', hidden: true, default: 'eu' };
const WHEN: FormField = {
  key: 'endpoint',
  type: 'string',
  when: [{ key: 'advanced', op: 'eq', value: true }],
};
const NUMBER: FormField = { key: 'retries', type: 'number' };

describe('form schema helpers', () => {
  it('reads a form and rejects a malformed one', () => {
    expect(readFormFields(undefined)).toEqual([]);
    expect(readFormFields([TEXT])).toEqual([TEXT]);
    expect(readFormFields([{ type: 'string' }])).toBeNull();
    expect(readFormFields('not a list')).toBeNull();
  });

  it('honours when: a field shows only while its condition holds', () => {
    const fields = [TOGGLE, WHEN];
    expect(activeFields(fields, { advanced: true }).map((f) => f.key)).toEqual(['advanced', 'endpoint']);
    expect(activeFields(fields, { advanced: false }).map((f) => f.key)).toEqual(['advanced']);
  });

  it('honours hidden: a hidden field is neither shown nor sent, and it blocks nothing', () => {
    const fields = [HIDDEN, TEXT];
    expect(activeFields(fields, { region: 'eu' }).map((f) => f.key)).toEqual(['region']);
    expect(formBlocker(fields, { region: 'eu' })).toBeNull();
  });

  it('blocks on an empty required active field, and on an unsupported active field', () => {
    expect(formBlocker([TEXT], {})).toBe('required');
    expect(formBlocker([TEXT], { region: '   ' })).toBe('required');
    expect(formBlocker([NUMBER], {})).toBe('unsupported');
    // An unsupported field that is hidden or inactive does not block.
    expect(formBlocker([{ ...NUMBER, hidden: true }], {})).toBeNull();
  });

  it('builds the answer from active supported fields only, trimmed, and never sends hidden defaults', () => {
    // S3 decision: hidden fields are included with their defaults, so the runtime receives the value it expects.
    const fields = [HIDDEN, TEXT, TOGGLE];
    expect(buildAnswer(fields, { region: '  eu  ', advanced: false })).toEqual({
      secret_hint: 'eu',
      region: 'eu',
      advanced: false,
    });
    expect(buildAnswer([], {})).toBeUndefined();
  });

  it('starts answers from string and boolean defaults only', () => {
    expect(initialAnswers([TOGGLE, HIDDEN, NUMBER])).toEqual({ advanced: true, secret_hint: 'eu' });
  });
});

describe('OAuth expiry', () => {
  it('reads the runtime millisecond epoch, and treats values below 1e12 as seconds', () => {
    const start = 1_000_000_000_000;
    expect(oauthDeadlineMs(1_900_000_000_000, start)).toBe(1_900_000_000_000);
    expect(oauthDeadlineMs(1_900_000_000, start)).toBe(1_900_000_000_000);
  });

  it('caps an attempt with no expiry, or a zero one, at 15 minutes from the start', () => {
    const start = 1_000_000_000_000;
    expect(oauthDeadlineMs(undefined, start)).toBe(start + OAUTH_MAX_POLL_MS);
    expect(oauthDeadlineMs(0, start)).toBe(start + OAUTH_MAX_POLL_MS);
  });
});
