import { describe, expect, it } from 'vitest';
import { parsePrice } from './modelForm';

describe('parsePrice', () => {
  it('accepts the decimal forms the server accepts as a JSON number', () => {
    expect(parsePrice('')).toBeNull();
    expect(parsePrice('   ')).toBeNull();
    expect(parsePrice('0')).toBe(0);
    expect(parsePrice(' 2.5 ')).toBe(2.5);
    expect(parsePrice('.5')).toBe(0.5);
    expect(parsePrice('1.')).toBe(1);
    expect(parsePrice('1e3')).toBe(1000);
    expect(parsePrice('1.5e-2')).toBe(0.015);
  });

  it('refuses what is not a finite non-negative decimal price', () => {
    for (const text of ['-1', '-0', '+1', '0x10', '0b11', '0o7', 'Infinity', 'NaN', '1_000', '1e400', 'abc', '1.2.3', 'e5']) {
      expect(parsePrice(text), text).toBe('invalid');
    }
  });
});
