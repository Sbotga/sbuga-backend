from core import SbugaFastAPI
from fastapi import APIRouter, Request, HTTPException, status
from fastapi.responses import RedirectResponse
from helpers.erroring import ErrorDetailCode, ERROR_RESPONSE
from typing import Literal

router = APIRouter()


def _asset_url(app: SbugaFastAPI, region: str, asset_path: str) -> str:
    return f"{app.s3_asset_base_url}/pjsk_data/{region}/{asset_path}"


async def _asset_exists(app: SbugaFastAPI, region: str, asset_path: str) -> bool:
    if not getattr(app, "s3_session", None):
        return False
    key = f"pjsk_data/{region}/{asset_path}"
    try:
        async with app.s3_session_getter() as s3:
            bucket = await s3.Bucket(app.s3_bucket)
            await bucket.meta.client.head_object(Bucket=app.s3_bucket, Key=key)
        return True
    except Exception:
        return False


@router.get(
    "/{asset_path:path}",
    summary="Get asset file",
    description="Redirects to the CDN URL for a raw asset file for the given region. Use `auto` to resolve jp then en.",
    responses={
        307: {"description": "Redirect to the asset's CDN URL"},
        404: {
            "description": f"Asset not found. (`{ErrorDetailCode.NotFound}`)",
            **ERROR_RESPONSE,
        },
    },
    tags=["PJSK Assets"],
)
async def get_asset(
    request: Request, region: Literal["en", "jp", "tw", "kr", "cn", "auto"], asset_path: str
):
    app: SbugaFastAPI = request.app

    if ".." in asset_path.split("/"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ErrorDetailCode.NotFound.value,
        )

    if region == "auto":
        for r in ("jp", "en"):
            if await _asset_exists(app, r, asset_path):
                return RedirectResponse(_asset_url(app, r, asset_path))
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ErrorDetailCode.NotFound.value,
        )

    return RedirectResponse(_asset_url(app, region, asset_path))
