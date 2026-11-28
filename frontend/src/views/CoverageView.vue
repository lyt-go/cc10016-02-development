<template>
  <section class="page coverage-page">
    <header class="page-head">
      <div>
        <h2>复查覆盖委托</h2>
        <p class="page-desc">
          调查员按实际片区发布复查待办，班组只能认领巡护范围内的调查区；同名水源的其他片区不能代办。
        </p>
      </div>
      <div class="page-actions">
        <label class="shift-select">
          <span>当前班组</span>
          <select v-model="activeCrew" data-testid="active-crew">
            <option value="">未指定</option>
            <option v-for="crew in crews" :key="crew.班组" :value="crew.班组">
              {{ crew.班组 }}（{{ crew.巡护范围.join('、') }}）
            </option>
          </select>
        </label>
        <button class="btn" data-testid="refresh" type="button" @click="reload">刷新待办</button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p v-if="errorMessage" class="error-text" data-testid="coverage-error">{{ errorMessage }}</p>
    <p v-if="noticeMessage" class="notice-text" data-testid="coverage-notice">{{ noticeMessage }}</p>

    <h3 class="section-title">按调查区认领</h3>
    <table class="data-table">
      <thead>
        <tr>
          <th>委托编号</th>
          <th>调查区</th>
          <th>水源</th>
          <th>派工区段</th>
          <th>轮次</th>
          <th>状态</th>
          <th>认领班组</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="item in assignments"
          :key="item.id"
          :data-testid="`assignment-${item.委托编号}`"
          :data-status="item.状态"
        >
          <td>{{ item.委托编号 }}</td>
          <td>
            <strong>{{ item.调查区域 }}</strong>
            <small class="area-code">{{ item.调查区编号 }}</small>
          </td>
          <td>{{ item.水源名称 }}</td>
          <td>
            <span
              v-for="segment in item.区段"
              :key="segment.名称"
              class="segment-chip"
              :class="segmentClass(segment)"
              :data-testid="`segment-${item.委托编号}-${segment.名称}`"
            >
              {{ segment.名称 }}·{{ segment.通行状态 }}
            </span>
          </td>
          <td>第 {{ item.轮次 }} 轮 / {{ item.轮次状态 }}</td>
          <td>{{ item.状态 }}</td>
          <td>{{ item.认领班组 || '—' }}</td>
          <td class="row-actions">
            <button
              v-if="item.状态 === '待认领'"
              class="link"
              type="button"
              :data-testid="`claim-${item.委托编号}`"
              @click="claim(item)"
            >
              认领
            </button>
            <button
              v-if="canTouch(item)"
              class="link"
              type="button"
              :data-testid="`open-${item.委托编号}`"
              @click="openAssignment(item)"
            >
              {{ activeAssignment?.id === item.id ? '收起' : '办理' }}
            </button>
          </td>
        </tr>
        <tr v-if="!assignments.length">
          <td colspan="8" class="empty-state">暂无覆盖委托，调查员申请复查后会出现在这里</td>
        </tr>
      </tbody>
    </table>

    <section v-if="activeAssignment" class="coverage-detail" data-testid="coverage-detail">
      <header class="detail-head">
        <h3>{{ activeAssignment.委托编号 }} · {{ activeAssignment.调查区域 }}</h3>
        <p class="page-desc">
          派工区段快照按派工当时核对；重新划区不影响既有委托。
          整区复查名额：{{ activeAssignment.整区复查名额 }}
        </p>
      </header>

      <div
        v-for="segment in activeAssignment.区段"
        :key="segment.名称"
        class="segment-row"
        :class="{ closed: segment.通行状态 === '封闭', done: segment.验收状态 === '已验收' }"
        :data-testid="`detail-segment-${segment.名称}`"
      >
        <div class="segment-main">
          <strong>{{ segment.名称 }}</strong>
          <span class="segment-state">{{ segment.通行状态 }}</span>
          <span>核销：{{ segment.核销状态 }}</span>
          <span>验收：{{ segment.验收状态 }}</span>
          <span v-if="segment.核销号">核销号 {{ segment.核销号 }}</span>
          <span v-if="segment.转派委托">已转派 {{ segment.转派委托 }}</span>
        </div>
        <div class="segment-actions">
          <button
            v-if="segment.通行状态 === '封闭'"
            class="link"
            type="button"
            :data-testid="`unseal-${segment.名称}`"
            @click="togglePassability(segment.名称, '可通行')"
          >
            解封
          </button>
          <button
            v-else
            class="link"
            type="button"
            :data-testid="`seal-${segment.名称}`"
            @click="togglePassability(segment.名称, '封闭')"
          >
            设封闭
          </button>
          <button
            v-if="segment.通行状态 !== '封闭' && !segment.转派委托"
            class="link"
            type="button"
            :data-testid="`receipt-${segment.名称}`"
            @click="submitReceipt(segment.名称)"
          >
            提交回执
          </button>
          <button
            v-if="segment.核销状态 === '已核销' && segment.验收状态 !== '已验收'"
            class="link"
            type="button"
            :data-testid="`accept-${segment.名称}`"
            @click="accept(segment.名称)"
          >
            分段验收
          </button>
        </div>
      </div>

      <div class="page-actions">
        <label class="shift-select">
          <span>本次巡护记录 id</span>
          <input v-model="patrolId" data-testid="patrol-id" type="number" min="1" />
        </label>
        <button
          class="btn"
          data-testid="dispatch-remaining"
          type="button"
          :disabled="!activeAssignment.未走到区段.length"
          @click="dispatchRemaining"
        >
          未覆盖区段继续派工
        </button>
        <button class="btn ghost" type="button" data-testid="close-detail" @click="activeAssignment = null">
          收起
        </button>
      </div>
    </section>

    <section class="coverage-detail" data-testid="night-shift">
      <header class="detail-head">
        <h3>晚班回执领取</h3>
        <p class="page-desc">凭回执接手；原轮次仍开放时继续沿原轮次核销，否则需新开轮次。</p>
      </header>
      <table class="data-table">
        <thead>
          <tr><th>回执编号</th><th>委托</th><th>区段</th><th>轮次</th><th>核销号</th><th>操作</th></tr>
        </thead>
        <tbody>
          <tr v-for="receipt in receipts" :key="receipt.id" :data-testid="`receipt-${receipt.回执编号}`">
            <td>{{ receipt.回执编号 }}</td>
            <td>{{ receipt.委托编号 }}</td>
            <td>{{ receipt.区段 }}</td>
            <td>第 {{ receipt.轮次 }} 轮</td>
            <td>{{ receipt.实际核销号 }}</td>
            <td>
              <button
                class="link"
                type="button"
                :data-testid="`takeover-${receipt.回执编号}`"
                @click="takeover(receipt)"
              >
                凭回执接手
              </button>
            </td>
          </tr>
          <tr v-if="!receipts.length">
            <td colspan="6" class="empty-state">暂无覆盖回执</td>
          </tr>
        </tbody>
      </table>
    </section>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { coverageApi } from '@/domain/coverage'
