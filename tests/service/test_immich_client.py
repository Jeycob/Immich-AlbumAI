#!/usr/bin/env python3
"""Focused contract tests for the Immich v3.1 HTTP client."""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

from albumai_service.immich import (  # noqa: E402
    ImmichApiError,
    ImmichClient,
    MetadataQuery,
)


class JsonResponse:
    def __init__(self, value: Any) -> None:
        self._payload = json.dumps(value).encode("utf-8")

    def __enter__(self) -> "JsonResponse":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._payload


def request_at(mocked_urlopen: MagicMock, index: int = 0) -> Any:
    return mocked_urlopen.call_args_list[index].args[0]


def request_body(mocked_urlopen: MagicMock, index: int = 0) -> dict[str, Any]:
    request = request_at(mocked_urlopen, index)
    return json.loads(request.data.decode("utf-8"))


class ImmichClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.delays: list[float] = []
        self.client = ImmichClient(
            "https://photos.example/api/",
            "test-api-key",
            page_size=2,
            sleeper=self.delays.append,
        )

    def test_metadata_search_follows_next_page_token(self) -> None:
        responses = [
            JsonResponse(
                {
                    "assets": {
                        "items": [{"id": "asset-a"}, {"id": "asset-b"}],
                        "nextPage": "7",
                    }
                }
            ),
            JsonResponse(
                {
                    "assets": {
                        "items": [{"id": "asset-c"}, {"id": "asset-d"}],
                        "nextPage": None,
                    }
                }
            ),
        ]
        query = MetadataQuery(
            updated_after="2030-01-01T00:00:00.000Z",
            updated_before="2030-01-02T00:00:00.000Z",
            created_before="2030-01-02T00:00:00.000Z",
            visibility="timeline",
        )

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=responses,
        ) as mocked_urlopen:
            assets = list(self.client.iter_metadata(query))

        self.assertEqual(
            [asset["id"] for asset in assets],
            ["asset-a", "asset-b", "asset-c", "asset-d"],
        )
        self.assertEqual(mocked_urlopen.call_count, 2)
        first_body = request_body(mocked_urlopen, 0)
        second_body = request_body(mocked_urlopen, 1)
        self.assertEqual(first_body["page"], 1)
        self.assertEqual(second_body["page"], 7)
        self.assertEqual(first_body["size"], 2)
        self.assertEqual(first_body["order"], "asc")
        self.assertTrue(first_body["withStacked"])
        self.assertEqual(first_body["visibility"], "timeline")
        self.assertEqual(
            first_body["updatedAfter"], "2030-01-01T00:00:00.000Z"
        )
        self.assertEqual(
            first_body["updatedBefore"], "2030-01-02T00:00:00.000Z"
        )
        self.assertEqual(
            first_body["createdBefore"], "2030-01-02T00:00:00.000Z"
        )
        first_request = request_at(mocked_urlopen)
        self.assertEqual(first_request.get_method(), "POST")
        self.assertEqual(
            first_request.full_url,
            "https://photos.example/api/search/metadata",
        )
        headers = {key.lower(): value for key, value in first_request.header_items()}
        self.assertEqual(headers["x-api-key"], "test-api-key")

    def test_album_membership_uses_metadata_search_without_visibility_filter(self) -> None:
        response = JsonResponse(
            {
                "assets": {
                    "items": [{"id": "asset-a"}, {"id": "asset-b"}],
                    "nextPage": None,
                }
            }
        )

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            return_value=response,
        ) as mocked_urlopen:
            asset_ids = self.client.get_album_asset_ids("album-1")

        self.assertEqual(asset_ids, {"asset-a", "asset-b"})
        self.assertEqual(mocked_urlopen.call_count, 1)
        request = request_at(mocked_urlopen)
        body = request_body(mocked_urlopen)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            request.full_url, "https://photos.example/api/search/metadata"
        )
        self.assertEqual(body["albumIds"], ["album-1"])
        self.assertFalse(body["withDeleted"])
        self.assertFalse(body["withExif"])
        self.assertFalse(body["withPeople"])
        self.assertTrue(body["withStacked"])
        self.assertNotIn("visibility", body)

    def test_owner_user_and_server_requests_use_v3_endpoints(self) -> None:
        responses = [
            JsonResponse([{"id": "album-1"}]),
            JsonResponse({"id": "user-1"}),
            JsonResponse({"major": 3, "minor": 1, "patch": 0}),
        ]

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=responses,
        ) as mocked_urlopen:
            albums = self.client.list_owned_albums()
            user = self.client.get_current_user()
            version = self.client.get_server_version()

        self.assertEqual(albums, [{"id": "album-1"}])
        self.assertEqual(user, {"id": "user-1"})
        self.assertEqual(version, {"major": 3, "minor": 1, "patch": 0})
        self.assertEqual(
            [request_at(mocked_urlopen, index).full_url for index in range(3)],
            [
                "https://photos.example/api/albums?isOwned=true",
                "https://photos.example/api/users/me",
                "https://photos.example/api/server/version",
            ],
        )
        self.assertTrue(
            all(
                request_at(mocked_urlopen, index).get_method() == "GET"
                for index in range(3)
            )
        )

    def test_album_mutations_use_bulk_ids_and_retry_idempotent_request(self) -> None:
        responses = [
            urllib.error.URLError("connection reset"),
            JsonResponse([{"id": "asset-a", "success": True}]),
            JsonResponse([{"id": "asset-a", "success": True}]),
        ]

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=responses,
        ) as mocked_urlopen:
            added = self.client.add_album_assets(
                "album/unsafe", (asset_id for asset_id in ["asset-a"])
            )
            removed = self.client.remove_album_assets(
                "album/unsafe", ["asset-a"]
            )
            empty = self.client.add_album_assets("album/unsafe", [])

        self.assertEqual(added, [{"id": "asset-a", "success": True}])
        self.assertEqual(removed, [{"id": "asset-a", "success": True}])
        self.assertEqual(empty, [])
        self.assertEqual(mocked_urlopen.call_count, 3)
        self.assertEqual(len(self.delays), 1)
        self.assertEqual(
            [request_at(mocked_urlopen, index).get_method() for index in range(3)],
            ["PUT", "PUT", "DELETE"],
        )
        self.assertEqual(request_body(mocked_urlopen, 0), {"ids": ["asset-a"]})
        self.assertEqual(request_body(mocked_urlopen, 1), {"ids": ["asset-a"]})
        self.assertEqual(request_body(mocked_urlopen, 2), {"ids": ["asset-a"]})
        self.assertTrue(
            all(
                request_at(mocked_urlopen, index).full_url
                == "https://photos.example/api/albums/album%2Funsafe/assets"
                for index in range(3)
            )
        )

    def test_album_creation_is_not_retried_after_uncertain_transport_error(self) -> None:
        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=urllib.error.URLError("response lost"),
        ) as mocked_urlopen:
            with self.assertRaises(ImmichApiError) as raised:
                self.client.create_album("Trip", "managed marker")

        self.assertTrue(raised.exception.uncertain)
        self.assertEqual(mocked_urlopen.call_count, 1)
        request = request_at(mocked_urlopen)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://photos.example/api/albums")
        self.assertEqual(
            request_body(mocked_urlopen),
            {
                "albumName": "Trip",
                "description": "managed marker",
                "assetIds": [],
            },
        )
        self.assertEqual(self.delays, [])

    def test_album_creation_includes_users_only_when_configured(self) -> None:
        responses = [
            JsonResponse({"id": "album-with-users"}),
            JsonResponse({"id": "album-without-users"}),
        ]

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=responses,
        ) as mocked_urlopen:
            with_users = self.client.create_album(
                "Family trip",
                "managed marker",
                (
                    {"userId": user_id, "role": role, "ignored": "value"}
                    for user_id, role in [
                        ("user-1", "viewer"),
                        ("user-2", "editor"),
                    ]
                ),
            )
            without_users = self.client.create_album(
                "Private trip", "managed marker", []
            )

        self.assertEqual(with_users, {"id": "album-with-users"})
        self.assertEqual(without_users, {"id": "album-without-users"})
        self.assertEqual(
            request_body(mocked_urlopen, 0),
            {
                "albumName": "Family trip",
                "description": "managed marker",
                "assetIds": [],
                "albumUsers": [
                    {"userId": "user-1", "role": "viewer"},
                    {"userId": "user-2", "role": "editor"},
                ],
            },
        )
        self.assertEqual(
            request_body(mocked_urlopen, 1),
            {
                "albumName": "Private trip",
                "description": "managed marker",
                "assetIds": [],
            },
        )

    def test_update_album_name_is_idempotent_and_retry_safe(self) -> None:
        responses = [
            urllib.error.URLError("response lost"),
            JsonResponse({"id": "album-1", "albumName": "New name"}),
        ]

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=responses,
        ) as mocked_urlopen:
            response = self.client.update_album_name(
                "album/unsafe", "New name"
            )

        self.assertEqual(
            response, {"id": "album-1", "albumName": "New name"}
        )
        self.assertEqual(mocked_urlopen.call_count, 2)
        self.assertEqual(len(self.delays), 1)
        for index in range(2):
            request = request_at(mocked_urlopen, index)
            self.assertEqual(request.get_method(), "PATCH")
            self.assertEqual(
                request.full_url,
                "https://photos.example/api/albums/album%2Funsafe",
            )
            self.assertEqual(
                request_body(mocked_urlopen, index),
                {"albumName": "New name"},
            )

    def test_add_album_users_is_idempotent_and_retry_safe(self) -> None:
        responses = [
            urllib.error.URLError("response lost"),
            JsonResponse({"id": "album-1"}),
        ]

        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=responses,
        ) as mocked_urlopen:
            response = self.client.add_album_users(
                "album/unsafe",
                (
                    {"userId": user_id, "role": role}
                    for user_id, role in [
                        ("user-1", "viewer"),
                        ("user-2", "editor"),
                    ]
                ),
            )
            empty = self.client.add_album_users("album/unsafe", [])

        self.assertEqual(response, {"id": "album-1"})
        self.assertEqual(empty, [])
        self.assertEqual(mocked_urlopen.call_count, 2)
        self.assertEqual(len(self.delays), 1)
        for index in range(2):
            request = request_at(mocked_urlopen, index)
            self.assertEqual(request.get_method(), "PUT")
            self.assertEqual(
                request.full_url,
                "https://photos.example/api/albums/album%2Funsafe/users",
            )
            self.assertEqual(
                request_body(mocked_urlopen, index),
                {
                    "albumUsers": [
                        {"userId": "user-1", "role": "viewer"},
                        {"userId": "user-2", "role": "editor"},
                    ]
                },
            )

    def test_metadata_page_size_matches_v3_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "between 1 and 1000"):
            ImmichClient("https://photos.example/api", "key", page_size=1001)

    def test_http_error_body_is_not_propagated_to_logs(self) -> None:
        error = urllib.error.HTTPError(
            "https://photos.example/api/users/me",
            403,
            "Forbidden",
            {},
            io.BytesIO(b'sensitive filename, person, and location'),
        )
        with patch(
            "albumai_service.immich.urllib.request.urlopen",
            side_effect=error,
        ):
            with self.assertRaises(ImmichApiError) as raised:
                self.client.get_current_user()

        message = str(raised.exception)
        self.assertIn("HTTP 403", message)
        self.assertNotIn("sensitive filename", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
