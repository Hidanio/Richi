"""Russian and English stemming for recall matching. Standard library only.

Implements the Snowball Russian and Snowball English ("Porter2") algorithms as
published at https://snowballstem.org/algorithms/ (no Snowball source code is
copied). Stems are used for exact equality only, never as identifiers: callers
stem plain alphabetic words and leave IDs, issue keys, numbers and compound
tokens such as device_id or on-call untouched.
"""

from functools import lru_cache


VERSION = "1"
MIN_LENGTH = 3

RU_VOWELS = set("аеиоуыэюя")
RU_LETTERS = set("абвгдежзийклмнопрстуфхцчшщъыьэюяё")
PERFECTIVE_GERUND = (("в", "вши", "вшись"), ("ив", "ивши", "ившись", "ыв", "ывши", "ывшись"))
ADJECTIVE = ("ее", "ие", "ые", "ое", "ими", "ыми", "ей", "ий", "ый", "ой", "ем", "им", "ым", "ом",
             "его", "ого", "ему", "ому", "их", "ых", "ую", "юю", "ая", "яя", "ою", "ею")
PARTICIPLE = (("ем", "нн", "вш", "ющ", "щ"), ("ивш", "ывш", "ующ"))
REFLEXIVE = ("ся", "сь")
VERB = (("ла", "на", "ете", "йте", "ли", "й", "л", "ем", "н", "ло", "но", "ет", "ют", "ны", "ть", "ешь", "нно"),
        ("ила", "ыла", "ена", "ейте", "уйте", "ите", "или", "ыли", "ей", "уй", "ил", "ыл", "им", "ым", "ен",
         "ило", "ыло", "ено", "ят", "ует", "уют", "ит", "ыт", "ены", "ить", "ыть", "ишь", "ую", "ю"))
NOUN = ("а", "ев", "ов", "ие", "ье", "е", "иями", "ями", "ами", "еи", "ии", "и", "ией", "ей", "ой", "ий",
        "й", "иям", "ям", "ием", "ем", "ам", "ом", "о", "у", "ах", "иях", "ях", "ы", "ь", "ию", "ью", "ю",
        "ия", "ья", "я")


def _russian_regions(word):
    rv = r1 = r2 = len(word)
    for index, char in enumerate(word):
        if char in RU_VOWELS:
            rv = index + 1
            break
    for index in range(1, len(word)):
        if word[index] not in RU_VOWELS and word[index - 1] in RU_VOWELS:
            r1 = index + 1
            break
    for index in range(r1 + 1, len(word)):
        if word[index] not in RU_VOWELS and word[index - 1] in RU_VOWELS:
            r2 = index + 1
            break
    return rv, r2


def _longest(word, start, suffixes):
    best = None
    for suffix in suffixes:
        if word.endswith(suffix) and len(word) - len(suffix) >= start and (best is None or len(suffix) > len(best)):
            best = suffix
    return best


def _remove_group(word, rv, groups):
    """Longest suffix wins; a first-group suffix must follow а or я inside RV."""
    first, second = groups
    suffix = _longest(word, rv, first + second)
    if suffix is None:
        return None
    position = len(word) - len(suffix)
    if suffix in first and suffix not in second:
        return word[:position] if position - 1 >= rv and word[position - 1] in "ая" else None
    return word[:position]


def russian(word):
    word = word.casefold().replace("ё", "е")
    rv, r2 = _russian_regions(word)
    removed = _remove_group(word, rv, PERFECTIVE_GERUND)
    if removed is not None:
        word = removed
    else:
        suffix = _longest(word, rv, REFLEXIVE)
        if suffix:
            word = word[:-len(suffix)]
        suffix = _longest(word, rv, ADJECTIVE)
        if suffix:
            word = word[:-len(suffix)]
            removed = _remove_group(word, rv, PARTICIPLE)
            if removed is not None:
                word = removed
        else:
            removed = _remove_group(word, rv, VERB)
            if removed is not None:
                word = removed
            else:
                suffix = _longest(word, rv, NOUN)
                if suffix:
                    word = word[:-len(suffix)]
    if word.endswith("и") and len(word) - 1 >= rv:
        word = word[:-1]
    suffix = _longest(word, max(r2, rv), ("ост", "ость"))
    if suffix:
        word = word[:-len(suffix)]
    suffix = _longest(word, rv, ("ейше", "ейш"))
    if suffix:
        word = word[:-len(suffix)]
        if word.endswith("нн") and len(word) - 2 >= rv:
            word = word[:-1]
    elif word.endswith("нн") and len(word) - 2 >= rv:
        word = word[:-1]
    elif word.endswith("ь") and len(word) - 1 >= rv:
        word = word[:-1]
    return word


EN_VOWELS = set("aeiouy")
DOUBLES = ("bb", "dd", "ff", "gg", "mm", "nn", "pp", "rr", "tt")
LI_ENDINGS = set("cdeghkmnrt")
EN_EXCEPTIONS = {"skis": "ski", "skies": "sky", "dying": "die", "lying": "lie", "tying": "tie",
                 "idly": "idl", "gently": "gentl", "ugly": "ugli", "early": "earli", "only": "onli",
                 "singly": "singl", "sky": "sky", "news": "news", "howe": "howe", "atlas": "atlas",
                 "cosmos": "cosmos", "bias": "bias", "andes": "andes"}
