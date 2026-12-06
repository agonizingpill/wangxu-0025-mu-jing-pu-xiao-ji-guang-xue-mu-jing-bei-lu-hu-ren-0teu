"""还箱认号接口：开批即拟合认领，晚到验号按盒位照片刻号重算。"""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import return_claims
from domain.contracts import ReturnBatchInput, VerificationInput

router = APIRouter(tags=["还箱认号"])


@router.get("/return-batches")
def list_batches(_actor=Depends(allow())):
    with transaction() as conn:
        return {"batches": return_claims.list_batches(conn)}


@router.post("/return-batches", status_code=201)
def open_batch(body: ReturnBatchInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return return_claims.create_batch(conn, body, actor["username"])


@router.get("/return-batches/{code}")
def batch_detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ ONLY")
        return return_claims.get_batch(conn, code)


@router.post("/return-batches/{code}/rematch")
def rematch(code: str, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return return_claims.run_matching(conn, code)


@router.post("/return-batches/{code}/verifications", status_code=201)
def verify(code: str, body: VerificationInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return return_claims.add_verification(conn, code, body, actor["username"])
