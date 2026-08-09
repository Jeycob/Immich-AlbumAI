from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterable, Iterator


class ImmichApiError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, uncertain: bool = False):
        super().__init__(message)
        self.status = status
        self.uncertain = uncertain


@dataclass(frozen=True)
class MetadataQuery:
    updated_after: str | None = None
    updated_before: str | None = None
    created_before: str | None = None
    with_deleted: bool = True
    visibility: str | None = None
    album_ids: tuple[str, ...] = ()
    with_exif: bool = True
    with_people: bool = True
    # Immich interprets false as "exclude every asset that belongs to a stack",
    # not merely "exclude stack children". AlbumAI needs complete membership.
    with_stacked: bool = True


class ImmichClient:
    """Narrow Immich client for metadata reads and managed album membership only."""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        *,
        timeout_seconds: int = 120,
        page_size: int = 1000,
        page_delay_seconds: float = 0.0,
        sleeper=time.sleep,
    ) -> None:
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        if page_delay_seconds < 0:
            raise ValueError("page_delay_seconds cannot be negative")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.page_size = page_size
        self.page_delay_seconds = float(page_delay_seconds)
        self._sleep = sleeper

    def _send(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
        retry_safe: bool,
    ) -> Any:
        url = f"{self.api_url}{path}"
        if query:
            encoded = urllib.parse.urlencode(
                {key: value for key, value in query.items() if value is not None},
                doseq=True,
            )
            if encoded:
                url = f"{url}?{encoded}"
        payload = None if body is None else json.dumps(body).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "x-api-key": self.api_key,
            "User-Agent": "Immich-AlbumAI/1",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"

        attempts = 4 if retry_safe else 1
        for attempt in range(attempts):
            request = urllib.request.Request(
                url, data=payload, headers=headers, method=method
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=self.timeout_seconds
                ) as response:
                    raw = response.read()
                    return json.loads(raw.decode("utf-8")) if raw else None
            except urllib.error.HTTPError as exc:
                # Response bodies can contain filenames, locations, person
                # names, or upstream debug details. They are deliberately not
                # propagated into controller exceptions because those are
                # written to Home Assistant/Docker logs.
                exc.read()
                retryable = exc.code in {408, 425, 429, 500, 502, 503, 504}
                if retry_safe and retryable and attempt + 1 < attempts:
                    retry_after = (
                        exc.headers.get("Retry-After") if exc.headers else None
                    )
                    try:
                        delay = float(retry_after) if retry_after else 2**attempt
                    except ValueError:
                        delay = 2**attempt
                    self._sleep(min(60.0, delay) + random.random() * 0.25)
                    continue
                raise ImmichApiError(
                    f"Immich {method} {path} failed with HTTP {exc.code}",
                    status=exc.code,
                    uncertain=not retry_safe and retryable,
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if retry_safe and attempt + 1 < attempts:
                    self._sleep(min(30.0, 2**attempt) + random.random() * 0.25)
                    continue
                raise ImmichApiError(
                    f"Immich {method} {path} failed: {exc}",
                    uncertain=not retry_safe,
                ) from exc
        raise AssertionError("request retry loop exhausted")

    def iter_metadata(self, query: MetadataQuery) -> Iterator[dict[str, Any]]:
        page = 1
        seen_pages = {page}
        seen: set[str] = set()
        while True:
            body: dict[str, Any] = {
                "page": page,
                "size": self.page_size,
                "order": "asc",
                "withExif": query.with_exif,
                "withPeople": query.with_people,
                "withDeleted": query.with_deleted,
                "withStacked": query.with_stacked,
            }
            if query.updated_after is not None:
                body["updatedAfter"] = query.updated_after
            if query.updated_before is not None:
                body["updatedBefore"] = query.updated_before
            if query.created_before is not None:
                body["createdBefore"] = query.created_before
            if query.visibility is not None:
                body["visibility"] = query.visibility
            if query.album_ids:
                body["albumIds"] = list(query.album_ids)

            response = self._send(
                "POST", "/search/metadata", body=body, retry_safe=True
            )
            if not isinstance(response, dict) or not isinstance(
                response.get("assets"), dict
            ):
                raise ImmichApiError(
                    "Immich POST /search/metadata returned an invalid assets page"
                )
            assets_page = response["assets"]
            raw_items = assets_page.get("items")
            if raw_items is None:
                items: list[Any] = []
            elif isinstance(raw_items, list):
                items = raw_items
            else:
                raise ImmichApiError(
                    "Immich POST /search/metadata returned invalid asset items"
                )
            for asset in items:
                if not isinstance(asset, dict):
                    raise ImmichApiError(
                        "Immich POST /search/metadata returned an invalid asset"
                    )
                asset_id = str(asset.get("id") or "")
                if not asset_id or asset_id in seen:
                    continue
                seen.add(asset_id)
                yield asset

            next_page = assets_page.get("nextPage")
            if next_page is None or next_page == "":
                return
            if isinstance(next_page, bool):
                raise ImmichApiError(
                    "Immich POST /search/metadata returned an invalid nextPage"
                )
            try:
                parsed_next_page = int(next_page)
            except (TypeError, ValueError) as exc:
                raise ImmichApiError(
                    "Immich POST /search/metadata returned an invalid nextPage"
                ) from exc
            if parsed_next_page < 1 or parsed_next_page in seen_pages:
                raise ImmichApiError(
                    "Immich POST /search/metadata returned a repeated nextPage"
                )
            seen_pages.add(parsed_next_page)
            page = parsed_next_page
            if self.page_delay_seconds:
                self._sleep(self.page_delay_seconds)

    def list_owned_albums(self) -> list[dict[str, Any]]:
        response = self._send(
            "GET", "/albums", query={"isOwned": "true"}, retry_safe=True
        )
        return list(response or [])

    def get_current_user(self) -> dict[str, Any]:
        response = self._send("GET", "/users/me", retry_safe=True)
        return dict(response or {})

    def get_server_version(self) -> dict[str, Any]:
        response = self._send("GET", "/server/version", retry_safe=True)
        return dict(response or {})

    def get_album(self, album_id: str) -> dict[str, Any]:
        escaped = urllib.parse.quote(album_id, safe="")
        response = self._send("GET", f"/albums/{escaped}", retry_safe=True)
        return dict(response or {})

    def get_album_asset_ids(self, album_id: str) -> set[str]:
        return {
            str(asset.get("id"))
            for asset in self.iter_metadata(
                MetadataQuery(
                    with_deleted=False,
                    album_ids=(album_id,),
                    with_exif=False,
                    with_people=False,
                )
            )
            if asset.get("id")
        }

    @staticmethod
    def _album_users_payload(
        album_users: Iterable[dict[str, str]] | None,
    ) -> list[dict[str, str]]:
        return [
            {"userId": album_user["userId"], "role": album_user["role"]}
            for album_user in album_users or ()
        ]

    def create_album(
        self,
        name: str,
        description: str,
        album_users: Iterable[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "albumName": name,
            "description": description,
            "assetIds": [],
        }
        users = self._album_users_payload(album_users)
        if users:
            body["albumUsers"] = users
        response = self._send(
            "POST",
            "/albums",
            body=body,
            retry_safe=False,
        )
        return dict(response or {})

    def update_album_name(self, album_id: str, name: str) -> dict[str, Any]:
        escaped = urllib.parse.quote(album_id, safe="")
        response = self._send(
            "PATCH",
            f"/albums/{escaped}",
            body={"albumName": name},
            retry_safe=True,
        )
        return dict(response or {})

    def add_album_users(
        self,
        album_id: str,
        album_users: Iterable[dict[str, str]],
    ) -> Any:
        users = self._album_users_payload(album_users)
        if not users:
            return []
        escaped = urllib.parse.quote(album_id, safe="")
        return self._send(
            "PUT",
            f"/albums/{escaped}/users",
            body={"albumUsers": users},
            retry_safe=True,
        )

    def add_album_assets(self, album_id: str, asset_ids: Iterable[str]) -> Any:
        ids = list(asset_ids)
        if not ids:
            return []
        escaped = urllib.parse.quote(album_id, safe="")
        return self._send(
            "PUT",
            f"/albums/{escaped}/assets",
            body={"ids": ids},
            retry_safe=True,
        )

    def remove_album_assets(self, album_id: str, asset_ids: Iterable[str]) -> Any:
        ids = list(asset_ids)
        if not ids:
            return []
        escaped = urllib.parse.quote(album_id, safe="")
        return self._send(
            "DELETE",
            f"/albums/{escaped}/assets",
            body={"ids": ids},
            retry_safe=True,
        )
