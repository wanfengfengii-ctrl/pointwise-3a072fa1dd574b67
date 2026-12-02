from contextlib import closing
from http.client import HTTPConnection
import json
import unittest

from tests import ClassroomTest


class TrialExercise(ClassroomTest):
    def draft(self, course="class1", dxs=(0, -2), x=4):
        return {
            "work_id": self.open_course(course=course), "trial_id": course,
            "stroke_id": "T", "layer": 1, "cells": [[x, 0]],
            "cut_x": 4, "dxs": list(dxs),
        }

    def status(self, trial_id):
        return self.send("trial/status", {"trial_id": trial_id})

    def options(self, state):
        return {option["dx"]: option for option in state["options"]}

    def read_frame(self, frame_id):
        return self.send("view", {"frame_id": frame_id})

    def check_trial_mark(self, frame, x):
        self.assertEqual([cell for cell in frame["cells"] if cell["stroke_id"] == "T"], [
            {"stroke_id": "T", "layer": 1, "piece_id": "right", "x": x, "y": 0},
        ])

    def test_fixed_views_are_readable_and_cannot_be_used_as_formal_views(self):
        draft = self.draft()
        before = self.view(draft["work_id"])
        state = self.send("trial", draft)
        self.assertEqual(state, self.status(draft["trial_id"]))
        self.assertEqual(state["state"], "pending")
        by_offset = self.options(state)
        self.assertEqual(set(by_offset), {0, -2})
        refs = {option["frame_id"] for option in by_offset.values()}
        self.assertEqual(len(refs | {before["frame_id"]}), 3)
        for dx, option in by_offset.items():
            self.assertTrue(option["available"])
            self.assertIsNone(option["reason"])
            frame_id = option["frame_id"]
            preview = self.read_frame(frame_id)
            self.assertIn({"piece_id": "right", "dx": dx, "dy": 0}, preview["pieces"])
            self.check_trial_mark(preview, 4)
            self.rejected(409, "view", {"frame_id": frame_id, "claim": True}, "assistant")
            self.rejected(409, "select", {
                "frame_id": frame_id, "selection_id": "bad", "rect": [4, 0, 5, 1],
            }, "assistant")
            self.rejected(409, "copy", {"frame_id": frame_id, "demo_id": "badcopy"})
        self.assertEqual(self.view(draft["work_id"]), before)
        self.rejected(409, "trial", {**draft, "trial_id": "another"})
        self.rejected(409, "paint", {
            "work_id": draft["work_id"], "stroke_id": "T", "cells": [[1, 0]], "layer": 0,
        })
        self.rejected(409, "arrange", {"work_id": draft["work_id"], "cut_x": 4, "dx": 0, "dy": 0})
        self.assertEqual(self.status(draft["trial_id"]), state)
        self.assertEqual(self.view(draft["work_id"]), before)

    def test_an_affected_option_depends_on_the_announced_policy(self):
        cases = (("cover", (0, -2), 4, 6, 2), ("edge", (0, 1), 5, 9, 0))
        for course, dxs, x, new_x, layer in cases:
            with self.subTest(course=course):
                draft = self.draft(course, dxs, x)
                work = draft["work_id"]
                before = self.view(work)
                state = self.send("trial", draft)
                preview_id = self.options(state)[dxs[1]]["frame_id"]
                preview = self.read_frame(preview_id)
                paint = {"work_id": work, "stroke_id": "N", "cells": [[new_x, 0]], "layer": layer}
                if state["policy"] == "keep_both":
                    self.rejected(409, "paint", paint)
                    self.assertEqual(self.view(work), before)
                    self.assertEqual(self.status(course), state)
                else:
                    self.assertEqual(state["policy"], "drop_affected")
                    self.send("paint", paint)
                    current = self.claim(work)
                    self.assertIn("N", {cell["stroke_id"] for cell in current["cells"]})
                    after = self.options(self.status(course))
                    self.assertTrue(after[0]["available"])
                    self.assertFalse(after[dxs[1]]["available"])
                    self.assertTrue(after[dxs[1]]["reason"])
                    self.rejected(409, "trial/choose", {"trial_id": course, "dx": dxs[1]})
                    order = self.save_order(current, [new_x, 0, new_x + 1, 1], f"erase-{course}")
                    self.assertEqual(self.deliver(order)["total"], 1)
                    self.reopen()
                    self.assertFalse(self.options(self.status(course))[dxs[1]]["available"])
                self.assertEqual(self.read_frame(preview_id), preview)

    def test_paint_without_impact_can_continue_and_joint_conflict_is_atomic(self):
        draft = self.draft()
        work = draft["work_id"]
        state = self.send("trial", draft)
        self.paint(work, "away", [[8, 0]], 2)
        self.paint(work, "same-layer", [[6, 0]], 1)
        before = self.view(work)
        self.rejected(409, "paint", {
            "work_id": work, "stroke_id": "both", "cells": [[4, 0], [6, 0]], "layer": 2,
        })
        self.assertEqual(self.status(draft["trial_id"]), state)
        self.assertEqual(self.view(work), before)

    def test_either_choice_lands_once_and_the_original_result_survives_reopen(self):
        for course, dx in (("stay", 0), ("move", -2)):
            with self.subTest(dx=dx):
                draft = self.draft(course)
                work = draft["work_id"]
                state = self.send("trial", draft)
                views = {option["frame_id"]: self.read_frame(option["frame_id"]) for option in state["options"]}
                body = {"trial_id": course, "dx": dx}
                headers = {"Content-Type": "application/json"}
                with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as conn:
                    conn.request("POST", "/trial/choose", json.dumps(body), headers)
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 200)
                self.reopen()
                formal = self.claim(work)
                self.check_trial_mark(formal, 4)
                self.assertIn({"piece_id": "right", "dx": dx, "dy": 0}, formal["pieces"])
                self.assertNotIn(formal["frame_id"], views)
                first = self.send("trial/choose", body)
                self.assertEqual(first["dx"], dx)
                self.assertEqual(first["frame_id"], formal["frame_id"])
                self.assertEqual(self.status(course)["state"], "chosen")
                self.rejected(409, "trial/choose", {**body, "dx": -2 if dx == 0 else 0})
                order = self.save_order(formal, [4, 0, 5, 1], f"proof-{course}")
                self.assertEqual(self.deliver(order)["items"], [{"piece_id": "right", "cells": 1}])
                self.assertEqual(self.view(work)["cells"], [])
                self.assertEqual(self.send("trial/choose", body), first)
                for frame_id, view in views.items():
                    self.assertEqual(self.read_frame(frame_id), view)

    def test_invalid_registration_leaves_no_trial(self):
        draft = self.draft()
        before = self.view(draft["work_id"])
        self.rejected(400, "trial", {**draft, "dxs": [0, 0]})
        self.rejected(409, "trial", {**draft, "cells": [[3, 0]]})
        self.rejected(404, "trial/status", {"trial_id": draft["trial_id"]})
        self.assertEqual(self.view(draft["work_id"]), before)
        self.send("trial", draft)


if __name__ == "__main__":
    unittest.main(verbosity=2)
