from typing import List

from apps.core.logger import opspilot_logger as logger
from apps.opspilot.metis.llm.loader.document import Document


class TextLoader:
    def __init__(self, path, load_mode="full"):
        self.path = path
        self.load_mode = load_mode

    def load(self) -> List[Document]:
        logger.info(f"解析TXT文件[{self.path}]")

        docs: List[Document] = []

        with open(self.path, "r", encoding="utf-8") as f:
            if self.load_mode == "full":
                full_text = f.read()
                docs.append(Document(full_text))

        return docs
