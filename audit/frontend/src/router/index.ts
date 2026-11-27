import { createRouter, createWebHistory } from 'vue-router'
import HomeView from '../views/HomeView.vue'

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/',
      name: 'home',
      component: HomeView,
      meta: { title: '卡密服务控制台' },
    },
    // 管理后台：独立布局，不在前台导航中暴露入口
    {
      path: '/admin',
      component: () => import('../layouts/AdminLayout.vue'),
      meta: { admin: true },
      children: [
        {
          path: '',
          redirect: '/admin/dashboard',
        },
        {
          path: 'dashboard',
          name: 'admin-dashboard',
          component: () => import('../views/admin/DashboardView.vue'),
          meta: { title: '数据概览 · 管理后台' },
        },
        {
          path: 'keys',
          name: 'admin-keys',
          component: () => import('../views/admin/KeysView.vue'),
          meta: { title: '卡密管理 · 管理后台' },
        },
        {
          path: 'checks',
          name: 'admin-checks',
          component: () => import('../views/admin/ChecksView.vue'),
          meta: { title: '检测中心 · 管理后台' },
        },
        {
          path: 'logs',
          name: 'admin-logs',
          component: () => import('../views/admin/LogsView.vue'),
          meta: { title: '操作日志 · 管理后台' },
        },
        {
          path: 'proxy',
          name: 'admin-proxy',
          component: () => import('../views/admin/ProxyView.vue'),
          meta: { title: '代理池 · 管理后台' },
        },
        {
          path: 'seckill',
          name: 'admin-seckill',
          component: () => import('../views/admin/SeckillView.vue'),
          meta: { title: '抢购参数 · 管理后台' },
        },
      ],
    },
    {
      path: '/:pathMatch(.*)*',
      redirect: '/',
    },
  ],
})

router.afterEach((to) => {
  const title = to.meta.title as string | undefined
  document.title = title ? `${title} · ServerHub` : 'ServerHub'
})

export default router
