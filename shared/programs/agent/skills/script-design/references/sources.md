# Sources

What each viewpoint in SKILL.md comes from. Read the original when a case
does not fit the summary.

- **Impureim sandwich**: Mark Seemann, "Impureim sandwich" (2020-03-02),
  <https://blog.ploeh.dk/2020/03/02/impureim-sandwich/>. Gather from impure
  sources, call a pure function, act on its result; pure functions never
  invoke impure actions. He finds the shape "conspicuously often possible",
  not always.
- **When the middle needs more data**: Mark Seemann, "A sandwich with extra
  data" (2026-11-30),
  <https://blog.ploeh.dk/2026/11/30/a-sandwich-with-extra-data>. Default to
  fetching up front and accepting a little waste; otherwise optimise for the
  common path, cache, or move the branch into a combinator at the
  composition root. Basis of viewpoint 2.
- **Functional core, imperative shell**: Gary Bernhardt, "Boundaries" (2012),
  <https://www.destroyallsoftware.com/talks/boundaries>. Values, not code, as
  the boundary between parts; the core has many paths and few dependencies,
  the shell the reverse.
- **Hoisting I/O in Python**: Brandon Rhodes, "Hoisting Your I/O" (PyWaw
  Summit 2015), slides at
  <https://rhodesmill.org/brandon/slides/2015-05-pywaw/hoist>, video at
  <https://pyvideo.org/pywaw-summit-2015/hoist-your-io.html>. Move I/O up to
  top-level glue so lower routines decide without doing.
- **Parse, don't validate**: Alexis King (2019-11-05),
  <https://lexi-lambda.github.io/blog/2019/11/05/parse-don-t-validate/>.
  Turn input into a type that keeps what was checked; scattered re-checking
  ("shotgun parsing") lets bad input change state before it fails. Basis of
  viewpoints 5 and 6.
- **Make illegal states unrepresentable**: Yaron Minsky's phrase from his
  "Effective ML" talk at Jane Street; a Python treatment is
  <https://spookylukey.github.io/proficient-pythonista/make_illegal_states_unrepresentable.html>.
  Basis of viewpoint 7.
- **Exhaustiveness checking in Python**: typing documentation, "Unreachable
  Code and Exhaustiveness Checking",
  <https://typing.python.org/en/latest/guides/unreachable.html>
  (`assert_never`, matching over enums and unions).
- **When shell stops being the right tool**: Google Shell Style Guide,
  <https://google.github.io/styleguide/shellguide.html>: shell for small
  utilities and wrappers; past about 100 lines or non-straightforward control
  flow, rewrite in a structured language early.
- **This file's format**: the Agent Skills specification,
  <https://agentskills.io/specification>. Only `name` and `description` are
  used in the frontmatter, so any agent that reads the format can load it.
