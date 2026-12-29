"""ETAP 65: zdjęcia ukryte przed rodziną (widzi je tylko administrator), przywracanie komentarzy."""

import pytest
from django.test import Client
from django.urls import reverse

from albums.models import Album, Comment, Photo

FETCH = {"HTTP_X_REQUESTED_WITH": "fetch"}


def make_photo(album, name, position, **extra):
    return Photo.objects.create(
        album=album,
        name=name,
        source_name=f"{name}.png",
        position=position,
        checksum=f"{album.folder}-{name}",
        width=40,
        height=30,
        **extra,
    )


@pytest.fixture
def family(db, tmp_path, settings, make_user, group):
    settings.ARCHIVEHUB_ALBUMS_DIR = tmp_path
    album = Album.objects.create(folder="01_Brazowy", title="Brązowy", photo_count=2)
    album.groups.add(group)
    karolina = make_user("Karolina")
    karolina.family_groups.add(group)
    return {
        "album": album,
        "public": make_photo(album, "img_1", 1),
        "private": make_photo(album, "img_2", 2, is_private=True),
        "karolina": karolina,
    }


def test_private_photo_hidden_from_family(client, family):
    client.force_login(family["karolina"])
    album, private = family["album"], family["private"]
    gallery = client.get(reverse("albums:gallery", args=[album.pk])).content.decode()
    assert f"zdjecie-{family['public'].pk}" in gallery
    assert f"zdjecie-{private.pk}" not in gallery
    assert client.get(reverse("albums:photo", args=[album.pk, private.pk])).status_code == 404
    assert client.get(reverse("albums:thumb", args=[private.pk])).status_code == 404
    assert client.get(reverse("albums:download", args=[private.pk])).status_code == 404
    assert list(Photo.objects.visible_to(family["karolina"])) == [family["public"]]
    archive = client.get(reverse("archive")).content.decode()
    assert "1 zdjęcie" in archive


def test_master_sees_and_marks_private(master_client, family):
    album, private = family["album"], family["private"]
    gallery = master_client.get(reverse("albums:gallery", args=[album.pk])).content.decode()
    assert f"zdjecie-{private.pk}" in gallery
    assert 'class="is-private"' in gallery
    page = master_client.get(reverse("albums:photo", args=[album.pk, private.pk]) + "?komentarze=1")
    html = page.content.decode()
    assert "Ukryte przed rodziną." in html
    assert "Pokaż rodzinie" in html


def test_master_toggles_private(master_client, family):
    photo = family["public"]
    response = master_client.post(reverse("albums:private", args=[photo.pk]), {"ukryte": "1"}, **FETCH)
    assert response.status_code == 200
    assert "Pokaż rodzinie" in response.content.decode()
    photo.refresh_from_db()
    assert photo.is_private
    response = master_client.post(reverse("albums:private", args=[photo.pk]), {"ukryte": "0"})
    assert response.status_code == 302
    photo.refresh_from_db()
    assert not photo.is_private


def test_family_cannot_toggle_private(client, family):
    client.force_login(family["karolina"])
    photo = family["public"]
    assert client.post(reverse("albums:private", args=[photo.pk]), {"ukryte": "1"}).status_code == 404
    photo.refresh_from_db()
    assert not photo.is_private
    page = client.get(reverse("albums:photo", args=[family["album"].pk, photo.pk]) + "?komentarze=1")
    assert "Ukryj przed rodziną" not in page.content.decode()


def test_deleted_comment_kept_and_restored(client, master, family):
    master_client = Client()
    master_client.force_login(master)
    photo = family["public"]
    client.force_login(family["karolina"])
    client.post(reverse("albums:comments", args=[photo.pk]), {"text": "To ciocia Hela"})
    comment = Comment.objects.get()
    response = client.post(reverse("albums:comment_delete", args=[comment.pk]), **FETCH)
    assert response["X-Comment-Count"] == "0"
    assert not Comment.objects.exists()
    comment = Comment.all_objects.get()
    assert comment.deleted_at is not None and comment.deleted_by == family["karolina"]
    page = client.get(reverse("albums:photo", args=[family["album"].pk, photo.pk]) + "?komentarze=1")
    assert "To ciocia Hela" not in page.content.decode()

    deleted = master_client.get(reverse("panel:comment_list") + "?usuniete=1").content.decode()
    assert "To ciocia Hela" in deleted
    assert "przez autora" in deleted
    assert "To ciocia Hela" not in master_client.get(reverse("panel:comment_list")).content.decode()

    response = master_client.post(reverse("panel:comment_restore", args=[comment.pk]))
    assert response.status_code == 302
    assert Comment.objects.get().text == "To ciocia Hela"
    page = client.get(reverse("albums:photo", args=[family["album"].pk, photo.pk]) + "?komentarze=1")
    assert "To ciocia Hela" in page.content.decode()


def test_panel_delete_is_soft_and_asks_first(master_client, family):
    comment = Comment.objects.create(photo=family["public"], author=family["karolina"], text="Wesele")
    page = master_client.get(reverse("panel:comment_list")).content.decode()
    assert "data-confirm=" in page
    master_client.post(reverse("panel:comment_delete", args=[comment.pk]))
    assert not Comment.objects.exists()
    assert Comment.all_objects.get().deleted_at is not None


def test_deleted_comments_not_counted(client, family):
    photo = family["public"]
    Comment.objects.create(photo=photo, author=family["karolina"], text="Jest")
    gone = Comment.objects.create(photo=photo, author=family["karolina"], text="Usunięty")
    gone.soft_delete(family["karolina"])
    client.force_login(family["karolina"])
    gallery = client.get(reverse("albums:gallery", args=[family["album"].pk])).content.decode()
    assert 'data-comments="1"' in gallery
