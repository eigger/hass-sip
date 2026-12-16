"""Constants for the SIP Client integration."""

import logging

DOMAIN = "sip"
LOGGER = logging.getLogger(__package__)
ASSIST_HANGUP_TOOL_NAME = "sip__hang_up_current_call"
ASSIST_HANGUP_MERGED_TOOL_NAME = f"assist__{ASSIST_HANGUP_TOOL_NAME}"

# Config fields
CONF_SERVER = "server"
CONF_PORT = "port"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_DOMAIN = "domain"
CONF_CALLER_ID = "caller_id"
CONF_REGISTER_EXPIRATION = "register_expiration"
CONF_LOCAL_RTP_PORT = "local_rtp_port"
CONF_OUTBOUND_PROXY = "outbound_proxy"
CONF_AUTH_USERNAME = "authentication_username"
CONF_MEDIA_TIMEOUT = "media_timeout"
CONF_MAX_CALL_DURATION = "max_call_duration"
CONF_ASSIST_USER = "assist_user"
CONF_CODEC_PREFERENCE = "codec_preference"
CONF_USE_OBSERVED_ADDRESS = "use_observed_address"

# Defaults
DEFAULT_PORT = 5060
DEFAULT_REGISTER_EXPIRATION = 300
DEFAULT_LOCAL_RTP_PORT = 7078
DEFAULT_MEDIA_TIMEOUT = 30
DEFAULT_MAX_CALL_DURATION = 3600
DEFAULT_MAX_UTTERANCE_SECONDS = 60
DEFAULT_CODEC_PREFERENCE = "auto"
DEFAULT_USE_OBSERVED_ADDRESS = False
# Keys of sip_client.codecs.PRESETS (kept in sync by a test).
CODEC_PREFERENCE_OPTIONS = (
    "auto",
    "g711_pcmu_first",
    "g711_pcma_first",
    "g711_only_pcmu_first",
    "g711_only_pcma_first",
)

# Events fired by the integration
EVENT_SIP_STATE_CHANGED = "sip_state_changed"
EVENT_SIP_REGISTERED = "sip_registered"
EVENT_SIP_INCOMING_CALL = "sip_incoming_call"
EVENT_SIP_CALL_CONNECTED = "sip_call_connected"
EVENT_SIP_CALL_ENDED = "sip_call_ended"
EVENT_SIP_DTMF_DIGIT = "sip_dtmf_digit"
EVENT_SIP_PLAYBACK_DONE = "sip_playback_done"
EVENT_SIP_RECORDING_STARTED = "sip_recording_started"
EVENT_SIP_RECORDING_STOPPED = "sip_recording_stopped"
EVENT_SIP_ASSIST_REJECTED = "sip_assist_rejected"
