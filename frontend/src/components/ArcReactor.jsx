// The approved arc-reactor ring motif (docs/DECISIONS.md). Purely decorative: hidden from
// assistive technology, not focusable, styled only through classes (CSP forbids inline
// styles). The slow outer rotation and the core glow are CSS animations that are switched
// off under prefers-reduced-motion.
const SEGMENTS = Array.from({ length: 10 }, (_, i) => i * 36);

export default function ArcReactor({ size = "small" }) {
  return (
    <svg
      className={`arc-reactor arc-reactor-${size}`}
      viewBox="0 0 64 64"
      aria-hidden="true"
      focusable="false"
      data-testid="arc-reactor"
    >
      <circle className="arc-ring-outer" cx="32" cy="32" r="29" />
      <g className="arc-segments">
        {SEGMENTS.map((deg) => (
          <rect key={deg} className="arc-segment" x="30" y="6" width="4" height="9" rx="1"
                transform={`rotate(${deg} 32 32)`} />
        ))}
      </g>
      <circle className="arc-ring-inner" cx="32" cy="32" r="14" />
      <circle className="arc-core" cx="32" cy="32" r="8" />
    </svg>
  );
}
