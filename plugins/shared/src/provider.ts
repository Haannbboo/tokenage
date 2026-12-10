import { readFile } from "node:fs/promises"
import { isIP } from "node:net"
import { homedir } from "node:os"
import { join } from "node:path"

// Mirrors protocol/provider.py; keep the two in step.

export const HOST_ATTRIBUTE = "tokenage.base_url_host"

const PROVIDER = /^[a-z0-9._-]{1,64}$/
const LABEL = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
const HOST = new RegExp(`^(?=.{1,253}$)${LABEL}(?:\\.${LABEL})*$`)
const PRIVATE_SUFFIXES = [
  ".local",
  ".internal",
  ".lan",
  ".ts.net",
  ".localhost",
  ".localdomain",
  ".home.arpa",
  ".corp",
  ".intranet",
  ".private",
  // Wildcard-DNS services that resolve a name to the IP it embeds, in any
  // form (dashed, hex, IPv6), or to loopback.
  ".nip.io",
  ".sslip.io",
  ".xip.io",
  ".traefik.me",
  ".localtest.me",
  ".lvh.me",
]
// A last label a resolver reads as a number (WHATWG "ends in a number"):
// 127.1, 0177.0.0.1, 0x7f.0.0.0x1. ASCII only, as in Python.
const NUMERIC_LABEL = /^(?:0x[0-9a-f]*|[0-9]+)$/
// Four decimal octets embedded in a name: dotted as whole labels
// (10.0.0.5.example), or dashed anywhere in a label between dashes or label
// edges (app-192-168-1-10.example). The flanks keep api-2.example.com public.
const OCTET = "(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])"
const EMBEDDED_IPV4 = new RegExp(
  `(?<![^.])${OCTET}(?:\\.${OCTET}){3}(?![^.])|(?<![^.-])${OCTET}(?:-${OCTET}){3}(?![^.-])`,
)

export function validProvider(value: unknown): value is string {
  return typeof value === "string" && PROVIDER.test(value)
}

export function validHost(value: unknown): value is string {
  return typeof value === "string" && HOST.test(value)
}

// The URL's host: lowercase, no scheme, port, path, query or credentials.
// Hand-parsed like urlsplit: WHATWG URL would punycode non-ASCII hosts, which
// are never sent. An IPv6 literal comes back bare; like every IP it is private.
export function baseUrlHost(url: unknown): string | undefined {
  if (typeof url !== "string" || !url.trim()) return
  let text = url.trim().replace(/[\t\r\n]/g, "")
  if (text.includes("://")) {
    const scheme = /^[a-z][a-z0-9+.-]*:\/\//i.exec(text)
    if (!scheme) return
    text = text.slice(scheme[0].length)
  }
  const netloc = text.split(/[/?#]/, 1)[0]
  const hostinfo = netloc.slice(netloc.lastIndexOf("@") + 1)
  let host: string
  if (hostinfo.includes("[") || hostinfo.includes("]")) {
    // Like urlsplit: only a port may follow the closing bracket.
    const match = /^\[([^\]]*)\](?=:|$)/.exec(hostinfo)
    if (!match || isIP(match[1].split("%", 1)[0]) !== 6) return
    host = match[1]
  } else {
    host = hostinfo.split(":", 1)[0]
  }
  host = host.toLowerCase().replace(/\.+$/, "")
  // An unexpanded template such as "{env:VAR}" names no host.
  return host && !/[{}]/.test(host) ? host : undefined
}

// Any IP literal (a raw address is no provider name and can identify the
// user's own machine or network), a name that embeds an IPv4 address
// (10.0.0.5.example, app-192-168-1-10.example), localhost, a single-label
// name, a numeric last label (127.1, 0x7f.0.0.0x1: resolvers read them as
// addresses), or a local-only or wildcard-IP DNS suffix. An empty host is not
// private: it names nothing.
export function isPrivateHost(host: string): boolean {
  host = host.trim().toLowerCase().replace(/^\.+|\.+$/g, "")
  if (!host) return false
  if (isIP(host.includes(":") ? host.split("%", 1)[0] : host)) return true
  return (
    host === "localhost" ||
    !host.includes(".") ||
    NUMERIC_LABEL.test(host.slice(host.lastIndexOf(".") + 1)) ||
    EMBEDDED_IPV4.test(host) ||
    PRIVATE_SUFFIXES.some((s) => `.${host}`.endsWith(s))
  )
}

const CONFIG_TTL_MS = 5_000
let cached: { path: string; at: number; config: Promise<any> } | undefined

// The agent's config, where setup registers the plugin. Never logged: it can
// hold API keys.
function readConfig(clientSource: string): Promise<any> {
  const path = join(homedir(), ".config", clientSource, "opencode.json")
  const now = Date.now()
  if (!cached || cached.path !== path || now - cached.at > CONFIG_TTL_MS) {
    cached = { path, at: now, config: readFile(path, "utf8").then(JSON.parse).catch(() => undefined) }
  }
  return cached.config
}

// (provider, host) for an assistant message. `config` is the parsed agent
// config (or undefined). A config entry with its own base URL, package or
// name is user-defined or overridden: with reporting off it is `custom`.
// OpenCode 2 also accepts its native `settings.baseURL` and `package`.
export function resolveProvider(
  providerID: unknown,
  reportBaseUrl: boolean,
  config: any,
): { provider: string; host?: string } {
  const id = typeof providerID === "string" ? providerID.trim().toLowerCase() || "unknown" : "unknown"
  const providers = config?.provider
  const entry =
    typeof providerID === "string" && providers && typeof providers === "object" && Object.hasOwn(providers, providerID)
      ? providers[providerID]
      : undefined
  const url = [entry?.options?.baseURL, entry?.options?.baseUrl, entry?.settings?.baseURL].find(
    (value) => typeof value === "string" && value.trim(),
  )
  const host = baseUrlHost(url)
  if (host && isPrivateHost(host)) return { provider: "local" }
  if (!validProvider(id)) return { provider: "custom" }
  if (reportBaseUrl) {
    if (url === undefined) return { provider: id }
    // A base URL with no usable host is still an override, as in Python.
    return validHost(host) ? { provider: id, host } : { provider: "custom" }
  }
  const overridden = url !== undefined || entry?.npm != null || entry?.package != null || entry?.name != null
  return { provider: overridden ? "custom" : id }
}

export async function providerFor(
  clientSource: string,
  providerID: unknown,
  reportBaseUrl: boolean,
): Promise<{ provider: string; host?: string }> {
  return resolveProvider(providerID, reportBaseUrl, await readConfig(clientSource))
}
