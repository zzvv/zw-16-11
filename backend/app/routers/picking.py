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

def refresh_outbound_order_status(db: Session, order: OutboundOrder):
    all_picked = all(oi.status in ["picked", "shipped"] for oi in order.items)
    any_partial = any(oi.status == "partial_picked" for oi in order.items)
    any_unfinished = any(oi.status in ["pending", "partial_picked"] for oi in order.items)
    if all_picked:
        order.status = "picked"
    elif any_partial or any_unfinished:
        order.status = "partial_picked"

def refresh_wave_status(db: Session, wave: PickWave):
    all_items = db.query(PickWaveItem).filter(PickWaveItem.wave_id == wave.id).all()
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

def backfill_source_allocation(db: Session, alloc: PickWaveItemAllocation, picked: int, operator_id: int):
    """补拣波次确认拣货后，回写原始分配的已拣数量并标记是否完全满足"""
    if not alloc.source_allocation_id:
        return

    src = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.id == alloc.source_allocation_id
    ).first()
    if not src:
        return

    src_gap_before = src.allocated_qty - src.picked_qty
    if src_gap_before <= 0:
        return

    satisfy = min(picked, src_gap_before)
    src.picked_qty += satisfy

    if src.picked_qty >= src.allocated_qty:
        src.resolved = True

    # 同时更新原始分配所属的波次明细和波次状态
    affected_wave_item = src.wave_item
    if affected_wave_item:
        affected_wave_id = affected_wave_item.wave_id
        _refresh_wave_item_status_from_allocations(db, affected_wave_item)
        affected_wave = db.query(PickWave).filter(PickWave.id == affected_wave_id).first()
        if affected_wave:
            refresh_wave_status(db, affected_wave)

    # 更新出库单明细
    ob_item = src.outbound_item
    if ob_item:
        total_picked = db.query(func.sum(PickWaveItemAllocation.picked_qty)).filter(
            PickWaveItemAllocation.outbound_item_id == src.outbound_item_id
        ).scalar() or 0
        ob_item.actual_qty = total_picked
        if total_picked >= ob_item.expected_qty:
            ob_item.status = "picked"
        elif total_picked > 0:
            ob_item.status = "partial_picked"
        if ob_item.order:
            refresh_outbound_order_status(db, ob_item.order)

def _refresh_wave_item_status_from_allocations(db: Session, wave_item: PickWaveItem):
    """根据所有分配的已拣数量重新计算波次明细状态"""
    allocs = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.wave_item_id == wave_item.id
    ).all()
    total_picked = sum(a.picked_qty for a in allocs)
    all_resolved = all(a.resolved for a in allocs if a.allocated_qty > a.picked_qty)

    wave_item.picked_qty = total_picked
    if wave_item.picked_qty >= wave_item.pick_qty:
        wave_item.status = "picked"
    elif all_resolved:
        wave_item.status = "replenished"
    elif wave_item.picked_qty > 0:
        wave_item.status = "picked"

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

        allocations = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.wave_item_id == pwi.id
        ).all()

        if allocations and pwi.pick_qty > 0:
            remaining_pick_alloc = picked_qty
            total_allocated = sum(a.allocated_qty for a in allocations)

            for i, alloc in enumerate(allocations):
                if i == len(allocations) - 1:
                    alloc_picked = remaining_pick_alloc
                else:
                    alloc_picked = int(picked_qty * alloc.allocated_qty / total_allocated)
                    remaining_pick_alloc -= alloc_picked

                alloc.picked_qty = alloc_picked

                # 如果是补拣波次的分配（有source_allocation_id），回写原始分配
                if alloc.source_allocation_id:
                    backfill_source_allocation(db, alloc, alloc_picked, current_user.id)

                # 更新出库单明细（普通波次或补拣波次都需要）
                ob_item = db.query(OutboundItem).filter(
                    OutboundItem.id == alloc.outbound_item_id
                ).first()
                if ob_item:
                    total_picked = db.query(func.sum(PickWaveItemAllocation.picked_qty)).filter(
                        PickWaveItemAllocation.outbound_item_id == alloc.outbound_item_id
                    ).scalar() or 0
                    ob_item.actual_qty = total_picked
                    if total_picked >= ob_item.expected_qty:
                        ob_item.status = "picked"
                    elif total_picked > 0:
                        ob_item.status = "partial_picked"

    all_items = db.query(PickWaveItem).filter(PickWaveItem.wave_id == wave_id).all()
    all_picked = all(item.status in ["picked", "shortage"] for item in all_items)
    has_any_shortage = any(item.pick_qty > item.picked_qty for item in all_items)

    if all_picked:
        wave.completed_at = datetime.now()
        wave.status = "partial_completed" if has_any_shortage else "completed"

        updated_orders = set()
        for item in wave.items:
            for alloc in item.allocations:
                ob_item = alloc.outbound_item
                if ob_item and ob_item.order and ob_item.order.id not in updated_orders:
                    updated_orders.add(ob_item.order.id)
                    refresh_outbound_order_status(db, ob_item.order)

    db.commit()
    return {
        "message": "拣货确认完成",
        "completed": all_picked,
        "has_shortage": has_shortage,
        "wave_status": wave.status
    }

