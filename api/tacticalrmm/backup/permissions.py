from rest_framework import permissions

from tacticalrmm.permissions import _has_perm


class BackupPerms(permissions.BasePermission):
    """Read access follows site visibility for now.

    The dedicated `can_view_backups` / `can_manage_backups` / `can_restore_backups` Role flags are
    the next increment (docs/08 §8.2); until the field exists, gating on `can_list_sites` keeps the
    tab honest without inventing a permission that the Role form cannot show.
    """

    def has_permission(self, r, view) -> bool:
        if r.method in permissions.SAFE_METHODS:
            return _has_perm(r, "can_list_sites")
        return _has_perm(r, "can_manage_sites")


class BackupBrowsePerms(permissions.BasePermission):
    """Browsing a repository is a read, but it is a POST (it queues a request on the agent).

    Same rule as BackupPerms uses for reads: `can_list_sites`, for every method.
    """

    def has_permission(self, r, view) -> bool:
        return _has_perm(r, "can_list_sites")


class ValidationHostPerms(permissions.BasePermission):
    """A validation host is infrastructure (which Proxmox box, which bridge, which hosts may be reached):
    anyone who may read the backup tab can read it, only a superuser can create or change it."""

    def has_permission(self, r, view) -> bool:
        if r.method in permissions.SAFE_METHODS:
            return _has_perm(r, "can_list_sites")
        user = r.user
        role = getattr(user, "role", None)
        return bool(user.is_superuser or (role and getattr(role, "is_superuser", False)))


class SuperuserOnly(permissions.BasePermission):
    """Cloud accounts hold cloud keys: every method, read included, is for a superuser."""

    def has_permission(self, r, view) -> bool:
        user = r.user
        role = getattr(user, "role", None)
        return bool(user.is_authenticated and (user.is_superuser or (role and getattr(role, "is_superuser", False))))
