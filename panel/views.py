import logging
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch, Q, Sum
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from accounts.models import FamilyGroup, InviteCode
from accounts.views import needs_two_factor_setup
from albums.importer import (
    MIN_FREE_AFTER_IMPORT,
    free_space,
    import_dir,
    natural_key,
    queue_summary,
    share_overview,
)
from albums.metadata import change_rows
from albums.models import (
    Album,
    Comment,
    ImportJob,
    Person,
    Photo,
    PhotoChange,
    SyncReport,
    Tag,
    name_key,
    namesake_keys,
)
from albums.search import refresh_search_text
from albums.sync import albums_dir, sync_albums
from config import __version__
from core import backup, status
from core.login_photos import delete_login_photo, save_login_photo, save_login_photo_from_album
from core.models import Event, LoginPhoto
from family import checks as family_checks
from family import tree as family_tree
from family.models import TreeChange

from .codes import suggest_code
from .forms import (
    AlbumEditForm,
    AlbumForm,
    FamilyGroupForm,
    InviteCodeForm,
    LoginPhotoUploadForm,
    SetPasswordForm,
    UserCreateForm,
    UserEditForm,
)

logger = logging.getLogger(__name__)
User = get_user_model()


def _accounts():
    """Konta osób, bez wspólnych kont gości (ETAP 64)."""
    return User.objects.filter(is_guest=False)


