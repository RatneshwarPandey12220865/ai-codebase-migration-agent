# -*- coding: utf-8 -*-
"""String helpers (legacy Python 2 code)."""


def normalize(value):
    """Collapse whitespace and lowercase any string-like value."""
    if not isinstance(value, basestring):
        value = unicode(value)
    return u" ".join(value.split()).lower()


def word_counts(text):
    counts = {}
    for word in normalize(text).split():
        if counts.has_key(word):
            counts[word] += 1
        else:
            counts[word] = 1
    return counts


def top_words(text, n=3):
    counts = word_counts(text)
    pairs = [(word, count) for word, count in counts.iteritems()]
    pairs.sort(key=lambda p: (-p[1], p[0]))
    return pairs[:n]
