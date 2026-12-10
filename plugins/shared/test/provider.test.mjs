import assert from "node:assert/strict"
import { after, test } from "node:test"
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { execFileSync } from "node:child_process"
import { baseUrlHost, isPrivateHost, providerFor, resolveProvider, validHost } from "../../opencode/dist/shared/src/provider.js"
import { createPlugin } from "../../opencode/dist/shared/src/plugin.js"
import { createPluginV2 } from "../../opencode/dist/shared/src/v2.js"
import { release } from "../../opencode/dist/shared/src/dedupe.js"

// Never the real agent config.
const originalHome = process.env.HOME
const root = await mkdtemp(join(tmpdir(), "tokenage-provider-test-"))
after(async () => {
  process.env.HOME = originalHome
  await rm(root, { recursive: true, force: true })
})

// Same cases as tests/test_protocol_provider.py.
test("baseUrlHost keeps only the host", () => {
  for (const [url, host] of [
    ["https://user:pw@OpenRouter.ai:8443/api/v1?key=x", "openrouter.ai"],
    ["openrouter.ai/api", "openrouter.ai"],
    ["http://[::1]:8080/v1", "::1"],
    ["https://gw.example.com./v1", "gw.example.com"],
    ["", undefined],
    [null, undefined],
    ["https://", undefined],
    // Only a port may follow a bracketed IPv6 literal.
    ["https://[2606:4700:4700::1111]./v1", undefined],
    ["https://[::1]x/v1", undefined],
  ]) assert.equal(baseUrlHost(url), host, url)
})

test("private and public hosts", () => {
  for (const host of [
    "localhost", "127.0.0.1", "127.9.9.9", "::1", "10.1.2.3", "172.20.0.1", "192.168.1.10", "100.100.1.1",
    "169.254.1.1", "fe80::1", "fd12::1", "0.0.0.0", "::ffff:10.0.0.1", "printer.local", "gw.corp.internal",
    "box.lan", "node.tail1234.ts.net", "app.localhost", "llm-gateway",
    "llm.corp", "gateway.home.arpa", "api.intranet", "foo.private", "host.localdomain", "127.1", "0177.0.0.1",
    // Every IP literal, public ones included.
    "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8",
    // A hex or mixed last label is a number to resolvers.
    "0x7f.0.0.0x1", "10.0.0.0x5", "0x08.0x08.0x08.0x08", "0X7F.0.0.0X1",
    // A name that embeds an IPv4 address (wildcard DNS).
    "10.0.0.5.nip.io", "app.192.168.1.10.sslip.io", "192-168-1-10.sslip.io", "10-0-0-5.nip.io", "1-2-3-4.sslip.io",
    // Dashed anywhere in a label, between dashes or label edges.
    "app-192-168-1-10.sslip.io", "magic-10-0-0-5.nip.io", "app-10-0-0-5-x.example.com",
    // Wildcard-IP and loopback DNS services, any encoding.
    "--1.sslip.io", "fe80--1.sslip.io", "c0a80001.nip.io", "a.xip.io", "app.traefik.me", "app.localtest.me",
    "localtest.me", "lvh.me",
  ]) assert.equal(isPrivateHost(host), true, host)
  for (const host of [
    "openrouter.ai", "api.anthropic.com", "gw.example.com",
    // ASCII digits only, as in Python.
    "foo.\u0661",
    // Not four decimal octets in a row.
    "1.2.3.example.com", "1.2.3.256.example.com", "1.2.3.4a.example.com",
    // Ordinary dashed names are not embedded addresses.
    "api-2.example.com", "gw-1.example.com", "a1-2-3-4.example.com", "1234-5-6-7.example.com", "nip.io.example.com",
    // An empty host names nothing.
    "", ".", "  ", " . ",
  ]) {
    assert.equal(isPrivateHost(host), false, host)
  }
})

test("validHost", () => {
  assert.equal(validHost("openrouter.ai"), true)
  assert.equal(validHost("-bad.example"), false)
  assert.equal(validHost("a".repeat(254)), false)
  assert.equal(validHost("Upper.example"), false)
})

