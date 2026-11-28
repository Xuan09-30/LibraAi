"""
One-time interactive Google Desktop OAuth authorization script for Project Libra.
Run this on the host PC to sign in via browser and save the refresh token to
assets/google_desktop_token.json.
"""

import sys
from pathlib import Path

LIBRA_ROOT = Path(__file__).resolve().parent.parent
if str(LIBRA_ROOT) not in sys.path:
    sys.path.insert(0, str(LIBRA_ROOT))

from core.google_desktop_oauth import GoogleDesktopOAuthClient


def main() -> None:
    client = GoogleDesktopOAuthClient()
    print("Opening browser for Google Desktop OAuth authorization...")
    token = client.authorize_interactive(timeout_seconds=180, open_browser=True)
    print(f"Authorization succeeded! Token saved to: {client.token_path}")
    print(f"Scopes granted: {token.get('scope', '')}")
    print(f"Refresh token present: {bool(token.get('refresh_token'))}")


if __name__ == "__main__":
    main()
