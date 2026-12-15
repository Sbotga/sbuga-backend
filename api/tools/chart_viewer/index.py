from fastapi import APIRouter, Request, HTTPException, status
from fastapi.responses import StreamingResponse, RedirectResponse
from core import SbugaFastAPI
from helpers.erroring import ErrorDetailCode, ERROR_RESPONSE, COMMON_RESPONSES
from helpers.mirror_chart import mirror
from typing import Literal
from io import BytesIO
import aiohttp

router = APIRouter()


def _chart_png_url(
    app: SbugaFastAPI, region: str, padded_id: str, difficulty: str
) -> str:
    return (
        f"{app.s3_asset_base_url}/pjsk_data/{region}"
        f"/music/music_score/{padded_id}_01/{difficulty}.png"
    )


@router.get(
    "",
    summary="Get chart image",
    description=(
        "Chart image for a music ID / difficulty / region. Un-mirrored charts "
        "302-redirect to the pre-rendered png on R2. `mirrored` flips the lanes "
        "horizontally — the un-mirrored png is fetched from R2 and edited "
        "per-request (never cached)."
    ),
    responses={
        200: {"description": "Chart image (mirrored)."},
        307: {"description": "Redirect to the chart on R2 (un-mirrored)."},
        404: {
            "description": f"Chart or music not found. (`{ErrorDetailCode.NotFound}`)",
            **ERROR_RESPONSE,
        },
        503: COMMON_RESPONSES[503],
    },
    tags=["PJSK Tools"],
)
async def get_chart(
    request: Request,
    music_id: int,
    difficulty: Literal["easy", "normal", "hard", "expert", "master", "append"],
    region: Literal["en", "jp", "tw", "kr", "cn"],
    mirrored: bool = False,
):
    app: SbugaFastAPI = request.app

    if region not in app.pjsk_clients:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=ErrorDetailCode.PJSKClientUnavailable.value,
        )

    padded_id = str(music_id).zfill(4)
    png_url = _chart_png_url(app, region, padded_id, difficulty)

    # un-mirrored: redirect to the pre-rendered chart on R2
    if not mirrored:
        return RedirectResponse(png_url)

    # mirrored: fetch the un-mirrored png from R2 and flip its lanes (never cached)
    async with aiohttp.ClientSession() as session:
        async with session.get(png_url) as resp:
            if resp.status != 200:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=ErrorDetailCode.NotFound.value,
                )
            data = await resp.read()

    mirrored_bytes = await app.run_blocking(mirror, BytesIO(data))
    return StreamingResponse(mirrored_bytes, media_type="image/png")
