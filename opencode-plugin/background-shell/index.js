// Controller-owned OpenCode server plugin (issue #314, issue #359). Dependency-free: it runs in the pinned OpenCode server
// as a local directory plugin, loaded only through the managed inline config (managed_runtime.managed_env).
//
// 1. OpenCode treats the `timeout` of a `shell` call with `background: true` as a hard kill deadline for the job, so a
//    model-chosen timeout (for example 500 ms) kills a legitimate long-running command. The controller already bounds
//    background jobs: the cycle deadline (cycle_timeout_seconds), cancellation and the stall guard. This hook removes
//    the per-call deadline for background calls only. Foreground calls are not changed.
//
// 2. (issue #359) An operator MCP server is refused to an agent in two cases, checked before the call runs:
//    a. it was added while the runtime runs (not in the start list managed_env passes in AUTOCONTROLLER_STARTUP_MCP);
//    b. the calling agent is not granted it: its catalog visibility (below) shows none of the server's tools.
//    Case b applies to the resource tools and to automation event triggers, which the host does not gate per server
//    (measured; see docs/SECURITY.md). Tool calls are already gated by the host catalog, so they get only case a.

// The runtime prefixes a tool with its server name after replacing each character outside a-z, A-Z, 0-9, _ and - with
// an underscore (management._mcp_owner). Overlapping names are attributed to the longest match (`exa` and `exa_extra`).
const sanitise = (name) => name.replace(/[^a-zA-Z0-9_-]/g, "_");

// The server a tool name belongs to: the longest configured name whose `<sanitised>_` prefix the tool name starts with.
function ownerOf(tool, names) {
  let best;
  for (const name of names) {
    const prefix = sanitise(name) + "_";
    if (tool.startsWith(prefix) && (best === undefined || name.length > best.length)) best = name;
  }
  return best;
}

// The startup list from the environment. Unset or unreadable gives null: operator servers are then refused (fail closed).
function startupServers(raw) {
  if (raw === undefined || raw === "") return null;
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) && parsed.every((name) => typeof name === "string") ? parsed : null;
  } catch {
    return null;
  }
}

// The controller's own MCP names (managed_runtime.MANAGED_MCP_NAMES). They are never operator servers, so never refused.
const MANAGED = new Set(["task", "ast_grep"]);
const operatorOnly = (names) => names.filter((name) => !MANAGED.has(name));

// ---------------------------------------------------------------------------------------------------------------------
// Catalog visibility, ported from OpenCode (pinned source, core/src). The host offers a tool to an agent only when its
// permission key is not action-denied under `fromRules(agent.permissions, session.permissions)`:
//   session/context.ts:176 (the policy, from the session's agent and its permissions),
//   tool.ts:636 (the catalog filter: isActionDenied(policy, tool.options?.permission ?? id)),
//   permission/policy.ts:54-56 (isUniversalPattern), :62 (explicitActions), :64-67 (matchesAction),
//   :150-196 (foldReachable, reachableEffects, isActionDenied), util/wildcard.ts (match),
//   tool/runtime.ts:377-382 (effectiveName), tool/mcp.ts:28-30 (namespace = sanitised server name) and :85-100 (the tool
//   is registered with that namespace and no permission override), session.ts:336 (a child inherits its parent's
//   permissions). A child session's rules come from OMO's applyRules (`ctx.session.update`), read here the same way.
// ---------------------------------------------------------------------------------------------------------------------

const WILDCARD_IGNORE_CASE = process.platform === "win32";

function wildcardMatch(input, pattern) {
  const normalized = input.replaceAll("\\", "/");
  let escaped = pattern
    .replaceAll("\\", "/")
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*")
    .replace(/\?/g, ".");
  if (escaped.endsWith(" .*")) escaped = escaped.slice(0, -3) + "( .*)?";
  return new RegExp("^" + escaped + "$", WILDCARD_IGNORE_CASE ? "si" : "s").test(normalized);
}

const EXPLICIT_ACTIONS = ["artifact_publish"];
const isUniversalPattern = (pattern) => /^\*+(?: \*)?$/.test(pattern);

function matchesAction(rule, action) {
  if (rule.effect === "allow" && rule.action !== action && EXPLICIT_ACTIONS.includes(action)) return false;
  return wildcardMatch(action, rule.action);
}

