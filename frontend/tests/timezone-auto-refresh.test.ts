// @vitest-environment jsdom
import { createElement } from 'react'
import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { forgetLocalTimezone, formatTime, resolveTimezone } from '../src/utils'
import { AppProvider, useApp } from '../src/contexts/AppContext'

// An OS zone change is only observable through Intl, so the stub stands in for
// it: a zero-argument construction is how getLocalTimezone() reads the zone,
// and every other formatter falls back to the local zone unless it asks for
// one. Everything else — the caches under test included — stays real.
const RealDateTimeFormat = Intl.DateTimeFormat
let localZone = 'Europe/Paris'

function stubDateTimeFormat(locales?: Intl.LocalesArgument, options?: Intl.DateTimeFormatOptions) {
  if (locales === undefined && options === undefined) {
    return { resolvedOptions: () => ({ timeZone: localZone }) } as unknown as Intl.DateTimeFormat
  }
  return new RealDateTimeFormat(locales, { timeZone: localZone, ...options })
}

beforeEach(() => {
  localZone = 'Europe/Paris'
  Intl.DateTimeFormat = stubDateTimeFormat as unknown as typeof Intl.DateTimeFormat
  // The caches live on the module, so one test's resolutions must not leak.
  forgetLocalTimezone()
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  Intl.DateTimeFormat = RealDateTimeFormat
})

function showVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  act(() => { document.dispatchEvent(new Event('visibilitychange')) })
}

const TS = '2025-01-01T23:30:00Z'
const formatted = (timeZone: string) => new RealDateTimeFormat(undefined, {
  month: 'short',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
  timeZone,
}).format(new Date(TS))

it('re-resolves auto against the new local zone once the caches are dropped', () => {
  expect(resolveTimezone('auto')).toBe('Europe/Paris')

  // Nothing polls the zone, so the cached resolution stands until it is dropped.
  localZone = 'Asia/Tokyo'
  expect(resolveTimezone('auto')).toBe('Europe/Paris')

  forgetLocalTimezone()
  expect(resolveTimezone('auto')).toBe('Asia/Tokyo')
  expect(resolveTimezone('auto')).toBe('Asia/Tokyo')
})

it('follows the new local zone when the saved zone is invalid', () => {
  expect(resolveTimezone('Not/AZone')).toBe('Europe/Paris')

  localZone = 'Asia/Tokyo'
  forgetLocalTimezone()
  expect(resolveTimezone('Not/AZone')).toBe('Asia/Tokyo')
})

it('formats a time without a timezone in the new local zone afterwards', () => {
  expect(formatTime(TS)).toBe(formatted('Europe/Paris'))

  localZone = 'Asia/Tokyo'
  expect(formatTime(TS)).toBe(formatted('Europe/Paris'))

  forgetLocalTimezone()
  expect(formatTime(TS)).toBe(formatted('Asia/Tokyo'))
})

it('keeps explicit zones valid across a local zone change', () => {
  expect(resolveTimezone('UTC')).toBe('UTC')
  localZone = 'Asia/Tokyo'
  forgetLocalTimezone()
  expect(resolveTimezone('UTC')).toBe('UTC')
})

it('publishes the new local zone when the page becomes visible again', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: true, status: 200, json: async () => ({ provider: 'local', user: null }),
  }))
  // A consumer that reads both caches, so they are warm — and stale — before
  // the zone changes: without the eviction, its re-render would still read the
  // old zone.
  const Probe = () => {
    const { timezone } = useApp()
    return createElement('output', { 'data-testid': 'zone' }, `${resolveTimezone(timezone)} ${formatTime(TS)}`)
  }
  await act(async () => { render(createElement(AppProvider, null, createElement(Probe))) })
  const text = () => screen.getByTestId('zone').textContent
  expect(text()).toBe(`Europe/Paris ${formatted('Europe/Paris')}`)

  // A hidden page is not re-checked.
  localZone = 'Asia/Tokyo'
  showVisibility('hidden')
  expect(text()).toBe(`Europe/Paris ${formatted('Europe/Paris')}`)

  showVisibility('visible')
  expect(text()).toBe(`Asia/Tokyo ${formatted('Asia/Tokyo')}`)
  // The consumers re-render off the context value, and their next read follows.
  expect(resolveTimezone('auto')).toBe('Asia/Tokyo')
})
