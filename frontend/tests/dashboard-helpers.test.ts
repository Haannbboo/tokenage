import { describe, expect, it, vi } from 'vitest'
import { fillPeriodGaps } from '../src/periodGaps'
import { describePeriod, periodLabelText } from '../src/periodLabels'
import { sparklineScale } from '../src/sparklineScale'
import { sortTrendRows, trendTooltipMaxWidth, trendTooltipX } from '../src/charts/trendTooltip'
import type { DailyUsage } from '../src/types'
import { DEFAULT_COL_WIDTHS } from '../src/hooks/useLogsData'
import { DEFAULT_REQUEST_LOG_COLUMNS, REQUEST_LOG_COLUMNS } from '../src/hooks/useRequestLogColumns'

// The i18n module reads the saved language from localStorage on import.
vi.mock('../src/i18n/index.ts', () => ({ t: (value: string) => value }))

const row = (period: string): DailyUsage => ({
  period, requests: 1, prompt_tokens: 5, completion_tokens: 5, cached_tokens: 0,
  cache_creation_tokens: 0, total_tokens: 10, input_cost_usd: 0.1, output_cost_usd: 0.4,
  total_cost_usd: 0.5, avg_latency_ms: 10, latency_sum_ms: 10, avg_throughput: 1,
  successful_requests: 1, failed_requests: 0, status_429: 0, status_4xx: 0,
  status_5xx: 0, status_unknown: 0,
})

describe('sparkline scale', () => {
  it('keeps the zero-based scale for magnitudes', () => {
    expect(sparklineScale([0, 50, 100], 'zero')).toMatchObject({ lo: 0, hi: 100, span: 100 })
  })

  it('zooms into a rate that stays high instead of drawing it flat', () => {
    const { span } = sparklineScale([96.8, 97.1, 96.9, 97.2], 'relative')
    expect(span).toBeLessThan(5)
    expect(span).toBeGreaterThan(0.4)
  })

  it('grows the zoomed window smoothly with the spread', () => {
    const narrow = sparklineScale([96.0, 97.9], 'relative')
    const wide = sparklineScale([95.9, 97.9], 'relative')
    expect(Math.abs(narrow.span - wide.span)).toBeLessThan(0.5)
  })

  it('draws a constant series as a flat line in the middle of the box', () => {
    const { lo, hi } = sparklineScale([50, 50, 50], 'relative')
    expect(lo).toBeLessThan(50)
    expect(hi).toBeGreaterThan(50)
  })

  it('reads an empty bucket as zero without blowing up the zoomed window', () => {
    expect(sparklineScale([0, 96.8, 97.1, 0], 'relative').span).toBe(sparklineScale([96.8, 97.1], 'relative').span)
  })

  it('keeps an all-zero series on a usable scale', () => {
    const { span } = sparklineScale([0, 0])
    expect(Number.isFinite(span)).toBe(true)
    expect(span).toBeGreaterThan(0)
  })
})

describe('sparkline gap filling', () => {
  it('inserts a day without usage as a zero bucket', () => {
    const filled = fillPeriodGaps([row('2026-10-20'), row('2026-10-22')], 'day')
    expect(filled.map(r => r.period)).toEqual(['2026-10-20', '2026-10-21', '2026-10-22'])
    expect(filled[1].requests).toBe(0)
    expect(filled[1].total_tokens).toBe(0)
  })

  it('keeps the rows that had usage as they are', () => {
    const filled = fillPeriodGaps([row('2026-10-20'), row('2026-10-22')], 'day')
    expect(filled[0].requests).toBe(1)
    expect(filled[2].requests).toBe(1)
    expect(filled[2].total_cost_usd).toBe(0.5)
  })

  it('inserts an hour without usage as a zero bucket', () => {
    const filled = fillPeriodGaps([row('2026-10-20 12:00'), row('2026-10-20 14:00')], 'hour')
    expect(filled.map(r => r.period)).toEqual(['2026-10-20 12:00', '2026-10-20 13:00', '2026-10-20 14:00'])
    expect(filled[1].requests).toBe(0)
  })

  it('keeps the series inside the range the data covers', () => {
    const filled = fillPeriodGaps([row('2026-10-20'), row('2026-10-22')], 'day')
    expect(filled[0].period).toBe('2026-10-20')
    expect(filled[filled.length - 1].period).toBe('2026-10-22')
  })

  it('leaves a single row alone', () => {
    expect(fillPeriodGaps([row('2026-10-20')], 'day')).toHaveLength(1)
  })
})

describe('period labels', () => {
  const now = Date.UTC(2026, 9, 22, 15, 0) // 2026-10-22 15:00

  it('marks a bucket of today or yesterday as relative', () => {
    expect(describePeriod('2026-10-22', 'day', now, 'en-US')?.relative).toBe('today')
    expect(describePeriod('2026-10-21', 'day', now, 'en-US')?.relative).toBe('yesterday')
  })

  it('names an older day with no relative word', () => {
    const label = describePeriod('2026-10-20', 'day', now, 'en-US')
    expect(label?.relative).toBeUndefined()
    expect(label?.day).toMatch(/Oct 20/)
  })

  it('gives an hour bucket the clock and a day bucket none', () => {
    const hour = describePeriod('2026-10-22 13:00', 'hour', now, 'en-US')
    expect(hour?.time).toMatch(/1:00|13:00/)
    expect(describePeriod('2026-10-20', 'day', now, 'en-US')?.time).toBeUndefined()
  })

  it('has no label for an unknown period', () => {
    expect(describePeriod('not-a-period', 'day', now, 'en-US')).toBeNull()
  })

  it('reads as a sentence', () => {
    const today = describePeriod('2026-10-22 13:00', 'hour', now, 'en-US')
    expect(periodLabelText(today)).toMatch(/^Today /)
    expect(periodLabelText(describePeriod('2026-10-20', 'day', now, 'en-US'))).toMatch(/Oct 20/)
  })
})

