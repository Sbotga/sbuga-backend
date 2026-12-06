import asyncio, time
from fastapi import FastAPI, Request
from fastapi import status, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from helpers.config_loader import Config
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from database import DBConnWrapper

import asyncpg
import aiohttp
import aioboto3

from typing import AsyncGenerator, Optional

from helpers.erroring import ErrorDetailCode

from pjsk_api import clients, PJSKClient, set_client
from pjsk_api.client import RequestData, T
from pjsk_api.requests.authenticate_client import authenticate_client
from pjsk_api.requests.authenticate_client_row import (
    authenticate_client as authenticate_client_row,
)
from pjsk_api.requests.ensure_updated_masterdata import ensure_updated_masterdata
from pjsk_api.requests.ensure_updated_assetinfo import ensure_updated_assetinfo
from pjsk_api.requests.check_data_update import check_data_update
from pjsk_api.requests.data_only import run_data_only_update
from pjsk_api.constants import ROW_DATA_ONLY
from pjsk_api.asset_handlers import download_and_process_assets
from pjsk_api.requests.request_handling import request_with_retry
from pjsk_api.app_ver_hash import get_en, get_jp, get_tw, get_kr, get_cn
from helpers.converter_maps import rebuild_maps

_error_detail_values = {e.value for e in ErrorDetailCode}
_clients_ready = 0
_clients_ready_lock = asyncio.Lock()

_get_version_fns = {
    "jp": get_jp,
    "en": get_en,
    "tw": get_tw,
    "kr": get_kr,
    "cn": get_cn,
}


def _extract_detail(exc_detail) -> tuple[str, dict | None]:
    """Returns (detail_code, cached_data | None)"""
    if isinstance(exc_detail, dict):
        return exc_detail.get(
            "detail", ErrorDetailCode.InternalServerError.value
        ), exc_detail.get("cached_data")
    return exc_detail, None


