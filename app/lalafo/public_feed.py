"""Bounded first-party JSON reads. Access restrictions are terminal for a cycle."""
import asyncio
import random
import time
import uuid
import httpx
from socksio.exceptions import ProtocolError as SocksProtocolError
from app.lalafo.client import LalafoClient
from app.lalafo.parser import parse_detail_data


class PublicFeed:
    _route_cache = {}
    _route_lock = asyncio.Lock()

    def __init__(self, *, proxy=None, proxy_urls="", verify_routes=False):
        self.proxy_urls = proxy_urls
        self.verify_routes = verify_routes
        configured=[p.strip() for p in proxy_urls.split(",") if p.strip()]
        self.routes=[proxy] if proxy else configured or [None]
        self.route_index=0
        self._clients = {}
        self.transport_retries = 0
        self.recovered_reads = 0
        self._failed_reads = 0
        self.client=self.make_client()

    def make_client(self):
        from scripts.select_lalafo_proxy import HEADERS
        headers = {**HEADERS, 'user-hash': str(uuid.uuid4())}
        return httpx.AsyncClient(timeout=httpx.Timeout(10, connect=10 if self.verify_routes else 5),
            limits=httpx.Limits(max_keepalive_connections=5, keepalive_expiry=30),proxy=self.routes[self.route_index],
            follow_redirects=False,headers=headers)

    async def __aenter__(self):
        if self.verify_routes:
            try:
                async with self._route_lock:
                    cached = self._route_cache.get(self.proxy_urls)
                    if not cached or cached[0] < time.monotonic():
                        from scripts.select_lalafo_proxy import find_working_proxies
                        async with asyncio.timeout(45):
                            routes = await find_working_proxies(self.proxy_urls)
                        if not routes:
                            raise RuntimeError('NoVerifiedLalafoRoute')
                        cached = (time.monotonic()+600, routes)
                        self._route_cache[self.proxy_urls] = cached
                    self._verified_entry = cached
                    self.routes = list(cached[1])
                await self.client.aclose()
                self.client = self.make_client()
            except BaseException:
                await self.client.aclose()
                raise
        return self
    async def __aexit__(self, *args):
        for client in set(self._clients.values()) | {self.client}:
            await client.aclose()

    async def get(self,path,params=None):
        # Only hosted reads use the breaker. Never spend the whole sweep retrying
        # every detail through an unavailable connection.
        for attempt in range(3):
            if self.verify_routes and self._failed_reads >= 2:
                raise httpx.ConnectError("Hosted feed temporarily unavailable")
            try:
                client = self.client
                response=await client.get('https://lalafo.kg'+path,params=params,
                    headers={'request-id':str(uuid.uuid4())})
                self._failed_reads = 0
                # In particular 403/429/security challenges must never trigger
                # proxy/header rotation or third-party relay fallback.
                if response.status_code < 500:
                    response.raise_for_status()
                    data=response.json()
                    if not isinstance(data,dict):raise ValueError('InvalidPublicFeed')
                    if attempt:
                        self.recovered_reads += 1
                    return data
                response.raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError, SocksProtocolError) as exc:
                if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code < 500:raise
                if attempt == 2:
                    if isinstance(exc, (httpx.TransportError, SocksProtocolError)):
                        self._failed_reads += 1
                    # A dead route must be verified again next cycle. Do not
                    # evict a newer verification by a concurrent collector.
                    if (isinstance(exc, (httpx.TransportError, SocksProtocolError)) and self.verify_routes
                            and self._route_cache.get(self.proxy_urls) is getattr(self, "_verified_entry", None)):
                        self._route_cache.pop(self.proxy_urls, None)
                    if isinstance(exc, SocksProtocolError):
                        raise httpx.ProxyError("SOCKS protocol error") from exc
                    raise
                if isinstance(exc, (httpx.TransportError, SocksProtocolError)):
                    self.transport_retries += 1
                if (isinstance(exc, (httpx.TransportError, SocksProtocolError))
                        and len(self.routes) > 1 and self.client is client):
                    # Concurrent detail reads may still use the previous client.
                    self._clients[self.route_index] = client
                    self.route_index = (self.route_index + 1) % len(self.routes)
                    self.client = self._clients.get(self.route_index) or self.make_client()
                await asyncio.sleep((2**attempt)+random.random())

    async def search(self,route,page=1):
        params=LalafoClient._search_params(route,page,None)
        return await self.get('/api/search/v3/feed/search',params)

    async def detail(self,source_id):
        raw=await self.get('/api/search/v3/feed/details/'+str(source_id),{'expand':'url'})
        if raw.get('id')!=source_id or raw.get('status_id')!=2:
            raise ValueError('ListingNotActive')
        return raw


def parsed_public_ad(raw, *, include_contact=True):
    url=raw.get('url') or ''
    if url.startswith('/'):url='https://lalafo.kg'+url
    if not url.startswith(('https://lalafo.kg/','https://www.lalafo.kg/')):
        raise ValueError('MissingPublicSourceURL')
    return parse_detail_data(raw,source_url=url,include_contact=include_contact)