def master_required(view):
    """Panel jest tylko dla administratora. Innym zalogowanym udaje, że nie istnieje (404)."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not (request.user.is_active and request.user.is_superuser):
            raise Http404
        if needs_two_factor_setup(request.user):
            # Ekran włączania sam wyjaśnia, dlaczego panel jest zamknięty.
            return redirect("two_factor")
        return view(request, *args, **kwargs)

    return wrapper


@master_required
def dashboard(request):
    albums = Album.objects.filter(folder_missing=False)
    # Ostatnie zdarzenia: dołączenia i synchronizacje, najnowsze na górze.
    events = [(person.date_joined, "join", person) for person in _accounts().order_by("-date_joined")[:8]] + [
        (report.started_at, "sync", report) for report in SyncReport.objects.all()[:8]
    ]
    events += [(job.finished_at, "import", job) for job in ImportJob.objects.exclude(finished_at=None)[:8]]
    events.sort(key=lambda event: event[0], reverse=True)
    return render(
        request,
        "panel/dashboard.html",
        {
            "user_count": User.objects.filter(is_active=True, is_guest=False).count(),
            "inactive_count": User.objects.filter(is_active=False, is_guest=False).count(),
            "album_count": albums.count(),
            "photo_count": albums.aggregate(total=Sum("photo_count"))["total"] or 0,
            "group_count": FamilyGroup.objects.count(),
            "code_count": InviteCode.objects.filter(is_active=True).count(),
            "last_sync": SyncReport.objects.first(),
            "pending_imports": ImportJob.objects.filter(
                status__in=[ImportJob.WAITING, ImportJob.PROCESSING]
            ).count(),
            "events": events[:8],
            "version": __version__,
            "backup": backup.read_status(),
            "server_problems": [check for check in status.all_checks() if not check.ok],
            "backup_hour": settings.ARCHIVEHUB_BACKUP_HOUR,
        },
    )


# --- Użytkownicy ------------------------------------------------------------


@master_required
def user_list(request):
    users = (
        User.objects.filter(is_guest=False)
        .order_by("-is_active", "username")
        .prefetch_related("family_groups")
    )
    return render(request, "panel/user_list.html", {"users": users, "tree_choices": User.TREE_ACCESS})


@master_required
@require_POST
def tree_access_all(request):
    """Dostęp do drzewa dla wszystkich kont naraz (administrator zawsze ma pełny)."""
    access = request.POST.get("tree_access")
    labels = dict(User.TREE_ACCESS)
    if access not in labels:
        messages.error(request, "Wybierz dostęp do drzewa.")
        return redirect("panel:user_list")
    changed = (
        User.objects.filter(is_superuser=False, is_guest=False)
        .exclude(tree_access=access)
        .update(tree_access=access)
    )
    logger.info("Administrator %s ustawił drzewo dla wszystkich kont: %s", request.user, access)
    messages.success(
        request, f"Drzewo rodzinne dla wszystkich kont: {labels[access]} (zmienione konta: {changed})."
    )
    return redirect("panel:user_list")


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def user_create(request):
    form = UserCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        nick = form.cleaned_data["nick"]
        user = User.objects.create_user(
            username=nick, password=form.cleaned_data["password"], display_name=nick
        )
        user.family_groups.set(form.cleaned_data["groups"])
        logger.info("Administrator %s utworzył konto %s", request.user, user.username)
        messages.success(request, f"Utworzono konto „{user.username}”.")
        return redirect("panel:user_detail", user.pk)
    return render(request, "panel/user_create.html", {"form": form})


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def user_detail(request, pk):
    person = get_object_or_404(User, pk=pk, is_guest=False)
    edit_form = UserEditForm(instance=person)
    password_form = SetPasswordForm(person)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "edit":
            edit_form = UserEditForm(request.POST, instance=person)
            if edit_form.is_valid():
                edit_form.save()
                messages.success(request, "Zapisano zmiany.")
                return redirect("panel:user_detail", person.pk)
        elif action == "password":
            password_form = SetPasswordForm(person, request.POST)
            if password_form.is_valid():
                person.set_password(password_form.cleaned_data["new_password"])
                person.save(update_fields=["password"])
                logger.info("Administrator %s ustawił nowe hasło dla %s", request.user, person.username)
                messages.success(
                    request, f"Ustawiono nowe hasło dla „{person.username}”. Stare sesje wygasły."
                )
                return redirect("panel:user_detail", person.pk)

    return render(
        request,
        "panel/user_detail.html",
        {
            "person": person,
            "edit_form": edit_form,
            "password_form": password_form,
            "visible_albums": Album.objects.visible_to(person),
        },
    )


@master_required
@require_POST
def user_toggle_active(request, pk):
    person = get_object_or_404(User, pk=pk)
    if person == request.user:
        messages.error(request, "Nie możesz wyłączyć własnego konta.")
    else:
        person.is_active = not person.is_active
        person.save(update_fields=["is_active"])
        state = "włączone" if person.is_active else "wyłączone"
        logger.info("Administrator %s: konto %s %s", request.user, person.username, state)
        messages.success(request, f"Konto „{person.username}” jest teraz {state}.")
    return redirect("panel:user_detail", person.pk)


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def user_delete(request, pk):
    person = get_object_or_404(User, pk=pk)
    if person == request.user or person.is_superuser:
        messages.error(request, "Konta administratora nie można usunąć z panelu.")
        return redirect("panel:user_detail", person.pk)
    if request.method == "POST":
        username = person.username
        person.delete()
        logger.info("Administrator %s usunął konto %s", request.user, username)
        messages.success(request, f"Usunięto konto „{username}”.")
        return redirect("panel:user_list")
    return render(request, "panel/user_delete.html", {"person": person})


# --- Kody rodzinne ----------------------------------------------------------


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def code_list(request):
    form = InviteCodeForm(request.POST or None, initial={"code": suggest_code()})
    if request.method == "POST":
        if not FamilyGroup.objects.exists():
            messages.error(request, "Najpierw utwórz grupę.")
            return redirect("panel:group_list")
        if form.is_valid():
            code = form.save(commit=False)
            code.created_by = request.user
            code.save()
            logger.info("Administrator %s utworzył kod dla grupy %s", request.user, code.group)
            messages.success(request, f"Utworzono kod „{code.code}” dla grupy {code.group}.")
            return redirect("panel:code_list")
    codes = InviteCode.objects.select_related("group").annotate(use_count=Count("joined_users"))
    return render(request, "panel/code_list.html", {"codes": codes, "form": form})


@master_required
@require_POST
def code_toggle_active(request, pk):
    code = get_object_or_404(InviteCode, pk=pk)
    code.is_active = not code.is_active
    code.save(update_fields=["is_active"])
    messages.success(request, f"Kod „{code.code}” jest teraz {'aktywny' if code.is_active else 'wyłączony'}.")
    return redirect("panel:code_list")


# --- Grupy ------------------------------------------------------------------


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def group_list(request):
    form = FamilyGroupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        group = form.save()
        messages.success(request, f"Utworzono grupę „{group.name}”.")
        return redirect("panel:group_list")
    groups = FamilyGroup.objects.prefetch_related(
        Prefetch("members", queryset=User.objects.filter(is_guest=False).order_by("username"))
    ).annotate(code_count=Count("invite_codes", distinct=True), album_count=Count("albums", distinct=True))
    return render(request, "panel/group_list.html", {"groups": groups, "form": form})


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def group_edit(request, pk):
    group = get_object_or_404(FamilyGroup, pk=pk)
    form = FamilyGroupForm(request.POST or None, instance=group)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Zapisano grupę.")
        return redirect("panel:group_list")
    return render(request, "panel/group_edit.html", {"group": group, "form": form})


# --- Albumy i uprawnienia ---------------------------------------------------


@master_required
def album_list(request):
    albums = Album.objects.prefetch_related("groups").select_related("cover")
    return render(
        request,
        "panel/album_list.html",
        {
            "albums": albums,
            "all_groups": FamilyGroup.objects.filter(sees_all_albums=True),
            "last_sync": SyncReport.objects.first(),
        },
    )


def _folder_size(path):
    try:
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    except OSError:
        return None


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def album_detail(request, pk):
    album = get_object_or_404(Album, pk=pk)
    form = AlbumForm(instance=album)
    groups = list(FamilyGroup.objects.all())
    if request.method == "POST":
        if request.POST.get("action") == "groups":
            editable = {g.pk for g in groups if not g.sees_all_albums}
            chosen = {int(v) for v in request.POST.getlist("groups") if v.isdigit() and int(v) in editable}
            album.groups.set(chosen)
            logger.info("Administrator %s zmienił grupy albumu %s", request.user, album.folder)
            messages.success(request, "Zapisano, kto widzi album.")
            return redirect("panel:album_detail", album.pk)
        form = AlbumForm(request.POST, instance=album)
        if form.is_valid():
            form.save()
            messages.success(request, "Zapisano album.")
            return redirect("panel:album_detail", album.pk)
    album_group_ids = set(album.groups.values_list("pk", flat=True))
    return render(
        request,
        "panel/album_detail.html",
        {
            "album": album,
            "form": form,
            "groups": groups,
            "album_group_ids": album_group_ids,
            "viewers": album.viewers(),
            "cover": album.cover_photo,
            "photos": album.photos.all(),
            "imports": album.imports.all()[:10],
            "disk_size": _folder_size(album.path),
        },
    )


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def album_edit(request, pk):
    """Edycja albumu otwierana z archiwum: nazwa, opis, lata i okładka w jednym miejscu."""
    album = get_object_or_404(Album, pk=pk)
    form = AlbumEditForm(request.POST or None, instance=album)
    if request.method == "POST" and form.is_valid():
        form.save()
        logger.info("Administrator %s zmienił album %s", request.user, album.folder)
        messages.success(request, "Zapisano album.")
        target = request.POST.get("next", "")
        if not url_has_allowed_host_and_scheme(
            target, {request.get_host()}, require_https=request.is_secure()
        ):
            target = reverse("albums:gallery", args=[album.pk])
        return redirect(target)
    photos = list(album.photos.filter(file_missing=False))
    return render(
        request,
        "albums/album_edit.html",
        {"album": album, "form": form, "photos": photos, "next": request.GET.get("next", "")},
    )


@master_required
@require_POST
def album_set_cover(request, pk, photo_pk):
    album = get_object_or_404(Album, pk=pk)
    album.cover = get_object_or_404(album.photos, pk=photo_pk)
    album.save(update_fields=["cover", "updated_at"])
    messages.success(request, f"Okładka albumu: zdjęcie {album.cover.name}.")
    return redirect("panel:album_detail", album.pk)


def _renumber(albums):
    for number, album in enumerate(albums, start=1):
        if album.position != number:
            album.position = number
            album.save(update_fields=["position"])


@master_required
@require_POST
def album_move(request, pk, direction):
    """Przesuwa album o jedno miejsce w górę albo w dół listy."""
    albums = list(Album.objects.all())
    index = next((i for i, a in enumerate(albums) if a.pk == pk), None)
    if index is None:
        raise Http404
    target = index - 1 if direction == "up" else index + 1
    if 0 <= target < len(albums):
        albums[index], albums[target] = albums[target], albums[index]
    with transaction.atomic():
        _renumber(albums)
    return redirect(f"{reverse('panel:album_list')}#album-{pk}")


@master_required
@require_POST
def album_sort_by_folder(request):
    albums = sorted(Album.objects.all(), key=lambda a: natural_key(a.folder))
    with transaction.atomic():
        _renumber(albums)
    messages.success(request, "Ułożono albumy według nazw folderów.")
    return redirect("panel:album_list")


@master_required
@require_POST
def album_reprocess(request, pk):
    album = get_object_or_404(Album, pk=pk)
    album.reprocess_requested = True
    album.save(update_fields=["reprocess_requested"])
    messages.success(
        request,
        "Album trafi do ponownego przetworzenia w ciągu minuty. "
        f"Skany muszą leżeć w udziale w folderze „{album.folder}”.",
    )
    return redirect("panel:album_detail", pk=album.pk)


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def permissions(request):
    """Tabela albumy × grupy. Grupy „widzą wszystko” mają kolumnę zawsze zaznaczoną."""
    albums = list(Album.objects.prefetch_related("groups"))
    groups = list(FamilyGroup.objects.all())
    editable_ids = {g.pk for g in groups if not g.sees_all_albums}

    if request.method == "POST":
        with transaction.atomic():
            for album in albums:
                chosen = {
                    int(value)
                    for value in request.POST.getlist(f"album-{album.pk}")
                    if value.isdigit() and int(value) in editable_ids
                }
                album.groups.set(chosen)
        logger.info("Administrator %s zapisał uprawnienia do albumów", request.user)
        messages.success(request, "Zapisano uprawnienia.")
        return redirect("panel:permissions")

    rows = [{"album": album, "group_ids": {g.pk for g in album.groups.all()}} for album in albums]
    return render(request, "panel/permissions.html", {"rows": rows, "groups": groups})


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def sync(request):
    if request.method == "POST":
        report = sync_albums(triggered_by=request.user)
        if report.error:
            messages.error(request, report.error)
        else:
            messages.success(
                request,
                f"Synchronizacja zakończona: {report.albums_total} albumów, {report.photos_total} zdjęć, "
                f"nowe: {len(report.new_albums)}.",
            )
        return redirect("panel:sync")
    folders, needed = share_overview()
    queue = queue_summary(folders)
    current = queue["current"]
    try:
        free = free_space()
    except OSError:
        free = None
    return render(
        request,
        "panel/sync.html",
        {
            "share_folders": folders,
            "queue": queue,
            "queue_time": human_duration(queue["seconds"]),
            "current_time": human_duration(current.seconds_left() if current else None),
            "space_needed": needed,
            "space_free": free,
            "space_short": free is not None and needed and free - needed < MIN_FREE_AFTER_IMPORT,
            "reports": SyncReport.objects.select_related("triggered_by")[:20],
            "albums_dir": albums_dir(),
            "import_dir": import_dir(),
            "imports": ImportJob.objects.select_related("album")[:20],
            "stable_minutes": settings.ARCHIVEHUB_IMPORT_STABLE_MINUTES,
        },
    )


def human_duration(seconds):
    """Szacowany czas po polsku, zaokrąglony: „ok. 2 godz. 10 min”; pusty, gdy brak danych."""
    if seconds is None:
        return ""
    minutes = max(round(seconds / 60), 1)
    if minutes < 60:
        return f"ok. {minutes} min"
    hours, minutes = divmod(round(minutes / 10) * 10, 60)
    return f"ok. {hours} godz." + (f" {minutes} min" if minutes else "")


# --- Tło strony logowania ---------------------------------------------------


@master_required
@require_http_methods(["GET", "HEAD", "POST"])
def login_photos(request):
    form = LoginPhotoUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        added, errors = 0, []
        for uploaded in form.cleaned_data["photos"]:
            try:
                save_login_photo(uploaded)
                added += 1
            except ValidationError as exc:
                errors.extend(exc.messages)
        if added:
            messages.success(request, f"Dodano zdjęcia: {added}.")
        for error in errors:
            messages.error(request, error)
        return redirect("panel:login_photos")
    # 0.61.0: wybór z albumów. Album z listy (?album=), a w nim miniatury do zaznaczenia.
    albums = list(Album.objects.filter(folder_missing=False))
    chosen_album = None
    if album_id := request.GET.get("album"):
        chosen_album = next((a for a in albums if str(a.pk) == album_id), None)
    used = set(LoginPhoto.objects.exclude(source_photo=None).values_list("source_photo_id", flat=True))
    return render(
        request,
        "panel/login_photos.html",
        {
            "form": form,
            "photos": LoginPhoto.objects.all(),
            "albums": albums,
            "chosen_album": chosen_album,
            "album_photos": list(chosen_album.photos.all()) if chosen_album else [],
            "used": used,
        },
    )


@master_required
@require_POST
def login_photo_pick(request):
    """Dodaje do tła zaznaczone zdjęcia z albumu (0.61.0)."""
    ids = [int(pk) for pk in request.POST.getlist("zdjecia") if pk.isdigit()]
    used = set(LoginPhoto.objects.exclude(source_photo=None).values_list("source_photo_id", flat=True))
    added, errors = 0, []
    for photo in Photo.objects.filter(pk__in=ids).exclude(pk__in=used).select_related("album"):
        try:
            save_login_photo_from_album(photo)
            added += 1
        except ValidationError as exc:
            errors.extend(exc.messages)
    if added:
        messages.success(request, f"Dodano do tła zdjęcia z albumu: {added}.")
    elif not errors:
        messages.info(request, "Nie zaznaczono żadnego nowego zdjęcia.")
    for error in errors:
        messages.error(request, error)
    album = request.POST.get("album", "")
    return redirect(reverse("panel:login_photos") + (f"?album={album}#z-albumow" if album.isdigit() else ""))


@master_required
@require_safe
def login_photo_preview(request, pk):
    """Podgląd w panelu, także zdjęć ukrytych (publiczny adres pokazuje tylko widoczne)."""
    photo = get_object_or_404(LoginPhoto, pk=pk)
    try:
        return FileResponse(photo.path.open("rb"), content_type="image/jpeg")
    except FileNotFoundError:
        raise Http404 from None


@master_required
@require_POST
def login_photo_toggle(request, pk):
    photo = get_object_or_404(LoginPhoto, pk=pk)
    photo.is_active = not photo.is_active
    photo.save(update_fields=["is_active"])
    return redirect("panel:login_photos")


@master_required
@require_POST
def login_photo_delete(request, pk):
    delete_login_photo(get_object_or_404(LoginPhoto, pk=pk))
    messages.success(request, "Usunięto zdjęcie z tła.")
    return redirect("panel:login_photos")


# Tyle najnowszych komentarzy pokazuje panel; starsze i tak widać pod zdjęciami.
COMMENTS_SHOWN = 200


@master_required
@require_safe
def comment_list(request):
    """Najnowsze komentarze ze wszystkich albumów, do przeglądania i usuwania.

    ETAP 65: ``?usuniete=1`` pokazuje usunięte (przez autorów i przez administratora), z przywracaniem.
    """
    deleted = request.GET.get("usuniete") == "1"
    if deleted:
        comments = (
            Comment.all_objects.exclude(deleted_at=None)
            .select_related("author", "deleted_by", "photo__album")
            .order_by("-deleted_at", "-pk")
        )
    else:
        comments = Comment.objects.select_related("author", "photo__album").order_by("-created_at", "-pk")
    return render(
        request,
        "panel/comment_list.html",
        {
            "comments": comments[:COMMENTS_SHOWN],
            "total": comments.count(),
            "shown": COMMENTS_SHOWN,
            "deleted": deleted,
            "deleted_count": Comment.all_objects.exclude(deleted_at=None).count(),
        },
    )


@master_required
@require_POST
def comment_delete(request, pk):
    comment = get_object_or_404(Comment.objects.select_related("photo__album"), pk=pk)
    logger.info("Administrator %s usunął komentarz %s: %r", request.user, comment.pk, comment.text[:200])
    comment.soft_delete(request.user)
    messages.success(request, "Usunięto komentarz. Możesz go przywrócić w zakładce „Usunięte”.")
    return redirect("panel:comment_list")


@master_required
@require_POST
def comment_restore(request, pk):
    """ETAP 65: przywraca usunięty komentarz pod zdjęciem."""
    comment = get_object_or_404(Comment.all_objects.exclude(deleted_at=None), pk=pk)
    comment.restore()
    logger.info("Administrator %s przywrócił komentarz %s", request.user, comment.pk)
    messages.success(request, "Przywrócono komentarz. Znowu widać go pod zdjęciem.")
    return redirect(reverse("panel:comment_list") + "?usuniete=1")


CHANGES_SHOWN = 100
NAMED = {"osoby": Person, "tagi": Tag}


@master_required
@require_safe
def descriptions(request):
    """Osoby i tagi z opisów zdjęć (do poprawiania literówek) i ostatnie zmiany opisów."""
    changes = PhotoChange.objects.select_related("user", "photo__album").order_by("-created_at", "-pk")
    changes = list(changes[:CHANGES_SHOWN])
    for change in changes:
        change.rows = change_rows(change)
    return render(
        request,
        "panel/descriptions.html",
        {
            "named": [
                ("Osoby", "osoby", _people_with_namesakes()),
                ("Tagi", "tagi", list(Tag.objects.annotate(count=Count("photos")))),
            ],
            "changes": changes,
            "shown": CHANGES_SHOWN,
        },
    )


def _people_with_namesakes():
    namesakes = namesake_keys()
    people = list(Person.objects.annotate(count=Count("photos")))
    for person in people:
        # Imienników odróżniają lata życia i to, czy są w drzewie.
        if person.key in namesakes:
            facts = [person.life, "w drzewie" if person.in_tree else "spoza drzewa"]
            person.namesake_hint = "imiennik: " + " · ".join(filter(None, facts))
    return people


@master_required
@require_POST
@transaction.atomic
def named_edit(request, kind, pk):
    """Zmiana nazwy osoby albo tagu. Nazwa, która już istnieje, łączy oba wpisy w jeden."""
    model = NAMED.get(kind)
    if model is None:
        raise Http404
    item = get_object_or_404(model, pk=pk)
    # Nazwa jest w tekście do wyszukiwania tych zdjęć, więc po każdej zmianie trzeba go przeliczyć.
    photo_ids = list(item.photos.values_list("pk", flat=True))
    if request.POST.get("action") == "delete":
        if model is Person and item.in_tree:
            messages.error(
                request,
                f"„{item.name}” jest w drzewie rodzinnym. Usuń tę osobę najpierw z drzewa (Drzewo → osoba).",
            )
            return redirect("panel:descriptions")
        logger.info("Administrator %s usunął %s %r", request.user, model._meta.verbose_name, item.name)
        item.delete()
        refresh_search_text(photo_ids)
        messages.success(request, f"Usunięto „{item.name}” ze wszystkich zdjęć.")
        return redirect("panel:descriptions")
    name = " ".join(request.POST.get("name", "").split())
    if not name or len(name) > model.MAX_LENGTH:
        messages.error(request, "Wpisz nazwę (najwyżej 100 znaków).")
        return redirect("panel:descriptions")
    others = list(model.objects.filter(key=name_key(name)).exclude(pk=item.pk)[:2])
    other = others[0] if others else None
    if model is Person and (len(others) > 1 or (other and other.in_tree and item.in_tree)):
        # Imiennicy w drzewie (ETAP 26): to różni ludzie, więc tylko zmiana nazwy, bez łączenia.
        if len(others) > 1:
            messages.error(request, f"Jest kilka osób „{name}”, więc nie wiadomo, z którą połączyć.")
            return redirect("panel:descriptions")
        other = None
        messages.info(
            request,
            f"W drzewie są teraz dwie osoby „{name}” (imiennicy). Jeśli to ta sama osoba, "
            "usuń jedną z drzewa i zmień nazwę jeszcze raz, żeby je połączyć.",
        )
    if other:
        for photo in item.photos.all():
            photo_items = getattr(photo, "people" if model is Person else "tags")
            photo_items.add(other)
        if model is Person:
            family_tree.merge_into(item, other)
        logger.info("Administrator %s połączył %r z %r", request.user, item.name, other.name)
        messages.success(request, f"Połączono „{item.name}” z „{other.name}”.")
        item.delete()
    else:
        old = item.name
        item.name = name
        item.save()
        messages.success(request, f"Zmieniono „{old}” na „{name}”.")
    refresh_search_text(photo_ids)
    return redirect("panel:descriptions")


# --- Stan serwera -------------------------------------------------------------

EVENT_KINDS = {
    "problemy": ("Problemy", lambda events: events.filter(level__gte=logging.WARNING)),
    "logowania": ("Logowania i konta", lambda events: events.filter(source__startswith="accounts")),
    "wszystko": ("Wszystko", lambda events: events),
}
EVENTS_SHOWN = 200


@master_required
@require_safe
def server_status(request):
    kind = request.GET.get("rodzaj", "problemy")
    if kind not in EVENT_KINDS:
        kind = "problemy"
    events = EVENT_KINDS[kind][1](Event.objects.all())
    return render(
        request,
        "panel/server_status.html",
        {
            "checks": status.all_checks(),
            "events": events[:EVENTS_SHOWN],
            "event_total": events.count(),
            "events_shown": EVENTS_SHOWN,
            "kinds": [(key, label) for key, (label, _) in EVENT_KINDS.items()],
            "kind": kind,
            "monitoring": bool(settings.ARCHIVEHUB_STATUS_TOKEN),
        },
    )


# --- Drzewo rodzinne: historia zmian -----------------------------------------

TREE_CHANGES_PER_PAGE = 50
TREE_FILTERS = ("osoba", "konto")


def _tree_filters(params):
    """Filtry historii z adresu: tylko liczby, reszta jest pomijana."""
    return {key: int(params[key]) for key in TREE_FILTERS if params.get(key, "").isdigit()}


def _tree_query(filters, page=None):
    parts = [f"{key}={value}" for key, value in filters.items()]
    if page and page > 1:
        parts.append(f"strona={page}")
    return "?" + "&".join(parts) if parts else ""


@master_required
@require_safe
def tree_history(request):
    """Wszystkie zmiany w drzewie, od najnowszych, z przyciskiem „Przywróć” przy każdej."""
    filters = _tree_filters(request.GET)
    changes = TreeChange.objects.select_related("user", "person", "reverts").prefetch_related(
        "reverted_by__user"
    )
    if "osoba" in filters:
        pk = filters["osoba"]
        # Relacja jest zapisana przy jednej osobie, a dotyczy dwóch.
        changes = changes.filter(
            Q(person_id=pk)
            | Q(after__parent=pk)
            | Q(after__child=pk)
            | Q(after__person1=pk)
            | Q(after__person2=pk)
            | Q(before__parent=pk)
            | Q(before__child=pk)
            | Q(before__person1=pk)
            | Q(before__person2=pk)
        )
    if "konto" in filters:
        changes = changes.filter(user_id=filters["konto"])
    page = Paginator(changes, TREE_CHANGES_PER_PAGE).get_page(request.GET.get("strona"))
    ids = set()
    for change in page:
        ids |= family_tree.related_ids(change)
    names = {pk: person.name for pk, person in Person.objects.in_bulk(ids).items()}
    for change in page:
        change.rows = family_tree.edit_rows(change)
        change.links = family_tree.link_rows(change, names)
        change.undone = next(iter(change.reverted_by.all()), None)
    people = (
        Person.objects.filter(Q(in_tree=True) | Q(pk=filters.get("osoba", 0)) | Q(tree_changes__isnull=False))
        .distinct()
        .order_by("key")
    )
    accounts = User.objects.filter(pk__in=TreeChange.objects.values("user")).order_by("username")
    return render(
        request,
        "panel/tree_history.html",
        {
            "page": page,
            "people": people,
            "accounts": accounts,
            "filters": filters,
            "filter_query": _tree_query(filters),
            "kinds": dict(TreeChange.KINDS),
            "issues": family_checks.issues_for(request.user),
            # ETAP 47: osoby z drzewa, przy których płci nie dało się podpowiedzieć z imienia.
            "genderless": Person.objects.filter(in_tree=True, gender="").order_by("key"),
        },
    )


@master_required
@require_POST
def tree_gender(request, pk):
    """Szybkie ustawienie płci z listy „Osoby bez płci” (Panel → Drzewo)."""
    person = get_object_or_404(Person, pk=pk)
    gender = request.POST.get("plec")
    if gender in ("K", "M"):
        before = family_tree.snapshot(person)
        person.gender = gender
        person.save(update_fields=["gender"])
        family_tree.edit_person(request.user, person, before)
        messages.success(request, f"{person.name}: {person.get_gender_display()}.")
    return redirect(reverse("panel:tree_history") + "#bez-plci")


@master_required
@require_POST
def tree_undo(request, pk):
    change = get_object_or_404(TreeChange, pk=pk)
    try:
        family_tree.undo(request.user, change)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        logger.info("Administrator %s cofnął zmianę w drzewie %s: %s", request.user, pk, change.summary)
        messages.success(request, f"Cofnięto: {change.summary}")
    filters = _tree_filters(request.POST)
    page = request.POST.get("strona", "")
    query = _tree_query(filters, int(page) if page.isdigit() else None)
    return redirect(reverse("panel:tree_history") + query)
