"""The condition engine: one evaluator, no vendor knowledge.

WHAT THIS REPLACES. Recognising a machine notification used to mean adding a hand-written
rule to a JS code box - one bespoke function per product, extendable only by a developer,
growing forever, and invisible to the people who actually know the fleet.

THE AUTHORITY IS A TICKET AUTOMATION SUBJECT (2026-12-30). For an incoming notification it
asks: does an APPROVED, enabled subject with rule_kind="notification" declare how to
recognise this? If one does, its `disposition` is the ruling - deterministic, no model call,
same answer every time. If it also carries a `condition_key`, the recurrence ledger decides
whether this is the first time (tell the customer, once) or a repeat of something already
tracked (suppress it against the tracker). Attached procedures are GUIDANCE: they supply
the fix and verification text, never the authority.

WHAT IT DELIBERATELY IS NOT. `match` is declarative: patterns and required phrases. Never an
expression to evaluate. A procedure whose matching logic cannot be read by the person
approving it is not reviewable, and we would have rebuilt the code box with extra steps.

MANDATE notes: the ruling is code (§4.8) driven by human-approved data; nothing here writes
to a customer, and suppression always leaves a tracker open and a note behind (§4.9).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("trmm")

# A pattern from a data row is still a pattern: cap it, compile it defensively, and let a
# bad row disable itself rather than take the poller down.
MAX_PATTERN = 400
# Raised from 25 (owner, 2026-09-25). A subject that covers a whole family of tickets - "a
# customer is asking us to judge a suspicious email" - legitimately needs dozens of phrases,
# and the cap was quietly eating them. Substring tests are cheap; the cap is only here so a
# runaway data row cannot make the poller crawl.
MAX_PHRASES = 120


def _rx(pattern: str) -> Optional[re.Pattern]:
    if not pattern or len(pattern) > MAX_PATTERN:
        logger.warning("ai_conditions: pattern ignored (over %s chars): %.60s", MAX_PATTERN, pattern)
        return None
    try:
        return re.compile(pattern, re.I | re.M)
    except re.error as e:
        logger.warning("ai_conditions: pattern ignored (bad regex: %s): %.60s", e, pattern)
        return None


def _phrases(v: Any, key: str = "") -> List[str]:
    """Phrases from a data row, capped - but NEVER silently.

    Truncation here is not cosmetic, and which way it fails depends on the key. Losing an
    entry from body_any/body_all NARROWS a rule (it stops firing - annoying, visible).
    Losing one from body_none WIDENS it: a disqualifier that was meant to keep a ticket away
    from the AI just stops applying, and nothing says so. That is how "i clicked the link and
    entered my password" - an incident that must reach a human - silently became eligible for
    an automated reassuring reply. So: disqualifiers are never truncated, and any cap that
    does bite is logged loudly instead of being swallowed.
    """
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out = [str(x) for x in v if str(x).strip()]
    if key == "body_none":
        return out                      # safety list: honour every entry
    if len(out) > MAX_PHRASES:
        logger.warning(
            "ai_conditions: %s truncated from %s to %s phrases - the rule is narrower than written",
            key or "phrase list", len(out), MAX_PHRASES,
        )
        out = out[:MAX_PHRASES]
    return out


def evaluate_match(spec: Dict[str, Any], *, subject: str, body: str, sender: str) -> Tuple[bool, Dict[str, str]]:
    """Declarative recognition. Returns (matched, extracted identity fields).

    Every declared test must pass. An empty spec never matches - a procedure has to say
    what it recognises before it is allowed to rule on anything.
    """
    if not isinstance(spec, dict) or not spec:
        return False, {}

    subject = subject or ""
    body = body or ""
    sender = sender or ""
    hay = f"{subject}\n{body}"

    sr = spec.get("subject_regex")
    if sr:
        rx = _rx(str(sr))
        if not rx or not rx.search(subject):
            return False, {}

    br = spec.get("body_regex")
    if br:
        # A string, or a LIST of alternatives (any one may match). The list form exists
        # because one pattern is capped at MAX_PATTERN characters and a rule that says
        # "the customer is asking about an email" legitimately needs a dozen phrasings -
        # and a too-long pattern used to fail SILENTLY as "no match", which is the worst
        # possible failure for a rule someone approved.
        pats = br if isinstance(br, list) else [br]
        hay_b = f"{subject}\n{body}"
        hit = False
        for one in pats:
            rx = _rx(str(one))
            if rx and rx.search(hay_b):
                hit = True
                break
        if not hit:
            return False, {}

    sender_rx = spec.get("sender_regex")
    if sender_rx:
        rx = _rx(str(sender_rx))
        if not rx or not rx.search(sender):
            return False, {}

    for phrase in _phrases(spec.get("body_all"), "body_all"):
        if phrase.lower() not in hay.lower():
            return False, {}

    any_phrases = _phrases(spec.get("body_any"), "body_any")
    if any_phrases and not any(p.lower() in hay.lower() for p in any_phrases):
        return False, {}

    for phrase in _phrases(spec.get("body_none"), "body_none"):
        if phrase.lower() in hay.lower():
            return False, {}

    # Identity extraction: which box, and (optionally) which customer the text names.
    ident: Dict[str, str] = {}
    idspec = spec.get("identity") if isinstance(spec.get("identity"), dict) else {}
    for out_key, in_key in (("host", "host_regex"), ("customer", "customer_regex")):
        pat = idspec.get(in_key)
        if not pat:
            continue
        rx = _rx(str(pat))
        if not rx:
            continue
        m = rx.search(hay)
        if m:
            ident[out_key] = (m.group(1) if m.groups() else m.group(0)).strip()[:200]
    return True, ident


def find_condition(*, subject: str, body: str, sender: str, client: str = "") -> Optional[Dict[str, Any]]:
    """The first live notification subject that recognises this alert, with its identity fields.

    Only approved, enabled subjects with rule_kind="notification" carrying a condition key,
    a disposition and match rules are considered (most-worked first, then id). Attached
    procedures are guidance: the first with a fix/verification supplies the runbook text.
    """
    from core.models import AITicketAutomationSubject

    rows = AITicketAutomationSubject.objects.filter(
        status="approved", enabled=True, rule_kind="notification",
    ).exclude(condition_key="").exclude(disposition="").order_by("-tickets_worked", "id")

    for s in rows:
        if not s.is_live:
            continue
        if client and not s.allows_client(client, sender):
            continue
        ok, ident = evaluate_match(s.match, subject=subject, body=body, sender=sender)
        if not ok:
            continue
        guidance = list(s.procedures.exclude(status__in=("retired", "rejected")))
        fix = next((p.fix for p in guidance if (p.fix or "").strip()), "")
        verification = next((p.verification for p in guidance if (p.verification or "").strip()), "")
        return {
            "subject": s,
            "procedure": None,
            "condition_key": s.condition_key,
            "disposition": s.disposition,
            "evidence": "notification",
            "identity": ident,
            "repeat_policy": s.repeat_policy if isinstance(s.repeat_policy, dict) else {},
            "fix": fix,
            "verification": verification,
            "title": s.name,
        }
    return None


def record_occurrence(hit: Dict[str, Any], *, ticket_ref: str, customer_key: str,
                      host: str = "") -> Dict[str, Any]:
    """Advance the recurrence ledger for a matched condition.

    Returns the decision for THIS ticket:
      {"action": "track",    "row": …}  - first sighting; this ticket becomes the tracker
      {"action": "suppress", "row": …}  - a repeat of something already tracked
      {"action": "open",     "row": …}  - tracked, but suppression is not authorised
    Nothing here talks to the helpdesk; the caller owns that, so this stays testable.
    """
    from django.utils import timezone as djangotime

    from core.models import AIKnownCondition

    pol = hit.get("repeat_policy") or {}

    # WORK WE HAVE TO DO IS NEVER AUTO-CANCELLED. Suppression exists to stop a customer-side
    # gap or a proven-harmless notification from being re-worked every time it reports itself.
    # A condition ruled `our_action` or `needs_human` is the opposite of that: it stays open,
    # every time, however often it recurs. This is the line the owner drew - auto-cancel these
    # unless we need to take care of it - and it is enforced here rather than in a prompt.
    _ours = (hit.get("disposition") or "") in ("our_action", "needs_human")

    row, created = AIKnownCondition.objects.get_or_create(
        condition_key=hit["condition_key"],
        customer_key=(customer_key or "")[:200],
        host=(host or "")[:200],
        defaults={
            "subject": hit.get("subject"),
            "tracker_ref": ticket_ref,
            "state": "advising",
            "last_ticket_ref": ticket_ref,
            "detail": hit.get("title", "")[:2000],
        },
    )
    # A HUMAN MUTE IS ABOUT THE CONDITION FOR THAT CUSTOMER, NOT ABOUT ONE HOST STRING.
    # The ledger keys on (condition, customer, host), and the host is extracted from the
    # notification text - so re-tuning that regex, or a job being renamed, mints a brand-new
    # identity, resets the counter to "first sighting", and walks straight past the decision a
    # human already made. That is exactly how a muted Veeam condition came back as a fresh
    # tracker. A mute recorded for this customer therefore applies to new host variants too.
    muted_sibling = None
    if not _ours:
        muted_sibling = (AIKnownCondition.objects
                         .filter(condition_key=hit["condition_key"],
                                 customer_key=(customer_key or "")[:200], state="muted")
                         .exclude(pk=row.pk).order_by("-occurrences").first())

    if created:
        if muted_sibling:
            row.state = "muted"
            row.suppressed = 1
            row.detail = ((row.detail or "") +
                          f"\n\nMUTED ON ARRIVAL: this customer's condition is already muted "
                          f"(see {muted_sibling.tracker_ref}); host identity '{row.host}' is a "
                          f"variant of '{muted_sibling.host}'. Suppressing rather than opening a "
                          f"new tracker.")[:4000]
            row.save()
            return {"action": "suppress", "row": row, "muted": True,
                    "muted_by": muted_sibling.tracker_ref, "inherited": True}
        return {"action": "track", "row": row, "first": True}

    row.occurrences = (row.occurrences or 0) + 1
    row.last_ticket_ref = ticket_ref
    if not row.tracker_ref:
        row.tracker_ref = ticket_ref
    if row.subject_id is None and hit.get("subject"):
        row.subject = hit["subject"]
    if row.procedure_id is None and hit.get("procedure"):
        row.procedure = hit["procedure"]

    # A HUMAN WHO MUTED THIS CONDITION OUTRANKS THE POLICY - AND MUTED MEANS MUTED.
    # This used to return "open", which meant the caller never cancelled: cancelling the tracker
    # to say "stop telling me about this" silently switched suppression OFF and every later
    # notification was worked as new. The ledger showed it plainly - ten occurrences, one
    # suppression - while the row's own note claimed "repeats stay suppressed". They did not.
    # A mute is an explicit human instruction, so it suppresses regardless of repeat_policy;
    # only work we must do ourselves is exempt.
    if row.state == "muted":
        if _ours:
            row.save(update_fields=["occurrences", "last_ticket_ref", "tracker_ref",
                                    "subject", "last_seen"])
            return {"action": "open", "row": row,
                    "reason": "muted, but this condition is ours to fix"}
        row.suppressed = (row.suppressed or 0) + 1
        row.save(update_fields=["occurrences", "suppressed", "last_ticket_ref", "tracker_ref",
                                "subject", "last_seen"])
        return {"action": "suppress", "row": row, "muted": True,
                "muted_by": row.tracker_ref}

    # It came back after we thought it had stopped: reopen the tracking, do not suppress
    # silently - something changed.
    if row.state == "resolved":
        row.state = "advising"
        row.tracker_ref = ticket_ref
        row.save(update_fields=["occurrences", "last_ticket_ref", "tracker_ref", "subject",
                                "state", "last_seen"])
        return {"action": "track", "row": row, "reason": "recurred after being resolved"}

    if row.tracker_ref == ticket_ref:
        row.save(update_fields=["occurrences", "last_ticket_ref", "subject", "last_seen"])
        return {"action": "open", "row": row, "reason": "this IS the tracker"}

    if _ours:
        row.save(update_fields=["occurrences", "last_ticket_ref", "tracker_ref", "subject",
                                "last_seen"])
        return {"action": "open", "row": row,
                "reason": "we have to act on this condition, so it is never auto-cancelled"}

    if not pol.get("suppress_repeats"):
        row.save(update_fields=["occurrences", "last_ticket_ref", "tracker_ref", "subject", "last_seen"])
        return {"action": "open", "row": row, "reason": "procedure does not authorise suppression"}

    row.suppressed = (row.suppressed or 0) + 1
    row.save(update_fields=["occurrences", "suppressed", "last_ticket_ref", "tracker_ref",
                            "subject", "last_seen"])
    return {"action": "suppress", "row": row}


def mute_if_tracker_gone(row, *, tracker_stage: str, by: str = "") -> bool:
    """A human closing the tracker is an instruction, not an accident.

    If someone cancels or closes the tracker, they have decided they do not want tickets
    about this condition. Continuing to suppress duplicates "against" a dead ticket would
    bury the finding behind a link that goes nowhere - the exact failure this ledger exists
    to prevent. So the condition is marked MUTED instead: repeats stay suppressed (their
    wish), the count keeps rising (the evidence), and the finding is still on the books to
    be surfaced in a review rather than as another ticket.

    Returns True if it just muted the row.
    """
    if not tracker_stage:
        return False
    terminal = any(w in tracker_stage.lower() for w in ("clos", "cancel", "done", "billing"))
    if not terminal or row.state == "muted":
        return False
    row.state = "muted"
    row.detail = (
        (row.detail or "") +
        f"\n\nMUTED: the tracker {row.tracker_ref} was moved to '{tracker_stage}'"
        + (f" by {by}" if by else "") +
        ". Treating that as a decision not to hold a ticket open for this condition. "
        "Repeats stay suppressed and keep being counted, but no new ticket is raised. "
        "The condition itself is unchanged - it needs surfacing in a review, not a ticket."
    ).strip()[:4000]
    row.save(update_fields=["state", "detail"])
    return True


def mark_advised(row, ticket_ref: str = "") -> None:
    """Called once a human/AI has actually told the customer, so repeats can be suppressed."""
    from django.utils import timezone as djangotime

    if row.state == "advising":
        row.state = "advised"
        row.advised_at = djangotime.now()
        if ticket_ref:
            row.tracker_ref = ticket_ref
        row.save(update_fields=["state", "advised_at", "tracker_ref"])
