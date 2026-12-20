import { createHash } from "node:crypto"
import { claim, release } from "./shared/src/dedupe.js"
import { buildOtlpPayload, buildToolEventPayload, type OtlpPayloadParams } from "./shared/src/otlp.js"
import { reportProject } from "./shared/src/project.js"
import { resolveProvider, validProvider } from "./shared/src/provider.js"
import { destination, publishOtlp } from "./shared/src/spool.js"

export const name = "tokenage"
type Data = Record<string, any>
type Route = Pick<OtlpPayloadParams, "model" | "provider" | "variant">
type Tool = { callId: string; toolName: string; timestampMs: number; durationMs?: number }
type Step = {
  turn: number
  start?: number
  binding?: string
  records: Map<number, OtlpPayloadParams>
  tools: Map<string, Tool>
}
type State = { home?: string; route?: Route; steps: Map<string, Step>; compactions: Map<string, string> }

function count(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
}

function label(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= 256
}

function route(config: Data): Route | undefined {
  if (!label(config?.model)) return
  const id = config.provider
  const provider = ["deepseek-official", "deepseek-account", "deepseek"].includes(id)
    ? "deepseek"
    : validProvider(id) ? resolveProvider(id, false, undefined).provider : "unknown"
  const effort = config.reasoningEffort
  const variant = effort === "off" ? "none" : ["low", "medium", "high", "max"].includes(effort) ? effort : undefined
  return { model: config.model, provider, variant }
}

function firstToken(stream: unknown): number | undefined {
  if (!Array.isArray(stream)) return
  for (const record of stream) {
    if (["text-chunks", "reasoning-chunks", "tool-call-chunks"].includes(record?.type) && count(record.time0)) {
      return record.time0
    }
    if (record?.type === "chunk" && ["text-delta", "reasoning-delta", "tool-call-delta"].includes(record.chunk?.type)
        && count(record.time)) return record.time
  }
}

function validUsage(usage?: Data): boolean {
  return count(usage?.inputTokens) && count(usage?.outputTokens)
}

function completion(sessionId: string, event: Data, config?: Route, start?: number): OtlpPayloadParams | undefined {
  if (!config) return
  const failed = event.type === "assistant/attempt"
  let streamUsage: Data | undefined
  let status: unknown
  if (Array.isArray(event.data.stream)) {
    for (const record of event.data.stream) {
      if (record?.type !== "chunk") continue
      const chunk = record.chunk
      if (chunk?.type === "usage") streamUsage = chunk.usage
      if (chunk?.type === "finish") status = chunk.reason?.failure?.status
    }
  }
  const usage = !failed && validUsage(event.data.usage) ? event.data.usage : streamUsage
  const statusCode = failed && count(status) && status >= 400 && status <= 599 ? status : null
  if (!validUsage(usage) && statusCode == null) return
  const messageId = `${sessionId}:${event.seq}`
  const first = start == null ? undefined : firstToken(event.data.stream)
  return {
    ...config, sessionId, timestampMs: event.time,
    messageId: messageId.length <= 256 ? messageId : createHash("sha256").update(messageId).digest("hex"),
    promptLength: null,
    inputTokens: count(usage?.inputTokens) ? usage.inputTokens : null,
    outputTokens: count(usage?.outputTokens) ? usage.outputTokens : null,
    // Both DeepSeek adapters already count reasoning in output.
    reasoningTokens: null,
    cachedTokens: count(usage?.cacheReadTokens) ? usage.cacheReadTokens : null,
    cacheCreationTokens: count(usage?.cacheWriteTokens) ? usage.cacheWriteTokens : null,
    totalTokens: count(usage?.totalTokens) ? usage.totalTokens : null,
    durationMs: start != null && event.time >= start ? event.time - start : null,
    ttftMs: start != null && first != null && first >= start && first <= event.time ? first - start : null,
    statusCode, errorName: null,
  }
}

function emit(target: ReturnType<typeof destination>, message?: OtlpPayloadParams, tools?: Map<string, Tool>) {
  if (!target || !message) return
  const key = `dsh:${message.messageId}`
  if (!claim(key)) return
  let published = false
  try {
    const payload = buildOtlpPayload(message, "dsh")
    const records = payload.resourceLogs[0].scopeLogs[0].logRecords
    // Spool files can drain in any order. Keep each completion last in its
    // own batch, dropping excess tools before sacrificing the usage record.
    let size = Buffer.byteLength(JSON.stringify(payload))
    if (size > 65536) return
    const { sessionId, messageId } = message
    for (const tool of tools?.values() ?? []) {
      const decision = buildToolEventPayload({ ...tool, sessionId, messageId }, "dsh")
      const record = decision.resourceLogs[0].scopeLogs[0].logRecords[0]
      size += 1 + Buffer.byteLength(JSON.stringify(record))
      if (size > 65536 || records.length >= 200) break
      records.splice(-1, 0, record)
    }
    published = publishOtlp(target, JSON.stringify(payload))
    if (published) return target
  } catch { /* Tracking must never interrupt dsh or log session data. */ }
  finally { if (!published) release(key) }
}

