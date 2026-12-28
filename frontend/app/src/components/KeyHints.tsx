export function KeyHints({ hints }: { hints: Array<[keys: string[], label: string]> }) {
  return (
    <span className="keys">
      {hints.map(([keys, label]) => (
        <span key={label}>
          {keys.map(key => <kbd key={key}>{key}</kbd>)}
          {label}
        </span>
      ))}
    </span>
  );
}
