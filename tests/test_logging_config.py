"""Tests for the structured logging module."""

import json
import logging

from web.logging_config import _JSONFormatter, get_logger


def test_get_logger_returns_named_logger():
    log = get_logger("landed.test")
    assert log.name == "landed.test"
    assert isinstance(log, logging.Logger)


def test_json_formatter_produces_valid_json():
    fmt = _JSONFormatter()
    record = logging.LogRecord(
        name="landed.test",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="hello %s",
        args=("world",),
        exc_info=None,
    )
    line = fmt.format(record)
    data = json.loads(line)
    assert data["message"] == "hello world"
    assert data["severity"] == "INFO"
    assert data["logger"] == "landed.test"
    assert "timestamp" in data


def test_json_formatter_includes_extra_fields():
    fmt = _JSONFormatter()
    record = logging.LogRecord(
        name="landed.test",
        level=logging.WARNING,
        pathname="",
        lineno=0,
        msg="slow request",
        args=(),
        exc_info=None,
    )
    record.method = "POST"
    record.path = "/api/import"
    record.status = 200
    record.duration_ms = 1250.3

    data = json.loads(fmt.format(record))
    assert data["method"] == "POST"
    assert data["path"] == "/api/import"
    assert data["status"] == 200
    assert data["duration_ms"] == 1250.3
    assert data["severity"] == "WARNING"


def test_json_formatter_handles_exception():
    fmt = _JSONFormatter()
    try:
        raise ValueError("test error")
    except ValueError:
        import sys
        record = logging.LogRecord(
            name="landed.test",
            level=logging.ERROR,
            pathname="",
            lineno=0,
            msg="boom",
            args=(),
            exc_info=sys.exc_info(),
        )
    data = json.loads(fmt.format(record))
    assert "exception" in data
    assert "ValueError: test error" in data["exception"]


def test_severity_mapping():
    fmt = _JSONFormatter()
    for level, expected in [
        (logging.DEBUG, "DEBUG"),
        (logging.INFO, "INFO"),
        (logging.WARNING, "WARNING"),
        (logging.ERROR, "ERROR"),
        (logging.CRITICAL, "CRITICAL"),
    ]:
        record = logging.LogRecord(
            name="t", level=level, pathname="", lineno=0,
            msg="x", args=(), exc_info=None,
        )
        data = json.loads(fmt.format(record))
        assert data["severity"] == expected


def test_get_logger_is_idempotent():
    a = get_logger("landed.idempotent_test")
    b = get_logger("landed.idempotent_test")
    assert a is b
