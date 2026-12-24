from __future__ import annotations

import unittest

from src.apps.ai_usage_contracts import (
    plan_taskbar_drop,
    resolve_taskbar_pane_assignment,
)
from src.apps.codex_usage_ui import CodexUsageSettingsView


class _FakeVar:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value
        return None


class _FakePaneWidget:
    def __init__(self):
        self.configure_calls = []
        self.grid_calls = []
        self.grid_remove_calls = 0
        self.place_calls = []
        self.place_forget_calls = 0

    def configure(self, **kwargs):
        self.configure_calls.append(kwargs)

    def grid(self, **kwargs):
        self.grid_calls.append(kwargs)

    def grid_remove(self):
        self.grid_remove_calls += 1


    def place(self, **kwargs):
        self.place_calls.append(kwargs)

    def place_forget(self):
        self.place_forget_calls += 1

    def lift(self):
        pass

    def winfo_rooty(self):
        return 0

    def winfo_height(self):
        return 100


class ResolveTaskbarPaneAssignmentTest(unittest.TestCase):
    def test_left_priority_maps_first_two_to_left(self) -> None:
        assignment = resolve_taskbar_pane_assignment(
            ["a", "b", "c", "d", "e"], ["a", "b", "c", "d"], "left"
        )
        self.assertEqual(assignment["left"], ["a", "b"])
        self.assertEqual(assignment["right"], ["c", "d"])
        self.assertEqual(assignment["pool"], ["e"])

    def test_right_priority_swaps_panes(self) -> None:
        assignment = resolve_taskbar_pane_assignment(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "right"
        )
        self.assertEqual(assignment["right"], ["a", "b"])
        self.assertEqual(assignment["left"], ["c", "d"])
        self.assertEqual(assignment["pool"], [])

    def test_balanced_distribution_alternates_and_gives_odd_extra_to_priority_side(self) -> None:
        two = resolve_taskbar_pane_assignment(
            ["a", "b"], ["a", "b"], "left", "balanced"
        )
        self.assertEqual(two["left"], ["a"])
        self.assertEqual(two["right"], ["b"])

        three = resolve_taskbar_pane_assignment(
            ["a", "b", "c"], ["a", "b", "c"], "right", "balanced"
        )
        self.assertEqual(three["right"], ["a", "c"])
        self.assertEqual(three["left"], ["b"])

        four = resolve_taskbar_pane_assignment(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left", "balanced"
        )
        self.assertEqual(four["left"], ["a", "c"])
        self.assertEqual(four["right"], ["b", "d"])

    def test_unselected_profiles_fall_into_pool_in_order(self) -> None:
        assignment = resolve_taskbar_pane_assignment(
            ["a", "b", "c"], ["b"], "left"
        )
        self.assertEqual(assignment["left"], ["b"])
        self.assertEqual(assignment["right"], [])
        self.assertEqual(assignment["pool"], ["a", "c"])

    def test_selection_truncates_to_four(self) -> None:
        assignment = resolve_taskbar_pane_assignment(
            ["a", "b", "c", "d", "e"], ["a", "b", "c", "d", "e"], "left"
        )
        self.assertEqual(assignment["left"] + assignment["right"], ["a", "b", "c", "d"])
        self.assertEqual(assignment["pool"], ["e"])


