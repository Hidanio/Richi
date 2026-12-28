"""A current decision can be read and revised without inferring approval from prose."""
import copy
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from richi import compact, graph, measurements, memory, recall, scenario_compose, scenario_findings, scenario_steps, search_index, task_brief


class DecisionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.outcome = dict(status="accepted", text="Keep cache off.", by="owner", reference="review#9")
        self.decision = dict(question="Use cache?", decision=self.outcome, reconsider_when="Above 100 RPS")
        self.card = dict(ref="entry:task:cache", summary_excerpt="Enable cache.", is_excerpt=False,
                         decision_card=self.decision)

    def summary(self):
        return scenario_findings.brief_summary([self.card], [], [])

    def test_unverified_prose_cannot_override_the_outcome_even_without_a_proposal(self):
        summary = self.summary()
        self.assertIn("Keep cache off.", summary)
        self.assertNotIn("Enable cache.", summary)

    def test_rejection_attributes_the_outcome_before_showing_the_proposal(self):
        self.outcome["status"] = "rejected"
        self.decision["recommendation"] = dict(text="Enable cache.", by="agent", reference="trial#1")
        summary = self.summary()
        self.assertIn("Keep cache off. | by owner | source review#9", summary)
        self.assertIn("Recorded recommendation: Enable cache. | by agent | source trial#1", summary)

    def test_rejecting_the_action_can_agree_with_the_recommendation(self):
        self.outcome["status"] = "rejected"
        self.decision["recommendation"] = dict(text="Keep cache off.", by="SRE", reference="trial#2")
        text = self.summary()
        self.assertIn("Decision (rejected): Keep cache off. | by owner", text)
        self.assertIn("Recorded recommendation: Keep cache off. | by SRE", text)
        self.assertNotIn("Rejected proposal", text)

    def test_nested_memory_keeps_the_child_skip_and_other_conclusions(self):
        brief = scenario_findings.brief_summary([self.card], [], [], planning_leads=[{"ref": "entry:trial"}])
        child = scenario_compose.aggregate_block_result(
            {"id": "group", "needs": ["source", "audit"]},
            {"source": dict(status="done", summary=brief, data={"cards": [self.card]}),
             "audit": dict(status="skipped", summary="operator skipped audit")}, {})
        self.assertIn("operator skipped audit", child["summary"])
        for other in (dict(status="done", summary="Blocked. " + "x" * 320),
                      dict(status="done", summary="Blocked.", data={"cards": []})):
            block = scenario_compose.aggregate_block_result(
                {"id": "outer", "needs": ["group", "check"]}, {"group": child, "check": other}, {})
            text = block["summary"]
            self.assertIn("operator skipped audit", text)
            self.assertIn("Blocked.", text)
            self.assertNotIn("entry:trial", text)
            self.assertNotIn("Keep cache off.", text)
            self.assertIn("memory", text)
            self.assertLessEqual(len(text), 500)

    def test_hide_a_partial_conclusion_but_preserve_independent_steps(self):
        for verdict in ("Release gate: BLOCKED.", "Release approved."):
            for split in (" ", "\n"):
                text = verdict + split + self.summary() + split + "Only in staging. Production blocked. " + "More details. " * 36
                for limit in (120, 240, 300, 500):
                    preview = scenario_compose.summary_preview(text, limit)
                    self.assertEqual(preview, "[See full step report.]")
                ctx = {"check": dict(status="done", summary=text),
                       "gate": dict(status="done", summary="Independent gate: BLOCKED.")}
                for order in (list(ctx), list(reversed(ctx))):
                    block = scenario_compose.aggregate_block_result({"id": "outer", "needs": order}, ctx, {})
                    self.assertIn("Independent gate: BLOCKED.", block["summary"])
                    self.assertIn("[See full step report.]", block["summary"])
                    self.assertNotIn(verdict, block["summary"])
                    self.assertNotIn("Keep cache off.", block["summary"])
                    self.assertLessEqual(len(block["summary"]), 500)

    def test_exact_budget_must_count_the_entire_tail(self):
        q = scenario_findings.brief_summary([dict(ref="entry:x", summary_excerpt="A short finding.")], [], [])
        for limit in (120, 240, 300, 500):
            for delta in range(-14, 2):
                lead = "Release approved ".rjust(limit + delta, "x")
                for prefix in ("", "Review: " + q + "\n"):
                    text = prefix + lead + q + "only if migration succeeds."
                    preview = scenario_compose.summary_preview(text, limit)
                    self.assertNotIn("Release approved", preview)
                    self.assertIn("full step report", preview)

    def test_nested_marker_survives_a_newline_without_hiding_ordinary_ellipsis(self):
        ordinary = "hold: " + "Canary is not yet healthy. " * 5 + "…"
        self.assertEqual(scenario_compose.history_preview(ordinary), ordinary[:120])
        for join in ("", "\n", "; ", " "):
            text = self.summary() + join + "Release approved".rjust(298, "x") + " only if migration succeeds. " + "details. " * 18
            ctx = dict(report=dict(status="done", summary=text))
            child = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
            self.assertIn("only if migration succeeds.", child["summary"])
            self.assertNotIn("Release approved", scenario_compose.summary_preview(child["summary"], 300))

    def test_interval_end_before_a_verdict_is_not_a_quote_boundary(self):
        for suffix in (" [APPROVED]", "; APPROVED", " APPROVED"):
            text = self.summary()[:160] + " Only if p95 in (0, 20]" + suffix
            self.assertNotIn("APPROVED", scenario_compose.history_preview(text))
            for limit in (120, 240, 300, 500):
                preview = scenario_compose.summary_preview(text, limit)
                self.assertTrue("APPROVED" not in preview or "Only if" in preview)

    def test_code_search_pattern_in_a_full_quote_is_not_an_open_interval(self):
        gate = "Production BLOCKED."
        for pattern in ("LegacyCache.get(", "LegacyCache.get(key, ", 'call("x", ', ")(x"):
            self.assertEqual(json.loads(scenario_findings._memory_text(pattern)), pattern)
            self.decision["reconsider_when"] = pattern
            for text in (self.summary(),
                         scenario_findings.brief_summary([dict(ref="entry:x", summary_excerpt=pattern)], [], []),
                         scenario_findings.brief_summary([], [], ["Check " + pattern]),
                         scenario_findings.brief_summary([], [], [], planning_leads=[dict(ref="entry:task:call(")])):
                ctx = dict(lookup=dict(status="done", summary=text,
                                      data=dict(untrusted_memory=True, cards=[self.card], planning_leads=[])),
                           verify=dict(status="done", summary=gate))
                child = scenario_compose.aggregate_block_result({"id": "child", "needs": list(ctx)}, ctx, {})
                self.assertIn(gate, child["summary"])
                self.assertIn(gate, scenario_compose.summary_preview(child["summary"], 120))
                parent = dict(child=child, audit=dict(status="done", summary="x" * 420))
                merged = scenario_compose.aggregate_block_result({"id": "outer", "needs": list(parent)}, parent, {})
                self.assertIn(gate, merged["summary"])

    def test_planning_notice_cannot_cost_an_independent_report(self):
        gate = "Production BLOCKED. " + "Not enough evidence. " * 11 + "Run required."
        detail = "Validated in staging. " * 10
        for opts in (dict(planning_omitted=1), dict(planning_leads=[dict(ref="entry:x")])):
            brief = scenario_findings.brief_summary([dict(ref="entry:x", summary_excerpt="Prior result.")], [], [], **opts)
            ctx = {str(i): dict(status="done", summary=s) for i, s in enumerate([brief, gate, detail])}
            for order in (["0", "1", "2"], ["1", "0", "2"], ["1", "2", "0"]):
                text = scenario_compose.aggregate_block_result({"id": "b", "needs": order}, ctx, {})["summary"]
                self.assertIn(gate, text)
                self.assertIn(detail.strip(), text)
                self.assertLessEqual(len(text), 500)

    def test_independent_reports_win_even_when_memory_is_first_or_in_the_middle(self):
        for kwargs in ({}, dict(planning_leads=[dict(ref="entry:x")]), dict(planning_omitted=1)):
            prior = scenario_findings.brief_summary([dict(ref="entry:x", summary_excerpt="Ship.")], [], [], **kwargs)
            for width in range(480, 501):
                gate = "Production BLOCKED.".ljust(301, "x")
                checks = "Staging only.".ljust(width - len(gate) - 2, "x")
                for position in (0, 1, 2):
                    messages = [gate, checks]
                    messages.insert(position, prior)
                    ctx = {str(i): dict(status="done", summary=s) for i, s in enumerate(messages)}
                    result = scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})
                    text = result["summary"]
                    self.assertIn(gate, text)
                    self.assertIn(checks, text)
                    self.assertLessEqual(len(text), 500)
                    self.assertFalse(text.startswith("; "))
                    self.assertFalse(text.endswith("; "))
                    if width > 495:
                        self.assertEqual(text, gate + "; " + checks)

    def test_nonbreaking_space_in_a_condition_cannot_split_off_the_approval(self):
        for gap in (" ", "\u00a0", "\u202f", "\u2009", "\t"):
            report = self.summary()[:140] + " Только при p95 в (0, 20]" + gap + "релиз одобрен."
            self.assertNotIn("релиз одобрен.", scenario_compose.history_preview(report))
            shown = scenario_compose.summary_preview(report, 300)
            self.assertIn("Только при", shown)
            self.assertIn("релиз одобрен.", shown)

    def test_nested_memory_keeps_the_report_boundary_after_the_last_marker_is_removed(self):
        for size in range(495, 501):
            report = ("Release approved".rjust(300, "x") + " only after migration.").ljust(size, ".")
            lookup = dict(status="done", summary=self.summary(),
                          data=dict(cards=[self.card], untrusted_memory=True))
            ctx = dict(lookup=lookup, gate=dict(status="done", summary=report))
            child = scenario_compose.aggregate_block_result({"id": "child", "needs": list(ctx)}, ctx, {})
            self.assertIn(report, child["summary"])
            event = scenario_compose.summary_preview(child["summary"], 300, protect=True)
            self.assertNotIn("Release approved", event)
            parent = dict(check=dict(status="done", summary="x" * 198), child=child)
            outer = scenario_compose.aggregate_block_result({"id": "outer", "needs": list(parent)}, parent, {})
            self.assertNotIn("Release approved", outer["summary"])
            self.assertIn("full step report", outer["summary"])

    def test_long_manual_skip_points_to_the_reason_in_run_status(self):
        ctx = dict(done=dict(status="done", summary="Triage: no findings."),
                   audit=dict(status="skipped", summary="skipped: " + "long reason " * 24))
        result = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertIn("audit (skipped: [See run status.])", result["summary"])
        self.assertIn("Triage: no findings.", result["summary"])
        self.assertNotIn("step report", result["summary"])
        ctx["audit"]["summary"] = "skipped: " + self.summary()
        result = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertIn("audit (skipped: [See run status.])", result["summary"])

    def test_restore_whole_memory_after_reserving_space_for_oversized_reports(self):
        ctx = dict(record=dict(status="done", summary=self.summary(),
                               data=dict(cards=[self.card], untrusted_memory=True)),
                   build=dict(status="done", summary="Build passed."),
                   log=dict(status="done", summary="Details. " * 80))
        for order in (list(ctx), list(reversed(ctx))):
            text = scenario_compose.aggregate_block_result({"id": "b", "needs": order}, ctx, {})["summary"]
            self.assertIn("Build passed.", text)
            self.assertIn("Keep cache off.", text)
            self.assertIn("Above 100 RPS", text)
            self.assertIn("full step report", text)

    def test_shorter_skip_note_does_not_turn_a_long_condition_into_approval(self):
        for length in (450, 477, 478, 479, 495):
            text = "Release approved".rjust(length, "x") + " for staging only. Production blocked."
            ctx = dict(review=dict(status="done", summary=text),
                       audit=dict(status="skipped", summary="skipped: " + "The staging cluster has failed. " * 9))
            shown = scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})["summary"]
            self.assertTrue("Release approved" not in shown or "Production blocked." in shown)
            self.assertIn("audit (skipped:", shown)

    def test_search_without_results_cannot_displace_a_live_verdict(self):
        gate = "Release is BLOCKED until migration.".rjust(480, "x")
        for summary in ("No prior records found for this context.", "No matching records found."):
            ctx = dict(review=dict(status="done", summary=gate),
                       lookup=dict(status="done", summary=summary, data=dict(untrusted_memory=True, count=0, refs=[])))
            for order in (list(ctx), list(reversed(ctx))):
                result = scenario_compose.aggregate_block_result({"id": "b", "needs": order}, ctx, {})
                self.assertIn(gate, result["summary"])
                self.assertLessEqual(len(result["summary"]), 500)

    def test_a_prior_interval_is_not_a_wrapper_for_the_following_quoted_step(self):
        ids = ["entry:task:cache[eu]"]
        quote = "[untrusted memory evidence: item 1 in data.refs: Rollout failed.]"
        for observed in ("[0, 100)", "[p05(test), 100)", "[0, 100]"):
            ctx = dict(log=dict(status="done", summary="Observed latency in " + observed + "."),
                       memory=dict(status="done", summary=quote, data=dict(refs=ids, untrusted_memory=True)))
            child = scenario_compose.aggregate_block_result({"id": "child", "needs": list(ctx)}, ctx, {})
            parent = scenario_compose.aggregate_block_result({"id": "outer", "needs": ["child"]}, dict(child=child), {})
            self.assertEqual(child["summary"], parent["summary"])
            self.assertIn(quote, parent["summary"])

    def test_empty_lookup_remains_optional_in_nested_blocks_and_events(self):
        def block(**ctx):
            return scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})

        def empty(text):
            return dict(status="done", summary=text, data=dict(untrusted_memory=True, count=0, refs=[]))

        prior = block(brief=empty("No prior records found for this context."), recall=empty("No matching records found."))
        self.assertIn("No ", prior["summary"])
        for lookup in (prior, empty("Eval memory_mode=clean: recall omitted."),
                       empty("Eval memory_mode=with_fp_only: recall omitted."),
                       empty("Eval memory_mode=clean: prior memory, past runs and FP learnings omitted.")):
            for width in (270, 296, 420, 470):
                verdict = "Production blocked until QA signs off.".rjust(width, "x")
                gate = dict(status="done", summary=verdict)
                for child in (block(lookup=lookup, gate=gate), block(gate=gate, lookup=lookup)):
                    self.assertIn(verdict, child["summary"])
                    if width <= 300:
                        self.assertIn(verdict, scenario_compose.summary_preview(child["summary"], 300, protect=True))
                    checks = "Passed.".ljust(492 - width, "x")
                    parent = block(child=child, checks=dict(status="done", summary=checks))
                    self.assertIn(verdict, parent["summary"])
                    self.assertIn(checks, parent["summary"])

    def test_skip_reasons_share_the_remaining_budget(self):
        for width in (296, 320, 410):
            gate = "Production blocked.".ljust(width, "x")
            ctx = dict(done=dict(status="done", summary=gate),
                       audit=dict(status="skipped", summary="skipped: " + "x" * 186))
            text = scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})["summary"]
            self.assertIn(gate, text)
            self.assertIn("audit (skipped: [See run status.])", text)
            self.assertLessEqual(len(text), 500)

    def test_empty_or_omitted_memory_protects_overflowing_parallel_reports(self):
        for notice in ("No prior records found for this context.", "No matching records found.",
                       "Eval memory_mode=clean: prior memory, past runs and FP learnings omitted.",
                       "Eval memory_mode=with_fp_only: recall omitted."):
            empty = dict(status="done", summary=notice, data=dict(untrusted_memory=True, count=0, refs=[]))
            gate = "Release approved only for staging. Production blocked."
            for pieces in (["x" * 482, gate], ["x" * 484 + gate]):
                ctx = {str(i): dict(status="done", summary=s) for i, s in enumerate(pieces)}
                for first in (False, True):
                    order = (["lookup"] + list(ctx)) if first else (list(ctx) + ["lookup"])
                    result = scenario_compose.aggregate_block_result(
                        {"id": "b", "needs": order}, dict(ctx, lookup=empty), {})
                    self.assertIn("full step report", result["summary"])
                    if len(pieces) == 1:
                        self.assertNotIn("Release approved", result["summary"])
                    else:
                        self.assertIn(gate, result["summary"])
                    self.assertLessEqual(len(result["summary"]), 500)

    def test_shortening_memory_never_displaces_an_earlier_verdict(self):
        for kwargs in ({}, dict(planning_omitted=1), dict(planning_leads=[dict(ref="entry:x")])):
            brief = scenario_findings.brief_summary([self.card], [], [], **kwargs)
            for end in range(380, 501):
                review = "Deployment is approved only after migration.".rjust(end, "x")
                block = scenario_compose.aggregate_block_result(
                    {"id": "outer", "needs": ["gate", "brief"]},
                    {"gate": dict(status="done", summary=review),
                     "brief": dict(status="done", summary=brief, data={"cards": [self.card]})}, {})
                text = block["summary"]
                self.assertTrue(text.startswith(review), end)
                self.assertEqual(text.count("["), text.count("]"), end)
                self.assertLessEqual(len(text), 500)

    def test_unfinished_interval_can_contain_nested_expressions(self):
        for interval in ("(p50(yesterday), 20]", "(0, p95(prod)]", "(low(x), hi(max(y,z))]"):
            text = self.summary()[:160] + " Only if within " + interval + " approve rollout."
            self.assertNotIn("approve rollout.", scenario_compose.history_preview(text))
            for limit in (120, 300, 500):
                preview = scenario_compose.summary_preview(text, limit)
                self.assertTrue("approve rollout." not in preview or "Only if" in preview)

    def test_escaped_interval_in_a_full_quote_cannot_absorb_the_next_step(self):
        def combine(*items):
            ctx = {str(i): dict(status="done", summary=s) for i, s in enumerate(items)}
            if len(items) == 3:
                ctx["1"]["data"] = dict(cards=[self.card], untrusted_memory=True)
            return scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})["summary"]

        gate = "Production BLOCKED."
        for interval in ("(100, 200]", '(p95("api"), 200]', r"(100, 200] or literal \u005d"):
            self.decision["reconsider_when"] = "Traffic in " + interval + " RPS."
            child = combine("Propose rollout.", self.summary(), gate)
            self.assertIn("Traffic in", child)
            self.assertIn(gate, child)
            self.assertIn(gate, combine(child, "x" * 315))
            self.assertIn(gate, scenario_compose.summary_preview(child, 120))

    def test_unclosed_quote_does_not_consume_the_next_step(self):
        partial = self.summary()[:160]
        self.assertNotIn("]", partial)
        review = "Release: BLOCKED. " + "rollout errors. " * 28
        block = scenario_compose.aggregate_block_result(
            {"id": "outer", "needs": ["record", "gate"]},
            {"record": dict(status="done", summary=partial),
             "gate": dict(status="done", summary=review)}, {})
        self.assertIn("Release: BLOCKED.", block["summary"])
        self.assertIn("memory", block["summary"])
        self.assertNotIn("Keep cache off.", block["summary"])

    def test_copying_a_preview_keeps_the_next_line_and_drops_foreign_pointers(self):
        self.card.update(decision_as_of=True, decision_card_omitted=True)
        brief = self.summary()
        self.assertIn("item 1 in data.cards", brief)
        for quote in (brief, brief[:-4]):
            review = "Journal: " + quote + "\nRelease: BLOCKED."
            result = scenario_compose.aggregate_block_result(
                {"id": "outer", "needs": ["review", "other"]},
                {"review": dict(status="done", summary=review),
                 "other": dict(status="done", summary="Network.", data={"cards": [{"ref": "entry:other"}]})}, {})
            self.assertIn("Release: BLOCKED.", result["summary"])
            self.assertNotIn("item 1 in data.cards", result["summary"])

    def test_journal_preview_never_turns_a_qualified_answer_into_approval(self):
        self.outcome["text"] = "Enable cache only after the trial. " + "x" * 320
        full = self.summary()
        self.assertIn("Enable cache only after the trial.", full)
        preview = scenario_compose.summary_preview(full, 300)
        self.assertIn("memory", preview)
        self.assertNotIn("Enable cache", preview)
        self.assertEqual(scenario_compose.summary_preview("plain" * 100, 300), "plain" * 60)

    def test_project_and_id_have_distinct_field_boundaries(self):
        self.card.update(ref="entry:task:a — Projects: alpha", project_ids=["beta"])
        before = self.summary()
        self.card.update(ref="entry:task:a", project_ids=["alpha — Projects: beta"])
        self.assertNotEqual(before, self.summary())

    def test_parallel_brief_keeps_a_later_release_condition(self):
        self.decision["reconsider_when"] = "x" * (480 - len(self.summary()) + len("Above 100 RPS"))
        brief = dict(status="done", summary=self.summary(), data={"untrusted_memory": True, "cards": [self.card]})
        self.assertEqual(len(brief["summary"]), 480)
        gate = "Release approved only after the database migration."
        ctx = {"brief": brief, "gate": dict(status="done", summary=gate)}
        for steps in (["brief", "gate"], ["gate", "brief"]):
            block = scenario_compose.aggregate_block_result({"id": "block", "needs": steps}, ctx, {})
            self.assertIn(gate, block["summary"])
            self.assertIn("memory", block["summary"])
            self.assertNotIn("Decision (accepted)", block["summary"])
        solo = scenario_compose.aggregate_block_result({"id": "block", "needs": ["brief"]}, ctx, {})
        self.assertEqual(solo["summary"], brief["summary"])

    def test_terminal_summaries_reserve_space_for_all_plain_text(self):
        gate = "Release approved only after the database migration."
        for length in range(170, 280):
            self.decision["reconsider_when"] = "x" * length
            ctx = {"review": dict(status="done", summary="Review: " + self.summary()),
                   "gate": dict(status="done", summary=gate)}
            for order in (list(ctx), list(reversed(ctx))):
                block = scenario_compose.aggregate_block_result({"id": "block", "needs": order}, ctx, {})
                self.assertIn(gate, block["summary"])
                self.assertLessEqual(len(block["summary"]), 500)

    def test_a_second_quote_cannot_hide_the_text_after_it(self):
        gate = " Release approved only after the database migration."
        for limit in (120, 300, 500):
            first = scenario_findings.brief_summary([
                dict(ref="entry:task:test", summary_excerpt="x" * (limit - 88))], [], [])
            for other in (self.summary(), "[untrusted planning leads for verification only · entry:trial]"):
                text = first + " " + other + gate
                preview = scenario_compose.summary_preview(text, limit)
                self.assertTrue(preview.endswith(gate))
                self.assertLessEqual(len(preview), limit)

    def test_reserve_both_skip_reasons(self):
        gate = "Release approved only after migration."
        ctx = {"work": dict(status="done", summary="Reviewed."),
               "audit": dict(status="skipped", summary="skipped: " + self.summary()[:199]),
               "deploy": dict(status="skipped", summary="skipped: " + gate)}
        block = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertTrue(block["summary"].endswith("deploy (skipped: " + gate + ")"))

    def test_recall_owns_refs_only_while_it_is_the_sole_terminal(self):
        refs = ["entry:task:cache[eu]"]
        summary = "[untrusted memory evidence: item 1 in data.refs — Checkpoint p1 (rejected) in svc.]"
        recall = dict(status="done", summary=summary, data=dict(refs=refs, untrusted_memory=True))
        ctx = {"lookup": recall}
        block = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertEqual(block["summary"], summary)
        ctx["another"] = dict(recall, data=dict(refs=["entry:B"], untrusted_memory=True))
        merged = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertNotIn("item 1 in data.refs", merged["summary"])
        wrapped = scenario_compose.aggregate_block_result({"id": "outer", "needs": ["b"]}, {"b": merged}, {})
        self.assertNotIn("item 1 in data.refs", wrapped["summary"])

    def test_each_terminal_owns_its_unshared_collections(self):
        self.outcome["status"] = "rejected"
        lookup = dict(status="done", summary=self.summary(),
                      data=dict(untrusted_memory=True, cards=[self.card], refs=[self.card["ref"]]))
        other = dict(status="done", summary="Build passed.", data=dict(refs=["entry:other"]))
        for steps in (["brief", "other"], ["other", "brief"]):
            for data in (other["data"], {"ok": True}, None):
                ctx = {"brief": lookup, "other": dict(other, data=data)}
                block = scenario_compose.aggregate_block_result({"id": "block", "needs": steps}, ctx, {})
                self.assertIn("Decision (rejected): Keep cache off.", block["summary"])
                self.assertIn("Above 100 RPS", block["summary"])
                self.assertIn("Build passed.", block["summary"])
                self.assertEqual(block["data"]["cards"], [self.card])
            ctx = {"brief": lookup, "other": dict(other, data={"cards": ["different"]})}
            block = scenario_compose.aggregate_block_result({"id": "block", "needs": steps}, ctx, {})
            self.assertNotIn("item 1 in data.cards", block["summary"])

    def test_displaced_links_do_not_hide_parallel_decisions(self):
        ctx = {}
        for name, outcome in (("db", "Pause."), ("api", "Stop.")):
            card = dict(ref="entry:task:" + name, decision_card=dict(
                question="Go?", decision=dict(status="accepted", text=outcome, by="ops", reference="r1"),
                reconsider_when="GA"))
            ctx[name] = dict(status="done", summary=scenario_findings.brief_summary([card], [], []),
                             data=dict(untrusted_memory=True, cards=[card]))
        for steps in (list(ctx), list(reversed(ctx))):
            block = scenario_compose.aggregate_block_result({"id": "block", "needs": steps}, ctx, {})
            text = block["summary"]
            self.assertIn("Pause. | by ops | source r1", text)
            self.assertIn("Stop. | by ops | source r1", text)
            self.assertEqual(text.count("Reconsider when: GA"), 2)
            self.assertNotIn("in data.cards", text)
            self.assertLessEqual(len(text), 500)

    def test_prefix_before_quote_cannot_expose_part_of_a_verdict(self):
        text = "Review: " + self.summary() + "\n" + "Release approved".rjust(110, "x") + " only after migration."
        preview = scenario_compose.history_preview(text)
        self.assertIn("full step report", preview)
        self.assertNotIn("Release approved", preview)
        self.assertLessEqual(len(preview), 120)

    def test_past_report_intervals_remain_distinct_in_the_memory_step(self):
        run = dict(id="now", run_kind="prod", scenario_id="check", project_id=None, meta_json="{}", inputs_json="{}")
        step = dict(type="memory.brief", params={"question": "cache"})
        history = [dict(run_id="previous", status="done", created_at="2026-01-01",
                        highlights=["a=RPS in [100, 150].", "b=RPS in (100, 150)."])]
        with mock.patch.object(memory, "brief_cards", return_value={"results": []}), \
                mock.patch.object(scenario_steps, "_past_runs_summary", return_value=history):
            result = scenario_steps._run_richi_step(None, memory, None, run, step, {}, simulate_only=True)
        for text in (result["summary"], " ".join(result["data"]["past_runs"][0]["highlights"])):
            self.assertIn(r"a=RPS in \u005b100, 150\u005d.", text)
            self.assertIn("b=RPS in (100, 150).", text)

    def test_history_omits_chained_briefs_and_whole_planning_notices(self):
        left = scenario_findings.brief_summary([self.card], [], [], planning_omitted=1)
        right = scenario_findings.brief_summary([self.card], [], [], planning_leads=[dict(ref="entry:trial")])
        for prefix in (left, left + " " + right, right + " " + left, "[Planning leads omitted for budget.]"):
            self.assertEqual(scenario_compose.history_preview(prefix), "")
            self.assertEqual(scenario_compose.history_preview(prefix + "\nRelease: BLOCKED."), "Release: BLOCKED.")
            gate = "Release approved".rjust(120, "x")
            self.assertEqual(scenario_compose.history_preview(prefix + "\n" + gate), gate)
            for suffix in ("!", " only after migration."):
                text = scenario_compose.history_preview(prefix + "\n" + gate + suffix)
                self.assertIn("full", text)
                self.assertNotIn("Release approved", text)

    def test_brackets_in_an_unfinished_line_cannot_reverse_a_verdict(self):
        self.decision["reconsider_when"] = "x" * 500
        for limit in (120, 300, 500):
            report = "Review: " + self.summary()[:limit - 4] + " Release: NOT [APPROVED]"
            preview = scenario_compose.summary_preview(report, limit)
            self.assertIn("full memory report", preview)
            self.assertNotIn("APPROVED", preview)
            short = "Review: " + self.summary()[:55] + " Release: NOT [APPROVED]"
            shown = scenario_compose.summary_preview(short, limit)
            self.assertIn("NOT", shown)
            self.assertIn("APPROVED", shown)
            self.assertEqual(shown, scenario_compose.summary_preview(shown, limit))

    def test_repeated_shortening_never_exposes_a_partial_authorization(self):
        gate = "Release approved".rjust(275, "X") + " only after migration."
        for marker in ("[See memory step data.]", "[See full memory report.]", "[See full step report.]", "…"):
            child = marker + "; " + gate
            for limit in (300, 120):
                preview = scenario_compose.summary_preview(child, limit)
                self.assertTrue("Release approved" not in preview or "only after migration." in preview)
            ctx = dict(earlier=dict(status="done", summary="x" * 198), later=dict(status="done", summary=child))
            block = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
            self.assertTrue("Release approved" not in block["summary"] or "only after migration." in block["summary"])

    def test_punctuation_after_a_copy_does_not_evict_a_real_highlight(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE scenario_runs(id, status, created_at, updated_at, scenario_id, project_id, run_kind);
            CREATE TABLE scenario_steps(run_id, step_key, status, type, position, matrix_index, result_json, reason);
            INSERT INTO scenario_runs VALUES('previous', 'done', 1, 2, 'release', 'app', 'prod');
        """)
        for i, (key, summary) in enumerate([("owner", "Blocked pending migration."), ("checks", "Passed."),
                                            ("notes", "")]):
            db.execute("INSERT INTO scenario_steps VALUES('previous', ?, 'done', 'instruction', ?, NULL, ?, NULL)",
                       (key, i, json.dumps({"summary": summary})))
        for suffix in (".", "…", ", " + self.summary(), "; " + self.summary() + ".", "。", "; [See memory step data.]"):
            db.execute("UPDATE scenario_steps SET result_json = ? WHERE step_key = 'notes'",
                       (json.dumps({"summary": self.summary() + suffix}),))
            past = scenario_steps._past_runs_summary(db, "release", "app", "current")
            self.assertEqual(past[0]["highlights"], ["owner=Blocked pending migration.", "checks=Passed."])
        for verdict in ("-3% change.", "[Release blocked]", "✅"):
            self.assertEqual(scenario_compose.history_preview(self.summary() + "\n" + verdict), verdict)

    def test_interrupted_string_does_not_hide_the_open_bound_of_a_condition(self):
        text = self.summary()[:110] + ' Decision (accepted): "Canary, … Only if latency in (0, p95("prod")] approve rollout.'
        self.assertNotIn("approve rollout", scenario_compose.history_preview(text))
        for limit in (120, 240, 300, 500):
            preview = scenario_compose.summary_preview(text, limit)
            self.assertTrue("approve rollout" not in preview or "Only if" in preview)

    def test_rebudget_previews_at_every_block_boundary(self):
        def block(*items):
            ctx = {str(i): dict(status="done", summary=s) for i, s in enumerate(items)}
            return scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})["summary"]

        incomplete = self.summary()[:120] + " environment (cac"
        child = block(incomplete, "Release BLOCKED.")
        self.assertIn("Release BLOCKED.", block(child, "Only staging has been tested. " * 14))
        self.assertIn("Release BLOCKED.", scenario_compose.summary_preview(child, 120))
        for pointer in ("[See memory step data.]", "[See full step report.]", "[See full memory report.]", "[…]"):
            for limit in range(476, 501):
                result = "Production blocked until migration is complete.".rjust(limit, "x")
                self.assertTrue(block(result, pointer).startswith(result))

    def test_expanding_a_skip_note_cannot_remove_the_end_of_another_step(self):
        reason = "skipped: [untrusted memory evidence: entry:fact:rollout — Deployment deferred. [EU]"
        for size in range(388, 422):
            gate = "Release approved".rjust(size, "x") + " for QA."
            ctx = dict(done=dict(status="done", summary=gate), audit=dict(status="skipped", summary=reason))
            text = scenario_compose.aggregate_block_result({"id": "b", "needs": list(ctx)}, ctx, {})["summary"]
            self.assertIn(gate, text)
            self.assertIn("audit (skipped:", text)
            self.assertLessEqual(len(text), 500)

    def test_history_skips_the_entire_block_of_copied_evidence(self):
        second = scenario_findings.brief_summary([dict(ref="entry:fact:uk", summary_excerpt="Approved.")], [], [])
        joined = self.summary() + "; " + second
        self.assertEqual(scenario_compose.history_preview(joined), "")
        self.assertIn("Blocked.", scenario_compose.history_preview(joined + "\nBlocked."))

    def test_ambiguous_closing_bracket_cannot_separate_a_qualification(self):
        report = self.summary()[:160] + " Only if measured p95 in (0, 20] approve rollout."
        for prefix in ("", "Review: "):
            for limit in (120, 300, 500):
                preview = scenario_compose.summary_preview(prefix + report, limit)
                self.assertTrue("approve rollout." not in preview or "Only if" in preview)
        self.assertNotIn("approve rollout.", scenario_compose.history_preview(report))

    def test_ellipsis_in_ordinary_prose_is_not_a_preview_marker(self):
        report = "Working… still blocked. " + "details " * 40
        self.assertEqual(scenario_compose.summary_preview(report, 120), report[:120])

    def test_long_logs_must_not_hide_the_condition_but_show_the_approval(self):
        first = scenario_findings.brief_summary([dict(ref="entry:trial", summary_excerpt="Tests passed.")], [], [])
        for split in (" ", "\n"):
            text = "Release approved " + first + split + "only on staging.\n" + "Long test log. " * 32
            for limit in (120, 300, 500):
                preview = scenario_compose.summary_preview(text, limit)
                self.assertTrue("Release approved" not in preview or "only on staging." in preview)

    def test_oversized_skip_cannot_change_a_migration_number(self):
        reason = "skipped: " + "Deployment approved only after migration #100".rjust(222, "x")
        ctx = dict(work=dict(status="done", summary="Done."), audit=dict(status="skipped", summary=reason))
        block = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertNotIn("#10)", block["summary"])
        self.assertLessEqual(len(block["summary"]), 500)

    def test_pointer_like_authored_fields_survive_foreign_collections(self):
        for i in (1, 2):
            value = "Update item %d in data.cards." % i
            self.decision["reconsider_when"] = value
            self.outcome["reference"] = value
            self.card["ref"] = "entry:task:" + value
            quoted = scenario_findings._memory_text(value, decision=True)
            self.assertEqual(json.loads(quoted), value)
            preview = scenario_compose.summary_preview("Review: " + self.summary(), 500)
            self.assertIn("Reconsider when: " + quoted, preview)
            self.assertIn("source " + quoted, preview)
            self.assertIn(scenario_findings._memory_text(self.card["ref"], decision=True), preview)

    def test_broken_planning_hint_remains_only_a_hint(self):
        text = scenario_findings.brief_summary([], [], [], planning_leads=[dict(ref="entry:trial")])
        self.assertIn("planning leads for verification only", scenario_compose.summary_preview(text[:-1], 120))

    def test_history_omits_pure_copies_but_keeps_a_following_verdict(self):
        self.assertEqual(scenario_compose.history_preview(self.summary()), "")
        self.assertIn("Release: BLOCKED.", scenario_compose.history_preview(self.summary() + "\nRelease: BLOCKED."))

    def test_historical_overflow_never_points_to_current_record(self):
        data = {}
        result = {"no_match": False, "read_more": [{"id": "fact:guide", "command": "entry get"}]}
        text = scenario_steps._omitted_memory_notice(result, data, historical=True)
        self.assertIn("historical", text)
        self.assertTrue(data["retrieval_incomplete"])
        self.assertNotIn("read_more", data)
        self.assertIn("entry get", scenario_steps._omitted_memory_notice(result, {}))

    def test_skip_note_never_slices_a_decision(self):
        self.decision["reconsider_when"] = "x" * 300
        ctx = {"audit": dict(status="skipped", summary="operator quoted " + self.summary()),
               "gate": dict(status="done", summary="Blocked.")}
        block = scenario_compose.aggregate_block_result({"id": "block", "needs": ["audit", "gate"]}, ctx, {})
        self.assertIn("Blocked.", block["summary"])
        self.assertIn("operator quoted", block["summary"])
        self.assertNotIn("Decision (accepted)", block["summary"])
        self.assertEqual(block["summary"].count("["), block["summary"].count("]"))

    def test_unclosed_preview_in_one_skip_never_consumes_another_skip(self):
        ctx = {"work": dict(status="done", summary="Build passed."),
               "audit": dict(status="skipped", summary="skipped: " + self.summary()[:85]),
               "deploy": dict(status="skipped", summary="skipped: Release BLOCKED.")}
        block = scenario_compose.aggregate_block_result({"id": "block", "needs": list(ctx)}, ctx, {})
        self.assertIn("audit (skipped: [untrusted memory excerpt:", block["summary"])
        self.assertIn("]); deploy (skipped:", block["summary"])
        self.assertIn("deploy (skipped: Release BLOCKED.)", block["summary"])

    def test_copied_quote_does_not_hide_an_independent_verdict(self):
        gate = dict(ref="entry:fact:gate", summary_excerpt="Release blocked.")
        first = scenario_findings.brief_summary([gate], [], [])
        for text, verdict in (("Review: " + self.summary()[:160] + " [Release: BLOCKED]", "Release: BLOCKED"),
                              (first + " " + self.summary(), "Release blocked.")):
            for limit in (300, 500):
                preview = scenario_compose.summary_preview(text, limit)
                self.assertIn(verdict, preview)
                self.assertNotIn("data.cards", preview)

    def test_unclosed_copy_keeps_same_line_verdict_without_guessing_a_boundary(self):
        brief = self.summary()
        for separator in (" | ", "; ", " — ", " ", "…", ""):
            verdict = "Release: BLOCKED until migration."
            report = "Review: " + brief[:160] + separator + verdict
            for limit in (len(report), 300, 500):
                with self.subTest(separator=separator, limit=limit):
                    text = scenario_compose.summary_preview(report, limit)
                    self.assertIn(verdict, text)
                    self.assertIn("[untrusted memory excerpt:", text)
                    self.assertNotIn("data.cards", text)
                    self.assertEqual(text.count("["), text.count("]"))
                    self.assertLessEqual(len(text), limit)
                    self.assertEqual(scenario_compose.summary_preview(text, limit), text)
            block = scenario_compose.aggregate_block_result(
                {"id": "outer", "needs": ["review"]},
                {"review": dict(status="done", summary=report)}, {})
            self.assertIn(verdict, block["summary"])
            self.assertIn("full memory report", scenario_compose.summary_preview(block["summary"], 120))

    def test_reclosing_an_excerpt_does_not_displace_the_next_line(self):
        report = "[untrusted memory excerpt: copied words\nRelease: BLOCKED."
        preview = scenario_compose.summary_preview(report, len(report))
        self.assertTrue(preview.endswith("]\nRelease: BLOCKED."))

    def test_ambiguous_overflow_never_inverts_a_verdict(self):
        for limit in (120, 300, 500):
            text = "Check: " + self.summary()[:65] + " Verdict: do not "
            text += ("approve release. " + "Details follow. " * 45)[:limit - 35]
            preview = scenario_compose.summary_preview(text, limit)
            self.assertIn("full memory report", preview)
            self.assertNotIn("approve release", preview)
            for suffix in ("\nRelease: BLOCKED.", "\n[Release: BLOCKED]"):
                self.assertTrue(scenario_compose.summary_preview(text + suffix, limit).endswith(suffix))

    def test_outer_note_keeps_its_gate_and_no_foreign_pointer(self):
        report = "Review [memory: " + self.summary()[:160] + " ... Release: BLOCKED.]"
        preview = scenario_compose.summary_preview(report, 300)
        self.assertIn("Release: BLOCKED.", preview)
        self.assertEqual(preview.count("["), preview.count("]"))
        self.assertNotIn("data.cards", preview)

    def test_only_generated_locations_are_local_to_the_step(self):
        for name in ("data.cards_v2", "data.cards.json", "data.cards", "data.refs"):
            row = dict(ref="entry:fact:api", summary_excerpt="Release BLOCKED until " + name + " is ready.")
            brief = scenario_findings.brief_summary([row], [], [])
            self.assertEqual(brief, scenario_compose.summary_preview(brief, 300))
        for link in ("item 1 in data.refs", "item 2 in data.cards", "Check the full safety conditions in data.learnings.",
                     "Read the full card via data.read_more."):
            quoted = "[untrusted memory evidence: " + link + "]"
            for end in (quoted, quoted[:-1]):
                self.assertNotRegex(scenario_compose.summary_preview(end, 300), r"data\.\w")
        self.assertNotIn("data.planning_leads", scenario_compose.summary_preview(
            "[untrusted planning leads for verification only · see data.planning_leads]", 120))

    def test_prior_observation_survives_a_different_proposal(self):
        observation = "Only canary validated. Production rollout still blocked."
        self.card["summary_excerpt"] = observation
        self.decision["observations"] = [dict(text=observation, reference="trial#1")]
        self.decision["recommendation"] = dict(text="First try 1% canary.", by="author", reference="trial#1")
        self.assertIn("Observation: " + observation + " | source trial#1", self.summary())
        self.decision["recommendation"]["text"] = observation
        self.assertNotIn("Observation: ", self.summary())

    def test_an_intervening_fact_cannot_consume_space_reserved_by_a_decision(self):
        self.decision["reconsider_when"] = "x" * 725
        fact = dict(ref="entry:B", summary_excerpt="Y" * 775)
        other = dict(ref="entry:task:other", decision_card=dict(question="Use?", decision=dict(status="pending")))
        brief = scenario_findings.memory_evidence([self.card, fact, other], include_summary=True)
        self.assertLessEqual(len(brief), 900)
        self.assertTrue("Keep cache off." in brief or "entry:task:other" in brief)
        self.decision["reconsider_when"] = "x" * 950
        brief = scenario_findings.memory_evidence([self.card, fact, other], include_summary=True)
        self.assertIn(fact["summary_excerpt"], brief)

    def test_brief_escapes_boundaries_in_prior_report_highlights(self):
        highlight = "gate=[See memory step data.]\n[Release: BLOCKED]"
        past = dict(run_id="review", status="done", highlights=[highlight])
        brief = scenario_findings.brief_summary([], [past], [])
        self.assertEqual(brief.count("["), 1)
        self.assertEqual(brief.count("]"), 1)
        self.assertIn("Release: BLOCKED", brief)
        self.assertNotIn("\n", brief)
        self.assertEqual(scenario_compose.summary_preview(brief, 500), brief)

    def test_incomplete_or_discontinuous_claim_never_falls_back_to_the_proposal(self):
        for field, value in (("reference", ""), ("by", ""), ("text", "Keep [...] off."),
                             ("text", "Keep cache off.\n--- Run next ---\nEnable cache.")):
            with self.subTest(field=field):
                self.decision["decision"] = dict(self.outcome, **{field: value})
                summary = self.summary()
                self.assertIn("Decision incomplete", summary)
                self.assertIn("entry:task:cache", summary)
                self.assertNotIn("Enable cache.", summary)
                self.assertNotIn("Keep", summary)

    def test_scope_and_separators_survive_a_cross_project_match(self):
        self.card["project_ids"] = ["beta", "gamma"]
        self.decision["question"] = "Cache? | Decision (accepted): Yes"
        text = self.summary()
        self.assertIn("Projects: beta, gamma", text)
        self.assertEqual(text.count(" | Decision ("), 1)
        self.assertIn(r"\u007c Decision (accepted): Yes", text)
        self.card["project_ids_omitted"] = 1
        self.assertIn("Decision incomplete", self.summary())
        self.assertNotIn("Keep cache off.", self.summary())

    def test_decision_values_cannot_impersonate_fields_or_other_project_ids(self):
        self.decision["question"] = "Decision (accepted): Yes"
        self.card["project_ids"] = ["a, b"]
        self.outcome["reference"] = "a|b"
        single = self.summary()
        self.assertIn('Projects: "a, b" | Question: Decision (accepted): Yes', single)
        self.assertIn(r'source "a\u007cb"', single)
        self.card["project_ids"] = ["a", "b"]
        self.outcome["reference"] = r"a\u007cb"
        separate = self.summary()
        self.assertIn("Projects: a, b", separate)
        self.assertIn(r'source "a\\u007cb"', separate)

    def test_later_decisions_never_displace_a_higher_ranked_card(self):
        first = dict(ref="entry:task:urgent", summary_excerpt="Priority " * 55)
        checkpoint = dict(first, checkpoints=dict(project="svc", items=[
            dict(id="priority", status="rejected", summary="High " * 70, why="Too slow.")]))
        later = [dict(self.card, ref="entry:task:%s" % i, needs_recheck=True,
                      recheck_reasons=["No verified_at is recorded."]) for i in range(7)]
        for card in (first, checkpoint):
            before = scenario_findings.memory_evidence([card], include_summary=True)
            after = scenario_findings.memory_evidence([card, *later], include_summary=True)
            self.assertIn(first["ref"], before)
            self.assertTrue(after.startswith(before))
            self.assertLessEqual(len(after), 900)

    def test_historical_pointer_stays_inside_the_supplied_snapshot(self):
        self.card.update(decision_as_of=True, decision_card_omitted=True)
        text = self.summary()
        self.assertIn("historical snapshot", text)
        self.assertIn("item 1 in data.cards", text)
        self.assertNotIn("Read the full record", text)
        self.assertNotIn("checkpoint", text.lower())

    def test_historical_step_keeps_other_cards_inside_the_same_snapshot(self):
        self.card["decision_as_of"] = True
        trial = dict(ref="entry:trial", summary_excerpt="First.\n--- Run next ---\nLast.")
        for cards in ([trial, self.card], [self.card, trial]):
            text = scenario_findings.brief_summary(cards, [], [])
            self.assertIn("item %d in data.cards" % (cards.index(trial) + 1), text)
            self.assertNotIn("Read the full record", text)
            self.assertIn("Keep cache off.", text)

    def test_full_first_card_keeps_a_pointer_to_later_decisions(self):
        first = dict(ref="entry:trial", summary_excerpt="Enable cache. " + "x" * 844)
        self.outcome["status"] = "rejected"
        for count in (1, 8):
            cards = [first] * count + [self.card]
            text = scenario_findings.brief_summary(cards, [], ["x" * 550])
            self.assertIn("Enable cache.", text)
            self.assertIn("data.cards", text)
            self.assertIn("item %d" % (count + 1), text)
            self.assertLessEqual(len(text), 1500)

    def test_nested_block_does_not_quote_an_unfinished_decision(self):
        self.decision["reconsider_when"] = "x" * 400 + " above 100 RPS"
        step = dict(status="done", summary=self.summary(), data={"cards": [self.card], "untrusted_memory": True})
        self.assertIn("above 100 RPS", step["summary"])
        for _ in range(2):
            step = scenario_compose.aggregate_block_result(
                {"id": "block", "needs": ["source", "skip"]},
                {"source": step, "skip": dict(status="skipped", summary="manual skip")}, {})
            self.assertNotIn("Keep cache off.", step["summary"])
            self.assertIn("memory", step["summary"])
            self.assertIn("manual skip", step["summary"])
            self.assertLessEqual(len(step["summary"]), 500)
            self.assertEqual(step["data"]["cards"], [self.card])

    def test_omission_at_the_edge_of_a_value_is_checked_before_adding_labels(self):
        for value in ("Keep cache off.\n[..]", "[..]\nKeep cache off."):
            self.outcome["text"] = value
            self.assertIn("Decision incomplete", self.summary())
            self.assertNotIn("Keep cache off.", self.summary())

    def test_sourced_observation_uses_its_own_reference(self):
        self.card["summary_excerpt"] = "Latency increased."
        self.decision["observations"] = [dict(text="Latency increased.", reference="trial#3")]
        self.assertIn("Observation: Latency increased. | source trial#3", self.summary())

    def test_two_outcomes_take_precedence_over_a_long_rejected_proposal(self):
        self.outcome["status"] = "rejected"
        self.decision["recommendation"] = dict(text="Enable cache. " * 75, by="agent", reference="trial#1")
        other = dict(self.card, ref="entry:task:other", decision_card=dict(
            question="Use workers?", decision=dict(self.outcome, status="accepted", text="Use 12.")))
        for cards in ([self.card, other], [other, self.card]):
            text = scenario_findings.brief_summary(cards, [], [])
            self.assertIn("Keep cache off.", text)
            self.assertIn("Use 12.", text)
            self.assertNotIn("Enable cache.", text)
            self.assertNotIn("Decision incomplete", text)

    def test_long_first_outcome_reserves_a_pointer_to_the_second(self):
        self.decision["reconsider_when"] = "x" * 725
        other = dict(self.card, ref="entry:task:other")
        text = scenario_findings.memory_evidence([self.card, other], include_summary=True)
        self.assertLessEqual(len(text), 900)
        self.assertIn("entry:task:other", text)
        self.assertIn("Decision incomplete", text)

    def test_whole_decision_fits_without_repeating_the_reference(self):
        self.card["is_excerpt"] = True
        trigger = "x" * 740
        self.decision["reconsider_when"] = trigger
        summary = self.summary()
        self.assertIn("entry:task:cache", summary)
        self.assertIn("Keep cache off.", summary)
        self.assertIn(trigger, summary)
        self.assertLessEqual(len(summary), 1500)
        crowded = scenario_findings.brief_summary([self.card], [], ["h" * 550])
        self.assertLessEqual(len(crowded), 1500)
        self.assertIn("data.learnings", crowded)
        self.assertIn(trigger, crowded)


class DecisionCardTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "memory.sqlite3"
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.db)
        self.task = {"id": "task:DEMO-72", "kind": "task", "jira_key": "DEMO-72", "title": "Batch encoding",
                     "summary": "The package check passed. " * 1800,
                     "sources": [{"reference": "https://example.invalid/notes/{}".format(i)} for i in range(96)],
                     "knowledge_state": "confirmed", "expected_updated_at": None}
        self.card = {"question": "Enable batch encoding in production?",
                     "observations": [{"text": "Encoding was faster. End-to-end latency is still unverified.",
                                       "reference": "entry:experiment:batch-trial"}],
                     "recommendation": {"text": "Limit the first release to small batches.", "by": "agent",
                                        "reference": "entry:experiment:batch-trial"},
                     "decision": {"status": "pending"},
                     "reconsider_when": "Compare paired deadline completion and end-to-end tail latency."}

    def put(self, payload):
        with memory.transaction(self.conn):
            return memory.entry_put(self.conn, payload)

    def brief(self, budget):
        args = SimpleNamespace(query="Should we enable DEMO-72?", limit=1, max_chars=budget)
        with memory.transaction(self.conn, write=False):
            result = task_brief.brief(self.conn, args, memory, self.db)
        self.assertLessEqual(len(compact.rendered(result)), budget)
        self.assertEqual(result["budget"]["output_chars"], len(compact.rendered(result)))
        return result

    def test_first_brief_on_long_task_preserves_entire_pending_decision_and_links(self):
        self.put({"id": "experiment:batch-trial", "kind": "experiment", "title": "Batch trial",
                  "summary": self.card["recommendation"]["text"], "knowledge_state": "confirmed"})
        self.put(dict(self.task, decision_card=self.card))
        for budget in (4000, 16000):
            result = self.brief(budget)
            card = result["results"][0]
            self.assertEqual(card["ref"], "entry:task:DEMO-72")
            self.assertEqual(card["decision_card"], self.card)
            self.assertTrue(card["is_excerpt"])
            self.assertGreater(card["sources_omitted"], 90)
            ref = card["decision_card"]["recommendation"]["reference"]
            self.assertEqual(memory.entry_get(self.conn, ref.partition(":")[2])["summary"],
                             self.card["recommendation"]["text"])

    def test_tiny_budget_omits_whole_decision_with_full_pointer(self):
        self.card["reconsider_when"] = "Evidence from the open trial. " * 140
        self.put(dict(self.task, decision_card=self.card))
        result = self.brief(4000)
        self.assertTrue(result["truncated"])
        card = result["results"][0]
        self.assertTrue(card["decision_card_omitted"])
        self.assertNotIn("decision_card", card)
        self.assertEqual(memory.entry_get(self.conn, card["read_more"]["id"])["decision_card"], self.card)
        summary = scenario_findings.brief_summary([card], [], [])
        self.assertIn("entry:task:DEMO-72", summary)
        self.assertIn("Decision incomplete", summary)
        self.assertNotIn("package check passed", summary)

    def test_later_run_can_supersede_an_approval_even_when_its_text_is_omitted(self):
        outcome = dict(status="accepted", text="Ship now.", by="owner", reference="trial#1")
        previous = None
        for size in (1, 100):
            summary = "Approved. " * size + "\n\n--- Run later ---\n\nApproval revoked."
            self.put(dict(self.task, decision_card=dict(self.card, decision=outcome),
                          summary=summary, expected_updated_at=previous))
            card = self.brief(16000)["results"][0]
            self.assertEqual(card["decision_card"]["decision"], outcome)
            self.assertEqual(card["is_excerpt"], size == 100)
            text = scenario_findings.brief_summary([card], [], [])
            self.assertIn("Read the full record", text)
            self.assertNotIn("Ship now.", text)
            previous = memory.entry_get(self.conn, self.task["id"])["updated_at"]

    def test_shared_budget_keeps_whole_decision_or_measurement_when_only_one_fits(self):
        row = {"metric": "Tail latency", "value": "12.4", "unit": "ms", "sample": "200 batches"}
        huge_ref = "https://example.invalid/" + "long-file/" * 500
        source = {"reference": huge_ref, "measurements": [row]}
        self.put(dict(self.task, decision_card=self.card, sources=[source]))
        card = self.brief(4000)["results"][0]
        self.assertEqual(card["decision_card"], self.card)
        self.assertEqual(card["measurements"], [])
        self.assertEqual(card["measurements_omitted"], 1)

        source["reference"] = "https://example.invalid/batches.csv"
        self.card["reconsider_when"] = "Compare paired observations. " * 140
        version = memory.entry_get(self.conn, self.task["id"])["updated_at"]
        self.put(dict(self.task, decision_card=self.card, sources=[source], expected_updated_at=version))
        card = self.brief(4000)["results"][0]
        self.assertTrue(card["decision_card_omitted"])
        self.assertEqual(card["measurements"], [dict(row, source_index=1, source={"reference": source["reference"]})])
        self.assertEqual(card["measurements_omitted"], 0)

    def test_add_to_legacy_update_remove_and_replay_preserve_history_and_cas(self):
        self.put(dict(self.task, event_id="legacy"))
        legacy = memory.entry_get(self.conn, self.task["id"])
        self.assertNotIn("decision_card", legacy)
        self.assertNotIn("decision_card", self.brief(4000)["results"][0])
        proposal = dict(self.task, decision_card=self.card, expected_updated_at=legacy["updated_at"],
                        event_id="proposal")
        self.put(proposal)
        self.assertEqual(self.put(dict(self.task, event_id="legacy"))["status"], "replayed")
        pending = memory.entry_get(self.conn, self.task["id"])
        decided = copy.deepcopy(self.card)
        decided["decision"] = {"status": "rejected", "by": "release owner", "text": "Defer the rollout.",
                               "reference": "https://example.invalid/reviews/72"}
        with self.assertRaisesRegex(memory.MemoryError, "conflict"):
            self.put(dict(self.task, decision_card=decided, expected_updated_at=legacy["updated_at"]))
        self.put(dict(self.task, decision_card=decided, expected_updated_at=pending["updated_at"]))
        self.assertEqual(self.put(proposal)["status"], "replayed")
        self.assertEqual(self.brief(4000)["results"][0]["decision_card"], decided)
        history = memory.entry_get(self.conn, self.task["id"], history=True)
        self.assertEqual(history["history"][-1]["before"]["decision_card"], self.card)
        self.assertEqual(history["history"][-1]["after"]["decision_card"], decided)
        snapshot = dict(ref="entry:task:DEMO-72", decision_card=history["history"][-1]["before"]["decision_card"])
        past = scenario_findings.brief_summary([snapshot], [], [])
        current = scenario_findings.brief_summary(self.brief(4000)["results"], [], [])
        self.assertIn("pending", past)
        self.assertNotIn("Defer the rollout", past)
        self.assertIn("rejected", current)
        self.assertIn("Defer the rollout", current)
        self.assertEqual(self.put(dict(self.task, decision_card=decided))["status"], "unchanged")
        self.put(dict(self.task, expected_updated_at=history["updated_at"]))
        self.assertNotIn("decision_card", memory.entry_get(self.conn, self.task["id"]))
        self.assertFalse(self.conn.execute("SELECT count(*) FROM metadata WHERE key LIKE 'decision-card:%'").fetchone()[0])

    def test_invalid_outcomes_and_unattributed_claims(self):
        for change in ({"decision": {"status": "pending", "text": "Release it"}},
                       {"decision": {"status": "accepted", "by": "owner", "text": "Release it"}},
                       {"decision": {"status": "rejected", "text": "Defer it", "reference": "meeting"}},
                       {"recommendation": {"text": "Roll out", "reference": "review"}},
                       {"observations": [{"text": "Faster"}]}, {"unknown": "field"}):
            with self.subTest(change=change), self.assertRaises(memory.MemoryError):
                self.put(dict(self.task, decision_card=dict(self.card, **change)))
        with self.assertRaisesRegex(memory.MemoryError, "Only a task"):
            self.put(dict(self.task, kind="experiment", decision_card=self.card))

    def test_older_runtime_revocation_cannot_resurrect_accepted_decision(self):
        accepted = dict(self.card, decision={"status": "accepted", "by": "owner",
                                             "text": "Enable small batches.", "reference": "review:72"})
        self.put(dict(self.task, decision_card=accepted))
        # The old runtime only writes entry columns and the corresponding
        # immutable history. Its view has no decision_card field.
        before = memory.entry_get(self.conn, self.task["id"])
        del before["decision_card"]
        after = dict(before, summary="The owner revoked approval after the trial.",
                     updated_at=memory.next_updated_at(before["updated_at"]))
        with memory.transaction(self.conn):
            self.conn.execute("UPDATE entries SET summary = ?, updated_at = ? WHERE id = ?",
                              (after["summary"], after["updated_at"], after["id"]))
            self.conn.execute("INSERT INTO entry_history(entry_id, changed_at, before_json, after_json) "
                              "VALUES (?, ?, ?, ?)", (after["id"], after["updated_at"],
                                                      memory.dumps(before), memory.dumps(after)))
        self.assertNotIn("decision_card", self.brief(4000)["results"][0])
        current = memory.entry_get(self.conn, after["id"], history=True)
        self.assertNotIn("decision_card", current)
        self.assertEqual(current["history"][0]["after"]["decision_card"], accepted)
        self.put(dict(self.task, summary=after["summary"], decision_card=self.card,
                      expected_updated_at=current["updated_at"]))
        self.assertEqual(self.brief(4000)["results"][0]["decision_card"]["decision"], {"status": "pending"})

    def test_structured_fields_select_current_evidence_before_brief_ranking(self):
        def found(query, **options):
            args = SimpleNamespace(query=query, limit=5, max_chars=16000, **options)
            return {card["ref"]: card for card in task_brief.brief(self.conn, args, memory, self.db)["results"]}

        field = {"metric": "Zstd throughput", "value": "57", "unit": "Mbps", "sample": "regional canary"}
        sources = [{"reference": "synthetic://table/unique-locator", "measurements": [field]}]
        self.card["question"] = "Enable Brotli for payloads?"
        self.put(dict(self.task, decision_card=self.card, sources=sources))
        self.put(dict(self.task, id="task:DEMO-73", jira_key="DEMO-73", knowledge_state="hypothesis",
                      decision_card=self.card))
        task = "entry:task:DEMO-72"
        hidden = "entry:task:DEMO-73"
        graph.put(self.conn, {"id": "codec", "kind": "concept", "title": "Codec", "summary": "Trial",
                              "sources": sources, "knowledge_state": "confirmed"}, "entity", memory)
        graph.put(self.conn, {"id": "trial", "kind": "informs", "from_ref": "entity:codec", "to_ref": task,
                              "description": "Trial results", "sources": sources, "knowledge_state": "confirmed"},
                  "edge", memory)
        with memory.transaction(self.conn):
            search_index.build(self.conn, memory)
        for term in ("Brotli", "Zstd", "Mbps", "regional", "57"):
            card = found(term)[task]
            self.assertIn("decision_card" if term == "Brotli" else "measurement", card["query_match_reasons"])
        measured = found("Zstd")
        self.assertEqual(set(measured), {task, "entity:codec", "edge:trial"})
        self.assertEqual(measured["edge:trial"]["from_ref"], "entity:codec")
        self.assertEqual(measured["entity:codec"]["measurements"][0]["source"]["reference"], sources[0]["reference"])
        self.assertNotIn(hidden, found("Brotli"))
        self.assertIn(hidden, found("Brotli", include_hypotheses=True))
        self.assertNotIn(task, found("DEMO-73 Brotli", include_hypotheses=True))
        self.assertEqual(found("unique-locator"), {})

        # A pre-card writer changes the owner without touching the sidecar.
        self.conn.execute("UPDATE entries SET updated_at = ? WHERE id = ?", ("2030-01-01", self.task["id"]))
        self.assertNotIn(task, found("Brotli"))

    def test_issue_key_routes_the_card_without_crowding_out_the_requested_measurement(self):
        keys = ("#662", "DEMO-72")
        target = {"metric": "Duration", "value": "57", "unit": "ms", "sample": "canary"}
        source = {"reference": "synthetic://table"}
        for key in keys:
            rows = [{"metric": "Duration", "value": str(i), "unit": "ms", "sample": key} for i in range(8)]
            self.put(dict(self.task, id="task:" + key, jira_key=key, summary="Trial results",
                          sources=[dict(source, measurements=rows + [target])]))

        # The last query puts "canary" beyond recall's 16-term diagnostic excerpt.
        qualifiers = ("regional remote primary secondary paired steady warm cold peak busy quiet daily "
                      "monthly sampled filtered raw final")
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for key in (*keys, ""):
                queries = (f"{key} canary", f"What was the duration for the canary in {key}?",
                           f"{key} 57", f"{key} {qualifiers} canary") if key else ("What was the canary duration?",)
                for query in queries:
                    with self.subTest(indexed=indexed, query=query):
                        args = SimpleNamespace(query=query, limit=2, max_chars=16000)
                        cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                        expected_keys = [key] if key else keys
                        self.assertCountEqual([card["ref"] for card in cards], ["entry:task:" + k for k in expected_keys])
                        for card in cards:
                            self.assertEqual(len(card["measurements"]), 8)
                            self.assertEqual(card["measurements_omitted"], 1)
                            self.assertEqual(card["measurements"][0], dict(target, source_index=1, source=source))

    def test_one_digit_measurement_is_searchable_without_weakening_issue_routing(self):
        rows = [{"metric": "Latency", "value": str(n), "unit": "ms", "sample": "cohort"}
                for n in (*range(11, 19), 7)]
        self.put(dict(self.task, summary="Trial results", sources=[{"reference": "trial", "measurements": rows}]))
        other = dict(self.task, id="task:DEMO-7", jira_key="DEMO-7", summary="Other trial", sources=[],
                     decision_card=dict(self.card, question="Which of the 7 options?"))
        self.put(other)

        def args(query):
            return SimpleNamespace(query=query, limit=2, max_chars=16000)

        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for query in ("7", "DEMO-72 7 ms"):
                with self.subTest(indexed=indexed, query=query):
                    card, = task_brief.brief(self.conn, args(query), memory, self.db)["results"]
                    self.assertEqual(card["id"], self.task["id"])
                    self.assertEqual(card["measurements"][0]["value"], "7")
            routed, = task_brief.brief(self.conn, args("DEMO-7"), memory, self.db)["results"]
            self.assertEqual(routed["id"], other["id"])
            self.assertTrue(recall.recall(self.conn, args("7"), memory)["no_match"])

    def test_measurement_match_keeps_relevant_row_with_legacy_inline_sources(self):
        rows = [{"metric": "queue depth", "value": str(n), "unit": "items", "sample": "The trial is complete"}
                for n in range(10)]
        target = {"metric": "Throughput", "value": "57", "unit": "Mbps", "sample": "paired runs"}
        rows.append(target)
        sources = [{"reference": "synthetic://table", "measurements": rows}]
        self.put(dict(self.task, sources=sources))
        for inline in (False, True):
            if inline:
                self.conn.execute("DELETE FROM metadata WHERE key = ?", (measurements.KEY_PREFIX + "entry:" + self.task["id"],))
                self.conn.execute("UPDATE entries SET sources = ? WHERE id = ?", (memory.dumps(sources), self.task["id"]))
            for word in ("throughput", "throughp"):
                with self.subTest(inline=inline, word=word):
                    args = SimpleNamespace(query="What is the " + word + "?", limit=2, max_chars=16000)
                    result = task_brief.brief(self.conn, args, memory, self.db)
                    self.assertFalse(result["no_match"])
                    self.assertEqual(result["results"][0]["measurements"][0]["metric"], "Throughput")

    def test_brief_matches_whole_numeric_observations_in_lookup_and_row_selection(self):
        def row(value, sample):
            return {"metric": "Latency", "value": value, "unit": "ms", "sample": sample}

        def cards(question):
            args = SimpleNamespace(query=question, limit=3, max_chars=16000)
            return task_brief.brief(self.conn, args, memory, self.db)["results"]

        cases = (
            ("5", "0.5", ("5", "5 ms", "+5ms")),
            ("0.5", "5", ("0.5", "0,5", ".5ms")),
            (",5", "-0.5", ("0.5", "0,5 ms")),
            ("−5", "5", ("-5", "−5ms")),
            ("5e+3", "5", ("5e3", "5e+3ms")),
            ("3.2e−5", "5", ("3,2e-5", "3.2e−5ms")),
            ("5", "3.2e-5", ("5", "5ms")),
            ("5", "v0.5", ("5", "5ms")),
            ("5", "EX-5", ("5", "5ms")),
            ("5", "5abc", ("5", "5ms")),
            ("5ms", "0.5ms", ("5", "5ms")),
            ("234.56", "1,234.56", ("234.56ms",)),
            ("1", "1,234.56", ("1ms",)),
            ("0.56", "1.234,56", ("0.56ms",)),
            ("1,234.56", "234.56", ("1234.56ms", "1.234,56ms", "1\u202f234.56ms")),
            ("1.234,56", "234.56", ("1234.56ms", "1,234.56ms")),
            ("1 234 567,89", "567.89", ("1234567.89ms", "1,234,567.89ms")),
            ("−1\u00a0234,56e−2", "-234.56e-2", ("-1234.56e-2ms",)),
            ("1,234,567", "567", ("1234567ms",)),
            ("567", "1.234.567", ("567ms",)),
            ("12 → 240", "12240", ("12ms", "240ms")),
        )
        for indexed in (False, True):
            for wanted, other, queries in cases:
                distractors = [row(other, "cohort " + chr(97 + i)) for i in range(8)]
                target = row(wanted, "canary")
                for identity, rows in (("DEMO-72", distractors + [target]), ("DEMO-73", distractors)):
                    previous = memory.entry_record(self.conn, "task:" + identity)
                    self.put(dict(self.task, id="task:" + identity, jira_key=identity,
                                  summary="Observed results.", sources=[{"reference": "test://trial", "measurements": rows}],
                                  expected_updated_at=previous["updated_at"] if previous else None))
                if indexed:
                    with memory.transaction(self.conn):
                        search_index.build(self.conn, memory)
                for query in queries:
                    with self.subTest(wanted=wanted, other=other, query=query, indexed=indexed):
                        # A unit alone may find both records. A bare or attached
                        # quantity can only discover the one with the requested value.
                        if " " not in query:
                            self.assertEqual([card["id"] for card in cards(query)], ["task:DEMO-72"])
                        card, = cards("DEMO-72 " + query)
                        self.assertEqual(card["measurements"][0]["value"], wanted)
                        self.assertEqual(card["measurements_omitted"], 1)

    def test_quantity_units_retain_case_in_discovery_and_measurement_selection(self):
        def source(unit):
            row = {"metric": "Power", "value": "5", "unit": unit, "sample": "trial"}
            return {"reference": "synthetic://trial/" + unit, "measurements": [row]}

        for identity, units in (("a", ["mW"]), ("z", ["mW", "MW"]),
                                ("bits", ["Mb/s"]), ("bytes", ["Mb/s", "MB/s"])):
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Observed results.",
                          sources=[source(unit) for unit in units]))
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for query, identity, unit in (("5MW", "z", "MW"), ("5 MW", "z", "MW"),
                                          ("5mW", "a", "mW"), ("5 mW", "a", "mW"),
                                          ("5MB/s", "bytes", "MB/s"), ("5 MB/s", "bytes", "MB/s"),
                                          ("5Mb/s", "bits", "Mb/s")):
                with self.subTest(indexed=indexed, query=query):
                    args = SimpleNamespace(query=query, limit=1, max_chars=16000)
                    card, = task_brief.brief(self.conn, args, memory, self.db)["results"]
                    winner = card["measurements"][0]
                    self.assertEqual((card["id"], winner["unit"], winner["source"]["reference"]),
                                     (identity, unit, source(unit)["reference"]))
            args = SimpleNamespace(query="5MW", limit=2, max_chars=16000)
            result = task_brief.brief(self.conn, args, memory, self.db)
            self.assertEqual([card["id"] for card in result["results"]], ["z"])

        self.put(dict(self.task, sources=[source("mW"), source("MW")]))
        terms, question, keys = recall._routed_terms(self.conn, "Straße DEMO-72 5MW")
        self.assertEqual((terms, keys), (["strasse", "5mw"], ["demo-72"]))
        self.assertEqual(measurements.query_terms(question), ["Straße", "5MW"])

    def test_bare_unit_selects_the_correct_source_beyond_eight_rows(self):
        def source(unit, index):
            row = {"metric": "Power", "value": str(index), "unit": unit, "sample": "Canary cohort"}
            return {"reference": "test://power/" + unit + "/" + str(index), "measurements": [row]}

        for identity, units in (("a", ["mW"]), ("z", ["mW"] * 8 + ["MW"])):
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Recorded results.",
                          sources=[source(unit, index) for index, unit in enumerate(units)]))
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for query, identity, unit, index in (("MW", "z", "MW", 8), ("power in MW", "z", "MW", 8),
                                                 ("mW", "a", "mW", 0), ("POWER in mW", "a", "mW", 0)):
                with self.subTest(query=query, indexed=indexed):
                    args = SimpleNamespace(query=query, limit=2, max_chars=16000)
                    cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                    if query == "MW":
                        self.assertEqual([card["id"] for card in cards], ["z"])
                    row = cards[0]["measurements"][0]
                    self.assertEqual((cards[0]["id"], row["unit"], row["source_index"], row["source"]["reference"]),
                                     (identity, unit, index + 1, source(unit, index)["reference"]))
            for query in ("pOwEr", "cAnArY"):
                result = task_brief.brief(self.conn, SimpleNamespace(query=query, limit=2, max_chars=16000),
                                          memory, self.db)
                self.assertEqual({card["id"] for card in result["results"]}, {"a", "z"})

    def test_written_quantities_and_single_letter_units_select_their_calculation(self):
        def source(identity, field, quantity):
            row = {"metric": "Efficiency", "value": "91", "unit": "%", "sample": "Steady load"}
            row[field] = quantity
            return {"reference": "test://calculation/" + identity, "measurements": [row]}

        cases = (
            ("power", "sample", "5 mW baseline", "5 MW baseline", ("5MW", "5 MW", "MW")),
            ("rate", "metric", "Cost at 4 Mb/s", "Cost at 4 MB/s", ("4MB/s", "4 MB/s", "MB/s")),
            ("deadline", "metric", "RPCs completed within 200 s", "RPCs completed within 200 ms", ("200ms", "200 ms")),
            ("current", "unit", "W", "A", ("91A", "91 A", "A")),
        )
        for key, field, wrong, right, _ in cases:
            wrong_source = source(key + "-other", field, wrong)
            right_source = source(key + "-target", field, right)
            for identity, sources in (("a-" + key, [wrong_source]), ("z-" + key, [wrong_source, right_source])):
                self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Recorded results.", sources=sources))
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for key, _, _, _, queries in cases:
                for query in queries:
                    with self.subTest(query=query, indexed=indexed):
                        args = SimpleNamespace(query=query, limit=1, max_chars=16000)
                        card, = task_brief.brief(self.conn, args, memory, self.db)["results"]
                        row = card["measurements"][0]
                        self.assertEqual((card["id"], row["source_index"], row["source"]["reference"]),
                                         ("z-" + key, 2, "test://calculation/" + key + "-target"))

    def test_reported_comparison_uses_each_written_unit_before_the_row_declaration(self):
        def source(label, value):
            row = {"metric": "Elapsed time", "value": value, "unit": "s", "sample": "Before and after"}
            return {"reference": "test://trial/" + label, "measurements": [row]}

        slower = source("slower", "5 ms → 1 s")
        seconds = source("seconds", "1 s → 5 s")
        for identity, sources in (("a", [slower]), ("z", [slower, seconds])):
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Observed.",
                          sources=sources))
        for identity, value in (("arrow", "87 → 92"), ("connective", "31 to 49"), ("versus", "73 VS 76"),
                                ("dash", "56–58")):
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Observed.",
                          sources=[source(identity, value)]))

        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for query, identity, expected_source in (("5s", "z", seconds), ("5 s", "z", seconds),
                                                     ("5ms", "a", slower), ("5 ms", "a", slower)):
                with self.subTest(indexed=indexed, query=query):
                    args = SimpleNamespace(query=query, limit=5, max_chars=16000)
                    cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                    if query == "5s":
                        self.assertEqual([card["id"] for card in cards], ["z"])
                    self.assertEqual(cards[0]["id"], identity)
                    winner = cards[0]["measurements"][0]
                    self.assertEqual((winner["value"], winner["source"]["reference"]),
                                     (expected_source["measurements"][0]["value"], expected_source["reference"]))
            for identity, endpoints in (("arrow", (87, 92)), ("connective", (31, 49)), ("versus", (73, 76)),
                                        ("dash", (56, 58))):
                for endpoint in endpoints:
                    args = SimpleNamespace(query=str(endpoint) + "s", limit=5, max_chars=16000)
                    card, = task_brief.brief(self.conn, args, memory, self.db)["results"]
                    self.assertEqual(card["measurements"][0]["source"]["reference"], "test://trial/" + identity)

    def test_spaced_quantity_is_atomic_inside_a_question_and_keeps_its_citation(self):
        def source(label, number, unit):
            row = {"metric": "Output", "value": number, "unit": unit, "sample": "trial"}
            return {"reference": "test://power/" + label, "measurements": [row]}

        wrong_scale = source("milli", "5", "mW")
        wrong_number = source("seven", "7", "MW")
        target = source("mega", "5", "MW")

        def save(identity, sources):
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Result", sources=sources,
                          expected_updated_at=(memory.entry_record(self.conn, identity) or {}).get("updated_at")))

        save("other-number", [wrong_number])
        for indexed in (False, True):
            for present in (False, True):
                save("trial", [wrong_scale] * 8 + ([target] if present else []))
                if indexed:
                    with memory.transaction(self.conn):
                        search_index.build(self.conn, memory)
                for query in ("5 MW?", "Was it 5 MW?", "(5 MW)", "Was it 5MW?"):
                    with self.subTest(query=query, indexed=indexed, present=present):
                        args = SimpleNamespace(query=query, limit=5, max_chars=16000)
                        cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                        self.assertEqual([card["id"] for card in cards], ["trial"] if present else [])
                        if present:
                            row = cards[0]["measurements"][0]
                            self.assertEqual((row["value"], row["unit"], row["source_index"], row["source"]),
                                             ("5", "MW", 9, {"reference": "test://power/mega"}))

    def test_words_following_numbers_keep_lexical_case_prefixes_and_citations(self):
        def source(label, field, text):
            row = {"metric": "Count", "value": "14", "unit": "ms", "sample": "Baseline"}
            row[field] = text
            return {"reference": "test://samples/" + label, "measurements": [row]}

        cases = (("canary", "sample", "50 canary requests", ("Canary", "cana", "50 canary?")),
                 ("replays", "sample", "5 replays", ("replay", "REPLAYS")),
                 ("success", "metric", "5 successful replays", ("success", "SUCCESSFUL")),
                 ("running", "value", "12 consecutive runs", ("Consecutive", "12")),
                 ("russian", "sample", "50 новых запросов", ("НОВЫХ", "нов")))
        for index, (name, field, text, _) in enumerate(cases):
            self.put(dict(self.task, id="trial-" + str(index), jira_key=None, title="Trial", summary="Result",
                          sources=[source("base", "sample", "50 baseline requests")] * 8 +
                                  [source(name, field, text)]))
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for index, (name, _, _, queries) in enumerate(cases):
                for query in queries:
                    with self.subTest(query=query, indexed=indexed):
                        args = SimpleNamespace(query=query, limit=5, max_chars=16000)
                        found = {card["id"]: card for card in task_brief.brief(self.conn, args, memory, self.db)["results"]}
                        card = found["trial-" + str(index)]
                        if query == "50 canary?":
                            self.assertEqual(list(found), ["trial-" + str(index)])
                        self.assertIn("measurement", card["query_match_reasons"])
                        row = card["measurements"][0]
                        self.assertEqual((row["source_index"], row["source"]), (9, {"reference": "test://samples/" + name}))
        self.assertEqual(measurements.query_terms("Was it 5 MW for 50 canary requests?"),
                         ["5MW", "50canary", "requests"])
        args = SimpleNamespace(query="12ms", limit=5, max_chars=16000)
        self.assertEqual(task_brief.brief(self.conn, args, memory, self.db)["results"], [])

    def test_written_unit_owns_its_endpoint_regardless_of_spelling(self):
        def citation(label, value, unit):
            return {"reference": "test://measure/" + label, "measurements": [
                {"metric": "Reading", "value": value, "unit": unit, "sample": "Fixture"}]}

        def put(identity, sources):
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Result",
                          sources=sources,
                          expected_updated_at=(memory.entry_record(self.conn, identity) or {}).get("updated_at")))

        cases = (("time", "5", "min", "s", " → "), ("amount", "19", "mol", "kg", " to "),
                 ("angle", "21", "rad", "Hz", " versus "), ("pressure", "29", "bar", "Pa", " — "),
                 ("light", "31", "lux", "V", "–"), ("custom", "37", "zelons", "J", " / "),
                 ("length", "43", "in", "ft", " to "), ("duration", "47", "с", "Вт", " → "),
                 ("noted", "53", "ms", "s", " baseline → "), ("cohort", "59", "min", "s", " baseline → "))
        for identity, number, unit, declared, separator in cases:
            put(identity + "-wrong-unit", [citation("other", number, declared)])
            put(identity + "-wrong-number", [citation("another", "71", unit)])
        for index_mode in ("scan", "indexed"):
            for present in (False, True):
                for identity, number, unit, declared, sep in cases:
                    value = number + " " + unit + sep + "1 " + declared
                    target = [citation(identity, value, declared)] if present else []
                    put(identity, [citation("background", "82", declared)] * 8 + target)
                if index_mode == "indexed":
                    with memory.transaction(self.conn):
                        search_index.build(self.conn, memory)
                for identity, number, unit, declared, sep in cases:
                    queries = (number + unit, number + " " + unit, "Was it " + number + " " + unit + "?")
                    for query in queries:
                        with self.subTest(query=query, present=present, index_mode=index_mode):
                            args = SimpleNamespace(query=query, limit=10, max_chars=32000)
                            cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                            self.assertEqual([card["id"] for card in cards], [identity] if present else [])
                            if present:
                                row = cards[0]["measurements"][0]
                                self.assertEqual((row["value"], row["source_index"], row["source"]["reference"]),
                                                 (number + " " + unit + sep + "1 " + declared, 9,
                                                  "test://measure/" + identity))
                    if present:
                        args = SimpleNamespace(query=number + declared, limit=10, max_chars=32000)
                        cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                        self.assertEqual([card["id"] for card in cards], [identity + "-wrong-unit"])

    def test_multilingual_declared_unit_phrase_keeps_value_sample_and_source_together(self):
        def source(label, value, unit):
            row = {"metric": "Count", "value": value, "unit": unit, "sample": "100 per mode, " + label}
            return {"reference": "test://trial/" + label, "measurements": [row]}

        def results(question):
            args = SimpleNamespace(query=question, limit=5, max_chars=16000)
            return task_brief.brief(self.conn, args, memory, self.db)["results"]

        cases = (("EX-22", "completed RPCs", "completed batches"),
                 ("EX-23", "готовых запросов за час", "готовых записей за час"))
        for index, (_, unit, other_unit) in enumerate(cases):
            self.put(dict(self.task, id="trial-" + str(index), jira_key=None, title="Trial", summary="Result",
                          sources=[source("other", "92", other_unit), source("wrong-number", "92.5", unit),
                                   source("longer-word", "92 " + unit + "Extra", unit)]))

        for indexed in (False, True):
            for present in (False, True):
                for key, unit, _ in cases:
                    sources = [source("baseline-" + str(n), str(n), unit) for n in range(70, 78)]
                    if present:
                        sources.append(source(key + "-target", "87 → 92", unit))
                    version = (memory.entry_record(self.conn, key) or {}).get("updated_at")
                    self.put(dict(self.task, id=key, jira_key=key, title="Trial", summary="Result",
                                  expected_updated_at=version, sources=sources))
                if indexed:
                    with memory.transaction(self.conn):
                        search_index.build(self.conn, memory)
                for key, unit, _ in cases:
                    for question in ("92 " + unit, key + " 92 " + unit, "Was it 92 " + unit + "?"):
                        with self.subTest(indexed=indexed, present=present, question=question):
                            cards = results(question)
                            if present:
                                card, = cards
                                target = source(key + "-target", "87 → 92", unit)
                                self.assertEqual((card["id"], card["measurements"][0]), (key, dict(
                                    target["measurements"][0], source_index=9, source={"reference": target["reference"]})))
                            elif question.startswith(key):
                                card, = cards
                                self.assertNotIn("measurement", card["query_match_reasons"])
                            else:
                                self.assertEqual(cards, [])
                self.assertEqual(results("RPCs")[0]["measurements"][0]["unit"], "completed RPCs")

    def test_shared_unit_prefix_keeps_the_requested_denominator(self):
        def citation(label, value, unit):
            row = {"metric": "Count", "value": value, "unit": unit, "sample": "Entire trial"}
            return {"reference": "test://report/" + label, "measurements": [row]}

        def results(question):
            return task_brief.brief(self.conn, SimpleNamespace(query=question, limit=5, max_chars=16000),
                                    memory, self.db)["results"]

        cases = (("EX-22", "92", "completed RPCs", "second", "92", "completed RPCs per second"),
                 ("EX-23", "17", "bytes", "packet", "17 bytes/packet.", "bytes/packet"),
                 ("EX-24", "31", "events", "minute", "31 events per minute", "items"))
        for mode in ("scan", "indexed", "older"):
            for present in (False, True):
                for key, n, numerator, denominator, value, unit in cases:
                    total = citation("total", n, numerator)
                    other_rate = citation("hourly", n + " " + numerator + " per hour", numerator + "/hour")
                    sources = [total, other_rate] * 4
                    if present:
                        sources.append(citation(key + "-rate", value, unit))
                    version = (memory.entry_record(self.conn, key) or {}).get("updated_at")
                    self.put(dict(self.task, id=key, jira_key=key, title="Trial", summary="Result",
                                  expected_updated_at=version, sources=sources))
                if mode != "scan":
                    with memory.transaction(self.conn):
                        search_index.build(self.conn, memory)
                        if mode == "older":
                            self.conn.execute("DELETE FROM " + search_index.ANNOTATIONS + " WHERE prefix = ?",
                                              (search_index.ANNOTATION_COMPLETE,))
                for key, n, numerator, denominator, value, unit in cases:
                    for separator in (" per ", "/", " / "):
                        query = n + " " + numerator + separator + denominator + "?"
                        for scoped in (False, True):
                            with self.subTest(mode=mode, present=present, query=query, scoped=scoped):
                                cards = results(key + " " + query if scoped else query)
                                if present:
                                    card, = cards
                                    row = card["measurements"][0]
                                    self.assertEqual((row["value"], row["unit"], row["source_index"], row["source"]),
                                                     (value, unit, 9, {"reference": "test://report/" + key + "-rate"}))
                                elif scoped:
                                    card, = cards
                                    self.assertNotIn("measurement", card["query_match_reasons"])
                                else:
                                    self.assertEqual(cards, [])
                    total, = results(n + " " + numerator)
                    self.assertEqual(total["measurements"][0]["source"]["reference"], "test://report/total")

    def test_written_rates_and_scaled_denominators_cannot_supply_totals_or_other_rates(self):
        def save(identity, field, text, value, unit):
            row = {"metric": "Count", "sample": "Entire experiment", "value": value, "unit": unit}
            row[field] = text
            self.put(dict(self.task, id=identity, jira_key=None, title="Trial", summary="Result",
                          sources=[{"reference": "test://" + identity, "measurements": [row]}]))

        save("total", "value", "92", "92", "errors")
        save("denominator", "value", "100", "100", "requests")
        save("wrong-scale", "value", "92", "92", "errors per 1000 requests")
        save("metric", "metric", "Efficiency at 24 completed RPCs per second", "50", "%")
        save("sample", "sample", "Efficiency at 25 completed RPCs per second", "50", "%")
        save("explicit", "value", "26 completed RPCs per second", "26", "completed RPCs")
        save("written-total", "metric", "Efficiency at 27 completed RPCs", "50", "%")
        for mode in ("scan", "indexed", "older", "dirty"):
            for positive in (False, True):
                version = (memory.entry_record(self.conn, "scaled") or {}).get("updated_at")
                declared = "errors per 100 requests"
                source = {"reference": "test://scaled", "measurements": [
                    {"metric": "Count", "value": "92" if positive else "71", "unit": declared, "sample": "560 per mode"}]}
                self.put(dict(self.task, id="scaled", jira_key="EX-22", title="Trial", summary="Result",
                              sources=[source], expected_updated_at=version))
                if mode != "scan":
                    with memory.transaction(self.conn):
                        search_index.build(self.conn, memory)
                        if mode == "older":
                            self.conn.execute("DELETE FROM " + search_index.ANNOTATIONS + " WHERE prefix = ?",
                                              (search_index.ANNOTATION_COMPLETE,))
                        elif mode == "dirty":
                            self.conn.execute("UPDATE metadata SET value = value WHERE key GLOB ?",
                                              (measurements.KEY_PREFIX + "*",))
                checks = [("92 errors per 100 requests?", ["scaled"] if positive else []),
                          ("92 errors per 1000 requests?", ["wrong-scale"]), ("92 errors", ["total"]),
                          ("100 requests", ["denominator"]), ("27 completed RPCs per second", [])]
                for n, owner in ((24, "metric"), (25, "sample"), (26, "explicit")):
                    checks.extend([(str(n) + " completed RPCs" + suffix, expected) for suffix, expected in
                                   ((" per second", [owner]), ("/second", [owner]), (" per request", []), ("", []))])
                for question, wanted in checks:
                    with self.subTest(mode=mode, positive=positive, question=question):
                        args = SimpleNamespace(query=question, limit=8, max_chars=16000)
                        cards = task_brief.brief(self.conn, args, memory, self.db)["results"]
                        self.assertEqual([(c["id"], c["measurements"][0]["source"]["reference"]) for c in cards],
                                         [(name, "test://" + name) for name in wanted])

    def test_structured_match_applies_the_entity_project_boost(self):
        memory.project_put(self.conn, {"id": "service", "name": "Service"})
        evidence = {"reference": "synthetic://trial", "measurements": [
            {"metric": "Bandwidth", "value": "57", "unit": "Mbps", "sample": "10 trials"}]}
        for identity in ("a", "z"):
            graph.put(self.conn, {"id": identity, "kind": "metric", "title": "Connectivity", "summary": "Trial",
                                  "sources": [evidence], "knowledge_state": "confirmed"}, "entity", memory)
        graph.put(self.conn, {"id": "scope", "kind": "informs", "from_ref": "entity:z", "to_ref": "project:service",
                              "description": "Local trial", "sources": [{"reference": "synthetic://scope"}],
                              "knowledge_state": "confirmed"}, "edge", memory)
        for word in ("connectivity", "bandwidth"):
            args = SimpleNamespace(query=word, project="service", limit=1, max_chars=4000)
            card, = task_brief.brief(self.conn, args, memory, self.db)["results"]
            self.assertEqual(card["ref"], "entity:z")
            self.assertIn("explicit_project_link", card["query_match_reasons"])
