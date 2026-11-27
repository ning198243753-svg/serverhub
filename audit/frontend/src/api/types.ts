export interface HealthResponse {
  status: string
  app: string
  env: string
}

export interface Item {
  id: number
  name: string
  price: number
}

export interface ItemCreate {
  name: string
  price: number
}

export type KeyStatus = '未使用' | '已使用'

/**
 * 接口契约：卡密查询请求体
 */
export interface CardKeyQueryRequest {
  key: string
}

/**
 * 接口契约：卡密信息响应体
 * 包含卡密状态、二维码与 4 项业务字段；未使用卡密的业务字段为 null
 */
export interface CardKeyInfoResponse {
  key: string
  qr_code_image: string

  // 卡密状态：未使用 / 已使用
  key_status: KeyStatus

  // 1. 登录信息：1 (正常) / 0 (不正常)；未使用时为 null
  login_status: 1 | 0 | null

  // 2. 参与场次：格式为 "YYYY-MM-DD 10:00" 或 "YYYY-MM-DD 15:00"
  session_time: string | null

  // 3. 地域：北京 / 上海 / 广州
  region: '北京' | '上海' | '广州' | null

  // 4. 订单状态：待完成 / 失败 / 待支付 / 已支付
  order_status: '待完成' | '失败' | '待支付' | '已支付' | null

  // 待支付时的腾讯云订单/支付地址
  pay_url?: string | null

  // 上次失败原因（服务端拒绝下单的具体说明）
  fail_reason?: string | null
}

/* ----------------------------- 管理后台 ----------------------------- */

export type AdminRegion = '北京' | '上海' | '广州'
export type AdminOrderStatus = '待完成' | '失败' | '待支付' | '已支付'

export interface AdminKeyItem {
  id: number
  key: string
  key_status: KeyStatus
  login_status: 1 | 0 | null
  session_time: string | null
  region: AdminRegion | null
  order_status: AdminOrderStatus | null
  has_login_state?: boolean
  login_state_expires_at?: string | null
  login_checked_at?: string | null
  login_invalid_at?: string | null
  login_check_count?: number
  login_valid_seconds?: number | null
  proxy_node_id?: number | null
  proxy_slot?: number | null
  proxy_exit_ip?: string | null
  proxy_assigned_at?: string | null
  purchase_started_at?: string | null
  order_no?: string | null
  big_deal_no?: string | null
  order_created_at?: string | null
  order_paid_at?: string | null
  last_error?: string | null
  created_at: string
  updated_at?: string | null
}

export interface AdminKeyLogsResponse {
  key: string
  status: string
  message: string
  logs: string[]
  order_status: AdminOrderStatus | null
  order_no: string | null
  big_deal_no: string | null
  order_created_at: string | null
  order_paid_at: string | null
  last_error: string | null
  login_state_expires_at: string | null
  login_checked_at: string | null
  login_invalid_at: string | null
  login_check_count: number
  login_valid_seconds: number | null
  purchase_started_at: string | null
}

export interface AdminLoginCheckResponse {
  key: string | null
  valid: boolean | null
  message: string
  checked_at: string | null
  valid_for_seconds: number | null
  login_status: 1 | 0 | null
  login_state_expires_at: string | null
  login_check_count: number
}

export interface AdminKeyListResponse {
  total: number
  page: number
  page_size: number
  items: AdminKeyItem[]
}

export interface AdminStats {
  total: number
  key_unused: number
  key_used: number
  login_normal: number
  login_abnormal: number
  order_pending: number
  order_paying: number
  order_paid: number
  order_failed: number
  by_region: Record<string, number>
}

export interface AdminKeyCreate {
  key?: string | null
  key_status: KeyStatus
  login_status?: 1 | 0 | null
  session_time?: string | null
  region?: AdminRegion | null
  order_status?: AdminOrderStatus | null
}

export interface AdminKeyBatchCreate {
  count: number
  login_status?: 1 | 0 | null
  session_time?: string | null
  region?: AdminRegion | null
  order_status?: AdminOrderStatus | null
}

export interface AdminKeyUpdate {
  key_status?: KeyStatus
  login_status?: 1 | 0 | null
  session_time?: string | null
  region?: AdminRegion | null
  order_status?: AdminOrderStatus | null
}

export interface AdminKeyListParams {
  page?: number
  page_size?: number
  keyword?: string
  key_status?: string
  region?: string
  order_status?: string
  login_status?: number
}

