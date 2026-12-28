"""Pure relay-key scope decisions (owner, 2026-11-12).

No Django, no database, no ORM objects - only dicts and duck-typed groups - so the parts that
decide WHAT A KEY MAY REACH can be unit-tested without a Django test database. core/relay.py
owns the ORM and calls these; the API views are responsible for turning a ScopeError into a
400.

Keeping the decision here matters: this is the code that stops a key from reaching a role of a
group it does not have, and stops an opening hint from pointing at a group the key lost.
"""


class ScopeError(ValueError):
    """A payload asked for a scope that is not available. The caller reports it as a 400."""


def filter_group_roles(pub: dict, granted) -> dict:
    """Narrow a public group to the roles this key may use.

    `granted` empty means "no role-level scope": the group is returned whole, which is what
    every key issued before roles existed has. A narrow grant returns ONLY those roles, even
    if the result is empty - an empty roster is a key that reaches nothing, and verify() then
    refuses it rather than quietly widening back to the whole group.
    """
    if not granted:
        return pub
    out = dict(pub)
    out["roles"] = [r for r in (pub.get("roles") or []) if r.get("id") in granted]
    return out


def resolve_default_group(d, groups):
    """`default_group`/`default_group_id`: the group the client should open on.

    It must be one the key already reaches, so a hint can never widen access. Returns None
    when the payload asks for none (an explicit clear), and raises ScopeError for a group the
    key does not have.
    """
    if "default_group_id" in d:
        v = d.get("default_group_id")
    elif "default_group" in d:
        v = d.get("default_group")
    else:
        return None
    if v in (None, ""):
        return None
    s = str(v).strip()
    for g in groups:
        if str(g.pk) == s or g.slug == s:
            return g
    raise ScopeError(f"default group '{s}' is not one of this key's groups")


def opening_group(groups, hint_id=None):
    """-> slug (or None): which group the client should open on.

    The key's own hint wins, but only while the key can still reach that group; otherwise the
    only group when there is exactly one, so a single-group key needs no hint at all.
    """
    if hint_id and any(getattr(g, "pk", None) == hint_id or g.get("id") == hint_id for g in groups):
        for g in groups:
            if (getattr(g, "pk", None) == hint_id) or (isinstance(g, dict) and g.get("id") == hint_id):
                return getattr(g, "slug", None) or g.get("slug")
    if len(groups or []) == 1:
        g = groups[0]
        return getattr(g, "slug", None) or g.get("slug")
    return None
