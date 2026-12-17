"""本机目录上的读、写、改、列、搜和执行。路径停在根目录里面。"""

import os
import subprocess
import uuid
from pathlib import Path, PurePosixPath

from apps.opspilot.services.python_sandbox.protocol import (
    EditResult,
    ExecuteResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
    replace_text,
    slice_text,
)

_BINARY_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def file_kind(path: str) -> str:
    suffix = PurePosixPath(str(path).replace("\\", "/")).suffix.lower()
    if suffix in _BINARY_EXTENSIONS:
        return "image"
    return "text"


class LocalWorkspaceBackend:
    def __init__(self, root_dir, virtual_mode=False, inherit_env=True, env=None, timeout=120, max_output_bytes=100_000):
        self.cwd = Path(root_dir).resolve()
        self.root_dir = self.cwd
        self.virtual_mode = virtual_mode
        self.id = uuid.uuid4().hex
        self._default_timeout = timeout
        self._max_output_bytes = max_output_bytes
        self._env = dict(os.environ) if inherit_env else {}
        if env:
            self._env.update(env)

    def _resolve_path(self, key: str) -> Path:
        if self.virtual_mode:
            virtual = key if str(key).startswith("/") else "/" + str(key)
            if ".." in virtual.split("/") or virtual.startswith("~"):
                raise ValueError("Path traversal not allowed")
            full = (self.cwd / virtual.lstrip("/")).resolve()
            try:
                full.relative_to(self.cwd)
            except ValueError:
                raise ValueError(f"Path:{full} outside root directory: {self.cwd}") from None
            return full
        path = Path(key)
        if path.is_absolute():
            return path
        return (self.cwd / path).resolve()

    def _to_virtual_path(self, path: Path) -> str:
        return "/" + path.resolve().relative_to(self.cwd).as_posix()

    def _shown(self, path: Path) -> str:
        if not self.virtual_mode:
            return str(path)
        try:
            return self._to_virtual_path(path)
        except (ValueError, OSError):
            return path.name or "/"

    def ls(self, path: str) -> LsResult:
        try:
            directory = self._resolve_path(path)
        except (OSError, RuntimeError) as exc:
            return LsResult(error=f"Cannot list '{path}': {exc}")
        if not directory.exists():
            return LsResult(error=f"Path '{path}': path_not_found")
        if not directory.is_dir():
            return LsResult(error=f"Path '{path}': not_a_directory")
        entries = []
        for child in sorted(directory.iterdir(), key=lambda item: item.name):
            entries.append({"path": self._shown(child), "is_dir": child.is_dir()})
        return LsResult(entries=entries)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        try:
            resolved = self._resolve_path(file_path)
        except (OSError, RuntimeError) as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")
        if resolved.is_symlink() or not resolved.is_file():
            return ReadResult(error=f"File '{file_path}' not found")
        try:
            if file_kind(file_path) != "text":
                import base64

                encoded = base64.standard_b64encode(resolved.read_bytes()).decode("ascii")
                return ReadResult(file_data={"content": encoded, "encoding": "base64"})
            content = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")
        window = slice_text(content, offset, limit)
        if isinstance(window, ReadResult):
            return window
        return ReadResult(file_data={"content": window, "encoding": "utf-8"})

    def write(self, file_path: str, content: str) -> WriteResult:
        try:
            resolved = self._resolve_path(file_path)
        except (OSError, RuntimeError) as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")
        try:
            if resolved.exists():
                return WriteResult(
                    error=f"Cannot write to {file_path} because it already exists. Read and then make an edit, or write to a new path."
                )
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content, encoding="utf-8", newline="")
        except (OSError, UnicodeEncodeError) as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")
        return WriteResult(path=file_path)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        try:
            resolved = self._resolve_path(file_path)
        except (OSError, RuntimeError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        if resolved.is_symlink() or not resolved.is_file():
            return EditResult(error=f"Error: File '{file_path}' not found")
        try:
            content = resolved.read_text(encoding="utf-8")
            old = old_string.replace("\r\n", "\n").replace("\r", "\n")
            new = new_string.replace("\r\n", "\n").replace("\r", "\n")
            result = replace_text(content, old, new, replace_all)
            if isinstance(result, str):
                return EditResult(error=result)
            new_content, occurrences = result
            resolved.write_text(new_content, encoding="utf-8", newline="")
        except (OSError, UnicodeError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        return EditResult(path=file_path, occurrences=int(occurrences))

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None) -> GrepResult:
        try:
            root = self._resolve_path(path or "/")
        except (OSError, RuntimeError) as exc:
            return GrepResult(error=str(exc), matches=[])
        matches = []
        files = [root] if root.is_file() else [item for item in root.rglob("*") if item.is_file() and not item.is_symlink()]
        for item in files:
            if glob and not PurePosixPath(item.name).match(glob):
                continue
            try:
                text = item.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pattern in line:
                    matches.append({"path": self._shown(item), "line": number, "text": line})
        return GrepResult(matches=matches)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        try:
            root = self._resolve_path(path or "/")
        except (OSError, RuntimeError) as exc:
            return GlobResult(error=str(exc), matches=[])
        matches = []
        if root.is_dir():
            for item in root.rglob("*"):
                if not item.is_file():
                    continue
                relative = item.relative_to(root).as_posix()
                if PurePosixPath(relative).match(pattern):
                    matches.append({"path": self._shown(item), "is_dir": False})
        return GlobResult(matches=matches)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        if not command or not isinstance(command, str):
            return ExecuteResponse(output="Error: Command must be a non-empty string.", exit_code=1, truncated=False)
        limit = timeout if timeout is not None else self._default_timeout
        try:
            result = subprocess.run(
                command,
                check=False,
                shell=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
                env=self._env,
                cwd=str(self.cwd),
            )
        except subprocess.TimeoutExpired:
            return ExecuteResponse(output=f"Error: Command timed out after {limit} seconds.", exit_code=124, truncated=False)
        except OSError as exc:
            return ExecuteResponse(output=f"Error executing command ({type(exc).__name__}): {exc}", exit_code=1, truncated=False)
        output = result.stdout or ""
        if result.stderr:
            output = (output + "\n" + result.stderr).strip()
        return ExecuteResponse(output=output or "<no output>", exit_code=result.returncode, truncated=False)
