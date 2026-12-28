import { useState } from 'react';

interface PhotoFlaw { kind: string; text: string; place: string }
/** The part of a final proof about photos (ADR 0071). No key means there is nothing to correct. */
export interface PhotoProof {
 photoFlaws?: Record<string, PhotoFlaw[]>;
 /** Found and not dealt with yet, also when an earlier flaw of the photo already was. */
 photoOpenFlaws?: Record<string, PhotoFlaw[]>;
 photoCopies?: Record<string, { copySha256: string; note: string }>;
 photoOriginals?: Record<string, { note: string }>;
 mediaPreparation?: { outputNames?: Array<{ sha256: string; basename: string }> };
}
const labels: Record<string, string> = {
 INSCRIPTION: 'напис на товарі', OUTSIDE_TEXT: 'напис або емблема поза товаром', EXTRA_PART: 'деталь, якої немає в комплекті',
 SEVERAL_PRODUCTS: 'кілька різних товарів', WRONG_COLOUR: 'колір не цього товару', DRAWING: 'креслення без заливки',
 BACKGROUND: 'тло не біле', OTHER: 'інша вада',
};
const told = (flaws: PhotoFlaw[]) => flaws.map(flaw =>
 `${labels[flaw.kind] ?? labels.OTHER}${flaw.text ? ` «${flaw.text}»` : ''} (${flaw.place})`).join('; ');
const known = (proof: PhotoProof | undefined) => Array.from(new Set(
 [proof?.photoFlaws, proof?.photoCopies, proof?.photoOriginals].flatMap(part => Object.keys(part ?? {}))));

function Picture({ url, title }: { url: string; title: string }) {
 const [failed, setFailed] = useState(false);
 return <figure>
  {failed ? <p className="note note-error" role="alert">Фото не відкрилося. Не погоджуйте, доки не побачите його.</p>
   : <a href={url} target="_blank" rel="noopener noreferrer"><img src={url} alt={title} loading="lazy" onError={() => setFailed(true)}/></a>}
  <figcaption>{title}</figcaption>
 </figure>;
}

/** What was found on the photos of a final value, and each retouched copy beside its original. */
export function PhotoWork({ finalId, rowId, proof }: { finalId: string; rowId: string; proof?: PhotoProof }) {
 const photos = known(proof);
 if (!photos.length) return null;
 return <div className="photo-work">{photos.map(sha => {
  const flaws = proof?.photoFlaws?.[sha] ?? [];
  const open = proof?.photoOpenFlaws?.[sha] ?? [];
  const copy = proof?.photoCopies?.[sha];
  const original = proof?.photoOriginals?.[sha];
  const name = proof?.mediaPreparation?.outputNames?.find(item => item.sha256 === sha)?.basename;
  const base = `/v1/operator/runs/${encodeURIComponent(finalId)}/photo-copies/${encodeURIComponent(rowId)}/${encodeURIComponent(sha)}`;
  return <section key={sha} aria-label={`Фото ${name ?? ''}`.trim()}>
   {name && <p><strong>{name}</strong></p>}
   {flaws.length > 0 && <p>На фото знайдено: {told(flaws)}.</p>}
   {copy && <p>Що зроблено: {copy.note}</p>}
   {original && <p className="note">Вирішено лишити фото виробника без обробки: {original.note}</p>}
   {open.length > 0 && <p className="note note-error">Ще не оброблено: {told(open)}. Якщо погодити зараз, замовник отримає фото з цією вадою.</p>}
   <div className="photo-pair">
    <Picture url={`${base}/before`} title={copy ? 'До обробки' : 'Фото виробника'}/>
    {copy && <Picture url={`${base}/after`} title="Після обробки"/>}
   </div>
   {copy && <p className="note">Замовник отримає фото після обробки. Оригінал виробника збережено без змін.</p>}
  </section>;
 })}</div>;
}