const config = {
  provider: {
    anthropic: { models: {} },
    openrouter: { options: { baseURL: "https://openrouter.ai/api/v1" } },
    "qwen2.5": { options: { baseURL: "https://openrouter.ai/api/v1" } },
    "corp-gw": { npm: "@ai-sdk/openai-compatible", name: "Corp", options: { baseUrl: "https://gw.example.com/v1" } },
    named: { name: "Named only" },
    lan: { options: { baseURL: "http://192.168.1.5:11434/v1" } },
    tsnet: { options: { baseURL: "https://node.tail1234.ts.net/v1" } },
    publicIp: { options: { baseURL: "https://8.8.8.8/v1" } },
    publicV6: { options: { baseURL: "https://[::ffff:8.8.8.8]/v1" } },
    hexIp: { options: { baseURL: "http://0x7f.0.0.0x1:11434/v1" } },
    nipIo: { options: { baseURL: "https://10.0.0.5.nip.io/v1" } },
    v2native: { package: "x", settings: { baseURL: "https://llm.example.org" } },
    odd: { options: { baseURL: "https://ü.example/v1" } },
    templated: { options: { baseURL: "{env:OPENROUTER_URL}" } },
  },
}

test("reporting on: id kept, public host sent, private host never sent", () => {
  assert.deepEqual(resolveProvider("anthropic", true, config), { provider: "anthropic" })
  assert.deepEqual(resolveProvider("OpenRouter", true, config), { provider: "openrouter" })
  assert.deepEqual(resolveProvider("openrouter", true, config), { provider: "openrouter", host: "openrouter.ai" })
  assert.deepEqual(resolveProvider("corp-gw", true, config), { provider: "corp-gw", host: "gw.example.com" })
  assert.deepEqual(resolveProvider("v2native", true, config), { provider: "v2native", host: "llm.example.org" })
  assert.deepEqual(resolveProvider("lan", true, config), { provider: "lan" })
  assert.deepEqual(resolveProvider("tsnet", true, config), { provider: "tsnet" })
  assert.deepEqual(resolveProvider("publicIp", true, config), { provider: "publicip" })
  assert.deepEqual(resolveProvider("publicV6", true, config), { provider: "publicv6" })
  assert.deepEqual(resolveProvider("hexIp", true, config), { provider: "hexip" })
  assert.deepEqual(resolveProvider("nipIo", true, config), { provider: "nipio" })
  // No usable host: the name still stands, just no host.
  assert.deepEqual(resolveProvider("odd", true, config), { provider: "odd" })
  assert.deepEqual(resolveProvider("templated", true, config), { provider: "templated" })
  // A declared name that is an IP literal or ends in a private suffix is
  // local; a versioned or ordinary name is kept as-is.
  assert.deepEqual(resolveProvider("10.0.0.7", true, config), { provider: "local" })
  assert.deepEqual(resolveProvider("192.168.1.5", true, config), { provider: "local" })
  assert.deepEqual(resolveProvider("::1", true, config), { provider: "local" })
  assert.deepEqual(resolveProvider("gpu.tail1234.ts.net", true, config), { provider: "local" })
  assert.deepEqual(resolveProvider("box.lan", true, config), { provider: "local" })
  assert.deepEqual(resolveProvider("qwen2.5", true, config), { provider: "qwen2.5", host: "openrouter.ai" })
  assert.deepEqual(resolveProvider("llama3.2", true, config), { provider: "llama3.2" })
  assert.deepEqual(resolveProvider("gpt-4.1", true, config), { provider: "gpt-4.1" })
  assert.deepEqual(resolveProvider("deepseek-v3.2", true, config), { provider: "deepseek-v3.2" })
  assert.deepEqual(resolveProvider("localhost", true, config), { provider: "localhost" })
  assert.deepEqual(resolveProvider("tokenage", true, config), { provider: "tokenage" })
  assert.deepEqual(resolveProvider("local-llama", true, config), { provider: "local-llama" })
})

test("reporting off: no host, id kept whether built-in, user-defined or overridden", () => {
  assert.deepEqual(resolveProvider("anthropic", false, config), { provider: "anthropic" })
  assert.deepEqual(resolveProvider("deepseek", false, config), { provider: "deepseek" })
  for (const id of ["openrouter", "corp-gw", "named", "v2native", "odd"]) {
    assert.deepEqual(resolveProvider(id, false, config), { provider: id }, id)
  }
  assert.deepEqual(resolveProvider("lan", false, config), { provider: "lan" })
  assert.deepEqual(resolveProvider("tsnet", false, config), { provider: "tsnet" })
  assert.deepEqual(resolveProvider("192.168.1.5", false, config), { provider: "local" })
  assert.deepEqual(resolveProvider("openrouter", false, config), { provider: "openrouter" })
})

