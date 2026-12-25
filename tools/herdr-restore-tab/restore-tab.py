#!/usr/bin/env python3
# Reopens the tab that was closed last.
#
# herdr announces a closed tab by id alone (tab.closed carries no label, cwd or
# layout), so `watch` keeps a copy of every open tab and moves it onto a stack
# when its tab.closed arrives. `restore` pops the stack and rebuilds the tab:
# label, split layout, each pane's cwd, and the agent's resume command typed into
# panes that held a Claude Code, Vibe or pi session. Running processes are not
# restored. Only tabs closed in the focused workspace are candidates.
#
# `watch` runs from the manifest's [[startup]] hook and ends when herdr's socket
# does, so the next server start launches a fresh one.

import fcntl
import json
import os
import socket
import sys
import time
from pathlib import Path

SOCKET_TIMEOUT_SECONDS = 5.0
STACK_LIMIT = 20
SHELL_IDLE_TIMEOUT_SECONDS = 5.0
SHELL_IDLE_POLL_SECONDS = 0.25

WATCHED_EVENTS = [
    "tab.created", "tab.renamed", "tab.closed", "tab.moved", "tab.focused",
    "pane.created", "pane.closed", "pane.updated", "pane.agent_detected",
    "layout.updated",
]


def server_name(sock_path):
    directory = Path(sock_path).parent
    return directory.name if directory.parent.name == "sessions" else "default"


def state_dir(sock_path):
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "herdr-restore-tab" / server_name(sock_path)


def connect(sock_path):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(SOCKET_TIMEOUT_SECONDS)
    client.connect(sock_path)
    return client


def call(sock_path, method, params):
    client = connect(sock_path)
    request = {"id": f"restore-tab:{time.time_ns()}", "method": method, "params": params}
    try:
        client.sendall((json.dumps(request) + "\n").encode())
        buffer = b""
        while b"\n" not in buffer:
            chunk = client.recv(65536)
            if not chunk:
                break
            buffer += chunk
    finally:
        client.close()
    reply = json.loads(buffer.split(b"\n", 1)[0].decode())
    if "error" in reply:
        raise RuntimeError(f"{method}: {reply['error'].get('message', reply['error'])}")
    return reply.get("result", {})


def session_of(pane):
    # Claude Code's id is held by herdr; Vibe's report is dropped, so its first
    # 8 characters come from the $session token (scripts/herdr-agent-report.py),
    # which is what `vibe --resume` takes.
    agent = pane.get("agent")
    if agent == "claude" and (pane.get("agent_session") or {}).get("value"):
        return agent, pane["agent_session"]["value"]
    if agent == "vibe" and (pane.get("tokens") or {}).get("session"):
        return agent, pane["tokens"]["session"]
    # herdr's pi integration reports the session file, which `pi --session` takes.
    if agent == "pi" and (pane.get("agent_session") or {}).get("value"):
        return agent, pane["agent_session"]["value"]
    return None


def claude_session_cwd(session):
    # Claude Code files a transcript under a directory named after the project
    # path, but that name is a lossy encoding, so the working directory is read
    # from the transcript itself (same as tools/agent-open). `--resume` finds a
    # session only when started from that directory.
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    for transcript in (root / "projects").glob(f"*/{session}.jsonl"):
        with open(transcript) as handle:
            for _, line in zip(range(80), handle):
                try:
                    cwd = json.loads(line).get("cwd")
                except ValueError:
                    continue
                if cwd:
                    return cwd
    return None


def vibe_session_cwd(session):
    # A session directory may carry its own VIBE_HOME, so those are searched
    # alongside the shared one.
    shared = Path(os.environ.get("VIBE_HOME") or Path.home() / ".vibe")
    pattern = f"logs/session/session_*_{session}/meta.json"
    candidates = list(shared.glob(pattern))
    candidates += (Path.home() / "agent-sessions").glob(f"*/.vibe/{pattern}")
    for meta in candidates:
        try:
            cwd = json.loads(meta.read_text()).get("environment", {}).get("working_directory")
        except (OSError, ValueError):
            continue
        if cwd:
            return cwd
    return None