import type { Assignment, Crew, Receipt, SegmentState } from '@/domain/coverage'

const assignments = ref<Assignment[]>([])
const crews = ref<Crew[]>([])
const receipts = ref<Receipt[]>([])
const activeCrew = ref('')
const patrolId = ref('4')
const activeAssignment = ref<Assignment | null>(null)
const errorMessage = ref('')
const noticeMessage = ref('')

const stats = computed(() => [
  { label: '覆盖委托', value: assignments.value.length },
  { label: '待认领', value: assignments.value.filter((item) => item.状态 === '待认领').length },
  { label: '已复查完成', value: assignments.value.filter((item) => item.复查完成).length },
])

function segmentClass(segment: SegmentState) {
  if (segment.验收状态 === '已验收') return 'segment-done'
  if (segment.通行状态 === '封闭') return 'segment-closed'
  if (segment.核销状态 === '已核销') return 'segment-written'
  return 'segment-open'
}

function canTouch(item: Assignment) {
  if (!activeCrew.value) return item.状态 !== '待认领'
  const crew = crews.value.find((row) => row.班组 === activeCrew.value)
  if (!crew) return false
  return crew.巡护范围.includes(item.调查区编号)
}

function currentCrew() {
  if (!activeCrew.value) throw new Error('请先选择当前班组')
  return activeCrew.value
}