export interface LoginStartResponse {
  key: string
  status: 'starting' | 'waiting_qr' | 'logged_in' | 'expired' | 'failed'
  qr_code_image: string | null
  expires_in: number
  message: string
}

export interface LoginStatusResponse {
  key: string
  status: 'idle' | 'starting' | 'waiting_qr' | 'logged_in' | 'expired' | 'failed'
  login_status: 1 | 0 | null
  qr_code_image: string | null
  message: string
}

export type PurchaseJobStatus = 'idle' | 'queued' | 'running' | 'success' | 'failed'

export interface PurchaseStartResponse {
  key: string
  status: Exclude<PurchaseJobStatus, 'idle'>
  message: string
  scheduled_for: string | null
}

export interface PurchaseStatusResponse {
  key: string
  status: PurchaseJobStatus
  message: string
  order_status: AdminOrderStatus | null
  order_no: string | null
  big_deal_no: string | null
  pay_url: string | null
  scheduled_for: string | null
  logs: string[]
}

export interface BatchLoginCheckItem {
  key: string
  valid: boolean | null
  message: string
  valid_for_seconds: number | null
  skipped: boolean
}

export interface BatchLoginCheckStartResponse {
  job_id: string
  status: string
  total: number
  message: string
}

export interface BatchLoginCheckStatusResponse {
  job_id: string | null
  status: 'idle' | 'queued' | 'running' | 'success' | 'failed'
  total: number
  checked: number
  valid_count: number
  invalid_count: number
  skipped_count: number
  error_count: number
  message: string
  started_at: string | null
  finished_at: string | null
  results: BatchLoginCheckItem[]
}

export interface CheckStatusResponse {
  login_check_enabled: boolean
  login_check_interval_seconds: number
  pending_total: number
  login_normal: number
  login_abnormal: number
  last_batch: BatchLoginCheckStatusResponse | null
}

export interface AdminLogItem {
  id: number
  level: string
  category: string
  action: string
  card_key: string | null
  message: string
  detail: string | null
  created_at: string
}

export interface AdminLogListResponse {
  total: number
  page: number
  page_size: number
  items: AdminLogItem[]
}

export interface AdminLogListParams {
  page?: number
  page_size?: number
  level?: string
  category?: string
  keyword?: string
  key?: string
}

export interface ProxySlotItem {
  index: number
  port: number
  node_id: number | null
  node_tag: string | null
  node_name: string
  exit_ip: string | null
}

export interface ProxyStatusResponse {
  enabled: boolean
  required: boolean
  refreshing: boolean
  last_refresh_at: string | null
  last_error: string | null
  active_nodes: number
  manager: {
    enabled?: boolean
    available?: boolean
    running?: boolean
    slots?: ProxySlotItem[]
    started_at?: number | null
    last_error?: string | null
  }
}

export interface ProxyRefreshResponse {
  started: boolean
  message: string
  status: ProxyStatusResponse
}

export interface ProxyNodeItem {
  id: number
  tag: string
  name: string
  scheme: string
  host: string
  port: number
  exit_ip: string | null
  country: string | null
  latency_ms: number | null
  success_count: number
  fail_count: number
  healthy: boolean
  last_checked_at: string | null
  last_error: string | null
}

export type PurchaseMode = 'browser' | 'http'

export interface ActivityConfig {
  name: string
  act_id: number
  activity_id: number
  type: string
  activity_url: string
  login_url: string
  do_goods_url: string
  check_available_url: string
  vip_info_url: string
  order_url: string
  goods_param: Record<string, unknown>
  source: string
  // 当前抢购通道（浏览器 / HTTP），后台可热切换
  purchase_mode: PurchaseMode
}

export interface LoginPageSelector {
  selector: string
  count: number
  visible: boolean
  width: number | null
  height: number | null
}

export interface LoginPageDiagnostic {
  page_url: string | null
  qr_found: boolean
  qr_image: string | null
  selectors: LoginPageSelector[]
}

/**
 * 抢购参数在线可调（/admin/seckill/config）
 */
export type SeckillTunableKind = 'int' | 'float' | 'bool' | 'str'

export interface SeckillTunableSchema {
  key: string
  kind: SeckillTunableKind
  group: string
  doc: string
  unit: string
  min: number | null
  max: number | null
  choices: string[] | null
}

export type SeckillValue = number | boolean | string

export interface SeckillConfigResponse {
  values: Record<string, SeckillValue>
  defaults: Record<string, SeckillValue>
  schema: SeckillTunableSchema[]
  source: Record<string, string>
  path: string
}
