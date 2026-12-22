"""The pure half of logseq-db: everything that decides what to send to the
Logseq CLI, the db worker or Zitadel, or what their answers mean, without
running anything. logseqdb.py reads, calls these, then writes.

Nothing here may touch the file system, a process, the network, the clock or
a random source; a function that needs one of those takes its result as an
argument.
"""
import base64
import dataclasses
import hashlib
import json
import re
import urllib.parse
import uuid


class LogseqError(RuntimeError):
    pass


# --- Encoding -----------------------------------------------------------------


def edn(value):
    """Python value -> EDN. Strings starting with ':' are keywords."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return "nil"
    if isinstance(value, uuid.UUID):
        return f'#uuid "{value}"'
    if isinstance(value, str):
        if value.startswith(":") and " " not in value:
            return value
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + " ".join(edn(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + " ".join(f"{edn(k)} {edn(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"cannot encode {value!r} as EDN")


def transit_str(text):
    """A string as transit JSON reads it back: one starting with ~, ^ or `
    would otherwise be taken for a tagged value."""
    return "~" + text if text[:1] in ("~", "^", "`") else text


def is_entity_id(x):
    return isinstance(x, int) and not isinstance(x, bool)


# --- CLI and worker -------------------------------------------------------------


def cli_command(base, args, graph, config_path, timeout_ms):
    cmd = list(base) + list(args) + ["-o", "json", "--timeout-ms", str(timeout_ms)]
    if graph:
        cmd += ["-g", graph]
    if config_path:
        cmd += ["--config", config_path]
    return cmd


def cli_data(args, returncode, stdout, stderr):
    """The data of a CLI answer: its last stdout line, a JSON body with
    status "ok"."""
    out = stdout.strip()
    try:
        body = json.loads(out.splitlines()[-1]) if out else {}
    except json.JSONDecodeError:
        body = {}
    if returncode != 0 or body.get("status") != "ok":
        message = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else None
        raise LogseqError(f"logseq {' '.join(args[:2])} failed: {message or out or stderr.strip()}")
    return body.get("data")


def query_args(q, inputs):
    return ["query", "--query", q] + (["--inputs", edn(inputs)] if inputs is not None else [])


def cli_config_text(sync, client_id):
    """The CLI's config for a CLI-only machine. Without it the CLI talks to
    Logseq's own sync service and Cognito."""
    fields = {
        ":ws-url": sync.get("wsUrl"),
        ":http-base": sync.get("httpBase"),
        ":oauth-authorize-endpoint": sync.get("authorizeEndpoint"),
        ":oauth-token-endpoint": sync.get("tokenEndpoint"),
        ":oauth-client-id": client_id,
        ":oauth-scope": sync.get("scope"),
    }
    return edn({k: v for k, v in fields.items() if v}) + "\n"


def find_server(servers, graph):
    return next((s for s in servers or [] if s.get("graph") == graph), None)


def graph_listed(graphs, name):
    names = (graphs or {}).get("graphs") or (graphs or {}).get("items") or []
    return any((g if isinstance(g, str) else g.get("name") or g.get("graph")) == name for g in names)


def invoke_body(repo, ops):
    """The worker's /v1/invoke body that applies outliner `ops` to `repo`."""
    args = [repo, ops, ["^ "]]
    return json.dumps({"method": "thread-api/apply-outliner-ops", "argsTransit": json.dumps(args)})


def tx_entity_ids(tx):
    """The entity ids a tx of [entity, attribute, value] names, sorted."""
    return sorted({x for e, _, v in tx for x in (e, v) if is_entity_id(x)})


def datoms(tx, uuids):
    """Transit :db/add datoms naming entities by uuid ({entity id: uuid}), not
    db id: ops made offline are replayed after the remote txs, where a db id can
    name another entity, and the sync then drops the whole tx as a conflicting
    upsert."""
    missing = [i for i in tx_entity_ids(tx) if i not in uuids]
    if missing:
        raise LogseqError(f"no uuid for entities {missing}")

    def ref(x):
        return ["~:block/uuid", "~u" + uuids[x]] if is_entity_id(x) else x

    return [["~:db/add", ref(e), "~:" + a.lstrip(":"), ref(v)] for e, a, v in tx]


