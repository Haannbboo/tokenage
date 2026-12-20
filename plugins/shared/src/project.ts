import { execFile } from "node:child_process"
import { stat } from "node:fs/promises"
import { basename, dirname, isAbsolute } from "node:path"
import { currentDestination, projectDestination, publishProject, type Target } from "./spool.js"
import { MAX_TRACKED_MESSAGES } from "./prompt.js"

export function sanitizeProject(value: string): string | undefined {
  const name = value.trim().normalize("NFC")
  if (!name || name === "." || name === ".." || [...name].length > 100 || /[/\\\p{C}\p{Zl}\p{Zp}]/u.test(name)) return
  return name
}

export async function projectName(directory: string): Promise<string | undefined> {
  if (!isAbsolute(directory)) return
  let name = basename(directory)
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith("GIT_")))
  env.GIT_OPTIONAL_LOCKS = "0"
  // --path-format=absolute needs Git 2.31; older Git falls back to the folder name.
  try {
    const output = await new Promise<string>((resolve, reject) => {
      execFile("git", ["rev-parse", "--is-bare-repository", "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
        { cwd: directory, env, timeout: 650, maxBuffer: 16384 }, (error, stdout) => error ? reject(error) : resolve(stdout))
    })
    const lines = output.replace(/\r?\n$/, "").split(/\r?\n/)
    if (lines.length === 3 && lines[0] === "false" && isAbsolute(lines[1]) && isAbsolute(lines[2])) {
      name = basename(lines[1]) === ".git" ? basename(dirname(lines[1])) : basename(lines[2])
    }
  } catch { /* Local Git is optional; never log directories or hook input. */ }
  return sanitizeProject([...name].slice(0, 100).join(""))
}

type ProjectAttempt = { attempts: number; inFlight: boolean; done: boolean }
const projectKey = Symbol.for("tokenage.plugin.projects")
const shared = globalThis as typeof globalThis & { [projectKey]?: Map<string, ProjectAttempt> }
const projects = shared[projectKey] ??= new Map<string, ProjectAttempt>()

type ProjectOptions = { retryAfterLogin?: boolean; usageTarget?: Target }

export async function reportProject(agent: string, sessionID: unknown, directory: unknown, home?: string,
  { retryAfterLogin = false, usageTarget }: ProjectOptions = {}): Promise<boolean> {
  if (typeof sessionID !== "string" || sessionID.length > 256 || !/^[A-Za-z0-9_.:-]+$/.test(sessionID)) return true
  const sessionKey = `project:${agent}:${sessionID}`
  // Only login-specific keys need a destination before claiming the attempt.
  let target = usageTarget
  if (retryAfterLogin) target ??= await projectDestination(home)
  const key = retryAfterLogin && target ? JSON.stringify([sessionKey, target.directory, target.binding]) : sessionKey
  const state = projects.get(key) ?? { attempts: 0, inFlight: false, done: false }
  if (state.done) return true
  if (state.inFlight || state.attempts >= 3) return false
  state.attempts++
  state.inFlight = true
  projects.set(key, state)
  if (projects.size > MAX_TRACKED_MESSAGES) projects.delete(projects.keys().next().value!)
  try {
    if (typeof directory !== "string" || !isAbsolute(directory)) return state.done = true
    if (!retryAfterLogin) target ??= await projectDestination(home)
    if (!target) return false
    if (!(await stat(directory)).isDirectory()) return state.done = true
    const project = await projectName(directory)
    if (!project) return state.done = true
    const current = await currentDestination(home)
    if (current?.binding !== target.binding || current.directory !== target.directory) return false
    const body = JSON.stringify({ schema_version: 1, agent, session_id: sessionID, project, ts: Date.now() * 1000 })
    return state.done = await publishProject(target, body)
  } catch { return false /* Fail open; metadata is never printed. */ }
  finally { state.inFlight = false }
}
