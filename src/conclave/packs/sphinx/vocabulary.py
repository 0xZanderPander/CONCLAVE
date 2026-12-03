"""Sphinx's answer vocabulary.

A research brief states how far the panel can answer the question from the material supplied
and what its models already know -- it never browses or runs tools. Four stances, ordered by how
much they claim:

- ``answered`` -- a clear answer the panel can stand behind;
- ``partial`` -- an answer with named gaps;
- ``contested`` -- credible knowledge points different ways;
- ``cannot_answer`` -- it needs research the panel cannot do; ``missing_evidence`` names it.
"""

from enum import StrEnum


class AnswerStance(StrEnum):
    CANNOT_ANSWER = "cannot_answer"
    CONTESTED = "contested"
    PARTIAL = "partial"
    ANSWERED = "answered"


CLAIM_LEVEL: dict[AnswerStance, int] = {
    AnswerStance.CANNOT_ANSWER: 0,
    AnswerStance.CONTESTED: 1,
    AnswerStance.PARTIAL: 1,
    AnswerStance.ANSWERED: 2,
}
"""How much a stance claims. A merge keeps the stance claiming least."""
