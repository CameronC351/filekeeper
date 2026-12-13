"""Reading Outlook.com / Microsoft 365 mail through Microsoft Graph.

Microsoft no longer accepts passwords (or app passwords) over IMAP for
Outlook accounts, so these use OAuth. Microsoft requires every app to have its
own registration, so the user supplies a client ID (README: Outlook accounts).
Only the Mail.Read permission is requested.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone

from .. import paths
from ..config import MailAccount
from ..state import State
from .imap import AuthError, Fetched, SourceError
from .message import HeaderInfo

log = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.Read"]
SKIP_FOLDERS = ("junkemail", "deleteditems", "drafts")


class OutlookAuth:
    def __init__(self, account: MailAccount):
        import msal

        self.account = account
        self.cache_path = paths.msal_cache_file(account.name)
        self.cache = msal.SerializableTokenCache()
        if self.cache_path.exists():
            self.cache.deserialize(self.cache_path.read_text(encoding="utf-8"))
        self.app = msal.PublicClientApplication(
            account.client_id,
            authority=f"https://login.microsoftonline.com/{account.tenant}",
            token_cache=self.cache,
        )

    def _save(self) -> None:
        if self.cache.has_state_changed:
            paths.ensure_private_dir(self.cache_path.parent)
            fd = os.open(self.cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(self.cache.serialize())

    def token(self, interactive: bool) -> str:
        accounts = self.app.get_accounts(username=self.account.email) or self.app.get_accounts()
        if accounts:
            result = self.app.acquire_token_silent(SCOPES, account=accounts[0])
            if result and "access_token" in result:
                self._save()
                return result["access_token"]
        if not interactive:
            raise AuthError(
                f"Microsoft sign-in for {self.account.email} has expired. "
                f"Run `filekeeper reconnect {self.account.name}`."
            )
        flow = self.begin_device_flow()
        print("\n" + flow["message"] + "\n", flush=True)
        return self.finish_device_flow(flow)

    def begin_device_flow(self) -> dict:
        """Step 1 of sign-in: returns the code and web address to show the person."""
        flow = self.app.initiate_device_flow(scopes=SCOPES)
        if "user_code" not in flow:
            raise AuthError(f"Microsoft sign-in could not start: {flow.get('error_description', flow)}")
        return flow

    def finish_device_flow(self, flow: dict) -> str:
        """Step 2: waits until the person has entered the code, then stores the sign-in."""
        result = self.app.acquire_token_by_device_flow(flow)
        if "access_token" not in result:
            raise AuthError(f"Microsoft sign-in failed: {result.get('error_description', result.get('error'))}")
        self._save()
        return result["access_token"]


class OutlookSource:
    def __init__(
        self,
        account: MailAccount,
        state: State,
        *,
        lookback_days: int,
        want: Callable[[HeaderInfo], bool],
        attachments_only: bool,
        interactive: bool,
        session=None,
        auth: OutlookAuth | None = None,
    ):
        import requests

        self.account = account
        self.state = state
        self.lookback_days = lookback_days
        self.want = want
        self.attachments_only = attachments_only
        self.interactive = interactive
        self.session = session or requests.Session()
        self.auth = auth or OutlookAuth(account)
        self._token: str | None = None

    def __enter__(self) -> "OutlookSource":
        self._token = self.auth.token(self.interactive)
        return self

    def __exit__(self, *exc) -> None:
        self.session.close()

    def _get(self, url: str, params: dict | None = None, raw: bool = False):
        refreshed = False
        for attempt in range(6):
            try:
                resp = self.session.get(
                    url, params=params, headers={"Authorization": f"Bearer {self._token}"}, timeout=120
                )
            except OSError as exc:
                if attempt == 5:
                    raise SourceError(f"could not reach Microsoft Graph: {exc}") from None
                time.sleep(min(60, 2 ** attempt))
                continue
            if resp.status_code == 401 and not refreshed:
                self._token = self.auth.token(self.interactive)
                refreshed = True
                continue
            if resp.status_code in (429, 500, 502, 503, 504):
                wait = float(resp.headers.get("Retry-After", 2 ** attempt))
                time.sleep(min(120.0, wait))
                continue
            if resp.status_code in (401, 403):
                raise AuthError(f"Microsoft refused access to {self.account.email} ({resp.status_code}).")
            if not resp.ok:
                raise SourceError(f"Graph request failed ({resp.status_code}): {resp.text[:300]}")
            return resp.content if raw else resp.json()
        raise SourceError("Microsoft Graph kept throttling; will retry next run")

    def _skip_folder_ids(self) -> set[str]:
        ids = set()
        for name in SKIP_FOLDERS:
            try:
                ids.add(self._get(f"{GRAPH}/me/mailFolders/{name}", {"$select": "id"})["id"])
            except SourceError:
                pass
        return ids

    def messages(self) -> Iterator[Fetched]:
        cursor_name = f"mail:{self.account.name}:received"
        since = self.state.cursor(cursor_name)
        if not since:
            if self.lookback_days > 0:
                start = datetime.now(timezone.utc) - timedelta(days=self.lookback_days)
            else:
                start = datetime(1970, 1, 1, tzinfo=timezone.utc)
            since = start.strftime("%Y-%m-%dT%H:%M:%SZ")

        query = f"receivedDateTime ge {since}"
        if self.attachments_only:
            query += " and hasAttachments eq true"
        skip_ids = self._skip_folder_ids()
        url: str | None = f"{GRAPH}/me/messages"
        params: dict | None = {
            "$filter": query,
            "$orderby": "receivedDateTime asc",
            "$select": "id,receivedDateTime,subject,from,hasAttachments,internetMessageId,parentFolderId",
            "$top": "50",
        }
        while url:
            page = self._get(url, params)
            for item in page.get("value", []):
                received = item.get("receivedDateTime") or since
                key = item.get("internetMessageId") or item["id"]
                if item.get("parentFolderId") in skip_ids or self.state.seen(self.account.name, key):
                    self.state.set_cursor(cursor_name, received)
                    continue
                sender = (item.get("from") or {}).get("emailAddress") or {}
                info = HeaderInfo(
                    sender_name=sender.get("name") or "",
                    sender_email=(sender.get("address") or "").lower(),
                    subject=item.get("subject") or "",
                    maybe_has_attachments=bool(item.get("hasAttachments")),
                )
                if not self.want(info):
                    self.state.set_cursor(cursor_name, received)
                    continue
                raw = self._get(f"{GRAPH}/me/messages/{item['id']}/$value", raw=True)

                def commit(k=key, r=received) -> None:
                    self.state.mark_seen(self.account.name, k)
                    self.state.set_cursor(cursor_name, r)

                yield Fetched(raw=raw, folder="", key=key, commit=commit)
            url, params = page.get("@odata.nextLink"), None

    def test(self) -> list[str]:
        with self:
            me = self._get(f"{GRAPH}/me/mailFolders/inbox", {"$select": "displayName,totalItemCount"})
            return [f"{me.get('displayName', 'Inbox')} ({me.get('totalItemCount', '?')} messages)"]
