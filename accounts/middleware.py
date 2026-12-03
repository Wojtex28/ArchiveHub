"""ETAP 64: gość tylko ogląda.

Konto gościa nie może niczego zapisać (komentarze, opisy, drzewo, ulubione) ani pobierać plików.
Wyjątek: obracanie zdjęć leżących bokiem (0.64.1).
Przyciski są ukryte w szablonach, a ta warstwa pilnuje tego także przy wywołaniach z pominięciem strony.
"""

from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.urls import Resolver404, resolve

# Zapisy, które gość może zrobić: wylogowanie, motyw strony, zakładanie konta i obracanie zdjęć (0.64.1).
GUEST_POST_ALLOWED = {"logout", "set_theme", "guest_signup", "albums:rotate"}
# Strony, których gość nie otwiera: pobieranie, ulubione, własne albumy i ustawienia konta.
GUEST_PAGES_BLOCKED = {
    "albums:download",
    "albums:download_reverse",
    "albums:album_download",
    "albums:album_download_all",
    "albums:favorites",
    "albums:favorites_download",
    "albums:own_album",
    "albums:own_album_download",
    "albums:photo_collections",
    "add_code",
    "password_change",
    "two_factor",
}
GUEST_MESSAGE = "Jako gość możesz tylko oglądać. Żeby komentować, opisywać i pobierać zdjęcia, załóż konto."


def _view_name(request):
    try:
        return resolve(request.path_info).view_name
    except Resolver404:
        return None


class GuestReadOnlyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and getattr(user, "is_guest", False):
            name = _view_name(request)
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                if name not in GUEST_POST_ALLOWED:
                    return HttpResponseForbidden(GUEST_MESSAGE, content_type="text/plain; charset=utf-8")
            elif name in GUEST_PAGES_BLOCKED:
                messages.info(request, GUEST_MESSAGE)
                return redirect("archive")
        return self.get_response(request)
