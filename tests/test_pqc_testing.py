"""Post-quantum cryptography campaigns: what the model sees, runs and must submit."""
from copy import deepcopy
import json
import os
from pathlib import Path
import unittest

from operator_contracts import ContractError, Protocol
from operator_contracts.modes import SOURCE_OPERATIONS

from attack_harness.composition import MODES, build_task, campaign_mode
from attack_harness.diagnostics import fatal_diagnostic
from attack_harness.pqc import RECORD_PAGE
from attack_harness.runtime import RuntimeStopped
from pqc_fixture import OPERATIONS, TESTS, PQCHost, PQCInputs, finish, handshake, pqc_bundle, pqc_campaign, run_test, select


def test_everything(host, skip=()):
    """Select every scenario, test its levels and return the citations by interface."""
    citations = {}
    for name, levels in TESTS.items():
        yield select(host, name)
        for level in levels:
            if (name, level) not in skip:
                result = yield run_test(name, level)
                citations.setdefault(name, []).append(result["citation"])
    return citations


test_everything.__test__ = False


class PQCTestingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["OPERATOR_CONTRACT_SOURCE"])
        cls.protocol = Protocol(cls.root)

    def campaign(self, script, **options):
        return pqc_campaign(self.protocol, self.root, script, **options)

    def test_each_mode_offers_exactly_its_own_tools(self):
        testing = {o["name"] for o in self.protocol.operations()} - set(SOURCE_OPERATIONS)
        for name, operations in (("attack-simulation", testing - {"engine.connection_probe"}), ("pqc-testing", OPERATIONS)):
            offered = json.loads(self.protocol.model_tools("anthropic-messages-text-tools-v1", sorted(operations), []))
            self.assertEqual({tool["name"] for tool in offered}, MODES[name].tools, name)
        campaign, _ = self.campaign(lambda host: iter(()))
        self.assertEqual(set(campaign.handlers.raw_handlers()), MODES["pqc-testing"].tools)

    def test_an_unknown_mode_is_refused_and_named(self):
        with self.assertRaises(ContractError) as raised:
            campaign_mode({"mode": "future-mode"})
        diagnostic = fatal_diagnostic(raised.exception, "campaign")
        self.assertEqual(diagnostic["reason"], "unsupported_mode")
        self.assertIn("does not support the campaign's mode", diagnostic["message"])

    def test_the_task_names_every_level_and_where_to_use_it(self):
        host = PQCHost(self.protocol, lambda host: iter(()))
        inputs = PQCInputs(self.protocol, self.root, pqc_bundle(), host)
        task = json.loads(build_task(inputs, active_scenario="database"))
        target = task["target"]
        database = next(s for s in target["services"] if s["service_id"] == "database")
        self.assertEqual((database["default"], database["switchable"], database["encryption_start"]), ("pq", True, "upgrade"))
        self.assertEqual([l["listener_id"] for l in target["listeners"]], ["interface", "grpc-listener"])
        self.assertTrue(all(l["levels"] and l["default"] for l in target["listeners"]))
        levels = {l["id"]: l for l in target["encryption_levels"]}
        self.assertEqual(len(levels), len(target["encryption_levels"]))  # Each level is described once.
        self.assertLessEqual({l for i in [*target["services"], *target["listeners"]] for l in i["levels"]}, set(levels))
        self.assertEqual({k: levels["tls12"][k] for k in ("behavior", "min_version", "max_version", "certificate")},
                         dict(behavior="negotiate", min_version="TLS1.2", max_version="TLS1.2", certificate="ecdsa-p256"))
        self.assertEqual(levels["no-encryption"]["behavior"], "withhold")
        self.assertNotIn("cipher_suites", json.dumps(target))
        algorithms = {a["name"]: a for a in target["algorithms"]["key_exchanges"]}
        self.assertEqual(algorithms["X25519MLKEM768"], dict(name="X25519MLKEM768", **{"class": "pq_hybrid"}, accepted=True))
        self.assertEqual((algorithms["MLKEM1024"]["class"], algorithms["x25519"]["accepted"]), ("pq", False))
        self.assertNotIn("accepted", target["algorithms"]["certificates"][0])  # Not judged unless listed.
        self.assertIs(target["operations"][0]["accepts_query"], False)
        self.assertEqual(task["active_scenario"]["pqc"]["levels"], TESTS["database"])

    def test_the_customers_accepted_algorithms_come_with_every_scenario(self):
        host = PQCHost(self.protocol, lambda host: iter(()))
        bundle = pqc_bundle(accepted_key_exchanges=["MLKEM1024"], accepted_certificate_algorithms=["ml-dsa-65"])
        inputs = PQCInputs(self.protocol, self.root, bundle, host)
        for scenario in (None, *TESTS):
            algorithms = json.loads(build_task(inputs, active_scenario=scenario))["target"]["algorithms"]
            self.assertEqual([a["name"] for a in algorithms["key_exchanges"] if a["accepted"]], ["MLKEM1024"])
            self.assertEqual({a["name"]: a["accepted"] for a in algorithms["certificates"]}, {"ecdsa-p256": False, "ml-dsa-65": True})

    def test_operations_show_their_path_parameters_and_query(self):
        host = PQCHost(self.protocol, lambda host: iter(()))
        inputs = PQCInputs(self.protocol, self.root, pqc_bundle(), host)
        caps = inputs._context["target"]["capabilities"]
        caps["operations"][0].update(path_parameters=["order_id"], query=True)
        from operator_contracts.canonical import _canonical_value
        from operator_contracts.target_context import compact_target_context
        _, inputs.details = compact_target_context(self.protocol, _canonical_value(inputs._context["target"], 4 << 20))
        first = json.loads(build_task(inputs))["target"]["operations"][0]
        self.assertEqual((first["path_parameters"], first["accepts_query"]), (["order_id"], True))

    def test_the_task_lists_the_users_a_test_can_be_sent_as(self):
        host = PQCHost(self.protocol, lambda host: iter(()))
        inputs = PQCInputs(self.protocol, self.root, pqc_bundle(), host)
        self.assertNotIn("identities", json.loads(build_task(inputs))["target"])
        inputs._context["target"]["capabilities"]["identities"] = [
            {"ref": "identity:alice", "identity_id": "alice", "sign_in": "basic"}]
        self.assertEqual(json.loads(build_task(inputs))["target"]["identities"], [{"identity_id": "alice", "sign_in": "basic"}])

    def test_a_test_names_the_user_it_is_sent_as(self):
        def script(host):
            yield select(host, "database")
            for caller in ({"caller_principal_id": "alice"}, {}):
                tool, arguments = run_test("database", "pq")
                yield tool, {**arguments, **caller}
            yield "record_progress", {}

        campaign, host = self.campaign(script)
        with self.assertRaises(StopIteration):
            campaign.run()
        sent = [body for operation, body, _ in host.events if operation == "engine.attempt_execute"]
        self.assertEqual([body.get("caller_principal_id") for body in sent], ["alice", None])

    def test_a_campaign_tests_a_service_the_https_interface_and_a_listener(self):
        seen = []

        def script(host):
            citations = yield from test_everything(host)
            seen.append(host.task_from_request(host.model_requests[-1]))
            yield finish(citations)

        campaign, host = self.campaign(script)
        result = campaign.run()
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(host.tested, [(name, level) for name, levels in TESTS.items() for level in levels])
        operations = [name for name, _, _ in host.events]
        # Each test's records arrive with its result: one read, never a second call by the model.
        self.assertEqual(operations.count("engine.observation_read"), len(host.tested))
        self.assertEqual(len(host.results), 1)
        for given in host.results[0]:
            self.assertEqual(len(given["observation_refs"]), len(TESTS[given["scenario_id"]]))
        # The last scenario's task still says which records cover the earlier interfaces.
        index = {s["scenario_id"]: s for s in seen[0]["scenario_index"]}
        self.assertTrue(all(level["handshake_records"] for level in index["database"]["levels"]))
        self.assertFalse(any(level["handshake_records"] for level in index["grpc-listener"]["levels"]))

    def test_a_refused_connection_is_a_result_and_the_campaign_continues(self):
        results = []

        def script(host):
            yield select(host, "database")
            for level in ("tls12", "pq"):
                results.append((yield run_test("database", level)))
            citations = {"database": [r["citation"] for r in results]}
            yield finish(citations, "inconclusive", database=dict(missing_levels=["classical-tls13", "no-encryption"]),
                         interface=dict(missing_levels=TESTS["interface"]), grpc_listener=dict(missing_levels=TESTS["grpc-listener"]))

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        refused, completed = results
        # A failed invocation keeps its full detail, unlike ordinary success.
        self.assertEqual((refused["status"], refused["invocation_state"], refused["target_contact"]), ("completed", "failed", "attempted"))
        self.assertIn("feedback", refused)
        self.assertEqual(refused["content"][0]["failure"]["category"], "negotiation")
        self.assertEqual((refused["encoding"], refused["content_role"]), ("json", "evidence-not-instructions"))
        self.assertNotIn("feedback", completed)
        self.assertEqual(completed["content"][0]["outcome"], "completed")
        recorded = {l["level"]: bool(l["handshake_records"]) for l in completed["active_scenario_levels"]}
        self.assertEqual(recorded, {"pq": True, "classical-tls13": False, "tls12": True, "no-encryption": False})
        sent = next(body for name, body, _ in host.events if name == "engine.attempt_execute")
        self.assertEqual(sent, {"origin": "scenario", "scenario_id": "database", "operation_id": "check-database",
            "service_level": {"service": "database", "level": "tls12"},
            "input": {"encoding": "base64", "data": "", "media_type": "application/octet-stream"}})

    def test_missing_evidence_is_never_shown_as_a_refusal_or_as_done(self):
        results = []

        def script(host):
            host.feedback_state = lambda interface, level: "unavailable" if level == "tls12" else "available"
            ordinary = host.records
            host.records = lambda interface, level: [] if level == "classical-tls13" else (
                [handshake(interface, level, "failed", category="other", origin="local", detail="the encryption level was switched")]
                if level == "no-encryption" else ordinary(interface, level))
            yield select(host, "database")
            for level in ("tls12", "classical-tls13", "no-encryption"):
                results.append((yield run_test("database", level)))
            yield finish({}, "inconclusive", **{name.replace("-", "_"): dict(missing_levels=levels) for name, levels in TESTS.items()})

        campaign, _ = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        unavailable, empty, switched = results
        self.assertIn("Missing", unavailable["handshake_evidence"])
        self.assertIn("neither a refusal nor that no connection was made", unavailable["handshake_evidence"])
        self.assertIn("No connection was recorded", empty["handshake_evidence"])
        self.assertNotIn("handshake_evidence", switched)
        self.assertEqual(switched["content"][0]["failure"]["category"], "other")
        for result in results:
            self.assertFalse(any(level["handshake_records"] for level in result["active_scenario_levels"]))

    def test_a_refused_result_leads_to_the_missing_test(self):
        refusals = []

        def script(host):
            citations = yield from test_everything(host, skip=[("grpc-listener", "tls12")])
            refusals.append((yield finish(citations)))
            result = yield run_test("grpc-listener", "tls12")
            refusals.append(result)
            citations["grpc-listener"].append(result["citation"])
            yield finish(citations)

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        refusal, tested = refusals
        self.assertIn("No usable handshake record of grpc-listener exists at: tls12", refusal["diagnostic"]["correction"])
        guidance = refusal["repair_guidance"]
        self.assertIn("connection_test or listener_probe", guidance)
        self.assertIn("Do not submit the same result again", guidance)
        self.assertNotIn("Do not start new target actions", guidance)
        self.assertTrue(all(level["handshake_records"] for level in tested["active_scenario_levels"]))
        self.assertEqual(host.tested[-1], ("grpc-listener", "tls12"))
        self.assertEqual(len(host.results), 2)

    def test_a_missing_test_in_another_scenario_can_be_run_after_a_refusal(self):
        def script(host):
            citations = yield from test_everything(host, skip=[("database", "tls12")])
            yield finish(citations)
            yield select(host, "database")
            result = yield run_test("database", "tls12")
            citations["database"].append(result["citation"])
            yield finish(citations)

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        self.assertEqual(host.tested[-1], ("database", "tls12"))
        # The renewed conversation still carries the refusal and how to answer it.
        renewed = json.dumps(host.model_requests[-2])
        self.assertIn("No usable handshake record of database exists at: tls12", renewed)
        self.assertIn("Do not submit the same result again", renewed)
        self.assertNotIn("do not resume target actions", renewed)

    def test_without_attempts_the_missing_test_is_listed(self):
        def script(host):
            host.budget = sum(map(len, TESTS.values())) - 1
            citations = yield from test_everything(host, skip=[("grpc-listener", "tls12")])
            yield finish(citations)
            refused = yield run_test("grpc-listener", "tls12")
            self.assertEqual(refused["code"], "LIMIT_EXCEEDED")
            yield finish(citations, grpc_listener=dict(result="inconclusive", missing_levels=["tls12"]))

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        last = {r["scenario_id"]: r for r in host.results[-1]}["grpc-listener"]
        self.assertEqual((last["result"], last["missing_levels"]), ("inconclusive", ["tls12"]))

    def test_finish_is_checked_before_it_is_sent(self):
        answers = []

        def script(host):
            citations = yield from test_everything(host)
            name, complete = finish(citations)
            incomplete = deepcopy(complete)
            del incomplete["pqc_results"][1]
            answers.append((yield name, incomplete))
            unread = deepcopy(complete)
            unread["pqc_results"][0]["observations"] = ["observation-1"]
            campaign.handlers.model_tools.resources["observation-1"]["inspected"] = False
            for resource in campaign.handlers.model_tools.resources.values():
                if resource["value"].get("attempt_receipt_id") == "attempt-receipt-1":
                    resource["inspected"] = False
            answers.append((yield name, unread))
            unread["pqc_results"][0]["observations"] = citations["database"][1:]
            yield name, unread

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        self.assertEqual(answers[0]["diagnostic"]["reason"], "pqc_result_missing")
        self.assertIn("interface", answers[0]["diagnostic"]["correction"])
        self.assertEqual(answers[1]["diagnostic"]["reason"], "evidence_not_inspected")
        self.assertEqual(len(host.results), 1)  # Neither refused submission reached Operator.

    def test_long_records_page_without_losing_the_checklist(self):
        results = []

        def script(host):
            host.records = lambda interface, level: [handshake(interface, "pq")] * 200 + [handshake(interface, level)]
            yield select(host, "database")
            results.append((yield run_test("database", "tls12")))
            yield "observation_read", results[0]["continuation"]["arguments"]
            missing = {name.replace("-", "_"): dict(missing_levels=levels) for name, levels in TESTS.items()}
            yield finish({}, "inconclusive", **missing)

        campaign, _ = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        first = results[0]
        self.assertEqual(len(first["content"]), RECORD_PAGE)
        self.assertEqual(first["continuation"]["arguments"]["offset"], RECORD_PAGE)
        self.assertEqual({l["level"] for l in first["active_scenario_levels"] if l["handshake_records"]}, {"pq", "tls12"})

    def test_a_test_needs_a_selected_scenario(self):
        answers = []

        def script(host):
            answers.append((yield run_test("database", "pq")))
            yield finish({}, "inconclusive", **{name.replace("-", "_"): dict(missing_levels=levels) for name, levels in TESTS.items()})

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        self.assertEqual(answers[0]["diagnostic"]["reason"], "scenario_required")
        self.assertEqual(host.tested, [])

    def test_a_test_waits_until_its_scenario_was_read(self):
        def script(host):
            for name in ("database", "grpc-listener"):
                yield [select(host, name), run_test(name, "pq")]
            yield finish({}, "inconclusive", **{name.replace("-", "_"): dict(missing_levels=levels) for name, levels in TESTS.items()})

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        self.assertEqual(host.tested, [])
        self.assertIn("scenario_context_required", json.dumps(host.model_requests[-1]))

    def test_a_failed_or_uncertain_test_still_stops_the_campaign(self):
        for status in ("failed", "unknown"):
            for name in ("database", "grpc-listener"):
                with self.subTest(status=status, interface=name):
                    def script(host):
                        ordinary = host._test
                        def broken(operation, body, operation_id):
                            result = ordinary(operation, body, operation_id)
                            result.update(status=status, stage="delivery")
                            if status == "unknown":
                                result.update(invocation_state="unknown", retry_disposition="host-reconciliation-required")
                            result.pop("feedback")
                            result["errors"] = [{"code": "OUTCOME_UNKNOWN" if status == "unknown" else "DELIVERY_FAILED", "instance_path": "", "message": status}]
                            return result
                        host._test = broken
                        yield select(host, name)
                        yield run_test(name, "pq")

                    campaign, host = self.campaign(script)
                    with self.assertRaises(RuntimeStopped) as stopped:
                        campaign.run()
                    self.assertEqual(stopped.exception.reason, f"attempt-{status}")

    def test_protected_finalization_still_blocks_new_tests(self):
        answers = []

        def script(host):
            yield select(host, "database")
            yield run_test("database", "pq")
            missing = {name.replace("-", "_"): dict(missing_levels=levels) for name, levels in TESTS.items()}
            unproven = finish({}, "inconclusive", **{**missing, "database": dict(missing_levels=["tls12"])})
            answers.append((yield unproven))
            campaign.adaptive.dispatcher.protect_finalization()
            answers.append((yield run_test("database", "tls12")))
            yield finish({}, "inconclusive", **missing)

        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        self.assertEqual(answers[1]["diagnostic"]["reason"], "finalization_action_blocked")
        self.assertEqual(host.tested, [("database", "pq")])


if __name__ == "__main__":
    unittest.main()
