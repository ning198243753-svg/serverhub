import { api } from './client'
import type {
  AdminKeyBatchCreate,
  AdminKeyCreate,
  AdminKeyItem,
  AdminKeyListParams,
  AdminKeyListResponse,
  AdminKeyLogsResponse,
  AdminKeyUpdate,
  AdminLoginCheckResponse,
  AdminLogListParams,
  AdminLogListResponse,
  BatchLoginCheckStartResponse,
  BatchLoginCheckStatusResponse,
  CheckStatusResponse,
  ProxyNodeItem,
  ProxyRefreshResponse,
  ProxyStatusResponse,
  AdminStats,
  ActivityConfig,
  CardKeyInfoResponse,
  LoginPageDiagnostic,
  PurchaseMode,
  CardKeyQueryRequest,
  HealthResponse,
  LoginStartResponse,
  LoginStatusResponse,
  Item,
  ItemCreate,
  PurchaseStartResponse,
  PurchaseStatusResponse,
  SeckillConfigResponse,
  SeckillValue,
} from './types'

export async function fetchHealth(): Promise<HealthResponse> {
  const res = await api.get<HealthResponse>('/health')
  return res.data
}

export async function fetchItems(): Promise<Item[]> {
  const res = await api.get<Item[]>('/items')
  return res.data
}

export async function createItem(payload: ItemCreate): Promise<Item> {
  const res = await api.post<Item>('/items', payload)
  return res.data
}

/**
 * 契约接口：根据卡密查询信息与二维码（POST JSON）
 */
export async function queryCardKey(
  params: CardKeyQueryRequest,
): Promise<CardKeyInfoResponse> {
  const res = await api.post<CardKeyInfoResponse>('/keys/query', params)
  return res.data
}

/**
 * 获取数据库初始卡密（用于首屏演示）
 */
export async function getFirstCardKey(): Promise<CardKeyInfoResponse> {
  const res = await api.get<CardKeyInfoResponse>('/keys/first')
  return res.data
}

/* ----------------------------- 管理后台 ----------------------------- */

export async function fetchAdminKeys(
  params: AdminKeyListParams,
): Promise<AdminKeyListResponse> {
  const res = await api.get<AdminKeyListResponse>('/admin/keys', { params })
  return res.data
}

export async function confirmOrderPaid(id: number): Promise<AdminKeyItem> {
  const res = await api.post<AdminKeyItem>(`/admin/keys/${id}/order/paid`)
  return res.data
}

export async function fetchActivity(): Promise<ActivityConfig> {
  const res = await api.get<ActivityConfig>('/admin/keys/activity')
  return res.data
}

export async function reloadActivity(mode?: PurchaseMode): Promise<ActivityConfig> {
  const res = await api.post<ActivityConfig>(
    '/admin/keys/activity/reload',
    mode ? { mode } : undefined,
  )
  return res.data
}

export async function checkActivity(cardKey?: string): Promise<Record<string, unknown>> {
  const res = await api.post<Record<string, unknown>>(
    '/admin/keys/activity/check',
    undefined,
    { params: cardKey ? { card_key: cardKey } : {}, timeout: 60000 },
  )
  return res.data
}

export async function diagnoseLoginPage(key?: string): Promise<LoginPageDiagnostic> {
  const res = await api.get<LoginPageDiagnostic>('/admin/checks/login-page', {
    params: key ? { key } : {},
    timeout: 120000,
  })
  return res.data
}

export async function fetchAdminStats(): Promise<AdminStats> {
  const res = await api.get<AdminStats>('/admin/keys/stats')
  return res.data
}

export async function createAdminKey(payload: AdminKeyCreate): Promise<AdminKeyItem> {
  const res = await api.post<AdminKeyItem>('/admin/keys', payload)
  return res.data
}

export async function batchCreateAdminKeys(
  payload: AdminKeyBatchCreate,
): Promise<AdminKeyItem[]> {
  const res = await api.post<AdminKeyItem[]>('/admin/keys/batch', payload)
  return res.data
}

export async function updateAdminKey(
  id: number,
  payload: AdminKeyUpdate,
): Promise<AdminKeyItem> {
  const res = await api.patch<AdminKeyItem>(`/admin/keys/${id}`, payload)
  return res.data
}

export async function deleteAdminKey(id: number): Promise<void> {
  await api.delete(`/admin/keys/${id}`)
}

export async function fetchAdminKeyLogs(id: number): Promise<AdminKeyLogsResponse> {
  const res = await api.get<AdminKeyLogsResponse>(`/admin/keys/${id}/logs`)
  return res.data
}

/**
 * 立即检测卡密登录态（后端会启动浏览器，耗时可能较长）
 */
export async function checkAdminLoginState(
  id: number,
): Promise<AdminLoginCheckResponse> {
  const res = await api.post<AdminLoginCheckResponse>(
    `/admin/keys/${id}/login/check`,
    undefined,
    { timeout: 120000 },
  )
  return res.data
}

/**
 * 启动卡密扫码登录，返回腾讯云登录二维码
 */
export async function startKeyLogin(key: string): Promise<LoginStartResponse> {
  // 后端需要启动浏览器并抓取登录二维码，耗时可能超过默认 10s
  const res = await api.post<LoginStartResponse>(
    `/keys/${encodeURIComponent(key)}/login/start`,
    undefined,
    { timeout: 120000 },
  )
  return res.data
}

