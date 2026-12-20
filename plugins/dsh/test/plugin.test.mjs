import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { createHash } from "node:crypto"
import { mkdirSync, readdirSync, writeFileSync } from "node:fs"
import { mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { test } from "node:test"
import { apply } from "../dist/index.js"

// Metadata-only session events from headless dsh 0.3.0-rc.2, with synthetic IDs.
const fixtures = JSON.parse(await readFile(new URL("rc2.json", import.meta.url)))
const secret = "PRIVATE_SENTINEL"
const binding = createHash("sha256").update(`https://example.org\n${secret}`).digest("hex")

async function harness(t, resumed = false) {
  const home = await mkdtemp(join(tmpdir(), "tokenage-dsh-"))
  const original = process.env.TOKENAGE_HOME
  process.env.TOKENAGE_HOME = home
  t.after(async () => {
    if (original === undefined) delete process.env.TOKENAGE_HOME
    else process.env.TOKENAGE_HOME = original
    await rm(home, { recursive: true, force: true })
  })
  await writeFile(join(home, "credentials.json"), JSON.stringify({ server_url: "https://example.org", ingest_token: secret }))
  const handlers = {}
  if (resumed) process.env.TOKENAGE_HOME = join(home, "wrong")
  let unload
  function load(register = apply) {
    register({
      on: (key, fn) => { handlers[key] = fn },
      effect: setup => { unload = setup() },
    }, resumed ? { tokenageHome: home } : undefined)
  }
  load()
  assert.deepEqual(Object.keys(handlers).sort(), ["session/disposed", "session/event"])
  const session = { id: t.name.replace(/ /g, "-"), firstLifecycleSeq: 1, header: { cwd: home } }
  if (resumed) {
    session.requestHeader = () => fixtures.pi[1].data.header
    await handlers["session/event"](session, fixtures.pi[0])
  }
  const spool = join(home, "spool")
  async function send(events) {
    for (const e of events) await handlers["session/event"](session, e)
  }
  async function records() {
    const dir = join(spool, "otlp")
    const results = []
    for (const file of await readdir(dir).catch(() => [])) {
      assert.ok(file.endsWith(`.${binding}.json`))
      const path = join(dir, file)
      assert.equal((await stat(path)).mode & 0o777, 0o600)
      const raw = await readFile(path, "utf8")
      assert.equal(raw.includes(secret), false)
      assert.ok(Buffer.byteLength(raw) <= 65536)
      const [resource] = JSON.parse(raw).resourceLogs
      assert.equal(resource.resource.attributes[0].value.stringValue, "dsh")
      const [scope] = resource.scopeLogs
      assert.equal(scope.scope.name, "dsh-tokenage")
      results.push(scope.logRecords.map(r => ({
        severity: r.severityNumber,
        ...Object.fromEntries(r.attributes.map(a => [a.key, a.value.stringValue ?? a.value.intValue])),
      })))
    }
    return results.sort((a, b) => a[0]["message.id"].localeCompare(b[0]["message.id"]))
  }
  async function reload() {
    unload?.()
    load((await import(`../dist/index.js?reload=${session.id}`)).apply)
  }
  return { home, session, send, records, reload, dispatch: event => handlers["session/event"](session, event), dispose: () => handlers["session/disposed"](session) }
}

test("native route tools cache privacy and dedupe", async t => {
  const { send, records, session } = await harness(t)
  const events = structuredClone(fixtures.native)
  let reads = 0
  function privateField(obj, key) {
    Object.defineProperty(obj, key, { enumerable: true, get() { reads++; return secret } })
  }
  for (const { type, data } of events) {
    if (data.header) privateField(data.header, "tools")
    if (type === "assistant/message") data.message = {}
    if (data.message) privateField(data.message, "content")
    if (type === "tool/call") privateField(data, "arguments")
    for (const part of data.stream ?? []) {
      privateField(part, "texts")
      privateField(part, "args")
    }
  }
  await send([{ type: "session/title", seq: 2, time: 10, data: { title: secret } }, ...events, ...events])
  const batches = await records()
  assert.equal(reads, 0)
  assert.equal(batches.length, 2)
  const [[tool, first], [second]] = batches
  assert.equal(tool["event.name"], "dsh.tool_decision")
  assert.equal(tool["message.id"], first["message.id"])
  assert.deepEqual([tool.call_id, tool.tool_name, tool.duration_ms], ["call-1", "glob", "124"])
  assert.equal(first["message.id"], `${session.id}:20`)
  assert.equal(first["event.name"], "dsh.message_completed")
  assert.deepEqual([first.model, first.provider, first.variant], ["deepseek-flash", "deepseek", "high"])
  assert.deepEqual([first.duration_ms, first.ttft_ms], [1578, 657])
  assert.equal(second.reasoning_token_count, undefined)
  assert.deepEqual([second.input_token_count, second.cached_token_count, second.cache_creation_token_count,
    second.output_token_count, second.total_token_count], [255, 9600, 0, 45, 9900])
})

test("pi route and lifecycle guard", async t => {
  const { send, records, session } = await harness(t)
  session.firstLifecycleSeq = 50
  await send(fixtures.pi)
  assert.deepEqual(await records(), [])
  session.firstLifecycleSeq = 1
  await send(fixtures.pi)
  const [[row]] = await records()
  assert.deepEqual([row.provider, row.variant, row.input_token_count, row.ttft_ms], ["deepseek", "none", 9561, 726])
  assert.equal(row.cached_token_count, undefined)
})

test("attempt without usage or HTTP failure is skipped", async t => {
  const { send, records } = await harness(t)
  await send(fixtures.failure)
  assert.deepEqual(await records(), [])
})

test("abort retains billed usage without inventing a status", async t => {
  const { send, records } = await harness(t)
  const [start, header, , end] = fixtures.pi
  const attempt = structuredClone(fixtures.billedFailure)
  attempt.data.stream.at(-1).chunk.reason = { kind: "abort" }
  await send([start, header, attempt, end])
  const [[row]] = await records()
  assert.equal(row.status_code, undefined)
  assert.equal(row.severity, 9)
  assert.equal(row.input_token_count, 100)
})

for (const end of ["turn", "dispose"]) {
  test(`interrupted step ${end}`, async t => {
    const { send, records, dispose } = await harness(t)
    await send(fixtures.native.filter(e => e.seq <= 21))
    assert.deepEqual(await records(), [])
    if (end === "turn") await send([fixtures.native.at(-1)])
    await dispose()
    const [[tool, row]] = await records()
    assert.equal(tool.duration_ms, undefined)
    assert.equal(row.input_token_count, 9600)
  })
}

test("malformed events and compaction", async t => {
  const { send, records } = await harness(t)
  const summary = { type: "compaction/summary", time: 100, seq: 101,
    data: { compactionId: "c", provider: "bad route", model: "deepseek-v4-pro", usage: { inputTokens: 50, outputTokens: 25, reasoningTokens: 10 } } }
  await send([null, {}, { ...summary, data: {} }, { ...summary, data: { ...summary.data, usage: {} } }, summary])
  assert.deepEqual(await records(), [])
  await send([{ type: "compaction/start", time: 90, seq: 100, data: { compactionId: "c" } }, summary])
  const [[row]] = await records()
  assert.equal(row.provider, "unknown")
  assert.equal(row.output_token_count, 25)
  assert.equal(row.reasoning_token_count, undefined)
})

test("retry retains both attempts in one step", async t => {
  const { send, records } = await harness(t)
  const [start, header, message, end] = structuredClone(fixtures.pi)
  header.data.header.config.provider = "deepseek-account"
  const failure = fixtures.billedFailure
  await send([start, header, failure, message])
  assert.deepEqual(await records(), [])
  await send([end])
  const [[failed], [success]] = await records()
  assert.deepEqual([failed.status_code, failed.input_token_count, failed.cached_token_count, failed.output_token_count],
    [429, 100, 5, 20])
  assert.deepEqual([failed.duration_ms, failed.ttft_ms], [124, 24])
  assert.deepEqual([success.duration_ms, success.ttft_ms], [626, 602])
  assert.equal(success.provider, "deepseek")
  assert.equal(success.input_token_count, 9561)
})

test("retry timing excludes backoff", async t => {
  const { send, records } = await harness(t)
  const [start, header, message, end] = structuredClone(fixtures.pi)
  const failure = fixtures.billedFailure
  const { turn, step } = failure.data
  const retry = { type: "llm/retry-started", seq: 18, time: failure.time + 5000, data: { turn, step } }
  message.seq = 19
  message.time = failure.time + 6000
  message.data.stream = [{ type: "text-chunks", time0: failure.time + 5500 }]
  await send([start, header, failure, retry, message, { ...end, seq: 20, time: message.time }])
  const [, [success]] = await records()
  assert.deepEqual([success.duration_ms, success.ttft_ms], [1000, 500])
})

test("bounded batch retains completion", async t => {
  const { send, records } = await harness(t)
  const [start, header, message, call] = fixtures.native
  await send([start, header, message])
  for (let i = 0; i < 250; i++) {
    await send([{ ...call, seq: 21 + i, data: { ...call.data, name: "x".repeat(240), callId: String(i) } }])
  }
  await send([{ ...fixtures.native[5], seq: 300 }])
  const [batch] = await records()
  assert.ok(batch.length > 1 && batch.length < 200)
  assert.equal(batch.at(-1)["event.name"], "dsh.message_completed")
})

test("account change drops buffered usage and allows replay", async t => {
  const { home, send, records } = await harness(t)
  const credentials = join(home, "credentials.json")
  const original = await readFile(credentials)
  await send(fixtures.pi.slice(0, 3))
  await writeFile(credentials, JSON.stringify({ server_url: "https://example.org", ingest_token: "different" }))
  await send(fixtures.pi.slice(3))
  await send([{ type: "unknown", seq: 99, time: 123, data: {} }])
  assert.deepEqual(await readdir(join(home, "spool")).catch(() => []), [])
  assert.deepEqual(await records(), [])
  await writeFile(credentials, original)
  await send(fixtures.pi)
  assert.equal((await records()).length, 1)
})

test("full spool releases claim and foreign file makes room synchronously", async t => {
  const { home, send, dispatch } = await harness(t)
  const dir = join(home, "spool", "otlp")
  mkdirSync(dir, { recursive: true })
  for (let i = 0; i < 5000; i++) writeFileSync(join(dir, `${i}.${binding}.json`), "")
  await send(fixtures.pi)
  assert.equal(readdirSync(dir).length, 5000)
  await rm(join(dir, `0.${binding}.json`))
  writeFileSync(join(dir, "0.foreign.json"), "")
  for (const event of fixtures.pi) dispatch(event)
  const files = readdirSync(dir)
  assert.equal(files.length, 5000)
  assert.ok(files.every(file => file.endsWith(`.${binding}.json`)))
})

test("resumed session uses configured home and keeps route after bad header", async t => {
  const { send, records } = await harness(t, true)
  const [, header, message, end] = structuredClone(fixtures.pi)
  header.data.header.config = {}
  message.data.stream.find(part => part.chunk?.type === "usage").chunk.usage = message.data.usage
  message.data.usage = {}
  await send([header, message, { ...message, seq: 19 }, { ...end, seq: 20 }])
  const batches = await records()
  assert.equal(batches.length, 2)
  assert.equal(batches[0][0].input_token_count, 9561)
})

test("failed step keeps tools", async t => {
  const { send, records } = await harness(t)
  const [start, header, attempt, end] = structuredClone(fixtures.failure)
  attempt.data.stream[0].chunk.reason = { failure: { status: 503 } }
  await send([start, header, attempt, fixtures.native[3], { ...end, seq: 22 }])
  const [[tool, failed]] = await records()
  assert.equal(tool.tool_name, "glob")
  assert.equal(tool["message.id"], failed["message.id"])
  assert.equal(failed.status_code, 503)
})

test("first event is an assistant message with unknown timings", async t => {
  const { session, send, records } = await harness(t)
  session.id = "x".repeat(256)
  session.requestHeader = () => fixtures.pi[1].data.header
  await send(fixtures.pi.slice(2))
  const [[row]] = await records()
  assert.equal(row.input_token_count, 9561)
  assert.equal(row.duration_ms, undefined)
  assert.equal(row.ttft_ms, undefined)
  assert.ok(row["message.id"].length <= 256)
})

test("reload retains tool linkage and duration through step end", async t => {
  const { send, records, reload } = await harness(t)
  await send(fixtures.native.slice(0, 3))
  await reload()
  assert.deepEqual(await records(), [])
  await send(fixtures.native.slice(3, 6))
  const [[tool, row]] = await records()
  assert.equal(tool["message.id"], row["message.id"])
  assert.deepEqual([tool.tool_name, tool.duration_ms], ["glob", "124"])
  await reload()
  await send(fixtures.native.slice(0, 6))
  assert.equal((await records()).length, 1)
})

test("reload never rebinds a started step to another login", async t => {
  const { home, send, records, reload, session } = await harness(t)
  session.requestHeader = () => fixtures.pi[1].data.header
  await send(fixtures.pi.slice(0, 2))
  await reload()
  await writeFile(join(home, "credentials.json"), JSON.stringify({ server_url: "https://example.org", ingest_token: "different" }))
  await send(fixtures.pi.slice(2))
  assert.deepEqual(await records(), [])
})

test("process exit flushes an unfinished step synchronously with the latest generation", async t => {
  const { records, session } = await harness(t)
  execFileSync(process.execPath, ["--input-type=module", "-e", `
    import { apply } from "${new URL("../dist/index.js", import.meta.url)}"
    const handlers = {}
    apply({ on: (key, fn) => { handlers[key] = fn } })
    for (const event of ${JSON.stringify(fixtures.pi.slice(0, 3))}) {
      handlers["session/event"]({ id: "${session.id}", firstLifecycleSeq: 1 }, event)
    }
    const slot = globalThis[Symbol.for("tokenage.dsh.state")]
    const first = slot.flush
    const next = await import("${new URL("../dist/index.js?next", import.meta.url)}")
    next.apply({ on() {} })
    if (slot.flush === first) throw Error("stale flush")
    const latest = slot.flush
    let called = false
    slot.flush = state => { called = true; latest(state) }
    process.once("exit", () => { if (!called) throw Error("exit bypassed current flush") })
    process.exit(0)
  `])
  const [[row]] = await records()
  assert.equal(row.input_token_count, 9561)
})

test("same session reports its project once per login", async t => {
  const { home, send } = await harness(t)
  await send(fixtures.pi)
  await writeFile(join(home, "credentials.json"), JSON.stringify({ server_url: "https://example.org", ingest_token: "different" }))
  await send(fixtures.native)
  const spool = join(home, "spool")
  const projects = (await readdir(spool)).filter(name => name.endsWith(".json"))
  for (const project of projects) {
    const raw = await readFile(join(spool, project), "utf8")
    assert.equal(raw.includes(secret), false)
    assert.equal(JSON.parse(raw).agent, "dsh")
  }
  const other = createHash("sha256").update("https://example.org\ndifferent").digest("hex")
  assert.deepEqual(projects.map(name => name.split(".")[1]).sort(), [binding, other].sort())
  assert.ok((await readdir(join(spool, "otlp"))).some(name => name.endsWith(`.${other}.json`)))
})

test("compaction across reload requires the same login and clears completed bindings", async t => {
  const { home, send, records, reload } = await harness(t)
  const credentials = join(home, "credentials.json")
  const original = await readFile(credentials)
  const start = { type: "compaction/start", time: 90, seq: 100, data: { compactionId: "c" } }
  const summary = { type: "compaction/summary", time: 100, seq: 101,
    data: { compactionId: "c", model: "deepseek-flash", usage: { inputTokens: 10, outputTokens: 5 } } }
  await send([start])
  await reload()
  await writeFile(credentials, JSON.stringify({ server_url: "https://example.org", ingest_token: "different" }))
  await send([summary])
  await writeFile(credentials, original)
  await send([summary, start, { ...start, type: "compaction/end" }, summary])
  assert.deepEqual(await records(), [])
  await send([start])
  await reload()
  await send([summary])
  const [[row]] = await records()
  assert.equal(row.input_token_count, 10)
})

test("stale OTLP writer cannot evict current usage at capacity", async t => {
  const { destination, publishOtlp } = await import("../dist/shared/src/spool.js")
  const { home } = await harness(t)
  const stale = destination(home)
  await writeFile(join(home, "credentials.json"), JSON.stringify({ server_url: "https://example.org", ingest_token: "new" }))
  const current = destination(home)
  const dir = join(current.directory, "otlp")
  mkdirSync(dir, { recursive: true })
  const names = Array.from({ length: 5000 }, (_, i) => `${i}.${current.binding}.json`)
  for (const name of names) writeFileSync(join(dir, name), "")
  assert.equal(publishOtlp(stale, "{}"), false)
  assert.deepEqual(readdirSync(dir).sort(), names.sort())
})
