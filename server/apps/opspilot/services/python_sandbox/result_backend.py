"""将结果文件路由到当前任务工作区，不授予执行权限。"""

import asyncio
from pathlib import Path

from apps.opspilot.services.python_sandbox.protocol import EditResult, GlobResult, GrepResult, LsResult, ReadResult, WriteResult
from apps.opspilot.services.python_sandbox.workspace_backend import LocalWorkspaceBackend

from .runtime import SandboxUnavailable

RESULT_PATH = "/large_tool_results/"
RESULT_READ_TOOLS = frozenset({"read_file", "grep"})


def is_result_read(call):
    name = call.get("name")
    args = call.get("args") or {}
    path = args.get("file_path") if name == "read_file" else args.get("path")
    return name in RESULT_READ_TOOLS and isinstance(path, str) and path.startswith(RESULT_PATH) and ".." not in Path(path).parts


class RunResultBackend:
    """原生文件读写/检索实现，加上任务关闭与路径检查。"""

    def __init__(self, sandbox):
        self.sandbox = sandbox
        self.root = Path(sandbox.workspace) / "large_tool_results"
        self.root.mkdir(exist_ok=True)
        self.backend = LocalWorkspaceBackend(root_dir=self.root, virtual_mode=True)

    def _check(self, path):
        path = path or "/"
        if ".." in Path(path).parts or "~" in path:
            raise ValueError("结果文件路径无效")
        target = self.root / path.lstrip("/")
        self.sandbox._file_path(str(target))
        if not target.resolve().is_relative_to(self.root):
            raise ValueError("只能访问本次任务的结果文件")

    def _call(self, method, result_type, path, *args, **kwargs):
        with self.sandbox._lock:
            try:
                self._check(path)
            except (ValueError, SandboxUnavailable):
                return result_type(error="结果文件不可用或不属于当前任务")
            return getattr(self.backend, method)(*args, **kwargs)

    def read(self, file_path, offset=0, limit=2000):
        return self._call("read", ReadResult, file_path, file_path, offset, limit)

    def grep(self, pattern, path=None, glob=None):
        return self._call("grep", GrepResult, path, pattern, path, glob)

    def ls(self, path):
        return self._call("ls", LsResult, path, path)

    def glob(self, pattern, path=None):
        return self._call("glob", GlobResult, path, pattern, path)

    def write(self, file_path, content):
        return self._call("write", WriteResult, file_path, file_path, content)

    def edit(self, file_path, old_string, new_string, replace_all=False):
        return EditResult(error="工具结果只读")


class RoutedBackend:
    """按最长前缀把路径交给对应后端，并剥掉这段前缀。"""

    def __init__(self, default, routes):
        self.default = default
        self.routes = sorted(routes.items(), key=lambda item: len(item[0]), reverse=True)

    def _target(self, path):
        text = str(path or "")
        for prefix, backend in self.routes:
            bare = prefix.rstrip("/")
            if text == bare:
                return backend, "/"
            normalized = prefix if prefix.endswith("/") else prefix + "/"
            if text.startswith(normalized):
                suffix = text[len(normalized) :]
                return backend, f"/{suffix}" if suffix else "/"
        return self.default, text

    def read(self, file_path, offset=0, limit=2000):
        backend, path = self._target(file_path)
        return backend.read(path, offset, limit)

    def write(self, file_path, content):
        backend, path = self._target(file_path)
        return backend.write(path, content)

    def edit(self, file_path, old_string, new_string, replace_all=False):
        backend, path = self._target(file_path)
        return backend.edit(path, old_string, new_string, replace_all)

    def ls(self, path):
        backend, routed = self._target(path)
        return backend.ls(routed)

    def grep(self, pattern, path=None, glob=None):
        backend, routed = self._target(path or "/")
        return backend.grep(pattern, routed, glob)

    def glob(self, pattern, path=None):
        backend, routed = self._target(path or "/")
        return backend.glob(pattern, routed)

    def execute(self, command, *, timeout=None):
        return self.default.execute(command, timeout=timeout)

    async def aread(self, file_path, offset=0, limit=2000):
        return await asyncio.to_thread(self.read, file_path, offset, limit)

    async def awrite(self, file_path, content):
        return await asyncio.to_thread(self.write, file_path, content)

    async def aedit(self, file_path, old_string, new_string, replace_all=False):
        return await asyncio.to_thread(self.edit, file_path, old_string, new_string, replace_all)

    async def als(self, path):
        return await asyncio.to_thread(self.ls, path)

    async def agrep(self, pattern, path=None, glob=None):
        return await asyncio.to_thread(self.grep, pattern, path, glob)

    async def aglob(self, pattern, path=None):
        return await asyncio.to_thread(self.glob, pattern, path)

    async def aexecute(self, command, *, timeout=None):
        return await asyncio.to_thread(self.execute, command, timeout=timeout)


def build_result_backend(sandbox, skill_backend=None):
    results = RunResultBackend(sandbox)
    return RoutedBackend(default=skill_backend or results, routes={RESULT_PATH: results})
