"""Run one host in the foreground of this terminal, and end it when its supervisor says so.

On POSIX, the host is a child in a process group of its own. That group owns the keyboard of the
terminal while the host runs, so the host reads what is typed and gets Ctrl+C, and the group can
be ended as a whole without ending the supervisor. A process that the host moved into a session
of its own has left the group, and is never touched. On Windows, a job object tracks the host
and its children; a child created with the breakaway flag is outside that job.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from types import FrameType

from . import process
from .validation import PortulaError

_WINDOWS = sys.platform == "win32"
if not _WINDOWS:
    import termios

# How often a running host's supervisor asks whether to stop it.
SUPERVISOR_POLL_SECONDS = 0.5
# How often the supervisor looks at the host and at the signals it got itself.
_TICK_SECONDS = 0.05
_GROUP_POLL_SECONDS = 0.05
# A killed process is gone at once, unless the kernel cannot end it at all.
_KILL_WAIT_SECONDS = 10.0

ENDED_SELF = "self-exit"
ENDED_SUPERVISOR = "supervisor-terminated"

# What a full-screen program that was killed has left switched on: the alternate screen, a hidden
# cursor, mouse and focus reports, bracketed paste, the extended keyboard, and colours.
TERMINAL_RESET = (
    "\x1b[?1049l\x1b[?25h\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1004l\x1b[?2004l\x1b[<u\x1b[0m\r\n"
)
_STOPPING_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)
)


@dataclass(frozen=True)
class HostRun:
    """How one run of a host ended: its exit status, and who ended it."""

    returncode: int
    ended: str


def _foreground_terminal() -> int | None:
    """The terminal on stdin, if this process owns its keyboard now."""
    if _WINDOWS:
        return None
    try:
        if os.isatty(0) and os.tcgetpgrp(0) == os.getpgrp():
            return 0
    except OSError:
        pass
    return None


@contextlib.contextmanager
def _may_change_terminal() -> Iterator[None]:
    """A process that does not own the keyboard is stopped when it changes the terminal, unless it
    holds this signal back."""
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def _signal_group(group: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(group, signum)


def _group_exists(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _end(
    proc: subprocess.Popen[bytes], signum: int, terminate_seconds: float,
    *, job: process.Win32JobObject | None = None,
) -> None:
    """End the host's POSIX process group or Windows job after the grace period."""
    deadline = time.monotonic() + terminate_seconds
    if _WINDOWS:
        # Windows has no signal that asks one console program to leave and spares the others on
        # the same console. End the host's job so a detached breakaway worker is left alone even
        # when its launcher is still a live job member.
        if job is None:
            raise PortulaError("attach: Windows host has no process job to end")
        job.terminate()
        if proc.poll() is None:
            proc.kill()
    else:
        _signal_group(proc.pid, signum)
        _signal_group(proc.pid, signal.SIGCONT)  # a stopped process acts on no other signal
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=terminate_seconds)
        # The group may outlive the host: its children get the rest of the same bound.
        while _group_exists(proc.pid) and time.monotonic() < deadline:
            time.sleep(_GROUP_POLL_SECONDS)
        if proc.poll() is None or _group_exists(proc.pid):
            _signal_group(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=_KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        raise PortulaError(f"attach: host process {proc.pid} could not be killed") from None


def _exited(proc: subprocess.Popen[bytes], terminal: int | None) -> bool:
    """Wait one tick for the host; say whether it has exited.

    A host that suspends itself (Ctrl+Z) would stay stopped for ever, since the pane has no shell
    to resume it: it is resumed at once. One that was stopped for using a terminal whose keyboard
    it does not own is given the keyboard and resumed, if this process had the keyboard to give;
    otherwise it would only stop again, so it stays stopped, as any background job does. One that
    was stopped with SIGSTOP stays stopped, because somebody chose that.
    """
    if _WINDOWS:
        try:
            proc.wait(timeout=_TICK_SECONDS)
        except subprocess.TimeoutExpired:
            return False
        return True
    try:
        pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
    except ChildProcessError:  # reaped elsewhere: the status is lost, as Popen itself assumes
        proc.returncode = 0 if proc.returncode is None else proc.returncode
        return True
    if pid == 0:
        time.sleep(_TICK_SECONDS)
        return False
    if os.WIFSTOPPED(status):
        stopped_by = os.WSTOPSIG(status)
        if terminal is not None and stopped_by in (signal.SIGTTIN, signal.SIGTTOU):
            with _may_change_terminal(), contextlib.suppress(OSError):
                os.tcsetpgrp(terminal, proc.pid)
            _signal_group(proc.pid, signal.SIGCONT)
        elif stopped_by == signal.SIGTSTP:
            _signal_group(proc.pid, signal.SIGCONT)
        return False
    proc.returncode = os.waitstatus_to_exitcode(status)
    return True


def _take_back_terminal(terminal: int, attributes: list[object] | None) -> None:
    """Own the keyboard again and, after a host that was ended, undo what it did to the terminal."""
    with _may_change_terminal(), contextlib.suppress(OSError):
        os.tcsetpgrp(terminal, os.getpgrp())
        if attributes is not None:
            # What was typed to the host that is gone is not meant for the next one.
            termios.tcsetattr(terminal, termios.TCSAFLUSH, attributes)
            if os.isatty(1):
                os.write(1, TERMINAL_RESET.encode("ascii"))


def _deliver(signum: int) -> None:
    """Let a signal that was held back while the host ran take its usual effect on this process."""
    if not _WINDOWS:
        os.kill(os.getpid(), signum)
    elif signum != signal.SIGINT:
        # There `os.kill` ends the process at once, whatever the signal. The console sends Ctrl+C
        # to this process as well as to the host it was meant for: that one is dropped.
        signal.raise_signal(signum)


def run_host(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    should_stop: Callable[[], bool] | None = None,
    grace_seconds: float,
    terminate_seconds: float,
    poll_seconds: float = SUPERVISOR_POLL_SECONDS,
    grace: Callable[[], float] | None = None,
) -> HostRun:
    """Run *argv* in the foreground until it exits or *should_stop* says that it must go.

    *should_stop* is asked every *poll_seconds*. Once it answers yes, the host has *grace_seconds*
    to finish what it is printing and leave by itself; POSIX then sends SIGTERM to its process
    group and SIGKILL after *terminate_seconds*, while Windows ends the host's job. A host that
    leaves by itself at any moment before that keeps its own exit status and counts as a
    ``self-exit``. With *grace*, the window is what that returns at the moment *should_stop*
    answers yes: a host that has nothing to finish gets none.

    SIGINT sent to this process is passed on to the host. SIGTERM and SIGHUP are passed on too,
    the host is ended within *terminate_seconds*, and the signal then takes its usual effect here.
    """
    terminal = _foreground_terminal()
    attributes = termios.tcgetattr(terminal) if terminal is not None else None

    def own_group_and_keyboard() -> None:  # runs in the child, before the host's program
        os.setpgid(0, 0)
        if terminal is not None:
            with _may_change_terminal():
                os.tcsetpgrp(terminal, os.getpgrp())

    received: list[int] = []

    def remember(signum: int, frame: FrameType | None) -> None:
        received.append(signum)

    handled = (
        (signal.SIGINT, *_STOPPING_SIGNALS)
        if threading.current_thread() is threading.main_thread()
        else ()
    )
    previous = {}
    for signum in handled:
        # One that is ignored (as under nohup) stays ignored.
        if signal.getsignal(signum) not in (signal.SIG_IGN, None):
            previous[signum] = signal.signal(signum, remember)
    stopped_by: int | None = None
    ended = ENDED_SELF
    ending = False
    job: process.Win32JobObject | None = None
    try:
        if _WINDOWS:
            # Start suspended so the host cannot create an untracked child before assignment.
            # The job allows a child to opt out with CREATE_BREAKAWAY_FROM_JOB.
            job = process.Win32JobObject()
            proc = subprocess.Popen(
                list(argv), cwd=cwd, env=dict(env),
                creationflags=process.WIN32_CREATE_SUSPENDED,
            )
            try:
                job.assign_process(proc.pid)
                job.resume_process(proc.pid)
            except BaseException as startup_error:
                cleanup_errors: list[BaseException] = []
                try:
                    job.terminate()
                except BaseException as exc:
                    cleanup_errors.append(exc)

                host_gone = False
                try:
                    host_gone = proc.poll() is not None
                except BaseException as exc:
                    cleanup_errors.append(exc)
                if not host_gone:
                    try:
                        proc.kill()
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                    try:
                        proc.wait(timeout=_KILL_WAIT_SECONDS)
                    except BaseException as exc:
                        cleanup_errors.append(exc)

                try:
                    host_gone = proc.poll() is not None
                except BaseException as exc:
                    cleanup_errors.append(exc)
                if not host_gone:
                    cleanup_errors.append(
                        PortulaError(
                            f"attach: Windows host process {proc.pid} is still running "
                            "or its exit could not be confirmed after startup failed"
                        )
                    )
                if cleanup_errors:
                    raise BaseExceptionGroup(
                        "attach: Windows host startup cleanup failed",
                        [startup_error, *cleanup_errors],
                    )
                raise
        else:
            try:
                proc = subprocess.Popen(list(argv), cwd=cwd, env=dict(env), preexec_fn=own_group_and_keyboard)
            except subprocess.SubprocessError as exc:
                raise OSError(f"cannot give the host its own process group: {exc}") from exc
        try:
            next_poll = time.monotonic() + poll_seconds
            leave_at: float | None = None
            while True:
                if _exited(proc, terminal):
                    break
                while received:
                    signum = received.pop(0)
                    if signum in _STOPPING_SIGNALS:
                        stopped_by = signum
                        break
                    if not _WINDOWS:
                        _signal_group(proc.pid, signum)
                if stopped_by is not None:
                    ending = True
                    _end(proc, stopped_by, terminate_seconds, job=job)
                    ended = ENDED_SUPERVISOR
                    break
                now = time.monotonic()
                if leave_at is None and should_stop is not None and now >= next_poll:
                    next_poll = now + poll_seconds
                    if should_stop():
                        leave_at = now + (grace_seconds if grace is None else grace())
                if leave_at is not None and time.monotonic() >= leave_at:
                    ending = True
                    _end(proc, signal.SIGTERM, terminate_seconds, job=job)
                    ended = ENDED_SUPERVISOR
                    break
        except BaseException:
            # Never leave a host behind that nothing supervises any more. One that could not be
            # ended a moment ago is not tried again: the failure is reported within the bound.
            if not ending and proc.poll() is None:
                with contextlib.suppress(Exception):
                    _end(proc, signal.SIGTERM, terminate_seconds, job=job)
            raise
        finally:
            if terminal is not None:
                _take_back_terminal(terminal, attributes if ended == ENDED_SUPERVISOR else None)
    finally:
        if job is not None:
            job.close()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if stopped_by is not None:
        # The host is gone; now the signal does to this process what it would have done at once.
        _deliver(stopped_by)
    for signum in received:  # one that came after the host had left
        _deliver(signum)
    return HostRun(returncode=proc.returncode, ended=ended)
