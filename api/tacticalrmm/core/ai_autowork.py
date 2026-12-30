"""Ticket Automation Subjects: the stage after triage that WORKS a human-filed ticket.

Owner's brief (2026-09-15): "if a ticket falls into that group it is allowed to be worked on
automatically as long as there is some matching procedure or KB article to get it going",
and "if multiple tickets are in for the same exact thing, we need to NOT have the AI working
on it more than once".

The decision that a ticket may be worked is made HERE, in code, from data a person approved:
  1. an approved, enabled subject whose declarative match rules fire on this ticket;
  2. whose client rule admits this customer (all clients, or a named client/domain);
  3. and nobody is already working the same thing (core.ai_workclaims).
Only then is the bridge asked to work it, and the bridge's own surface classes decide how far
it may go (see pibridge/src/capabilities.js: `advise` has no device tools at all).

THE SUBJECT IS THE AUTHORITY (2026-12-30). Procedures are a GUIDANCE library — reference
how-to the AI may consult — and are optional for a subject. A procedure never authorises
anything: what the AI may do, and how far, comes only from the subject's mode, its rule
(statements) and its reviewed actions. A subject with no procedure attached works from its
rule, its reviewed actions and the ticket text.

Nothing here closes a ticket. A confident verdict may reply to the customer; anything less
leaves an internal note and the needs-input tag - exactly what happened before, plus the
evidence gathered.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

import requests
from django.conf import settings
from django.utils import timezone

from core import ai_workclaims as claims

logger = logging.getLogger("trmm")


def hd_op(core, operation: str, args: dict):
    """One helpdesk operation through the bridge (same path poll_helpdesk_tickets uses)."""
    bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
    out = requests.post(
        f"{bridge}/pi/helpdesk-op",
        json={
            "operation": operation, "args": args,
            "helpdesk_api": {"base_url": core.ai_helpdesk_api_base_url or "",
                             "api_key": core.ai_helpdesk_api_key or ""},
            "helpdesk_code": core.ai_helpdesk_code or "",
        },
        timeout=(5, 90),
    ).json()
    return out.get("result") if isinstance(out, dict) else None


def find_subject(*, subject_line: str, body: str, sender: str, client: str = "") -> Optional[object]:
    """First live subject whose rules fire AND whose client rule admits this customer."""
    from core.ai_conditions import evaluate_match
    from core.models import AITicketAutomationSubject

    rows = AITicketAutomationSubject.objects.filter(
        status="approved", enabled=True, rule_kind="ticket",
    ).order_by("-tickets_worked", "id")
    for s in rows:
        if not s.is_live:
            continue
        ok, _ident = evaluate_match(s.match, subject=subject_line, body=body, sender=sender)
        if not ok:
            continue
        if not s.allows_client(client, sender):
            continue
        return s
    return None


def _subject_payload(subj, core) -> dict:
    """What the bridge needs: the rules of engagement plus the knowledge to work from."""
    procs = [
        {
            "id": p.pk, "title": p.title, "applies_to": p.applies_to, "symptom": p.symptom,
            "root_cause": p.root_cause, "fix": p.fix, "verification": p.verification,
        }
        for p in subj.procedures.exclude(status="retired").exclude(status="rejected")
    ]
    kbs = []
    ids = [int(x) for x in (subj.kb_article_ids or []) if str(x).isdigit()]
    if ids:
        for i in ids:
            try:
                a = hd_op(core, "get_kb_article", {"id": i})
                if isinstance(a, dict) and a.get("content") is not None:
                    kbs.append({"id": i, "title": a.get("title", ""), "company": a.get("company", ""), "content": a.get("content", "")})
            except Exception as e:  # a missing article is not a reason to skip the ticket
                logger.warning("autowork: kb %s unavailable: %s", i, e)
    # THE REVIEWED REMEDIATION (device_fix only). Sent as data the owner approved; the
    # model picks one by NAME and can never compose a command. Withheld entirely while the
    # subject is inside its cooldown, so a service that keeps dying escalates to a human
    # instead of being restarted on a loop.
    # THE REVIEWED-ACTION LIBRARY, NOT AUTHORITY (owner, 2026-10-06). The rule names an action;
    # the command body for that name lives here. The bridge resolves a name ONLY for a `run_script`
    # step the rule reaches inside a true IF - this list on its own executes nothing. `fix_allowed`
    # says whether the cooldown currently withholds fixes, so a service that keeps dying escalates
    # to a human instead of restarting in a loop.
    fix_agent_id, fix_withheld, fix_allowed = "", "", False
    library = [a for a in (subj.fix_actions or [])
               if isinstance(a, dict) and a.get("name") and a.get("command")]
    if subj.mode == "device_fix":
        from django.utils import timezone as _tz

        if isinstance(getattr(subj, "fix_target", None), dict):
            fix_agent_id = str((subj.fix_target or {}).get("agent_id") or "")
        cooldown = int(getattr(subj, "fix_cooldown_minutes", 60) or 0)
        last = getattr(subj, "last_fix_at", None)
        if last and cooldown and _tz.now() < last + _tz.timedelta(minutes=cooldown):
            mins = int((last + _tz.timedelta(minutes=cooldown) - _tz.now()).total_seconds() // 60) + 1
            fix_withheld = (f"the reviewed fix was already applied at {last:%H:%M} UTC; it is withheld for "
                            f"another {mins} minute(s). Investigate read-only and hand this to a human.")
        else:
            fix_allowed = True
    return {
        "id": subj.pk, "name": subj.name, "description": subj.description, "mode": subj.mode,
        # THE SAFE-ACTION BYPASS SWITCH TRAVELS WITH THE SUBJECT. The rule may skip the per-ticket
        # approval for an action whose own `class` is read / restart / update - never for a
        # `mutating` one. Off unless a person turned it on for this subject.
        "allow_safe_bypass": bool(getattr(subj, "allow_safe_bypass", False)),
        # THE RULE TRAVELS WITH THE TICKET. Without this the bridge had no idea a rule existed and
        # silently fell back to mode + fix_actions - which is exactly how a subject that had been
        # converted to a rule went on executing its old canned actions.
        "statements": subj.statements or {},
        "instructions": subj.instructions, "procedures": procs, "kb_articles": kbs,
        # THE LIBRARY IS SENT SO THE RULE CAN NAME A SCRIPT. The bridge resolves `run_script`
        # steps against it; it is never authority on its own (see autowork-rule.js).
        "fix_actions": library,
        "fix_agent_id": fix_agent_id, "fix_withheld": fix_withheld, "fix_allowed": fix_allowed,
        # A reply is allowed in both modes; the bridge only sends on a confident verdict.
        "reply_allowed": True,
        "reply_template": (subj.instructions and "{{findings}}" in subj.instructions) and subj.instructions or "",
    }


# ---------------------------------------------------------------------------
# WHEN A CUSTOMER REPLIES TO SOMETHING THE AUTOMATION CLOSED
# ---------------------------------------------------------------------------
# Owner's rule (2026-09-17): "if someone opens a ticket back up with 'this didn't fix it'
# or 'this is still down' or something similar, this is when we need to get a human tech
# involved. If they reply with a thank you, we can reclose the ticket."
#
# Done in CODE, deterministically, before any model call:
#   * the automation said it fixed something and the customer says otherwise. That is
#     exactly the moment to stop automating and fetch a person - a second automated attempt
#     on a customer who is already unhappy is how trust is lost;
#   * a thank-you needs no thought and no spend. Re-close it.
# Order matters: the STILL-BROKEN test runs first, so "thanks, but it's still down" is read
# as still down.
#
# A THANK-YOU MUST BE A CLEAN ONE. This is the difference between closing a ticket and closing
# it on someone who just told us something is still wrong: "Thanks - but now the Tuesday batch
# fails too" contains a thank-you and a new problem, and the first version of this classifier
# read it as gratitude and re-closed the ticket. Anything with a problem signal in it is now
# treated as NOT a thank-you, which (with the owner's rule of 2026-09-28) means the automation
# stands down and a person reads it.
#
# NOT ON THIS LIST, on purpose (owner, 2026-10-15): "again", "help", "please", "also", "need",
# "check". They are what people write when they are HAPPY - "it's running again, thanks",
# "thanks for the help", "please close it" - and having them here is why TICKET/62724 ("It looks
# like the webpage is running again. Thanks") was treated as a new problem and handed to a tech.
# A real new problem still trips the problem words and the contrast words below; "down again" /
# "happening again" are caught first by _STILL_BROKEN.
_NEW_PROBLEM = re.compile(
    r"\b(but|however|although|though|except|still|another|one more|"
    r"issue|problem|error|errors|failed|failing|fail|broke|broken|crash|"
    r"not? ?working|does ?n[o']?t work|can'?t|cannot|unable|won'?t|"
    r"question|wondering|"
    r"same (?:thing|problem|issue)|one (?:other|more) thing)\b",
    re.I,
)
_STILL_BROKEN = re.compile(
    r"\b(did ?n[o']?t (?:work|fix|help)|does ?n[o']?t work|not fixed|still (?:down|broken|not \w+|"
    r"happening|an issue|the same)|back (?:down|again)|same (?:problem|issue|thing) again|"
    r"no (?:better|change|luck)|worse|again today|happening again|not resolved|unresolved|"
    r"re-?open|reopen|this is still|it'?s still|isn'?t (?:fixed|working)|nothing (?:changed|happened)|"
    r"nothing (?:is )?working|(?:went|is|it'?s|gone) down again|stopped (?:working|again))\b",
    re.I,
)
_THANKS = re.compile(
    r"\b(thank(?:s| you)|much appreciated|appreciate it|that'?s (?:great|perfect|working)|"
    r"all (?:good|set|sorted|fixed)|working (?:now|again|fine|great|properly|well)|"
    r"it'?s (?:working|fixed|back)|perfect|sorted|resolved|no further (?:action|issues)|"
    r"running (?:now|again|fine|ok|okay)|back up|up and running|good to go|fixed now|"
    r"(?:is|it'?s|are) (?:up|running|working)(?: now| again| fine)?|looks (?:good|fine|great))\b",
    re.I,
)

# WHERE THE CUSTOMER'S OWN WORDS END. A reply carries the whole thread below it - including OUR
# earlier email ("the service had stopped ... returning an error"), which is full of problem words
# the customer never wrote. The old comment below said "only the NEW part matters" but the code just
# took the first 1500 characters, so on TICKET/62719 the word "error" in our own quoted email
# outvoted the customer's "Thank you, it is back up and working". Cut at the first reply header.
_QUOTE_START = re.compile(
    r"(\bFrom:\s.{0,300}?\bSent:"                       # Outlook: From: x  Sent: y
    r"|\bOn\b.{0,200}?\bwrote:"                         # Gmail/Apple: On <date> <who> wrote:
    r"|-{2,}\s*Original Message\s*-{2,}"
    r"|_{8,}"                                           # Outlook mobile separator line
    r"|\bSent from my\b"                                # mobile signature
    r"|^\s*>)",                                         # > quoted lines
    re.I | re.S | re.M,
)


def reply_new_text(text: str) -> str:
    """The part of a reply the customer actually wrote, without the quoted thread below it."""
    raw = str(text or "")
    m = _QUOTE_START.search(raw)
    if m:
        raw = raw[: m.start()]
    return re.sub(r"\s+", " ", raw).strip()


def classify_reply(text: str) -> str:
    """'still_broken' | 'thanks' | 'unclear' - from the customer's own words."""
    # Only the NEW part matters; a quoted history would match everything - so it is CUT, not
    # merely truncated (see _QUOTE_START).
    body = reply_new_text(text)
    if not body:
        return "unclear"
    body = body[:1500]
    if _STILL_BROKEN.search(body):
        return "still_broken"
    if _THANKS.search(body):
        # A thank-you that also describes a problem is not a thank-you - see _NEW_PROBLEM.
        if _NEW_PROBLEM.search(body):
            return "unclear"
        if "?" in body and len(body) > 200:
            return "unclear"
        return "thanks"
    return "unclear"