function finish(state: State, step: Step) {
  const target = destination(state.home)
  // A step belongs to its first login snapshot. Drop it if the login changed, even across reloads.
  if (!target || target.binding !== step.binding) return
  const records = [...step.records.values()]
  const owner = records.filter(record => record.statusCode == null).at(-1) ?? records.at(-1)
  let published
  for (const record of records) {
    published = emit(target, record, record === owner ? step.tools : undefined) ?? published
  }
  return published
}

function flush(state: State, turn?: number) {
  let published
  for (const [key, step] of state.steps) {
    if (turn != null && step.turn !== turn) continue
    state.steps.delete(key)
    published = finish(state, step) ?? published
  }
  return published
}

const observedTypes = new Set([
  "request/header", "compaction/start", "compaction/summary", "compaction/end", "turn/end", "step/start", "step/end",
  "llm/retry-started", "assistant/attempt", "assistant/message", "tool/call", "tool/result",
])

function observe(id: string, state: State, event: Data) {
  const { type, time } = event
  if (!observedTypes.has(type)) return
  const data = event.data
  if (!data || !count(time)) return
  if (type === "request/header") {
    const next = route(data.header?.config)
    if (next) state.route = next
    for (const step of state.steps.values()) step.start = Math.max(step.start ?? time, time)
    return
  }
  if (type.startsWith("compaction/")) {
    const key = data.compactionId
    if (!label(key)) return
    const binding = state.compactions.get(key)
    state.compactions.delete(key)
    if (type === "compaction/end") return
    const target = destination(state.home)
    if (!target) return
    if (type === "compaction/start") state.compactions.set(key, target.binding)
    else if (binding === target.binding) return emit(target, completion(id, event, route(data)))
    return
  }
  if (!count(data.turn)) return
  if (type === "turn/end") return flush(state, data.turn)
  if (!count(data.step)) return
  const key = `${data.turn}:${data.step}`
  let step = state.steps.get(key)
  if (!step) {
    if (type === "step/end") return
    // A live session can predate this plugin instance. Its start time is unknown.
    step = { turn: data.turn, start: type === "step/start" ? time : undefined,
      binding: destination(state.home)?.binding, records: new Map(), tools: new Map() }
    state.steps.set(key, step)
  }
  switch (type) {
    case "llm/retry-started":
      step.start = Math.max(step.start ?? time, time)
      break
    case "assistant/attempt":
    case "assistant/message": {
      if (step.records.has(event.seq)) return
      const record = completion(id, event, state.route, step.start)
      if (record) step.records.set(event.seq, record)
      step.start = Math.max(step.start ?? time, time)
      break
    }
    case "tool/call":
      if (label(data.callId) && label(data.name) && step.tools.size < 199) {
        step.tools.set(data.callId, { callId: data.callId, toolName: data.name, timestampMs: time })
      }
      break
    case "tool/result": {
      // Like dsh toolMs, tool/call to tool/result includes approval waits and in-order commit queueing.
      const tool = step.tools.get(data.message?.toolCallId)
      if (tool && time >= tool.timestampMs) tool.durationMs = time - tool.timestampMs
      break
    }
    case "step/end":
      state.steps.delete(key)
      return finish(state, step)
  }
}

// Cordis can replace the plugin mid-step. Only session disposal or process
// exit ends unfinished work. Claims already survive reloads in shared/dedupe.
const stateKey = Symbol.for("tokenage.dsh.state")
type Slot = { sessions: Map<string, State>; flush: typeof flush }
const shared = globalThis as typeof globalThis & { [stateKey]?: Slot }

export function apply(ctx: {
  on(event: string, callback: (session: Data, event: Data) => void): void
}, config?: { tokenageHome?: string }) {
  const home = config?.tokenageHome
  const previous = shared[stateKey]
  if (!previous || previous instanceof Map) {
    // Older builds captured their Map directly in the exit handler.
    const sessions = new Map<string, State>(previous instanceof Map ? previous : [])
    if (previous instanceof Map) previous.clear()
    const slot: Slot = shared[stateKey] = { sessions, flush }
    process.once("exit", () => {
      for (const state of slot.sessions.values()) slot.flush(state)
      slot.sessions.clear()
    })
  } else previous.flush = flush
  const { sessions } = shared[stateKey]!
  for (const state of sessions.values()) state.home = home
  function report(session: Data, usageTarget: ReturnType<typeof destination>) {
    if (usageTarget) return reportProject("dsh", session.id, session.header?.cwd, home, { retryAfterLogin: true, usageTarget })
  }
  ctx.on("session/event", (session, event) => {
    try {
      if (!label(session?.id) || !count(event?.seq) || event.seq < session.firstLifecycleSeq) return
      let state = sessions.get(session.id)
      if (!state) {
        state = { home, route: route(session.requestHeader?.()?.config), steps: new Map(), compactions: new Map() }
        sessions.set(session.id, state)
      }
      return report(session, observe(session.id, state, event))
    } catch { /* Ignore incompatible event shapes. */ }
  })
  ctx.on("session/disposed", session => {
    const state = sessions.get(session?.id)
    if (!state) return
    sessions.delete(session.id)
    return report(session, flush(state))
  })
}
