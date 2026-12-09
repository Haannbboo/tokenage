import { readFile } from "node:fs/promises"
import { BlockList, isIP } from "node:net"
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
]

function blockList(subnets: string[]): BlockList {
  const list = new BlockList()
  for (const subnet of subnets) {
    const [address, prefix] = subnet.split("/")
    list.addSubnet(address, Number(prefix), isIP(address) === 4 ? "ipv4" : "ipv6")
  }
  return list
}

// Python 3.13 ipaddress is_private (networks minus exceptions), which also
// covers loopback, link-local and unspecified; plus 100.64.0.0/10. IPv4 rules
// also match IPv4-mapped IPv6 addresses, as Python's ipv4_mapped does.
const PRIVATE = blockList([
  "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
  "192.0.0.0/24", "192.0.0.170/31", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15",
  "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4", "255.255.255.255/32",
  "::1/128", "::/128", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32", "2002::/16",
  "3fff::/20", "fc00::/7", "fe80::/10",
])
const NOT_PRIVATE = blockList([
  "192.0.0.9/32", "192.0.0.10/32",
  "2001:1::1/128", "2001:1::2/128", "2001:3::/32", "2001:4:112::/48", "2001:20::/28", "2001:30::/28",
])

export function validProvider(value: unknown): value is string {
  return typeof value === "string" && PROVIDER.test(value)
}

export function validHost(value: unknown): value is string {
  return typeof value === "string" && HOST.test(value)
}

// The URL's host: lowercase, no scheme, port, path, query or credentials.
// Hand-parsed like urlsplit: WHATWG URL would punycode non-ASCII hosts, which
// are never sent. An IPv6 literal comes back bare and never passes validHost.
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
    const match = /^\[([^\]]*)\]/.exec(hostinfo)
    if (!match || isIP(match[1].split("%", 1)[0]) !== 6) return
    host = match[1]
  } else {
    host = hostinfo.split(":", 1)[0]
  }
  host = host.toLowerCase().replace(/\.+$/, "")
  // An unexpanded template such as "{env:VAR}" names no host.
  return host && !/[{}]/.test(host) ? host : undefined
}

// Loopback, private, CGNAT/tailnet, link-local, ULA, unspecified, a
// single-label name, or a local-only DNS suffix.
export function isPrivateHost(host: string): boolean {
  host = host.toLowerCase().replace(/\.+$/, "")
  const address = host.includes(":") ? host.split("%", 1)[0] : host
  const family = isIP(address)
  // A numeric last label that is not a canonical IP (127.1, 0177.0.0.1) is
  // read as an address by resolvers.
  if (!family)
    return (
      host === "localhost" ||
      !host.includes(".") ||
      /^\d+$/.test(host.slice(host.lastIndexOf(".") + 1)) ||
      PRIVATE_SUFFIXES.some((s) => host.endsWith(s))
    )
  const type = family === 4 ? "ipv4" : "ipv6"
  return PRIVATE.check(address, type) && !NOT_PRIVATE.check(address, type)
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