class PlanTaskbarDropTest(unittest.TestCase):
    def test_move_to_other_open_row_preserves_every_other_card(self) -> None:
        for side, peer in (("left", "right"), ("right", "left")):
            for mode in ("balanced", "priority"):
                order = ["a", "b", "c"] if mode == "balanced" else ["a", "c", "b"]
                for dragged, remaining in (("c", "a"), ("a", "c")):
                    for row in (0, 1):
                        with self.subTest(side=side, mode=mode, dragged=dragged, row=row):
                            plan = plan_taskbar_drop(order + ["d"], order, side, dragged, peer, row,
                                                     distribution=mode)
                            self.assertEqual(plan["priority"], peer)
                            target = ["b"]
                            target.insert(row, dragged)
                            self.assertEqual(resolve_taskbar_pane_assignment(
                                plan["order"], plan["selected"], plan["priority"], mode
                            ), {side: [remaining], peer: target, "pool": ["d"]})

    def test_pool_insertion_and_removal_preserve_the_unmoved_slots(self) -> None:
        for mode in ("priority", "balanced"):
            for side, peer in (("left", "right"), ("right", "left")):
                with self.subTest(mode=mode, side=side):
                    order = ["a", "b", "c", "d"] if mode == "balanced" else ["a", "c", "b", "d"]
                    plan = plan_taskbar_drop(order, order, side, "c", "pool", 0, distribution=mode)
                    self.assertEqual(plan["priority"], peer)
                    self.assertEqual(resolve_taskbar_pane_assignment(
                        plan["order"], plan["selected"], plan["priority"], mode
                    ), {side: ["a"], peer: ["b", "d"], "pool": ["c"]})
        plan = plan_taskbar_drop(["a", "b", "c"], ["a", "b"], "left", "c", "right", 1,
                                 distribution="balanced")
        self.assertEqual(plan["priority"], "right")
        self.assertEqual(plan["selected"], ["b", "a", "c"])

    def test_occupied_card_exchange_never_changes_priority(self) -> None:
        for mode in ("balanced", "priority"):
            plan = plan_taskbar_drop(["a", "b", "c"], ["a", "b", "c"], "right",
                                     "a", "left", 0, target_profile_id="b" if mode == "balanced" else "c",
                                     distribution=mode)
            self.assertEqual(plan["priority"], "right")
            self.assertEqual(plan["selected"], ["b", "a", "c"] if mode == "balanced" else ["c", "b", "a"])

    def test_grouped_pair_follows_a_drop_into_the_empty_pane(self) -> None:
        for selected in (["a"], ["a", "b"]):
            for side, peer in (("left", "right"), ("right", "left")):
                plan = plan_taskbar_drop(["a", "b"], selected, side, "b", peer, 0)
                self.assertEqual(plan["priority"], peer)
                self.assertEqual(resolve_taskbar_pane_assignment(
                    plan["order"], plan["selected"], plan["priority"]
                ), {side: [], peer: ["b", "a"], "pool": []})

    def test_reorder_within_left_pane(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left", "b", "left", 0
        )
        self.assertEqual(plan["order"][:4], ["b", "a", "c", "d"])
        self.assertEqual(plan["selected"], ["b", "a", "c", "d"])

    def test_move_across_panes_left_priority(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left", "d", "left", 0
        )
        # "c" slides back to the right pane; selection stays within limits.
        self.assertEqual(plan["selected"], ["d", "a", "b", "c"])
        self.assertEqual(plan["order"][:4], ["d", "a", "b", "c"])

    def test_move_across_panes_right_priority(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "right", "c", "right", 0
        )
        self.assertEqual(plan["selected"], ["c", "a", "b", "d"])

    def test_balanced_drop_uses_alternating_slot_order(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b", "c", "d"],
            ["a", "b", "c", "d"],
            "left",
            "d",
            "right",
            0,
            distribution="balanced",
        )
        self.assertEqual(plan["selected"], ["a", "d", "b", "c"])
        assignment = resolve_taskbar_pane_assignment(
            plan["order"], plan["selected"], "left", "balanced"
        )
        self.assertEqual(assignment["left"], ["a", "b"])
        self.assertEqual(assignment["right"], ["d", "c"])

    def test_balanced_two_profile_drop_keeps_both_profiles_on_taskbar(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b"], ["a", "b"], "left", "b", "left", 0,
            distribution="balanced",
        )
        self.assertEqual(plan["selected"], ["b", "a"])
        assignment = resolve_taskbar_pane_assignment(
            plan["order"], plan["selected"], "left", "balanced"
        )
        self.assertEqual(assignment["left"], ["b"])
        self.assertEqual(assignment["right"], ["a"])

    def test_drop_into_pool_deselects(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b", "c"], ["a", "b"], "left", "b", "pool", 0
        )
        self.assertEqual(plan["selected"], ["a"])
        self.assertIn("b", plan["order"])
        self.assertGreater(plan["order"].index("b"), 0)

    def test_promote_from_pool_selects(self) -> None:
        plan = plan_taskbar_drop(
            ["a", "b", "c"], ["a"], "left", "c", "left", 1
        )
        self.assertEqual(plan["selected"], ["a", "c"])

    def test_full_selection_swaps_pool_profile_into_target_slot(self) -> None:
        plan = plan_taskbar_drop(["a", "b", "c", "d", "e"], ["a", "b", "c", "d"],
                                 "left", "e", "left", 0)
        self.assertEqual(plan["selected"], ["e", "b", "c", "d"])
        self.assertEqual(plan["order"], ["e", "b", "c", "d", "a"])

    def test_priority_pane_bottom_gap_aliases_to_peer_pane_top(self) -> None:
        # Linear-sequence semantics: left-bottom (position 2) and
        # right-top (position 0) address the same global index 2.
        left_plan = plan_taskbar_drop(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left", "c", "left", 2
        )
        right_plan = plan_taskbar_drop(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left", "c", "right", 0
        )
        self.assertEqual(left_plan, right_plan)
        self.assertEqual(left_plan["selected"], ["a", "b", "c", "d"])

    def test_selected_limit_mirrors_profile_limit(self) -> None:
        from src.apps.ai_usage_contracts import TASKBAR_SELECTED_LIMIT
        from src.apps.codex_usage_multi_monitor import TASKBAR_PROFILE_LIMIT

        self.assertEqual(int(TASKBAR_SELECTED_LIMIT), int(TASKBAR_PROFILE_LIMIT))

    def test_unknown_profile_rejects_drop(self) -> None:
        with self.assertRaises(ValueError):
            plan_taskbar_drop(["a"], ["a"], "left", "zzz", "left", 0)

    def test_gap_after_last_row_is_clamped(self) -> None:
        order = ["a", "b", "c"]
        plan = plan_taskbar_drop(order, order, "left", "c", "right", 10**100,
                                 distribution="balanced")
        self.assertEqual(plan["selected"], ["b", "a", "c"])


