"""The agent's terminal: one tmux session that the agent and the owner share.

The shell starts in its own folder, which holds links to the shared folders and to the
phone transfer folders, with a clean environment (no settings, no history file). Its prompt
shows the last exit code.

Commands reach it in two ways:
- read-only ones (readonly.py) run directly, without a shell, in the terminal's current
  folder, and their output comes back to the agent;
- anything else is typed into the shared terminal, after the brain got the owner's OK.

The owner takes over through the dashboard (type and key, below); the brain makes sure the
agent waits meanwhile. Everything that comes back from here is untrusted text.
"""

from __future__ import annotations

import contextlib
import os
import select
import shutil
import subprocess  # tmux and read-only programs, never through a shell
import tempfile
import time
from glob import glob
from pathlib import Path
from typing import Any

from deskline.files_hands import TRANSFER, Share
from deskline.readonly import readonly_pipeline

SESSION = "deskline"
SHELLS = {"bash", "sh"}
PATH = "/usr/local/bin:/usr/bin:/bin"
MAX_OUTPUT = 30_000
READONLY_TIMEOUT = 20.0
MAX_WAIT = 60.0
MAX_TYPE = 2000
# Keys the agent and the owner may press, by name -> tmux key name.
KEYS = {
    "enter": "Enter",
    "ctrl-c": "C-c",
    "ctrl-d": "C-d",
    "escape": "Escape",
    "tab": "Tab",
    "up": "Up",
    "down": "Down",
    "page-up": "PPage",
    "page-down": "NPage",
    "space": "Space",
    "q": "q",
    "y": "y",
    "n": "n",
}


class TerminalError(Exception):
    """The terminal refused or failed; the message is for the model or the owner."""


def _short_socket(wanted: Path) -> Path:
    """Unix socket paths are limited to about 100 bytes; use a temp folder if it's longer."""
    if len(str(wanted)) < 100:
        return wanted
    return Path(tempfile.mkdtemp(prefix="dl-tmux-")) / "s"


