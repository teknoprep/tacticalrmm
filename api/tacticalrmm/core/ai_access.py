"""Which agent GROUPS and individual AI MODELS a technician's role may use (owner, 2026-11-21).

TWO LISTS, TWO THINGS
  * `Role.ai_allowed_models` - the individual models a chat may run on. This is what has
    existed since 2026-09; an empty selection means "the starred default model only".
  * `Role.ai_allowed_groups` - the agent GROUPS (the teams of models in Settings > Pi.dev AI >
    Agent groups: IT, Coding, ...) a chat may open on. Until now there was NO such limit: any
    technician with `can_use_ai` could switch to any enabled group, and a group's roster can
    use models the role's own model allowlist never granted. That is the hole this closes.

EACH LIST HAS AN EXPLICIT NONE, because "nothing picked" already means something else:

    field                empty selection                 NONE switched on
    ai_allowed_models    the starred default model       no individual model at all
    ai_allowed_groups    every enabled group (unchanged) no group at all

A role with NONE on BOTH cannot open an AI window at all - `denied_message()` says so, and the
session endpoints refuse with that sentence. NONE on one list leaves the other working:

  * models NONE + groups allowed -> the window opens on a group's orchestrator, and the model
    picker is empty. The team supplies the model, the role just may not pick one of its own.
  * groups NONE + models allowed -> a single-model chat, with no team to delegate to.

Superusers are unaffected on purpose: that is the escape hatch when a role is set wrong, and it
matches every other AI permission in this codebase.
"""

from __future__ import annotations


def _role(user):
    return getattr(user, "role", None) if user is not None else None


def is_superuser(user) -> bool:
    """Superusers bypass every AI scope, as they do for the other AI permissions."""
    role = _role(user)
    return bool(user is not None and (getattr(user, "is_superuser", False) or (role and role.is_superuser)))


def models_denied(user) -> bool:
    """True when the role's model list is switched to NONE."""
    if is_superuser(user):
        return False
    role = _role(user)
    return bool(role and getattr(role, "ai_no_models", False))


def groups_denied(user) -> bool:
    """True when the role's agent-group list is switched to NONE."""
    if is_superuser(user):
        return False
    role = _role(user)
    return bool(role and getattr(role, "ai_no_groups", False))


def allowed_group_ids(user):
    """The group ids this user may use. `None` means "no restriction" (every enabled group).

    Three states, deliberately distinguishable:
      None      - no restriction: no role, a superuser, or an empty allowlist
      set()     - NONE: this role may not use a group at all
      {1, 4}    - exactly these groups
    """
    if groups_denied(user):
        return set()
    if is_superuser(user) or _role(user) is None:
        return None
    ids = set(_role(user).ai_allowed_groups.values_list("id", flat=True))
    return ids or None


def filter_groups(user, groups) -> list:
    """The subset of `groups` this user may use, in the order given."""
    ids = allowed_group_ids(user)
    groups = list(groups)
    if ids is None:
        return groups
    return [g for g in groups if g.id in ids]


def group_allowed(user, group) -> bool:
    if group is None:
        return False
    ids = allowed_group_ids(user)
    return True if ids is None else group.id in ids


def forbidden_groups(user, groups) -> list:
    """The groups in `groups` this user may NOT use (empty when unrestricted)."""
    ids = allowed_group_ids(user)
    if ids is None:
        return []
    return [g for g in groups if g.id not in ids]


def allowed_models(user) -> list:
    """Enabled models this user may pick, superusers first, NONE honoured.

    The one rule, shared by the device chat, ticket chat, Odoo panel and the relay: a role
    that names models gets exactly those; a role that names none gets the starred default;
    a role switched to NONE gets nothing.
    """
    from core.models import AIModel

    enabled = AIModel.objects.filter(enabled=True, provider__enabled=True).select_related("provider")
    if is_superuser(user):
        return list(enabled)
    if models_denied(user):
        return []
    role = _role(user)
    chosen = (
        list(role.ai_allowed_models.filter(enabled=True, provider__enabled=True).select_related("provider"))
        if role
        else []
    )
    return chosen or [m for m in enabled if m.is_default]


def denied_message(user) -> str:
    """Why this user may not open an AI window at all, or "" when they may."""
    if models_denied(user) and groups_denied(user):
        return (
            "AI access for your role is set to NONE: no individual models and no agent "
            "groups. Ask an admin to change the role's Pi.dev AI permissions."
        )
    return ""
