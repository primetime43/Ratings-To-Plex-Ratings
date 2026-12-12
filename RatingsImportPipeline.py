import csv
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


IMDB_TYPE_TO_PLEX_TYPES = {
    "Movie": {"movie"},
    "TV Movie": {"movie"},
    "Short": {"movie"},
    "TV Series": {"show"},
    "TV Mini Series": {"show"},
    "TV Episode": {"episode"},
}


class ImportPipelineError(Exception):
    """Raised when an import plan cannot be built safely."""


DISCOVER_SEARCH_FAILURE = "Plex Discover search failed. Retry the import to search again."


@dataclass(frozen=True)
class ImportOptions:
    source: str
    selected_media_types: FrozenSet[str]
    force_overwrite: bool = False
    mark_watched: bool = False
    dry_run: bool = False
    all_libraries: bool = False
    include_discover: bool = False
    rating_timezone: Optional[ZoneInfo] = None

    @classmethod
    def from_values(cls, values: Dict[str, Any]) -> "ImportOptions":
        if values.get("-IMDB-"):
            source = "IMDb"
        elif values.get("-LETTERBOXD-"):
            source = "Letterboxd"
        else:
            raise ImportPipelineError("A supported ratings source must be selected")

        media_types = set()
        option_to_type = {
            "-MOVIE-": "Movie",
            "-TVSERIES-": "TV Series",
            "-TVMINISERIES-": "TV Mini Series",
            "-TVMOVIE-": "TV Movie",
            "-SHORT-": "Short",
            "-TVEPISODE-": "TV Episode",
        }
        for option_name, media_type in option_to_type.items():
            if values.get(option_name, False):
                media_types.add(media_type)

        timezone_name = values.get("-RATING-TIMEZONE-")
        try:
            rating_timezone = ZoneInfo(timezone_name) if timezone_name else None
        except (TypeError, ValueError, ZoneInfoNotFoundError) as error:
            raise ImportPipelineError("Invalid rating time zone") from error

        return cls(
            source=source,
            selected_media_types=frozenset(media_types),
            force_overwrite=bool(values.get("-FORCEOVERWRITE-", False)),
            mark_watched=bool(values.get("-WATCHED-", False)),
            dry_run=bool(values.get("-DRYRUN-", False)),
            all_libraries=bool(values.get("-ALLLIBS-", False)),
            include_discover=bool(values.get("-DISCOVER-", False)),
            rating_timezone=rating_timezone,
        )


@dataclass(frozen=True)
class ParsedRow:
    source: str
    raw: Dict[str, str]
    title: str
    year: str
    rating_text: str
    title_type: str = ""
    external_id: str = ""
    rated_date_text: str = ""


@dataclass(frozen=True)
class ParsedImport:
    rows: Sequence[ParsedRow]
    total_rows: int


@dataclass(frozen=True)
class ValidatedRow:
    parsed: ParsedRow
    new_rating: Optional[float]
    status: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class MatchedRow:
    validated: ValidatedRow
    plex_item: Any = None
    section: Any = None
    status: Optional[str] = None
    reason: str = ""
    is_discover: bool = False


@dataclass
class PlanItem:
    parsed: ParsedRow
    status: str
    matched: bool
    new_rating: Optional[float]
    current_rating: Optional[float]
    title: str
    year: str
    thumb: Optional[str]
    plex_item: Any = field(default=None, repr=False)
    section: Any = field(default=None, repr=False)
    reason: str = ""
    is_discover: bool = False

    def to_preview_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "year": self.year,
            "matched": self.matched,
            "status": self.status,
            "newRating": self.new_rating,
            "currentRating": self.current_rating,
            "thumb": self.thumb,
            "isDiscover": self.is_discover,
        }

    def failure_record(self, reason: Optional[str] = None) -> Dict[str, str]:
        failure_reason = reason or self.reason or self.status.replace("_", " ").title()
        if self.parsed.source == "IMDb":
            return {
                "Title": self.parsed.title,
                "Year": self.parsed.year,
                "IMDbID": self.parsed.external_id,
                "Reason": failure_reason,
                "YourRating": self.parsed.rating_text,
                "TitleType": self.parsed.title_type,
            }
        return {
            "Title": self.parsed.title,
            "Year": self.parsed.year,
            "Reason": failure_reason,
            "YourRating": self.parsed.rating_text,
        }


