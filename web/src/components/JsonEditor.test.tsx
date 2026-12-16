import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { JsonEditor } from './JsonEditor';
import { renderApp } from '../test/render';
import type { JsonSchema } from './jsonSchema';

const SCHEMA: JsonSchema = {
  type: 'object',
  required: ['port'],
  additionalProperties: false,
  properties: { port: { type: 'integer', minimum: 1, maximum: 65535 } },
};

describe('JsonEditor', () => {
  it('reports syntax and schema errors and reports only valid values', async () => {
    const onValid = vi.fn();
    renderApp(<JsonEditor label="Config" initialText='{"port": 8790}' schema={SCHEMA} onValidChange={onValid} />);
    const box = screen.getByLabelText('Config');
    expect(screen.getByText('Valid JSON.')).toBeTruthy();
    expect(onValid).not.toHaveBeenCalled();

    await userEvent.clear(box);
    await userEvent.click(box);
    await userEvent.paste('{"port": 70000, "extra": 1}');
    expect(await screen.findByText(/at \/port: must be at most 65535/)).toBeTruthy();
    expect(screen.getByText(/at \/extra: is not allowed here/)).toBeTruthy();
    expect(onValid).not.toHaveBeenCalled();

    await userEvent.clear(box);
    await userEvent.click(box);
    await userEvent.paste('{"port": ');
    expect(await screen.findByText(/Invalid JSON/)).toBeTruthy();
  });
});
