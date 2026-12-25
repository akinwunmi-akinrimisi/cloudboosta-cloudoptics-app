"""The six design-partner questions (PRD v2 stage 3c), word for word, numbered 1 to 6.

The canonical source of their wording in the repo. Approved by the founder on 15 Dec 2026 as
decision 4 of the product angles review of that date ("Agree the six questions we ask the
design partners"); PRD v2 change log, 15 Dec 2026: "Six design-partner questions approved".
docs/design-partner-kit.md repeats them, and a test keeps the two identical (ADR-034).

Answers are stored by question number (``design_partner_answer.question``), never by wording,
so a later change of wording keeps the answers already recorded with their question.
"""

from __future__ import annotations

QUESTIONS: dict[int, str] = {
    1: "What rate did your bank or card charge on last month's cloud bill, and do you know it?",
    2: "Are you on startup credits? When do they end, and what will the first real bill be?",
    3: "Has a cloud charge ever been declined, or hit a card limit?",
    4: (
        "Would you give a second read-only role that sees settings (not data) for a "
        "cost-per-application map?"
    ),
    5: "Does the CBN rule on payment data, or Kenya's transfer guidance, affect where you host?",
    6: "What would you pay a month, in naira, and how would you prefer to pay?",
}

#: The longest answer kept, in characters (``char_length``, the same as Python's ``len``). An
#: answer is a short note of what the partner said, not a transcript (data minimisation).
ANSWER_MAX_CHARS = 2000
