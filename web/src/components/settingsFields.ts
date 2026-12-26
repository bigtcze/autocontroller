import type { Translations } from '../i18n/en';

/**
 * Field specs for the friendly settings forms. Each spec names its path inside the object it belongs to (the config
 * root, the web object or one project entry). Defaults follow docs/CONFIGURATION.md and apply only where the key is
 * absent. Form values are primitives (text, number, boolean); lists are comma-separated text until saved.
 */
export type FieldId = keyof Translations['settings']['fields'];
export type FieldKind = 'text' | 'number' | 'bool' | 'select' | 'list' | 'readonly';
export type FieldSpec = {
  id: FieldId;
  path: string[];
  kind: FieldKind;
  fallback?: unknown;
  options?: string[];
  min?: number;
  max?: number;
  /** Cannot be cleared: an empty value is a client-side error and nothing is sent (a removed web.bind widens the bind). */
  required?: boolean;
};
export type FormValues = Record<string, string | number | boolean>;

export const GLOBAL_FIELDS: FieldSpec[] = [
  { id: 'agent', path: ['agent'], kind: 'text', fallback: 'orchestrator' },
  { id: 'poll_seconds', path: ['poll_seconds'], kind: 'number', fallback: 300, min: 1 },
  { id: 'post_cycle_seconds', path: ['post_cycle_seconds'], kind: 'number', fallback: 15, min: 0 },
  { id: 'ci_poll_seconds', path: ['ci_poll_seconds'], kind: 'number', fallback: 90, min: 0 },
  { id: 'log_keep_days', path: ['log_keep_days'], kind: 'number', fallback: 30, min: 0 },
  { id: 'log_keep_count', path: ['log_keep_count'], kind: 'number', fallback: 200, min: 0 },
  { id: 'log_max_bytes', path: ['log_max_bytes'], kind: 'number', fallback: 2147483648, min: 0 },
  { id: 'cycle_timeout_seconds', path: ['cycle_timeout_seconds'], kind: 'number', fallback: 14400, min: 1 },
  { id: 'selection_timeout_seconds', path: ['selection_timeout_seconds'], kind: 'number', fallback: 900, min: 1 },
  { id: 'drain_timeout_seconds', path: ['drain_timeout_seconds'], kind: 'number', fallback: 600, min: 1 },
  { id: 'retry_max_seconds', path: ['retry_max_seconds'], kind: 'number', fallback: 14400, min: 1 },
  { id: 'release_decision_model', path: ['release_decision_model'], kind: 'text' },
  { id: 'release_decision_timeout_seconds', path: ['release_decision_timeout_seconds'], kind: 'number', fallback: 300, min: 30, max: 3600 },
  { id: 'standard_upgrades', path: ['standard_upgrades'], kind: 'bool', fallback: false },
  { id: 'update_repository', path: ['update_repository'], kind: 'text', fallback: 'bigtcze/autocontroller' },
];

export const WEB_FIELDS: FieldSpec[] = [
  { id: 'web_bind', path: ['web', 'bind'], kind: 'text', fallback: '0.0.0.0', required: true },
  { id: 'web_port', path: ['web', 'port'], kind: 'number', fallback: 8790, min: 1, max: 65535, required: true },
  { id: 'web_trusted_proxies', path: ['web', 'trusted_proxies'], kind: 'list', fallback: [] },
];

export const IDENTITY_FIELDS: FieldSpec[] = [
  { id: 'name', path: ['name'], kind: 'readonly' },
  { id: 'repo', path: ['repo'], kind: 'readonly' },
  { id: 'directory', path: ['directory'], kind: 'readonly' },
  { id: 'project_owner', path: ['project_owner'], kind: 'readonly' },
  { id: 'project_number', path: ['project_number'], kind: 'readonly' },
  { id: 'bootstrap_issue', path: ['bootstrap_issue'], kind: 'readonly', fallback: 0 },
  { id: 'standard_version', path: ['standard_version'], kind: 'readonly' },
  { id: 'legacy_pending_markers', path: ['legacy_pending_markers'], kind: 'list', fallback: [] },
];

export const PROJECT_FIELDS: FieldSpec[] = [
  { id: 'enabled', path: ['enabled'], kind: 'bool', fallback: true },
  { id: 'base_branch', path: ['base_branch'], kind: 'text', fallback: 'main' },
  { id: 'required_check', path: ['required_check'], kind: 'text', fallback: 'required' },
  { id: 'required_workflow', path: ['required_workflow'], kind: 'text', fallback: 'required.yml' },
  { id: 'merge_method', path: ['merge_method'], kind: 'select', fallback: 'squash', options: ['squash', 'merge', 'rebase'] },
  { id: 'conflicting_services', path: ['conflicting_services'], kind: 'list', fallback: [] },
];

