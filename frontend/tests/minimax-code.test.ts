// @vitest-environment jsdom
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { getAgentDisplayName, getSourceDisplayName, getSourceIcon, sessionAgentName, sourceColor } from '../src/utils'

it.each(['mcode', 'MCODE'])('uses the MiniMax Code identity for %s', source => {
  expect(getSourceDisplayName(source)).toBe('MiniMax Code')
  expect(getAgentDisplayName(source)).toBe('MiniMax Code')
  expect(sessionAgentName(source)).toBe('MiniMax Code')
  expect(sourceColor(source)).toBe('var(--hue-rose)')
  for (const theme of ['light', 'dark'] as const) {
    expect(renderToStaticMarkup(getSourceIcon(source, theme))).toContain('<img src="/models/minimax-color.svg"')
  }
})

it('leaves other sources as they are', () => {
  expect(getSourceDisplayName('mcode-fork')).toBe('mcode-fork')
  expect(getSourceIcon('mcode-fork', 'light')).toBeNull()
  expect(getSourceDisplayName('agy')).toBe('Antigravity')
  expect(getSourceDisplayName('constructor')).toBe('constructor')
})
