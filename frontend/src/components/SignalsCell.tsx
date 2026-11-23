import type { Stock } from '../api.ts';
import { buildAnalystSignals, buildSignalSlots } from '../utils/signals.ts';
/** Advisory signals (DIV, G▼, A▼, T▼, E▼) in one left-aligned row: every badge starts at the column's left edge. */
export default function SignalsCell({ stock, now }: { stock: Stock; now?: number }) {
  const [div, guidance] = buildSignalSlots(stock);
  const analyst = buildAnalystSignals(stock, now);
  return (
    <span className="signals-row">
      {div && div.key === 'div' && (
        <span className={`divergence-badge divergence-${div.tier}`} title={div.tooltip}>DIV</span>
      )}
      {guidance && <span className="guidance-marker" title={guidance.tooltip}>G▼</span>}
      {analyst.map(s => (
        <span key={s.key} className="guidance-marker analyst-marker" title={s.tooltip}>{s.label}</span>
      ))}
    </span>
  );
}
