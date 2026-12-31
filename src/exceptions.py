class LimitExceededError(Exception):
    """Exception raised when a limit or threshold has been exceeded."""


class WebParseError(Exception):
    """Exception raised when webpage parsing returns no usable content."""


class TranscriptDownloadError(Exception):
    """Exception raised when yt-dlp transiently fails to fetch subtitles."""


class ShareLinkResolveError(Exception):
    """Exception raised when a Pocket Casts share link does not expand to an episode."""

    def __init__(self, msg: str, *, transient: bool) -> None:
        """Store whether sending the link again may succeed."""
        super().__init__(msg)
        self.transient = transient


class FetchTranscriptError(Exception):
    """Exception raised when transcript retrieval fails via all backends."""


class PodcastAudioNotFoundError(ValueError):
    """Exception raised when a podcast page or feed gives no usable audio URL."""


class PodcastAudioTooLargeError(ValueError):
    """Exception raised when a podcast episode's audio is over the size limit."""


class DownloadTooSlowError(ValueError):
    """Exception raised when a streamed download runs past the total time limit."""


class PlaylistNotSupportedError(ValueError):
    """Exception raised when a YouTube link is a playlist or channel, not a video."""


class LiveStreamNotSupportedError(ValueError):
    """Exception raised when a YouTube link is a live stream that is still running."""


class TranscriptionError(Exception):
    """Exception raised when a transcription fails or returns invalid output."""


class SubtitleError(ValueError):
    """Exception raised when a subtitle file has nothing a model can summarize."""
