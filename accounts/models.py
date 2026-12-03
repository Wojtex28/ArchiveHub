from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.crypto import salted_hmac


class FamilyGroup(models.Model):
    """Grupa osób, np. „Bereza” albo „Najbliższa rodzina”.

    Kod rodzinny przypisuje do grupy, a grupa decyduje, które albumy widać.
    """

    name = models.CharField("nazwa", max_length=60, unique=True)
    description = models.CharField("opis", max_length=200, blank=True)
    sees_all_albums = models.BooleanField(
        "widzi wszystkie albumy",
        default=False,
        help_text="Także albumy dodane w przyszłości, bez zaznaczania ich w tabeli uprawnień.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "grupa"
        verbose_name_plural = "grupy"

    def __str__(self):
        return self.name


class User(AbstractUser):
    """Konto w archiwum.

    Login (``username``) to nick wybrany przy dołączaniu, np. „Karolina”.
    Wielkość liter nie ma znaczenia przy logowaniu i przy sprawdzaniu, czy nick jest wolny.
    """

    TREE_EDIT = "edit"
    TREE_VIEW = "view"
    TREE_NONE = "none"
    TREE_ACCESS = [
        (TREE_EDIT, "oglądanie i edycja"),
        (TREE_VIEW, "tylko oglądanie"),
        (TREE_NONE, "brak dostępu"),
    ]

    display_name = models.CharField("imię wyświetlane", max_length=60, blank=True)
    tree_access = models.CharField("drzewo rodzinne", max_length=10, choices=TREE_ACCESS, default=TREE_EDIT)
    family_groups = models.ManyToManyField(
        FamilyGroup, blank=True, related_name="members", verbose_name="grupy"
    )
    joined_with_code = models.ForeignKey(
        "InviteCode",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="joined_users",
        verbose_name="dołączył(a) kodem",
    )
    # Logowanie dwuskładnikowe (obowiązkowe dla konta master). Sekret zapisujemy dopiero
    # po potwierdzeniu pierwszym kodem z aplikacji.
    totp_secret = models.CharField(max_length=64, blank=True, editable=False)
    totp_enabled_at = models.DateTimeField(
        "logowanie dwuskładnikowe od", null=True, blank=True, editable=False
    )
    totp_last_counter = models.BigIntegerField(default=0, editable=False)
    # ETAP 64: wspólne konto gościa grupy (jedno na grupę). Tylko oglądanie, bez hasła,
    # sesja kończy się po wylogowaniu albo zamknięciu przeglądarki.
    is_guest = models.BooleanField("konto gościa", default=False, editable=False)

    class Meta:
        verbose_name = "użytkownik"
        verbose_name_plural = "użytkownicy"
        constraints = [
            models.UniqueConstraint(Lower("username"), name="accounts_user_username_ci_unique"),
        ]

    def __str__(self):
        return self.display_name or self.username

    @property
    def can_view_tree(self):
        return self.is_superuser or self.tree_access in (self.TREE_EDIT, self.TREE_VIEW)

    @property
    def can_edit_tree(self):
        return self.is_superuser or (self.tree_access == self.TREE_EDIT and not self.is_guest)

    @property
    def has_two_factor(self):
        return bool(self.totp_enabled_at and self.totp_secret)

    def _get_session_auth_hash(self, secret=None):
        # Jak w Django, ale z sekretem TOTP: włączenie lub wyłączenie logowania dwuskładnikowego
        # kończy sesje na innych urządzeniach. Bez sekretu skrót jest taki sam jak dotąd,
        # więc nikt nie zostaje wylogowany przy aktualizacji.
        return salted_hmac(
            "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash",
            self.password + self.totp_secret,
            secret=secret,
            algorithm="sha256",
        ).hexdigest()


class RecoveryCode(models.Model):
    """Jednorazowy kod zapasowy na wypadek utraty telefonu. Trzymamy tylko skrót."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="recovery_codes"
    )
    code_hash = models.CharField(max_length=64)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user", "code_hash"])]

    def __str__(self):
        return f"kod zapasowy {self.user}"


class InviteCode(models.Model):
    """Kod rodzinny: pozwala założyć konto i od razu przypisuje do grupy."""

    code = models.CharField("kod", max_length=60, unique=True)
    group = models.ForeignKey(
        FamilyGroup, on_delete=models.PROTECT, related_name="invite_codes", verbose_name="grupa"
    )
    note = models.CharField("notatka", max_length=200, blank=True)
    is_active = models.BooleanField("aktywny", default=True)
    max_uses = models.PositiveIntegerField("limit użyć", null=True, blank=True)
    expires_at = models.DateTimeField("ważny do", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "kod rodzinny"
        verbose_name_plural = "kody rodzinne"

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.normalize(self.code)
        super().save(*args, **kwargs)

    @staticmethod
    def normalize(raw):
        return " ".join(raw.split()).lower()

    @property
    def uses(self):
        return self.joined_users.count()

    def unusable_reason(self, now=None):
        """Zwraca powód, dla którego kodu nie można użyć, albo None."""
        now = now or timezone.now()
        if not self.is_active:
            return "wyłączony"
        if self.expires_at and self.expires_at <= now:
            return "wygasł"
        if self.max_uses is not None and self.uses >= self.max_uses:
            return "wykorzystany"
        return None


class FailedAttempt(models.Model):
    """Nieudana próba logowania lub podania kodu; podstawa limitu prób."""

    scope = models.CharField(max_length=20)
    key = models.CharField(max_length=200)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=["scope", "key", "created_at"])]

    def __str__(self):
        return f"{self.scope} {self.key}"
