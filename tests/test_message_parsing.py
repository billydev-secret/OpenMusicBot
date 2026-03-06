from openmusicbot.message_parsing import extract_links, parse_spotify_playlist_id
from openmusicbot.models import LinkType


def test_extract_links_supported_types() -> None:
    message = (
        "track https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=123 "
        "album https://open.spotify.com/album/6akEvsycLGftJxYudPjmqK "
        "playlist https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M "
        "youtube https://www.youtube.com/watch?v=dQw4w9WgXcQ "
        "short https://youtu.be/oHg5SJYRHA0"
    )

    links = extract_links(message)
    assert len(links) == 5
    assert [link.link_type for link in links] == [
        LinkType.SPOTIFY_TRACK,
        LinkType.SPOTIFY_ALBUM,
        LinkType.SPOTIFY_PLAYLIST,
        LinkType.YOUTUBE_VIDEO,
        LinkType.YOUTUBE_VIDEO,
    ]
    assert links[0].item_id == "4uLU6hMCjMI75M1A2tKUQC"
    assert links[1].item_id == "6akEvsycLGftJxYudPjmqK"
    assert links[2].item_id == "37i9dQZF1DXcBWIGoYBM5M"
    assert links[3].item_id == "dQw4w9WgXcQ"
    assert links[4].item_id == "oHg5SJYRHA0"


def test_extract_links_deduplicates_same_id() -> None:
    message = (
        "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC "
        "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=dup"
    )
    links = extract_links(message)
    assert len(links) == 1
    assert links[0].item_id == "4uLU6hMCjMI75M1A2tKUQC"


def test_parse_spotify_playlist_id() -> None:
    valid = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc"
    invalid = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"
    assert parse_spotify_playlist_id(valid) == "37i9dQZF1DXcBWIGoYBM5M"
    assert parse_spotify_playlist_id(invalid) is None

