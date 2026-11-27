<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { RouterLink, RouterView } from 'vue-router'

// 管理后台不应被搜索引擎收录
let robotsMeta: HTMLMetaElement | null = null

const adminToken = ref(localStorage.getItem('admin_token') ?? '')
const tokenSaved = ref(false)
let tokenTimer: number | undefined

function saveAdminToken() {
  const value = adminToken.value.trim()
  if (value) {
    localStorage.setItem('admin_token', value)
  } else {
    localStorage.removeItem('admin_token')
  }
  tokenSaved.value = true
  window.clearTimeout(tokenTimer)
  tokenTimer = window.setTimeout(() => (tokenSaved.value = false), 1600)
}

function onTokenRequired() {
  adminToken.value = ''
}

onMounted(() => {
  robotsMeta = document.createElement('meta')
  robotsMeta.name = 'robots'
  robotsMeta.content = 'noindex,nofollow'
  document.head.appendChild(robotsMeta)
  window.addEventListener('admin-token-required', onTokenRequired)
})

onUnmounted(() => {
  if (robotsMeta) robotsMeta.remove()
  window.removeEventListener('admin-token-required', onTokenRequired)
  window.clearTimeout(tokenTimer)
})
</script>

<template>
  <div class="admin-shell">
    <!-- 顶部导航栏 -->
    <header class="admin-topbar">
      <div class="topbar-left">
        <div class="brand-logo">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 2L2 7l10 5 10-5-10-5zM2 17l10 5 10-5M2 12l10 5 10-5"/>
          </svg>
        </div>
        <div class="brand-text">
          <span class="brand-title">ServerHub</span>
          <span class="admin-badge">管理后台</span>
        </div>
      </div>

      <div class="topbar-right">
        <div class="admin-token">
          <input
            v-model="adminToken"
            type="password"
            class="admin-token-input"
            placeholder="管理口令"
            autocomplete="off"
            @keyup.enter="saveAdminToken"
          />
          <button class="admin-token-save" type="button" @click="saveAdminToken">
            {{ tokenSaved ? '已保存' : '保存' }}
          </button>
        </div>
        <RouterLink to="/" class="front-link">前台首页 ↗</RouterLink>
        <div class="admin-user">
          <span class="avatar">A</span>
          <span class="username">admin</span>
        </div>
      </div>
    </header>

    <div class="admin-body">
      <!-- 左侧边栏 -->
      <aside class="admin-sidebar">
        <div class="sidebar-section">
          <span class="sidebar-label">管理</span>
          <RouterLink to="/admin/dashboard" class="sidebar-item">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <rect x="3" y="3" width="7" height="9" rx="1.5"/>
              <rect x="14" y="3" width="7" height="5" rx="1.5"/>
              <rect x="14" y="12" width="7" height="9" rx="1.5"/>
              <rect x="3" y="16" width="7" height="5" rx="1.5"/>
            </svg>
            <span>数据概览</span>
          </RouterLink>
          <RouterLink to="/admin/keys" class="sidebar-item">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <rect x="3" y="5" width="18" height="14" rx="2"/>
              <path d="M3 10h18"/>
              <path d="M7 15h4"/>
            </svg>
            <span>卡密管理</span>
          </RouterLink>
          <RouterLink to="/admin/checks" class="sidebar-item">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>
              <path d="M9 12l2 2 4-4"/>
            </svg>
            <span>检测中心</span>
          </RouterLink>
          <RouterLink to="/admin/proxy" class="sidebar-item">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="12" cy="12" r="9"/>
              <path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/>
            </svg>
            <span>代理池</span>
          </RouterLink>
          <RouterLink to="/admin/seckill" class="sidebar-item">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3"/>
              <path d="M1 14h6M9 8h6M17 16h6"/>
            </svg>
            <span>抢购参数</span>
          </RouterLink>
          <RouterLink to="/admin/logs" class="sidebar-item">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
              <path d="M14 2v6h6"/>
              <path d="M8 13h8M8 17h5"/>
            </svg>
            <span>操作日志</span>
          </RouterLink>
        </div>

        <div class="sidebar-foot">
          <span class="dot"></span>
          <span>服务运行中</span>
        </div>
      </aside>

      <!-- 内容区 -->
      <main class="admin-main">
        <RouterView />
      </main>
    </div>
  </div>
</template>

