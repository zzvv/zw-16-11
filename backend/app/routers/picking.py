from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from datetime import datetime
from app.core.database import get_db
from app.models.models import (
    PickWave, PickWaveItem, PickWaveItemAllocation,
    OutboundOrder, OutboundItem,
    Inventory, SKU, WarehouseArea, StockLog
)
from app.schemas.schemas import (
    PickWaveOut, PickWaveCreate, PickConfirm,
    ShortageItemOut, ReplenishWaveCreate, TransferAllocCreate
)
from app.routers.auth import get_current_user, require_role

router = APIRouter()

def gen_wave_no(db: Session) -> str:
    now = datetime.now()
    count = db.query(PickWave).filter(
        PickWave.created_at >= now.replace(hour=0, minute=0, second=0)
    ).count()
    return f"BC{now.strftime('%Y%m%d')}{str(count + 1).zfill(4)}"

def get_outbound_item_allocated_qty(db: Session, outbound_item_id: int) -> int:
    result = db.query(func.sum(PickWaveItemAllocation.allocated_qty)).filter(
        PickWaveItemAllocation.outbound_item_id == outbound_item_id
    ).scalar()
    return result or 0

def get_outbound_item_picked_qty(db: Session, outbound_item_id: int) -> int:
    result = db.query(func.sum(PickWaveItemAllocation.picked_qty)).filter(
        PickWaveItemAllocation.outbound_item_id == outbound_item_id
    ).scalar()
    return result or 0

def refresh_outbound_item(db: Session, outbound_item: OutboundItem):
    total_picked = get_outbound_item_picked_qty(db, outbound_item.id)
    outbound_item.actual_qty = total_picked
    if total_picked >= outbound_item.expected_qty:
        outbound_item.status = "picked"
    elif total_picked > 0:
        outbound_item.status = "partial_picked"

def refresh_outbound_order_status(db: Session, order: OutboundOrder):
    for item in order.items:
        refresh_outbound_item(db, item)
    all_picked = all(oi.status in ["picked", "shipped"] for oi in order.items)
    any_partial = any(oi.status == "partial_picked" for oi in order.items)
    any_unfinished = any(oi.status in ["pending", "partial_picked"] for oi in order.items)
    if all_picked:
        order.status = "picked"
    elif any_partial or any_unfinished:
        order.status = "partial_picked"

def _refresh_wave_item_from_allocs(db: Session, wave_item: PickWaveItem):
    allocs = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.wave_item_id == wave_item.id
    ).all()
    total_picked = sum(a.picked_qty for a in allocs)
    all_resolved = all(a.resolved for a in allocs if a.allocated_qty > a.picked_qty)

    wave_item.picked_qty = total_picked
    if total_picked >= wave_item.pick_qty:
        wave_item.status = "picked"
    elif all_resolved:
        wave_item.status = "replenished"
    elif total_picked > 0:
        wave_item.status = "picked"

def refresh_wave_status(db: Session, wave: PickWave):
    all_items = db.query(PickWaveItem).filter(PickWaveItem.wave_id == wave.id).all()
    for witem in all_items:
        _refresh_wave_item_from_allocs(db, witem)

    all_done = all(it.status in ["picked", "shortage", "replenished"] for it in all_items)
    has_gap = any(it.pick_qty > it.picked_qty for it in all_items)

    if all_done:
        wave.completed_at = datetime.now()
        wave.status = "completed" if not has_gap else "partial_completed"

    updated_orders = set()
    for item in wave.items:
        for alloc in item.allocations:
            ob_item = alloc.outbound_item
            if ob_item and ob_item.order and ob_item.order.id not in updated_orders:
                updated_orders.add(ob_item.order.id)
                refresh_outbound_order_status(db, ob_item.order)

