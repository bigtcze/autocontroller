import { describe, expect, it } from 'vitest';
import { changedFields, emptyRequired, GLOBAL_FIELDS, initialValues, PROJECT_FIELDS, RELEASE_FIELDS, WEB_FIELDS, type FieldSpec, type FormValues } from './settingsFields';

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

  it('sends nothing for an emptied web_bind and reports it as an empty required field', () => {
    const bindFields: FieldSpec[] = WEB_FIELDS.filter((field) => field.id === 'web_bind');
    const start: FormValues = { web_bind: '127.0.0.1' };
    const values: FormValues = { web_bind: '' };
    expect(changedFields(bindFields, values, start)).toEqual({});
    expect(emptyRequired(bindFields, values).map((field) => field.id)).toEqual(['web_bind']);
  });

  it('sends null for an emptied list field, so the default applies instead of a refused empty list', () => {
    const listField: FieldSpec = { id: 'conflicting_services', path: ['conflicting_services'], kind: 'list', fallback: [] };
    const start: FormValues = { conflicting_services: 'a.service' };
    const values: FormValues = { conflicting_services: '' };
    expect(changedFields([listField], values, start)).toEqual({ conflicting_services: null });
  });

  it('sends [] for an emptied web.trusted_proxies, because a web key is never cleared', () => {
    const listField: FieldSpec = { id: 'web_trusted_proxies', path: ['web', 'trusted_proxies'], kind: 'list', fallback: [] };
    const start: FormValues = { web_trusted_proxies: '10.0.0.1' };
    const values: FormValues = { web_trusted_proxies: '' };
    expect(changedFields([listField], values, start)).toEqual({ web: { trusted_proxies: [] } });
  });

  it('shows standard_upgrades as off when the key is absent and sends a real boolean', () => {
    const initial = initialValues(GLOBAL_FIELDS, {});
    expect(initial.standard_upgrades).toBe(false);
    expect(changedFields(GLOBAL_FIELDS, { ...initial, standard_upgrades: true }, initial)).toEqual({ standard_upgrades: true });
  });
});
