from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.schemas.watchlist import WatchlistCreate, WatchlistItemOut
from app.services.watchlist import (
    WatchlistRecord,
    add_watchlist_item,
    list_watchlist,
    remove_watchlist_item,
    update_watchlist_item,
)
from app.streaming.watchlist import publish_watchlist

router = APIRouter()


@router.get("", response_model=list[WatchlistItemOut])
def get_watchlist(db: Session | None = Depends(get_db)) -> list[WatchlistRecord]:
    return list_watchlist(db)


@router.post("", response_model=WatchlistItemOut, status_code=status.HTTP_201_CREATED)
def create_watchlist_item(payload: WatchlistCreate, db: Session | None = Depends(get_db)) -> WatchlistRecord:
    item = add_watchlist_item(
        db,
        payload.ticker,
        watch_reason=payload.watch_reason,
        main_risk=payload.main_risk,
        change_my_mind=payload.change_my_mind,
    )
    publish_watchlist(db)  # tell the live stream (Kafka); no-op when streaming is off
    return item


@router.put("/{ticker}", response_model=WatchlistItemOut)
def replace_watchlist_item(ticker: str, payload: WatchlistCreate, db: Session | None = Depends(get_db)) -> WatchlistRecord:
    item = update_watchlist_item(
        db,
        ticker,
        payload.ticker,
        watch_reason=payload.watch_reason,
        main_risk=payload.main_risk,
        change_my_mind=payload.change_my_mind,
    )
    publish_watchlist(db)
    return item


@router.delete("/{ticker}", status_code=status.HTTP_204_NO_CONTENT)
def delete_watchlist_item(ticker: str, db: Session | None = Depends(get_db)) -> Response:
    remove_watchlist_item(db, ticker)
    publish_watchlist(db)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
