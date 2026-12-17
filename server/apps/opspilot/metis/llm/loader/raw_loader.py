from typing import List

from apps.opspilot.metis.llm.loader.document import Document


class RawLoader:
    def __init__(self, content: str):
        self.content = content

    def load(self) -> List[Document]:
        doc: List[Document] = []
        doc.append(Document(page_content=self.content))
        return doc