def stand_down(st, *, reason: str, core, decision_url: str = "", note_title: str = "",
               note_body: str = "", tag: bool = True) -> None:
    """Automation stops on this ticket for good, and a person is fetched.

    Used for every "do not keep automating this" case: the customer says it is still broken, the
    customer replies with anything that is not a thank-you, or a reviewed fix broke while running.
    The flag survives re-triage, which is the point - a status alone could not, because the poller
    re-marks the ticket and the automation would run again.
    """
    from django.utils import timezone as _tz

    st.automation_stood_down = True
    st.stood_down_reason = (reason or "")[:200]
    st.stood_down_at = _tz.now()
    try:
        if note_title and hd_op(core, "add_note", {"ticket": st.ticket_ref, "message":
                (note_title + "\n" + note_body).strip() + (_chat_anchor(decision_url) if decision_url else "")}):
            pass
        if tag:
            hd_op(core, "set_needs_input_tag", {"ticket": st.ticket_ref})
        # Un-assign from the bot (never from a human - release_ticket enforces that) so it shows
        # in the queue as waiting for a person.
        hd_op(core, "release_ticket", {"ticket": st.ticket_ref})
    except Exception as e:
        logger.warning("stand-down bookkeeping failed for %s: %s", st.ticket_ref, e)


# A subject that answered the customer but did NOT finish the job leaves the ticket OPEN, tagged for
# a person (owner, 2026-10-05). Two cases reach here: an intake/advice subject (may_close_ticket is
# off - it exists to book the job, not to complete it), and a session whose own verdict said a human
# is needed. Both used to be filed to AI Closed, which takes the ticket out of the human queue while
# the customer is still waiting for the thing they asked for.
_HOLD_OPEN_NOTE = (
    "\U0001F916 Pi.dev AI \u2014 Automation subject \"{name}\"\n"
    "REPLIED TO THE CUSTOMER \u00b7 LEFT OPEN FOR A HUMAN\n\n"
    "This ticket was NOT filed to AI Closed{why}. The customer has been answered; the work itself "
    "still needs a person, so it stays in the queue and is tagged for input.\n"
    "If nothing further is needed, close it from here \u2014 otherwise pick it up as normal."
)


