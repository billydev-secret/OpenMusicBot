from openmusicbot.matching import clean_youtube_title, select_best_match
from openmusicbot.models import SpotifyTrack, YouTubeMetadata


def test_clean_youtube_title_removes_noise_tokens() -> None:
    title = "Daft Punk - Harder Better Faster Stronger (Official Video) [HD] Lyrics"
    cleaned = clean_youtube_title(title)
    assert cleaned == "Daft Punk - Harder Better Faster Stronger"


def test_select_best_match_prefers_correct_track() -> None:
    metadata = YouTubeMetadata(
        video_id="abc123def45",
        title="Daft Punk - Harder Better Faster Stronger (Official Video)",
        channel_name="Daft Punk - Topic",
        source_url="https://www.youtube.com/watch?v=abc123def45",
    )
    candidates = [
        SpotifyTrack(
            track_id="correct",
            name="Harder, Better, Faster, Stronger",
            artists=["Daft Punk"],
        ),
        SpotifyTrack(
            track_id="wrong",
            name="Random Song",
            artists=["Another Artist"],
        ),
    ]

    decision = select_best_match(metadata, candidates, threshold=0.74)
    assert decision.best_candidate is not None
    assert decision.best_candidate.track.track_id == "correct"
    assert decision.best_candidate.confidence >= 0.74
    assert decision.is_confident is True


def test_select_best_match_below_threshold_when_unrelated() -> None:
    metadata = YouTubeMetadata(
        video_id="abc123def45",
        title="Unknown Soundtrack Clip",
        channel_name="Movie Clips",
        source_url="https://www.youtube.com/watch?v=abc123def45",
    )
    candidates = [
        SpotifyTrack(track_id="one", name="Different Song", artists=["Band A"]),
        SpotifyTrack(track_id="two", name="Another Track", artists=["Band B"]),
    ]

    decision = select_best_match(metadata, candidates, threshold=0.8)
    assert decision.best_candidate is not None
    assert decision.best_candidate.confidence < 0.8
    assert decision.is_confident is False