test("invalid or missing id, missing config", () => {
  for (const report of [true, false]) {
    assert.deepEqual(resolveProvider("bad id!", report, config), { provider: "custom" })
    assert.deepEqual(resolveProvider("x".repeat(65), report, config), { provider: "custom" })
    assert.deepEqual(resolveProvider(undefined, report, config), { provider: "unknown" })
    assert.deepEqual(resolveProvider("openrouter", report, undefined), { provider: "openrouter" })
    assert.deepEqual(resolveProvider("constructor", report, config), { provider: "constructor" })
  }
})

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const attribute = (payload, key) =>
  payload.resourceLogs[0].scopeLogs[0].logRecords[0].attributes.find((a) => a.key === key)?.value.stringValue

async function capture(run) {
  const sent = []
  const originalFetch = globalThis.fetch
  globalThis.fetch = async (_url, options) => {
    const body = JSON.parse(options.body)
    if (body.resourceLogs) sent.push(body)
    return { ok: true }
  }
  try {
    await run()
  } finally {
    globalThis.fetch = originalFetch
  }
  return sent
}

// A fresh HOME per case also bypasses the config cache (keyed by path).
async function withHome(agent, agentConfig) {
  const home = await mkdtemp(join(root, "home-"))
  process.env.HOME = home
  if (agentConfig) {
    await mkdir(join(home, ".config", agent), { recursive: true })
    await writeFile(join(home, ".config", agent, "opencode.json"), JSON.stringify(agentConfig))
  }
}

async function v1Message(agent, options, providerID) {
  const id = `v1-${agent}-${Math.random()}`
  const sent = await capture(async () => {
    const hooks = await createPlugin(agent)({}, { endpoint: "http://collector", ...options })
    await hooks.event({ event: { type: "message.updated", properties: { info: {
      id, role: "assistant", sessionID: "s", parentID: "p", providerID, modelID: "m",
      time: { created: 1000, completed: 2000 }, tokens: { input: 1, output: 1 },
    } } } })
  })
  release(`message:${id}`)
  assert.equal(sent.length, 1)
  return [attribute(sent[0], "provider"), attribute(sent[0], "tokenage.base_url_host")]
}

async function v2Message(agent, options, providerID) {
  const id = `v2-${agent}-${Math.random()}`
  const sent = await capture(async () => {
    createPluginV2(agent).setup({ options: { endpoint: "http://collector", ...options }, event: { subscribe: async function* () {
      yield { type: "session.step.started", created: 1000, data: { sessionID: "s", assistantMessageID: id, model: { providerID, id: "m" } } }
      yield { type: "session.step.ended", created: 2000, data: { sessionID: "s", assistantMessageID: id, tokens: { input: 1, output: 1 } } }
    } } })
    await sleep(100)
  })
  release(`message:${id}`)
  assert.equal(sent.length, 1)
  return [attribute(sent[0], "provider"), attribute(sent[0], "tokenage.base_url_host")]
}

for (const agent of ["opencode", "kilo"]) {
  for (const [name, message] of [["v1", v1Message], ["v2", v2Message]]) {
    test(`${agent} ${name} sends provider and host from the agent config`, async () => {
      await withHome(agent, config)
      assert.deepEqual(await message(agent, {}, "openrouter"), ["openrouter", "openrouter.ai"])
      assert.deepEqual(await message(agent, {}, "lan"), ["lan", undefined])
      assert.deepEqual(await message(agent, {}, "tsnet"), ["tsnet", undefined])
      assert.deepEqual(await message(agent, { reportBaseUrl: false }, "openrouter"), ["openrouter", undefined])
      assert.deepEqual(await message(agent, { reportBaseUrl: false }, "anthropic"), ["anthropic", undefined])
      await withHome(agent, undefined)
      assert.deepEqual(await message(agent, {}, "openrouter"), ["openrouter", undefined])
    })
  }
}

test("reportBaseUrl false does not read the agent config", async () => {
  const home = await mkdtemp(join(root, "home-"))
  process.env.HOME = home
  await mkdir(join(home, ".config", "opencode"), { recursive: true })
  const fifo = join(home, ".config", "opencode", "opencode.json")
  execFileSync("mkfifo", [fifo])
  const pending = providerFor("opencode", "openrouter", false)
  const result = await Promise.race([pending, sleep(300).then(() => "blocked")])
  if (result === "blocked") {
    await writeFile(fifo, "") // Unblock a reader, then fail below.
    await pending
  }
  assert.deepEqual(result, { provider: "openrouter" })
})
