"""A worker must be able to build every link on the Statistics page (#2545).

A Celery worker does not load the website's URL list. It uses the hand-written
``app.statistics_urls``, so a link missing there fails the whole sync, and only
for a library that holds that kind of title (#2285, #2469, #2545). This builds
one library holding every media type and syncs it the way a worker does.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from app import statistics_sync
from app.models import (
    TV,
    Album,
    Anime,
    Artist,
    BoardGame,
    Book,
    Comic,
    ComicIssue,
    CreditRoleType,
    Episode,
    Game,
    Item,
    ItemPersonCredit,
    Manga,
    MediaTypes,
    Movie,
    Music,
    Person,
    Podcast,
    PodcastEpisode,
    PodcastPlay,
    PodcastShow,
    Season,
    Sources,
    Status,
    Track,
    Video,
    VideoPlay,
)
from app.templatetags import app_tags

# Statistics gives these no card of their own: episodes count towards their show
# and season, and single comic issues are not aggregated.
NOT_LINKED = {MediaTypes.EPISODE.value, MediaTypes.COMIC_ISSUE.value}


def _hrefs(value):
    """Yield every link anywhere in a published statistics payload."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "href" and child:
                yield str(child)
            else:
                yield from _hrefs(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _hrefs(child)


class WorkerStatisticsLinkTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        # Links are memoised; one built by another test would hide a missing route.
        app_tags._reverse_cached.cache_clear()
        self.addCleanup(app_tags._reverse_cached.cache_clear)
        self.enterContext(
            patch(
                "app.statistics_sync.higher_priority_task_waiting", return_value=False
            )
        )
        self.user = get_user_model().objects.create_user(
            username="worker-links", password="secret123"
        )
        # Every type switched on, so none is left out of Statistics.
        for media_type in MediaTypes.values:
            if hasattr(self.user, f"{media_type}_enabled"):
                setattr(self.user, f"{media_type}_enabled", True)
        self.user.save()
        self.when = timezone.now() - timedelta(days=2)
        # Media type -> the address its card must link to.
        self.expected = {}
        self._build_library()

    def _item(self, media_type, name, source=Sources.MANUAL.value, **fields):
        return Item.objects.create(
            media_id=name,
            source=source,
            media_type=media_type,
            title=name,
            genres=["Drama"],
            runtime_minutes=50,
            **fields,
        )

    def _track(self, model, item, **fields):
        # bulk_create skips save() hooks that would ask a provider for details.
        values = {"status": Status.COMPLETED.value, "score": 8, **fields}
        return model.objects.bulk_create([model(item=item, **values)])[0]

    def _played(self, **fields):
        return {
            "user": self.user,
            "progress": 60,
            "start_date": self.when,
            "end_date": self.when,
            **fields,
        }

    def _build_show(self, name, **item_fields):
        show_item = self._item(MediaTypes.TV.value, name, **item_fields)
        show = self._track(TV, show_item, user=self.user)
        season_item = self._item(
            MediaTypes.SEASON.value, name, season_number=1, **item_fields
        )
        season = self._track(Season, season_item, user=self.user, related_tv=show)
        episode_item = self._item(
            MediaTypes.EPISODE.value,
            name,
            season_number=1,
            episode_number=1,
            **item_fields,
        )
        self._track(Episode, episode_item, related_season=season, end_date=self.when)
        return show_item, season_item

    def _build_library(self):
        for model, media_type in (
            (Movie, MediaTypes.MOVIE),
            (Anime, MediaTypes.ANIME),
            (Manga, MediaTypes.MANGA),
            (Game, MediaTypes.GAME),
            (Book, MediaTypes.BOOK),
            (Comic, MediaTypes.COMIC),
            (BoardGame, MediaTypes.BOARDGAME),
        ):
            item = self._item(media_type.value, f"link-{media_type.value}")
            self._track(model, item, **self._played())
            self.expected[media_type.value] = app_tags.media_url(item)
            if media_type == MediaTypes.BOOK:
                author = Person.objects.create(
                    source=Sources.OPENLIBRARY.value,
                    source_person_id="OL1A",
                    name="Ann Leckie",
                )
                ItemPersonCredit.objects.create(
                    item=item, person=author, role_type=CreditRoleType.AUTHOR.value
                )
                self.expected["author"] = "/person/openlibrary/OL1A/ann-leckie"

        issue = self._item(MediaTypes.COMIC_ISSUE.value, "link-comicissue")
        self._track(ComicIssue, issue, **self._played())

        show, season = self._build_show("link-show")
        self.expected[MediaTypes.TV.value] = app_tags.media_url(show)
        self.expected[MediaTypes.SEASON.value] = app_tags.media_url(season)
        self._build_show("link-anime-show", library_media_type=MediaTypes.ANIME.value)

        artist = Artist.objects.create(name="Link Artist")
        album = Album.objects.create(title="Link Album", artist=artist)
        track = self._item(
            MediaTypes.MUSIC.value, "link-track", Sources.MUSICBRAINZ.value
        )
        catalog_track = Track.objects.create(
            album=album, title="Link Track", duration_ms=200_000
        )
        Music.objects.create(
            item=track,
            status=Status.COMPLETED.value,
            score=8,
            **self._played(artist=artist, album=album, track=catalog_track),
        )
        self.expected[MediaTypes.MUSIC.value] = app_tags.music_album_url(
            {
                "id": album.id,
                "title": album.title,
                "artist_id": artist.id,
                "artist_name": artist.name,
            }
        )

        podcast_show = PodcastShow.objects.create(
            podcast_uuid="link-podcast", title="Link Podcast", slug="link-podcast"
        )
        podcast_episode = PodcastEpisode.objects.create(
            show=podcast_show, episode_uuid="link-episode", title="Link Episode"
        )
        podcast = self._track(
            Podcast,
            self._item(
                MediaTypes.PODCAST.value, "link-episode", Sources.POCKETCASTS.value
            ),
            **self._played(show=podcast_show, episode=podcast_episode),
        )
        PodcastPlay.objects.create(
            podcast=podcast,
            status=Status.COMPLETED.value,
            end_date=self.when,
            progress=60,
        )
        self.expected[MediaTypes.PODCAST.value] = app_tags.media_url(
            {
                "source": Sources.POCKETCASTS.value,
                "media_type": MediaTypes.PODCAST.value,
                "media_id": podcast_show.podcast_uuid,
                "title": podcast_show.title,
            }
        )

        video_item = self._item(
            MediaTypes.VIDEO.value, "link-video", Sources.YOUTUBE.value
        )
        video = self._track(Video, video_item, **self._played(length_seconds=3000))
        VideoPlay.objects.create(
            video=video, external_id="link-video", end_date=self.when
        )
        self.expected[MediaTypes.VIDEO.value] = app_tags.media_url(video_item)

    def test_library_covers_every_media_type(self):
        """A new media type must be added here before it can ship unchecked."""
        self.assertEqual(
            set(MediaTypes.values), set(self.expected) - {"author"} | NOT_LINKED
        )

    @override_settings(ROOT_URLCONF="config.celery_urls")
    def test_worker_sync_links_every_media_type(self):
        app_tags._reverse_cached.cache_clear()

        result = statistics_sync.run_sync(self.user.id, budget_seconds=600)

        self.assertEqual(result["status"], "done")
        hrefs = set(_hrefs(result["published"]))
        for kind, url in self.expected.items():
            with self.subTest(kind=kind):
                self.assertIn(url, hrefs)
