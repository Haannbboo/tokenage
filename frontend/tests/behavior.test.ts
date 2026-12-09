import { afterEach, describe, expect, it, vi } from 'vitest'
import { fillGaps, formatProviderName, formatTime, netThroughput, resolveTimezone } from '../src/utils'
import { getSinceDate } from '../src/dateRange'
import { overrideBody, pricingSourceOrder } from '../src/hooks/usePricingData'
import { buildTimelineData } from '../src/components/RequestTimeline'
import type { DailyUsage } from '../src/types'

vi.mock('../src/i18n/index.ts', () => ({
  t: (value: string) => value,
  useLang: () => 'en',
  getLang: () => 'en',
  LANG_LOCALES: { en: 'en-US', zh: 'zh-CN' },
}))

afterEach(() => vi.useRealTimers())

describe('date ranges and usage gaps', () => {
  it('calculates relative API bounds and leaves unbounded ranges open', () => {
    vi.useFakeTimers().setSystemTime(new Date('2025-04-15T12:00:00Z'))
    expect(Date.parse(getSinceDate('24h')!)).toBe(Date.parse('2025-04-14T12:00:00Z'))
    expect(Date.parse(getSinceDate('7d')!)).toBe(Date.parse('2025-04-08T12:00:00Z'))
    expect(Date.parse(getSinceDate('30d')!)).toBe(Date.parse('2025-03-16T12:00:00Z'))
    expect(Date.parse(getSinceDate('5h')!)).toBe(Date.parse('2025-04-15T07:00:00Z'))
    expect(getSinceDate('all')).toBeNull()
  })
  it('preserves existing rows and fills missing daily and hourly buckets in the requested timezone', () => {
    vi.useFakeTimers().setSystemTime(new Date('2025-01-02T01:30:00Z'))
    const existing = { period: '2025-01-01', requests: 7, total_tokens: 42 } as DailyUsage
    const daily = fillGaps([existing], 'day', 3, 'UTC')
    expect(daily.map(row => row.period)).toEqual(['2024-12-31', '2025-01-01', '2025-01-02'])
    expect(daily[1]).toBe(existing)
    expect(daily[0]).toMatchObject({ requests: 0, total_tokens: 0, total_cost_usd: 0, failed_requests: 0 })
    expect(fillGaps([], 'hour', 3, 'America/New_York').map(row => row.period)).toEqual(['2025-01-01 18:00', '2025-01-01 19:00', '2025-01-01 20:00'])
    expect(fillGaps([], 'day', 0, 'UTC')).toEqual([])
  })
  it('falls back for invalid timezones and handles zero latency', () => {
    expect(resolveTimezone('invalid/timezone')).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone)
    expect(resolveTimezone('UTC')).toBe('UTC')
    expect(netThroughput(200, 500)).toBe(400)
    expect(netThroughput(200, 0)).toBe(0)
    expect(netThroughput(null, 500)).toBe(0)
  })
  it('formats times with a cached formatter per timezone', () => {
    const ts = '2025-01-01T23:30:00Z'
    const date = new Date(ts)
    // Built the same way formatTime builds them: the default locale decides
    // the digits, so matching a literal '23:30' would fail under e.g. ar_EG.
    const expected = (timeZone: string) => new Intl.DateTimeFormat(undefined, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
      timeZone,
    }).format(date)
    const utc = formatTime(ts, 'UTC')
    const tokyo = formatTime(ts, 'Asia/Tokyo')
    expect(utc).toBe(expected('UTC'))
    expect(tokyo).toBe(expected('Asia/Tokyo'))
    expect(utc).not.toBe(tokyo)
    expect(formatTime(ts, 'UTC')).toBe(utc)
  })
})

describe('pricing overrides', () => {
  const draft = { input: ' 1.5 ', output: '2', cacheRead: '', cacheWrite: '0.25' }
  it('converts valid rates and preserves optional cache rates as null', () => {
    expect(overrideBody(draft)).toEqual({ input: 1.5, output: 2, cache_read: null, cache_write: 0.25 })
  })
  it('rejects missing, negative and non-finite rates', () => {
    expect(overrideBody({ ...draft, input: ' ' })).toBe('input')
    expect(overrideBody({ ...draft, output: '-1' })).toBe('output')
    expect(overrideBody({ ...draft, cacheRead: 'Infinity' })).toBe('cacheRead')
    expect(overrideBody({ ...draft, cacheWrite: 'oops' })).toBe('cacheWrite')
  })
  it('prioritizes user and server rates and deduplicates discovered sources', () => {
    expect(pricingSourceOrder(['z', 'litellm', 'user', 'z', 'a'])).toEqual(['user', 'server', 'litellm', 'a', 'z'])
    expect(pricingSourceOrder()).toEqual(['user', 'server', 'openrouter', 'litellm'])
  })
})

describe('request timeline data', () => {
  it('clamps first-token time and separates untimed tools', () => {
    const result = buildTimelineData({ latencyMs: 100, ttftMs: 200, toolCalls: [{ tool_name: 'a', tool_use_id: '1' }] })
    expect(result.rows.find(row => row.type === 'ttft')?.durationMs).toBe(100)
    expect(result.untimed).toHaveLength(1)
    expect(result.totalMs).toBe(100)
  })
  it('groups overlapping timestamped tools and measures the full span', () => {
    const result = buildTimelineData({ latencyMs: 100, toolCalls: [
      { tool_name: 'a', tool_use_id: '1', duration_ms: 80, ts: 1000 },
      { tool_name: 'b', tool_use_id: '2', duration_ms: 50, ts: 1020 },
      { tool_name: 'c', tool_use_id: '3', duration_ms: 20, ts: 1100 },
    ] })
    expect(result.rows.filter(row => row.type === 'parallel_group')).toHaveLength(1)
    expect(result.rows.filter(row => row.type === 'tool')).toHaveLength(1)
    expect(result.totalMs).toBe(220)
    expect(result.untimed).toEqual([])
  })
})


describe('provider labels', () => {
  it('shows MiniMax for recognized provider names and leaves the rest alone', () => {
    expect(formatProviderName('minimax')).toBe('MiniMax')
    expect(formatProviderName('minimaxi')).toBe('MiniMax')
    expect(formatProviderName('MiniMax-CN')).toBe('MiniMax')
    expect(formatProviderName('api.minimaxi.com')).toBe('MiniMax')
    expect(formatProviderName('notminimax')).toBe('notminimax')
    expect(formatProviderName('minimaxgateway')).toBe('minimaxgateway')
    expect(formatProviderName('openai')).toBe('openai')
  })
})