async function reload() {
  errorMessage.value = ''
  try {
    const [list, crewList, receiptList] = await Promise.all([
      coverageApi.listAssignments(),
      coverageApi.listCrews(),
      coverageApi.listReceipts(),
    ])
    assignments.value = list.items
    crews.value = crewList.items
    receipts.value = receiptList.items
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '覆盖委托读取失败'
  }
}

async function run(task: () => Promise<void>) {
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    await task()
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

function claim(item: Assignment) {
  void run(async () => {
    const result = await coverageApi.claim(item.id, currentCrew())
    noticeMessage.value = result.message
  })
}

function openAssignment(item: Assignment) {
  activeAssignment.value = activeAssignment.value?.id === item.id ? null : item
}

function submitReceipt(segmentName: string) {
  if (!activeAssignment.value) return
  const assignment = activeAssignment.value
  void run(async () => {
    const result = await coverageApi.submitReceipt(assignment.id, segmentName, {
      班组: activeCrew.value || assignment.认领班组 || '',
      巡护记录id: Number(patrolId.value) || null,
      接手: false,
    })
    noticeMessage.value = result.message
    activeAssignment.value = result.assignment
  })
}

function accept(segmentName: string) {
  if (!activeAssignment.value) return
  const assignment = activeAssignment.value
  void run(async () => {
    const result = await coverageApi.acceptSegment(assignment.id, segmentName)
    noticeMessage.value = result.message
    activeAssignment.value = result.assignment
  })
}

function togglePassability(segmentName: string, passability: '可通行' | '封闭') {
  if (!activeAssignment.value) return
  const assignment = activeAssignment.value
  void run(async () => {
    const result = await coverageApi.setPassability(assignment.id, segmentName, passability)
    noticeMessage.value = result.message
    activeAssignment.value = result.assignment
  })
}

function dispatchRemaining() {
  if (!activeAssignment.value) return
  const assignment = activeAssignment.value
  void run(async () => {
    const result = await coverageApi.dispatchRemaining(assignment.id)
    noticeMessage.value = result.message
    activeAssignment.value = result.assignment
  })
}

function takeover(receipt: Receipt) {
  void run(async () => {
    const result = await coverageApi.takeover(receipt.id, currentCrew())
    noticeMessage.value = result.message
  })
}

onMounted(reload)
</script>

<style scoped>
.section-title { font-size: 14px; margin: 16px 0 8px; color: #334155; }
.shift-select { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: #64748b; }
.shift-select select { padding: 6px 8px; border: 1px solid #d8dee6; border-radius: 6px; }
.area-code { display: block; color: #64748b; font-size: 11px; }
.segment-chip { display: inline-block; margin: 2px 4px 2px 0; padding: 2px 8px; border-radius: 10px; font-size: 12px; border: 1px solid #d8dee6; }
.segment-open { background: #eff6ff; }
.segment-closed { background: #fef2f2; border-color: #fecaca; color: #b42318; }
.segment-written { background: #ecfdf3; border-color: #bbf7d0; }
.segment-done { background: #f1f5f9; }
.coverage-detail { background: #fff; border: 1px solid #d8dee6; border-radius: 8px; padding: 14px; margin: 14px 0; }
.detail-head { display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }
.segment-row { display: flex; justify-content: space-between; gap: 12px; padding: 10px 0; border-bottom: 1px solid #f1f5f9; }
.segment-row.closed { background: #fff7f7; }
.segment-row.done { opacity: 0.75; }
.segment-main { display: flex; gap: 12px; flex-wrap: wrap; font-size: 13px; align-items: center; }
.segment-state { color: #64748b; }
.notice-text { color: #067647; font-size: 13px; }
</style>