def insert_blocks_op(target_uuid, rows):
    """The outliner op appending `rows` ((uuid, parent uuid or None, title) in
    preorder) as the last children of the block `target_uuid`."""
    blocks = []
    for u, parent, title in rows:
        block = ["^ ", "~:block/uuid", "~u" + u, "~:block/title", transit_str(title)]
        if parent:
            block += ["~:block/parent", ["~:block/uuid", "~u" + parent]]
        blocks.append(block)
    opts = ["^ ", "~:sibling?", False, "~:bottom?", True, "~:keep-uuid?", True,
            "~:replace-empty-target?", False, "~:outliner-op", "~:insert-blocks"]
    return ["~:insert-blocks", [blocks, "~u" + target_uuid, opts]]


def ids_in_order(rows, found):
    """The entity ids of `rows` in their order, from {uuid: entity id}."""
    missing = [u for u, _, _ in rows if u not in found]
    if missing:
        raise LogseqError(f"inserted blocks not found: {missing}")
    return [found[u] for u, _, _ in rows]


def save_block_ops(block_uuid, title, ref_uuids, tag_uuids):
    """save-block with :block/refs to `ref_uuids` plus the block's tags, and
    the refs again as plain datoms: save-block keeps the refs of an unchanged
    title."""
    refs = [["~:block/uuid", "~u" + u] for u in dict.fromkeys(list(ref_uuids) + list(tag_uuids))]
    block = ["^ ", "~:block/uuid", "~u" + block_uuid, "~:block/title", transit_str(title), "~:block/refs", refs]
    ops = [["~:save-block", [block, ["^ "]]]]
    if refs:
        ops.append(["~:transact", [[["~:db/add", ["~:block/uuid", "~u" + block_uuid], "~:block/refs", r]
                                    for r in refs], ["^ "]]])
    return ops


# --- Sync -----------------------------------------------------------------------


def sync_phase(st):
    """Where a `sync status` answer stands: "done" when nothing is pending and
    the checksums agree, "caught-up" when nothing is pending and the txs agree
    but the checksums do not, else "behind"."""
    if st.get("last-error"):
        raise LogseqError(f"sync failed: {st['last-error']}")
    if (st.get("pending-local") == 0 and st.get("local-checksum")
            and st.get("local-checksum") == st.get("remote-checksum")):
        return "done"
    if (st.get("pending-local") == 0 and st.get("local-tx") is not None
            and st.get("local-tx") == st.get("remote-tx")):
        return "caught-up"
    return "behind"


def track_divergence(phase, since, now, grace):
    """(since when the graph has been caught up with differing checksums,
    whether that has lasted longer than `grace` seconds). Caught up with
    nothing left to send, the local copy has drifted from the server and
    waiting will not fix it; a while is allowed for it to settle first."""
    if phase != "caught-up":
        return None, False
    if since is None:
        return now, False
    return since, now - since > grace


def diverged_error(graph, st):
    return LogseqError(
        f"{graph} on this machine has diverged from the server "
        f"(checksum {st.get('local-checksum')} here, {st.get('remote-checksum')} there). "
        f"Nothing is waiting to be sent; fetch it again with `logseq-db download --replace`.")


# --- Graph values -----------------------------------------------------------------


WIKI = re.compile(r"\[\[([^\]]+)\]\]")
BLOCK_REF = re.compile(r"\(\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)\)")
DATE = re.compile(r"^\s*(?:\[\[)?(\d{4})-(\d{2})-(\d{2})(?:\]\])?\s*$")


def split_refs(value):
    """'[[a]] #b #[[c d]] e' -> ['a', 'b', 'c d', 'e']."""
    out = []
    for m in re.finditer(r"#\[\[([^\]]+)\]\]|\[\[([^\]]+)\]\]|#(\S+)", value):
        out.append(next(g for g in m.groups() if g))
    rest = re.sub(r"#\[\[[^\]]+\]\]|\[\[[^\]]+\]\]|#\S+", " ", value).strip()
    if rest:
        out.append(rest)
    return out


def journal_day(y, m, d):
    return int(f"{y}{m}{d}")


def property_index(items):
    """{lowercased title: [property]} of the user properties in `list property`.
    Built-in properties are left out: their names (status, priority) collide
    with the user's and most take only their own closed values."""
    props = {}
    for it in items or []:
        if it.get("db/ident", "").startswith("user.property/"):
            props.setdefault((it.get("block/title") or "").lower(), []).append(it)
    return props


