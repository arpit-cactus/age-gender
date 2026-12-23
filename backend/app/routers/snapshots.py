import os
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import DetectionSnapshot, Camera, User
from ..schemas import PaginatedSnapshots, SnapshotOut
from ..security import get_current_user, get_current_admin
from .events import _parse_time

router = APIRouter(prefix="/snapshots", tags=["snapshots"])

SNAPSHOTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "snapshots")
)


def _safe_snapshot_path(filename: str) -> str:
    safe_name = os.path.basename(filename)
    return os.path.join(SNAPSHOTS_DIR, safe_name)


@router.get("", response_model=PaginatedSnapshots)
def list_snapshots(
    camera_id: Optional[int] = Query(None),
    age_group: Optional[str] = Query(None),
    gender: Optional[str] = Query(None),
    from_time: Optional[str] = Query(None, alias="from"),
    to_time: Optional[str] = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(DetectionSnapshot, Camera.name.label("camera_name")).outerjoin(
        Camera, DetectionSnapshot.camera_id == Camera.id
    )

    if camera_id is not None:
        query = query.filter(DetectionSnapshot.camera_id == camera_id)
    if age_group:
        query = query.filter(DetectionSnapshot.age_group == age_group)
    if gender:
        query = query.filter(DetectionSnapshot.gender == gender)

    parsed_from = _parse_time(from_time)
    parsed_to = _parse_time(to_time)
    if parsed_from is not None:
        query = query.filter(DetectionSnapshot.captured_at >= parsed_from)
    if parsed_to is not None:
        query = query.filter(DetectionSnapshot.captured_at <= parsed_to)

    total = query.count()
    offset = (page - 1) * limit
    rows = (
        query.order_by(DetectionSnapshot.captured_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items = [
        SnapshotOut(
            id=snap.id,
            camera_id=snap.camera_id,
            camera_name=cam_name,
            track_id=snap.track_id,
            age=snap.age,
            age_group=snap.age_group,
            gender=snap.gender,
            confidence=snap.confidence,
            image_url=f"/api/v1/snapshots/{snap.id}/image",
            captured_at=snap.captured_at,
        )
        for snap, cam_name in rows
    ]

    total_pages = (total + limit - 1) // limit if total > 0 else 1
    return PaginatedSnapshots(
        items=items,
        total=total,
        page=page,
        limit=limit,
        total_pages=total_pages,
    )


@router.get("/{snapshot_id}/image")
def get_snapshot_image(
    snapshot_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    snap = (
        db.query(DetectionSnapshot)
        .filter(DetectionSnapshot.id == snapshot_id)
        .first()
    )
    if not snap:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found"
        )

    img_path = _safe_snapshot_path(snap.image_filename)
    if not os.path.isfile(img_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot image file missing"
        )

    return FileResponse(img_path, media_type="image/jpeg")


@router.delete("/{snapshot_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_snapshot(
    snapshot_id: int,
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    snap = (
        db.query(DetectionSnapshot)
        .filter(DetectionSnapshot.id == snapshot_id)
        .first()
    )
    if not snap:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found"
        )

    img_path = _safe_snapshot_path(snap.image_filename)
    db.delete(snap)
    db.commit()
    if os.path.isfile(img_path):
        try:
            os.remove(img_path)
        except OSError:
            pass
    return None


@router.delete("", status_code=status.HTTP_200_OK)
def clear_snapshots(
    camera_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    admin: User = Depends(get_current_admin),
):
    query = db.query(DetectionSnapshot)
    if camera_id is not None:
        query = query.filter(DetectionSnapshot.camera_id == camera_id)

    snaps = query.all()
    filenames = [s.image_filename for s in snaps]
    deleted_count = query.delete(synchronize_session=False)
    db.commit()

    for fname in filenames:
        img_path = _safe_snapshot_path(fname)
        if os.path.isfile(img_path):
            try:
                os.remove(img_path)
            except OSError:
                pass

    return {"deleted": deleted_count}
