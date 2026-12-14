"""Relationship names that share one IRI in the platform @context.

A broker returns such an attribute under one of the two terms, and which one depends on
the broker (Orion-LD and Coraine pick differently for these pairs), so every reader takes
both. Only one is ever present: they are the same attribute.
"""

RELATIONSHIP_NAMES = {
    "usesTractor": ("usesTractor", "refTractor"),
    "usesImplement": ("usesImplement", "refImplement"),
    "derivedFrom": ("derivedFrom", "refSourceOperation"),
}


def names_of(name: str) -> tuple:
    """Every name the broker may return for `name` (itself first)."""
    return RELATIONSHIP_NAMES.get(name, (name,))
