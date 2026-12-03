"""ETAP 64: kod rodzinny obok logowania i przeglądanie jako gość."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from accounts.models import FamilyGroup
from albums.models import Album, Comment, Photo

User = get_user_model()


def make_photo(album, name, position):
    return Photo.objects.create(
        album=album,
        name=name,
        source_name=f"{name}.png",
        position=position,
        checksum=f"{album.folder}-{name}",
        width=40,
        height=30,
    )


@pytest.fixture
def archive(db, tmp_path, settings, group, invite):
    settings.ARCHIVEHUB_ALBUMS_DIR = tmp_path
    album = Album.objects.create(folder="01_Brazowy", title="Brązowy")
    album.groups.add(group)
    other = Album.objects.create(folder="02_Obcy", title="Obcy")
    other.groups.add(FamilyGroup.objects.create(name="Włodyka"))
    return {"album": album, "photo": make_photo(album, "img_1", 1), "other": other}


def enter_as_guest(client, code="lipa-bocian-64"):
    response = client.post(reverse("join"), {"code": code})
    assert response.url == reverse("join_profile")
    return client.post(reverse("guest_login"))


def test_login_page_shows_code_next_to_login(client, db):
    page = client.get(reverse("login")).content.decode()
    assert "Zaloguj się" in page
    assert "Pierwszy raz tutaj?" in page
    assert f'action="{reverse("join")}"' in page
    # Kursor tylko w jednym polu.
    assert page.count("autofocus") == 1


def test_join_link_opens_same_page_with_code_focused(client, db):
    page = client.get(reverse("join")).content.decode()
    assert "Pierwszy raz tutaj?" in page
    assert 'name="code" maxlength="60" autocomplete="off" autocapitalize="none" autofocus' in page


def test_wrong_code_shows_error_on_login_page(client, db):
    response = client.post(reverse("join"), {"code": "zly-kod"})
    assert response.status_code == 200
    assert "Ten kod nie działa" in response.content.decode()
    assert "Zaloguj się" in response.content.decode()


def test_profile_step_offers_guest(client, invite):
    client.post(reverse("join"), {"code": invite.code})
    page = client.get(reverse("join_profile")).content.decode()
    assert "Załóż swoje konto" in page
    assert "Przeglądaj jako gość" in page


def test_guest_sees_group_albums_only(client, archive, group):
    response = enter_as_guest(client)
    assert response.url == reverse("archive")
    guest = User.objects.get(is_guest=True)
    assert list(guest.family_groups.all()) == [group]
    assert not guest.has_usable_password()
    assert guest.can_view_tree and not guest.can_edit_tree
    # Gość nie zajmuje miejsca w limicie użyć kodu.
    assert archive["album"].groups.first().invite_codes.first().uses == 0

    page = client.get(reverse("archive")).content.decode()
    assert "Brązowy" in page and "Obcy" not in page
    assert "Przeglądasz jako gość" in page
    assert "Załóż konto" in page
    assert reverse("albums:favorites") not in page
    assert client.get(reverse("albums:gallery", args=[archive["album"].pk])).status_code == 200
    assert client.get(reverse("albums:gallery", args=[archive["other"].pk])).status_code == 404
    assert client.get(reverse("family:tree")).status_code == 200


def test_guest_session_ends_with_browser(client, archive):
    enter_as_guest(client)
    assert client.session.get_expire_at_browser_close()


def test_guest_reuses_one_account_per_group(client, archive):
    enter_as_guest(client)
    client.post(reverse("logout"))
    enter_as_guest(client)
    assert User.objects.filter(is_guest=True).count() == 1


def test_guest_cannot_comment_or_edit(client, archive):
    enter_as_guest(client)
    photo = archive["photo"]
    page = client.get(reverse("albums:photo", args=[archive["album"].pk, photo.pk]) + "?komentarze=1")
    html = page.content.decode()
    assert "Dodaj komentarz" not in html
    assert "Zapisz opis" not in html
    assert "viewer__download" not in html
    assert "Komentować mogą osoby z kontem" in html

    response = client.post(reverse("albums:comments", args=[photo.pk]), {"text": "Ciocia Hela"})
    assert response.status_code == 403
    assert not Comment.objects.exists()
    response = client.post(reverse("albums:metadata", args=[photo.pk]), {"czesc": "opis", "place": "Kraków"})
    assert response.status_code == 403
    photo.refresh_from_db()
    assert photo.place == ""
    assert client.post(reverse("albums:favorite", args=[photo.pk]), {"ulubione": "1"}).status_code == 403
    assert client.post(reverse("family:person_add"), {"name": "Jan"}).status_code == 403


def test_guest_cannot_download_or_open_account_pages(client, archive):
    enter_as_guest(client)
    photo = archive["photo"]
    for url in (
        reverse("albums:download", args=[photo.pk]),
        reverse("albums:album_download_all", args=[archive["album"].pk]),
        reverse("albums:favorites"),
        reverse("add_code"),
        reverse("password_change"),
    ):
        response = client.get(url)
        assert response.status_code == 302, url
        assert response.url == reverse("archive")


def test_guest_signup_returns_to_profile_with_same_code(client, archive, group):
    enter_as_guest(client)
    response = client.post(reverse("guest_signup"))
    assert response.url == reverse("join_profile")
    response = client.post(
        reverse("join_profile"),
        {"nick": "Hela", "password1": "wakacje-nad-morzem", "password2": "wakacje-nad-morzem"},
    )
    assert response.url == reverse("archive")
    user = User.objects.get(username="Hela")
    assert list(user.family_groups.all()) == [group]
    assert not user.is_guest


def test_guest_hidden_in_panel_user_list(client, archive, master):
    enter_as_guest(client)
    client.post(reverse("logout"))
    guest = User.objects.get(is_guest=True)
    client.force_login(master)
    page = client.get(reverse("panel:user_list")).content.decode()
    assert guest.username not in page
    assert client.get(reverse("panel:user_detail", args=[guest.pk])).status_code == 404


def test_guest_cannot_log_in_with_password(client, archive):
    enter_as_guest(client)
    client.post(reverse("logout"))
    guest = User.objects.get(is_guest=True)
    response = client.post(reverse("login"), {"username": guest.username, "password": ""})
    assert response.status_code == 200
    assert "_auth_user_id" not in client.session


def test_guest_can_rotate(client, archive):
    enter_as_guest(client)
    photo = archive["photo"]
    response = client.post(reverse("albums:rotate", args=[photo.pk]), {"side": "awers", "direction": "prawo"})
    assert response.status_code == 200
    assert response.json()["rotation"] == 90
