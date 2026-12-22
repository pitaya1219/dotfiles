import ast
import dataclasses
import json
import os
import sys
import unittest
import uuid

LIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib")
sys.path.insert(0, LIB)
import logseqcore as core  # noqa: E402

U1 = "aaaaaaaa-0000-0000-0000-000000000001"
U2 = "aaaaaaaa-0000-0000-0000-000000000002"


class PurityTest(unittest.TestCase):
    def test_imports_nothing_that_does_io(self):
        with open(os.path.join(LIB, "logseqcore.py")) as f:
            tree = ast.parse(f.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertLessEqual(imported, {"base64", "collections.abc", "dataclasses", "enum", "hashlib", "json", "re", "typing",
                                         "urllib.parse", "uuid"})


class CliTest(unittest.TestCase):
    def test_command(self):
        self.assertEqual(core.cli_command(["logseq"], ("sync", "status"), "g", "/c.edn", 5000),
                         ["logseq", "sync", "status", "-o", "json", "--timeout-ms", "5000",
                          "-g", "g", "--config", "/c.edn"])
        self.assertEqual(core.cli_command(["logseq"], ("server", "list"), None, None, 1),
                         ["logseq", "server", "list", "-o", "json", "--timeout-ms", "1"])

    def test_data_is_read_from_the_last_line(self):
        out = 'progress\n{"status": "ok", "data": {"result": 3}}\n'
        self.assertEqual(core.cli_data(("query",), 0, out, ""), {"result": 3})

    def test_error_message_wins(self):
        out = json.dumps({"status": "error", "error": {"message": "graph recycled"}})
        with self.assertRaisesRegex(core.LogseqError, "logseq upsert page failed: graph recycled"):
            core.cli_data(("upsert", "page", "--page", "x"), 1, out, "")

    def test_stderr_when_there_is_no_output(self):
        with self.assertRaisesRegex(core.LogseqError, "boom"):
            core.cli_data(("sync", "status"), 1, "", "boom\n")

    def test_query_args(self):
        self.assertEqual(core.query_args("[:find]", None), ["query", "--query", "[:find]"])
        self.assertEqual(core.query_args("[:find]", [1]), ["query", "--query", "[:find]", "--inputs", "[1]"])

    def test_config_leaves_out_what_is_unset(self):
        text = core.cli_config_text({"httpBase": "https://s", "scope": None}, "id")
        self.assertEqual(text, '{:http-base "https://s" :oauth-client-id "id"}\n')

    def test_find_server(self):
        servers = [{"graph": "a"}, {"graph": "b", "repo": "r"}]
        self.assertEqual(core.find_server(servers, "b"), {"graph": "b", "repo": "r"})
        self.assertIsNone(core.find_server(None, "b"))

    def test_graph_listed(self):
        self.assertTrue(core.graph_listed({"graphs": ["x", "g"]}, "g"))
        self.assertTrue(core.graph_listed({"items": [{"graph": "g"}]}, "g"))
        self.assertFalse(core.graph_listed(None, "g"))


class OutlinerTest(unittest.TestCase):
    def test_datoms_name_entities_by_uuid(self):
        tx = [[5, "block/parent", 6], [5, ":block/order", "a1"]]
        self.assertEqual(core.tx_entity_ids(tx), [5, 6])
        self.assertEqual(core.datoms(tx, {5: U1, 6: U2}), [
            ["~:db/add", ["~:block/uuid", "~u" + U1], "~:block/parent", ["~:block/uuid", "~u" + U2]],
            ["~:db/add", ["~:block/uuid", "~u" + U1], "~:block/order", "a1"],
        ])

    def test_datoms_refuse_an_entity_without_uuid(self):
        with self.assertRaisesRegex(core.LogseqError, r"\[6\]"):
            core.datoms([[5, "block/parent", 6]], {5: U1})

    def test_a_boolean_is_not_an_entity(self):
        self.assertEqual(core.tx_entity_ids([[5, "x", True]]), [5])

    def test_ids_in_order(self):
        rows = [core.Row(U1, None, "a"), core.Row(U2, U1, "b")]
        self.assertEqual(core.ids_in_order(rows, {U2: 8, U1: 7}), [7, 8])
        with self.assertRaisesRegex(core.LogseqError, "not found"):
            core.ids_in_order(rows, {U1: 7})

    def test_save_block_adds_tags_to_refs_once(self):
        ops = core.save_block_ops(U1, "~x", [U2], [U2, "t"])
        (op, (block, _)), (tx_op, (tx, _)) = ops
        self.assertEqual(op, "~:save-block")
        self.assertEqual(block[block.index("~:block/title") + 1], "~~x")
        refs = block[block.index("~:block/refs") + 1]
        self.assertEqual(refs, [["~:block/uuid", "~u" + U2], ["~:block/uuid", "~ut"]])
        self.assertEqual(tx_op, "~:transact")
        self.assertEqual([d[3] for d in tx], refs)

    def test_save_block_without_refs_is_one_op(self):
        self.assertEqual(len(core.save_block_ops(U1, "x", [], [])), 1)

    def test_invoke_body(self):
        body = json.loads(core.invoke_body("repo", [["~:x", []]]))
        self.assertEqual(body["method"], "thread-api/apply-outliner-ops")
        self.assertEqual(json.loads(body["argsTransit"]), ["repo", [["~:x", []]], ["^ "]])


class SyncPhaseTest(unittest.TestCase):
    def status(self, local, remote, pending=0, ltx=10, rtx=10):
        return {"pending-local": pending, "local-tx": ltx, "remote-tx": rtx,
                "local-checksum": local, "remote-checksum": remote}

    def test_phases(self):
        P = core.SyncPhase
        self.assertIs(core.sync_phase(self.status("a", "a")), P.DONE)
        self.assertIs(core.sync_phase(self.status("a", "b")), P.CAUGHT_UP)
        self.assertIs(core.sync_phase(self.status("a", "b", pending=1)), P.BEHIND)
        self.assertIs(core.sync_phase(self.status("a", "b", rtx=11)), P.BEHIND)
        self.assertIs(core.sync_phase(self.status(None, None, ltx=None, rtx=None)), P.BEHIND)

    def test_last_error_raises(self):
        with self.assertRaisesRegex(core.LogseqError, "sync failed"):
            core.sync_phase({"last-error": "x"})

    def test_divergence_needs_the_grace_to_pass(self):
        up, behind = core.SyncPhase.CAUGHT_UP, core.SyncPhase.BEHIND
        self.assertEqual(core.track_divergence(up, None, 100, 30), (100, False))
        self.assertEqual(core.track_divergence(up, 100, 130, 30), (100, False))
        self.assertEqual(core.track_divergence(up, 100, 131, 30), (100, True))
        self.assertEqual(core.track_divergence(behind, 100, 200, 30), (None, False))


class GraphValuesTest(unittest.TestCase):
    def test_property_index_keeps_user_properties(self):
        items = [{"db/ident": "user.property/a", "block/title": "Area"},
                 {"db/ident": "logseq.property/status", "block/title": "Status"}]
        self.assertEqual(list(core.property_index(items)), ["area"])

    def test_property_spec(self):
        self.assertEqual(core.property_spec({"db/ident": "user.property/x", "db/cardinality": "db.cardinality/many"}),
                         core.PropertySpec("user.property/x", core.PropertyType.DEFAULT, "many", "default"))

    def test_an_unknown_type_keeps_its_name(self):
        spec = core.property_spec({"db/ident": "user.property/x", "logseq.property/type": "datetime"})
        self.assertIs(spec.type, core.PropertyType.OTHER)
        self.assertEqual((spec.type_name, spec.card), ("datetime", "one"))
        self.assertEqual(core.literal_value(spec.type, "2026"), "2026")

    def test_new_property_type(self):
        self.assertEqual(core.new_property_type("[[2026-11-06]]"), "date")
        self.assertEqual(core.new_property_type("x"), "default")
        self.assertEqual(core.new_property_type(None), "default")

    def test_namespace_page(self):
        entities = [{"db/id": 1, "block/parent": {"block/name": "other"}},
                    {"db/id": 2, "block/parent": {"block/name": "b", "block/parent": {"block/name": "a"}}}]
        self.assertEqual(core.namespace_page(entities, ["a", "b"]), 2)
        self.assertEqual(core.namespace_page(entities, ["b"]), 2)
        self.assertIsNone(core.namespace_page(entities, ["c"]))

    def test_literal_value(self):
        self.assertEqual(core.literal_value("number", "3"), 3)
        self.assertEqual(core.literal_value("number", "3.5"), 3.5)
        self.assertTrue(core.literal_value("checkbox", " Yes "))
        self.assertEqual(core.literal_value("default", "PR #4"), "PR \\#4")
        self.assertEqual(core.literal_value("url", "https://x/#4"), "https://x/#4")

    def test_choice_titles(self):
        self.assertEqual(core.choice_titles("@a, @b,", "many"), ("@a", "@b"))
        self.assertEqual(core.choice_titles(" a, b ", "one"), ("a, b",))


class WriteTest(unittest.TestCase):
    def test_prepare_blocks(self):
        blocks, parsed = core.prepare_blocks([{"content": "TODO #4", "properties": {"priority": "high", "area": "x"}}])
        self.assertEqual(blocks[0]["content"], "TODO \\#4")
        self.assertEqual(parsed, [(core.TaskChange(core.TaskStatus.TODO, priority=core.Priority.HIGH), {"area": "x"})])

    def test_prepare_blocks_rejects_a_bad_value(self):
        with self.assertRaises(core.LogseqError):
            core.prepare_blocks([{"content": "a", "children": [{"content": "b", "properties": {"status": "?"}}]}])

    def test_insert_rows_take_their_uuids(self):
        ids = iter(["1", "2"])
        rows = core.insert_rows([{"content": "DONE a", "children": [{"content": "b"}]}], lambda: next(ids))
        self.assertEqual(rows, [("1", None, "a"), ("2", "1", "b")])


class TaskTest(unittest.TestCase):
    def test_block_uuid_spellings(self):
        for ref in (U1, f"[[{U1}]]", f"(({U1}))", f" {U1} "):
            self.assertEqual(core.block_uuid(ref), uuid.UUID(U1), ref)
        with self.assertRaises(core.LogseqError):
            core.block_uuid("[[not]]")

    def test_task_change_needs_something(self):
        self.assertEqual(core.task_change(U1, {"status": "done"}), (uuid.UUID(U1), core.TaskChange(core.TaskStatus.DONE)))
        with self.assertRaisesRegex(core.LogseqError, "nothing to change"):
            core.task_change(U1, {"status": None})

    def test_task_summary(self):
        found = {"block/title": "t", "logseq.property/priority": {"block/title": "High"}}
        self.assertEqual(core.task_summary(uuid.UUID(U1), found),
                         {"uuid": U1, "title": "t", "status": None, "priority": "High"})
        self.assertEqual(core.task_summary(uuid.UUID(U1), None)["title"], None)


class ChoicesTest(unittest.TestCase):
    def test_plan(self):
        rows = [(10, 100, "u100", "a"), (11, 101, "u101", "a"), (12, 102, "u102", "b"), (13, 103, "u103", "c")]
        groups = core.group_values(rows)
        plan = core.choices_plan("user.property/x", groups, {"c": 900})
        # "a" and "b" have no choice yet: their first value block becomes it.
        self.assertEqual(plan, core.ChoicesPlan(
            new=("u100", "u102"),
            repoint=((11, "user.property/x", 100), (13, "user.property/x", 900)),
            duplicates=("u101", "u103")))

    def test_chunks(self):
        self.assertEqual(core.chunks([1, 2, 3], 2), [[1, 2], [3]])
        self.assertEqual(core.chunks([], 2), [])


class PagesTest(unittest.TestCase):
    def test_query(self):
        q = core.pages_query("user.property/date-x", 20261106, ["Claude-Code-Session"])
        self.assertIn("[?p :user.property/date-x ?j] [?j :block/journal-day 20261106]", q)
        self.assertIn('#{"claude-code-session"}', q)

    def test_summary(self):
        rows = [["Model", "b"], ["model", "a"], ["Empty", ""]]
        self.assertEqual(core.page_summary(["T"], rows), {"title": "T", "properties": {"model": "a b"}})
        self.assertEqual(core.page_summary([], None), {"title": "", "properties": {}})


class LoginTest(unittest.TestCase):
    def test_challenge_is_rfc7636(self):
        # RFC 7636 appendix B.
        self.assertEqual(core.pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_authorize_url(self):
        url = core.authorize_url({"authorizeEndpoint": "https://a/authorize"}, "cid", "st", "ch")
        self.assertTrue(url.startswith("https://a/authorize?response_type=code&client_id=cid&"))
        self.assertIn("scope=openid+email+profile+offline_access", url)
        self.assertIn("state=st", url)

    def test_config_text(self):
        self.assertEqual(core.login_config_text('{:a "b"}\n', "s", "v"),
                         '{:a "b" :open-browser false :oauth-state "s" :oauth-code-verifier "v"}\n')

    def test_callback_must_carry_the_state(self):
        self.assertEqual(core.callback_query(core.CALLBACK_URI + "?code=c&state=s", "s"), "code=c&state=s")
        with self.assertRaisesRegex(core.LogseqError, "state differs"):
            core.callback_query(core.CALLBACK_URI + "?code=c&state=x", "s")

    def test_login_data(self):
        self.assertEqual(core.login_data(0, '{"status": "ok", "data": {"sub": "x"}}', ""), {"sub": "x"})
        with self.assertRaisesRegex(core.LogseqError, "login failed"):
            core.login_data(0, "", "nope")


class PlanTest(unittest.TestCase):
    T = core.PropertyType

    def spec(self, name, ptype, card="one"):
        return core.PropertySpec(f"user.property/{name}", ptype, card, ptype.value)

    def lookups(self, **kw):
        return core.Lookups(**{
            "specs": {"area": self.spec("area", self.T.DEFAULT), "context": self.spec("context", self.T.DEFAULT, "many"),
                      "date": self.spec("date", self.T.DATE), "project": self.spec("project", self.T.NODE),
                      "note": self.spec("note", self.T.DEFAULT), "status": None},
            "choices": {"user.property/area": {"work": 1}, "user.property/context": {"@a": 2, "@b": 3}},
            "tags": {"x": ":user.class/x", "y": ":user.class/y"},
            "journals": {("2026", "11", "06"): 40},
            "pages": {"Kraken": 50},
            **kw})

    def test_lookups_are_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            self.lookups().waiting = 1

    def test_property_entries(self):
        self.assertEqual(core.property_entries({"a": "1", "b": " ", "c": None, "Tags": "#x [[y z]]"}),
                         ([("a", "1")], ["x", "y z"]))

    def test_value_need(self):
        self.assertEqual(core.value_need(self.spec("c", self.T.DEFAULT, "many"), "@a, @b", True),
                         core.Choices(("@a", "@b")))
        self.assertEqual(core.value_need(self.spec("n", self.T.DEFAULT), "#4", False), core.Plain("\\#4"))
        self.assertEqual(core.value_need(self.spec("d", self.T.DATE), "[[2026-11-06]]", False),
                         core.Journal(("2026", "11", "06")))
        self.assertEqual(core.value_need(self.spec("p", self.T.NODE), "[[a]] #b", False), core.Pages(("a", "b")))
        self.assertEqual(core.value_need(self.spec("u", self.T.URL), "x", False), core.Plain("x"))
        with self.assertRaisesRegex(core.LogseqError, "not a YYYY-MM-DD"):
            core.value_need(self.spec("d", self.T.DATE), "soon", False)

    def test_what_to_create(self):
        index = {"area": [{"db/ident": "user.property/area"}]}
        entries = [("area", "x"), ("Due", "2026-01-02"), ("due", "y"), ("note", "z")]
        self.assertEqual(core.missing_properties(entries, index), {"Due": self.T.DATE, "note": self.T.DEFAULT})
        specs = core.property_specs(entries, index)
        self.assertEqual(specs["area"].ident, "user.property/area")
        self.assertIsNone(specs["note"])
        self.assertEqual(core.missing_keys(["a", "b", "a"], {"b": 1}), ["a"])

    def test_what_the_values_need(self):
        lk = self.lookups()
        entries = [("area", "work"), ("context", "@a, @new"), ("date", "2026-11-06"), ("project", "[[K]]"),
                   ("status", "x")]
        needs = core.value_needs(entries, lk.specs, lk.choices)
        self.assertEqual(core.missing_choices(needs, lk.choices, waiting=True),
                         [("user.property/context", "@new"), (core.STATUS_IDENT, core.WAITING)])
        self.assertEqual(core.journals_needed(needs), [("2026", "11", "06")])
        self.assertEqual(core.pages_needed(needs), ["K"])
        self.assertEqual(core.choice_idents(lk.specs), ["user.property/area", "user.property/context",
                                                        "user.property/note"])

    def test_property_values_use_the_lookups(self):
        values, tags = core.property_values(
            {"area": "work", "context": "@a, @b", "date": "[[2026-11-06]]", "project": "[[Kraken]]",
             "note": "PR #9", "status": "skipped", "tags": "#x"}, self.lookups())
        self.assertEqual(values, {":user.property/area": 1, ":user.property/context": [2, 3],
                                  ":user.property/date": 40, ":user.property/project": 50,
                                  ":user.property/note": "PR \\#9"})
        self.assertEqual(tags, [":user.class/x"])

    def test_update_commands(self):
        self.assertEqual(core.update_commands("page", 7, {":a": 1, ":b": [2]}, [":t"]), [
            core.Upsert("page", 7, ("--update-properties", "{:a 1}")),
            core.Upsert("page", 7, ("--update-properties", "{:b [2]}")),
            core.Upsert("page", 7, ("--update-tags", "[:t]")),
        ])
        self.assertEqual(core.update_commands("page", 7, {}, []), [])

    def test_task_commands(self):
        waiting = core.TaskChange(core.TaskStatus.BACKLOG, waiting=True)
        self.assertEqual(core.task_commands(7, waiting, 77), [
            core.Upsert("task", 7, ("--status", "backlog")),
            core.Upsert("block", 7, ("--update-properties", "{:logseq.property/status 77}")),
        ])
        self.assertEqual(core.task_commands(7, core.TaskChange(), None), [])
        with self.assertRaisesRegex(core.LogseqError, "Waiting"):
            core.task_commands(7, waiting, None)

    def test_task_change_args_are_plain_strings(self):
        args = core.TaskChange(core.TaskStatus.IN_REVIEW, priority=core.Priority.URGENT, deadline="2026-01-02").args()
        self.assertEqual(args, ["--status", "in-review", "--priority", "urgent", "--deadline", "2026-01-02"])
        self.assertEqual({type(a) for a in args}, {str})

    def test_block_commands_keep_the_order_per_block(self):
        rows = [core.Row(U1, None, "see [[Kraken]] and [[Nowhere]]"), core.Row(U2, U1, "plain")]
        nodes = [{"tags": ["y"]}, {}]
        parsed = [(core.TaskChange(core.TaskStatus.BACKLOG, waiting=True), {"area": "work"}), (core.TaskChange(), {})]
        lk = self.lookups(links={"Kraken": "k-uuid", "Nowhere": None}, waiting=77)
        b = core.NewBlock(U1)
        self.assertEqual(core.block_commands(rows, nodes, parsed, lk), [
            core.Upsert("block", b, ("--update-properties", "{:user.property/area 1}")),
            core.Upsert("block", b, ("--update-tags", "[:user.class/y]")),
            core.Upsert("task", b, ("--status", "backlog")),
            core.Upsert("block", b, ("--update-properties", "{:logseq.property/status 77}")),
            core.SaveBlock(b, "see [[Kraken]] and [[Nowhere]]", ("k-uuid",)),
        ])

    def test_link_refs(self):
        lk = self.lookups(links={"a": "ua"}, blocks=frozenset({U2}))
        self.assertEqual(core.link_refs(f"[[a]] (({U1})) (({U2}))", lk), ["ua", U2])
        self.assertEqual(core.link_targets(["[[a]] [[b]]", f"[[a]] (({U1}))"]), (["a", "b"], [U1]))


class DownloadTest(unittest.TestCase):
    def test_refusal(self):
        self.assertRegex(str(core.download_refusal("g", False, True, None)), "already downloaded")
        self.assertRegex(str(core.download_refusal("g", True, False, 3)), "3 change")
        self.assertIsNone(core.download_refusal("g", True, False, 0))
        self.assertIsNone(core.download_refusal("g", False, False, None))

    def test_error(self):
        C = core.Confirmation
        failure = core.LogseqError("boom")
        self.assertIsNone(core.download_error("g", C.DOWNLOADED, failure))
        self.assertRegex(str(core.download_error("g", C.UNKNOWN, None)), "left in place")
        self.assertIs(core.download_error("g", C.EMPTY, failure), failure)
        self.assertRegex(str(core.download_error("g", C.EMPTY, None)), "came down empty")

if __name__ == "__main__":
    unittest.main()
