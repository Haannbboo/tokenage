// @vitest-environment jsdom
import { renderToStaticMarkup } from 'react-dom/server'
import { expect, it } from 'vitest'
import { getAgentDisplayName, getProviderIcon, getSourceDisplayName, getSourceIcon, providerColor, sessionAgentName, sourceColor } from '../src/utils'

it('uses the TRAE identity for Trae CLI and its providers', () => {
  expect(getSourceDisplayName('traex')).toBe('TRAE')
  expect(getAgentDisplayName('traex')).toBe('TRAE')
  expect(sessionAgentName('traex')).toBe('TRAE')
  expect(sourceColor('traex')).toBe('var(--hue-teal)')
  expect(renderToStaticMarkup(getSourceIcon('traex', 'light'))).toContain('/models/trae.svg')
})

it.each([
  ['traex', 'trae.svg', 'teal'],
  ['claude-traex', 'trae.svg', 'teal'],
  ['anthropic-extraEU', 'claude-ai-icon.svg', 'orange'],
  ['OpenAI-TRAE', 'openai-light.svg', 'slate'],
])('matches the provider icon and color for %s', (provider, icon, color) => {
  expect(renderToStaticMarkup(getProviderIcon(provider, 'dark'))).toContain(`/models/${icon}`)
  expect(providerColor(provider)).toBe(`var(--hue-${color})`)
})
