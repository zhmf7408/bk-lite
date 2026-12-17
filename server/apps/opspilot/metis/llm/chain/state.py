from typing import Annotated, TypedDict


def add_messages(left, right):
    return list(left or []) + list(right or [])


class BasicState(TypedDict):
    messages: Annotated[list, add_messages]