class ApplyPaneDropTest(unittest.TestCase):
    def _build_view(self, *, order, selected, priority="left"):
        view = CodexUsageSettingsView(root=None, codex_monitor=None)
        view._account_order = list(order)
        view._account_taskbar_selected_vars = {
            profile_id: _FakeVar(profile_id in set(selected)) for profile_id in order
        }
        view._taskbar_side_priority_var = _FakeVar(priority)
        view._autosave_calls = 0
        view._remount_calls = 0

        def _autosave_now():
            view._autosave_calls += 1
            return True

        def _remount():
            view._remount_calls += 1
            return None

        view._autosave_now = _autosave_now  # type: ignore[method-assign]
        view._remount = _remount  # type: ignore[method-assign]
        return view

    def test_priority_only_move_is_saved_once(self) -> None:
        for mode in ("balanced", "priority"):
            view = self._build_view(order=["a", "b"], selected=["a"])
            view._taskbar_pane_distribution_var = _FakeVar(mode)
            self.assertTrue(view._apply_pane_drop("a", "right", 0))
            self.assertEqual(view._pane_ui_state(), (["a", "b"], ["a"], "right", mode))
            self.assertEqual(view._autosave_calls, 1)
            self.assertTrue(view._apply_pane_drop("a", "right", 0))
            self.assertEqual(view._autosave_calls, 1)

    def _saving_view(self):
        from unittest.mock import Mock

        monitor = Mock()
        monitor.get_settings_snapshot.return_value = {
            "default_account_id": "a", "profiles": [{"id": key} for key in "abc"],
        }
        monitor.update_settings.return_value = (True, None)
        view = CodexUsageSettingsView(root=None, codex_monitor=monitor)
        view._win = Mock()
        view._enabled_var = view._taskbar_overlay_var = _FakeVar(True)
        view._taskbar_side_priority_var = _FakeVar("left")
        view._taskbar_pane_distribution_var = _FakeVar("balanced")
        view._interval_var, view._tooltip_var = _FakeVar("10"), _FakeVar("7")
        view._account_order = list("abc")
        view._account_taskbar_selected_vars = {key: _FakeVar(True) for key in "abc"}
        return view, monitor

    def test_explicit_reorder_retains_default_through_busy_retry_only(self) -> None:
        view, monitor = self._saving_view()
        monitor.update_settings.side_effect = [(False, "profile_refresh_busy"), (True, None), (True, None)]
        view._on_move_account("b", -1)
        view._win.after.assert_called_once()
        retry = view._win.after.call_args.args[1]
        self.assertTrue(retry())
        for call in monitor.update_settings.call_args_list:
            self.assertEqual(call.args[0]["profile_order"], list("bac"))
            self.assertEqual(call.args[0]["default_account_id"], "b")
        # A later drag must preserve the current default from the manager.
        monitor.get_settings_snapshot.return_value["default_account_id"] = "c"
        self.assertTrue(view._apply_pane_drop("c", "right", 1))
        self.assertEqual(monitor.update_settings.call_args.args[0]["default_account_id"], "c")

    def test_busy_drop_keeps_only_the_previous_edit_for_retry(self) -> None:
        view, monitor = self._saving_view()
        busy = (False, "profile_refresh_busy")
        monitor.update_settings.side_effect = [busy, busy, (True, None), busy]
        view._win.after.side_effect = ["move", "retry", "drop"]
        view._on_move_account("b", -1)
        self.assertFalse(view._apply_pane_drop("c", "right", 1))
        self.assertEqual(view._autosave_after_id, "retry")
        self.assertTrue(view._win.after.call_args.args[1]())
        payload = monitor.update_settings.call_args.args[0]
        self.assertEqual(payload["profile_order"], list("bac"))
        self.assertEqual(payload["taskbar_side_priority"], "left")
        self.assertEqual(payload["default_account_id"], "b")
        self.assertFalse(view._apply_pane_drop("c", "right", 1))
        self.assertIsNone(view._autosave_after_id)

    def test_failed_reorder_does_not_override_a_later_default(self) -> None:
        view, monitor = self._saving_view()
        monitor.update_settings.side_effect = [(False, "settings_save_failed"), (True, None)]
        view._on_move_account("b", -1)
        monitor.get_settings_snapshot.return_value["default_account_id"] = "c"
        self.assertTrue(view._save_settings())
        self.assertEqual(monitor.update_settings.call_args.args[0]["default_account_id"], "c")

    def test_missing_settings_aborts_drop_then_retry_preserves_default(self) -> None:
        view, monitor = self._saving_view()
        settings = monitor.get_settings_snapshot.return_value
        monitor.get_settings_snapshot.side_effect = [RuntimeError("unavailable"), settings]
        self.assertFalse(view._apply_pane_drop("c", "right", 1))
        monitor.update_settings.assert_not_called()
        self.assertEqual(view._pane_ui_state(), (list("abc"), list("abc"), "left", "balanced"))
        self.assertTrue(view._apply_pane_drop("c", "right", 1))
        monitor.update_settings.assert_called_once()
        payload = monitor.update_settings.call_args.args[0]
        self.assertEqual(payload["default_account_id"], "a")
        self.assertEqual(payload["taskbar_side_priority"], "right")
        self.assertEqual(payload["profile_order"], list("bac"))

    def test_save_error_restores_priority_order_and_pool(self) -> None:
        for raises in (False, True):
            view = self._build_view(order=["a", "b", "c"], selected=["a", "b"])
            view._taskbar_pane_distribution_var = _FakeVar("balanced")
            original = view._pane_ui_state()
            calls = []

            def save():
                calls.append(view._pane_ui_state())
                if raises:
                    raise RuntimeError("save failed")
                return False

            view._autosave_now = save
            if raises:
                with self.assertRaisesRegex(RuntimeError, "save failed"):
                    view._apply_pane_drop("c", "right", 1)
            else:
                self.assertFalse(view._apply_pane_drop("c", "right", 1))
            self.assertEqual(calls, [(["b", "a", "c"], ["b", "a", "c"], "right", "balanced")])
            self.assertEqual(view._pane_ui_state(), original)

    def test_drop_reorders_and_persists_selection(self) -> None:
        view = self._build_view(order=["a", "b", "c"], selected=["a", "b"])
        view._apply_pane_drop("b", "left", 0)
        self.assertEqual(view._account_order[:2], ["b", "a"])
        self.assertTrue(view._account_taskbar_selected_vars["b"].get())
        self.assertEqual(view._autosave_calls, 1)
        # Box re-rendering is owned by the save path
        # (_pane_assignment_rendered_stale), not by the drop handler.
        self.assertEqual(view._remount_calls, 0)

    def test_drop_into_pool_clears_selection_flag(self) -> None:
        view = self._build_view(order=["a", "b", "c"], selected=["a", "b"])
        view._apply_pane_drop("b", "pool", 0)
        self.assertFalse(view._account_taskbar_selected_vars["b"].get())
        self.assertTrue(view._account_taskbar_selected_vars["a"].get())
        self.assertEqual(view._autosave_calls, 1)
        self.assertEqual(view._remount_calls, 0)

    def test_stale_assignment_detects_priority_flip(self) -> None:
        view = self._build_view(
            order=["a", "b", "c", "d"],
            selected=["a", "b", "c", "d"],
            priority="left",
        )
        view._rendered_side_priority = "left"
        view._rendered_pane_assignment = resolve_taskbar_pane_assignment(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left"
        )
        view._pane_lists = {"left": object(), "right": object(), "pool": object()}
        self.assertFalse(view._pane_assignment_rendered_stale())
        view._taskbar_side_priority_var.set("right")
        self.assertTrue(view._pane_assignment_rendered_stale())

    def test_stale_assignment_detects_distribution_flip(self) -> None:
        view = self._build_view(
            order=["a", "b", "c", "d"],
            selected=["a", "b", "c", "d"],
            priority="left",
        )
        view._rendered_side_priority = "left"
        view._rendered_pane_distribution = "priority"
        view._rendered_pane_assignment = resolve_taskbar_pane_assignment(
            ["a", "b", "c", "d"], ["a", "b", "c", "d"], "left"
        )
        view._pane_lists = {"left": object(), "right": object(), "pool": object()}
        view._taskbar_pane_distribution_var = _FakeVar("balanced")
        self.assertTrue(view._pane_assignment_rendered_stale())


