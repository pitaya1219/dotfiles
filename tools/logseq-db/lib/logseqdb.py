"""Write to and read from a Logseq DB graph through the Logseq CLI.

The CLI attaches to whichever db-worker-node serves the graph, or starts its
own. Who owns that worker decides what happens around a write:

- The desktop app's worker (owner-source "electron"): the app syncs and holds
  the tokens, so nothing else is needed.
- A worker the CLI started, on a machine that also runs the desktop app
  (config "desktop": true): the write stays pending in the graph's database
  and the app uploads it the next time it starts. The CLI must not sync here.
  ~/logseq/auth.json is only the app's copy of its own tokens, and a refresh
  from the CLI makes Zitadel revoke the refresh token the app still holds.
  The worker is stopped afterwards: an app started while it is still running
  attaches to it and cannot sync through it.
- A worker the CLI started on a CLI-only machine: the CLI syncs, then the
  worker is stopped. The graph's E2EE password is passed on every start: the
  worker stores it encrypted with the refresh token, which rotates.

This module is the impure half: it reads the graph, the config and the clock,
hands what it read to logseqcore, and carries out what logseqcore decided.

~/.agent/logseq.json (dotfiles.agent.logseq) holds:
  graph         graph name
  desktop       true when the desktop app runs on this machine
  cli           the logseq CLI executable
  e2eePassword  CLI-only: string, {"file": ...} or {"command": ...}
  sync          CLI-only: wsUrl, httpBase, authorizeEndpoint, tokenEndpoint,
                clientId (string, {"file"} or {"command"}), scope
"""
import contextlib
import fcntl
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import IO, Any, assert_never

import logseqcore as core
from logseqcore import (  # noqa: F401  (also logseqdb's own API)
    CALLBACK_URI, DATE, TASK_MARKER, TASK_STATUS, EntityId, Json, LogseqError, Node, PropertySpec, Row,
    TaskChange, edn, escape_number_tags, escape_tree, links, order_after, parse_task, preorder, split_refs,
    split_task_fields, transit_str,
)

CONFIG_PATH = os.environ.get("LOGSEQ_DB_CONFIG") or os.path.expanduser("~/.agent/logseq.json")
STATE_DIR = os.path.expanduser("~/.cache/logseq-db")


def resolve_value(val: object) -> str:
    """A plain string, {"file": path} or {"command": shell command}."""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if "file" in val:
            try:
                with open(os.path.expanduser(val["file"])) as f:
                    return f.read().strip()
            except OSError:
                return ""
        if "command" in val:
            out = subprocess.run(val["command"], shell=True, capture_output=True, text=True)
            return out.stdout.strip() if out.returncode == 0 else ""
    return ""


def describe_source(val: object) -> str:
    """Why resolve_value gave nothing, without printing the value itself."""
    if isinstance(val, dict) and "command" in val:
        out = subprocess.run(val["command"], shell=True, capture_output=True, text=True)
        err = out.stderr.strip().splitlines()
        return f"`{val['command']}` exited {out.returncode}" + (f": {err[-1]}" if err else "")
    if isinstance(val, dict) and "file" in val:
        return f"{val['file']} is missing or empty"
    return "not set"


class Config:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.raw = raw
        self.graph: str = raw.get("graph") or ""
        self.desktop = bool(raw.get("desktop"))
        cli = raw.get("cli") or "logseq-cli"
        self.cli: list[str] = cli if isinstance(cli, list) else [cli]
        self.sync: Mapping[str, Any] = raw.get("sync") or {}
        if not self.graph:
            raise LogseqError(f"{CONFIG_PATH} has no graph.")

    def e2ee_password(self) -> str:
        return resolve_value(self.raw.get("e2eePassword"))


def load_config(path: str = CONFIG_PATH) -> Config:
    if not os.path.exists(path):
        raise LogseqError(f"No config at {path}. Set programs.logseq-db in your Nix profile.")
    with open(path) as f:
        return Config(json.load(f))


def insert_rows(blocks: Iterable[Node]) -> list[Row]:
    return core.insert_rows(blocks, lambda: str(uuid.uuid4()))


# --- CLI ------------------------------------------------------------------


