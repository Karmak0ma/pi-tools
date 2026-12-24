"""The Porter stemmer, as the ``stemmer`` npm package that pi-dcp searches with.

Another variant of Porter would make a word form match in one and not in the other.
"""

from __future__ import annotations

import re

_STEP2 = {
    "ational": "ate", "tional": "tion", "enci": "ence", "anci": "ance",
    "izer": "ize", "bli": "ble", "alli": "al", "entli": "ent", "eli": "e",
    "ousli": "ous", "ization": "ize", "ation": "ate", "ator": "ate",
    "alism": "al", "iveness": "ive", "fulness": "ful", "ousness": "ous",
    "aliti": "al", "iviti": "ive", "biliti": "ble", "logi": "log",
}  # fmt: skip
_STEP3 = {
    "icate": "ic", "ative": "", "alize": "al", "iciti": "ic", "ical": "ic",
    "ful": "", "ness": "",
}  # fmt: skip

_CONSONANTS = "([^aeiou][^aeiouy]*)"
_VOWELS = "([aeiouy][aeiou]*)"
_GT0 = re.compile(f"^{_CONSONANTS}?{_VOWELS}{_CONSONANTS}")
_EQ1 = re.compile(f"^{_CONSONANTS}?{_VOWELS}{_CONSONANTS}{_VOWELS}?$")
_GT1 = re.compile(f"^{_CONSONANTS}?({_VOWELS}{_CONSONANTS}){{2,}}")
_VOWEL_IN_STEM = re.compile(f"^{_CONSONANTS}?[aeiouy]")
_CONSONANT_LIKE = re.compile(f"^{_CONSONANTS}[aeiouy][^aeiouwxy]$")
_PLURAL_2 = re.compile("^.+?(ss|i)es$")
_PLURAL_1 = re.compile("^.+?[^s]s$")
_DOUBLE = re.compile(r"([^aeiouylsz])\1$")


def _split(suffixes: str) -> re.Pattern[str]:
    return re.compile(f"^(.+?)({suffixes})$")


_EED = _split("eed")
_ED_ING = _split("ed|ing")
_Y = _split("y")
_S2 = _split("|".join(_STEP2))
_S3 = _split("|".join(_STEP3))
_S4 = _split(
    "al|ance|ence|er|ic|able|ible|ant|ement|ment|ent|ou|ism|ate|iti|ous|ive|ize"
)
_ION = re.compile("^(.+?(s|t))(ion)$")
_E = _split("e")


def stem(word: str) -> str:
    result = word.lower()
    if len(result) < 3:
        return result
    # A leading y is a consonant: the capital keeps the patterns from it.
    first_y = result[0] == "y"
    if first_y:
        result = "Y" + result[1:]

    if _PLURAL_2.match(result):
        result = result[:-2]
    elif _PLURAL_1.match(result):
        result = result[:-1]

    if match := _EED.match(result):
        if _GT0.match(match[1]):
            result = result[:-1]
    elif (match := _ED_ING.match(result)) and _VOWEL_IN_STEM.match(match[1]):
        result = match[1]
        if result.endswith(("at", "bl", "iz")):
            result += "e"
        elif _DOUBLE.search(result):
            result = result[:-1]
        elif _CONSONANT_LIKE.match(result):
            result += "e"

    if (match := _Y.match(result)) and _VOWEL_IN_STEM.match(match[1]):
        result = match[1] + "i"
    if (match := _S2.match(result)) and _GT0.match(match[1]):
        result = match[1] + _STEP2[match[2]]
    if (match := _S3.match(result)) and _GT0.match(match[1]):
        result = match[1] + _STEP3[match[2]]

    if match := _S4.match(result):
        if _GT1.match(match[1]):
            result = match[1]
    elif (match := _ION.match(result)) and _GT1.match(match[1]):
        result = match[1]

    if (match := _E.match(result)) and (
        _GT1.match(match[1])
        or (_EQ1.match(match[1]) and not _CONSONANT_LIKE.match(match[1]))
    ):
        result = match[1]
    if result.endswith("ll") and _GT1.match(result):
        result = result[:-1]
    return "y" + result[1:] if first_y else result
