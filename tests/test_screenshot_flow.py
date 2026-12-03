import unittest
from unittest.mock import Mock

from ach.screenshot_flow import compact_notes, return_hypotheses


def view(name, *controls):
    return {"name": name, "controls": list(controls)}


class ScreenshotFlowTests(unittest.TestCase):
    def test_two_witnesses_required_and_known_edges_preserved(self):
        views = {
            "shelf": view("Thư viện", "Mở Atlas địa lý"),
            "book": view("Chi tiết Atlas địa lý", "Quay lại"),
            "queue": view("Hàng đợi", "Tiếp theo"),
            "other": view("Trang khác", "Tiếp tục"),
        }
        edges = {("shelf", "book"), ("queue", "book"), ("unknown", "book"), ("book", "book"),
                 ("other", "book"), ("book", "other")}

        def review(prompt, data, schema):
            self.assertEqual({p["parent"] for p in data["pairs"].values()}, {"shelf", "queue"})
            self.assertEqual(set(schema["required"]), set(data["pairs"]))
            # Even a returned label must actually occur at both ends of that specific edge.
            return {k: "Atlas địa lý" for k in data["pairs"]}

        self.assertEqual(return_hypotheses(views, edges, review),
                         [("book", "shelf", "Quay lại", "Atlas địa lý")])

    def test_abstains_for_system_or_destructive_controls(self):
        for control in ("Điều hướng hệ thống: Quay lại", "Back (Android)", "Quay lại — Android",
                        "Android — Quay lại", "Quay lại của Android", "Đóng tài khoản",
                        "Không có nút Quay lại", "Tiếp tục"):
            with self.subTest(control=control):
                views = {"a": view("Thư viện", "Atlas"), "b": view("Atlas", control)}
                query = Mock(side_effect=AssertionError("Unexpected model call"))
                self.assertEqual(return_hypotheses(views, {("a", "b")}, query), [])

    def test_ambiguous_caller_across_batches_is_not_selected_even_with_one_slot(self):
        views = {f"p{i:02}": view(f"Nhóm {i}", "Atlas") for i in range(17)}
        views["book"] = view("Chi tiết Atlas", "Đóng")
        edges = {(p, "book") for p in views if p != "book"}
        query = Mock(side_effect=lambda _, data, __: {k: "Atlas" for k in data["pairs"]})
        self.assertEqual(return_hypotheses(views, edges, query, limit=1), [])
        self.assertEqual(query.call_count, 2)

    def test_compact_notes_respect_utf8_budget_and_keep_short_distinct_notes(self):
        notes = compact_notes(["A", "A", "B" * 100, "Đóng"], max_bytes=20)
        self.assertEqual(notes, ["A", "Đóng"])
        first, = compact_notes(["ệ" * 100], max_bytes=8)
        self.assertEqual(first, "ệệ")
