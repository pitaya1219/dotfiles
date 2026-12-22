"""The pure half of logseq-db: everything that decides what to send to the
Logseq CLI, the db worker or Zitadel, or what their answers mean, without
running anything. logseqdb.py reads, calls these, then writes.

Nothing here may touch the file system, a process, the network, the clock or
a random source; a function that needs one of those takes its result as an
argument. Values are immutable: frozen dataclasses, tuples and Mappings.
`mypy --strict` checks this module.
"""
import base64
import dataclasses
import enum
import hashlib
import json
import re
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any, Literal, NamedTuple, assert_never

# Decoded JSON as the CLI and the worker answer it; its shape is theirs.
Json = Any
EntityId = int
Ymd = tuple[str, str, str]


class LogseqError(RuntimeError):
    pass


# --- Vocabulary -----------------------------------------------------------------


class TaskStatus(enum.StrEnum):
    """What `upsert task --status` takes (logseq-cli 2.0.2). Waiting is one of
    this graph's own choices: the CLI rejects it, so it is not here."""
    BACKLOG = "backlog"
    TODO = "todo"
    DOING = "doing"
    IN_REVIEW = "in-review"
    DONE = "done"
    CANCELED = "canceled"


class Priority(enum.StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class PropertyType(enum.StrEnum):
    DEFAULT = "default"
    URL = "url"
    DATE = "date"
    NODE = "node"
    PAGE = "page"
    NUMBER = "number"
    CHECKBOX = "checkbox"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object) -> "PropertyType":
        return cls.OTHER


# The types whose values are text, so they can be turned into choices.
TEXT_TYPES = (PropertyType.DEFAULT, PropertyType.URL)

Cardinality = Literal["one", "many"]


@dataclasses.dataclass(frozen=True)
class PropertySpec:
    ident: str
    type: PropertyType
    card: Cardinality
    type_name: str  # as the graph names it, also for a type PropertyType does not know


class SyncPhase(enum.Enum):
    DONE = "done"            # nothing pending, checksums agree
    CAUGHT_UP = "caught-up"  # nothing pending, txs agree, checksums do not
    BEHIND = "behind"


class Row(NamedTuple):
    """A block to insert: preorder, parent before child."""
    uuid: str
    parent: str | None
    title: str


# --- Encoding -----------------------------------------------------------------


