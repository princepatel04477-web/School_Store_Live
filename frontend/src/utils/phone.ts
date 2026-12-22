/**
 * Normalizes Indian mobile numbers pasted with +91, 0091, leading 0, spaces,
 * dashes, dots, or parentheses without silently truncating extra digits.
 */
export interface ParsedIndianPhone {
  /** Normalized 10-digit number when valid or short; raw digits when overlong/invalid. */
  digits: string;
  /** True when the parsed number is a valid 10-digit Indian mobile number ([6-9]xxxxxxxxx). */
  valid: boolean;
  /** Formatted display string (`98765 43210`) when 10 digits, otherwise trimmed input. */
  formatted: string;
  /** True when the caller pasted/typed extra digits that cannot be safely stripped. */
  hasExtraDigits: boolean;
}

export function sanitizePhoneInput(raw: string): string {
  return raw.replace(/[^\d+\s\-().]/g, '');
}

export function parseIndianPhone(raw: string): ParsedIndianPhone {
  const trimmed = raw.trim();
  const hasPlus91 = /^\+?0*91[\s\-().]*/.test(trimmed);
  const digitsOnly = trimmed.replace(/\D/g, '');

  let normalized = digitsOnly;
  if (digitsOnly.length === 12 && digitsOnly.startsWith('91')) {
    normalized = digitsOnly.slice(2);
  } else if (digitsOnly.length === 13 && digitsOnly.startsWith('091')) {
    normalized = digitsOnly.slice(3);
  } else if (digitsOnly.length === 14 && digitsOnly.startsWith('0091')) {
    normalized = digitsOnly.slice(4);
  } else if (digitsOnly.length === 11 && digitsOnly.startsWith('0')) {
    normalized = digitsOnly.slice(1);
  } else if (hasPlus91 && digitsOnly.startsWith('91') && digitsOnly.length > 10 && digitsOnly.length <= 12) {
    normalized = digitsOnly.slice(2);
  }

  const hasExtraDigits = normalized.length > 10;
  const valid = /^[6-9]\d{9}$/.test(normalized);
  const formatted = normalized.length === 10 ? `${normalized.slice(0, 5)} ${normalized.slice(5)}` : trimmed;

  return {
    digits: normalized,
    valid,
    formatted,
    hasExtraDigits,
  };
}
