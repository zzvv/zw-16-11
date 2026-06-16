<template>
  <div>
    <el-row justify="space-between" class="mb-4">
      <el-tabs v-model="activeTab" class="w-full">
        <el-tab-pane label="缺货明细" name="shortage">
          <template #label>
            <el-badge :value="shortageCount" class="item" :hidden="shortageCount === 0">
              缺货明细
            </el-badge>
          </template>
        </el-tab-pane>
      </el-tabs>
      <div>
        <el-button type="primary" @click="loadShortage" :icon="Refresh">刷新</el-button>
      </div>
    </el-row>

    <el-card v-if="activeTab === 'shortage'">
      <el-table :data="shortageItems" border v-loading="shortageLoading" row-key="outbound_item_id">
        <el-table-column prop="wave_no" label="波次号" width="140" />
        <el-table-column prop="outbound_order_no" label="出库单号" width="140" />
        <el-table-column prop="sku_code" label="SKU编码" width="120" />
        <el-table-column prop="sku_name" label="商品名称" min-width="150" />
        <el-table-column prop="location_name" label="库位" width="120" />
        <el-table-column prop="batch_no" label="批次" width="120" />
        <el-table-column prop="expected_qty" label="应拣" width="70" align="center" />
        <el-table-column prop="picked_qty" label="已拣" width="70" align="center" />
        <el-table-column label="缺货" width="70" align="center">
          <template #default="{ row }">
            <el-tag type="danger" size="small">{{ row.shortage_qty }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="280" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" @click="openReplenish(row)">生成补拣波次</el-button>
            <el-button size="small" type="warning" @click="openTransfer(row)">库位调拨</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-empty v-if="shortageItems.length === 0 && !shortageLoading" description="暂无缺货明细" />
    </el-card>

    <el-dialog v-model="replenishDialog" title="生成补拣波次" width="420px">
      <el-alert
        title="补拣说明"
        type="info"
        :closable="false"
        class="mb-3"
      >
        <template #default>
          补拣波次仅针对当前选中行的{{ currentItem?.shortage_qty }}件缺口创建；<br/>
          补拣完成确认后原缺口才会标记为已满足；<br/>
          若补拣时再次缺货，新的缺口会继续显示在此处。
        </template>
      </el-alert>
      <el-form label-width="100px">
        <el-form-item label="SKU商品">
          <span>{{ currentItem?.sku_name }}</span>
        </el-form-item>
        <el-form-item label="缺货数量">
          <el-tag type="danger" size="large">{{ currentItem?.shortage_qty }}</el-tag>
        </el-form-item>
        <el-form-item label="指派拣货员">
          <el-select v-model="pickerId" clearable style="width: 100%">
            <el-option v-for="u in pickers" :key="u.id" :label="u.real_name" :value="u.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="replenishDialog = false">取消</el-button>
        <el-button type="primary" @click="doReplenish">确认生成补拣波次</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="transferDialog" title="库位调拨" width="500px">
      <el-alert
        title="调拨说明"
        type="info"
        :closable="false"
        class="mb-3"
      >
        <template #default>
          调拨后系统自动完成拣货扣减；<br/>
          若调拨量 ≥ 缺口，该缺口标记为已满足并从列表消失；<br/>
          若调拨量 &lt; 缺口，已满足部分扣除，剩余缺口继续显示。
        </template>
      </el-alert>
      <el-form label-width="100px">
        <el-form-item label="SKU商品">
          <span>{{ currentItem?.sku_name }}</span>
        </el-form-item>
        <el-form-item label="缺口数量">
          <el-tag type="danger" size="large">{{ currentItem?.shortage_qty }}</el-tag>
        </el-form-item>
        <el-form-item label="调拨数量">
          <el-input-number v-model="transferQty" :min="1" :max="currentItem?.shortage_qty || 1" />
        </el-form-item>
        <el-form-item label="源库位">
          <el-select v-model="fromLocationId" placeholder="请选择源库位" style="width: 100%">
            <el-option
              v-for="loc in availableLocations"
              :key="loc.id"
              :label="`${loc.name} (可用: ${loc.available_qty})`"
              :value="loc.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="目标库位">
          <span>{{ currentItem?.location_name }}</span>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="transferDialog = false">取消</el-button>
        <el-button type="primary" @click="doTransfer">确认调拨</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import request from '../api/request.js'

const activeTab = ref('shortage')
const shortageItems = ref([])
const shortageLoading = ref(false)
const shortageCount = computed(() => shortageItems.value.length)

const replenishDialog = ref(false)
const transferDialog = ref(false)
const currentItem = ref(null)
const pickerId = ref(null)
const pickers = ref([])
const transferQty = ref(0)
const fromLocationId = ref(null)
const availableLocations = ref([])

async function loadShortage() {
  shortageLoading.value = true
  try {
    shortageItems.value = await request.get('/picking/exception/shortage')
  } finally {
    shortageLoading.value = false
  }
}

function openReplenish(row) {
  currentItem.value = row
  pickerId.value = null
  replenishDialog.value = true
}

async function doReplenish() {
  try {
    await request.post('/picking/exception/replenish-wave', {
      outbound_item_ids: [currentItem.value.outbound_item_id],
      picker_id: pickerId.value
    })
    ElMessage.success(`补拣波次已生成，仅针对 ${currentItem.value.shortage_qty} 件缺口，请前往波次拣货页面操作`)
    replenishDialog.value = false
    loadShortage()
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '生成失败')
  }
}

async function openTransfer(row) {
  currentItem.value = row
  transferQty.value = row.shortage_qty
  fromLocationId.value = null
  try {
    const invs = await request.get('/inventory', {
      params: { sku_id: row.sku_id }
    })
    availableLocations.value = invs
      .filter(inv => inv.location_id !== row.location_id && inv.available_qty > 0)
      .map(inv => ({
        id: inv.location_id,
        name: inv.location?.name || `库位${inv.location_id}`,
        available_qty: inv.available_qty
      }))
  } catch (e) {
    console.error('加载库存失败', e)
  }
  if (availableLocations.value.length === 0) {
    ElMessage.warning('该SKU没有其他库位有可用库存，无法调拨')
    return
  }
  transferDialog.value = true
}

async function doTransfer() {
  if (!fromLocationId.value) {
    ElMessage.warning('请选择源库位')
    return
  }
  try {
    const res = await request.post('/picking/exception/transfer-alloc', {
      outbound_item_id: currentItem.value.outbound_item_id,
      from_location_id: fromLocationId.value,
      to_location_id: currentItem.value.location_id,
      sku_id: currentItem.value.sku_id,
      qty: transferQty.value,
      batch_no: currentItem.value.batch_no
    })

    if (res.fully_satisfied) {
      ElMessage.success(`调拨完成，${res.satisfied_qty} 件缺口已全部满足`)
    } else {
      ElMessage.warning(`调拨部分完成：已满足 ${res.satisfied_qty} 件，剩余 ${res.remaining_qty} 件继续待处理`)
    }

    transferDialog.value = false
    loadShortage()
  } catch (e) {
    ElMessage.error(e.response?.data?.detail || '调拨失败')
  }
}

onMounted(async () => {
  loadShortage()
  pickers.value = await request.get('/users?limit=1000')
})
</script>

<style scoped>
.mb-4 { margin-bottom: 16px; }
.mb-3 { margin-bottom: 12px; }
.w-full { width: 100%; }
</style>
