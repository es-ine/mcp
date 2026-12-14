# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------ 
# Copyright (C) [2025] Instituto Nacional de Estadística 
# 
# Este archivo forma parte del proyecto INE MCP. 
# 
# Licenciado bajo la Licencia Pública de la Unión Europea (EUPL) v.1.2. 
# Puede obtener una copia de la licencia en la raiz de este proyecto o en: 
# https://eupl.eu/1.2/es/ 
# 
# A menos que se indique lo contrario, este software se distribuye 
# "TAL CUAL", SIN GARANTÍAS NI CONDICIONES DE NINGÚN TIPO. 
# Consulte la licencia para conocer los términos específicos. 
# ------------------------------------------------------------------------------ 
# Copyright (C) [2025] National Institute of Statistics 
# 
# This file is part of the INE MCP project. 
# 
# Licensed under the European Union Public License (EUPL) v.1.2. 
# You can obtain a copy of the license at the root of this project or at: 
# https://eupl.eu/1.2/es/ 
# 
# Unless otherwise indicated, this software is distributed 
# "AS IS", WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND. 
# See the license for specific terms. 
# ------------------------------------------------------------------------------ 

"""Small in-memory cache with time-to-live (TTL) expiry."""

import time
from typing import Any, Callable, Hashable, Optional


class TTLCache:
    """In-memory key/value cache whose entries expire after a given TTL.

    The TTL is checked at read time (``get``), so the same cache can serve
    callers that need different lifetimes. An entry stored with a TTL
    (``set(..., ttl=...)``) is also removed from memory once it expires, even
    if nobody reads it again: expired entries are purged at most once every
    ``purge_interval`` seconds, on the next read or write. The clock is
    injectable so tests can simulate the passage of time without sleeping.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        purge_interval: float = 60.0,
    ) -> None:
        """Creates an empty cache.

        Args:
            clock: Function returning the current time in seconds
                (monotonic by default).
            purge_interval: Minimum seconds between two purges of expired entries.
        """
        self._clock = clock
        self._purge_interval = purge_interval
        self._last_purge = clock()
        # key -> (stored at, value, ttl given at write time or None)
        self._store: dict[Hashable, tuple[float, Any, Optional[float]]] = {}

    def get(self, key: Hashable, ttl: float) -> Optional[Any]:
        """Returns the cached value for 'key', or None if missing or expired.

        Expired entries are removed when they are found.

        Args:
            key: Cache key.
            ttl: Maximum age (seconds) the entry may have to still be valid.
        """
        self._maybe_purge()
        entry = self._store.get(key)
        if entry is None:
            return None
        stamp, value, _ = entry
        if self._clock() - stamp >= ttl:
            del self._store[key]
            return None
        return value

    def set(self, key: Hashable, value: Any, ttl: Optional[float] = None) -> None:
        """Stores 'value' under 'key', stamping it with the current time.

        Args:
            key: Cache key.
            value: Value to store.
            ttl: Seconds after which the entry is removed from memory even if it
                is never read again (None = only removed when read after expiry).
        """
        self._maybe_purge()
        self._store[key] = (self._clock(), value, ttl)

    def purge_expired(self) -> int:
        """Removes every entry whose write-time TTL has passed; returns how many."""
        now = self._clock()
        self._last_purge = now
        expired = [k for k, (stamp, _, ttl) in self._store.items()
                   if ttl is not None and now - stamp >= ttl]
        for k in expired:
            del self._store[k]
        return len(expired)

    def _maybe_purge(self) -> None:
        """Purges expired entries if 'purge_interval' seconds passed since the last purge."""
        if self._clock() - self._last_purge >= self._purge_interval:
            self.purge_expired()

    def __len__(self) -> int:
        """Number of entries currently held in memory (expired or not)."""
        return len(self._store)

    def clear(self) -> None:
        """Removes every entry from the cache."""
        self._store.clear()