def property_spec(item):
    """(ident, type, cardinality) of a property from `list property`."""
    card = "many" if item.get("db/cardinality", "").endswith("many") else "one"
    return item["db/ident"], item.get("logseq.property/type", "default"), card


def new_property_type(sample):
    return "date" if sample and DATE.match(sample) else "default"


def namespace_page(entities, parents):
    """The id of the entity whose chain of :block/parent names ends with
    `parents`, from pulls of {:db/id, :block/parent {:block/name, :block/parent ...}}."""
    for entity in entities:
        chain, parent = [], entity.get("block/parent")
        while parent:
            chain.insert(0, parent.get("block/name", ""))
            parent = parent.get("block/parent")
        if chain[-len(parents):] == parents:
            return entity["db/id"]
    return None


def literal_value(ptype, raw):
    """A text property value -> what the CLI expects, for the types that need
    no lookup in the graph (not date, node or page)."""
    if ptype == "number":
        return float(raw) if "." in raw else int(raw)
    if ptype == "checkbox":
        return raw.strip().lower() in ("true", "yes", "1")
    if ptype == "default":
        return escape_number_tags(raw)
    return raw


def choice_titles(raw, card):
    if card == "many":
        return [t.strip() for t in str(raw).split(",") if t.strip()]
    return [str(raw).strip()]


def property_entries(props):
    """(the (name, text) of each property that is set, the tag names in `tags`)."""
    entries, tags = [], []
    for name, raw in (props or {}).items():
        if raw is None or str(raw).strip() == "":
            continue
        if name.lower() == "tags":
            tags += split_refs(str(raw))
        else:
            entries.append((name, str(raw)))
    return entries, tags


def value_kind(ptype, card, raw, has_choices):
    """What a text property value needs from the graph: ("choices", titles),
    ("journal", (y, m, d)), ("pages", titles), or nothing: ("literal", value)."""
    if ptype in ("default", "url") and has_choices:
        return "choices", choice_titles(raw, card)
    if ptype == "date":
        m = DATE.match(raw)
        if not m:
            raise LogseqError(f"{raw!r} is not a YYYY-MM-DD date")
        return "journal", m.groups()
    if ptype in ("node", "page"):
        return "pages", split_refs(raw)
    return "literal", literal_value(ptype, raw)


@dataclasses.dataclass
class Lookups:
    """What a write points at, found or created in the graph beforehand."""
    specs: dict = dataclasses.field(default_factory=dict)     # property name: (ident, type, card), None if skipped
    choices: dict = dataclasses.field(default_factory=dict)   # ident of a property with choices: {title: id}
    tags: dict = dataclasses.field(default_factory=dict)      # tag name: ident
    journals: dict = dataclasses.field(default_factory=dict)  # (y, m, d): id
    pages: dict = dataclasses.field(default_factory=dict)     # title: id
    links: dict = dataclasses.field(default_factory=dict)     # [[name]]: uuid, None if there is no such page
    blocks: set = dataclasses.field(default_factory=set)      # ((uuid)) refs that exist
    waiting: object = None                                    # id of the Waiting status


def property_values(props, lk):
    """{'date': '[[2026-11-06]]', 'tags': '#x'} -> (property edn map, tag idents)."""
    entries, tag_names = property_entries(props)
    values = {}
    for name, raw in entries:
        if lk.specs.get(name) is None:
            continue
        ident, ptype, card = lk.specs[name]
        kind, arg = value_kind(ptype, card, raw, ident in lk.choices)
        if kind == "choices":
            ids = [lk.choices[ident][t] for t in arg]
            value = ids if card == "many" else ids[0]
        elif kind == "journal":
            value = lk.journals[tuple(arg)]
        elif kind == "pages":
            ids = [lk.pages[t] for t in arg]
            value = ids if card == "many" else (ids[0] if ids else None)
        else:
            value = arg
        values[":" + ident] = value
    return values, [lk.tags[t] for t in tag_names]


