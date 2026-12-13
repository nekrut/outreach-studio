from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class AccountConfig(BaseModel):
    id: str
    platform: Literal["twitter", "linkedin", "galaxy_social", "galaxy_hub", "galaxy_notification"]
    name: str
    env_prefix: str
    enabled: bool = True
    preselect: bool = True  # ticked by default on the dashboard's new-campaign form
    max_length: int = 280
    persona: str = ""
    repo: str = "usegalaxy-eu/galaxy-social"
    media: list[str] = Field(default_factory=lambda: ["linkedin-galaxyproject"])
    auto_merge: bool = True
    combine_prs: bool = True  # galaxy_social: share one PR with the campaign's other galaxy-social channels
    group: str = ""  # who posts (organization or person): a row of the dashboard's channel grid

    @property
    def network(self) -> str:
        """Where it posts (a column of the dashboard's channel grid)."""
        if self.platform == "galaxy_hub":
            return "Hub news"
        if self.platform == "galaxy_notification":
            return "Galaxy broadcast"
        if self.platform in ("twitter", "linkedin"):
            return {"twitter": "X", "linkedin": "LinkedIn"}[self.platform]
        kind = self.media[0].split("-", 1)[0] if self.media else ""
        return {"linkedin": "LinkedIn", "bluesky": "Bluesky", "mastodon": "Mastodon"}.get(kind, kind.title() or "Other")

    def get_twitter_credentials(self) -> dict[str, str] | None:
        if self.platform != "twitter":
            return None
        p = self.env_prefix
        # Support fallback to TWITTER_1_API_KEY/SECRET if Account 2 uses the same Developer App
        api_key = os.getenv(f"{p}_API_KEY") or os.getenv("TWITTER_1_API_KEY") or ""
        api_secret = os.getenv(f"{p}_API_SECRET") or os.getenv("TWITTER_1_API_SECRET") or ""
        access_token = os.getenv(f"{p}_ACCESS_TOKEN") or ""
        access_secret = os.getenv(f"{p}_ACCESS_TOKEN_SECRET") or ""
        if all([api_key, api_secret, access_token, access_secret]):
            return {
                "api_key": api_key.strip(),
                "api_secret": api_secret.strip(),
                "access_token": access_token.strip(),
                "access_token_secret": access_secret.strip(),
            }
        return None

    def get_linkedin_credentials(self) -> dict[str, str] | None:
        if self.platform != "linkedin":
            return None
        p = self.env_prefix
        access_token = os.getenv(f"{p}_ACCESS_TOKEN") or ""
        author_urn = os.getenv(f"{p}_AUTHOR_URN") or ""
        if access_token.strip():
            return {
                "access_token": access_token.strip(),
                "author_urn": author_urn.strip(),
            }
        return None

    def get_galaxy_notification_credentials(self) -> dict[str, str] | None:
        if self.platform != "galaxy_notification":
            return None
        p = self.env_prefix
        api_key = (os.getenv(f"{p}_ADMIN_API_KEY") or os.getenv("GALAXY_ADMIN_API_KEY") or "").strip()
        url = (os.getenv(f"{p}_ADMIN_URL") or os.getenv("GALAXY_ADMIN_URL") or "https://usegalaxy.org").strip().rstrip("/")
        if api_key:
            return {"admin_url": url, "admin_api_key": api_key}
        return None

    def has_credentials(self) -> bool:
        if self.platform == "twitter":
            return self.get_twitter_credentials() is not None
        if self.platform == "linkedin":
            return self.get_linkedin_credentials() is not None
        if self.platform == "galaxy_notification":
            return self.get_galaxy_notification_credentials() is not None
        return False


class StudioConfig(BaseModel):
    accounts: dict[str, AccountConfig] = Field(default_factory=dict)

    @classmethod
    def load(cls, config_path: str | Path | None = None, env_file: str | Path | None = None) -> "StudioConfig":
        if env_file:
            load_dotenv(env_file, override=False)
        else:
            load_dotenv(override=False)

        if config_path is None:
            config_path = Path(os.getenv("OUTREACH_CONFIG", "accounts.yaml"))
        else:
            config_path = Path(config_path)

        if not config_path.exists():
            # Fallback relative to repository root
            repo_default = Path(__file__).resolve().parents[2] / "accounts.yaml"
            if repo_default.exists():
                config_path = repo_default
            else:
                raise FileNotFoundError(f"Accounts config not found at {config_path}")

        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        accounts_raw = raw.get("accounts", {})
        accounts: dict[str, AccountConfig] = {}
        for acc_id, acc_data in accounts_raw.items():
            accounts[acc_id] = AccountConfig(id=acc_id, **acc_data)
        return cls(accounts=accounts)

    def select_accounts(self, target_spec: str | list[str] | None = None) -> list[AccountConfig]:
        if not target_spec or target_spec == "all":
            return [a for a in self.accounts.values() if a.enabled]
        if isinstance(target_spec, str):
            wanted = [x.strip() for x in target_spec.split(",") if x.strip()]
        else:
            wanted = [x.strip() for x in target_spec if x.strip()]

        selected: list[AccountConfig] = []
        for item in wanted:
            if item.lower() == "all":
                return [a for a in self.accounts.values() if a.enabled]
            if item in self.accounts:
                selected.append(self.accounts[item])
            else:
                # Also match by platform name e.g. "twitter" or "linkedin"
                matched = [a for a in self.accounts.values() if a.platform == item.lower() and a.enabled]
                if matched:
                    for m in matched:
                        if m not in selected:
                            selected.append(m)
                else:
                    raise ValueError(
                        f"Unknown account or platform '{item}'. Available: {', '.join(self.accounts.keys())}"
                    )
        return selected