describe('trend tooltip helpers', () => {
  const rows = [
    { model: 'a', tokens: 10, cost: 1 },
    { model: 'b', tokens: 30, cost: 0.5 },
    { model: 'c', tokens: 20, cost: 2 },
  ]

  it('orders the model rows by the active metric', () => {
    expect(sortTrendRows(rows, 'tokens').map(r => r.model)).toEqual(['b', 'c', 'a'])
    expect(sortTrendRows(rows, 'cost').map(r => r.model)).toEqual(['c', 'a', 'b'])
  })

  it('breaks ties with the other metric', () => {
    const tied = [{ model: 'a', tokens: 10, cost: 1 }, { model: 'b', tokens: 20, cost: 1 }]
    expect(sortTrendRows(tied, 'cost').map(r => r.model)).toEqual(['b', 'a'])
    expect(sortTrendRows(tied, 'tokens').map(r => r.model)).toEqual(['b', 'a'])
  })

  it('places the tooltip beside the period on the right when it fits', () => {
    expect(trendTooltipX(60, 1000, 300, 40)).toBe(88)
    expect(trendTooltipX(500, 1000, 300, 40)).toBe(528)
  })

  it('flips to the left when there is no room on the right', () => {
    expect(trendTooltipX(940, 1000, 300, 40)).toBe(612)
    expect(trendTooltipX(700, 1000, 300, 40)).toBe(372)
  })

  it.each([280, 360, 420, 510, 800, 1000, 1400])('places tooltips for real bucket widths on a %ipx chart', chartWidth => {
    const paddingX = 60
    const plotWidth = 1000 - 2 * paddingX
    for (const count of [1, 2, 5, 7, 21, 90, 365]) {
      const periodWidth = plotWidth / count * chartWidth / 1000
      for (let index = 0; index < count; index++) {
        const centre = paddingX * chartWidth / 1000 + (index + 0.5) * periodWidth
        const clearance = periodWidth / 2 + 8
        const left = centre - clearance
        const right = chartWidth - centre - clearance
        const cap = trendTooltipMaxWidth(centre, chartWidth, periodWidth)
        for (const naturalWidth of [200, 280, 400, 520]) {
          const width = Math.min(naturalWidth, cap)
          // offsetWidth rounds the rendered width before placement.
          const x = trendTooltipX(centre, chartWidth, Math.round(width), periodWidth)
          const epsilon = 0.5 + 1e-9
          expect(x).toBeGreaterThanOrEqual(0)
          expect(x + width).toBeLessThanOrEqual(chartWidth + epsilon)
          if (Math.max(left, right) < 160) {
            expect(cap).toBe(Math.min(520, chartWidth - 16))
            expect(x).toBeLessThan(centre)
            expect(x + width).toBeGreaterThan(centre)
          } else {
            expect(cap).toBe(Math.min(520, Math.max(left, right)))
            expect(x >= centre + clearance - epsilon || x + width <= left + epsilon).toBe(true)
          }
        }
      }
    }
  })

  it('handles a zero-width chart', () => {
    expect(trendTooltipX(0, 0, 520, 0)).toBe(0)
  })
})

describe('request log column widths', () => {
  it('gives every column an explicit width', () => {
    // `table-layout: fixed` ignores min-width and splits the leftover space
    // equally among the columns that have no width, so every column needs one.
    for (const [column, width] of Object.entries(DEFAULT_COL_WIDTHS)) {
      expect(width, column).toBeGreaterThan(0)
    }
    expect(Object.keys(DEFAULT_COL_WIDTHS).sort()).toEqual(
      [...REQUEST_LOG_COLUMNS.map(c => c.id)].sort())
  })

  it('gives the dense columns more room than the number-only ones', () => {
    expect(DEFAULT_COL_WIDTHS.input).toBeGreaterThan(DEFAULT_COL_WIDTHS.cost)
    expect(DEFAULT_COL_WIDTHS.input).toBeGreaterThan(DEFAULT_COL_WIDTHS.speed)
    expect(DEFAULT_COL_WIDTHS.output).toBeGreaterThan(DEFAULT_COL_WIDTHS.cost)
    expect(DEFAULT_COL_WIDTHS.output).toBeGreaterThan(DEFAULT_COL_WIDTHS.speed)
    expect(DEFAULT_COL_WIDTHS.output).toBeGreaterThan(DEFAULT_COL_WIDTHS.status)
  })

  it('keeps the total within the panel budget so columns are not dropped at once', () => {
    const total = Object.values(DEFAULT_COL_WIDTHS).reduce((sum, w) => sum + w, 0)
    expect(total).toBeLessThanOrEqual(1600)
    expect(total).toBeGreaterThan(1500)
  })

  it('leaves the device column off by default but still offers it', () => {
    expect(DEFAULT_REQUEST_LOG_COLUMNS).not.toContain('device')
    expect(REQUEST_LOG_COLUMNS.map(c => c.id)).toContain('device')
  })
})