// reachableEffects for the `rules` policy (policy.ts:150-175): the initial set is {ask}, folded over the matching rules.
function reachableEffects(rules, action) {
  const reachable = new Set(["ask"]);
  for (const rule of rules) {
    if (!matchesAction(rule, action)) continue;
    if (isUniversalPattern(rule.resource)) {
      reachable.clear();
      reachable.add(rule.effect);
      continue;
    }
    reachable.add(rule.effect);
  }
  return reachable;
}

// isActionDenied (policy.ts:193-196): true only when every resource of the action is guaranteed deny.
function actionDenied(rules, action) {
  const effects = reachableEffects(rules, action);
  return effects.size === 1 && effects.has("deny");
}

// The permission keys of one server's tools as the catalog filters them. A server with no registered tool (resource only,
// or not yet connected) is judged by its `<server>_` key alone, so OMO's `<server>_*` rules still apply to it.
function serverKeys(tools, server) {
  const namespace = sanitise(server);
  const keys = tools
    .filter((tool) => tool && tool.options && tool.options.namespace === namespace)
    .map((tool) => tool.options.permission ?? tool.id);
  return keys.length > 0 ? keys : [namespace + "_"];
}

// The session's policy: the calling session's agent rules, then its own rules (session/context.ts:172-176).
// Returns null when any part cannot be read or has the wrong shape (fail closed).
function sessionRules(agentPermissions, sessionPermissions) {
  if (!Array.isArray(agentPermissions)) return null;
  if (sessionPermissions === undefined || sessionPermissions === null) return [...agentPermissions];
  if (!Array.isArray(sessionPermissions)) return null;
  return [...agentPermissions, ...sessionPermissions];
}

// A server is granted to the agent when at least one of its tools is offered (not action-denied); the resource tools then
// share that visibility, so a granted agent reads and lists what it can call, and a non-granted one does not.
function grantedServer(rules, tools, server) {
  return serverKeys(tools, server).some((key) => !actionDenied(rules, key));
}

// ---------------------------------------------------------------------------------------------------------------------
// Which operator server a call reaches through its input, and the refusal decision.
// ---------------------------------------------------------------------------------------------------------------------

// The resource tools name their server in `input.server` (OpenCode tool/plugin/mcp-resource.ts). The event tool name is
// the prefixed `opencode_<tool>` (measured), so both spellings are accepted.
const RESOURCE_TOOLS = new Set([
  "opencode_read_mcp_resource",
  "opencode_list_mcp_resources",
  "read_mcp_resource",
  "list_mcp_resources",
]);
// The MCP event listing names its server in `input.server` (tool/plugin/mcp-events.ts, permission resource = server).
const EVENT_LIST_TOOLS = new Set(["opencode_list_mcp_events", "list_mcp_events"]);
// Creating an automation with an MCP event trigger names the server in `input.trigger.server` (automation.ts:1220).
const AUTOMATION_TOOLS = new Set(["automation_create", "opencode_automation_create"]);

// { server } for a call that reaches one operator server, { all: true } for a listing of every server, null otherwise.
function scopeOf(tool, input) {
  const i = input && typeof input === "object" ? input : {};
  if (RESOURCE_TOOLS.has(tool)) return typeof i.server === "string" ? { server: i.server } : { all: true };
  if (EVENT_LIST_TOOLS.has(tool) && typeof i.server === "string") return { server: i.server };
  if (AUTOMATION_TOOLS.has(tool) && i.trigger && i.trigger.type === "event" && typeof i.trigger.server === "string") {
    return { server: i.trigger.server };
  }
  return null;
}

