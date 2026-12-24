import copy
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from scripts.qa_ai_usage_native_visual import build_scenario_fixture, SyntheticAiUsageManager, _walk_widgets
from src.apps.ai_usage_ui import AIUsageSettingsView
from src.apps.profile_controls import PROFILE_MENU_GLYPH, ProfileActionBinding


def make_manager(count):
    fixture = build_scenario_fixture("ten-mixed-profiles-150")
    for name in ("settings", "runtime"):
        original = fixture[name]["profiles"]
        result = []
        for index in range(count):
            profile = copy.deepcopy(original[index % len(original)])
            profile.update(id=f"profile_{index:032x}", label=f"Profile {index}", taskbar_selected=index < 4)
            result.append(profile)
        fixture[name]["profiles"] = result
    return SyntheticAiUsageManager(fixture)


class ActionBindingTest(unittest.TestCase):
    def test_inactive_profile_state_is_applied_on_selection(self):
        binding = ProfileActionBinding()
        binding.state(["disabled"])
        button = Mock()
        binding.attach(button)
        button.configure.assert_called_once_with(state="disabled")
        binding.detach()
        binding.state(["!disabled"])
        button.configure.assert_called_once()
        next_button = Mock()
        binding.attach(next_button)
        next_button.configure.assert_called_once_with(state="normal")


class ProfileBoardNativeTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.geometry("1100x800+80+80")
        self.errors = []
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.view = AIUsageSettingsView(self.root, make_manager(6))
        self.view.mount(self.root)
        self.view._stop_runtime_refresh()
        self.root.update_idletasks()

    def tearDown(self):
        self.view._stop_runtime_refresh()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def test_profile_count_does_not_multiply_native_widgets(self):
        initial = len(_walk_widgets(self.root))
        self.view._codex = make_manager(30)
        self.view.mount(self.root)
        self.view._stop_runtime_refresh()
        self.root.update_idletasks()
        self.assertEqual(len(self.view._pane_card_widgets), 30)
        self.assertEqual(len(_walk_widgets(self.root)), initial)
        self.assertEqual(len({card.winfo_id() for card in self.view._pane_card_widgets.values()}), 1)

    def test_card_menu_targets_its_profile_without_mutating_other_profiles(self):
        first, second = self.view._account_order[:2]
        card_menu = self.view._profile_menu
        # Created on first use, and then shared by every card.
        self.assertIsNone(card_menu.menu)
        self.assertTrue(card_menu.bind_to(second))
        menu = card_menu.menu
        self.assertEqual(
            str(menu.entrycget(card_menu.indexes["enabled"], "variable")),
            str(self.view._account_enabled_vars[second]),
        )
        self.assertEqual(
            str(card_menu.provider_menu.entrycget(0, "variable")),
            str(self.view._account_provider_vars[second]),
        )
        self.view._on_account_query = Mock()
        menu.invoke(card_menu.indexes["query"])
        self.view._on_account_query.assert_called_once_with(second)
        self.view._schedule_autosave = Mock()
        menu.invoke(card_menu.indexes["enabled"])
        self.assertFalse(self.view._account_enabled_vars[second].get())
        self.assertTrue(self.view._account_enabled_vars[first].get())
        self.view._schedule_autosave.assert_called()

        self.assertTrue(card_menu.bind_to(first))
        self.assertIs(card_menu.menu, menu)
        self.assertEqual(
            str(menu.entrycget(card_menu.indexes["enabled"], "variable")),
            str(self.view._account_enabled_vars[first]),
        )

    def test_card_menu_entries_follow_each_profile_action_state(self):
        first, second = self.view._account_order[:2]
        # Pin both states; the synthetic runtime decides them otherwise.
        self.view._account_login_buttons[second].state(["disabled"])
        self.view._account_login_buttons[first].state(["!disabled"])
        card_menu = self.view._profile_menu
        card_menu.bind_to(second)
        menu = card_menu.menu
        self.assertEqual(str(menu.entrycget(card_menu.indexes["login"], "state")), "disabled")
        self.assertEqual(str(menu.entrycget(card_menu.indexes["delete"], "state")), "normal")
        card_menu.bind_to(first)
        # The first profile cannot move further up, but can move down.
        self.assertEqual(str(menu.entrycget(card_menu.indexes["up"], "state")), "disabled")
        self.assertEqual(str(menu.entrycget(card_menu.indexes["down"], "state")), "normal")
        self.assertEqual(str(menu.entrycget(card_menu.indexes["login"], "state")), "normal")

    def test_card_menu_api_credit_entry_follows_its_action_state_and_routes(self):
        first, second = self.view._account_order[:2]
        self.view._account_api_credit_login_buttons[second].state(["disabled"])
        self.view._account_api_credit_login_buttons[first].state(["!disabled"])
        card_menu = self.view._profile_menu
        card_menu.bind_to(second)
        menu = card_menu.menu
        index = card_menu.indexes["api_credit_login"]
        self.assertEqual(menu.entrycget(index, "label"), "API 크레딧 연결")
        self.assertEqual(str(menu.entrycget(index, "state")), "disabled")
        card_menu.bind_to(first)
        self.assertEqual(str(menu.entrycget(index, "state")), "normal")
        self.view._on_account_api_credit_login = Mock()
        menu.invoke(index)
        self.view._on_account_api_credit_login.assert_called_once_with(first)

    def test_selection_highlight_and_keyboard_navigation_without_inspector(self):
        first, second, third = self.view._account_order[:3]
        self.assertTrue(self.view._select_profile(second))
        self.assertTrue(self.view._pane_card_widgets[second].selected)
        self.assertFalse(self.view._pane_card_widgets[first].selected)
        self.view._profile_board._keyboard_select(1)
        self.assertEqual(self.view._active_account_id, third)
        self.assertTrue(self.view._pane_card_widgets[third].selected)
        self.assertFalse(self.view._pane_card_widgets[second].selected)

    def test_menu_glyph_right_click_and_menu_key_open_the_shared_menu(self):
        first, second = self.view._account_order[:2]
        board = self.view._profile_board
        region = self.view._pane_card_widgets[second]
        self.assertTrue(board.canvas.tag_bind(region.tag, "<ButtonRelease-3>"))
        glyphs = [item for item in board.canvas.find_withtag(region.tag)
                  if board.canvas.type(item) == "text"
                  and board.canvas.itemcget(item, "text") == PROFILE_MENU_GLYPH]
        self.assertEqual(len(glyphs), 1)
        self.assertTrue(board.canvas.tag_bind(glyphs[0], "<ButtonRelease-1>"))

        opened = []
        self.view._profile_menu.open = lambda pid, x, y: opened.append((pid, x, y)) or True
        self.assertEqual(
            self.view._open_profile_menu(second, SimpleNamespace(x_root=10, y_root=20)),
            "break",
        )
        self.assertEqual(opened[-1], (second, 10, 20))
        self.assertEqual(self.view._active_account_id, second)
        self.view._select_profile(first)
        self.view._open_profile_menu_for_selection()
        self.assertEqual(opened[-1][0], first)
        self.assertTrue(board.canvas.bind("<Shift-F10>"))
        self.assertTrue(board.canvas.bind("<App>"))

    def test_provider_marks_are_card_canvas_items_left_of_the_title(self):
        board = self.view._profile_board
        canvas = board.canvas
        widgets = len(_walk_widgets(self.root))
        for profile_id in self.view._account_order:
            region = self.view._pane_card_widgets[profile_id]
            items = self.view._account_provider_marks[profile_id]
            self.assertTrue(items)
            self.assertTrue(all(region.tag in canvas.gettags(item) for item in items))
            # Pressing the mark starts selection/drag like the title does.
            self.assertTrue(all(canvas.tag_bind(item, "<ButtonPress-1>") for item in items))

        def assert_mark_left_of_title(profile_id):
            region = self.view._pane_card_widgets[profile_id]
            title = canvas.bbox(region.detail._top_lines[0].item)
            mark = canvas.bbox(*self.view._account_provider_marks[profile_id])
            self.assertLessEqual(mark[2], title[0])
            self.assertGreaterEqual(mark[0], region.x)
            # On the title's first line.
            self.assertGreater(mark[3], title[1])
            self.assertLess(mark[1], title[1] + 20)

        first, second = self.view._account_order[:2]
        for width in (1100, 700, 1100):
            board.width = width
            board.layout()
            self.root.update_idletasks()
            assert_mark_left_of_title(first)
            assert_mark_left_of_title(second)

        # A provider change swaps only this card's mark, where the card is now.
        self.view._schedule_autosave = Mock()
        old = list(self.view._account_provider_marks[first])
        second_items = list(self.view._account_provider_marks[second])
        self.view._account_provider_vars[first].set("claude")
        self.assertTrue(all(canvas.type(item) is None for item in old))
        new = self.view._account_provider_marks[first]
        self.assertEqual([canvas.itemcget(item, "fill") for item in new], ["#d97757"])
        self.assertEqual(self.view._account_provider_marks[second], second_items)
        assert_mark_left_of_title(first)
        self.assertEqual(len(_walk_widgets(self.root)), widgets)

    def test_refresh_relayouts_only_the_changed_profile(self):
        first, second = self.view._account_order[:2]
        from unittest.mock import patch
        first_detail = self.view._account_detail_canvases[first]
        second_detail = self.view._account_detail_canvases[second]
        with patch.object(first_detail, "layout", wraps=first_detail.layout) as changed:
            with patch.object(second_detail, "layout", wraps=second_detail.layout) as unchanged:
                self.view._account_status_vars[first].set("Updated status")
                self.root.update_idletasks()
                changed.assert_called_once()
                unchanged.assert_not_called()

    def test_scroll_offset_is_applied_to_drop_hit_testing(self):
        self.root.deiconify()
        self.root.update()
        board = self.view._profile_board
        pool = self.view._rendered_pane_assignment["pool"][0]
        region = self.view._pane_card_widgets[pool]
        board.ensure_visible(pool)
        self.root.update_idletasks()
        self.assertGreater(board.canvas.canvasy(0), 0)
        self.assertAlmostEqual(region.winfo_rooty(), board.canvas.winfo_rooty()+region.y-board.canvas.canvasy(0), delta=1)
        target = self.view._pane_drop_target_at(region.winfo_rootx()+20, region.winfo_rooty()+20)
        self.assertIsNotNone(target)
        self.assertEqual(target[0], "pool")

    def test_drag_into_open_second_row_flips_priority_and_survives_remount(self):
        manager = make_manager(3)
        a, b, c = [p["id"] for p in manager._settings["profiles"]]
        manager._settings.update(taskbar_pane_distribution="balanced", taskbar_side_priority="left",
                                 default_account_id=a)
        view = self.view
        view._codex = manager
        view.mount(self.root)
        view._stop_runtime_refresh()
        self.root.deiconify()
        self.root.update()
        self.assertEqual(view._rendered_pane_assignment, {"left": [a, c], "right": [b], "pool": []})

        def send(event, x, y, state=0):
            canvas.event_generate(event, x=x-canvas.winfo_rootx(), y=y-canvas.winfo_rooty(),
                                  rootx=x, rooty=y, state=state)
            self.root.update()

        for side, neighbor, expected in (("right", b, [b, a, c]), ("left", a, [a, b, c])):
            canvas = view._profile_board.canvas
            source = view._pane_card_widgets[c]
            target = view._pane_card_widgets[neighbor]
            # Keep both the title and the empty row beside it inside the viewport.
            _, top, _, bottom = canvas.bbox("all")
            canvas.yview_moveto(max(0, source.y - top - 60) / (bottom - top))
            self.root.update()
            px, py = source.winfo_rootx()+40, source.winfo_rooty()+12
            x = target.winfo_rootx()+40
            y = max(target.winfo_rooty()+target.winfo_height()+40, py+40)
            self.assertLess(y, canvas.winfo_rooty()+canvas.winfo_height())
            send("<Motion>", px, py)
            send("<ButtonPress-1>", px, py)
            self.assertEqual(view._drag_state["id"], c)
            send("<B1-Motion>", x, y, state=256)
            self.assertEqual(view._pane_drop_target_at(x, y), (side, 1))
            send("<ButtonRelease-1>", x, y)
            self.assertIsNone(view._drag_state)
            self.assertEqual(view._rendered_pane_assignment[side], [neighbor, c])
            self.assertEqual(view._taskbar_side_priority_var.get(), side)
            self.assertIs(view._pane_card_widgets[c], source)
            saved = manager.get_settings_snapshot()
            self.assertEqual(saved["profile_order"], expected)
            self.assertEqual(saved["selected_profile_ids"], expected)
            self.assertEqual(saved["taskbar_side_priority"], side)
            self.assertEqual(saved["default_account_id"], a)
            view.mount(self.root)
            view._stop_runtime_refresh()
            self.root.update()
            self.assertEqual(view._rendered_pane_assignment[side], [neighbor, c])
            self.assertEqual(view._rendered_side_priority, side)
            if side == "right":
                self.assertEqual(len(manager.calls), 1)
                self.assertTrue(view._save_settings())
                self.assertEqual(manager.get_settings_snapshot()["default_account_id"], a)
        self.assertEqual(len(manager.calls), 3)
        self.assertEqual(view._rendered_pane_assignment, {"left": [a, c], "right": [b], "pool": []})

    def test_full_pool_swap_preserves_the_single_canvas_and_all_profiles(self):
        order = list(self.view._account_order)
        selected = self.view._rendered_pane_assignment["left"][0]
        pool = self.view._rendered_pane_assignment["pool"][0]
        canvas = self.view._profile_board.canvas
        original = dict(self.view._pane_card_widgets)
        self.assertTrue(self.view._apply_pane_drop(pool, "left", 0, target_profile_id=selected))
        self.root.update_idletasks()
        self.assertIs(self.view._profile_board.canvas, canvas)
        self.assertEqual(original, self.view._pane_card_widgets)
        self.assertEqual(set(self.view._account_order), set(order))
        self.assertEqual(self.view._rendered_pane_assignment["left"][0], pool)
        self.assertEqual(self.view._rendered_pane_assignment["pool"][0], selected)

    def test_cancel_stops_edge_autoscroll(self):
        self.root.deiconify()
        self.root.update()
        board = self.view._profile_board
        profile = self.view._account_order[0]
        self.view._on_pane_drag_start(profile)
        self.view._drag_state["active"] = True
        event = SimpleNamespace(x_root=board.canvas.winfo_rootx()+30,
                                y_root=board.canvas.winfo_rooty()+board.canvas.winfo_height()-2)
        board._drag_motion(event)
        self.assertIsNotNone(board.autoscroll)
        board._cancel_drag(None)
        self.assertIsNone(board.autoscroll)
        self.assertIsNone(board.pointer)
        self.assertIsNone(self.view._drag_state)

    def test_remount_disposes_previous_board_and_layout_callbacks(self):
        board = self.view._profile_board
        old_details = list(self.view._account_detail_canvases.values())
        self.view._account_status_vars[self.view._account_order[0]].set("Pending value")
        self.assertIsNotNone(board.pending)
        self.view.mount(self.root)
        self.view._stop_runtime_refresh()
        self.root.update_idletasks()
        self.assertTrue(board.closed)
        self.assertIsNone(board.pending)
        self.assertTrue(all(detail._destroyed for detail in old_details))

    def test_cached_text_bounds_match_tk_after_translation_resize_and_text_change(self):
        board = self.view._profile_board
        for width in (1100, 900, 1100, 700):
            board.width = width
            board.layout()
            for region in board.regions:
                for item in region.local_coords:
                    actual = board.canvas.bbox(item)
                    expected = None if actual is None else (actual[0]-region.x, actual[1]-region.y,
                                                            actual[2]-region.x, actual[3]-region.y)
                    self.assertEqual(region.bbox(item), expected)
        first = self.view._account_order[0]
        self.view._account_label_vars[first].set("Long profile title " * 15)
        self.root.update_idletasks()
        region = self.view._pane_card_widgets[first]
        for item in region.local_coords:
            actual = board.canvas.bbox(item)
            if actual is not None:
                self.assertEqual(region.bbox(item), (actual[0]-region.x, actual[1]-region.y,
                                                     actual[2]-region.x, actual[3]-region.y))
