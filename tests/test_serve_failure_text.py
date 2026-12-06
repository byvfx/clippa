"""#513: a failed background job's DM names its reason, not the video driver's chatter, and a
job a signal ended says it was stopped."""
from clippa import serve


def test_the_reason_skips_driver_chatter():
    lines = ["v06: rendering", "clippa retake: the cut is gone", "libva info: VA-API version 1.20.0",
             "libva info: va_openDriver() returns 0"]
    assert serve.last_reason(lines) == "clippa retake: the cut is gone"
    assert serve.last_reason(["libva info: va_openDriver() returns 0"]) == ""
    assert serve.last_reason([]) == ""


def test_exit_words():
    assert serve.exit_words(2) == "failed (exit 2)"
    assert serve.exit_words(-15) == "was stopped (SIGTERM)"
    assert serve.exit_words(-9) == "was killed (SIGKILL)"
    assert serve.exit_words(-200) == "was stopped (signal 200)"


def test_failure_text():
    assert serve.failure_text(["retake"], 1, "no such item") == "`clippa retake` failed (exit 1): no such item"
    assert serve.failure_text(["retake"], 1, "") == "`clippa retake` failed (exit 1), with no output"
    stopped = serve.failure_text(["retake"], -15, "v06: rendering")
    assert stopped.startswith("`clippa retake` was stopped (SIGTERM) before it finished")
    assert "exit -15" not in stopped and stopped.endswith("It had got to: v06: rendering")
    assert "libva" not in serve.failure_text(["retake"], -15, serve.last_reason(["libva info: x"]))
    assert "out of memory" in serve.failure_text(["retake"], -9, "") and "memory" not in stopped
