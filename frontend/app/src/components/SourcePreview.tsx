import type { Source } from '../review/types';
import { Icon } from './Icon';

// Saved excerpt of the evidence with the value's place highlighted (FR-002). Not the live page.
export function SourcePreview({ source, demo, onView }: { source: Source; demo: boolean; onView?: () => void }) {
  const { excerpt, highlight } = source;
  const parts = highlight && highlight.end > highlight.start
    ? [excerpt.slice(0, highlight.start), excerpt.slice(highlight.start, highlight.end), excerpt.slice(highlight.end)]
    : [excerpt, '', ''];
  return (
    <figure className="source">
      <figcaption>
        <Icon name={source.kind === 'pdf' ? 'file' : 'page'} />
        <span>{source.label}</span>
        <span className="source-kind">{demo ? 'демонстраційний уривок' : 'збережений уривок'}</span>
      </figcaption>
      <blockquote className="excerpt">
        {parts[0]}
        {parts[1] && <mark>{parts[1]}</mark>}
        {parts[2]}
      </blockquote>
      {source.url ? (
        <a className="source-link" href={source.url} target="_blank" rel="noopener noreferrer" onClick={onView}>
          Відкрити джерело{source.page ? `, с. ${source.page}` : ''}
          <span className="vh"> (відкриється в новій вкладці)</span>
        </a>
      ) : null}
      {excerpt && onView && (
        <button type="button" className="btn btn-secondary btn-sm" onClick={onView}>Я перевірив збережений уривок</button>
      )}
    </figure>
  );
}
