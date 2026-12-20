import { createHash, randomUUID } from "node:crypto"
import { chmod, lstat, mkdir, open, readFile, readdir, rename, unlink } from "node:fs/promises"
import { homedir } from "node:os"
import { join } from "node:path"

// Match client.agy_hooks.binding_of. Keep the login snapshot across async work.
export async function destination() {
  const raw = process.env.TOKENAGE_HOME || "~/.tokenage"
  const home = raw === "~" || raw.startsWith("~/") ? join(homedir(), raw.slice(1)) : raw
  const { server_url, ingest_token } = JSON.parse(await readFile(join(home, "credentials.json"), "utf8"))
  if (typeof server_url !== "string" || typeof ingest_token !== "string" || !server_url || !ingest_token) return
  const binding = createHash("sha256").update(`${server_url}\n${ingest_token}`).digest("hex")
  return { directory: join(home, "spool"), binding }
}

export async function publish(
  target: { directory: string; binding: string },
  body: string,
  kind: "project" | "otlp",
): Promise<boolean> {
  let temporary: string | undefined
  try {
    let directory = target.directory
    for (const part of kind === "otlp" ? ["", "otlp"] : [""]) {
      directory = join(directory, part)
      await mkdir(directory, { recursive: true, mode: 0o700 })
      if ((await lstat(directory)).isSymbolicLink()) return false
      await chmod(directory, 0o700)
    }
    const limit = kind === "otlp" ? 5000 : 1000
    if ((await readdir(directory)).filter(name => name.endsWith(".json")).length >= limit) return false
    const name = `${randomUUID()}.${target.binding}`
    temporary = join(directory, `.${name}.tmp`)
    const file = await open(temporary, "wx", 0o600)
    try {
      await file.writeFile(body)
    } finally { await file.close() }
    await rename(temporary, join(directory, `${name}.json`))
    return true
  } finally {
    if (temporary) await unlink(temporary).catch(() => {})
  }
}
