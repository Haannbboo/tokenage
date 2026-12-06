import assert from 'node:assert/strict'
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

// An SVG filter (feGaussianBlur) adds an offscreen pass to every tile raster,
// so a filtered model icon makes the Request Logs list scroll janky.
const modelsDir = join(dirname(fileURLToPath(import.meta.url)), '../public/models')

for (const name of readdirSync(modelsDir).filter(file => file.endsWith('.svg'))) {
  const svg = readFileSync(join(modelsDir, name), 'utf8')
  assert.equal(svg.includes('<filter'), false, `${name} must not use SVG filters`)
}

console.log('model icons are filter-free')