EN_INVARIANT_AFTER_1A = {"inning", "outing", "canning", "herring", "earring", "proceed", "exceed", "succeed"}
STEP2 = sorted((("ational", "ate"), ("tional", "tion"), ("enci", "ence"), ("anci", "ance"), ("abli", "able"),
                ("entli", "ent"), ("ization", "ize"), ("izer", "ize"), ("ation", "ate"), ("ator", "ate"),
                ("alism", "al"), ("aliti", "al"), ("alli", "al"), ("fulness", "ful"), ("ousli", "ous"),
                ("ousness", "ous"), ("iveness", "ive"), ("iviti", "ive"), ("biliti", "ble"), ("bli", "ble"),
                ("fulli", "ful"), ("lessli", "less"), ("ogi", "og"), ("li", "")), key=lambda pair: -len(pair[0]))
STEP3 = sorted((("ational", "ate"), ("tional", "tion"), ("alize", "al"), ("icate", "ic"), ("iciti", "ic"),
                ("ical", "ic"), ("ful", ""), ("ness", ""), ("ative", "")), key=lambda pair: -len(pair[0]))
STEP4 = sorted(("al", "ance", "ence", "er", "ic", "able", "ible", "ant", "ement", "ment", "ent", "ism", "ate",
                "iti", "ous", "ive", "ize", "ion"), key=len, reverse=True)


def _vowel(char):
    return char in EN_VOWELS


def _english_regions(word):
    r1 = len(word)
    for prefix in ("gener", "commun", "arsen"):
        if word.startswith(prefix):
            r1 = len(prefix)
            break
    else:
        for index in range(1, len(word)):
            if not _vowel(word[index]) and _vowel(word[index - 1]):
                r1 = index + 1
                break
    r2 = len(word)
    for index in range(r1 + 1, len(word)):
        if not _vowel(word[index]) and _vowel(word[index - 1]):
            r2 = index + 1
            break
    return r1, r2


def _short_syllable_end(word):
    if len(word) >= 3 and not _vowel(word[-3]) and _vowel(word[-2]) and not _vowel(word[-1]) and word[-1] not in "wxY":
        return True
    return len(word) == 2 and _vowel(word[0]) and not _vowel(word[1])


def english(word):
    word = word.casefold()
    if len(word) <= 2:
        return word
    if word in EN_EXCEPTIONS:
        return EN_EXCEPTIONS[word]
    letters = list(word)
    if letters[0] == "y":
        letters[0] = "Y"
    for index in range(1, len(letters)):
        if letters[index] == "y" and _vowel(letters[index - 1]):
            letters[index] = "Y"
    word = "".join(letters)
    r1, r2 = _english_regions(word)
    if word.endswith("sses"):
        word = word[:-2]
    elif word.endswith(("ied", "ies")):
        word = word[:-2] if len(word) > 4 else word[:-1]
    elif word.endswith(("us", "ss")):
        pass
    elif word.endswith("s") and any(_vowel(char) for char in word[:-2]):
        word = word[:-1]
    if word in EN_INVARIANT_AFTER_1A:
        return word
    for suffix in ("eedly", "eed"):
        if word.endswith(suffix):
            if len(word) - len(suffix) >= r1:
                word = word[:-len(suffix)] + "ee"
            break
    else:
        for suffix in ("ingly", "edly", "ing", "ed"):
            if word.endswith(suffix):
                stem = word[:-len(suffix)]
                if any(_vowel(char) for char in stem):
                    word = stem
                    if word.endswith(("at", "bl", "iz")):
                        word += "e"
                    elif word.endswith(DOUBLES):
                        word = word[:-1]
                    elif _short_syllable_end(word) and r1 >= len(word):
                        word += "e"
                break
    if len(word) > 2 and word[-1] in "yY" and not _vowel(word[-2]):
        word = word[:-1] + "i"
    for suffix, replacement in STEP2:
        if word.endswith(suffix):
            if len(word) - len(suffix) >= r1:
                if suffix == "ogi" and not word[:-3].endswith("l"):
                    break
                if suffix == "li" and not (len(word) >= 3 and word[-3] in LI_ENDINGS):
                    break
                word = word[:-len(suffix)] + replacement
            break
    for suffix, replacement in STEP3:
        if word.endswith(suffix):
            if len(word) - len(suffix) >= r1 and not (suffix == "ative" and len(word) - len(suffix) < r2):
                word = word[:-len(suffix)] + replacement
            break
    for suffix in STEP4:
        if word.endswith(suffix):
            if len(word) - len(suffix) >= r2:
                if suffix != "ion":
                    word = word[:-len(suffix)]
                elif len(word) >= 4 and word[-4] in "st":
                    word = word[:-3]
            break
    if word.endswith("e"):
        if len(word) - 1 >= r2 or (len(word) - 1 >= r1 and not _short_syllable_end(word[:-1])):
            word = word[:-1]
    elif word.endswith("l") and len(word) - 1 >= r2 and word[:-1].endswith("l"):
        word = word[:-1]
    return word.replace("Y", "y")


@lru_cache(maxsize=65536)
def stem(word):
    """Stem one normalized word, or return it unchanged when it is not a plain word.

    Only purely Cyrillic or purely ASCII alphabetic words of at least three letters
    are stemmed. Mixed-script words, digits and compound tokens stay as they are.
    """
    if len(word) < MIN_LENGTH or not word.isalpha():
        return word
    if all(char in RU_LETTERS for char in word):
        return russian(word)
    if word.isascii():
        return english(word)
    return word
