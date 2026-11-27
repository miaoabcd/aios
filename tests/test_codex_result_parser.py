import json
import unittest

from workers.result_parser import parse_codex_turn


def jsonl(*events: object) -> list[bytes]:
    return [json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n" for event in events]


def message(text: object) -> dict[str, object]:
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


class CodexTurnTest(unittest.TestCase):
    def test_returns_last_message_preserving_format(self):
        answer = "修改已完成。\n\n    return left - right\n"
        events = jsonl(
            {"type": "thread.started", "thread_id": "test"},
            {"type": "turn.started"},
            message("I will inspect the test."),
            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "ok"}},
            message(answer),
            {"type": "turn.completed"},
        )
        turn = parse_codex_turn(events, returncode=0)
        self.assertEqual((turn.status, turn.final_message, turn.error), ("completed", answer, None))

    def test_incomplete_turn_never_returns_partial_text(self):
        progress = {"type": "item.updated", "item": {"type": "agent_message", "text": "draft"}}
        for events in (
            [],
            [progress],
            [message("unfinished")],
            [progress, {"type": "turn.completed"}],
            [message("earlier update"), message(" "), {"type": "turn.completed"}],
        ):
            with self.subTest(events=events):
                turn = parse_codex_turn(jsonl(*events), returncode=0)
                self.assertEqual((turn.status, turn.final_message), ("incomplete", None))

    def test_fatal_events_preserve_error_without_returning_partial_text(self):
        for event in (
            {"type": "turn.failed", "error": {"message": "quota exceeded"}},
            {"type": "error", "message": "quota exceeded"},
        ):
            for code in (0, 1):
                with self.subTest(event=event, returncode=code):
                    turn = parse_codex_turn(jsonl(message("draft"), event), returncode=code)
                    self.assertEqual((turn.status, turn.final_message, turn.error),
                                     ("model_error", None, "quota exceeded"))

    def test_rejects_damaged_record_even_after_completion(self):
        for bad in (b'{"type":', b"\xff", b"null", b'{"type":[]}', b'{"type":"item.completed","item":{}}'):
            with self.subTest(bad=bad):
                records = jsonl(message("answer"), {"type": "turn.completed"})
                turn = parse_codex_turn([*records, bad], returncode=0)
                self.assertEqual((turn.status, turn.final_message), ("invalid_output", None))
                if turn.error is None:
                    self.fail("Expected a diagnostic for the damaged record")
                self.assertIn("line 3", turn.error)

    def test_valid_json_with_invalid_message_shape(self):
        invalid: list[dict[str, object]] = [{"type": "item.completed", "item": []}, message({"text": "nested"})]
        for event in invalid:
            with self.subTest(event=event):
                turn = parse_codex_turn(jsonl(event, {"type": "turn.completed"}), returncode=0)
                self.assertEqual((turn.status, turn.final_message), ("invalid_output", None))

    def test_exit_code_and_turn_boundary_cannot_be_ignored(self):
        complete = jsonl(message("first"), {"type": "turn.completed"})
        turn = parse_codex_turn(complete, returncode=7)
        self.assertEqual((turn.status, turn.final_message), ("process_failed", None))
        turn = parse_codex_turn(complete + jsonl({"type": "turn.started"}), returncode=0)
        self.assertEqual((turn.status, turn.final_message), ("invalid_output", None))
