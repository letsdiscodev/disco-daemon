import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from disco.auth import get_api_key_wo_tx
from disco.ee.ha import LICENSE_KEY
from disco.ee.license import InvalidLicense, License, parse_license
from disco.models.db import ReadSession, Session
from disco.utils import keyvalues
from disco.utils.apikeys import get_valid_api_key_by_id

log = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_api_key_wo_tx)])


def _license_response(license: License | None) -> dict:
    if license is None:
        return {"license": None}
    return {
        "license": {
            "id": license.id,
            "customer": license.customer,
            "features": license.features,
            "issuedAt": license.issued_at.isoformat(),
            "expiresAt": (
                license.expires_at.isoformat()
                if license.expires_at is not None
                else None
            ),
            "expired": license.expired(),
        }
    }


@router.get("/api/disco/license")
async def license_get():
    async with ReadSession.begin() as dbsession:
        license_key = await keyvalues.get_value(dbsession, LICENSE_KEY)
    if license_key is None:
        return _license_response(None)
    try:
        return _license_response(parse_license(license_key))
    except InvalidLicense:
        return _license_response(None)


class SetLicenseRequestBody(BaseModel):
    key: str


@router.put("/api/disco/license")
async def license_put(
    api_key_id: Annotated[str, Depends(get_api_key_wo_tx)],
    req_body: SetLicenseRequestBody,
):
    try:
        license = parse_license(req_body.key)
    except InvalidLicense as e:
        raise HTTPException(422, str(e))
    async with Session.begin() as dbsession:
        api_key = await get_valid_api_key_by_id(dbsession, api_key_id)
        assert api_key is not None
        log.info("%s is setting license %s", api_key.log(), license.id)
        await keyvalues.set_value(
            dbsession=dbsession, key=LICENSE_KEY, value=req_body.key.strip()
        )
    return _license_response(license)
