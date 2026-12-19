import { describe, expect, it } from 'vitest';
import { changedFields, PROJECT_FIELDS, RELEASE_FIELDS, type FieldSpec, type FormValues } from './settingsFields';

describe('changedFields clearing semantics', () => {
  const fields: FieldSpec[] = [...PROJECT_FIELDS, ...RELEASE_FIELDS];
  const initial: FormValues = {
    enabled: true, base_branch: 'main', required_check: 'ci', release_enabled: true,
    release_workflow: 'release.yml', release_strategy: 'tag_workflow',
  };

  it('sends null for an emptied text field, so the PATCH merge removes the key', () => {
    const values = { ...initial, required_check: '' };
    expect(changedFields(fields, values, initial)).toEqual({ required_check: null });
  });

  it('sends null for an emptied list field, so the default applies instead of a refused empty list', () => {
    const listField: FieldSpec = { id: 'web_trusted_proxies', path: ['web', 'trusted_proxies'], kind: 'list', fallback: [] };
    const start: FormValues = { web_trusted_proxies: '10.0.0.1' };
    const values: FormValues = { web_trusted_proxies: '' };
    expect(changedFields([listField], values, start)).toEqual({ web: { trusted_proxies: null } });
  });
});
