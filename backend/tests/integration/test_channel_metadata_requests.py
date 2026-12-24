"""How many times adding or refreshing a channel asks YouTube for its metadata.

These tests run the real yt-dlp channel extractor and only replace its network
layer, because the behaviour they protect (reading the channel page header and
nothing else) depends on how yt-dlp treats our options.
"""
import io
import json
import os
from types import SimpleNamespace

import pytest
import yt_dlp
from yt_dlp.networking.common import Response
from yt_dlp.networking.exceptions import TransportError

from app.api import video_download_service
from app.metadata_service import image_service, metadata_service
from app.models import Channel

CHANNEL_ID = "UC1234567890123456789012"
BASE = "https://www.youtube.com/@Example"


def _channel_page(tabs, selected):
    """Minimal channel page: header metadata, the tab bar and one video."""
    video = {"richItemRenderer": {"content": {"videoRenderer": {
        "videoId": "aaaaaaaaaaa", "title": {"simpleText": "A video"}}}}}
    data = {
        "metadata": {"channelMetadataRenderer": {
            "title": "Example", "externalId": CHANNEL_ID, "description": "About",
            "vanityChannelUrl": "http://www.youtube.com/@Example",
            "avatar": {"thumbnails": [{"url": "https://yt3.googleusercontent.com/a=s900"}]},
        }},
        "contents": {"twoColumnBrowseResultsRenderer": {"tabs": [
            {"tabRenderer": {
                "title": tab.title(),
                "endpoint": {"commandMetadata": {"webCommandMetadata": {"url": f"/@Example/{tab}"}}},
                **({"selected": True, "content": {"richGridRenderer": {"contents": [video]}}}
                   if tab == selected else {}),
            }} for tab in tabs
        ]}},
    }
    return f"<script>var ytInitialData = {json.dumps(data)};</script>".encode()


@pytest.fixture
def youtube(monkeypatch, tmp_path):
    """Serve `pages` to yt-dlp and record every URL it requests."""
    fake = SimpleNamespace(pages={}, requests=[], downloads=[])

    def urlopen(self, request):
        url = request if isinstance(request, str) else request.url
        fake.requests.append(url)
        if url not in fake.pages:
            raise TransportError(f"not served by this test: {url}")
        return Response(io.BytesIO(fake.pages[url]), url, {"Content-Type": "text/html; charset=utf-8"})

    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", urlopen)
    monkeypatch.setattr(metadata_service, "media_root", str(tmp_path))
    monkeypatch.setattr(image_service, "_download_image",
                        lambda url, out, base: (True, os.path.join(out, f"{base}.jpg"), None))
    monkeypatch.setattr(video_download_service, "process_channel_downloads",
                        lambda channel, db: (fake.downloads.append(channel.name) or True, 0, None))
    monkeypatch.setattr("app.api.update_channel_in_yaml", lambda channel: None)
    return fake


def _serve_normal_channel(youtube):
    tabs = ["featured", "videos", "shorts", "streams"]
    for tab in tabs[1:]:
        youtube.pages[f"{BASE}/{tab}"] = _channel_page(tabs, tab)


def _saved_json(channel):
    with open(channel.metadata_path, encoding="utf-8") as f:
        return json.load(f)


def test_add_channel_reads_the_channel_page_once(test_client, db_session, youtube, tmp_path):
    _serve_normal_channel(youtube)

    response = test_client.post("/api/v1/channels", json={"url": BASE})

    assert response.status_code == 200
    assert youtube.requests == [f"{BASE}/videos"]

    channel = db_session.query(Channel).one()
    assert (channel.name, channel.channel_id) == ("Example", CHANNEL_ID)
    assert channel.metadata_status == "completed"
    assert channel.directory_path == str(tmp_path / f"Example [{CHANNEL_ID}]")
    assert channel.cover_image_path
    assert youtube.downloads == ["Example"]

    saved = _saved_json(channel)
    assert saved["title"] == "Example"
    assert saved["description"] == "About"
    assert [t["id"] for t in saved["thumbnails"]][-1] == "avatar_uncropped"
    assert "entries" not in saved


def test_refresh_reads_the_channel_page_once(test_client, db_session, youtube):
    _serve_normal_channel(youtube)
    channel_id = test_client.post("/api/v1/channels", json={"url": BASE}).json()["id"]
    channel = db_session.query(Channel).one()
    os.remove(channel.metadata_path)
    youtube.requests.clear()

    response = test_client.post(f"/api/v1/channels/{channel_id}/refresh-metadata")

    assert response.status_code == 200
    assert youtube.requests == [f"{BASE}/videos"]
    assert _saved_json(channel)["channel_id"] == CHANNEL_ID


def test_add_channel_that_only_has_shorts(test_client, db_session, youtube):
    """yt-dlp answers with a bare link to the Shorts tab here, which must still be followed."""
    tabs = ["featured", "shorts"]
    # YouTube shows the home tab when the requested Videos tab does not exist
    youtube.pages[f"{BASE}/videos"] = _channel_page(tabs, "featured")
    youtube.pages[f"{BASE}/shorts"] = _channel_page(tabs, "shorts")

    response = test_client.post("/api/v1/channels", json={"url": BASE})

    assert response.status_code == 200
    channel = db_session.query(Channel).one()
    assert channel.metadata_status == "completed"
    assert _saved_json(channel)["title"] == "Example - Shorts"
    assert not [url for url in youtube.requests if "watch" in url or "player" in url]


def test_add_unreachable_channel_is_rejected_and_leaves_nothing(test_client, db_session, youtube, tmp_path):
    response = test_client.post("/api/v1/channels", json={"url": BASE})

    assert response.status_code == 400
    assert "Failed to extract channel information" in response.json()["detail"]
    assert db_session.query(Channel).count() == 0
    assert os.listdir(tmp_path) == []


def test_failure_after_extraction_still_rolls_back(test_client, db_session, youtube, tmp_path, monkeypatch):
    _serve_normal_channel(youtube)

    def disk_full(*args, **kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr("app.youtube_service.json.dump", disk_full)

    response = test_client.post("/api/v1/channels", json={"url": BASE})

    assert response.status_code == 200
    assert db_session.query(Channel).one().metadata_status == "failed"
    assert os.listdir(tmp_path) == []
    assert youtube.downloads == []
