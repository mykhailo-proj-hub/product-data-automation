// Technical data stays collapsed under «Подробиці» (FR-003, SC-004).
export function Details({ items, summary = 'Подробиці' }: { items: Array<[string, string]>; summary?: string }) {
  if (items.length === 0) return null;
  return (
    <details className="details">
      <summary>{summary}</summary>
      <dl>
        {items.map(([term, value]) => (
          <div key={term} style={{ display: 'contents' }}>
            <dt>{term}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}
