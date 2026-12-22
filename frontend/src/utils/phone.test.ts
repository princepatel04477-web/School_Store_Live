import { describe, expect, it } from 'vitest';
import { parseIndianPhone, sanitizePhoneInput } from './phone';

describe('Indian phone parsing', () => {
  it('accepts plain 10-digit Indian mobile numbers', () => {
    expect(parseIndianPhone('9876543210')).toEqual({
      digits: '9876543210',
      valid: true,
      formatted: '98765 43210',
      hasExtraDigits: false,
    });
  });

  it('normalizes +91, 91, 0091, leading 0, spaces, dashes, and parentheses', () => {
    expect(parseIndianPhone('+91 98765 43210').digits).toBe('9876543210');
    expect(parseIndianPhone('+91-98765-43210').valid).toBe(true);
    expect(parseIndianPhone('0091 (98765) 43210').digits).toBe('9876543210');
    expect(parseIndianPhone('09876543210').digits).toBe('9876543210');
    expect(parseIndianPhone('919876543210').valid).toBe(true);
  });

  it('does not silently truncate numbers with extra digits', () => {
    const parsed = parseIndianPhone('9876543210123');
    expect(parsed.valid).toBe(false);
    expect(parsed.hasExtraDigits).toBe(true);
    expect(parsed.digits).toBe('9876543210123');
  });

  it('rejects 10-digit numbers not starting with 6-9', () => {
    expect(parseIndianPhone('1234567890').valid).toBe(false);
    expect(parseIndianPhone('5876543210').valid).toBe(false);
  });

  it('strips non-phone characters while preserving formatting symbols', () => {
    expect(sanitizePhoneInput('+91 (98765) 43210 abc!')).toBe('+91 (98765) 43210 ');
  });
});
