"""Prove the Twilio Verify keys work against the real service.

    python manage.py twilio_verify_probe --to +15715550142            # texts a code
    python manage.py twilio_verify_probe --to +15715550142 --code 123456   # checks it

Every run without --code sends a real, billed text. Prints the verification sid or the check
result, never a key.
"""

from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.integrations import twilio_verify


class Command(BaseCommand):
    help = "Send a sign-in text through Twilio Verify (billed), or check a code with --code."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--to", required=True, help="Phone number in E.164, e.g. +15715550142")
        parser.add_argument("--code", default="", help="The code from the text, to check it")

    def handle(self, *args, **options) -> None:
        phone, code = options["to"], options["code"]
        try:
            if code:
                result = twilio_verify.check(phone, code)
                self.stdout.write(f"check: {result}")
            else:
                sid = twilio_verify.start(phone)
                self.stdout.write(self.style.SUCCESS(f"text sent, verification {sid}"))
        except twilio_verify.TwilioVerifyError as exc:
            raise CommandError(
                f"Twilio Verify failed: {exc.code} (http {exc.status}, twilio {exc.twilio_code})"
            ) from exc
