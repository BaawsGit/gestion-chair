from django.core.management.base import BaseCommand, CommandError

from poulailler_core.backup import sync_local_and_remote


class Command(BaseCommand):
    help = "Synchronise automatiquement la base locale (SQLite) et la base en ligne (Supabase/Vercel) dans les deux sens."

    def add_arguments(self, parser):
        parser.add_argument(
            "--direction",
            choices=["both", "push", "pull"],
            default="both",
            help="Sens de synchronisation : both (bidirectionnel intelligent), push (local -> en ligne), pull (en ligne -> local).",
        )
        parser.add_argument(
            "--prefer",
            choices=["local", "remote"],
            default="local",
            help="En cas de modification simultanée du même enregistrement, quelle version privilégier (défaut: local).",
        )

    def handle(self, *args, **options):
        direction = options["direction"]
        prefer = options["prefer"]
        try:
            result = sync_local_and_remote(prefer=prefer, direction=direction)
        except Exception as exc:
            raise CommandError(f"Échec de la synchronisation : {exc}") from exc

        if not result["changed"]:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Déjà synchronisé ({result['total_records']} enregistrements identiques en local et en ligne)."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Synchronisation terminée ({result['total_records']} enregistrements) "
                    f"— Local mis à jour: {result['local_updated']}, En ligne mis à jour: {result['remote_updated']} "
                    f"— {result['stats']}"
                )
            )
