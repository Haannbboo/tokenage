import { createHash, randomUUID } from "node:crypto"
import { chmodSync, lstatSync, mkdirSync, readFileSync, readdirSync, renameSync, unlinkSync, writeFileSync } from "node:fs"
import { chmod, lstat, mkdir, readdir, readFile, rename, stat, unlink, writeFile } from "node:fs/promises"
import { homedir } from "node:os"
import { dirname, join, resolve } from "node:path"

function trackerHome(raw = process.env.TOKENAGE_HOME || "~/.tokenage") {
  return raw === "~" || raw.startsWith("~/") ? join(homedir(), raw.slice(1)) : raw
}

// Cache only the project dedupe lookup. Always re-read the login before publishing.
let lastProject: { key: string; target: Target } | undefined
export async function projectDestination(raw?: string) {
  const home = resolve(trackerHome(raw))
  try {
    const file = await stat(join(home, "credentials.json"), { bigint: true })
    const key = [home, file.dev, file.ino, file.size, file.mtimeNs, file.ctimeNs].join(":")
    if (lastProject?.key === key) return lastProject.target
    const target = await currentDestination(home)
    if (target) lastProject = { key, target }
    return target
  } catch { return }
}

// Match client.agy_hooks.binding_of. Keep the login snapshot across async work.
export function destination(raw?: string) {
  const home = trackerHome(raw)
  try {
    return parseDestination(home, readFileSync(join(home, "credentials.json"), "utf8"))
  } catch { return }
}

export async function currentDestination(raw?: string) {
  const home = trackerHome(raw)
  try {
    return parseDestination(home, await readFile(join(home, "credentials.json"), "utf8"))
  } catch { return }
}

function parseDestination(home: string, credentials: string) {
  const { server_url, ingest_token } = JSON.parse(credentials)
  if (typeof server_url !== "string" || typeof ingest_token !== "string" || !server_url || !ingest_token) return
  const binding = createHash("sha256").update(`${server_url}\n${ingest_token}`).digest("hex")
  return { directory: resolve(home, "spool"), binding }
}

export type Target = { directory: string; binding: string }

// As in agy_hooks, reclaim only as many previous-login files as needed.
function foreignPaths(directory: string, binding: string, names: string[]) {
  return names.filter(name => name.split(".").at(-2) !== binding).map(name => join(directory, name))
}

function oldest(files: { path: string; time: number }[], count: number) {
  return files.sort((a, b) => a.time - b.time).slice(0, count)
}

export async function publishProject({ directory, binding }: Target, body: string): Promise<boolean> {
  const name = `${randomUUID()}.${binding}`
  const temporary = join(directory, `.${name}.tmp`)
  try {
    await mkdir(directory, { recursive: true, mode: 0o700 })
    if ((await lstat(directory)).isSymbolicLink()) return false
    await chmod(directory, 0o700)
    const files = async () => (await readdir(directory)).filter(name => name.endsWith(".json"))
    const paths = await files()
    if (paths.length >= 1000) {
      const foreign = await Promise.all(foreignPaths(directory, binding, paths).map(async path => ({
        path, time: (await lstat(path).catch(() => undefined))?.mtimeMs ?? 0,
      })))
      for (const { path } of oldest(foreign, paths.length - 1000 + 1)) {
        // A login change while listing files can make this writer stale.
        if ((await currentDestination(dirname(directory)))?.binding !== binding) return false
        await unlink(path).catch(() => {})
      }
      if ((await files()).length >= 1000) return false
    }
    try {
      await writeFile(temporary, body, { flag: "wx", mode: 0o600 })
      await rename(temporary, join(directory, `${name}.json`))
      return true
    } catch {
      await unlink(temporary).catch(() => {})
      return false
    }
  } catch { return false }
}

// Headless dsh can exit immediately after dispatching the final event.
export function publishOtlp(target: Target, body: string): boolean {
  let temporary: string | undefined
  try {
    let directory = target.directory
    for (const part of ["", "otlp"]) {
      directory = join(directory, part)
      mkdirSync(directory, { recursive: true, mode: 0o700 })
      if (lstatSync(directory).isSymbolicLink()) return false
      chmodSync(directory, 0o700)
    }
    const files = () => readdirSync(directory).filter(name => name.endsWith(".json"))
    const paths = files()
    if (paths.length >= 5000) {
      const foreign = foreignPaths(directory, target.binding, paths)
        .map(path => ({ path, time: lstatSync(path, { throwIfNoEntry: false })?.mtimeMs ?? 0 }))
      for (const { path } of oldest(foreign, paths.length - 5000 + 1)) {
        if (destination(dirname(target.directory))?.binding !== target.binding) return false
        try { unlinkSync(path) } catch { /* Recount after concurrent drains. */ }
      }
      if (files().length >= 5000) return false
    }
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
