import axios from 'axios'

export const api = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || '/api/v1',
  timeout: 10000,
  headers: {
    'Content-Type': 'application/json',
  },
})

const ADMIN_TOKEN_KEY = 'admin_token'

api.interceptors.request.use((config) => {
  if (config.url?.includes('/admin/')) {
    const token = localStorage.getItem(ADMIN_TOKEN_KEY)
    if (token) {
      config.headers['X-Admin-Token'] = token
    }
  }
  return config
})

api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem(ADMIN_TOKEN_KEY)
      window.dispatchEvent(new CustomEvent('admin-token-required'))
    }
    // 后端校验失败时 detail 是对象（{message, problems}），直接拼进 Error 会变成
    // "[object Object]"。这里优先取 message 字段，再看 problems 的第一条。
    const detail = error.response?.data?.detail
    const problems = detail && typeof detail === 'object' ? detail.problems : null
    const firstProblem =
      problems && typeof problems === 'object' ? Object.values(problems)[0] : null
    const message =
      (typeof detail === 'string' ? detail : detail?.message) ||
      (typeof firstProblem === 'string' ? firstProblem : null) ||
      error.message ||
      '网络请求错误'
    return Promise.reject(new Error(message))
  },
)