class PaneDragFeedbackTest(unittest.TestCase):
    def _build_view(self, target):
        view = CodexUsageSettingsView(root=None, codex_monitor=None)
        profile_ids = [f"profile-{index}" for index in range(8)]
        view._profile_deletions_inflight = set()
        view._profile_actions_inflight = set()
        view._drag_state = {"id": profile_ids[0], "target": None, "index": 0}
        view._pane_boxes = {
            side: _FakePaneWidget() for side in ("left", "right", "pool")
        }
        view._pane_lists = {
            side: _FakePaneWidget() for side in ("left", "right", "pool")
        }
        view._drop_indicators = {
            side: _FakePaneWidget() for side in ("left", "right", "pool")
        }
        view._pane_card_widgets = {
            profile_id: _FakePaneWidget() for profile_id in profile_ids
        }
        view._rendered_pane_assignment = {
            "left": [],
            "right": [],
            "pool": profile_ids,
        }
        view._pane_drop_target_at = lambda *_args: target[0]
        return view, profile_ids

    def test_repeated_motion_in_same_slot_does_not_reflow_eight_profiles(self) -> None:
        target = [("pool", 2)]
        view, profile_ids = self._build_view(target)
        event = type("Event", (), {"x_root": 10, "y_root": 20})()

        view._on_pane_drag_motion(event)
        box_configure_counts = {
            side: len(box.configure_calls)
            for side, box in view._pane_boxes.items()
        }

        for _ in range(99):
            view._on_pane_drag_motion(event)

        self.assertEqual(
            {side: len(box.configure_calls) for side, box in view._pane_boxes.items()},
            box_configure_counts,
        )

        self.assertEqual(view._drag_state["target"], "pool")
        self.assertEqual(view._drag_state["index"], 2)
        self.assertEqual(
            [len(view._pane_card_widgets[item].grid_calls) for item in profile_ids[1:]],
            [0] * 7,
        )
        self.assertEqual(len(view._drop_indicators["pool"].place_calls), 1)

        target[0] = ("pool", 3)
        view._on_pane_drag_motion(event)

        self.assertEqual(view._drag_state["index"], 3)
        self.assertEqual(
            [len(view._pane_card_widgets[item].grid_calls) for item in profile_ids[1:]],
            [0] * 7,
        )
        self.assertEqual(len(view._drop_indicators["pool"].place_calls), 2)

        target[0] = ("left", 0)
        view._on_pane_drag_motion(event)

        self.assertEqual(view._drag_state["target"], "left")
        self.assertEqual(view._drag_state["index"], 0)
        self.assertEqual(len(view._drop_indicators["left"].place_calls), 1)
        self.assertEqual(view._drop_indicators["pool"].place_forget_calls, 2)

    def test_repeated_motion_outside_panes_clears_feedback_once(self) -> None:
        target = [("pool", 2)]
        view, _profile_ids = self._build_view(target)
        event = type("Event", (), {"x_root": 10, "y_root": 20})()
        view._on_pane_drag_motion(event)

        target[0] = None
        for _ in range(100):
            view._on_pane_drag_motion(event)

        self.assertIsNone(view._drag_state["target"])
        self.assertEqual(view._drop_indicators["pool"].place_forget_calls, 1)
        self.assertEqual(
            [widget.place_forget_calls for widget in view._drop_indicators.values()],
            [0, 0, 1],
        )

    def test_inflight_transition_clears_target_highlight_once(self) -> None:
        target = [("left", 0)]
        view, _profile_ids = self._build_view(target)
        event = type("Event", (), {"x_root": 10, "y_root": 20})()
        view._on_pane_drag_motion(event)
        self.assertEqual(
            view._pane_boxes["left"].configure_calls[-1],
            {"highlightbackground": "#2563EB"},
        )

        view._profile_actions_inflight.add("profile-1")
        view._on_pane_drag_motion(event)
        self.assertIsNone(view._drag_state["target"])
        self.assertEqual(
            view._pane_boxes["left"].configure_calls[-1],
            {"highlightbackground": "#E5E7EB"},
        )
        box_call_counts = {
            side: len(box.configure_calls)
            for side, box in view._pane_boxes.items()
        }
        indicator_remove_counts = {
            side: indicator.grid_remove_calls
            for side, indicator in view._drop_indicators.items()
        }

        for _ in range(100):
            view._on_pane_drag_motion(event)

        self.assertEqual(
            {side: len(box.configure_calls) for side, box in view._pane_boxes.items()},
            box_call_counts,
        )
        self.assertEqual(
            {side: indicator.grid_remove_calls for side, indicator in view._drop_indicators.items()},
            indicator_remove_counts,
        )


