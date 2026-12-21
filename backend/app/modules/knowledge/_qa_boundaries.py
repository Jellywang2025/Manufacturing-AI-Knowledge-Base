"""问答原文的括注和引语边界。"""

from collections.abc import Iterator
from unicodedata import normalize

CLOSING_BRACKETS = {"(": ")", "[": "]", "{": "}", "【": "】", "〔": "〕"}
PAIRED_MARKS = {
    **CLOSING_BRACKETS, "「": "」", "『": "』", "〈": "〉", "《": "》", "“": "”", "‘": "’",
    '"': '"', "'": "'",
}


def has_ascii_word_neighbors(text: str, index: int) -> bool:
    if not 0 < index < len(text) - 1:
        return False
    neighbors = normalize("NFKC", text[index - 1] + text[index + 1])
    return neighbors.isascii() and neighbors.isalnum()


def outer_positions(text: str, endings: list[str]) -> Iterator[int]:
    for index, char in enumerate(normalize("NFKC", char) for char in text):
        if char in "'’" and has_ascii_word_neighbors(text, index):
            if not endings:
                yield index
            continue
        if endings and char == endings[-1]:
            endings.pop()
        elif closing := PAIRED_MARKS.get(char):
            endings.append(closing)
        elif not endings:
            yield index
