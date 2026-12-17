"""内存文件表上的字面量搜索和 glob。MinIO 后端用它列出和查找对象。"""

from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import PurePosixPath

from apps.opspilot.services.python_sandbox.protocol import FileData, GrepResult


def content_text(file_data) -> str:
    content = file_data["content"]
    if isinstance(content, list):
        return "\n".join(content)
    return content


def create_file_data(content: str, created_at: str | None = None, encoding: str = "utf-8") -> FileData:
    now = datetime.now(UTC).isoformat()
    return FileData(content=content, encoding=encoding, created_at=created_at or now, modified_at=now)


def update_file_data(file_data, content: str) -> FileData:
    return FileData(
        content=content,
        encoding=file_data.get("encoding", "utf-8"),
        created_at=file_data.get("created_at", ""),
        modified_at=datetime.now(UTC).isoformat(),
    )


def _normalize_path(path: str | None) -> str:
    text = path or "/"
    if not text.strip():
        raise ValueError("Path cannot be empty")
    normalized = text if text.startswith("/") else "/" + text
    if normalized != "/" and normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    return normalized


def _filter_files(files: dict, normalized_path: str) -> dict:
    if normalized_path in files:
        return {normalized_path: files[normalized_path]}
    if normalized_path == "/":
        return {path: data for path, data in files.items() if path.startswith("/")}
    prefix = normalized_path + "/"
    return {path: data for path, data in files.items() if path.startswith(prefix)}


def grep_matches_from_files(files: dict, pattern: str, path: str | None = None, glob: str | None = None) -> GrepResult:
    try:
        normalized = _normalize_path(path)
    except ValueError:
        return GrepResult(matches=[])
    selected = _filter_files(files, normalized)
    if glob:
        selected = {file_path: data for file_path, data in selected.items() if fnmatch(PurePosixPath(file_path).name, glob)}
    matches = []
    for file_path, file_data in selected.items():
        for number, line in enumerate(content_text(file_data).split("\n"), 1):
            if pattern in line:
                matches.append({"path": file_path, "line": number, "text": line})
    return GrepResult(matches=matches)


def glob_search_files(files: dict, pattern: str, path: str | None = None) -> str:
    try:
        normalized = _normalize_path(path)
    except ValueError:
        return "No files found"
    selected = _filter_files(files, normalized)
    effective = pattern.lstrip("/")
    found = []
    for file_path, file_data in selected.items():
        if normalized == "/":
            relative = file_path[1:]
        elif file_path == normalized:
            relative = file_path.split("/")[-1]
        else:
            relative = file_path[len(normalized) + 1 :]
        if PurePosixPath(relative).match(effective):
            found.append((file_path, file_data.get("modified_at", "")))
    if not found:
        return "No files found"
    found.sort(key=lambda item: item[1], reverse=True)
    return "\n".join(file_path for file_path, _modified in found)
