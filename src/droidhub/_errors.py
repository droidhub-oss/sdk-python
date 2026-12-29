from __future__ import annotations

from typing import Optional

__all__ = ["DroidHubError"]

# The codes a DroidHubError carries. The API may add codes: compare with the
# ones you handle and treat the rest as a failure.
#
# The API (status is its HTTP status):
#   unauthorized             401: the key isn't valid, was revoked or expired
#   insufficient_scope       403: the API key lacks a scope, or a stream key can't do this
#   insufficient_capability  403: the connection or stream key may not do this
#   wrong_room               403: a stream key for another room
#   identity_fixed           403: the stream key connects as another identity
#   identity_not_allowed     403: the stream key can't choose an identity
#   owner_protected          403: owners are managed in the dashboard
#   key_expiring             403: the API key expires within a day
#   invalid_request          400
#   not_found                404
#   not_connected            404: nobody with that identity is connected (status 0: this connection has ended,
#                            or its link is down)
#   payload_too_large        413: a data message over 15 KiB (from the SDK too, before sending)
#   rate_limited             429, with retry_after
#   room_paused              409: the room is paused
#   sdk_outdated             426: this version of the SDK can't send data any more
#   room_full                409: the room has all the connections its settings allow
#   too_many_rooms           409: the organisation's rooms-live limit
#   too_many_connections     409: the organisation's connections limit
#   too_many_video_streams   409: a room takes up to 8 video streams
#   too_many_hls_streams     409: the organisation's HLS limit
#   hls_capacity             503, with retry_after: HLS is full for everyone
#   settings_unavailable     503: settings can't be changed right now
#   publish_fixed            409: video.publish can't change on a live connection
#   media_fixed              409: the connection joined for data alone, so it can't be given video or audio
#   not_updatable            409: only API v2 connections can be changed
#   slug_taken               409
#   already_member           409
#   already_invited          409
#   no_owner                 409
#   too_many_invitations     409: the organisation's pending-invitation limit
#   member_limit_reached     409: members and waiting invitations fill the plan's members
#   already_rolled           409: that key was rolled already; roll its replacement
#   usage_limit_reached      402: the organisation used its plan's included minutes this month
#   spend_cap_reached        402: the organisation reached its spend cap this month
#   card_required            402: keeping recordings needs a card on file
#   recording_in_progress    409: the recording is still being written
#   pause_unconfirmed        503: the room is marked as paused (or resumed), but not every connection knows yet:
#                            try again
#   unavailable              503: the room's connections can't be reached right now
#   internal_error           500: the API failed; quote request_id when you report it
#
# The SDK (status 0 unless noted):
#   invalid_key              the key isn't a DroidHub key
#   network_error            the request never got an answer
#   http_error               an answer that wasn't a DroidHub error
#   missing_dependency       video or audio without the rtc extra (pip install "droidhub[rtc]")
#   unsupported              not in this runtime (browser-only features)
#   unsupported_transport    the server wants a newer SDK
#   connect_failed           the room couldn't be joined
#   publish_failed           the media connection refused to publish, or to stop publishing
#   invalid_signature        401: a webhook that doesn't match its secret
#   rpc_timeout              the other side didn't answer
#   rpc_unknown_method       the other side doesn't handle the method
#   rpc_error                the other side's handler failed without a code


class DroidHubError(Exception):
    """Every failure the SDK reports: an API error, a refused action, a network problem."""

    code: str
    """Machine-readable reason, such as ``not_found``, ``insufficient_scope`` or ``rate_limited``."""
    message: str
    status: int
    """HTTP status for API errors; 0 when the request never got an answer."""
    retry_after: Optional[float]
    """Seconds to wait before trying again, when the API said so."""
    request_id: Optional[str]
    """The API's id for the request (``req_…``, its X-Request-Id header). Find it in the
    console's Logs, and quote it when you report a problem."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 0,
        retry_after: Optional[float] = None,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after
        self.request_id = request_id

    def __repr__(self) -> str:
        return f"DroidHubError(code={self.code!r}, message={self.message!r}, status={self.status})"
