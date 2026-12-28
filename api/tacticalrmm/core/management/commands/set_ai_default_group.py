"""Mark the cheapest usable agent group as the relay default (owner, 2026-11-12).

WHY: a relay key issued without a group had to be refused, and every "which group do I put on
this laptop?" question came back to a person. The answer is a group that is explicitly marked
public (AIAgentGroup.public_to_all_keys) and, among those, the cheapest one.

WHY A RANK AND NOT A PRICE: model prices live in the bridge's model catalogue, not in this
database - there is no cost column on AIModel, so code cannot honestly rank groups by dollars.
`cost_rank` is the admin's one-time ordering (lower = cheaper), and this command is what turns
it into the default. Nothing is guessed.

USAGE
    python manage.py set_ai_default_group                 # show the ranking, do nothing
    python manage.py set_ai_default_group --apply         # mark the cheapest public group
    python manage.py set_ai_default_group --group it-lite --public --apply
    python manage.py set_ai_default_group --group coding-plus --rank 30

The chosen group must have an ENABLED orchestrator, or it cannot run a chat at all.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F


class Command(BaseCommand):
    help = "Choose the default agent group handed to relay keys (cheapest public group by cost_rank)"

    def add_arguments(self, parser):
        parser.add_argument("--group", default="", help="slug (or id) to make the default")
        parser.add_argument("--rank", type=int, default=None,
                            help="set cost_rank on --group before choosing (lower = cheaper)")
        parser.add_argument("--apply", action="store_true", help="actually write the change")
        parser.add_argument("--public", dest="public", action="store_true", default=None,
                            help="also mark the chosen group public_to_all_keys (default when choosing)")
        parser.add_argument("--no-public", dest="public", action="store_false",
                            help="do not change the public flag")

    def handle(self, *a, **o):
        from core.models import AIAgentGroup

        enabled = AIAgentGroup.objects.filter(enabled=True).prefetch_related("members")
        if not enabled.exists():
            raise CommandError("There are no enabled agent groups.")

        target = None
        if o["group"]:
            s = str(o["group"]).strip()
            target = enabled.filter(slug=s).first()
            if not target and s.isdigit():
                target = enabled.filter(pk=int(s)).first()
            if not target:
                raise CommandError(f"No enabled agent group called '{s}'.")
        if target is not None and o["rank"] is not None:
            self.stdout.write(f"cost_rank for '{target.slug}': {target.cost_rank} -> {o['rank']}")
            if o["apply"]:
                target.cost_rank = o["rank"]
                target.save(update_fields=["cost_rank"])

        ranked = list(enabled.order_by(F("cost_rank").asc(nulls_last=True), "id"))
        self.stdout.write("\nenabled agent groups, cheapest first (cost_rank):")
        self.stdout.write(f"  {'slug':<14}{'rank':>6}  {'public':<7}{'default':<8}orchestrator")
        for g in ranked:
            orch = next((m for m in g.members.all() if m.role == "orchestrator" and m.enabled), None)
            self.stdout.write(
                f"  {g.slug:<14}{(g.cost_rank if g.cost_rank is not None else '-'):>6}  "
                f"{('yes' if g.public_to_all_keys else 'no'):<7}"
                f"{('yes' if g.is_default else 'no'):<8}"
                f"{(orch.provider + '/' + orch.model_id) if orch else 'MISSING'}"
            )

        if target is None:
            target = next((g for g in ranked if g.cost_rank is not None), None)
            if target is None:
                raise CommandError(
                    "No enabled group has a cost_rank, so there is no cheapest one to pick.\n"
                    "Record the ordering once, e.g.:\n"
                    "  manage.py set_ai_default_group --group it-lite --rank 10 --public --apply\n"
                    "  manage.py set_ai_default_group --group it --rank 20\n"
                    "  manage.py set_ai_default_group --group coding --rank 30"
                )

        if not target.members.filter(role="orchestrator", enabled=True).exists():
            raise CommandError(
                f"'{target.slug}' has no ENABLED orchestrator role, so a key pointed at it could "
                f"not start a chat. Fix the group's roster first."
            )

        public = o["public"] if o["public"] is not None else True
        changed = []
        if not target.is_default:
            changed.append("is_default")
        if public and not target.public_to_all_keys:
            changed.append("public_to_all_keys")
        if not changed:
            self.stdout.write(self.style.SUCCESS(
                f"\nNothing to do: '{target.slug}' is already the default"
                f"{' and public' if target.public_to_all_keys else ''}."))
            return

        self.stdout.write(
            f"\nchosen: '{target.slug}' (cost_rank {target.cost_rank if target.cost_rank is not None else 'unset'})"
            f" -> set {', '.join(changed)}"
        )
        if not o["apply"]:
            self.stdout.write(self.style.WARNING("DRY RUN - nothing written. Add --apply."))
            return
        target.is_default = True          # AIAgentGroup.save() clears is_default on the others
        if public:
            target.public_to_all_keys = True
        target.save(update_fields=["is_default", "public_to_all_keys"])

        from core.models import AIAgentGroup as G  # re-read: save() may have touched siblings
        again = G.public_default()
        self.stdout.write(self.style.SUCCESS(
            f"Done. New keys with no group named, and keys whose groups are all disabled, now get "
            f"'{again.slug if again else target.slug}'."
        ))
        if again is None:
            self.stdout.write(self.style.WARNING(
                "WARNING: no group is public_to_all_keys, so keys with no group are still refused. "
                "Re-run with --public, or set the flag on the group in Settings."
            ))
