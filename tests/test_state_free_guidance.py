"""Exercise the real Lotse YAML adapter without a guidance state field."""

import unittest
from pathlib import Path
from unittest.mock import patch

from lotse.integrations.guidance_widgets.backend import FeedbackConflict, GuidanceWidgetBackend
from lotse.integrations.guidance_widgets.contracts import (
    FeedbackRequest,
    RecoveryRequest,
    StateSnapshot,
)


CONFIG = Path(__file__).resolve().parents[2] / "guidance-demo" / "config" / "lotse"


class StateFreeGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.backend = GuidanceWidgetBackend(
            CONFIG / "strategy_configs", CONFIG / "state_vector"
        )

    def test_all_playground_presets_load_without_state(self):
        for widget_id in (
            "single-slider", "range-slider", "input-text", "radio-group",
            "checkbox-group", "single-select", "multi-select",
        ):
            with self.subTest(widget=widget_id):
                preset = self.backend.get_playground_preset(widget_id)
                self.assertNotIn("    state:", preset["documents"][preset["entrypoint"]])
                session = self.backend.create_playground_session(
                    widget_id, preset["entrypoint"], preset["documents"]
                )
                self.assertTrue(session.startswith("playground-"))

    def test_suggestion_feedback_and_recovery_do_not_need_state(self):
        preset = self.backend.get_playground_preset("single-select")
        session = self.backend.create_playground_session(
            "single-select", preset["entrypoint"], preset["documents"]
        )
        values = ["New York", "London", "Paris", "London", "Mumbai", "London"]
        snapshot = StateSnapshot.parse_obj({
            "widgets": [{
                "widgetId": "single-select", "widgetType": "single-select",
                "mode": "interaction", "sampleIntervalMs": 1000,
                "data": [{
                    "value": value, "timestamp": "2026-01-01T00:00:00Z",
                    "source": "initial" if index == 0 else "user",
                    "kind": "baseline" if index == 0 else "interaction",
                } for index, value in enumerate(values)],
            }],
            "interactionSequence": [{
                "sequence": index, "widgetId": "single-select", "recordIndex": index,
            } for index in range(1, len(values))],
        })
        self.backend.replace_state(session, snapshot)
        result = self.backend.get_guidance(session)
        self.assertEqual(len(result.sets), 1)
        guidance_set = result.sets[0]
        candidate = guidance_set.candidates[0]
        self.assertNotIn("state", guidance_set.dict(by_alias=True))
        self.assertNotIn("state", candidate.dict(by_alias=True))
        self.assertEqual(guidance_set.set_id, f"{guidance_set.strategy_id}:{guidance_set.guidance_topic_id}")
        focus = next(action for action in candidate.actions if action.kind == "common.focus-values")
        self.assertEqual(focus.values, ["London", "Mumbai"])

        self.backend.submit_feedback(session, FeedbackRequest(
            eventId="feedback-1", candidateId=candidate.candidate_id,
            basedOnStateRevision=1, response="snooze", requestedLevel="adapt",
        ))
        recovered = self.backend.prepare_recovery(session, RecoveryRequest(
            candidateId=candidate.candidate_id, basedOnStateRevision=1,
        ))
        self.assertEqual(recovered.sets[0].candidates[0].candidate_id, candidate.candidate_id)
        self.assertNotIn("state", recovered.sets[0].dict(by_alias=True))
        empty = self.backend.replace_state(session, StateSnapshot(widgets=[]))
        with self.assertRaisesRegex(FeedbackConflict, "original widget"):
            self.backend.prepare_recovery(session, RecoveryRequest(
                candidateId=candidate.candidate_id, basedOnStateRevision=empty.revision,
            ))

    def test_old_yaml_state_is_accepted_and_ignored(self):
        preset = self.backend.get_playground_preset("single-select")
        strategy = preset["entrypoint"]
        preset["documents"][strategy] = preset["documents"][strategy].replace(
            "    level: 1", "    state: problem\n    level: 1"
        )
        session = self.backend.create_playground_session(
            "single-select", strategy, preset["documents"]
        )
        self.assertTrue(session.startswith("playground-"))

    def test_checkbox_timer_uses_only_the_run_start_time(self):
        session = "checkbox-page"
        start = 1000
        state = self.backend.replace_state(session, StateSnapshot(
            applicationContext={"startTime": start}, widgets=[], interactionSequence=[],
        ))

        def candidates_at(now):
            with patch("time.time", return_value=now):
                result = self.backend.get_guidance(session)
            self.assertEqual(result.based_on_state_revision, state.revision)
            return [candidate for group in result.sets for candidate in group.candidates]

        self.assertEqual(candidates_at(start + 9.9), [])
        candidates = candidates_at(start + 10)
        self.assertEqual(
            [item.actions[0].target["value"] for item in candidates],
            [["Lamb"], ["Pork"], ["Chicken"], ["Beef"]],
        )
        candidate = candidates[1]
        self.assertEqual(candidate.summary.title, "Review Pork")
        self.assertEqual(candidate.actions[0].target_widget_id, "checkbox-group")
        self.assertEqual(candidates_at(start + 12)[1].candidate_id, candidate.candidate_id)
        with patch("time.time", return_value=start + 13):
            self.backend.submit_feedback(session, FeedbackRequest(
                eventId="later", candidateId=candidate.candidate_id,
                basedOnStateRevision=state.revision, response="snooze", requestedLevel="adapt",
            ))
        self.assertEqual(candidates_at(start + 22.9), [])
        reminder = candidates_at(start + 23)[1]
        self.assertNotEqual(reminder.suggestion_id, candidate.suggestion_id)
        # A late revoke for the snoozed issuance cannot affect the new one.
        current = self.backend.revoke(session, candidate.suggestion_id)
        self.assertEqual(current.sets[0].candidates[1].candidate_id, reminder.candidate_id)
        with patch("time.time", return_value=start + 24):
            self.backend.submit_feedback(session, FeedbackRequest(
                eventId="done", candidateId=reminder.candidate_id,
                basedOnStateRevision=state.revision, response="accept", requestedLevel="adapt",
            ))
        self.assertEqual(self.backend.revoke(session, reminder.suggestion_id).withdrawn_suggestion_ids, [])
        self.assertEqual(candidates_at(start + 60), [])
        self.backend.prepare_recovery(session, RecoveryRequest(
            candidateId=reminder.candidate_id, basedOnStateRevision=state.revision,
        ))
        changed = self.backend.replace_state(session, StateSnapshot(
            applicationContext={"startTime": start + 60}, widgets=[], interactionSequence=[],
        ))
        with self.assertRaises(FeedbackConflict):
            self.backend.prepare_recovery(session, RecoveryRequest(
                candidateId=reminder.candidate_id, basedOnStateRevision=changed.revision,
            ))

    def test_revoke_removes_one_issuance_and_rejects_stale_feedback(self):
        for trigger in ("developer", "poll", "late accept"):
            with self.subTest(trigger=trigger), patch("time.time", return_value=1010):
                state = self.backend.replace_state(trigger, StateSnapshot(
                    applicationContext={"startTime": 1000}, widgets=[], interactionSequence=[],
                ))
                group, = self.backend.get_guidance(trigger).sets
                candidate = group.candidates[0]
                self.assertEqual(len(group.candidates), 4)
                self.assertEqual({item.suggestion_id for item in group.candidates}, {candidate.suggestion_id})
                feedback = FeedbackRequest(eventId="late", candidateId=candidate.candidate_id,
                    basedOnStateRevision=state.revision, response="accept", requestedLevel="adapt")
                with patch("time.time", return_value=1040):
                    if trigger == "developer":
                        result = self.backend.revoke(trigger, candidate.suggestion_id)
                    elif trigger == "poll":
                        result = self.backend.get_guidance(trigger)
                    else:
                        with self.assertRaises(FeedbackConflict):
                            self.backend.submit_feedback(trigger, feedback)
                        result = self.backend.get_guidance(trigger)
                    self.assertEqual(result.sets, [])
                    if trigger != "late accept":
                        self.assertEqual(result.withdrawn_suggestion_ids, [candidate.suggestion_id])
                    with self.assertRaises(FeedbackConflict):
                        self.backend.submit_feedback(trigger, feedback)
                    self.assertEqual(self.backend.revoke(trigger, candidate.suggestion_id).sets, [])
                    self.assertEqual(self.backend.get_guidance(trigger).sets, [])

    def test_checkbox_run_applies_the_edited_delay_and_level(self):
        preset = self.backend.get_playground_preset("checkbox-group")
        path = preset["entrypoint"]
        strategy = preset["documents"][path].replace("wait_seconds: 10", "wait_seconds: 5")
        for level, expected in [(1, ["Lamb", "Pork", "Chicken", "Beef"]), (2, ["Lamb", "Pork", "Chicken"]), (3, ["Lamb"])]:
            start = 1000 + level * 20
            preset["documents"][path] = strategy.replace("level: 1", f"level: {level}")
            session = self.backend.create_playground_session("checkbox-group", path, preset["documents"])
            self.backend.replace_state(session, StateSnapshot(
                applicationContext={"startTime": start}, widgets=[], interactionSequence=[],
            ))
            with patch("time.time", return_value=start + 4.9):
                self.assertEqual(self.backend.get_guidance(session).sets, [])
            with patch("time.time", return_value=start + 5):
                guidance_set, = self.backend.get_guidance(session).sets
            self.assertEqual(guidance_set.effective_level, level)
            self.assertEqual([item.actions[0].target["value"][0] for item in guidance_set.candidates], expected)

    def test_unified_content_target_contract_maps_value_explanation_priority_and_custom_metadata(self):
        preset = self.backend.get_playground_preset("checkbox-group")
        preset["documents"]["actions/consider_option.yaml"] = """type: action
metadata:
  action_id: consider-option
is_applicable:
  args: [ctx, delta]
  load: return True
generate_suggestion_content:
  args: [ctx]
  load: |
    return (
      {
        "level": 2,
        "action": "focus",
        "content": [
          {"value": "Pork", "explanation": "Mid priority option.", "priority": 2, "category": "meat"},
          {"value": "Lamb", "explanation": "Highest priority option.", "priority": 5, "category": "meat"},
        ],
      },
      "Review options",
      "Select an option.",
    )
"""
        session = self.backend.create_playground_session(
            "checkbox-group", preset["entrypoint"], preset["documents"]
        )
        self.backend.replace_state(session, StateSnapshot(
            applicationContext={"startTime": 1000}, widgets=[], interactionSequence=[],
        ))
        guidance_set, = self.backend.get_guidance(session).sets
        self.assertEqual(guidance_set.effective_level, 2)
        self.assertEqual(guidance_set.enabled_action_kinds, ["common.focus-values"])
        self.assertEqual([c.actions[0].values for c in guidance_set.candidates], [["Lamb"], ["Pork"]])
        self.assertEqual(guidance_set.candidates[0].summary.message, "Highest priority option.")
        self.assertEqual(guidance_set.candidates[0].evidence, {"category": "meat"})


if __name__ == "__main__":
    unittest.main()