def edn(value: object) -> str:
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
        return json.dumps(str(value), ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + " ".join(edn(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + " ".join(f"{edn(k)} {edn(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"cannot encode {value!r} as EDN")


def transit_str(text: str) -> str:
    """A string as transit JSON reads it back: one starting with ~, ^ or `
    would otherwise be taken for a tagged value."""
    return "~" + text if text[:1] in ("~", "^", "`") else text


def is_entity_id(x: object) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


# --- CLI and worker -------------------------------------------------------------


def cli_command(base: Sequence[str], args: Sequence[str], graph: str | None,
                config_path: str | None, timeout_ms: int) -> list[str]:
    cmd = [*base, *args, "-o", "json", "--timeout-ms", str(timeout_ms)]
    if graph:
        cmd += ["-g", graph]
    if config_path:
        cmd += ["--config", config_path]
    return cmd


def cli_data(args: Sequence[str], returncode: int, stdout: str, stderr: str) -> Json:
    """The data of a CLI answer: its last stdout line, a JSON body with
    status "ok"."""
    out = stdout.strip()
    try:
        body = json.loads(out.splitlines()[-1]) if out else {}
    except json.JSONDecodeError:
        body = {}
    if returncode != 0 or body.get("status") != "ok":
        error = body.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        raise LogseqError(f"logseq {' '.join(args[:2])} failed: {message or out or stderr.strip()}")
    return body.get("data")


def query_args(q: str, inputs: object = None) -> list[str]:
    return ["query", "--query", q] + (["--inputs", edn(inputs)] if inputs is not None else [])


def cli_config_text(sync: Mapping[str, Any], client_id: str) -> str:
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


def find_server(servers: Json, graph: str) -> Json:
    return next((s for s in servers or [] if s.get("graph") == graph), None)


def graph_listed(graphs: Json, name: str) -> bool:
    names = (graphs or {}).get("graphs") or (graphs or {}).get("items") or []
    return any((g if isinstance(g, str) else g.get("name") or g.get("graph")) == name for g in names)


def invoke_body(repo: str, ops: Json) -> str:
    """The worker's /v1/invoke body that applies outliner `ops` to `repo`."""
    args = [repo, ops, ["^ "]]
    return json.dumps({"method": "thread-api/apply-outliner-ops", "argsTransit": json.dumps(args)})


def tx_entity_ids(tx: Sequence[Sequence[Any]]) -> list[EntityId]:
    """The entity ids a tx of [entity, attribute, value] names, sorted."""
    return sorted({x for e, _, v in tx for x in (e, v) if is_entity_id(x)})


def datoms(tx: Sequence[Sequence[Any]], uuids: Mapping[EntityId, str]) -> list[Json]:
    """Transit :db/add datoms naming entities by uuid ({entity id: uuid}), not
    db id: ops made offline are replayed after the remote txs, where a db id can
    name another entity, and the sync then drops the whole tx as a conflicting
    upsert."""
    missing = [i for i in tx_entity_ids(tx) if i not in uuids]
    if missing:
        raise LogseqError(f"no uuid for entities {missing}")

    def ref(x: Any) -> Any:
        return ["~:block/uuid", "~u" + uuids[x]] if is_entity_id(x) else x

    return [["~:db/add", ref(e), "~:" + a.lstrip(":"), ref(v)] for e, a, v in tx]


def insert_blocks_op(target_uuid: str, rows: Sequence[Row]) -> Json:
    """The outliner op appending `rows` as the last children of the block
    `target_uuid`."""
    blocks = []
    for row in rows:
        block: list[Any] = ["^ ", "~:block/uuid", "~u" + row.uuid, "~:block/title", transit_str(row.title)]
        if row.parent:
            block += ["~:block/parent", ["~:block/uuid", "~u" + row.parent]]
        blocks.append(block)
    opts = ["^ ", "~:sibling?", False, "~:bottom?", True, "~:keep-uuid?", True,
            "~:replace-empty-target?", False, "~:outliner-op", "~:insert-blocks"]
    return ["~:insert-blocks", [blocks, "~u" + target_uuid, opts]]


def ids_in_order(rows: Sequence[Row], found: Mapping[str, EntityId]) -> list[EntityId]:
    """The entity ids of `rows` in their order, from {uuid: entity id}."""
    missing = [r.uuid for r in rows if r.uuid not in found]
    if missing:
        raise LogseqError(f"inserted blocks not found: {missing}")
    return [found[r.uuid] for r in rows]


def save_block_ops(block_uuid: str, title: str, ref_uuids: Iterable[str], tag_uuids: Iterable[str]) -> list[Json]:
    """save-block with :block/refs to `ref_uuids` plus the block's tags, and
    the refs again as plain datoms: save-block keeps the refs of an unchanged
    title."""
    refs = [["~:block/uuid", "~u" + u] for u in dict.fromkeys([*ref_uuids, *tag_uuids])]
    block = ["^ ", "~:block/uuid", "~u" + block_uuid, "~:block/title", transit_str(title), "~:block/refs", refs]
    ops: list[Json] = [["~:save-block", [block, ["^ "]]]]
    if refs:
        ops.append(["~:transact", [[["~:db/add", ["~:block/uuid", "~u" + block_uuid], "~:block/refs", r]
                                    for r in refs], ["^ "]]])
    return ops


# --- Sync -----------------------------------------------------------------------


def sync_phase(st: Mapping[str, Any]) -> SyncPhase:
    """Where a `sync status` answer stands."""
    if st.get("last-error"):
        raise LogseqError(f"sync failed: {st['last-error']}")
    if (st.get("pending-local") == 0 and st.get("local-checksum")
            and st.get("local-checksum") == st.get("remote-checksum")):
        return SyncPhase.DONE
    if (st.get("pending-local") == 0 and st.get("local-tx") is not None
            and st.get("local-tx") == st.get("remote-tx")):
        return SyncPhase.CAUGHT_UP
    return SyncPhase.BEHIND


def track_divergence(phase: SyncPhase, since: float | None, now: float, grace: float) -> tuple[float | None, bool]:
    """(since when the graph has been caught up with differing checksums,
    whether that has lasted longer than `grace` seconds). Caught up with
    nothing left to send, the local copy has drifted from the server and
    waiting will not fix it; a while is allowed for it to settle first."""
    if phase is not SyncPhase.CAUGHT_UP:
        return None, False
    if since is None:
        return now, False
    return since, now - since > grace


def diverged_error(graph: str, st: Mapping[str, Any]) -> LogseqError:
    return LogseqError(
        f"{graph} on this machine has diverged from the server "
        f"(checksum {st.get('local-checksum')} here, {st.get('remote-checksum')} there). "
        f"Nothing is waiting to be sent; fetch it again with `logseq-db download --replace`.")


# --- Download -------------------------------------------------------------------


class Confirmation(enum.Enum):
    """What the check after `sync download` found."""
    DOWNLOADED = "downloaded"
    EMPTY = "empty"      # the graph is there and holds nothing of the server's
    UNKNOWN = "unknown"  # the worker never answered the check


def download_refusal(graph: str, replace: bool, downloaded: bool, pending: int | None) -> LogseqError | None:
    """Why a graph that is already listed must not be fetched again, if it must not."""
    if not replace and downloaded:
        return LogseqError(f"{graph} is already downloaded; `--replace` fetches it again.")
    if replace and pending:
        return LogseqError(f"{graph} here has {pending} change(s) not yet sent; replacing it would lose them.")
    return None


def download_error(graph: str, confirmation: Confirmation, failure: LogseqError | None) -> LogseqError | None:
    """What a download that ended in `confirmation` reports. A graph that came
    down empty is to be removed first; an unconfirmed one is left in place."""
    match confirmation:
        case Confirmation.DOWNLOADED:
            return None
        case Confirmation.UNKNOWN:
            return LogseqError(f"could not confirm that {graph} came down; it is left in place. "
                               f"Check it with `logseq-db status` before downloading again.")
        case Confirmation.EMPTY:
            return failure or LogseqError(
                f"sync download reported success, but {graph} came down empty and was removed. "
                f"The worker log is under ~/logseq/graphs/Unlinked graphs/{graph}/; retry the download.")
        case _:
            assert_never(confirmation)


# --- Graph values -----------------------------------------------------------------


WIKI = re.compile(r"\[\[([^\]]+)\]\]")
BLOCK_REF = re.compile(r"\(\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)\)")
DATE = re.compile(r"^\s*(?:\[\[)?(\d{4})-(\d{2})-(\d{2})(?:\]\])?\s*$")


def split_refs(value: str) -> list[str]:
    """'[[a]] #b #[[c d]] e' -> ['a', 'b', 'c d', 'e']."""
    out = []
    for m in re.finditer(r"#\[\[([^\]]+)\]\]|\[\[([^\]]+)\]\]|#(\S+)", value):
        out.append(next(g for g in m.groups() if g))
    rest = re.sub(r"#\[\[[^\]]+\]\]|\[\[[^\]]+\]\]|#\S+", " ", value).strip()
    if rest:
        out.append(rest)
    return out


def date_ymd(text: str) -> Ymd | None:
    m = DATE.match(text)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def journal_day(y: str, m: str, d: str) -> int:
    return int(f"{y}{m}{d}")


def property_index(items: Json) -> dict[str, list[Json]]:
    """{lowercased title: [property]} of the user properties in `list property`.
    Built-in properties are left out: their names (status, priority) collide
    with the user's and most take only their own closed values."""
    props: dict[str, list[Json]] = {}
    for it in items or []:
        if it.get("db/ident", "").startswith("user.property/"):
            props.setdefault((it.get("block/title") or "").lower(), []).append(it)
    return props


def property_spec(item: Json) -> PropertySpec:
    """A property from `list property`."""
    card: Cardinality = "many" if item.get("db/cardinality", "").endswith("many") else "one"
    type_name = str(item.get("logseq.property/type", "default"))
    return PropertySpec(str(item["db/ident"]), PropertyType(type_name), card, type_name)


def new_property_type(sample: str | None) -> PropertyType:
    return PropertyType.DATE if sample and DATE.match(sample) else PropertyType.DEFAULT


def namespace_page(entities: Iterable[Json], parents: Sequence[str]) -> EntityId | None:
    """The id of the entity whose chain of :block/parent names ends with
    `parents`, from pulls of {:db/id, :block/parent {:block/name, :block/parent ...}}."""
    for entity in entities:
        chain: list[str] = []
        parent = entity.get("block/parent")
        while parent:
            chain.insert(0, parent.get("block/name", ""))
            parent = parent.get("block/parent")
        if chain[-len(parents):] == list(parents):
            return int(entity["db/id"])
    return None


PlainValue = str | int | float | bool


def literal_value(ptype: PropertyType, raw: str) -> PlainValue:
    """A text property value -> what the CLI expects, for the types that need
    no lookup in the graph (not date, node or page)."""
    match ptype:
        case PropertyType.NUMBER:
            return float(raw) if "." in raw else int(raw)
        case PropertyType.CHECKBOX:
            return raw.strip().lower() in ("true", "yes", "1")
        case PropertyType.DEFAULT:
            return escape_number_tags(raw)
        case _:
            return raw


def choice_titles(raw: str, card: Cardinality) -> tuple[str, ...]:
    if card == "many":
        return tuple(t.strip() for t in raw.split(",") if t.strip())
    return (raw.strip(),)


# What a text property value needs from the graph before it can be written.

@dataclasses.dataclass(frozen=True)
class Choices:
    titles: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Journal:
    ymd: Ymd


@dataclasses.dataclass(frozen=True)
class Pages:
    titles: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Plain:
    value: PlainValue


ValueNeed = Choices | Journal | Pages | Plain


def value_need(spec: PropertySpec, raw: str, has_choices: bool) -> ValueNeed:
    if spec.type in TEXT_TYPES and has_choices:
        return Choices(choice_titles(raw, spec.card))
    match spec.type:
        case PropertyType.DATE:
            ymd = date_ymd(raw)
            if ymd is None:
                raise LogseqError(f"{raw!r} is not a YYYY-MM-DD date")
            return Journal(ymd)
        case PropertyType.NODE | PropertyType.PAGE:
            return Pages(tuple(split_refs(raw)))
        case _:
            return Plain(literal_value(spec.type, raw))


Entry = tuple[str, str]


def property_entries(props: Mapping[str, object] | None) -> tuple[list[Entry], list[str]]:
    """(the (name, text) of each property that is set, the tag names in `tags`)."""
    entries: list[Entry] = []
    tags: list[str] = []
    for name, raw in (props or {}).items():
        if raw is None or str(raw).strip() == "":
            continue
        if name.lower() == "tags":
            tags += split_refs(str(raw))
        else:
            entries.append((name, str(raw)))
    return entries, tags


def all_entries(property_sets: Iterable[Mapping[str, object] | None]) -> tuple[list[Entry], list[str]]:
    entries: list[Entry] = []
    tags: list[str] = []
    for props in property_sets:
        e, t = property_entries(props)
        entries += e
        tags += t
    return entries, tags


def missing_properties(entries: Iterable[Entry], index: Mapping[str, Sequence[Json]]) -> dict[str, PropertyType]:
    """{name: type} of the properties to create, typed by their first value."""
    out: dict[str, PropertyType] = {}
    for name, raw in entries:
        if name.lower() not in index and not any(n.lower() == name.lower() for n in out):
            out[name] = new_property_type(raw)
    return out


def property_specs(entries: Iterable[Entry], index: Mapping[str, Sequence[Json]]) -> dict[str, PropertySpec | None]:
    """{name: spec}, None for a property the graph does not have."""
    return {name: property_spec(index[name.lower()][0]) if index.get(name.lower()) else None
            for name, _ in entries}


def choice_idents(specs: Mapping[str, PropertySpec | None]) -> list[str]:
    """The properties whose values could be choices, to look their choices up."""
    return list(dict.fromkeys(s.ident for s in specs.values() if s is not None and s.type in TEXT_TYPES))


def value_needs(entries: Iterable[Entry], specs: Mapping[str, PropertySpec | None],
                choices: Mapping[str, Mapping[str, EntityId]]) -> list[tuple[PropertySpec, ValueNeed]]:
    """Per entry of a known property, what its value needs. Raises for a value
    its property cannot take."""
    out = []
    for name, raw in entries:
        spec = specs.get(name)
        if spec is not None:
            out.append((spec, value_need(spec, raw, spec.ident in choices)))
    return out


STATUS_IDENT = "logseq.property/status"
WAITING = "Waiting"


def missing_choices(needs: Iterable[tuple[PropertySpec, ValueNeed]],
                    choices: Mapping[str, Mapping[str, EntityId]], waiting: bool) -> list[tuple[str, str]]:
    """(ident, title) of the choices to add."""
    wanted = [(spec.ident, t) for spec, need in needs if isinstance(need, Choices) for t in need.titles]
    if waiting:
        wanted.append((STATUS_IDENT, WAITING))
    return [w for w in dict.fromkeys(wanted) if w[1] not in choices.get(w[0], {})]


def journals_needed(needs: Iterable[tuple[PropertySpec, ValueNeed]]) -> list[Ymd]:
    return list(dict.fromkeys(need.ymd for _, need in needs if isinstance(need, Journal)))


def pages_needed(needs: Iterable[tuple[PropertySpec, ValueNeed]]) -> list[str]:
    return list(dict.fromkeys(t for _, need in needs if isinstance(need, Pages) for t in need.titles))


def missing_keys[K](wanted: Iterable[K], found: Mapping[K, object]) -> list[K]:
    return [k for k in dict.fromkeys(wanted) if k not in found]


def link_targets(titles: Iterable[str]) -> tuple[list[str], list[str]]:
    """([[page]] names, ((block)) uuids) linked from any of `titles`."""
    pages: list[str] = []
    blocks: list[str] = []
    for title in titles:
        p, b = links(title)
        pages += p
        blocks += b
    return list(dict.fromkeys(pages)), list(dict.fromkeys(blocks))


@dataclasses.dataclass(frozen=True)
class Lookups:
    """What a write points at, found or created in the graph beforehand."""
    specs: Mapping[str, PropertySpec | None] = dataclasses.field(default_factory=dict)  # None: skipped
    choices: Mapping[str, Mapping[str, EntityId]] = dataclasses.field(default_factory=dict)  # only properties with choices
    tags: Mapping[str, str] = dataclasses.field(default_factory=dict)  # name: ":ident"
    journals: Mapping[Ymd, EntityId] = dataclasses.field(default_factory=dict)
    pages: Mapping[str, EntityId] = dataclasses.field(default_factory=dict)
    links: Mapping[str, str | None] = dataclasses.field(default_factory=dict)  # [[name]]: uuid, None: no such page
    blocks: frozenset[str] = frozenset()  # ((uuid)) refs that exist
    waiting: EntityId | None = None


EdnValue = PlainValue | EntityId | list[EntityId] | None


def property_values(props: Mapping[str, object] | None, lk: Lookups) -> tuple[dict[str, EdnValue], list[str]]:
    """{'date': '[[2026-11-06]]', 'tags': '#x'} -> (property edn map, tag idents)."""
    entries, tag_names = property_entries(props)
    values: dict[str, EdnValue] = {}
    for spec, need in value_needs(entries, lk.specs, lk.choices):
        value: EdnValue
        match need:
            case Choices(titles):
                ids = [lk.choices[spec.ident][t] for t in titles]
                value = ids if spec.card == "many" else ids[0]
            case Journal(ymd):
                value = lk.journals[ymd]
            case Pages(titles):
                ids = [lk.pages[t] for t in titles]
                value = ids if spec.card == "many" else (ids[0] if ids else None)
            case Plain(v):
                value = v
            case _:
                assert_never(need)
        values[":" + spec.ident] = value
    return values, [lk.tags[t] for t in tag_names]


def link_refs(title: str, lk: Lookups) -> list[str]:
    """The uuids `title` links to: its [[pages]] that exist, then its ((blocks)) that do."""
    pages, blocks = links(title)
    return [u for n in pages if (u := lk.links.get(n))] + [u for u in blocks if u in lk.blocks]


# --- Writing ----------------------------------------------------------------------


# `#400` in text (a PR or issue number) reads as a tag once the block is
# edited in the app and creates a page "400". `\#400` displays the same and
# stays text. Code spans and fences are left as written.
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
NUMBER_TAG = re.compile(r"(?<![\\\w&/#])#(\d+)")


def escape_number_tags(text: str) -> str:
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
TASK_STATUS = {"TODO": TaskStatus.TODO, "LATER": TaskStatus.TODO, "DOING": TaskStatus.DOING,
               "NOW": TaskStatus.DOING, "DONE": TaskStatus.DONE, "CANCELED": TaskStatus.CANCELED,
               "CANCELLED": TaskStatus.CANCELED}


# A block's status, priority and dates are the built-in properties of a Task.
# They are not looked up as user properties (the user's own `Status` has the
# same name); `upsert task` sets them.
TASK_FIELDS = ("status", "priority", "deadline", "scheduled")
STATUS_SPELLINGS = {"backlog": TaskStatus.BACKLOG, "todo": TaskStatus.TODO, "later": TaskStatus.TODO,
                    "doing": TaskStatus.DOING, "now": TaskStatus.DOING, "in progress": TaskStatus.DOING,
                    "in-progress": TaskStatus.DOING, "in review": TaskStatus.IN_REVIEW,
                    "in-review": TaskStatus.IN_REVIEW, "done": TaskStatus.DONE,
                    "canceled": TaskStatus.CANCELED, "cancelled": TaskStatus.CANCELED}
WAITING_SPELLINGS = ("waiting", "wait")
TASK_DATE = re.compile(r"^(?:\[\[)?(\d{4}-\d{2}-\d{2})(?:\]\])?$")


@dataclasses.dataclass(frozen=True)
class TaskChange:
    """A block's task fields as `upsert task` sets them. Waiting is made a
    Task as Backlog first, then given the Waiting choice."""
    status: TaskStatus | None = None
    waiting: bool = False
    priority: Priority | None = None
    deadline: str | None = None
    scheduled: str | None = None

    def args(self) -> list[str]:
        out: list[str] = []
        if self.status is not None:
            out += ["--status", self.status.value]
        if self.priority is not None:
            out += ["--priority", self.priority.value]
        if self.deadline:
            out += ["--deadline", self.deadline]
        if self.scheduled:
            out += ["--scheduled", self.scheduled]
        return out


def split_task_fields(props: Mapping[str, object] | None) -> tuple[dict[str, object], dict[str, object]]:
    """(task fields, other properties) of a block's `properties`."""
    task: dict[str, object] = {}
    rest: dict[str, object] = {}
    for key, raw in (props or {}).items():
        if key.lower() in TASK_FIELDS:
            task[key.lower()] = raw
        else:
            rest[key] = raw
    return task, rest


def parse_task(task: Mapping[str, object], marker_status: TaskStatus | None = None) -> TaskChange:
    """A block's task fields. An explicit status beats the TODO/DOING marker.
    Raises LogseqError for a value the graph does not take, before anything is
    written."""
    status, waiting = marker_status, False
    text = str(task.get("status") or "").strip()
    if text:
        key = text.lower()
        if key in WAITING_SPELLINGS:
            status, waiting = TaskStatus.BACKLOG, True
        elif key in STATUS_SPELLINGS:
            status = STATUS_SPELLINGS[key]
        else:
            raise LogseqError(f"unknown status {text!r}; use backlog, todo, doing, waiting, in review, done or canceled")
    priority = None
    text = str(task.get("priority") or "").strip()
    if text:
        try:
            priority = Priority(text.lower())
        except ValueError:
            raise LogseqError(f"unknown priority {text!r}; use low, medium, high or urgent") from None
    dates: dict[str, str | None] = {}
    for name in ("deadline", "scheduled"):
        text = str(task.get(name) or "").strip()
        m = TASK_DATE.match(text) if text else None
        if text and not m:
            raise LogseqError(f"{name} {text!r} is not a YYYY-MM-DD date")
        dates[name] = m.group(1) if m else None
    return TaskChange(status, waiting, priority, dates["deadline"], dates["scheduled"])


def links(text: str) -> tuple[list[str], list[str]]:
    """([[page]] names, ((block)) uuids) in `text`, outside code."""
    plain = CODE.sub(" ", text)
    return list(dict.fromkeys(WIKI.findall(plain))), list(dict.fromkeys(BLOCK_REF.findall(plain)))


Node = Mapping[str, Any]


def escape_tree(blocks: Iterable[Node]) -> list[Node]:
    return [dict(node, content=escape_number_tags(node.get("content") or ""),
                 children=escape_tree(node.get("children") or []))
            for node in blocks]


def preorder(blocks: Iterable[Node]) -> Iterator[Node]:
    for node in blocks:
        yield node
        yield from preorder(node.get("children") or [])


Parsed = tuple[TaskChange, dict[str, object]]


def prepare_blocks(blocks: Iterable[Node] | None) -> tuple[list[Node], list[Parsed]]:
    """(escaped tree, per block in preorder (task change, other properties)).
    Raises LogseqError for a bad task value, so a write fails before it opens
    the graph."""
    tree = escape_tree(blocks or [])
    parsed = []
    for node in preorder(tree):
        marker = TASK_MARKER.match(node.get("content") or "")
        task, rest = split_task_fields(node.get("properties"))
        parsed.append((parse_task(task, TASK_STATUS[marker.group(1)] if marker else None), rest))
    return tree, parsed


def insert_rows(blocks: Iterable[Node], new_uuid: Callable[[], str]) -> list[Row]:
    """One row per block, in preorder, its uuid from `new_uuid()`. The title
    drops a task marker, which becomes the block's status instead."""
    rows: list[Row] = []

    def walk(nodes: Iterable[Node], parent: str | None) -> None:
        for node in nodes:
            content = node.get("content") or ""
            marker = TASK_MARKER.match(content)
            row = Row(new_uuid(), parent, content[marker.end():] if marker else content)
            rows.append(row)
            walk(node.get("children") or [], row.uuid)

    walk(blocks, None)
    return rows


# What logseqdb.apply carries out.

@dataclasses.dataclass(frozen=True)
class NewBlock:
    """A block being inserted, whose entity id is only known once it is in."""
    uuid: str


EntityRef = EntityId | NewBlock
UpdateKind = Literal["page", "block"]
UpsertKind = Literal["page", "block", "task"]


@dataclasses.dataclass(frozen=True)
class Upsert:
    kind: UpsertKind
    entity: EntityRef
    args: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class SaveBlock:
    entity: EntityRef
    title: str
    refs: tuple[str, ...]


Command = Upsert | SaveBlock


def update_commands(kind: UpdateKind, entity: EntityRef,
                    values: Mapping[str, object], tags: Sequence[str]) -> list[Command]:
    """Set a page's or block's properties and tags, one upsert each: given two
    properties, or properties and tags, in one call, the CLI leaves all of
    them out of :block/refs, so they are missing from the Linked References of
    the pages they point to."""
    cmds: list[Command] = [Upsert(kind, entity, ("--update-properties", edn({k: v}))) for k, v in values.items()]
    if tags:
        cmds.append(Upsert(kind, entity, ("--update-tags", edn(list(tags)))))
    return cmds


def task_commands(entity: EntityRef, change: TaskChange, waiting_id: EntityId | None) -> list[Command]:
    """Make the block a Task with `change`. Waiting goes in after the task
    exists, as the property value it is."""
    args = change.args()
    cmds: list[Command] = [Upsert("task", entity, tuple(args))] if args else []
    if change.waiting:
        if waiting_id is None:
            raise LogseqError("the Waiting status was not looked up")
        cmds += update_commands("block", entity, {":" + STATUS_IDENT: waiting_id}, [])
    return cmds


def block_commands(rows: Sequence[Row], nodes: Sequence[Node], parsed: Sequence[Parsed],
                   lk: Lookups) -> list[Command]:
    """What follows the insert of `rows`, per block in preorder: its
    properties and tags, its task fields, then its links."""
    cmds: list[Command] = []
    for row, node, (change, rest) in zip(rows, nodes, parsed, strict=True):
        block = NewBlock(row.uuid)
        values, tags = property_values(rest, lk)
        tags += [lk.tags[t] for t in node.get("tags") or []]
        cmds += update_commands("block", block, values, tags)
        cmds += task_commands(block, change, lk.waiting)
        if any(links(row.title)):
            cmds.append(SaveBlock(block, row.title, tuple(link_refs(row.title, lk))))
    return cmds


ORDER_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def order_after(key: str | None) -> str:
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


def block_uuid(ref: str | None) -> uuid.UUID:
    """The uuid in `ref`, bare or as [[uuid]] / ((uuid))."""
    m = UUID.match(ref or "")
    if not m:
        raise LogseqError(f"{ref!r} is not a block uuid")
    return uuid.UUID(m.group(1))


def task_change(ref: str | None, fields: Mapping[str, object]) -> tuple[uuid.UUID, TaskChange]:
    """The block and change for `logseq-db task`; raises before anything is
    opened when there is nothing valid to change."""
    u = block_uuid(ref)
    change = parse_task(fields)
    if not change.args():
        raise LogseqError("nothing to change; give a status, priority, deadline or scheduled date")
    return u, change


def task_summary(u: uuid.UUID, found: Json) -> dict[str, str | None]:
    found = found or {}
    return {"uuid": str(u), "title": found.get("block/title"),
            "status": (found.get("logseq.property/status") or {}).get("block/title"),
            "priority": (found.get("logseq.property/priority") or {}).get("block/title")}


# --- Choices ----------------------------------------------------------------------


class ValueBlock(NamedTuple):
    owner: EntityId
    value: EntityId
    uuid: str


def group_values(rows: Iterable[tuple[EntityId, EntityId, str, str]] | None) -> dict[str, list[ValueBlock]]:
    """{text: [value block]} from rows of (owner, value, value uuid, text)."""
    groups: dict[str, list[ValueBlock]] = {}
    for owner, value, value_uuid, title in sorted(rows or []):
        groups.setdefault(title, []).append(ValueBlock(owner, value, value_uuid))
    return groups


@dataclasses.dataclass(frozen=True)
class ChoicesPlan:
    new: tuple[str, ...]                          # value block uuids that become choices
    repoint: tuple[tuple[EntityId, str, EntityId], ...]  # datoms pointing owners at the choice
    duplicates: tuple[str, ...]                   # value block uuids to delete


def choices_plan(ident: str, groups: Mapping[str, Sequence[ValueBlock]],
                 existing: Mapping[str, EntityId]) -> ChoicesPlan:
    """What turns the text values in `groups` into choices of `ident`, given
    its `existing` choices. Per text without a choice, its first value block
    becomes it."""
    target = {title: existing.get(title, group[0].value) for title, group in groups.items()}
    moved = [(b, title) for title, group in groups.items() for b in group if b.value != target[title]]
    return ChoicesPlan(
        new=tuple(group[0].uuid for title, group in groups.items() if title not in existing),
        repoint=tuple((b.owner, ident, target[title]) for b, title in moved),
        duplicates=tuple(b.uuid for b, _ in moved),
    )


def chunks[T](items: Sequence[T], size: int) -> list[Sequence[T]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


# --- Pages ------------------------------------------------------------------------


def pages_query(date_ident: str, day: int, tags: Iterable[str]) -> str:
    names = "#{" + " ".join(edn(t.lower()) for t in tags) + "}"
    return ("[:find [?p ...] :where "
            f"[?p :{date_ident} ?j] [?j :block/journal-day {day}] "
            "[?p :block/tags ?t] [?t :block/name ?tn] "
            f"[(contains? {names} ?tn)]]")


def page_properties_query(page_id: EntityId) -> str:
    # User property values are entities (a text value is a block of its own),
    # so each value's title is its text.
    return ("[:find ?pt ?vt :where "
            f"[{page_id} ?a ?v] [(namespace ?a) ?ns] [(= ?ns \"user.property\")] "
            "[?prop :db/ident ?a] [?prop :block/title ?pt] [?v :block/title ?vt]]")


def page_summary(titles: Sequence[str] | None, rows: Iterable[Sequence[str]] | None) -> dict[str, Any]:
    """{"title", "properties": {name: text}} from a page's titles and its
    (property title, value text) rows."""
    props: dict[str, list[str]] = {}
    for pt, vt in rows or []:
        if vt:
            props.setdefault(pt.lower(), []).append(vt)
    return {"title": (titles or [""])[0], "properties": {k: " ".join(sorted(v)) for k, v in props.items()}}


# --- Sign-in ----------------------------------------------------------------------


CALLBACK_URI = "http://localhost:8765/auth/callback"


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorize_url(sync: Mapping[str, Any], client_id: str, state: str, challenge: str) -> str:
    return str(sync["authorizeEndpoint"]) + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "scope": sync.get("scope") or "openid email profile offline_access",
        "redirect_uri": CALLBACK_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })


def login_config_text(base_text: str, state: str, verifier: str) -> str:
    """The CLI config `base_text` with the state and PKCE verifier of a login
    whose URL is built here, and the browser left closed."""
    text = base_text.rstrip().rstrip("}")
    return f"{text} :open-browser false :oauth-state {edn(state)} :oauth-code-verifier {edn(verifier)}}}\n"


def callback_query(callback: str, state: str) -> str:
    """The query string of the pasted callback URL, if it belongs to the login
    started with `state`."""
    query = urllib.parse.urlparse(callback).query
    if urllib.parse.parse_qs(query).get("state", [""])[0] != state:
        raise LogseqError("that URL is not this login's callback (state differs).")
    return query


def login_data(returncode: int, stdout: str, stderr: str) -> Json:
    try:
        body = json.loads(stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        body = {}
    if returncode != 0 or body.get("status") != "ok":
        raise LogseqError(f"logseq login failed: {stdout or stderr}")
    return body.get("data") or {}
