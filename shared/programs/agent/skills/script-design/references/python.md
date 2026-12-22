# Python idioms for a pure core

Assumes Python 3.11 or later (`enum.StrEnum`, `typing.assert_never`); 3.12
for `def f[T](...)` generics.

## Layout

```
tool/
  bin/tool              argparse, exit codes; calls the shell
  lib/toolcore.py       pure: types, parsing, decisions, plans
  lib/tool.py           impure: clients, sessions, gather, apply
  tests/test_toolcore.py
  tests/test_tool.py    the shell against recording fakes
```

`tool.py` does `import toolcore as core` and may re-export names callers
already use: `from toolcore import LogseqError, edn  # noqa: F401`.

## Closed sets

```python
class TaskStatus(enum.StrEnum):
    TODO = "todo"
    DONE = "done"

class PropertyType(enum.StrEnum):
    DEFAULT = "default"
    DATE = "date"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object) -> "PropertyType":
        return cls.OTHER          # keep the raw name next to it for messages

Cardinality = Literal["one", "many"]
```

A `StrEnum` compares equal to its string, but pass `.value` when building a
command line or JSON, so what leaves the program is a plain `str`.

Parse at the boundary, once:

```python
try:
    priority = Priority(text.lower())
except ValueError:
    raise ToolError(f"unknown priority {text!r}") from None
```

## Sum types and exhaustive matching

```python
@dataclasses.dataclass(frozen=True)
class Upsert:
    kind: Literal["page", "block"]
    entity: int | NewBlock
    args: tuple[str, ...]

@dataclasses.dataclass(frozen=True)
class SaveBlock:
    entity: int | NewBlock
    title: str

Command = Upsert | SaveBlock

def apply(client, commands: Iterable[Command]) -> None:
    for cmd in commands:
        match cmd:
            case Upsert(kind, entity, args):
                client.run("upsert", kind, "--id", str(resolve(entity)), *args)
            case SaveBlock(entity, title):
                client.save(resolve(entity), title)
            case _:
                assert_never(cmd)
```

`assert_never` makes the type checker report a new `Command` member that
`apply` does not handle. The same works over an enum: `match phase:` with one
`case` per member and `case _: assert_never(phase)`.

## Immutable values

- `@dataclasses.dataclass(frozen=True)` for records; `typing.NamedTuple` when
  callers already unpack it as a tuple (rows, pairs).
- Fields typed `tuple[...]`, `frozenset[...]`, `Mapping[...]`; build a `dict`
  in the shell, hand it over as `Mapping`.
- Defaults: `dataclasses.field(default_factory=dict)` for mappings,
  `frozenset()` for sets.

## Injecting what is impure

```python
def insert_rows(blocks, new_uuid: Callable[[], str]) -> list[Row]: ...
def track_divergence(phase, since: float | None, now: float, grace: float): ...
```

The shell passes `lambda: str(uuid.uuid4())` and `time.time()`; a test passes
`iter(["1", "2"]).__next__` and fixed numbers.

## External data

Decoded JSON from a CLI or API is `Any` by nature. Name it once
(`Json = Any`) and convert to typed records at the edge (`property_spec(item)
-> PropertySpec`). Do not let `Json` travel into the decisions.

## Enforcing purity

```python
def test_core_imports_nothing_that_does_io(self):
    tree = ast.parse(Path(LIB, "toolcore.py").read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    self.assertLessEqual(imported, {"collections.abc", "dataclasses", "enum", "json", "re", "typing", "uuid"})
```

`uuid` is allowed for the `UUID` type; calling `uuid.uuid4()` in the core is
still a review finding. `os`, `subprocess`, `socket`, `urllib.request`,
`time`, `random`, `secrets` and `datetime.now` stay out.

## Type checking in the build

`mypy --strict` on the core, and on the shell where it is feasible. In a Nix
derivation:

```nix
nativeBuildInputs = [ pkgs.python3 pkgs.python3Packages.mypy ];
doCheck = true;
checkPhase = ''
  runHook preCheck
  python3 -m unittest discover -s tests
  (cd lib && mypy --strict --cache-dir=/dev/null toolcore.py tool.py)
  runHook postCheck
'';
```

Keep `.mypy_cache` out of the source filter and `.gitignore`.

## Testing the shell

Give the shell a recording fake of the client: `run(*args)` appends to
`calls` and answers from a table; `query(q, inputs)` matches on a substring
of the query. Patch the session context manager to yield the fake. Assert on
`calls` for order-sensitive behaviour, and that nothing was inserted when a
bad value is found during gather.
