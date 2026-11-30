from typing import Optional

from tools.connectors.base import (
    ActionAuditLogger,
    BaseWebAppConnector,
    ConfirmationManager,
    ConnectorRegistry,
    ConnectorRiskTier,
    SchemaValidationError,
    SelectorNotFoundError,
    SelectorSpec,
    SendRateLimiter,
    fuzzy_match_contact,
    is_gaming_mode_active,
    load_connector_config,
    validate_arguments,
    wrap_untrusted_content,
)
from tools.connectors.discord_connector import DiscordWebConnector
from tools.connectors.whatsapp_connector import WhatsAppWebConnector
from tools.connectors.spotify_connector import SpotifyConnector

_DEFAULT_REGISTRY: Optional[ConnectorRegistry] = None


def create_default_registry(
    profile_root: Optional[str] = None,
    audit_log_path: Optional[str] = None,
    max_sends_per_minute: Optional[int] = None,
) -> ConnectorRegistry:
    """Builds a ConnectorRegistry with Discord, WhatsApp, and Spotify connectors registered."""
    cfg = load_connector_config()
    rate_limiter = SendRateLimiter(
        max_per_minute=int(max_sends_per_minute or cfg.get("max_sends_per_minute", 3))
    )
    audit_logger = ActionAuditLogger(log_path=audit_log_path)
    confirmation_mgr = ConfirmationManager(ttl_sec=float(cfg.get("confirmation_ttl_sec", 120)))

    registry = ConnectorRegistry()
    registry.register_connector(
        DiscordWebConnector(
            profile_root=profile_root,
            rate_limiter=rate_limiter,
            audit_logger=audit_logger,
            confirmation_mgr=confirmation_mgr,
        )
    )
    registry.register_connector(
        WhatsAppWebConnector(
            profile_root=profile_root,
            rate_limiter=rate_limiter,
            audit_logger=audit_logger,
            confirmation_mgr=confirmation_mgr,
        )
    )
    registry.register_connector(
        SpotifyConnector(
            profile_root=profile_root,
            rate_limiter=rate_limiter,
            audit_logger=audit_logger,
            confirmation_mgr=confirmation_mgr,
        )
    )
    return registry


def get_connector_registry() -> ConnectorRegistry:
    """Returns the process-wide singleton ConnectorRegistry."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = create_default_registry()
    return _DEFAULT_REGISTRY


__all__ = [
    "ActionAuditLogger",
    "BaseWebAppConnector",
    "ConfirmationManager",
    "ConnectorRegistry",
    "ConnectorRiskTier",
    "DiscordWebConnector",
    "SchemaValidationError",
    "SelectorNotFoundError",
    "SelectorSpec",
    "SendRateLimiter",
    "SpotifyConnector",
    "WhatsAppWebConnector",
    "create_default_registry",
    "fuzzy_match_contact",
    "get_connector_registry",
    "is_gaming_mode_active",
    "load_connector_config",
    "validate_arguments",
    "wrap_untrusted_content",
]