class TerminalHands:
    def __init__(
        self,
        home: Path,
        socket: Path,
        links: dict[str, Path],
        *,
        width: int = 120,
        height: int = 40,
    ) -> None:
        self.home = home
        self.socket = _short_socket(socket)
        self.links = links
        self.width = width
        self.height = height
        self._tmux = shutil.which("tmux")

    # --- tmux ---

    def _tmux_call(self, *args: str) -> subprocess.CompletedProcess[str]:
        if self._tmux is None:
            raise TerminalError("tmux isn't installed")
        return subprocess.run(  # noqa: S603  # fixed program, arguments as a list
            [self._tmux, "-S", str(self.socket), "-f", "/dev/null", *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def _run_tmux(self, *args: str) -> str:
        done = self._tmux_call(*args)
        if done.returncode != 0:
            raise TerminalError(done.stderr.strip() or "tmux failed")
        return done.stdout

    def _prepare_home(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.home, 0o700)
        for entry in self.home.iterdir():
            if entry.is_symlink():
                entry.unlink()
        for name, target in self.links.items():
            with contextlib.suppress(OSError):
                (self.home / name).symlink_to(target, target_is_directory=True)

    def _ensure(self) -> None:
        if self._tmux_call("has-session", "-t", SESSION).returncode == 0:
            return
        self._prepare_home()
        self.socket.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket.parent, 0o700)
        env = [
            "env",
            "-i",
            f"HOME={self.home}",
            f"PATH={PATH}",
            "TERM=tmux-256color",
            "LANG=C.UTF-8",
            "HISTFILE=",
            "PS1=[$?] \\w \\$ ",
            "bash",
            "--norc",
            "--noprofile",
        ]
        self._run_tmux(
            "new-session",
            "-d",
            "-s",
            SESSION,
            "-x",
            str(self.width),
            "-y",
            str(self.height),
            "-c",
            str(self.home),
            *env,
        )
        self._run_tmux("set-option", "-t", SESSION, "status", "off")
        self._run_tmux("set-option", "-t", SESSION, "history-limit", "5000")
        deadline = time.monotonic() + 2.0
        while not self._capture().strip() and time.monotonic() < deadline:
            time.sleep(0.05)  # until the shell shows its first prompt

    def _info(self) -> tuple[str, str, int]:
        """The foreground program, the current folder and the cursor's line."""
        out = self._run_tmux(
            "display-message",
            "-p",
            "-t",
            SESSION,
            "#{pane_current_command}\t#{pane_current_path}\t#{cursor_y}",
        )
        command, path, cursor = [*out.rstrip("\n").split("\t"), "", "", "0"][:3]
        try:
            line = int(cursor)
        except ValueError:
            line = 0
        return command, path, line

    def _capture(self) -> str:
        return self._run_tmux("capture-pane", "-p", "-J", "-t", SESSION)

    # --- what the agent and the owner can do ---

    def screen(self) -> dict[str, Any]:
        self._ensure()
        text = self._capture()
        command, path, _ = self._info()
        return {
            "screen": text.rstrip(),
            "busy": command not in SHELLS,
            "program": command,
            "folder": path,
        }

    def line(self) -> str:
        """The text on the cursor's line: what pressing Enter would send."""
        self._ensure()
        lines = self._capture().split("\n")
        _, _, row = self._info()
        return lines[row].rstrip() if 0 <= row < len(lines) else ""

    def run(self, command: str, wait: float = 15.0) -> dict[str, Any]:
        command = command.strip()
        if not command:
            raise TerminalError("the command is empty")
        if "\n" in command or "\r" in command or len(command) > MAX_TYPE:
            raise TerminalError("give one command on one line")
        self._ensure()
        stages = readonly_pipeline(command)
        if stages is not None:
            _, folder, _ = self._info()
            return {"output": self._readonly(stages, folder or str(self.home)), "typed": False}
        program, _, _ = self._info()
        if program in SHELLS:
            self._run_tmux("send-keys", "-t", SESSION, "C-e", "C-u")  # clear a half-typed line
        self._run_tmux("send-keys", "-t", SESSION, "-l", "--", command)
        self._run_tmux("send-keys", "-t", SESSION, "Enter")
        settled = self._settle(min(max(wait, 1.0), MAX_WAIT))
        return {**self.screen(), "typed": True, "finished": settled}

    def key(self, name: str) -> dict[str, Any]:
        tmux_key = KEYS.get(name)
        if tmux_key is None:
            raise TerminalError(f"unknown key {name}; use one of {', '.join(KEYS)}")
        self._ensure()
        self._run_tmux("send-keys", "-t", SESSION, tmux_key)
        self._settle(2.0)
        return self.screen()

    def type(self, text: str, enter: bool = False) -> dict[str, Any]:
        """The owner's typing during take-over (the agent uses run)."""
        if len(text) > MAX_TYPE or any(c in text for c in "\r\n"):
            raise TerminalError("type one line at a time")
        self._ensure()
        if text:
            self._run_tmux("send-keys", "-t", SESSION, "-l", "--", text)
        if enter:
            self._run_tmux("send-keys", "-t", SESSION, "Enter")
        time.sleep(0.15)
        return self.screen()

    def close(self) -> None:
        if self._tmux is not None:
            self._tmux_call("kill-server")

    def call(self, op: str, args: dict[str, Any]) -> object:
        if op == "screen":
            return self.screen()
        if op == "line":
            return {"line": self.line()}
        if op == "run":
            wait = args.get("wait", 15.0)
            return self.run(
                str(args.get("command", "")), float(wait) if isinstance(wait, int | float) else 15
            )
        if op == "key":
            return self.key(str(args.get("key", "")))
        if op == "type":
            return self.type(str(args.get("text", "")), bool(args.get("enter", False)))
        raise TerminalError(f"unknown terminal operation {op}")

    # --- helpers ---

    def _settle(self, limit: float) -> bool:
        """Wait until the shell is back at its prompt and the screen stopped changing."""
        deadline = time.monotonic() + limit
        time.sleep(0.2)
        last = None
        while time.monotonic() < deadline:
            program, _, _ = self._info()
            text = self._capture()
            if program in SHELLS and text == last:
                return True
            last = text
            time.sleep(0.25)
        return False

    def _readonly(self, stages: list[list[str]], folder: str) -> str:
        env = {"PATH": PATH, "HOME": str(self.home), "LANG": "C.UTF-8"}
        cwd = folder if os.path.isdir(folder) else str(self.home)
        argvs: list[list[str]] = []
        for program, *args in stages:
            path = shutil.which(program, path=PATH)
            if path is None:
                raise TerminalError(f"{program} isn't installed")
            argvs.append([path, *(a for arg in args for a in self._expand(arg, cwd))])
        procs: list[subprocess.Popen[bytes]] = []
        with tempfile.TemporaryFile() as errors:
            try:
                for i, argv in enumerate(argvs):
                    stdin = procs[-1].stdout if procs else subprocess.DEVNULL
                    procs.append(
                        subprocess.Popen(  # noqa: S603  # an allowlisted program, no shell
                            argv,
                            stdin=stdin,
                            stdout=subprocess.PIPE,
                            stderr=errors,
                            cwd=cwd,
                            env=env,
                        )
                    )
                    if i > 0 and procs[-2].stdout is not None:
                        procs[-2].stdout.close()  # so the earlier one sees a closed pipe
                out = _read_capped(procs[-1], time.monotonic() + READONLY_TIMEOUT)
                for proc in procs:
                    proc.wait(timeout=READONLY_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise TerminalError(
                    f"the command ran longer than {READONLY_TIMEOUT:.0f} seconds"
                ) from None
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            errors.seek(0)
            err = errors.read(MAX_OUTPUT)
        code = procs[-1].returncode
        text = out.decode(errors="replace") + err.decode(errors="replace")
        if code is None or code < 0:
            code = "stopped"
        if len(text) > MAX_OUTPUT:
            text = text[:MAX_OUTPUT] + "\n[output cut off]"
        return f"{text.rstrip()}\n[exit code {code}]"

    def _expand(self, arg: str, cwd: str) -> list[str]:
        if arg == "~" or arg.startswith("~/"):
            arg = str(self.home) + arg[1:]
        if any(c in arg for c in "*?["):
            matches = sorted(glob(arg, root_dir=None if os.path.isabs(arg) else cwd))
            if matches:
                return matches
        return [arg]


def _read_capped(proc: subprocess.Popen[bytes], deadline: float) -> bytes:
    """Read a program's output, up to MAX_OUTPUT bytes and until the deadline."""
    stream = proc.stdout
    if stream is None:
        return b""
    fd = stream.fileno()
    chunks: list[bytes] = []
    size = 0
    while size <= MAX_OUTPUT:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, READONLY_TIMEOUT)
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    stream.close()  # a program still writing gets a broken pipe and stops
    return b"".join(chunks)


def terminal_for(shares: list[Share], transfer_dir: Path, data_dir: Path) -> TerminalHands:
    """The terminal, with links to the shared folders and the phone transfer folders."""
    links = {share.name: share.root for share in shares}
    links.update({name: transfer_dir / name for name in TRANSFER})
    return TerminalHands(data_dir / "terminal", data_dir / "tmux" / "s", links)
