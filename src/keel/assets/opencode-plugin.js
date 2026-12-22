// keel policy gate for OpenCode 2.x. Installed by `keel init`; `keel remove` deletes it.
// Each tool call and each idle session is sent to `keel hook opencode`; failure to ask means no.
import { spawn } from "node:child_process"

const KEEL = __KEEL_COMMAND__

function hook(payload) {
  return new Promise((resolve, reject) => {
    const child = spawn(KEEL[0], [...KEEL.slice(1), "hook", "opencode"], { cwd: payload.cwd, windowsHide: true })
    let out = ""
    child.stdout.on("data", (d) => (out += d))
    child.stderr.on("data", () => {})
    child.on("error", (e) => reject(new Error(`keel hook could not start: ${e.message}`)))
    child.on("close", (code) => {
      try {
        if (code !== 0) throw new Error(`exit ${code}`)
        resolve(JSON.parse(out || "{}"))
      } catch (e) {
        reject(new Error(`keel hook failed (${e.message}); blocked to be safe`))
      }
    })
    child.stdin.on("error", () => {})
    child.stdin.end(JSON.stringify(payload))
  })
}

export default {
  id: "keel",
  async setup(ctx) {
    const cwd = process.cwd()
    let main = null // the first session to run is the user's; sub-agent sessions are left alone
    await ctx.tool.hook("execute.before", async (event) => {
      const verdict = await hook({ event: "execute.before", tool: event.tool, input: event.input ?? {}, cwd, session: event.sessionID })
      if (verdict.decision === "deny") throw new Error(`KEEL denied: ${verdict.reason}`)
    })
    const controller = new AbortController()
    void (async () => {
      for await (const event of ctx.event.subscribe({ types: ["session.execution.started", "session.execution.succeeded"], signal: controller.signal })) {
        const id = (event.properties ?? event.data ?? event).sessionID
        if (event.type === "session.execution.started") main ??= id
        if (event.type !== "session.execution.succeeded" || id !== main) continue
        try {
          const verdict = await hook({ event: "idle", cwd, session: id })
          if (verdict.decision === "continue") await ctx.session.prompt({ sessionID: id, text: verdict.reason })
        } catch (e) {
          console.error(`keel: ${e.message}`)
        }
      }
    })()
    return () => controller.abort()
  },
}