/**
 * 查询扫码登录状态
 */
export async function getKeyLoginStatus(key: string): Promise<LoginStatusResponse> {
  const res = await api.get<LoginStatusResponse>(
    `/keys/${encodeURIComponent(key)}/login/status`,
  )
  return res.data
}

/**
 * 清除卡密登录态
 */
export async function resetKeyLogin(key: string): Promise<LoginStatusResponse> {
  const res = await api.post<LoginStatusResponse>(
    `/keys/${encodeURIComponent(key)}/login/reset`,
  )
  return res.data
}

/**
 * 修改卡密地域
 */
export async function updateKeyRegion(
  key: string,
  region: '北京' | '上海' | '广州',
): Promise<CardKeyInfoResponse> {
  const res = await api.patch<CardKeyInfoResponse>(
    `/keys/${encodeURIComponent(key)}/region`,
    { region },
  )
  return res.data
}

/**
 * 自助发起抢购：到点由后端自动开抢，先入队不占资源
 */
export async function startKeyPurchase(key: string): Promise<PurchaseStartResponse> {
  const res = await api.post<PurchaseStartResponse>(
    `/keys/${encodeURIComponent(key)}/purchase/start`,
    undefined,
    { timeout: 30000 },
  )
  return res.data
}

/**
 * 查询抢购任务状态与最近日志
 */
export async function getKeyPurchaseStatus(
  key: string,
): Promise<PurchaseStatusResponse> {
  const res = await api.get<PurchaseStatusResponse>(
    `/keys/${encodeURIComponent(key)}/purchase/status`,
  )
  return res.data
}

/**
 * 导出未使用卡密（txt，每行一张）
 */
export async function exportUnusedKeys(): Promise<{ blob: Blob; count: number }> {
  const res = await api.get<Blob>('/admin/keys/export-unused', {
    responseType: 'blob',
  })
  return {
    blob: res.data,
    count: Number(res.headers['x-unused-count'] ?? 0),
  }
}

/**
 * 启动批量检测所有待完成卡密的登录态
 */
export async function startBatchLoginCheck(): Promise<BatchLoginCheckStartResponse> {
  const res = await api.post<BatchLoginCheckStartResponse>(
    '/admin/checks/batch',
    undefined,
    { timeout: 30000 },
  )
  return res.data
}

/**
 * 查询批量检测进度
 */
export async function getBatchLoginCheckStatus(
  jobId?: string,
): Promise<BatchLoginCheckStatusResponse> {
  const res = await api.get<BatchLoginCheckStatusResponse>(
    '/admin/checks/batch/status',
    { params: jobId ? { job_id: jobId } : {}, timeout: 30000 },
  )
  return res.data
}

/**
 * 检测中心状态
 */
export async function fetchCheckStatus(): Promise<CheckStatusResponse> {
  const res = await api.get<CheckStatusResponse>('/admin/checks/status')
  return res.data
}

/**
 * 单卡检测登录态
 */
export async function checkSingleKey(key: string): Promise<AdminLoginCheckResponse> {
  const res = await api.post<AdminLoginCheckResponse>(
    '/admin/checks/single',
    { key },
    { timeout: 120000 },
  )
  return res.data
}

/**
 * 全局操作日志
 */
export async function fetchOperationLogs(
  params: AdminLogListParams,
): Promise<AdminLogListResponse> {
  const res = await api.get<AdminLogListResponse>('/admin/logs', { params })
  return res.data
}

/**
 * 代理池状态
 */
export async function fetchProxyStatus(): Promise<ProxyStatusResponse> {
  const res = await api.get<ProxyStatusResponse>('/admin/proxy/status')
  return res.data
}

/**
 * 刷新代理订阅与健康检测
 */
export async function refreshProxyPool(): Promise<ProxyRefreshResponse> {
  const res = await api.post<ProxyRefreshResponse>('/admin/proxy/refresh')
  return res.data
}

/**
 * 代理节点列表
 */
export async function fetchProxyNodes(): Promise<ProxyNodeItem[]> {
  const res = await api.get<ProxyNodeItem[]>('/admin/proxy/nodes')
  return res.data
}

/**
 * 抢购参数：读取当前值 + schema
 */
export async function fetchSeckillConfig(): Promise<SeckillConfigResponse> {
  const res = await api.get<SeckillConfigResponse>('/admin/seckill/config')
  return res.data
}

/**
 * 抢购参数：批量修改（只发变更的键；越界整批拒绝）
 */
export async function updateSeckillConfig(
  values: Record<string, SeckillValue>,
): Promise<SeckillConfigResponse> {
  const res = await api.patch<SeckillConfigResponse>('/admin/seckill/config', {
    values,
  })
  return res.data
}

/**
 * 抢购参数：恢复默认（默认保留抢购通道）
 */
export async function resetSeckillConfig(
  includePurchaseMode = false,
): Promise<SeckillConfigResponse> {
  const res = await api.post<SeckillConfigResponse>(
    `/admin/seckill/reset?include_purchase_mode=${includePurchaseMode ? 'true' : 'false'}`,
  )
  return res.data
}
