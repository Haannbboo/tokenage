import { claim } from "./shared/src/dedupe.js"
import { buildOtlpPayload, buildToolEventPayload, type OtlpPayloadParams } from "./shared/src/otlp.js"
import { reportProject } from "./shared/src/project.js"
import { resolveProvider, validProvider } from "./shared/src/provider.js"
import { destination, publish } from "./shared/src/spool.js"

export const name = "tokenage"
type Data = Record<string, any>
type Route = Pick<OtlpPayloadParams, "model" | "provider" | "variant">
type Tool = { callId: string; toolName: string; timestampMs: number; durationMs?: number }
type Step = {
  turn: number
  start: number
  attempts: Map<number, OtlpPayloadParams>
  message?: OtlpPayloadParams
  tools: Map<string, Tool>
}
type State = { route?: Route; steps: Map<string, Step> }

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

function completion(sessionId: string, event: Data, config?: Route, start?: number): OtlpPayloadParams | undefined {
  if (!config) return
  const failed = event.type === "assistant/attempt"
  const usage = failed ? undefined : event.data.usage
  if (!failed && (!count(usage?.inputTokens) || !count(usage.outputTokens))) return
  const first = start == null ? undefined : firstToken(event.data.stream)
  return {
    ...config, sessionId, messageId: `${sessionId}:${event.seq}`, timestampMs: event.time,
    promptLength: null,
    inputTokens: usage?.inputTokens ?? null,
    outputTokens: usage?.outputTokens ?? null,
    // Both DeepSeek adapters already count reasoning in output.
    reasoningTokens: null,
    cachedTokens: count(usage?.cacheReadTokens) ? usage.cacheReadTokens : null,
    cacheCreationTokens: count(usage?.cacheWriteTokens) ? usage.cacheWriteTokens : null,
    totalTokens: count(usage?.totalTokens) ? usage.totalTokens : null,
    durationMs: start != null && event.time >= start ? event.time - start : null,
    ttftMs: start != null && first != null && first >= start && first <= event.time ? first - start : null,
    statusCode: failed ? 500 : null, errorName: null,
  }
}

async function emit(message?: OtlpPayloadParams, tools?: Map<string, Tool>) {
  if (!message || !claim(`dsh:${message.messageId}`)) return
  try {
    const target = await destination()
    if (!target) return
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
    await publish(target, JSON.stringify(payload), "otlp")
  } catch { /* Tracking must never interrupt dsh or log session data. */ }
}

function finish(step: Step) {
  const pending = Array.from(step.attempts.values(), attempt => emit(attempt))
  pending.push(emit(step.message, step.tools))
  return Promise.all(pending)
}

function flush(state: State, turn?: number) {
  const pending = []
  for (const [key, step] of state.steps) {
    if (turn != null && step.turn !== turn) continue
    state.steps.delete(key)
    pending.push(finish(step))
  }
  return Promise.all(pending)
}

const observedTypes = new Set([
  "request/header", "compaction/summary", "turn/end", "step/start", "step/end",
  "assistant/attempt", "assistant/message", "tool/call", "tool/result",
])

function observe(id: string, state: State, event: Data) {
  const { type, time } = event
  if (!observedTypes.has(type)) return
  const data = event.data
  if (!data || !count(time)) return
  if (type === "request/header") {
    state.route = route(data.header?.config)
    return
  }
  if (type === "compaction/summary") return emit(completion(id, event, route(data)))
  if (!count(data.turn)) return
  if (type === "turn/end") return flush(state, data.turn)
  if (!count(data.step)) return
  const key = `${data.turn}:${data.step}`
  const step = state.steps.get(key)
  if (type === "step/start" && !step) {
    state.steps.set(key, { turn: data.turn, start: time, attempts: new Map(), tools: new Map() })
    return
  }
  if (!step) return
  switch (type) {
    case "assistant/attempt": {
      // A retry can succeed in the same step.
      const attempt = completion(id, event, state.route, step.start)
      if (attempt) step.attempts.set(event.seq, attempt)
      break
    }
    case "assistant/message":
      step.message = completion(id, event, state.route, step.start)
      break
    case "tool/call":
      if (label(data.callId) && label(data.name) && step.tools.size < 199) {
        step.tools.set(data.callId, { callId: data.callId, toolName: data.name, timestampMs: time })
      }
      break
    case "tool/result": {
      const tool = step.tools.get(data.message?.toolCallId)
      if (tool && time >= tool.timestampMs) tool.durationMs = time - tool.timestampMs
      break
    }
    case "step/end":
      state.steps.delete(key)
      return finish(step)
  }
}

export function apply(ctx: { on(event: string, callback: (session: Data, event: Data) => void): void }) {
  const sessions = new Map<string, State>()
  ctx.on("session/created", session => {
    if (label(session?.id)) return reportProject("dsh", session.id, session.header?.cwd)
  })
  ctx.on("session/event", (session, event) => {
    try {
      if (!label(session?.id) || !count(event?.seq) || event.seq < session.firstLifecycleSeq) return
      const state = sessions.get(session.id) ?? { steps: new Map<string, Step>() }
      sessions.set(session.id, state)
      return observe(session.id, state, event)
    } catch { /* Ignore incompatible event shapes. */ }
  })
  ctx.on("session/disposed", session => {
    const state = sessions.get(session?.id)
    if (!state) return
    sessions.delete(session.id)
    return flush(state)
  })
}
