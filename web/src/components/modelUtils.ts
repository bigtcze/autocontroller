import type { CatalogModel, Provider } from '../api/client';
import { isConnected } from './providerUtils';

/**
 * The providers whose models are offered: configured in the managed config, or connected (a usable connection such as
 * an API key stored for a known provider, which has no managed entry). The one rule used by the Models page and by the
 * AI Agents model choice.
 */
export function isOfferedProvider(provider: Provider): boolean {
  return provider.configured || isConnected(provider);
}

/** The catalog rows of offered providers only. A row of any other provider is never offered for selection. */
export function scopedModels(models: CatalogModel[], providers: Provider[]): CatalogModel[] {
  const offered = new Set(providers.filter(isOfferedProvider).map((p) => p.id));
  return models.filter((model) => offered.has(model.provider));
}

/** The catalog reference a role stores: 'provider/model'. Both parts come from the catalog row. */
export function catalogRef(model: CatalogModel): string {
  return `${model.provider}/${model.id}`;
}

/** Searchable Select groups: one group per provider, each option value is the catalog reference. */
export function modelOptions(models: CatalogModel[]) {
  const groups = new Map<string, { value: string; label: string }[]>();
  for (const model of models) {
    const group = groups.get(model.provider) ?? [];
    group.push({ value: catalogRef(model), label: model.name || model.id });
    groups.set(model.provider, group);
  }
  return [...groups.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([group, items]) => ({ group, items }));
}

/** Shown in place of any value the runtime did not report. Never a guessed default. */
export function displayValue(value: unknown, unknownLabel: string): string {
  if (value === null || value === undefined || value === '') {
    return unknownLabel;
  }
  return typeof value === 'number' ? value.toLocaleString() : String(value);
}

/** Input or output modalities as text. An empty or unknown list is the unknown label. */
export function formatModalities(value: unknown, unknownLabel: string): string {
  return Array.isArray(value) && value.length > 0 ? value.join(', ') : unknownLabel;
}

/** A boolean capability: true or false when reported, the unknown label otherwise. */
export function formatFlag(value: unknown, labels: { yes: string; no: string; unknown: string }): string {
  if (value === true) {
    return labels.yes;
  }
  if (value === false) {
    return labels.no;
  }
  return labels.unknown;
}

/** Newest refresh time across the catalog. refreshed_at is in seconds (Unix epoch) from the backend. */
export function lastRefreshedAt(models: CatalogModel[]): Date | null {
  const times = models.map((m) => m.refreshed_at).filter((t): t is number => typeof t === 'number');
  return times.length === 0 ? null : new Date(Math.max(...times) * 1000);
}

/** Case-insensitive match on the model id and name. */
export function matchesModel(model: CatalogModel, query: string): boolean {
  const needle = query.trim().toLowerCase();
  return needle === '' || model.id.toLowerCase().includes(needle) || model.name.toLowerCase().includes(needle);
}
