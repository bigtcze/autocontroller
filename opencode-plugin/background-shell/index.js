// Controller-owned OpenCode server plugin (issue #314). Dependency-free: it runs in the pinned OpenCode server as a
// local directory plugin, loaded only through the managed inline config (managed_runtime.managed_env).
//
// OpenCode treats the `timeout` of a `shell` call with `background: true` as a hard kill deadline for the job, so a
// model-chosen timeout (for example 500 ms) kills a legitimate long-running command. The controller already bounds
// background jobs: the cycle deadline (cycle_timeout_seconds), cancellation and the stall guard. This hook removes
// the per-call deadline for background calls only. Foreground calls are not changed.
export default {
  id: "autocontroller.background-shell",
  setup(ctx) {
    ctx.tool.hook("execute.before", (event) => {
      // The built-in input repair runs before configured plugins, so aliases and string booleans are already normalized.
      if (event.tool === "shell" && event.input && event.input.background === true) {
        delete event.input.timeout
      }
    })
  },
}