# ============= 异常处理台 =============

@router.get("/exception/shortage", response_model=List[ShortageItemOut])
def list_shortage_items(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    shortage_items = []
    allocs = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.allocated_qty > PickWaveItemAllocation.picked_qty,
        PickWaveItemAllocation.resolved == False,
    ).all()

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
        alloc_shortage = alloc.allocated_qty - alloc.picked_qty
        if alloc_shortage <= 0:
            continue

        shortage_items.append({
            "wave_item_id": pwi.id,
            "wave_no": wave.wave_no,
            "outbound_order_no": order.order_no if order else "",
            "outbound_item_id": ob_item.id,
            "sku_id": pwi.sku_id,
            "sku_name": sku.name if sku else "",
            "sku_code": sku.code if sku else "",
            "location_id": pwi.location_id,
            "location_name": location.name if location else "",
            "batch_no": pwi.batch_no,
            "expected_qty": alloc.allocated_qty,
            "picked_qty": alloc.picked_qty,
            "shortage_qty": alloc_shortage,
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
    seq = 0
    total_qty = 0
    total_skus = 0

    for outbound_item_id in data.outbound_item_ids:
        # 找到该出库单明细对应的所有未解决缺货分配
        source_allocs = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.outbound_item_id == outbound_item_id,
            PickWaveItemAllocation.allocated_qty > PickWaveItemAllocation.picked_qty,
            PickWaveItemAllocation.resolved == False,
        ).all()

        if not source_allocs:
            continue

        gap_qty = sum(a.allocated_qty - a.picked_qty for a in source_allocs)
        if gap_qty <= 0:
            continue

        # 获取波次明细信息（sku、库位、批次）——从第一个分配的波次明细取
        first_src_alloc = source_allocs[0]
        src_wave_item = first_src_alloc.wave_item
        if not src_wave_item:
            continue

        seq += 1
        total_skus += 1
        total_qty += gap_qty

        # 重新锁定目标库位的可用库存（之前缺货时已经释放了）
        if src_wave_item.location_id and src_wave_item.sku_id:
            invs = db.query(Inventory).filter(
                Inventory.sku_id == src_wave_item.sku_id,
                Inventory.location_id == src_wave_item.location_id,
                Inventory.available_qty > 0,
            ).order_by(Inventory.expiry_date.asc().nullslast()).all()
            need_lock = gap_qty
            for inv in invs:
                if need_lock <= 0:
                    break
                can_lock = min(need_lock, inv.available_qty)
                inv.available_qty -= can_lock
                inv.locked_qty += can_lock
                need_lock -= can_lock

        # 创建新的波次明细
        rep_pwi = PickWaveItem(
            wave_id=wave.id,
            outbound_item_id=src_wave_item.outbound_item_id,
            sku_id=src_wave_item.sku_id,
            location_id=src_wave_item.location_id,
            batch_no=src_wave_item.batch_no,
            pick_qty=gap_qty,
            pick_seq=seq,
        )
        db.add(rep_pwi)
        db.flush()

        # 为每个原始分配创建对应的补拣分配，并记录 source_allocation_id
        for src_alloc in source_allocs:
            alloc_gap = src_alloc.allocated_qty - src_alloc.picked_qty
            rep_alloc = PickWaveItemAllocation(
                wave_item_id=rep_pwi.id,
                outbound_item_id=src_alloc.outbound_item_id,
                allocated_qty=alloc_gap,
                source_allocation_id=src_alloc.id,
            )
            db.add(rep_alloc)

            ob_item = src_alloc.outbound_item
            if ob_item and ob_item.order:
                involved_order_ids.add(ob_item.order.id)

        # **重要：不标记原分配为 resolved，要等补拣波次实际确认拣货后再处理**
        # 如果补拣波次又缺货了，补拣分配本身会产生新的缺货记录

    if total_qty == 0:
        db.delete(wave)
        db.commit()
        raise HTTPException(status_code=400, detail="没有需要补拣的缺口")

    wave.total_orders = len(involved_order_ids)
    wave.total_skus = total_skus
    wave.total_qty = total_qty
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

    # 找到该出库单明细对应的未解决缺货分配（按波次明细的库位/批次匹配）
    shortage_allocs = db.query(PickWaveItemAllocation).filter(
        PickWaveItemAllocation.outbound_item_id == data.outbound_item_id,
        PickWaveItemAllocation.allocated_qty > PickWaveItemAllocation.picked_qty,
        PickWaveItemAllocation.resolved == False,
    ).all()

    if not shortage_allocs:
        raise HTTPException(status_code=400, detail="没有找到对应的缺货缺口")

    # 库存操作：源库位扣减可用 -> 目标库位锁定 -> 目标库位扣减锁定（等效直接出库）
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
        else:
            before_dest = 0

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

    # 根据分配比例把调拨量分配到各个有缺口的分配
    total_gap = sum(a.allocated_qty - a.picked_qty for a in shortage_allocs)
    remaining_satisfy = min(data.qty, total_gap)

    affected_wave_ids = set()
    for i, alloc in enumerate(shortage_allocs):
        if remaining_satisfy <= 0:
            break

        gap = alloc.allocated_qty - alloc.picked_qty
        if i == len(shortage_allocs) - 1:
            satisfy = min(remaining_satisfy, gap)
        else:
            satisfy = int(min(data.qty, total_gap) * gap / total_gap)
            satisfy = min(satisfy, gap)
            remaining_satisfy -= satisfy

        alloc.picked_qty += satisfy

        # **关键：只有完全满足时才标记 resolved，未满足部分继续待处理**
        if alloc.picked_qty >= alloc.allocated_qty:
            alloc.resolved = True

        affected_wave_ids.add(alloc.wave_item.wave_id if alloc.wave_item else None)

        # 更新出库单明细
        ob_item = db.query(OutboundItem).filter(
            OutboundItem.id == alloc.outbound_item_id
        ).first()
        if ob_item:
            total_picked = db.query(func.sum(PickWaveItemAllocation.picked_qty)).filter(
                PickWaveItemAllocation.outbound_item_id == alloc.outbound_item_id
            ).scalar() or 0
            ob_item.actual_qty = total_picked
            if total_picked >= ob_item.expected_qty:
                ob_item.status = "picked"
            elif total_picked > 0:
                ob_item.status = "partial_picked"

    # 联动更新波次明细和波次状态
    for wid in affected_wave_ids:
        if wid is None:
            continue
        wave = db.query(PickWave).filter(PickWave.id == wid).first()
        if not wave:
            continue

        wave_items = db.query(PickWaveItem).filter(PickWaveItem.wave_id == wid).all()
        for witem in wave_items:
            _refresh_wave_item_status_from_allocations(db, witem)

        refresh_wave_status(db, wave)

    # 联动更新出库单状态
    updated_orders = set()
    for alloc in shortage_allocs:
        ob_item = alloc.outbound_item
        if ob_item and ob_item.order and ob_item.order.id not in updated_orders:
            updated_orders.add(ob_item.order.id)
            refresh_outbound_order_status(db, ob_item.order)

    db.commit()

    fully_satisfied = (data.qty >= total_gap)
    return {
        "message": "调拨完成" + ("，缺口已全部满足" if fully_satisfied else f"，部分满足 {data.qty}/{total_gap}，剩余缺口继续处理"),
        "fully_satisfied": fully_satisfied,
        "satisfied_qty": min(data.qty, total_gap),
        "remaining_qty": max(0, total_gap - data.qty),
    }
