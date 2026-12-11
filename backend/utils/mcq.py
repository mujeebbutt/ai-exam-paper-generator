"""
One definition of "which option is this?" for multiple-choice questions.

Stored format (what the generator is told to write and what we normalise to): the single
capital option letter, e.g. "B". Students/AI may send "b", "B)", "(B)", "B) 4", "B. 4" or the
full option text; all of those resolve to the same letter. Anything else resolves to None —
in particular a word that merely starts with a letter ("Banana") is NOT option B.
"""
import re
from typing import List, Optional

_LETTERS = "ABCDEFGHIJ"
# "B", "b", "(B)", "B)", "B.", "B:", "B) 4", "(B) four", "B - four" — a lone letter, or a letter
# followed by an explicit delimiter. A letter followed directly by more letters ("Banana") never matches.
_LETTER_RE = re.compile(r"^\(?\s*([A-Za-z])\s*(?:\)|\.|:|-|–|—)\s*(.*)$|^\(?\s*([A-Za-z])\s*\)?$", re.DOTALL)
_PREFIX_RE = re.compile(r"^\(?\s*[A-Za-z]\s*(?:\)|\.|:|-|–|—)\s*")


def _strip_prefix(option: str) -> str:
    return _PREFIX_RE.sub("", (option or "").strip(), count=1).strip()


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).casefold()


def to_letter(value, options: Optional[List[str]] = None) -> Optional[str]:
    """Resolve an answer/response to a capital option letter, or None if it can't be resolved."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    n = len(options) if options else 4
    valid = _LETTERS[:max(n, 2)]

    m = _LETTER_RE.match(text)
    if m:
        letter = (m.group(1) or m.group(3)).upper()
        if letter in valid:
            return letter

    if options:
        target = _norm_text(text)
        for i, opt in enumerate(options[:len(_LETTERS)]):
            if target and target in (_norm_text(opt), _norm_text(_strip_prefix(opt))):
                return _LETTERS[i]
    return None


def is_correct(stored_answer, response, options: Optional[List[str]] = None) -> bool:
    expected = to_letter(stored_answer, options)
    given = to_letter(response, options)
    return expected is not None and expected == given


def normalize_answer(answer, options: Optional[List[str]] = None) -> str:
    """The value to store: the letter when it can be worked out, otherwise the original text."""
    letter = to_letter(answer, options)
    return letter if letter else ("" if answer is None else str(answer))
