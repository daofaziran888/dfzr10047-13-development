/**
 * 批量重解析专用接口封装。
 * 与通用资源接口分开：离散段申请、逐批次确认、差异追加、并排对照都有专属动作。
 */
import { request } from './client'

export type SegmentInput = { start: number; end: number }

export type BatchDetail = {
  序号: number
  批次编号: string
  目标模板版本: string
  核定模板版本号: string
  采用表达式: string
  计算产物值: string
  明细状态: string
  已发布值: string
  确认时间: string
  触发原因: string[]
  触发记录数: number
}

export type SegmentView = {
  段编号: string
  批量单号: string
  段内序号: number
  起始序号: string
  截止序号: string
  目标模板版本: string
  核定模板版本号: string
  采用表达式: string
  核定批次: string
  受理状态: string
  暂停序号: string
  受另一版影响序号: string
  影响来源差异: string
  段结论: string
  status: string
  批次明细: BatchDetail[]
  已确认批次数: number
  待续做批次数: number
}

export type BatchReparseOrder = {
  批量单号: string
  申请来源: string
  差异编号: string
  重解析原因: string
  目标模板版本: string
  核定模板版本号: string
  覆盖策略: string
  段数: string
  批次总数: string
  间隔批次: string
  间隔批次列表: string[]
  创建时间: string
  单结论: string
  status: string
  段明细: SegmentView[]
}

export type BatchReparseResult<T> = {
  ok: boolean
  message: string
  data: T
}

const BASE = '/api/batch-reparse'

async function call<T>(path: string, init?: RequestInit): Promise<BatchReparseResult<T>> {
  const response = await request(`${BASE}${path}`, init)
  if (!response.ok) throw new Error(`接口返回 ${response.status}`)
  return (await response.json()) as BatchReparseResult<T>
}

function post<T>(path: string, body: unknown): Promise<BatchReparseResult<T>> {
  return call<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

export function fetchCatalog() {
  return call<{ items: Record<string, string>[] }>('/catalog')
}

export function previewApplication(payload: {
  reason: string
  target_version: string
  coverage_strategy: string
  segments: SegmentInput[]
}) {
  return post<Record<string, unknown>>('/preview', payload)
}

export function submitApplication(payload: {
  reason: string
  target_version: string
  coverage_strategy: string
  segments: SegmentInput[]
  order_no?: string
}) {
  return post<BatchReparseOrder>('/orders', payload)
}

export function fetchOrders() {
  return call<{ items: BatchReparseOrder[] }>('/orders')
}

export function fetchOrder(orderNo: string) {
  return call<BatchReparseOrder>(`/orders/${orderNo}`)
}

export function claimSegment(segmentId: string) {
  return post<BatchReparseOrder>(`/segments/${segmentId}/claim`, {})
}

export function pauseSegment(segmentId: string, seq: number) {
  return post<BatchReparseOrder>(`/segments/${segmentId}/pause`, { seq })
}

export function resumeSegment(segmentId: string, seq: number) {
  return post<BatchReparseOrder>(`/segments/${segmentId}/resume`, { seq })
}

export function confirmSegment(
  segmentId: string,
  seq: number,
  options: { deliver_ok?: boolean; note?: string } = {},
) {
  return post<BatchReparseOrder>(`/segments/${segmentId}/confirm`, {
    seq,
    deliver_ok: options.deliver_ok ?? true,
    note: options.note ?? '',
  })
}

export function interruptOrder(orderNo: string, note: string) {
  return post<BatchReparseOrder>(`/orders/${orderNo}/interrupt`, { note })
}

export function resumeOrder(orderNo: string) {
  return post<BatchReparseOrder>(`/orders/${orderNo}/resume`, {})
}

export function applyTemplateDiff(payload: {
  diff_no: string
  old_version: string
  new_version: string
  affected_seqs: number[]
  reason?: string
  coverage_strategy?: string
}) {
  return post<BatchReparseOrder>('/diffs/apply', payload)
}

export function fetchDiffLedger() {
  return call<{ items: Record<string, string>[] }>('/diffs/ledger')
}

export function compareOrders(orderNos: string[]) {
  return post<Record<string, unknown>>('/compare', { order_nos: orderNos })
}

export function fetchTriggers(seq?: number) {
  const query = seq === undefined ? '' : `?seq=${seq}`
  return call<{ items: Record<string, string>[] }>(`/triggers${query}`)
}

export function fetchBatchHistory(seq: number) {
  return call<{ items: Record<string, string>[] }>(`/batches/${seq}/history`)
}
