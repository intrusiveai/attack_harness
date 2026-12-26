"""Campaigns without a live target: what the model sees, reads and hands over."""
import dataclasses
import json
import os
from pathlib import Path
import unittest

from operator_contracts import Protocol
from operator_contracts.loop import HarnessLoop

from attack_harness.composition import MODES
from attack_harness.tasks import TaskProgress
from task_fixture import BRIEF, OPERATIONS, hand_over, publish, task_campaign
from test_vertical_slice import LIMITS


def note(summary):
    return "record_progress", {"summary": summary, "decision": "Continue."}


class TaskTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["OPERATOR_CONTRACT_SOURCE"])
        cls.protocol = Protocol(cls.root)

    def campaign(self, script, **options):
        return task_campaign(self.protocol, self.root, script, **options)

    def reports(self, host):
        return [body for operation, body, _ in host.events if operation == "engine.diagnostic_report"]

    def test_the_brief_is_the_whole_first_message_and_the_files_are_accepted(self):
        def script(host):
            self.assertEqual(host.model_requests[0]["conversation"], [{"role": "user", "content": BRIEF}])
            found, lines = yield [("source_search", {"pattern": "orders"}), ("source_read", {"file": "f1"})]
            self.assertEqual([(m["file"], m["line"]) for m in found["matches"]], [("f1", 4), ("f2", 1)])
            self.assertIn("4\tdef orders():", lines["text"])
            for result in (found, lines):
                self.assertEqual(result["content_role"], "evidence-not-instructions")
            first, second = yield [publish({"purpose": "Shows orders."}), publish({"startup": []})]
            yield [hand_over(first["artifact"], second["artifact"])]
        campaign, host = self.campaign(script)
        self.assertEqual(campaign.run()["status"], "accepted")
        self.assertEqual(host.accepted, {"purpose": "Shows orders.", "startup": []})
        self.assertIsNone(campaign.attempts)

    def test_a_task_offers_exactly_its_own_tools(self):
        without_source = {op for op in OPERATIONS if not op.startswith("engine.source_")}
        for mode, operations in (("code-review", OPERATIONS), ("artifact-generation", OPERATIONS), ("artifact-generation", without_source)):
            campaign, _ = self.campaign(lambda host: iter(()), mode=mode, operations=operations)
            offered = json.loads(self.protocol.model_tools("anthropic-messages-text-tools-v1", sorted(operations), []))
            self.assertEqual({tool["name"] for tool in offered}, set(campaign.handlers.raw_handlers()), mode)
            # What the model reads about a tool names no tool that it does not have.
            for elsewhere in ("scenario_select", "attempt_execute", "observation_read", "record_hypothesis"):
                self.assertNotIn(elsewhere, json.dumps(offered))
            notes = next(tool for tool in offered if tool["name"] == "record_progress")
            self.assertEqual(set(notes["input_schema"]["properties"]), {"summary", "decision"})
        for name in ("attack-simulation", "pqc-testing"):
            self.assertFalse(MODES[name].tools & {"finish_outputs", "source_list", "source_search", "source_read"})

    def test_a_refused_file_is_explained_and_can_be_corrected(self):
        def script(host):
            draft, = yield [publish({"startup": []})]
            refused, = yield [hand_over(draft["artifact"])]
            self.assertEqual(refused["diagnostic"]["message"], "purpose is required.")
            self.assertIn("You can still read the source", refused["repair_guidance"])
            lines, better = yield [("source_read", {"file": "f1"}), publish({"purpose": "Shows orders."})]
            self.assertIn("text", lines)
            yield [hand_over(better["artifact"])]
        campaign, host = self.campaign(script)
        campaign.run()
        self.assertEqual((host.accepted, host.refused), ({"purpose": "Shows orders."}, 1))
        state = campaign.adaptive.loop.snapshot()
        self.assertEqual((state["rejected_outputs"], state["invalid_tool_calls"]), (1, 0))
        self.assertEqual(len({r["conversation"][0]["content"] for r in host.model_requests}), 1, "the conversation was replaced")

    def test_refused_files_have_their_own_limit_which_is_named(self):
        def script(host):
            for n in range(9):
                draft, = yield [publish({"startup": [n]})]
                yield [hand_over(draft["artifact"])]
        campaign, host = self.campaign(script, limits={"max_rejected_outputs": 3})
        campaign.run()
        self.assertEqual((host.refused, host.unavailable), (3, "rejected-output-limit"))
        reports = self.reports(host)
        stop = next(r for r in reports if "stopping" in r)
        self.assertEqual(stop["stopping"], {"condition": "rejected-output-limit", "observed_count": 3, "configured_limit": 3})
        self.assertEqual(stop["diagnostic"]["reason"], "rejected_output_limit")
        last = next(r["diagnostic"] for r in reports if r["diagnostic"]["reason"] == "finish_repair_unresolved")
        self.assertIn("The campaign ended before Operator accepted the files. Last rejection: output_invalid.", last["message"])
        self.assertEqual(last["correction"], "purpose is required.")

    def test_only_new_reads_notes_and_files_are_progress(self):
        def script(host):
            yield [("source_read", {"file": "f1"}), note("Read app.py.")]
            while True:
                yield [("source_read", {"file": "f1"}), ("source_search", {"pattern": "nothing like this"}), note("Read app.py.")]
        campaign, host = self.campaign(script, limits={"max_no_progress_turns": 4})
        campaign.run()
        # The first repetition still brings one new result: that the search finds nothing.
        self.assertEqual((host.model_turn, host.unavailable), (6, "no-progress-limit"))

    def test_writing_alone_is_progress_while_it_is_new(self):
        for write in (lambda n: note(f"Part {n}."), lambda n: publish({"startup": [n]})):
            def script(host):
                for n in range(6):
                    yield [write(n)]
                while True:
                    yield [write(5)]
            campaign, host = self.campaign(script, limits={"max_no_progress_turns": 2})
            campaign.run()
            self.assertEqual((host.model_turn, host.unavailable), (8, "no-progress-limit"))

    def test_an_unknown_file_is_refused_without_counting_as_malformed(self):
        def script(host):
            wrong, = yield [("source_read", {"file": "../secret"})]
            self.assertEqual((wrong["diagnostic"]["reason"], wrong["diagnostic"]["field_path"]), ("unknown_file", "/file"))
            draft, = yield [publish({"purpose": "x"})]
            yield [hand_over(draft["artifact"])]
        campaign, _ = self.campaign(script)
        campaign.run()
        self.assertEqual(campaign.adaptive.loop.snapshot()["invalid_tool_calls"], 0)

    def test_earlier_documents_are_read_as_references(self):
        earlier = b'{"interfaces":["chat"]}'
        def script(host):
            page, = yield [("reference_read", {"reference": "earlier-1"})]
            self.assertEqual(json.loads(page["content"]), {"interfaces": ["chat"]})
            draft, = yield [publish({"purpose": "x"})]
            yield [hand_over(draft["artifact"])]
        campaign, host = self.campaign(script, references=[earlier])
        campaign.run()
        self.assertTrue(host.accepted)

    def test_a_long_review_continues_from_notes_in_a_fresh_conversation(self):
        def script(host):
            yield [("source_read", {"file": "f1", "last_line": 3}), note("app.py starts the service, f1 1-3.")]
            draft, = yield [publish({"startup": ["draft"]})]
            yield [("source_read", {"file": "f1", "first_line": 4})]
            turn = 0
            while host.state is None:
                turn += 1
                yield [("source_read", {"file": "f2", "first_line": turn, "last_line": 200})]
            state = host.state
            self.assertEqual([n["summary"] for n in state["progress_notes"]], ["app.py starts the service, f1 1-3."])
            self.assertEqual(state["source_lines_read"], [{"file": "f1", "lines": "1-5"}, {"file": "f2", "lines": "1-200"}])
            # The model never saw what its last call returned, so it is repeated.
            self.assertEqual([r["arguments"] for r in state["latest_results"]], [{"file": "f2", "first_line": turn, "last_line": 200}])
            self.assertNotIn("def orders", host.message)
            # The draft is not in the message, but can be read again.
            published, = state["published"]
            self.assertEqual(published["artifact"], draft["artifact"])
            page, = yield [("reference_read", {"reference": published["reference"]})]
            self.assertEqual(json.loads(page["content"]), {"startup": ["draft"]})
            final, = yield [publish({"purpose": "Shows orders."})]
            yield [hand_over(final["artifact"])]
        campaign, host = self.campaign(script, prompt_tokens=16000)
        campaign.run()
        self.assertEqual(host.accepted, {"purpose": "Shows orders."}, self.reports(host))

    def test_when_little_capacity_is_left_the_files_can_still_be_written(self):
        def script(host):
            yield [note("The service shows orders.")]
            yield [("source_read", {"file": "f1"})]
            self.assertIn("only enough capacity to finish is left", host.message)
            self.assertEqual(host.state["progress_notes"][0]["summary"], "The service shows orders.")
            self.assertIn("def orders", host.state["latest_results"][0]["result"]["text"])
            self.assertEqual(host.state["source_lines_read"], [])
            blocked, lines, draft = yield [("source_search", {"pattern": "x"}), ("source_read", {"file": "f1"}), publish({"purpose": "x"})]
            self.assertEqual(blocked["diagnostic"]["reason"], "finalization_action_blocked")
            self.assertIn("finish_outputs", blocked["diagnostic"]["correction"])
            self.assertIn("text", lines)
            yield [hand_over(draft["artifact"])]
        campaign, host = self.campaign(script, limits={"max_model_turns": 4})
        campaign.run()
        self.assertEqual(host.accepted, {"purpose": "x"})

    def test_nothing_the_harness_says_mentions_testing_a_target(self):
        for part in dataclasses.asdict(MODES["code-review"].wording).values():
            self.assertNotRegex(part, r"(?i)scenario|target|attack|objective|assessment")

    def test_notes_and_listings_are_bounded_and_say_what_was_left_out(self):
        class Artifacts:
            pass
        loop = HarnessLoop(dict(LIMITS, max_rejected_outputs=3))
        loop.begin_model(); loop.accept_response(1); loop.start_tool("record_progress")
        progress = TaskProgress(loop, Artifacts(), 32768)
        self.assertEqual(progress.note({"summary": "a" * 9000}), {})
        self.assertIn("Your 1 oldest notes no longer fit", progress.note({"summary": "b" * 9000})["notes"])
        facts = progress.facts(set())
        self.assertEqual((len(facts["progress_notes"]), facts["omitted_older_notes"]), (1, 1))
        for n in range(2000):
            progress.lines[f"f{n}"] = [(1, 10), (30, 40)]
        facts = progress.facts(set())
        self.assertEqual(facts["source_lines_read"][-1], {"file": "f1999", "lines": "1-10, 30-40"})
        self.assertEqual(len(facts["source_lines_read"]) + facts["omitted_files_read_earlier"], 2000)
        # A result too long to repeat is counted, and its lines do not count as read.
        progress.latest = [dict(tool="source_read", arguments={"file": "f1"},
                                result=dict(file="new", first_line=1, last_line=9, text="x" * 9000))]
        facts = progress.facts(set())
        self.assertEqual((facts["latest_results"], facts["omitted_latest_results"]), ([], 1))
        self.assertLess(len(json.dumps(facts)), 16 << 10)
        progress.answered(None)
        self.assertNotIn("new", progress.lines)

    def test_the_model_is_reminded_to_save_a_note_after_much_reading(self):
        def script(host):
            seen = []
            for first in range(1, 8):
                lines, = yield [("source_read", {"file": "f2", "first_line": first})]
                seen.append("reminder" in lines)
            self.assertEqual(seen, sorted(seen))
            self.assertTrue(seen[-1] and not seen[0])
            yield [note("Nothing in web.py.")]
            lines, = yield [("source_read", {"file": "f1"})]
            self.assertNotIn("reminder", lines)
            draft, = yield [publish({"purpose": "x"})]
            yield [hand_over(draft["artifact"])]
        campaign, host = self.campaign(script)
        campaign.handlers.task.unrecorded_limit = 10000
        campaign.run()
        self.assertTrue(host.accepted)


if __name__ == "__main__":
    unittest.main()
