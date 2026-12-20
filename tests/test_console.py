import io
import logging
import unittest
from unittest.mock import Mock, patch

from onedrive_backup.console import ConsoleHandler, duration, fit_line


class ConsoleTest(unittest.TestCase):
    def handler(self, interactive):
        output = io.StringIO()
        handler = ConsoleHandler(output, interactive=interactive, start_timer=False)
        self.addCleanup(handler.close)
        return handler, output

    def emit(self, handler, text, level=logging.INFO):
        handler.handle(logging.LogRecord("onedrive_backup.test", level, "", 0, text, (), None))

    def test_terminal_updates_same_line_with_stage_time_and_percent(self):
        handler, output = self.handler(True)
        with patch("onedrive_backup.console.time.monotonic", return_value=100):
            self.emit(handler, "작업 단계 시작 stage=browse_publish")
        output.seek(0)
        output.truncate()
        with patch("onedrive_backup.console.time.monotonic", return_value=165):
            self.emit(handler, "탐색기 보기 동기화 진행 files=256/600000 percent=0.043% active=4")
        text = output.getvalue()
        self.assertIn("\r", text)
        self.assertNotIn("\n", text)
        self.assertIn("00:01:05", text)
        self.assertIn("0.043%", text)
        self.assertIn("256/600000", text)

    def test_warnings_and_stage_completion_are_persistent_lines(self):
        handler, output = self.handler(True)
        self.emit(handler, "작업 단계 시작 stage=file_download")
        self.emit(handler, "download failed", logging.WARNING)
        self.emit(handler, "작업 단계 완료 stage=file_download")
        self.assertRegex(output.getvalue(), r"download failed[^\n]*\n")
        self.assertIn("elapsed=", output.getvalue())
        self.assertIn("percent=100.000%\n", output.getvalue())
        self.assertIsNone(handler.stage)

    def test_redirected_logs_have_no_control_sequences(self):
        handler, output = self.handler(False)
        self.emit(handler, "작업 단계 시작 stage=user_discovery")
        self.emit(handler, "사용자 조회 items=100 percent=unknown")
        self.emit(handler, "작업 단계 완료 stage=user_discovery")
        self.assertNotIn("\r", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())
        self.assertEqual(len(output.getvalue().splitlines()), 3)
        self.assertIn("elapsed=", output.getvalue())

    def test_unknown_total_and_stage_change_reset_percentage(self):
        handler, output = self.handler(True)
        self.emit(handler, "작업 단계 시작 stage=file_download")
        self.emit(handler, "files=10/20 percent=50.0%")
        self.emit(handler, "작업 단계 완료 stage=file_download")
        self.emit(handler, "작업 단계 시작 stage=site_discovery")
        self.emit(handler, "사이트 조회 items=100 percent=unknown")
        self.assertEqual(handler.percent, "unknown")

    def test_duration_and_terminal_width_account_for_korean(self):
        self.assertEqual(duration(90061), "25:01:01")
        self.assertEqual(fit_line("한글abc", 5), ("한글a", 5))
        self.assertNotIn("\x1b", fit_line("a\x1bb", 10)[0])

    def test_timer_refreshes_elapsed_without_another_log_message(self):
        handler, output = self.handler(True)
        with patch("onedrive_backup.console.time.monotonic", return_value=100):
            self.emit(handler, "작업 단계 시작 stage=catalog_snapshot")
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch.object(handler, "stopped", stop), patch("onedrive_backup.console.time.monotonic", return_value=160):
            handler._tick()
        self.assertIn("00:01:00", output.getvalue())
