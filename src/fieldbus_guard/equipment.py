"""One equipment of a site: its profile, its declaration, the rights that result, its transports."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .backend import Backend, Reading, Target
from .codecs import BLOCK_CODECS, CORE_CODECS, BlockCodec, Unknown, shown, words
from .errors import InvalidDocument, Refused
from .profile import Rights, load_profile, load_site, overlaps, rights

Connect = Callable[[str, Mapping[str, Any], Mapping[str, Any]], Backend]


class Equipment:
    """``connect(channel, link, profile)`` returns the backend for the address declared by the site."""

    def __init__(self, name: str, profile: dict[str, Any], sha256: str, declaration: dict[str, Any], connect: Connect,
                 codecs: Mapping[str, BlockCodec] = BLOCK_CODECS) -> None:
        self.name, self.profile, self.sha256, self.declaration = name, profile, sha256, declaration
        self.codecs = codecs
        self.rights: Rights = rights(profile, sha256, declaration, codecs=codecs)
        self.touches = overlaps(profile)          # point or block -> points a write to it may change
        self.site_sha256 = hashlib.sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()
        self._connect = connect
        self._backends: dict[str, Backend] = {}

    @classmethod
    def load(cls, name: str, profile: bytes, site: bytes, connect: Connect,
             codecs: Mapping[str, BlockCodec] = BLOCK_CODECS) -> Equipment:
        doc, sha = load_profile(profile, codecs)
        declared = load_site(site)["equipment"]
        if name not in declared:
            raise InvalidDocument([f"equipment {name!r} is not declared by the site"])
        return cls(name, doc, sha, declared[name], connect, codecs)

    @property
    def identity(self) -> str | None:
        return self.declaration.get("identity")

    def backend(self, channel: str) -> Backend:
        if channel not in self._backends:
            if channel not in self.declaration["channels"]:
                raise Refused(f"channel {channel} is not in service")
            try:
                self._backends[channel] = self._connect(channel, self.declaration["channels"][channel], self.profile)
            except Exception as e:  # noqa: BLE001 - it belongs to the application
                raise Refused(f"channel {channel} cannot be opened: {e or type(e).__name__}") from e
        return self._backends[channel]

    def codec(self, channel: str) -> Any:
        """The core encodes Modbus and BACnet; only the backend knows the types of a private table."""
        c = CORE_CODECS.get(channel) or getattr(self.backend(channel), "codec", None)
        if c is None:
            raise Refused(f"the backend of channel {channel} does not say how to encode its values")
        return c

    def target(self, pid: str, channel: str, *, for_write: bool = False) -> Target:
        a = self.profile["points"][pid]["access"][channel]
        if channel == "modbus":
            return Target(channel, a["table"], a["address"], words(a))
        if channel == "bacnet":
            prio = self.profile["channels"]["bacnet"].get("priority", {}).get("default")
            return Target(channel, "object", a["object"], priority=prio if for_write else None)
        return Target(channel, "signal", a["signal"])

    def observed_on(self, pid: str) -> str | None:
        """The channel used to look at a point that is not being written."""
        p, d = self.profile["points"][pid], self.declaration
        if "variant" in p and p["variant"] not in d.get("variants", []):
            return None             # nothing there: whatever the address answers is not this point
        access = p["access"]
        return next((c for c in (d["read"], d.get("write"), *d["channels"]) if c in access and c in d["channels"]), None)

    def decode(self, pid: str, channel: str, raw: Any) -> Any:
        p = self.profile["points"][pid]
        try:
            return self.codec(channel).decode(p, p["access"][channel], raw)
        except Exception:  # noqa: BLE001 - the codec may come from elsewhere
            return Unknown(raw)

    async def read(self, ids: Iterable[str]) -> dict[str, Any]:
        """Displayable values: secrets masked, None when there is no measurement or no answer."""
        by_channel: dict[str, dict[str, Target]] = {}
        out: dict[str, Any] = {}
        for pid in ids:
            if pid not in self.profile["points"]:
                raise KeyError(pid)
            c = self.observed_on(pid)
            out[pid] = None
            if c:
                by_channel.setdefault(c, {})[pid] = self.target(pid, c)
        for c, targets in by_channel.items():
            got: Mapping[Target, Reading | None] = await self.backend(c).read(list(targets.values()))
            for pid, t in targets.items():
                if (r := got.get(t)) is not None:
                    out[pid] = shown(self.profile["points"][pid], self.decode(pid, c, r.value))
        return out
