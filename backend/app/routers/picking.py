from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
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
    """获取出库单明细已被分配到波次的总数量"""
    from sqlalchemy import func
    result = db.query(func.sum(PickWaveItemAllocation.allocated_qty)).filter(
        PickWaveItemAllocation.outbound_item_id == outbound_item_id
    ).scalar()
    return result or 0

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

    # 按 SKU+库位+批次 聚合并计算可分配数量
    sku_location_items = {}
    for order in orders:
        for item in order.items:
            if item.status == "picked" or item.status == "shipped":
                continue
            # 没有分配库位的明细不能加入波次
            if not item.location_id:
                continue
            # 已分配数量
            allocated_qty = get_outbound_item_allocated_qty(db, item.id)
            # 剩余可分配数量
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

    # 检查并补充锁定库存
    for key, info in sku_location_items.items():
        sku_id, location_id, batch_no = key
        if not location_id:
            continue

        inv = db.query(Inventory).filter(
            Inventory.sku_id == sku_id,
            Inventory.location_id == location_id,
            (Inventory.batch_no == batch_no) if batch_no else True,
        ).first()

        if inv:
            # 计算这个库位/批次上所有出库单明细的剩余未拣总量
            total_needed = info["total_qty"]
            # 如果锁定库存不足，尝试从可用库存补充锁定
            if inv.locked_qty < total_needed and inv.available_qty > 0:
                need_lock = total_needed - inv.locked_qty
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
        # 第一个出库单明细作为主关联（兼容旧逻辑）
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

        # 创建分配记录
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

        # 从锁定库存扣减已拣数量，释放缺货部分的锁定库存
        if pwi.location_id and pwi.sku_id:
            invs = db.query(Inventory).filter(
                Inventory.sku_id == pwi.sku_id,
                Inventory.location_id == pwi.location_id,
                Inventory.locked_qty > 0,
            ).order_by(Inventory.expiry_date.asc().nullslast()).all()

            # 扣减已拣部分（从锁定库存扣减）
            remaining_pick = picked_qty
            for inv in invs:
                if remaining_pick <= 0:
                    break
                deduct = min(remaining_pick, inv.locked_qty)
                before_qty = inv.quantity
                inv.locked_qty -= deduct
                inv.quantity -= deduct
                remaining_pick -= deduct

                # 记录库存流水
                if deduct > 0:
                    log = StockLog(
                        sku_id=pwi.sku_id,
                        location_id=inv.location_id,
                        batch_no=inv.batch_no,
                        change_qty=-deduct,
                        before_qty=before_qty,
                        after_qty=before_qty - deduct,
                        biz_type="picking",
                        biz_no=wave.wave_no,
                        operator_id=current_user.id,
                    )
                    db.add(log)

            # 释放缺货部分的锁定库存（转回可用）
            if shortage_qty > 0:
                remaining_release = shortage_qty
                for inv in invs:
                    if remaining_release <= 0:
                        break
                    release = min(remaining_release, inv.locked_qty)
                    inv.locked_qty -= release
                    inv.available_qty += release
                    remaining_release -= release

        # 按分配比例更新各个出库单明细
        allocations = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.wave_item_id == pwi.id
        ).all()

        if allocations and pwi.pick_qty > 0:
            remaining_pick_alloc = picked_qty
            total_allocated = sum(a.allocated_qty for a in allocations)

            for i, alloc in enumerate(allocations):
                if i == len(allocations) - 1:
                    # 最后一个分配剩余的所有，避免小数误差
                    alloc_picked = remaining_pick_alloc
                else:
                    alloc_picked = int(picked_qty * alloc.allocated_qty / total_allocated)
                    remaining_pick_alloc -= alloc_picked

                alloc.picked_qty = alloc_picked

                # 更新出库单明细
                ob_item = db.query(OutboundItem).filter(
                    OutboundItem.id == alloc.outbound_item_id
                ).first()
                if ob_item:
                    # 计算该出库单明细总共已拣数量（所有波次）
                    from sqlalchemy import func
                    total_picked = db.query(func.sum(PickWaveItemAllocation.picked_qty)).filter(
                        PickWaveItemAllocation.outbound_item_id == alloc.outbound_item_id
                    ).scalar() or 0

                    ob_item.actual_qty = total_picked

                    if total_picked >= ob_item.expected_qty:
                        ob_item.status = "picked"
                    elif total_picked > 0:
                        ob_item.status = "partial_picked"
                    # 如果 total_picked == 0，保持原状态

    # 检查波次完成情况
    all_items = db.query(PickWaveItem).filter(PickWaveItem.wave_id == wave_id).all()
    all_picked = all(item.status in ["picked", "shortage"] for item in all_items)
    has_any_shortage = any(item.pick_qty > item.picked_qty for item in all_items)

    if all_picked:
        wave.completed_at = datetime.now()
        if has_any_shortage:
            wave.status = "partial_completed"
        else:
            wave.status = "completed"

        # 更新出库单状态
        updated_orders = set()
        for item in wave.items:
            for alloc in item.allocations:
                ob_item = alloc.outbound_item
                if ob_item and ob_item.order:
                    order_id = ob_item.order.id
                    if order_id in updated_orders:
                        continue
                    updated_orders.add(order_id)

                    order = ob_item.order
                    # 检查该出库单所有明细的状态
                    all_items_picked = all(
                        oi.status in ["picked", "shipped"]
                        for oi in order.items
                    )
                    any_partial = any(
                        oi.status == "partial_picked"
                        for oi in order.items
                    )
                    any_shortage = any(
                        oi.status in ["pending", "partial_picked"]
                        for oi in order.items
                    )

                    if all_items_picked:
                        order.status = "picked"
                    elif any_partial or any_shortage:
                        order.status = "partial_picked"

    db.commit()
    return {
        "message": "拣货确认完成",
        "completed": all_picked,
        "has_shortage": has_shortage,
        "wave_status": wave.status
    }