def pi_session_cwd(session):
    try:
        with open(session) as handle:
            return json.loads(handle.readline()).get("cwd")
    except (OSError, ValueError):
        return None


SESSION_CWD = {"claude": claude_session_cwd, "vibe": vibe_session_cwd, "pi": pi_session_cwd}
# pi's --resume takes no id; it opens a picker.
RESUME_FLAG = {"claude": "--resume", "vibe": "--resume", "pi": "--session"}
session_cwds = {}


def session_cwd(agent, session):
    key = (agent, session)
    if key not in session_cwds:
        cwd = SESSION_CWD[agent](session)
        session_cwds[key] = cwd if cwd and Path(cwd).is_dir() else None
    return session_cwds[key]


def pane_record(pane):
    record = {}
    session = session_of(pane)
    if session:
        record["agent"], record["session"] = session
    return record


def annotate(node, panes):
    # Carries each pane's agent session along its node of the exported layout
    # tree; pane ids die with the tab, the position in the tree does not.
    if node["type"] == "pane":
        node["resume"] = pane_record(panes.get(node.get("pane_id"), {}))
        if node["resume"]:
            cwd = session_cwd(node["resume"]["agent"], node["resume"]["session"])
            if cwd:
                node["cwd"] = cwd
        return
    annotate(node["first"], panes)
    annotate(node["second"], panes)


def refresh(sock_path, tabs):
    # Returns the cached tabs that are no longer open. herdr does not announce
    # a closed tab reliably (closing the last pane from the keyboard emits only
    # pane.closed, no tab.closed), so a tab is closed when it leaves tab.list,
    # whatever event led here. Entries of open tabs are updated in place; those
    # that vanished are kept as they were before the close.
    panes = {p["pane_id"]: p for p in call(sock_path, "pane.list", {}).get("panes", [])}
    open_tabs = call(sock_path, "tab.list", {}).get("tabs", [])
    live = {tab["tab_id"] for tab in open_tabs}
    closed = [tabs.pop(tab_id) | {"tab_id": tab_id} for tab_id in list(tabs) if tab_id not in live]
    for tab in open_tabs:
        tab_id = tab["tab_id"]
        try:
            layout = call(sock_path, "layout.export", {"tab_id": tab_id})["layout"]
        except RuntimeError:
            # Closed between tab.list and here; the next refresh reports it.
            continue
        annotate(layout["root"], panes)
        tabs[tab_id] = {
            "workspace_id": layout["workspace_id"],
            "label": tab.get("label"),
            "root": layout["root"],
        }
    return closed


def pane_cwds(node):
    if node["type"] == "pane":
        yield node.get("cwd") or ""
        return
    yield from pane_cwds(node["first"])
    yield from pane_cwds(node["second"])


def is_mirror_tab(entry):
    # herdr-mirror opens and closes a tab of its own per mirrored workspace,
    # parked in a .mirror-pane directory. Nobody closed those, and restoring
    # one brings back an empty stub.
    return all(Path(cwd).name == ".mirror-pane" for cwd in pane_cwds(entry["root"]))


def push(path, entry):
    stack = []
    try:
        stack = json.loads(path.read_text())
    except (OSError, ValueError):
        pass
    stack.append(entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(stack[-STACK_LIMIT:]))
    tmp.replace(path)


def describe(node):
    if node["type"] == "pane":
        resume = node.get("resume")
        return [(node.get("cwd"), f"{resume['agent']} {resume['session']}" if resume else None)]
    return describe(node["first"]) + describe(node["second"])


def log(directory, text):
    with open(directory / "watch.log", "a") as handle:
        handle.write(f"{time.strftime('%H:%M:%S')} {text}\n")


