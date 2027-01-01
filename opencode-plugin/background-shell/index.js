// Controller-owned OpenCode server plugin (issue #314, issue #359). Dependency-free: it runs in the pinned OpenCode server
// as a local directory plugin, loaded only through the managed inline config (managed_runtime.managed_env).
//
// 1. (#314) OpenCode treats the `timeout` of a `shell` call with `background: true` as a hard kill deadline for the job, so a
//    model-chosen timeout kills a legitimate long-running command. The controller already bounds background jobs (the cycle
//    deadline, cancellation and the stall guard), so this removes the per-call deadline for background calls only.
//
// 2. (#359) The evaluate hook (permission.evaluate) receives the canonical action and the server in `resources` for every
//    spelling of a call, so a dotted Code Mode name is judged like its canonical call. An operator server is refused when
//    it is not in the start list (added while the runtime runs), or when the calling agent is not granted it. The grant is
//    the host's own rule for the server's `<server>_` key, probed with ctx.permission.assert. The hook sees that probe and
//    returns deny unless the rule is an explicit allow, so the probe never reaches a prompt or a saved permission.
//    Measured and explained in docs/SECURITY.md.

const sanitise = (name) => name.replace(/[^a-zA-Z0-9_-]/g, "_");

// The controller's own MCP names (managed_runtime.MANAGED_MCP_NAMES): never operator servers.
const MANAGED = new Set(["task", "ast_grep"]);

// Built-in actions that name operator servers in `resources` (tool/plugin/mcp-resource.ts, mcp-events.ts, automation.ts).
const RESOURCE_READ = "opencode_read_mcp_resource";
const RESOURCE_LIST = "opencode_list_mcp_resources";
const SERVER_ACTIONS = new Set([RESOURCE_READ, RESOURCE_LIST, "opencode_list_mcp_events", "opencode_watch_mcp_event"]);

// Host permission actions that are not MCP tools, so a server named like their prefix never claims them.
const HOST_ACTIONS = new Set(["external_directory", "machine_forward", "artifact_publish"]);

// The server a tool key belongs to: the longest name whose `<sanitised>_` prefix the key starts with. The managed names
// take part, so an operator server `ast` never claims `ast_grep_*`.
function ownerOf(action, names) {
  let best;
  for (const name of names) {
    if (action.startsWith(sanitise(name) + "_") && (best === undefined || name.length > best.length)) best = name;
  }
  return best;
}

// The operator servers a permission request reaches. A resource is `<server>:<uri>`; an MCP skill id is `<server>:<name>`
// with `/` and `\\` of the server percent-encoded (plugin/mcp-skill.ts `label`). A local skill matches no server.
function reachedServers(event, operators) {
  const { action, resources } = event;
  const prefixed = (label) => operators.filter((name) => resources.some((resource) => resource.startsWith(label(name) + ":")));
  if (action === RESOURCE_READ) return prefixed((name) => name);
  if (action === "skill") return prefixed((name) => name.replace(/[/\\]/g, encodeURIComponent));
  if (SERVER_ACTIONS.has(action)) return operators.filter((name) => resources.includes(name));
  if (HOST_ACTIONS.has(action)) return [];
  const owner = ownerOf(action, [...operators, ...MANAGED]);
  return operators.includes(owner) ? [owner] : [];
}

const RESTART = 'To grant it, run "autocontroller apply" (or "autocontroller start" if the runtime is not running).';
const GRANT = 'To grant it, set this agent\'s MCP servers in the AI Agents page, then run "autocontroller apply".';
const LISTING = "To list one server's resources, pass its name in the server field.";

// The refusal text the agent receives. A listing of every server (no server field) is refused when any server is not granted.
function refusal(kind, server, action) {
  const listing = action === RESOURCE_LIST ? ` ${LISTING}` : "";
  if (kind === "added") {
    return `MCP server ${server} was added after this runtime started, so it is not available yet.${listing} ${RESTART}`;
  }
  return `MCP server ${server} is not granted to this agent (its effective mcps do not include it), so it is not available to it.${listing} ${GRANT}`;
}

export default {
  id: "autocontroller.background-shell",
  setup(ctx) {
    // managed_env always writes the list. Without it every operator server counts as added, so all are refused.
    let startup = JSON.parse(process.env.AUTOCONTROLLER_STARTUP_MCP || "[]");
    let configured = [];
    // Re-runs on every MCP rebuild, including a live add (measured), so `configured` tracks the managed config.
    ctx.mcp.transform((editor) => {
      configured = editor.list().map(([name]) => name);
      // A location loaded while a server is missing has no role rules for it, so once removed it counts as added.
      startup = startup.filter((name) => configured.includes(name));
    });
    ctx.tool.hook("execute.before", (event) => {
      if (event.tool === "shell" && event.input && event.input.background === true) delete event.input.timeout;
    });
    ctx.permission.hook("evaluate", async (event) => {
      if (event.effect === "deny") return;
      const operators = configured.filter((name) => !MANAGED.has(name));
      // The grant probe (below) asks for `<server>_`. Only an explicit allow passes; anything else is denied without a prompt.
      if (operators.some((name) => event.action === sanitise(name) + "_")) {
        if (event.effect !== "allow") event.effect = "deny";
        return;
      }
      for (const name of reachedServers(event, operators)) {
        if (!startup.includes(name)) return deny(event, refusal("added", name, event.action));
        try {
          await ctx.permission.assert({ sessionID: event.sessionID, agent: event.agent, action: sanitise(name) + "_", resources: ["*"] });
        } catch {
          return deny(event, refusal("grant", name, event.action));
        }
      }
    });
  },
};

function deny(event, message) {
  event.effect = "deny";
  event.message = message;
}
