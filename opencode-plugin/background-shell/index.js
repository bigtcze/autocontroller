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
      // `bash` is the name the runtime's input repair maps to `shell`; the hook order relative to that repair is not
      // assumed, so both names are guarded.
      if ((event.tool === "shell" || event.tool === "bash") && event.input && event.input.background === true) {
        delete event.input.timeout
      }
    })
  },
}