export const RELEASE_FIELDS: FieldSpec[] = [
  { id: 'release_enabled', path: ['release', 'enabled'], kind: 'bool', fallback: true },
  { id: 'release_workflow', path: ['release', 'workflow'], kind: 'text', fallback: 'release.yml' },
  { id: 'release_strategy', path: ['release', 'strategy'], kind: 'readonly', fallback: 'tag_workflow' },
  { id: 'release_target_version', path: ['release', 'target_version'], kind: 'text' },
  { id: 'release_maintenance_days', path: ['release', 'maintenance_days'], kind: 'number', fallback: 14, min: 1, max: 1000 },
  { id: 'release_maintenance_min_renovate_prs', path: ['release', 'maintenance_min_renovate_prs'], kind: 'number', fallback: 3, min: 1, max: 1000 },
  { id: 'release_required_assets', path: ['release', 'required_assets'], kind: 'list', fallback: [] },
  { id: 'release_blocker_label', path: ['release', 'blocker_label'], kind: 'text', fallback: 'release-blocker' },
  { id: 'release_qualification_workflow', path: ['release', 'qualification_workflow'], kind: 'text' },
  { id: 'release_qualification_jobs', path: ['release', 'qualification_jobs'], kind: 'list', fallback: [] },
];

export function readPath(source: unknown, path: string[]): unknown {
  return path.reduce<unknown>((node, key) => (node && typeof node === 'object' ? (node as Record<string, unknown>)[key] : undefined), source);
}

/** The form value of one field: the stored value, else the documented default, as a primitive. */
export function formValue(field: FieldSpec, source: unknown): string | number | boolean {
  const raw = readPath(source, field.path) ?? field.fallback;
  if (field.kind === 'bool') {
    return raw !== false;
  }
  if (field.kind === 'list') {
    return Array.isArray(raw) ? raw.map(String).join(', ') : '';
  }
  if (field.kind === 'number') {
    return typeof raw === 'number' ? raw : '';
  }
  return raw === null || raw === undefined ? '' : String(raw);
}

export function initialValues(fields: FieldSpec[], source: unknown): FormValues {
  return Object.fromEntries(fields.map((field) => [field.id, formValue(field, source)]));
}

/**
 * The JSON value a changed field sends. An emptied text, number or list field sends null, which the PATCH merge treats
 * as "delete this key" so the controller default applies (docs/WEB.md); an empty list is refused for some keys, such as
 * release.qualification_jobs.
 */
function jsonValue(field: FieldSpec, value: string | number | boolean): unknown {
  if (field.kind === 'bool') {
    return value;
  }
  if (field.kind === 'list') {
    const items = String(value).split(',').map((item) => item.trim()).filter((item) => item !== '');
    // A web.* key is never cleared (the server refuses it); its documented default is the empty list.
    return items.length > 0 || field.path[0] === 'web' ? items : null;
  }
  if (field.kind === 'number') {
    return value === '' ? null : Number(value);
  }
  return value === '' ? null : value;
}

/** The required fields the user emptied. A non-empty list means the form must not save (nothing is sent). */
export function emptyRequired(fields: FieldSpec[], values: FormValues): FieldSpec[] {
  return fields.filter((field) => field.required && values[field.id] === '');
}

/**
 * The nested PATCH object with only the fields the user changed. Unchanged fields are never sent, so an edit cannot
 * overwrite a value the user did not touch. Read-only fields are never sent.
 */
export function changedFields(fields: FieldSpec[], values: FormValues, initial: FormValues): Record<string, unknown> {
  const changes: Record<string, unknown> = {};
  for (const field of fields) {
    if (field.kind === 'readonly' || values[field.id] === initial[field.id]) {
      continue;
    }
    // A required field is never cleared: the form refuses it first (see emptyRequired), so nothing is sent for it.
    if (field.required && values[field.id] === '') {
      continue;
    }
    let node = changes;
    field.path.slice(0, -1).forEach((key) => {
      node[key] = (node[key] ?? {}) as Record<string, unknown>;
      node = node[key] as Record<string, unknown>;
    });
    node[field.path[field.path.length - 1]] = jsonValue(field, values[field.id]);
  }
  return changes;
}
