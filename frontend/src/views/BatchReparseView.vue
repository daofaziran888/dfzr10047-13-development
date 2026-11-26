<template>
  <section class="page batch-reparse" data-module="batch_reparse">
    <header class="page-head">
      <div>
        <h2>批量重解析编排</h2>
        <p class="page-desc">
          一次申请可携带多个互相离散的重解析段，服务端逐段核定模板版本、表达式与受影响批次；
          中间未受影响批次保留原送达，禁止擦除间隔并成一个大跨度。
        </p>
      </div>
      <div class="page-actions">
        <button class="btn" type="button" data-testid="refresh" @click="reloadAll">刷新</button>
      </div>
    </header>

    <div class="stat-row">
      <article class="stat-card">
        <span class="stat-label">批量单</span>
        <strong class="stat-value">{{ orders.length }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">离散段总数</span>
        <strong class="stat-value">{{ totalSegments }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">已确认段</span>
        <strong class="stat-value">{{ confirmedSegments }}</strong>
      </article>
      <article class="stat-card">
        <span class="stat-label">受另一版影响段</span>
        <strong class="stat-value">{{ blockedSegments }}</strong>
      </article>
    </div>

    <p v-if="message" class="banner" :class="messageKind" data-testid="banner">{{ message }}</p>

    <!-- 逐段编辑申请表单 -->
    <form class="panel" data-testid="apply-form" @submit.prevent="onSubmit">
      <h3>批量重解析申请（可逐段编辑）</h3>
      <div class="form-grid">
        <label>
          <span>重解析原因</span>
          <input v-model="form.reason" data-testid="reason" placeholder="如：v2 模板差异重解析" required />
        </label>
        <label>
          <span>目标模板版本</span>
          <select v-model="form.target_version" data-testid="target-version">
            <option value="v2">v2（核定 v2.1.0）</option>
            <option value="v3">v3（核定 v3.0.0）</option>
          </select>
        </label>
        <label>
          <span>覆盖策略</span>
          <select v-model="form.coverage_strategy" data-testid="strategy">
            <option>旧投递保留</option>
            <option>被新记录替代</option>
          </select>
        </label>
      </div>

      <div class="segment-editor">
        <div class="segment-editor-head">
          <strong>重解析段（离散区间逐段编辑）</strong>
          <button class="btn" type="button" data-testid="add-segment" @click="addSegment">
            添加一段
          </button>
        </div>
        <div
          v-for="(segment, index) in form.segments"
          :key="index"
          class="segment-row"
          :data-testid="`segment-row-${index}`"
        >
          <span class="segment-index">第 {{ index + 1 }} 段</span>
          <label>
            起始序号
            <input v-model.number="segment.start" type="number" min="1" max="20" required />
          </label>
          <label>
            截止序号
            <input v-model.number="segment.end" type="number" min="1" max="20" required />
          </label>
          <button
            class="link danger"
            type="button"
            :data-testid="`remove-segment-${index}`"
            :disabled="form.segments.length <= 1"
            @click="removeSegment(index)"
          >
            删除该段
          </button>
        </div>
        <p class="hint">
          两段之间的批次不并入重解析、保留原送达；重叠区间会被服务端拒绝，相邻段也不会被自动合并。
        </p>
      </div>

      <div class="page-actions">
        <button class="btn" type="button" data-testid="preview" @click="onPreview">服务端核定预览</button>
        <button class="btn primary" type="submit" data-testid="submit">提交批量申请</button>
      </div>
    </form>

    <!-- 核定预览 -->
    <div v-if="preview" class="panel" data-testid="preview-panel">
      <h3>服务端核定预览</h3>
      <p class="hint">{{ previewMessage }}</p>
      <table class="data-table">
        <thead>
          <tr>
            <th>段</th><th>区间</th><th>核定模板版本</th><th>采用表达式</th><th>核定批次与预计产物</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="seg in previewSegments" :key="seg['段序号']">
            <td>第 {{ seg['段序号'] }} 段</td>
            <td>[{{ seg['起始序号'] }}, {{ seg['截止序号'] }}]</td>
            <td>{{ seg['目标模板版本'] }} / {{ seg['核定模板版本号'] }}</td>
            <td><code>{{ seg['采用表达式'] }}</code></td>
            <td>
              <span v-for="b in seg['核定批次']" :key="b['序号']" class="batch-chip">
                {{ b['批次编号'] }} → {{ b['预计产物值'] }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-if="previewGap.length" class="gap-line" data-testid="preview-gap">
        间隔批次（保留原送达，不并入重解析）：
        <span v-for="g in previewGap" :key="g['序号']" class="gap-chip">
          {{ g['批次编号'] }}(原值 {{ g['原送达值'] }})
        </span>
      </p>
    </div>

    <!-- 迟到模板差异追加 -->
    <form class="panel" data-testid="diff-form" @submit.prevent="onApplyDiff">
      <h3>模板差异追加申请</h3>
      <p class="hint">
        迟到差异的每个受影响序号各建一个独立离散段，原单中同序号未完段会被标记为“受另一版影响”，
        两份触发原因与表达式都会留痕。
      </p>
      <div class="form-grid">
        <label><span>差异编号</span><input v-model="diff.diff_no" data-testid="diff-no" required /></label>
        <label><span>旧模板版本</span><input v-model="diff.old_version" data-testid="diff-old" placeholder="v2" required /></label>
        <label><span>新模板版本</span>
          <select v-model="diff.new_version" data-testid="diff-new">
            <option value="v2">v2</option>
            <option value="v3">v3</option>
          </select>
        </label>
        <label>
          <span>受影响序号（逗号分隔）</span>
          <input v-model="diff.affected_text" data-testid="diff-seqs" placeholder="如：12, 20" required />
        </label>
      </div>
      <div class="page-actions">
        <button class="btn primary" type="submit" data-testid="apply-diff">应用差异并追加申请</button>
      </div>
    </form>

    <!-- 批量单列表 -->
    <div class="panel" data-testid="orders-panel">
      <h3>批量重解析单（原单与追加单并排留存）</h3>
      <table class="data-table">
        <thead>
          <tr>
            <th>批量单号</th><th>来源</th><th>目标版本</th><th>核定版本号</th>
            <th>段数</th><th>批次总数</th><th>间隔批次</th><th>状态</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="order in orders" :key="order['批量单号']" :data-status="order.status">
            <td>{{ order['批量单号'] }}</td>
            <td>{{ order['申请来源'] }}<span v-if="order['差异编号']"> / {{ order['差异编号'] }}</span></td>
            <td>{{ order['目标模板版本'] }}</td>
            <td>{{ order['核定模板版本号'] }}</td>
            <td>{{ order['段数'] }}</td>
            <td>{{ order['批次总数'] }}</td>
            <td>{{ order['间隔批次列表'].join('、') || '—' }}</td>
            <td><span class="status-tag">{{ order.status }}</span></td>
            <td class="row-actions">
              <button class="link" type="button" :data-testid="`toggle-${order['批量单号']}`" @click="toggle(order['批量单号'])">
                {{ expanded === order['批量单号'] ? '收起' : '查看段' }}
              </button>
              <button class="link" type="button" @click="onInterrupt(order['批量单号'])">中断</button>
              <button class="link" type="button" @click="onResume(order['批量单号'])">恢复</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 单据详情：逐段与逐批次 -->
    <div v-if="activeOrder" class="panel" data-testid="order-detail">
      <h3>单据 {{ activeOrder['批量单号'] }} · 逐段明细</h3>
      <p class="hint">{{ activeOrder['单结论'] || '段可独立领办、暂停、确认，中断后可恢复续做。' }}</p>
      <div v-for="segment in activeOrder['段明细']" :key="segment['段编号']" class="segment-block" :data-status="segment.status">
        <div class="segment-block-head">
          <strong>{{ segment['段编号'] }}</strong>
          <span class="status-tag">{{ segment.status }}</span>
          <span class="muted">区间 [{{ segment['起始序号'] }}, {{ segment['截止序号'] }}] · {{ segment['目标模板版本'] }}（{{ segment['核定模板版本号'] }}）</span>
          <div class="row-actions">
            <button class="link" type="button" :disabled="segment.status === '受另一版影响'" @click="onClaim(segment['段编号'])">领办续做</button>
          </div>
        </div>
        <p class="expr-line">实际采用表达式：<code>{{ segment['采用表达式'] }}</code></p>
        <p v-if="segment['段结论']" class="hint">{{ segment['段结论'] }}</p>
        <table class="data-table inner">
          <thead>
            <tr><th>序号</th><th>批次</th><th>计算产物</th><th>已发布值</th><th>状态</th><th>触发原因</th><th>动作</th></tr>
          </thead>
          <tbody>
            <tr v-for="detail in segment['批次明细']" :key="detail['序号']" :data-status="detail['明细状态']">
              <td>{{ detail['序号'] }}</td>
              <td>{{ detail['批次编号'] }}</td>
              <td>{{ detail['计算产物值'] }}</td>
              <td>{{ detail['已发布值'] || '—' }}</td>
              <td><span class="status-tag">{{ detail['明细状态'] }}</span></td>
              <td class="reasons">
                <span v-for="(reason, i) in detail['触发原因']" :key="i" class="reason-chip">{{ reason }}</span>
              </td>
              <td class="row-actions">
                <button class="link" type="button" @click="onPause(segment['段编号'], detail['序号'])">暂停出件</button>
                <button class="link" type="button" @click="onResumeOutput(segment['段编号'], detail['序号'])">恢复出件</button>
                <button class="link" type="button" :disabled="detail['明细状态'] === '受另一版影响'" @click="onConfirm(segment['段编号'], detail['序号'])">确认</button>
                <button class="link danger" type="button" @click="onConfirmFail(segment['段编号'], detail['序号'])">登记失败</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 并排对照 -->
    <div class="panel" data-testid="compare-panel">
      <h3>并排核对（原单 vs 差异追加单）</h3>
      <div class="compare-controls">
        <label v-for="order in orders" :key="order['批量单号']" class="compare-check">
          <input type="checkbox" :value="order['批量单号']" v-model="compareSelection" />
          {{ order['批量单号'] }}（{{ order['目标模板版本'] }}）
        </label>
        <button class="btn primary" type="button" data-testid="compare" :disabled="compareSelection.length < 2" @click="onCompare">
          并排对照
        </button>
      </div>

      <div v-if="compareResult">
        <table class="data-table">
          <thead>
            <tr>
              <th>序号</th><th>批次</th><th>原送达值</th>
              <th v-for="v in compareVersions" :key="v">{{ v }} 产物 / 状态 / 已发布</th>
              <th>实际发布版本</th><th>实际发布值</th><th>原送达</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in compareResult['批次对照']" :key="row['序号']" :data-testid="`compare-row-${row['序号']}`">
              <td>{{ row['序号'] }}</td>
              <td>{{ row['批次编号'] }}</td>
              <td>{{ row['原送达值'] }}</td>
              <td v-for="v in compareVersions" :key="v">
                <template v-if="row['各版本情况'][v]">
                  {{ row['各版本情况'][v]['计算产物值'] }} /
                  {{ row['各版本情况'][v]['明细状态'] }} /
                  {{ row['各版本情况'][v]['已发布值'] || '未发布' }}
                </template>
                <template v-else>—</template>
              </td>
              <td>{{ row['实际发布版本'] || '—' }}</td>
              <td>{{ row['实际发布值'] || '—' }}</td>
              <td>{{ row['是否保留原送达'] }}</td>
            </tr>
          </tbody>
        </table>
        <p v-if="compareResult['间隔批次'].length" class="gap-line">
          中间未受影响批次（仍用原送达）：
          <span v-for="g in compareResult['间隔批次']" :key="g['序号']" class="gap-chip">
            {{ g['批次编号'] }}({{ g['说明'] }}, 原值 {{ g['原送达值'] }})
          </span>
        </p>
      </div>
    </div>

    <!-- 差异台账 -->
    <div class="panel" data-testid="ledger-panel">
      <h3>模板差异台账（实际处理版本与完成结论同步）</h3>
      <table class="data-table">
        <thead>
          <tr>
            <th>差异编号</th><th>版本变化</th><th>实际处理版本</th><th>受影响批次</th>
            <th>已确认批次</th><th>状态</th><th>完成结论</th><th>同步时间</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in ledger" :key="row['差异编号']">
            <td>{{ row['差异编号'] }}</td>
            <td>{{ row['旧模板版本'] }} → {{ row['新模板版本'] }}</td>
            <td>{{ row['实际处理版本'] || row['核定模板版本号'] }}</td>
            <td>{{ row['实际受影响批次'] }}</td>
            <td>{{ row['已确认批次'] || '—' }}</td>
            <td><span class="status-tag">{{ row.status }}</span></td>
            <td>{{ row['完成结论'] }}</td>
            <td>{{ row['同步时间'] }}</td>
          </tr>
          <tr v-if="!ledger.length"><td colspan="8" class="empty-state">暂无差异台账</td></tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  applyTemplateDiff,
  claimSegment,
  compareOrders,
  confirmSegment,
  fetchDiffLedger,
  fetchOrders,
  interruptOrder,
  pauseSegment,
  previewApplication,
  resumeOrder,
  resumeSegment,
  submitApplication,
  type BatchReparseOrder,
  type SegmentInput,
} from '@/api/batch-reparse'

type PreviewData = {
  段: {
    段序号: number
    起始序号: number
    截止序号: number
    目标模板版本: string
    核定模板版本号: string
    采用表达式: string
    核定批次: { 序号: number; 批次编号: string; 原送达值: string; 预计产物值: string }[]
  }[]
  间隔批次: { 序号: number; 批次编号: string; 原送达值: string }[]
}

type CompareData = {
  批次对照: {
    序号: number
    批次编号: string
    原送达值: string
    各版本情况: Record<string, { 计算产物值: string; 明细状态: string; 已发布值: string }>
    实际发布版本: string
    实际发布值: string
    是否保留原送达: string
  }[]
  间隔批次: { 序号: number; 批次编号: string; 原送达值: string; 说明: string }[]
}

const orders = ref<BatchReparseOrder[]>([])
const ledger = ref<Record<string, string>[]>([])
const expanded = ref('')
const message = ref('')
const messageKind = ref('ok')
const preview = ref<PreviewData | null>(null)
const previewMessage = ref('')
const compareResult = ref<CompareData | null>(null)
const compareSelection = ref<string[]>([])

const form = ref({
  reason: '',
  target_version: 'v2',
  coverage_strategy: '旧投递保留',
  segments: [{ start: 10, end: 12 }, { start: 17, end: 18 }] as SegmentInput[],
})

const diff = ref({
  diff_no: '',
  old_version: 'v2',
  new_version: 'v3',
  affected_text: '12, 20',
})

const totalSegments = computed(() => orders.value.reduce((sum, o) => sum + o['段明细'].length, 0))
const confirmedSegments = computed(() =>
  orders.value.reduce(
    (sum, o) => sum + o['段明细'].filter((s) => s.status === '已确认').length, 0))
const blockedSegments = computed(() =>
  orders.value.reduce(
    (sum, o) => sum + o['段明细'].filter((s) => s.status === '受另一版影响').length, 0))

const previewSegments = computed(() => preview.value?.['段'] ?? [])
const previewGap = computed(() => preview.value?.['间隔批次'] ?? [])
const activeOrder = computed(() => orders.value.find((o) => o['批量单号'] === expanded.value) ?? null)
const compareVersions = computed(() => {
  const versions = new Set<string>()
  for (const row of compareResult.value?.['批次对照'] ?? []) {
    Object.keys(row['各版本情况']).forEach((v) => versions.add(v))
  }
  return [...versions]
})

function notify(text: string, kind: 'ok' | 'error' = 'ok') {
  message.value = text
  messageKind.value = kind
}

async function reloadAll() {
  try {
    const orderPayload = await fetchOrders()
    orders.value = orderPayload.data.items
    const ledgerPayload = await fetchDiffLedger()
    ledger.value = ledgerPayload.data.items
    if (expanded.value) {
      const fresh = orders.value.find((o) => o['批量单号'] === expanded.value)
      expanded.value = fresh ? expanded.value : ''
    }
  } catch (error) {
    notify(error instanceof Error ? error.message : '批量重解析数据读取失败', 'error')
  }
}

function addSegment() {
  form.value.segments.push({ start: 1, end: 1 })
}

function removeSegment(index: number) {
  form.value.segments.splice(index, 1)
}

async function onPreview() {
  try {
    const result = await previewApplication({
      reason: form.value.reason,
      target_version: form.value.target_version,
      coverage_strategy: form.value.coverage_strategy,
      segments: form.value.segments,
    })
    if (!result.ok) return notify(result.message, 'error')
    preview.value = result.data as PreviewData
    previewMessage.value = result.message
    notify(result.message)
  } catch (error) {
    notify(error instanceof Error ? error.message : '核定预览失败', 'error')
  }
}

async function onSubmit() {
  try {
    const result = await submitApplication({
      reason: form.value.reason,
      target_version: form.value.target_version,
      coverage_strategy: form.value.coverage_strategy,
      segments: form.value.segments,
    })
    if (!result.ok) return notify(result.message, 'error')
    notify(result.message)
    expanded.value = result.data['批量单号']
    await reloadAll()
  } catch (error) {
    notify(error instanceof Error ? error.message : '批量申请提交失败', 'error')
  }
}

function parseSeqList(text: string): number[] {
  return text
    .split(/[,，]/)
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part) => Number(part))
    .filter((num) => Number.isInteger(num) && num > 0)
}

