import { describe, expect, it } from 'vitest';

import {
  VENDOR_ICON_MAP,
  VENDOR_LABEL_MAP,
  VENDOR_OPTIONS,
  supportsProtocolSelection,
} from '@/app/opspilot/constants/provider';

describe('vendor protocol options', () => {
  it('keeps a saved Anthropic row visible without offering it as a new type', () => {
    expect(VENDOR_OPTIONS.map((option) => option.value)).not.toContain('anthropic');
    expect(supportsProtocolSelection('deepseek')).toBe(false);
    expect(supportsProtocolSelection('other')).toBe(false);
    expect(VENDOR_LABEL_MAP.anthropic).toBe('Anthropic');
    expect(VENDOR_ICON_MAP.anthropic).toBe('Anthropic');
  });
});