class ExactPaneSwapRegressionTest(unittest.TestCase):
    def test_each_occupied_slot_exchanges_only_the_two_identities(self):
        original = ["a", "b", "c", "d", "e", "f"]
        for priority in ("left", "right"):
            assignment = resolve_taskbar_pane_assignment(original, original[:4], priority)
            for dragged in original:
                for side in ("left", "right"):
                    for target in assignment[side]:
                        with self.subTest(priority=priority, dragged=dragged, target=target):
                            plan = plan_taskbar_drop(original, original[:4], priority, dragged,
                                                     side, 0, target_profile_id=target)
                            expected = list(original)
                            source_index, target_index = expected.index(dragged), expected.index(target)
                            expected[source_index], expected[target_index] = target, dragged
                            self.assertEqual(plan["order"], expected)
                            self.assertEqual(plan["selected"], expected[:4])
                            self.assertEqual(original, ["a", "b", "c", "d", "e", "f"])

    def test_full_gap_drop_stays_in_the_requested_pane(self):
        order = ["a", "b", "c", "d", "e"]
        for priority in ("left", "right"):
            for side in ("left", "right"):
                for index in (-10, 0, 1, 2, 99):
                    plan = plan_taskbar_drop(order, order[:4], priority, "e", side, index)
                    resolved = resolve_taskbar_pane_assignment(plan["order"], plan["selected"], priority)
                    self.assertIn("e", resolved[side])
                    self.assertEqual(len(plan["selected"]), 4)
                    self.assertEqual(set(plan["order"]), set(order))

    def test_invalid_explicit_slot_is_rejected(self):
        with self.assertRaises(ValueError):
            plan_taskbar_drop(["a", "b", "c"], ["a", "b"], "left", "c", "right", 0,
                              target_profile_id="a")

    def test_failed_save_rolls_back_order_and_flags(self):
        view = ApplyPaneDropTest()._build_view(order=["a", "b", "c", "d", "e"], selected=["a", "b", "c", "d"])
        view._autosave_now = lambda: False
        self.assertFalse(view._apply_pane_drop("e", "left", 0, target_profile_id="a"))
        self.assertEqual(view._pane_ui_state()[:2], (["a", "b", "c", "d", "e"], ["a", "b", "c", "d"]))

    def test_self_drop_is_a_noop_without_a_save(self):
        view = ApplyPaneDropTest()._build_view(order=["a", "b", "c"], selected=["a", "b"])
        self.assertTrue(view._apply_pane_drop("a", "left", 0, target_profile_id="a"))
        self.assertEqual(view._autosave_calls, 0)

    def test_release_uses_final_coordinates(self):
        from unittest.mock import Mock
        target = [("left", 0)]
        view, ids = PaneDragFeedbackTest()._build_view(target)
        event = type("Event", (), {"x_root": 10, "y_root": 20})()
        view._on_pane_drag_motion(event)
        target[0] = ("right", 1)
        view._apply_pane_drop = Mock()
        view._on_pane_drag_release(event)
        view._apply_pane_drop.assert_called_once_with(ids[0], "right", 1, target_profile_id=None)
        self.assertIsNone(view._drag_state)


if __name__ == "__main__":
    unittest.main()