def link_refs(title, lk):
    """The uuids `title` links to: its [[pages]] that exist, then its ((blocks)) that do."""
    pages, blocks = links(title)
    return [lk.links[n] for n in pages if lk.links.get(n)] + [u for u in blocks if u in lk.blocks]


# --- Writing ----------------------------------------------------------------------


# `#400` in text (a PR or issue number) reads as a tag once the block is
# edited in the app and creates a page "400". `\#400` displays the same and
# stays text. Code spans and fences are left as written.
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
NUMBER_TAG = re.compile(r"(?<![\\\w&/#])#(\d+)")


def escape_number_tags(text):
    out, last = [], 0
    for m in CODE.finditer(text):
        out.append(NUMBER_TAG.sub(r"\\#\1", text[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(NUMBER_TAG.sub(r"\\#\1", text[last:]))
    return "".join(out)


# A file graph's `TODO text` is plain text to a DB graph; a task is a block
# with the #Task tag and a status.
TASK_MARKER = re.compile(r"^(TODO|LATER|DOING|NOW|DONE|CANCELED|CANCELLED)\s+")
TASK_STATUS = {"TODO": "todo", "LATER": "todo", "DOING": "doing", "NOW": "doing",
               "DONE": "done", "CANCELED": "canceled", "CANCELLED": "canceled"}


# A block's status, priority and dates are the built-in properties of a Task.
# They are not looked up as user properties (the user's own `Status` has the
# same name); `upsert task` sets them.
TASK_FIELDS = ("status", "priority", "deadline", "scheduled")
PRIORITIES = ("low", "medium", "high", "urgent")
# What `upsert task --status` takes (logseq-cli 2.0.2: backlog, canceled, doing,
# done, in-review, todo). Waiting is one of this graph's own choices: the CLI
# rejects it, so it is set as a property value afterwards.
CLI_STATUS = {"backlog": "backlog", "todo": "todo", "later": "todo", "doing": "doing", "now": "doing",
              "in progress": "doing", "in-progress": "doing", "in review": "in-review",
              "in-review": "in-review", "done": "done", "canceled": "canceled", "cancelled": "canceled"}
TASK_DATE = re.compile(r"^(?:\[\[)?(\d{4}-\d{2}-\d{2})(?:\]\])?$")


def split_task_fields(props):
    """(task fields, other properties) of a block's `properties`."""
    task, rest = {}, {}
    for key, raw in (props or {}).items():
        if key.lower() in TASK_FIELDS:
            task[key.lower()] = raw
        else:
            rest[key] = raw
    return task, rest


def parse_task(task, marker_status=None):
    """The `upsert task` arguments for a block's task fields, and whether its
    status is Waiting. An explicit status beats the TODO/DOING marker. Raises
    LogseqError for a value the graph does not take, before anything is written."""
    args, waiting = [], False
    status = str(task.get("status") or "").strip()
    if status:
        key = status.lower()
        if key in ("waiting", "wait"):
            # Made a Task as Backlog first; Waiting replaces it.
            args += ["--status", "backlog"]
            waiting = True
        elif key in CLI_STATUS:
            args += ["--status", CLI_STATUS[key]]
        else:
            raise LogseqError(f"unknown status {status!r}; use backlog, todo, doing, waiting, in review, done or canceled")
    elif marker_status:
        args += ["--status", marker_status]
    priority = str(task.get("priority") or "").strip()
    if priority:
        if priority.lower() not in PRIORITIES:
            raise LogseqError(f"unknown priority {priority!r}; use low, medium, high or urgent")
        args += ["--priority", priority.lower()]
    for name in ("deadline", "scheduled"):
        raw = str(task.get(name) or "").strip()
        if raw:
            m = TASK_DATE.match(raw)
            if not m:
                raise LogseqError(f"{name} {raw!r} is not a YYYY-MM-DD date")
            args += [f"--{name}", m.group(1)]
    return args, waiting


def links(text):
    """([[page]] names, ((block)) uuids) in `text`, outside code."""
    plain = CODE.sub(" ", text)
    return list(dict.fromkeys(WIKI.findall(plain))), list(dict.fromkeys(BLOCK_REF.findall(plain)))


def escape_tree(blocks):
    return [dict(node, content=escape_number_tags(node.get("content") or ""),
                 children=escape_tree(node.get("children") or []))
            for node in blocks]


def preorder(blocks):
    for node in blocks:
        yield node
        yield from preorder(node.get("children") or [])


def prepare_blocks(blocks):
    """(escaped tree, per block in preorder ((task args, waiting), other
    properties)). Raises LogseqError for a bad task value, so a write fails
    before it opens the graph."""
    blocks = escape_tree(blocks or [])
    parsed = []
    for node in preorder(blocks):
        marker = TASK_MARKER.match(node.get("content") or "")
        task, rest = split_task_fields(node.get("properties"))
        parsed.append((parse_task(task, TASK_STATUS[marker.group(1)] if marker else None), rest))
    return blocks, parsed


# A command for logseqdb.apply: ("upsert", kind, entity, args) or
# ("save-block", entity, title, ref uuids). The entity is an id, or the uuid of
# a block being inserted, whose id is only known once it is in.


def update_commands(kind, entity, values, tags):
    """Set a page's or block's properties and tags, one upsert each: given two
    properties, or properties and tags, in one call, the CLI leaves all of
    them out of :block/refs, so they are missing from the Linked References of
    the pages they point to."""
    cmds = [("upsert", kind, entity, ["--update-properties", edn({k: v})]) for k, v in values.items()]
    if tags:
        cmds.append(("upsert", kind, entity, ["--update-tags", edn(tags)]))
    return cmds


def task_commands(entity, task_args, waiting_id):
    """Apply parse_task's result, making the block a Task if it is not one.
    Waiting goes in after the task exists, as the property value it is."""
    cmds = [("upsert", "task", entity, list(task_args))] if task_args else []
    if waiting_id is not None:
        cmds += update_commands("block", entity, {":logseq.property/status": waiting_id}, [])
    return cmds


def block_commands(rows, nodes, parsed, lk):
    """What follows the insert of `rows`, per block in preorder: its
    properties and tags, its task fields, then its links."""
    cmds = []
    for (u, _, title), node, ((task_args, waiting), rest) in zip(rows, nodes, parsed):
        values, tags = property_values(rest, lk)
        tags += [lk.tags[t] for t in node.get("tags") or []]
        cmds += update_commands("block", u, values, tags)
        cmds += task_commands(u, task_args, lk.waiting if waiting else None)
        if any(links(title)):
            cmds.append(("save-block", u, title, link_refs(title, lk)))
    return cmds


def insert_rows(blocks, new_uuid):
    """(uuid from `new_uuid()`, parent uuid or None, title) per block, in
    preorder. The title drops a task marker, which becomes the block's status
    instead."""
    rows = []

    def walk(nodes, parent):
        for node in nodes:
            content = node.get("content") or ""
            marker = TASK_MARKER.match(content)
            row = (new_uuid(), parent, content[marker.end():] if marker else content)
            rows.append(row)
            walk(node.get("children") or [], row[0])

    walk(blocks, None)
    return rows


ORDER_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def order_after(key):
    """The :block/order key right after `key` (None: the first key).

    Logseq orders siblings by fractional-indexing keys: a head character that
    gives the length of an integer part in base 62 ("a" one digit, "b" two),
    then an optional fraction. Incrementing the integer part sorts after any
    fraction of the same integer."""
    if not key:
        return "a0"
    head = key[0]
    if "a" <= head <= "z":
        length = ord(head) - ord("a") + 2
    elif "A" <= head <= "Z":
        length = ord("Z") - ord(head) + 2
    else:
        raise LogseqError(f"not an order key: {key!r}")
    digits = list(key[1:length])
    for i in reversed(range(len(digits))):
        n = ORDER_DIGITS.index(digits[i]) + 1
        if n < len(ORDER_DIGITS):
            digits[i] = ORDER_DIGITS[n]
            return head + "".join(digits)
        digits[i] = "0"
    if head == "Z":
        return "a0"
    if head == "z":
        raise LogseqError(f"no order key after {key!r}")
    head = chr(ord(head) + 1)
    return head + "".join(digits + ["0"] if head > "a" else digits[1:])


# --- Tasks ------------------------------------------------------------------------


UUID = re.compile(r"^\s*(?:\[\[|\(\()?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\]\]|\)\))?\s*$")


def block_uuid(ref):
    """The uuid in `ref`, bare or as [[uuid]] / ((uuid))."""
    m = UUID.match(ref or "")
    if not m:
        raise LogseqError(f"{ref!r} is not a block uuid")
    return uuid.UUID(m.group(1))


def task_change(ref, fields):
    """(block uuid, task args, waiting) for `logseq-db task`; raises before
    anything is opened when there is nothing valid to change."""
    u = block_uuid(ref)
    task_args, waiting = parse_task(fields)
    if not task_args:
        raise LogseqError("nothing to change; give a status, priority, deadline or scheduled date")
    return u, task_args, waiting


def task_summary(u, found):
    found = found or {}
    return {"uuid": str(u), "title": found.get("block/title"),
            "status": (found.get("logseq.property/status") or {}).get("block/title"),
            "priority": (found.get("logseq.property/priority") or {}).get("block/title")}


# --- Choices ----------------------------------------------------------------------


def group_values(rows):
    """{text: [(owner, value block id, value block uuid)]} from rows of
    (owner, value, value uuid, text)."""
    groups = {}
    for owner, value, value_uuid, title in sorted(rows or []):
        groups.setdefault(title, []).append((owner, value, value_uuid))
    return groups


def choices_plan(ident, groups, existing):
    """What turns the text values in `groups` into choices of `ident`, given
    its `existing` choices ({title: id}): (value uuids to make choices of,
    datoms pointing owners at the choice, value block uuids to delete). Per
    text without a choice, its first value block becomes it."""
    new = [group[0][2] for title, group in groups.items() if title not in existing]
    target = {title: existing.get(title, group[0][1]) for title, group in groups.items()}
    repoint, duplicates = [], []
    for title, group in groups.items():
        for owner, value, value_uuid in group:
            if value != target[title]:
                repoint.append([owner, ident, target[title]])
                duplicates.append(value_uuid)
    return new, repoint, duplicates


def chunks(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


# --- Pages ------------------------------------------------------------------------


def pages_query(date_ident, day, tags):
    names = "#{" + " ".join(edn(t.lower()) for t in tags) + "}"
    return ("[:find [?p ...] :where "
            f"[?p :{date_ident} ?j] [?j :block/journal-day {day}] "
            "[?p :block/tags ?t] [?t :block/name ?tn] "
            f"[(contains? {names} ?tn)]]")


def page_properties_query(page_id):
    # User property values are entities (a text value is a block of its own),
    # so each value's title is its text.
    return ("[:find ?pt ?vt :where "
            f"[{page_id} ?a ?v] [(namespace ?a) ?ns] [(= ?ns \"user.property\")] "
            "[?prop :db/ident ?a] [?prop :block/title ?pt] [?v :block/title ?vt]]")


def page_summary(titles, rows):
    """{"title", "properties": {name: text}} from a page's titles and its
    (property title, value text) rows."""
    props = {}
    for pt, vt in rows or []:
        if vt:
            props.setdefault(pt.lower(), []).append(vt)
    return {"title": (titles or [""])[0], "properties": {k: " ".join(sorted(v)) for k, v in props.items()}}


# --- Sign-in ----------------------------------------------------------------------


CALLBACK_URI = "http://localhost:8765/auth/callback"


def pkce_challenge(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorize_url(sync, client_id, state, challenge):
    return sync["authorizeEndpoint"] + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "scope": sync.get("scope") or "openid email profile offline_access",
        "redirect_uri": CALLBACK_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


def login_config_text(base_text, state, verifier):
    """The CLI config `base_text` with the state and PKCE verifier of a login
    whose URL is built here, and the browser left closed."""
    text = base_text.rstrip().rstrip("}")
    return f"{text} :open-browser false :oauth-state {edn(state)} :oauth-code-verifier {edn(verifier)}}}\n"


def callback_query(callback, state):
    """The query string of the pasted callback URL, if it belongs to the login
    started with `state`."""
    query = urllib.parse.urlparse(callback).query
    if urllib.parse.parse_qs(query).get("state", [""])[0] != state:
        raise LogseqError("that URL is not this login's callback (state differs).")
    return query


def login_data(returncode, stdout, stderr):
    try:
        body = json.loads(stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        body = {}
    if returncode != 0 or body.get("status") != "ok":
        raise LogseqError(f"logseq login failed: {stdout or stderr}")
    return body.get("data") or {}