def _hold_open(core, st, subj, verdict, reason: str = "") -> None:
    """Answer sent, work not finished: keep the ticket open and put it in front of a person."""
    st.status = "needs_input"
    why = f": {str(reason).strip()[:600]}" if str(reason or "").strip() else ""
    try:
        hd_op(core, "add_note", {"ticket": st.ticket_ref, "message": _HOLD_OPEN_NOTE.format(
            name=subj.name, why=why)})
        hd_op(core, "set_needs_input_tag", {"ticket": st.ticket_ref})
    except Exception as e:
        logger.warning("hold-open bookkeeping failed for %s: %s", st.ticket_ref, e)


def handle_reply_to_resolved(st, *, body_text: str, core, decision_url: str = "") -> Optional[str]:
    """A reply landed on a ticket the AUTOMATION had resolved. Escalate or re-close.

    Returns "escalated", "reclosed", or None when the ordinary triage path should run.
    """
    verdict = classify_reply(body_text)
    if verdict == "still_broken":
        st.status = "escalated"
        st.proposed_action = "Customer says it is not fixed. Escalated to a human; automation stands down."
        stand_down(
            st, core=core, decision_url=decision_url,
            reason="customer says it is not fixed",
            note_title="\U0001F916 Pi.dev AI - STANDING DOWN, A HUMAN IS NEEDED",
            note_body=(
                "This ticket was resolved automatically and the customer has replied to say it is "
                "NOT fixed. The automation will not try again on this ticket - a technician needs to "
                "take it, because a second automated attempt on someone who is already unhappy is not "
                "what they asked for.\n\nWhat the automation did before is in the notes above."),
        )
        return "escalated"
    if verdict == "thanks":
        st.status = "auto_closed"
        st.proposed_action = "Customer confirmed it is sorted. Re-closed."
        try:
            hd_op(core, "ai_close_ticket", {"ticket": st.ticket_ref, "reason": (
                "\U0001F916 Pi.dev AI - the customer replied to confirm this is sorted, so the ticket "
                "is filed back to AI Closed. No reply was sent: they were thanking us, not asking for "
                "anything. A human promotes it to Closed if they agree.")})
        except Exception as e:
            logger.warning("reply-reclose failed for %s: %s", st.ticket_ref, e)
        return "reclosed"
    # ANYTHING ELSE STANDS THE AUTOMATION DOWN (owner, 2026-09-28: "for anything under advise that
    # is anything other than thank you... we should not continue working on it with automation again
    # and leave it for a tech").
    #
    # This used to return None, which fell through to ordinary triage - and triage runs the
    # automation. So a reply of "thanks, but the printer is still doing it on Tuesdays" would have
    # been handed back to the same automation that had just answered, with no human involved. A
    # person takes it now, and the stand-down flag keeps it that way however many times it is
    # re-triaged.
    st.status = "escalated"
    st.proposed_action = "Customer replied after automation handled it. Standing down; a human takes it."
    stand_down(
        st, core=core, decision_url=decision_url,
        reason="customer replied (not a thank-you)",
        note_title="\U0001F916 Pi.dev AI - STANDING DOWN, A HUMAN IS NEEDED",
        note_body=(
            "The automation handled this ticket and the customer has replied with something that is "
            "not a thank-you. Automation will not work this ticket again - a technician needs to read "
            "the reply and take it from here.\n\nThe customer's reply and what the automation did "
            "are in the thread above."),
    )
    return "escalated"