class Cli:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.config_path = None if cfg.desktop else write_cli_config(cfg)

    def run(self, *args: str, graph: bool = True, timeout_ms: int = 120000) -> Json:
        cmd = core.cli_command(self.cfg.cli, args, self.cfg.graph if graph else None, self.config_path, timeout_ms)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_ms / 1000 + 30)
        return core.cli_data(args, proc.returncode, proc.stdout, proc.stderr)

    def query(self, q: str, inputs: object = None) -> Json:
        return (self.run(*core.query_args(q, inputs)) or {}).get("result")

    def transact(self, tx: Sequence[Sequence[Any]]) -> None:
        """Apply raw datoms through the worker's outliner, so they sync like an
        edit made in the app. The CLI has no command for some attributes (a
        page's :block/parent). `tx` is a list of [entity id, attribute, value]
        additions, where an int value is an entity id too; the worker has to
        be running, which any query ensures."""
        self._outliner([["~:transact", [self._datoms(tx), ["^ "]]]])

    def add_choice(self, ident: str, title: str) -> str:
        """Add `title` as a choice of the property `ident`, as "Add choice" in
        the property's settings does. Returns the new choice's uuid."""
        choice = str(uuid.uuid4())
        self._outliner([["~:upsert-closed-value",
                         ["~:" + ident, ["^ ", "~:value", title, "~:id", "~u" + choice]]]])
        return choice

    def make_choices(self, ident: str, value_uuids: Iterable[str]) -> None:
        """Turn existing value blocks of the property `ident` into its choices."""
        self._outliner([["~:add-existing-values-to-closed-values",
                         ["~:" + ident, ["~u" + u for u in value_uuids]]]])

    def insert_blocks(self, target_id: EntityId, rows: Sequence[Row]) -> list[EntityId]:
        """Append `rows` as the last children of `target_id` in one
        transaction. Returns their entity ids in the same order.

        Not `upsert block --blocks-file`, which fails two ways:
        - Its Markdown parser reads `key:: value` as a property and `#word`
          as a tag, and fails when either does not exist yet. Here a title
          is stored as written, as `--content` does.
        - When the target's last child is an empty block (the one the app
          puts on a new journal page), the outliner reuses it for the first
          block, under its uuid. The CLI then cannot find the uuid it
          generated and reports "unable to resolve created ids" for an
          insert that went through. replace-empty-target? false keeps every
          uuid ours, and the empty block stays where it was."""
        target = self.query("[:find ?u . :in $ ?e :where [?e :block/uuid ?u]]", [target_id])
        self._outliner([core.insert_blocks_op(target, rows)])
        found = self.query("[:find ?u ?e :in $ [?u ...] :where [?e :block/uuid ?u]]",
                           [[uuid.UUID(r.uuid) for r in rows]]) or []
        return core.ids_in_order(rows, dict(found))

    def delete_blocks(self, block_uuids: Iterable[str]) -> None:
        self._outliner([["~:delete-blocks", [["~u" + u for u in block_uuids], ["^ "]]]])

    def save_block(self, block_id: EntityId, title: str, ref_uuids: Iterable[str]) -> None:
        """Save the block's title with :block/refs to `ref_uuids` plus its
        tags, as the editor does. `upsert block --content` saves the title
        alone and `--update-tags` drops the refs a block has, so either leaves
        its [[links]] pointing nowhere."""
        block_uuid = self.query("[:find ?u . :in $ ?e :where [?e :block/uuid ?u]]", [block_id])
        tags = self.query("[:find [?u ...] :in $ ?e :where [?e :block/tags ?t] [?t :block/uuid ?u]]", [block_id]) or []
        self._outliner(core.save_block_ops(block_uuid, title, ref_uuids, tags))

    def _datoms(self, tx: Sequence[Sequence[Any]]) -> list[Json]:
        ids = core.tx_entity_ids(tx)
        rows = self.query("[:find ?e ?u :in $ [?e ...] :where [?e :block/uuid ?u]]", [ids]) if ids else []
        return core.datoms(tx, dict(rows or []))

    def _outliner(self, ops: Json) -> None:
        server = worker(self)
        if not server:
            raise LogseqError(f"no worker is serving {self.cfg.graph}")
        body = core.invoke_body(server["repo"], ops)
        req = urllib.request.Request(server["base-url"] + "/v1/invoke", data=body.encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                result = json.loads(resp.read() or b"{}")
        except (urllib.error.URLError, json.JSONDecodeError) as e:
            raise LogseqError(f"outliner ops on {self.cfg.graph} failed: {e}")
        if not result.get("ok"):
            raise LogseqError(f"outliner ops on {self.cfg.graph} failed: {result}")


def write_cli_config(cfg: Config) -> str:
    """Write the CLI's config for a CLI-only machine, unless it is unchanged."""
    text = core.cli_config_text(cfg.sync, resolve_value(cfg.sync.get("clientId")))
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(STATE_DIR, "cli.edn")
    try:
        with open(path) as f:
            if f.read() == text:
                return path
    except OSError:
        pass
    with open(path, "w") as f:
        f.write(text)
    return path


# --- Worker lifecycle -------------------------------------------------------


def worker(cli: Cli) -> Json:
    return core.find_server((cli.run("server", "list", graph=False) or {}).get("servers"), cli.cfg.graph)


# How long a caught-up graph may keep a checksum that differs from the server's
# before it counts as diverged rather than still settling.
DIVERGED_GRACE = 30


def sync_and_wait(cli: Cli, timeout: float = 300, start: bool = True) -> Json:
    if start:
        password = cli.cfg.e2ee_password()
        cli.run(*["sync", "start"] + (["--e2ee-password", password] if password else []))
    deadline = time.time() + timeout
    diverged_since = None
    while True:
        try:
            st = cli.run("sync", "status") or {}
        except LogseqError as e:
            # A worker catching up on many remote txs answers nothing until it
            # is done, and the CLI reports that as a timeout.
            if "timeout" not in str(e).lower() or time.time() > deadline:
                raise
            continue
        now = time.time()

        phase = core.sync_phase(st)
        diverged_since, diverged = core.track_divergence(phase, diverged_since, now, DIVERGED_GRACE)

        if phase is core.SyncPhase.DONE:
            return st
        if diverged:
            raise core.diverged_error(cli.cfg.graph, st)
        if now > deadline:
            raise LogseqError(f"sync did not settle within {timeout}s: {st}")
        time.sleep(1)


@contextlib.contextmanager
def session(cfg: Config) -> Iterator[Cli]:
    """Serialize CLI use on this machine and settle the worker afterwards."""
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(os.path.join(STATE_DIR, "lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cli = Cli(cfg)
        if not cfg.desktop and not downloaded(cli):
            with contextlib.suppress(LogseqError):
                cli.run("server", "stop")
            raise LogseqError(f"{cfg.graph} is not downloaded on this machine; run `task logseq:download`.")
        before = worker(cli)
        app_owned = bool(before and before.get("owner-source") == "electron")
        synced = not app_owned and not cfg.desktop
        try:
            # Catch up before reading or writing: a machine that last synced
            # days ago would otherwise work on a stale graph, e.g. create a tag
            # the server already has under another uuid.
            if synced:
                sync_and_wait(cli)
            yield cli
        finally:
            if not app_owned:
                after = worker(cli)
                if after and after.get("owner-source") != "electron":
                    try:
                        if synced:
                            sync_and_wait(cli, start=False)
                    finally:
                        cli.run("server", "stop")


# --- Graph lookups ----------------------------------------------------------


class Graph:
    def __init__(self, cli: Cli) -> None:
        self.cli = cli
        self._props: dict[str, list[Json]] | None = None

    def _load_props(self) -> None:
        self._props = core.property_index((self.cli.run("list", "property") or {}).get("items"))

    def _index(self) -> dict[str, list[Json]]:
        if self._props is None:
            self._load_props()
        assert self._props is not None
        return self._props

    def property(self, name: str, sample: str | None = None) -> PropertySpec:
        """The user property titled `name`. A missing one is created, as a
        date when `sample` is a date."""
        if name.lower() not in self._index():
            self.cli.run("upsert", "property", "--name", name, "--type", core.new_property_type(sample).value)
            self._load_props()
        found = self._index().get(name.lower())
        if not found:
            raise LogseqError(f"could not create property {name!r}")
        return core.property_spec(found[0])

    def choices(self, ident: str) -> dict[str, EntityId]:
        """{title: id} of the property's choices; empty for a free-text one.
        Only text choices: a number property keeps its choices' values in
        :logseq.property/value."""
        rows = self.cli.query("[:find ?t ?c :in $ ?p :where [?pe :db/ident ?p] "
                              "[?c :block/closed-value-property ?pe] [?c :block/title ?t]]", [":" + ident])
        return dict(rows or [])

    def find_tags(self, names: Iterable[str]) -> dict[str, str]:
        """{name: ":ident"} of the tags among `names` that exist."""
        wanted = {n.lower(): n for n in names}
        if not wanted:
            return {}
        rows = self.cli.query("[:find ?n ?id :in $ [?n ...] :where [?c :block/name ?n] "
                              "[?c :block/tags :logseq.class/Tag] [?c :db/ident ?id]]", [list(wanted)]) or []
        by_lower = {n: ":" + i for n, i in rows}
        return {n: by_lower[n.lower()] for n in names if n.lower() in by_lower}

    def find_journals(self, ymds: Iterable[core.Ymd]) -> dict[core.Ymd, EntityId]:
        by_day = {core.journal_day(*ymd): ymd for ymd in ymds}
        if not by_day:
            return {}
        rows = self.cli.query("[:find ?d ?j :in $ [?d ...] :where [?j :block/journal-day ?d]]", [list(by_day)]) or []
        return {by_day[d]: j for d, j in rows}

    def journal(self, y: str, m: str, d: str) -> EntityId:
        found = self.find_journals([(y, m, d)])
        if found:
            return found[(y, m, d)]
        return int(self.cli.run("upsert", "page", "--page", f"{y}-{m}-{d}")["result"][0])

    def page(self, title: str) -> EntityId:
        """The page titled `title`, created if missing and brought back if it
        is in the recycle bin, as writing [[title]] in the app does. The CLI's
        own upsert does both, so there is no separate lookup."""
        try:
            return int(self.cli.run("upsert", "page", "--page", title)["result"][0])
        except LogseqError as e:
            if "recycled" not in str(e):
                raise
            return int(self.cli.run("upsert", "page", "--page", title, "--restore")["result"][0])

    def set_parent(self, page_id: EntityId, parent: str) -> None:
        """Put the page under `parent` (a namespace page such as Session), last
        among its siblings. `upsert page` refuses names with "/", so this is the
        CLI-side equivalent of creating "Parent/title"."""
        parent_id = self.page(parent)
        if self.cli.query("[:find ?x . :in $ ?p :where [?p :block/parent ?x]]", [page_id]) == parent_id:
            return
        last = self.cli.query(
            "[:find (max ?o) . :in $ ?s :where [?c :block/parent ?s] [?c :block/name] [?c :block/order ?o]]",
            [parent_id])
        self.cli.transact([[page_id, "block/parent", parent_id], [page_id, "block/order", order_after(last)]])

    def find_page(self, name: str) -> EntityId | None:
        """The page a [[name]] link means: a journal for a date, `b` under `a`
        for "a/b". A missing page is created, except under a namespace."""
        ymd = core.date_ymd(name)
        if ymd:
            return self.journal(*ymd)
        *parents, leaf = name.lower().split("/")
        if not parents:
            return self.page(name)
        found = self.cli.query(
            "[:find [(pull ?p [:db/id {:block/parent [:block/name {:block/parent 8}]}]) ...] "
            ":in $ ?n :where [?p :block/name ?n]]", [leaf]) or []
        return core.namespace_page(found, parents)

    def properties(self, props: Mapping[str, object]) -> tuple[dict[str, core.EdnValue], list[str]]:
        """{'date': '[[2026-11-06]]', 'tags': '#x'} -> (property edn map, tag
        idents), creating what they point at."""
        return core.property_values(props, gather(self, [props]))


def gather(graph: Graph, property_sets: Iterable[Mapping[str, object] | None] = (),
           tag_names: Iterable[str] = (), titles: Iterable[str] = (), waiting: bool = False) -> core.Lookups:
    """Find everything a write points at, create what is missing, and find it
    again: the properties, then their choices, journals and pages (which
    depend on the properties' types), the tags, and the targets of the links
    in `titles`."""
    entries, prop_tags = core.all_entries(property_sets)
    tag_names = [*prop_tags, *tag_names]
    cli = graph.cli

    # Properties.
    skipped: dict[str, str] = {}
    to_create = core.missing_properties(entries, graph._index()) if entries else {}
    for name, ptype in to_create.items():
        try:
            cli.run("upsert", "property", "--name", name, "--type", ptype.value)
        except LogseqError as e:
            # A name taken by a built-in property (status in a fresh graph)
            # cannot be created as a user property from the CLI.
            skipped[name.lower()] = str(e)
    if to_create:
        graph._load_props()
    specs = core.property_specs(entries, graph._index()) if entries else {}
    for name in dict.fromkeys(n for n, s in specs.items() if s is None):
        reason = skipped.get(name.lower(), f"could not create property {name!r}")
        print(f"logseq-db: skipped property {name}: {reason}", file=sys.stderr)

    # Choices, then what the values need.
    idents = core.choice_idents(specs) + ([core.STATUS_IDENT] if waiting else [])
    choices = {i: graph.choices(i) for i in dict.fromkeys(idents)}
    with_choices = {i: c for i, c in choices.items() if c or i == core.STATUS_IDENT}
    needs = core.value_needs(entries, specs, with_choices)
    to_add = core.missing_choices(needs, with_choices, waiting)
    for ident, title in to_add:
        cli.add_choice(ident, title)
    if to_add:
        with_choices |= {i: graph.choices(i) for i in dict.fromkeys(i for i, _ in to_add)}
    for ident, title in to_add:
        if title not in with_choices.get(ident, {}):
            raise LogseqError(f"could not add choice {title!r} to {ident}")

    ymds = core.journals_needed(needs)
    journals = graph.find_journals(ymds)
    for ymd in core.missing_keys(ymds, journals):
        journals[ymd] = graph.journal(*ymd)
    pages = {t: graph.page(t) for t in core.pages_needed(needs)}

    # Tags.
    tags = graph.find_tags(tag_names)
    to_tag = core.missing_keys(tag_names, tags)
    for name in to_tag:
        cli.run("upsert", "tag", "--name", name)
    if to_tag:
        tags = graph.find_tags(tag_names)
    for name in core.missing_keys(tag_names, tags):
        raise LogseqError(f"could not create tag {name!r}")

    # Link targets.
    page_names, block_uuids = core.link_targets(titles)
    link_ids = {name: graph.find_page(name) for name in page_names}
    for name, page_id in link_ids.items():
        if page_id is None:
            print(f"logseq-db: no page {name!r} to link; the CLI cannot create one under a namespace",
                  file=sys.stderr)
    found_ids = [i for i in link_ids.values() if i is not None]
    uuid_rows = cli.query("[:find ?e ?u :in $ [?e ...] :where [?e :block/uuid ?u]]", [found_ids]) if found_ids else []
    uuid_of = dict(uuid_rows or [])
    existing_blocks = cli.query("[:find [?u ...] :in $ [?u ...] :where [_ :block/uuid ?u]]",
                                [[uuid.UUID(u) for u in block_uuids]]) if block_uuids else []

    return core.Lookups(
        specs=specs,
        choices={i: c for i, c in with_choices.items() if i != core.STATUS_IDENT},
        tags=tags,
        journals=journals,
        pages=pages,
        links={name: (uuid_of.get(i) if i is not None else None) for name, i in link_ids.items()},
        blocks=frozenset(str(u) for u in existing_blocks or []),
        waiting=with_choices[core.STATUS_IDENT][core.WAITING] if waiting else None,
    )


def apply(cli: Cli, commands: Iterable[core.Command], inserted: Mapping[str, EntityId] | None = None) -> None:
    """Carry out core's commands. `inserted` maps the uuid of a block just
    inserted to its entity id."""
    def entity(ref: core.EntityRef) -> EntityId:
        match ref:
            case core.NewBlock(u):
                if inserted is None or u not in inserted:
                    raise LogseqError(f"block {u} was not inserted")
                return inserted[u]
            case int():
                return ref
            case _:
                assert_never(ref)

    for cmd in commands:
        match cmd:
            case core.Upsert(kind, ref, args):
                cli.run("upsert", kind, "--id", str(entity(ref)), *args)
            case core.SaveBlock(ref, title, refs):
                cli.save_block(entity(ref), title, refs)
            case _:
                assert_never(cmd)


# --- Writing ----------------------------------------------------------------


def write(cfg: Config, page: str, properties: Mapping[str, object] | None = None,
          blocks: Iterable[Node] | None = None, parent: str | None = None) -> tuple[EntityId, int]:
    """Upsert `page` (under the namespace page `parent`, if given), set its
    properties, append `blocks` (a tree of {content, children?, tags?,
    properties?}). A block's `properties` hold user properties by name, and
    the Task fields status, priority, deadline and scheduled. Returns (page id,
    block count).

    Everything the write points at is found or created first, so a value the
    graph cannot take fails before any block goes in; a failure after that
    removes the blocks again."""
    tree, parsed = core.prepare_blocks(blocks)
    rows = insert_rows(tree)
    nodes = list(preorder(tree))
    properties = properties or {}

    with session(cfg) as cli:
        graph = Graph(cli)
        page_id = graph.page(page)
        if parent:
            graph.set_parent(page_id, parent)
        lk = gather(graph,
                    property_sets=[properties] + [rest for _, rest in parsed],
                    tag_names=[t for node in nodes for t in node.get("tags") or []],
                    titles=[r.title for r in rows],
                    waiting=any(change.waiting for change, _ in parsed))

        page_commands = core.update_commands("page", page_id, *core.property_values(properties, lk))
        commands = core.block_commands(rows, nodes, parsed, lk)

        apply(cli, page_commands)
        if not rows:
            return page_id, 0
        try:
            ids = cli.insert_blocks(page_id, rows)
            apply(cli, commands, {r.uuid: i for r, i in zip(rows, ids, strict=True)})
        except BaseException:
            remove_inserted(cli, [r.uuid for r in rows if r.parent is None])
            raise
        return page_id, len(ids)


def set_task(cli: Cli, graph: Graph, block_id: EntityId, change: TaskChange) -> None:
    """Make the block a Task with `change`."""
    lk = gather(graph, waiting=change.waiting)
    apply(cli, core.task_commands(block_id, change, lk.waiting))


TASK_READBACK = ("[:find (pull ?b [:block/title {:logseq.property/status [:block/title]} "
                 "{:logseq.property/priority [:block/title]}]) . :in $ ?u :where [?b :block/uuid ?u]]")


def update_task(cfg: Config, ref: str, fields: Mapping[str, object]) -> dict[str, str | None]:
    """Change an existing block's task fields (status, priority, deadline,
    scheduled), as `upsert task` does. `ref` is the block's uuid, bare or as
    [[uuid]] / ((uuid)). A bad value or an unknown block changes nothing.
    Returns {"uuid", "title", "status", "priority"} as read back afterwards."""
    block_uuid, change = core.task_change(ref, fields)

    with session(cfg) as cli:
        block_id = cli.query("[:find ?e . :in $ ?u :where [?e :block/uuid ?u]]", [block_uuid])
        if block_id is None:
            raise LogseqError(f"no block {block_uuid}")
        set_task(cli, Graph(cli), block_id, change)
        found = cli.query(TASK_READBACK, [block_uuid])

    return core.task_summary(block_uuid, found)


def remove_inserted(cli: Cli, top_uuids: Sequence[str]) -> None:
    """Delete the inserted trees whose roots are `top_uuids`, so a failed write
    leaves no half-written blocks behind."""
    try:
        found = cli.query("[:find [?u ...] :in $ [?u ...] :where [_ :block/uuid ?u]]",
                          [[uuid.UUID(u) for u in top_uuids]]) or []
        if found:
            cli.delete_blocks([str(u) for u in found])
    except LogseqError as e:
        print(f"logseq-db: could not remove the blocks of the failed write {list(top_uuids)}: {e}", file=sys.stderr)


def update(cli: Cli, kind: core.UpdateKind, entity_id: EntityId, values: Mapping[str, object],
           tags: Sequence[str]) -> None:
    apply(cli, core.update_commands(kind, entity_id, values, tags))


def query(cfg: Config, q: str) -> Json:
    with session(cfg) as cli:
        return cli.query(q)


def make_choices(cfg: Config, name: str, dry_run: bool = False) -> dict[str, int]:
    """Turn the text values of the property `name` into its choices, so it
    shows them as chips and offers them to pick from. Per distinct text, one
    value block becomes the choice, the other pages and blocks with that text
    are pointed at it and their own value blocks are deleted. Returns
    {text: pages and blocks with it}."""
    with session(cfg) as cli:
        graph = Graph(cli)
        graph._load_props()
        if name.lower() not in graph._index():
            raise LogseqError(f"no property {name!r}")
        spec = graph.property(name)
        if spec.type not in core.TEXT_TYPES or spec.card != "one":
            raise LogseqError(f"{name} is a {spec.type_name} property with cardinality {spec.card}; "
                              "only a single text or url value can become a choice")
        rows = cli.query(
            "[:find ?o ?v ?u ?t :in $ ?p :where [?pe :db/ident ?p] [?o ?p ?v] [?v :block/uuid ?u] "
            "[?v :block/title ?t] (not [?v :block/closed-value-property ?pe])]", [":" + spec.ident])
        groups = core.group_values(rows)
        counts = {title: len(group) for title, group in groups.items()}
        if dry_run or not groups:
            return counts
        existing = graph.choices(spec.ident)

        plan = core.choices_plan(spec.ident, groups, existing)

        cli.make_choices(spec.ident, plan.new)
        for datoms in core.chunks(plan.repoint, 200):
            cli.transact(datoms)
        for uuids in core.chunks(plan.duplicates, 200):
            cli.delete_blocks(uuids)
        return counts


def find_pages(cfg: Config, date: str, tags: Sequence[str]) -> list[dict[str, Any]]:
    """Pages whose `date` is `date` (YYYY-MM-DD) and that carry one of `tags`,
    with their properties by title: [{"title", "properties": {name: text}}]."""
    y, m, d = date.split("-")
    day = core.journal_day(y, m, d)
    with session(cfg) as cli:
        date_ident = Graph(cli).property("date").ident
        page_ids = cli.query(core.pages_query(date_ident, day, tags)) or []
        pages = [(cli.query(f"[:find [?t ...] :where [{pid} :block/title ?t]]"),
                  cli.query(core.page_properties_query(pid)))
                 for pid in sorted(set(page_ids))]
    return [core.page_summary(titles, rows) for titles, rows in pages]


def available(cfg: Config) -> bool:
    """The CLI runs and the graph is on this machine."""
    try:
        if cfg.desktop:
            return listed(Cli(cfg))
        with session(cfg):
            return True
    except (LogseqError, OSError, subprocess.SubprocessError):
        return False


def listed(cli: Cli) -> bool:
    return core.graph_listed(cli.run("graph", "list", graph=False), cli.cfg.graph)


# The CLI creates an empty graph for any graph name it is given, and a failed
# `sync download` reports success and leaves one behind, so a listed graph may
# hold nothing. A downloaded one carries the server's graph id and the user's
# properties.
DOWNLOADED_QUERY = (
    '[:find ?v . :where [?k :db/ident :logseq.kv/graph-uuid] [?k :kv/value ?v]'
    ' [?p :db/ident ?i] [(namespace ?i) ?ns] [(= ?ns "user.property")]]'
)


def downloaded(cli: Cli) -> bool:
    """The graph is listed and holds what the sync server has. Checked once,
    then remembered in a marker file, since the query starts a worker."""
    if not listed(cli):
        return False
    marker = os.path.join(STATE_DIR, f"downloaded-{cli.cfg.graph}")
    if os.path.exists(marker):
        return True
    if not cli.query(DOWNLOADED_QUERY):
        return False
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    open(marker, "w").close()
    return True


# --- CLI-only setup -----------------------------------------------------------


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def login(cfg: Config, use_browser: bool = True, out: IO[str] = sys.stdout, inp: IO[str] = sys.stdin) -> Json:
    """`logseq login` on a machine without a usable browser.

    The CLI only prints the authorize URL once login has finished and tries to
    open a browser before listening, so the URL is built here from a state and
    PKCE verifier handed to the CLI through its config.
    """
    if cfg.desktop:
        raise LogseqError("login is for CLI-only machines; the desktop app owns ~/logseq/auth.json here.")
    s = cfg.sync
    if not s.get("authorizeEndpoint"):
        raise LogseqError("sync.authorizeEndpoint is required for login.")
    client_id = resolve_value(s.get("clientId"))
    if not client_id:
        raise LogseqError(f"sync.clientId resolved to nothing: {describe_source(s.get('clientId'))}")
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    config_path = Cli(cfg).config_path
    assert config_path is not None
    with open(config_path) as f:
        base_text = f.read()

    url = core.authorize_url(s, client_id, state, core.pkce_challenge(verifier))
    config_text = core.login_config_text(base_text, state, verifier)

    path = os.path.join(STATE_DIR, f"login-{os.getpid()}.edn")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(config_text)
    proc = subprocess.Popen(list(cfg.cli) + ["login", "--config", path, "-o", "json"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            if _port_open(8765) or proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is not None:
            assert proc.stdout is not None and proc.stderr is not None
            raise LogseqError(f"logseq login exited early: {proc.stdout.read()}{proc.stderr.read()}")

        w3m = shutil.which("w3m")
        if use_browser and w3m and inp.isatty():
            print("Sign in with w3m. Once it shows the callback page, quit with q.", file=out)
            subprocess.run([w3m, url])
            # The CLI answers the callback before it exchanges the code for tokens.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=30)
        if proc.poll() is None:
            print(f"Open this URL in a browser and sign in:\n\n{url}\n", file=out)
            print("Paste the URL the browser ends on (http://localhost:8765/auth/callback?...):", file=out)
            callback = core.callback_query(inp.readline().strip(), state)
            with contextlib.suppress(OSError):
                urllib.request.urlopen(CALLBACK_URI + "?" + callback, timeout=10).read()
        stdout, stderr = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
        with contextlib.suppress(OSError):
            os.unlink(path)
    return core.login_data(proc.returncode, stdout, stderr)


def _remove_graph(cli: Cli) -> None:
    with contextlib.suppress(LogseqError):
        cli.run("server", "stop")
    cli.run("graph", "remove")


def download(cfg: Config, replace: bool = False) -> None:
    """Fetch the graph from the sync server. `replace` sets aside a graph that
    is already here (to "Unlinked graphs", where the CLI keeps removed ones)
    and fetches it again, e.g. after it diverged from the server."""
    cli = Cli(cfg)
    marker = os.path.join(STATE_DIR, f"downloaded-{cfg.graph}")
    try:
        if listed(cli):
            already = not replace and downloaded(cli)
            pending = (cli.run("sync", "status") or {}).get("pending-local") if replace else None
            refusal = core.download_refusal(cfg.graph, replace, already, pending)
            if refusal:
                raise refusal
            # `sync download` refuses to run over the empty graph left behind.
            _remove_graph(cli)
            with contextlib.suppress(FileNotFoundError):
                os.remove(marker)

        password = cfg.e2ee_password()
        failure = None
        try:
            cli.run(*["sync", "download"] + (["--e2ee-password", password] if password else []), timeout_ms=1800000)
        except LogseqError as e:
            failure = e
        # The worker can still be indexing the fresh graph and time out the
        # check, which then reads as a failed download; give it a while.
        confirmation = core.Confirmation.UNKNOWN
        for _ in range(10):
            try:
                confirmation = core.Confirmation.DOWNLOADED if downloaded(cli) else core.Confirmation.EMPTY
                break
            except LogseqError:
                time.sleep(30)

        error = core.download_error(cfg.graph, confirmation, failure)

        # A failed download creates the graph before it fails.
        if confirmation is core.Confirmation.EMPTY and listed(cli):
            _remove_graph(cli)
        if error:
            raise error
    finally:
        with contextlib.suppress(LogseqError):
            cli.run("server", "stop")
