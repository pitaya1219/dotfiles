// Stands on the DevTools port degoog dials and starts the browser behind it on
// the first connection, then closes the browser once no bytes have crossed for
// IDLE_MS. degoog cannot start it itself: its sandbox forbids exec.
import net from "node:net";
import { spawn } from "node:child_process";

const env = (key) => {
  const value = process.env[key];
  if (!value) throw new Error(`${key} is not set`);
  return value;
};

const LISTEN_PORT = Number(env("GATE_PORT"));
const BROWSER_PORT = Number(env("GATE_BROWSER_PORT"));
const BROWSER = env("GATE_BROWSER");
const PROFILE = env("GATE_PROFILE");
const IDLE_MS = Number(process.env.GATE_IDLE_SECONDS ?? 600) * 1000;
const HOST = "127.0.0.1";
const BASE = `http://${HOST}:${BROWSER_PORT}`;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (...args) => console.log(new Date().toISOString(), ...args);

let lastActivity = Date.now();
let starting = null;

const version = async () => {
  try {
    const res = await fetch(`${BASE}/json/version`, { signal: AbortSignal.timeout(1000) });
    return res.ok ? await res.json() : null;
  } catch {
    return null;
  }
};

// One DevTools call over a short-lived browser-level socket.
const devtools = async (calls) => {
  const info = await version();
  if (!info) return;
  const ws = new WebSocket(info.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = reject;
  });
  let seq = 0;
  const pending = new Map();
  ws.onmessage = (event) => {
    const msg = JSON.parse(String(event.data));
    pending.get(msg.id)?.(msg.result ?? {});
    pending.delete(msg.id);
  };
  const send = (method, params = {}) =>
    new Promise((resolve) => {
      pending.set(++seq, resolve);
      ws.send(JSON.stringify({ id: seq, method, params }));
    });
  try {
    await calls(send);
  } finally {
    ws.close();
  }
};

const minimize = async (send) => {
  const { targetInfos = [] } = await send("Target.getTargets");
  for (const target of targetInfos.filter((t) => t.type === "page")) {
    const { windowId } = await send("Browser.getWindowForTarget", { targetId: target.targetId });
    if (windowId) await send("Browser.setWindowBounds", { windowId, bounds: { windowState: "minimized" } });
  }
};

const launch = async () => {
  log("starting the browser");
  const child = spawn(
    BROWSER,
    [
      `--user-data-dir=${PROFILE}`,
      `--remote-debugging-port=${BROWSER_PORT}`,
      `--remote-debugging-address=${HOST}`,
      "--no-first-run",
      "--no-default-browser-check",
      "about:blank",
    ],
    { stdio: "ignore" },
  );
  child.on("exit", (code, signal) => log(`browser exited (${signal ?? code})`));
  for (let i = 0; i < 60; i++) {
    if (await version()) {
      await devtools(minimize);
      return;
    }
    await sleep(500);
  }
  throw new Error("the browser did not open its DevTools port");
};

const ensureBrowser = async () => {
  if (await version()) return;
  starting ??= launch().finally(() => (starting = null));
  await starting;
};

const server = net.createServer((client) => {
  client.pause();
  lastActivity = Date.now();
  ensureBrowser()
    .then(() => {
      const upstream = net.connect(BROWSER_PORT, HOST);
      const touch = () => (lastActivity = Date.now());
      client.on("data", touch);
      upstream.on("data", touch);
      client.pipe(upstream).pipe(client);
      client.on("error", () => upstream.destroy());
      upstream.on("error", () => client.destroy());
      client.on("close", () => upstream.destroy());
      upstream.on("close", () => client.destroy());
      client.resume();
    })
    .catch((err) => {
      log(String(err));
      client.destroy();
    });
});

setInterval(async () => {
  if (starting || Date.now() - lastActivity < IDLE_MS) return;
  if (!(await version())) return;
  log("closing the idle browser");
  // The browser goes away before it can answer.
  await devtools((send) => {
    send("Browser.close");
    return sleep(1000);
  }).catch(() => {});
}, 30_000);

server.listen(LISTEN_PORT, HOST, () => log(`listening on ${HOST}:${LISTEN_PORT}, browser on ${BROWSER_PORT}`));
