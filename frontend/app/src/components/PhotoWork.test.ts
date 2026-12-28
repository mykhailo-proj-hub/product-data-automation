import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { PhotoWork, type PhotoProof } from './PhotoWork';

const sha = 'a'.repeat(64), copySha256 = 'b'.repeat(64);
const show = (proof?: PhotoProof) => renderToStaticMarkup(createElement(PhotoWork, { finalId: 'P-runtime-1-release-x', rowId: 'row-6', proof }));
const flaw = { kind: 'INSCRIPTION', text: '<b>3/4"</b>', place: 'на корпусі' };
const names = { outputNames: [{ sha256: sha, basename: '210-203.jpg' }] };

describe('photos of a final value', () => {
 it('adds nothing when there is nothing to correct', () => { expect(show()).toBe(''); expect(show({ mediaPreparation: names })).toBe(''); });
 it('shows the copy beside its original', () => {
  const html = show({ photoFlaws: { [sha]: [flaw] }, photoCopies: { [sha]: { copySha256, note: 'прибрано розмір' } }, mediaPreparation: names });
  expect(html).toContain(`/photo-copies/row-6/${sha}/before`); expect(html).toContain(`/photo-copies/row-6/${sha}/after`);
  expect(html).toContain('прибрано розмір');
  expect(html).toContain('210-203.jpg'); expect(html).toContain('До обробки'); expect(html).not.toContain('<b>3/4'); expect(html).not.toContain('Ще не оброблено');
 });
 it('warns about a flaw which nobody corrected and shows the photo itself', () => {
  const html = show({ photoFlaws: { [sha]: [flaw] }, photoOpenFlaws: { [sha]: [flaw] } });
  expect(html).toContain('Ще не оброблено'); expect(html).toContain(`/photo-copies/row-6/${sha}/before`); expect(html).not.toContain('/after');
 });
 it('names the reason when the original stays', () => {
  const html = show({ photoFlaws: { [sha]: [flaw] }, photoOriginals: { [sha]: { note: 'розмір правильний' } } });
  expect(html).toContain('розмір правильний'); expect(html).not.toContain('Ще не оброблено');
 });
 it('still warns when a later look found one more flaw', () => {
  const serial = { kind: 'INSCRIPTION', text: 'SN 123', place: 'табличка' };
  const html = show({ photoFlaws: { [sha]: [flaw, serial] }, photoOpenFlaws: { [sha]: [serial] }, photoCopies: { [sha]: { copySha256, note: 'прибрано розмір' } } });
  expect(html).toMatch(/Ще не оброблено: напис на товарі «SN 123» \(табличка\)\./); expect(html).toContain('/after');
 });
});