class SbugaFastAPI(FastAPI):
    def __init__(self, config: Config, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config: Config = config
        self.debug: bool = config.server.debug

        self.executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=8)
        self.db: asyncpg.Pool | None = None

        self.s3_session: aioboto3.Session | None = None
        self.s3_session_getter: callable | None = None
        self.s3_bucket: str | None = None
        self.s3_asset_base_url: str | None = None

        self.pjsk_clients: dict[str, PJSKClient] = clients

        # Exception handlers
        self.add_exception_handler(Exception, self.unhandled_exception_handler)
        self.add_exception_handler(
            RequestValidationError, self.validation_exception_handler
        )
        self.add_exception_handler(HTTPException, self.http_exception_handler)
        self.add_exception_handler(404, self.http_exception_handler)

    @property
    def base_url(self) -> str:
        scheme = "http://" if self.config.server.environment == "local" else "https://"
        domain = (
            f"127.0.0.1:{self.config.server.port}"
            if self.config.server.environment == "local"
            else self.config.server.domain
        )
        return scheme + domain

    def check_leak(self, published_at: int) -> bool:
        """
        Returns True if leak (always False if not hide-leaks)
        """
        if self.config.pjsk.hide_leaks:
            return published_at > time.time() * 1000
        else:
            return False

    async def init(self) -> None:
        """Initialize all resources after worker process starts."""
        self.s3_session = aioboto3.Session(
            aws_access_key_id=self.config.s3.access_key_id,
            aws_secret_access_key=self.config.s3.secret_access_key,
            region_name=self.config.s3.location,
        )
        self.s3_session_getter = lambda: self.s3_session.resource(
            service_name="s3",
            endpoint_url=self.config.s3.endpoint,
        )
        self.s3_bucket = self.config.s3.bucket_name
        self.s3_asset_base_url = self.config.s3.base_url

        psql_config = self.config.psql
        self.db = await asyncpg.create_pool(
            host=psql_config.host,
            user=psql_config.user,
            database=psql_config.database,
            password=psql_config.password,
            port=psql_config.port,
            min_size=psql_config.pool_min_size,
            max_size=psql_config.pool_max_size,
            ssl="disable",  # XXX: todo, lazy for now
        )

        asyncio.create_task(self._set_en_pjsk_client())
        asyncio.create_task(self._set_jp_pjsk_client())
        asyncio.create_task(self._set_tw_pjsk_client())
        asyncio.create_task(self._set_kr_pjsk_client())
        asyncio.create_task(self._set_cn_pjsk_client())
        asyncio.create_task(self._periodic_update_check())
        asyncio.create_task(self._periodic_data_update_check())
        asyncio.create_task(self._periodic_row_data_only_check())

    async def _client_ready(self):
        global _clients_ready
        async with _clients_ready_lock:
            _clients_ready += 1
            if _clients_ready == 2:
                asyncio.create_task(
                    rebuild_maps(self.pjsk_clients["jp"], self.pjsk_clients["en"], self)
                )

    async def _periodic_data_update_check(self):
        """Check every region for data/asset updates each minute at :10
        (1:10, 2:10, ...). Silent unless an update is found."""
        while True:
            now = time.time()
            tick = (now // 60) * 60 + 10
            if tick <= now:
                tick += 60
            await asyncio.sleep(tick - now)

            needs_rebuild = False
            for region in ("en", "jp", "tw", "kr", "cn"):
                client = self.pjsk_clients.get(region)
                if not client:
                    continue
                last_err = None
                for attempt in range(3):
                    try:
                        updated = await check_data_update(client)
                        if updated and region in ("en", "jp"):
                            needs_rebuild = True
                        last_err = None
                        break
                    except Exception as e:
                        last_err = e
                        if attempt < 2:
                            await asyncio.sleep(3)
                if last_err is not None:
                    print(f"[{region}] Update check failed after 3 tries: {last_err}")

            if needs_rebuild:
                jp = self.pjsk_clients.get("jp")
                en = self.pjsk_clients.get("en")
                if jp and en:
                    asyncio.create_task(rebuild_maps(jp, en, self))

    async def _periodic_row_data_only_check(self):
        """Fixed-interval cdn refresh for ROW regions in data-only mode. They have no
        realtime session, so the per-minute /home/refresh probe can't gate them; instead
        re-scan the cdn masterdata/asset versions and update when they advance."""
        await asyncio.sleep(120)
        # ROW song maps can't be built by the jp/en startup rebuild (ROW masterdata
        # isn't loaded yet then); build them once ROW data is ready and whenever it advances
        built_row: set[str] = set()
        while True:
            changed = False
            for region in ("tw", "kr", "cn"):
                client = self.pjsk_clients.get(region)
                if not client or not client.data_only:
                    continue
                try:
                    if await run_data_only_update(client):
                        changed = True
                        asyncio.create_task(download_and_process_assets(client))
                except Exception as e:
                    print(f"[{region}] Data-only update check failed: {e!r}")

            present = {r for r in ("tw", "kr", "cn") if self.pjsk_clients.get(r)}
            jp = self.pjsk_clients.get("jp")
            en = self.pjsk_clients.get("en")
            if jp and en and (changed or not present <= built_row):
                asyncio.create_task(rebuild_maps(jp, en, self))
                built_row |= present
            await asyncio.sleep(600)

    async def _periodic_update_check(self):
        await asyncio.sleep(60)
        while True:
            await asyncio.sleep(1800)
            for region in ["en", "jp"]:
                client = self.pjsk_clients.get(region)
                if not client or not client.is_authenticated:
                    continue
                try:
                    get_version = _get_version_fns[region]
                    data = await get_version()
                    if (
                        data["app_version"] != client.app_version
                        or data["app_hash"] != client.app_hash
                    ):
                        print(f"[{region}] Version changed, recreating client")
                        from pjsk_api.requests.request_handling import _recreate_client

                        await _recreate_client(client, self)
                except Exception as e:
                    print(f"[{region}] Periodic update check failed: {e}")

            # ROW sessions/tokens expire if left idle — proactively re-auth every
            # cycle so they refresh before expiry (dead accounts get recreated).
            for region in ["tw", "kr", "cn"]:
                client = self.pjsk_clients.get(region)
                if not client or not client.is_authenticated:
                    continue
                try:
                    await authenticate_client_row(client, quiet=True)
                except Exception as e:
                    print(f"[{region}] Periodic ROW re-auth failed: {e}")

    async def _set_en_pjsk_client(self):
        data = await get_en()
        client = PJSKClient(
            self,
            "en",
            app_version=data["app_version"],
            app_hash=data["app_hash"],
            ab_version=data.get("ab_version"),
        )
        await client.start()
        await authenticate_client(client)
        await ensure_updated_masterdata(client)
        await ensure_updated_assetinfo(client)
        asyncio.create_task(download_and_process_assets(client))
        await set_client("en", client)
        await self._client_ready()

    async def _set_jp_pjsk_client(self):
        data = await get_jp()
        client = PJSKClient(
            self,
            "jp",
            app_version=data["app_version"],
            app_hash=data["app_hash"],
            ab_version=data.get("ab_version"),
        )
        await client.start()
        await authenticate_client(client)
        await ensure_updated_masterdata(client)
        await ensure_updated_assetinfo(client)
        asyncio.create_task(download_and_process_assets(client))
        await set_client("jp", client)
        await self._client_ready()

    async def _set_row_pjsk_client(self, region: str):
        # nothing else revives a region whose startup failed, so keep trying
        delay = 120
        while True:
            try:
                await self._start_row_pjsk_client(region)
                return
            except Exception as e:
                print(f"[{region}] Client startup failed: {e!r}, retrying in {delay}s")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1800)

    async def _start_row_pjsk_client(self, region: str):
        get_version = _get_version_fns[region]
        data = await get_version()
        client = PJSKClient(
            self,
            region,
            app_version=data["app_version"],
            app_hash=data["app_hash"],
            ab_version=data.get("ab_version"),
        )
        await client.start()

        if ROW_DATA_ONLY:
            await self._start_row_data_only(region, client, "ROW_DATA_ONLY set")
            return

        try:
            await authenticate_client_row(client)
        except Exception as e:
            # ROW live auth (gsdk) is unavailable — run data-only: cdn masterdata + assets
            # only, with game/realtime routes staying unavailable for the region.
            await self._start_row_data_only(region, client, f"Auth failed ({e!r})")
            return

        try:
            await ensure_updated_masterdata(client)
            await ensure_updated_assetinfo(client)
        except Exception:
            await client.close()
            raise
        asyncio.create_task(download_and_process_assets(client))
        await set_client(region, client)
        # await self._client_ready()

    async def _start_row_data_only(self, region: str, client: PJSKClient, reason: str):
        print(f"[{region}] {reason}; starting in data-only mode")
        try:
            await run_data_only_update(client)
        except Exception:
            await client.close()
            raise
        # like the authenticated regions, always run one asset pass at startup so a
        # backlog syncs even when the cdn version hasn't advanced since last boot
        asyncio.create_task(download_and_process_assets(client))
        await set_client(region, client)

    async def _set_tw_pjsk_client(self):
        await self._set_row_pjsk_client("tw")

    async def _set_kr_pjsk_client(self):
        await self._set_row_pjsk_client("kr")

    async def _set_cn_pjsk_client(self):
        await self._set_row_pjsk_client("cn")

    async def pjsk_request(
        self, region: str, request: RequestData[T], cached_data: Optional[dict] = None
    ) -> Optional[T]:
        return await request_with_retry(
            self.pjsk_clients[region], request, cached_data=cached_data, app=self
        )

    @asynccontextmanager
    async def acquire_db(self) -> AsyncGenerator[DBConnWrapper, None]:
        async with self.db.acquire() as conn:
            yield DBConnWrapper(conn)

    async def run_blocking(self, func, *args, **kwargs):
        if not self.executor:
            raise RuntimeError("Executor not initialized. Call init() first.")
        return await asyncio.get_event_loop().run_in_executor(
            self.executor, lambda: func(*args, **kwargs)
        )

    async def http_exception_handler(self, request: Request, exc: HTTPException):
        detail, cached_data = _extract_detail(exc.detail)

        if exc.status_code < 500:
            if exc.status_code == 404 and detail == "Not Found":
                detail = ErrorDetailCode.NotFound.value
            content = {"detail": detail}
            if cached_data is not None:
                content["cached_data"] = cached_data
            return JSONResponse(content=content, status_code=exc.status_code)
        else:
            if self.debug:
                raise exc
            content = {
                "detail": (
                    detail
                    if detail in _error_detail_values
                    else ErrorDetailCode.InternalServerError.value
                )
            }
            if cached_data is not None:
                content["cached_data"] = cached_data
            return JSONResponse(content=content, status_code=exc.status_code)

    async def validation_exception_handler(
        self, request: Request, exc: RequestValidationError
    ):
        if self.debug:
            raise exc
        return JSONResponse(
            content={"detail": ErrorDetailCode.BadRequestFields.value},
            status_code=400,
        )

    async def unhandled_exception_handler(self, request: Request, exc: Exception):
        if self.debug:
            raise exc
        return JSONResponse(
            content={"detail": ErrorDetailCode.InternalServerError.value},
            status_code=500,
        )

    async def shutdown(self):
        from pjsk_api.asset_handlers.process import shutdown_extract_executor

        shutdown_extract_executor()
        for client in list(self.pjsk_clients.values()):
            if client:
                await client.close()

    def openapi(self):
        if self.openapi_schema:
            return self.openapi_schema
        schema = super().openapi()
        for path in schema.get("paths", {}).values():
            for operation in path.values():
                operation.get("responses", {}).pop("422", None)
        self.openapi_schema = schema
        return self.openapi_schema
