const TOOLTIP_GAP = 8;
const MIN_READABLE_WIDTH = 160;
const MAX_TOOLTIP_WIDTH = 520;

function trendTooltipSpace(periodX: number, chartWidth: number, periodWidth: number) {
  const clearance = periodWidth / 2 + TOOLTIP_GAP;
  return { clearance, left: periodX - clearance, right: chartWidth - periodX - clearance };
}

function tooltipWidthCap(room: number, chartWidth: number) {
  return Math.min(MAX_TOOLTIP_WIDTH, room >= MIN_READABLE_WIDTH
    ? room
    : Math.max(0, chartWidth - 2 * TOOLTIP_GAP));
}

export function trendTooltipMaxWidth(periodX: number, chartWidth: number, periodWidth: number) {
  const { left, right } = trendTooltipSpace(periodX, chartWidth, periodWidth);
  return tooltipWidthCap(Math.max(left, right), chartWidth);
}

/** Prefer the right of the hovered period, or center over it when side space is too narrow. */
export function trendTooltipX(
  periodX: number,
  chartWidth: number,
  tooltipWidth: number,
  periodWidth: number,
) {
  const { clearance, left, right } = trendTooltipSpace(periodX, chartWidth, periodWidth);
  const room = Math.max(left, right);
  // Use the same cap as CSS, since the measured width can round up.
  const width = Math.min(tooltipWidth, tooltipWidthCap(room, chartWidth));
  if (room < MIN_READABLE_WIDTH) {
    const inset = Math.min(TOOLTIP_GAP, (chartWidth - width) / 2);
    return Math.max(inset, Math.min(periodX - width / 2, chartWidth - width - inset));
  }
  if (width > right && width <= left) return left - width;
  return periodX + clearance;
}

export function sortTrendRows<T extends { model: string; tokens: number; cost: number }>(
  rows: T[],
  metric: 'tokens' | 'cost',
): T[] {
  return rows.slice().sort((a, b) => {
    const primary = metric === 'cost' ? b.cost - a.cost : b.tokens - a.tokens;
    if (primary !== 0) return primary;
    const secondary = metric === 'cost' ? b.tokens - a.tokens : b.cost - a.cost;
    return secondary !== 0 ? secondary : a.model.localeCompare(b.model);
  });
}
