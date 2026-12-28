// Inline stroke icons (decorative: the adjacent word carries the meaning).
const PATHS = {
  check: <path d="M4 8.5l2.5 2.5L12 5" />,
  decide: <><circle cx="8" cy="8" r="5.5" /><circle cx="8" cy="8" r="1.6" fill="currentColor" stroke="none" /></>,
  conflict: <><circle cx="6" cy="8" r="4" /><circle cx="10" cy="8" r="4" /></>,
  search: <><circle cx="7" cy="7" r="4.5" /><path d="M10.5 10.5L14 14" /></>,
  copy: <><rect x="5" y="5" width="8" height="9" rx="1.5" /><path d="M3 11V3.5A1.5 1.5 0 0 1 4.5 2H10" /></>,
  sun: <><circle cx="8" cy="8" r="3" /><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1" /></>,
  moon: <path d="M13 9.5A5.5 5.5 0 0 1 6.5 3a5.5 5.5 0 1 0 6.5 6.5z" />,
  system: <><rect x="2" y="3" width="12" height="8" rx="1.5" /><path d="M6 14h4M8 11v3" /></>,
  close: <path d="M4 4l8 8M12 4l-8 8" />,
  page: <><rect x="2.5" y="2.5" width="11" height="11" rx="1.5" /><path d="M2.5 5.5h11M5 8.5h6M5 11h4" /></>,
  file: <><path d="M4 1.5h5l3 3v10H4z" /><path d="M9 1.5v3h3M6 8.5h4M6 11h4" /></>,
  table: <><rect x="2" y="2.5" width="12" height="11" rx="1.5" /><path d="M2 6.5h12M6 6.5v7" /></>,
} as const;

export type IconName = keyof typeof PATHS;

export function Icon({ name, size = 14 }: { name: IconName; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor"
      strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      {PATHS[name]}
    </svg>
  );
}