@router.get("", response_model=List[PickWaveOut])
def list_waves(
    status: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    q = db.query(PickWave).order_by(PickWave.created_at.desc())
    if status:
        q = q.filter(PickWave.status == status)
    return q.all()

@router.post("", response_model=PickWaveOut)
def create_wave(data: PickWaveCreate, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    orders = db.query(OutboundOrder).filter(
        OutboundOrder.id.in_(data.outbound_order_ids),
        OutboundOrder.status.in_(["pending", "partial_picked"])
    ).all()
    if not orders:
        raise HTTPException(status_code=400, detail="没有可合并的出库单")

    wave = PickWave(
        wave_no=gen_wave_no(db),
        picker_id=data.picker_id,
        total_orders=len(orders),
        status="pending",
    )
    db.add(wave)
    db.commit()

    sku_location_items = {}
    for order in orders:
        for item in order.items:
            if item.status in ("picked", "shipped"):
                continue
            if not item.location_id:
                continue
            allocated_qty = get_outbound_item_allocated_qty(db, item.id)
            remaining_qty = item.expected_qty - allocated_qty
            if remaining_qty <= 0:
                continue

            key = (item.sku_id, item.location_id, item.batch_no or '')
            if key not in sku_location_items:
                sku_location_items[key] = {
                    "sku_id": item.sku_id,
                    "location_id": item.location_id,
                    "batch_no": item.batch_no,
                    "total_qty": 0,
                    "outbound_items": [],
                }
            sku_location_items[key]["total_qty"] += remaining_qty
            sku_location_items[key]["outbound_items"].append({
                "outbound_item_id": item.id,
                "qty": remaining_qty,
            })

    if not sku_location_items:
        db.delete(wave)
        db.commit()
        raise HTTPException(status_code=400, detail="没有可分配的拣货明细")

    for key, info in sku_location_items.items():
        sku_id, location_id, batch_no = key
        if not location_id:
            continue
        inv = db.query(Inventory).filter(
            Inventory.sku_id == sku_id,
            Inventory.location_id == location_id,
            (Inventory.batch_no == batch_no) if batch_no else True,
        ).first()
        if inv and inv.locked_qty < info["total_qty"] and inv.available_qty > 0:
            need_lock = info["total_qty"] - inv.locked_qty
            can_lock = min(need_lock, inv.available_qty)
            if can_lock > 0:
                inv.available_qty -= can_lock
                inv.locked_qty += can_lock

    total_qty = 0
    seq = 0
    sorted_keys = sorted(sku_location_items.keys(), key=lambda k: (k[1], k[0]))
    for key in sorted_keys:
        info = sku_location_items[key]
        seq += 1
        first_ob_item = info["outbound_items"][0]
        pwi = PickWaveItem(
            wave_id=wave.id,
            outbound_item_id=first_ob_item["outbound_item_id"],
            sku_id=info["sku_id"],
            location_id=info["location_id"] if info["location_id"] else None,
            batch_no=info["batch_no"],
            pick_qty=info["total_qty"],
            pick_seq=seq,
        )
        db.add(pwi)
        db.flush()

        for ob_item in info["outbound_items"]:
            alloc = PickWaveItemAllocation(
                wave_item_id=pwi.id,
                outbound_item_id=ob_item["outbound_item_id"],
                allocated_qty=ob_item["qty"],
            )
            db.add(alloc)

        total_qty += info["total_qty"]

    wave.total_skus = len(sku_location_items)
    wave.total_qty = total_qty
    db.commit()
    db.refresh(wave)
    return wave

@router.get("/{wave_id}", response_model=PickWaveOut)
def get_wave(wave_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    wave = db.query(PickWave).filter(PickWave.id == wave_id).first()
    if not wave:
        raise HTTPException(status_code=404, detail="波次不存在")
    return wave

@router.post("/{wave_id}/start")
def start_wave(wave_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    wave = db.query(PickWave).filter(PickWave.id == wave_id).first()
    if not wave:
        raise HTTPException(status_code=404, detail="波次不存在")
    if wave.status != "pending":
        raise HTTPException(status_code=400, detail="波次已开始或已完成")
    wave.status = "picking"
    wave.started_at = datetime.now()
    db.commit()
    return {"message": "波次已开始拣货"}

@router.post("/{wave_id}/pick")
def confirm_pick(wave_id: int, items: List[PickConfirm], db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    wave = db.query(PickWave).filter(PickWave.id == wave_id).first()
    if not wave:
        raise HTTPException(status_code=404, detail="波次不存在")
    if wave.status != "picking":
        raise HTTPException(status_code=400, detail="波次未开始拣货")

    has_shortage = False

    for confirm in items:
        pwi = db.query(PickWaveItem).filter(
            PickWaveItem.id == confirm.item_id,
            PickWaveItem.wave_id == wave_id,
        ).first()
        if not pwi:
            continue

        picked_qty = confirm.picked_qty
        shortage_qty = pwi.pick_qty - picked_qty

        if shortage_qty > 0:
            has_shortage = True

        pwi.picked_qty = picked_qty
        pwi.status = "picked" if picked_qty > 0 else "shortage"

        if pwi.location_id and pwi.sku_id:
            invs = db.query(Inventory).filter(
                Inventory.sku_id == pwi.sku_id,
                Inventory.location_id == pwi.location_id,
                Inventory.locked_qty > 0,
            ).order_by(Inventory.expiry_date.asc().nullslast()).all()

            remaining_pick = picked_qty
            for inv in invs:
                if remaining_pick <= 0:
                    break
                deduct = min(remaining_pick, inv.locked_qty)
                before_qty = inv.quantity
                inv.locked_qty -= deduct
                inv.quantity -= deduct
                remaining_pick -= deduct
                if deduct > 0:
                    db.add(StockLog(
                        sku_id=pwi.sku_id,
                        location_id=inv.location_id,
                        batch_no=inv.batch_no,
                        change_qty=-deduct,
                        before_qty=before_qty,
                        after_qty=before_qty - deduct,
                        biz_type="picking",
                        biz_no=wave.wave_no,
                        operator_id=current_user.id,
                    ))

            if shortage_qty > 0:
                remaining_release = shortage_qty
                for inv in invs:
                    if remaining_release <= 0:
                        break
                    release = min(remaining_release, inv.locked_qty)
                    inv.locked_qty -= release
                    inv.available_qty += release
                    remaining_release -= release

        allocs = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.wave_item_id == pwi.id
        ).all()

        if allocs and pwi.pick_qty > 0:
            remaining_pick_alloc = picked_qty
            total_allocated = sum(a.allocated_qty for a in allocs)

            for i, alloc in enumerate(allocs):
                if i == len(allocs) - 1:
                    alloc_picked = remaining_pick_alloc
                else:
                    alloc_picked = int(picked_qty * alloc.allocated_qty / total_allocated)
                    remaining_pick_alloc -= alloc_picked

                alloc.picked_qty = alloc_picked

                # 只有完全满足的分配才标记 resolved
                if alloc.picked_qty >= alloc.allocated_qty:
                    alloc.resolved = True

                # 同步更新出库单明细（单次操作只更新一次）
                ob_item = alloc.outbound_item
                if ob_item:
                    refresh_outbound_item(db, ob_item)

    # 重新计算波次状态和出库单状态
    refresh_wave_status(db, wave)

    db.commit()
    return {
        "message": "拣货确认完成",
        "completed": wave.status in ("completed", "partial_completed"),
        "has_shortage": has_shortage,
        "wave_status": wave.status
    }

# ============= 异常处理台 =============

@router.get("/exception/shortage", response_model=List[ShortageItemOut])
def list_shortage_items(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    allocs = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.allocated_qty > PickWaveItemAllocation.picked_qty,
        PickWaveItemAllocation.resolved == False,
    ).all()

    shortage_items = []
    for alloc in allocs:
        pwi = alloc.wave_item
        if not pwi:
            continue
        wave = pwi.wave
        if not wave or wave.status != "partial_completed":
            continue

        ob_item = alloc.outbound_item
        if not ob_item:
            continue
        order = ob_item.order
        sku = pwi.sku
        location = pwi.location
        gap = alloc.allocated_qty - alloc.picked_qty
        if gap <= 0:
            continue

        shortage_items.append({
            "allocation_id": alloc.id,
            "wave_item_id": pwi.id,
            "wave_no": wave.wave_no,
            "outbound_order_no": order.order_no if order else "",
            "outbound_item_id": alloc.outbound_item_id,
            "sku_id": pwi.sku_id,
            "sku_name": sku.name if sku else "",
            "sku_code": sku.code if sku else "",
            "location_id": pwi.location_id,
            "location_name": location.name if location else "",
            "batch_no": pwi.batch_no,
            "expected_qty": alloc.allocated_qty,
            "picked_qty": alloc.picked_qty,
            "shortage_qty": gap,
        })

    return shortage_items

@router.post("/exception/replenish-wave")
def create_replenish_wave(data: ReplenishWaveCreate, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    wave = PickWave(
        wave_no=gen_wave_no(db),
        picker_id=data.picker_id,
        total_orders=0,
        status="pending",
    )
    db.add(wave)
    db.commit()

    involved_order_ids = set()
    affected_wave_ids = set()
    seq = 0
    total_qty = 0
    total_skus = 0

    for allocation_id in data.allocation_ids:
        src_alloc = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.id == allocation_id,
            PickWaveItemAllocation.resolved == False,
        ).first()
        if not src_alloc:
            continue

        alloc_gap = src_alloc.allocated_qty - src_alloc.picked_qty
        if alloc_gap <= 0:
            continue

        src_wave_item = src_alloc.wave_item
        if not src_wave_item:
            continue

        seq += 1
        total_skus += 1
        total_qty += alloc_gap

        if src_wave_item.location_id and src_wave_item.sku_id:
            invs = db.query(Inventory).filter(
                Inventory.sku_id == src_wave_item.sku_id,
                Inventory.location_id == src_wave_item.location_id,
                Inventory.available_qty > 0,
            ).order_by(Inventory.expiry_date.asc().nullslast()).all()
            need_lock = alloc_gap
            for inv in invs:
                if need_lock <= 0:
                    break
                can_lock = min(need_lock, inv.available_qty)
                inv.available_qty -= can_lock
                inv.locked_qty += can_lock
                need_lock -= can_lock

        rep_pwi = PickWaveItem(
            wave_id=wave.id,
            outbound_item_id=src_wave_item.outbound_item_id,
            sku_id=src_wave_item.sku_id,
            location_id=src_wave_item.location_id,
            batch_no=src_wave_item.batch_no,
            pick_qty=alloc_gap,
            pick_seq=seq,
        )
        db.add(rep_pwi)
        db.flush()

        rep_alloc = PickWaveItemAllocation(
            wave_item_id=rep_pwi.id,
            outbound_item_id=src_alloc.outbound_item_id,
            allocated_qty=alloc_gap,
            source_allocation_id=src_alloc.id,
        )
        db.add(rep_alloc)

        src_alloc.resolved = True

        if src_wave_item.wave_id:
            affected_wave_ids.add(src_wave_item.wave_id)

        ob_item = src_alloc.outbound_item
        if ob_item and ob_item.order:
            involved_order_ids.add(ob_item.order.id)

    if total_qty == 0:
        db.delete(wave)
        db.commit()
        raise HTTPException(status_code=400, detail="没有需要补拣的缺口")

    wave.total_orders = len(involved_order_ids)
    wave.total_skus = total_skus
    wave.total_qty = total_qty

    for wid in affected_wave_ids:
        w = db.query(PickWave).filter(PickWave.id == wid).first()
        if w and w.status == "partial_completed":
            refresh_wave_status(db, w)

    db.commit()
    db.refresh(wave)

    return {"message": "补拣波次已生成", "wave_id": wave.id, "wave_no": wave.wave_no}

@router.post("/exception/transfer-alloc")
def transfer_allocation(data: TransferAllocCreate, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    dest_location = db.query(WarehouseArea).filter(
        WarehouseArea.id == data.to_location_id
    ).first()
    if not dest_location:
        raise HTTPException(status_code=400, detail="目标库位不存在")

    src_invs = db.query(Inventory).filter(
        Inventory.sku_id == data.sku_id,
        Inventory.location_id == data.from_location_id,
        Inventory.available_qty > 0,
    ).order_by(Inventory.expiry_date.asc().nullslast()).all()

    total_avail = sum(inv.available_qty for inv in src_invs)
    if total_avail < data.qty:
        raise HTTPException(status_code=400, detail="源库位可用库存不足")

    alloc = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.id == data.allocation_id,
        PickWaveItemAllocation.resolved == False,
    ).first()
    if not alloc:
        raise HTTPException(status_code=400, detail="分配记录不存在或已解决")

    gap = alloc.allocated_qty - alloc.picked_qty
    if gap <= 0:
        raise HTTPException(status_code=400, detail="该分配没有缺口")

    # ========== 库存操作：源库位扣减 ==========
    remaining = data.qty
    for inv in src_invs:
        if remaining <= 0:
            break
        transfer_qty = min(remaining, inv.available_qty)
        before_src = inv.quantity
        inv.available_qty -= transfer_qty
        inv.quantity -= transfer_qty
        remaining -= transfer_qty

        dest_inv = db.query(Inventory).filter(
            Inventory.sku_id == data.sku_id,
            Inventory.location_id == data.to_location_id,
            Inventory.batch_no == inv.batch_no,
        ).first()

        if dest_inv:
            before_dest = dest_inv.quantity
            dest_inv.quantity += transfer_qty
            dest_inv.locked_qty += transfer_qty
            dest_inv.quantity -= transfer_qty
            dest_inv.locked_qty -= transfer_qty

        db.add(StockLog(
            sku_id=data.sku_id,
            location_id=data.from_location_id,
            batch_no=inv.batch_no,
            change_qty=-transfer_qty,
            before_qty=before_src,
            after_qty=before_src - transfer_qty,
            biz_type="transfer_out",
            biz_no="shortage-alloc",
            operator_id=current_user.id,
        ))
        if dest_inv:
            db.add(StockLog(
                sku_id=data.sku_id,
                location_id=data.to_location_id,
                batch_no=inv.batch_no,
                change_qty=-transfer_qty,
                before_qty=before_dest,
                after_qty=before_dest - transfer_qty,
                biz_type="picking",
                biz_no="transfer-alloc",
                operator_id=current_user.id,
            ))

    # ========== 满足当前分配 ==========
    satisfy = min(data.qty, gap)
    alloc.picked_qty += satisfy

    if alloc.picked_qty >= alloc.allocated_qty:
        alloc.resolved = True

    # ========== 联动更新 ==========
    affected_wave_ids = set()
    if alloc.wave_item and alloc.wave_item.wave_id:
        affected_wave_ids.add(alloc.wave_item.wave_id)

    for wid in affected_wave_ids:
        w = db.query(PickWave).filter(PickWave.id == wid).first()
        if w:
            refresh_wave_status(db, w)

    ob_item = alloc.outbound_item
    if ob_item and ob_item.order:
        refresh_outbound_order_status(db, ob_item.order)

    db.commit()

    fully_satisfied = (satisfy >= gap)
    return {
        "message": (
            "调拨完成，该缺口已全部满足"
            if fully_satisfied
            else f"调拨部分完成：已满足 {satisfy}/{gap} 件，剩余 {gap - satisfy} 件继续待处理"
        ),
        "fully_satisfied": fully_satisfied,
        "satisfied_qty": satisfy,
        "remaining_qty": max(0, gap - satisfy),
    }
