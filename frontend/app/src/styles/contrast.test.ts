import { describe, expect, test } from 'vitest';
import tokensCss from './tokens.css?raw';

// WCAG 2.x relative luminance and contrast ratio.
function luminance(hex: string): number {
  const channels = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255);
  const [r, g, b] = channels.map(c => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

function block(selector: string): Record<string, string> {
  const start = tokensCss.indexOf(`${selector} {`);
  if (start < 0) throw new Error(`Missing ${selector} block`);
  const body = tokensCss.slice(start, tokensCss.indexOf('}', start));
  return Object.fromEntries([...body.matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6});/g)].map(m => [m[1], m[2]]));
}

const TEXT_PAIRS: Array<[string, string]> = [
  ['ink', 'bg'], ['ink', 'surface'], ['ink-2', 'surface'], ['muted', 'surface'], ['muted', 'bg'],
  ['dec-ink', 'dec-bg'], ['con-ink', 'con-bg'], ['done-ink', 'done-bg'], ['on-accent', 'accent'],
  ['on-accent', 'accent-hover'], ['accent', 'surface'], ['accent', 'accent-tint'],
];

const light = block(':root');
const themes = { light, dark: { ...light, ...block(':root[data-theme="dark"]') } };

describe.each(Object.entries(themes))('%s theme', (_name, tokens) => {
  test.each(TEXT_PAIRS)('%s on %s is at least 4.5:1', (fg, bg) => {
    expect(contrast(tokens[fg]!, tokens[bg]!)).toBeGreaterThanOrEqual(4.5);
  });

  test('focus ring is at least 3:1 against the surface', () => {
    expect(contrast(tokens.focus!, tokens.surface!)).toBeGreaterThanOrEqual(3);
  });

  test.each(['bg', 'surface', 'accent-tint'])('field border on %s is at least 3:1', bg => {
    expect(contrast(tokens['field-line']!, tokens[bg]!)).toBeGreaterThanOrEqual(3);
  });

  test('toast text and its focus ring (bg on ink) are readable', () => {
    expect(contrast(tokens.bg!, tokens.ink!)).toBeGreaterThanOrEqual(4.5);
  });

  test('selected tab and theme underline (accent) is at least 3:1 on surface and accent-tint', () => {
    expect(contrast(tokens.accent!, tokens.surface!)).toBeGreaterThanOrEqual(3);
    expect(contrast(tokens.accent!, tokens['accent-tint']!)).toBeGreaterThanOrEqual(3);
  });
});