# ============= 异常处理台相关接口 =============

@router.get("/exception/shortage", response_model=List[ShortageItemOut])
def list_shortage_items(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    """查询所有缺货的波次明细"""
    shortage_items = []

    # 查询所有部分完成的波次中的缺货明细
    wave_items = db.query(PickWaveItem).filter(
        PickWaveItem.picked_qty < PickWaveItem.pick_qty,
        PickWaveItem.status.in_(["picked", "shortage"])
    ).all()

    for pwi in wave_items:
        wave = pwi.wave
        if not wave or wave.status not in ["partial_completed"]:
            continue

        shortage_qty = pwi.pick_qty - pwi.picked_qty
        if shortage_qty <= 0:
            continue

        # 查询该波次明细对应的出库单明细分配
        allocations = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.wave_item_id == pwi.id
        ).all()

        for alloc in allocations:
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
    """针对缺货明细重新生成补拣波次"""
    # 找出所有涉及的出库单明细
    outbound_item_ids = set()
    for wave_item_id in data.wave_item_ids:
        allocs = db.query(PickWaveItemAllocation).filter(
            PickWaveItemAllocation.wave_item_id == wave_item_id
        ).all()
        for alloc in allocs:
            if alloc.allocated_qty > alloc.picked_qty:
                outbound_item_ids.add(alloc.outbound_item_id)

    if not outbound_item_ids:
        raise HTTPException(status_code=400, detail="没有需要补拣的明细")

    # 找出这些明细所属的出库单
    outbound_order_ids = set()
    for ob_item_id in outbound_item_ids:
        ob_item = db.query(OutboundItem).filter(OutboundItem.id == ob_item_id).first()
        if ob_item:
            outbound_order_ids.add(ob_item.outbound_id)

    # 创建新波次
    wave_create = PickWaveCreate(
        outbound_order_ids=list(outbound_order_ids),
        picker_id=data.picker_id
    )
    new_wave = create_wave(wave_create, db, current_user)

    return {"message": "补拣波次已生成", "wave_id": new_wave.id, "wave_no": new_wave.wave_no}

@router.post("/exception/transfer-alloc")
def transfer_allocation(data: TransferAllocCreate, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """从其他库位调拨库存满足缺货，并重新分配锁定"""
    # 检查源库位是否有足够可用库存
    src_inv = db.query(Inventory).filter(
        Inventory.sku_id == data.sku_id,
        Inventory.location_id == data.from_location_id,
        (Inventory.batch_no == data.batch_no) if data.batch_no else True,
        Inventory.available_qty >= data.qty,
    ).first()

    if not src_inv:
        # 尝试找同库位同SKU的任意批次
        src_invs = db.query(Inventory).filter(
            Inventory.sku_id == data.sku_id,
            Inventory.location_id == data.from_location_id,
            Inventory.available_qty > 0,
        ).all()
        total_avail = sum(inv.available_qty for inv in src_invs)
        if total_avail < data.qty:
            raise HTTPException(status_code=400, detail="源库位可用库存不足")

    # 检查目标库位是否存在
    dest_location = db.query(WarehouseArea).filter(
        WarehouseArea.id == data.to_location_id
    ).first()
    if not dest_location:
        raise HTTPException(status_code=400, detail="目标库位不存在")

    # 从源库位扣减可用库存
    remaining = data.qty
    src_invs = db.query(Inventory).filter(
        Inventory.sku_id == data.sku_id,
        Inventory.location_id == data.from_location_id,
        Inventory.available_qty > 0,
    ).order_by(Inventory.expiry_date.asc().nullslast()).all()

    transfer_details = []
    for inv in src_invs:
        if remaining <= 0:
            break
        transfer_qty = min(remaining, inv.available_qty)
        before_src = inv.quantity
        inv.available_qty -= transfer_qty
        inv.quantity -= transfer_qty
        remaining -= transfer_qty

        # 增加到目标库位（可用+锁定）
        dest_inv = db.query(Inventory).filter(
            Inventory.sku_id == data.sku_id,
            Inventory.location_id == data.to_location_id,
            Inventory.batch_no == inv.batch_no,
        ).first()

        if dest_inv:
            before_dest = dest_inv.quantity
            dest_inv.quantity += transfer_qty
            dest_inv.locked_qty += transfer_qty
        else:
            before_dest = 0
            dest_inv = Inventory(
                sku_id=data.sku_id,
                location_id=data.to_location_id,
                batch_no=inv.batch_no,
                quantity=transfer_qty,
                available_qty=0,
                locked_qty=transfer_qty,
                production_date=inv.production_date,
                expiry_date=inv.expiry_date,
            )
            db.add(dest_inv)

        transfer_details.append({
            "batch_no": inv.batch_no,
            "qty": transfer_qty,
        })

        # 记录库存流水
        db.add(StockLog(
            sku_id=data.sku_id,
            location_id=data.from_location_id,
            batch_no=inv.batch_no,
            change_qty=-transfer_qty,
            before_qty=before_src,
            after_qty=before_src - transfer_qty,
            biz_type="transfer_out",
            biz_no="",
            operator_id=current_user.id,
        ))
        db.add(StockLog(
            sku_id=data.sku_id,
            location_id=data.to_location_id,
            batch_no=inv.batch_no,
            change_qty=transfer_qty,
            before_qty=before_dest,
            after_qty=before_dest + transfer_qty,
            biz_type="transfer_in",
            biz_no="",
            operator_id=current_user.id,
        ))

    db.commit()
    return {
        "message": "调拨完成，库存已重新锁定",
        "transfers": transfer_details
    }
