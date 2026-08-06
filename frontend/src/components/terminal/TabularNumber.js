// Iter 204i — Terminal 2.0 monospace tabular number with flash animations.
import { useEffect, useRef, useState } from "react";

export default function TabularNumber({
  value, trend, // 'up' | 'down' | 'flat' | undefined (auto-detect via prevValue)
  decimals = null,
  suffix = "",
  prefix = "",
  className = "",
  testid,
}) {
  const prev = useRef(value);
  const [flash, setFlash] = useState(null);

  useEffect(() => {
    let dir = trend;
    if (dir === undefined || dir === null) {
      const pv = Number(prev.current);
      const nv = Number(value);
      if (Number.isFinite(pv) && Number.isFinite(nv) && pv !== nv) {
        dir = nv > pv ? "up" : "down";
      }
    }
    if (dir === "up" || dir === "down") {
      setFlash(dir);
      const t = setTimeout(() => setFlash(null), 480);
      prev.current = value;
      return () => clearTimeout(t);
    }
    prev.current = value;
  }, [value, trend]);

  const numeric = decimals != null && Number.isFinite(Number(value))
    ? Number(value).toFixed(decimals)
    : value;

  const tone = flash === "up"
    ? "bg-emerald-500/30 text-emerald-200"
    : flash === "down"
    ? "bg-rose-500/30 text-rose-200"
    : "";

  return (
    <span
      data-testid={testid}
      className={`font-mono tabular-nums [font-feature-settings:'tnum'_1,'zero'_1] transition-colors duration-500 px-0.5 ${tone} ${className}`}
    >
      {prefix}{numeric}{suffix}
    </span>
  );
}
