/** 覆盖委托领域的前端类型与请求：与后端 app/services/coverage.py 的返回结构保持一致。 */

export type SegmentState = {
  名称: string
  通行状态: '可通行' | '封闭'
  备注?: string
  核销状态?: string
  验收状态?: string
  核销号?: string | null
  核销班组?: string | null
  巡护记录id?: number | null
  转派委托?: string | null
}

export type Assignment = {
  id: number
  委托编号: string
  委托类型: string
  调查档案: number
  调查区域: string
  调查区编号: string
  水源名称: string
  申请人: string
  轮次: number
  轮次状态: string
  状态: string
  认领班组: string | null
  巡护范围: string[]
  接班班组?: string | null
  保留整区复查名额: boolean
  整区复查名额: string
  派工区段快照: SegmentState[]
  区段: SegmentState[]
  已核销区段数: number
  已验收区段数: number
  未走到区段: string[]
  已转派区段: string[]
  复查完成: boolean
}

export type Crew = {
  班组: string
  巡护范围: string[]
  班次: string
  负责人: string
}

export type Receipt = {
  id: number
  回执编号: string
  委托id: number
  委托编号: string
  调查区编号: string
  区段: string
  轮次: number
  巡护记录id: number | null
  班组: string | null
  核销号: string
  实际核销号: string
  状态: string
  重复: boolean
  接班?: boolean
  接班班组?: string
}

export type AvailableItem = {
  委托编号: string
  调查区编号: string
  调查区域: string
  水源名称: string
  状态: string
  认领班组: string | null
  轮次: number
  轮次状态: string
  可领取: boolean
  可回执区段: string[]
  可沿原轮次核销: boolean
  说明: string
}

export type ApiResult<T = Record<string, unknown>> = {
  ok: boolean
  message: string
  [key: string]: unknown
} & T

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
  const payload = (await response.json()) as T & { detail?: string }
  if (!response.ok) {
    throw new Error(payload?.detail || `接口返回 ${response.status}`)
  }
  return payload
}

const jsonPost = (body: unknown): RequestInit => ({
  method: 'POST',
  body: JSON.stringify(body),
})

export const coverageApi = {
  listAssignments: (status?: string) =>
    call<{ items: Assignment[]; total: number }>(
      `/api/coverage/assignments${status ? `?status=${encodeURIComponent(status)}` : ''}`,
    ),
  listCrews: () => call<{ items: Crew[]; total: number }>('/api/coverage/crews'),
  listReceipts: () => call<{ items: Receipt[]; total: number }>('/api/coverage/receipts'),
  available: (crewName?: string, shift?: string) => {
    const params = new URLSearchParams()
    if (crewName) params.set('crew_name', crewName)
    if (shift) params.set('shift', shift)
    const suffix = params.toString() ? `?${params.toString()}` : ''
    return call<{ ok: boolean; shift: string; items: AvailableItem[]; total: number }>(
      `/api/coverage/available${suffix}`,
    )
  },
  claim: (id: number, crew: string) =>
    call<ApiResult<{ assignment: Assignment }>>(
      `/api/coverage/assignments/${id}/claim`,
      jsonPost({ 班组: crew }),
    ),
  submitReceipt: (
    id: number,
    segment: string,
    body: { 班组?: string; 巡护记录id?: number | null; 接手?: boolean; 回执编号?: string },
  ) =>
    call<ApiResult<{ duplicate: boolean; write_off: { 核销号: string }; receive: Receipt; assignment: Assignment }>>(
      `/api/coverage/assignments/${id}/segments/${encodeURIComponent(segment)}/receipts`,
      jsonPost(body),
    ),
  acceptSegment: (id: number, segment: string) =>
    call<ApiResult<{ assignment: Assignment }>>(
      `/api/coverage/assignments/${id}/segments/${encodeURIComponent(segment)}/accept`,
      jsonPost({}),
    ),
  setPassability: (id: number, segment: string, passability: '可通行' | '封闭') =>
    call<ApiResult<{ assignment: Assignment }>>(
      `/api/coverage/assignments/${id}/segments/${encodeURIComponent(segment)}/passability`,
      jsonPost({ 通行状态: passability }),
    ),
  dispatchRemaining: (id: number) =>
    call<ApiResult<{ assignment: Assignment; dispatched_segments: string[] }>>(
      `/api/coverage/assignments/${id}/dispatch-remaining`,
      jsonPost({}),
    ),
  reviewPatrol: (patrolId: number, assignmentRef: string, segments: string[]) =>
    call<ApiResult<{ assignment: Assignment; write_offs: { 核销号: string }[] }>>(
      `/api/coverage/patrols/${patrolId}/review`,
      jsonPost({ 委托编号: assignmentRef, 区段: segments }),
    ),
  takeover: (receiptId: number, crew: string, shift = '晚班') =>
    call<ApiResult<{ can_continue_round: boolean; 剩余可核销区段: string[] }>>(
      `/api/coverage/receipts/${receiptId}/takeover`,
      jsonPost({ 班组: crew, 班次: shift }),
    ),
  applyReview: (surveyId: number) =>
    call<ApiResult<{ assignment: Assignment }>>(
      `/api/coverage/surveys/${surveyId}/apply`,
      jsonPost({ 保留整区复查名额: true, 复用既有委托: true }),
    ),
  redraw: (surveyId: number, segments: string[]) =>
    call<ApiResult<{ existing_assignments: unknown[] }>>(
      `/api/coverage/surveys/${surveyId}/redraw`,
      jsonPost({ 区段: segments }),
    ),
}