@dataclass(frozen=True)
class ImportPlan:
    source: str
    items: Sequence[PlanItem]
    total_rows: int
    options: ImportOptions

    @property
    def matched_count(self) -> int:
        return sum(1 for item in self.items if item.matched)

    @property
    def unmatched_count(self) -> int:
        return len(self.items) - self.matched_count

    @property
    def update_count(self) -> int:
        return sum(1 for item in self.items if item.status == "will_update")


@dataclass(frozen=True)
class ApplyResult:
    success: bool
    stats: Dict[str, Any]
    failures: Sequence[Dict[str, str]]


class RatingsImportPipeline:
    """One import path used by both preview and update.

    Every import follows the same parse -> validate -> match -> plan -> apply
    stages. Applying a plan never performs a second match.
    """

    def __init__(
        self,
        server: Any,
        log: Optional[Callable[[str], None]] = None,
        account: Any = None,
    ):
        self.server = server
        self.log = log or (lambda _message: None)
        self.account = account

    def parse(
        self,
        filepath: str,
        options: ImportOptions,
        max_items: int = 0,
    ) -> ParsedImport:
        parsed_rows: List[ParsedRow] = []
        total_rows = 0
        with open(filepath, "r", encoding="utf-8-sig", newline="") as csv_file:
            reader = csv.DictReader(csv_file)
            for raw_row in reader:
                total_rows += 1
                parsed_row = None
                if options.source == "IMDb":
                    title_type = (raw_row.get("Title Type") or "").strip()
                    if title_type not in options.selected_media_types:
                        continue
                    parsed_row = ParsedRow(
                        source="IMDb",
                        raw=raw_row,
                        title=(raw_row.get("Title") or "").strip(),
                        year=(raw_row.get("Year") or "").strip(),
                        rating_text=(raw_row.get("Your Rating") or "").strip(),
                        title_type=title_type,
                        external_id=(raw_row.get("Const") or "").strip(),
                        rated_date_text=(raw_row.get("Date Rated") or "").strip(),
                    )
                elif options.source == "Letterboxd":
                    parsed_row = ParsedRow(
                        source="Letterboxd",
                        raw=raw_row,
                        title=(raw_row.get("Name") or "").strip(),
                        year=(raw_row.get("Year") or "").strip(),
                        rating_text=(raw_row.get("Rating") or "").strip(),
                        rated_date_text=(raw_row.get("Date") or "").strip(),
                    )
                else:
                    raise ImportPipelineError(f"Unsupported ratings source: {options.source}")

                if max_items <= 0 or len(parsed_rows) < max_items:
                    parsed_rows.append(parsed_row)
        return ParsedImport(rows=parsed_rows, total_rows=total_rows)

    def validate(self, parsed_import: ParsedImport) -> Sequence[ValidatedRow]:
        validated_rows: List[ValidatedRow] = []
        for parsed in parsed_import.rows:
            if parsed.source == "IMDb" and not parsed.external_id:
                validated_rows.append(ValidatedRow(
                    parsed=parsed,
                    new_rating=None,
                    status="missing_id",
                    reason="Missing IMDb ID (Const)",
                ))
                continue
            if parsed.source == "Letterboxd" and (
                not parsed.title or not parsed.year or not parsed.rating_text
            ):
                validated_rows.append(ValidatedRow(
                    parsed=parsed,
                    new_rating=None,
                    status="missing_fields",
                    reason="Missing required field (Name/Year/Rating)",
                ))
                continue

            try:
                source_rating = float(parsed.rating_text)
            except (TypeError, ValueError):
                source_rating = math.nan

            if parsed.source == "IMDb":
                valid_rating = math.isfinite(source_rating) and 1 <= source_rating <= 10
                new_rating = source_rating
            else:
                valid_rating = math.isfinite(source_rating) and 0.5 <= source_rating <= 5
                new_rating = source_rating * 2

            if not valid_rating:
                validated_rows.append(ValidatedRow(
                    parsed=parsed,
                    new_rating=None,
                    status="invalid_rating",
                    reason="Invalid rating value",
                ))
                continue
            validated_rows.append(ValidatedRow(parsed=parsed, new_rating=new_rating))
        return validated_rows

    def match(
        self,
        validated_rows: Sequence[ValidatedRow],
        sections: Sequence[Any],
        source: str,
        include_discover: bool = False,
        other_sections: Sequence[Any] = (),
    ) -> Sequence[MatchedRow]:
        if not validated_rows:
            return []

        local_lookup = self._index_sections(sections, source)
        outside_library = {}
        discover_results = {}
        if include_discover:
            if self.account is None:
                raise ImportPipelineError("A Plex account is required to search Discover")
            pending = [
                row.parsed for row in validated_rows
                if not row.status and self._local_key(row.parsed) not in local_lookup
                and self._discover_query_key(row.parsed, source) is not None
            ]
            if pending:
                outside_library = self._index_sections(other_sections, source)
                discover_results = self._prefetch_discover(
                    [row for row in pending if self._local_key(row) not in outside_library], source
                )

        matched_rows: List[MatchedRow] = []
        for validated in validated_rows:
            if validated.status:
                matched_rows.append(MatchedRow(
                    validated=validated,
                    status=validated.status,
                    reason=validated.reason,
                ))
                continue

            parsed = validated.parsed
            local_key = self._local_key(parsed)
            match = local_lookup.get(local_key)
            if not match:
                query_key = self._discover_query_key(parsed, source) if include_discover else None
                if query_key is not None:
                    if local_key in outside_library:
                        matched_rows.append(MatchedRow(
                            validated=validated,
                            status="outside_library",
                            reason="Title is in another library on this server",
                        ))
                        continue
                    candidates = discover_results.get(query_key, ())
                    discover_item = None
                    if candidates:
                        try:
                            discover_item = self._match_discover(parsed, candidates)
                        except Exception:
                            candidates = None
                    if candidates is None:
                        matched_rows.append(MatchedRow(
                            validated=validated,
                            status="discover_search_failed",
                            reason=DISCOVER_SEARCH_FAILURE,
                        ))
                        continue
                    if discover_item is not None:
                        matched_rows.append(MatchedRow(
                            validated=validated,
                            plex_item=discover_item,
                            section=None,
                            is_discover=True,
                        ))
                        continue
                reason = (
                    "Not found in Plex by GUID"
                    if source == "IMDb"
                    else "Not found in Plex (title/year match failed)"
                )
                matched_rows.append(MatchedRow(
                    validated=validated,
                    status="not_found",
                    reason=reason,
                ))
                continue

            item, section = match
            if source == "IMDb":
                expected_types = IMDB_TYPE_TO_PLEX_TYPES.get(parsed.title_type, set())
                item_type = getattr(item, "type", None)
                if expected_types and item_type not in expected_types:
                    matched_rows.append(MatchedRow(
                        validated=validated,
                        plex_item=item,
                        section=section,
                        status="type_mismatch",
                        reason=f"Type mismatch (Plex={item_type})",
                    ))
                    continue
            matched_rows.append(MatchedRow(
                validated=validated,
                plex_item=item,
                section=section,
            ))
        return matched_rows

    @staticmethod
    def _local_key(parsed: ParsedRow) -> Tuple[str, str]:
        if parsed.source == "IMDb":
            return (f"imdb://{parsed.external_id}", "")
        return (parsed.title.lower(), parsed.year)

    @staticmethod
    def _index_sections(sections: Sequence[Any], source: str) -> Dict[Tuple[str, str], Tuple[Any, Any]]:
        lookup = {}
        for section in sections:
            try:
                section_items = section.all()
            except Exception as error:
                raise ImportPipelineError(
                    f'Could not scan Plex library "{getattr(section, "title", "?")}": {error}'
                ) from error
            for item in section_items:
                if source == "IMDb":
                    primary_guid = getattr(item, "guid", None)
                    if primary_guid:
                        lookup.setdefault((primary_guid, ""), (item, section))
                    for guid in getattr(item, "guids", []) or []:
                        guid_id = getattr(guid, "id", None)
                        if guid_id:
                            lookup.setdefault((guid_id, ""), (item, section))
                elif getattr(item, "type", None) == "movie":
                    title = (getattr(item, "title", "") or "").lower().strip()
                    year = str(getattr(item, "year", "") or "")
                    lookup.setdefault((title, year), (item, section))
        return lookup

    def plan(
        self,
        matched_rows: Sequence[MatchedRow],
        parsed_import: ParsedImport,
        options: ImportOptions,
    ) -> ImportPlan:
        plan_items: List[PlanItem] = []
        for matched in matched_rows:
            parsed = matched.validated.parsed
            item = matched.plex_item
            reason = matched.reason
            status = matched.status
            title, year, thumb = parsed.title, parsed.year, None
            current_rating = None
            if item is not None:
                try:
                    current_rating = self._current_rating(item)
                    title = getattr(item, "title", None) or title
                    year = str(getattr(item, "year", None) or year)
                    thumb = getattr(item, "thumb", None)
                except Exception:
                    if not matched.is_discover:
                        raise
                    item = None
                    status = "discover_search_failed"
                    reason = DISCOVER_SEARCH_FAILURE
            if not status:
                if (
                    not options.force_overwrite
                    and current_rating is not None
                    and abs(current_rating - matched.validated.new_rating) < 0.01
                ):
                    status = "unchanged"
                else:
                    status = "will_update"

            plan_items.append(PlanItem(
                parsed=parsed,
                status=status,
                matched=item is not None,
                new_rating=matched.validated.new_rating,
                current_rating=current_rating,
                title=title,
                year=year,
                thumb=thumb,
                plex_item=item,
                section=matched.section,
                reason=reason,
                is_discover=matched.is_discover,
            ))
        return ImportPlan(
            source=options.source,
            items=plan_items,
            total_rows=parsed_import.total_rows,
            options=options,
        )

    def build_plan(
        self,
        filepath: str,
        selected_library: str,
        options: ImportOptions,
        max_items: int = 0,
    ) -> ImportPlan:
        sections = self._resolve_sections(selected_library, options.all_libraries)
        other_sections = []
        if options.include_discover and not options.all_libraries:
            other_sections = [
                section for section in self._resolve_sections("", True)
                if section.title != selected_library
            ]
        parsed = self.parse(filepath, options, max_items=max_items)
        validated = self.validate(parsed)
        matched = self.match(
            validated,
            sections,
            options.source,
            include_discover=options.include_discover,
            other_sections=other_sections,
        )
        return self.plan(matched, parsed, options)

    def apply(self, plan: ImportPlan) -> ApplyResult:
        stats: Dict[str, Any] = {
            "updated": 0,
            "total_items": len(plan.items),
            "skipped_unchanged": 0,
            "missing_id": 0,
            "missing_fields": 0,
            "invalid_rating": 0,
            "not_found": 0,
            "outside_library": 0,
            "discover_search_failed": 0,
            "type_mismatch": 0,
            "rate_failed": 0,
            "dry_run": plan.options.dry_run,
        }
        failures: List[Dict[str, str]] = []

        for item in plan.items:
            if item.status == "unchanged":
                stats["skipped_unchanged"] += 1
                self.log(
                    f'Skipping unchanged rating for "{item.title} ({item.year})" '
                    f'existing={item.current_rating} incoming={item.new_rating}'
                )
                continue
            if item.status != "will_update":
                if item.status in stats:
                    stats[item.status] += 1
                failures.append(item.failure_record())
                if item.status == "type_mismatch":
                    self.log(
                        f'Skipped "{item.title} ({item.year})" - '
                        f'type mismatch (CSV: {item.parsed.title_type}, '
                        f'Plex: {getattr(item.plex_item, "type", "?")})'
                    )
                continue

            try:
                star_form = item.new_rating / 2.0
                discover_suffix = " (Discover)" if item.is_discover else ""
                rated_at = None
                date_note = ""
                if item.is_discover and item.parsed.rated_date_text:
                    date_note = " using the Discover import time"
                elif item.parsed.rated_date_text:
                    try:
                        rated_date = date.fromisoformat(item.parsed.rated_date_text)
                        local_midnight = datetime.combine(rated_date, time.min, tzinfo=plan.options.rating_timezone)
                        rated_at = int(local_midnight.timestamp())
                        if rated_at > datetime.now().timestamp():
                            raise ValueError("rating date is in the future")
                        date_note = f" with rating date {rated_date.isoformat()}"
                    except (ValueError, OverflowError, OSError):
                        rated_at = None
                        date_note = " using Plex's current date (invalid CSV rating date)"
                if plan.options.dry_run:
                    message = (
                        f'[DRY RUN] Would update "{item.title} ({item.year})"{discover_suffix} '
                        f'to {item.new_rating} ({star_form:.1f}\u2605){date_note}'
                    )
                    if plan.options.mark_watched:
                        message += " and mark watched"
                    self.log(message)
                else:
                    if item.is_discover:
                        self._rate_discover_item(item.plex_item, item.new_rating)
                    elif rated_at is None:
                        item.plex_item.rate(rating=item.new_rating)
                    else:
                        params = urlencode({
                            "key": item.plex_item.ratingKey,
                            "identifier": "com.plexapp.plugins.library",
                            "rating": item.new_rating,
                            "ratedAt": rated_at,
                        })
                        self.server.query(f"/:/rate?{params}", method=self.server._session.put)
                    self.log(
                        f'Updated Plex rating for "{item.title} ({item.year})"{discover_suffix} '
                        f'to {item.new_rating} ({star_form:.1f}\u2605){date_note}'
                    )
                    if plan.options.mark_watched:
                        try:
                            if item.is_discover:
                                self.account.markPlayed(item.plex_item)
                            else:
                                item.plex_item.markWatched()
                            self.log(f'Marked "{item.title} ({item.year})" as watched')
                        except Exception as error:
                            self.log(f"Error marking as watched for {item.title}: {error}")
                stats["updated"] += 1
            except Exception as error:
                stats["rate_failed"] += 1
                failures.append(item.failure_record(reason=f"Rate failed: {error}"))

        return ApplyResult(success=True, stats=stats, failures=failures)

    def _discover_query_key(self, parsed: ParsedRow, source: str) -> Optional[Tuple[str, str]]:
        if not parsed.title:
            return None
        if source == "Letterboxd":
            libtype = "movie"
        else:
            expected_types = IMDB_TYPE_TO_PLEX_TYPES.get(parsed.title_type, set())
            if "movie" in expected_types:
                libtype = "movie"
            elif "show" in expected_types:
                libtype = "show"
            else:
                return None
        return (parsed.title.lower().strip(), libtype)

    def _prefetch_discover(
        self,
        rows: Sequence[ParsedRow],
        source: str,
    ) -> Dict[Tuple[str, str], Optional[Sequence[Any]]]:
        pending: Dict[Tuple[str, str], str] = {}
        for parsed in rows:
            key = self._discover_query_key(parsed, source)
            if key is not None:
                pending.setdefault(key, parsed.title)

        if not pending:
            return {}

        self.log(f"Searching Plex Discover for {len(pending)} unmatched item(s)...")

        def _fetch(item: Tuple[Tuple[str, str], str]) -> Tuple[Tuple[str, str], Optional[Sequence[Any]]]:
            key, title = item
            _norm_title, libtype = key
            try:
                return key, list(self.account.searchDiscover(title, limit=10, libtype=libtype))
            except Exception as error:
                self.log(f'Discover search failed for "{title}": {error}')
                return key, None

        max_workers = min(8, len(pending))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            return dict(executor.map(_fetch, pending.items()))

    @staticmethod
    def _match_discover(parsed: ParsedRow, candidates: Sequence[Any]) -> Optional[Any]:
        target_imdb_guid = f"imdb://{parsed.external_id}" if parsed.source == "IMDb" else ""
        target_title = parsed.title.lower().strip()
        target_year = parsed.year.strip()
        title_matches = []
        for candidate in candidates:
            if target_imdb_guid:
                primary_guid = getattr(candidate, "guid", None) or ""
                if primary_guid == target_imdb_guid:
                    return candidate
                if primary_guid.startswith("imdb://"):
                    continue
                imdb_guids = {
                    guid.id for guid in (getattr(candidate, "guids", []) or [])
                    if (getattr(guid, "id", None) or "").startswith("imdb://")
                }
                if target_imdb_guid in imdb_guids:
                    return candidate
                if imdb_guids:
                    continue
            cand_title = (getattr(candidate, "title", "") or "").lower().strip()
            cand_year = str(getattr(candidate, "year", "") or "")
            if cand_title == target_title and target_year and cand_year == target_year:
                title_matches.append(candidate)
        return title_matches[0] if len(title_matches) == 1 else None

    @staticmethod
    def _discover_rating_key(plex_item: Any) -> str:
        guid = getattr(plex_item, "guid", "") or ""
        if "/" in guid:
            key = guid.rsplit("/", 1)[-1].strip()
            if key:
                return key
        rating_key = getattr(plex_item, "ratingKey", None)
        if rating_key is not None and not (isinstance(rating_key, float) and math.isnan(rating_key)):
            key = str(rating_key).strip()
            if key and key.lower() != "nan":
                return key
        raise ValueError("Missing Plex Discover ratingKey")

    def _rate_discover_item(self, plex_item: Any, rating: float) -> None:
        if self.account is None:
            raise ImportPipelineError("Plex account is required to rate Discover items")
        rating_key = self._discover_rating_key(plex_item)
        discover_base = getattr(self.account, "DISCOVER", "https://discover.provider.plex.tv")
        url = (
            f"{discover_base}/actions/rate"
            f"?identifier=tv.plex.provider.discover&key={rating_key}&rating={rating}"
        )
        self.account.query(url, method=self.account._session.put)

    def _resolve_sections(self, selected_library: str, all_libraries: bool) -> Sequence[Any]:
        try:
            if all_libraries:
                sections = [
                    section for section in self.server.library.sections()
                    if getattr(section, "type", "") in ("movie", "show")
                ]
                if not sections:
                    raise ImportPipelineError("No movie or TV libraries were found")
                return sections
            if not selected_library:
                raise ImportPipelineError("No library selected")
            return [self.server.library.section(selected_library)]
        except ImportPipelineError:
            raise
        except Exception as error:
            raise ImportPipelineError(
                f'Could not open Plex library "{selected_library}": {error}'
            ) from error

    @staticmethod
    def _current_rating(item: Any) -> Optional[float]:
        value = getattr(item, "userRating", None)
        if value is None:
            return None
        try:
            rating = float(value)
        except (TypeError, ValueError):
            return None
        return rating if math.isfinite(rating) else None
