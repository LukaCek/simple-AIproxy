import { spawn } from "node:child_process"
import { once } from "node:events"
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises"
import { createServer } from "node:http"
import { tmpdir } from "node:os"
import { join, resolve, dirname } from "node:path"
import { fileURLToPath } from "node:url"
import assert from "node:assert/strict"

const binary = process.argv[2] ? resolve(process.argv[2]) : "opencode"
const directory = await mkdtemp(join(tmpdir(), "simpleai-oc-smoke-"))
const requests = []
const reply = (res, status, body, headers = {}) => {
  res.writeHead(status, { "content-type": "application/json", ...headers })
  res.end(JSON.stringify(body))
}
const server = createServer(async (req, res) => {
  if (req.url !== "/v1/chat/completions" || req.method !== "POST") {
    reply(res, 404, { error: "Unexpected test route" })
    return
  }
  let raw = ""
  for await (const chunk of req) raw += chunk
  const isSessionRequest = JSON.parse(raw).messages.some(m => m.role === "user" && m.content === "Return one test word.")
  if (isSessionRequest) requests.push(performance.now())
  if (isSessionRequest && requests.length === 1) {
    reply(res, 429, { error: { message: "Synthetic rate limit", type: "rate_limit_error" } }, { "retry-after": "3" })
    return
  }
  const base = { id: "chatcmpl-fixture", object: "chat.completion.chunk", created: 1, model: "fixture" }
  res.writeHead(200, { "content-type": "text/event-stream" })
  res.end(
    "data: " + JSON.stringify({ ...base, choices: [{ index: 0, delta: { role: "assistant", content: isSessionRequest ? "fixture-recovered" : "Fixture title" }, finish_reason: null }] }) + "\n\n" +
    "data: " + JSON.stringify({ ...base, choices: [{ index: 0, delta: {}, finish_reason: "stop" }] }) + "\n\n" +
    "data: [DONE]\n\n",
  )
})

try {
  server.listen(0, "127.0.0.1")
  await once(server, "listening")
  const config = {
    model: "mock-proxy/fixture",
    plugins: [{ package: dirname(fileURLToPath(import.meta.url)), options: { providerIDs: ["mock-proxy"] } }],
    providers: { "mock-proxy": {
      env: ["FIXTURE_PROXY_KEY"],
      package: "@opencode/ai/providers/openai-compatible",
      settings: { baseURL: "http://127.0.0.1:" + server.address().port + "/v1" },
      models: { fixture: { modelID: "fixture", name: "Fixture" } },
    } },
  }
  const paths = Object.fromEntries(["CONFIG","CACHE","DATA","STATE"].map(k => ["XDG_" + k + "_HOME", join(directory,k)]))
  for (const p of Object.values(paths)) await mkdir(p)
  await writeFile(join(directory,"opencode.json"), JSON.stringify(config))
  const child = spawn(binary, ["--standalone", "run", "--format", "json", "--model", "mock-proxy/fixture", "Return one test word."], {
    cwd: directory,
    env: { ...process.env, ...paths, HOME: directory, FIXTURE_PROXY_KEY: "synthetic-only" },
  })
  let output = ""
  child.stdout.on("data", data => { output += data })
  child.stderr.on("data", data => { output += data })
  const kill = setTimeout(() => child.kill("SIGKILL"), 45_000)
  let code
  try { [code] = await once(child, "close") } finally { clearTimeout(kill) }
  assert.equal(code, 0, output)
  assert.equal(requests.length, 2, output)
  assert.ok(requests[1] - requests[0] >= 7_900, "OpenCode did not honor the plugin's extra delay:\n" + output)
  assert.match(output, /fixture-recovered/)
  console.log("OpenCode recovered after " + Math.round(requests[1] - requests[0]) + " ms; exactly two requests.")
} finally {
  server.closeAllConnections()
  server.close()
  await rm(directory, { recursive: true, force: true })
}
