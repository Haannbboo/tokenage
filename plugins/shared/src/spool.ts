import { createHash, randomUUID } from "node:crypto"
import { chmodSync, lstatSync, mkdirSync, readFileSync, readdirSync, renameSync, unlinkSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

// Match client.agy_hooks.binding_of. Keep the login snapshot across async work.
export function destination(raw = process.env.TOKENAGE_HOME || "~/.tokenage") {
  const home = raw === "~" || raw.startsWith("~/") ? join(homedir(), raw.slice(1)) : raw
  try {
    const { server_url, ingest_token } = JSON.parse(readFileSync(join(home, "credentials.json"), "utf8"))
    if (typeof server_url !== "string" || typeof ingest_token !== "string" || !server_url || !ingest_token) return
    const binding = createHash("sha256").update(`${server_url}\n${ingest_token}`).digest("hex")
    return { directory: join(home, "spool"), binding }
  } catch { return }
}

function hasSpace(directory: string, binding: string, limit: number) {
  const files = () => readdirSync(directory).filter(name => name.endsWith(".json"))
  const paths = files()
  if (paths.length < limit) return true
  // As in agy_hooks, reclaim only as many previous-login files as needed.
  const foreign = paths.filter(name => name.split(".").at(-2) !== binding)
    .map(name => join(directory, name))
    .map(path => ({ path, time: lstatSync(path, { throwIfNoEntry: false })?.mtimeMs ?? 0 }))
    .sort((a, b) => a.time - b.time)
  for (const { path } of foreign.slice(0, paths.length - limit + 1)) {
    try { unlinkSync(path) } catch { /* Recount after concurrent drains. */ }
  }
  return files().length < limit
}

// Headless dsh can exit immediately after dispatching the final event.
export function publish(
  target: { directory: string; binding: string },
  body: string,
  kind: "project" | "otlp",
): boolean {
  let temporary: string | undefined
  try {
    let directory = target.directory
    for (const part of kind === "otlp" ? ["", "otlp"] : [""]) {
      directory = join(directory, part)
      mkdirSync(directory, { recursive: true, mode: 0o700 })
      if (lstatSync(directory).isSymbolicLink()) return false
      chmodSync(directory, 0o700)
    }
    if (!hasSpace(directory, target.binding, kind === "otlp" ? 5000 : 1000)) return false
    const name = `${randomUUID()}.${target.binding}`
    temporary = join(directory, `.${name}.tmp`)
    writeFileSync(temporary, body, { flag: "wx", mode: 0o600 })
    renameSync(temporary, join(directory, `${name}.json`))
    return true
  } catch {
    if (temporary) {
      try { unlinkSync(temporary) } catch { /* Best effort. */ }
    }
    return false
  }
}
