import { spawn } from "node:child_process";

// The herdr-mirror keys (profiles/*/ssh/) have no passphrase, so nothing else
// stands between an agent session and the other hosts, and pi has no permission
// rules to express this in. Matches ssh wherever a command can start.
const SSH = /(?:^|[;&|(`\n]|\b(?:exec|command|env|nohup|time|sudo|xargs)\s)\s*(?:\S*\/)?ssh(?=\s|$)/;

export default function (pi: any) {
  pi.on("tool_call", (event: any) => {
    if (event.toolName === "bash" && SSH.test(event.input?.command ?? "")) {
      return { block: true, reason: "ssh is not allowed from an agent session." };
    }
  });

  // Keeps a shelved session's tab and workspace labels current (see the shelf
  // section of tools/agent-open), which exits early for one not on the shelf.
  pi.on("agent_settled", (_event: any, ctx: any) => {
    if (!process.env.HERDR_PANE_ID || ctx?.mode !== "tui") return;
    const child = spawn("agent-open", ["--shelf-refresh", "pi"], {
      stdio: ["pipe", "ignore", "ignore"],
    });
    child.on("error", () => {});
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify({ session_id: ctx.sessionManager.getSessionId() }));
  });
}
