// Iter 204i — Pure-SVG micro sparkline (no chart library).
// Renders a tight inline trend line for terminal panel headers.
export default function MicroSparkline({
  values = [],
  width = 64,
  height = 18,
  trend, // 'up' | 'down' | 'flat'
  className = "",
}) {
  if (!values || values.length < 2) {
    return <span className={`inline-block ${className}`} style={{ width, height }} />;
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const range = max - min || 1;
  const step = width / (values.length - 1);
  const points = values
    .map((v, i) => `${(i * step).toFixed(2)},${(height - ((v - min) / range) * height).toFixed(2)}`)
    .join(" ");
  const dir = trend
    || (values[values.length - 1] > values[0] ? "up"
      : values[values.length - 1] < values[0] ? "down"
      : "flat");
  const stroke = dir === "up"
    ? "var(--terminal-accent-emerald, #22c55e)"
    : dir === "down"
    ? "var(--terminal-accent-rose, #ef4444)"
    : "var(--terminal-accent-amber, #f5a524)";
  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      className={`inline-block ${className}`}
      aria-hidden
    >
      <polyline
        points={points}
        fill="none"
        stroke={stroke}
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