// The refusal for one call, or null when it may run. `grants` is a Map of operator server name to granted (boolean), or
// null when the agent's rules could not be read (fail closed). `startup` is the start list, or null when unreadable.
// The reason is "startup" (the list is unreadable), "added" (configured now, absent from the start list), "rules" (the
// rules are unreadable) or "grant" (the agent is not granted the server).
function refusal(tool, configured, startup, input, grants) {
  const ops = operatorOnly(configured);
  const scope = scopeOf(tool, input);
  if (scope === null) {
    // A tool named `<server>_<tool>` is gated by the start list only: the host's catalog already refuses a denied tool.
    // The controller's names take part in the longest match, so an operator server `ast` never claims `ast_grep_*`.
    const owner = ownerOf(tool, [...ops, ...MANAGED]);
    if (owner === undefined || MANAGED.has(owner)) return null;
    if (startup === null) return { server: owner, reason: "startup", all: false };
    return startup.includes(owner) ? null : { server: owner, reason: "added", all: false };
  }
  const names = scope.all ? ops : ops.includes(scope.server) ? [scope.server] : [];
  for (const name of names) {
    if (startup === null) return { server: name, reason: "startup", all: scope.all === true };
    if (!startup.includes(name)) return { server: name, reason: "added", all: scope.all === true };
    if (grants === null || grants === undefined) return { server: name, reason: "rules", all: scope.all === true };
    if (grants.get(name) !== true) return { server: name, reason: "grant", all: scope.all === true };
  }
  return null;
}

// The operator's next step, by reason. `autocontroller apply` restarts the runtime when it is active (a running
// controller is stopped and started with it; a stopped controller has an active runtime restarted). If the runtime is
// inactive, nothing restarts: start it with `autocontroller start`. See docs/USAGE.md.
function refusalMessage(r) {
  const restart = 'To grant it, run "autocontroller apply" (or "autocontroller start" if the runtime is not running).';
  const grant = 'To grant it, set this agent\'s MCP servers in the AI Agents page, then run "autocontroller apply".';
  const nameHint = "name a server (the server field) to list its resources, or a server this agent is granted";
  const { server: s } = r;
  switch (r.reason) {
    case "startup":
      return `the runtime could not read its MCP server list at start, so operator MCP servers are refused. ${restart}`;
    case "added":
      return r.all
        ? `MCP server ${s} was added after this runtime started; ${nameHint}. ${restart}`
        : `MCP server ${s} was added after this runtime started, so it is not available yet. ${restart}`;
    case "rules":
      return `the runtime could not read this agent's permissions, so MCP server ${s} is refused. ${restart}`;
    case "grant":
      return r.all
        ? `MCP server ${s} is not granted to this agent; ${nameHint}. ${grant}`
        : `MCP server ${s} is not granted to this agent (its effective mcps do not include it), so it is not available to it. ${grant}`;
    default:
      return `MCP server ${s} is not available. ${restart}`;
  }
}

// The unwrap of a plugin API result: agent.get returns { location, data }; session.get returns the record.
const unwrap = (result) => (result && typeof result === "object" && "data" in result ? result.data : result);

// The grant of each operator server for the calling session, or null when it cannot be read (fail closed).
async function grantsFor(ctx, sessionID, names) {
  try {
    const session = unwrap(await ctx.session.get({ sessionID }));
    if (!session || typeof session.agent !== "string") return null;
    const agent = unwrap(await ctx.agent.get({ agentID: session.agent }));
    const rules = sessionRules(agent && agent.permissions, session.permissions);
    if (rules === null) return null;
    const tools = await ctx.tool.list();
    if (!Array.isArray(tools)) return null;
    return new Map(names.map((name) => [name, grantedServer(rules, tools, name)]));
  } catch {
    return null;
  }
}

export default {
  id: "autocontroller.background-shell",
  setup(ctx) {
    const startup = startupServers(process.env.AUTOCONTROLLER_STARTUP_MCP);
    let configured = [];
    if (ctx.mcp && typeof ctx.mcp.transform === "function") {
      // Re-runs on every MCP rebuild, including a live add (measured), so `configured` tracks the managed config.
      ctx.mcp.transform((editor) => {
        configured = editor.list().map(([name]) => name);
      });
    }
    ctx.tool.hook("execute.before", async (event) => {
      if (event.tool === "shell" && event.input && event.input.background === true) {
        delete event.input.timeout;
      }
      const scope = scopeOf(event.tool, event.input);
      const names = operatorOnly(configured);
      const grants = scope === null ? undefined : await grantsFor(ctx, event.sessionID, names);
      const r = refusal(event.tool, configured, startup, event.input, grants);
      if (r !== null) throw new Error(refusalMessage(r));
    });
  },
};
