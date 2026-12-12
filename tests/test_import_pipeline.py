import os
import ssl
import tempfile
import unittest
from datetime import datetime
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import RatingsToPlexRatingsWeb as web
from RatingsImportPipeline import (
    ImportOptions,
    ImportPipelineError,
    RatingsImportPipeline,
)
from RatingsToPlexRatingsController import RatingsToPlexRatingsController


class FakeItem:
    def __init__(
        self,
        guid,
        title,
        year,
        media_type="movie",
        user_rating=None,
        thumb=None,
    ):
        self.guid = guid
        self.guids = []
        self.title = title
        self.year = year
        self.type = media_type
        self.userRating = user_rating
        self.thumb = thumb
        self.ratingKey = guid
        self.rate_calls = []
        self.watched_calls = 0

    def rate(self, rating):
        self.rate_calls.append(rating)
        self.userRating = rating

    def markWatched(self):
        self.watched_calls += 1


class FakeSection:
    def __init__(self, title, section_type, items, scan_error=None):
        self.title = title
        self.type = section_type
        self.items = items
        self.scan_error = scan_error
        self.scan_count = 0

    def all(self):
        self.scan_count += 1
        if self.scan_error:
            raise self.scan_error
        return list(self.items)


class FakeLibrary:
    def __init__(self, sections):
        self._sections = sections

    def sections(self):
        return list(self._sections)

    def section(self, title):
        for section in self._sections:
            if section.title == title:
                return section
        raise KeyError(title)


class ImportPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(dir=os.path.dirname(__file__))

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_csv(self, name, contents):
        path = os.path.join(self.temp_dir.name, name)
        with open(path, "w", encoding="utf-8", newline="") as csv_file:
            csv_file.write(contents)
        return path

    @staticmethod
    def _options(
        source="IMDb",
        media_types=frozenset({"Movie", "TV Series"}),
        force=False,
        dry_run=False,
        watched=False,
    ):
        return ImportOptions(
            source=source,
            selected_media_types=media_types,
            force_overwrite=force,
            mark_watched=watched,
            dry_run=dry_run,
        )

    @staticmethod
    def _server(section):
        return SimpleNamespace(library=FakeLibrary([section]))

    def test_imdb_pipeline_plans_every_validation_and_match_outcome(self):
        update_item = FakeItem("imdb://tt1", "Update", 2001, user_rating=5)
        unchanged_item = FakeItem("imdb://tt2", "Unchanged", 2002, user_rating=7)
        mismatch_item = FakeItem("imdb://tt3", "Wrong Type", 2003, user_rating=4)
        invalid_item = FakeItem("imdb://tt4", "Invalid", 2004, user_rating=4)
        section = FakeSection(
            "Movies",
            "movie",
            [update_item, unchanged_item, mismatch_item, invalid_item],
        )
        filepath = self._write_csv(
            "imdb.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt1,Update,Movie,8,2001\n"
            "tt2,Unchanged,Movie,7,2002\n"
            "tt3,Wrong Type,TV Series,9,2003\n"
            ",Missing ID,Movie,6,2005\n"
            "tt4,Invalid,Movie,11,2004\n"
            "tt5,Missing,Movie,8,2006\n"
            "tt6,Filtered,TV Movie,8,2007\n",
        )
        pipeline = RatingsImportPipeline(self._server(section))

        plan = pipeline.build_plan(filepath, "Movies", self._options())

        self.assertEqual(
            [item.status for item in plan.items],
            [
                "will_update",
                "unchanged",
                "type_mismatch",
                "missing_id",
                "invalid_rating",
                "not_found",
            ],
        )
        self.assertEqual(plan.total_rows, 7)
        self.assertEqual(plan.matched_count, 3)
        self.assertEqual(plan.update_count, 1)
        self.assertEqual(section.scan_count, 1)

        result = pipeline.apply(plan)

        self.assertTrue(result.success)
        self.assertEqual(update_item.rate_calls, [8.0])
        self.assertEqual(unchanged_item.rate_calls, [])
        self.assertEqual(mismatch_item.rate_calls, [])
        self.assertEqual(result.stats["updated"], 1)
        self.assertEqual(result.stats["skipped_unchanged"], 1)
        self.assertEqual(result.stats["type_mismatch"], 1)
        self.assertEqual(result.stats["missing_id"], 1)
        self.assertEqual(result.stats["invalid_rating"], 1)
        self.assertEqual(result.stats["not_found"], 1)
        self.assertEqual(len(result.failures), 4)

    def test_letterboxd_uses_shared_validation_and_title_year_match(self):
        amelie = FakeItem("plex://movie/1", "Amélie", 2001, user_rating=8)
        section = FakeSection("Movies", "movie", [amelie])
        filepath = self._write_csv(
            "letterboxd.csv",
            "Name,Year,Rating\n"
            "AMÉLIE,2001,4\n"
            "Invalid,2002,0\n"
            "Missing Year,,3\n"
            "Not Present,2003,3.5\n",
        )
        pipeline = RatingsImportPipeline(self._server(section))

        plan = pipeline.build_plan(
            filepath,
            "Movies",
            self._options(source="Letterboxd", media_types=frozenset()),
        )

        self.assertEqual(
            [item.status for item in plan.items],
            ["unchanged", "invalid_rating", "missing_fields", "not_found"],
        )
        self.assertEqual(plan.items[0].new_rating, 8.0)

    def test_force_overwrite_and_dry_run_are_plan_and_apply_options(self):
        item = FakeItem("imdb://tt1", "Same", 2001, user_rating=8)
        section = FakeSection("Movies", "movie", [item])
        filepath = self._write_csv(
            "force.csv",
            "Const,Title,Title Type,Your Rating,Year,Date Rated\n"
            "tt1,Same,Movie,8,2001,2024-07-20\n",
        )
        server = self._server(section)
        server.query = Mock()
        messages = []
        pipeline = RatingsImportPipeline(server, log=messages.append)

        plan = pipeline.build_plan(
            filepath,
            "Movies",
            self._options(force=True, dry_run=True, watched=True),
        )
        result = pipeline.apply(plan)

        self.assertEqual(plan.items[0].status, "will_update")
        self.assertEqual(result.stats["updated"], 1)
        self.assertTrue(result.stats["dry_run"])
        self.assertEqual(item.rate_calls, [])
        self.assertEqual(item.watched_calls, 0)
        server.query.assert_not_called()
        self.assertIn("with rating date 2024-07-20", messages[0])

    def test_import_sends_exported_date_when_reapplying_same_rating(self):
        item = FakeItem("imdb://tt1", "Same", 2001, user_rating=8)
        item.ratingKey = 123
        server = self._server(FakeSection("Movies", "movie", [item]))
        server.query = Mock()
        server._session = SimpleNamespace(put=Mock())
        pipeline = RatingsImportPipeline(server)
        exports = {
            "IMDb": "Const,Title,Title Type,Your Rating,Year,Date Rated\n"
                    "tt1,Same,Movie,8,2001,2024-07-20\n",
            "Letterboxd": "Name,Year,Rating,Date\nSame,2001,4,2024-07-20\n",
        }

        for source, contents in exports.items():
            with self.subTest(source=source):
                filepath = self._write_csv("dated.csv", contents)
                server.query.reset_mock()
                plan = pipeline.build_plan(filepath, "Movies", self._options(source=source, force=True))

                result = pipeline.apply(plan)

                self.assertEqual(result.stats["updated"], 1)
                server.query.assert_called_once()
                args, kwargs = server.query.call_args
                self.assertIs(kwargs["method"], server._session.put)
                url = urlsplit(args[0])
                self.assertEqual(url.path, "/:/rate")
                self.assertEqual(parse_qs(url.query), {
                    "key": ["123"],
                    "identifier": ["com.plexapp.plugins.library"],
                    "rating": ["8.0"],
                    "ratedAt": [str(int(datetime(2024, 7, 20).timestamp()))],
                })
                self.assertEqual(item.rate_calls, [])

    def test_preview_limit_does_not_change_total_csv_row_count(self):
        items = [FakeItem(f"imdb://tt{i}", f"Movie {i}", 2000 + i) for i in range(3)]
        section = FakeSection("Movies", "movie", items)
        filepath = self._write_csv(
            "limited.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt0,Movie 0,Movie,8,2000\n"
            "tt1,Movie 1,Movie,8,2001\n"
            "tt2,Movie 2,Movie,8,2002\n",
        )

        plan = RatingsImportPipeline(self._server(section)).build_plan(
            filepath,
            "Movies",
            self._options(),
            max_items=1,
        )

        self.assertEqual(len(plan.items), 1)
        self.assertEqual(plan.total_rows, 3)

    def test_scan_failure_aborts_instead_of_reporting_false_not_found(self):
        section = FakeSection("Movies", "movie", [], scan_error=OSError("offline"))
        filepath = self._write_csv(
            "scan.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt1,Movie,Movie,8,2000\n",
        )

        with self.assertRaisesRegex(ImportPipelineError, "Could not scan"):
            RatingsImportPipeline(self._server(section)).build_plan(
                filepath,
                "Movies",
                self._options(),
            )

    def test_preview_and_update_have_identical_planned_write_set(self):
        update_item = FakeItem("imdb://tt1", "Update", 2001, user_rating=5)
        unchanged_item = FakeItem("imdb://tt2", "Unchanged", 2002, user_rating=7)
        section = FakeSection("Movies", "movie", [update_item, unchanged_item])
        server = self._server(section)
        filepath = self._write_csv(
            "parity.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt1,Update,Movie,8,2001\n"
            "tt2,Unchanged,Movie,7,2002\n",
        )
        controller = RatingsToPlexRatingsController()
        controller.plex_connection = SimpleNamespace(server=server)
        values = {
            "-IMDB-": True,
            "-LETTERBOXD-": False,
            "-MOVIE-": True,
            "-TVSERIES-": False,
            "-TVMINISERIES-": False,
            "-TVMOVIE-": False,
            "-WATCHED-": False,
            "-FORCEOVERWRITE-": False,
            "-DRYRUN-": False,
            "-ALLLIBS-": False,
        }
        previous_controller = web.controller
        previous_path = web.uploaded_csv_path
        previous_config = {
            "TESTING": web.app.config.get("TESTING"),
            "REQUIRE_AUTH": web.app.config.get("REQUIRE_AUTH"),
            "CSRF_TOKEN": web.app.config.get("CSRF_TOKEN"),
        }
        web.controller = controller
        web.uploaded_csv_path = filepath
        web.app.config.update(TESTING=True, REQUIRE_AUTH=False, CSRF_TOKEN="test-csrf-token")

        try:
            preview_response = web.app.test_client().post(
                "/api/preview-items",
                json={"source": "IMDb", "library": "Movies", "movie": True},
                headers={"X-CSRF-Token": "test-csrf-token"},
            )
            self.assertEqual(preview_response.status_code, 200)
            preview_items = preview_response.get_json()["items"]
            planned_titles = {
                item["title"] for item in preview_items if item["status"] == "will_update"
            }

            with (
                patch.object(controller, "log_message"),
                patch.object(controller, "_export_failures_if_any"),
            ):
                self.assertTrue(controller.update_ratings(filepath, "Movies", values))
        finally:
            web.controller = previous_controller
            web.uploaded_csv_path = previous_path
            web.app.config.update(previous_config)

        written_titles = {
            item.title for item in (update_item, unchanged_item) if item.rate_calls
        }
        self.assertEqual(planned_titles, written_titles)
        self.assertEqual(planned_titles, {"Update"})

    def test_discover_fallback_matches_and_rates_imdb_items_not_on_server(self):
        local_item = FakeItem("imdb://tt1", "Local Movie", 2020, user_rating=5)
        local_item.ratingKey = 123
        discover_item = FakeItem(
            "plex://movie/5d776825880197001ec9038e",
            "Remote Movie",
            2021,
            media_type="movie",
            user_rating=None,
            thumb="https://metadata-static.plex.tv/poster.jpg",
        )
        discover_item.ratingKey = float("nan")
        discover_item.guids = [SimpleNamespace(id="imdb://tt2")]

        search_calls = []
        query_calls = []
        played_calls = []
        fake_put = object()
        account = SimpleNamespace(
            DISCOVER="https://discover.provider.plex.tv",
            _session=SimpleNamespace(put=fake_put),
            searchDiscover=lambda query, limit=10, libtype=None: (
                search_calls.append((query, limit, libtype)) or [discover_item]
            ),
            query=lambda url, method=None: query_calls.append((url, method)),
            markPlayed=lambda item: played_calls.append(item),
        )

        section = FakeSection("Movies", "movie", [local_item])
        filepath = self._write_csv(
            "imdb_discover.csv",
            "Const,Title,Title Type,Your Rating,Year,Date Rated\n"
            "tt1,Local Movie,Movie,8,2020,2024-07-20\n"
            "tt2,Remote Movie,Movie,9,2021,2024-07-21\n",
        )
        options = ImportOptions(
            source="IMDb",
            selected_media_types=frozenset({"Movie"}),
            mark_watched=True,
            include_discover=True,
        )
        server = self._server(section)
        server.query = Mock()
        server._session = SimpleNamespace(put=Mock())
        pipeline = RatingsImportPipeline(server, account=account)
        plan = pipeline.build_plan(filepath, "Movies", options)

        self.assertEqual([item.status for item in plan.items], ["will_update", "will_update"])
        self.assertEqual([item.is_discover for item in plan.items], [False, True])
        self.assertEqual(search_calls, [("Remote Movie", 10, "movie")])

        result = pipeline.apply(plan)
        self.assertTrue(result.success)
        self.assertEqual(result.stats["updated"], 2)
        self.assertEqual(result.stats["not_found"], 0)
        self.assertEqual(local_item.rate_calls, [])
        server.query.assert_called_once()
        local_query = urlsplit(server.query.call_args.args[0])
        self.assertEqual(local_query.path, "/:/rate")
        self.assertEqual(parse_qs(local_query.query)["ratedAt"], [str(int(datetime(2024, 7, 20).timestamp()))])
        self.assertEqual(local_item.watched_calls, 1)
        self.assertEqual(
            query_calls,
            [(
                "https://discover.provider.plex.tv/actions/rate"
                "?identifier=tv.plex.provider.discover&key=5d776825880197001ec9038e&rating=9.0",
                fake_put,
            )],
        )
        self.assertEqual(played_calls, [discover_item])

    def test_discover_disabled_by_default_leaves_unmatched_items_not_found(self):
        search_calls = []
        account = SimpleNamespace(
            searchDiscover=lambda *args, **kwargs: search_calls.append((args, kwargs)) or [],
        )
        section = FakeSection("Movies", "movie", [])
        filepath = self._write_csv(
            "imdb_no_discover.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt2,Remote Movie,Movie,9,2021\n",
        )
        pipeline = RatingsImportPipeline(self._server(section), account=account)
        plan = pipeline.build_plan(filepath, "Movies", self._options())

        self.assertEqual([item.status for item in plan.items], ["not_found"])
        self.assertEqual(search_calls, [])

    def test_discover_skips_titles_already_in_another_library(self):
        other_item = FakeItem("imdb://tt2", "Other Movie", 2020)
        server = SimpleNamespace(library=FakeLibrary([
            FakeSection("Selected", "movie", []),
            FakeSection("Other", "movie", [other_item]),
        ]))
        account = SimpleNamespace(searchDiscover=Mock(), query=Mock())
        pipeline = RatingsImportPipeline(server, account=account)
        filepath = self._write_csv(
            "other.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt2,Other Movie,Movie,8,2020\n",
        )
        options = ImportOptions("IMDb", frozenset({"Movie"}), include_discover=True)
        plan = pipeline.build_plan(filepath, "Selected", options)

        self.assertEqual(plan.items[0].status, "outside_library")
        self.assertEqual(pipeline.apply(plan).stats["outside_library"], 1)
        self.assertEqual(other_item.rate_calls, [])
        account.searchDiscover.assert_not_called()
        account.query.assert_not_called()

        all_libraries = ImportOptions("IMDb", frozenset({"Movie"}), include_discover=True, all_libraries=True)
        plan = pipeline.build_plan(filepath, "Selected", all_libraries)
        self.assertEqual(pipeline.apply(plan).stats["updated"], 1)
        self.assertEqual(other_item.rate_calls, [8.0])
        account.searchDiscover.assert_not_called()

    def test_discover_metadata_failure_does_not_block_local_ratings(self):
        class MissingGuids(SimpleNamespace):
            @property
            def guids(self):
                raise TimeoutError("metadata unavailable")

        class MissingRating(SimpleNamespace):
            @property
            def userRating(self):
                raise TimeoutError("metadata unavailable")

        candidates = {
            "Cloud Match": MissingGuids(guid="plex://movie/broken"),
            "Cloud Rating": MissingRating(guid="imdb://tt3"),
        }
        account = SimpleNamespace(searchDiscover=lambda title, **kwargs: [candidates[title]])
        local_item = FakeItem("imdb://tt1", "Local Movie", 2020)
        pipeline = RatingsImportPipeline(self._server(FakeSection("Movies", "movie", [local_item])), account=account)
        filepath = self._write_csv(
            "missing_metadata.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt1,Local Movie,Movie,7,2020\n"
            "tt2,Cloud Match,Movie,8,2020\n"
            "tt3,Cloud Rating,Movie,9,2020\n",
        )
        options = ImportOptions("IMDb", frozenset({"Movie"}), include_discover=True)
        plan = pipeline.build_plan(filepath, "Movies", options)

        self.assertEqual([item.status for item in plan.items], [
            "will_update", "discover_search_failed", "discover_search_failed",
        ])
        self.assertEqual(pipeline.apply(plan).stats["discover_search_failed"], 2)
        self.assertEqual(local_item.rate_calls, [7.0])

    def test_rating_dates_follow_browser_time_zone_and_daylight_saving(self):
        local_item = FakeItem("imdb://tt1", "Local Movie", 2020)
        server = self._server(FakeSection("Movies", "movie", [local_item]))
        server.query = Mock()
        server._session = SimpleNamespace(put=Mock())
        pipeline = RatingsImportPipeline(server)
        options = ImportOptions.from_values({
            "-IMDB-": True, "-MOVIE-": True, "-RATING-TIMEZONE-": "America/New_York",
        })
        filepath = self._write_csv(
            "time_zone.csv",
            "Const,Title,Title Type,Your Rating,Year,Date Rated\n"
            "tt1,Local Movie,Movie,8,2020,2024-01-20\n"
            "tt1,Local Movie,Movie,9,2020,2024-07-20\n",
        )

        self.assertEqual(pipeline.apply(pipeline.build_plan(filepath, "Movies", options)).stats["updated"], 2)
        timestamps = [int(parse_qs(urlsplit(call.args[0]).query)["ratedAt"][0]) for call in server.query.call_args_list]
        self.assertEqual(timestamps, [
            int(datetime.fromisoformat("2024-01-20T05:00:00+00:00").timestamp()),
            int(datetime.fromisoformat("2024-07-20T04:00:00+00:00").timestamp()),
        ])

    def test_discover_letterboxd_match_and_dry_run_makes_no_writes(self):
        discover_item = FakeItem(
            "plex://movie/abc123",
            "Past Lives",
            2023,
            media_type="movie",
        )
        discover_item.ratingKey = "abc123"
        query_calls = []
        played_calls = []
        account = SimpleNamespace(
            DISCOVER="https://discover.provider.plex.tv",
            _session=SimpleNamespace(put=object()),
            searchDiscover=lambda query, limit=10, libtype=None: [discover_item],
            query=lambda url, method=None: query_calls.append((url, method)),
            markPlayed=lambda item: played_calls.append(item),
        )
        section = FakeSection("Movies", "movie", [])
        filepath = self._write_csv(
            "letterboxd_discover.csv",
            "Name,Year,Rating\n"
            "Past Lives,2023,4.5\n",
        )
        options = ImportOptions(
            source="Letterboxd",
            selected_media_types=frozenset(),
            dry_run=True,
            mark_watched=True,
            include_discover=True,
        )
        pipeline = RatingsImportPipeline(self._server(section), account=account)
        plan = pipeline.build_plan(filepath, "Movies", options)

        self.assertEqual([item.status for item in plan.items], ["will_update"])
        self.assertTrue(plan.items[0].is_discover)
        self.assertEqual(plan.items[0].new_rating, 9.0)

        result = pipeline.apply(plan)
        self.assertEqual(result.stats["updated"], 1)
        self.assertEqual(query_calls, [])
        self.assertEqual(played_calls, [])

    def test_discover_rejects_conflicting_imdb_guids_and_retries_search_errors(self):
        wrong_primary = FakeItem("imdb://tt9998", "Same Title", 2020)
        wrong_alternate = FakeItem("plex://movie/wrong", "Same Title", 2020)
        wrong_alternate.guids = [SimpleNamespace(id="imdb://tt9999")]
        recovered_item = FakeItem("plex://movie/recovered", "Error Title", 2021)
        error_title_attempts = 0

        def _search(query, limit=10, libtype=None):
            nonlocal error_title_attempts
            if query == "Error Title":
                error_title_attempts += 1
                if error_title_attempts == 1:
                    raise TimeoutError("discover unavailable")
                return [recovered_item]
            return [wrong_primary, wrong_alternate]

        account = SimpleNamespace(searchDiscover=_search)
        section = FakeSection("Movies", "movie", [])
        filepath = self._write_csv(
            "imdb_edge.csv",
            "Const,Title,Title Type,Your Rating,Year\n"
            "tt1234,Same Title,Movie,8,2020\n"
            "tt5678,Error Title,Movie,7,2021\n",
        )
        options = ImportOptions(
            source="IMDb",
            selected_media_types=frozenset({"Movie"}),
            include_discover=True,
        )
        pipeline = RatingsImportPipeline(self._server(section), account=account)
        plan = pipeline.build_plan(filepath, "Movies", options)

        self.assertEqual([item.status for item in plan.items], ["not_found", "discover_search_failed"])
        result = pipeline.apply(plan)
        self.assertEqual(result.stats["discover_search_failed"], 1)
        self.assertIn("Retry the import", result.failures[1]["Reason"])

        retry_plan = pipeline.build_plan(filepath, "Movies", options)
        self.assertEqual([item.status for item in retry_plan.items], ["not_found", "will_update"])
        self.assertEqual(error_title_attempts, 2)

    def test_plex_image_proxy_validates_discover_posters(self):
        controller = RatingsToPlexRatingsController()
        server = SimpleNamespace(url=Mock())
        controller.plex_connection = SimpleNamespace(server=server)
        with (
            patch.object(web, "controller", controller),
            patch.dict(web.app.config, TESTING=True, REQUIRE_AUTH=False),
            patch.object(web.urllib.request, "build_opener") as build_opener,
        ):
            client = web.app.test_client()
            invalid = client.get("/api/plex-image", query_string={"thumb": "https://example.com/poster.jpg"})
            self.assertEqual(invalid.status_code, 400)
            build_opener.assert_not_called()

            poster_url = "https://metadata-static.plex.tv/poster.jpg"
            upstream = BytesIO(b"poster bytes")
            upstream.headers = Message()
            upstream.headers["Content-Type"] = "image/jpeg"
            build_opener.return_value.open.return_value = upstream
            poster = client.get("/api/plex-image", query_string={"thumb": poster_url})

            self.assertEqual(poster.status_code, 200)
            self.assertEqual(poster.data, b"poster bytes")
            redirect_handler, https_handler = build_opener.call_args.args
            self.assertIsNone(redirect_handler.redirect_request(None, None, 302, "Found", {}, poster_url))
            self.assertTrue(https_handler._context.check_hostname)
            self.assertEqual(https_handler._context.verify_mode, ssl.CERT_REQUIRED)
            build_opener.return_value.open.assert_called_once_with(poster_url, timeout=10)
            server.url.assert_not_called()


if __name__ == "__main__":
    unittest.main()