<style scoped>
.admin-shell {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

/* 顶部栏 */
.admin-topbar {
  position: sticky;
  top: 0;
  z-index: 50;
  height: 60px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 1.5rem;
  background: rgba(255, 255, 255, 0.78);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border-bottom: 1px solid var(--color-border);
}

@media (prefers-color-scheme: dark) {
  .admin-topbar {
    background: rgba(24, 24, 28, 0.78);
  }
}

.topbar-left {
  display: flex;
  align-items: center;
  gap: 0.7rem;
}

.brand-logo {
  width: 34px;
  height: 34px;
  border-radius: 9px;
  background: linear-gradient(135deg, #6366f1 0%, #4f46e5 100%);
  color: #fff;
  display: flex;
  align-items: center;
  justify-content: center;
  box-shadow: 0 4px 12px rgba(79, 70, 229, 0.3);
}

.brand-text {
  display: flex;
  align-items: center;
  gap: 0.45rem;
}

.brand-title {
  font-size: 1.05rem;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--color-heading);
}

.admin-badge {
  font-size: 0.65rem;
  font-weight: 700;
  padding: 0.12rem 0.4rem;
  border-radius: 4px;
  background: rgba(99, 102, 241, 0.12);
  color: #4f46e5;
}

.topbar-right {
  display: flex;
  align-items: center;
  gap: 1rem;
}

.admin-token {
  display: flex;
  align-items: center;
  gap: 0.35rem;
}

.admin-token-input {
  width: 110px;
  height: 28px;
  padding: 0 0.5rem;
  border-radius: 6px;
  border: 1px solid var(--color-border);
  background: var(--color-background-soft);
  color: var(--color-heading);
  font-size: 0.75rem;
  outline: none;
}

.admin-token-input:focus {
  border-color: rgba(99, 102, 241, 0.6);
}

.admin-token-save {
  height: 28px;
  padding: 0 0.55rem;
  border: none;
  border-radius: 6px;
  background: rgba(99, 102, 241, 0.12);
  color: #4f46e5;
  font-size: 0.72rem;
  font-weight: 600;
  cursor: pointer;
}

.admin-token-save:hover {
  background: rgba(99, 102, 241, 0.2);
}

.front-link {
  font-size: 0.78rem;
  font-weight: 500;
  color: var(--color-text);
  opacity: 0.65;
  transition: opacity 0.2s ease;
}

.front-link:hover {
  opacity: 1;
  color: #4f46e5;
}

.admin-user {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  padding-left: 1rem;
  border-left: 1px solid var(--color-border);
}

.avatar {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  background: linear-gradient(135deg, #6366f1 0%, #4338ca 100%);
  color: #fff;
  font-size: 0.78rem;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
}

.username {
  font-size: 0.82rem;
  font-weight: 600;
  color: var(--color-heading);
}

/* 主体 */
.admin-body {
  flex: 1;
  display: flex;
  align-items: stretch;
}

/* 侧边栏 */
.admin-sidebar {
  width: 220px;
  flex-shrink: 0;
  padding: 1.25rem 0.85rem;
  border-right: 1px solid var(--color-border);
  background: rgba(255, 255, 255, 0.45);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  position: sticky;
  top: 60px;
  height: calc(100vh - 60px);
}

@media (prefers-color-scheme: dark) {
  .admin-sidebar {
    background: rgba(24, 24, 28, 0.45);
  }
}

.sidebar-section {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
}

.sidebar-label {
  font-size: 0.68rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--color-text);
  opacity: 0.45;
  padding: 0.35rem 0.7rem 0.5rem;
}

.sidebar-item {
  display: flex;
  align-items: center;
  gap: 0.65rem;
  padding: 0.55rem 0.7rem;
  border-radius: 9px;
  font-size: 0.86rem;
  font-weight: 500;
  color: var(--color-text);
  opacity: 0.75;
  transition: all 0.18s ease;
}

.sidebar-item:hover {
  opacity: 1;
  background: rgba(99, 102, 241, 0.07);
  color: #4f46e5;
}

.sidebar-item.router-link-active {
  opacity: 1;
  background: rgba(99, 102, 241, 0.12);
  color: #4f46e5;
  font-weight: 600;
}

.sidebar-foot {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  padding: 0.6rem 0.7rem;
  font-size: 0.72rem;
  color: var(--color-text);
  opacity: 0.55;
}

.dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #10b981;
}

/* 内容 */
.admin-main {
  flex: 1;
  min-width: 0;
  padding: 1.5rem 1.75rem 2.5rem;
}

@media (max-width: 900px) {
  .admin-sidebar {
    width: 68px;
    padding: 1rem 0.5rem;
  }
  .sidebar-item span,
  .sidebar-label,
  .sidebar-foot span:last-child {
    display: none;
  }
  .sidebar-item {
    justify-content: center;
  }
  .admin-main {
    padding: 1.1rem 1rem 2rem;
  }
}

@media (max-width: 640px) {
  .front-link,
  .username {
    display: none;
  }
  .admin-topbar {
    padding: 0 1rem;
  }
}
</style>
