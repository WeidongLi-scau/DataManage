import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from library.models import AuditLog, UserTOTPDevice
from library.services.totp import (
    decrypt_totp_secret,
    encrypt_totp_secret,
    get_primary_totp_encryption_key,
    is_totp_secret_encrypted_with_primary,
)


class Command(BaseCommand):
    help = "Re-encrypt stored UserTOTPDevice secrets using the active primary TOTP encryption key."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report devices that would be re-encrypted without modifying database rows.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-encrypt even devices already encrypted under the active primary key.",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON statistics.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])
        force = bool(options["force"])
        as_json = bool(options["json"])

        try:
            get_primary_totp_encryption_key()
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        total = 0
        rotated = 0
        skipped_current = 0
        failed = 0

        device_ids = list(UserTOTPDevice.objects.order_by("pk").values_list("pk", flat=True))
        for device_id in device_ids:
            with transaction.atomic():
                qs = UserTOTPDevice.objects.filter(pk=device_id)
                if not dry_run:
                    qs = qs.select_for_update()
                device = qs.first()
                if device is None or not device.secret_encrypted:
                    continue
                total += 1

                if not force and is_totp_secret_encrypted_with_primary(device.secret_encrypted):
                    skipped_current += 1
                    continue

                try:
                    plaintext_secret = decrypt_totp_secret(device.secret_encrypted)
                    new_token = encrypt_totp_secret(plaintext_secret)
                except ValueError as exc:
                    failed += 1
                    self.stderr.write(
                        self.style.WARNING(
                            f"Failed to decrypt/rotate TOTP device pk={device.pk} user_id={device.user_id}: {exc}"
                        )
                    )
                    continue

                if not dry_run:
                    device.secret_encrypted = new_token
                    device.save(update_fields=["secret_encrypted"])
                rotated += 1

        if not dry_run and (rotated > 0 or failed > 0):
            AuditLog.objects.create(
                actor=None,
                action="system.totp_keys.rotate",
                object_type="System",
                object_id="totp_keys",
                details={
                    "total": total,
                    "rotated": rotated,
                    "skipped_current": skipped_current,
                    "failed": failed,
                    "force": force,
                },
            )

        stats = {
            "dry_run": dry_run,
            "force": force,
            "total": total,
            "rotated": rotated,
            "skipped_current": skipped_current,
            "failed": failed,
        }
        if as_json:
            self.stdout.write(json.dumps(stats, ensure_ascii=False, indent=2))
            return

        mode_label = "DRY-RUN" if dry_run else "APPLIED"
        lines = [
            f"rotate_totp_keys [{mode_label}]",
            f"  total: {total}",
            f"  rotated: {rotated}",
            f"  skipped_current: {skipped_current}",
            f"  failed: {failed}",
        ]
        self.stdout.write(self.style.SUCCESS("\n".join(lines)))
