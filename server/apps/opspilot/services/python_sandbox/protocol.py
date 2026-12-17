"""技能沙箱的文件和命令结果。字段与现有调用方读取的名字一致。"""

from dataclasses import dataclass
from typing import Any

FILE_NOT_FOUND = "file_not_found"
PERMISSION_DENIED = "permission_denied"


class FileData(dict):
    def __init__(self, content: str = "", encoding: str = "utf-8", **extra: Any) -> None:
        payload = {"content": content, "encoding": encoding}
        payload.update(extra)
        super().__init__(payload)


def file_info(**fields: Any) -> dict[str, Any]:
    return dict(fields)


@dataclass
class ExecuteResponse:
    output: str
    exit_code: int
    truncated: bool = False


@dataclass
class ReadResult:
    error: str | None = None
    file_data: dict[str, Any] | None = None


@dataclass
class WriteResult:
    error: str | None = None
    path: str | None = None
    files_update: dict[str, Any] | None = None


@dataclass
class EditResult:
    error: str | None = None
    path: str | None = None
    files_update: dict[str, Any] | None = None
    occurrences: int | None = None


@dataclass
class LsResult:
    error: str | None = None
    entries: list[dict[str, Any]] | None = None


@dataclass
class GrepResult:
    error: str | None = None
    matches: list[dict[str, Any]] | None = None


@dataclass
class GlobResult:
    error: str | None = None
    matches: list[dict[str, Any]] | None = None


@dataclass
class FileUploadResponse:
    path: str
    error: str | None = None


@dataclass
class FileDownloadResponse:
    path: str
    content: bytes | None = None
    error: str | None = None


def slice_text(content: str | dict, offset: int, limit: int) -> str | ReadResult:
    if isinstance(content, dict):
        content = content.get("content", "")
    if isinstance(content, list):
        content = "\n".join(content)
    if not isinstance(content, str):
        content = str(content or "")
    if not content or content.strip() == "":
        return content
    lines = content.splitlines(keepends=True)
    if offset >= len(lines):
        return ReadResult(error=f"Line offset {offset} exceeds file length ({len(lines)} lines)")
    window = "".join(lines[offset : offset + limit])
    return window.replace("\r\n", "\n").replace("\r", "\n")


def replace_text(content: str, old_string: str, new_string: str, replace_all: bool = False) -> tuple[str, int] | str:
    occurrences = content.count(old_string)
    if occurrences == 0:
        return f"Error: String not found in file: '{old_string}'"
    if occurrences > 1 and not replace_all:
        return (
            f"Error: String '{old_string}' appears {occurrences} times in file. "
            "Use replace_all=True to replace all instances, or provide a more specific string with surrounding context."
        )
    return content.replace(old_string, new_string), occurrences
