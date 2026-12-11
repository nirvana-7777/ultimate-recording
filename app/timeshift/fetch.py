import asyncio

import aiohttp


class FetchError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Fetcher:
    """Dünne Schicht über aiohttp mit gemeinsamem Download-Limit."""

    def __init__(self, http: aiohttp.ClientSession, max_parallel: int = 4):
        self.http = http
        self.sem = asyncio.Semaphore(max_parallel)

    async def get(self, url: str, headers: dict | None = None,
                  byterange: str | None = None, timeout: float = 20) -> bytes:
        h = dict(headers or {})
        if byterange:  # "len@offset"
            length, _, offset = byterange.partition("@")
            start = int(offset or 0)
            h["Range"] = f"bytes={start}-{start + int(length) - 1}"
        try:
            async with self.sem:
                async with self.http.get(url, headers=h,
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                    if r.status >= 400:
                        raise FetchError(f"HTTP {r.status}", r.status)
                    return await r.read()
        except FetchError:
            raise
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as e:
            raise FetchError(str(e) or e.__class__.__name__) from e
