"""One updating status line on terminals; ordinary logs for redirected output."""
import builtins
import logging
import re
import shutil
import sys
import threading
import time
import unicodedata


LABELS = {"retention": "보존 정책 검사", "user_discovery": "사용자 검색",
          "site_discovery": "사이트 검색", "drive_scan": "드라이브 변경 조회",
          "repair_check": "파일 검사", "file_download": "파일 다운로드",
          "browse_publish": "browse 게시", "catalog_snapshot": "DB 카탈로그 저장", "restore": "파일 복원"}


def duration(seconds):
    seconds = max(0, int(seconds))
    return "{:02d}:{:02d}:{:02d}".format(seconds // 3600, seconds // 60 % 60, seconds % 60)


def fit_line(value, width):
    result, used = [], 0
    for char in value:
        if unicodedata.category(char).startswith("C"):
            char = " "
        cells = 0 if unicodedata.combining(char) else (2 if unicodedata.east_asian_width(char) in ("W", "F") else 1)
        if used + cells > width:
            break
        result.append(char)
        used += cells
    return "".join(result), used


class ConsoleHandler(logging.StreamHandler):
    def __init__(self, stream=None, interactive=None, start_timer=True):
        super().__init__(stream or sys.stderr)
        self.interactive = self.stream.isatty() if interactive is None else interactive
        self.stage = None
        self.started = 0.0
        self.percent = "unknown"
        self.detail = ""
        self.width = 0
        self.stopped = threading.Event()
        self.timer = None
        if self.interactive and start_timer:
            self.timer = threading.Thread(target=self._tick, name="console-progress", daemon=True)
            self.timer.start()

    def _tick(self):
        while not self.stopped.wait(1):
            self.acquire()
            try:
                if self.stage:
                    self._render()
            finally:
                self.release()

    def clear_line(self):
        if self.interactive and self.width:
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
            self.width = 0

    def _render(self):
        label = LABELS.get(self.stage, self.stage)
        text = "{} | 경과 {} | 진행 {} | {}".format(label, duration(time.monotonic() - self.started),
                                                  self.percent, self.detail)
        width = max(1, shutil.get_terminal_size((120, 24)).columns - 1)
        text, cells = fit_line(text, width)
        self.stream.write("\r" + text + " " * max(0, min(self.width, width) - cells))
        self.stream.flush()
        self.width = cells

    def emit(self, record):
        try:
            message = record.getMessage()
            start = re.search(r"작업 단계 시작 stage=(\w+)", message)
            end = re.search(r"작업 단계 완료 stage=(\w+)", message)
            if start:
                self.clear_line()
                self.stage, self.started = start[1], time.monotonic()
                self.percent, self.detail = "unknown", "준비 중"
            elapsed = duration(time.monotonic() - self.started) if self.stage else None
            if end:
                self.clear_line()
                self.stream.write(self.format(record) + " elapsed=" + (elapsed or "00:00:00") + " percent=100.000%\n")
                self.stream.flush()
                self.stage = None
                return
            if self.interactive and self.stage and record.levelno == logging.INFO and not start:
                percent = re.search(r"(?:^|\s)percent=(unknown|[\d.]+%)", message)
                if self.stage == "file_download":
                    percent = re.search(r"\bbyte_percent=([\d.]+%)", message) or percent
                if percent:
                    self.percent = percent[1]
                # Prioritize the counters within terminal width, not a long ID.
                counters = re.findall(r"\b(?:files|bytes|drives|items|pages|active|stage)=[^\s]+", message)
                self.detail = " ".join(counters) if counters else message
                if "백업 실행 완료" not in message:
                    self._render()
                    return
            self.clear_line()
            line = self.format(record)
            if elapsed:
                line += " elapsed=" + elapsed
            self.stream.write(line + "\n")
            self.stream.flush()
            if "실행 실패" in message or "백업 실행 완료" in message:
                self.stage = None
            elif self.interactive and self.stage:
                self._render()
        except Exception:
            self.handleError(record)

    def close(self):
        self.stopped.set()
        if self.timer and self.timer is not threading.current_thread():
            self.timer.join(timeout=2)
        self.acquire()
        try:
            self.clear_line()
            self.stage = None
        finally:
            self.release()
        super().close()


def console_print(*args, **kwargs):
    for handler in logging.getLogger().handlers:
        if isinstance(handler, ConsoleHandler):
            handler.acquire()
            try:
                handler.clear_line()
            finally:
                handler.release()
    builtins.print(*args, **kwargs)