def _chat_anchor(url: str, label: str = "Chat with me to continue this ticket") -> str:
    """A clickable link that opens in a NEW TAB, so a technician reading the ticket keeps it.

    Bare URLs are not auto-linkified by Odoo in a message body - the previous plain-text
    version was not clickable at all. target/rel survive Odoo 19's sanitiser (verified).
    """
    if not url:
        return ""
    return ('\n\n<div>\u27A1 <a href="' + url + '" target="_blank" rel="noopener noreferrer" '
            'style="color:#0b5cad;font-weight:600;text-decoration:none">' + label + "</a></div>")


def _mark_duplicate_closed(dup_ref: str, primary_ref: str) -> None:
    """Record on the duplicate's own state that the primary resolved it."""
    from core.models import AITicketState

    AITicketState.objects.filter(ticket_ref=dup_ref).update(
        status="auto_closed_duplicate", duplicate_of=primary_ref,
    )


def _approval_blob(ticket_ref: str, subj, *, requester_email: str = "", core=None) -> dict:
    """What the bridge needs to enforce the rule's first line: was this approved, by whom, in what
    capacity - and, crucially, was it approved WITHOUT anybody clicking anything.

    THREE WAYS THIS COMES BACK TRUE (owner, 2026-09-28):

      1. A RECORDED APPROVAL - an internal technician clicked the approval link on the ticket (the
         AI Decision window), or a support contact replied "approved" to the email we sent them.
         Both are rows in AIAutomationApproval, carrying who and in what capacity.
      2. AUTO-APPROVAL WHEN THE REQUESTER IS A SUPPORT CONTACT - "auto approval in B should ALWAYS be
         the case if the ticket comes from a support contact user email". The helpdesk already
         answers exactly this (check_support_authorization returns the company's Primary/Secondary
         contacts), and the codebase already treats that answer as the authorisation for unattended
         identity/access work.

    Anything else is NOT approved, and the bridge will hold the run to read-only: the ticket then
    needs a person - the support contact replying to the email, or a technician on the link.

    No customer email reached this decision, and none is trusted: `authorized` comes from the
    helpdesk's contact records for the customer, not from the wording of the request.
    """
    from core.ai_approval import active_approval

    # THE SAFE-ACTION BYPASS (owner, 2026-10-15). Per subject, default OFF. It does NOT make
    # anything approved: it travels beside `approved` so the bridge can let a `run_script` whose
    # attached action is DECLARED class read / restart / update run without a per-ticket approval,
    # while every mutating action still waits for the plan approval. The bridge resolves each
    # script's class from the library in `_subject_payload`; Django never widens it here.
    safe_bypass = bool(getattr(subj, "allow_safe_bypass", False))

    try:
        row = active_approval(ticket_ref, subj, subj.statements or {})
    except Exception as e:  # never let the gate's own bookkeeping break the run
        logger.warning("autowork: could not resolve approval for %s: %s", ticket_ref, e)
        row = None
    if row is not None:
        return {"approved": True, "by": row.approved_by, "capacity": row.approver_capacity,
                "digest": row.plan_digest, "auto": False, "safe_bypass": safe_bypass,
                "reason": "an approval was recorded for this plan"}

    # ---- AUTO-APPROVAL: the requester IS a support contact --------------------------------
    # `core` is passed in. An earlier version called get_core_settings() here without importing it,
    # and the NameError was caught by the except below and reported as "not a support contact" - a
    # gate that fails silently into the safe answer is indistinguishable from a gate that is
    # working, which is the worst way for this one to be wrong. Now the failure is loud, and it
    # still fails CLOSED (unapproved), because a privileged grant must not ride on an error.
    if core is None:
        try:
            from core.utils import get_core_settings

            core = get_core_settings()
        except Exception as e:
            logger.error("autowork: cannot load core settings for the approval gate on %s: %s", ticket_ref, e)
            core = None
    auth = {}
    if core is not None:
        try:
            auth = hd_op(core, "check_support_authorization", {"ticket": ticket_ref}) or {}
        except Exception as e:
            logger.error("autowork: support-contact check FAILED for %s (%s) - treating as NOT approved", ticket_ref, e)
            auth = {}
    if isinstance(auth, dict) and auth.get("authorized") is True:
        primary = str(auth.get("primary_support_contact") or "")
        who = requester_email or (primary if "@" in primary else "") or "support contact"
        logger.info("autowork: %s auto-approved - requester %s is an authorised support contact", ticket_ref, who)
        return {"approved": True, "by": who, "capacity": "support_contact", "digest": "", "auto": True,
                "safe_bypass": safe_bypass,
                "reason": "the requester is an authorised support contact for this customer"}
    return {"approved": False, "by": "", "capacity": "", "digest": "", "auto": False,
            "safe_bypass": safe_bypass,
            "reason": ("the requester is not a support contact, so a person has to approve first"
                       + (" (safe actions may run without that approval on this subject)" if safe_bypass else ""))}