async function onApplyDiff() {
  const affected_seqs = parseSeqList(diff.value.affected_text)
  if (!affected_seqs.length) return notify('差异受影响序号无效', 'error')
  try {
    const result = await applyTemplateDiff({
      diff_no: diff.value.diff_no,
      old_version: diff.value.old_version,
      new_version: diff.value.new_version,
      affected_seqs,
    })
    if (!result.ok) return notify(result.message, 'error')
    notify(result.message)
    expanded.value = result.data['批量单号']
    await reloadAll()
  } catch (error) {
    notify(error instanceof Error ? error.message : '差异追加失败', 'error')
  }
}

function toggle(orderNo: string) {
  expanded.value = expanded.value === orderNo ? '' : orderNo
  compareResult.value = null
}

async function runAction(
  fn: () => Promise<{ ok: boolean; message: string }>,
  fallbackError: string,
) {
  try {
    const result = await fn()
    notify(result.message, result.ok ? 'ok' : 'error')
    await reloadAll()
  } catch (error) {
    notify(error instanceof Error ? error.message : fallbackError, 'error')
  }
}

function onClaim(segmentId: string) {
  return runAction(() => claimSegment(segmentId), '领办失败')
}
function onPause(segmentId: string, seq: number) {
  return runAction(() => pauseSegment(segmentId, seq), '暂停失败')
}
function onResumeOutput(segmentId: string, seq: number) {
  return runAction(() => resumeSegment(segmentId, seq), '恢复出件失败')
}
function onConfirm(segmentId: string, seq: number) {
  return runAction(() => confirmSegment(segmentId, seq), '确认失败')
}
function onConfirmFail(segmentId: string, seq: number) {
  return runAction(
    () => confirmSegment(segmentId, seq, { deliver_ok: false, note: '页面登记出件失败，待续做' }),
    '登记失败失败',
  )
}
function onInterrupt(orderNo: string) {
  return runAction(() => interruptOrder(orderNo, '页面手动中断，保留未完段现场'), '中断失败')
}
function onResume(orderNo: string) {
  return runAction(() => resumeOrder(orderNo), '恢复失败')
}

async function onCompare() {
  try {
    const result = await compareOrders(compareSelection.value)
    if (!result.ok) return notify(result.message, 'error')
    compareResult.value = result.data as CompareData
    notify(result.message)
  } catch (error) {
    notify(error instanceof Error ? error.message : '并排对照失败', 'error')
  }
}

onMounted(reloadAll)
</script>
