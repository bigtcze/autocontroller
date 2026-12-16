import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { JsonEditor } from './JsonEditor';
import { renderApp } from '../test/render';
import type { JsonSchema } from './jsonSchema';
import { en } from '../i18n/en';

// Expected text comes from the English catalog, so the test follows translations rather than validator prose.
const translated = (key: 'invalidValue', values: { path: string; message: string }) =>
  en.json[key].replace('{{path}}', values.path).replace('{{message}}', values.message);

const SCHEMA: JsonSchema = {
  type: 'object',
  required: ['port'],
  additionalProperties: false,
  properties: { port: { type: 'integer', minimum: 1, maximum: 65535 } },
};

describe('JsonEditor', () => {
  it('shows the field error for schema-invalid initial text on first render', () => {
    renderApp(<JsonEditor label="Config" initialText='{"port": 70000}' schema={SCHEMA} />);
    expect(screen.getByText(translated('invalidValue', { path: '/port', message: en.json.problem.maximum.replace('{{limit}}', '65535') }))).toBeTruthy();
  });

  it('reports syntax and schema errors and reports only valid values', async () => {
    const onValid = vi.fn();
    renderApp(<JsonEditor label="Config" initialText='{"port": 8790}' schema={SCHEMA} onValidChange={onValid} />);
    const box = screen.getByLabelText('Config');
    expect(screen.getByText('Valid JSON.')).toBeTruthy();
    expect(onValid).not.toHaveBeenCalled();

    await userEvent.clear(box);
    await userEvent.click(box);
    await userEvent.paste('{"port": 70000, "extra": 1}');
    expect(await screen.findByText(translated('invalidValue', { path: '/port', message: en.json.problem.maximum.replace('{{limit}}', '65535') }))).toBeTruthy();
    expect(screen.getByText(translated('invalidValue', { path: '/extra', message: en.json.problem.additionalProperty }))).toBeTruthy();
    expect(onValid).not.toHaveBeenCalled();

    await userEvent.clear(box);
    await userEvent.click(box);
    await userEvent.paste('{"port": ');
    expect(await screen.findByText(/^Invalid JSON: /)).toBeTruthy();
  });
});