def watch(sock_path):
    directory = state_dir(sock_path)
    directory.mkdir(parents=True, exist_ok=True)
    lock = open(directory / "watch.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return

    stack_path = directory / "closed.json"
    tabs = {}
    refresh(sock_path, tabs)

    client = connect(sock_path)
    client.settimeout(None)
    request = {
        "id": "restore-tab:subscribe",
        "method": "events.subscribe",
        "params": {"subscriptions": [{"type": t} for t in WATCHED_EVENTS]},
    }
    client.sendall((json.dumps(request) + "\n").encode())

    buffer = b""
    while True:
        chunk = client.recv(65536)
        if not chunk:
            return
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if not line.strip():
                continue
            message = json.loads(line.decode())
            if message.get("event") is None:
                continue
            try:
                closed = refresh(sock_path, tabs)
            except (OSError, RuntimeError, ValueError, KeyError) as err:
                log(directory, f"refresh failed: {err}")
                continue
            for entry in closed:
                if is_mirror_tab(entry):
                    log(directory, f"{entry['tab_id']} closed: herdr-mirror's own tab, skipped")
                else:
                    push(stack_path, entry)
                    log(directory, f"{entry['tab_id']} closed: recorded ({entry.get('label')!r} in {entry['workspace_id']}) {describe(entry['root'])}")


def strip_ids(node):
    node = {k: v for k, v in node.items() if k not in ("pane_id", "resume")}
    if node["type"] == "split":
        node["first"] = strip_ids(node["first"])
        node["second"] = strip_ids(node["second"])
    return node


def resumes(saved, applied):
    # Walks the saved tree and the one layout.apply returned in step, pairing
    # each saved pane's agent session with the pane that now stands in for it.
    if saved["type"] == "pane":
        if saved.get("resume"):
            yield applied["pane_id"], saved["resume"]
        return
    yield from resumes(saved["first"], applied["first"])
    yield from resumes(saved["second"], applied["second"])


def wait_for_idle_shell(sock_path, pane_id):
    deadline = time.monotonic() + SHELL_IDLE_TIMEOUT_SECONDS
    while True:
        info = call(sock_path, "pane.process_info", {"pane_id": pane_id}).get("process_info", {})
        shell = info.get("shell_pid")
        if shell is not None and shell == info.get("foreground_process_group_id"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(SHELL_IDLE_POLL_SECONDS)


def restore(sock_path):
    stack_path = state_dir(sock_path) / "closed.json"
    try:
        stack = json.loads(stack_path.read_text())
    except (OSError, ValueError):
        stack = []
    workspaces = call(sock_path, "workspace.list", {}).get("workspaces", [])
    focused = next((w["workspace_id"] for w in workspaces if w.get("focused")), None)
    # Only tabs closed in the workspace being looked at: the stack spans every
    # workspace, and the latest entry overall is usually someone else's tab.
    index = next((i for i in range(len(stack) - 1, -1, -1)
                  if stack[i]["workspace_id"] == focused), None)
    if index is None:
        print("restore-tab: no closed tab to restore in this workspace", file=sys.stderr)
        return
    entry = stack.pop(index)
    stack_path.write_text(json.dumps(stack))

    params = {
        "root": strip_ids(entry["root"]),
        "tab_label": entry.get("label"),
        "workspace_id": focused,
        "focus": True,
    }
    applied = call(sock_path, "layout.apply", params)["layout"]

    directory = state_dir(sock_path)
    log(directory, f"restored {entry.get('label')!r} into {focused}")
    for pane_id, resume in resumes(entry["root"], applied["root"]):
        command = f"{resume['agent']} {RESUME_FLAG[resume['agent']]} {resume['session']}"
        if wait_for_idle_shell(sock_path, pane_id):
            call(sock_path, "pane.send_text", {"pane_id": pane_id, "text": command + "\n"})
            log(directory, f"{pane_id}: sent `{command}`")
        else:
            log(directory, f"{pane_id}: shell busy, did not send `{command}`")


def main():
    sock_path = os.environ.get("HERDR_SOCKET_PATH", "")
    if not sock_path or len(sys.argv) != 2 or sys.argv[1] not in ("watch", "restore"):
        sys.exit("usage: restore-tab.py watch|restore (HERDR_SOCKET_PATH required)")
    {"watch": watch, "restore": restore}[sys.argv[1]](sock_path)


if __name__ == "__main__":
    main()