def work_ticket(st, *, subj, body_text: str, client: str, decision_url: str, core, model,
                shadow: bool = False, dry_run: bool = False) -> dict:
    """Work one ticket under a subject. Returns a small result dict; updates `st` in place
    (caller saves). Takes and releases the work claim around the bridge call."""
    # A dry run leaves no trace at all - not even a counter.
    if not dry_run:
        subj.tickets_matched += 1
        subj.save(update_fields=["tickets_matched"])

    # ---- the dedup lock -----------------------------------------------------------
    cond_key = ""
    for p in subj.procedures.all():
        if p.condition_key:
            cond_key = p.condition_key
            break
    fp = (claims.condition_fingerprint(cond_key, client) if cond_key
          else claims.subject_fingerprint(st.subject or "", st.requester or "", client))
    # ALREADY DONE, MOMENTS AGO? A second person in the same office writes in a minute
    # after the first ticket finished, when the claim has already been released. Without
    # this the ticket is worked from scratch - another model session, another restart of a
    # service that was just restarted. Recently-completed work counts as handled, and this
    # ticket is answered from it instead of redoing it.
    recent = claims.find_recent(fp, minutes=int(getattr(subj, "fix_cooldown_minutes", 60) or 60))
    prior_incident = None
    if recent and recent.ticket_ref != st.ticket_ref:
        # WHAT JUST HAPPENED, handed to this session as fact.
        #
        # TICKET/61475 is why. It arrived 49 seconds after TICKET/61474 finished, probed
        # SendPlot, found it UP - because the first session had restarted it four minutes
        # earlier - and told the customer the fault was probably his PC. Every statement in
        # that reply was true and the conclusion was wrong, because the session had no idea
        # the service had just been fixed. So it is told.
        from core.models import AITicketState as _S

        prev = _S.objects.filter(ticket_ref=recent.ticket_ref).first()
        prior_incident = {
            "ticket_ref": recent.ticket_ref,
            "finished_at": recent.released_at.strftime("%Y-%m-%d %H:%M UTC") if recent.released_at else "",
            "outcome": recent.outcome or "",
            "summary": (prev.summary or prev.proposed_action or "")[:1500] if prev else "",
            "fix_applied": bool(getattr(subj, "last_fix_at", None)),
        }
    if prior_incident:
        # Not "stand down" - the requester still deserves an answer, and now the session has
        # the facts to give a correct one. The fix itself stays withheld by the cooldown
        # (see _subject_payload), so it explains and confirms rather than restarting again.
        subj.tickets_deduped += 1
        subj.save(update_fields=["tickets_deduped"])
        st.duplicate_of = prior_incident["ticket_ref"]
        st.held_fingerprint = fp

    taken = claims.claim(fp, ticket_ref=st.ticket_ref, worker="autowork",
                         what=f"{subj.name}: {(st.subject or '')[:120]}", subject=subj)
    if not taken["ok"]:
        other = taken["claim"]
        subj.tickets_deduped += 1
        subj.save(update_fields=["tickets_deduped"])
        note = (
            f"\U0001F916 Pi.dev AI \u2014 Automation subject \"{subj.name}\"\n"
            f"NOT WORKED - the same thing is already being handled on {other.ticket_ref} "
            f"(by {other.worker}, since {other.claimed_at:%Y-%m-%d %H:%M} UTC).\n\n"
            f"Owner's rule: one piece of work, one worker. This ticket is recorded as a duplicate "
            f"on {other.ticket_ref}; whoever finishes that one should reply here too or merge the tickets."
            + (_chat_anchor(decision_url) if decision_url else "")
        )
        try:
            hd_op(core, "add_note", {"ticket": st.ticket_ref, "message": note})
        except Exception:
            pass
        # ON HOLD, not finished: the primary is still running and will come back to this
        # ticket when it settles (see the duplicates sweep at the end of this function).
        st.status = "on_hold"
        st.duplicate_of = other.ticket_ref
        st.held_fingerprint = fp
        st.proposed_action = f"On hold behind {other.ticket_ref} (being worked now). Not worked twice."
        return {"action": "deduped", "duplicate_of": other.ticket_ref}

    bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
    outcome = "error"
    # WHICH MODEL WORKS IT? The subject's own group, else this surface's routing entry, else
    # Settings' preferred group, else the model the caller resolved (the starred default).
    # See core.agent_groups.headless_group_blob.
    from core.agent_groups import headless_group_blob

    gh = headless_group_blob(core, surface="autowork", override=getattr(subj, "agent_group", None))
    group_orch = gh.get("group_orchestrator") or {}
    if group_orch:
        model_blob = {
            "provider": group_orch.get("provider", ""),
            "model_id": group_orch.get("model_id", ""),
            "api_key": (gh.get("agent_group_keys") or {}).get(group_orch.get("provider", ""), ""),
            "thinking_level": group_orch.get("thinking_level") or "medium",
        }
    else:
        model_blob = {
            "provider": model.provider.name, "model_id": model.model_id,
            "api_key": model.provider.api_key, "thinking_level": model.thinking_level,
        }
    try:
        r = requests.post(
            f"{bridge}/pi/autowork",
            json={
                "ticket_ref": st.ticket_ref,
                "requester_email": st.requester or "",
                "client": client or "",
                **model_blob,
                **gh,
                "decision_url": decision_url,
                "shadow": bool(shadow),
                "dry_run": bool(dry_run),
                # THE GATE, RESOLVED IN DJANGO. The bridge cannot read the approvals table, so the
                # answer travels with the ticket: is THIS plan, under THIS rule version, approved
                # for THIS ticket, by whom, in what capacity? `active_approval` returns None the
                # moment the rule is edited (digest mismatch), which is what stops an approval of
                # rule A from authorising rule B.
                "approval": _approval_blob(st.ticket_ref, subj, requester_email=st.requester or "", core=core),
                "subject": _subject_payload(subj, core),
                # Tickets already held behind this one when the session starts. More may
                # arrive while it works - the session re-reads them with
                # list_duplicate_tickets before it finishes.
                # What was just done about this same thing, if anything (see above).
                "prior_incident": prior_incident,
                "duplicates": list(
                    __import__("core.models", fromlist=["AITicketState"]).AITicketState.objects
                    .filter(duplicate_of=st.ticket_ref, status="on_hold")
                    .values_list("ticket_ref", flat=True)
                ),
                "helpdesk_prompt": core.ai_helpdesk_prompt or "",
                "helpdesk_api": {"base_url": core.ai_helpdesk_api_base_url or "",
                                 "api_key": core.ai_helpdesk_api_key or ""},
                "helpdesk_code": core.ai_helpdesk_code or "",
            },
            timeout=(10, 600),
        )
        data = r.json()
    except Exception as e:
        data = {"error": f"bridge error: {e}"}

    if data.get("error"):
        st.status = "error"
        st.error_detail = f"autowork: {str(data['error'])[:1500]}"
        outcome = "error"
        # The bridge posts its own failure note when IT failed. If we never reached it
        # (bridge down, timeout), nothing is on the ticket yet - so say it here, and hand
        # the ticket to a human. Silence is the one outcome that is never acceptable.
        if data.get("action") != "failed":
            try:
                hd_op(core, "add_note", {"ticket": st.ticket_ref, "message": (
                    f"\U0001F916 Pi.dev AI \u2014 Automation subject \"{subj.name}\"\n"
                    f"COULD NOT WORK THIS TICKET\n\nReason\n{str(data['error'])[:600]}\n\n"
                    f"Nothing was sent to the customer and nothing on any device was changed. "
                    f"A technician needs to pick this up."
                    + (_chat_anchor(decision_url) if decision_url else ""))})
                hd_op(core, "set_needs_input_tag", {"ticket": st.ticket_ref})
            except Exception:
                pass
    else:
        action = data.get("action") or "note"
        v = data.get("verdict") or {}
        st.status = {"replied": "auto_replied", "shadow_reply": "auto_shadow"}.get(action, "needs_input")
        st.summary = (v.get("summary") or st.summary or "")[:5000]
        st.proposed_action = (
            f"[{subj.name}] {action}: {v.get('kind') or '?'} ({v.get('confidence') or '?'}), "
            f"{len(v.get('findings') or [])} finding(s)"
        )[:5000]
        st.error_detail = ""
        outcome = action
        if action == "replied" and not dry_run:
            subj.tickets_worked += 1
            subj.last_worked = timezone.now()
            subj.save(update_fields=["tickets_worked", "last_worked"])
        # DID IT ACTUALLY CHANGE SOMETHING? The bridge reports which reviewed actions ran.
        # Recorded here because the 60-minute cooldown reads last_fix_at - without this the
        # cooldown can never engage and a service that keeps dying gets restarted on every
        # new ticket. Found the hard way on TICKET/61474: the restart ran, counters stayed 0.
        applied = [str(x) for x in (data.get("fix_applied") or []) if x]
        if applied and not dry_run:
            subj.fixes_applied = (subj.fixes_applied or 0) + 1
            subj.last_fix_at = timezone.now()
            subj.save(update_fields=["fixes_applied", "last_fix_at"])
            logger.info("autowork: %s applied fix %s on %s", subj.name, applied, st.ticket_ref)
        # A REVIEWED ACTION THAT BROKE ENDS AUTOMATION FOR THIS TICKET (owner, 2026-09-28):
        # "note that on the ticket and stop trying to process it, hand it off to a human". The
        # bridge already forced confidence to unsure and wrote the failure into its note; this is
        # the second half - it must not be counted as a fix a human can rely on, and the ticket
        # must stay OPEN with the needs-input tag rather than being filed to AI Closed. Also: do
        # NOT set last_fix_at, or the cooldown would later refuse the very retry a technician
        # makes after repairing the action.
        broken = data.get("fix_broken") or {}
        if broken:
            outcome = "needs_input"
            st.status = "needs_input"
            # Owner, 2026-09-28: "if a fix action is broken when it runs, then we need to note that
            # on the ticket and stop trying to process it, hand it off to a human." The note is
            # written by the bridge; this is the 'stop trying, hand it over' half, and it is the
            # durable kind: re-triage will not put it back in front of the automation.
            stand_down(st, core=core, decision_url=decision_url,
                       reason=f"reviewed action '{broken.get('action')}' failed",
                       note_title="", note_body="", tag=True)
            if applied:
                subj.fixes_applied = max(0, (subj.fixes_applied or 1) - 1)
                subj.save(update_fields=["fixes_applied"])
            logger.warning("autowork: reviewed action %r broke on %s - stopped and handed to a human",
                           broken.get("action"), st.ticket_ref)
    # AI CLOSED WHEN THE AUTOMATION FINISHED IT (owner, 2026-09-17). Only on a CONFIDENT
    # verdict we actually replied to: unsure, a failed reply or an error stays OPEN with the
    # needs-input tag, because closing a ticket nobody answered is worse than leaving it.
    # AI Closed and never Closed - that stage exists so a human reviews the decision.
    v_final = data.get("verdict") or {}
    applied_final = [str(x) for x in (data.get("fix_applied") or []) if x]
    if data.get("fix_broken"):
        # Never AI-closed: a fix that broke is the opposite of a resolved ticket, however
        # confident the session that broke it felt about its own summary.
        outcome = "needs_input"
        st.status = "needs_input"
    elif data.get("close_allowed") is False:
        # THE RULE DECIDES WHETHER THIS CAN BE CLOSED (owner, 2026-09-28: "Rules are for FIX").
        # A rule whose branches never reach close_ticket means exactly that - the ticket stays
        # open for a human, however confident the session was about its own summary.
        logger.info("autowork: %s not closed - the subject's rule has no close step", st.ticket_ref)
    elif not getattr(subj, "may_close_ticket", False):
        # AN INTAKE SUBJECT DOES NOT FINISH THE JOB (owner, 2026-10-05).
        # TICKET/62168/62169: the onboarding-intake subject replied asking for details and then filed
        # the ticket to AI Closed in the same run, while a technician still had to create the account
        # and an on-site visit was still owed - the customer was told "ignore the last reply, that was
        # by AI". A subject with no rule has nothing that says the work is finished, so closing is off
        # unless a human switches it on (see may_close_ticket / the Procedures page).
        logger.info("autowork: %s not closed - subject %r may not close tickets", st.ticket_ref, subj.name)
        _hold_open(core, st, subj, v_final,
                   "this subject is an intake/advice subject - it books the job, it does not finish it")
    elif str(v_final.get("needs_human_because") or "").strip():
        # THE SESSION ITSELF SAID A PERSON IS NEEDED. It still answered the customer, so the ticket is
        # not untouched - but filing it to AI Closed is how "a technician still owns the on-site visit"
        # became a closed ticket (TICKET/62168). Hand it over instead, in the session's own words.
        logger.info("autowork: %s not closed - the session asked for a human: %s", st.ticket_ref,
                    str(v_final.get("needs_human_because"))[:120])
        _hold_open(core, st, subj, v_final, str(v_final.get("needs_human_because")))
    elif outcome == "replied" and v_final.get("confidence") == "confident":
        try:
            hd_op(core, "ai_close_ticket", {"ticket": st.ticket_ref, "reason": (
                "\U0001F916 Pi.dev AI - worked automatically under \"" + subj.name + "\" and resolved.\n"
                + "Verdict: " + str(v_final.get("kind") or "?") + " (confident). The customer has been replied to"
                + ("; actions run: " + ", ".join(applied_final) if applied_final else "")
                + ".\n\nFiled to AI Closed for human review - a person promotes it to Closed if they agree.")})
            st.status = "auto_closed"
        except Exception as e:
            logger.warning("autowork: could not AI-close %s: %s", st.ticket_ref, e)

    row = claims.release(fp, ticket_ref=st.ticket_ref, outcome=outcome)
    # Tickets that arrived for the same thing while this was being worked were told "in
    # hand on <this ticket>". Now tell them how it ended, so a duplicate is never left
    # pointing at a finished ticket with no word of the outcome.
    if row and row.duplicates:
        v = data.get("verdict") or {}
        ended = {
            "replied": "the customer on that ticket has been replied to",
            "shadow_reply": "a reply was drafted on that ticket (shadow mode, not sent)",
            "note": "it was handed to a technician (no confident verdict)",
            "reply_failed": "the reply could not be sent; a technician has it",
            "failed": "the automation could not complete it; a technician has it",
            "error": "the automation hit an error; a technician has it",
        }.get(outcome, outcome)
        for dup_ref in row.duplicates:
            try:
                hd_op(core, "add_note", {"ticket": dup_ref, "message": (
                    f"\U0001F916 Pi.dev AI \u2014 Automation subject \"{subj.name}\"\n"
                    f"UPDATE: {st.ticket_ref}, which this ticket duplicates, has finished - {ended}."
                    + (f" Verdict there: {v.get('kind')} ({v.get('confidence')})." if v.get("kind") else "")
                    + ("\n\nThe same answer has been sent to this requester and this ticket is filed to AI Closed."
                       if (outcome == "replied" and v.get("confidence") == "confident")
                       else f"\n\nThis ticket still needs its own reply or to be merged into {st.ticket_ref}."))})
                if outcome == "replied" and v.get("confidence") == "confident":
                    # Each person who wrote in gets the answer. Closing a ticket without
                    # telling the person who raised it is the silent outcome we never allow,
                    # even when it is "only" a duplicate.
                    # The session was shown the duplicates (list_duplicate_tickets) and
                    # wrote an answer for each requester in their own context. Use that;
                    # fall back to the primary's reply only if it did not write one, so
                    # nobody is ever closed without being told something true.
                    per_ticket = {str(x.get("ticket") or "").strip(): str(x.get("reply") or "").strip()
                                  for x in (v.get("duplicate_replies") or []) if isinstance(x, dict)}
                    reply = per_ticket.get(dup_ref) or str(v.get("customer_reply") or "").strip()
                    if reply:
                        hd_op(core, "reply_to_ticket", {"ticket": dup_ref, "message": reply})
                    hd_op(core, "ai_close_ticket", {"ticket": dup_ref, "reason": (
                        "\U0001F916 Pi.dev AI - duplicate of " + st.ticket_ref
                        + ", which was resolved automatically. Filed to AI Closed for human review.")})
                    _mark_duplicate_closed(dup_ref, st.ticket_ref)
                else:
                    hd_op(core, "set_needs_input_tag", {"ticket": dup_ref})
            except Exception as e:
                logger.warning("autowork: duplicate follow-up failed for %s: %s", dup_ref, e)
    return data
