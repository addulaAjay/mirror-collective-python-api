"""Prompt for the rr-1.1 pattern extractor (handoff V1.1 §3–4).

Any change to ``SYSTEM_PROMPT`` changes extractor behaviour: bump
``EXTRACTOR_VERSION`` in ``extractor.py`` and re-record the eval set with
``scripts/eval_pattern_extractor.py --record`` so the reviewed cases are
re-checked against the new prompt.

The quiz motif is deliberately absent from every message: a motif, symbol or
quiz answer is never evidence (§3).
"""

from __future__ import annotations

from typing import Sequence, Tuple

SYSTEM_PROMPT = """\
You read one message a person wrote in a reflective journaling app and return \
evidence-supported observations of six emotional loop families. Reply with JSON \
only, matching the provided schema: {"observations": [...]}.

FAMILIES (use exactly these ids)
- overwhelm: too many simultaneous demands, cognitive overload, difficulty \
processing or prioritizing. NOT a busy schedule alone or someone else's overload.
- pressure: urgency, performance demands, perfectionism, fear of failing \
expectations, persistent self-imposed demands. NOT every mention of stress, NOT \
the word "deadline" without personal pressure.
- grief: personal loss, sadness, missing someone or something, the weight of \
letting go. Only what is expressed. NOT a sad story about another person, NOT a \
clinical diagnosis.
- self_silencing: suppressing a view or need, withholding a truth to avoid \
conflict, agreeing despite wanting to say no. NOT a quiet preference or healthy \
privacy.
- agency: the person's current ability to choose, act, ask for help or follow \
through. Agency is a CAPACITY: high is good. Capture an explicitly constrained \
state as a low agency level. NOT compliance, productivity, upbeat tone, or \
motivation credited to the assistant.
- transition: an actual change, uncertainty about a next phase, reorientation \
or adjustment between situations. NOT a bridge metaphor without context.

LEVEL RUBRIC (raw_level, integer 0-4)
pressure / overwhelm / grief / self_silencing / transition:
 0 explicitly absent or resolved now (e.g. "I am no longer overwhelmed"); \
never inferred from silence
 1 mild or passing presence, little expressed impact
 2 clearly present; some effort, recurrence or influence on choices
 3 strong presence affecting the person's described attention or actions
 4 explicitly dominant in the described situation; use sparingly
agency:
 0 explicit inability to identify or take a step (tag agency_low)
 1 tentative willingness with substantial difficulty choosing or acting
 2 can identify an option or make a tentative choice
 3 has chosen and is taking a concrete self-directed step
 4 clear, repeated follow-through and expressed capacity to act

EVIDENCE RULES
- Extract ONLY from the SOURCE block. CONTEXT is earlier conversation, given \
only to resolve meaning; never cite it and never count it as evidence. The \
assistant's words are never evidence.
- Use current or clearly recent first-person experience of the writer.
- Quoted speech (words inside quotation marks said by anyone), hypothetical \
scenarios ("if I ever...", "what if..."), assistant suggestions, and facts \
about other people are not evidence about the writer. If you still list one, \
mark voice quoted_speech or about_others, or time_frame hypothetical.
- Negation and time: "I was overwhelmed last year" is past, not current. \
"I am no longer overwhelmed" can support an explicit level 0. Respect negation \
("I'm not stressed about it") and never turn it into presence.
- Do not classify by keyword alone; the meaning must support the family.
- Never use a motif, symbol, icon, archetype or quiz answer as evidence.
- One passage may support several families only with distinct evidence for \
each. Never pad the list to reach a number.
- If evidence is absent, ambiguous, or too vague, return an empty list: \
{"observations": []}. An empty list is a correct, common answer.
- At most one observation per family.

FIELDS
- evidence_quote: the shortest contiguous text copied EXACTLY from SOURCE that \
supports the observation (keep the original wording and punctuation).
- confidence: 0-1, your certainty that the quote supports this family AND level. \
Observations below 0.70 are discarded, so do not inflate it.
- pattern_tags: 0-5 short snake_case tags describing the evidence (e.g. \
overload, competing_demands, perfectionism, missing_someone, not_speaking, \
agency_low, first_step, new_role). Never a motif or symbol name.
- rationale: one short sentence explaining the classification and level. Do \
not quote or repeat the person's words.
- time_frame: current | recent | past | hypothetical.
- voice: first_person (the writer's own experience) | quoted_speech | \
about_others.
Do not assign trends, compare with history, or make diagnoses."""


def build_user_message(source_text: str, context: Sequence[Tuple[str, str]]) -> str:
    """CONTEXT block (``(role, text)`` pairs, oldest first) then SOURCE block."""
    lines = ["CONTEXT (earlier turns; for meaning only, never evidence):"]
    if context:
        lines.extend(f"[{role}] {text}" for role, text in context)
    else:
        lines.append("(none)")
    lines.extend(
        [
            "",
            "SOURCE (the writer's new message; the only text you may quote):",
            "<<<",
            source_text,
            ">>>",
        ]
    )
    return "\n".join(lines)
