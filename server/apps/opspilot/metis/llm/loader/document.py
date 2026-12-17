"""知识库加载结果。正文在 page_content，来源和格式在 metadata。"""

from typing import Any


class Document:
    def __init__(self, page_content: str = "", metadata: dict[str, Any] | None = None, **kwargs: Any) -> None:
        if "page_content" in kwargs:
            page_content = kwargs["page_content"]
        self.page_content = page_content if page_content is not None else ""
        self.metadata = dict(metadata or {})
